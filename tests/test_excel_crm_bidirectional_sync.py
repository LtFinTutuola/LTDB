"""
tests/test_excel_crm_bidirectional_sync.py
------------------------------------------
Automated test suite covering the CRM Excel–LTDB bidirectional synchronization enhancements:
1. Batch `get_effective_available_points_map` (real-time post-discount balance & rollback on release).
2. Descriptive Col P status strings & 2 Open-Window Sub-States (PERCENTAGE with `-€` cap & FIXED tiers).
3. Manual Excel transaction closure (`Ctrl+S` -> `MANUAL_EXCEL`) for both existing and newly onboarded customers,
   with protection against premature closure during `PENDING_ONBOARDING` or cart edits.
4. `has_active_transaction` declarative flag & Edge Forwarder Dual-Speed Timer 2 (`1.0s` Active / `5.0s` Idle).
5. Col P hash immunity, in-flight `Ctrl+S` dirty-rescan protection (zero silent drop), and offline retry cooldown + recovery.
"""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from fastapi.testclient import TestClient
import openpyxl
import pytest
from sqlalchemy.orm import Session

from scripts.excel_agent.ltdb_forwarder import (
    create_agent_state,
    get_file_mtime,
    load_daily_state,
    run_cycle,
    setup_logging,
)
from src.core.config import settings
from src.main import app
from src.models.crm import (
    Customer,
    CustomerDiscount,
    CustomerDiscountStatus,
    CustomerIdentificationStatus,
    CustomerStatus,
    LoyaltyLedgerReason,
    LoyaltyPointLedger,
    Transaction,
)
from src.models.excel_sales import ExcelSale
from src.repositories.crm_repo import crm_customer_repo
from src.services.transaction_window_service import (
    cancel_all_window_timers,
    close_transaction,
)
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _clean_sync_state():
    mock_whatsapp_provider.clear_outbox()
    cancel_all_window_timers()
    yield
    cancel_all_window_timers()
    mock_whatsapp_provider.clear_outbox()


def _create_customer(
    db: Session,
    phone: str,
    first_name: str = "Giulia",
    last_name: str = "Verdi",
    initial_points: int = 0,
) -> Customer:
    now = datetime(2026, 11, 30, 10, 0, 0)
    customer = Customer(
        phone_number=phone,
        first_name=first_name,
        last_name=last_name,
        birth_date=date(1990, 5, 15),
        address="Via Mazzini 12, Trieste",
        status=CustomerStatus.ACTIVE,
        terms_accepted_at=now,
        consent_marketing=True,
        consent_profiling=True,
        consent_updated_at=now,
        retention_expires_at=datetime(2031, 11, 30, 10, 0, 0),
    )
    db.add(customer)
    db.flush()
    if initial_points != 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=customer.id,
                transaction_id=None,
                points_delta=initial_points,
                reason=LoyaltyLedgerReason.ADMIN_ADJUSTMENT,
                created_at=now,
            )
        )
    db.commit()
    db.refresh(customer)
    return customer


class TestEffectivePointsAndOpenWindowSubStates:
    """Verifies batch effective post-discount points and descriptive Sub-State 1 / Sub-State 2 formatting."""

    def test_get_effective_available_points_map_and_substates_percentage_cap_and_fixed(
        self, db_session: Session, monkeypatch
    ):
        custom_tiers = deepcopy(settings.LOYALTY_REDEMPTION_TIERS) + [
            {
                "code": "TIER_750_5EUR",
                "points_required": 750,
                "discount_type": "FIXED",
                "discount_value": 5.0,
                "button_label": "Sconto 5€",
                "display_text": "750 Punti -> 5,00 € di sconto",
                "active": True,
            }
        ]
        monkeypatch.setattr(settings, "LOYALTY_REDEMPTION_TIERS", custom_tiers)

        client = TestClient(app)
        cust_pct = _create_customer(db_session, "3401000001", "Giulia", "Verdi", initial_points=620)
        cust_fix = _create_customer(db_session, "3401000002", "Mario", "Rossi", initial_points=800)
        cust_idle = _create_customer(db_session, "3401000003", "Anna", "Bianchi", initial_points=150)

        # Pre-activate discount menus
        client.post(f"/api/v1/customers/{cust_pct.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})
        client.post(f"/api/v1/customers/{cust_fix.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})

        # 1. Open confirmed transaction for Giulia (1000 EUR -> 5% hits 25.00 EUR cap on TIER_500_5PCT!)
        row_pct = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 1000.0, "selling_price": 1000.0, "phone_number": "3401000001"}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_pct})
        res_open = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_pct})

        # Sub-state 1 (pre-discount): full 620 pt shown
        fs_sub1 = res_open.json()["full_state"]["rows"][0]
        assert fs_sub1["col_p_status"] == "✅ G. Verdi - 620 pt - Salva per chiudere"
        assert fs_sub1["close_on_save"] is True

        # Redeem TIER_500_5PCT (500 pt, 5% max 25 EUR -> -€ 25.00, remaining balance = 620 - 500 = 120 pt)
        tap_pct = client.post(
            f"/api/v1/customers/{cust_pct.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert tap_pct.json()["action"] == "discount_redeemed"

        # Verify batch repository map reflects pending redemption on open tx while ledger is still deferred
        eff_map = crm_customer_repo.get_effective_available_points_map(
            db_session, [cust_pct.id, cust_fix.id, cust_idle.id]
        )
        assert eff_map[cust_pct.id] == 120
        assert eff_map[cust_fix.id] == 800
        assert eff_map[cust_idle.id] == 150

        hb_sub2 = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": []})
        fs_sub2 = hb_sub2.json()["full_state"]["rows"][0]
        assert fs_sub2["col_p_status"] == "🎁 G. Verdi - 5% sconto (-€ 25.00) - 120 pt - Salva per chiudere"
        assert Decimal(str(fs_sub2["selling_price"])) == Decimal("975.00")

        # If negative return makes cart <= 0, discount releases and balance in Col P reverts to 620 pt!
        row_ret = [{"excel_row_index": 3, "excel_file_column": 0, "starting_price": -1100.0, "selling_price": -1100.0, "phone_number": "3401000001"}]
        res_rel = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_ret})
        rel_rows = {r["excel_row_index"]: r for r in res_rel.json()["full_state"]["rows"]}
        assert rel_rows[2]["col_p_status"] == "✅ G. Verdi - 620 pt - Salva per chiudere"

        # 2. Test FIXED tier formatting on Mario (`TIER_750_5EUR`: 750 pt -> -€ 5.00, remaining = 800 - 750 = 50 pt)
        row_fix = [{"excel_row_index": 5, "excel_file_column": 0, "starting_price": 80.0, "selling_price": 80.0, "phone_number": "3401000002"}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_fix})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_fix})
        tap_fix = client.post(
            f"/api/v1/customers/{cust_fix.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_750_5EUR"},
        )
        assert tap_fix.json()["action"] == "discount_redeemed"

        hb_fix = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": []})
        fix_map = {r["excel_row_index"]: r for r in hb_fix.json()["full_state"]["rows"]}
        assert fix_map[5]["col_p_status"] == "🎁 M. Rossi - Sconto -€ 5.00 - 50 pt - Salva per chiudere"
        assert Decimal(str(fix_map[5]["selling_price"])) == Decimal("75.00")


