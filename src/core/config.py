import os
import yaml
from pathlib import Path
from typing import Any, Dict, List
from pydantic_settings import BaseSettings

from src.core.whatsapp_templates import load_templates

# Define base directory
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Read config.yaml
config_path = BASE_DIR / "src" / "config.yaml"
with open(config_path, "r", encoding="utf-8") as f:
    yaml_config = yaml.safe_load(f) or {}

# Validate central WhatsApp templates catalog at startup
load_templates()

# Logging
logging_config = yaml_config.get("logging", {})

# Auth
auth_config = yaml_config.get("auth", {})

# WhatsApp / CRM Onboarding (loaded from dedicated git-ignored src/whatsapp_config.yaml)
whatsapp_config_path = BASE_DIR / "src" / "whatsapp_config.yaml"
if whatsapp_config_path.exists():
    with open(whatsapp_config_path, "r", encoding="utf-8") as f:
        _raw_wa = yaml.safe_load(f) or {}
    whatsapp_config = (
        _raw_wa.get("whatsapp", _raw_wa) if isinstance(_raw_wa, dict) else {}
    )
else:
    whatsapp_config = yaml_config.get("whatsapp", {})

# Loyalty / CRM Points & Discounts
loyalty_config = yaml_config.get("loyalty", {})

# Legal / GDPR Public Policies Config
legal_config = yaml_config.get("legal", {}) or {}
default_redemption_tiers: List[Dict[str, Any]] = [
    {
        "code": "TIER_500_5PCT",
        "points_required": 500,
        "discount_type": "PERCENTAGE",
        "discount_value": 5.0,
        "max_discount_amount": 25.00,
        "button_label": "Sconto 5% max 25€",
        "display_text": "Sconto 5% (fino a 25 €)",
        "active": True,
        "stackable": True,
    },
    {
        "code": "TIER_1000_10PCT",
        "points_required": 1000,
        "discount_type": "PERCENTAGE",
        "discount_value": 10.0,
        "max_discount_amount": 50.00,
        "button_label": "Sconto 10% max 50€",
        "display_text": "Sconto 10% (fino a 50 €)",
        "active": True,
        "stackable": True,
    },
]


