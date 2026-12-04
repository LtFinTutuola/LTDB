from datetime import date, datetime, date as dt_date
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field
from enum import Enum


class ExcelSaleStatus(str, Enum):
    ORPHAN = "ORPHAN"
    RECONCILED = "RECONCILED"
    UNPROCESSABLE = "UNPROCESSABLE"


class ExcelSaleBase(BaseModel):
    date: date
    excel_row_index: Optional[int] = None
    excel_file_column: Optional[int] = None
    status: ExcelSaleStatus = ExcelSaleStatus.ORPHAN
    starting_price: Optional[float] = None
    selling_price: Optional[float] = None
    is_exchange: bool = False
    raw_article_code: Optional[str] = None
    article_id: Optional[str] = None


class ExcelSaleCreate(ExcelSaleBase):
    pass


class ExcelSaleUpdate(BaseModel):
    status: Optional[ExcelSaleStatus] = None
    article_id: Optional[str] = None


class ExcelSaleUpdateRequest(BaseModel):
    """Payload for editing an existing sale row from the LTDB Sales page UI."""
    starting_price: Optional[float] = None
    selling_price: float
    excel_file_column: int = Field(..., ge=0, le=7)
    is_exchange: Optional[bool] = None
    raw_article_code: Optional[str] = None


class ExcelSaleResponse(ExcelSaleBase):
    id: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ExcelSaleListItem(BaseModel):
    id: str
    date: str
    excel_row_index: Optional[int] = None
    excel_file_column: Optional[int] = None
    status: ExcelSaleStatus
    starting_price: Optional[float] = None
    selling_price: Optional[float] = None
    is_exchange: bool = False
    raw_article_code: Optional[str] = None
    article_name: Optional[str] = None
    photo_url: Optional[str] = None


class ColumnAggregation(BaseModel):
    col_index: int
    total_revenue: float
    total_list_price: float = 0.0
    discount: float = 0.0
    total_sales: int
    avg_price: float


class MetricComparison(BaseModel):
    today: float
    dow_avg: float
    dow_diff: float
    general_avg: float
    general_diff: float
    is_constant: bool = False


class PnLSummary(BaseModel):
    total_list_price: MetricComparison
    discount: MetricComparison
    net_discounted: MetricComparison
    vat_amount: MetricComparison
    net_no_vat: MetricComparison
    cost_of_goods: MetricComparison
    gross_margin: MetricComparison
    sg_media_giorno: MetricComparison
    costo_lavoro: MetricComparison
    residuo: MetricComparison
    imposizione_mutuo: MetricComparison
    net_margin: MetricComparison


class AggregationsResponse(BaseModel):
    columns: list[ColumnAggregation]
    pl_column: ColumnAggregation
    pnl_summary: PnLSummary
    target_date_dow: int = 0


class SaleDetailResponse(BaseModel):
    article_name: str
    photo_url: Optional[str] = None
    inventory: int
    blueprint_id: str
    colors: list[str]
    is_exchange: bool


class ExcelAgentConfigData(BaseModel):
    excel_file_path: str
    excel_code_column: str
    excel_phone_column: str = "O"
    excel_status_column: str = "P"
    start_row: int
    excel_polling_interval: int
    active_transaction_polling_interval: float = 1.0
    retention_days: int


class ExcelAgentConfigResponse(BaseModel):
    status: str = "success"
    data: ExcelAgentConfigData


class ExcelRowPushItem(BaseModel):
    excel_row_index: int
    excel_file_column: Optional[int] = None
    starting_price: Optional[float] = None
    selling_price: Optional[float] = None
    is_exchange: bool = False
    raw_article_code: Optional[str] = None
    is_unprocessable: bool = False
    phone_number: Optional[str] = None


class FullStateRow(BaseModel):
    excel_row_index: int
    excel_file_column: Optional[int] = None
    starting_price: Optional[float] = None
    selling_price: Optional[float] = None
    is_exchange: bool = False
    raw_article_code: Optional[str] = None
    col_o_phone: str = ""
    col_p_status: str = ""
    col_p_action_hint: str = ""
    status_style: Optional[str] = None
    is_discounted: bool = False
    identification_pending: bool = False
    close_on_save: bool = False


class FullState(BaseModel):
    date: str
    state_hash: str
    rows: list[FullStateRow] = []


class ExcelAgentStatusPayload(BaseModel):
    configured_file: Optional[str] = None
    monitored_file: Optional[str] = None
    file_readable: bool = False
    last_sync_at: Optional[str] = None
    applied_state_hash: Optional[str] = None


class ExcelPushBatchRequest(BaseModel):
    date: Optional[dt_date] = None
    rows: list[ExcelRowPushItem] = []
    agent_status: Optional[ExcelAgentStatusPayload] = None


class ExcelPushBatchResponse(BaseModel):
    status: str
    message: str
    confirmed_row_indexes: list[int]
    inserted_ids: list[str] = []
    full_state: Optional[FullState] = None
    agent_commands: list[dict[str, Any]] = []
    has_active_transaction: bool = False
