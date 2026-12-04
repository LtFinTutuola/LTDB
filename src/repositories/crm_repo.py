"""
src/repositories/crm_repo.py
----------------------------
Data access layer for CRM Customer, Transaction, CustomerDiscount, and LoyaltyPointLedger entities.
"""
from datetime import date, datetime
from typing import Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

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
from src.models.whatsapp import WhatsAppProcessedMessage
from src.repositories.base import BaseRepository
from src.schemas.crm import CustomerCreateInternal, CustomerUpdateInternal


class CustomerRepository(BaseRepository[Customer, CustomerCreateInternal, CustomerUpdateInternal]):
    """Repository for Customer ORM persistence, lifecycle queries, discounts, and loyalty ledger aggregations."""

    def __init__(self) -> None:
        super().__init__(Customer)

    def get_by_phone_number(self, db: Session, phone_number: str) -> Optional[Customer]:
        """Finds a customer by normalized phone number."""
        return (
            db.query(Customer)
            .filter(Customer.phone_number == phone_number)
            .first()
        )

    def get_by_flow_token(self, db: Session, flow_token: str) -> Optional[Customer]:
        """Finds a customer by their active WhatsApp Flow token."""
        if not flow_token:
            return None
        return (
            db.query(Customer)
            .filter(Customer.whatsapp_flow_token == flow_token)
            .first()
        )

    def get_latest_transaction_date(self, db: Session, customer_id: str) -> Optional[date]:
        """Returns the most recent transaction date associated with the customer, if any."""
        return (
            db.query(func.max(Transaction.date))
            .filter(Transaction.customer_id == customer_id)
            .scalar()
        )

    def get_expired_pending_customers(self, db: Session, now: datetime) -> List[Customer]:
        """
        Returns PENDING_ONBOARDING customers whose 72h onboarding window has expired.
        """
        return (
            db.query(Customer)
            .filter(
                Customer.status == CustomerStatus.PENDING_ONBOARDING,
                Customer.retention_expires_at.isnot(None),
                Customer.retention_expires_at < now,
            )
            .all()
        )

    def get_expired_active_customers(self, db: Session, now: datetime) -> List[Customer]:
        """
        Returns ACTIVE customers whose 60-month rolling retention window has expired.
        """
        return (
            db.query(Customer)
            .filter(
                Customer.status == CustomerStatus.ACTIVE,
                Customer.retention_expires_at.isnot(None),
                Customer.retention_expires_at < now,
            )
            .all()
        )

    def purge_expired_pending_customer(self, db: Session, customer: Customer) -> None:
        """
        Executes GDPR 72h hard delete for an uncompleted PENDING_ONBOARDING customer:
        1. Unlinks associated Transactions (customer_id = NULL).
        2. Deletes provisional LoyaltyPointLedger and CustomerDiscount rows.
        3. Hard-deletes the Customer record.
        """
        db.query(Transaction).filter(Transaction.customer_id == customer.id).update(
            {Transaction.customer_id: None},
            synchronize_session=False,
        )
        db.query(LoyaltyPointLedger).filter(
            LoyaltyPointLedger.customer_id == customer.id
        ).delete(synchronize_session=False)
        db.query(CustomerDiscount).filter(
            CustomerDiscount.customer_id == customer.id
        ).delete(synchronize_session=False)
        db.delete(customer)

    def purge_old_processed_messages(self, db: Session, cutoff: datetime) -> int:
        """Deletes processed WhatsApp message IDs older than `cutoff`."""
        deleted = (
            db.query(WhatsAppProcessedMessage)
            .filter(WhatsAppProcessedMessage.received_at < cutoff)
            .delete(synchronize_session=False)
        )
        return int(deleted or 0)

    def get_points_balance(
        self,
        db: Session,
        customer_id: str,
        exclude_transaction_id: Optional[str] = None,
    ) -> int:
        """
        Single Source of Truth calculation for customer points balance:
        SELECT COALESCE(SUM(points_delta), 0) FROM loyalty_point_ledger WHERE customer_id = :id
        """
        q = db.query(func.coalesce(func.sum(LoyaltyPointLedger.points_delta), 0)).filter(
            LoyaltyPointLedger.customer_id == customer_id
        )
        if exclude_transaction_id:
            q = q.filter(
                or_(
                    LoyaltyPointLedger.transaction_id.is_(None),
                    LoyaltyPointLedger.transaction_id != exclude_transaction_id,
                )
            )
        val = q.scalar()
        return int(val or 0)

    def get_pending_redemption_points(
        self,
        db: Session,
        customer_id: str,
        exclude_transaction_id: Optional[str] = None,
    ) -> int:
        """
        Returns the total points logically reserved by `REDEEMED` CustomerDiscount rows
        linked to open (`closed_at IS NULL`) transactions whose `DISCOUNT_REDEMPTION`
        ledger entry has not yet been written (deferred until transaction closure).
        """
        q = (
            db.query(CustomerDiscount.points_required, CustomerDiscount.transaction_id)
            .join(Transaction, CustomerDiscount.transaction_id == Transaction.id)
            .filter(
                CustomerDiscount.customer_id == customer_id,
                CustomerDiscount.status == CustomerDiscountStatus.REDEEMED,
                Transaction.closed_at.is_(None),
            )
        )
        if exclude_transaction_id:
            q = q.filter(CustomerDiscount.transaction_id != exclude_transaction_id)

        rows = q.all()
        if not rows:
            return 0

        tx_ids = [str(r[1]) for r in rows if r[1]]
        already_debited_tx_ids = set()
        if tx_ids:
            debited = (
                db.query(LoyaltyPointLedger.transaction_id)
                .filter(
                    LoyaltyPointLedger.customer_id == customer_id,
                    LoyaltyPointLedger.transaction_id.in_(tx_ids),
                    LoyaltyPointLedger.reason == LoyaltyLedgerReason.DISCOUNT_REDEMPTION,
                )
                .all()
            )
            already_debited_tx_ids = {str(d[0]) for d in debited if d[0]}

        return sum(
            int(pts or 0)
            for pts, tx_id in rows
            if not tx_id or str(tx_id) not in already_debited_tx_ids
        )

    def get_effective_available_points(
        self,
        db: Session,
        customer_id: str,
        exclude_transaction_id: Optional[str] = None,
    ) -> int:
        """
        Computes real-time spendable points: ledger balance minus points reserved by
        discounts redeemed on still-open transactions.
        """
        ledger_balance = self.get_points_balance(
            db, customer_id, exclude_transaction_id=exclude_transaction_id
        )
        pending_pts = self.get_pending_redemption_points(
            db, customer_id, exclude_transaction_id=exclude_transaction_id
        )
        return max(0, ledger_balance - pending_pts)

    def get_points_balances_map(
        self,
        db: Session,
        customer_ids: List[str],
    ) -> Dict[str, int]:
        """Returns a mapping {customer_id: points_balance} in a single batch query."""
        if not customer_ids:
            return {}
        rows = (
            db.query(
                LoyaltyPointLedger.customer_id,
                func.coalesce(func.sum(LoyaltyPointLedger.points_delta), 0),
            )
            .filter(LoyaltyPointLedger.customer_id.in_(customer_ids))
            .group_by(LoyaltyPointLedger.customer_id)
            .all()
        )
        result = {cid: 0 for cid in customer_ids}
        for cid, total in rows:
            result[str(cid)] = int(total or 0)
        return result

    def get_effective_available_points_map(
        self,
        db: Session,
        customer_ids: List[str],
    ) -> Dict[str, int]:
        """
        Batch version of `get_effective_available_points`:
        Returns `{customer_id: max(0, ledger_balance - pending_redemption_points)}`
        across all requested customers using set-based queries (no N+1).
        """
        if not customer_ids:
            return {}
        balances = self.get_points_balances_map(db, customer_ids)

        pending_rows = (
            db.query(
                CustomerDiscount.customer_id,
                CustomerDiscount.points_required,
                CustomerDiscount.transaction_id,
            )
            .join(Transaction, CustomerDiscount.transaction_id == Transaction.id)
            .filter(
                CustomerDiscount.customer_id.in_(customer_ids),
                CustomerDiscount.status == CustomerDiscountStatus.REDEEMED,
                Transaction.closed_at.is_(None),
            )
            .all()
        )
        if not pending_rows:
            return {cid: max(0, int(bal)) for cid, bal in balances.items()}

        open_tx_ids = list({str(r[2]) for r in pending_rows if r[2]})
        already_debited_pairs = set()
        if open_tx_ids:
            debited = (
                db.query(
                    LoyaltyPointLedger.customer_id,
                    LoyaltyPointLedger.transaction_id,
                )
                .filter(
                    LoyaltyPointLedger.customer_id.in_(customer_ids),
                    LoyaltyPointLedger.transaction_id.in_(open_tx_ids),
                    LoyaltyPointLedger.reason == LoyaltyLedgerReason.DISCOUNT_REDEMPTION,
                )
                .all()
            )
            already_debited_pairs = {(str(c), str(t)) for c, t in debited if c and t}

        pending_by_cust: Dict[str, int] = {}
        for cid, pts_req, tx_id in pending_rows:
            cid_str = str(cid)
            tx_str = str(tx_id) if tx_id else ""
            if tx_str and (cid_str, tx_str) in already_debited_pairs:
                continue
            pending_by_cust[cid_str] = pending_by_cust.get(cid_str, 0) + int(pts_req or 0)

        return {
            cid: max(0, int(balances.get(cid, 0)) - int(pending_by_cust.get(cid, 0)))
            for cid in customer_ids
        }

    def search_customers(
        self,
        db: Session,
        q: Optional[str] = None,
        status: Optional[CustomerStatus] = None,
    ) -> List[Customer]:
        """
        Searches customers by optional free-text query (first_name, last_name, full name, phone_number)
        and optional CustomerStatus filter.
        """
        query = db.query(Customer)
        if status is not None:
            query = query.filter(Customer.status == status)

        if q and q.strip():
            term = q.strip()
            like_pattern = f"%{term}%"
            raw_digits = "".join(ch for ch in term if ch.isdigit())
            digits_only = raw_digits
            alt_prefix_digits: Optional[str] = None
            if digits_only.startswith("0039") and len(digits_only) > 4:
                digits_only = digits_only[4:]
            elif digits_only.startswith("39") and (term.strip().startswith("+39") or len(digits_only) > 10):
                digits_only = digits_only[2:]
            elif digits_only.startswith("39") and len(digits_only) > 4:
                alt_prefix_digits = digits_only[2:]

            full_name_fwd = (
                func.coalesce(Customer.first_name, "")
                + " "
                + func.coalesce(Customer.last_name, "")
            )
            full_name_rev = (
                func.coalesce(Customer.last_name, "")
                + " "
                + func.coalesce(Customer.first_name, "")
            )
            conditions = [
                Customer.first_name.ilike(like_pattern),
                Customer.last_name.ilike(like_pattern),
                Customer.phone_number.ilike(like_pattern),
                full_name_fwd.ilike(like_pattern),
                full_name_rev.ilike(like_pattern),
            ]
            if digits_only:
                conditions.append(Customer.phone_number.ilike(f"%{digits_only}%"))
            if alt_prefix_digits:
                conditions.append(Customer.phone_number.ilike(f"{alt_prefix_digits}%"))

            query = query.filter(or_(*conditions))

        return query.order_by(Customer.created_at.desc()).all()

    def get_customer_ledger(
        self,
        db: Session,
        customer_id: str,
    ) -> List[LoyaltyPointLedger]:
        """Returns all loyalty point ledger entries for a customer ordered newest first."""
        return (
            db.query(LoyaltyPointLedger)
            .filter(LoyaltyPointLedger.customer_id == customer_id)
            .order_by(LoyaltyPointLedger.created_at.desc(), LoyaltyPointLedger.id.desc())
            .all()
        )

    def get_customer_discounts(
        self,
        db: Session,
        customer_id: str,
    ) -> List[CustomerDiscount]:
        """Returns all CustomerDiscount records for a customer, open ones first then newest."""
        return (
            db.query(CustomerDiscount)
            .filter(CustomerDiscount.customer_id == customer_id)
            .order_by(CustomerDiscount.points_required.desc(), CustomerDiscount.created_at.desc())
            .all()
        )

    def get_open_discount_by_rule(
        self,
        db: Session,
        customer_id: str,
        discount_rule_code: str,
    ) -> Optional[CustomerDiscount]:
        """Finds an open (AVAILABLE or UNAVAILABLE) CustomerDiscount for (customer_id, rule_code)."""
        return (
            db.query(CustomerDiscount)
            .filter(
                CustomerDiscount.customer_id == customer_id,
                CustomerDiscount.discount_rule_code == discount_rule_code,
                CustomerDiscount.status.in_(
                    [CustomerDiscountStatus.AVAILABLE, CustomerDiscountStatus.UNAVAILABLE]
                ),
            )
            .first()
        )

    def get_latest_discount_by_rule(
        self,
        db: Session,
        customer_id: str,
        discount_rule_code: str,
    ) -> Optional[CustomerDiscount]:
        """Finds an open CustomerDiscount if present, otherwise the most recently redeemed one."""
        open_disc = self.get_open_discount_by_rule(db, customer_id, discount_rule_code)
        if open_disc is not None:
            return open_disc
        return (
            db.query(CustomerDiscount)
            .filter(
                CustomerDiscount.customer_id == customer_id,
                CustomerDiscount.discount_rule_code == discount_rule_code,
            )
            .order_by(CustomerDiscount.redeemed_at.desc(), CustomerDiscount.created_at.desc())
            .first()
        )

    def get_customer_transactions(
        self,
        db: Session,
        customer_id: str,
    ) -> List[Transaction]:
        """Returns all transactions for a customer with their excel_sales, ledger entries, and redeemed discount."""
        return (
            db.query(Transaction)
            .options(
                joinedload(Transaction.excel_sales).joinedload(ExcelSale.article),
                joinedload(Transaction.loyalty_ledger_entries),
                joinedload(Transaction.redeemed_discount),
            )
            .filter(Transaction.customer_id == customer_id)
            .order_by(Transaction.date.desc(), Transaction.created_at.desc())
            .all()
        )

    def get_birthday_bonus_transaction_dates_in_year(
        self,
        db: Session,
        customer_id: str,
        year: int,
    ) -> List[date]:
        """
        Returns the distinct Transaction.date values for which the customer has already
        received a BIRTHDAY_BONUS ledger movement within the given calendar year.
        """
        year_str = f"{year:04d}"
        rows = (
            db.query(Transaction.date)
            .join(LoyaltyPointLedger, LoyaltyPointLedger.transaction_id == Transaction.id)
            .filter(
                LoyaltyPointLedger.customer_id == customer_id,
                LoyaltyPointLedger.reason == LoyaltyLedgerReason.BIRTHDAY_BONUS,
                func.strftime("%Y", Transaction.date) == year_str,
            )
            .distinct()
            .all()
        )
        return [r[0] for r in rows if r[0] is not None]


crm_customer_repo = CustomerRepository()