class TestManualExcelClosureAndActiveFlag:
    """Verifies manual closure via Ctrl+S (`MANUAL_EXCEL`) and `has_active_transaction` lifecycle."""

    def test_manual_excel_closure_existing_customer_with_discount_and_active_flag(
        self, db_session: Session
    ):
        client = TestClient(app)
        cfg_res = client.get("/api/v1/excel-synchronization/agent-config")
        assert cfg_res.status_code == 200
        assert cfg_res.json()["data"]["active_transaction_polling_interval"] == 1.0

        cust = _create_customer(db_session, "3402000001", "Giulia", "Verdi", initial_points=600)
        client.post(f"/api/v1/customers/{cust.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})

        rows = [
            {"excel_row_index": 2, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 100.0, "phone_number": "3402000001"},
            {"excel_row_index": 3, "excel_file_column": 1, "starting_price": 100.0, "selling_price": 100.0, "phone_number": "3402000001"},
        ]

        # 1st Ctrl+S -> IDENTIFICATION_PENDING, has_active_transaction=True
        r1 = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": rows})
        assert r1.json()["has_active_transaction"] is True
        assert all(r["identification_pending"] is True for r in r1.json()["full_state"]["rows"])

        # 2nd Ctrl+S -> IDENTIFICATION_CONFIRMED, close_on_save=True, has_active_transaction=True
        r2 = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": rows})
        assert r2.json()["has_active_transaction"] is True
        fs2 = r2.json()["full_state"]
        assert all(r["close_on_save"] is True for r in fs2["rows"])

        # Empty control poll with matching hash -> full_state is None, BUT has_active_transaction stays True!
        hb_match = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": "2026-11-30", "rows": [], "agent_status": {"applied_state_hash": fs2["state_hash"]}},
        )
        assert hb_match.json()["full_state"] is None
        assert hb_match.json()["has_active_transaction"] is True

        # Customer redeems 5% discount (200 EUR -> -10.00 EUR, rows become 95.00 each)
        client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        discounted_rows = [
            {"excel_row_index": 2, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 95.0, "phone_number": "3402000001"},
            {"excel_row_index": 3, "excel_file_column": 1, "starting_price": 100.0, "selling_price": 95.0, "phone_number": "3402000001"},
        ]

        # 3rd Ctrl+S (unchanged discounted rows) -> closes transaction (`MANUAL_EXCEL`), wipes Col O & Col P!
        r3 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": "2026-11-30", "rows": discounted_rows},
        )
        assert r3.status_code == 200
        assert r3.json()["has_active_transaction"] is False
        fs3 = r3.json()["full_state"]
        assert fs3 is not None
        for s_row in fs3["rows"]:
            assert s_row["col_o_phone"] == ""
            assert s_row["col_p_status"] == ""
            assert s_row["close_on_save"] is False
            assert Decimal(str(s_row["selling_price"])) == Decimal("95.00")

        tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
        assert tx.closed_at is not None
        assert tx.close_reason == "MANUAL_EXCEL"

        # Final balance: 600 - 500 + 190 = 290 pt, and post_purchase_summary sent
        detail = client.get(f"/api/v1/customers/{cust.id}").json()
        assert detail["points_balance"] == 290
        assert any(m.get("template_key") == "post_purchase_summary" for m in mock_whatsapp_provider.outbox)

    def test_new_customer_onboarding_ignores_double_save_while_pending_then_closes_on_save_after_activation(
        self, db_session: Session
    ):
        client = TestClient(app)
        row_new = [{"excel_row_index": 4, "excel_file_column": 0, "starting_price": 75.0, "selling_price": 75.0, "phone_number": "3409997700"}]

        # 1st Ctrl+S -> initiates onboarding
        r1 = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_new})
        assert r1.json()["has_active_transaction"] is True
        assert r1.json()["full_state"]["rows"][0]["close_on_save"] is False

        # Accidental 2nd Ctrl+S while still PENDING_ONBOARDING -> does NOT close tx and sends NO 2nd WhatsApp!
        r2 = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_new})
        cust = db_session.query(Customer).filter(Customer.phone_number == "3409997700").one()
        tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
        assert tx.closed_at is None
        onboarding_msgs = [m for m in mock_whatsapp_provider.outbox if m.get("type") == "onboarding_flow"]
        assert len(onboarding_msgs) == 1
        assert r2.json()["has_active_transaction"] is True

        # Customer completes WhatsApp Flow onboarding -> becomes ACTIVE
        comp = client.post(
            f"/api/v1/customers/{cust.id}/mock-complete-onboarding",
            json={
                "first_name": "Luca",
                "last_name": "Neri",
                "birth_date": "1992-08-20",
                "address": "Via Giulia 5, Trieste",
                "terms_accepted": True,
                "consent_marketing": True,
                "consent_profiling": False,
            },
        )
        assert comp.status_code == 200

        hb = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": []})
        hb_row = hb.json()["full_state"]["rows"][0]
        assert hb_row["col_p_status"] == "✅ L. Neri - 0 pt - Salva per chiudere"
        assert hb_row["close_on_save"] is True

        # Cashier presses Ctrl+S to close manually!
        r_close = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_new})
        assert r_close.json()["has_active_transaction"] is False
        closed_row = r_close.json()["full_state"]["rows"][0]
        assert closed_row["col_o_phone"] == ""
        assert closed_row["col_p_status"] == ""

        db_session.refresh(tx)
        assert tx.closed_at is not None
        assert tx.close_reason == "MANUAL_EXCEL"
        assert client.get(f"/api/v1/customers/{cust.id}").json()["points_balance"] == 75


