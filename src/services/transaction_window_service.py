"""
src/services/transaction_window_service.py
------------------------------------------
In-process background timer manager and lifecycle logic for the Transaction
discount redemption window (`AUTO_TIMER` for Excel, `MANUAL` + safety TTL for Web UI),
unconfirmed `IDENTIFICATION_PENDING` expiration, and invalid-phone GDPR row cleanup.
"""
from datetime import date, datetime, timedelta, timezone
import threading
from typing import Dict, Optional, Set

from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.database import SessionLocal
from src.core.logger import get_logger
from src.models.crm import (
    CustomerIdentificationStatus,
    CustomerStatus,
    LoyaltyPointLedger,
    Transaction,
    TransactionWindowMode,
)
from src.models.excel_sales import ExcelSale
from src.repositories.crm_repo import crm_customer_repo
from src.services.whatsapp_service import get_whatsapp_provider

logger = get_logger()

_window_lock = threading.Lock()
_tx_timers: Dict[str, threading.Timer] = {}
_tx_timer_versions: Dict[str, int] = {}
_row_cleanup_timers: Dict[str, threading.Timer] = {}
_window_session_factory = SessionLocal


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_transaction_window_open(tx: Transaction, now: Optional[datetime] = None) -> bool:
    """Returns True if `tx` currently has an active, unclosed discount redemption window."""
    if tx is None or tx.closed_at is not None or tx.window_opened_at is None:
        return False
    if tx.customer_id is None:
        return False
    if tx.identification_status != CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED:
        return False
    current_dt = now or _utc_now_naive()
    if tx.window_expires_at is not None and tx.window_expires_at <= current_dt:
        return False
    return True


def cancel_transaction_timer(transaction_id: str) -> None:
    """Cancels and removes any pending background timer for `transaction_id`."""
    with _window_lock:
        timer = _tx_timers.pop(transaction_id, None)
        if timer is not None:
            timer.cancel()
        _tx_timer_versions.pop(transaction_id, None)


def cancel_all_window_timers() -> None:
    """Cancels all active transaction and row-cleanup background timers (shutdown / test cleanup)."""
    with _window_lock:
        for t in _tx_timers.values():
            t.cancel()
        _tx_timers.clear()
        _tx_timer_versions.clear()

        for rt in _row_cleanup_timers.values():
            rt.cancel()
        _row_cleanup_timers.clear()


def get_timer_version(transaction_id: str) -> Optional[int]:
    """Returns the current monotonic background timer version for `transaction_id`."""
    with _window_lock:
        return _tx_timer_versions.get(transaction_id)


def _execute_window_timeout_callback(
    transaction_id: str,
    expected_version: int,
    reason: str,
) -> None:
    """Background timer callback executed when a transaction window or pending confirmation expires."""
    with _window_lock:
        if _tx_timer_versions.get(transaction_id) != expected_version:
            return
        _tx_timers.pop(transaction_id, None)
        _tx_timer_versions.pop(transaction_id, None)

    db = _window_session_factory()
    try:
        close_transaction(db=db, transaction_id=transaction_id, reason=reason)
    except Exception as exc:
        db.rollback()
        logger.log_execution(
            "transaction_window_service",
            "window_timeout_callback_error",
            "err",
            transaction_id=transaction_id,
            reason=reason,
            exc=exc,
        )
    finally:
        db.close()


def schedule_transaction_window_timer(
    transaction_id: str,
    delay_seconds: float,
    reason: str = "TIMEOUT",
) -> int:
    """Starts or resets the background timer for `transaction_id`. Returns the new version."""
    delay = max(0.05, float(delay_seconds))
    with _window_lock:
        old_timer = _tx_timers.pop(transaction_id, None)
        if old_timer is not None:
            old_timer.cancel()

        version = _tx_timer_versions.get(transaction_id, 0) + 1
        _tx_timer_versions[transaction_id] = version

        timer = threading.Timer(
            delay,
            _execute_window_timeout_callback,
            kwargs={
                "transaction_id": transaction_id,
                "expected_version": version,
                "reason": reason,
            },
        )
        timer.daemon = True
        _tx_timers[transaction_id] = timer
        timer.start()
        return version


