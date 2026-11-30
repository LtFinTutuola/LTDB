"""
tests/test_whatsapp_templates.py
--------------------------------
Unit & CLI tests for the central WhatsApp template repository (`src/whatsapp_templates.yaml`,
`src/core/whatsapp_templates.py`) and the Meta WABA registration script
(`scripts/whatsapp/register_templates.py`).
"""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import yaml

import pytest

from scripts.whatsapp.register_templates import main as register_templates_main
from src.core.whatsapp_templates import (
    TemplateRenderError,
    list_managed_templates,
    load_templates,
    render,
    render_meta_creation,
)


class TestWhatsAppTemplatesCatalogAndRendering:
    """Verifies YAML catalog loading, Meta structural limits, and payload rendering."""

    def test_catalog_loads_and_exposes_managed_post_purchase_template(self):
        catalog = load_templates(force_reload=True)
        assert "templates" in catalog
        managed = list_managed_templates()
        assert "post_purchase_summary" in managed

        creation = render_meta_creation("post_purchase_summary")
        assert creation["name"] == catalog["templates"]["post_purchase_summary"]["meta_creation"]["name"]
        assert creation["category"] == "UTILITY"
        assert creation["language"] == "it"
        buttons_comp = next(c for c in creation["components"] if c["type"] == "BUTTONS")
        assert len(buttons_comp["buttons"]) == 1
        btn_text = buttons_comp["buttons"][0]["text"]
        assert btn_text == "Mostra i miei sconti"
        assert len(btn_text) <= 20

    def test_render_post_purchase_summary_and_onboarding_flow(self):
        summary_payload = render(
            key="post_purchase_summary",
            to="393801464068",
            variables={"customer_name": "Mario", "points_balance": 750},
        )
        assert summary_payload["messaging_product"] == "whatsapp"
        assert summary_payload["to"] == "393801464068"
        assert summary_payload["type"] == "template"
        expected_summary_name = render_meta_creation("post_purchase_summary")["name"]
        assert summary_payload["template"]["name"] == expected_summary_name
        comps = summary_payload["template"]["components"]
        body_params = next(c for c in comps if c["type"] == "body")["parameters"]
        assert [p["text"] for p in body_params] == ["Mario", "750"]
        btn_params = next(c for c in comps if c["type"] == "button")["parameters"]
        assert btn_params == [{"type": "payload", "payload": "SHOW_DISCOUNTS"}]

        flow_payload = render(
            key="onboarding_flow",
            to="393801464068",
            variables={"flow_token": "tok_xyz", "template_name": "onboarding_flow", "language": "it"},
        )
        assert flow_payload["template"]["name"] == "onboarding_flow"
        action_obj = flow_payload["template"]["components"][0]["parameters"][0]["action"]
        assert action_obj["flow_token"] == "tok_xyz"

    def test_render_interactive_discount_menu_and_meta_limits_enforcement(self):
        menu = render(
            key="discount_menu",
            to="393801464068",
            variables={
                "customer_name": "Elena",
                "points_balance": 1200,
                "discounts_list": "• Sconto 10% (max 50€) — 1000 pt\n• Sconto 5% (max 25€) — 500 pt",
            },
            dynamic_buttons=[
                {"rule_code": "TIER_1000_10PCT", "button_label": "Sconto 10% max 50€"},
                {"rule_code": "TIER_500_5PCT", "button_label": "Sconto 5% max 25€"},
            ],
        )
        assert menu["type"] == "interactive"
        assert menu["interactive"]["type"] == "button"
        btns = menu["interactive"]["action"]["buttons"]
        assert len(btns) == 2
        assert btns[0]["reply"] == {"id": "DISC:TIER_1000_10PCT", "title": "Sconto 10% max 50€"}
        assert btns[1]["reply"] == {"id": "DISC:TIER_500_5PCT", "title": "Sconto 5% max 25€"}

        # > 3 buttons -> TemplateRenderError
        with pytest.raises(TemplateRenderError, match="massimo 3"):
            render(
                key="discount_menu",
                to="393801464068",
                variables={"customer_name": "Elena", "points_balance": 1200, "discounts_list": "x"},
                dynamic_buttons=[
                    {"rule_code": "T1", "button_label": "Btn 1"},
                    {"rule_code": "T2", "button_label": "Btn 2"},
                    {"rule_code": "T3", "button_label": "Btn 3"},
                    {"rule_code": "T4", "button_label": "Btn 4"},
                ],
            )

        # Button label > 20 characters -> TemplateRenderError
        with pytest.raises(TemplateRenderError, match="1..20 caratteri"):
            render(
                key="discount_menu",
                to="393801464068",
                variables={"customer_name": "Elena", "points_balance": 1200, "discounts_list": "x"},
                dynamic_buttons=[
                    {"rule_code": "T1", "button_label": "Etichetta Troppo Lunga Oltre Venti"},
                ],
            )

        # Missing required variable -> TemplateRenderError
        with pytest.raises(TemplateRenderError, match="Parametri mancanti"):
            render(key="discount_near_miss", to="393801464068", variables={"customer_name": "Mario"})

    def test_render_all_text_templates_have_no_unresolved_placeholders(self):
        text_cases = [
            (
                "discount_near_miss",
                {
                    "customer_name": "Mario",
                    "points_balance": 320,
                    "missing_points": 180,
                    "next_discount_text": "Sconto 5% (max 25€) — 500 pt",
                },
            ),
            ("discount_no_tiers_left", {"customer_name": "Mario", "points_balance": 100}),
            (
                "discount_activated",
                {
                    "discount_text": "Sconto 10% (max 50€) — 1000 pt",
                },
            ),
            (
                "discount_outside_window",
                {
                    "discount_text": "Sconto 10% (max 50€) — 1000 pt",
                },
            ),
            ("discount_error_already_applied_to_transaction", {}),
            (
                "discount_error_already_redeemed",
                {
                    "discount_text": "Sconto 10% (max 50€) — 1000 pt",
                },
            ),
            (
                "discount_error_insufficient_points",
                {
                    "discount_text": "Sconto 10% (max 50€) — 1000 pt",
                    "missing_points": 120,
                },
            ),
            ("discount_error_not_found", {}),
            ("discount_not_eligible", {}),
            ("onboarding_confirmation", {"customer_name": "Giulia"}),
        ]
        for key, vars_dict in text_cases:
            out = render(key=key, to="393801464068", variables=vars_dict)
            assert out["type"] == "text"
            body = out["text"]["body"]
            assert body.strip()
            assert "{{" not in body

    def test_register_templates_cli_dry_run_and_apply_idempotency(self, capsys, monkeypatch, tmp_path):
        # 1. Dry-run prints valid JSON without network calls
        rc = register_templates_main(["--dry-run"])
        assert rc == 0
        captured = capsys.readouterr().out
        parsed = json.loads(captured)
        assert parsed["mode"] == "dry-run"
        assert "post_purchase_summary" in parsed["templates"]

        # 2. Apply mode skips already existing template and creates missing one
        from src.core.config import settings

        monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "fake_token_123")

        custom_yaml = tmp_path / "custom_templates.yaml"
        base_data = load_templates()
        custom_data = json.loads(json.dumps(base_data))
        custom_data["templates"]["second_managed"] = json.loads(
            json.dumps(custom_data["templates"]["post_purchase_summary"])
        )
        custom_data["templates"]["second_managed"]["meta_creation"]["name"] = "ltdb_second_template_v1"
        custom_yaml.write_text(yaml.safe_dump(custom_data, allow_unicode=True), encoding="utf-8")

        calls = []

        existing_summary_name = render_meta_creation("post_purchase_summary")["name"]

        def fake_urlopen(req, timeout=15):
            calls.append((req.get_method(), req.full_url))
            resp = MagicMock()
            resp.status = 200
            if req.get_method() == "GET":
                resp.read.return_value = json.dumps(
                    {"data": [{"name": existing_summary_name, "status": "APPROVED"}]}
                ).encode("utf-8")
            else:
                resp.read.return_value = json.dumps({"id": "tpl_999", "status": "PENDING"}).encode(
                    "utf-8"
                )
            cm = MagicMock()
            cm.__enter__.return_value = resp
            return cm

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            rc_apply = register_templates_main(
                ["--apply", "--waba-id", "WABA_TEST_1", "--templates-file", str(custom_yaml)]
            )
        assert rc_apply == 0
        apply_out = json.loads(capsys.readouterr().out)
        by_name = {r["name"]: r["action"] for r in apply_out["results"]}
        assert by_name[existing_summary_name] == "skipped_existing"
        assert by_name["ltdb_second_template_v1"] == "created"
        assert len(calls) == 2
