"""
tests/test_customer_discounts_and_window.py
-------------------------------------------
Comprehensive automated test suite covering:
- `customer_discounts` lifecycle (`AVAILABLE`, `UNAVAILABLE`, `REDEEMED`), idempotency, top-3 cap,
  near-miss message when 0 tiers are unlocked, and automatic balance re-evaluation.
- Percentage discounts with fixed cap (`max_discount_amount`), max 1 discount per transaction,
  open-window price edit automatic recalculation (Option A), and cart `<= 0` release (`Q5`).
- Transaction redemption windows (`AUTO_TIMER` background `threading.Timer`, `NEW_TRANSACTION`
  closure on new customer or anonymous Excel row, `MANUAL` UI window + explicit `/close`,
  `IDENTIFICATION_PENDING` expiration `Q3`, invalid-phone GDPR cleanup `Q8`, post-closure
  same-day purchase `Q6`, and `consent_marketing = False` summary delivery `Q2`).
- Webhook `wamid` deduplication, bare-`39` phone normalization (`D3`), and guaranteed `200 OK`
  on business errors (`D4`).
"""
from datetime import date, datetime
from decimal import Decimal
import hashlib
import hmac
import json
import time

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from src.core.config import settings
from src.main import app
from src.models.crm import (
    Customer,
    CustomerDiscount,
    CustomerDiscountStatus,
    CustomerStatus,
    LoyaltyLedgerReason,
    LoyaltyPointLedger,
    Transaction,
)
from src.models.excel_sales import ExcelSale
from src.services.customer_onboarding_service import normalize_phone_number
from src.services import transaction_window_service
from src.services.transaction_window_service import (
    cancel_all_window_timers,
    close_transaction,
    schedule_invalid_phone_row_cleanup_timer,
    schedule_pending_identification_timer,
    schedule_transaction_window_timer,
)
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _clean_timers_and_outbox():
    mock_whatsapp_provider.clear_outbox()
    cancel_all_window_timers()
    yield
    cancel_all_window_timers()
    mock_whatsapp_provider.clear_outbox()


def _make_customer(
    db: Session,
    phone: str,
    points: int = 0,
    first_name: str = "Mario",
    last_name: str = "Rossi",
    consent_marketing: bool = True,
) -> Customer:
    now = datetime(2026, 11, 27, 10, 0, 0)
    cust = Customer(
        phone_number=phone,
        first_name=first_name,
        last_name=last_name,
        birth_date=date(1985, 5, 10),
        address="Via Mazzini 1, Trieste",
        status=CustomerStatus.ACTIVE,
        terms_accepted_at=now,
        consent_marketing=consent_marketing,
        consent_profiling=False,
        consent_updated_at=now,
        retention_expires_at=datetime(2031, 11, 27, 10, 0, 0),
    )
    db.add(cust)
    db.flush()
    if points != 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=cust.id,
                transaction_id=None,
                points_delta=points,
                reason=LoyaltyLedgerReason.ADMIN_ADJUSTMENT,
                created_at=now,
            )
        )
    db.commit()
    db.refresh(cust)
    return cust


