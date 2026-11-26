import os
import yaml
from pathlib import Path
from pydantic_settings import BaseSettings

# Define base directory
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Read config.yaml
config_path = BASE_DIR / "src" / "config.yaml"
with open(config_path, "r") as f:
    yaml_config = yaml.safe_load(f)

# Logging
logging_config = yaml_config.get("logging", {})

# Auth
auth_config = yaml_config.get("auth", {})

# WhatsApp / CRM Onboarding (loaded from dedicated git-ignored src/whatsapp_config.yaml)
whatsapp_config_path = BASE_DIR / "src" / "whatsapp_config.yaml"
if whatsapp_config_path.exists():
    with open(whatsapp_config_path, "r") as f:
        _raw_wa = yaml.safe_load(f) or {}
    whatsapp_config = (
        _raw_wa.get("whatsapp", _raw_wa) if isinstance(_raw_wa, dict) else {}
    )
else:
    whatsapp_config = yaml_config.get("whatsapp", {})

# Loyalty / CRM Points & Discounts
loyalty_config = yaml_config.get("loyalty", {})
default_redemption_tiers = [
    {
        "code": "TIER_500_5EUR",
        "points_required": 500,
        "discount_type": "FIXED",
        "discount_value": 5.00,
        "label": "500 Punti → 5,00 € di sconto",
    },
    {
        "code": "TIER_1000_10PCT",
        "points_required": 1000,
        "discount_type": "PERCENTAGE",
        "discount_value": 10.0,
        "label": "1.000 Punti → 10% di sconto",
    },
]

class Settings(BaseSettings):
    PROJECT_NAME: str = yaml_config.get("project_name", "")
    
    # Server configuration
    API_HOST: str = yaml_config.get("api_host", "0.0.0.0")
    API_PORT: int = int(yaml_config.get("api_port", 8000))
    
    # Database
    SQLITE_URL: str = yaml_config.get("db_connection_string", "").replace("{BASE_DIR}", str(BASE_DIR))
    
    # Staging Storage
    EXCEL_FILE_PATH: str = yaml_config.get("excel_file_path", "").replace("{BASE_DIR}", str(BASE_DIR))
    EXCEL_POLLING_INTERVAL: int = int(yaml_config.get("excel_polling_interval", 60))
    EXCEL_CODE_COLUMN: str = str(yaml_config.get("excel_code_column", "N"))
    EXCEL_PHONE_COLUMN: str = str(yaml_config.get("excel_phone_column", "O"))
    EXCEL_STATUS_COLUMN: str = str(yaml_config.get("excel_status_column", "P"))
    EXCEL_OTP_COLUMN: str = str(yaml_config.get("excel_otp_column", "Q"))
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
    LOYALTY_REDEMPTION_TIERS: list = loyalty_config.get(
        "redemption_tiers", default_redemption_tiers
    )
    LOYALTY_POST_PURCHASE_DEBOUNCE_SECONDS: float = float(
        loyalty_config.get("post_purchase_debounce_seconds", 60.0)
    )
    
    class Config:
        env_file = ".env"

settings = Settings()
