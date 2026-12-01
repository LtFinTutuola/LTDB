"""
tests/test_phase4_excel_crm_phase1.py
-------------------------------------
End-to-end test suite for Excel CRM Synchronization (Part 1 — Declarative `full_state`,
2-Step Confirmation, Redemption Window, and WhatsApp Pre-Activated Discount Redemption):
- Flusso A: New phone number in Col O -> deduplicated onboarding, frozen points, and declarative
  `full_state` progression from "Richiesta inviata" to "<Initial>. <LastName> (<pts> pt)" upon activation.
- Flusso B: 2-step confirmation (`IDENTIFICATION_PENDING` -> `IDENTIFICATION_CONFIRMED`),
  120s redemption window timer + post-purchase summary template + GDPR Col O / Col P wipe on close.
- 2-Step WhatsApp Pre-Activation (`SHOW_DISCOUNTS`) & Redemption (`DISC:<code>`) on open Excel
  transactions with proportional percentage+cap spreading and negative-price return preservation.
"""
from datetime import date, datetime
from decimal import Decimal
import hashlib
import hmac
import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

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
from src.services.transaction_window_service import (
    cancel_all_window_timers,
    close_transaction,
    get_timer_version,
)
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _clean_phase4_state():
    """Ensures mock WhatsApp outbox and background window timers are clean per test."""
    mock_whatsapp_provider.clear_outbox()
    cancel_all_window_timers()
    yield
    cancel_all_window_timers()
    mock_whatsapp_provider.clear_outbox()


def _create_active_customer(
    db: Session,
    phone: str = "3401112233",
    first_name: str = "Mario",
    last_name: str = "Rossi",
    birth_date: date = date(1985, 6, 15),
    initial_points: int = 0,
) -> Customer:
    now = datetime(2026, 11, 23, 10, 0, 0)
    customer = Customer(
        phone_number=phone,
        first_name=first_name,
        last_name=last_name,
        birth_date=birth_date,
        address="Via Roma 10, Trieste",
        status=CustomerStatus.ACTIVE,
        terms_accepted_at=now,
        consent_marketing=True,
        consent_profiling=True,
        consent_updated_at=now,
        retention_expires_at=datetime(2031, 11, 23, 10, 0, 0),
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


class TestPhase4FlowAOnboardingAndDeduplication:
    """Flusso A: New phone number in Col O -> deduplicated onboarding, frozen points, declarative full_state."""

    def test_three_contiguous_rows_new_customer_deduplicates_onboarding_and_updates_full_state_on_activation(
        self, db_session: Session
    ):
        client = TestClient(app)

        res = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 60.0,
                        "selling_price": 50.0,
                        "raw_article_code": "A1",
                        "phone_number": "+39 340 8880001",
                    },
                    {
                        "excel_row_index": 3,
                        "excel_file_column": 1,
                        "starting_price": 40.0,
                        "selling_price": 40.0,
                        "raw_article_code": "A2",
                        "phone_number": "3408880001",
                    },
                    {
                        "excel_row_index": 4,
                        "excel_file_column": 2,
                        "starting_price": 30.0,
                        "selling_price": 30.0,
                        "raw_article_code": "A3",
                        "phone_number": "0039 340-888-0001",
                    },
                ],
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["confirmed_row_indexes"] == [2, 3, 4]
        fs = body["full_state"]
        assert fs is not None
        assert len(fs["rows"]) == 3
        for s_row in fs["rows"]:
            assert s_row["col_p_status"] == "📱 In attesa registrazione WhatsApp..."
            assert s_row["col_o_phone"] == "3408880001"
            assert s_row["identification_pending"] is False
            assert s_row["close_on_save"] is False

        hash_before_activation = fs["state_hash"]

        # Deduplication check: 1 Customer, 1 WhatsApp Flow message, 1 Transaction
        customers = db_session.query(Customer).filter(Customer.phone_number == "3408880001").all()
        assert len(customers) == 1
        customer = customers[0]
        assert customer.status == CustomerStatus.PENDING_ONBOARDING

        onboarding_msgs = [
            m for m in mock_whatsapp_provider.outbox if m.get("type") == "onboarding_flow"
        ]
        assert len(onboarding_msgs) == 1

        txs = db_session.query(Transaction).filter(Transaction.customer_id == customer.id).all()
        assert len(txs) == 1
        assert len(txs[0].excel_sales) == 3

        detail = client.get(f"/api/v1/customers/{customer.id}").json()
        assert detail["points_balance"] == 0

        # Customer completes onboarding via WhatsApp Flow while transaction window is open
        comp_res = client.post(
            f"/api/v1/customers/{customer.id}/mock-complete-onboarding",
            json={
                "first_name": "Laura",
                "last_name": "Bianchi",
                "birth_date": "1990-04-12",
                "address": "Via Carducci 8, Trieste",
                "terms_accepted": True,
                "consent_marketing": True,
                "consent_profiling": False,
            },
        )
        assert comp_res.status_code == 200
        assert comp_res.json()["status"] == "ACTIVE"

        # Next heartbeat with old applied_state_hash receives updated full_state ("L. Bianchi (0 pt)" while still open)
        hb_res = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [],
                "agent_status": {"applied_state_hash": hash_before_activation},
            },
        )
        assert hb_res.status_code == 200
        new_fs = hb_res.json()["full_state"]
        assert new_fs is not None
        assert new_fs["state_hash"] != hash_before_activation
        assert [(r["excel_row_index"], r["col_p_status"]) for r in new_fs["rows"]] == [
            (2, "✅ L. Bianchi - 0 pt - Ctrl+S per chiudere"),
            (3, "✅ L. Bianchi - 0 pt - Ctrl+S per chiudere"),
            (4, "✅ L. Bianchi - 0 pt - Ctrl+S per chiudere"),
        ]
        assert all(r["close_on_save"] is True for r in new_fs["rows"])

        # Once forwarder reports the new applied_state_hash, LTDB returns full_state = None
        hb_ack = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [],
                "agent_status": {"applied_state_hash": new_fs["state_hash"]},
            },
        )
        assert hb_ack.status_code == 200
        assert hb_ack.json()["full_state"] is None

    def test_invalid_phone_in_col_o_returns_warning_without_creating_customer(
        self, db_session: Session
    ):
        client = TestClient(app)
        res = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 50.0,
                        "selling_price": 50.0,
                        "phone_number": "123-ABC",
                    }
                ],
            },
        )
        assert res.status_code == 200
        fs_rows = res.json()["full_state"]["rows"]
        assert len(fs_rows) == 1
        assert fs_rows[0]["col_p_status"] == "❌ Numero non valido - Correggi tel. e premi Ctrl+S"
        assert db_session.query(Customer).count() == 0
        sale = db_session.query(ExcelSale).filter(ExcelSale.excel_row_index == 2).first()
        assert sale is not None
        assert sale.transaction_id is None


