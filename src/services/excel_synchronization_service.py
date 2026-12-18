import hashlib
import json
import threading
from typing import List, Dict, Any, Optional, Set, Tuple
from datetime import date
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.logger import get_logger
from src.core.database import SessionLocal
from src.repositories.excel_synchronization_repo import excel_synchronization_repo
from src.repositories.wms_repo import wms_repo
from src.schemas.excel_sales import (
    ExcelSaleCreate,
    ExcelSaleStatus,
    ExcelRowPushItem,
    FullState,
    FullStateRow,
)
from src.schemas.wms import StockUpdate
from src.models.wms import ArticleStatus, MovementReason
from src.services.search_service import invalidate_search_cache

try:
    import openpyxl
except ImportError:
    openpyxl = None

logger = get_logger()

INVALID_PHONE_PREFIX = "INVALID:"
MASS_OVERWRITE_THRESHOLD = 5


class HistoricalFileError(Exception):
    """Raised when incoming sales data matches a historical date pattern."""
    def __init__(self, message: str, matched_date: Optional[date] = None):
        super().__init__(message)
        self.matched_date = matched_date


class MassOverwriteError(Exception):
    """Raised when a single push-batch attempts to overwrite prices/columns on too many existing rows."""
    def __init__(self, message: str, overwritten_count: int, threshold: int = MASS_OVERWRITE_THRESHOLD):
        super().__init__(message)
        self.overwritten_count = overwritten_count
        self.threshold = threshold


def get_agent_config() -> Dict[str, Any]:
    """Reads current configuration for the standalone edge agent."""
    import yaml
    from src.core.config import BASE_DIR

    config_path = BASE_DIR / "src" / "config.yaml"
    cfg = {}
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}

    return {
        "excel_file_path": str(cfg.get("excel_file_path", settings.EXCEL_FILE_PATH)),
        "excel_code_column": str(cfg.get("excel_code_column", settings.EXCEL_CODE_COLUMN or "N")),
        "excel_phone_column": str(cfg.get("excel_phone_column", getattr(settings, "EXCEL_PHONE_COLUMN", "O") or "O")),
        "excel_status_column": str(cfg.get("excel_status_column", getattr(settings, "EXCEL_STATUS_COLUMN", "P") or "P")),
        "start_row": int(cfg.get("excel_start_row", getattr(settings, "EXCEL_START_ROW", 2))),
        "excel_polling_interval": int(cfg.get("excel_polling_interval", settings.EXCEL_POLLING_INTERVAL)),
        "active_transaction_polling_interval": float(
            cfg.get(
                "excel_active_polling_interval",
                getattr(settings, "EXCEL_ACTIVE_POLLING_INTERVAL", 1.0),
            )
        ),
        "retention_days": int(cfg.get("excel_retention_days", getattr(settings, "EXCEL_RETENTION_DAYS", 30))),
    }


# ---------------------------------------------------------------------------
# Phase 4 Macro-Area 4: Remote Agent Commands Queue & Diagnostic Status
# ---------------------------------------------------------------------------

_agent_commands_lock = threading.Lock()
_agent_commands_queue: List[Dict[str, Any]] = []

_agent_status_lock = threading.Lock()
_latest_agent_status: Dict[str, Any] = {
    "configured_file": None,
    "monitored_file": None,
    "file_readable": False,
    "last_sync_at": None,
    "applied_state_hash": None,
    "reported_at": None,
}


def enqueue_agent_command(command: Dict[str, Any]) -> None:
    """Queues a remote command (`update_excel_path`, `force_sync`, `update_config`) for the Edge Agent."""
    if not command or not isinstance(command, dict):
        return
    with _agent_commands_lock:
        _agent_commands_queue.append(dict(command))


def drain_agent_commands() -> List[Dict[str, Any]]:
    """Atomically drains and returns all queued remote commands for the Edge Agent."""
    with _agent_commands_lock:
        items = list(_agent_commands_queue)
        _agent_commands_queue.clear()
        return items


def clear_agent_commands() -> None:
    """Clears the pending Edge Agent commands queue (useful for test cleanup)."""
    with _agent_commands_lock:
        _agent_commands_queue.clear()


def get_pending_agent_commands_count() -> int:
    """Returns the number of pending commands currently waiting for the Edge Agent."""
    with _agent_commands_lock:
        return len(_agent_commands_queue)


def record_agent_status(agent_status: Optional[Dict[str, Any]]) -> None:
    """Records the latest diagnostic status reported by the standalone Edge Agent."""
    if not agent_status or not isinstance(agent_status, dict):
        return
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).isoformat()
    with _agent_status_lock:
        _latest_agent_status.update({
            "configured_file": agent_status.get("configured_file"),
            "monitored_file": agent_status.get("monitored_file"),
            "file_readable": bool(agent_status.get("file_readable", False)),
            "last_sync_at": agent_status.get("last_sync_at"),
            "applied_state_hash": agent_status.get("applied_state_hash"),
            "reported_at": now_iso,
        })


def reset_agent_status() -> None:
    """Resets the cached Edge Agent diagnostic status (useful for test cleanup)."""
    with _agent_status_lock:
        _latest_agent_status.update({
            "configured_file": None,
            "monitored_file": None,
            "file_readable": False,
            "last_sync_at": None,
            "applied_state_hash": None,
            "reported_at": None,
        })


def _format_customer_short_name(customer: Any) -> str:
    """Formats customer display name for Excel Col P as '<Initial>. <LastName>' (e.g. 'M. Rossi')."""
    first = (getattr(customer, "first_name", None) or "").strip()
    last = (getattr(customer, "last_name", None) or "").strip()
    if first and last:
        return f"{first[0].upper()}. {last}"
    if last:
        return last
    if first:
        return first
    return getattr(customer, "phone_number", None) or "Cliente"


def _format_open_window_status(
    customer: Any, effective_balance: int, tx: Any, disc_amt: Any
) -> Tuple[str, str, str]:
    """
    Formats the descriptive open-window Col P status string in two distinct sub-states,
    returning `(col_p_status, col_p_action_hint, status_style)`:
    - Sub-state 1 (pre-discount):
      `("✅ <Initial>. <LastName> - <pts> pt - Salva per chiudere", "- Salva per chiudere", "confirmed")`
    - Sub-state 2 (post-discount, PERCENTAGE):
      `("🎁 <Initial>. <LastName> - <val>% sconto (-€ <amt>) - <post_pts> pt - Salva per chiudere", "- Salva per chiudere", "discounted")`
    - Sub-state 2 (post-discount, FIXED / fallback):
      `("🎁 <Initial>. <LastName> - Sconto -€ <amt> - <post_pts> pt - Salva per chiudere", "- Salva per chiudere", "discounted")`
    """
    from decimal import Decimal
    from src.services.loyalty_service import get_redemption_tier

    short_name = _format_customer_short_name(customer)
    hint = "- Salva per chiudere"
    if disc_amt > Decimal("0.00"):
        tier = None
        if getattr(tx, "discount_rule_code", None):
            try:
                tier = get_redemption_tier(str(tx.discount_rule_code))
            except ValueError:
                tier = None

        if tier is not None:
            dtype = str(tier.get("discount_type") or "PERCENTAGE").strip().upper()
            dval = float(tier.get("discount_value") or 0.0)
            if dtype == "PERCENTAGE" and dval > 0.0:
                return (
                    f"🎁 {short_name} - {dval:g}% sconto (-€ {disc_amt:.2f}) - "
                    f"{effective_balance} pt {hint}",
                    hint,
                    "discounted",
                )
        return (
            f"🎁 {short_name} - Sconto -€ {disc_amt:.2f} - "
            f"{effective_balance} pt {hint}",
            hint,
            "discounted",
        )

    return (
        f"✅ {short_name} - {effective_balance} pt {hint}",
        hint,
        "confirmed",
    )