class TestForwarderDualSpeedInFlightAndOfflineResilience:
    """Verifies Edge Forwarder Dual-Speed Timer 2, Col P hash immunity, in-flight dirty rescan, and offline recovery."""

    def test_forwarder_dual_speed_polling_and_end_to_end_manual_close_on_excel_file(
        self, db_session: Session, tmp_path
    ):
        client = TestClient(app)
        today_str = date.today().isoformat()
        _create_customer(db_session, "3403334444", "Marco", "Polo", initial_points=90)

        excel_file = tmp_path / "Stat € B.xlsx"
        wb = openpyxl.Workbook()
        sh = wb.active
        sh.cell(row=2, column=1, value=50.0)
        sh.cell(row=2, column=2, value=50.0)
        sh.cell(row=2, column=14, value="ART-DUAL")
        sh.cell(row=2, column=15, value="3403334444")
        wb.save(str(excel_file))
        wb.close()

        local_cfg = {
            "target_os": "mac",
            "ltdb_base_url": "http://testserver",
            "push_endpoint": "/api/v1/excel-synchronization/push-batch",
            "http_timeout_seconds": 5,
            "control_polling_interval_seconds": 5.0,
            "active_transaction_polling_interval_seconds": 1.0,
            "fallback_config": {
                "excel_file_path": str(excel_file),
                "excel_code_column": "N",
                "excel_phone_column": "O",
                "excel_status_column": "P",
                "start_row": 2,
                "excel_polling_interval": 5,
                "active_transaction_polling_interval": 1.0,
                "retention_days": 30,
            },
        }
        (tmp_path / "config.json").write_text(json.dumps(local_cfg), encoding="utf-8")
        runtime_cfg = dict(local_cfg["fallback_config"])
        logger = setup_logging(tmp_path)
        agent_state = create_agent_state()

        calls = []

        def bridge_push(**kwargs):
            payload = {"date": kwargs["target_date"].isoformat(), "rows": kwargs["rows"]}
            if kwargs.get("agent_status") is not None:
                payload["agent_status"] = kwargs["agent_status"]
            calls.append(payload)
            resp = client.post(kwargs["push_endpoint"], json=payload)
            assert resp.status_code == 200
            data = resp.json()
            if kwargs.get("out_full_state") is not None and isinstance(data.get("full_state"), dict):
                kwargs["out_full_state"].clear()
                kwargs["out_full_state"].update(data["full_state"])
            if kwargs.get("out_agent_commands") is not None:
                kwargs["out_agent_commands"].extend(data.get("agent_commands", []))
            if kwargs.get("out_response_meta") is not None:
                kwargs["out_response_meta"]["has_active_transaction"] = bool(
                    data.get("has_active_transaction", False)
                )
            return data["confirmed_row_indexes"]

        with patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb", side_effect=bridge_push):
            # 1st Ctrl+S -> IDENTIFICATION_PENDING, switches to ACTIVE (1.0s)
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert agent_state["has_active_transaction"] is True
            assert len(calls) == 1

            # Simulate 1.1s elapsed with NO file save -> ACTIVE Timer 2 MUST poll at 1.0s (< 5.0s)!
            agent_state["last_control_poll_time"] = time.time() - 1.1
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 2
            assert calls[-1]["rows"] == []
            assert agent_state["has_active_transaction"] is True

            # 2nd Ctrl+S (touch mtime without editing cells) -> confirms customer
            m2 = (get_file_mtime(excel_file) or time.time()) + 2.0
            os.utime(str(excel_file), (m2, m2))
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 3
            assert len(calls[-1]["rows"]) == 1

            wb_conf = openpyxl.load_workbook(str(excel_file))
            assert wb_conf.active.cell(row=2, column=16).value == "✅ M. Polo - 90 pt - Salva per chiudere"
            wb_conf.close()

            # 3rd Ctrl+S (touch mtime without editing cells) -> MANUAL_EXCEL close + immediate Col O wipe
            # + transient GDPR notice in Col P + switch to IDLE (5.0s)!
            m3 = (get_file_mtime(excel_file) or time.time()) + 2.0
            os.utime(str(excel_file), (m3, m3))
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 4
            assert agent_state["has_active_transaction"] is False

            wb_closed = openpyxl.load_workbook(str(excel_file))
            assert wb_closed.active.cell(row=2, column=15).value is None
            assert wb_closed.active.cell(row=2, column=16).value == "🧹 Dati rimossi (chiusura transazione)"
            wb_closed.close()

            # Simulate 1.5s elapsed in IDLE mode -> Timer 2 must NOT poll yet (< 5.0s) and transient banner stays visible!
            agent_state["last_control_poll_time"] = time.time() - 1.5
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 4
            wb_still_transient = openpyxl.load_workbook(str(excel_file))
            assert wb_still_transient.active.cell(row=2, column=16).value == "🧹 Dati rimossi (chiusura transazione)"
            wb_still_transient.close()

            # Once >= 4s elapsed, forwarder autonomously clears Col P to None without extra pushes!
            agent_state["transient_cleared_rows"][2] = time.time() - 4.5
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 4
            wb_fully_wiped = openpyxl.load_workbook(str(excel_file))
            assert wb_fully_wiped.active.cell(row=2, column=16).value is None
            wb_fully_wiped.close()

            # 4th Ctrl+S (touch mtime on already closed & wiped sheet) -> 0 pushes!
            m4 = (get_file_mtime(excel_file) or time.time()) + 2.0
            os.utime(str(excel_file), (m4, m4))
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 4
            assert today_str is not None

    def test_col_p_manual_edit_is_ignored_by_row_hash(self, tmp_path):
        excel_file = tmp_path / "hash_col_p.xlsx"
        wb = openpyxl.Workbook()
        sh = wb.active
        sh.cell(row=2, column=1, value=40.0)
        sh.cell(row=2, column=2, value=40.0)
        sh.cell(row=2, column=14, value="ART-P")
        wb.save(str(excel_file))
        wb.close()

        local_cfg = {
            "target_os": "mac",
            "control_polling_interval_seconds": 60.0,
            "fallback_config": {
                "excel_file_path": str(excel_file),
                "excel_code_column": "N",
                "excel_phone_column": "O",
                "excel_status_column": "P",
                "start_row": 2,
                "excel_polling_interval": 60,
                "retention_days": 30,
            },
        }
        (tmp_path / "config.json").write_text(json.dumps(local_cfg), encoding="utf-8")
        runtime_cfg = dict(local_cfg["fallback_config"])
        logger = setup_logging(tmp_path)
        agent_state = create_agent_state()

        with patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb", return_value=[2]) as mock_push:
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert mock_push.call_count == 1

            # Edit ONLY Col P (column 16) and bump mtime -> must NOT push!
            wb2 = openpyxl.load_workbook(str(excel_file))
            wb2.active.cell(row=2, column=16, value="Testo arbitrario in Col P")
            wb2.save(str(excel_file))
            wb2.close()
            bumped = (get_file_mtime(excel_file) or time.time()) + 5.0
            os.utime(str(excel_file), (bumped, bumped))

            mock_push.reset_mock()
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert mock_push.call_count == 0

    def test_in_flight_save_during_push_sets_dirty_rescan_and_syncs_next_tick(self, tmp_path):
        excel_file = tmp_path / "inflight.xlsx"
        wb = openpyxl.Workbook()
        sh = wb.active
        sh.cell(row=2, column=1, value=30.0)
        sh.cell(row=2, column=2, value=30.0)
        sh.cell(row=2, column=14, value="FAST-1")
        wb.save(str(excel_file))
        wb.close()

        local_cfg = {
            "target_os": "mac",
            "control_polling_interval_seconds": 60.0,
            "fallback_config": {
                "excel_file_path": str(excel_file),
                "excel_code_column": "N",
                "excel_phone_column": "O",
                "excel_status_column": "P",
                "start_row": 2,
                "excel_polling_interval": 60,
                "retention_days": 30,
            },
        }
        (tmp_path / "config.json").write_text(json.dumps(local_cfg), encoding="utf-8")
        runtime_cfg = dict(local_cfg["fallback_config"])
        logger = setup_logging(tmp_path)
        agent_state = create_agent_state()

        pushed_row_batches = []

        def push_with_concurrent_cashier_save(**kwargs):
            rows = kwargs["rows"]
            pushed_row_batches.append([r["excel_row_index"] for r in rows])
            if len(pushed_row_batches) == 1:
                # Simulate cashier adding Row 3 and pressing Ctrl+S WHILE HTTP request 1 is in flight!
                wb_live = openpyxl.load_workbook(str(excel_file))
                wb_live.active.cell(row=3, column=1, value=45.0)
                wb_live.active.cell(row=3, column=2, value=45.0)
                wb_live.active.cell(row=3, column=14, value="FAST-2")
                wb_live.save(str(excel_file))
                wb_live.close()
                m_live = (get_file_mtime(excel_file) or time.time()) + 3.0
                os.utime(str(excel_file), (m_live, m_live))

                if kwargs.get("out_full_state") is not None:
                    kwargs["out_full_state"].update(
                        {
                            "date": date.today().isoformat(),
                            "state_hash": "h_fast_1",
                            "rows": [
                                {
                                    "excel_row_index": 2,
                                    "excel_file_column": 0,
                                    "starting_price": 30.0,
                                    "selling_price": 30.0,
                                    "is_exchange": False,
                                    "raw_article_code": "FAST-1",
                                    "col_o_phone": "",
                                    "col_p_status": "",
                                    "identification_pending": False,
                                    "close_on_save": False,
                                }
                            ],
                        }
                    )
            return [r["excel_row_index"] for r in rows]

        with patch(
            "scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb",
            side_effect=push_with_concurrent_cashier_save,
        ):
            # Cycle 1 pushes Row 2; during push, Row 3 is saved to disk -> dirty_rescan must become True!
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert pushed_row_batches == [[2]]
            assert agent_state["dirty_rescan"] is True

            # Cycle 2 (with NO further user Ctrl+S!) immediately detects dirty_rescan and pushes Row 3!
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert pushed_row_batches == [[2], [3]]
            assert agent_state["dirty_rescan"] is False

    def test_offline_retry_cooldown_and_automatic_recovery_on_reconnect(self, tmp_path):
        excel_file = tmp_path / "offline.xlsx"
        wb = openpyxl.Workbook()
        sh = wb.active
        sh.cell(row=2, column=1, value=50.0)
        sh.cell(row=2, column=2, value=50.0)
        sh.cell(row=2, column=14, value="OFF-1")
        wb.save(str(excel_file))
        wb.close()

        local_cfg = {
            "target_os": "mac",
            "control_polling_interval_seconds": 5.0,
            "fallback_config": {
                "excel_file_path": str(excel_file),
                "excel_code_column": "N",
                "excel_phone_column": "O",
                "excel_status_column": "P",
                "start_row": 2,
                "excel_polling_interval": 5,
                "retention_days": 30,
            },
        }
        (tmp_path / "config.json").write_text(json.dumps(local_cfg), encoding="utf-8")
        runtime_cfg = dict(local_cfg["fallback_config"])
        logger = setup_logging(tmp_path)
        agent_state = create_agent_state()

        # 1. Server is offline (push returns None) -> hash cache stays empty
        with patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb", return_value=None) as mock_fail:
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert mock_fail.call_count == 1
            assert load_daily_state(tmp_path / "state", date.today()) == {}

            # Next tick 0.5s later with unchanged mtime -> skipped by 5s cooldown (no log/HTTP spam!)
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert mock_fail.call_count == 1

            # Cashier adds Row 3 while still offline and presses Ctrl+S -> new mtime bypasses cooldown immediately!
            wb2 = openpyxl.load_workbook(str(excel_file))
            wb2.active.cell(row=3, column=1, value=60.0)
            wb2.active.cell(row=3, column=2, value=60.0)
            wb2.active.cell(row=3, column=14, value="OFF-2")
            wb2.save(str(excel_file))
            wb2.close()
            m_new = (get_file_mtime(excel_file) or time.time()) + 2.0
            os.utime(str(excel_file), (m_new, m_new))

            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert mock_fail.call_count == 2

        # 2. Server comes back online after 5s cooldown -> automatically recovers BOTH Row 2 and Row 3!
        agent_state["last_failed_push_time"] = time.time() - 5.1
        recovered_batches = []

        def online_push(**kwargs):
            recovered_batches.append([r["excel_row_index"] for r in kwargs["rows"]])
            return [r["excel_row_index"] for r in kwargs["rows"]]

        with patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb", side_effect=online_push):
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert recovered_batches == [[2, 3]]
            saved = load_daily_state(tmp_path / "state", date.today())
            assert set(saved.keys()) == {"2", "3"}