class TestPhase4FlowBTwoStepAndWindowClosure:
    """Flusso B: 2-step confirmation, 120s window timer, post-purchase summary + GDPR wipe on close."""

    def test_two_step_confirmation_opens_window_and_closure_sends_summary_and_wipes_pii(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3407770001",
            first_name="Mario",
            last_name="Rossi",
            initial_points=30,
        )

        payload = {
            "date": "2026-11-23",
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 1000.0,
                    "selling_price": 1000.0,
                    "phone_number": "3407770001",
                }
            ],
        }

        # 1st Save (Ctrl+S): IDENTIFICATION_PENDING, 0 new points credited
        res1 = client.post("/api/v1/excel-synchronization/push-batch", json=payload)
        assert res1.status_code == 200
        row1 = res1.json()["full_state"]["rows"][0]
        assert row1["col_p_status"] == "❓ M. Rossi - Ctrl+S per confermare"
        assert row1["identification_pending"] is True
        assert row1["close_on_save"] is False

        tx = db_session.query(Transaction).filter(Transaction.customer_id == customer.id).first()
        assert tx is not None
        assert tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_PENDING
        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 30

        # 2nd Save (Ctrl+S): IDENTIFICATION_CONFIRMED, window opened (points deferred until closure!)
        res2 = client.post("/api/v1/excel-synchronization/push-batch", json=payload)
        assert res2.status_code == 200
        row2 = res2.json()["full_state"]["rows"][0]
        assert row2["col_p_status"] == "✅ M. Rossi - 30 pt - Ctrl+S per chiudere"
        assert row2["col_o_phone"] == "3407770001"
        assert row2["identification_pending"] is False
        assert row2["close_on_save"] is True

        db_session.refresh(tx)
        assert tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED
        assert tx.window_opened_at is not None
        assert tx.closed_at is None
        assert get_timer_version(str(tx.id)) is not None

        # Close transaction window -> sends fixed post_purchase_summary template & wipes Col O / Col P in full_state
        closed = close_transaction(db_session, str(tx.id), reason="TIMEOUT")
        assert closed is True

        summary_msgs = [
            m for m in mock_whatsapp_provider.outbox if m.get("template_key") == "post_purchase_summary"
        ]
        assert len(summary_msgs) == 1
        assert summary_msgs[0]["points_balance"] == 1030

        hb = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": "2026-11-23", "rows": []},
        )
        closed_row = hb.json()["full_state"]["rows"][0]
        assert closed_row["col_o_phone"] == ""
        assert closed_row["col_p_status"] == ""