def _round_opt_price(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        return round(float(val), 2)
    except (ValueError, TypeError):
        return None


def reconcile_ui_rows_on_ingest(
    db: Session,
    target_date: date,
    rows: List[ExcelRowPushItem],
) -> None:
    """
    Resolves index collisions between newly pushed physical Excel rows and unsynced `LTDB_UI` rows:
    - If an incoming row at `row_idx` has identical item fields to an unsynced `LTDB_UI` row at `row_idx`,
      marks that `LTDB_UI` row `excel_synced = True` (idempotent echo).
    - If values differ (the cashier typed a physical sale on `row_idx` before receiving `full_state`),
      the physical Excel row wins `row_idx` and all unsynced `LTDB_UI` rows from the minimum colliding
      index onwards are shifted contiguously to `max(all_indices) + 1, +2, ...` without losing data.
    """
    from src.models.excel_sales import ExcelSale, ExcelSaleOrigin

    if not rows:
        return

    all_day_rows = (
        db.query(ExcelSale)
        .filter(ExcelSale.date == target_date)
        .order_by(ExcelSale.excel_row_index.is_(None).asc(), ExcelSale.excel_row_index.asc())
        .all()
    )
    if not all_day_rows:
        return

    by_idx = {r.excel_row_index: r for r in all_day_rows if r.excel_row_index is not None}
    min_colliding_ui_idx: Optional[int] = None

    for item in rows:
        existing = by_idx.get(item.excel_row_index)
        if existing is None:
            continue
        if existing.origin != ExcelSaleOrigin.LTDB_UI or existing.excel_synced:
            continue

        same_values = (
            _round_opt_price(existing.starting_price) == _round_opt_price(item.starting_price)
            and _round_opt_price(existing.selling_price) == _round_opt_price(item.selling_price)
            and existing.excel_file_column == item.excel_file_column
            and bool(existing.is_exchange) == bool(item.is_exchange)
        )
        if same_values:
            existing.excel_synced = True
            db.add(existing)
        else:
            if min_colliding_ui_idx is None or item.excel_row_index < min_colliding_ui_idx:
                min_colliding_ui_idx = item.excel_row_index

    if min_colliding_ui_idx is not None:
        unsynced_ui_to_shift = [
            r
            for r in all_day_rows
            if r.excel_row_index is not None
            and r.excel_row_index >= min_colliding_ui_idx
            and r.origin == ExcelSaleOrigin.LTDB_UI
            and not r.excel_synced
        ]
        unsynced_ui_to_shift.sort(key=lambda r: int(r.excel_row_index))
        shifting_ids = {r.id for r in unsynced_ui_to_shift}

        non_shifted_db_indices = [
            int(r.excel_row_index)
            for r in all_day_rows
            if r.excel_row_index is not None and r.id not in shifting_ids
        ]
        max_non_shifted_db_idx = max(non_shifted_db_indices) if non_shifted_db_indices else 1
        max_incoming_idx = max(r.excel_row_index for r in rows)
        next_free_idx = max(max_non_shifted_db_idx, max_incoming_idx) + 1

        for offset, ui_row in reversed(list(enumerate(unsynced_ui_to_shift))):
            ui_row.excel_row_index = next_free_idx + offset
            db.add(ui_row)
            db.flush()

    db.flush()


# Tracks the last `raw_article_code` value received from Excel (Col N) per ExcelSale ID.
# Because `ltdb_forwarder.py` remains untouched and unconditionally syncs Col N to
# `FullStateRow.raw_article_code`, echoing Excel's own last-known value (and `None` for
# LTDB_UI rows or Excel rows where Col N was blank) guarantees one-way Excel -> LTDB sync
# for the Article column: LTDB never writes UI-entered article codes to Excel AND never
# wipes codes the cashier typed in Excel.
_excel_last_known_article_code: Dict[str, Optional[str]] = {}


def record_excel_article_code_before_ui_edit(sale: Any) -> None:
    """Snapshots what Excel currently holds in Col N before a UI edit changes `sale.raw_article_code`."""
    from src.models.excel_sales import ExcelSaleOrigin

    sale_id_str = str(sale.id)
    if sale_id_str not in _excel_last_known_article_code:
        _excel_last_known_article_code[sale_id_str] = (
            sale.raw_article_code if sale.origin == ExcelSaleOrigin.EXCEL else None
        )


def _get_full_state_article_code(sale: Any) -> Optional[str]:
    """
    Returns the `raw_article_code` to echo in `FullStateRow` so the untouched forwarder
    leaves Excel Col N untouched for LTDB UI edits while preserving Excel-entered codes.
    """
    from src.models.excel_sales import ExcelSaleOrigin

    sale_id_str = str(sale.id)
    if sale_id_str in _excel_last_known_article_code:
        return _excel_last_known_article_code[sale_id_str]
    if sale.origin == ExcelSaleOrigin.EXCEL:
        return sale.raw_article_code
    return None


def build_full_state(db: Session, target_date: date) -> FullState:
    """
    Builds the canonical declarative `FullState` of all valued rows on `target_date`.
    - Backfills progressive `excel_row_index` on any row still holding `NULL`.
    - Skips `UNPROCESSABLE` rows so typos in Excel are not overwritten before the cashier fixes them.
    - Populates `col_o_phone` and `col_p_status` strictly while a transaction's window is open
      (`closed_at is None`), wiping both to `""` on closed / `pii_cleaned` / anonymous rows (GDPR).
    """
    from decimal import Decimal
    from sqlalchemy.orm import joinedload
    from src.models.crm import CustomerIdentificationStatus, CustomerStatus, Transaction
    from src.models.excel_sales import ExcelSale
    from src.repositories.crm_repo import crm_customer_repo
    from src.services.loyalty_service import _next_available_excel_row_index, _to_cents

    day_sales = (
        db.query(ExcelSale)
        .filter(ExcelSale.date == target_date)
        .order_by(
            ExcelSale.excel_row_index.is_(None).asc(),
            ExcelSale.excel_row_index.asc(),
            ExcelSale.created_at.asc(),
        )
        .all()
    )

    assigned_any = False
    for sale in day_sales:
        if sale.excel_row_index is None:
            sale.excel_row_index = _next_available_excel_row_index(db, target_date)
            db.add(sale)
            db.flush()
            assigned_any = True

    if assigned_any:
        db.commit()
        day_sales.sort(key=lambda s: int(s.excel_row_index or 0))

    tx_ids = list({str(s.transaction_id) for s in day_sales if s.transaction_id})
    tx_map: Dict[str, Transaction] = {}
    balances_map: Dict[str, int] = {}
    if tx_ids:
        tx_objs = (
            db.query(Transaction)
            .options(joinedload(Transaction.customer))
            .filter(Transaction.id.in_(tx_ids))
            .all()
        )
        tx_map = {str(t.id): t for t in tx_objs}
        cust_ids = list({str(t.customer_id) for t in tx_objs if t.customer_id})
        if cust_ids:
            balances_map = crm_customer_repo.get_effective_available_points_map(db, cust_ids)

    state_rows: List[FullStateRow] = []
    for sale in day_sales:
        if sale.excel_row_index is None or sale.status == ExcelSaleStatus.UNPROCESSABLE:
            continue

        col_o_phone = ""
        col_p_status = ""
        col_p_action_hint = ""
        status_style: Optional[str] = None
        is_discounted = False
        identification_pending = False
        close_on_save = False

        tx = tx_map.get(str(sale.transaction_id)) if sale.transaction_id else None
        if tx is not None and tx.closed_at is None and not sale.pii_cleaned and tx.customer is not None:
            cust = tx.customer
            col_o_phone = cust.phone_number or ""
            if cust.status == CustomerStatus.PENDING_ONBOARDING:
                col_p_status = "📱 In attesa registrazione WhatsApp..."
                col_p_action_hint = ""
                status_style = "onboarding"
                identification_pending = False
                close_on_save = False
            elif tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_PENDING:
                short_name = _format_customer_short_name(cust)
                col_p_action_hint = "- Salva per confermare"
                col_p_status = f"❓ {short_name} {col_p_action_hint}"
                status_style = "pending"
                identification_pending = True
                close_on_save = False
            else:
                balance = balances_map.get(str(cust.id), 0)
                disc_amt = _to_cents(tx.loyalty_discount_amount)
                col_p_status, col_p_action_hint, status_style = _format_open_window_status(
                    cust, balance, tx, disc_amt
                )
                is_discounted = bool(
                    not sale.is_exchange and disc_amt > Decimal("0.00")
                )
                identification_pending = False
                close_on_save = True
        elif (
            tx is None
            and not sale.pii_cleaned
            and (sale.customer_phone or "").startswith(INVALID_PHONE_PREFIX)
        ):
            col_o_phone = (sale.customer_phone or "")[len(INVALID_PHONE_PREFIX) :]
            col_p_action_hint = "- Correggi tel. e salva"
            col_p_status = f"❌ Numero non valido {col_p_action_hint}"
            status_style = "error"
            identification_pending = False
            close_on_save = False

        state_rows.append(
            FullStateRow(
                excel_row_index=int(sale.excel_row_index),
                excel_file_column=sale.excel_file_column,
                starting_price=_round_opt_price(sale.starting_price),
                selling_price=_round_opt_price(sale.selling_price),
                is_exchange=bool(sale.is_exchange),
                # One-way Article sync (Excel -> LTDB only): never transmit UI-entered codes to Excel,
                # while echoing Excel's own last-known Col N value so the untouched forwarder never wipes it.
                raw_article_code=_get_full_state_article_code(sale),
                col_o_phone=col_o_phone,
                col_p_status=col_p_status,
                col_p_action_hint=col_p_action_hint,
                status_style=status_style,
                is_discounted=is_discounted,
                identification_pending=identification_pending,
                close_on_save=close_on_save,
            )
        )

    canonical_payload = {
        "date": target_date.isoformat(),
        "rows": [r.model_dump() for r in state_rows],
    }
    canonical_json = json.dumps(canonical_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    state_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    return FullState(
        date=target_date.isoformat(),
        state_hash=state_hash,
        rows=state_rows,
    )


def _mark_ui_rows_synced_if_hash_matches(
    db: Session,
    target_date: date,
    applied_state_hash: Optional[str],
    computed_state: FullState,
) -> Optional[FullState]:
    """
    If the forwarder reports `applied_state_hash == computed_state.state_hash`, marks all
    `LTDB_UI` rows on `target_date` as `excel_synced = True` and returns `None` (no rewrite needed).
    Otherwise returns `computed_state`.

    Performs a read-only existence check before issuing an `UPDATE` so idle heartbeats do not
    acquire unnecessary SQLite write locks or leave uncommitted write transactions open.
    """
    from src.models.excel_sales import ExcelSale, ExcelSaleOrigin

    if applied_state_hash and applied_state_hash == computed_state.state_hash:
        has_unsynced_ui_rows = (
            db.query(ExcelSale.id)
            .filter(
                ExcelSale.date == target_date,
                ExcelSale.origin == ExcelSaleOrigin.LTDB_UI,
                ExcelSale.excel_synced.is_(False),
            )
            .first()
            is not None
        )
        if has_unsynced_ui_rows:
            (
                db.query(ExcelSale)
                .filter(
                    ExcelSale.date == target_date,
                    ExcelSale.origin == ExcelSaleOrigin.LTDB_UI,
                    ExcelSale.excel_synced.is_(False),
                )
                .update({ExcelSale.excel_synced: True}, synchronize_session=False)
            )
            db.commit()
        return None
    return computed_state


def _detach_sale_from_open_transaction(
    db: Session,
    sale: Any,
    old_tx: Any,
    manual_price_edited: bool = False,
    revoked_discounts_out: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """
    Detaches `sale` from an OPEN Transaction (`old_tx.closed_at is None`), whether provisional
    (`IDENTIFICATION_PENDING` / `PENDING_ONBOARDING`) or already confirmed/discounted
    (`IDENTIFICATION_CONFIRMED`):
    - Restores `pre_loyalty_selling_price` across `old_tx.excel_sales` before detaching `sale`
      (preserving a manual price edit on `sale` if the cashier explicitly modified its price too).
    - If 0 rows remain on `old_tx`, releases any linked `CustomerDiscount` back to `AVAILABLE`,
      deletes provisional ledger entries, cancels the window timer, deletes `old_tx`, and
      re-evaluates the customer's discounts.
    - If >= 1 rows remain on `old_tx`, recalculates loyalty discounts/points on the remaining cart.
    Returns True if `old_tx` still exists and remains an open confirmed transaction (needs timer refresh).
    """
    from decimal import Decimal
    from src.models.crm import CustomerIdentificationStatus
    from src.services.loyalty_service import (
        _apply_loyalty_engine,
        _release_linked_discount_record,
        _to_cents,
        reevaluate_customer_discounts,
        restore_pre_loyalty_prices,
    )
    from src.services.transaction_window_service import cancel_transaction_timer

    old_tx_id_str = str(old_tx.id)
    previous_customer_id = str(old_tx.customer_id) if old_tx.customer_id else None
    active_discount_code = old_tx.discount_rule_code
    manual_sale_price = sale.selling_price if manual_price_edited else None

    if _to_cents(old_tx.loyalty_discount_amount) > Decimal("0.00"):
        restore_pre_loyalty_prices(old_tx)
        if manual_price_edited and manual_sale_price is not None:
            sale.selling_price = manual_sale_price

    sale.transaction_id = None
    sale.customer_phone = None
    sale.pii_cleaned = True
    sale.pre_loyalty_selling_price = None
    db.add(sale)
    db.flush()

    db.refresh(old_tx)
    remaining_sales = [s for s in old_tx.excel_sales if s.transaction_id == old_tx.id]

    if not remaining_sales:
        released_cust_id = _release_linked_discount_record(db, old_tx_id_str)
        for entry in list(old_tx.loyalty_ledger_entries):
            db.delete(entry)
        old_tx.customer = None
        db.flush()
        cancel_transaction_timer(old_tx_id_str)
        db.delete(old_tx)
        db.flush()
        if previous_customer_id:
            reevaluate_customer_discounts(db, previous_customer_id)
        if released_cust_id and str(released_cust_id) != str(previous_customer_id):
            reevaluate_customer_discounts(db, str(released_cust_id))
        return False

    if old_tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED:
        _apply_loyalty_engine(
            db=db,
            transaction=old_tx,
            target_discount_rule_code=active_discount_code,
            previous_customer_id=old_tx.customer_id,
            revoked_discounts_out=revoked_discounts_out,
        )
        db.flush()
        return True

    return False


def _process_crm_for_pushed_rows(
    db: Session,
    rows: List[ExcelRowPushItem],
    existing_by_row: Dict[int, Any],
    target_date: date,
    price_changed_row_indexes: Optional[Set[int]] = None,
    newly_inserted_row_indexes: Optional[Set[int]] = None,
    item_changed_row_indexes: Optional[Set[int]] = None,
    selling_price_changed_row_indexes: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    """
    Processes CRM identification, contiguous receipt grouping, percentage discount automatic
    recalculation on open windows (Option A), manual Excel closure via unchanged `Ctrl+S`,
    closed-transaction GDPR preservation, and redemption window timer scheduling:
    - Closed transactions (`old_tx.closed_at is not None`): preserves customer link even when
      Col O is blank (post-GDPR wipe); ignores Col O edits; if price was manually edited,
      applies `preserve_manual_prices=True` (`PRICE_CORRECTION`). Never merges new rows into
      already-closed transactions (Q6).
    - Open confirmed transactions (`old_tx.closed_at is None`, `IDENTIFICATION_CONFIRMED`):
      locks Col O to the confirmed customer's phone; if pushed with zero item/row/phone changes,
      closes the transaction (`MANUAL_EXCEL`); if prices or rows changed, updates snapshots
      for manually edited rows and automatically recalculates any active percentage discount;
      resets the 120s `AUTO_TIMER` window.
    - Unconfirmed 1st-save transactions (`IDENTIFICATION_PENDING`): allows Col O correction or
      removal, schedules 120s pending expiration timer (Q3), and confirms + opens `AUTO_TIMER`
      window on 2nd save (`Ctrl+S`).
    - Invalid phone numbers: records `INVALID:<raw>` temporarily (`pii_cleaned = False`) so
      `build_full_state` shows `❌ Numero non valido - Correggi tel. e premi Ctrl+S` and schedules 120s GDPR wipe (Q8).
    """
    from decimal import Decimal
    from src.models.crm import (
        Customer,
        CustomerDiscount,
        CustomerIdentificationStatus,
        CustomerStatus,
        Transaction,
        TransactionWindowMode,
    )
    from src.repositories.crm_repo import crm_customer_repo
    from src.services import customer_onboarding_service
    from src.services.loyalty_service import (
        _apply_loyalty_engine,
        _to_cents,
        restore_pre_loyalty_prices,
    )
    from src.services.transaction_window_service import (
        cancel_transaction_timer,
    )

    changed_prices = price_changed_row_indexes or set()
    changed_selling_prices = (
        selling_price_changed_row_indexes
        if selling_price_changed_row_indexes is not None
        else changed_prices
    )
    inserted_indexes = newly_inserted_row_indexes or set()
    changed_items = (
        item_changed_row_indexes if item_changed_row_indexes is not None else changed_prices
    )

    open_confirmed_tx_ids_to_schedule: List[str] = []
    pending_tx_ids_to_schedule: List[str] = []
    invalid_phone_sale_ids_to_schedule: List[str] = []
    newly_created_tx_ids: Set[str] = set()
    touched_open_tx_ids: Set[str] = set()
    closed_txs_with_price_edits: Dict[str, Transaction] = {}
    col_o_mismatch_tx_ids: Set[str] = set()
    candidate_manual_close_tx_ids: List[str] = []
    updated_open_tx_ids: Set[str] = set()
    revoked_discounts: List[Dict[str, Any]] = []
    force_full_state: bool = False

    # 1. Validate phone numbers, preserve closed txs, allow open-tx unlink via clearing Col O,
    #    protect open confirmed txs from accidental direct phone overwrite, or detach provisional rows
    valid_crm_entries: List[Tuple[int, ExcelRowPushItem, Any, str]] = []
    sorted_items = sorted(rows, key=lambda r: r.excel_row_index)

    for item in sorted_items:
        sale = existing_by_row.get(item.excel_row_index)
        if not sale or sale.status == ExcelSaleStatus.UNPROCESSABLE:
            continue

        raw_phone = (item.phone_number or "").strip()
        parsed_phone: Optional[str] = None
        phone_invalid = False
        if raw_phone:
            try:
                parsed_phone = customer_onboarding_service.normalize_phone_number(raw_phone)
            except ValueError:
                phone_invalid = True

        old_tx: Optional[Transaction] = None
        old_customer: Optional[Customer] = None
        if sale.transaction_id:
            old_tx = (
                db.query(Transaction)
                .filter(Transaction.id == sale.transaction_id)
                .first()
            )
            if old_tx and old_tx.customer_id:
                old_customer = crm_customer_repo.get(db, old_tx.customer_id)

        # Case A: Row belongs to an ALREADY CLOSED transaction -> keep customer link & GDPR wipe intact
        #         (Unlinking on closed transactions is strictly restricted to the LTDB Web UI)
        if old_tx is not None and old_tx.closed_at is not None:
            if raw_phone:
                force_full_state = True
            sale.pii_cleaned = True
            db.add(sale)
            if item.excel_row_index in changed_prices:
                closed_txs_with_price_edits[str(old_tx.id)] = old_tx
            continue

        # Case B: Row belongs to an OPEN confirmed registered customer transaction
        #         - Clearing Col O (`not raw_phone`) explicitly unlinks the customer (restoring prices & discounts)
        #         - Direct non-empty overwrite to a different/invalid phone keeps the confirmed customer locked
        #           and forces `full_state` emission so Excel immediately restores Col O
        is_locked_open_confirmed = (
            old_tx is not None
            and old_tx.closed_at is None
            and old_customer is not None
            and old_tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED
            and old_customer.status != CustomerStatus.PENDING_ONBOARDING
        )
        if is_locked_open_confirmed and old_tx is not None and old_customer and old_customer.phone_number:
            if not raw_phone:
                if item.excel_row_index in changed_prices:
                    # Cashier modified the sale price in Excel while Col O was blank:
                    # keep the sale attached to its transaction, recalculate loyalty, and restore Col O.
                    col_o_mismatch_tx_ids.add(str(old_tx.id))
                    force_full_state = True
                    locked_phone = old_customer.phone_number
                    sale.customer_phone = locked_phone
                    sale.pii_cleaned = False
                    db.add(sale)
                    valid_crm_entries.append((item.excel_row_index, item, sale, locked_phone))
                    continue
                old_tx_id_str = str(old_tx.id)
                updated_open_tx_ids.add(old_tx_id_str)
                force_full_state = True
                still_open_confirmed = _detach_sale_from_open_transaction(
                    db=db,
                    sale=sale,
                    old_tx=old_tx,
                    manual_price_edited=False,
                    revoked_discounts_out=revoked_discounts,
                )
                if still_open_confirmed and old_tx_id_str not in open_confirmed_tx_ids_to_schedule:
                    open_confirmed_tx_ids_to_schedule.append(old_tx_id_str)
                continue

            locked_phone = old_customer.phone_number
            if phone_invalid or parsed_phone != locked_phone:
                col_o_mismatch_tx_ids.add(str(old_tx.id))
                force_full_state = True
            sale.customer_phone = locked_phone
            sale.pii_cleaned = False
            db.add(sale)
            valid_crm_entries.append((item.excel_row_index, item, sale, locked_phone))
            continue

        # Case C0: Row belongs to an anonymous transaction (customer_id is None, closed_at is None).
        # Preserve the transaction link when Excel edits prices/details without specifying a phone.
        if old_tx is not None and old_tx.customer_id is None:
            if not raw_phone:
                continue

        # Case C: Row was linked to an unconfirmed (`IDENTIFICATION_PENDING` or `PENDING_ONBOARDING`) open tx
        if old_tx is not None:
            old_phone = old_customer.phone_number if old_customer else None
            if not raw_phone and old_customer and old_phone and item.excel_row_index in changed_prices:
                # Price edit in Excel with blank Col O must not detach the sale from its transaction
                force_full_state = True
                sale.customer_phone = old_phone
                sale.pii_cleaned = False
                db.add(sale)
                valid_crm_entries.append((item.excel_row_index, item, sale, old_phone))
                continue
            if not raw_phone or phone_invalid or parsed_phone != old_phone:
                old_tx_id_str = str(old_tx.id)
                updated_open_tx_ids.add(old_tx_id_str)
                force_full_state = True
                still_open_confirmed = _detach_sale_from_open_transaction(
                    db=db,
                    sale=sale,
                    old_tx=old_tx,
                    manual_price_edited=(item.excel_row_index in changed_prices),
                    revoked_discounts_out=revoked_discounts,
                )
                if still_open_confirmed and old_tx_id_str not in open_confirmed_tx_ids_to_schedule:
                    open_confirmed_tx_ids_to_schedule.append(old_tx_id_str)

        if not raw_phone:
            if (sale.customer_phone or "").startswith(INVALID_PHONE_PREFIX):
                sale.customer_phone = None
                db.add(sale)
            continue

        if phone_invalid or not parsed_phone:
            trimmed_raw = raw_phone[:13]
            sale.customer_phone = f"{INVALID_PHONE_PREFIX}{trimmed_raw}"
            sale.transaction_id = None
            sale.pii_cleaned = False
            db.add(sale)
            invalid_phone_sale_ids_to_schedule.append(str(sale.id))
            continue

        sale.customer_phone = parsed_phone
        sale.pii_cleaned = False
        db.add(sale)
        valid_crm_entries.append((item.excel_row_index, item, sale, parsed_phone))

    # Recalculate any closed transactions that had manual Excel price edits
    for closed_tx in closed_txs_with_price_edits.values():
        db.flush()
        db.refresh(closed_tx)
        _apply_loyalty_engine(
            db=db,
            transaction=closed_tx,
            target_discount_rule_code=closed_tx.discount_rule_code,
            previous_customer_id=None,
            preserve_manual_prices=True,
        )

    # 2. Group contiguous rows sharing the same normalized phone number
    groups: List[Tuple[str, List[Tuple[int, ExcelRowPushItem, Any]]]] = []
    for row_idx, item, sale, norm_phone in valid_crm_entries:
        if (
            groups
            and groups[-1][0] == norm_phone
            and row_idx == groups[-1][1][-1][0] + 1
        ):
            groups[-1][1].append((row_idx, item, sale))
        else:
            groups.append((norm_phone, [(row_idx, item, sale)]))

    customer_cache: Dict[str, Customer] = {}

    def _find_matching_open_txs_for_customer(
        group_entries: List[Tuple[int, ExcelRowPushItem, Any]],
        customer_id: str,
    ) -> List[Transaction]:
        """
        Finds all OPEN (`closed_at is None`) Transactions on `target_date` belonging to `customer_id`
        linked either to rows inside `group_entries` or immediately adjacent rows (`min_idx - 1`, `max_idx + 1`).
        Never matches closed transactions so post-closure purchases create a new Transaction (Q6).
        """
        found_txs: List[Transaction] = []
        seen_tx_ids: Set[str] = set()

        min_idx = group_entries[0][0]
        max_idx = group_entries[-1][0]

        candidate_sales: List[Any] = []
        prev_sale = existing_by_row.get(min_idx - 1)
        if prev_sale is not None:
            candidate_sales.append(prev_sale)
        for _, _, sale_obj in group_entries:
            candidate_sales.append(sale_obj)
        next_sale = existing_by_row.get(max_idx + 1)
        if next_sale is not None:
            candidate_sales.append(next_sale)

        for cand in candidate_sales:
            if cand and cand.transaction_id and str(cand.transaction_id) not in seen_tx_ids:
                tx_obj = (
                    db.query(Transaction)
                    .filter(Transaction.id == cand.transaction_id)
                    .first()
                )
                if tx_obj and tx_obj.customer_id == customer_id and tx_obj.closed_at is None:
                    seen_tx_ids.add(str(tx_obj.id))
                    found_txs.append(tx_obj)

        return found_txs

    def _consolidate_secondary_transactions(
        primary_tx: Transaction,
        secondary_txs: List[Transaction],
    ) -> None:
        """Merges contiguous open secondary transactions of the same customer into `primary_tx`."""
        for sec_tx in secondary_txs:
            if str(sec_tx.id) == str(primary_tx.id):
                continue
            if _to_cents(sec_tx.loyalty_discount_amount) > Decimal("0.00"):
                restore_pre_loyalty_prices(sec_tx)
            if not primary_tx.discount_rule_code and sec_tx.discount_rule_code:
                primary_tx.discount_rule_code = sec_tx.discount_rule_code
                sec_disc = (
                    db.query(CustomerDiscount)
                    .filter(CustomerDiscount.transaction_id == sec_tx.id)
                    .first()
                )
                if sec_disc is not None:
                    sec_disc.transaction_id = primary_tx.id
                    db.add(sec_disc)

            for sec_sale in list(sec_tx.excel_sales):
                sec_sale.transaction = primary_tx
                db.add(sec_sale)

            for sec_entry in list(sec_tx.loyalty_ledger_entries):
                sec_entry.transaction = primary_tx
                db.add(sec_entry)

            sec_tx.customer = None
            cancel_transaction_timer(str(sec_tx.id))
            db.flush()
            db.delete(sec_tx)
            db.flush()
            db.refresh(primary_tx)

    for norm_phone, group_entries in groups:
        if norm_phone in customer_cache:
            customer = customer_cache[norm_phone]
        else:
            customer = crm_customer_repo.get_by_phone_number(db, norm_phone)
            if customer is None:
                customer, _, _ = customer_onboarding_service.initiate_onboarding(
                    db=db,
                    raw_phone=norm_phone,
                )
            customer_cache[norm_phone] = customer

        refreshed_entries = []
        for r_idx, item_obj, sale_obj in group_entries:
            db.add(sale_obj)
            refreshed_entries.append((r_idx, item_obj, sale_obj))

        matching_txs = _find_matching_open_txs_for_customer(refreshed_entries, customer.id)
        tx = matching_txs[0] if matching_txs else None
        secondary_txs = matching_txs[1:] if len(matching_txs) > 1 else []

        if customer.status == CustomerStatus.PENDING_ONBOARDING:
            if tx is None:
                tx = Transaction(
                    date=target_date,
                    customer_id=customer.id,
                    loyalty_discount_amount=Decimal("0.00"),
                    discount_rule_code=None,
                    identification_status=CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED,
                    window_mode=TransactionWindowMode.AUTO_TIMER,
                )
                db.add(tx)
                db.flush()
                newly_created_tx_ids.add(str(tx.id))
            elif secondary_txs:
                _consolidate_secondary_transactions(tx, secondary_txs)

            for _, _, sale_obj in refreshed_entries:
                if sale_obj.transaction_id != tx.id:
                    sale_obj.transaction_id = tx.id
                    db.add(sale_obj)
            db.flush()
            db.refresh(tx)

            _apply_loyalty_engine(
                db=db,
                transaction=tx,
                target_discount_rule_code=None,
                previous_customer_id=None,
            )
            touched_open_tx_ids.add(str(tx.id))
            if str(tx.id) not in open_confirmed_tx_ids_to_schedule:
                open_confirmed_tx_ids_to_schedule.append(str(tx.id))
            continue

        if customer.status in (CustomerStatus.ACTIVE, CustomerStatus.INACTIVE_EXPIRED):
            if tx is None:
                # 1st Save (Ctrl+S): Create IDENTIFICATION_PENDING transaction
                tx = Transaction(
                    date=target_date,
                    customer_id=customer.id,
                    loyalty_discount_amount=Decimal("0.00"),
                    discount_rule_code=None,
                    identification_status=CustomerIdentificationStatus.IDENTIFICATION_PENDING,
                    window_mode=TransactionWindowMode.AUTO_TIMER,
                )
                db.add(tx)
                db.flush()
                newly_created_tx_ids.add(str(tx.id))

                for _, _, sale_obj in refreshed_entries:
                    sale_obj.transaction_id = tx.id
                    db.add(sale_obj)
                db.flush()

                touched_open_tx_ids.add(str(tx.id))
                if str(tx.id) not in pending_tx_ids_to_schedule:
                    pending_tx_ids_to_schedule.append(str(tx.id))
                continue

            # 2nd Save (confirmation), manual close (`Ctrl+S` on already-confirmed open tx),
            # or subsequent update on an open transaction (split receipt / price edit)
            was_already_confirmed = (
                tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED
            )
            if tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_PENDING:
                tx.identification_status = CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED
                db.add(tx)

            newly_attached_sales = [
                sale_obj
                for _, _, sale_obj in refreshed_entries
                if sale_obj.transaction_id != tx.id
            ]
            any_row_modified_or_inserted = any(
                (r_idx in changed_items or r_idx in inserted_indexes)
                for r_idx, _, _ in refreshed_entries
            )

            if (
                was_already_confirmed
                and not newly_attached_sales
                and not secondary_txs
                and not any_row_modified_or_inserted
                and str(tx.id) not in col_o_mismatch_tx_ids
                and str(tx.id) not in updated_open_tx_ids
            ):
                candidate_manual_close_tx_ids.append(str(tx.id))
                continue

            updated_open_tx_ids.add(str(tx.id))

            # Option A: If any existing row on an already-discounted open transaction had its price
            # manually edited in Excel, update its `pre_loyalty_selling_price` snapshot to the cashier's
            # newly typed price so `restore_pre_loyalty_prices` restores untouched rows from their
            # snapshots and recalculates the percentage discount across the updated cart.
            if _to_cents(tx.loyalty_discount_amount) > Decimal("0.00"):
                for sale_obj in tx.excel_sales:
                    if (
                        not sale_obj.is_exchange
                        and sale_obj.excel_row_index in changed_selling_prices
                        and sale_obj.selling_price is not None
                    ):
                        sale_obj.pre_loyalty_selling_price = float(sale_obj.selling_price)
                        db.add(sale_obj)

                if newly_attached_sales or secondary_txs:
                    restore_pre_loyalty_prices(tx)

            if secondary_txs:
                _consolidate_secondary_transactions(tx, secondary_txs)

            for sale_obj in newly_attached_sales:
                sale_obj.transaction_id = tx.id
                db.add(sale_obj)
            db.flush()
            db.refresh(tx)

            revoked_before = len(revoked_discounts)
            _apply_loyalty_engine(
                db=db,
                transaction=tx,
                target_discount_rule_code=tx.discount_rule_code,
                previous_customer_id=None,
                preserve_manual_prices=False,
                revoked_discounts_out=revoked_discounts,
            )
            if len(revoked_discounts) > revoked_before:
                force_full_state = True

            touched_open_tx_ids.add(str(tx.id))
            if str(tx.id) not in open_confirmed_tx_ids_to_schedule:
                open_confirmed_tx_ids_to_schedule.append(str(tx.id))

    has_new_unlinked_excel_row = any(
        existing_by_row.get(r_idx) is not None
        and existing_by_row[r_idx].transaction_id is None
        for r_idx in inserted_indexes
    )

    # When a brand-new sale row/transaction is started in the same push, let Step 8 close previous
    # open transactions with `close_reason="NEW_TRANSACTION"` rather than `MANUAL_EXCEL`.
    if newly_created_tx_ids or has_new_unlinked_excel_row:
        manual_close_tx_ids: List[str] = []
    else:
        manual_close_tx_ids = [
            tid
            for tid in dict.fromkeys(candidate_manual_close_tx_ids)
            if tid not in updated_open_tx_ids and tid not in col_o_mismatch_tx_ids
        ]
    if manual_close_tx_ids:
        manual_close_set = set(manual_close_tx_ids)
        open_confirmed_tx_ids_to_schedule = [
            tid for tid in open_confirmed_tx_ids_to_schedule if tid not in manual_close_set
        ]

    return {
        "open_confirmed_tx_ids_to_schedule": open_confirmed_tx_ids_to_schedule,
        "pending_tx_ids_to_schedule": pending_tx_ids_to_schedule,
        "invalid_phone_sale_ids_to_schedule": invalid_phone_sale_ids_to_schedule,
        "newly_created_tx_ids": newly_created_tx_ids,
        "touched_open_tx_ids": touched_open_tx_ids,
        "has_new_unlinked_excel_row": has_new_unlinked_excel_row,
        "manual_close_tx_ids": manual_close_tx_ids,
        "force_full_state": force_full_state,
        "revoked_discounts": revoked_discounts,
    }


def ingest_pushed_sales(
    db: Session,
    rows: List[ExcelRowPushItem],
    target_date: date,
    agent_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Ingests a batch of sales pushed by the standalone edge agent:
    - Records latest diagnostic `agent_status` (including `applied_state_hash`).
    - On heartbeat / control poll (`rows == []`), compares `applied_state_hash` against
      `build_full_state(db, target_date)` and returns `full_state` whenever out of sync.
    - Validates against historical file patterns (Level 3 protection).
    - Resolves index collisions with unsynced `LTDB_UI` rows (`reconcile_ui_rows_on_ingest`).
    - Upserts physical Excel rows, runs CRM/window/auto-close logic, and returns `full_state`.
    """
    from src.models.crm import Transaction, TransactionWindowMode
    from src.models.excel_sales import ExcelSaleOrigin
    from src.services.transaction_window_service import (
        close_other_open_auto_transactions,
        close_transaction,
        open_or_extend_transaction_window,
        schedule_invalid_phone_row_cleanup_timer,
        schedule_pending_identification_timer,
    )

    incoming_applied_hash: Optional[str] = None
    if agent_status is not None:
        record_agent_status(agent_status)
        incoming_applied_hash = agent_status.get("applied_state_hash")

    # 1. Heartbeat / Control & Status Poll check
    if not rows:
        _record_sync(True, 0)
        computed_state = build_full_state(db, target_date)
        has_active_transaction = any(
            bool(r.col_o_phone or r.col_p_status) for r in computed_state.rows
        )
        if (
            not computed_state.rows
            and incoming_applied_hash is None
            and agent_status is not None
            and not bool(agent_status.get("file_readable", True))
        ):
            state_to_return = None
        else:
            state_to_return = _mark_ui_rows_synced_if_hash_matches(
                db=db,
                target_date=target_date,
                applied_state_hash=incoming_applied_hash,
                computed_state=computed_state,
            )
        agent_commands = drain_agent_commands()
        hb_log_kwargs: Dict[str, Any] = {
            "target_date": str(target_date),
            "full_state_emitted": state_to_return is not None,
            "has_active_transaction": has_active_transaction,
        }
        if state_to_return is not None:
            hb_log_kwargs["full_state"] = state_to_return.model_dump(mode="json")
        logger.log_execution(
            "excel_synchronization_service",
            "heartbeat_received",
            "ok",
            **hb_log_kwargs,
        )
        return {
            "confirmed_row_indexes": [],
            "inserted_ids": [],
            "full_state": state_to_return,
            "agent_commands": agent_commands,
            "has_active_transaction": has_active_transaction,
        }

    # 2. Level 3 Safety: Historical pattern detection (>= 10 matches on a single historical date)
    matched_hist_date = excel_synchronization_repo.find_historical_pattern_date(db, target_date, rows, min_matches=10)
    if matched_hist_date:
        err_msg = f"Historical file pattern detected: matches data from {matched_hist_date}"
        _record_sync(False, error=err_msg)
        logger.log_execution("excel_synchronization_service", "historical_pattern_blocked", "warning",
                             target_date=str(target_date), matched_date=str(matched_hist_date))
        raise HistoricalFileError(err_msg, matched_date=matched_hist_date)

    # 3. Resolve index collisions against unsynced LTDB_UI rows before reading existing_by_row
    reconcile_ui_rows_on_ingest(db, target_date, rows)

    # 4. Existing records for target_date
    existing_records = excel_synchronization_repo.get_all_by_date(db, target_date)
    existing_by_row = {r.excel_row_index: r for r in existing_records if r.excel_row_index is not None}

    sales_to_insert = []
    sales_to_update = []
    updated_previous_values: List[Dict[str, Any]] = []
    confirmed_row_indexes = []
    price_changed_row_indexes: Set[int] = set()
    selling_price_changed_row_indexes: Set[int] = set()
    item_changed_row_indexes: Set[int] = set()
    price_or_col_overwritten_row_indexes: Set[int] = set()
    newly_inserted_row_indexes: Set[int] = set()

    for item in rows:
        row_idx = item.excel_row_index
        confirmed_row_indexes.append(row_idx)

        status = ExcelSaleStatus.UNPROCESSABLE if item.is_unprocessable else ExcelSaleStatus.ORPHAN

        starting_price_val = None
        if item.starting_price is not None:
            try:
                starting_price_val = float(item.starting_price)
            except (ValueError, TypeError):
                status = ExcelSaleStatus.UNPROCESSABLE

        selling_price_val = None
        if item.selling_price is not None:
            try:
                selling_price_val = float(item.selling_price)
            except (ValueError, TypeError):
                status = ExcelSaleStatus.UNPROCESSABLE

        is_exchange_val = bool(item.is_exchange)
        if (starting_price_val is not None and starting_price_val < 0) or (
            selling_price_val is not None and selling_price_val < 0
        ):
            is_exchange_val = True

        existing_record = existing_by_row.get(row_idx)
        if existing_record:
            prev_snapshot = {
                "id": str(existing_record.id),
                "excel_row_index": existing_record.excel_row_index,
                "excel_file_column": existing_record.excel_file_column,
                "starting_price": existing_record.starting_price,
                "selling_price": existing_record.selling_price,
                "is_exchange": bool(existing_record.is_exchange),
                "raw_article_code": existing_record.raw_article_code,
                "status": (
                    existing_record.status.value
                    if hasattr(existing_record.status, "value")
                    else str(existing_record.status)
                ),
                "excel_synced": bool(existing_record.excel_synced),
                "article_id": str(existing_record.article_id) if existing_record.article_id else None,
                "transaction_id": str(existing_record.transaction_id) if existing_record.transaction_id else None,
            }
            if (
                existing_record.status == ExcelSaleStatus.RECONCILED
                and status == ExcelSaleStatus.UNPROCESSABLE
            ):
                continue

            new_starting = starting_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None
            new_selling = selling_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None

            changed = False
            price_changed = False
            item_changed = False
            old_start_f = _round_opt_price(existing_record.starting_price)
            old_sell_f = _round_opt_price(existing_record.selling_price)
            if old_start_f != _round_opt_price(new_starting):
                existing_record.starting_price = new_starting
                changed = True
                price_changed = True
                item_changed = True
            if old_sell_f != _round_opt_price(new_selling):
                existing_record.selling_price = new_selling
                changed = True
                price_changed = True
                item_changed = True
                selling_price_changed_row_indexes.add(row_idx)
            if bool(existing_record.is_exchange) != bool(is_exchange_val):
                existing_record.is_exchange = is_exchange_val
                changed = True
                price_changed = True
                item_changed = True
            from src.utils.article_code_normalizer import normalize_excel_article_code
            old_code_norm = normalize_excel_article_code(existing_record.raw_article_code)
            new_code_norm = normalize_excel_article_code(item.raw_article_code)
            # Only ingest non-empty article codes from Excel; blank Excel Col N must not wipe UI-entered codes
            if new_code_norm and old_code_norm != new_code_norm:
                existing_record.raw_article_code = new_code_norm
                changed = True
                item_changed = True
            if existing_record.excel_file_column != item.excel_file_column:
                existing_record.excel_file_column = item.excel_file_column
                changed = True
                item_changed = True
                price_or_col_overwritten_row_indexes.add(row_idx)
            if existing_record.status in (
                ExcelSaleStatus.ORPHAN,
                ExcelSaleStatus.UNPROCESSABLE,
            ) and existing_record.status != status:
                existing_record.status = status
                changed = True
                item_changed = True
            if not existing_record.excel_synced:
                existing_record.excel_synced = True
                changed = True

            if price_changed:
                price_changed_row_indexes.add(row_idx)
                price_or_col_overwritten_row_indexes.add(row_idx)
            if item_changed:
                item_changed_row_indexes.add(row_idx)
            if changed:
                db.add(existing_record)
                sales_to_update.append(existing_record)
                updated_previous_values.append(prev_snapshot)
        else:
            from src.utils.article_code_normalizer import normalize_excel_article_code
            newly_inserted_row_indexes.add(row_idx)
            sale_in = ExcelSaleCreate(
                date=target_date,
                excel_row_index=row_idx,
                excel_file_column=item.excel_file_column,
                status=status,
                starting_price=starting_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None,
                selling_price=selling_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None,
                is_exchange=is_exchange_val,
                raw_article_code=normalize_excel_article_code(item.raw_article_code),
            )
            sales_to_insert.append(sale_in)

    # 4a. Safety Guard: block anomalous mass overwrites of existing rows' prices/categories
    if len(price_or_col_overwritten_row_indexes) >= MASS_OVERWRITE_THRESHOLD:
        overwritten_count = len(price_or_col_overwritten_row_indexes)
        err_msg = (
            f"Mass overwrite blocked: batch attempted to overwrite prices/categories on "
            f"{overwritten_count} existing rows (threshold={MASS_OVERWRITE_THRESHOLD})"
        )
        db.rollback()
        _record_sync(False, error=err_msg)
        logger.log_execution(
            "excel_synchronization_service",
            "mass_overwrite_blocked",
            "warning",
            target_date=str(target_date),
            overwritten_count=overwritten_count,
            threshold=MASS_OVERWRITE_THRESHOLD,
            previous_values=updated_previous_values,
            payload_rows=[item.model_dump(mode="json") for item in rows],
        )
        raise MassOverwriteError(
            err_msg,
            overwritten_count=overwritten_count,
            threshold=MASS_OVERWRITE_THRESHOLD,
        )

    created_records = []
    if sales_to_insert:
        created_records = excel_synchronization_repo.bulk_create(
            db, sales_to_insert, commit_changes=False
        )
        for rec in created_records:
            rec.origin = ExcelSaleOrigin.EXCEL
            rec.excel_synced = True
            db.add(rec)
            existing_by_row[rec.excel_row_index] = rec

    db.flush()

    # 4b. Track Excel's last-known Col N value and run automatic article reconciliation (skip HITL)
    auto_reconciled_any = False
    for item in rows:
        sale_obj = existing_by_row.get(item.excel_row_index)
        if sale_obj is not None:
            _excel_last_known_article_code[str(sale_obj.id)] = (
                (item.raw_article_code or "").strip() or None
            )
            if (
                sale_obj.status == ExcelSaleStatus.ORPHAN
                and (sale_obj.raw_article_code or "").strip()
            ):
                if try_auto_reconcile_sale(db, sale_obj):
                    auto_reconciled_any = True

    # 5. CRM Identification, Contiguous Grouping & Loyalty Engine
    crm_res = _process_crm_for_pushed_rows(
        db=db,
        rows=rows,
        existing_by_row=existing_by_row,
        target_date=target_date,
        price_changed_row_indexes=price_changed_row_indexes,
        newly_inserted_row_indexes=newly_inserted_row_indexes,
        item_changed_row_indexes=item_changed_row_indexes,
        selling_price_changed_row_indexes=selling_price_changed_row_indexes,
    )

    # 6. Open / extend timers on confirmed open transactions BEFORE commit
    for tx_id in crm_res["open_confirmed_tx_ids_to_schedule"]:
        tx_obj = db.query(Transaction).filter(Transaction.id == tx_id).first()
        if tx_obj and tx_obj.closed_at is None:
            resolved_mode = tx_obj.window_mode or TransactionWindowMode.AUTO_TIMER
            open_or_extend_transaction_window(db, tx_obj, mode=resolved_mode)

    db.commit()
    if crm_res.get("revoked_discounts"):
        from src.services.loyalty_service import dispatch_revoked_discount_notifications

        dispatch_revoked_discount_notifications(crm_res["revoked_discounts"])
    if auto_reconciled_any:
        invalidate_search_cache()

    # 6b. Execute explicit manual Excel closures (`Salva` on already-confirmed open tx)
    for close_tx_id in crm_res["manual_close_tx_ids"]:
        close_transaction(
            db=db,
            transaction_id=close_tx_id,
            reason="MANUAL_EXCEL",
            async_notification=True,
        )

    # 7. Schedule unconfirmed pending / invalid-phone timers
    for pending_tx_id in crm_res["pending_tx_ids_to_schedule"]:
        schedule_pending_identification_timer(pending_tx_id)
    for sale_id in crm_res["invalid_phone_sale_ids_to_schedule"]:
        schedule_invalid_phone_row_cleanup_timer(sale_id)

    # 8. Auto-close previous open Excel transactions when a new Excel transaction starts
    if crm_res["newly_created_tx_ids"]:
        close_other_open_auto_transactions(
            db=db,
            keep_tx_ids=crm_res["newly_created_tx_ids"],
            target_date=target_date,
            async_notification=True,
        )
    elif crm_res["has_new_unlinked_excel_row"]:
        close_other_open_auto_transactions(
            db=db,
            keep_tx_ids=set(),
            target_date=target_date,
            async_notification=True,
        )

    computed_state = build_full_state(db, target_date)
    has_active_transaction = any(
        bool(r.col_o_phone or r.col_p_status) for r in computed_state.rows
    )
    state_to_return = _mark_ui_rows_synced_if_hash_matches(
        db=db,
        target_date=target_date,
        applied_state_hash=incoming_applied_hash,
        computed_state=computed_state,
    )

    # Anti-desync guarantee: if LTDB normalized, rejected, or overwrote any value relative to what
    # Excel just pushed (e.g. Col O cleared/restored, closed-tx protection, phone normalization,
    # or price rollback), ALWAYS emit `computed_state` even if `incoming_applied_hash` matched.
    if state_to_return is None:
        force_emit = bool(crm_res.get("force_full_state", False))
        if not force_emit and rows:
            computed_by_idx = {r.excel_row_index: r for r in computed_state.rows}
            for item in rows:
                if item.is_unprocessable:
                    continue
                comp_r = computed_by_idx.get(item.excel_row_index)
                if comp_r is None:
                    force_emit = True
                    break
                inc_phone = (item.phone_number or "").strip()
                if (
                    comp_r.col_o_phone != inc_phone
                    or comp_r.selling_price != _round_opt_price(item.selling_price)
                    or comp_r.starting_price != _round_opt_price(item.starting_price)
                    or bool(comp_r.is_exchange) != bool(item.is_exchange)
                ):
                    force_emit = True
                    break
        if force_emit:
            state_to_return = computed_state

    agent_commands = drain_agent_commands()
    inserted_or_updated_ids = [str(r.id) for r in created_records] + [str(r.id) for r in sales_to_update]

    _record_sync(True, len(inserted_or_updated_ids))
    log_kwargs: Dict[str, Any] = {
        "target_date": str(target_date),
        "records_inserted": len(created_records),
        "records_updated": len(sales_to_update),
        "confirmed_count": len(confirmed_row_indexes),
        "full_state_emitted": state_to_return is not None,
        "has_active_transaction": has_active_transaction,
    }
    if created_records or sales_to_update:
        log_kwargs["payload_rows"] = [item.model_dump(mode="json") for item in rows]
    if sales_to_update:
        log_kwargs["previous_values"] = updated_previous_values
    if state_to_return is not None:
        log_kwargs["full_state"] = state_to_return.model_dump(mode="json")
    logger.log_execution(
        "excel_synchronization_service",
        "ingest_pushed_sales",
        "ok",
        **log_kwargs,
    )

    return {
        "confirmed_row_indexes": confirmed_row_indexes,
        "inserted_ids": inserted_or_updated_ids,
        "created_count": len(created_records),
        "updated_count": len(sales_to_update),
        "full_state": state_to_return,
        "agent_commands": agent_commands,
        "has_active_transaction": has_active_transaction,
    }

# ---------------------------------------------------------------------------
# Ingestion Logic
# ---------------------------------------------------------------------------

def ingest_daily_sales(db: Session, file_path: str, target_date: date) -> List[str]:
    """
    Ingests Excel sales data for the given date.
    Uses 'Stream-until-Empty' strategy starting from `db_count + 1` up to row 698.
    """
    if not openpyxl:
        logger.error("openpyxl is not installed.")
        raise ImportError("openpyxl is required to ingest excel files")

    # 1. Fetch existing records to allow updating ORPHANs
    existing_records = excel_synchronization_repo.get_all_by_date(db, target_date)
    existing_by_row = {r.excel_row_index: r for r in existing_records}
    
    # 2. Open workbook in read_only mode
    try:
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        sheet = wb.worksheets[0]
    except Exception as e:
        logger.log_execution("excel_synchronization_service", "ingest_open_error", "err", exc=e)
        raise e

    # 3. Determine max_col based on settings
    code_col_idx = None
    max_col_to_read = 12
    if settings.EXCEL_CODE_COLUMN:
        try:
            code_col_idx = ord(settings.EXCEL_CODE_COLUMN.upper()) - ord('A')
            max_col_to_read = max(12, code_col_idx + 1)
        except TypeError:
            logger.error(f"Invalid EXCEL_CODE_COLUMN: {settings.EXCEL_CODE_COLUMN}")

    # 4. Read rows
    sales_to_insert = []
    sales_to_update = []
    
    for row_idx, row in enumerate(sheet.iter_rows(min_row=1, max_row=698, min_col=1, max_col=max_col_to_read), start=1):
        # A row is empty if all cells in A to I are None
        if all(cell.value is None for cell in row[0:9]):
            break
            
        status = ExcelSaleStatus.ORPHAN
        starting_price_val = None
        selling_price_val = None
        found_category_col = None
        
        # Parse starting price (Column A, index 0)
        try:
            val_a = row[0].value
            if val_a is not None:
                starting_price_val = float(val_a)
        except (ValueError, TypeError):
            status = ExcelSaleStatus.UNPROCESSABLE
            
        # Parse selling price (Columns B-I, index 1-8)
        for col_idx in range(1, 9):
            cell = row[col_idx]
            if cell.value is not None:
                found_category_col = col_idx - 1 # 0-based index for categories (0 for 'B', 1 for 'C', etc.)
                try:
                    selling_price_val = float(cell.value)
                except (ValueError, TypeError):
                    status = ExcelSaleStatus.UNPROCESSABLE
                break
                
        # Parse is_exchange (Column L, index 11 OR negative price)
        is_exchange = False
        val_l = row[11].value
        if val_l is not None and str(val_l).strip().upper() == "X":
            is_exchange = True
        if (starting_price_val is not None and starting_price_val < 0) or (
            selling_price_val is not None and selling_price_val < 0
        ):
            is_exchange = True

        # Parse raw_article_code
        raw_article_code = None
        if code_col_idx is not None and code_col_idx < len(row):
            val_code = row[code_col_idx].value
            if val_code is not None:
                from src.utils.article_code_normalizer import normalize_excel_article_code
                raw_article_code = normalize_excel_article_code(str(val_code))

        existing_record = existing_by_row.get(row_idx)
        if existing_record:
            if existing_record.status in (ExcelSaleStatus.ORPHAN, ExcelSaleStatus.UNPROCESSABLE):
                new_starting = starting_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None
                new_selling = selling_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None
                
                changed = False
                if existing_record.starting_price != new_starting:
                    existing_record.starting_price = new_starting
                    changed = True
                if existing_record.selling_price != new_selling:
                    existing_record.selling_price = new_selling
                    changed = True
                if existing_record.is_exchange != is_exchange:
                    existing_record.is_exchange = is_exchange
                    changed = True
                if existing_record.raw_article_code != raw_article_code:
                    existing_record.raw_article_code = raw_article_code
                    changed = True
                if existing_record.excel_file_column != found_category_col:
                    existing_record.excel_file_column = found_category_col
                    changed = True
                if existing_record.status != status:
                    existing_record.status = status
                    changed = True
                
                if changed:
                    sales_to_update.append(existing_record)
        else:
            sale_in = ExcelSaleCreate(
                date=target_date,
                excel_row_index=row_idx,
                excel_file_column=found_category_col,
                status=status,
                starting_price=starting_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None,
                selling_price=selling_price_val if status != ExcelSaleStatus.UNPROCESSABLE else None,
                is_exchange=is_exchange,
                raw_article_code=raw_article_code
            )
            sales_to_insert.append(sale_in)
        
    wb.close()
    
    # 5. Bulk insert and update
    if sales_to_update:
        db.commit()
        
    created_records = []
    if sales_to_insert:
        created_records = excel_synchronization_repo.bulk_create(db, sales_to_insert)

    # 5b. Auto-reconcile any newly inserted or updated ORPHAN sales with a barcode/article code
    auto_reconciled_poll = False
    for rec in list(created_records) + list(sales_to_update):
        if (
            rec.status == ExcelSaleStatus.ORPHAN
            and rec.article_id is None
            and (rec.raw_article_code or "").strip()
        ):
            if try_auto_reconcile_sale(db, rec):
                auto_reconciled_poll = True
    if auto_reconciled_poll:
        db.commit()
        invalidate_search_cache()
        
    if sales_to_insert or sales_to_update:
        logger.log_execution(
            "excel_synchronization_service", 
            "ingest_daily_sales", 
            "ok", 
            target_date=str(target_date),
            records_inserted=len(created_records),
            records_updated=len(sales_to_update),
            min_row_checked=1
        )
        return [str(r.id) for r in created_records] + [str(r.id) for r in sales_to_update]
    
    return []


# ---------------------------------------------------------------------------
# Reconciliation Logic
# ---------------------------------------------------------------------------

from sqlalchemy import func
from src.models.pim import ArticlePhoto

async def find_candidates_async(db: Session, search_code: str, is_exchange: bool) -> List[Dict[str, Any]]:
    """
    Finds reconciliation candidates using the unified warehouse search engine (search_service).
    Returns candidates matching the search code (EAN, vendor code, skeleton, or free text query)
    grouped by color variant with FIFO physical article assignment.
    """
    from src.services import search_service
    from src.models.wms import Article, ArticleStatus

    clean_code = (search_code or "").strip()
    if not clean_code:
        return []

    target_status = ArticleStatus.SOLD if is_exchange else ArticleStatus.AVAILABLE
    candidates: List[Dict[str, Any]] = []

    try:
        search_res = await search_service.execute_search(
            db,
            query=clean_code,
            in_stock_only=(not is_exchange),
            page_size=50,
        )
        search_items = search_res.get("results", [])

        for item in search_items:
            variant_color = item.colors[0].strip().lower() if item.colors else None

            # Find matching physical articles for this blueprint and status
            q = (
                db.query(Article)
                .filter(
                    Article.article_blueprint_id == item.blueprint_id,
                    Article.status == target_status,
                )
                .order_by(Article.created_at.asc())
            )
            all_target_articles = q.all()

            matching_articles: List[Article] = []
            for a in all_target_articles:
                a_colors = [str(c).strip().lower() for c in (a.colors or []) if c and str(c).strip()]
                if variant_color and variant_color != "unknown":
                    if variant_color in a_colors:
                        matching_articles.append(a)
                else:
                    if not a_colors or a_colors == ["unknown"]:
                        matching_articles.append(a)

            # If no color match but there are available articles and item has no specific color constraint
            if not matching_articles and not variant_color and all_target_articles:
                matching_articles = all_target_articles

            if not matching_articles:
                continue

            selected_article = matching_articles[0]  # FIFO
            inventory = len(matching_articles)
            photo_url = f"/api/v1/ingestion/photos/{item.photo_id}" if item.photo_id else None

            candidates.append({
                "article_id": str(selected_article.id),
                "article_name": item.article_name,
                "article_description": item.description,
                "brand_name": item.brand_name,
                "category_name": item.category_name,
                "colors": selected_article.colors or item.colors,
                "inventory": inventory,
                "photo_serving_endpoint_url": photo_url,
            })
    except Exception as e:
        logger.log_execution("excel_synchronization_service", "unified_search_failed", "warning", exc=e, query=clean_code)

    # Fallback to direct WMS repo query if search_service yielded 0 candidates
    if not candidates:
        legacy_articles = wms_repo.get_reconciliation_candidates(db, clean_code, is_exchange)
        grouped = {}
        inventory_counts = {}

        for a in legacy_articles:
            colors_list = [c.lower() for c in (a.colors or [])]
            color_key = ", ".join(colors_list) if colors_list else "unknown"

            if color_key not in grouped:
                grouped[color_key] = a  # FIFO relies on query order_by created_at asc
                inventory_counts[color_key] = 1
            else:
                inventory_counts[color_key] += 1

        for color_key, article in grouped.items():
            colors_list = [c.lower() for c in (article.colors or [])]
            photo = None
            if colors_list:
                photo = db.query(ArticlePhoto).filter(
                    ArticlePhoto.article_blueprint_id == article.article_blueprint_id,
                    func.lower(ArticlePhoto.canonical_color_name).in_(colors_list),
                ).first()

            if not photo:
                photo = db.query(ArticlePhoto).filter(
                    ArticlePhoto.article_blueprint_id == article.article_blueprint_id
                ).first()

            photo_url = f"/api/v1/ingestion/photos/{photo.id}" if photo else None
            blueprint = article.blueprint
            candidates.append({
                "article_id": str(article.id),
                "article_name": blueprint.article_name if blueprint else None,
                "article_description": blueprint.description if blueprint else None,
                "brand_name": blueprint.brand.name if blueprint and blueprint.brand else None,
                "category_name": blueprint.category.name if blueprint and blueprint.category else None,
                "colors": article.colors,
                "inventory": inventory_counts[color_key],
                "photo_serving_endpoint_url": photo_url,
            })

    return candidates


def find_candidates(db: Session, search_code: str, is_exchange: bool) -> List[Dict[str, Any]]:
    """
    Synchronous wrapper for find_candidates_async, providing backward compatibility for sync callers.
    """
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(asyncio.run, find_candidates_async(db, search_code, is_exchange)).result()
    else:
        return asyncio.run(find_candidates_async(db, search_code, is_exchange))

def get_pending_sales(db: Session, target_date: Optional[date] = None) -> List[Dict[str, Any]]:
    """
    Returns a list of orphan/unprocessable records for the specified date (defaults to today).
    """
    date_to_use = target_date or date.today()
    records = excel_synchronization_repo.get_pending_records(db, target_date=date_to_use)
    
    results = []
    for r in records:
        results.append({
            "id": str(r.id),
            "date": str(r.date),
            "excel_row_index": r.excel_row_index,
            "excel_file_column": r.excel_file_column,
            "status": r.status.value,
            "starting_price": float(r.starting_price) if r.starting_price is not None else None,
            "selling_price": float(r.selling_price) if r.selling_price is not None else None,
            "is_exchange": r.is_exchange,
            "raw_article_code": r.raw_article_code
        })
    return results

def get_daily_sales(db: Session, target_date: date) -> List[Dict[str, Any]]:
    """
    Returns all sales records for the specified date, including photo URL, article name,
    brand and category for reconciled items, plus enriched CRM Transaction and Customer
    metadata (batch-loaded without N+1 queries) for transaction partitioning in the UI.
    """
    from decimal import Decimal
    from sqlalchemy.orm import joinedload
    from src.models.crm import CustomerDiscount, CustomerStatus, LoyaltyLedgerReason, Transaction
    from src.repositories.crm_repo import crm_customer_repo
    from src.services.loyalty_service import _to_cents, is_date_in_birthday_window
    from src.services.transaction_window_service import is_transaction_window_open

    records = excel_synchronization_repo.get_all_by_date(db, target_date)

    # Batch-load linked Transactions, Customers, Ledger entries, Redeemed Discounts, and Customer points balances
    tx_ids = list({str(r.transaction_id) for r in records if r.transaction_id})
    tx_summary_by_id: Dict[str, Dict[str, Any]] = {}
    if tx_ids:
        tx_objs = (
            db.query(Transaction)
            .options(
                joinedload(Transaction.customer),
                joinedload(Transaction.excel_sales),
                joinedload(Transaction.loyalty_ledger_entries),
            )
            .filter(Transaction.id.in_(tx_ids))
            .all()
        )
        cust_ids = list({str(tx.customer_id) for tx in tx_objs if tx.customer_id})
        balances_map = crm_customer_repo.get_points_balances_map(db, cust_ids)
        disc_rows = (
            db.query(CustomerDiscount)
            .filter(CustomerDiscount.transaction_id.in_(tx_ids))
            .all()
        )
        disc_by_tx_id = {str(d.transaction_id): d for d in disc_rows if d.transaction_id}

        for tx in tx_objs:
            acq_selling = sum(
                (_to_cents(line.selling_price) for line in tx.excel_sales if not line.is_exchange),
                Decimal("0.00"),
            )
            resi_selling = sum(
                (abs(_to_cents(line.selling_price)) for line in tx.excel_sales if line.is_exchange),
                Decimal("0.00"),
            )
            net_payable = float(_to_cents(acq_selling - resi_selling))

            active_entries = [
                e
                for e in tx.loyalty_ledger_entries
                if tx.customer_id is None or e.customer_id == tx.customer_id
            ]
            points_redeemed_total = sum(
                abs(int(e.points_delta))
                for e in active_entries
                if e.reason == LoyaltyLedgerReason.DISCOUNT_REDEMPTION
            )
            points_net_delta = sum(int(e.points_delta) for e in active_entries)
            points_earned_total = points_net_delta + points_redeemed_total

            cust = tx.customer
            cust_summary: Optional[Dict[str, Any]] = None
            if cust is not None:
                full_name = f"{cust.first_name or ''} {cust.last_name or ''}".strip()
                if cust.status == CustomerStatus.ANONYMIZED:
                    display_name = "ANONIMO"
                elif full_name:
                    display_name = full_name
                else:
                    display_name = "In attesa di compilazione..."

                bday_active = (
                    cust.status == CustomerStatus.ACTIVE
                    and is_date_in_birthday_window(cust.birth_date, target_date)
                )
                cust_summary = {
                    "id": str(cust.id),
                    "first_name": cust.first_name,
                    "last_name": cust.last_name,
                    "display_name": display_name,
                    "short_name": _format_customer_short_name(cust),
                    "phone_number": cust.phone_number,
                    "status": cust.status.value,
                    "points_balance": balances_map.get(str(cust.id), 0),
                    "is_birthday_window_active": bday_active,
                }

            linked_disc = disc_by_tx_id.get(str(tx.id))
            tx_summary_by_id[str(tx.id)] = {
                "id": str(tx.id),
                "identification_status": tx.identification_status.value,
                "loyalty_discount_amount": float(_to_cents(tx.loyalty_discount_amount)),
                "discount_rule_code": tx.discount_rule_code,
                "discount_display_text": linked_disc.display_text if linked_disc else None,
                "window_mode": tx.window_mode.value if tx.window_mode else None,
                "window_open": is_transaction_window_open(tx),
                "window_opened_at": tx.window_opened_at.isoformat() if tx.window_opened_at else None,
                "window_expires_at": tx.window_expires_at.isoformat() if tx.window_expires_at else None,
                "closed_at": tx.closed_at.isoformat() if tx.closed_at else None,
                "close_reason": tx.close_reason,
                "net_payable": net_payable,
                "items_count": len(tx.excel_sales),
                "points_earned_total": points_earned_total,
                "points_redeemed_total": points_redeemed_total,
                "points_net_delta": points_net_delta,
                "customer": cust_summary,
            }

    # Batch-check which ORPHAN raw_article_codes exist in WMS (out-of-stock vs not-found)
    orphan_raw_codes = [
        (r.raw_article_code or "").strip()
        for r in records
        if r.status == ExcelSaleStatus.ORPHAN and (r.raw_article_code or "").strip()
    ]
    existing_wms_codes = (
        wms_repo.find_existing_codes_in_wms(db, orphan_raw_codes)
        if orphan_raw_codes
        else set()
    )

    results = []
    for r in records:
        photo_url = None
        article_name = None
        brand_name = None
        category_name = None
        
        if r.status == ExcelSaleStatus.RECONCILED and r.article:
            blueprint = r.article.blueprint
            article_name = blueprint.article_name if blueprint else None
            brand_name = blueprint.brand.name if blueprint and blueprint.brand else None
            category_name = blueprint.category.name if blueprint and blueprint.category else None
            
            colors_list = [c.lower() for c in (r.article.colors or [])]
            photo = None
            if colors_list:
                photo = db.query(ArticlePhoto).filter(
                    ArticlePhoto.article_blueprint_id == r.article.article_blueprint_id,
                    func.lower(ArticlePhoto.canonical_color_name).in_(colors_list)
                ).first()
            if not photo:
                photo = db.query(ArticlePhoto).filter(
                    ArticlePhoto.article_blueprint_id == r.article.article_blueprint_id
                ).first()
                
            photo_url = f"/api/v1/ingestion/photos/{photo.id}" if photo else None

        clean_raw_code = (r.raw_article_code or "").strip()
        if r.status == ExcelSaleStatus.RECONCILED:
            article_match_status = "RECONCILED"
        elif r.status == ExcelSaleStatus.ORPHAN and clean_raw_code:
            article_match_status = (
                "OUT_OF_STOCK"
                if clean_raw_code.lower() in existing_wms_codes
                else "NOT_FOUND"
            )
        else:
            article_match_status = None

        tx_id_str = str(r.transaction_id) if r.transaction_id else None
        results.append({
            "id": str(r.id),
            "date": str(r.date),
            "excel_row_index": r.excel_row_index,
            "excel_file_column": r.excel_file_column,
            "status": r.status,
            "origin": r.origin.value if getattr(r, "origin", None) else "EXCEL",
            "excel_synced": bool(getattr(r, "excel_synced", True)),
            "starting_price": float(r.starting_price) if r.starting_price is not None else None,
            "selling_price": float(r.selling_price) if r.selling_price is not None else None,
            "pre_loyalty_selling_price": (
                float(r.pre_loyalty_selling_price)
                if getattr(r, "pre_loyalty_selling_price", None) is not None
                else None
            ),
            "pii_cleaned": bool(getattr(r, "pii_cleaned", False)),
            "is_exchange": r.is_exchange,
            "raw_article_code": r.raw_article_code,
            "article_match_status": article_match_status,
            "customer_phone": (
                None
                if (r.customer_phone or "").startswith(INVALID_PHONE_PREFIX)
                else r.customer_phone
            ),
            "transaction_id": tx_id_str,
            "manual_review": bool(r.manual_review),
            "transaction": tx_summary_by_id.get(tx_id_str) if tx_id_str else None,
            "article_name": article_name,
            "brand_name": brand_name,
            "category_name": category_name,
            "photo_url": photo_url
        })
    return results


def _resolve_article_photo_url(db: Session, article: Any) -> Optional[str]:
    if not article or not article.article_blueprint_id:
        return None
    colors_list = [c.lower() for c in (article.colors or [])]
    photo = None
    if colors_list:
        photo = db.query(ArticlePhoto).filter(
            ArticlePhoto.article_blueprint_id == article.article_blueprint_id,
            func.lower(ArticlePhoto.canonical_color_name).in_(colors_list),
        ).first()
    if not photo:
        photo = db.query(ArticlePhoto).filter(
            ArticlePhoto.article_blueprint_id == article.article_blueprint_id
        ).first()
    return f"/api/v1/ingestion/photos/{photo.id}" if photo else None


def _normalize_article_colors(colors: Optional[List[str]]) -> tuple:
    """Normalizes an article's color list into a canonical comparable tuple."""
    if not colors:
        return ()
    return tuple(sorted(str(c).strip().lower() for c in colors if str(c).strip()))


def _resolve_variant_articles(
    db: Session,
    seed_articles: List[Any],
) -> List[Any]:
    """
    Finds all physical WMS Article rows belonging to the exact same color variant(s)
    `(article_blueprint_id, normalized_colors)` as the given seed article(s),
    including pieces with different EANs/barcodes while excluding other color variants.
    """
    from src.models.wms import Article

    if not seed_articles:
        return []

    target_keys = set()
    blueprint_ids = set()
    for art in seed_articles:
        if getattr(art, "article_blueprint_id", None):
            bp_id = str(art.article_blueprint_id)
            blueprint_ids.add(bp_id)
            target_keys.add((bp_id, _normalize_article_colors(art.colors)))

    by_id: Dict[str, Any] = {}
    ordered: List[Any] = []

    if blueprint_ids:
        candidates = (
            db.query(Article)
            .filter(Article.article_blueprint_id.in_(list(blueprint_ids)))
            .order_by(Article.created_at.asc())
            .all()
        )
        for cand in candidates:
            key = (str(cand.article_blueprint_id), _normalize_article_colors(cand.colors))
            if key in target_keys:
                cid = str(cand.id)
                if cid not in by_id:
                    by_id[cid] = cand
                    ordered.append(cand)

    for art in seed_articles:
        aid = str(art.id)
        if aid not in by_id:
            by_id[aid] = art
            ordered.append(art)

    return ordered


def _resolve_sibling_articles(
    db: Session,
    primary_article: Optional[Any],
    raw_article_code: Optional[str],
) -> List[Any]:
    """
    Finds all physical WMS Article rows representing the exact same color variant
    of the product (by blueprint_id + normalized colors, falling back to code lookup).
    """
    clean_code = (raw_article_code or "").strip()
    seeds: List[Any] = []
    if primary_article is not None:
        seeds.append(primary_article)
    elif clean_code:
        seeds = wms_repo.get_articles_by_code(db, clean_code)

    return _resolve_variant_articles(db, seeds)


def _analyze_variant_eans(
    variant_articles: List[Any],
    target_article_ids: set,
    clean_code: Optional[str] = None,
) -> tuple:
    """
    Determines whether a color variant has multiple distinct EANs (or mixed EAN/no-EAN)
    and produces a per-EAN stock/status breakdown sorted with the searched barcode first.
    """
    from src.models.wms import ArticleStatus

    def _clean_ean(art: Any) -> Optional[str]:
        raw = getattr(art, "ean", None)
        if raw is None:
            return None
        stripped = str(raw).strip()
        return stripped or None

    distinct_non_empty_eans = {e for e in (_clean_ean(a) for a in variant_articles) if e}
    has_missing_ean = any(_clean_ean(a) is None for a in variant_articles)
    is_multi_ean = len(distinct_non_empty_eans) > 1 or (
        len(distinct_non_empty_eans) == 1 and has_missing_ean
    )

    clean_code_norm = (clean_code or "").strip() or None
    buckets: Dict[Optional[str], Dict[str, Any]] = {}
    target_eans: set = set()

    for art in variant_articles:
        ean_val = _clean_ean(art)
        if ean_val not in buckets:
            buckets[ean_val] = {
                "ean": ean_val,
                "is_target_code": False,
                "available": 0,
                "sold": 0,
                "unavailable": 0,
                "lost": 0,
                "total": 0,
            }
        bucket = buckets[ean_val]
        bucket["total"] += 1
        if art.status == ArticleStatus.AVAILABLE:
            bucket["available"] += 1
        elif art.status == ArticleStatus.SOLD:
            bucket["sold"] += 1
        elif art.status == ArticleStatus.UNAVAILABLE:
            bucket["unavailable"] += 1
        elif art.status == ArticleStatus.LOST:
            bucket["lost"] += 1

        if str(art.id) in target_article_ids or (clean_code_norm and ean_val == clean_code_norm):
            bucket["is_target_code"] = True
            target_eans.add(ean_val)

    breakdown = list(buckets.values())
    breakdown.sort(
        key=lambda item: (
            0 if item["is_target_code"] else 1,
            -item["available"],
            item["ean"] or "\uffff",
        )
    )
    return is_multi_ean, breakdown, target_eans


def _build_article_movements_timeline(
    db: Session,
    sibling_articles: List[Any],
    *,
    include_ean: bool = False,
    target_eans: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """
    Aggregates inbound/sale/return/manual_unload/manual_reactivation warehouse movements
    across all physical units of the same color variant in chronological order.
    When `include_ean=True` (multi-EAN variants), rows are additionally grouped by EAN
    and annotated with `ean` and `is_target_code`.
    """
    from collections import defaultdict
    from sqlalchemy.orm import joinedload
    from src.models.wms import ArticleMovement, ArticleStatus

    if not sibling_articles:
        return []

    article_ids = [str(a.id) for a in sibling_articles]
    article_ean_by_id: Dict[str, Optional[str]] = {
        str(a.id): (str(a.ean).strip() or None) if getattr(a, "ean", None) is not None else None
        for a in sibling_articles
    }
    target_eans_set = target_eans or set()

    movements = (
        db.query(ArticleMovement)
        .options(joinedload(ArticleMovement.reason))
        .filter(ArticleMovement.article_id.in_(article_ids))
        .order_by(ArticleMovement.created_at.asc())
        .all()
    )

    counts: Dict[tuple, int] = defaultdict(int)
    articles_with_inbound = set()
    articles_with_manual_unload = set()

    for mov in movements:
        reason_code = (mov.reason.code if mov.reason else "").upper()
        reason_sign = int(mov.reason.sign) if mov.reason else 0
        mov_date = (
            mov.created_at.date().isoformat()
            if getattr(mov, "created_at", None) is not None
            else date.today().isoformat()
        )
        aid = str(mov.article_id)

        if reason_code == "INGESTION":
            event_type = "INBOUND"
            label = "Inserimento"
            articles_with_inbound.add(aid)
        elif reason_code == "MANUAL_UNLOAD":
            event_type = "MANUAL_UNLOAD"
            label = "Scarico manuale"
            articles_with_manual_unload.add(aid)
        elif reason_code == "MANUAL_REACTIVATION":
            event_type = "MANUAL_REACTIVATION"
            label = "Ripristino manuale"
        elif "RETURN" in reason_code:
            event_type = "RETURN"
            label = "Reso"
        elif reason_sign > 0:
            event_type = "INBOUND"
            label = "Inserimento"
            articles_with_inbound.add(aid)
        elif reason_sign < 0 or "SALE" in reason_code:
            event_type = "SALE"
            label = "Vendita"
        else:
            event_type = "OTHER"
            label = reason_code or "Movimento"

        if include_ean:
            counts[(mov_date, event_type, label, article_ean_by_id.get(aid))] += 1
        else:
            counts[(mov_date, event_type, label)] += 1

    # Fallback 1: if a physical unit was seeded/created without an explicit INGESTION movement,
    # synthesize its inbound event from batch.document_date or article.created_at.
    for art in sibling_articles:
        aid = str(art.id)
        if aid not in articles_with_inbound:
            if getattr(art, "batch", None) is not None and getattr(art.batch, "document_date", None):
                in_date = art.batch.document_date.isoformat()
            elif getattr(art, "created_at", None) is not None:
                in_date = art.created_at.date().isoformat()
            else:
                in_date = date.today().isoformat()
            if include_ean:
                counts[(in_date, "INBOUND", "Inserimento", article_ean_by_id.get(aid))] += 1
            else:
                counts[(in_date, "INBOUND", "Inserimento")] += 1

        # Fallback 2: historical UNAVAILABLE pieces deactivated before MANUAL_UNLOAD tracking existed.
        if art.status == ArticleStatus.UNAVAILABLE and aid not in articles_with_manual_unload:
            if getattr(art, "updated_at", None) is not None:
                unload_date = art.updated_at.date().isoformat()
            elif getattr(art, "created_at", None) is not None:
                unload_date = art.created_at.date().isoformat()
            else:
                unload_date = date.today().isoformat()
            if include_ean:
                counts[(unload_date, "MANUAL_UNLOAD", "Scarico manuale", article_ean_by_id.get(aid))] += 1
            else:
                counts[(unload_date, "MANUAL_UNLOAD", "Scarico manuale")] += 1

    order_priority = {
        "INBOUND": 0,
        "MANUAL_REACTIVATION": 1,
        "SALE": 2,
        "RETURN": 3,
        "MANUAL_UNLOAD": 4,
        "OTHER": 5,
    }
    timeline: List[Dict[str, Any]] = []
    if include_ean:
        for (event_date, event_type, label, piece_ean), qty in counts.items():
            timeline.append({
                "date": event_date,
                "event_type": event_type,
                "label": label,
                "quantity": qty,
                "ean": piece_ean,
                "is_target_code": piece_ean in target_eans_set,
            })
        timeline.sort(
            key=lambda item: (
                item["date"],
                order_priority.get(item["event_type"], 9),
                0 if item["is_target_code"] else 1,
                item["ean"] or "\uffff",
            )
        )
    else:
        for (event_date, event_type, label), qty in counts.items():
            timeline.append({
                "date": event_date,
                "event_type": event_type,
                "label": label,
                "quantity": qty,
            })
        timeline.sort(key=lambda item: (item["date"], order_priority.get(item["event_type"], 9)))
    return timeline


def _compute_status_breakdown(articles: List[Any]) -> Dict[str, int]:
    from src.models.wms import ArticleStatus

    return {
        "available": sum(1 for a in articles if a.status == ArticleStatus.AVAILABLE),
        "sold": sum(1 for a in articles if a.status == ArticleStatus.SOLD),
        "unavailable": sum(1 for a in articles if a.status == ArticleStatus.UNAVAILABLE),
        "lost": sum(1 for a in articles if a.status == ArticleStatus.LOST),
    }


def get_sale_detail(db: Session, sale_id: str) -> Dict[str, Any]:
    """
    Returns detailed stock, diagnostic mismatch reason & full color-variant movement timeline
    for a sale row in the right panel:
    - RECONCILED: article found & associated (with variant inventory & full variant timeline)
    - OUT_OF_STOCK: ORPHAN sale whose barcode exists in WMS but has 0 compatible stock
                    (differentiating MANUALLY_UNLOADED, ALREADY_SOLD, LOST, NO_SOLD_FOR_RETURN)
    - NOT_FOUND: ORPHAN sale whose barcode does not exist in WMS
    - NO_CODE: ORPHAN/UNPROCESSABLE sale with no article code
    """
    from src.models.wms import ArticleStatus

    sale = excel_synchronization_repo.get(db, sale_id)
    if not sale:
        raise ValueError("Sale not found")

    clean_code = (sale.raw_article_code or "").strip() or None

    # Case 1: RECONCILED sale with linked WMS article
    if sale.status == ExcelSaleStatus.RECONCILED and sale.article:
        blueprint = sale.article.blueprint
        if not blueprint:
            raise ValueError("Blueprint not found")

        variant_articles = _resolve_variant_articles(db, [sale.article])
        sale_ean = (sale.article.ean or "").strip() or None
        if clean_code:
            matched_by_code = wms_repo.get_articles_by_code(db, clean_code)
            variant_id_set = {str(a.id) for a in variant_articles}
            matched_articles = [a for a in matched_by_code if str(a.id) in variant_id_set]
            if all(str(a.id) != str(sale.article.id) for a in matched_articles):
                matched_articles.append(sale.article)
        elif sale_ean:
            matched_articles = [
                a for a in variant_articles
                if (a.ean or "").strip() == sale_ean
            ]
        else:
            matched_articles = list(variant_articles)

        matched_ids = {str(a.id) for a in matched_articles}
        code_breakdown = _compute_status_breakdown(matched_articles)
        variant_inventory = sum(1 for a in variant_articles if a.status == ArticleStatus.AVAILABLE)
        other_variant_available = sum(
            1 for a in variant_articles
            if str(a.id) not in matched_ids and a.status == ArticleStatus.AVAILABLE
        )
        is_multi_ean, ean_breakdown, target_eans = _analyze_variant_eans(
            variant_articles, matched_ids, clean_code or sale_ean
        )
        timeline = _build_article_movements_timeline(
            db,
            variant_articles,
            include_ean=is_multi_ean,
            target_eans=target_eans,
        )
        supplier_code = (
            sale.article.supplier_code
            or next((a.supplier_code for a in variant_articles if a.supplier_code), None)
        )

        return {
            "detail_status": "RECONCILED",
            "article_name": blueprint.article_name,
            "photo_url": _resolve_article_photo_url(db, sale.article),
            "inventory": variant_inventory,
            "code_inventory": code_breakdown["available"],
            "variant_inventory": variant_inventory,
            "other_variant_available_count": other_variant_available,
            "total_units": len(variant_articles),
            "blueprint_id": blueprint.id,
            "supplier_code": supplier_code,
            "colors": sale.article.colors or [],
            "is_exchange": bool(sale.is_exchange),
            "raw_article_code": clean_code or sale.article.ean or sale.article.supplier_code,
            "is_multi_ean": is_multi_ean,
            "code_status_breakdown": code_breakdown,
            "ean_breakdown": ean_breakdown,
            "movements_timeline": timeline,
            "mismatch_reason_code": None,
            "not_associated_reason": None,
            "guidance_message": None,
        }

    # Case 2 & 3: ORPHAN sale with a raw_article_code
    if clean_code:
        matched_articles = wms_repo.get_articles_by_code(db, clean_code)
        if matched_articles:
            primary = matched_articles[0]
            blueprint = primary.blueprint
            variant_articles = _resolve_variant_articles(db, matched_articles)
            matched_ids = {str(a.id) for a in matched_articles}

            code_breakdown = _compute_status_breakdown(matched_articles)
            code_inventory = code_breakdown["available"]
            variant_inventory = sum(1 for a in variant_articles if a.status == ArticleStatus.AVAILABLE)
            other_variant_available = sum(
                1 for a in variant_articles
                if str(a.id) not in matched_ids and a.status == ArticleStatus.AVAILABLE
            )
            is_multi_ean, ean_breakdown, target_eans = _analyze_variant_eans(
                variant_articles, matched_ids, clean_code
            )
            timeline = _build_article_movements_timeline(
                db,
                variant_articles,
                include_ean=is_multi_ean,
                target_eans=target_eans,
            )
            supplier_code = (
                primary.supplier_code
                or next((a.supplier_code for a in variant_articles if a.supplier_code), None)
            )

            other_stock_sentence = ""
            if other_variant_available == 1:
                other_stock_sentence = (
                    " In magazzino risulta comunque ancora 1 altro pezzo disponibile "
                    "della stessa variante con barcode diverso."
                )
            elif other_variant_available > 1:
                other_stock_sentence = (
                    f" In magazzino risultano comunque ancora {other_variant_available} altri pezzi "
                    "disponibili della stessa variante con barcode diverso."
                )

            if sale.is_exchange:
                mismatch_reason_code = "NO_SOLD_FOR_RETURN"
                reason_msg = "Articolo non associato: nessun pezzo venduto disponibile per il reso"
                guidance_msg = (
                    "Verifica lo storico movimenti qui sotto per controllare se la vendita originale "
                    "è stata registrata con un altro barcode o non risulta ancora associata."
                )
            elif code_breakdown["unavailable"] > 0 and code_inventory == 0:
                mismatch_reason_code = "MANUALLY_UNLOADED"
                reason_msg = (
                    f"Articolo non associato: il pezzo con codice {clean_code} risulta scaricato "
                    "manualmente in precedenza in Magazzino (probabile errore operativo)."
                    f"{other_stock_sentence}"
                )
                guidance_msg = (
                    "Ricontrolla fisicamente i pezzi presenti in magazzino e i rispettivi barcode "
                    "sulle etichette, quindi apri la scheda articolo in Magazzino per ripristinare "
                    "o rettificare i codici prima di riassociare la vendita."
                )
            elif code_breakdown["sold"] > 0 and code_inventory == 0:
                mismatch_reason_code = "ALREADY_SOLD"
                reason_msg = (
                    f"Articolo non associato: tutti i pezzi associati al codice {clean_code} "
                    f"risultano già venduti.{other_stock_sentence}"
                )
                guidance_msg = (
                    "Verifica fisicamente in magazzino se è avvenuto uno scambio di etichetta/barcode "
                    "tra pezzi della stessa variante, un reso non registrato o una vendita duplicata, "
                    "e rettifica la scheda articolo in Magazzino."
                )
            elif code_breakdown["lost"] > 0 and code_inventory == 0:
                mismatch_reason_code = "LOST"
                reason_msg = (
                    f"Articolo non associato: il pezzo con codice {clean_code} risulta marcato "
                    f"come smarrito in Magazzino.{other_stock_sentence}"
                )
                guidance_msg = (
                    "Verifica fisicamente la presenza dell'articolo in magazzino e aggiorna "
                    "lo stato del pezzo nella scheda articolo in Magazzino."
                )
            else:
                mismatch_reason_code = "OUT_OF_STOCK"
                reason_msg = (
                    "Articolo non associato perché non presente in magazzino (esaurito)."
                    f"{other_stock_sentence}"
                )
                guidance_msg = (
                    "Verifica fisicamente la giacenza in magazzino e rettifica quantità o barcode "
                    "nella scheda articolo."
                )

            return {
                "detail_status": "OUT_OF_STOCK",
                "article_name": blueprint.article_name if blueprint else clean_code,
                "photo_url": _resolve_article_photo_url(db, primary),
                "inventory": code_inventory,
                "code_inventory": code_inventory,
                "variant_inventory": variant_inventory,
                "other_variant_available_count": other_variant_available,
                "total_units": len(variant_articles),
                "blueprint_id": blueprint.id if blueprint else None,
                "supplier_code": supplier_code,
                "colors": primary.colors or [],
                "is_exchange": bool(sale.is_exchange),
                "raw_article_code": clean_code,
                "is_multi_ean": is_multi_ean,
                "code_status_breakdown": code_breakdown,
                "ean_breakdown": ean_breakdown,
                "movements_timeline": timeline,
                "mismatch_reason_code": mismatch_reason_code,
                "not_associated_reason": reason_msg,
                "guidance_message": guidance_msg,
            }

        return {
            "detail_status": "NOT_FOUND",
            "article_name": None,
            "photo_url": None,
            "inventory": 0,
            "code_inventory": 0,
            "variant_inventory": 0,
            "other_variant_available_count": 0,
            "total_units": 0,
            "blueprint_id": None,
            "supplier_code": None,
            "colors": [],
            "is_exchange": bool(sale.is_exchange),
            "raw_article_code": clean_code,
            "is_multi_ean": False,
            "code_status_breakdown": {"available": 0, "sold": 0, "unavailable": 0, "lost": 0},
            "ean_breakdown": [],
            "movements_timeline": [],
            "mismatch_reason_code": "NOT_FOUND",
            "not_associated_reason": "Articolo non presente in magazzino",
            "guidance_message": None,
        }

    # Case 4: No article & no code
    return {
        "detail_status": "NO_CODE",
        "article_name": None,
        "photo_url": None,
        "inventory": 0,
        "code_inventory": 0,
        "variant_inventory": 0,
        "other_variant_available_count": 0,
        "total_units": 0,
        "blueprint_id": None,
        "supplier_code": None,
        "colors": [],
        "is_exchange": bool(sale.is_exchange),
        "raw_article_code": None,
        "is_multi_ean": False,
        "code_status_breakdown": {"available": 0, "sold": 0, "unavailable": 0, "lost": 0},
        "ean_breakdown": [],
        "movements_timeline": [],
        "mismatch_reason_code": None,
        "not_associated_reason": None,
        "guidance_message": None,
    }
def _get_or_create_reason(db: Session, code: str, sign: int) -> str:
    reason = db.query(MovementReason).filter(MovementReason.code == code).first()
    if not reason:
        reason = MovementReason(code=code, sign=sign)
        db.add(reason)
        db.flush()
    return str(reason.id)


def try_auto_reconcile_sale(db: Session, sale: Any) -> bool:
    """
    Attempts immediate, deterministic automatic reconciliation of an ORPHAN ExcelSale
    using its `raw_article_code` (matching exact supplier_code, exact EAN/barcode,
    or separator-sterilized supplier_code via `wms_repo.get_reconciliation_candidates`).

    - Picks the oldest (FIFO) compatible article (`AVAILABLE` for sales, `SOLD` for exchanges).
    - Performs the dual-write (article status flip + WMS movement + `sale.article_id` /
      `sale.status = RECONCILED`) within the caller's active DB transaction (no commit).
    - Returns True if reconciled, False if no matching article was found or the sale
      is not eligible.
    """
    if not sale:
        return False
    if sale.status != ExcelSaleStatus.ORPHAN or sale.article_id is not None:
        return False

    clean_code = (sale.raw_article_code or "").strip()
    if not clean_code:
        return False

    candidates = wms_repo.get_reconciliation_candidates(
        db, clean_code, bool(sale.is_exchange)
    )
    if not candidates:
        return False

    article = candidates[0]
    if not sale.is_exchange:
        article.status = ArticleStatus.SOLD
        reason_id = _get_or_create_reason(db, "EXCEL_SALE", -1)
    else:
        article.status = ArticleStatus.AVAILABLE
        reason_id = _get_or_create_reason(db, "EXCEL_RETURN", 1)

    movement_in = StockUpdate(
        article_id=str(article.id),
        reason_id=reason_id,
        notes=f"Auto-reconciled from ExcelSale {sale.id}",
    )
    wms_repo.add_movement(db, movement_in, commit_changes=False)

    sale.article_id = str(article.id)
    sale.status = ExcelSaleStatus.RECONCILED
    db.add(article)
    db.add(sale)
    db.flush()

    logger.log_execution(
        "excel_synchronization_service",
        "try_auto_reconcile_sale",
        "ok",
        excel_sale_id=str(sale.id),
        article_id=str(article.id),
        raw_article_code=clean_code,
    )
    return True


def reconcile_orphan_sales_for_articles(
    db: Session,
    article_ids: set,
) -> List[str]:
    """
    Checks pending ORPHAN (non-exchange) ExcelSale rows in chronological FIFO order
    and automatically reconciles any whose `raw_article_code` matches one of the
    newly restored, created, or code-updated AVAILABLE articles in `article_ids`.

    Runs within the caller's active DB transaction (flushes, does not commit).
    Returns the list of reconciled ExcelSale IDs.
    """
    from src.models.excel_sales import ExcelSale

    target_ids = {str(aid) for aid in (article_ids or set()) if aid}
    if not target_ids:
        return []

    orphan_sales = (
        db.query(ExcelSale)
        .filter(
            ExcelSale.status == ExcelSaleStatus.ORPHAN,
            ExcelSale.article_id.is_(None),
            ExcelSale.is_exchange.is_(False),
            ExcelSale.raw_article_code.isnot(None),
        )
        .order_by(
            ExcelSale.date.asc(),
            ExcelSale.excel_row_index.asc(),
            ExcelSale.created_at.asc(),
        )
        .all()
    )

    reconciled_ids: List[str] = []
    for sale in orphan_sales:
        clean_code = (sale.raw_article_code or "").strip()
        if not clean_code:
            continue
        candidates = wms_repo.get_reconciliation_candidates(
            db, clean_code, is_exchange=False
        )
        if not candidates or not any(str(c.id) in target_ids for c in candidates):
            continue
        if try_auto_reconcile_sale(db, sale):
            reconciled_ids.append(str(sale.id))

    if reconciled_ids:
        logger.log_execution(
            "excel_synchronization_service",
            "reconcile_orphan_sales_for_articles",
            "ok",
            candidate_article_count=len(target_ids),
            reconciled_count=len(reconciled_ids),
            reconciled_sale_ids=reconciled_ids,
        )

    return reconciled_ids

def reconcile_sale(db: Session, excel_sale_id: str, article_id: str) -> Dict[str, Any]:
    """
    Executes the dual-write atomic transaction to reconcile an ExcelSale with a physical WMS Article.
    """
    # 1. Fetch and validate the ExcelSale
    excel_sale = excel_synchronization_repo.get(db, excel_sale_id)
    if not excel_sale:
        raise ValueError("ExcelSale record not found.")
        
    if excel_sale.status == ExcelSaleStatus.RECONCILED:
        return {"status": "ok", "message": "Already reconciled."}
        
    if excel_sale.status == ExcelSaleStatus.UNPROCESSABLE:
        raise ValueError("Cannot reconcile an unprocessable record.")

    # 2. Fetch and validate the Article
    article = wms_repo.get(db, article_id)
    if not article:
        raise ValueError("Article not found.")
        
    # Check if the article's status is compatible with the transaction
    if not excel_sale.is_exchange and article.status != ArticleStatus.AVAILABLE:
        raise ValueError("Article is not AVAILABLE for sale.")
    if excel_sale.is_exchange and article.status != ArticleStatus.SOLD:
        raise ValueError("Article is not SOLD, cannot process exchange return.")

    # 3. Dual-Write Transaction
    try:
        if not excel_sale.is_exchange:
            # Sale
            article.status = ArticleStatus.SOLD
            reason_id = _get_or_create_reason(db, "EXCEL_SALE", -1)
        else:
            # Return
            article.status = ArticleStatus.AVAILABLE
            reason_id = _get_or_create_reason(db, "EXCEL_RETURN", 1)
            
        movement_in = StockUpdate(
            article_id=str(article.id),
            reason_id=reason_id,
            notes=f"Reconciled from ExcelSale {excel_sale.id}"
        )
        wms_repo.add_movement(db, movement_in, commit_changes=False)
        
        excel_sale.article_id = str(article.id)
        excel_sale.status = ExcelSaleStatus.RECONCILED
        
        # Commit the atomic transaction
        db.commit()
        invalidate_search_cache()
        
        logger.log_execution("excel_synchronization_service", "reconcile_sale", "ok",
                             excel_sale_id=excel_sale_id, article_id=article_id)
        return {"status": "ok", "message": "Successfully reconciled."}
        
    except Exception as e:
        logger.log_execution("excel_synchronization_service", "reconcile_sale", "err", exc=e)
        raise e

# ---------------------------------------------------------------------------
# Polling Daemon Logic
# ---------------------------------------------------------------------------

_polling_thread = None
_stop_event = threading.Event()
_sync_lock = threading.Lock()
_sync_state = {
    "last_attempt_at": None,
    "last_success_at": None,
    "last_inserted_count": 0,
    "last_error": None
}

def _record_sync(success: bool, inserted_count: int = 0, error: str = None):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with _sync_lock:
        _sync_state["last_attempt_at"] = now
        if success:
            _sync_state["last_success_at"] = now
            _sync_state["last_inserted_count"] = inserted_count
            _sync_state["last_error"] = None
        else:
            _sync_state["last_error"] = error

def get_sync_status() -> dict:
    with _sync_lock:
        sync_snapshot = dict(_sync_state)
    with _agent_status_lock:
        agent_snapshot = dict(_latest_agent_status)
    agent_snapshot["pending_commands_count"] = get_pending_agent_commands_count()
    return {
        **sync_snapshot,
        "polling_interval_seconds": settings.EXCEL_POLLING_INTERVAL,
        "edge_agent": agent_snapshot,
    }

def reset_sync_status():
    with _sync_lock:
        _sync_state.update({
            "last_attempt_at": None,
            "last_success_at": None,
            "last_inserted_count": 0,
            "last_error": None
        })

def _polling_loop(stop_event: threading.Event):
    logger.log_execution("excel_synchronization_service", "startup", "ok", message=f"Starting Excel polling loop. Interval: {settings.EXCEL_POLLING_INTERVAL}s")
    
    while not stop_event.is_set():
        if settings.EXCEL_FILE_PATH:
            db = SessionLocal()
            try:
                target_date = date.today()
                inserted_ids = ingest_daily_sales(db, settings.EXCEL_FILE_PATH, target_date)
                if inserted_ids:
                    logger.log_execution("excel_synchronization_service", "ingested", "ok", message=f"Polled Excel and ingested {len(inserted_ids)} new sales rows.")
                _record_sync(True, len(inserted_ids) if inserted_ids else 0)
            except Exception as e:
                logger.log_execution("excel_synchronization_service", "error", "error", exc=e)
                _record_sync(False, error=str(e))
            finally:
                db.close()
        
        stop_event.wait(timeout=settings.EXCEL_POLLING_INTERVAL)
        
    logger.log_execution("excel_synchronization_service", "shutdown", "ok", message="Excel polling loop stopped.")

def start_polling():
    global _polling_thread
    if _polling_thread is not None and _polling_thread.is_alive():
        logger.log_execution("excel_synchronization_service", "start_polling", "warning", message="Polling thread is already running.")
        return
        
    _stop_event.clear()
    _polling_thread = threading.Thread(target=_polling_loop, args=(_stop_event,), daemon=True)
    _polling_thread.start()

def stop_polling():
    global _polling_thread
    if _polling_thread is not None:
        _stop_event.set()
        _polling_thread.join(timeout=5.0)
        _polling_thread = None


# ---------------------------------------------------------------------------
# Aggregations Logic
# ---------------------------------------------------------------------------

import yaml
from pathlib import Path
from src.models.excel_sales import ExcelSale

def _calculate_pnl(revenue_by_col: dict, pl_by_col: dict, constants: dict) -> dict:
    vat_rate = constants.get('vat_rate', 1.22)
    base_cost = constants.get('base_cost', 100)
    list_prices = constants.get('list_prices', {})
    sg_media_giorno = constants.get('sg_media_giorno', 500)
    costo_lavoro = constants.get('costo_lavoro', 350)
    imposizione_mutuo = constants.get('imposizione_mutuo', 180)
    
    total_costo_merce = 0.0
    for col_idx in range(8):
        list_price_total = pl_by_col.get(col_idx, 0.0)
        list_price = list_prices.get(col_idx, 0)
        if list_price and list_price > 0:
            total_costo_merce += (list_price_total / list_price) * base_cost
            
    grand_total_revenue = sum(revenue_by_col.values())
    pl_revenue = sum(pl_by_col.values())
    
    discount = pl_revenue - grand_total_revenue
    net_discounted = grand_total_revenue
    vat_amount = net_discounted - (net_discounted / vat_rate)
    net_no_vat = net_discounted - vat_amount
    gross_margin = net_no_vat - total_costo_merce
    residuo = gross_margin - sg_media_giorno - costo_lavoro
    net_margin = residuo - imposizione_mutuo
    
    return {
        "total_list_price": round(pl_revenue, 2),
        "discount": round(discount, 2),
        "net_discounted": round(net_discounted, 2),
        "vat_amount": round(vat_amount, 2),
        "net_no_vat": round(net_no_vat, 2),
        "cost_of_goods": round(total_costo_merce, 2),
        "gross_margin": round(gross_margin, 2),
        "sg_media_giorno": sg_media_giorno,
        "costo_lavoro": costo_lavoro,
        "residuo": round(residuo, 2),
        "imposizione_mutuo": imposizione_mutuo,
        "net_margin": round(net_margin, 2)
    }

def get_daily_aggregations(db: Session, target_date: date) -> Dict[str, Any]:
    const_path = Path(__file__).parent.parent / 'const.yaml'
    with open(const_path, 'r') as cf:
        constants = yaml.safe_load(cf)

    # 1. Today's stats
    today_stats = db.query(
        ExcelSale.excel_file_column,
        func.sum(ExcelSale.selling_price).label("total_revenue"),
        func.count(ExcelSale.selling_price).label("total_sales"),
        func.sum(ExcelSale.starting_price).label("total_list_price")
    ).filter(
        ExcelSale.date == target_date,
        ExcelSale.selling_price.isnot(None),
        ExcelSale.status != ExcelSaleStatus.UNPROCESSABLE
    ).group_by(ExcelSale.excel_file_column).all()

    today_revenue_by_col = {row.excel_file_column: float(row.total_revenue or 0) for row in today_stats}
    today_pl_by_col = {row.excel_file_column: float(row.total_list_price or 0) for row in today_stats}
    today_sales_by_col = {row.excel_file_column: row.total_sales for row in today_stats}
    
    # 2. General Historical stats
    general_days = db.query(func.count(func.distinct(ExcelSale.date))).filter(
        ExcelSale.status != ExcelSaleStatus.UNPROCESSABLE,
        ExcelSale.selling_price.isnot(None)
    ).scalar() or 1
    
    general_stats = db.query(
        ExcelSale.excel_file_column,
        func.sum(ExcelSale.selling_price).label("total_revenue"),
        func.sum(ExcelSale.starting_price).label("total_list_price")
    ).filter(
        ExcelSale.status != ExcelSaleStatus.UNPROCESSABLE,
        ExcelSale.selling_price.isnot(None)
    ).group_by(ExcelSale.excel_file_column).all()
    
    general_revenue_by_col = {row.excel_file_column: float(row.total_revenue or 0) / general_days for row in general_stats}
    general_pl_by_col = {row.excel_file_column: float(row.total_list_price or 0) / general_days for row in general_stats}
    
    # 3. DOW Historical stats
    target_dow = target_date.strftime('%w')
    dow_days = db.query(func.count(func.distinct(ExcelSale.date))).filter(
        ExcelSale.status != ExcelSaleStatus.UNPROCESSABLE,
        ExcelSale.selling_price.isnot(None),
        func.strftime('%w', ExcelSale.date) == target_dow
    ).scalar() or 1

    dow_stats = db.query(
        ExcelSale.excel_file_column,
        func.sum(ExcelSale.selling_price).label("total_revenue"),
        func.sum(ExcelSale.starting_price).label("total_list_price")
    ).filter(
        ExcelSale.status != ExcelSaleStatus.UNPROCESSABLE,
        ExcelSale.selling_price.isnot(None),
        func.strftime('%w', ExcelSale.date) == target_dow
    ).group_by(ExcelSale.excel_file_column).all()

    dow_revenue_by_col = {row.excel_file_column: float(row.total_revenue or 0) / dow_days for row in dow_stats}
    dow_pl_by_col = {row.excel_file_column: float(row.total_list_price or 0) / dow_days for row in dow_stats}

    # Calculate P&L for all 3 projections
    today_pnl = _calculate_pnl(today_revenue_by_col, today_pl_by_col, constants)
    dow_pnl = _calculate_pnl(dow_revenue_by_col, dow_pl_by_col, constants)
    general_pnl = _calculate_pnl(general_revenue_by_col, general_pl_by_col, constants)

    # Prepare Column results for today
    results = []
    for col_idx in range(8):
        revenue = today_revenue_by_col.get(col_idx, 0.0)
        pl = today_pl_by_col.get(col_idx, 0.0)
        discount = pl - revenue
        sales = today_sales_by_col.get(col_idx, 0)
        avg_price = revenue / sales if sales > 0 else 0.0
        results.append({
            "col_index": col_idx,
            "total_revenue": revenue,
            "total_list_price": pl,
            "discount": discount,
            "total_sales": sales,
            "avg_price": round(avg_price, 2)
        })

    # Prepare PL column results
    pl_revenue = sum(today_revenue_by_col.values()) # wait, total_revenue should be revenue, pl should be pl
    pl_list_price = sum(today_pl_by_col.values())
    pl_discount = pl_list_price - pl_revenue
    pl_count = sum(today_sales_by_col.values())
    pl_avg = pl_revenue / pl_count if pl_count > 0 else 0.0
    pl_column = {
        "col_index": -1,
        "total_revenue": pl_revenue,
        "total_list_price": pl_list_price,
        "discount": pl_discount,
        "total_sales": pl_count,
        "avg_price": round(pl_avg, 2)
    }
    
    # Prepare comparative PnL
    comparisons = {}
    constant_keys = {"sg_media_giorno", "costo_lavoro", "imposizione_mutuo"}
    
    for key in today_pnl.keys():
        t_val = today_pnl[key]
        d_val = dow_pnl[key]
        g_val = general_pnl[key]
        is_const = key in constant_keys
        
        comparisons[key] = {
            "today": round(t_val, 2),
            "dow_avg": round(d_val, 2),
            "dow_diff": round(t_val - d_val, 2),
            "general_avg": round(g_val, 2),
            "general_diff": round(t_val - g_val, 2),
            "is_constant": is_const
        }

    return {
        "columns": results, 
        "pl_column": pl_column, 
        "pnl_summary": comparisons,
        "target_date_dow": int(target_dow)
    }


def load_columns_schema() -> List[Dict[str, Any]]:
    """Loads the Excel sales columns schema (index, header, description) from src/columns.yaml."""
    cols_path = Path(__file__).parent.parent / "columns.yaml"
    with open(cols_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    columns = data.get("columns", [])
    return sorted(columns, key=lambda c: int(c["index"]))


def get_category_headers() -> List[str]:
    """Returns the ordered list of Excel category column headers from src/columns.yaml."""
    return [str(col["header"]) for col in load_columns_schema()]


CATEGORY_HEADERS = get_category_headers()


def get_historical_aggregations(db: Session, target_date: date) -> Dict[str, Any]:
    """
    Returns historical sales data anchored at target_date:
    - last_7_days: daily total and breakdown across the 8 Excel category columns (0..7)
      for [target_date - 6 days .. target_date].
    - last_30_days: daily total revenue for [target_date - 29 days .. target_date].
    """
    from datetime import timedelta

    start_date_30 = target_date - timedelta(days=29)
    start_date_7 = target_date - timedelta(days=6)

    rows = (
        db.query(
            ExcelSale.date,
            ExcelSale.excel_file_column,
            func.sum(ExcelSale.selling_price).label("total_revenue"),
        )
        .filter(
            ExcelSale.date >= start_date_30,
            ExcelSale.date <= target_date,
            ExcelSale.selling_price.isnot(None),
            ExcelSale.status != ExcelSaleStatus.UNPROCESSABLE,
        )
        .group_by(ExcelSale.date, ExcelSale.excel_file_column)
        .all()
    )

    revenue_by_day_col: Dict[date, Dict[Optional[int], float]] = {}
    for row in rows:
        day_map = revenue_by_day_col.setdefault(row.date, {})
        day_map[row.excel_file_column] = float(row.total_revenue or 0.0)

    # Historical averages (General & Day-of-Week) across all valid ExcelSale records
    dow_hist_rows = (
        db.query(
            func.strftime("%w", ExcelSale.date).label("dow"),
            func.count(func.distinct(ExcelSale.date)).label("days_count"),
            func.sum(ExcelSale.selling_price).label("total_revenue"),
        )
        .filter(
            ExcelSale.status != ExcelSaleStatus.UNPROCESSABLE,
            ExcelSale.selling_price.isnot(None),
        )
        .group_by(func.strftime("%w", ExcelSale.date))
        .all()
    )

    dow_averages: Dict[int, float] = {}
    total_general_days = 0
    total_general_revenue = 0.0
    for r in dow_hist_rows:
        if r.dow is None:
            continue
        d_idx = int(r.dow)
        d_cnt = int(r.days_count or 0)
        d_rev = float(r.total_revenue or 0.0)
        dow_averages[d_idx] = round(d_rev / d_cnt, 2) if d_cnt > 0 else 0.0
        total_general_days += d_cnt
        total_general_revenue += d_rev

    general_avg = (
        round(total_general_revenue / total_general_days, 2)
        if total_general_days > 0
        else 0.0
    )

    last_30_days = []
    for offset in range(29, -1, -1):
        d = target_date - timedelta(days=offset)
        day_map = revenue_by_day_col.get(d, {})
        day_total = round(sum(day_map.values()), 2)
        dow_idx = int(d.strftime("%w"))
        last_30_days.append({
            "date": d.isoformat(),
            "dow": dow_idx,
            "total_revenue": day_total,
            "dow_avg": dow_averages.get(dow_idx, 0.0),
        })

    last_7_days = []
    for offset in range(0, 7):
        d = target_date - timedelta(days=offset)
        day_map = revenue_by_day_col.get(d, {})
        categories = []
        for col_idx, header in enumerate(CATEGORY_HEADERS):
            cat_rev = round(day_map.get(col_idx, 0.0), 2)
            categories.append({
                "col_index": col_idx,
                "header": header,
                "total_revenue": cat_rev,
            })
        day_total = round(sum(day_map.values()), 2)
        dow_idx = int(d.strftime("%w"))
        last_7_days.append({
            "date": d.isoformat(),
            "dow": dow_idx,
            "total_revenue": day_total,
            "dow_avg": dow_averages.get(dow_idx, 0.0),
            "categories": categories,
        })

    return {
        "target_date": target_date.isoformat(),
        "start_date_7": start_date_7.isoformat(),
        "start_date_30": start_date_30.isoformat(),
        "general_avg": general_avg,
        "dow_averages": dow_averages,
        "last_7_days": last_7_days,
        "last_30_days": last_30_days,
    }


def update_excel_sale_from_ui(
    db: Session,
    sale_id: str,
    payload: Any,
) -> Dict[str, Any]:
    """
    Updates an existing `ExcelSale` row directly from the LTDB Sales page UI:
    - Handles standalone Excel sales (`transaction_id is None`), anonymous transactions,
      open customer transactions (recalculating loyalty & active discounts + extending window),
      and closed transactions (`preserve_manual_prices=True` -> `PRICE_CORRECTION` delta on ledger).
    - Preserves `RECONCILED` WMS association (flipping stock movement sign if `is_exchange` changes).
    - Because `build_full_state` hashes all valued rows, the updated values are automatically
      propagated to Excel on the very next forwarder sync heartbeat.
    """
    from decimal import Decimal
    from src.models.crm import (
        CustomerIdentificationStatus,
        Transaction,
        TransactionWindowMode,
    )
    from src.models.excel_sales import ExcelSale
    from src.services.loyalty_service import (
        _apply_loyalty_engine,
        _reconcile_sale_line_with_wms,
        _to_cents,
        _unreconcile_sale_line_from_wms,
        restore_pre_loyalty_prices,
    )
    from src.services.search_service import invalidate_search_cache
    from src.services.transaction_window_service import open_or_extend_transaction_window

    sale = db.query(ExcelSale).filter(ExcelSale.id == sale_id).first()
    if not sale:
        raise LookupError(f"Vendita '{sale_id}' non trovata")

    sell_dec = _to_cents(payload.selling_price)
    start_dec = (
        _to_cents(payload.starting_price)
        if payload.starting_price is not None
        else sell_dec
    )

    is_exch = bool(payload.is_exchange) if payload.is_exchange is not None else False
    if sell_dec < Decimal("0.00") or start_dec < Decimal("0.00"):
        is_exch = True

    from src.utils.article_code_normalizer import normalize_excel_article_code
    signed_sell = -abs(sell_dec) if is_exch else abs(sell_dec)
    signed_start = -abs(start_dec) if is_exch else abs(start_dec)
    clean_code = normalize_excel_article_code(payload.raw_article_code)

    wms_touched = False
    if sale.article_id and bool(sale.is_exchange) != bool(is_exch):
        saved_article_id = sale.article_id
        _unreconcile_sale_line_from_wms(db, sale)
        sale.is_exchange = is_exch
        _reconcile_sale_line_with_wms(db, sale, saved_article_id)
        wms_touched = True
    else:
        sale.is_exchange = is_exch

    record_excel_article_code_before_ui_edit(sale)
    sale.starting_price = float(signed_start)
    sale.selling_price = float(signed_sell)
    sale.excel_file_column = int(payload.excel_file_column)
    sale.raw_article_code = clean_code
    if sale.status == ExcelSaleStatus.UNPROCESSABLE:
        sale.status = ExcelSaleStatus.ORPHAN
    if sale.manual_review:
        sale.manual_review = False
    db.add(sale)
    db.flush()

    if (
        sale.status == ExcelSaleStatus.ORPHAN
        and sale.article_id is None
        and clean_code
    ):
        if try_auto_reconcile_sale(db, sale):
            wms_touched = True

    if sale.transaction_id:
        tx = db.query(Transaction).filter(Transaction.id == sale.transaction_id).first()
        if tx is not None:
            db.refresh(tx)
            if tx.closed_at is not None:
                # Closed transaction: preserve exact manually edited price and emit PRICE_CORRECTION delta
                _apply_loyalty_engine(
                    db=db,
                    transaction=tx,
                    target_discount_rule_code=tx.discount_rule_code,
                    previous_customer_id=None,
                    preserve_manual_prices=True,
                )
            else:
                # Open transaction: update pre-loyalty snapshot for this edited row if a discount is active
                if _to_cents(tx.loyalty_discount_amount) > Decimal("0.00"):
                    if not sale.is_exchange:
                        sale.pre_loyalty_selling_price = float(signed_sell)
                    else:
                        sale.pre_loyalty_selling_price = None
                    db.add(sale)
                    db.flush()
                    restore_pre_loyalty_prices(tx)

                _apply_loyalty_engine(
                    db=db,
                    transaction=tx,
                    target_discount_rule_code=tx.discount_rule_code,
                    previous_customer_id=tx.customer_id,
                )

                if (
                    tx.customer_id is not None
                    and tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED
                ):
                    open_or_extend_transaction_window(
                        db=db,
                        tx=tx,
                        mode=tx.window_mode or TransactionWindowMode.MANUAL,
                    )

    db.commit()
    db.refresh(sale)
    if wms_touched:
        invalidate_search_cache()

    logger.log_execution(
        "excel_synchronization_service",
        "update_excel_sale_from_ui",
        "ok",
        sale_id=str(sale.id),
        transaction_id=str(sale.transaction_id) if sale.transaction_id else None,
        selling_price=float(sale.selling_price) if sale.selling_price is not None else None,
        excel_file_column=sale.excel_file_column,
    )

    return {
        "id": str(sale.id),
        "date": sale.date.isoformat() if sale.date else None,
        "excel_row_index": sale.excel_row_index,
        "excel_file_column": sale.excel_file_column,
        "status": sale.status.value if hasattr(sale.status, "value") else str(sale.status),
        "starting_price": float(sale.starting_price) if sale.starting_price is not None else None,
        "selling_price": float(sale.selling_price) if sale.selling_price is not None else None,
        "is_exchange": bool(sale.is_exchange),
        "raw_article_code": sale.raw_article_code,
        "transaction_id": str(sale.transaction_id) if sale.transaction_id else None,
    }

