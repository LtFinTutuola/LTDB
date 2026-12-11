"""
src/services/customer_discount_service.py
-----------------------------------------
Business logic for WhatsApp loyalty discount pre-activation (`customer_discounts`)
and live redemption within an open Transaction window:
- `handle_show_discounts`: evaluates real-time ledger balance, idempotently creates/reuses
  up to 3 top unlocked `CustomerDiscount` records, and replies with Quick Reply buttons
  (or a near-miss message when no tiers are unlocked).
- `handle_redeem_discount`: validates customer status, open transaction window, 1-discount-per-tx
  rule, and real-time points balance; applies percentage+cap discount atomically, transitions
  `CustomerDiscount` to `REDEEMED`, resets the transaction window timer, and re-evaluates
  remaining discounts (`AVAILABLE` -> `UNAVAILABLE` if balance drops below threshold).
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.logger import get_logger
from src.models.crm import (
    Customer,
    CustomerDiscount,
    CustomerDiscountStatus,
    CustomerStatus,
)
from src.repositories.crm_repo import crm_customer_repo
from src.services.whatsapp_service import get_whatsapp_provider

logger = get_logger()


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_unlocked_active_tiers(
    points_balance: int,
    max_tiers: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Returns up to `max_tiers` (default `LOYALTY_MAX_DISCOUNT_BUTTONS` = 3) active percentage
    discount tiers unlocked by `points_balance`, ordered from highest `points_required` descending.
    """
    limit = (
        int(max_tiers)
        if max_tiers is not None
        else int(settings.LOYALTY_MAX_DISCOUNT_BUTTONS)
    )
    tiers = [
        dict(t)
        for t in (settings.LOYALTY_REDEMPTION_TIERS or [])
        if isinstance(t, dict)
        and bool(t.get("active", True))
        and int(t.get("points_required", 0)) <= points_balance
    ]
    tiers.sort(key=lambda t: int(t.get("points_required", 0)), reverse=True)
    return tiers[:limit]


def get_next_locked_tier(points_balance: int) -> Optional[Dict[str, Any]]:
    """
    Returns the lowest-threshold active tier that requires more points than `points_balance`
    (used for the 'near-miss' marketing message), or None if all active tiers are unlocked.
    """
    locked = [
        dict(t)
        for t in (settings.LOYALTY_REDEMPTION_TIERS or [])
        if isinstance(t, dict)
        and bool(t.get("active", True))
        and int(t.get("points_required", 0)) > points_balance
    ]
    if not locked:
        return None
    locked.sort(key=lambda t: int(t.get("points_required", 0)))
    return locked[0]


def get_active_tier_by_code(rule_code: str) -> Optional[Dict[str, Any]]:
    clean = (rule_code or "").strip()
    for t in settings.LOYALTY_REDEMPTION_TIERS or []:
        if isinstance(t, dict) and str(t.get("code")) == clean:
            return dict(t)
    return None


def reevaluate_customer_discounts(
    db: Session,
    customer_id: str,
    balance: Optional[int] = None,
) -> None:
    """
    Re-evaluates all open (`AVAILABLE` or `UNAVAILABLE`) `CustomerDiscount` records for `customer_id`:
    - Removes open records belonging to deactivated/deleted tiers.
    - Any open discount whose `points_required > current_balance` is transitioned to `UNAVAILABLE`.
    - Any open discount whose `points_required <= current_balance` is transitioned to `AVAILABLE`
      ONLY IF it belongs to the customer's top `LOYALTY_MAX_DISCOUNT_BUTTONS` (max 3) unlocked
      active tiers; lower superseded tiers are pruned so a customer never has > 3 `AVAILABLE` discounts.
    """
    if not customer_id:
        return
    current_balance = (
        int(balance)
        if balance is not None
        else crm_customer_repo.get_effective_available_points(db, customer_id)
    )
    active_tiers_map: Dict[str, Dict[str, Any]] = {
        str(t.get("code") or "").strip(): dict(t)
        for t in (settings.LOYALTY_REDEMPTION_TIERS or [])
        if isinstance(t, dict) and bool(t.get("active", True)) and t.get("code")
    }
    top_unlocked_codes = {
        str(t.get("code") or "").strip()
        for t in get_unlocked_active_tiers(current_balance)
    }

    open_discounts = (
        db.query(CustomerDiscount)
        .filter(
            CustomerDiscount.customer_id == customer_id,
            CustomerDiscount.status.in_(
                [CustomerDiscountStatus.AVAILABLE, CustomerDiscountStatus.UNAVAILABLE]
            ),
        )
        .all()
    )
    for disc in open_discounts:
        code = str(disc.discount_rule_code or "").strip()
        tier_cfg = active_tiers_map.get(code)
        if tier_cfg is None:
            db.delete(disc)
            continue

        pts_req = int(tier_cfg.get("points_required", disc.points_required))
        disp_text = str(
            tier_cfg.get("display_text") or tier_cfg.get("label") or disc.display_text or code
        ).strip()
        disc.points_required = pts_req
        disc.display_text = disp_text

        if pts_req > current_balance:
            if disc.status != CustomerDiscountStatus.UNAVAILABLE:
                disc.status = CustomerDiscountStatus.UNAVAILABLE
            db.add(disc)
        elif code in top_unlocked_codes:
            if disc.status != CustomerDiscountStatus.AVAILABLE:
                disc.status = CustomerDiscountStatus.AVAILABLE
            db.add(disc)
        else:
            # Superseded by higher unlocked tiers outside the top-N (max 3) window: prune it
            db.delete(disc)
    db.flush()