class TestPhase4WhatsAppPreActivationAndRedemption:
    """Webhook SHOW_DISCOUNTS -> customer_discounts AVAILABLE -> DISC:<code> tap on open Excel window."""

    def test_whatsapp_preactivation_and_percentage_redemption_with_negative_return(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3406660001",
            first_name="Mario",
            last_name="Rossi",
            initial_points=580,
        )

        # 1. Customer taps "Mostra i miei sconti" via Meta Cloud API button webhook envelope (bare 39 prefix!)
        show_envelope = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "WABA_ID",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messages": [
                                    {
                                        "id": "wamid.show.001",
                                        "from": "393406660001",
                                        "type": "button",
                                        "button": {
                                            "payload": "SHOW_DISCOUNTS",
                                            "text": "Mostra i miei sconti",
                                        },
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }
        raw_show = json.dumps(show_envelope).encode("utf-8")
        sig_show = hmac.new(
            settings.WHATSAPP_WEBHOOK_SECRET.encode("utf-8"),
            raw_show,
            hashlib.sha256,
        ).hexdigest()

        wh_show = client.post(
            "/api/v1/webhooks/whatsapp",
            content=raw_show,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={sig_show}"},
        )
        assert wh_show.status_code == 200
        assert wh_show.json()["detail"] == "discount_menu_sent"

        # Points must NOT be frozen upfront, and TIER_500_5PCT is AVAILABLE in customer_discounts
        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 580
        disc_rec = (
            db_session.query(CustomerDiscount)
            .filter(CustomerDiscount.customer_id == customer.id)
            .one()
        )
        assert disc_rec.discount_rule_code == "TIER_500_5PCT"
        assert disc_rec.status == CustomerDiscountStatus.AVAILABLE

        # 2. Receipt with 3 purchase rows (60, 20, 20 = 100 EUR) + 1 negative-price return (-20 EUR) -> T_netto = 80 EUR
        receipt_rows = [
            {"excel_row_index": 5, "excel_file_column": 0, "starting_price": 60.0, "selling_price": 60.0, "phone_number": "3406660001"},
            {"excel_row_index": 6, "excel_file_column": 1, "starting_price": 20.0, "selling_price": 20.0, "phone_number": "3406660001"},
            {"excel_row_index": 7, "excel_file_column": 2, "starting_price": 20.0, "selling_price": 20.0, "phone_number": "3406660001"},
            {"excel_row_index": 8, "excel_file_column": 0, "starting_price": -20.0, "selling_price": -20.0, "phone_number": "3406660001"},
        ]

        # 1st Save -> IDENTIFICATION_PENDING
        res_s1 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": "2026-11-23", "rows": receipt_rows},
        )
        assert res_s1.status_code == 200
        assert all(r["identification_pending"] is True for r in res_s1.json()["full_state"]["rows"])

        row8 = db_session.query(ExcelSale).filter(ExcelSale.excel_row_index == 8).first()
        assert row8.is_exchange is True

        # 2nd Save -> IDENTIFICATION_CONFIRMED, opens 120s window
        res_s2 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": "2026-11-23", "rows": receipt_rows},
        )
        assert res_s2.status_code == 200

        # 3. Customer taps Quick Reply button DISC:TIER_500_5PCT (5% of T_netto 80.00 = 4.00 EUR discount)
        tap_res = client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert tap_res.status_code == 200
        assert tap_res.json()["action"] == "discount_redeemed"

        # Verify full_state carries the discounted prices (60->57.60, 20->19.20, 20->19.20, return -20.00 untouched)
        hb_after = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": "2026-11-23", "rows": []},
        )
        rows_map = {r["excel_row_index"]: r for r in hb_after.json()["full_state"]["rows"]}
        assert Decimal(str(rows_map[5]["selling_price"])) == Decimal("57.60")
        assert Decimal(str(rows_map[6]["selling_price"])) == Decimal("19.20")
        assert Decimal(str(rows_map[7]["selling_price"])) == Decimal("19.20")
        assert Decimal(str(rows_map[8]["selling_price"])) == Decimal("-20.00")

        # While open, ledger balance is still untouched (580 pt) until closure
        detail_open = client.get(f"/api/v1/customers/{customer.id}").json()
        assert detail_open["points_balance"] == 580

        # On closure: 580 - 500 (redemption) + 96 (purchases 57.60+19.20+19.20) - 20 (return) = 156 pt
        tx_id = str(row8.transaction_id)
        assert close_transaction(db_session, tx_id, reason="TIMEOUT") is True
        detail = client.get(f"/api/v1/customers/{customer.id}").json()
        assert detail["points_balance"] == 156
        db_session.refresh(disc_rec)
        assert disc_rec.status == CustomerDiscountStatus.REDEEMED
