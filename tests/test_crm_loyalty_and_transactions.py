"""
tests/test_crm_loyalty_and_transactions.py
------------------------------------------
Comprehensive test suite for CRM Phase 3:
- Loyalty Service 4-step mathematical engine (pre-discount restoration, net discountable total,
  FIXED and PERCENTAGE proportional discount spreading with cent remainder absorption, immutable ledger)
- Base point earning (floor rounding), return reversals (negative balance support), and discount redemptions
- Birthday Bonus (x2) window calculation (including Dec/Jan year wrap-around, multiple same-day
  purchases vs different-day restriction, and retroactive crediting upon WhatsApp Flow activation)
- Transaction creation from LTDB (excel_row_index=None, immediate WMS Article reconciliation),
  transaction PATCH updates (PRICE_CORRECTION delta, customer reassignment, automatic manual_review=False reset),
  and grouping existing ExcelSale rows via POST /api/v1/transactions/from-excel-sales
- Customer CRM endpoints: search & filters (q, status, birthday_this_week), full detail with KPIs,
  demographic & consent PATCH, admin points adjustment, GDPR anonymization, duplicate profile merge, and RBAC.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from src.core.auth import get_current_user
from src.core.config import settings
from src.core.request_context import AuthUser, current_user_var
from src.main import app
from src.models.crm import (
    Customer,
    CustomerStatus,
    LoyaltyLedgerReason,
    LoyaltyPointLedger,
    Transaction,
)
from src.models.excel_sales import ExcelSale
from src.models.pim import ArticleBlueprint, Brand, Category
from src.models.wms import Article, ArticleMovement, ArticleStatus, Batch, Supplier
from src.schemas.excel_sales import ExcelSaleStatus
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _clean_whatsapp_outbox():
    mock_whatsapp_provider.clear_outbox()
    yield
    mock_whatsapp_provider.clear_outbox()


def _create_active_customer(
    db: Session,
    phone: str = "3401112233",
    first_name: str = "Mario",
    last_name: str = "Rossi",
    birth_date: date = date(1985, 6, 15),
    initial_points: int = 0,
) -> Customer:
    now = datetime(2026, 11, 19, 10, 0, 0)
    customer = Customer(
        phone_number=phone,
        first_name=first_name,
        last_name=last_name,
        birth_date=birth_date,
        address="Via Mazzini 1, Trieste",
        status=CustomerStatus.ACTIVE,
        terms_accepted_at=now,
        consent_marketing=True,
        consent_profiling=True,
        consent_updated_at=now,
        retention_expires_at=datetime(2031, 11, 19, 10, 0, 0),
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


def _create_wms_article(
    db: Session,
    status: ArticleStatus = ArticleStatus.AVAILABLE,
    code: str = "ART-WMS-01",
) -> Article:
    brand = Brand(name=f"Brand-{code}")
    category = Category(name=f"Cat-{code}", description="Categoria test")
    supplier = Supplier(company_name=f"Supplier-{code}", vat_number=f"IT{code[-6:].zfill(11)}")
    db.add_all([brand, category, supplier])
    db.flush()

    blueprint = ArticleBlueprint(
        brand_id=brand.id,
        category_id=category.id,
        article_name=f"Borsa {code}",
        description="Borsa in pelle",
        extended_description="Borsa in vera pelle test",
        tags=["borsa", "pelle"],
    )
    batch = Batch(
        supplier_id=supplier.id,
        delivery_note_number="DDT-100",
        document_date=date(2026, 11, 1),
    )
    db.add_all([blueprint, batch])
    db.flush()

    article = Article(
        article_blueprint_id=blueprint.id,
        batch_id=batch.id,
        supplier_code=code,
        colors=["nero"],
        status=status,
    )
    db.add(article)
    db.commit()
    db.refresh(article)
    return article


class TestLoyaltyMathematicalEngineAndDiscounts:
    """Tests for point earning, returns, proportional discount spreading, and validation guards."""

    def test_base_points_floor_rounding_and_return_reversal_negative_balance(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session, phone="3401000001", birth_date=date(1990, 5, 10)
        )

        # 1. Purchase of 99.95 EUR outside birthday window -> earns floor(99.95) = 99 points
        res1 = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 120.00,
                        "selling_price": 99.95,
                        "excel_file_column": 0,
                        "is_exchange": False,
                        "raw_article_code": "A001",
                    }
                ],
            },
        )
        assert res1.status_code == 201
        tx1_open = res1.json()
        assert tx1_open["points_earned_total"] == 0
        assert tx1_open["points_net_delta"] == 0
        assert tx1_open["items"][0]["excel_row_index"] is not None
        assert tx1_open["window_open"] is True
        assert tx1_open["window_mode"] == "MANUAL"

        tx1 = client.post(f"/api/v1/transactions/{tx1_open['id']}/close").json()
        assert tx1["points_earned_total"] == 99
        assert tx1["points_net_delta"] == 99

        # 2. Pure return of 150.00 EUR -> deducts 150 points on closure, bringing total balance to -51
        res2 = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 150.00,
                        "selling_price": 150.00,
                        "excel_file_column": 0,
                        "is_exchange": True,
                        "raw_article_code": "A002-RESO",
                    }
                ],
            },
        )
        assert res2.status_code == 201
        tx2 = client.post(f"/api/v1/transactions/{res2.json()['id']}/close").json()
        assert tx2["points_net_delta"] == -150
        assert tx2["ledger_entries"][0]["reason"] == "RETURN_REVERSAL"
        assert tx2["ledger_entries"][0]["points_delta"] == -150

        detail = client.get(f"/api/v1/customers/{customer.id}").json()
        assert detail["points_balance"] == -51

    def test_fixed_and_percentage_discount_proportional_spreading_with_cent_remainder(
        self, db_session: Session, monkeypatch
    ):
        from src.services.loyalty_service import _apply_loyalty_engine

        monkeypatch.setattr(
            settings,
            "LOYALTY_REDEMPTION_TIERS",
            [
                {
                    "code": "TIER_500_5PCT",
                    "points_required": 500,
                    "discount_type": "PERCENTAGE",
                    "discount_value": 5.0,
                    "max_discount_amount": 25.0,
                    "button_label": "Sconto 5% max 25€",
                    "display_text": "Sconto 5% (fino a 25 €)",
                    "active": True,
                },
                {
                    "code": "TIER_1000_10PCT",
                    "points_required": 1000,
                    "discount_type": "PERCENTAGE",
                    "discount_value": 10.0,
                    "max_discount_amount": 50.0,
                    "button_label": "Sconto 10% max 50€",
                    "display_text": "Sconto 10% (fino a 50 €)",
                    "active": True,
                },
                {
                    "code": "TIER_500_5EUR",
                    "points_required": 500,
                    "discount_type": "FIXED",
                    "discount_value": 5.0,
                    "button_label": "Sconto 5€",
                    "display_text": "500 Punti -> 5,00 € di sconto",
                    "active": False,
                },
            ],
        )

        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3401000002",
            birth_date=date(1988, 4, 10),
            initial_points=1600,
        )

        # Operator attempting to pass `discount_rule_code` directly via REST API is rejected (422)
        res_forbidden = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "discount_rule_code": "TIER_500_5PCT",
                "items": [
                    {
                        "starting_price": 30.00,
                        "selling_price": 30.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res_forbidden.status_code == 422

        # Case 1: Legacy FIXED tier (`TIER_500_5EUR`, 5.00 EUR) in mathematical engine across 3 equal rows of 30.00 EUR
        res_base = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 30.00,
                        "selling_price": 30.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                        "raw_article_code": "P1",
                    },
                    {
                        "starting_price": 30.00,
                        "selling_price": 30.00,
                        "excel_file_column": 1,
                        "is_exchange": False,
                        "raw_article_code": "P2",
                    },
                    {
                        "starting_price": 30.00,
                        "selling_price": 30.00,
                        "excel_file_column": 2,
                        "is_exchange": False,
                        "raw_article_code": "P3",
                    },
                ],
            },
        )
        assert res_base.status_code == 201
        tx_obj = db_session.get(Transaction, res_base.json()["id"])
        _apply_loyalty_engine(
            db=db_session,
            transaction=tx_obj,
            target_discount_rule_code="TIER_500_5EUR",
        )
        db_session.commit()

        tx_fixed_open = client.get(f"/api/v1/transactions/{tx_obj.id}").json()
        assert Decimal(tx_fixed_open["loyalty_discount_amount"]) == Decimal("5.00")
        prices = [Decimal(item["selling_price"]) for item in tx_fixed_open["items"]]
        assert prices == [Decimal("28.33"), Decimal("28.33"), Decimal("28.34")]
        assert sum(prices) == Decimal("85.00")
        assert tx_fixed_open["points_redeemed_total"] == 0
        assert tx_fixed_open["points_earned_total"] == 0

        tx_fixed = client.post(f"/api/v1/transactions/{tx_obj.id}/close").json()
        assert tx_fixed["points_redeemed_total"] == 500
        assert tx_fixed["points_earned_total"] == 85
        assert tx_fixed["points_net_delta"] == -415

        # Case 2: Mixed transaction (2 purchases + 1 return) with WhatsApp tap TIER_1000_10PCT (10% max 50 EUR)
        # Purchases: 100.00 + 50.00 = 150.00; Return: 30.00 -> T_netto = 120.00
        # Discount D = 10% of 120.00 = 12.00 EUR, spread ONLY over purchase rows:
        # Row 1 (100/150 of 12.00) = 8.00 -> selling_price = 92.00
        # Row 2 (12.00 - 8.00) = 4.00 -> selling_price = 46.00
        # Return row (is_exchange=True) MUST remain untouched at 30.00!
        client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        res_pct_open = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 110.00,
                        "selling_price": 100.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                        "raw_article_code": "ACQ-100",
                    },
                    {
                        "starting_price": 60.00,
                        "selling_price": 50.00,
                        "excel_file_column": 1,
                        "is_exchange": False,
                        "raw_article_code": "ACQ-50",
                    },
                    {
                        "starting_price": 30.00,
                        "selling_price": 30.00,
                        "excel_file_column": 0,
                        "is_exchange": True,
                        "raw_article_code": "RESO-30",
                    },
                ],
            },
        )
        assert res_pct_open.status_code == 201
        pct_tx_id = res_pct_open.json()["id"]

        tap_pct = client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_1000_10PCT"},
        )
        assert tap_pct.status_code == 200
        assert tap_pct.json()["action"] == "discount_redeemed"

        tx_pct = client.get(f"/api/v1/transactions/{pct_tx_id}").json()
        # Percentage discount (10%) is calculated on net full list price: (110 + 60) - 30 = 140.00 -> 14.00 EUR
        # Spread proportionally by starting_price [110, 60] (sum 170):
        # Row 2: 14.00 * 60/170 = 4.94 -> 50.00 - 4.94 = 45.06
        # Row 1 (remainder): 14.00 - 4.94 = 9.06 -> 100.00 - 9.06 = 90.94
        assert Decimal(tx_pct["loyalty_discount_amount"]) == Decimal("14.00")
        assert Decimal(tx_pct["net_list_total"]) == Decimal("140.00")  # (110+60) - 30
        assert Decimal(tx_pct["net_payable"]) == Decimal("106.00")  # (90.94+45.06) - 30
        assert Decimal(tx_pct["base_cash_discount"]) == Decimal("20.00")  # (170 - 136) - 14

        item_prices = [Decimal(i["selling_price"]) for i in tx_pct["items"]]
        assert item_prices == [Decimal("90.94"), Decimal("45.06"), Decimal("30.00")]

        # Ledger entries are written on closure (DISCOUNT_REDEMPTION first, then PURCHASE_EARN & RETURN_REVERSAL)
        assert tx_pct["ledger_entries"] == []
        tx_pct_closed = client.post(f"/api/v1/transactions/{pct_tx_id}/close").json()
        reasons = [e["reason"] for e in tx_pct_closed["ledger_entries"]]
        assert reasons[0] == "DISCOUNT_REDEMPTION"
        assert tx_pct_closed["points_redeemed_total"] == 1000
        assert tx_pct_closed["points_earned_total"] == 106  # 136 earned - 30 return reversal

    def test_discount_redemption_blocking_validations(self, db_session: Session):
        from src.services.loyalty_service import _apply_loyalty_engine

        client = TestClient(app)

        # 1. PENDING_ONBOARDING customer can earn frozen points, but CANNOT redeem discounts
        onboard_res = client.post(
            "/api/v1/customers/onboarding", json={"phone_number": "3401000003"}
        )
        pending_id = onboard_res.json()["customer"]["id"]

        tx_pending = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": pending_id,
                "items": [
                    {
                        "starting_price": 600.00,
                        "selling_price": 600.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert tx_pending.status_code == 201
        pending_tx_obj = db_session.get(Transaction, tx_pending.json()["id"])

        with pytest.raises(ValueError, match="ACTIVE"):
            _apply_loyalty_engine(
                db=db_session,
                transaction=pending_tx_obj,
                target_discount_rule_code="TIER_500_5PCT",
            )
        db_session.rollback()

        # 2. ACTIVE customer with insufficient points -> rejected
        active_low = _create_active_customer(
            db_session, phone="3401000004", initial_points=300
        )
        res_low_tx = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": active_low.id,
                "items": [
                    {
                        "starting_price": 50.00,
                        "selling_price": 50.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res_low_tx.status_code == 201
        low_tx_obj = db_session.get(Transaction, res_low_tx.json()["id"])
        with pytest.raises(ValueError, match="insufficiente"):
            _apply_loyalty_engine(
                db=db_session,
                transaction=low_tx_obj,
                target_discount_rule_code="TIER_500_5PCT",
            )
        db_session.rollback()

        # 3. ACTIVE customer with enough points, but T_netto <= 0 (return >= purchase) -> rejected on WhatsApp tap
        active_rich = _create_active_customer(
            db_session, phone="3401000005", initial_points=1000
        )
        client.post(
            f"/api/v1/customers/{active_rich.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        res_neg_net = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": active_rich.id,
                "items": [
                    {
                        "starting_price": 50.00,
                        "selling_price": 50.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    },
                    {
                        "starting_price": 50.00,
                        "selling_price": 50.00,
                        "excel_file_column": 0,
                        "is_exchange": True,
                    },
                ],
            },
        )
        assert res_neg_net.status_code == 201
        tap_neg = client.post(
            f"/api/v1/customers/{active_rich.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert tap_neg.status_code == 200
        assert tap_neg.json()["action"] == "err_empty_or_negative_cart"


class TestBirthdayBonusAndRetroactiveActivation:
    """Tests for birthday window (+/- 3 days, year wrap-around, single day per year, and retroactive onboarding)."""

    def test_birthday_bonus_same_day_multiple_purchases_vs_different_day_block(
        self, db_session: Session
    ):
        client = TestClient(app)
        # Customer born Nov 21 -> window on 2026 is [Nov 18 .. Nov 24]
        customer = _create_active_customer(
            db_session, phone="3402000001", birth_date=date(1992, 11, 21)
        )

        # 1st purchase on Nov 19 (inside +/- 3 days window) -> gets PURCHASE_EARN (+100) + BIRTHDAY_BONUS (+100)
        res1 = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 100.00,
                        "selling_price": 100.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res1.status_code == 201
        tx1_closed = client.post(f"/api/v1/transactions/{res1.json()['id']}/close").json()
        reasons1 = {e["reason"]: e["points_delta"] for e in tx1_closed["ledger_entries"]}
        assert reasons1 == {"PURCHASE_EARN": 100, "BIRTHDAY_BONUS": 100}

        # 2nd purchase on the SAME day (Nov 19) -> also gets BIRTHDAY_BONUS (+50)!
        res2 = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 50.00,
                        "selling_price": 50.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res2.status_code == 201
        tx2_closed = client.post(f"/api/v1/transactions/{res2.json()['id']}/close").json()
        reasons2 = {e["reason"]: e["points_delta"] for e in tx2_closed["ledger_entries"]}
        assert reasons2 == {"PURCHASE_EARN": 50, "BIRTHDAY_BONUS": 50}

        # 3rd purchase on a DIFFERENT day still within the birthday window (Nov 21) -> NO BIRTHDAY_BONUS
        res3 = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-21",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 80.00,
                        "selling_price": 80.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res3.status_code == 201
        tx3_closed = client.post(f"/api/v1/transactions/{res3.json()['id']}/close").json()
        reasons3 = {e["reason"]: e["points_delta"] for e in tx3_closed["ledger_entries"]}
        assert reasons3 == {"PURCHASE_EARN": 80}

    def test_birthday_window_across_december_january_year_boundary(
        self, db_session: Session
    ):
        client = TestClient(app)
        # Born Dec 30 -> purchase on Jan 1 (2 days after Dec 30) is inside the +/- 3 days window
        cust_dec = _create_active_customer(
            db_session, phone="3402000002", birth_date=date(1985, 12, 30)
        )
        res_jan = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-01-01",
                "customer_id": cust_dec.id,
                "items": [
                    {
                        "starting_price": 70.00,
                        "selling_price": 70.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res_jan.status_code == 201
        tx_jan = client.post(f"/api/v1/transactions/{res_jan.json()['id']}/close").json()
        reasons_jan = {e["reason"]: e["points_delta"] for e in tx_jan["ledger_entries"]}
        assert reasons_jan == {"PURCHASE_EARN": 70, "BIRTHDAY_BONUS": 70}

        # Born Jan 2 -> purchase on Dec 31 (2 days before Jan 2) is inside the +/- 3 days window
        cust_jan = _create_active_customer(
            db_session, phone="3402000003", birth_date=date(1991, 1, 2)
        )
        res_dec = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-12-31",
                "customer_id": cust_jan.id,
                "items": [
                    {
                        "starting_price": 60.00,
                        "selling_price": 60.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res_dec.status_code == 201
        tx_dec = client.post(f"/api/v1/transactions/{res_dec.json()['id']}/close").json()
        reasons_dec = {e["reason"]: e["points_delta"] for e in tx_dec["ledger_entries"]}
        assert reasons_dec == {"PURCHASE_EARN": 60, "BIRTHDAY_BONUS": 60}

    def test_retroactive_birthday_bonus_on_same_day_whatsapp_onboarding_completion(
        self, db_session: Session
    ):
        client = TestClient(app)
        today = date.today()
        bdate_same_window = date(1990, today.month, today.day)

        # 1. Cashier creates PENDING_ONBOARDING customer
        onboard_res = client.post(
            "/api/v1/customers/onboarding", json={"phone_number": "3402000004"}
        )
        assert onboard_res.status_code == 201
        cust_id = onboard_res.json()["customer"]["id"]

        # 2. Cashier immediately records and closes a 120 EUR purchase for the PENDING_ONBOARDING customer
        tx_res = client.post(
            "/api/v1/transactions",
            json={
                "date": today.isoformat(),
                "customer_id": cust_id,
                "items": [
                    {
                        "starting_price": 150.00,
                        "selling_price": 120.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert tx_res.status_code == 201
        tx_closed = client.post(f"/api/v1/transactions/{tx_res.json()['id']}/close").json()
        # Only PURCHASE_EARN (+120) exists while PENDING_ONBOARDING
        assert len(tx_closed["ledger_entries"]) == 1
        assert tx_closed["ledger_entries"][0]["reason"] == "PURCHASE_EARN"

        # 3. Customer completes the WhatsApp Flow on the same day with birthday = today
        complete_res = client.post(
            f"/api/v1/customers/{cust_id}/mock-complete-onboarding",
            json={
                "first_name": "elena",
                "last_name": "verdi",
                "birth_date": bdate_same_window.isoformat(),
                "address": "corso italia 5, trieste",
                "terms_accepted": True,
                "consent_marketing": True,
                "consent_profiling": False,
            },
        )
        assert complete_res.status_code == 200
        assert complete_res.json()["status"] == "ACTIVE"

        # 4. Verify retroactive BIRTHDAY_BONUS (+120) was credited automatically!
        detail = client.get(f"/api/v1/customers/{cust_id}").json()
        assert detail["points_balance"] == 240
        reasons = [e["reason"] for e in detail["loyalty_ledger"]]
        assert "PURCHASE_EARN" in reasons
        assert "BIRTHDAY_BONUS" in reasons


class TestTransactionPatchWmsAndGrouping:
    """Tests for PATCH /transactions/{id}, PRICE_CORRECTION, manual_review reset, WMS reconciliation, and from-excel-sales."""

    def test_patch_transaction_restores_prices_writes_price_correction_and_resets_manual_review(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3403000001",
            birth_date=date(1985, 5, 10),
            initial_points=1200,
        )

        client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )

        # Create transaction with 2 items of 100 EUR, then redeem TIER_1000_10PCT via WhatsApp tap (90 + 90 = 180)
        create_res = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": customer.id,
                "items": [
                    {
                        "starting_price": 100.00,
                        "selling_price": 100.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                        "raw_article_code": "ITEM-1",
                    },
                    {
                        "starting_price": 100.00,
                        "selling_price": 100.00,
                        "excel_file_column": 1,
                        "is_exchange": False,
                        "raw_article_code": "ITEM-2",
                    },
                ],
            },
        )
        assert create_res.status_code == 201
        tx_id = create_res.json()["id"]

        tap_res = client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_1000_10PCT"},
        )
        assert tap_res.status_code == 200
        assert tap_res.json()["action"] == "discount_redeemed"

        # Simulate an unauthorized Excel edit conflict flagging manual_review = True on the DB rows
        db_rows = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.transaction_id == tx_id)
            .all()
        )
        for r in db_rows:
            r.manual_review = True
        db_session.commit()

        # PATCH transaction: unlink customer (customer_id = None, Q5):
        # Releases the CustomerDiscount back to AVAILABLE, restores exact pre-loyalty prices [100.00, 100.00],
        # resets manual_review = False, and reverses the net -820 pt delta via PRICE_CORRECTION (+820)!
        patch_res = client.patch(
            f"/api/v1/transactions/{tx_id}",
            json={"customer_id": None},
        )
        assert patch_res.status_code == 200
        patched = patch_res.json()
        assert Decimal(patched["loyalty_discount_amount"]) == Decimal("0.00")
        assert patched["discount_rule_code"] is None
        assert [Decimal(i["selling_price"]) for i in patched["items"]] == [
            Decimal("100.00"),
            Decimal("100.00"),
        ]
        assert all(i["manual_review"] is False for i in patched["items"])

        detail = client.get(f"/api/v1/customers/{customer.id}").json()
        assert detail["points_balance"] == 1200  # Fully restored!
        avail_codes = {
            d["discount_rule_code"]: d["status"] for d in detail["discounts"]
        }
        assert avail_codes["TIER_1000_10PCT"] == "AVAILABLE"

    def test_transaction_wms_reconciliation_and_unreconciliation_on_patch(
        self, db_session: Session
    ):
        client = TestClient(app)
        art1 = _create_wms_article(db_session, status=ArticleStatus.AVAILABLE, code="WMS-A1")
        art2 = _create_wms_article(db_session, status=ArticleStatus.AVAILABLE, code="WMS-A2")

        # 1. Create transaction with art1 -> art1 becomes SOLD and ExcelSale is RECONCILED
        res = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "items": [
                    {
                        "starting_price": 200.00,
                        "selling_price": 180.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                        "article_id": art1.id,
                        "raw_article_code": "WMS-A1",
                    }
                ],
            },
        )
        assert res.status_code == 201
        tx_data = res.json()
        tx_id = tx_data["id"]
        line_id = tx_data["items"][0]["id"]
        assert tx_data["items"][0]["status"] == "RECONCILED"
        assert tx_data["items"][0]["article_name"] == "Borsa WMS-A1"

        db_session.refresh(art1)
        assert art1.status == ArticleStatus.SOLD

        # 2. PATCH transaction replacing art1 with art2 -> art1 reverts to AVAILABLE, art2 becomes SOLD
        patch_res = client.patch(
            f"/api/v1/transactions/{tx_id}",
            json={
                "items": [
                    {
                        "id": line_id,
                        "starting_price": 200.00,
                        "selling_price": 180.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                        "article_id": art2.id,
                        "raw_article_code": "WMS-A2",
                    }
                ]
            },
        )
        assert patch_res.status_code == 200
        db_session.refresh(art1)
        db_session.refresh(art2)
        assert art1.status == ArticleStatus.AVAILABLE
        assert art2.status == ArticleStatus.SOLD

        movements_art1 = (
            db_session.query(ArticleMovement)
            .filter(ArticleMovement.article_id == art1.id)
            .all()
        )
        assert len(movements_art1) == 2

    def test_create_transaction_from_existing_excel_sales(self, db_session: Session):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3403000002",
            birth_date=date(1980, 3, 15),
            initial_points=600,
        )

        # Insert 2 orphan ExcelSale rows originating from Excel (excel_row_index = 2, 3)
        sale1 = ExcelSale(
            date=date(2026, 11, 19),
            excel_row_index=2,
            excel_file_column=0,
            status=ExcelSaleStatus.ORPHAN,
            starting_price=80.00,
            selling_price=60.00,
            is_exchange=False,
            raw_article_code="EX-1",
        )
        sale2 = ExcelSale(
            date=date(2026, 11, 19),
            excel_row_index=3,
            excel_file_column=1,
            status=ExcelSaleStatus.ORPHAN,
            starting_price=40.00,
            selling_price=40.00,
            is_exchange=False,
            raw_article_code="EX-2",
        )
        db_session.add_all([sale1, sale2])
        db_session.commit()

        # Group them into a Transaction with customer (opens MANUAL window), then redeem TIER_500_5PCT (5% of 100.00 = 5.00 EUR)
        client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        res = client.post(
            "/api/v1/transactions/from-excel-sales",
            json={
                "excel_sale_ids": [sale1.id, sale2.id],
                "customer_id": customer.id,
            },
        )
        assert res.status_code == 201
        tx_id = res.json()["id"]
        assert res.json()["window_open"] is True

        tap_res = client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert tap_res.status_code == 200
        assert tap_res.json()["action"] == "discount_redeemed"

        tx = client.get(f"/api/v1/transactions/{tx_id}").json()
        # 5% on full list price (80 + 40 = 120) = 6.00 -> [4.00, 2.00] -> [56.00, 38.00]
        assert Decimal(tx["loyalty_discount_amount"]) == Decimal("6.00")
        assert [Decimal(i["selling_price"]) for i in tx["items"]] == [
            Decimal("56.00"),
            Decimal("38.00"),
        ]
        assert [i["excel_row_index"] for i in tx["items"]] == [2, 3]
        assert tx["points_redeemed_total"] == 0
        assert tx["points_earned_total"] == 0

        tx_closed = client.post(f"/api/v1/transactions/{tx_id}/close").json()
        assert tx_closed["points_redeemed_total"] == 500
        assert tx_closed["points_earned_total"] == 94

        # Calling from-excel-sales again on already grouped rows -> 400 Bad Request
        dup_res = client.post(
            "/api/v1/transactions/from-excel-sales",
            json={"excel_sale_ids": [sale1.id]},
        )
        assert dup_res.status_code == 400

    def test_reassign_and_unlink_customer_on_transaction_neutralizes_previous_customer_ledger(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust_a = _create_active_customer(
            db_session, phone="3403000003", birth_date=date(1985, 5, 10)
        )
        cust_b = _create_active_customer(
            db_session, phone="3403000004", birth_date=date(1985, 5, 10)
        )

        # Create transaction for cust_a (+100 points)
        res = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": cust_a.id,
                "items": [
                    {
                        "starting_price": 100.00,
                        "selling_price": 100.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        assert res.status_code == 201
        tx_id = res.json()["id"]
        # Close transaction so cust_a receives +100 points before post-closure reassignment test
        client.post(f"/api/v1/transactions/{tx_id}/close")
        assert client.get(f"/api/v1/customers/{cust_a.id}").json()["points_balance"] == 100

        # Reassign transaction to cust_b -> cust_a gets PRICE_CORRECTION (-100), cust_b gets PURCHASE_EARN (+100)
        patch_res = client.patch(
            f"/api/v1/transactions/{tx_id}",
            json={"customer_id": cust_b.id},
        )
        assert patch_res.status_code == 200
        assert client.get(f"/api/v1/customers/{cust_a.id}").json()["points_balance"] == 0
        assert client.get(f"/api/v1/customers/{cust_b.id}").json()["points_balance"] == 100

        # Unlink customer completely (customer_id: null) -> cust_b gets PRICE_CORRECTION (-100)
        unlink_res = client.patch(
            f"/api/v1/transactions/{tx_id}",
            json={"customer_id": None},
        )
        assert unlink_res.status_code == 200
        assert client.get(f"/api/v1/customers/{cust_b.id}").json()["points_balance"] == 0

        # GET /api/v1/transactions/{tx_id} returns the transaction detail
        get_tx = client.get(f"/api/v1/transactions/{tx_id}")
        assert get_tx.status_code == 200
        assert get_tx.json()["customer_id"] is None
        assert client.get("/api/v1/transactions/non-existent-tx-id").status_code == 404


class TestCustomerCrmEndpointsAdminActionsAndRbac:
    """Tests for customer search, KPIs, PATCH, points-adjustment, anonymize, merge, and RBAC."""

    def test_customer_search_filters_kpis_patch_and_admin_adjustment(
        self, db_session: Session
    ):
        client = TestClient(app)
        today = date.today()
        bday_today = date(1993, today.month, today.day)

        c1 = _create_active_customer(
            db_session,
            phone="3404000001",
            first_name="Alessandro",
            last_name="Manzoni",
            birth_date=bday_today,
            initial_points=100,
        )
        c2 = _create_active_customer(
            db_session,
            phone="3404000002",
            first_name="Giovanni",
            last_name="Verga",
            birth_date=date(1975, ((today.month + 5) % 12) + 1, 10),
            initial_points=50,
        )

        # Search by query 'Manzoni'
        search_res = client.get("/api/v1/customers?q=Manzoni")
        assert search_res.status_code == 200
        items = search_res.json()
        assert len(items) == 1
        assert items[0]["id"] == c1.id
        assert items[0]["points_balance"] == 100
        assert items[0]["is_birthday_window_active"] is True

        # Filter by birthday_this_week=true
        bday_res = client.get("/api/v1/customers?birthday_this_week=true")
        assert bday_res.status_code == 200
        bday_ids = [item["id"] for item in bday_res.json()]
        assert c1.id in bday_ids
        assert c2.id not in bday_ids

        # PATCH customer demographics & consents
        patch_res = client.patch(
            f"/api/v1/customers/{c2.id}",
            json={
                "first_name": "giovanni carlo",
                "address": "piazza unita 1, trieste",
                "consent_marketing": False,
            },
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["first_name"] == "Giovanni Carlo"
        assert patch_res.json()["address"] == "Piazza Unita 1, Trieste"
        assert patch_res.json()["consent_marketing"] is False

        # Admin manual points adjustment
        adj_res = client.post(
            f"/api/v1/customers/{c2.id}/points-adjustment",
            json={"points_delta": -20},
        )
        assert adj_res.status_code == 200
        assert adj_res.json()["points_balance"] == 30
        assert adj_res.json()["loyalty_ledger"][0]["reason"] == "ADMIN_ADJUSTMENT"
        assert adj_res.json()["loyalty_ledger"][0]["points_delta"] == -20

    def test_customer_merge_and_gdpr_anonymization(self, db_session: Session):
        client = TestClient(app)
        source_cust = _create_active_customer(
            db_session,
            phone="3405000001",
            first_name="Marco",
            last_name="Duplicato",
            birth_date=date(1982, 4, 12),
            initial_points=0,
        )
        target_cust = _create_active_customer(
            db_session,
            phone="3405000002",
            first_name="Marco",
            last_name="Ufficiale",
            birth_date=date(1982, 4, 12),
            initial_points=200,
        )

        # Create and close a transaction on source_cust (+150 points) and one on target_cust (+100 points)
        tx_s = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-18",
                "customer_id": source_cust.id,
                "items": [
                    {
                        "starting_price": 150.00,
                        "selling_price": 150.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        client.post(f"/api/v1/transactions/{tx_s.json()['id']}/close")
        tx_t = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-19",
                "customer_id": target_cust.id,
                "items": [
                    {
                        "starting_price": 100.00,
                        "selling_price": 100.00,
                        "excel_file_column": 0,
                        "is_exchange": False,
                    }
                ],
            },
        )
        client.post(f"/api/v1/transactions/{tx_t.json()['id']}/close")

        # 1. Merge source_cust -> target_cust
        merge_res = client.post(
            "/api/v1/customers/merge",
            json={
                "source_customer_id": source_cust.id,
                "target_customer_id": target_cust.id,
            },
        )
        assert merge_res.status_code == 200
        merged = merge_res.json()
        assert merged["id"] == target_cust.id
        assert merged["points_balance"] == 450  # 200 + 150 + 100
        assert merged["kpi"]["transactions_count"] == 2
        assert Decimal(merged["kpi"]["total_spent"]) == Decimal("250.00")
        assert Decimal(merged["kpi"]["avg_ticket"]) == Decimal("125.00")

        # Verify source_cust was deleted
        assert client.get(f"/api/v1/customers/{source_cust.id}").status_code == 404

        # 2. GDPR Anonymize target_cust
        anon_res = client.post(f"/api/v1/customers/{target_cust.id}/anonymize")
        assert anon_res.status_code == 200
        anon = anon_res.json()
        assert anon["status"] == "ANONYMIZED"
        assert anon["first_name"] == "ANONIMO"
        assert anon["last_name"] == "ANONIMO"
        assert anon["phone_number"] is None
        assert anon["birth_date"] is None
        assert anon["address"] is None
        assert anon["points_balance"] == 0
        # Transactions and sales are preserved intact
        assert anon["kpi"]["transactions_count"] == 2
        assert Decimal(anon["kpi"]["total_spent"]) == Decimal("250.00")

    def test_crm_three_tier_rbac_base_vs_cassa_vs_admin(self, db_session: Session):
        """
        Verifies the 3-tier RBAC matrix across Customer CRM & System endpoints:
        - 'base': read-only consultation on customers; FORBIDDEN (403) from onboarding,
          PATCH, points-adjustment, merge, anonymize, users, settings.
        - 'cassa': can perform ALL customer operations (read, onboarding, PATCH, points-adjustment,
          merge, anonymize -> 200/201); FORBIDDEN (403) from /api/v1/users and /api/v1/settings.
        - 'admin': full access to customer operations, users IAM, and system settings.
        """
        client = TestClient(app)
        c1 = _create_active_customer(db_session, phone="3406000001", initial_points=100)
        c2 = _create_active_customer(db_session, phone="3406000002", initial_points=100)
        c3 = _create_active_customer(db_session, phone="3406000003", initial_points=50)

        fake_base_user = AuthUser(
            id="00000000-0000-0000-0000-000000000099",
            username="venditore_base",
            role="base",
            token_version=1,
        )
        fake_cassa_user = AuthUser(
            id="00000000-0000-0000-0000-000000000088",
            username="operatore_cassa",
            role="cassa",
            token_version=1,
        )
        fake_admin_user = AuthUser(
            id="00000000-0000-0000-0000-000000000001",
            username="admin_test",
            role="admin",
            token_version=1,
        )

        def set_role_user(auth_user: AuthUser):
            def _override():
                current_user_var.set(auth_user)
                return auth_user

            app.dependency_overrides[get_current_user] = _override
            current_user_var.set(auth_user)

        # --- 1. Role 'base' ---
        set_role_user(fake_base_user)
        assert client.get("/api/v1/customers").status_code == 200
        assert client.get(f"/api/v1/customers/{c1.id}").status_code == 200
        assert (
            client.post(
                "/api/v1/customers/onboarding", json={"phone_number": "3406000099"}
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/customers/{c1.id}", json={"first_name": "Luigi"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/customers/{c1.id}/points-adjustment",
                json={"points_delta": 50},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/customers/merge",
                json={"source_customer_id": c1.id, "target_customer_id": c2.id},
            ).status_code
            == 403
        )
        assert (
            client.post(f"/api/v1/customers/{c1.id}/anonymize").status_code == 403
        )
        assert client.get("/api/v1/users").status_code == 403
        assert client.get("/api/v1/settings").status_code == 403

        # --- 2. Role 'cassa' ---
        set_role_user(fake_cassa_user)
        assert client.get("/api/v1/customers").status_code == 200
        assert (
            client.post(
                "/api/v1/customers/onboarding", json={"phone_number": "3406000099"}
            ).status_code
            == 201
        )
        patch_res = client.patch(
            f"/api/v1/customers/{c1.id}", json={"first_name": "Luigi"}
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["first_name"] == "Luigi"

        adj_res = client.post(
            f"/api/v1/customers/{c1.id}/points-adjustment",
            json={"points_delta": 50},
        )
        assert adj_res.status_code == 200
        assert adj_res.json()["points_balance"] == 150

        merge_res = client.post(
            "/api/v1/customers/merge",
            json={"source_customer_id": c3.id, "target_customer_id": c1.id},
        )
        assert merge_res.status_code == 200
        assert merge_res.json()["points_balance"] == 200

        anon_res = client.post(f"/api/v1/customers/{c1.id}/anonymize")
        assert anon_res.status_code == 200
        assert anon_res.json()["status"] == "ANONYMIZED"
        assert anon_res.json()["points_balance"] == 0

        # Cassa CANNOT access admin-only IAM or System Settings
        assert client.get("/api/v1/users").status_code == 403
        assert client.get("/api/v1/settings").status_code == 403

        # --- 3. Role 'admin' ---
        set_role_user(fake_admin_user)
        assert client.patch(
            f"/api/v1/customers/{c2.id}", json={"first_name": "Giulia"}
        ).status_code == 200
        assert (
            client.post(
                f"/api/v1/customers/{c2.id}/points-adjustment",
                json={"points_delta": 25},
            ).status_code
            == 200
        )
        assert client.get("/api/v1/users").status_code == 200
        assert client.get("/api/v1/settings").status_code == 200


def test_proportional_discount_absorbs_cent_remainder_on_highest_priced_item(
    db_session: Session,
):
    """
    Verifies proportional discount spreading cent remainder absorption on the purchase row
    (`is_exchange == False`) with the highest `selling_price`, and exact snapshot restoration
    when `pre_loyalty_selling_price` is restored.
    """
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3401000099",
        birth_date=date(1985, 4, 10),
        initial_points=600,
    )

    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )

    # Items: 60.00, 15.10, 15.10 (S_acq = 90.20) with TIER_500_5PCT (5% of 90.20 = 4.51 EUR)
    # 15.10 / 90.20 * 4.51 = 0.754999... -> 0.75 each (sum = 1.50, price = 14.35 each)
    # Highest-priced item (60.00, idx=0) absorbs remainder: 4.51 - 1.50 = 3.01 -> 56.99
    res = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-23",
            "customer_id": customer.id,
            "items": [
                {
                    "starting_price": 60.00,
                    "selling_price": 60.00,
                    "excel_file_column": 0,
                    "is_exchange": False,
                    "raw_article_code": "HIGH",
                },
                {
                    "starting_price": 15.10,
                    "selling_price": 15.10,
                    "excel_file_column": 1,
                    "is_exchange": False,
                    "raw_article_code": "LOW-1",
                },
                {
                    "starting_price": 15.10,
                    "selling_price": 15.10,
                    "excel_file_column": 2,
                    "is_exchange": False,
                    "raw_article_code": "LOW-2",
                },
            ],
        },
    )
    assert res.status_code == 201
    tx_id = res.json()["id"]

    tap_res = client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_500_5PCT"},
    )
    assert tap_res.status_code == 200
    assert tap_res.json()["action"] == "discount_redeemed"

    tx = client.get(f"/api/v1/transactions/{tx_id}").json()
    prices = [Decimal(item["selling_price"]) for item in tx["items"]]
    assert prices == [Decimal("56.99"), Decimal("14.35"), Decimal("14.35")]
    assert sum(prices) == Decimal("85.69")

    # Unlinking customer via PATCH restores exact pre-loyalty prices [60.00, 15.10, 15.10] via snapshot!
    patch_res = client.patch(
        f"/api/v1/transactions/{tx_id}",
        json={"customer_id": None},
    )
    assert patch_res.status_code == 200
    restored_prices = [Decimal(item["selling_price"]) for item in patch_res.json()["items"]]
    assert restored_prices == [Decimal("60.00"), Decimal("15.10"), Decimal("15.10")]


def test_negative_price_return_auto_infers_is_exchange_on_post_and_patch(db_session: Session):
    """Entering a negative selling_price (without setting is_exchange=True) automatically flags the line as a return."""
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409901001",
        first_name="Lucia",
        last_name="Bianchi",
        initial_points=500,
    )
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )

    # 1. Pure negative-price return on POST without is_exchange=True
    res_ret = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-27",
            "customer_id": None,
            "items": [
                {
                    "starting_price": -35.00,
                    "selling_price": -35.00,
                    "excel_file_column": 0,
                }
            ],
        },
    )
    assert res_ret.status_code == 201
    assert res_ret.json()["items"][0]["is_exchange"] is True
    assert Decimal(res_ret.json()["items"][0]["selling_price"]) == Decimal("-35.00")

    # 2. Purchase of 100 EUR -> redeem 5% (-5.00) -> add negative-price return (-20.00) via PATCH without is_exchange
    res_tx = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-27",
            "customer_id": customer.id,
            "items": [
                {
                    "starting_price": 100.00,
                    "selling_price": 100.00,
                    "excel_file_column": 0,
                }
            ],
        },
    )
    assert res_tx.status_code == 201
    tx_id = res_tx.json()["id"]
    item_id = res_tx.json()["items"][0]["id"]

    tap_res = client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_500_5PCT"},
    )
    assert tap_res.status_code == 200
    assert tap_res.json()["action"] == "discount_redeemed"

    patch_res = client.patch(
        f"/api/v1/transactions/{tx_id}",
        json={
            "items": [
                {
                    "id": item_id,
                    "starting_price": 100.00,
                    "selling_price": 100.00,
                    "excel_file_column": 0,
                    "is_exchange": False,
                },
                {
                    "starting_price": -20.00,
                    "selling_price": -20.00,
                    "excel_file_column": 1,
                    "is_exchange": False,
                },
            ]
        },
    )
    assert patch_res.status_code == 200
    patched = patch_res.json()
    assert patched["items"][1]["is_exchange"] is True
    # T_netto = 100 - 20 = 80 EUR -> 5% discount = 4.00 EUR -> purchase becomes 96.00
    assert Decimal(patched["loyalty_discount_amount"]) == Decimal("4.00")
    assert Decimal(patched["items"][0]["selling_price"]) == Decimal("96.00")
    assert Decimal(patched["items"][1]["selling_price"]) == Decimal("-20.00")


def test_all_ledger_movements_deferred_until_closure_in_exact_order(db_session: Session):
    """
    Verifies that while a transaction is OPEN, 0 ledger entries are written (even after discount redemption),
    effective available points prevent double-spending, and upon closure exactly 2 ordered entries are written:
    1. DISCOUNT_REDEMPTION (-500)
    2. PURCHASE_EARN (+142)
    """
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409901002",
        first_name="Luca",
        last_name="Sarti",
        birth_date=date(1990, 5, 10),
        initial_points=500,
    )
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )

    res_tx = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-27",
            "customer_id": customer.id,
            "items": [
                {
                    "starting_price": 150.00,
                    "selling_price": 150.00,
                    "excel_file_column": 0,
                }
            ],
        },
    )
    assert res_tx.status_code == 201
    tx_id = res_tx.json()["id"]

    # Open transaction -> 0 ledger entries, balance unchanged (500)
    assert res_tx.json()["ledger_entries"] == []
    assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 500

    # Redeem 5% discount (-7.50 EUR -> 142.50 EUR) -> still 0 ledger entries while open!
    tap_res = client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_500_5PCT"},
    )
    assert tap_res.status_code == 200
    assert tap_res.json()["action"] == "discount_redeemed"

    tx_open = client.get(f"/api/v1/transactions/{tx_id}").json()
    assert Decimal(tx_open["loyalty_discount_amount"]) == Decimal("7.50")
    assert tx_open["ledger_entries"] == []
    assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 500

    # Effective available points is now 0 -> tapping SHOW_DISCOUNTS while open sees near-miss (cannot double-spend!)
    show_again = client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )
    assert show_again.status_code == 200
    assert show_again.json()["action"] == "near_miss"

    # Close transaction -> exactly 2 ledger entries in order: DISCOUNT_REDEMPTION (-500), then PURCHASE_EARN (+142)
    closed = client.post(f"/api/v1/transactions/{tx_id}/close").json()
    entries = closed["ledger_entries"]
    assert [(e["reason"], e["points_delta"]) for e in entries] == [
        ("DISCOUNT_REDEMPTION", -500),
        ("PURCHASE_EARN", 142),
    ]
    assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 142


def test_unlink_customer_on_open_discounted_tx_leaves_zero_ledger_entries(db_session: Session):
    """Unlinking a customer from an open discounted transaction releases the discount and leaves 0 ledger entries."""
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409901003",
        first_name="Paolo",
        last_name="Neri",
        initial_points=500,
    )
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )

    res_tx = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-27",
            "customer_id": customer.id,
            "items": [
                {
                    "starting_price": 100.00,
                    "selling_price": 100.00,
                    "excel_file_column": 0,
                }
            ],
        },
    )
    tx_id = res_tx.json()["id"]
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_500_5PCT"},
    )

    unlink_res = client.patch(f"/api/v1/transactions/{tx_id}", json={"customer_id": None})
    assert unlink_res.status_code == 200
    unlinked = unlink_res.json()
    assert unlinked["customer_id"] is None
    assert Decimal(unlinked["loyalty_discount_amount"]) == Decimal("0.00")
    assert Decimal(unlinked["items"][0]["selling_price"]) == Decimal("100.00")
    assert unlinked["ledger_entries"] == []

    # Customer balance is still 500 with 0 ledger rows for tx_id, and discount is AVAILABLE again
    detail = client.get(f"/api/v1/customers/{customer.id}").json()
    assert detail["points_balance"] == 500
    assert [e for e in detail["loyalty_ledger"] if e["transaction_id"] == tx_id] == []
    assert any(
        d["discount_rule_code"] == "TIER_500_5PCT" and d["status"] == "AVAILABLE"
        for d in detail["discounts"]
    )


def test_a8_no_compounding_discount_recalculation_from_scratch_on_multi_row_patch(
    db_session: Session, monkeypatch
):
    """
    A8 regression test:
    Adding (or removing) rows to an already-discounted open transaction MUST recalculate
    the discount cleanly from scratch using `pre_loyalty_selling_price` — NEVER compounding
    the discount onto previously discounted `selling_price` values, even if the caller resends
    the discounted `selling_price` for untouched rows.
    """
    monkeypatch.setattr(
        settings,
        "LOYALTY_REDEMPTION_TIERS",
        [
            {
                "code": "TIER_1000_10PCT",
                "points_required": 1000,
                "discount_type": "PERCENTAGE",
                "discount_value": 10.0,
                "max_discount_amount": 50.0,
                "button_label": "Sconto 10% max 50€",
                "display_text": "Sconto 10% (fino a 50 €)",
                "active": True,
            },
        ],
    )
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409988001",
        first_name="Marco",
        last_name="Neri",
        initial_points=1500,
    )
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )

    # Step 1: Row 1 (70 EUR) + redeem 10% -> 63.00 EUR (pre_loyalty=70.00)
    r1 = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-28",
            "customer_id": customer.id,
            "items": [{"starting_price": 80.00, "selling_price": 70.00, "excel_file_column": 0}],
        },
    )
    assert r1.status_code == 201
    tx_id = r1.json()["id"]

    tap = client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_1000_10PCT"},
    )
    assert tap.status_code == 200
    assert tap.json()["action"] == "discount_redeemed"

    tx = client.get(f"/api/v1/transactions/{tx_id}").json()
    # 10% on full list price (PL = 80.00) = 8.00 -> 70.00 - 8.00 = 62.00 (pre_loyalty = 70.00)
    assert Decimal(tx["loyalty_discount_amount"]) == Decimal("8.00")
    assert Decimal(tx["items"][0]["selling_price"]) == Decimal("62.00")
    assert Decimal(tx["items"][0]["pre_loyalty_selling_price"]) == Decimal("70.00")

    # Step 2: Add Row 2 (PL=50, sell=45), deliberately resending Row 1's ALREADY-DISCOUNTED 62.00 EUR!
    # Backend guard MUST detect unchanged discounted price and start from pre_loyalty 70.00 EUR.
    # Full list price = 80 + 50 = 130 -> 10% = 13.00 EUR -> [8.00, 5.00] -> [62.00, 40.00]
    p2 = client.patch(
        f"/api/v1/transactions/{tx_id}",
        json={
            "items": [
                {
                    "id": tx["items"][0]["id"],
                    "starting_price": 80.00,
                    "selling_price": 62.00,  # deliberately discounted price!
                    "excel_file_column": 0,
                },
                {"starting_price": 50.00, "selling_price": 45.00, "excel_file_column": 1},
            ]
        },
    )
    assert p2.status_code == 200
    tx2 = p2.json()
    assert Decimal(tx2["loyalty_discount_amount"]) == Decimal("13.00")
    assert [Decimal(i["pre_loyalty_selling_price"]) for i in tx2["items"]] == [
        Decimal("70.00"),
        Decimal("45.00"),
    ]
    assert [Decimal(i["selling_price"]) for i in tx2["items"]] == [
        Decimal("62.00"),
        Decimal("40.00"),
    ]

    # Step 3: Add Row 3 (PL=40, sell=40) + Row 4 (-20 EUR return) using pre_loyalty_selling_price
    # List prices: 80 + 50 + 40 = 170; Return: 20 -> T_list_netto = 150 -> 10% = 15.00 EUR
    # Pre-loyalty purchases: 70 + 45 + 40 = 155 -> post-discount purchase sum = 140.00 EUR
    p3 = client.patch(
        f"/api/v1/transactions/{tx_id}",
        json={
            "items": [
                {
                    "id": tx2["items"][0]["id"],
                    "starting_price": 80.00,
                    "selling_price": float(tx2["items"][0]["pre_loyalty_selling_price"]),
                    "excel_file_column": 0,
                },
                {
                    "id": tx2["items"][1]["id"],
                    "starting_price": 50.00,
                    "selling_price": float(tx2["items"][1]["pre_loyalty_selling_price"]),
                    "excel_file_column": 1,
                },
                {"starting_price": 40.00, "selling_price": 40.00, "excel_file_column": 2},
                {"starting_price": -20.00, "selling_price": -20.00, "excel_file_column": 0},
            ]
        },
    )
    assert p3.status_code == 200
    tx3 = p3.json()
    assert Decimal(tx3["loyalty_discount_amount"]) == Decimal("15.00")
    purchase_items = [i for i in tx3["items"] if not i["is_exchange"]]
    return_items = [i for i in tx3["items"] if i["is_exchange"]]
    assert [Decimal(i["pre_loyalty_selling_price"]) for i in purchase_items] == [
        Decimal("70.00"),
        Decimal("45.00"),
        Decimal("40.00"),
    ]
    assert sum(Decimal(i["selling_price"]) for i in purchase_items) == Decimal("140.00")
    assert len(return_items) == 1
    assert Decimal(return_items[0]["selling_price"]) == Decimal("-20.00")

    # Step 4: Removing the return row recalculates cleanly to 10% of 170.00 = 17.00 EUR (155 - 17 = 138.00)!
    p4 = client.patch(
        f"/api/v1/transactions/{tx_id}",
        json={
            "items": [
                {
                    "id": i["id"],
                    "starting_price": float(i["starting_price"]),
                    "selling_price": float(i["selling_price"]),  # even sending discounted works!
                    "excel_file_column": i["excel_file_column"],
                }
                for i in purchase_items
            ]
        },
    )
    assert p4.status_code == 200
    tx4 = p4.json()
    assert Decimal(tx4["loyalty_discount_amount"]) == Decimal("17.00")
    assert [Decimal(i["pre_loyalty_selling_price"]) for i in tx4["items"]] == [
        Decimal("70.00"),
        Decimal("45.00"),
        Decimal("40.00"),
    ]
    assert sum(Decimal(i["selling_price"]) for i in tx4["items"]) == Decimal("138.00")


def test_a6_detach_item_from_open_transaction_recalculates_discount_from_scratch(
    db_session: Session, monkeypatch
):
    """
    A6 test: POST /api/v1/transactions/{id}/items/{sale_id}/detach ("Separa transazione")
    detaches the last row into a standalone unlinked sale with its full restored pre-loyalty price,
    and recalculates the active discount cleanly from scratch on the remaining rows.
    """
    monkeypatch.setattr(
        settings,
        "LOYALTY_REDEMPTION_TIERS",
        [
            {
                "code": "TIER_500_5PCT",
                "points_required": 500,
                "discount_type": "PERCENTAGE",
                "discount_value": 5.0,
                "max_discount_amount": 25.0,
                "button_label": "Sconto 5% max 25€",
                "display_text": "Sconto 5% (fino a 25 €)",
                "active": True,
            },
        ],
    )
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409988002",
        first_name="Elena",
        last_name="Verdi",
        initial_points=600,
    )
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )

    res = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-28",
            "customer_id": customer.id,
            "items": [
                {"starting_price": 100.00, "selling_price": 100.00, "excel_file_column": 0},
                {"starting_price": 60.00, "selling_price": 60.00, "excel_file_column": 1},
            ],
        },
    )
    tx_id = res.json()["id"]
    last_sale_id = res.json()["items"][1]["id"]

    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_500_5PCT"},
    )
    # 5% of 160 = 8.00 -> [95.00, 57.00]
    tx_before = client.get(f"/api/v1/transactions/{tx_id}").json()
    assert Decimal(tx_before["loyalty_discount_amount"]) == Decimal("8.00")

    # Detach row 2 (60 EUR)
    detach_res = client.post(f"/api/v1/transactions/{tx_id}/items/{last_sale_id}/detach")
    assert detach_res.status_code == 200
    tx_after = detach_res.json()
    assert len(tx_after["items"]) == 1
    assert Decimal(tx_after["loyalty_discount_amount"]) == Decimal("5.00")
    assert Decimal(tx_after["items"][0]["pre_loyalty_selling_price"]) == Decimal("100.00")
    assert Decimal(tx_after["items"][0]["selling_price"]) == Decimal("95.00")

    # Detached row is now standalone unlinked with restored full price 60.00 EUR
    db_session.expire_all()
    detached_row = db_session.get(ExcelSale, last_sale_id)
    assert detached_row is not None
    assert detached_row.transaction_id is None
    assert detached_row.customer_phone is None
    assert detached_row.pii_cleaned is True
    assert Decimal(str(detached_row.selling_price)) == Decimal("60.0")

    # Trying to detach the sole remaining item -> 400
    only_sale_id = tx_after["items"][0]["id"]
    assert client.post(f"/api/v1/transactions/{tx_id}/items/{only_sale_id}/detach").status_code == 400


def test_a10_unlink_customer_splits_rows_and_reassociate_auto_merges(
    db_session: Session, monkeypatch
):
    """
    A10 test:
    1. Unlinking Customer A from a 3-row open transaction via POST /unlink-customer restores
       all pre-loyalty prices, releases the discount back to AVAILABLE, deletes the Transaction
       container, and splits all 3 rows into standalone unlinked sales.
    2. Inverse flow: associating those 3 unlinked rows to Customer B via POST /from-excel-sales
       one by one automatically merges them into a single open Transaction for Customer B and
       recalculates any active discount from scratch!
    """
    monkeypatch.setattr(
        settings,
        "LOYALTY_REDEMPTION_TIERS",
        [
            {
                "code": "TIER_500_5PCT",
                "points_required": 500,
                "discount_type": "PERCENTAGE",
                "discount_value": 5.0,
                "max_discount_amount": 25.0,
                "button_label": "Sconto 5% max 25€",
                "display_text": "Sconto 5% (fino a 25 €)",
                "active": True,
            },
        ],
    )
    client = TestClient(app)
    cust_a = _create_active_customer(
        db_session, phone="3409988010", first_name="Anna", last_name="A", initial_points=600
    )
    cust_b = _create_active_customer(
        db_session, phone="3409988011", first_name="Bruno", last_name="B", initial_points=600
    )
    client.post(f"/api/v1/customers/{cust_a.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})
    client.post(f"/api/v1/customers/{cust_b.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})

    # 1. Create 3-row open tx for Customer A + redeem 5% discount
    res = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-28",
            "customer_id": cust_a.id,
            "items": [
                {"starting_price": 40.00, "selling_price": 40.00, "excel_file_column": 0},
                {"starting_price": 60.00, "selling_price": 60.00, "excel_file_column": 1},
                {"starting_price": 100.00, "selling_price": 100.00, "excel_file_column": 2},
            ],
        },
    )
    tx_a_id = res.json()["id"]
    sale_ids = [i["id"] for i in res.json()["items"]]
    client.post(f"/api/v1/customers/{cust_a.id}/mock-whatsapp-tap", json={"button_payload": "DISC:TIER_500_5PCT"})

    # Unlink Customer A -> splits into 3 standalone unlinked sales
    unlink = client.post(f"/api/v1/transactions/{tx_a_id}/unlink-customer")
    assert unlink.status_code == 200
    assert unlink.json()["detached_sale_ids"] == sale_ids
    assert client.get(f"/api/v1/transactions/{tx_a_id}").status_code == 404

    db_session.expire_all()
    restored = [db_session.get(ExcelSale, sid) for sid in sale_ids]
    assert all(r is not None and r.transaction_id is None and r.customer_phone is None for r in restored)
    assert [Decimal(str(r.selling_price)) for r in restored] == [
        Decimal("40.0"),
        Decimal("60.0"),
        Decimal("100.0"),
    ]
    cust_a_detail = client.get(f"/api/v1/customers/{cust_a.id}").json()
    assert any(
        d["discount_rule_code"] == "TIER_500_5PCT" and d["status"] == "AVAILABLE"
        for d in cust_a_detail["discounts"]
    )

    # 2. Inverse flow: link sale 1 to Customer B -> creates open tx; redeem 5%; link sale 2 & 3 -> auto-merge!
    m1 = client.post(
        "/api/v1/transactions/from-excel-sales",
        json={"excel_sale_ids": [sale_ids[0]], "customer_id": cust_b.id},
    )
    assert m1.status_code == 201
    tx_b_id = m1.json()["id"]

    client.post(f"/api/v1/customers/{cust_b.id}/mock-whatsapp-tap", json={"button_payload": "DISC:TIER_500_5PCT"})

    m2 = client.post(
        "/api/v1/transactions/from-excel-sales",
        json={"excel_sale_ids": [sale_ids[1]], "customer_id": cust_b.id},
    )
    assert m2.status_code == 201
    assert m2.json()["id"] == tx_b_id
    assert len(m2.json()["items"]) == 2
    assert Decimal(m2.json()["loyalty_discount_amount"]) == Decimal("5.00")  # 5% of (40 + 60)

    m3 = client.post(
        "/api/v1/transactions/from-excel-sales",
        json={"excel_sale_ids": [sale_ids[2]], "customer_id": cust_b.id},
    )
    assert m3.status_code == 201
    assert m3.json()["id"] == tx_b_id
    assert len(m3.json()["items"]) == 3
    assert Decimal(m3.json()["loyalty_discount_amount"]) == Decimal("10.00")  # 5% of (40 + 60 + 100)
    assert [Decimal(i["pre_loyalty_selling_price"]) for i in m3.json()["items"]] == [
        Decimal("40.00"),
        Decimal("60.00"),
        Decimal("100.00"),
    ]
    assert sum(Decimal(i["selling_price"]) for i in m3.json()["items"]) == Decimal("190.00")


def test_a11_meta_flow_payload_checkbox_and_date_coercion(db_session: Session):
    """
    A11 test: verifies `_parse_flow_dict` handles real Meta WhatsApp Flow formats:
    - CheckboxGroup arrays (`terms_accepted: ["accepted"]`, `consents: ["marketing"]`)
    - European `DD/MM/YYYY` and epoch-ms `birth_date` values
    """
    from src.services.customer_onboarding_service import _parse_flow_dict

    parsed_eu = _parse_flow_dict(
        {
            "flow_token": "tok_eu",
            "first_name": "Luca",
            "last_name": "Sarti",
            "birth_date": "15/06/1992",
            "address": "Via Roma 10, Trieste",
            "terms_accepted": ["accepted"],
            "consents": ["marketing"],
        },
        sender_phone="393801464068",
    )
    assert parsed_eu.birth_date == date(1992, 6, 15)
    assert parsed_eu.terms_accepted is True
    assert parsed_eu.consent_marketing is True
    assert parsed_eu.consent_profiling is False
    assert parsed_eu.phone_number == "393801464068"

    parsed_epoch = _parse_flow_dict(
        {
            "flow_token": "tok_epoch",
            "first_name": "Luca",
            "last_name": "Sarti",
            "birth_date": "631152000000",  # 1990-01-01T00:00:00Z in ms
            "address": "Via Roma 10, Trieste",
            "terms_accepted": "true",
            "consent_marketing": [],
            "consent_profiling": ["profiling"],
        }
    )
    assert parsed_epoch.birth_date == date(1990, 1, 1)
    assert parsed_epoch.terms_accepted is True
    assert parsed_epoch.consent_marketing is False
    assert parsed_epoch.consent_profiling is True


def test_a6_percentage_discount_computed_on_full_list_price_starting_price(
    db_session: Session, monkeypatch
):
    """
    A6 rule verification:
    Full list price (PL / starting_price) = 700 EUR, cash discounted selling_price = 600 EUR.
    Redeeming a 10% loyalty discount (no cap) deducts 10% of 700 = 70 EUR from 600 EUR -> 530 EUR,
    with base_cash_discount = 100 EUR and pre_loyalty_selling_price = 600 EUR.
    """
    monkeypatch.setattr(
        settings,
        "LOYALTY_REDEMPTION_TIERS",
        [
            {
                "code": "TIER_1000_10PCT_NOCAP",
                "points_required": 1000,
                "discount_type": "PERCENTAGE",
                "discount_value": 10.0,
                "button_label": "Sconto 10%",
                "display_text": "Sconto 10% sul listino",
                "active": True,
            },
        ],
    )
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409988050",
        first_name="Chiara",
        last_name="Bianchi",
        initial_points=1200,
    )
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )

    res = client.post(
        "/api/v1/transactions",
        json={
            "date": "2026-11-29",
            "customer_id": customer.id,
            "items": [
                {"starting_price": 700.00, "selling_price": 600.00, "excel_file_column": 0}
            ],
        },
    )
    assert res.status_code == 201
    tx_id = res.json()["id"]

    tap = client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_1000_10PCT_NOCAP"},
    )
    assert tap.status_code == 200
    assert tap.json()["action"] == "discount_redeemed"

    tx = client.get(f"/api/v1/transactions/{tx_id}").json()
    assert Decimal(tx["loyalty_discount_amount"]) == Decimal("70.00")
    assert Decimal(tx["net_payable"]) == Decimal("530.00")
    assert Decimal(tx["base_cash_discount"]) == Decimal("100.00")
    assert Decimal(tx["items"][0]["pre_loyalty_selling_price"]) == Decimal("600.00")
    assert Decimal(tx["items"][0]["selling_price"]) == Decimal("530.00")


def test_a8_max_three_available_discounts_prunes_superseded_lower_tiers(
    db_session: Session, monkeypatch
):
    """
    A8 regression test:
    When a customer previously held an AVAILABLE lower-tier discount (e.g. 500 pt)
    and later earns enough points to unlock 4 active tiers (500, 750, 1000, 1500),
    re-evaluation and SHOW_DISCOUNTS MUST prune the superseded 4th tier so strictly
    at most 3 AVAILABLE discounts exist in the DB and customer detail.
    """
    monkeypatch.setattr(
        settings,
        "LOYALTY_REDEMPTION_TIERS",
        [
            {"code": "T500", "points_required": 500, "discount_type": "PERCENTAGE", "discount_value": 5.0, "max_discount_amount": 25.0, "button_label": "Sconto 5%", "display_text": "Sconto 5%", "active": True},
            {"code": "T750", "points_required": 750, "discount_type": "FIXED", "discount_value": 5.0, "button_label": "Sconto 5€", "display_text": "Sconto 5€", "active": True},
            {"code": "T1000", "points_required": 1000, "discount_type": "PERCENTAGE", "discount_value": 10.0, "max_discount_amount": 50.0, "button_label": "Sconto 10%", "display_text": "Sconto 10%", "active": True},
            {"code": "T1500", "points_required": 1500, "discount_type": "PERCENTAGE", "discount_value": 20.0, "max_discount_amount": 100.0, "button_label": "Sconto 20%", "display_text": "Sconto 20%", "active": True},
        ],
    )
    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409988051",
        first_name="Mario",
        last_name="Test",
        initial_points=600,
    )

    # At 600 pt: only T500 is unlocked and created as AVAILABLE
    client.post(f"/api/v1/customers/{customer.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})
    d1 = client.get(f"/api/v1/customers/{customer.id}").json()
    avail1 = [d["discount_rule_code"] for d in d1["discounts"] if d["status"] == "AVAILABLE"]
    assert avail1 == ["T500"]

    # Customer jumps to 2600 pt -> unlocks all 4 tiers, taps SHOW_DISCOUNTS
    client.post(f"/api/v1/customers/{customer.id}/points-adjustment", json={"points_delta": 2000})
    client.post(f"/api/v1/customers/{customer.id}/mock-whatsapp-tap", json={"button_payload": "SHOW_DISCOUNTS"})

    d2 = client.get(f"/api/v1/customers/{customer.id}").json()
    avail2 = sorted([d["discount_rule_code"] for d in d2["discounts"] if d["status"] == "AVAILABLE"])
    assert len(avail2) == 3
    assert avail2 == ["T1000", "T1500", "T750"]


def test_a12_3_outside_window_tap_resends_fresh_clickable_discount_menu(
    db_session: Session,
):
    """
    A12.3 regression test:
    When a customer taps a discount Quick Reply button outside an open transaction window,
    LTDB sends `discount_outside_window` AND immediately re-sends a fresh interactive
    `discount_menu` message with active clickable Quick Reply buttons.
    """
    from src.services.whatsapp_service import mock_whatsapp_provider

    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409988052",
        first_name="Luca",
        last_name="Live",
        initial_points=1200,
    )
    mock_whatsapp_provider.clear_outbox()

    # Pre-activate discounts
    client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "SHOW_DISCOUNTS"},
    )
    mock_whatsapp_provider.clear_outbox()

    # Tap discount while NO open transaction window exists
    tap = client.post(
        f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
        json={"button_payload": "DISC:TIER_1000_10PCT"},
    )
    assert tap.status_code == 200
    assert tap.json()["action"] == "outside_window"
    assert tap.json()["template_sent"] == "discount_outside_window"

    # Outbox MUST contain 2 messages in order:
    # 1. `discount_outside_window` text notice
    # 2. Fresh interactive `discount_menu` with active Quick Reply buttons
    sent_keys = [m["template_key"] for m in mock_whatsapp_provider.outbox]
    assert sent_keys == ["discount_outside_window", "discount_menu"]
    buttons = mock_whatsapp_provider.outbox[1]["payload"]["interactive"]["action"]["buttons"]
    button_ids = [b["reply"]["id"] for b in buttons]
    assert "DISC:TIER_1000_10PCT" in button_ids
    assert "DISC:TIER_500_5PCT" in button_ids


def test_manual_points_adjustment_sends_post_purchase_whatsapp_summary(
    db_session: Session,
):
    """
    Verifies that a manual points adjustment (`POST /api/v1/customers/{id}/points-adjustment`)
    sends the exact same `post_purchase_summary` WhatsApp message as a completed purchase
    with the customer's name and updated points balance.
    """
    from src.services.whatsapp_service import mock_whatsapp_provider

    client = TestClient(app)
    customer = _create_active_customer(
        db_session,
        phone="3409988099",
        first_name="Chiara",
        last_name="Conti",
        initial_points=300,
    )
    mock_whatsapp_provider.clear_outbox()

    # 1. Positive manual adjustment (+250 -> 550 pt) with explicit send_notification=True (CR-02)
    res_plus = client.post(
        f"/api/v1/customers/{customer.id}/points-adjustment",
        json={"points_delta": 250, "send_notification": True},
    )
    assert res_plus.status_code == 200
    assert res_plus.json()["points_balance"] == 550
    assert len(mock_whatsapp_provider.outbox) == 1
    msg1 = mock_whatsapp_provider.outbox[0]
    assert msg1["template_key"] == "post_purchase_summary"
    assert msg1["recipient"] == "393409988099"
    assert msg1["customer_name"] == "Chiara"
    assert msg1["points_balance"] == 550

    # 2. Negative manual adjustment (-150 -> 400 pt) with explicit send_notification=True (CR-02)
    mock_whatsapp_provider.clear_outbox()
    res_minus = client.post(
        f"/api/v1/customers/{customer.id}/points-adjustment",
        json={"points_delta": -150, "send_notification": True},
    )
    assert res_minus.status_code == 200
    assert res_minus.json()["points_balance"] == 400
    assert len(mock_whatsapp_provider.outbox) == 1
    msg2 = mock_whatsapp_provider.outbox[0]
    assert msg2["template_key"] == "post_purchase_summary"
    assert msg2["customer_name"] == "Chiara"
    assert msg2["points_balance"] == 400