def _resend_fresh_discount_menu_if_unlocked(
    db: Session,
    customer: Customer,
    current_balance: int,
    norm_phone: str,
    trigger_reason: str,
) -> Optional[Dict[str, Any]]:
    """
    Re-sends an interactive `discount_menu` with fresh, clickable Quick Reply buttons
    after a non-consuming tap (e.g. `outside_window`), because the WhatsApp client
    disables interactive reply buttons on a bubble as soon as the user taps one.
    """
    reevaluate_customer_discounts(db, customer.id, balance=current_balance)
    top_tiers = get_unlocked_active_tiers(current_balance)
    if not top_tiers:
        db.commit()
        return None

    discount_buttons_data: List[Dict[str, Any]] = []
    for tier in top_tiers:
        disc_row = _get_or_create_open_discount(db, customer, tier)
        btn_label = str(tier.get("button_label") or tier.get("label") or tier["code"])[:20]
        discount_buttons_data.append(
            {
                "discount_id": str(disc_row.id),
                "rule_code": disc_row.discount_rule_code,
                "display_text": disc_row.display_text,
                "button_label": btn_label,
                "points_required": disc_row.points_required,
            }
        )
    db.commit()

    provider = get_whatsapp_provider()
    customer_name = (customer.first_name or "").strip() or "Cliente"
    menu_delivery = provider.send_discount_menu(
        phone_number=norm_phone,
        customer_name=customer_name,
        points_balance=current_balance,
        discounts=discount_buttons_data,
    )
    logger.log_execution(
        "customer_discount_service",
        "discount_menu_resent_after_tap",
        "ok",
        customer_id=str(customer.id),
        trigger_reason=trigger_reason,
        points_balance=current_balance,
        buttons_count=len(discount_buttons_data),
    )
    return menu_delivery


def _get_or_create_open_discount(
    db: Session,
    customer: Customer,
    tier: Dict[str, Any],
) -> CustomerDiscount:
    """
    Idempotently retrieves an existing open (`AVAILABLE` or `UNAVAILABLE`) `CustomerDiscount`
    for `(customer.id, tier['code'])`, reactivating it to `AVAILABLE`, or creates a new one.
    Protected by `uq_customer_discounts_open` partial unique index against concurrent taps.
    """
    code = str(tier["code"]).strip()
    disp_text = str(tier.get("display_text") or tier.get("label") or code).strip()
    pts_req = int(tier["points_required"])

    existing = crm_customer_repo.get_open_discount_by_rule(db, customer.id, code)
    if existing is not None:
        existing.display_text = disp_text
        existing.points_required = pts_req
        existing.status = CustomerDiscountStatus.AVAILABLE
        db.add(existing)
        db.flush()
        return existing

    try:
        with db.begin_nested():
            created = CustomerDiscount(
                customer_id=customer.id,
                discount_rule_code=code,
                display_text=disp_text,
                points_required=pts_req,
                status=CustomerDiscountStatus.AVAILABLE,
            )
            db.add(created)
            db.flush()
            return created
    except IntegrityError:
        existing_retry = crm_customer_repo.get_open_discount_by_rule(db, customer.id, code)
        if existing_retry is not None:
            existing_retry.display_text = disp_text
            existing_retry.points_required = pts_req
            existing_retry.status = CustomerDiscountStatus.AVAILABLE
            db.add(existing_retry)
            db.flush()
            return existing_retry
        raise