class TestIteration2VisualFormattingAndRichText:
    """Verifies TM-04 static green price highlight, semantic Col P colors, 'Salva' wording, and rich-text."""

    def test_openpyxl_price_highlight_col_p_colors_and_rich_text_lifecycle(
        self, db_session: Session, tmp_path
    ):
        from openpyxl.cell.rich_text import CellRichText
        from openpyxl.styles import PatternFill
        from scripts.excel_agent.ltdb_forwarder import apply_full_state_to_excel

        excel_file = tmp_path / "visual_styles.xlsx"
        wb = openpyxl.Workbook()
        sh = wb.active
        # Pre-existing unrelated custom fill on row 10 must NEVER be wiped
        sh.cell(row=10, column=2, value=50.0)
        sh.cell(row=10, column=2).fill = PatternFill(
            fill_type="solid", start_color="FFFFF000", end_color="FFFFF000"
        )
        wb.save(str(excel_file))
        wb.close()

        # 1. Apply full_state with all 5 active status styles + discounted purchase row + exchange row
        fs_open = {
            "date": "2026-12-01",
            "state_hash": "h_styles_1",
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 40.0,
                    "selling_price": 40.0,
                    "is_exchange": False,
                    "col_o_phone": "3400000001",
                    "col_p_status": "📱 In attesa registrazione WhatsApp...",
                    "col_p_action_hint": "",
                    "status_style": "onboarding",
                    "is_discounted": False,
                },
                {
                    "excel_row_index": 3,
                    "excel_file_column": 0,
                    "starting_price": 60.0,
                    "selling_price": 60.0,
                    "is_exchange": False,
                    "col_o_phone": "3400000002",
                    "col_p_status": "❓ G. Verdi - Salva per confermare",
                    "col_p_action_hint": "- Salva per confermare",
                    "status_style": "pending",
                    "is_discounted": False,
                },
                {
                    "excel_row_index": 4,
                    "excel_file_column": 0,
                    "starting_price": 80.0,
                    "selling_price": 80.0,
                    "is_exchange": False,
                    "col_o_phone": "3400000003",
                    "col_p_status": "✅ A. Bianchi - 120 pt - Salva per chiudere",
                    "col_p_action_hint": "- Salva per chiudere",
                    "status_style": "confirmed",
                    "is_discounted": False,
                },
                {
                    "excel_row_index": 5,
                    "excel_file_column": 0,
                    "starting_price": 100.0,
                    "selling_price": 90.0,
                    "is_exchange": False,
                    "col_o_phone": "3400000004",
                    "col_p_status": "🎁 M. Rossi - 10% sconto (-€ 10.00) - 20 pt - Salva per chiudere",
                    "col_p_action_hint": "- Salva per chiudere",
                    "status_style": "discounted",
                    "is_discounted": True,
                },
                {
                    "excel_row_index": 6,
                    "excel_file_column": 0,
                    "starting_price": 25.0,
                    "selling_price": 25.0,
                    "is_exchange": False,
                    "col_o_phone": "123",
                    "col_p_status": "❌ Numero non valido - Correggi tel. e salva",
                    "col_p_action_hint": "- Correggi tel. e salva",
                    "status_style": "error",
                    "is_discounted": False,
                },
            ],
        }
        assert apply_full_state_to_excel(excel_file, fs_open, known_row_indices={2, 3, 4, 5, 6}) is True

        wb_check = openpyxl.load_workbook(str(excel_file), rich_text=True)
        ws = wb_check.active
        # Verify Col P background colors: orange, yellow, light-blue, green, red
        assert ws.cell(row=2, column=16).fill.start_color.rgb.endswith("FFEDD5")
        assert ws.cell(row=3, column=16).fill.start_color.rgb.endswith("FEF9C3")
        assert ws.cell(row=4, column=16).fill.start_color.rgb.endswith("E0F2FE")
        assert ws.cell(row=5, column=16).fill.start_color.rgb.endswith("DCFCE7")
        assert ws.cell(row=6, column=16).fill.start_color.rgb.endswith("FEE2E2")

        # Verify discounted price cell (row 5, Col B) is light-green fill + dark-green bold font
        price_r5 = ws.cell(row=5, column=2)
        assert price_r5.fill.start_color.rgb.endswith("DCFCE7")
        assert price_r5.font.color.rgb.endswith("166534")
        assert price_r5.font.bold is True

        # Non-discounted price cell (row 4, Col B) has no green fill
        assert ws.cell(row=4, column=2).fill.fill_type is None

        # Verify RichText on row 5 Col P: primary block 10pt bold, action hint 8pt non-bold
        rt_val = ws.cell(row=5, column=16).value
        assert isinstance(rt_val, CellRichText)
        assert len(rt_val) == 2
        assert rt_val[0].font.b is True
        assert rt_val[0].font.sz == 10.0
        assert rt_val[1].text == "- Salva per chiudere"
        assert rt_val[1].font.b is False
        assert rt_val[1].font.sz == 8.0
        assert "Ctrl+S" not in str(rt_val)

        # Unrelated row 10 custom fill is untouched
        assert ws.cell(row=10, column=2).fill.start_color.rgb.endswith("FFF000")
        wb_check.close()

        # 2. Close row 5 transaction (`is_discounted=False`, `col_o_phone=""`, `col_p_status=""`) -> resets fill & font!
        fs_closed = {
            "date": "2026-12-01",
            "state_hash": "h_styles_2",
            "rows": [
                {
                    "excel_row_index": 5,
                    "excel_file_column": 0,
                    "starting_price": 100.0,
                    "selling_price": 90.0,
                    "is_exchange": False,
                    "col_o_phone": "",
                    "col_p_status": "",
                    "col_p_action_hint": "",
                    "status_style": None,
                    "is_discounted": False,
                }
            ],
        }
        assert apply_full_state_to_excel(excel_file, fs_closed, known_row_indices={5}) is True

        wb_after = openpyxl.load_workbook(str(excel_file))
        ws_after = wb_after.active
        assert ws_after.cell(row=5, column=2).value == 90.0
        assert ws_after.cell(row=5, column=2).fill.fill_type is None
        assert bool(ws_after.cell(row=5, column=2).font.bold) is False
        assert ws_after.cell(row=5, column=15).value is None
        assert ws_after.cell(row=5, column=16).value is None
        assert ws_after.cell(row=5, column=16).fill.fill_type is None
        wb_after.close()

    def test_windows_com_bgr_colors_and_utf16_surrogate_emoji_rich_text(
        self, tmp_path, monkeypatch
    ):
        import types
        from scripts.excel_agent.ltdb_forwarder import (
            XL_COLOR_INDEX_AUTOMATIC,
            XL_COLOR_INDEX_NONE,
            _rgb_to_com_bgr,
            _utf16_len,
            apply_full_state_to_excel,
        )

        # Surrogate pair emoji 🎁 (U+1F381) is 2 UTF-16 code units in Windows COM BSTR!
        assert _utf16_len("🎁 A") == 4
        assert _rgb_to_com_bgr((220, 252, 231)) == 220 + (252 << 8) + (231 << 16)

        excel_file = tmp_path / "com_styles.xlsx"
        openpyxl.Workbook().save(str(excel_file))

        class FakeFont:
            def __init__(self):
                self.Color = 0
                self.ColorIndex = XL_COLOR_INDEX_AUTOMATIC
                self.Bold = False
                self.Size = 11

        class FakeInterior:
            def __init__(self):
                self._color = 0
                self.ColorIndex = XL_COLOR_INDEX_NONE

            @property
            def Color(self):
                return self._color

            @Color.setter
            def Color(self, val):
                self._color = val
                self.ColorIndex = 0

        class FakeCharacters:
            def __init__(self, start, length):
                self.start = start
                self.length = length
                self.Font = FakeFont()

        cells_store = {}

        class StyledComCell:
            def __init__(self):
                self.Value = None
                self.Interior = FakeInterior()
                self.Font = FakeFont()
                self.sub_chars = []

            def Characters(self, start, length):
                ch = FakeCharacters(start, length)
                self.sub_chars.append(ch)
                return ch

        class FakeSheet:
            def Cells(self, r, c):
                return cells_store.setdefault((r, c), StyledComCell())

        class FakeWb:
            FullName = str(excel_file.resolve())
            Name = excel_file.name
            _first_sheet = FakeSheet()
            ActiveSheet = _first_sheet
            saved = 0

            def Worksheets(self, idx):
                assert idx == 1
                return self._first_sheet

            def Save(self):
                self.saved += 1

        wb_inst = FakeWb()

        class FakeApp:
            Workbooks = [wb_inst]

        win32_mod = types.ModuleType("win32com")
        win32_client = types.ModuleType("win32com.client")
        win32_client.GetActiveObject = lambda _: FakeApp()
        win32_mod.client = win32_client
        monkeypatch.setitem(sys.modules, "win32com", win32_mod)
        monkeypatch.setitem(sys.modules, "win32com.client", win32_client)

        prefix_str = "🎁 G. Verdi - 10% sconto (-€ 10.00) - 20 pt "
        hint_str = "- Salva per chiudere"
        full_p = prefix_str + hint_str

        fs_disc = {
            "date": "2026-12-01",
            "state_hash": "com_1",
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 100.0,
                    "selling_price": 90.0,
                    "is_exchange": False,
                    "col_o_phone": "3401234567",
                    "col_p_status": full_p,
                    "col_p_action_hint": hint_str,
                    "status_style": "discounted",
                    "is_discounted": True,
                }
            ],
        }
        assert apply_full_state_to_excel(
            excel_file, fs_disc, known_row_indices={2}, target_os="windows"
        ) is True

        price_cell = cells_store[(2, 2)]
        assert price_cell.Interior.Color == _rgb_to_com_bgr((220, 252, 231))
        assert price_cell.Font.Color == _rgb_to_com_bgr((22, 101, 52))
        assert price_cell.Font.Bold is True

        status_cell = cells_store[(2, 16)]
        assert status_cell.Interior.Color == _rgb_to_com_bgr((220, 252, 231))
        assert len(status_cell.sub_chars) == 1
        sub = status_cell.sub_chars[0]
        # Verify exact UTF-16 offset accounting for 🎁 surrogate pair!
        assert sub.start == _utf16_len(prefix_str) + 1
        assert sub.length == _utf16_len(hint_str)
        assert sub.Font.Size == 8
        assert sub.Font.Bold is False

        # Close transaction via COM -> resets price cell & status cell ColorIndex to xlNone (-4142)
        fs_close = {
            "date": "2026-12-01",
            "state_hash": "com_2",
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 100.0,
                    "selling_price": 90.0,
                    "is_exchange": False,
                    "col_o_phone": "",
                    "col_p_status": "",
                    "status_style": None,
                    "is_discounted": False,
                }
            ],
        }
        assert apply_full_state_to_excel(
            excel_file, fs_close, known_row_indices={2}, target_os="windows"
        ) is True
        assert price_cell.Interior.ColorIndex == XL_COLOR_INDEX_NONE
        assert price_cell.Font.ColorIndex == XL_COLOR_INDEX_AUTOMATIC
        assert price_cell.Font.Bold is False
        assert status_cell.Value is None
        assert status_cell.Interior.ColorIndex == XL_COLOR_INDEX_NONE


