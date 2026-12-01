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
        assert fs_sub1["col_p_status"] == "✅ G. Verdi - 620 pt - Ctrl+S per chiudere"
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
        assert fs_sub2["col_p_status"] == "🎁 G. Verdi - 5% sconto (-€ 25.00) - 120 pt - Ctrl+S per chiudere"
        assert Decimal(str(fs_sub2["selling_price"])) == Decimal("975.00")

        # If negative return makes cart <= 0, discount releases and balance in Col P reverts to 620 pt!
        row_ret = [{"excel_row_index": 3, "excel_file_column": 0, "starting_price": -1100.0, "selling_price": -1100.0, "phone_number": "3401000001"}]
        res_rel = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-30", "rows": row_ret})
        rel_rows = {r["excel_row_index"]: r for r in res_rel.json()["full_state"]["rows"]}
        assert rel_rows[2]["col_p_status"] == "✅ G. Verdi - 620 pt - Ctrl+S per chiudere"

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
        assert fix_map[5]["col_p_status"] == "🎁 M. Rossi - Sconto -€ 5.00 - 50 pt - Ctrl+S per chiudere"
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
        assert hb_row["col_p_status"] == "✅ L. Neri - 0 pt - Ctrl+S per chiudere"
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
            assert wb_conf.active.cell(row=2, column=16).value == "✅ M. Polo - 90 pt - Ctrl+S per chiudere"
            wb_conf.close()

            # 3rd Ctrl+S (touch mtime without editing cells) -> MANUAL_EXCEL close + GDPR wipe + switch to IDLE (5.0s)!
            m3 = (get_file_mtime(excel_file) or time.time()) + 2.0
            os.utime(str(excel_file), (m3, m3))
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 4
            assert agent_state["has_active_transaction"] is False

            wb_closed = openpyxl.load_workbook(str(excel_file))
            assert wb_closed.active.cell(row=2, column=15).value is None
            assert wb_closed.active.cell(row=2, column=16).value is None
            wb_closed.close()

            # Simulate 1.5s elapsed in IDLE mode -> Timer 2 must NOT poll yet (< 5.0s)!
            agent_state["last_control_poll_time"] = time.time() - 1.5
            run_cycle(tmp_path, runtime_cfg, local_cfg, logger, agent_state=agent_state)
            assert len(calls) == 4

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
