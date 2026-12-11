"""
src/schemas/crm.py
------------------
Pydantic schemas for CRM customer onboarding, lifecycle, WhatsApp webhooks,
discount pre-activation, transactions, and loyalty point ledger operations.
"""
from datetime import date as dt_date, datetime as dt_datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from src.models.crm import (
    CustomerDiscountStatus,
    CustomerIdentificationStatus,
    CustomerStatus,
    LoyaltyLedgerReason,
    TransactionWindowMode,
)
from src.schemas.base import BaseSchema, BaseSchemaWithAudit
from src.schemas.excel_sales import ExcelSaleStatus


class CustomerOnboardingRequest(BaseModel):
    """Input payload for cashier-triggered WhatsApp onboarding."""

    phone_number: str = Field(..., min_length=1, description="Numero di cellulare del cliente")


class CustomerCreateInternal(BaseSchema):
    """Internal repository schema for creating a PENDING_ONBOARDING customer."""

    phone_number: str
    status: CustomerStatus = CustomerStatus.PENDING_ONBOARDING
    whatsapp_flow_token: str
    retention_expires_at: dt_datetime


class CustomerUpdateInternal(BaseSchema):
    """Internal repository schema for updating customer onboarding/lifecycle fields."""

    phone_number: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    birth_date: Optional[dt_date] = None
    address: Optional[str] = None
    status: Optional[CustomerStatus] = None
    terms_accepted_at: Optional[dt_datetime] = None
    consent_marketing: Optional[bool] = None
    consent_profiling: Optional[bool] = None
    consent_updated_at: Optional[dt_datetime] = None
    whatsapp_flow_token: Optional[str] = None
    last_purchase_date: Optional[dt_date] = None
    retention_expires_at: Optional[dt_datetime] = None


class CustomerOut(BaseSchemaWithAudit):
    """Full representation of a Customer record."""

    phone_number: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    birth_date: Optional[dt_date] = None
    address: Optional[str] = None
    status: CustomerStatus
    terms_accepted_at: Optional[dt_datetime] = None
    consent_marketing: bool = False
    consent_profiling: bool = False
    consent_updated_at: Optional[dt_datetime] = None
    whatsapp_flow_token: Optional[str] = None
    last_purchase_date: Optional[dt_date] = None
    retention_expires_at: Optional[dt_datetime] = None


class CustomerListItemOut(CustomerOut):
    """Customer summary item returned by GET /api/v1/customers."""

    points_balance: int = 0
    is_birthday_window_active: bool = False


class CustomerOnboardingResponse(BaseSchema):
    """Response returned by onboarding and resend endpoints."""

    customer: CustomerOut
    whatsapp_delivery: Dict[str, Any]
    is_resent: bool = False