class TestCustomerDiscountsPreActivationAndLifecycle:
    """Tests MT-06..MT-09, MT-11, MT-13..MT-16, MT-17, MT-20."""

    def test_phone_normalization_unifies_meta_wa_id_and_national_formats(self):
        expected = "3801464068"
        assert normalize_phone_number("3801464068") == expected
        assert normalize_phone_number("+39 380 146 4068") == expected
        assert normalize_phone_number("0039-380.146.4068") == expected
        assert normalize_phone_number("393801464068") == expected

    def test_show_discounts_zero_unlocked_sends_near_miss_without_db_records(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust = _make_customer(db_session, "3801464001", points=320)

        res = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        assert res.status_code == 200
        assert res.json()["action"] == "near_miss"
        assert db_session.query(CustomerDiscount).count() == 0

        last_msg = mock_whatsapp_provider.outbox[-1]
        assert last_msg["template_key"] == "discount_near_miss"
        assert "180" in last_msg["payload"]["text"]["body"]

    def test_show_discounts_idempotency_top3_cap_and_automatic_reevaluation(
        self, db_session: Session, monkeypatch
    ):
        client = TestClient(app)
        monkeypatch.setattr(
            settings,
            "LOYALTY_REDEMPTION_TIERS",
            [
                {"code": "T100", "points_required": 100, "discount_type": "PERCENTAGE", "discount_value": 2.0, "max_discount_amount": 10.0, "label": "Sconto 2% — 100 pt", "button_label": "Sconto 2%", "active": True},
                {"code": "T300", "points_required": 300, "discount_type": "PERCENTAGE", "discount_value": 4.0, "max_discount_amount": 15.0, "label": "Sconto 4% — 300 pt", "button_label": "Sconto 4%", "active": True},
                {"code": "T500", "points_required": 500, "discount_type": "PERCENTAGE", "discount_value": 5.0, "max_discount_amount": 25.0, "label": "Sconto 5% — 500 pt", "button_label": "Sconto 5%", "active": True},
                {"code": "T1000", "points_required": 1000, "discount_type": "PERCENTAGE", "discount_value": 10.0, "max_discount_amount": 50.0, "label": "Sconto 10% — 1000 pt", "button_label": "Sconto 10%", "active": True},
            ],
        )
        cust = _make_customer(db_session, "3801464002", points=1100)

        # Tap 1 & Tap 2: idempotent creation of top 3 tiers (T1000, T500, T300), points NOT deducted
        res1 = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        res2 = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        assert res1.status_code == 200 and res2.status_code == 200

        records = (
            db_session.query(CustomerDiscount)
            .filter(CustomerDiscount.customer_id == cust.id)
            .all()
        )
        assert len(records) == 3
        assert {r.discount_rule_code for r in records} == {"T1000", "T500", "T300"}
        assert client.get(f"/api/v1/customers/{cust.id}").json()["points_balance"] == 1100

        # Deduct -700 points manually -> balance becomes 400 -> T1000 and T500 become UNAVAILABLE, T300 stays AVAILABLE
        client.post(
            f"/api/v1/customers/{cust.id}/points-adjustment",
            json={"points_delta": -700},
        )
        detail_after_drop = client.get(f"/api/v1/customers/{cust.id}").json()
        by_code = {d["discount_rule_code"]: d["status"] for d in detail_after_drop["discounts"]}
        assert by_code == {"T1000": "UNAVAILABLE", "T500": "UNAVAILABLE", "T300": "AVAILABLE"}

        # Credit +200 points -> balance becomes 600 -> T500 automatically recovers to AVAILABLE!
        client.post(
            f"/api/v1/customers/{cust.id}/points-adjustment",
            json={"points_delta": 200},
        )
        detail_recovered = client.get(f"/api/v1/customers/{cust.id}").json()
        by_code_rec = {d["discount_rule_code"]: d["status"] for d in detail_recovered["discounts"]}
        assert by_code_rec == {"T1000": "UNAVAILABLE", "T500": "AVAILABLE", "T300": "AVAILABLE"}

    def test_percentage_cap_max_discount_and_blocking_errors(self, db_session: Session):
        client = TestClient(app)
        cust = _make_customer(db_session, "3801464003", points=1600)

        client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )

        # 1. Tap redeem with NO open window -> outside_window, discount stays AVAILABLE
        no_win = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_1000_10PCT"},
        )
        assert no_win.json()["action"] == "outside_window"

        # 2. Open UI transaction of 800.00 EUR -> redeem TIER_1000_10PCT (10% = 80 EUR, capped at 50.00 EUR!)
        tx_res = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-27",
                "customer_id": cust.id,
                "items": [
                    {
                        "starting_price": 800.00,
                        "selling_price": 800.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        tx_id = tx_res.json()["id"]

        ok_tap = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_1000_10PCT"},
        )
        assert ok_tap.json()["action"] == "discount_redeemed"

        tx_detail = client.get(f"/api/v1/transactions/{tx_id}").json()
        assert Decimal(tx_detail["loyalty_discount_amount"]) == Decimal("50.00")
        assert Decimal(tx_detail["net_payable"]) == Decimal("750.00")

        # 3. Attempting a second discount on the same open transaction -> tx_already_discounted
        second_tap = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert second_tap.json()["action"] == "tx_already_discounted"

        # 4. Close transaction, open a new one, and try re-using the REDEEMED TIER_1000_10PCT -> already_redeemed
        client.post(f"/api/v1/transactions/{tx_id}/close")
        tx2_res = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-27",
                "customer_id": cust.id,
                "items": [{"starting_price": 100.0, "selling_price": 100.0, "excel_file_column": 0, "is_exchange": False}],
            },
        )
        assert tx2_res.status_code == 201
        reused_tap = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_1000_10PCT"},
        )
        assert reused_tap.json()["action"] == "already_redeemed"

    def test_webhook_wamid_deduplication_and_always_200_on_business_errors(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust = _make_customer(db_session, "3801464004", points=600)

        sim = mock_whatsapp_provider.simulate_tap(
            phone_number=cust.phone_number,
            button_payload="SHOW_DISCOUNTS",
            wamid="wamid.dedupe.test.1",
        )
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sim["signature"]}

        r1 = client.post("/api/v1/webhooks/whatsapp", content=sim["raw_body"], headers=headers)
        assert r1.status_code == 200
        assert r1.json()["processed_events"] == 1
        assert r1.json()["duplicate_events"] == 0
        outbox_len_after_1 = len(mock_whatsapp_provider.outbox)

        # Replay exact same wamid -> 200 OK, duplicate_events == 1, no duplicate WhatsApp message sent!
        r2 = client.post("/api/v1/webhooks/whatsapp", content=sim["raw_body"], headers=headers)
        assert r2.status_code == 200
        assert r2.json()["processed_events"] == 0
        assert r2.json()["duplicate_events"] == 1
        assert len(mock_whatsapp_provider.outbox) == outbox_len_after_1

        # Unknown phone number or malformed JSON with valid HMAC -> still 200 OK (no Meta retry storm!)
        bad_bytes = b'{"not_json": '
        bad_sig = "sha256=" + hmac.new(
            settings.WHATSAPP_WEBHOOK_SECRET.encode("utf-8"), bad_bytes, hashlib.sha256
        ).hexdigest()
        r_bad = client.post(
            "/api/v1/webhooks/whatsapp",
            content=bad_bytes,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": bad_sig},
        )
        assert r_bad.status_code == 200


