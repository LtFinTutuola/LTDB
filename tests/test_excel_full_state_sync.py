"""
tests/test_excel_full_state_sync.py
-----------------------------------
Tests for declarative `full_state` synchronization (`D1`), `applied_state_hash`
convergence, `LTDB_UI` progressive row indexing, and collision resolution
(`reconcile_ui_rows_on_ingest`, `MT-19`) when physical Excel rows collide with
unsynced Web UI rows.
"""
from datetime import date

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from src.main import app
from src.models.crm import Customer, CustomerStatus
from src.models.excel_sales import ExcelSale, ExcelSaleOrigin
from src.services.transaction_window_service import cancel_all_window_timers
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _clean_state():
    mock_whatsapp_provider.clear_outbox()
    cancel_all_window_timers()
    yield
    cancel_all_window_timers()
    mock_whatsapp_provider.clear_outbox()


class TestExcelFullStateAndUiCollisionResolution:
    """Verifies MT-18 & MT-19: UI rows sync to Excel via full_state and shift cleanly on index collision."""

    def test_ltdb_ui_row_synced_via_applied_state_hash_and_collision_shifts_unsynced_ui_rows(
        self, db_session: Session
    ):
        client = TestClient(app)
        target_day = "2026-11-27"

        cust = Customer(
            phone_number="3809991122",
            first_name="Paolo",
            last_name="Rossi",
            birth_date=date(1985, 3, 10),
            address="Via Carducci 1, Trieste",
            status=CustomerStatus.ACTIVE,
        )
        db_session.add(cust)
        db_session.commit()

        # 1. Existing physical Excel row at index 10
        r10 = [
            {
                "excel_row_index": 10,
                "excel_file_column": 0,
                "starting_price": 50.0,
                "selling_price": 50.0,
                "raw_article_code": "EX-10",
            }
        ]
        res_ex = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": target_day, "rows": r10},
        )
        assert res_ex.status_code == 200
        initial_hash = res_ex.json()["full_state"]["state_hash"]

        # 2. Operator creates a 2-item transaction from LTDB UI (/vendite '+' row) -> gets indices 11 and 12 (excel_synced = False)
        ui_tx_res = client.post(
            "/api/v1/transactions",
            json={
                "date": target_day,
                "customer_id": cust.id,
                "items": [
                    {
                        "starting_price": 100.0,
                        "selling_price": 90.0,
                        "excel_file_column": 1,
                        "is_exchange": False,
                        "raw_article_code": "UI-A",
                    },
                    {
                        "starting_price": 40.0,
                        "selling_price": 40.0,
                        "excel_file_column": 2,
                        "is_exchange": False,
                        "raw_article_code": "UI-B",
                    },
                ],
            },
        )
        assert ui_tx_res.status_code == 201
        ui_items = ui_tx_res.json()["items"]
        assert [it["excel_row_index"] for it in ui_items] == [11, 12]

        ui_sales_before = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.origin == ExcelSaleOrigin.LTDB_UI)
            .order_by(ExcelSale.excel_row_index.asc())
            .all()
        )
        assert all(s.excel_synced is False for s in ui_sales_before)

        # 3. BEFORE the forwarder applies full_state, the cashier types a DIFFERENT physical sale on row 11 in Excel and presses Ctrl+S!
        colliding_excel_row = [
            {
                "excel_row_index": 11,
                "excel_file_column": 0,
                "starting_price": 220.0,
                "selling_price": 200.0,
                "raw_article_code": "PHYSICAL-11",
            }
        ]
        res_collision = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_day,
                "rows": colliding_excel_row,
                "agent_status": {"applied_state_hash": initial_hash},
            },
        )
        assert res_collision.status_code == 200
        reconciled_fs = res_collision.json()["full_state"]
        assert reconciled_fs is not None

        # Physical Excel row kept index 11, and unsynced LTDB_UI rows shifted contiguously to 12 and 13!
        by_idx = {r["excel_row_index"]: r for r in reconciled_fs["rows"]}
        assert sorted(by_idx.keys()) == [10, 11, 12, 13]
        assert by_idx[10]["raw_article_code"] == "EX-10"
        assert by_idx[11]["raw_article_code"] == "PHYSICAL-11"
        assert by_idx[11]["selling_price"] == 200.0
        # One-way Article sync: LTDB_UI rows never transmit raw_article_code back to Excel
        assert by_idx[12]["raw_article_code"] is None
        assert by_idx[12]["col_o_phone"] == "3809991122"
        assert by_idx[13]["raw_article_code"] is None
        assert by_idx[13]["col_o_phone"] == "3809991122"

        # 4. Forwarder writes reconciled_fs to Excel and reports applied_state_hash on next poll:
        # LTDB returns full_state = None and marks LTDB_UI rows as excel_synced = True!
        res_ack = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_day,
                "rows": [],
                "agent_status": {"applied_state_hash": reconciled_fs["state_hash"]},
            },
        )
        assert res_ack.status_code == 200
        assert res_ack.json()["full_state"] is None

        db_session.expire_all()
        ui_sales_after = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.origin == ExcelSaleOrigin.LTDB_UI)
            .all()
        )
        assert all(s.excel_synced is True for s in ui_sales_after)

        # 5. Operator clicks "Chiudi transazione" in UI -> window closes, Col O & Col P become "" in full_state
        close_res = client.post(f"/api/v1/transactions/{ui_tx_res.json()['id']}/close")
        assert close_res.status_code == 200
        assert close_res.json()["window_open"] is False
        assert close_res.json()["close_reason"] == "MANUAL"

        res_after_close = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_day,
                "rows": [],
                "agent_status": {"applied_state_hash": reconciled_fs["state_hash"]},
            },
        )
        closed_fs = res_after_close.json()["full_state"]
        assert closed_fs is not None
        closed_by_idx = {r["excel_row_index"]: r for r in closed_fs["rows"]}
        assert closed_by_idx[12]["col_o_phone"] == ""
        assert closed_by_idx[12]["col_p_status"] == ""
        assert closed_by_idx[13]["col_o_phone"] == ""
        assert closed_by_idx[13]["col_p_status"] == ""
