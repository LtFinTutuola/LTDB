"""
tests/test_crm_post_golive_evolutions.py
----------------------------------------
Comprehensive test suite for post-go-live CRM & Loyalty evolutions:
- CR-01: Stackable vs non-stackable promotional discounts (`stackable` config flag,
  5 mandatory single/multi-item numeric scenarios, FIXED & capped PERCENTAGE tiers,
  `loyalty_discount_amount` vs `base_cash_discount` semantics, WhatsApp rejection + fresh menu,
  and automatic revocation + points restoration + WhatsApp notification on open-window cart edits).
- CR-02: Optional WhatsApp notification flag on manual points adjustment (`send_notification`
  default OFF, ACTIVE-only enforcement, RBAC `cassa` + `admin`, `base` blocked).
- CR-03: Permanent customer hard deletion (`DELETE /api/v1/customers/{id}` allowed ONLY for
  0 transactions AND 0 loyalty_point_ledger movements across all statuses including ANONYMIZED,
  `can_hard_delete` / `hard_delete_block_reason` metadata, RBAC `cassa` + `admin`, `base` blocked).
"""
from datetime import date, datetime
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
    CustomerDiscount,
    CustomerDiscountStatus,
    CustomerIdentificationStatus,
    CustomerStatus,
    LoyaltyLedgerReason,
    LoyaltyPointLedger,
    Transaction,
    TransactionWindowMode,
)
from src.models.excel_sales import ExcelSale
from src.repositories.crm_repo import crm_customer_repo
from src.schemas.excel_sales import ExcelRowPushItem, ExcelSaleStatus
from src.services import (
    customer_discount_service,
    excel_synchronization_service,
    loyalty_service,
)
from src.services.transaction_window_service import (
    cancel_all_window_timers,
    close_transaction,
    open_or_extend_transaction_window,
)
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _cleanup_wa_and_timers():
    mock_whatsapp_provider.clear_outbox()
    cancel_all_window_timers()
    orig_tiers = list(settings.LOYALTY_REDEMPTION_TIERS or [])
    orig_provider = settings.WHATSAPP_PROVIDER
    settings.WHATSAPP_PROVIDER = "mock"
    yield
    settings.LOYALTY_REDEMPTION_TIERS = orig_tiers
    settings.WHATSAPP_PROVIDER = orig_provider
    mock_whatsapp_provider.clear_outbox()
    cancel_all_window_timers()