class TestTransactionWindowsAndClosureTriggers:
    """Tests MT-02..MT-04, MT-18, MT-21..MT-25."""

    def test_auto_close_when_new_excel_transaction_starts_with_other_customer_or_anonymous(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust_a = _make_customer(db_session, "3801464010", points=100, consent_marketing=False)
        cust_b = _make_customer(db_session, "3801464011", points=100)

        # Open confirmed Excel transaction for Cust A (consent_marketing=False, Q2)
        row_a = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 80.0, "selling_price": 80.0, "phone_number": cust_a.phone_number}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": row_a})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": row_a})

        tx_a = db_session.query(Transaction).filter(Transaction.customer_id == cust_a.id).one()
        assert tx_a.closed_at is None

        # 1. New Excel row for Cust B -> immediately closes tx_a (NEW_TRANSACTION) AND sends summary despite consent_marketing=False!
        row_b = [{"excel_row_index": 3, "excel_file_column": 0, "starting_price": 50.0, "selling_price": 50.0, "phone_number": cust_b.phone_number}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": row_b})

        db_session.refresh(tx_a)
        assert tx_a.closed_at is not None
        assert tx_a.close_reason == "NEW_TRANSACTION"
        summaries = [
            m for m in mock_whatsapp_provider.outbox if m.get("template_key") == "post_purchase_summary"
        ]
        assert len(summaries) == 1
        assert summaries[0]["phone_number"] == cust_a.phone_number

        # Confirm Cust B's transaction, then add an ANONYMOUS row 4 (no phone) -> immediately closes Cust B!
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": row_b})
        tx_b = db_session.query(Transaction).filter(Transaction.customer_id == cust_b.id).one()
        assert tx_b.closed_at is None

        row_anon = [{"excel_row_index": 4, "excel_file_column": 0, "starting_price": 30.0, "selling_price": 30.0}]
        res_anon = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": row_anon})
        assert res_anon.status_code == 200

        db_session.refresh(tx_b)
        assert tx_b.closed_at is not None
        assert tx_b.close_reason == "NEW_TRANSACTION"

        # Verify full_state wiped Col O and Col P on both closed rows 2 and 3!
        fs_map = {r["excel_row_index"]: r for r in res_anon.json()["full_state"]["rows"]}
        assert fs_map[2]["col_o_phone"] == "" and fs_map[2]["col_p_status"] == ""
        assert fs_map[3]["col_o_phone"] == "" and fs_map[3]["col_p_status"] == ""

        # Q6 / MT-23: Cust A returns later the same day on row 5 -> creates a SECOND distinct Transaction!
        row_a_again = [{"excel_row_index": 5, "excel_file_column": 0, "starting_price": 40.0, "selling_price": 40.0, "phone_number": cust_a.phone_number}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": row_a_again})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": row_a_again})
        all_tx_a = db_session.query(Transaction).filter(Transaction.customer_id == cust_a.id).all()
        assert len(all_tx_a) == 2

    def test_background_timer_callbacks_for_timeout_pending_expiration_and_invalid_phone(
        self, db_session: Session, monkeypatch
    ):
        # Point background timer session factory to a non-closing wrapper over db_session
        class _SharedSessionProxy:
            def __getattr__(self, name):
                if name == "close":
                    return lambda: None
                return getattr(db_session, name)

        monkeypatch.setattr(
            transaction_window_service, "_window_session_factory", lambda: _SharedSessionProxy()
        )

        client = TestClient(app)
        cust = _make_customer(db_session, "3801464012", points=200)

        # 1. Unconfirmed IDENTIFICATION_PENDING (1st save only) expires via timer -> provisional tx deleted, row stays anonymous & cleaned (Q3)
        r_pend = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 60.0, "selling_price": 60.0, "phone_number": cust.phone_number}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_pend})
        pend_tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
        schedule_pending_identification_timer(str(pend_tx.id), timeout_seconds=0.06)
        time.sleep(0.18)

        db_session.expire_all()
        assert db_session.query(Transaction).filter(Transaction.customer_id == cust.id).count() == 0
        sale2 = db_session.query(ExcelSale).filter(ExcelSale.excel_row_index == 2).one()
        assert sale2.transaction_id is None
        assert sale2.pii_cleaned is True

        # 2. Invalid phone row cleanup via timer (Q8)
        r_inv = [{"excel_row_index": 3, "excel_file_column": 0, "starting_price": 25.0, "selling_price": 25.0, "phone_number": "BAD-PHONE"}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_inv})
        sale3 = db_session.query(ExcelSale).filter(ExcelSale.excel_row_index == 3).one()
        schedule_invalid_phone_row_cleanup_timer(str(sale3.id), timeout_seconds=0.06)
        time.sleep(0.18)

        db_session.expire_all()
        sale3_after = db_session.query(ExcelSale).filter(ExcelSale.excel_row_index == 3).one()
        assert sale3_after.pii_cleaned is True
        assert sale3_after.customer_phone is None

        # 3. Confirmed AUTO_TIMER window closes automatically via background timer -> sends summary & sets close_reason="TIMEOUT"
        r_conf = [{"excel_row_index": 4, "excel_file_column": 0, "starting_price": 90.0, "selling_price": 90.0, "phone_number": cust.phone_number}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_conf})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_conf})
        conf_tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).one()
        schedule_transaction_window_timer(str(conf_tx.id), delay_seconds=0.06, reason="TIMEOUT")
        time.sleep(0.18)

        db_session.expire_all()
        conf_tx_after = db_session.get(Transaction, conf_tx.id)
        assert conf_tx_after.closed_at is not None
        assert conf_tx_after.close_reason == "TIMEOUT"
        assert any(
            m.get("template_key") == "post_purchase_summary"
            for m in mock_whatsapp_provider.outbox
        )

    def test_open_window_price_edit_recalculates_percentage_and_zero_cart_releases_discount(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust = _make_customer(db_session, "3801464013", points=1200)
        client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )

        # Open Excel tx on row 2 (100 EUR), redeem 10% -> 90 EUR
        r_init = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 100.0, "phone_number": cust.phone_number}]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_init})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_init})
        client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_1000_10PCT"},
        )

        # Cashier manually changes row 2 price to 200 EUR while window is STILL OPEN (MT-24):
        # 10% automatically recalculates on 200 EUR -> 20 EUR discount -> 180.00 EUR in full_state!
        r_edited = [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 200.0, "selling_price": 200.0, "phone_number": cust.phone_number}]
        res_edit = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_edited})
        assert Decimal(str(res_edit.json()["full_state"]["rows"][0]["selling_price"])) == Decimal("180.00")

        # Cashier adds a return row 3 of -250 EUR on the same open transaction -> T_netto = 200 - 250 = -50 <= 0 (MT-25 / Q5):
        # Discount is automatically released back to AVAILABLE and row 2 restores to 200.00 EUR!
        r_ret = [{"excel_row_index": 3, "excel_file_column": 0, "starting_price": -250.0, "selling_price": -250.0, "phone_number": cust.phone_number}]
        res_ret = client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-27", "rows": r_ret})
        fs_rows = {r["excel_row_index"]: r for r in res_ret.json()["full_state"]["rows"]}
        assert Decimal(str(fs_rows[2]["selling_price"])) == Decimal("200.00")

        detail = client.get(f"/api/v1/customers/{cust.id}").json()
        disc_map = {d["discount_rule_code"]: d["status"] for d in detail["discounts"]}
        assert disc_map["TIER_1000_10PCT"] == "AVAILABLE"