def open_or_extend_transaction_window(
    db: Session,
    tx: Transaction,
    mode: Optional[TransactionWindowMode] = None,
    timeout_seconds: Optional[float] = None,
    now: Optional[datetime] = None,
) -> int:
    """
    Opens (or resets the expiration of) the discount redemption window on `tx` and schedules
    its background timer (`AUTO_TIMER` -> 120s default; `MANUAL` -> 30m safety TTL default).
    """
    current_dt = now or _utc_now_naive()
    resolved_mode = mode or tx.window_mode or TransactionWindowMode.AUTO_TIMER
    tx.window_mode = resolved_mode
    if tx.window_opened_at is None:
        tx.window_opened_at = current_dt
    tx.closed_at = None
    tx.close_reason = None

    if timeout_seconds is not None:
        delay = float(timeout_seconds)
    elif resolved_mode == TransactionWindowMode.MANUAL:
        delay = float(settings.LOYALTY_MANUAL_WINDOW_MAX_MINUTES) * 60.0
    else:
        delay = float(settings.LOYALTY_REDEMPTION_WINDOW_SECONDS)

    tx.window_expires_at = current_dt + timedelta(seconds=delay)
    for row in tx.excel_sales:
        if row.pii_cleaned:
            row.pii_cleaned = False
            db.add(row)

    db.add(tx)
    db.flush()

    timeout_reason = (
        "MANUAL_TTL" if resolved_mode == TransactionWindowMode.MANUAL else "TIMEOUT"
    )
    return schedule_transaction_window_timer(
        transaction_id=str(tx.id),
        delay_seconds=delay,
        reason=timeout_reason,
    )


def schedule_pending_identification_timer(
    transaction_id: str,
    timeout_seconds: Optional[float] = None,
) -> int:
    """
    Schedules the 120s timeout for an unconfirmed Excel `IDENTIFICATION_PENDING` transaction (Q3).
    """
    delay = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else float(settings.LOYALTY_PENDING_CONFIRMATION_TIMEOUT_SECONDS)
    )
    return schedule_transaction_window_timer(
        transaction_id=transaction_id,
        delay_seconds=delay,
        reason="PENDING_EXPIRED",
    )


def _execute_invalid_phone_cleanup_callback(sale_id: str) -> None:
    with _window_lock:
        _row_cleanup_timers.pop(sale_id, None)

    db = _window_session_factory()
    try:
        sale = db.query(ExcelSale).filter(ExcelSale.id == sale_id).first()
        if sale and sale.transaction_id is None and not sale.pii_cleaned:
            sale.customer_phone = None
            sale.pii_cleaned = True
            db.add(sale)
            db.commit()
    except Exception as exc:
        db.rollback()
        logger.log_execution(
            "transaction_window_service",
            "invalid_phone_cleanup_error",
            "err",
            sale_id=sale_id,
            exc=exc,
        )
    finally:
        db.close()


def schedule_invalid_phone_row_cleanup_timer(
    sale_id: str,
    timeout_seconds: Optional[float] = None,
) -> None:
    """Schedules GDPR cleanup of Col O / Col P for a row with an invalid phone number (Q8)."""
    delay = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else float(settings.LOYALTY_REDEMPTION_WINDOW_SECONDS)
    )
    with _window_lock:
        old = _row_cleanup_timers.pop(sale_id, None)
        if old is not None:
            old.cancel()
        t = threading.Timer(
            max(0.05, delay),
            _execute_invalid_phone_cleanup_callback,
            kwargs={"sale_id": sale_id},
        )
        t.daemon = True
        _row_cleanup_timers[sale_id] = t
        t.start()