def validate_loyalty_tiers(tiers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Validates configured loyalty tiers:
    - Active tiers support PERCENTAGE (0 < val <= 100, optional positive max_discount_amount cap)
      or FIXED (val > 0), with positive points_required, unique code, and a WhatsApp Quick Reply
      button_label <= 20 chars.
    - Inactive legacy tiers (`active: False`) are preserved for reading historical transactions.
    """
    if not isinstance(tiers, list):
        raise ValueError("loyalty.redemption_tiers deve essere una lista di soglie.")

    seen_codes: set[str] = set()
    normalized: List[Dict[str, Any]] = []

    for raw_tier in tiers:
        if not isinstance(raw_tier, dict):
            raise ValueError("Ogni elemento di loyalty.redemption_tiers deve essere un dizionario.")
        tier = dict(raw_tier)
        code = str(tier.get("code") or "").strip()
        if not code:
            raise ValueError("Ogni soglia sconto deve avere un 'code' non vuoto.")
        if code in seen_codes:
            raise ValueError(f"Codice soglia sconto duplicato in configurazione: '{code}'.")
        seen_codes.add(code)

        is_active = bool(tier.get("active", True))
        tier["active"] = is_active
        tier["stackable"] = bool(tier.get("stackable", True))
        pts = int(tier.get("points_required") or 0)
        if pts <= 0:
            raise ValueError(f"points_required deve essere > 0 per la soglia '{code}'.")
        tier["points_required"] = pts

        if is_active:
            dtype = str(tier.get("discount_type") or "PERCENTAGE").strip().upper()
            if dtype not in ("PERCENTAGE", "FIXED"):
                raise ValueError(
                    f"La soglia attiva '{code}' usa discount_type='{dtype}' non supportato (ammessi: PERCENTAGE, FIXED)."
                )
            dval = float(tier.get("discount_value") or 0.0)
            if dtype == "PERCENTAGE":
                if not (0.0 < dval <= 100.0):
                    raise ValueError(
                        f"discount_value per '{code}' deve essere compreso tra 0 e 100."
                    )
            else:
                if dval <= 0.0:
                    raise ValueError(
                        f"discount_value per '{code}' deve essere > 0."
                    )
            max_cap = tier.get("max_discount_amount")
            if max_cap is not None and str(max_cap).strip() != "":
                cap_num = float(max_cap)
                if cap_num <= 0.0:
                    raise ValueError(
                        f"max_discount_amount per '{code}' deve essere > 0 oppure vuoto (nessun limite)."
                    )
                tier["max_discount_amount"] = cap_num
            else:
                tier.pop("max_discount_amount", None)

            btn_label = str(tier.get("button_label") or tier.get("label") or "").strip()
            if not btn_label:
                btn_label = (f"Sconto {dval:g}%" if dtype == "PERCENTAGE" else f"Sconto {dval:g}€")[:20]
            if len(btn_label) > 20:
                raise ValueError(
                    f"button_label per la soglia '{code}' ('{btn_label}') deve avere tra 1 e 20 caratteri per WhatsApp Quick Reply."
                )
            disp_text = str(tier.get("display_text") or tier.get("label") or btn_label).strip()
            tier["discount_type"] = dtype
            tier["discount_value"] = dval
            tier["button_label"] = btn_label
            tier["display_text"] = disp_text
        else:
            disp_text = str(
                tier.get("display_text") or tier.get("label") or code
            ).strip()
            tier["display_text"] = disp_text

        normalized.append(tier)

    return normalized


class Settings(BaseSettings):
    PROJECT_NAME: str = yaml_config.get("project_name", "")

    # Server configuration
    API_HOST: str = yaml_config.get("api_host", "0.0.0.0")
    API_PORT: int = int(yaml_config.get("api_port", 8000))

    # Database
    SQLITE_URL: str = yaml_config.get("db_connection_string", "").replace("{BASE_DIR}", str(BASE_DIR))

    # Staging & Excel Synchronization Storage
    EXCEL_FILE_PATH: str = yaml_config.get("excel_file_path", "").replace("{BASE_DIR}", str(BASE_DIR))
    EXCEL_POLLING_INTERVAL: int = int(yaml_config.get("excel_polling_interval", 5))
    EXCEL_ACTIVE_POLLING_INTERVAL: float = float(
        yaml_config.get("excel_active_polling_interval", 1.0)
    )
    EXCEL_CODE_COLUMN: str = str(yaml_config.get("excel_code_column", "N"))
    EXCEL_PHONE_COLUMN: str = str(yaml_config.get("excel_phone_column", "O"))
    EXCEL_STATUS_COLUMN: str = str(yaml_config.get("excel_status_column", "P"))
    EXCEL_START_ROW: int = int(yaml_config.get("excel_start_row", 2))
    EXCEL_RETENTION_DAYS: int = int(yaml_config.get("excel_retention_days", 30))

    # Logging Config
    LOGS_DIR: str = logging_config.get("logs_dir", "data/logs/execution").replace("{BASE_DIR}", str(BASE_DIR))
    LOGGING_LEVEL: str = logging_config.get("logging_level", "STANDARD").upper()
    SAVING_INTERVAL: int = int(logging_config.get("saving_interval", 24))

    # Auth Config
    AUTH_BOOTSTRAP_ADMIN_PASSWORD: str = str(auth_config.get("bootstrap_admin_password", "admin"))
    AUTH_JWT_SECRET: str = str(auth_config.get("jwt_secret", ""))
    AUTH_TOKEN_TTL_DAYS: int = int(auth_config.get("token_ttl_days", 90))
    AUTH_COOKIE_NAME: str = str(auth_config.get("cookie_name", "ltdb_token"))
    AUTH_COOKIE_SECURE: bool = bool(auth_config.get("cookie_secure", False))
    AUTH_MIN_PASSWORD_LENGTH: int = int(auth_config.get("min_password_length", 4))

    # WhatsApp / CRM Onboarding Config
    WHATSAPP_PROVIDER: str = str(whatsapp_config.get("provider", "mock")).lower()
    WHATSAPP_WEBHOOK_SECRET: str = str(
        whatsapp_config.get("webhook_secret", "ltdb_mock_webhook_secret_key_2026")
    )
    WHATSAPP_VERIFY_TOKEN: str = str(
        whatsapp_config.get("verify_token", "ltdb_mock_verify_token_2026")
    )
    WHATSAPP_PHONE_NUMBER_ID: str = str(whatsapp_config.get("phone_number_id", ""))
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = str(whatsapp_config.get("business_account_id", ""))
    WHATSAPP_ACCESS_TOKEN: str = str(whatsapp_config.get("access_token", ""))
    WHATSAPP_API_BASE_URL: str = str(
        whatsapp_config.get("api_base_url", "https://graph.facebook.com")
    )
    WHATSAPP_API_VERSION: str = str(whatsapp_config.get("api_version", "v21.0"))
    WHATSAPP_DEFAULT_COUNTRY_PREFIX: str = str(whatsapp_config.get("default_country_prefix", "39"))
    WHATSAPP_ONBOARDING_TEMPLATE_NAME: str = str(
        whatsapp_config.get("onboarding_template_name", "onboarding_flow")
    )
    WHATSAPP_ONBOARDING_TEMPLATE_LANGUAGE: str = str(
        whatsapp_config.get("onboarding_template_language", "it")
    )
    WHATSAPP_ONBOARDING_TTL_HOURS: int = int(whatsapp_config.get("onboarding_ttl_hours", 72))
    WHATSAPP_RETENTION_MONTHS: int = int(whatsapp_config.get("retention_months", 60))

    # Loyalty Config
    LOYALTY_EARNING_EURO_PER_POINT: float = float(
        loyalty_config.get("earning_euro_per_point", 1.0)
    )
    LOYALTY_BIRTHDAY_MULTIPLIER: int = int(loyalty_config.get("birthday_multiplier", 2))
    LOYALTY_BIRTHDAY_WINDOW_DAYS: int = int(loyalty_config.get("birthday_window_days", 3))
    LOYALTY_MAX_DISCOUNT_BUTTONS: int = int(loyalty_config.get("max_discount_buttons", 3))
    LOYALTY_REDEMPTION_WINDOW_SECONDS: float = float(
        loyalty_config.get(
            "redemption_window_seconds",
            loyalty_config.get("post_purchase_debounce_seconds", 90.0),
        )
    )
    LOYALTY_PENDING_CONFIRMATION_TIMEOUT_SECONDS: float = float(
        loyalty_config.get("pending_confirmation_timeout_seconds", 90.0)
    )
    LOYALTY_MANUAL_WINDOW_MAX_MINUTES: int = int(
        loyalty_config.get("manual_window_max_minutes", 30)
    )
    LOYALTY_REDEMPTION_TIERS: list = validate_loyalty_tiers(
        loyalty_config.get("redemption_tiers", default_redemption_tiers)
    )

    # Legal / GDPR Public Information Config
    LEGAL_BUSINESS_NAME: str = str(legal_config.get("business_name", "La Triestina") or "La Triestina")
    LEGAL_ENTITY_NAME: str = str(legal_config.get("legal_entity_name", "La Triestina") or "La Triestina")
    LEGAL_VAT_NUMBER: str = str(legal_config.get("vat_number", "") or "")
    LEGAL_REGISTERED_ADDRESS: str = str(legal_config.get("registered_address", "") or "")
    LEGAL_STORE_ADDRESS: str = str(legal_config.get("store_address", "") or "")
    LEGAL_PRIVACY_EMAIL: str = str(legal_config.get("privacy_email", "") or "")
    LEGAL_PEC_EMAIL: str = str(legal_config.get("pec_email", "") or "")
    LEGAL_SUPPORT_PHONE: str = str(legal_config.get("support_phone", "") or "")
    LEGAL_WEBSITE_URL: str = str(legal_config.get("website_url", "") or "")
    LEGAL_LAST_UPDATED: str = str(legal_config.get("last_updated", "2026-12-04") or "2026-12-04")

    class Config:
        env_file = ".env"


settings = Settings()
