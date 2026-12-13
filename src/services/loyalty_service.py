"""
src/services/loyalty_service.py
-------------------------------
Core CRM & Loyalty Service:
- 4-Step atomic mathematical engine for transactions, percentage+cap loyalty discount spreading
  with `pre_loyalty_selling_price` snapshots, automatic recalculation on open windows, discount
  release on invalidation/customer swap, and immutable append-only `loyalty_point_ledger` movements.
- Retroactive birthday bonus calculation upon WhatsApp Flow onboarding completion.
- Transaction creation from LTDB UI (with progressive `excel_row_index`, `MANUAL` window, and optional
  immediate WMS reconciliation), transaction editing, explicit transaction window closure, and grouping
  of existing ExcelSale rows into a Transaction.
- Customer CRM search, full profile detail with KPIs and `customer_discounts`, demographic/consent updates,
  admin manual points adjustment, GDPR anonymization, and duplicate profile merge.
"""
import calendar
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, exists, func
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.logger import get_logger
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
from src.models.excel_sales import ExcelSale, ExcelSaleOrigin
from src.models.pim import ArticlePhoto
from src.models.wms import Article, ArticleStatus, MovementReason
from src.repositories.crm_repo import crm_customer_repo
from src.repositories.wms_repo import wms_repo
from src.schemas.crm import (
    CustomerDetailOut,
    CustomerDiscountOut,
    CustomerHardDeleteResponse,
    CustomerKpiOut,
    CustomerListItemOut,
    CustomerMergeRequest,
    CustomerPatchRequest,
    LoyaltyLedgerEntryOut,
    TransactionCreateRequest,
    TransactionFromExcelSalesRequest,
    TransactionOut,
    TransactionSaleLineOut,
    TransactionUnlinkCustomerResponse,
    TransactionUpdateRequest,
)
from src.schemas.excel_sales import ExcelSaleStatus
from src.schemas.wms import StockUpdate
from src.services.customer_discount_service import reevaluate_customer_discounts
from src.services.customer_onboarding_service import (
    CustomerAlreadyExistsError,
    CustomerNotFoundError,
    _add_months,
    _utc_now_naive,
    normalize_phone_number,
    normalize_title_case,
)
from src.services.search_service import invalidate_search_cache
from src.services.transaction_window_service import (
    close_transaction,
    is_transaction_window_open,
    open_or_extend_transaction_window,
)

logger = get_logger()

TWO_PLACES = Decimal("0.01")


class TransactionNotFoundError(Exception):
    """Raised when a Transaction ID is not found in the database."""

    pass


class DiscountNotAdvantageousError(ValueError):
    """Raised when a non-stackable discount is equal to or less advantageous than existing cash discounts."""

    pass


class CustomerDeletionBlockedError(ValueError):
    """Raised when permanent customer deletion is blocked by existing transactions or ledger movements."""

    pass


def _to_cents(value: Any) -> Decimal:
    """Normalizes a numeric value to a 2-decimal-place Decimal using ROUND_HALF_UP."""
    if value is None:
        return Decimal("0.00")
    if isinstance(value, Decimal):
        return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _birthday_in_year(birth_date: date, target_year: int) -> date:
    """Computes the birthday date in target_year, clamping Feb 29 to Feb 28 on non-leap years."""
    max_day = calendar.monthrange(target_year, birth_date.month)[1]
    return date(target_year, birth_date.month, min(birth_date.day, max_day))


def is_date_in_birthday_window(
    birth_date: Optional[date],
    target_date: date,
    window_days: Optional[int] = None,
) -> bool:
    """
    Checks whether target_date falls within [-window_days, +window_days] of the customer's birthday.
    Handles year boundaries seamlessly (e.g., Dec 30 birthday evaluated on Jan 1, or Jan 2 on Dec 31).
    """
    if birth_date is None:
        return False
    w_days = (
        int(window_days)
        if window_days is not None
        else int(settings.LOYALTY_BIRTHDAY_WINDOW_DAYS)
    )
    candidates = [
        _birthday_in_year(birth_date, target_date.year - 1),
        _birthday_in_year(birth_date, target_date.year),
        _birthday_in_year(birth_date, target_date.year + 1),
    ]
    min_distance = min(abs((target_date - bday).days) for bday in candidates)
    return min_distance <= w_days


def get_redemption_tier(discount_rule_code: str) -> Dict[str, Any]:
    """Finds a configured loyalty discount redemption tier by its code."""
    tiers = settings.LOYALTY_REDEMPTION_TIERS or []
    for tier in tiers:
        if isinstance(tier, dict) and tier.get("code") == discount_rule_code:
            return tier
    raise ValueError(f"Soglia di sconto punti non valida o inesistente: '{discount_rule_code}'")


def is_customer_eligible_for_birthday_bonus(
    db: Session,
    customer: Optional[Customer],
    tx_date: date,
) -> bool:
    """
    Evaluates the 3 conditions for the Birthday Bonus (x2 points):
    1. customer.status == ACTIVE and customer.birth_date is set.
    2. tx_date falls within [birthday - 3 days, birthday + 3 days] (including year wrap-around).
    3. In loyalty_point_ledger for tx_date.year, either no BIRTHDAY_BONUS movement exists,
       OR all existing BIRTHDAY_BONUS movements in tx_date.year belong to transactions
       with Transaction.date == tx_date (same purchase day).
    """
    if (
        not customer
        or customer.status != CustomerStatus.ACTIVE
        or customer.birth_date is None
    ):
        return False

    if not is_date_in_birthday_window(customer.birth_date, tx_date):
        return False

    used_dates = crm_customer_repo.get_birthday_bonus_transaction_dates_in_year(
        db, customer.id, tx_date.year
    )
    if not used_dates:
        return True
    return all(d == tx_date for d in used_dates)


def _next_available_excel_row_index(db: Session, target_date: date) -> int:
    """Computes the next contiguous `excel_row_index` for `target_date`."""
    current_max = (
        db.query(func.max(ExcelSale.excel_row_index))
        .filter(ExcelSale.date == target_date)
        .scalar()
    )
    floor_idx = max(1, int(settings.EXCEL_START_ROW) - 1)
    base = int(current_max) if current_max is not None and int(current_max) >= floor_idx else floor_idx
    return base + 1


# ---------------------------------------------------------------------------
# WMS Reconciliation Helpers for Transaction Sale Lines
# ---------------------------------------------------------------------------


def _get_or_create_movement_reason(db: Session, code: str, sign: int) -> str:
    reason = db.query(MovementReason).filter(MovementReason.code == code).first()
    if not reason:
        reason = MovementReason(code=code, sign=sign)
        db.add(reason)
        db.flush()
    return str(reason.id)


def _reconcile_sale_line_with_wms(
    db: Session,
    sale_line: ExcelSale,
    article_id: str,
) -> None:
    """
    Links an ExcelSale line to a physical WMS Article and updates ArticleStatus + ArticleMovement.
    """
    article = wms_repo.get(db, article_id)
    if not article:
        raise ValueError(f"Articolo WMS '{article_id}' non trovato")

    if not sale_line.is_exchange and article.status != ArticleStatus.AVAILABLE:
        raise ValueError(
            f"L'articolo '{article_id}' non è disponibile per la vendita (stato attuale: {article.status.value})"
        )
    if sale_line.is_exchange and article.status != ArticleStatus.SOLD:
        raise ValueError(
            f"L'articolo '{article_id}' non risulta venduto (stato attuale: {article.status.value}), impossibile registrare un reso"
        )

    if not sale_line.is_exchange:
        article.status = ArticleStatus.SOLD
        reason_id = _get_or_create_movement_reason(db, "EXCEL_SALE", -1)
    else:
        article.status = ArticleStatus.AVAILABLE
        reason_id = _get_or_create_movement_reason(db, "EXCEL_RETURN", 1)

    db.add(article)
    db.flush()

    movement_in = StockUpdate(
        article_id=str(article.id),
        reason_id=reason_id,
        notes=f"Reconciled from Transaction ExcelSale {sale_line.id}",
    )
    wms_repo.add_movement(db, movement_in, commit_changes=False)

    sale_line.article_id = str(article.id)
    sale_line.status = ExcelSaleStatus.RECONCILED


def _unreconcile_sale_line_from_wms(
    db: Session,
    sale_line: ExcelSale,
) -> None:
    """
    Reverts WMS Article status and records a reversal movement when a reconciled ExcelSale
    line is removed or its article_id / is_exchange is changed during a transaction update.
    """
    if not sale_line.article_id or sale_line.status != ExcelSaleStatus.RECONCILED:
        sale_line.article_id = None
        sale_line.status = ExcelSaleStatus.ORPHAN
        return

    article = wms_repo.get(db, sale_line.article_id)
    if article:
        if not sale_line.is_exchange:
            article.status = ArticleStatus.AVAILABLE
            reason_id = _get_or_create_movement_reason(db, "EXCEL_RETURN", 1)
        else:
            article.status = ArticleStatus.SOLD
            reason_id = _get_or_create_movement_reason(db, "EXCEL_SALE", -1)
        db.add(article)
        db.flush()

        movement_in = StockUpdate(
            article_id=str(article.id),
            reason_id=reason_id,
            notes=f"Unreconciled from Transaction ExcelSale {sale_line.id}",
        )
        wms_repo.add_movement(db, movement_in, commit_changes=False)

    sale_line.article_id = None
    sale_line.status = ExcelSaleStatus.ORPHAN


# ---------------------------------------------------------------------------
# 4-Step Mathematical Engine: Loyalty Discount Spreading & Immutable Ledger
# ---------------------------------------------------------------------------