def find_open_window_transaction(
    db: Session,
    customer_id: str,
    now: Optional[datetime] = None,
) -> Optional[Transaction]:
    """
    Finds the customer's currently open transaction window, lazily closing any transaction
    whose `window_expires_at` has already elapsed.
    """
    current_dt = now or _utc_now_naive()
    candidates = (
        db.query(Transaction)
        .filter(
            Transaction.customer_id == customer_id,
            Transaction.closed_at.is_(None),
            Transaction.window_opened_at.isnot(None),
            Transaction.identification_status
            == CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED,
        )
        .order_by(Transaction.window_opened_at.desc(), Transaction.created_at.desc())
        .all()
    )
    for tx in candidates:
        if tx.window_expires_at is not None and tx.window_expires_at <= current_dt:
            reason = (
                "MANUAL_TTL"
                if tx.window_mode == TransactionWindowMode.MANUAL
                else "TIMEOUT"
            )
            close_transaction(db=db, transaction_id=str(tx.id), reason=reason, now=current_dt)
            continue
        return tx
    return None


def _dispatch_post_purchase_summary(
    db: Session,
    tx_id: str,
    customer_id: str,
    phone_number: str,
    customer_name: str,
    points_balance: int,
    close_reason: str,
    notified_dt: datetime,
) -> None:
    """Sends the WhatsApp post-purchase summary and marks `post_purchase_notified_at`."""
    try:
        provider = get_whatsapp_provider()
        provider.send_post_purchase_summary(
            phone_number=phone_number,
            customer_name=customer_name,
            points_balance=points_balance,
            transaction_id=tx_id,
        )
        db.query(Transaction).filter(Transaction.id == tx_id).update(
            {Transaction.post_purchase_notified_at: notified_dt},
            synchronize_session=False,
        )
        db.commit()
        logger.log_execution(
            "transaction_window_service",
            "post_purchase_summary_sent",
            "ok",
            transaction_id=tx_id,
            customer_id=customer_id,
            points_balance=points_balance,
            close_reason=close_reason,
        )
    except Exception as exc:
        db.rollback()
        logger.log_execution(
            "transaction_window_service",
            "post_purchase_summary_error",
            "err",
            transaction_id=tx_id,
            customer_id=customer_id,
            exc=exc,
        )


def _dispatch_post_purchase_summary_bg(
    tx_id: str,
    customer_id: str,
    phone_number: str,
    customer_name: str,
    points_balance: int,
    close_reason: str,
    notified_dt: datetime,
) -> None:
    """Background worker wrapper opening a dedicated DB session via `_window_session_factory`."""
    bg_db = _window_session_factory()
    try:
        _dispatch_post_purchase_summary(
            db=bg_db,
            tx_id=tx_id,
            customer_id=customer_id,
            phone_number=phone_number,
            customer_name=customer_name,
            points_balance=points_balance,
            close_reason=close_reason,
            notified_dt=notified_dt,
        )
    finally:
        bg_db.close()


def _can_use_background_session(db: Session) -> bool:
    """
    Returns True if `_window_session_factory` can safely reach the same database in a background thread
    (either file-backed DB in production or an explicitly patched session factory in tests).
    """
    if _window_session_factory is not SessionLocal:
        return True
    try:
        bind = db.get_bind()
        return getattr(bind.url, "database", None) != ":memory:"
    except Exception:
        return False