def handle_show_discounts(
    db: Session,
    phone_number: str,
) -> Dict[str, Any]:
    """
    Handles the customer tapping 'Mostra i miei sconti' (`SHOW_DISCOUNTS`):
    - Looks up customer by normalized phone number.
    - If not ACTIVE: replies with `discount_not_eligible`.
    - Computes real-time balance, updates any stale `AVAILABLE` records, and selects up to 3 top unlocked tiers.
    - If 0 unlocked tiers: sends `discount_near_miss` (or `discount_no_tiers_left`) without creating DB records.
    - Otherwise idempotently creates/reuses `CustomerDiscount` records and sends `discount_menu`.
    """
    from src.services.customer_onboarding_service import normalize_phone_number

    norm_phone = normalize_phone_number(phone_number)
    customer = crm_customer_repo.get_by_phone_number(db, norm_phone)
    if not customer:
        logger.log_execution(
            "customer_discount_service",
            "show_discounts_unknown_phone",
            "warning",
            phone_number=norm_phone,
        )
        return {"action": "ignored_unknown_customer", "template_sent": None}

    provider = get_whatsapp_provider()
    if customer.status != CustomerStatus.ACTIVE:
        delivery = provider.send_text_template("discount_not_eligible", norm_phone)
        return {
            "action": "not_eligible",
            "template_sent": "discount_not_eligible",
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
        }

    balance = crm_customer_repo.get_effective_available_points(db, customer.id)
    reevaluate_customer_discounts(db, customer.id, balance=balance)
    top_tiers = get_unlocked_active_tiers(balance)
    customer_name = (customer.first_name or "").strip() or "Cliente"

    if not top_tiers:
        db.commit()
        next_tier = get_next_locked_tier(balance)
        if next_tier is not None:
            missing_pts = int(next_tier["points_required"]) - balance
            next_text = str(
                next_tier.get("display_text") or next_tier.get("label") or next_tier["code"]
            )
            delivery = provider.send_text_template(
                "discount_near_miss",
                norm_phone,
                customer_name=customer_name,
                points_balance=balance,
                missing_points=missing_pts,
                next_discount_text=next_text,
            )
            return {
                "action": "near_miss",
                "template_sent": "discount_near_miss",
                "customer_id": str(customer.id),
                "whatsapp_delivery": delivery,
            }

        delivery = provider.send_text_template(
            "discount_no_tiers_left",
            norm_phone,
            customer_name=customer_name,
            points_balance=balance,
        )
        return {
            "action": "no_tiers_configured",
            "template_sent": "discount_no_tiers_left",
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
        }

    discount_buttons_data: List[Dict[str, Any]] = []
    for tier in top_tiers:
        disc_row = _get_or_create_open_discount(db, customer, tier)
        btn_label = str(tier.get("button_label") or tier.get("label") or tier["code"])[:20]
        discount_buttons_data.append(
            {
                "discount_id": str(disc_row.id),
                "rule_code": disc_row.discount_rule_code,
                "display_text": disc_row.display_text,
                "button_label": btn_label,
                "points_required": disc_row.points_required,
            }
        )

    db.commit()

    delivery = provider.send_discount_menu(
        phone_number=norm_phone,
        customer_name=customer_name,
        points_balance=balance,
        discounts=discount_buttons_data,
    )

    logger.log_execution(
        "customer_discount_service",
        "discount_menu_sent",
        "ok",
        customer_id=str(customer.id),
        points_balance=balance,
        buttons_count=len(discount_buttons_data),
    )

    return {
        "action": "discount_menu_sent",
        "template_sent": "discount_menu",
        "customer_id": str(customer.id),
        "whatsapp_delivery": delivery,
    }