class WhatsAppFlowCompletionPayload(BaseModel):
    """
    Payload submitted by the customer via WhatsApp Flow (or dev mock simulator)
    to complete onboarding and activate the CRM profile.
    Supports both a flat `address` field and split `address_street`, `address_zip`, `address_city` fields.
    """

    flow_token: Optional[str] = Field(
        None,
        description="Token univoco del Flow (opzionale per l'endpoint mock-complete-onboarding)",
    )
    phone_number: Optional[str] = Field(
        None,
        description="Numero di telefono del mittente estratto dall'envelope Meta WABA (fallback opzionale)",
    )
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    birth_date: dt_date
    address: str = Field(..., min_length=1, max_length=255)
    address_street: Optional[str] = None
    address_zip: Optional[str] = None
    address_city: Optional[str] = None
    terms_accepted: bool
    consent_marketing: bool = False
    consent_profiling: bool = False

    @model_validator(mode="before")
    @classmethod
    def _compose_address_from_split_fields(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        raw_addr = values.get("address")
        if not raw_addr or not str(raw_addr).strip():
            street = str(values.get("address_street") or "").strip()
            zip_code = str(values.get("address_zip") or "").strip()
            city = str(values.get("address_city") or "").strip()
            if street or zip_code or city:
                tail = f"{zip_code} {city}".strip()
                if street and tail:
                    values["address"] = f"{street}, {tail}"
                else:
                    values["address"] = street or tail
        return values


class LifecycleMaintenanceResult(BaseSchema):
    """Summary of automated 72h pending cleanup and 60-month retention expiration jobs."""

    purged_pending_count: int = 0
    expired_active_count: int = 0
    purged_messages_count: int = 0


# ---------------------------------------------------------------------------
# Loyalty Ledger, Customer Discounts, Transactions, and CRM Management Schemas
# ---------------------------------------------------------------------------


class CustomerDiscountOut(BaseSchemaWithAudit):
    """Representation of a pre-activated discount record in `customer_discounts`."""

    customer_id: str
    discount_rule_code: str
    display_text: str
    points_required: int
    status: CustomerDiscountStatus
    transaction_id: Optional[str] = None
    redeemed_at: Optional[dt_datetime] = None


class LoyaltyLedgerEntryOut(BaseSchema):
    """Immutable loyalty point ledger entry representation."""

    id: str
    customer_id: str
    transaction_id: Optional[str] = None
    customer_discount_id: Optional[str] = None
    points_delta: int
    reason: LoyaltyLedgerReason
    created_at: dt_datetime


class CustomerKpiOut(BaseSchema):
    """Calculated KPIs for a customer profile."""

    points_balance: int = 0
    total_spent: Decimal = Decimal("0.00")
    transactions_count: int = 0
    avg_ticket: Decimal = Decimal("0.00")


class TransactionItemIn(BaseModel):
    """Input representation of a single sale/return line within a Transaction."""

    id: Optional[str] = Field(
        None,
        description="ID di una riga ExcelSale esistente (opzionale in PATCH per aggiornare la riga)",
    )
    starting_price: Decimal = Field(..., description="Prezzo di listino (negativo per resi)")
    selling_price: Decimal = Field(..., description="Prezzo di vendita (negativo per resi)")
    excel_file_column: int = Field(..., ge=0, le=7, description="Indice colonna categoria 0..7 (Col B..I)")
    is_exchange: bool = False
    article_id: Optional[str] = None
    raw_article_code: Optional[str] = None

    @model_validator(mode="after")
    def infer_exchange_from_negative_price(self) -> "TransactionItemIn":
        if self.selling_price < Decimal("0") or self.starting_price < Decimal("0"):
            self.is_exchange = True
            self.selling_price = -abs(self.selling_price)
            self.starting_price = -abs(self.starting_price)
        return self


class TransactionSaleLineOut(BaseSchemaWithAudit):
    """Enriched representation of an ExcelSale line belonging to a Transaction."""

    date: dt_date
    excel_row_index: Optional[int] = None
    excel_file_column: Optional[int] = None
    status: ExcelSaleStatus
    starting_price: Optional[Decimal] = None
    selling_price: Optional[Decimal] = None
    pre_loyalty_selling_price: Optional[Decimal] = None
    is_exchange: bool = False
    raw_article_code: Optional[str] = None
    article_id: Optional[str] = None
    transaction_id: Optional[str] = None
    manual_review: bool = False

    # Enriched PIM metadata when article_id is reconciled
    article_name: Optional[str] = None
    brand_name: Optional[str] = None
    category_name: Optional[str] = None
    photo_url: Optional[str] = None


class TransactionOut(BaseSchemaWithAudit):
    """Full representation of a Transaction with economic aggregates, window status, sale lines, and ledger entries."""

    date: dt_date
    customer_id: Optional[str] = None
    loyalty_discount_amount: Decimal = Decimal("0.00")
    discount_rule_code: Optional[str] = None
    discount_display_text: Optional[str] = None
    identification_status: CustomerIdentificationStatus = (
        CustomerIdentificationStatus.IDENTIFICATION_CONFIRMED
    )

    # Redemption window state
    window_mode: TransactionWindowMode = TransactionWindowMode.AUTO_TIMER
    window_open: bool = False
    window_opened_at: Optional[dt_datetime] = None
    window_expires_at: Optional[dt_datetime] = None
    closed_at: Optional[dt_datetime] = None
    close_reason: Optional[str] = None

    # Economic aggregates (Approach 1)
    net_list_total: Decimal = Decimal("0.00")
    net_payable: Decimal = Decimal("0.00")
    base_cash_discount: Decimal = Decimal("0.00")

    # Loyalty points summary for this transaction
    points_earned_total: int = 0
    points_redeemed_total: int = 0
    points_net_delta: int = 0

    items: List[TransactionSaleLineOut] = Field(default_factory=list)
    ledger_entries: List[LoyaltyLedgerEntryOut] = Field(default_factory=list)


class TransactionCreateRequest(BaseModel):
    """Payload for POST /api/v1/transactions. Operators cannot pass discount_rule_code."""

    model_config = ConfigDict(extra="forbid")

    date: Optional[dt_date] = None
    customer_id: Optional[str] = None
    items: List[TransactionItemIn] = Field(..., min_length=1)


class TransactionUpdateRequest(BaseModel):
    """Payload for PATCH /api/v1/transactions/{transaction_id}. Operators cannot pass discount_rule_code."""

    model_config = ConfigDict(extra="forbid")

    date: Optional[dt_date] = None
    customer_id: Optional[str] = None
    items: Optional[List[TransactionItemIn]] = None


class TransactionFromExcelSalesRequest(BaseModel):
    """Payload for POST /api/v1/transactions/from-excel-sales. Operators cannot pass discount_rule_code."""

    model_config = ConfigDict(extra="forbid")

    excel_sale_ids: List[str] = Field(..., min_length=1)
    customer_id: Optional[str] = None


class TransactionUnlinkCustomerResponse(BaseSchema):
    """Response returned when unlinking a customer from an open transaction and splitting its rows."""

    status: str = "ok"
    previous_customer_id: Optional[str] = None
    detached_sale_ids: List[str] = Field(default_factory=list)


class CustomerDetailOut(CustomerOut):
    """Full customer profile returned by GET /api/v1/customers/{customer_id}."""

    points_balance: int = 0
    is_birthday_window_active: bool = False
    can_hard_delete: bool = False
    hard_delete_block_reason: Optional[str] = None
    kpi: CustomerKpiOut = Field(default_factory=CustomerKpiOut)
    discounts: List[CustomerDiscountOut] = Field(default_factory=list)
    transactions: List[TransactionOut] = Field(default_factory=list)
    loyalty_ledger: List[LoyaltyLedgerEntryOut] = Field(default_factory=list)


class CustomerHardDeleteResponse(BaseSchema):
    """Response returned by DELETE /api/v1/customers/{customer_id}."""

    status: str = "ok"
    deleted_customer_id: str


class CustomerPatchRequest(BaseModel):
    """Payload for PATCH /api/v1/customers/{customer_id}."""

    first_name: Optional[str] = Field(None, min_length=1, max_length=100)
    last_name: Optional[str] = Field(None, min_length=1, max_length=100)
    birth_date: Optional[dt_date] = None
    address: Optional[str] = Field(None, min_length=1, max_length=255)
    phone_number: Optional[str] = Field(None, min_length=1)
    consent_marketing: Optional[bool] = None
    consent_profiling: Optional[bool] = None


class CustomerPointsAdjustmentRequest(BaseModel):
    """Payload for POST /api/v1/customers/{customer_id}/points-adjustment."""

    points_delta: int = Field(..., description="Variazione algebrica intera dei punti (+ / -)")
    send_notification: bool = Field(
        False,
        description="Se True, invia notifica WhatsApp al cliente (solo se in stato ACTIVE)",
    )


class CustomerMergeRequest(BaseModel):
    """Payload for POST /api/v1/customers/merge."""

    source_customer_id: str = Field(..., min_length=1)
    target_customer_id: str = Field(..., min_length=1)


class MockWhatsAppTapRequest(BaseModel):
    """Payload for simulating a customer button tap in Mock WABA mode."""

    button_payload: str = Field(
        ...,
        validation_alias=AliasChoices("button_payload", "payload"),
        min_length=1,
        max_length=256,
        description="Payload del bottone WhatsApp (es. 'SHOW_DISCOUNTS' o 'DISC:TIER_500_5PCT')",
    )

    @property
    def payload(self) -> str:
        return self.button_payload


class MockWhatsAppTapResponse(BaseSchema):
    """Response returned by POST /api/v1/customers/{customer_id}/mock-whatsapp-tap."""

    status: str = "ok"
    event_type: str
    action: Optional[str] = None
    template_sent: Optional[str] = None
    customer_id: Optional[str] = None
    transaction_id: Optional[str] = None
    whatsapp_delivery: Optional[Dict[str, Any]] = None


class WebhookAckResponse(BaseSchema):
    """Standard 200 OK acknowledgement returned to Meta WhatsApp Webhook."""

    status: str = "ok"
    processed_events: int = 0
    duplicate_events: int = 0
    statuses_count: int = 0
    detail: Optional[str] = None