def close_transaction(
    db: Session,
    transaction_id: str,
    reason: str = "TIMEOUT",
    now: Optional[datetime] = None,
    async_notification: bool = False,
) -> bool:
    """
    Idempotently closes a Transaction's redemption window:
    - Cancels any active background timer for `transaction_id`.
    - If `IDENTIFICATION_PENDING` (never confirmed by 2nd Ctrl+S), cancels the provisional
      customer association, leaves the rows as anonymous sales, and marks `pii_cleaned = True` (Q3).
    - Otherwise sets `closed_at` / `close_reason` via atomic CAS, marks `pii_cleaned = True` on all
      linked `ExcelSale` rows (triggering GDPR Col O & Col P wipe in `full_state`), and sends the
      `post_purchase_summary` WhatsApp template to ACTIVE / INACTIVE_EXPIRED customers (D5).
    """
    current_dt = now or _utc_now_naive()
    cancel_transaction_timer(transaction_id)

    tx = db.query(Transaction).filter(Transaction.id == transaction_id).first()
    if not tx:
        return False

    if tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_PENDING:
        if tx.closed_at is not None:
            return False
        for sale in list(tx.excel_sales):
            sale.transaction_id = None
            sale.customer_phone = None
            sale.pii_cleaned = True
            db.add(sale)
        db.query(LoyaltyPointLedger).filter(
            LoyaltyPointLedger.transaction_id == tx.id
        ).delete(synchronize_session=False)
        tx.customer_id = None
        db.flush()
        db.delete(tx)
        db.commit()
        logger.log_execution(
            "transaction_window_service",
            "pending_identification_expired",
            "ok",
            transaction_id=transaction_id,
            reason=reason,
        )
        return True

    updated_rows = (
        db.query(Transaction)
        .filter(Transaction.id == transaction_id, Transaction.closed_at.is_(None))
        .update(
            {
                Transaction.closed_at: current_dt,
                Transaction.close_reason: reason,
            },
            synchronize_session=False,
        )
    )
    if updated_rows != 1:
        return False

    db.query(ExcelSale).filter(ExcelSale.transaction_id == transaction_id).update(
        {ExcelSale.pii_cleaned: True},
        synchronize_session=False,
    )
    db.flush()
    db.refresh(tx)

    # Finalize all deferred loyalty point movements (first DISCOUNT_REDEMPTION, then PURCHASE_EARN)
    from src.services.loyalty_service import finalize_transaction_ledger_on_close

    finalize_transaction_ledger_on_close(db=db, transaction=tx, now=current_dt)
    db.commit()
    db.refresh(tx)

    # Dispatch fixed post-purchase confirmation WhatsApp template (outside DB write lock)
    if tx.customer_id and tx.post_purchase_notified_at is None:
        customer = crm_customer_repo.get(db, tx.customer_id)
        if (
            customer
            and customer.phone_number
            and customer.status in (CustomerStatus.ACTIVE, CustomerStatus.INACTIVE_EXPIRED)
        ):
            points_balance = crm_customer_repo.get_points_balance(db, customer.id)
            customer_name = (customer.first_name or "").strip() or "Cliente"
            tx_id_str = str(tx.id)
            cust_id_str = str(customer.id)
            phone_str = str(customer.phone_number)
            if async_notification and _can_use_background_session(db):
                t = threading.Thread(
                    target=_dispatch_post_purchase_summary_bg,
                    kwargs={
                        "tx_id": tx_id_str,
                        "customer_id": cust_id_str,
                        "phone_number": phone_str,
                        "customer_name": customer_name,
                        "points_balance": points_balance,
                        "close_reason": reason,
                        "notified_dt": current_dt,
                    },
                    daemon=True,
                )
                t.start()
            else:
                _dispatch_post_purchase_summary(
                    db=db,
                    tx_id=tx_id_str,
                    customer_id=cust_id_str,
                    phone_number=phone_str,
                    customer_name=customer_name,
                    points_balance=points_balance,
                    close_reason=reason,
                    notified_dt=current_dt,
                )

    return True


def close_other_open_auto_transactions(
    db: Session,
    keep_tx_ids: Set[str],
    target_date: date,
    now: Optional[datetime] = None,
    async_notification: bool = False,
) -> int:
    """
    Immediately closes any open `AUTO_TIMER` (or unconfirmed `IDENTIFICATION_PENDING`)
    transactions on `target_date` not in `keep_tx_ids` when a new Excel transaction starts.
    """
    current_dt = now or _utc_now_naive()
    q = db.query(Transaction).filter(
        Transaction.date == target_date,
        Transaction.closed_at.is_(None),
    )
    if keep_tx_ids:
        q = q.filter(Transaction.id.notin_(list(keep_tx_ids)))

    open_txs = q.all()
    closed_count = 0
    for other_tx in open_txs:
        if (
            other_tx.window_mode == TransactionWindowMode.AUTO_TIMER
            or other_tx.identification_status == CustomerIdentificationStatus.IDENTIFICATION_PENDING
        ):
            if close_transaction(
                db=db,
                transaction_id=str(other_tx.id),
                reason="NEW_TRANSACTION",
                now=current_dt,
                async_notification=async_notification,
            ):
                closed_count += 1
    return closed_count