def handle_redeem_discount(
    db: Session,
    phone_number: str,
    discount_rule_code: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Handles the customer tapping a specific discount Quick Reply (`DISC:<rule_code>`):
    1. Resolves customer by phone; verifies `ACTIVE` status.
    2. Looks up the discount record in `customer_discounts` for `(customer.id, discount_rule_code)`.
    3. Checks if an open Transaction window exists for `customer.id` (`find_open_window_transaction`):
       - Outside window -> sends `discount_outside_window` without modifying DB (Q1).
       - Transaction already has a discount -> sends `discount_error_already_applied_to_transaction`.
    4. Verifies current points balance >= `points_required` (if insufficient, marks `UNAVAILABLE` and sends near-miss error).
    5. Atomically marks `CustomerDiscount` as `REDEEMED`, applies percentage+cap discount to the Transaction,
       records `DISCOUNT_REDEMPTION` (with `customer_discount_id`), resets the window timer, and re-evaluates
       remaining `AVAILABLE` discounts.
    """
    from src.services import loyalty_service
    from src.services.customer_onboarding_service import normalize_phone_number
    from src.services.transaction_window_service import (
        find_open_window_transaction,
        open_or_extend_transaction_window,
    )

    current_dt = now or _utc_now_naive()
    norm_phone = normalize_phone_number(phone_number)
    customer = crm_customer_repo.get_by_phone_number(db, norm_phone)
    if not customer:
        logger.log_execution(
            "customer_discount_service",
            "redeem_discount_unknown_phone",
            "warning",
            phone_number=norm_phone,
            discount_rule_code=discount_rule_code,
        )
        return {"action": "ignored_unknown_customer", "template_sent": None}

    provider = get_whatsapp_provider()
    if customer.status != CustomerStatus.ACTIVE:
        delivery = provider.send_text_template("discount_not_eligible", norm_phone)
        return {
            "action": "not_eligible",
            "template_sent": "discount_not_eligible",
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
        }

    clean_code = (discount_rule_code or "").strip()
    disc_record = crm_customer_repo.get_latest_discount_by_rule(db, customer.id, clean_code)
    tier = get_active_tier_by_code(clean_code)

    if disc_record is None or tier is None or not bool(tier.get("active", True)):
        delivery = provider.send_text_template("discount_error_not_found", norm_phone)
        return {
            "action": "not_found",
            "template_sent": "discount_error_not_found",
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
        }

    open_tx = find_open_window_transaction(db, customer.id, now=current_dt)

    if disc_record.status == CustomerDiscountStatus.REDEEMED:
        if open_tx is not None and disc_record.transaction_id == open_tx.id:
            tpl_key = "discount_error_already_applied_to_transaction"
            delivery = provider.send_text_template(tpl_key, norm_phone)
        else:
            tpl_key = "discount_error_already_redeemed"
            delivery = provider.send_text_template(
                tpl_key, norm_phone, discount_text=disc_record.display_text
            )
        return {
            "action": "already_redeemed",
            "template_sent": tpl_key,
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
        }

    # Check real-time available balance (ledger minus pending redemptions on open txs)
    current_balance = crm_customer_repo.get_effective_available_points(db, customer.id)
    if current_balance < int(disc_record.points_required):
        if disc_record.status != CustomerDiscountStatus.UNAVAILABLE:
            disc_record.status = CustomerDiscountStatus.UNAVAILABLE
            db.add(disc_record)
            db.commit()
        missing = int(disc_record.points_required) - current_balance
        delivery = provider.send_text_template(
            "discount_error_insufficient_points",
            norm_phone,
            discount_text=disc_record.display_text,
            missing_points=missing,
        )
        return {
            "action": "insufficient_points",
            "template_sent": "discount_error_insufficient_points",
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
        }

    if open_tx is None:
        # Q1 + A12.3: Tap outside an open transaction window -> send friendly info message,
        # then immediately re-send fresh interactive Quick Reply buttons so the customer can
        # still tap their discount once at the cash register (WhatsApp disables tapped bubbles).
        delivery = provider.send_text_template(
            "discount_outside_window",
            norm_phone,
            discount_text=disc_record.display_text,
        )
        menu_delivery = _resend_fresh_discount_menu_if_unlocked(
            db=db,
            customer=customer,
            current_balance=current_balance,
            norm_phone=norm_phone,
            trigger_reason="outside_window",
        )
        return {
            "action": "outside_window",
            "template_sent": "discount_outside_window",
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
            "followup_menu_delivery": menu_delivery,
        }

    # Enforce strictly max 1 discount per transaction
    existing_tx_discount = (
        db.query(CustomerDiscount)
        .filter(CustomerDiscount.transaction_id == open_tx.id)
        .first()
    )
    if existing_tx_discount is not None or open_tx.discount_rule_code is not None:
        delivery = provider.send_text_template(
            "discount_error_already_applied_to_transaction",
            norm_phone,
        )
        return {
            "action": "tx_already_discounted",
            "template_sent": "discount_error_already_applied_to_transaction",
            "customer_id": str(customer.id),
            "transaction_id": str(open_tx.id),
            "whatsapp_delivery": delivery,
        }

    # Verify the open transaction actually has positive net discountable purchases
    purchase_rows = [r for r in open_tx.excel_sales if not r.is_exchange]
    return_rows = [r for r in open_tx.excel_sales if r.is_exchange]
    s_acq = sum((loyalty_service._to_cents(r.selling_price) for r in purchase_rows), loyalty_service.Decimal("0.00"))
    s_resi = sum((abs(loyalty_service._to_cents(r.selling_price)) for r in return_rows), loyalty_service.Decimal("0.00"))
    t_netto = loyalty_service._to_cents(s_acq - s_resi)
    if not purchase_rows or t_netto <= loyalty_service.Decimal("0.00") or s_acq <= loyalty_service.Decimal("0.00"):
        delivery = provider.send_text_template(
            "discount_outside_window",
            norm_phone,
            discount_text=disc_record.display_text,
        )
        menu_delivery = _resend_fresh_discount_menu_if_unlocked(
            db=db,
            customer=customer,
            current_balance=current_balance,
            norm_phone=norm_phone,
            trigger_reason="err_empty_or_negative_cart",
        )
        return {
            "action": "err_empty_or_negative_cart",
            "template_sent": "discount_outside_window",
            "customer_id": str(customer.id),
            "transaction_id": str(open_tx.id),
            "whatsapp_delivery": delivery,
            "followup_menu_delivery": menu_delivery,
        }

    # CR-01: For non-stackable tiers, verify strict better-price advantage BEFORE executing CAS
    eval_res = loyalty_service.evaluate_discount_applicability(open_tx, tier)
    if not eval_res["is_applicable"]:
        delivery = provider.send_text_template(
            "discount_rejected_not_stackable",
            norm_phone,
            discount_text=disc_record.display_text,
        )
        menu_delivery = _resend_fresh_discount_menu_if_unlocked(
            db=db,
            customer=customer,
            current_balance=current_balance,
            norm_phone=norm_phone,
            trigger_reason="not_stackable_rejected",
        )
        logger.log_execution(
            "customer_discount_service",
            "discount_rejected_not_stackable",
            "ok",
            customer_id=str(customer.id),
            transaction_id=str(open_tx.id),
            discount_rule_code=disc_record.discount_rule_code,
            promo_acq_total=str(eval_res["promo_acq_total"]),
            current_acq_total=str(eval_res["current_acq_total"]),
        )
        return {
            "action": "rejected_not_stackable",
            "template_sent": "discount_rejected_not_stackable",
            "customer_id": str(customer.id),
            "transaction_id": str(open_tx.id),
            "whatsapp_delivery": delivery,
            "followup_menu_delivery": menu_delivery,
        }

    # Atomic Compare-And-Set on CustomerDiscount (protects against concurrent double-tap)
    cas_res = db.execute(
        update(CustomerDiscount)
        .where(
            CustomerDiscount.id == disc_record.id,
            CustomerDiscount.status.in_(
                [CustomerDiscountStatus.AVAILABLE, CustomerDiscountStatus.UNAVAILABLE]
            ),
        )
        .values(
            status=CustomerDiscountStatus.REDEEMED,
            transaction_id=open_tx.id,
            redeemed_at=current_dt,
        )
    )
    if cas_res.rowcount != 1:
        db.rollback()
        delivery = provider.send_text_template(
            "discount_error_already_redeemed",
            norm_phone,
            discount_text=disc_record.display_text,
        )
        return {
            "action": "concurrent_double_tap_blocked",
            "template_sent": "discount_error_already_redeemed",
            "customer_id": str(customer.id),
            "whatsapp_delivery": delivery,
        }

    db.refresh(disc_record)
    db.refresh(open_tx)

    # Apply discount via Loyalty Mathematical Engine + reset window timer + re-evaluate remaining discounts
    loyalty_service._apply_loyalty_engine(
        db=db,
        transaction=open_tx,
        target_discount_rule_code=disc_record.discount_rule_code,
        previous_customer_id=None,
        now=current_dt,
        preserve_manual_prices=False,
        customer_discount_id=str(disc_record.id),
    )

    open_or_extend_transaction_window(
        db=db,
        tx=open_tx,
        mode=open_tx.window_mode,
        now=current_dt,
    )
    reevaluate_customer_discounts(db, customer.id)

    db.commit()

    delivery = provider.send_text_template(
        "discount_activated",
        norm_phone,
        discount_text=disc_record.display_text,
    )

    logger.log_execution(
        "customer_discount_service",
        "discount_redeemed_on_open_tx",
        "ok",
        customer_id=str(customer.id),
        transaction_id=str(open_tx.id),
        discount_id=str(disc_record.id),
        discount_rule_code=disc_record.discount_rule_code,
        discount_amount=str(open_tx.loyalty_discount_amount),
    )

    return {
        "action": "discount_redeemed",
        "template_sent": "discount_activated",
        "customer_id": str(customer.id),
        "transaction_id": str(open_tx.id),
        "whatsapp_delivery": delivery,
    }