def _create_customer(
    db: Session,
    phone: str = "3405550001",
    first_name: str = "Luca",
    last_name: str = "Bianchi",
    status: CustomerStatus = CustomerStatus.ACTIVE,
    initial_points: int = 0,
) -> Customer:
    now = datetime(2026, 12, 11, 10, 0, 0)
    customer = Customer(
        phone_number=phone,
        first_name=first_name,
        last_name=last_name,
        birth_date=date(1990, 5, 10),
        address="Via Roma 10, Trieste",
        status=status,
        terms_accepted_at=now if status == CustomerStatus.ACTIVE else None,
        consent_marketing=True,
        consent_profiling=False,
        consent_updated_at=now,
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


def _open_tx_with_items(
    db: Session,
    customer: Customer,
    items: list[tuple[float, float]],
    tx_date: date = date(2026, 12, 11),
) -> Transaction:
    """Creates an open confirmed transaction with `(starting_price, selling_price)` items."""
    tx = Transaction(
        date=tx_date,
        customer_id=customer.id,
        loyalty_discount_amount=Decimal("0.00"),
        discount_rule_code=None,
        identification_status=CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED,
        window_mode=TransactionWindowMode.MANUAL,
    )
    db.add(tx)
    db.flush()
    next_idx = loyalty_service._next_available_excel_row_index(db, tx_date)
    for offset, (sp, sell) in enumerate(items):
        db.add(
            ExcelSale(
                date=tx_date,
                excel_row_index=next_idx + offset,
                excel_file_column=0,
                status=ExcelSaleStatus.ORPHAN,
                starting_price=sp,
                selling_price=sell,
                is_exchange=False,
                customer_phone=customer.phone_number,
                transaction_id=tx.id,
                pii_cleaned=False,
            )
        )
    db.flush()
    db.refresh(tx)
    open_or_extend_transaction_window(db, tx, mode=TransactionWindowMode.MANUAL)
    db.commit()
    db.refresh(tx)
    return tx


def _override_user_role(role: str):
    user = AuthUser(id=f"u-{role}", username=f"user_{role}", role=role, token_version=1)

    async def _dep():
        current_user_var.set(user)
        return user

    return _dep


# ===========================================================================
# CR-01: Stackable vs Non-Stackable Promotional Discounts
# ===========================================================================


def test_cr01_loyalty_settings_stackable_persistence(tmp_path, monkeypatch):
    """Verifies GET/PUT /api/v1/settings/loyalty persists and hot-reloads `stackable`."""
    from src.routers import settings_router

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("loyalty:\n  earning_euro_per_point: 1.0\n", encoding="utf-8")
    monkeypatch.setattr(settings_router, "CONFIG_YAML_PATH", cfg_file)

    client = TestClient(app)
    payload = {
        "earning_euro_per_point": 1.0,
        "birthday_multiplier": 2,
        "birthday_window_days": 3,
        "max_discount_buttons": 3,
        "redemption_window_seconds": 90,
        "pending_confirmation_timeout_seconds": 90,
        "manual_window_max_minutes": 30,
        "redemption_tiers": [
            {
                "code": "PROMO_LAUNCH_20",
                "points_required": 500,
                "discount_type": "PERCENTAGE",
                "discount_value": 20.0,
                "max_discount_amount": 100.0,
                "button_label": "Sconto 20%",
                "display_text": "Sconto 20% Lancio",
                "active": True,
                "stackable": False,
            },
            {
                "code": "PROMO_STACK_10",
                "points_required": 1000,
                "discount_type": "PERCENTAGE",
                "discount_value": 10.0,
                "button_label": "Sconto 10% cum.",
                "display_text": "Sconto 10% Cumulabile",
                "active": True,
                "stackable": True,
            },
        ],
    }

    put_res = client.put("/api/v1/settings/loyalty", json=payload)
    assert put_res.status_code == 200
    tiers_out = {t["code"]: t for t in put_res.json()["redemption_tiers"]}
    assert tiers_out["PROMO_LAUNCH_20"]["stackable"] is False
    assert tiers_out["PROMO_STACK_10"]["stackable"] is True

    get_res = client.get("/api/v1/settings/loyalty")
    assert get_res.status_code == 200
    tiers_get = {t["code"]: t for t in get_res.json()["redemption_tiers"]}
    assert tiers_get["PROMO_LAUNCH_20"]["stackable"] is False
    assert tiers_get["PROMO_STACK_10"]["stackable"] is True


@pytest.mark.parametrize(
    "scenario_name,items,discount_pct,expected_action,expected_total,expected_loyalty_disc,expected_cash_disc,expected_points_consumed",
    [
        # Scenario 1: Single item - promo strictly better (100 list, 90 cash, -20% => 80 < 90 -> ACCEPTED)
        ("single_better", [(100.0, 90.0)], 20.0, "discount_redeemed", Decimal("80.00"), Decimal("20.00"), Decimal("0.00"), True),
        # Scenario 2: Single item - promo worse (100 list, 90 cash, -5% => 95 >= 90 -> REJECTED)
        ("single_worse", [(100.0, 90.0)], 5.0, "rejected_not_stackable", Decimal("90.00"), Decimal("0.00"), Decimal("10.00"), False),
        # Scenario 3: Single item - exact tie (100 list, 80 cash, -20% => 80 >= 80 -> REJECTED)
        ("single_exact_tie", [(100.0, 80.0)], 20.0, "rejected_not_stackable", Decimal("80.00"), Decimal("0.00"), Decimal("20.00"), False),
        # Scenario 4: Mixed cart - avg cash discount (-25%) > promo (-20%): 160 >= 150 -> REJECTED IN BLOCK
        ("mixed_cart_rejected", [(100.0, 100.0), (100.0, 50.0)], 20.0, "rejected_not_stackable", Decimal("150.00"), Decimal("0.00"), Decimal("50.00"), False),
        # Scenario 5: Mixed cart - promo (-20%) > avg cash discount (-5%): 160 < 190 -> ACCEPTED IN BLOCK
        ("mixed_cart_accepted", [(100.0, 100.0), (100.0, 90.0)], 20.0, "discount_redeemed", Decimal("160.00"), Decimal("40.00"), Decimal("0.00"), True),
    ],
)
def test_cr01_non_stackable_mandatory_matrix(
    db_session: Session,
    scenario_name,
    items,
    discount_pct,
    expected_action,
    expected_total,
    expected_loyalty_disc,
    expected_cash_disc,
    expected_points_consumed,
):
    """Validates all 5 mandatory CR-01 numeric scenarios, points earning, and WhatsApp feedback."""
    tier_code = f"NS_{int(discount_pct)}PCT"
    settings.LOYALTY_REDEMPTION_TIERS = [
        {
            "code": tier_code,
            "points_required": 500,
            "discount_type": "PERCENTAGE",
            "discount_value": discount_pct,
            "button_label": f"Sconto {int(discount_pct)}%",
            "display_text": f"Sconto {int(discount_pct)}% Non Cumulabile",
            "active": True,
            "stackable": False,
        }
    ]
    cust = _create_customer(db_session, phone="3405551001", initial_points=600)
    tx = _open_tx_with_items(db_session, cust, items)

    # Pre-activate discount via SHOW_DISCOUNTS
    customer_discount_service.handle_show_discounts(db_session, cust.phone_number)
    mock_whatsapp_provider.clear_outbox()

    res = customer_discount_service.handle_redeem_discount(
        db_session, cust.phone_number, tier_code
    )
    assert res["action"] == expected_action

    db_session.refresh(tx)
    tx_out = loyalty_service.serialize_transaction(db_session, tx)
    assert tx_out.net_payable == expected_total
    assert tx_out.loyalty_discount_amount == expected_loyalty_disc
    assert tx_out.base_cash_discount == expected_cash_disc

    effective_pts = crm_customer_repo.get_effective_available_points(db_session, cust.id)
    if expected_points_consumed:
        assert effective_pts == 100
        assert res["template_sent"] == "discount_activated"
    else:
        assert effective_pts == 600
        assert res["template_sent"] == "discount_rejected_not_stackable"
        # Fresh discount menu must also be re-sent so WhatsApp buttons remain clickable
        template_keys = [m["template_key"] for m in mock_whatsapp_provider.outbox]
        assert "discount_rejected_not_stackable" in template_keys
        assert "discount_menu" in template_keys

    # Close transaction and verify earned points are calculated strictly on final net_payable
    close_transaction(db_session, str(tx.id), reason="MANUAL")
    final_balance = crm_customer_repo.get_points_balance(db_session, cust.id)
    expected_earned = int(expected_total)
    expected_final = (600 - 500 + expected_earned) if expected_points_consumed else (600 + expected_earned)
    assert final_balance == expected_final


def test_cr01_stackable_vs_non_stackable_cap_and_fixed(db_session: Session):
    """
    Verifies:
    - Stackable tier: 100 -> 90 cash -> -20% stackable => 70 total, 20 loyalty_discount, 10 base_cash_discount.
    - Non-stackable capped PERCENTAGE tier: cap makes promo worse than cash discount -> rejected.
    - Non-stackable FIXED tier: strictly better -> accepted; tie -> rejected.
    """
    settings.LOYALTY_REDEMPTION_TIERS = [
        {
            "code": "STACK_20",
            "points_required": 500,
            "discount_type": "PERCENTAGE",
            "discount_value": 20.0,
            "button_label": "Sconto 20% cum.",
            "display_text": "Sconto 20% Cumulabile",
            "active": True,
            "stackable": True,
        },
        {
            "code": "NS_CAP_30",
            "points_required": 500,
            "discount_type": "PERCENTAGE",
            "discount_value": 20.0,
            "max_discount_amount": 30.0,
            "button_label": "20% max 30€",
            "display_text": "Sconto 20% max 30€",
            "active": True,
            "stackable": False,
        },
        {
            "code": "NS_FIXED_15",
            "points_required": 500,
            "discount_type": "FIXED",
            "discount_value": 15.0,
            "button_label": "Sconto 15€",
            "display_text": "Sconto fisso 15€",
            "active": True,
            "stackable": False,
        },
    ]

    # 1. Stackable 20% on 100 list / 90 cash -> 70 final, 20 loyalty, 10 cash
    c1 = _create_customer(db_session, phone="3405551011", initial_points=600)
    tx1 = _open_tx_with_items(db_session, c1, [(100.0, 90.0)])
    customer_discount_service.handle_show_discounts(db_session, c1.phone_number)
    res1 = customer_discount_service.handle_redeem_discount(db_session, c1.phone_number, "STACK_20")
    assert res1["action"] == "discount_redeemed"
    db_session.refresh(tx1)
    out1 = loyalty_service.serialize_transaction(db_session, tx1)
    assert out1.net_payable == Decimal("70.00")
    assert out1.loyalty_discount_amount == Decimal("20.00")
    assert out1.base_cash_discount == Decimal("10.00")

    # 2. Non-stackable 20% cap 30€ on 500 list / 460 cash (-40€ cash): promo gives 470 >= 460 -> REJECTED
    c2 = _create_customer(db_session, phone="3405551012", initial_points=600)
    tx2 = _open_tx_with_items(db_session, c2, [(500.0, 460.0)])
    customer_discount_service.handle_show_discounts(db_session, c2.phone_number)
    res2 = customer_discount_service.handle_redeem_discount(db_session, c2.phone_number, "NS_CAP_30")
    assert res2["action"] == "rejected_not_stackable"
    db_session.refresh(tx2)
    assert loyalty_service.serialize_transaction(db_session, tx2).net_payable == Decimal("460.00")

    # 3. Non-stackable FIXED 15€ on 100 list / 90 cash -> 85 < 90 -> ACCEPTED (loyalty=15, cash=0)
    c3 = _create_customer(db_session, phone="3405551013", initial_points=600)
    tx3 = _open_tx_with_items(db_session, c3, [(100.0, 90.0)])
    customer_discount_service.handle_show_discounts(db_session, c3.phone_number)
    res3 = customer_discount_service.handle_redeem_discount(db_session, c3.phone_number, "NS_FIXED_15")
    assert res3["action"] == "discount_redeemed"
    db_session.refresh(tx3)
    out3 = loyalty_service.serialize_transaction(db_session, tx3)
    assert out3.net_payable == Decimal("85.00")
    assert out3.loyalty_discount_amount == Decimal("15.00")
    assert out3.base_cash_discount == Decimal("0.00")


def test_cr01_open_window_excel_addition_revokes_non_stackable_and_notifies(db_session: Session):
    """
    When a non-stackable discount (-20%) is redeemed on an open Excel transaction (100/100 -> 80)
    and the cashier subsequently adds a heavily discounted item (100/50) bringing the pre-loyalty
    cart to 150€ (vs promo 160€), the engine must:
    - Automatically revoke the non-stackable discount from the transaction.
    - Restore original cash prices (100 + 50 = 150€).
    - Release CustomerDiscount back to AVAILABLE (restoring available points).
    - Send WhatsApp `discount_revoked_not_stackable` confirmation message.
    """
    settings.LOYALTY_REDEMPTION_TIERS = [
        {
            "code": "NS_20PCT",
            "points_required": 500,
            "discount_type": "PERCENTAGE",
            "discount_value": 20.0,
            "button_label": "Sconto 20%",
            "display_text": "Sconto 20% Lancio",
            "active": True,
            "stackable": False,
        }
    ]
    cust = _create_customer(db_session, phone="3405551020", initial_points=600)
    today = date(2026, 12, 11)

    # 1st + 2nd Excel save -> confirmed open transaction with Row 2 (100/100)
    row2 = ExcelRowPushItem(
        excel_row_index=2,
        excel_file_column=0,
        starting_price=100.0,
        selling_price=100.0,
        phone_number=cust.phone_number,
    )
    excel_synchronization_service.ingest_pushed_sales(db_session, [row2], today)
    excel_synchronization_service.ingest_pushed_sales(db_session, [row2], today)

    # Customer redeems non-stackable -20% via WhatsApp -> Row 2 becomes 80€
    customer_discount_service.handle_show_discounts(db_session, cust.phone_number)
    redeem_res = customer_discount_service.handle_redeem_discount(
        db_session, cust.phone_number, "NS_20PCT"
    )
    assert redeem_res["action"] == "discount_redeemed"
    assert crm_customer_repo.get_effective_available_points(db_session, cust.id) == 100

    mock_whatsapp_provider.clear_outbox()

    # Cashier adds Row 3 (100 list / 50 selling) to the same open transaction
    row2_discounted = ExcelRowPushItem(
        excel_row_index=2,
        excel_file_column=0,
        starting_price=100.0,
        selling_price=80.0,
        phone_number=cust.phone_number,
    )
    row3_heavy_disc = ExcelRowPushItem(
        excel_row_index=3,
        excel_file_column=0,
        starting_price=100.0,
        selling_price=50.0,
        phone_number=cust.phone_number,
    )
    push_res = excel_synchronization_service.ingest_pushed_sales(
        db_session, [row2_discounted, row3_heavy_disc], today
    )
    assert push_res["full_state"] is not None

    tx = db_session.query(Transaction).filter(Transaction.customer_id == cust.id).first()
    assert tx is not None
    assert tx.discount_rule_code is None
    assert Decimal(str(tx.loyalty_discount_amount)) == Decimal("0.00")

    tx_out = loyalty_service.serialize_transaction(db_session, tx)
    assert tx_out.net_payable == Decimal("150.00")
    assert tx_out.base_cash_discount == Decimal("50.00")

    # Points restored and CustomerDiscount released back to AVAILABLE
    assert crm_customer_repo.get_effective_available_points(db_session, cust.id) == 600
    disc = (
        db_session.query(CustomerDiscount)
        .filter(CustomerDiscount.customer_id == cust.id, CustomerDiscount.discount_rule_code == "NS_20PCT")
        .first()
    )
    assert disc is not None
    assert disc.status == CustomerDiscountStatus.AVAILABLE
    assert disc.transaction_id is None

    # WhatsApp confirmation message sent
    sent_keys = [m["template_key"] for m in mock_whatsapp_provider.outbox]
    assert "discount_revoked_not_stackable" in sent_keys


# ===========================================================================
# CR-02: Optional WhatsApp Notification Flag on Manual Points Adjustment
# ===========================================================================


def test_cr02_points_adjustment_notification_flag_and_status_guards(db_session: Session):
    """
    Verifies CR-02:
    - Default `send_notification` is False -> silent adjustment (0 WhatsApp messages).
    - `send_notification=True` on ACTIVE -> sends WhatsApp summary.
    - `send_notification=True` on PENDING_ONBOARDING or INACTIVE_EXPIRED -> silent (0 messages).
    - `ANONYMIZED` -> 400 Bad Request.
    - RBAC: `cassa` and `admin` allowed, `base` forbidden (403).
    """
    client = TestClient(app)
    c_active = _create_customer(db_session, phone="3405552001", status=CustomerStatus.ACTIVE)
    c_pending = _create_customer(db_session, phone="3405552002", status=CustomerStatus.PENDING_ONBOARDING)
    c_expired = _create_customer(db_session, phone="3405552003", status=CustomerStatus.INACTIVE_EXPIRED)
    c_anon = _create_customer(db_session, phone=None, status=CustomerStatus.ANONYMIZED)

    # 1. Default (omitted send_notification) -> silent
    mock_whatsapp_provider.clear_outbox()
    r1 = client.post(
        f"/api/v1/customers/{c_active.id}/points-adjustment",
        json={"points_delta": 100},
    )
    assert r1.status_code == 200
    assert r1.json()["points_balance"] == 100
    assert len(mock_whatsapp_provider.outbox) == 0

    # 2. Explicit send_notification=False -> silent
    r2 = client.post(
        f"/api/v1/customers/{c_active.id}/points-adjustment",
        json={"points_delta": 50, "send_notification": False},
    )
    assert r2.status_code == 200
    assert r2.json()["points_balance"] == 150
    assert len(mock_whatsapp_provider.outbox) == 0

    # 3. Explicit send_notification=True on ACTIVE -> sends notification
    r3 = client.post(
        f"/api/v1/customers/{c_active.id}/points-adjustment",
        json={"points_delta": 25, "send_notification": True},
    )
    assert r3.status_code == 200
    assert r3.json()["points_balance"] == 175
    assert len(mock_whatsapp_provider.outbox) == 1
    assert mock_whatsapp_provider.outbox[0]["template_key"] == "post_purchase_summary"

    # 4. send_notification=True on PENDING_ONBOARDING -> points updated, NO notification
    mock_whatsapp_provider.clear_outbox()
    r4 = client.post(
        f"/api/v1/customers/{c_pending.id}/points-adjustment",
        json={"points_delta": 40, "send_notification": True},
    )
    assert r4.status_code == 200
    assert r4.json()["points_balance"] == 40
    assert len(mock_whatsapp_provider.outbox) == 0

    # 5. send_notification=True on INACTIVE_EXPIRED -> points updated, NO notification
    r5 = client.post(
        f"/api/v1/customers/{c_expired.id}/points-adjustment",
        json={"points_delta": 30, "send_notification": True},
    )
    assert r5.status_code == 200
    assert r5.json()["points_balance"] == 30
    assert len(mock_whatsapp_provider.outbox) == 0

    # 6. ANONYMIZED -> 400
    r6 = client.post(
        f"/api/v1/customers/{c_anon.id}/points-adjustment",
        json={"points_delta": 10, "send_notification": True},
    )
    assert r6.status_code == 400

    # 7. RBAC: `cassa` allowed, `base` forbidden
    orig_override = app.dependency_overrides.get(get_current_user)
    try:
        app.dependency_overrides[get_current_user] = _override_user_role("cassa")
        r_cassa = client.post(
            f"/api/v1/customers/{c_active.id}/points-adjustment",
            json={"points_delta": 10, "send_notification": False},
        )
        assert r_cassa.status_code == 200

        app.dependency_overrides[get_current_user] = _override_user_role("base")
        r_base = client.post(
            f"/api/v1/customers/{c_active.id}/points-adjustment",
            json={"points_delta": 10, "send_notification": False},
        )
        assert r_base.status_code == 403
    finally:
        if orig_override is not None:
            app.dependency_overrides[get_current_user] = orig_override
        else:
            app.dependency_overrides.pop(get_current_user, None)


# ===========================================================================
# CR-03: Permanent Customer Deletion ("Elimina Cliente")
# ===========================================================================


def test_cr03_hard_delete_eligibility_blocks_and_rbac(db_session: Session):
    """
    Verifies CR-03:
    - Customer with 0 transactions & 0 ledger movements (including ANONYMIZED and with open
      CustomerDiscount records) can be permanently deleted (`DELETE /api/v1/customers/{id}`).
    - Customer with >= 1 transaction -> `can_hard_delete=False`, DELETE returns 409 Conflict.
    - Customer with 0 transactions but >= 1 ledger entry -> `can_hard_delete=False`, DELETE returns 409.
    - RBAC: `cassa` and `admin` allowed, `base` forbidden (403).
    """
    client = TestClient(app)

    # 1. Clean ACTIVE customer with an open accessory CustomerDiscount -> deletable
    c_clean = _create_customer(db_session, phone="3405553001", status=CustomerStatus.ACTIVE, initial_points=0)
    db_session.add(
        CustomerDiscount(
            customer_id=c_clean.id,
            discount_rule_code="TIER_500_5PCT",
            display_text="Sconto 5%",
            points_required=500,
            status=CustomerDiscountStatus.UNAVAILABLE,
        )
    )
    db_session.commit()

    det_clean = client.get(f"/api/v1/customers/{c_clean.id}")
    assert det_clean.status_code == 200
    assert det_clean.json()["can_hard_delete"] is True
    assert det_clean.json()["hard_delete_block_reason"] is None

    del_clean = client.delete(f"/api/v1/customers/{c_clean.id}")
    assert del_clean.status_code == 200
    assert del_clean.json() == {"status": "ok", "deleted_customer_id": str(c_clean.id)}
    assert db_session.query(Customer).filter(Customer.id == c_clean.id).first() is None
    assert db_session.query(CustomerDiscount).filter(CustomerDiscount.customer_id == c_clean.id).count() == 0

    # 2. ANONYMIZED customer with 0 transactions & 0 ledger movements -> deletable
    c_anon_clean = _create_customer(db_session, phone=None, status=CustomerStatus.ANONYMIZED, initial_points=0)
    det_anon = client.get(f"/api/v1/customers/{c_anon_clean.id}")
    assert det_anon.status_code == 200
    assert det_anon.json()["can_hard_delete"] is True

    del_anon = client.delete(f"/api/v1/customers/{c_anon_clean.id}")
    assert del_anon.status_code == 200
    assert db_session.query(Customer).filter(Customer.id == c_anon_clean.id).first() is None

    # 3. Customer with 0 transactions but 1 ledger movement -> BLOCKED (409)
    c_ledger = _create_customer(db_session, phone="3405553002", status=CustomerStatus.ACTIVE, initial_points=50)
    det_ledger = client.get(f"/api/v1/customers/{c_ledger.id}")
    assert det_ledger.status_code == 200
    assert det_ledger.json()["can_hard_delete"] is False
    assert "movimento punti" in (det_ledger.json()["hard_delete_block_reason"] or "")

    del_ledger = client.delete(f"/api/v1/customers/{c_ledger.id}")
    assert del_ledger.status_code == 409
    assert db_session.query(Customer).filter(Customer.id == c_ledger.id).first() is not None

    # 4. Customer with 1 transaction (even open / 0 ledger entries) -> BLOCKED (409)
    c_tx = _create_customer(db_session, phone="3405553003", status=CustomerStatus.ACTIVE, initial_points=0)
    tx = _open_tx_with_items(db_session, c_tx, [(100.0, 100.0)])
    det_tx = client.get(f"/api/v1/customers/{c_tx.id}")
    assert det_tx.status_code == 200
    assert det_tx.json()["can_hard_delete"] is False
    assert "transazione" in (det_tx.json()["hard_delete_block_reason"] or "")

    del_tx = client.delete(f"/api/v1/customers/{c_tx.id}")
    assert del_tx.status_code == 409
    # Transaction remains intact and still linked to customer
    db_session.refresh(tx)
    assert tx.customer_id == c_tx.id

    # 5. Non-existent customer -> 404
    assert client.delete("/api/v1/customers/non-existent-id").status_code == 404

    # 6. RBAC: `base` -> 403, `cassa` -> 200
    c_rbac = _create_customer(db_session, phone="3405553004", status=CustomerStatus.PENDING_ONBOARDING, initial_points=0)
    orig_override = app.dependency_overrides.get(get_current_user)
    try:
        app.dependency_overrides[get_current_user] = _override_user_role("base")
        assert client.delete(f"/api/v1/customers/{c_rbac.id}").status_code == 403

        app.dependency_overrides[get_current_user] = _override_user_role("cassa")
        assert client.delete(f"/api/v1/customers/{c_rbac.id}").status_code == 200
        assert db_session.query(Customer).filter(Customer.id == c_rbac.id).first() is None
    finally:
        if orig_override is not None:
            app.dependency_overrides[get_current_user] = orig_override
        else:
            app.dependency_overrides.pop(get_current_user, None)
