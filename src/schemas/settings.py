"""
src/schemas/settings.py
-----------------------
Pydantic schemas for the Settings management endpoints (System/AI Admin settings
and Cash Register Excel settings shared with 'cassa' operators).
"""
import re
from typing import List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

_EXCEL_COL_RE = re.compile(r"^[A-Za-z]{1,2}$")
_TIER_CODE_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def normalize_excel_column_letter(value: str, field_label: str) -> str:
    cleaned = (value or "").strip().upper()
    if not _EXCEL_COL_RE.match(cleaned):
        raise ValueError(
            f"Il campo '{field_label}' deve essere una lettera di colonna Excel valida (es. N, O, P)."
        )
    return cleaned


class SettingsResponse(BaseModel):
    db_connection_string: str
    excel_file_path: str
    excel_code_column: str
    excel_phone_column: str = "O"
    excel_status_column: str = "P"
    excel_start_row: int = 2
    api_key: str
    codes_deduction_agent_model: str


class SettingsUpdateRequest(BaseModel):
    db_connection_string: str = Field(..., min_length=1, description="Database connection string")
    excel_file_path: Optional[str] = Field(None, min_length=1, description="Sales Excel file path")
    excel_code_column: Optional[str] = Field(None, min_length=1, description="Barcode column letter in Excel")
    excel_phone_column: Optional[str] = Field(None, min_length=1, description="Customer phone column letter in Excel")
    excel_status_column: Optional[str] = Field(None, min_length=1, description="Customer info/status column letter in Excel")
    excel_start_row: Optional[int] = Field(None, ge=1, le=698, description="First Excel data row index (1-based)")
    api_key: str = Field(..., min_length=1, description="Gemini API Key / Password")
    codes_deduction_agent_model: str = Field(..., min_length=1, description="Gemini model name")


class ExcelSettingsResponse(BaseModel):
    excel_file_path: str
    excel_code_column: str
    excel_phone_column: str
    excel_status_column: str
    excel_start_row: int = 2


class ExcelSettingsUpdateRequest(BaseModel):
    excel_file_path: str = Field(..., min_length=1, description="Sales Excel file path")
    excel_code_column: str = Field(..., min_length=1, description="Article/barcode column letter in Excel")
    excel_phone_column: str = Field(..., min_length=1, description="Customer phone column letter in Excel")
    excel_status_column: str = Field(..., min_length=1, description="Customer info/status column letter in Excel")
    excel_start_row: Optional[int] = Field(None, ge=1, le=698, description="First Excel data row index (1-based)")

    @model_validator(mode="after")
    def validate_columns(self) -> "ExcelSettingsUpdateRequest":
        self.excel_file_path = self.excel_file_path.strip()
        if not self.excel_file_path:
            raise ValueError("Il percorso del file Excel non può essere vuoto.")

        self.excel_code_column = normalize_excel_column_letter(
            self.excel_code_column, "Colonna codice articolo"
        )
        self.excel_phone_column = normalize_excel_column_letter(
            self.excel_phone_column, "Colonna numero di telefono"
        )
        self.excel_status_column = normalize_excel_column_letter(
            self.excel_status_column, "Colonna info cliente"
        )

        cols = [
            self.excel_code_column,
            self.excel_phone_column,
            self.excel_status_column,
        ]
        if len(set(cols)) != len(cols):
            raise ValueError(
                "Le colonne per codice articolo, telefono e info cliente devono essere tutte distinte tra loro."
            )
        return self


class LoyaltyRedemptionTierSchema(BaseModel):
    code: str = Field(..., min_length=1, max_length=64, description="Codice univoco soglia (es. TIER_500_5PCT)")
    points_required: int = Field(..., ge=1, description="Punti richiesti per sbloccare la soglia")
    discount_type: Literal["PERCENTAGE", "FIXED"] = Field("PERCENTAGE", description="Tipo sconto")
    discount_value: float = Field(..., gt=0, description="Valore sconto (% o €)")
    max_discount_amount: Optional[float] = Field(None, gt=0, description="Cap massimo € (opzionale)")
    button_label: str = Field("", max_length=20, description="Etichetta bottone Quick Reply WhatsApp (max 20 car.)")
    display_text: str = Field("", max_length=120, description="Descrizione leggibile dello sconto")
    active: bool = Field(True, description="Se la soglia è attiva")
    stackable: bool = Field(
        True,
        description="Se True, lo sconto è cumulabile con altri sconti applicati in cassa; se False, applica la regola del miglior prezzo",
    )

    @model_validator(mode="after")
    def validate_tier(self) -> "LoyaltyRedemptionTierSchema":
        self.code = self.code.strip().upper()
        if not self.code or not _TIER_CODE_RE.match(self.code):
            raise ValueError(
                f"Il codice soglia '{self.code}' può contenere solo lettere, numeri, '_' e '-'."
            )
        if self.discount_type == "PERCENTAGE" and self.discount_value > 100:
            raise ValueError(
                f"La percentuale di sconto per '{self.code}' non può superare 100%."
            )
        self.button_label = (self.button_label or "").strip()
        if not self.button_label:
            if self.discount_type == "PERCENTAGE":
                val_str = f"{self.discount_value:g}%"
                self.button_label = f"Sconto {val_str}"[:20]
            else:
                val_str = f"{self.discount_value:g}€"
                self.button_label = f"Sconto {val_str}"[:20]
        if len(self.button_label) > 20:
            raise ValueError(
                f"L'etichetta bottone WhatsApp per '{self.code}' non può superare i 20 caratteri."
            )
        self.display_text = (self.display_text or "").strip() or self.button_label
        return self


class LoyaltySettingsResponse(BaseModel):
    earning_euro_per_point: float = 1.0
    birthday_multiplier: int = 2
    birthday_window_days: int = 3
    max_discount_buttons: int = 3
    redemption_window_seconds: int = 90
    pending_confirmation_timeout_seconds: int = 90
    manual_window_max_minutes: int = 30
    redemption_tiers: List[LoyaltyRedemptionTierSchema] = Field(default_factory=list)


class LoyaltySettingsUpdateRequest(BaseModel):
    earning_euro_per_point: float = Field(..., gt=0, description="Euro spesi per 1 punto")
    birthday_multiplier: int = Field(..., ge=1, le=10, description="Moltiplicatore punti compleanno")
    birthday_window_days: int = Field(..., ge=0, le=30, description="Giorni finestra compleanno (+/-)")
    max_discount_buttons: int = Field(..., ge=1, le=3, description="Numero massimo pulsanti Quick Reply (1..3)")
    redemption_window_seconds: int = Field(..., ge=10, le=3600, description="Durata finestra automatica Excel (secondi)")
    pending_confirmation_timeout_seconds: int = Field(..., ge=10, le=3600, description="Timeout conferma identificazione Excel (secondi)")
    manual_window_max_minutes: int = Field(..., ge=1, le=240, description="TTL massimo finestra manuale UI (minuti)")
    redemption_tiers: List[LoyaltyRedemptionTierSchema] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_codes(self) -> "LoyaltySettingsUpdateRequest":
        seen = set()
        for tier in self.redemption_tiers:
            if tier.code in seen:
                raise ValueError(f"Codice soglia duplicato: '{tier.code}'.")
            seen.add(tier.code)
        return self