class TestIteration2CustomerUnlinkAndAntiDesync:
    """Verifies TM-09 open-tx customer unlink (with discount rollback) and closed-tx anti-desync."""

    def test_unlink_confirmed_discounted_open_tx_restores_prices_and_voucher(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust = _create_customer(db_session, "3405550001", "Giulia", "Verdi", initial_points=600)
        client.post(f"/api/v1/customers/{cust.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})

        # 1st & 2nd Save -> confirm open transaction
        row_in = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 100.0, "phone_number": "3405550001"}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": row_in})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": row_in})

        # Redeem 5% discount -> selling_price becomes 95.00, voucher linked
        tap = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert tap.json()["action"] == "discount_redeemed"
        hb_disc = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": []})
        disc_hash = hb_disc.json()["full_state"]["state_hash"]
        assert hb_disc.json()["full_state"]["rows"][0]["is_discounted"] is True
        assert Decimal(str(hb_disc.json()["full_state"]["rows"][0]["selling_price"])) == Decimal("95.00")

        # Cashier clears Col O on Excel (sending discounted 95.00 + phone_number=None + applied_state_hash=disc_hash)
        res_unlink = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-12-01",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 100.0,
                        "selling_price": 95.0,
                        "phone_number": None,
                    }
                ],
                "agent_status": {"applied_state_hash": disc_hash},
            },
        )
        assert res_unlink.status_code == 200
        body = res_unlink.json()
        assert body["has_active_transaction"] is False
        assert body["full_state"] is not None
        unlinked_row = body["full_state"]["rows"][0]
        assert Decimal(str(unlinked_row["selling_price"])) == Decimal("100.00")
        assert unlinked_row["col_o_phone"] == ""
        assert unlinked_row["col_p_status"] == ""
        assert unlinked_row["is_discounted"] is False

        # Open transaction is deleted and customer's voucher is back to AVAILABLE!
        assert db_session.query(Transaction).filter(Transaction.customer_id == cust.id).count() == 0
        voucher = (
            db_session.query(CustomerDiscount)
            .filter(
                CustomerDiscount.customer_id == cust.id,
                CustomerDiscount.discount_rule_code == "TIER_500_5PCT",
            )
            .one()
        )
        assert voucher.status == CustomerDiscountStatus.AVAILABLE
        assert voucher.transaction_id is None

    def test_partial_unlink_on_multirow_discounted_open_tx_keeps_remaining_row_open_and_recalculates(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust = _create_customer(db_session, "3405550002", "Marco", "Neri", initial_points=600)
        client.post(f"/api/v1/customers/{cust.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})

        rows_in = [
            {"excel_row_index": 2, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 100.0, "phone_number": "3405550002"},
            {"excel_row_index": 3, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 100.0, "phone_number": "3405550002"},
        ]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": rows_in})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": rows_in})
        client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )

        # Forwarder sends both rows (since row 3 was in pending_rows), with Col O cleared ONLY on row 2
        res_partial = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-12-01",
                "rows": [
                    {"excel_row_index": 2, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 95.0, "phone_number": None},
                    {"excel_row_index": 3, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 95.0, "phone_number": "3405550002"},
                ],
            },
        )
        assert res_partial.status_code == 200
        data = res_partial.json()
        assert data["has_active_transaction"] is True
        rmap = {r["excel_row_index"]: r for r in data["full_state"]["rows"]}

        # Row 2 is detached at full price 100.00
        assert Decimal(str(rmap[2]["selling_price"])) == Decimal("100.00")
        assert rmap[2]["col_o_phone"] == ""
        assert rmap[2]["is_discounted"] is False

        # Row 3 stays OPEN (not accidentally closed!) with 5% discount (-€ 5.00 -> 95.00)
        assert Decimal(str(rmap[3]["selling_price"])) == Decimal("95.00")
        assert rmap[3]["col_o_phone"] == "3405550002"
        assert rmap[3]["is_discounted"] is True
        assert "(-€ 5.00)" in rmap[3]["col_p_status"]

        tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
        assert tx.closed_at is None

    def test_anti_desync_force_emits_full_state_on_closed_tx_and_locked_overwrite_even_when_hash_matches(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust = _create_customer(db_session, "3405550003", "Paolo", "Verdi", initial_points=100)

        row_in = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 50.0, "selling_price": 50.0, "phone_number": "3405550003"}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": row_in})
        r_conf = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": row_in})
        conf_hash = r_conf.json()["full_state"]["state_hash"]

        # 1. Direct overwrite with invalid/other phone while applied_state_hash == conf_hash -> MUST emit full_state!
        r_mismatch = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-12-01",
                "rows": [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 50.0, "selling_price": 50.0, "phone_number": "3409999999"}],
                "agent_status": {"applied_state_hash": conf_hash},
            },
        )
        assert r_mismatch.json()["full_state"] is not None
        assert r_mismatch.json()["full_state"]["rows"][0]["col_o_phone"] == "3405550003"

        # 2. Close the transaction manually (3rd Save) -> get closed state_hash
        r_close = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": row_in})
        closed_hash = r_close.json()["full_state"]["state_hash"]
        tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
        assert tx.closed_at is not None

        # 3. Cashier types a phone number on the ALREADY CLOSED row -> closed tx stays intact AND full_state wipes Col O!
        r_closed_edit = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-12-01",
                "rows": [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 50.0, "selling_price": 50.0, "phone_number": "3405550003"}],
                "agent_status": {"applied_state_hash": closed_hash},
            },
        )
        assert r_closed_edit.json()["full_state"] is not None
        assert r_closed_edit.json()["full_state"]["rows"][0]["col_o_phone"] == ""
        db_session.refresh(tx)
        assert tx.customer_id == cust.id
        assert tx.closed_at is not None