def restore_pre_loyalty_prices(transaction: Transaction) -> None:
    """
    Step 1 — Restores pre-loyalty `selling_price` on purchase rows (`is_exchange == False`).
    Uses the exact `pre_loyalty_selling_price` snapshot (D8) whenever recorded on rows,
    falling back to proportional weight restoration for historical rows without snapshots.
    """
    old_discount = _to_cents(transaction.loyalty_discount_amount)
    purchase_rows = [r for r in transaction.excel_sales if not r.is_exchange]

    if old_discount <= Decimal("0.00"):
        for r in purchase_rows:
            r.pre_loyalty_selling_price = None
        return

    if not purchase_rows:
        transaction.loyalty_discount_amount = Decimal("0.00")
        return

    has_any_snapshot = any(r.pre_loyalty_selling_price is not None for r in purchase_rows)
    if has_any_snapshot:
        for r in purchase_rows:
            if r.pre_loyalty_selling_price is not None:
                r.selling_price = float(_to_cents(r.pre_loyalty_selling_price))
                r.pre_loyalty_selling_price = None
        transaction.loyalty_discount_amount = Decimal("0.00")
        return

    # Proportional fallback for legacy records without snapshot
    current_prices = [_to_cents(r.selling_price) for r in purchase_rows]
    current_sum = sum(current_prices, Decimal("0.00"))

    if current_sum > Decimal("0.00"):
        weights = current_prices
        weight_sum = current_sum
    else:
        starting_prices = [_to_cents(r.starting_price) for r in purchase_rows]
        starting_sum = sum(starting_prices, Decimal("0.00"))
        if starting_sum > Decimal("0.00"):
            weights = starting_prices
            weight_sum = starting_sum
        else:
            weights = [Decimal("1.00") for _ in purchase_rows]
            weight_sum = Decimal(len(purchase_rows))

    remainder_idx = max(range(len(purchase_rows)), key=lambda i: (weights[i], i))
    deltas: List[Decimal] = [Decimal("0.00")] * len(purchase_rows)
    allocated_sum = Decimal("0.00")
    for idx in range(len(purchase_rows)):
        if idx == remainder_idx:
            continue
        delta_i = _to_cents(old_discount * (weights[idx] / weight_sum))
        deltas[idx] = delta_i
        allocated_sum += delta_i
    deltas[remainder_idx] = _to_cents(old_discount - allocated_sum)

    for idx, row in enumerate(purchase_rows):
        row.selling_price = float(_to_cents(row.selling_price) + deltas[idx])
        row.pre_loyalty_selling_price = None

    transaction.loyalty_discount_amount = Decimal("0.00")


def _release_linked_discount_record(db: Session, transaction_id: str) -> Optional[str]:
    """
    Detaches any `CustomerDiscount` linked to `transaction_id`, reverting it to `AVAILABLE`
    so `reevaluate_customer_discounts` can classify it according to the restored balance (Q5).
    Returns the affected `customer_id` if a discount was detached.
    """
    linked = (
        db.query(CustomerDiscount)
        .filter(CustomerDiscount.transaction_id == transaction_id)
        .first()
    )
    if linked is None:
        return None
    affected_cust_id = str(linked.customer_id)
    existing_open = (
        db.query(CustomerDiscount)
        .filter(
            CustomerDiscount.customer_id == affected_cust_id,
            CustomerDiscount.discount_rule_code == linked.discount_rule_code,
            CustomerDiscount.id != linked.id,
            CustomerDiscount.status.in_(
                [CustomerDiscountStatus.AVAILABLE, CustomerDiscountStatus.UNAVAILABLE]
            ),
        )
        .first()
    )
    if existing_open is not None:
        db.delete(linked)
    else:
        linked.transaction_id = None
        linked.redeemed_at = None
        linked.status = CustomerDiscountStatus.AVAILABLE
        db.add(linked)
    db.flush()
    return affected_cust_id


