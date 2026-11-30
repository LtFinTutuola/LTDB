"""discount_preactivation_and_gdpr_excel_state

Revision ID: f7a8b9c0d1e2
Revises: e4f5a6b7c8d9
Create Date: 2026-11-27 13:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f7a8b9c0d1e2"
down_revision: Union[str, Sequence[str], None] = "e4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema for discount pre-activation, redemption window, and transient Excel GDPR cleanup."""
    # 1. Create whatsapp_processed_messages table for wamid deduplication
    op.create_table(
        "whatsapp_processed_messages",
        sa.Column("wamid", sa.String(length=128), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("wamid"),
    )
    with op.batch_alter_table("whatsapp_processed_messages", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_whatsapp_processed_messages_received_at"),
            ["received_at"],
            unique=False,
        )

    # 2. Create customer_discounts table
    op.create_table(
        "customer_discounts",
        sa.Column("customer_id", sa.String(length=36), nullable=False),
        sa.Column("discount_rule_code", sa.String(length=64), nullable=False),
        sa.Column("display_text", sa.String(length=255), nullable=False),
        sa.Column("points_required", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Enum("AVAILABLE", "UNAVAILABLE", "REDEEMED", name="customerdiscountstatus"),
            server_default=sa.text("'AVAILABLE'"),
            nullable=False,
        ),
        sa.Column("transaction_id", sa.String(length=36), nullable=True),
        sa.Column("redeemed_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name="fk_customer_discounts_customer_id_customers",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            name="fk_customer_discounts_transaction_id_transactions",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("transaction_id", name="uq_customer_discounts_transaction"),
    )
    with op.batch_alter_table("customer_discounts", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_customer_discounts_id"), ["id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_customer_discounts_customer_id"),
            ["customer_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_customer_discounts_transaction_id"),
            ["transaction_id"],
            unique=False,
        )
    op.create_index(
        "uq_customer_discounts_open",
        "customer_discounts",
        ["customer_id", "discount_rule_code"],
        unique=True,
        sqlite_where=sa.text("status IN ('AVAILABLE', 'UNAVAILABLE')"),
    )

    # 3. Drop legacy columns from customers
    with op.batch_alter_table("customers", schema=None) as batch_op:
        batch_op.drop_column("redemption_rule_code")
        batch_op.drop_column("redemption_otp_code")

    # 4. Add redemption window columns to transactions
    with op.batch_alter_table("transactions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "window_mode",
                sa.Enum("AUTO_TIMER", "MANUAL", name="transactionwindowmode"),
                server_default=sa.text("'AUTO_TIMER'"),
                nullable=False,
            )
        )
        batch_op.add_column(sa.Column("window_opened_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("window_expires_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("closed_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("close_reason", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("post_purchase_notified_at", sa.DateTime(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_transactions_closed_at"), ["closed_at"], unique=False
        )

    # Backfill historical transactions as already closed so they never trigger live windows
    op.execute(
        sa.text(
            "UPDATE transactions SET closed_at = created_at, close_reason = 'MIGRATION', window_mode = 'AUTO_TIMER' "
            "WHERE closed_at IS NULL"
        )
    )

    # 5. Add customer_discount_id FK to loyalty_point_ledger
    with op.batch_alter_table("loyalty_point_ledger", schema=None) as batch_op:
        batch_op.add_column(sa.Column("customer_discount_id", sa.String(length=36), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_loyalty_point_ledger_customer_discount_id"),
            ["customer_discount_id"],
            unique=False,
        )
        batch_op.create_foreign_key(
            "fk_loyalty_ledger_customer_discount_id",
            "customer_discounts",
            ["customer_discount_id"],
            ["id"],
            ondelete="SET NULL",
        )

    # 6. Add origin, sync, snapshot, and GDPR cleanup columns to excel_sales
    with op.batch_alter_table("excel_sales", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "origin",
                sa.Enum("EXCEL", "LTDB_UI", name="excelsaleorigin"),
                server_default=sa.text("'EXCEL'"),
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column(
                "excel_synced",
                sa.Boolean(),
                server_default=sa.text("1"),
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column(
                "pre_loyalty_selling_price",
                sa.Numeric(precision=10, scale=2),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column(
                "pii_cleaned",
                sa.Boolean(),
                server_default=sa.text("0"),
                nullable=False,
            )
        )

    op.execute(sa.text("UPDATE excel_sales SET pii_cleaned = 1"))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("excel_sales", schema=None) as batch_op:
        batch_op.drop_column("pii_cleaned")
        batch_op.drop_column("pre_loyalty_selling_price")
        batch_op.drop_column("excel_synced")
        batch_op.drop_column("origin")

    with op.batch_alter_table("loyalty_point_ledger", schema=None) as batch_op:
        batch_op.drop_constraint("fk_loyalty_ledger_customer_discount_id", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_loyalty_point_ledger_customer_discount_id"))
        batch_op.drop_column("customer_discount_id")

    with op.batch_alter_table("transactions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_transactions_closed_at"))
        batch_op.drop_column("post_purchase_notified_at")
        batch_op.drop_column("close_reason")
        batch_op.drop_column("closed_at")
        batch_op.drop_column("window_expires_at")
        batch_op.drop_column("window_opened_at")
        batch_op.drop_column("window_mode")

    with op.batch_alter_table("customers", schema=None) as batch_op:
        batch_op.add_column(sa.Column("redemption_otp_code", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("redemption_rule_code", sa.String(length=64), nullable=True))

    op.drop_index("uq_customer_discounts_open", table_name="customer_discounts")
    with op.batch_alter_table("customer_discounts", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_customer_discounts_transaction_id"))
        batch_op.drop_index(batch_op.f("ix_customer_discounts_customer_id"))
        batch_op.drop_index(batch_op.f("ix_customer_discounts_id"))
    op.drop_table("customer_discounts")

    with op.batch_alter_table("whatsapp_processed_messages", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_whatsapp_processed_messages_received_at"))
    op.drop_table("whatsapp_processed_messages")