class TestIteration2LogAuditOptimizations:
    """Verifies fast COM Edit Mode retry + deferred recovery, async post-purchase WhatsApp, empty poll suppression, and NEW_TRANSACTION close_reason."""

    def test_com_edit_mode_fast_retry_rate_limited_logging_and_deferred_recovery(
        self, tmp_path, monkeypatch
    ):
        import types

        excel_file = tmp_path / "com_busy.xlsx"
        wb = openpyxl.Workbook()
        wb.active.cell(row=2, column=1, value=50.0)
        wb.active.cell(row=2, column=2, value=50.0)
        wb.save(str(excel_file))
        wb.close()

        local_cfg = {
            "target_os": "windows",
            "control_polling_interval_seconds": 5.0,
            "fallback_config": {
                "excel_file_path": str(excel_file),
                "excel_code_column": "N",
                "excel_phone_column": "O",
                "excel_status_column": "P",
                "start_row": 2,
                "excel_polling_interval": 5,
                "retention_days": 30,
            },
        }
        (tmp_path / "config.json").write_text(json.dumps(local_cfg), encoding="utf-8")
        runtime_cfg = dict(local_cfg["fallback_config"])
        logger = setup_logging(tmp_path)
        agent_state = create_agent_state()

        state = {"in_edit_mode": True, "com_calls": 0, "cells": {}}

        class BusyOrOkCell:
            def __init__(self, r, c):
                self.r = r
                self.c = c

            @property
            def Value(self):
                return state["cells"].get((self.r, self.c))

            @Value.setter
            def Value(self, v):
                state["cells"][(self.r, self.c)] = v

        class FakeSheet:
            def Cells(self, r, c):
                return BusyOrOkCell(r, c)

        class FakeWb:
            FullName = str(excel_file.resolve())
            Name = excel_file.name
            _first_sheet = FakeSheet()
            ActiveSheet = _first_sheet

            def Worksheets(self, idx):
                assert idx == 1
                return self._first_sheet

            def Save(self):
                pass

        class FakeApp:
            Workbooks = [FakeWb()]

        def fake_get_active(_):
            state["com_calls"] += 1
            if state["in_edit_mode"]:
                raise RuntimeError("Excel in Edit Mode")
            return FakeApp()

        win32_mod = types.ModuleType("win32com")
        win32_client = types.ModuleType("win32com.client")
        win32_client.GetActiveObject = fake_get_active
        win32_mod.client = win32_client
        monkeypatch.setitem(sys.modules, "win32com", win32_mod)
        monkeypatch.setitem(sys.modules, "win32com.client", win32_client)

        def mock_push_fn(**kwargs):
            if kwargs.get("out_full_state") is not None:
                kwargs["out_full_state"].update(
                    {
                        "date": date.today().isoformat(),
                        "state_hash": "h_deferred_1",
                        "rows": [
                            {
                                "excel_row_index": 2,
                                "excel_file_column": 0,
                                "starting_price": 50.0,
                                "selling_price": 45.0,
                                "is_exchange": False,
                                "col_o_phone": "3401234567",
                                "col_p_status": "🎁 Test - Salva per chiudere",
                            }
                        ],
                    }
                )
            return [2]

        with patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb", side_effect=mock_push_fn) as m_push, patch(
            "scripts.excel_agent.ltdb_forwarder.time.sleep"
        ):
            # Tick 1: Excel is in Edit Mode -> max 2 COM attempts (NOT 10!), stores deferred_full_state
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert state["com_calls"] == 2
            assert agent_state["deferred_full_state"] is not None
            assert agent_state["applied_state_hash"] is None
            assert m_push.call_count == 1

            # Sync mtime so Timer 1 doesn't re-push; Tick 2 while cashier exits Edit Mode -> applies deferred_full_state with 0 HTTP calls!
            agent_state["last_seen_mtime"] = get_file_mtime(excel_file)
            agent_state["active_excel_path"] = str(excel_file)
            state["in_edit_mode"] = False
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert m_push.call_count == 1
            assert agent_state["deferred_full_state"] is None
            assert agent_state["applied_state_hash"] == "h_deferred_1"
            assert state["cells"][(2, 2)] == 45.0

    def test_empty_unreadable_heartbeat_suppression_new_tx_close_reason_and_async_summary(
        self, db_session: Session, monkeypatch
    ):
        from src.services import transaction_window_service

        client = TestClient(app)

        # 1. Unreadable file + empty DB + null applied_state_hash -> suppresses redundant empty full_state!
        hb_unreadable = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-12-01",
                "rows": [],
                "agent_status": {"file_readable": False, "applied_state_hash": None},
            },
        )
        assert hb_unreadable.status_code == 200
        assert hb_unreadable.json()["full_state"] is None

        # 2. Open confirmed tx on row 2 + new anonymous row 3 in same batch -> close_reason is NEW_TRANSACTION!
        cust = _create_customer(db_session, "3408880001", "Laura", "Bianchi", initial_points=20)
        r2 = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 40.0, "selling_price": 40.0, "phone_number": "3408880001"}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": r2})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-12-01", "rows": r2})

        class _NoCloseSessionProxy:
            def __getattr__(self, name):
                if name == "close":
                    return lambda: None
                return getattr(db_session, name)

        monkeypatch.setattr(
            transaction_window_service, "_window_session_factory", lambda: _NoCloseSessionProxy()
        )

        # Push unchanged confirmed row 2 together with brand-new anonymous row 3
        res_new_sale = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-12-01",
                "rows": [
                    {"excel_row_index": 2, "excel_file_column": 0, "starting_price": 40.0, "selling_price": 40.0, "phone_number": "3408880001"},
                    {"excel_row_index": 3, "excel_file_column": 0, "starting_price": 25.0, "selling_price": 25.0, "phone_number": None},
                ],
            },
        )
        assert res_new_sale.status_code == 200

        # Wait briefly for daemon thread to record post_purchase_notified_at
        for _ in range(20):
            tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
            db_session.refresh(tx)
            if tx.post_purchase_notified_at is not None:
                break
            time.sleep(0.02)

        tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
        assert tx.closed_at is not None
        assert tx.close_reason == "NEW_TRANSACTION"
        assert tx.post_purchase_notified_at is not None