def evaluate_discount_applicability(
    transaction: Transaction,
    tier: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Pure evaluator for CR-01 stackable vs non-stackable discount applicability on pre-loyalty prices.
    - When `stackable == True`: always applicable (subject to positive net total); discount is
      calculated from list price (for PERCENTAGE, with optional cap) or fixed value and stacked on
      top of current cash-discounted selling prices.
    - When `stackable == False`: computes the promotional total starting from full list prices
      (`s_list_acq - effective_promo_discount`, respecting `max_discount_amount` and returns) and
      compares it strictly against the current cash-discounted total (`s_acq`):
        * `promo_acq_total < s_acq` -> `is_applicable = True` (replaces cash discounts)
        * `promo_acq_total >= s_acq` -> `is_applicable = False` (reject / revoke)
    """
    purchase_rows = [r for r in transaction.excel_sales if not r.is_exchange]
    return_rows = [r for r in transaction.excel_sales if r.is_exchange]

    row_prices = [_to_cents(r.selling_price) for r in purchase_rows]
    row_list_prices = [
        _to_cents(r.starting_price)
        if (r.starting_price is not None and _to_cents(r.starting_price) > Decimal("0.00"))
        else row_prices[i]
        for i, r in enumerate(purchase_rows)
    ]
    s_acq = sum(row_prices, Decimal("0.00"))
    s_resi = sum((abs(_to_cents(r.selling_price)) for r in return_rows), Decimal("0.00"))
    t_netto = _to_cents(s_acq - s_resi)
    s_list_acq = sum(row_list_prices, Decimal("0.00"))
    t_list_netto = _to_cents(s_list_acq - s_resi)

    stackable = bool(tier.get("stackable", True))
    discount_type = str(tier["discount_type"]).upper()
    discount_value = Decimal(str(tier["discount_value"]))

    if discount_type == "PERCENTAGE":
        base_for_pct = t_list_netto if t_list_netto > Decimal("0.00") else t_netto
        raw_disc = _to_cents(base_for_pct * (discount_value / Decimal("100")))
        cap_val = tier.get("max_discount_amount")
        if cap_val is not None:
            raw_disc = min(raw_disc, _to_cents(Decimal(str(cap_val))))
    elif discount_type == "FIXED":
        raw_disc = _to_cents(discount_value)
    else:
        raise ValueError(f"Tipo di sconto non supportato: '{discount_type}'")

    if stackable:
        discount_amount = min(raw_disc, t_netto, s_acq)
        promo_acq_total = _to_cents(s_acq - discount_amount)
        is_applicable = True
    else:
        max_cap_total = (
            min(s_list_acq, t_list_netto)
            if t_list_netto > Decimal("0.00")
            else s_list_acq
        )
        discount_amount = min(raw_disc, max_cap_total)
        promo_acq_total = _to_cents(s_list_acq - discount_amount)
        is_applicable = promo_acq_total < s_acq

    return {
        "stackable": stackable,
        "is_applicable": is_applicable,
        "discount_type": discount_type,
        "discount_amount": discount_amount,
        "promo_acq_total": promo_acq_total,
        "current_acq_total": s_acq,
        "s_list_acq": s_list_acq,
        "row_prices": row_prices,
        "row_list_prices": row_list_prices,
    }


def dispatch_revoked_discount_notifications(
    revoked_items: Optional[List[Dict[str, Any]]],
) -> None:
    """
    Sends WhatsApp `discount_revoked_not_stackable` confirmation messages after DB commit
    when a cart update on an open transaction invalidates a previously applied non-stackable discount.
    """
    if not revoked_items:
        return
    from src.services.whatsapp_service import get_whatsapp_provider

    provider = get_whatsapp_provider()
    for item in revoked_items:
        phone = (item.get("phone_number") or "").strip()
        if not phone:
            continue
        disp_text = str(
            item.get("display_text") or item.get("discount_rule_code") or "Sconto"
        ).strip()
        try:
            provider.send_text_template(
                "discount_revoked_not_stackable",
                phone,
                discount_text=disp_text,
            )
            logger.log_execution(
                "loyalty_service",
                "non_stackable_discount_revoked_notified",
                "ok",
                customer_id=item.get("customer_id"),
                transaction_id=item.get("transaction_id"),
                discount_rule_code=item.get("discount_rule_code"),
            )
        except Exception as exc:
            logger.log_execution(
                "loyalty_service",
                "non_stackable_discount_revoked_notify_error",
                "err",
                customer_id=item.get("customer_id"),
                transaction_id=item.get("transaction_id"),
                discount_rule_code=item.get("discount_rule_code"),
                exc=exc,
            )


def _apply_loyalty_engine(
    db: Session,
    transaction: Transaction,
    target_discount_rule_code: Optional[str],
    previous_customer_id: Optional[str] = None,
    now: Optional[datetime] = None,
    preserve_manual_prices: bool = False,
    customer_discount_id: Optional[str] = None,
    revoked_discounts_out: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """
    Executes Steps 1 to 4 of the Loyalty Mathematical Engine inside the current DB transaction:
    - Step 1: Restores pre-loyalty selling prices via `pre_loyalty_selling_price` snapshot
      (skipped when `preserve_manual_prices=True` for direct Excel edits on closed transactions).
    - Step 2: Computes net discountable total `T_netto = S_acq - S_resi`.
    - Step 3: Validates and spreads loyalty discount (percentage with `max_discount_amount` cap)
      proportionally across purchase rows (`is_exchange == False`), storing `pre_loyalty_selling_price`.
      If an already-discounted open transaction drops to `T_netto <= 0` (Q5), automatically releases
      the discount and restores points via `PRICE_CORRECTION`.
    - Step 4: Writes immutable entries to `loyalty_point_ledger` (recording `customer_discount_id` on
      `DISCOUNT_REDEMPTION`), and re-evaluates the customer's open `customer_discounts` records.
    """
    current_dt = now or _utc_now_naive()
    prior_discount_rule_code = transaction.discount_rule_code

    # Step 1: Restore pre-loyalty prices if transaction still carries old_discount > 0
    if not preserve_manual_prices and _to_cents(transaction.loyalty_discount_amount) > Decimal("0.00"):
        restore_pre_loyalty_prices(transaction)

    customer: Optional[Customer] = None
    if transaction.customer_id:
        customer = crm_customer_repo.get(db, transaction.customer_id)
        if not customer:
            raise CustomerNotFoundError(f"Cliente '{transaction.customer_id}' non trovato")
        if customer.status == CustomerStatus.ANONYMIZED:
            raise ValueError(
                "Impossibile associare una transazione a un profilo cliente anonimizzato"
            )

    existing_tx_entries: List[LoyaltyPointLedger] = []
    if customer:
        existing_tx_entries = (
            db.query(LoyaltyPointLedger)
            .filter(
                LoyaltyPointLedger.customer_id == customer.id,
                LoyaltyPointLedger.transaction_id == transaction.id,
            )
            .all()
        )
    existing_redemption_entries = [
        e for e in existing_tx_entries if e.reason == LoyaltyLedgerReason.DISCOUNT_REDEMPTION
    ]
    has_redemption_entry = len(existing_redemption_entries) > 0
    existing_redeemed_points = sum(
        abs(int(e.points_delta)) for e in existing_redemption_entries
    )

    purchase_rows = [r for r in transaction.excel_sales if not r.is_exchange]
    return_rows = [r for r in transaction.excel_sales if r.is_exchange]

    # Step 2: Compute Net Discountable Total (T_netto = S_acq - S_resi)
    s_acq = sum((_to_cents(r.selling_price) for r in purchase_rows), Decimal("0.00"))
    s_resi = sum((abs(_to_cents(r.selling_price)) for r in return_rows), Decimal("0.00"))
    t_netto = _to_cents(s_acq - s_resi)

    # Q5: If customer changed or discount is cleared or net cart dropped <= 0 on an already-redeemed discount, release it
    released_customer_id: Optional[str] = None
    if prior_discount_rule_code and not preserve_manual_prices:
        cart_no_longer_discountable = (
            not purchase_rows or t_netto <= Decimal("0.00") or s_acq <= Decimal("0.00")
        )
        customer_changed = (
            previous_customer_id is not None and previous_customer_id != transaction.customer_id
        ) or transaction.customer_id is None
        if customer_changed or target_discount_rule_code is None or cart_no_longer_discountable:
            released_customer_id = _release_linked_discount_record(db, str(transaction.id))
            if cart_no_longer_discountable or customer_changed:
                target_discount_rule_code = None

    # Step 3: Validate and Spread Loyalty Discount
    tier: Optional[Dict[str, Any]] = None
    discount_amount = Decimal("0.00")

    if preserve_manual_prices:
        if transaction.discount_rule_code:
            try:
                tier = get_redemption_tier(transaction.discount_rule_code)
            except ValueError:
                tier = None
    elif target_discount_rule_code:
        if not customer:
            raise ValueError(
                "Per applicare uno sconto punti è necessario associare un cliente alla transazione"
            )
        if customer.status != CustomerStatus.ACTIVE:
            raise ValueError(
                f"Lo sconto punti può essere riscattato solo da clienti in stato ACTIVE (stato attuale: {customer.status.value})"
            )

        tier = get_redemption_tier(target_discount_rule_code)
        points_required = int(tier["points_required"])

        is_same_already_redeemed_rule = (
            (has_redemption_entry or prior_discount_rule_code == target_discount_rule_code)
            and prior_discount_rule_code == target_discount_rule_code
        )
        if not is_same_already_redeemed_rule:
            available_points = crm_customer_repo.get_effective_available_points(
                db, customer.id, exclude_transaction_id=transaction.id
            )
            if available_points < points_required:
                raise ValueError(
                    f"Saldo punti insufficiente per '{tier['code']}': richiesti {points_required} pt, disponibili {available_points} pt"
                )

        if not purchase_rows or t_netto <= Decimal("0.00") or s_acq <= Decimal("0.00"):
            raise ValueError(
                "Impossibile applicare uno sconto punti: il totale scontabile netto (Acquisti - Resi) deve essere maggiore di zero e deve esistere almeno una riga di acquisto"
            )

        eval_res = evaluate_discount_applicability(transaction, tier)
        stackable = bool(eval_res["stackable"])
        discount_type = str(eval_res["discount_type"])
        discount_amount = eval_res["discount_amount"]
        row_prices = eval_res["row_prices"]
        row_list_prices = eval_res["row_list_prices"]
        s_list_acq = eval_res["s_list_acq"]

        if not eval_res["is_applicable"]:
            if is_same_already_redeemed_rule:
                # Cart update on an already-discounted transaction made the non-stackable promo
                # equal or less advantageous than existing cash discounts: automatically revoke it,
                # release CustomerDiscount / restore points, and queue WhatsApp confirmation.
                linked_disc = (
                    db.query(CustomerDiscount)
                    .filter(CustomerDiscount.transaction_id == transaction.id)
                    .first()
                )
                revoked_disp_text = str(
                    (linked_disc.display_text if linked_disc is not None else None)
                    or tier.get("display_text")
                    or tier.get("label")
                    or tier["code"]
                ).strip()
                revoked_cid = _release_linked_discount_record(db, str(transaction.id))
                if revoked_cid:
                    released_customer_id = revoked_cid
                for row in purchase_rows:
                    row.pre_loyalty_selling_price = None
                    db.add(row)
                transaction.loyalty_discount_amount = Decimal("0.00")
                transaction.discount_rule_code = None
                if revoked_discounts_out is not None and customer and customer.phone_number:
                    revoked_discounts_out.append(
                        {
                            "customer_id": str(customer.id),
                            "phone_number": str(customer.phone_number),
                            "transaction_id": str(transaction.id),
                            "discount_rule_code": str(tier["code"]),
                            "display_text": revoked_disp_text,
                        }
                    )
            else:
                raise DiscountNotAdvantageousError(
                    f"Lo sconto non cumulabile '{tier['code']}' non è più conveniente dello sconto già applicato in cassa"
                )
        else:
            # Base prices from which `discounts` are subtracted:
            # - Stackable: subtract from current cash-discounted selling prices (`row_prices`)
            # - Non-stackable: replace cash discounts by subtracting from full list prices (`row_list_prices`)
            base_prices = row_prices if stackable else row_list_prices

            # Proportional spreading weighted by full list prices (for PERCENTAGE or non-stackable)
            # or selling prices (for stackable FIXED)
            weights = (
                row_list_prices
                if ((discount_type == "PERCENTAGE" or not stackable) and s_list_acq > Decimal("0.00"))
                else row_prices
            )
            weight_sum = sum(weights, Decimal("0.00"))
            remainder_idx = max(range(len(purchase_rows)), key=lambda i: (weights[i], i))
            discounts: List[Decimal] = [Decimal("0.00")] * len(purchase_rows)
            allocated_discount = Decimal("0.00")
            for idx in range(len(purchase_rows)):
                if idx == remainder_idx:
                    continue
                d_i = _to_cents(discount_amount * (weights[idx] / weight_sum))
                discounts[idx] = d_i
                allocated_discount += d_i
            discounts[remainder_idx] = _to_cents(discount_amount - allocated_discount)

            # Safety clamp: ensure no individual row drops below 0.00 EUR, redistributing any overflow
            overflow = Decimal("0.00")
            for idx in range(len(purchase_rows)):
                if discounts[idx] > base_prices[idx]:
                    overflow += _to_cents(discounts[idx] - base_prices[idx])
                    discounts[idx] = base_prices[idx]
            if overflow > Decimal("0.00"):
                for idx in sorted(
                    range(len(purchase_rows)),
                    key=lambda i: (base_prices[i] - discounts[i], i),
                    reverse=True,
                ):
                    if overflow <= Decimal("0.00"):
                        break
                    headroom = _to_cents(base_prices[idx] - discounts[idx])
                    if headroom > Decimal("0.00"):
                        take = min(overflow, headroom)
                        discounts[idx] = _to_cents(discounts[idx] + take)
                        overflow = _to_cents(overflow - take)

            for idx, row in enumerate(purchase_rows):
                row.pre_loyalty_selling_price = float(row_prices[idx])
                row.selling_price = float(_to_cents(base_prices[idx] - discounts[idx]))
                db.add(row)

            transaction.loyalty_discount_amount = sum(discounts, Decimal("0.00"))
            transaction.discount_rule_code = str(tier["code"])
    else:
        transaction.loyalty_discount_amount = Decimal("0.00")
        transaction.discount_rule_code = None

    db.add(transaction)
    db.flush()

    # Step 4: Immutable writing to loyalty_point_ledger
    # While a transaction is OPEN (`closed_at is None`), NO ledger entries are written yet:
    # all point movements (first DISCOUNT_REDEMPTION, then PURCHASE_EARN / RETURN_REVERSAL /
    # BIRTHDAY_BONUS) are deferred and finalized atomically in `finalize_transaction_ledger_on_close`.
    if transaction.closed_at is None:
        if previous_customer_id and previous_customer_id != transaction.customer_id:
            reevaluate_customer_discounts(db, previous_customer_id)
        if (
            released_customer_id
            and released_customer_id != previous_customer_id
            and released_customer_id != transaction.customer_id
        ):
            reevaluate_customer_discounts(db, released_customer_id)
        if customer:
            reevaluate_customer_discounts(db, customer.id)
        db.flush()
        return

    if previous_customer_id and previous_customer_id != transaction.customer_id:
        old_entries = (
            db.query(LoyaltyPointLedger)
            .filter(
                LoyaltyPointLedger.customer_id == previous_customer_id,
                LoyaltyPointLedger.transaction_id == transaction.id,
            )
            .all()
        )
        old_sum = sum(int(e.points_delta) for e in old_entries)
        if old_sum != 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=previous_customer_id,
                    transaction_id=transaction.id,
                    points_delta=-old_sum,
                    reason=LoyaltyLedgerReason.PRICE_CORRECTION,
                    created_at=current_dt,
                )
            )
        db.flush()
        reevaluate_customer_discounts(db, previous_customer_id)

    if released_customer_id and released_customer_id != previous_customer_id and released_customer_id != transaction.customer_id:
        reevaluate_customer_discounts(db, released_customer_id)

    if not customer:
        db.flush()
        return

    euro_per_point = Decimal(str(settings.LOYALTY_EARNING_EURO_PER_POINT))
    post_s_acq = sum((_to_cents(r.selling_price) for r in purchase_rows), Decimal("0.00"))
    post_s_resi = sum((abs(_to_cents(r.selling_price)) for r in return_rows), Decimal("0.00"))

    p_acq = int(post_s_acq // euro_per_point) if post_s_acq > Decimal("0.00") else 0
    p_resi = int(post_s_resi // euro_per_point) if post_s_resi > Decimal("0.00") else 0

    if transaction.discount_rule_code:
        if has_redemption_entry and prior_discount_rule_code == transaction.discount_rule_code:
            p_redeem = existing_redeemed_points
        elif tier is not None:
            p_redeem = int(tier["points_required"])
        else:
            p_redeem = existing_redeemed_points
    else:
        p_redeem = 0

    eligible_bday = is_customer_eligible_for_birthday_bonus(db, customer, transaction.date)
    bday_extra_multiplier = max(0, int(settings.LOYALTY_BIRTHDAY_MULTIPLIER) - 1)
    p_bday = (p_acq * bday_extra_multiplier) if (eligible_bday and p_acq > 0) else 0

    if not existing_tx_entries:
        if p_redeem > 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=transaction.id,
                    customer_discount_id=customer_discount_id,
                    points_delta=-p_redeem,
                    reason=LoyaltyLedgerReason.DISCOUNT_REDEMPTION,
                    created_at=current_dt,
                )
            )
        if p_acq > 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=transaction.id,
                    points_delta=p_acq,
                    reason=LoyaltyLedgerReason.PURCHASE_EARN,
                    created_at=current_dt,
                )
            )
        if p_resi > 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=transaction.id,
                    points_delta=-p_resi,
                    reason=LoyaltyLedgerReason.RETURN_REVERSAL,
                    created_at=current_dt,
                )
            )
        if p_bday > 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=transaction.id,
                    points_delta=p_bday,
                    reason=LoyaltyLedgerReason.BIRTHDAY_BONUS,
                    created_at=current_dt,
                )
            )
    else:
        p_nuovo = (-p_redeem) + p_acq - p_resi + p_bday
        p_attuale = sum(int(e.points_delta) for e in existing_tx_entries)
        if p_redeem > 0 and not has_redemption_entry:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=transaction.id,
                    customer_discount_id=customer_discount_id,
                    points_delta=-p_redeem,
                    reason=LoyaltyLedgerReason.DISCOUNT_REDEMPTION,
                    created_at=current_dt,
                )
            )
            p_attuale -= p_redeem

        delta = p_nuovo - p_attuale
        if delta != 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=transaction.id,
                    points_delta=delta,
                    reason=LoyaltyLedgerReason.PRICE_CORRECTION,
                    created_at=current_dt,
                )
            )

    if customer.last_purchase_date is None or transaction.date >= customer.last_purchase_date:
        customer.last_purchase_date = transaction.date
        if customer.status == CustomerStatus.ACTIVE:
            anchor_dt = datetime(
                transaction.date.year,
                transaction.date.month,
                transaction.date.day,
                current_dt.hour,
                current_dt.minute,
                current_dt.second,
            )
            customer.retention_expires_at = _add_months(
                anchor_dt, settings.WHATSAPP_RETENTION_MONTHS
            )
        db.add(customer)

    db.flush()
    reevaluate_customer_discounts(db, customer.id)


def finalize_transaction_ledger_on_close(
    db: Session,
    transaction: Transaction,
    now: Optional[datetime] = None,
) -> None:
    """
    Atomically writes all deferred `loyalty_point_ledger` entries when a confirmed
    Transaction closes:
    1. FIRST (at `current_dt`): `DISCOUNT_REDEMPTION` (-points_required) if a loyalty
       discount was applied on this transaction.
    2. SECOND (at `current_dt + 1ms` for deterministic ledger ordering): `PURCHASE_EARN`,
       `RETURN_REVERSAL`, and `BIRTHDAY_BONUS` calculated on the final post-discount totals.
    3. Updates `customer.last_purchase_date` & `retention_expires_at` and re-evaluates
       the customer's open `customer_discounts`.
    """
    if not transaction or not transaction.customer_id:
        return
    if transaction.identification_status != CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED:
        return

    customer = crm_customer_repo.get(db, transaction.customer_id)
    if not customer or customer.status == CustomerStatus.ANONYMIZED:
        return

    current_dt = now or _utc_now_naive()
    earn_dt = current_dt + timedelta(microseconds=1000)

    existing_tx_entries = (
        db.query(LoyaltyPointLedger)
        .filter(
            LoyaltyPointLedger.customer_id == customer.id,
            LoyaltyPointLedger.transaction_id == transaction.id,
        )
        .all()
    )
    if existing_tx_entries:
        # Already finalized previously; do not duplicate entries
        reevaluate_customer_discounts(db, customer.id)
        return

    # 1. FIRST: Deduct points spent for any redeemed loyalty discount
    if transaction.discount_rule_code:
        linked_disc = (
            db.query(CustomerDiscount)
            .filter(CustomerDiscount.transaction_id == transaction.id)
            .first()
        )
        p_redeem = 0
        linked_disc_id: Optional[str] = None
        if linked_disc is not None:
            p_redeem = int(linked_disc.points_required)
            linked_disc_id = str(linked_disc.id)
        else:
            try:
                tier = get_redemption_tier(transaction.discount_rule_code)
                p_redeem = int(tier["points_required"])
            except ValueError:
                p_redeem = 0

        if p_redeem > 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=transaction.id,
                    customer_discount_id=linked_disc_id,
                    points_delta=-p_redeem,
                    reason=LoyaltyLedgerReason.DISCOUNT_REDEMPTION,
                    created_at=current_dt,
                )
            )
            db.flush()

    # 2. SECOND: Credit points earned on the final post-discount net totals
    purchase_rows = [r for r in transaction.excel_sales if not r.is_exchange]
    return_rows = [r for r in transaction.excel_sales if r.is_exchange]

    euro_per_point = Decimal(str(settings.LOYALTY_EARNING_EURO_PER_POINT))
    post_s_acq = sum((_to_cents(r.selling_price) for r in purchase_rows), Decimal("0.00"))
    post_s_resi = sum((abs(_to_cents(r.selling_price)) for r in return_rows), Decimal("0.00"))

    p_acq = int(post_s_acq // euro_per_point) if post_s_acq > Decimal("0.00") else 0
    p_resi = int(post_s_resi // euro_per_point) if post_s_resi > Decimal("0.00") else 0

    eligible_bday = is_customer_eligible_for_birthday_bonus(db, customer, transaction.date)
    bday_extra_multiplier = max(0, int(settings.LOYALTY_BIRTHDAY_MULTIPLIER) - 1)
    p_bday = (p_acq * bday_extra_multiplier) if (eligible_bday and p_acq > 0) else 0

    if p_acq > 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=customer.id,
                transaction_id=transaction.id,
                points_delta=p_acq,
                reason=LoyaltyLedgerReason.PURCHASE_EARN,
                created_at=earn_dt,
            )
        )
    if p_resi > 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=customer.id,
                transaction_id=transaction.id,
                points_delta=-p_resi,
                reason=LoyaltyLedgerReason.RETURN_REVERSAL,
                created_at=earn_dt,
            )
        )
    if p_bday > 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=customer.id,
                transaction_id=transaction.id,
                points_delta=p_bday,
                reason=LoyaltyLedgerReason.BIRTHDAY_BONUS,
                created_at=earn_dt,
            )
        )

    if customer.last_purchase_date is None or transaction.date >= customer.last_purchase_date:
        customer.last_purchase_date = transaction.date
        if customer.status == CustomerStatus.ACTIVE:
            anchor_dt = datetime(
                transaction.date.year,
                transaction.date.month,
                transaction.date.day,
                current_dt.hour,
                current_dt.minute,
                current_dt.second,
            )
            customer.retention_expires_at = _add_months(
                anchor_dt, settings.WHATSAPP_RETENTION_MONTHS
            )
        db.add(customer)

    db.flush()
    reevaluate_customer_discounts(db, customer.id)


def credit_retroactive_birthday_bonus_on_activation(
    db: Session,
    customer: Customer,
    activation_date: date,
    now: Optional[datetime] = None,
) -> int:
    """
    Called when a PENDING_ONBOARDING customer completes the WhatsApp Flow and becomes ACTIVE.
    """
    current_dt = now or _utc_now_naive()
    if not is_customer_eligible_for_birthday_bonus(db, customer, activation_date):
        return 0

    same_day_txs = (
        db.query(Transaction)
        .filter(
            Transaction.customer_id == customer.id,
            Transaction.date == activation_date,
            Transaction.closed_at.isnot(None),
        )
        .order_by(Transaction.created_at.asc())
        .all()
    )
    if not same_day_txs:
        return 0

    euro_per_point = Decimal(str(settings.LOYALTY_EARNING_EURO_PER_POINT))
    bday_extra_multiplier = max(0, int(settings.LOYALTY_BIRTHDAY_MULTIPLIER) - 1)
    if bday_extra_multiplier <= 0:
        return 0

    total_bonus_credited = 0
    for tx in same_day_txs:
        already_has_bday = (
            db.query(LoyaltyPointLedger)
            .filter(
                LoyaltyPointLedger.customer_id == customer.id,
                LoyaltyPointLedger.transaction_id == tx.id,
                LoyaltyPointLedger.reason == LoyaltyLedgerReason.BIRTHDAY_BONUS,
            )
            .first()
        )
        if already_has_bday:
            continue

        purchase_rows = [r for r in tx.excel_sales if not r.is_exchange]
        post_s_acq = sum((_to_cents(r.selling_price) for r in purchase_rows), Decimal("0.00"))
        p_acq = int(post_s_acq // euro_per_point) if post_s_acq > Decimal("0.00") else 0
        p_bday = p_acq * bday_extra_multiplier

        if p_bday > 0:
            db.add(
                LoyaltyPointLedger(
                    customer_id=customer.id,
                    transaction_id=tx.id,
                    points_delta=p_bday,
                    reason=LoyaltyLedgerReason.BIRTHDAY_BONUS,
                    created_at=current_dt,
                )
            )
            total_bonus_credited += p_bday

    if total_bonus_credited > 0:
        db.flush()
        logger.log_execution(
            "loyalty_service",
            "retroactive_birthday_bonus_credited",
            "ok",
            customer_id=customer.id,
            activation_date=str(activation_date),
            bonus_points=total_bonus_credited,
        )

    return total_bonus_credited


# ---------------------------------------------------------------------------
# Serialization Helpers for TransactionOut & Sale Lines
# ---------------------------------------------------------------------------


def _serialize_sale_line(db: Session, row: ExcelSale) -> TransactionSaleLineOut:
    article_name: Optional[str] = None
    brand_name: Optional[str] = None
    category_name: Optional[str] = None
    photo_url: Optional[str] = None

    if row.article_id and row.article:
        blueprint = row.article.blueprint
        if blueprint:
            article_name = blueprint.article_name
            brand_name = blueprint.brand.name if blueprint.brand else None
            category_name = blueprint.category.name if blueprint.category else None

            colors_list = [str(c).lower() for c in (row.article.colors or []) if c]
            photo = None
            if colors_list:
                photo = (
                    db.query(ArticlePhoto)
                    .filter(
                        ArticlePhoto.article_blueprint_id == blueprint.id,
                        func.lower(ArticlePhoto.canonical_color_name).in_(colors_list),
                    )
                    .first()
                )
            if not photo:
                photo = (
                    db.query(ArticlePhoto)
                    .filter(ArticlePhoto.article_blueprint_id == blueprint.id)
                    .first()
                )
            if photo:
                photo_url = f"/api/v1/ingestion/photos/{photo.id}"

    return TransactionSaleLineOut(
        id=str(row.id),
        date=row.date,
        excel_row_index=row.excel_row_index,
        excel_file_column=row.excel_file_column,
        status=row.status,
        starting_price=_to_cents(row.starting_price) if row.starting_price is not None else None,
        selling_price=_to_cents(row.selling_price) if row.selling_price is not None else None,
        pre_loyalty_selling_price=(
            _to_cents(row.pre_loyalty_selling_price)
            if row.pre_loyalty_selling_price is not None
            else None
        ),
        is_exchange=bool(row.is_exchange),
        raw_article_code=row.raw_article_code,
        article_id=row.article_id,
        transaction_id=row.transaction_id,
        manual_review=bool(row.manual_review),
        created_at=row.created_at,
        updated_at=row.updated_at,
        article_name=article_name,
        brand_name=brand_name,
        category_name=category_name,
        photo_url=photo_url,
    )


def serialize_transaction(
    db: Session,
    tx: Transaction,
    now: Optional[datetime] = None,
) -> TransactionOut:
    """
    Builds a full TransactionOut representation including economic aggregates and window state.
    """
    indexed_lines = list(enumerate(tx.excel_sales))
    indexed_lines.sort(
        key=lambda pair: (
            0 if pair[1].excel_row_index is not None else 1,
            pair[1].excel_row_index if pair[1].excel_row_index is not None else pair[0],
        )
    )
    lines = [pair[1] for pair in indexed_lines]
    items_out = [_serialize_sale_line(db, r) for r in lines]

    acq_starting = sum(
        (_to_cents(r.starting_price) for r in lines if not r.is_exchange), Decimal("0.00")
    )
    resi_starting = sum(
        (abs(_to_cents(r.starting_price)) for r in lines if r.is_exchange), Decimal("0.00")
    )
    acq_selling = sum(
        (_to_cents(r.selling_price) for r in lines if not r.is_exchange), Decimal("0.00")
    )
    resi_selling = sum(
        (abs(_to_cents(r.selling_price)) for r in lines if r.is_exchange), Decimal("0.00")
    )

    loyalty_disc = _to_cents(tx.loyalty_discount_amount)
    net_list_total = _to_cents(acq_starting - resi_starting)
    net_payable = _to_cents(acq_selling - resi_selling)
    base_cash_discount = _to_cents((acq_starting - acq_selling) - loyalty_disc)

    tx_ledger_entries = sorted(
        tx.loyalty_ledger_entries,
        key=lambda e: (e.created_at or datetime.min, str(e.id)),
    )
    ledger_out = [LoyaltyLedgerEntryOut.model_validate(e) for e in tx_ledger_entries]

    active_cust_entries = [
        e
        for e in tx_ledger_entries
        if tx.customer_id is None or e.customer_id == tx.customer_id
    ]
    points_redeemed_total = sum(
        abs(int(e.points_delta))
        for e in active_cust_entries
        if e.reason == LoyaltyLedgerReason.DISCOUNT_REDEMPTION
    )
    points_net_delta = sum(int(e.points_delta) for e in active_cust_entries)
    points_earned_total = points_net_delta + points_redeemed_total

    disc_display: Optional[str] = None
    if tx.redeemed_discount is not None:
        disc_display = tx.redeemed_discount.display_text
    elif tx.discount_rule_code:
        try:
            t_obj = get_redemption_tier(tx.discount_rule_code)
            disc_display = str(t_obj.get("display_text") or t_obj.get("label") or tx.discount_rule_code)
        except ValueError:
            disc_display = tx.discount_rule_code

    return TransactionOut(
        id=str(tx.id),
        date=tx.date,
        customer_id=tx.customer_id,
        loyalty_discount_amount=loyalty_disc,
        discount_rule_code=tx.discount_rule_code,
        discount_display_text=disc_display,
        identification_status=tx.identification_status,
        window_mode=tx.window_mode or TransactionWindowMode.AUTO_TIMER,
        window_open=is_transaction_window_open(tx, now=now),
        window_opened_at=tx.window_opened_at,
        window_expires_at=tx.window_expires_at,
        closed_at=tx.closed_at,
        close_reason=tx.close_reason,
        net_list_total=net_list_total,
        net_payable=net_payable,
        base_cash_discount=base_cash_discount,
        points_earned_total=points_earned_total,
        points_redeemed_total=points_redeemed_total,
        points_net_delta=points_net_delta,
        items=items_out,
        ledger_entries=ledger_out,
        created_at=tx.created_at,
        updated_at=tx.updated_at,
    )


# ---------------------------------------------------------------------------
# Transaction CRUD & ExcelSale Grouping Services
# ---------------------------------------------------------------------------


def get_transaction_detail(db: Session, transaction_id: str) -> TransactionOut:
    tx = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx:
        raise TransactionNotFoundError(f"Transazione '{transaction_id}' non trovata")
    return serialize_transaction(db, tx)


def create_transaction(
    db: Session,
    payload: TransactionCreateRequest,
    now: Optional[datetime] = None,
) -> TransactionOut:
    """
    Creates a new Transaction from LTDB UI (`window_mode = MANUAL`):
    - Assigns contiguous `excel_row_index` values with `origin = LTDB_UI` and `excel_synced = False`.
    - If `customer_id` is provided, opens the `MANUAL` discount redemption window immediately.
    - Runs the 4-step loyalty ledger engine atomically (without operator discount activation).
    """
    current_dt = now or _utc_now_naive()
    tx_date = payload.date or current_dt.date()

    customer_phone: Optional[str] = None
    if payload.customer_id:
        cust = crm_customer_repo.get(db, payload.customer_id)
        if not cust:
            raise CustomerNotFoundError(f"Cliente '{payload.customer_id}' non trovato")
        if cust.status == CustomerStatus.ANONYMIZED:
            raise ValueError("Impossibile associare una transazione a un profilo cliente anonimizzato")
        customer_phone = cust.phone_number

    tx = Transaction(
        date=tx_date,
        customer_id=payload.customer_id,
        loyalty_discount_amount=Decimal("0.00"),
        discount_rule_code=None,
        identification_status=CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED,
        window_mode=TransactionWindowMode.MANUAL,
    )
    db.add(tx)
    db.flush()

    from src.utils.article_code_normalizer import normalize_excel_article_code
    next_row_idx = _next_available_excel_row_index(db, tx_date)
    reconciled_any_wms = False
    for item_in in payload.items:
        sale_row = ExcelSale(
            date=tx_date,
            excel_row_index=next_row_idx,
            excel_file_column=item_in.excel_file_column,
            status=ExcelSaleStatus.ORPHAN,
            starting_price=float(_to_cents(item_in.starting_price)),
            selling_price=float(_to_cents(item_in.selling_price)),
            is_exchange=bool(item_in.is_exchange),
            raw_article_code=normalize_excel_article_code(item_in.raw_article_code),
            customer_phone=customer_phone,
            transaction_id=tx.id,
            manual_review=False,
            origin=ExcelSaleOrigin.LTDB_UI,
            excel_synced=False,
            pii_cleaned=(payload.customer_id is None),
        )
        next_row_idx += 1
        db.add(sale_row)
        db.flush()

        if item_in.article_id:
            _reconcile_sale_line_with_wms(db, sale_row, item_in.article_id)
            reconciled_any_wms = True
        elif (sale_row.raw_article_code or "").strip():
            from src.services.excel_synchronization_service import try_auto_reconcile_sale

            if try_auto_reconcile_sale(db, sale_row):
                reconciled_any_wms = True

    db.refresh(tx)

    _apply_loyalty_engine(
        db=db,
        transaction=tx,
        target_discount_rule_code=None,
        previous_customer_id=None,
        now=current_dt,
    )

    if tx.customer_id:
        open_or_extend_transaction_window(
            db=db,
            tx=tx,
            mode=TransactionWindowMode.MANUAL,
            now=current_dt,
        )

    db.commit()
    db.refresh(tx)
    if reconciled_any_wms:
        invalidate_search_cache()

    logger.log_execution(
        "loyalty_service",
        "create_transaction",
        "ok",
        transaction_id=tx.id,
        customer_id=tx.customer_id,
        items_count=len(tx.excel_sales),
    )
    return serialize_transaction(db, tx, now=current_dt)


def update_transaction(
    db: Session,
    transaction_id: str,
    payload: TransactionUpdateRequest,
    now: Optional[datetime] = None,
) -> TransactionOut:
    """
    Updates an existing Transaction from LTDB UI:
    - Restores pre-loyalty prices on existing lines (Step 1).
    - Applies optional updates to date, customer_id, and items (operators cannot activate discounts).
    - If customer is changed or unlinked while a discount was active, releases the discount (Q5).
    - Recalculates any already-applied customer discount across updated items and appends `PRICE_CORRECTION`.
    """
    current_dt = now or _utc_now_naive()
    tx = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx:
        raise TransactionNotFoundError(f"Transazione '{transaction_id}' non trovata")

    previous_customer_id = tx.customer_id
    previous_customer = crm_customer_repo.get(db, previous_customer_id) if previous_customer_id else None
    fields_set = payload.model_fields_set

    # Snapshot each row's current discounted & pre-loyalty selling_price BEFORE restoring,
    # so that if a caller resends an untouched row carrying its already-discounted price,
    # we always recalculate discounts from scratch starting from `pre_loyalty_selling_price`.
    prior_price_snapshots: Dict[str, tuple[Decimal, Optional[Decimal]]] = {
        str(r.id): (
            _to_cents(r.selling_price),
            _to_cents(r.pre_loyalty_selling_price)
            if r.pre_loyalty_selling_price is not None
            else None,
        )
        for r in tx.excel_sales
    }

    if _to_cents(tx.loyalty_discount_amount) > Decimal("0.00"):
        restore_pre_loyalty_prices(tx)

    if "date" in fields_set and payload.date is not None:
        tx.date = payload.date
        for r in tx.excel_sales:
            r.date = payload.date

    if "customer_id" in fields_set:
        tx.customer_id = payload.customer_id
        # If replacing a PENDING_ONBOARDING customer on an expired transaction, reopen the window
        # so the new customer (active or onboarding) is synced back to Excel Col O / Col P.
        if (
            tx.closed_at is not None
            and tx.customer_id is not None
            and previous_customer is not None
            and previous_customer.status == CustomerStatus.PENDING_ONBOARDING
        ):
            tx.closed_at = None
            tx.close_reason = None

    customer_phone: Optional[str] = None
    if tx.customer_id:
        cust = crm_customer_repo.get(db, tx.customer_id)
        if not cust:
            raise CustomerNotFoundError(f"Cliente '{tx.customer_id}' non trovato")
        if cust.status == CustomerStatus.ANONYMIZED:
            raise ValueError("Impossibile associare una transazione a un profilo cliente anonimizzato")
        customer_phone = cust.phone_number

    # Preserve existing customer-activated discount ONLY if customer hasn't changed
    target_discount_rule_code = tx.discount_rule_code
    if tx.customer_id is None or (previous_customer_id and previous_customer_id != tx.customer_id):
        target_discount_rule_code = None

    reconciled_any_wms = False
    if "items" in fields_set and payload.items is not None:
        if not payload.items:
            raise ValueError("Una transazione deve contenere almeno una riga di vendita o reso")

        existing_by_id = {str(r.id): r for r in tx.excel_sales}
        kept_ids = set()
        next_row_idx = _next_available_excel_row_index(db, tx.date)

        for item_in in payload.items:
            if item_in.id and item_in.id in existing_by_id:
                row = existing_by_id[item_in.id]
                kept_ids.add(str(row.id))

                if (
                    row.article_id != item_in.article_id
                    or bool(row.is_exchange) != bool(item_in.is_exchange)
                ):
                    if row.article_id:
                        _unreconcile_sale_line_from_wms(db, row)
                        reconciled_any_wms = True
                    row.is_exchange = bool(item_in.is_exchange)
                    if item_in.article_id:
                        _reconcile_sale_line_with_wms(db, row, item_in.article_id)
                        reconciled_any_wms = True

                row.date = tx.date
                row.excel_file_column = item_in.excel_file_column
                row.starting_price = float(_to_cents(item_in.starting_price))

                incoming_sell = _to_cents(item_in.selling_price)
                snap = prior_price_snapshots.get(str(row.id))
                if (
                    snap is not None
                    and snap[1] is not None
                    and not bool(item_in.is_exchange)
                    and incoming_sell == snap[0]
                ):
                    # Caller passed back the previously discounted selling_price unchanged:
                    # start from the clean `pre_loyalty_selling_price` so discount is recalculated from scratch.
                    base_sell = snap[1]
                else:
                    base_sell = incoming_sell

                from src.services.excel_synchronization_service import (
                    record_excel_article_code_before_ui_edit,
                )

                from src.utils.article_code_normalizer import normalize_excel_article_code
                record_excel_article_code_before_ui_edit(row)
                row.selling_price = float(base_sell)
                row.pre_loyalty_selling_price = None
                row.is_exchange = bool(item_in.is_exchange)
                row.raw_article_code = normalize_excel_article_code(item_in.raw_article_code)
                row.customer_phone = customer_phone
                row.manual_review = False
                db.add(row)
                db.flush()
                if (
                    row.status == ExcelSaleStatus.ORPHAN
                    and row.article_id is None
                    and (row.raw_article_code or "").strip()
                ):
                    from src.services.excel_synchronization_service import try_auto_reconcile_sale

                    if try_auto_reconcile_sale(db, row):
                        reconciled_any_wms = True
            else:
                from src.utils.article_code_normalizer import normalize_excel_article_code
                new_row = ExcelSale(
                    date=tx.date,
                    excel_row_index=next_row_idx,
                    excel_file_column=item_in.excel_file_column,
                    status=ExcelSaleStatus.ORPHAN,
                    starting_price=float(_to_cents(item_in.starting_price)),
                    selling_price=float(_to_cents(item_in.selling_price)),
                    is_exchange=bool(item_in.is_exchange),
                    raw_article_code=normalize_excel_article_code(item_in.raw_article_code),
                    customer_phone=customer_phone,
                    transaction_id=tx.id,
                    manual_review=False,
                    origin=ExcelSaleOrigin.LTDB_UI,
                    excel_synced=False,
                    pii_cleaned=(tx.closed_at is not None or tx.customer_id is None),
                )
                next_row_idx += 1
                db.add(new_row)
                db.flush()
                if item_in.article_id:
                    _reconcile_sale_line_with_wms(db, new_row, item_in.article_id)
                    reconciled_any_wms = True
                elif (new_row.raw_article_code or "").strip():
                    from src.services.excel_synchronization_service import try_auto_reconcile_sale

                    if try_auto_reconcile_sale(db, new_row):
                        reconciled_any_wms = True
                kept_ids.add(str(new_row.id))

        for old_id, old_row in list(existing_by_id.items()):
            if old_id not in kept_ids:
                if old_row.article_id:
                    _unreconcile_sale_line_from_wms(db, old_row)
                    reconciled_any_wms = True
                db.delete(old_row)

        db.flush()
        db.refresh(tx)

    for row in tx.excel_sales:
        row.customer_phone = customer_phone
        row.pii_cleaned = (tx.closed_at is not None or tx.customer_id is None)
        if row.manual_review:
            row.manual_review = False
        db.add(row)

    revoked_discounts: List[Dict[str, Any]] = []
    _apply_loyalty_engine(
        db=db,
        transaction=tx,
        target_discount_rule_code=target_discount_rule_code,
        previous_customer_id=previous_customer_id,
        now=current_dt,
        revoked_discounts_out=revoked_discounts,
    )

    if tx.customer_id and tx.closed_at is None:
        if tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_PENDING:
            tx.identification_status = CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED
        open_or_extend_transaction_window(
            db=db,
            tx=tx,
            mode=tx.window_mode or TransactionWindowMode.MANUAL,
            now=current_dt,
        )

    db.commit()
    db.refresh(tx)
    if revoked_discounts:
        dispatch_revoked_discount_notifications(revoked_discounts)
    if reconciled_any_wms:
        invalidate_search_cache()

    logger.log_execution(
        "loyalty_service",
        "update_transaction",
        "ok",
        transaction_id=tx.id,
        customer_id=tx.customer_id,
        discount_rule_code=tx.discount_rule_code,
    )
    return serialize_transaction(db, tx, now=current_dt)


def create_transaction_from_excel_sales(
    db: Session,
    payload: TransactionFromExcelSalesRequest,
    now: Optional[datetime] = None,
) -> TransactionOut:
    """
    Groups one or more existing orphan `ExcelSale` rows (`transaction_id == None`) into a new
    `MANUAL` Transaction from LTDB UI, optionally associating a `customer_id` and opening
    the redemption window.
    """
    current_dt = now or _utc_now_naive()

    unique_ids: List[str] = []
    for sid in payload.excel_sale_ids:
        if sid not in unique_ids:
            unique_ids.append(sid)

    rows = db.query(ExcelSale).filter(ExcelSale.id.in_(unique_ids)).all()
    rows_by_id = {str(r.id): r for r in rows}

    if len(rows_by_id) != len(unique_ids):
        missing = [sid for sid in unique_ids if sid not in rows_by_id]
        raise ValueError(f"Righe vendita ExcelSale non trovate: {missing}")

    ordered_rows = [rows_by_id[sid] for sid in unique_ids]
    for r in ordered_rows:
        if r.transaction_id is not None:
            raise ValueError(
                f"La riga vendita '{r.id}' appartiene già alla transazione '{r.transaction_id}'"
            )
        if r.status == ExcelSaleStatus.UNPROCESSABLE:
            raise ValueError(
                f"La riga vendita '{r.id}' è in stato UNPROCESSABLE e non può essere inserita in una transazione"
            )

    distinct_dates = {r.date for r in ordered_rows}
    if len(distinct_dates) > 1:
        raise ValueError(
            "Tutte le righe ExcelSale raggruppate in una transazione devono appartenere alla stessa data contabile"
        )

    customer_phone: Optional[str] = None
    if payload.customer_id:
        cust = crm_customer_repo.get(db, payload.customer_id)
        if not cust:
            raise CustomerNotFoundError(f"Cliente '{payload.customer_id}' non trovato")
        if cust.status == CustomerStatus.ANONYMIZED:
            raise ValueError("Impossibile associare una transazione a un profilo cliente anonimizzato")
        customer_phone = cust.phone_number

    tx_date = ordered_rows[0].date

    # Inverse flow (A10): if the chosen customer already has an open transaction on `tx_date`,
    # automatically merge these unlinked rows into that open transaction and recalculate any
    # active discount from scratch starting from `pre_loyalty_selling_price`.
    existing_open_tx: Optional[Transaction] = None
    if payload.customer_id:
        open_candidates = (
            db.query(Transaction)
            .filter(
                Transaction.customer_id == payload.customer_id,
                Transaction.date == tx_date,
                Transaction.closed_at.is_(None),
            )
            .order_by(Transaction.created_at.desc())
            .all()
        )
        for cand in open_candidates:
            if is_transaction_window_open(cand, now=current_dt):
                existing_open_tx = cand
                break

    if existing_open_tx is not None:
        tx = existing_open_tx
        if _to_cents(tx.loyalty_discount_amount) > Decimal("0.00"):
            restore_pre_loyalty_prices(tx)

        for r in ordered_rows:
            r.transaction_id = tx.id
            r.customer_phone = customer_phone
            r.manual_review = False
            r.pii_cleaned = False
            db.add(r)

        db.flush()
        db.refresh(tx)

        revoked_discounts: List[Dict[str, Any]] = []
        _apply_loyalty_engine(
            db=db,
            transaction=tx,
            target_discount_rule_code=tx.discount_rule_code,
            previous_customer_id=tx.customer_id,
            now=current_dt,
            revoked_discounts_out=revoked_discounts,
        )

        open_or_extend_transaction_window(
            db=db,
            tx=tx,
            mode=tx.window_mode or TransactionWindowMode.MANUAL,
            now=current_dt,
        )

        db.commit()
        db.refresh(tx)
        if revoked_discounts:
            dispatch_revoked_discount_notifications(revoked_discounts)

        logger.log_execution(
            "loyalty_service",
            "merge_excel_sales_into_open_transaction",
            "ok",
            transaction_id=tx.id,
            customer_id=tx.customer_id,
            merged_sales_count=len(ordered_rows),
        )
        return serialize_transaction(db, tx, now=current_dt)

    tx = Transaction(
        date=tx_date,
        customer_id=payload.customer_id,
        loyalty_discount_amount=Decimal("0.00"),
        discount_rule_code=None,
        identification_status=CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED,
        window_mode=TransactionWindowMode.MANUAL,
    )
    db.add(tx)
    db.flush()

    for r in ordered_rows:
        r.transaction_id = tx.id
        r.customer_phone = customer_phone
        r.manual_review = False
        r.pii_cleaned = (payload.customer_id is None)
        db.add(r)

    db.flush()
    db.refresh(tx)

    _apply_loyalty_engine(
        db=db,
        transaction=tx,
        target_discount_rule_code=None,
        previous_customer_id=None,
        now=current_dt,
    )

    if tx.customer_id:
        open_or_extend_transaction_window(
            db=db,
            tx=tx,
            mode=TransactionWindowMode.MANUAL,
            now=current_dt,
        )

    db.commit()
    db.refresh(tx)

    logger.log_execution(
        "loyalty_service",
        "create_transaction_from_excel_sales",
        "ok",
        transaction_id=tx.id,
        customer_id=tx.customer_id,
        grouped_sales_count=len(ordered_rows),
    )
    return serialize_transaction(db, tx, now=current_dt)


def unlink_customer_and_split_transaction(
    db: Session,
    transaction_id: str,
    now: Optional[datetime] = None,
) -> TransactionUnlinkCustomerResponse:
    """
    Unlinks the customer from an open Transaction (A10):
    - Restores exact `pre_loyalty_selling_price` on all purchase rows and releases any active discount.
    - Splits every `ExcelSale` line out into standalone unlinked sales (`transaction_id = None`,
      `customer_phone = None`, `pii_cleaned = True`).
    - Deletes the now-empty `Transaction` container and re-evaluates the previous customer's discounts.
    """
    tx = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx:
        raise TransactionNotFoundError(f"Transazione '{transaction_id}' non trovata")

    previous_customer_id = tx.customer_id
    is_pending_onboarding = bool(
        tx.customer is not None and tx.customer.status == CustomerStatus.PENDING_ONBOARDING
    )
    if tx.closed_at is not None and not is_pending_onboarding:
        raise ValueError(
            "Impossibile scollegare e separare una transazione già chiusa"
        )

    if _to_cents(tx.loyalty_discount_amount) > Decimal("0.00"):
        restore_pre_loyalty_prices(tx)

    released_cust_id = _release_linked_discount_record(db, str(tx.id))

    indexed_lines = list(enumerate(tx.excel_sales))
    indexed_lines.sort(
        key=lambda pair: (
            0 if pair[1].excel_row_index is not None else 1,
            pair[1].excel_row_index if pair[1].excel_row_index is not None else pair[0],
        )
    )
    detached_sale_ids: List[str] = []
    for _, row in indexed_lines:
        row.transaction_id = None
        row.customer_phone = None
        row.pii_cleaned = True
        row.manual_review = False
        row.pre_loyalty_selling_price = None
        db.add(row)
        detached_sale_ids.append(str(row.id))

    db.flush()
    db.delete(tx)
    db.flush()

    if previous_customer_id:
        reevaluate_customer_discounts(db, previous_customer_id)
    if released_cust_id and released_cust_id != previous_customer_id:
        reevaluate_customer_discounts(db, released_cust_id)

    db.commit()

    logger.log_execution(
        "loyalty_service",
        "unlink_customer_and_split_transaction",
        "ok",
        transaction_id=transaction_id,
        previous_customer_id=previous_customer_id,
        detached_sales_count=len(detached_sale_ids),
    )
    return TransactionUnlinkCustomerResponse(
        status="ok",
        previous_customer_id=previous_customer_id,
        detached_sale_ids=detached_sale_ids,
    )


def detach_item_from_transaction(
    db: Session,
    transaction_id: str,
    sale_id: str,
    now: Optional[datetime] = None,
) -> TransactionOut:
    """
    Detaches a single `ExcelSale` row from an open multi-row Transaction (A6 "Separa transazione"):
    - Restores `pre_loyalty_selling_price` across all rows first (so the detached row also
      recovers its un-discounted base price).
    - Turns the detached row into a standalone unlinked sale (`transaction_id = None`,
      `customer_phone = None`, `pii_cleaned = True`).
    - Recalculates any active loyalty discount from scratch on the remaining rows (or releases
      the discount automatically if the remaining net total drops <= 0).
    """
    current_dt = now or _utc_now_naive()
    tx = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx:
        raise TransactionNotFoundError(f"Transazione '{transaction_id}' non trovata")

    if tx.closed_at is not None:
        raise ValueError("Impossibile separare righe da una transazione già chiusa")

    if len(tx.excel_sales) < 2:
        raise ValueError(
            "Impossibile separare l'unica riga rimasta nella transazione; usa la dissociazione cliente."
        )

    target_row = next((r for r in tx.excel_sales if str(r.id) == str(sale_id)), None)
    if target_row is None:
        raise ValueError(
            f"La riga vendita '{sale_id}' non appartiene alla transazione '{transaction_id}'"
        )

    active_discount_code = tx.discount_rule_code
    if _to_cents(tx.loyalty_discount_amount) > Decimal("0.00"):
        restore_pre_loyalty_prices(tx)

    target_row.transaction_id = None
    target_row.customer_phone = None
    target_row.pii_cleaned = True
    target_row.manual_review = False
    target_row.pre_loyalty_selling_price = None
    db.add(target_row)
    db.flush()
    db.refresh(tx)

    revoked_discounts: List[Dict[str, Any]] = []
    _apply_loyalty_engine(
        db=db,
        transaction=tx,
        target_discount_rule_code=active_discount_code,
        previous_customer_id=tx.customer_id,
        now=current_dt,
        revoked_discounts_out=revoked_discounts,
    )

    if tx.customer_id and tx.closed_at is None:
        open_or_extend_transaction_window(
            db=db,
            tx=tx,
            mode=tx.window_mode or TransactionWindowMode.MANUAL,
            now=current_dt,
        )

    db.commit()
    db.refresh(tx)
    if revoked_discounts:
        dispatch_revoked_discount_notifications(revoked_discounts)

    logger.log_execution(
        "loyalty_service",
        "detach_item_from_transaction",
        "ok",
        transaction_id=tx.id,
        detached_sale_id=sale_id,
        remaining_items=len(tx.excel_sales),
        discount_rule_code=tx.discount_rule_code,
    )
    return serialize_transaction(db, tx, now=current_dt)


def close_transaction_from_ui(
    db: Session,
    transaction_id: str,
    now: Optional[datetime] = None,
) -> TransactionOut:
    """
    Explicitly closes a Transaction's redemption window from LTDB UI (`reason = 'MANUAL'`),
    dispatching the post-purchase WhatsApp summary and marking rows for Excel GDPR cleanup.
    Idempotent if already closed.
    """
    current_dt = now or _utc_now_naive()
    tx = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx:
        raise TransactionNotFoundError(f"Transazione '{transaction_id}' non trovata")

    close_transaction(db=db, transaction_id=transaction_id, reason="MANUAL", now=current_dt)
    db.expire_all()
    tx_after = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx_after:
        raise TransactionNotFoundError(
            f"La transazione '{transaction_id}' era in attesa di conferma ed è stata annullata"
        )
    return serialize_transaction(db, tx_after, now=current_dt)


# ---------------------------------------------------------------------------
# Customer CRM Endpoints Business Logic
# ---------------------------------------------------------------------------


def list_customers(
    db: Session,
    q: Optional[str] = None,
    status: Optional[CustomerStatus] = None,
    birthday_this_week: bool = False,
    today: Optional[date] = None,
) -> List[CustomerListItemOut]:
    """
    Searches and filters customers, enriching each item with dynamically calculated
    `points_balance` and `is_birthday_window_active`.
    """
    current_date = today or _utc_now_naive().date()
    customers = crm_customer_repo.search_customers(db, q=q, status=status)
    balances_map = crm_customer_repo.get_points_balances_map(
        db, [str(c.id) for c in customers]
    )

    results: List[CustomerListItemOut] = []
    for c in customers:
        bday_active = (
            c.status == CustomerStatus.ACTIVE
            and is_date_in_birthday_window(c.birth_date, current_date)
        )
        if birthday_this_week and not bday_active:
            continue

        item = CustomerListItemOut.model_validate(c)
        item.points_balance = balances_map.get(str(c.id), 0)
        item.is_birthday_window_active = bday_active
        results.append(item)

    return results


def get_customer_detail(
    db: Session,
    customer_id: str,
    today: Optional[date] = None,
) -> CustomerDetailOut:
    """
    Returns full customer profile including dynamic `points_balance`, KPIs,
    `customer_discounts` records, transaction history, and immutable `loyalty_point_ledger`.
    """
    current_dt = _utc_now_naive()
    current_date = today or current_dt.date()
    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")

    points_balance = crm_customer_repo.get_points_balance(db, customer.id)
    bday_active = (
        customer.status == CustomerStatus.ACTIVE
        and is_date_in_birthday_window(customer.birth_date, current_date)
    )

    tx_records = crm_customer_repo.get_customer_transactions(db, customer.id)
    transactions_out = [serialize_transaction(db, tx, now=current_dt) for tx in tx_records]

    tx_count = len(transactions_out)
    total_spent = sum((t.net_payable for t in transactions_out), Decimal("0.00"))
    avg_ticket = (
        _to_cents(total_spent / Decimal(tx_count))
        if tx_count > 0
        else Decimal("0.00")
    )

    discount_records = crm_customer_repo.get_customer_discounts(db, customer.id)
    discounts_out = [CustomerDiscountOut.model_validate(d) for d in discount_records]

    ledger_records = crm_customer_repo.get_customer_ledger(db, customer.id)
    ledger_out = [LoyaltyLedgerEntryOut.model_validate(e) for e in ledger_records]

    ledger_count = len(ledger_records)
    can_hard_delete = tx_count == 0 and ledger_count == 0
    hard_delete_block_reason: Optional[str] = None
    if not can_hard_delete:
        reasons_parts: List[str] = []
        if tx_count > 0:
            reasons_parts.append(
                f"{tx_count} transazion{'e' if tx_count == 1 else 'i'}"
            )
        if ledger_count > 0:
            reasons_parts.append(
                f"{ledger_count} moviment{'o' if ledger_count == 1 else 'i'} punti"
            )
        joined_reasons = " e ".join(reasons_parts)
        if customer.status == CustomerStatus.ANONYMIZED:
            hard_delete_block_reason = (
                f"Impossibile eliminare definitivamente: il profilo è associato a {joined_reasons}."
            )
        else:
            hard_delete_block_reason = (
                f"Impossibile eliminare definitivamente: il cliente è associato a {joined_reasons}. "
                "Usa la funzione «Anonimizza Cliente» per la rimozione dei dati personali (GDPR)."
            )

    detail = CustomerDetailOut.model_validate(customer)
    detail.points_balance = points_balance
    detail.is_birthday_window_active = bday_active
    detail.can_hard_delete = can_hard_delete
    detail.hard_delete_block_reason = hard_delete_block_reason
    detail.kpi = CustomerKpiOut(
        points_balance=points_balance,
        total_spent=_to_cents(total_spent),
        transactions_count=tx_count,
        avg_ticket=avg_ticket,
    )
    detail.discounts = discounts_out
    detail.transactions = transactions_out
    detail.loyalty_ledger = ledger_out
    return detail


def update_customer(
    db: Session,
    customer_id: str,
    payload: CustomerPatchRequest,
    now: Optional[datetime] = None,
    today: Optional[date] = None,
) -> CustomerDetailOut:
    """
    Updates customer demographic data and GDPR marketing/profiling consent flags.
    """
    current_dt = now or _utc_now_naive()
    current_date = today or current_dt.date()

    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")

    if customer.status == CustomerStatus.ANONYMIZED:
        raise ValueError("Impossibile modificare un profilo cliente anonimizzato")

    fields_set = payload.model_fields_set

    if "phone_number" in fields_set and payload.phone_number is not None:
        new_phone = normalize_phone_number(payload.phone_number)
        if new_phone != customer.phone_number:
            existing = crm_customer_repo.get_by_phone_number(db, new_phone)
            if existing and existing.id != customer.id:
                raise CustomerAlreadyExistsError(existing)
            customer.phone_number = new_phone

    if "first_name" in fields_set and payload.first_name is not None:
        customer.first_name = normalize_title_case(payload.first_name, "first_name")

    if "last_name" in fields_set and payload.last_name is not None:
        customer.last_name = normalize_title_case(payload.last_name, "last_name")

    if "address" in fields_set and payload.address is not None:
        customer.address = normalize_title_case(payload.address, "address")

    if "birth_date" in fields_set and payload.birth_date is not None:
        bdate = payload.birth_date
        age = (
            current_date.year
            - bdate.year
            - ((current_date.month, current_date.day) < (bdate.month, bdate.day))
        )
        if age < 18:
            raise ValueError(
                "Data di nascita non valida: il cliente deve essere maggiorenne (età >= 18 anni)"
            )
        customer.birth_date = bdate

    consents_changed = False
    if "consent_marketing" in fields_set and payload.consent_marketing is not None:
        customer.consent_marketing = bool(payload.consent_marketing)
        consents_changed = True

    if "consent_profiling" in fields_set and payload.consent_profiling is not None:
        customer.consent_profiling = bool(payload.consent_profiling)
        consents_changed = True

    if consents_changed:
        customer.consent_updated_at = current_dt

    db.add(customer)
    db.commit()
    db.refresh(customer)

    logger.log_execution(
        "loyalty_service",
        "update_customer",
        "ok",
        customer_id=customer.id,
    )
    return get_customer_detail(db, customer.id, today=current_date)


def adjust_customer_points(
    db: Session,
    customer_id: str,
    points_delta: int,
    send_notification: bool = False,
    now: Optional[datetime] = None,
) -> CustomerDetailOut:
    """
    Admin/Cassa operation: appends an immutable `ADMIN_ADJUSTMENT` movement to `loyalty_point_ledger`
    and re-evaluates open `customer_discounts`.
    Sends a WhatsApp notification ONLY when `send_notification=True` AND the customer is `ACTIVE`.
    """
    current_dt = now or _utc_now_naive()
    if points_delta == 0:
        raise ValueError("La rettifica punti (points_delta) deve essere diversa da zero")

    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")

    if customer.status == CustomerStatus.ANONYMIZED:
        raise ValueError("Impossibile rettificare i punti di un profilo cliente anonimizzato")

    entry = LoyaltyPointLedger(
        customer_id=customer.id,
        transaction_id=None,
        points_delta=int(points_delta),
        reason=LoyaltyLedgerReason.ADMIN_ADJUSTMENT,
        created_at=current_dt,
    )
    db.add(entry)
    db.flush()
    reevaluate_customer_discounts(db, customer.id)
    db.commit()
    db.refresh(customer)

    notified = False
    if (
        send_notification
        and customer.phone_number
        and customer.status == CustomerStatus.ACTIVE
    ):
        from src.services.whatsapp_service import get_whatsapp_provider

        points_balance = crm_customer_repo.get_points_balance(db, customer.id)
        customer_name = (customer.first_name or "").strip() or "Cliente"
        try:
            provider = get_whatsapp_provider()
            provider.send_post_purchase_summary(
                phone_number=str(customer.phone_number),
                customer_name=customer_name,
                points_balance=points_balance,
            )
            notified = True
            logger.log_execution(
                "loyalty_service",
                "points_adjustment_summary_sent",
                "ok",
                customer_id=customer.id,
                points_delta=points_delta,
                points_balance=points_balance,
            )
        except Exception as exc:
            logger.log_execution(
                "loyalty_service",
                "points_adjustment_summary_error",
                "err",
                customer_id=customer.id,
                points_delta=points_delta,
                exc=exc,
            )

    logger.log_execution(
        "loyalty_service",
        "adjust_customer_points",
        "ok",
        customer_id=customer.id,
        points_delta=points_delta,
        send_notification=bool(send_notification),
        notified=notified,
    )
    return get_customer_detail(db, customer.id, today=current_dt.date())


def delete_customer_permanently(
    db: Session,
    customer_id: str,
) -> CustomerHardDeleteResponse:
    """
    Cassa/Admin permanent hard-delete operation (CR-03):
    Allowed ONLY for customer profiles (including ANONYMIZED) with 0 associated transactions
    AND 0 loyalty_point_ledger movements.
    Uses an atomic conditional DELETE (`NOT EXISTS`) so concurrent transaction associations
    cannot be silently unlinked via `ON DELETE SET NULL`.
    Logs only technical `customer_id` (zero PII).
    """
    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")

    tx_count = (
        db.query(func.count(Transaction.id))
        .filter(Transaction.customer_id == customer.id)
        .scalar()
        or 0
    )
    ledger_count = (
        db.query(func.count(LoyaltyPointLedger.id))
        .filter(LoyaltyPointLedger.customer_id == customer.id)
        .scalar()
        or 0
    )
    if tx_count > 0 or ledger_count > 0:
        raise CustomerDeletionBlockedError(
            "Impossibile eliminare definitivamente: il cliente risulta associato a una o più transazioni o movimenti punti. "
            "Usa la funzione «Anonimizza Cliente» per rimuovere i dati personali."
        )

    # Clean up accessory pre-activated discount rows before conditional delete
    db.query(CustomerDiscount).filter(
        CustomerDiscount.customer_id == customer.id
    ).delete(synchronize_session=False)

    has_tx = exists().where(Transaction.customer_id == Customer.id)
    has_ledger = exists().where(LoyaltyPointLedger.customer_id == Customer.id)
    del_res = db.execute(
        delete(Customer).where(
            Customer.id == customer.id,
            ~has_tx,
            ~has_ledger,
        )
    )
    if del_res.rowcount != 1:
        db.rollback()
        raise CustomerDeletionBlockedError(
            "Impossibile eliminare definitivamente: il cliente risulta ora associato a una o più transazioni o movimenti punti."
        )

    db.commit()

    logger.log_execution(
        "loyalty_service",
        "delete_customer_permanently",
        "ok",
        customer_id=str(customer_id),
    )
    return CustomerHardDeleteResponse(
        status="ok",
        deleted_customer_id=str(customer_id),
    )


def anonymize_customer(
    db: Session,
    customer_id: str,
    now: Optional[datetime] = None,
) -> CustomerDetailOut:
    """
    GDPR Right-to-be-Forgotten operation:
    - Anonymizes personal fields, revokes consents, zeroes out positive points balance,
      and deletes any unredeemed open `customer_discounts` records.
    """
    current_dt = now or _utc_now_naive()
    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")

    current_balance = crm_customer_repo.get_points_balance(db, customer.id)
    if current_balance > 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=customer.id,
                transaction_id=None,
                points_delta=-current_balance,
                reason=LoyaltyLedgerReason.ADMIN_ADJUSTMENT,
                created_at=current_dt,
            )
        )

    db.query(CustomerDiscount).filter(
        CustomerDiscount.customer_id == customer.id,
        CustomerDiscount.status != CustomerDiscountStatus.REDEEMED,
    ).delete(synchronize_session=False)

    customer.first_name = "ANONIMO"
    customer.last_name = "ANONIMO"
    customer.phone_number = None
    customer.birth_date = None
    customer.address = None
    customer.status = CustomerStatus.ANONYMIZED
    customer.consent_marketing = False
    customer.consent_profiling = False
    customer.consent_updated_at = current_dt
    customer.whatsapp_flow_token = None
    customer.retention_expires_at = None

    db.add(customer)
    db.commit()
    db.refresh(customer)

    logger.log_execution(
        "loyalty_service",
        "anonymize_customer",
        "ok",
        customer_id=customer.id,
        zeroed_points=max(0, current_balance),
    )
    return get_customer_detail(db, customer.id, today=current_dt.date())


def merge_customers(
    db: Session,
    payload: CustomerMergeRequest,
    now: Optional[datetime] = None,
) -> CustomerDetailOut:
    """
    Merges two duplicate customer profiles (`source -> target`), deduplicating any open
    `CustomerDiscount` records on the same `discount_rule_code`.
    """
    current_dt = now or _utc_now_naive()
    source_id = payload.source_customer_id.strip()
    target_id = payload.target_customer_id.strip()

    if source_id == target_id:
        raise ValueError("Impossibile unire un profilo cliente con se stesso")

    source_customer = crm_customer_repo.get(db, source_id)
    if not source_customer:
        raise CustomerNotFoundError(f"Profilo cliente sorgente '{source_id}' non trovato")

    target_customer = crm_customer_repo.get(db, target_id)
    if not target_customer:
        raise CustomerNotFoundError(f"Profilo cliente destinazione '{target_id}' non trovato")

    if target_customer.status == CustomerStatus.ANONYMIZED:
        raise ValueError("Impossibile unire un profilo verso un cliente destinazione anonimizzato")

    # Reassign Transactions & Ledger entries
    db.query(Transaction).filter(Transaction.customer_id == source_customer.id).update(
        {Transaction.customer_id: target_customer.id},
        synchronize_session=False,
    )
    db.query(LoyaltyPointLedger).filter(
        LoyaltyPointLedger.customer_id == source_customer.id
    ).update(
        {LoyaltyPointLedger.customer_id: target_customer.id},
        synchronize_session=False,
    )

    # Reassign or deduplicate CustomerDiscount records
    target_open_codes = {
        d.discount_rule_code
        for d in db.query(CustomerDiscount)
        .filter(
            CustomerDiscount.customer_id == target_customer.id,
            CustomerDiscount.status.in_(
                [CustomerDiscountStatus.AVAILABLE, CustomerDiscountStatus.UNAVAILABLE]
            ),
        )
        .all()
    }
    source_discounts = (
        db.query(CustomerDiscount)
        .filter(CustomerDiscount.customer_id == source_customer.id)
        .all()
    )
    for sd in source_discounts:
        if sd.status == CustomerDiscountStatus.REDEEMED:
            sd.customer_id = target_customer.id
            db.add(sd)
        elif sd.discount_rule_code in target_open_codes:
            db.delete(sd)
        else:
            sd.customer_id = target_customer.id
            target_open_codes.add(sd.discount_rule_code)
            db.add(sd)

    latest_dates = [
        d
        for d in (
            target_customer.last_purchase_date,
            source_customer.last_purchase_date,
            crm_customer_repo.get_latest_transaction_date(db, target_customer.id),
        )
        if d is not None
    ]
    if latest_dates:
        newest_date = max(latest_dates)
        target_customer.last_purchase_date = newest_date
        if target_customer.status == CustomerStatus.ACTIVE:
            anchor_dt = datetime(
                newest_date.year,
                newest_date.month,
                newest_date.day,
                current_dt.hour,
                current_dt.minute,
                current_dt.second,
            )
            target_customer.retention_expires_at = _add_months(
                anchor_dt, settings.WHATSAPP_RETENTION_MONTHS
            )

    db.flush()
    db.refresh(source_customer)
    db.delete(source_customer)
    db.add(target_customer)
    db.flush()
    reevaluate_customer_discounts(db, target_customer.id)
    db.commit()
    db.refresh(target_customer)

    logger.log_execution(
        "loyalty_service",
        "merge_customers",
        "ok",
        source_customer_id=source_id,
        target_customer_id=target_id,
    )
    return get_customer_detail(db, target_customer.id, today=current_dt.date())
