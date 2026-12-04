"""
src/services/legal_service.py
-----------------------------
Dedicated service for public GDPR & Meta WhatsApp Business legal documents:
- Privacy Policy (Art. 13 & 14 Reg. UE 2016/679 - GDPR)
- User Data Deletion Instructions (Art. 17 GDPR / Meta User Data Deletion)
- Terms of Service (Programma Fedeltà e Canale WhatsApp Business)

Centralizes Data Controller metadata, live retention & loyalty rules from `settings`,
and structured template context assembly so every public legal page stays accurate and
aligned with the actual technical processing performed by the application.
"""
from datetime import date, datetime
from typing import Any, Dict, List

from src.core.config import settings

PRIVACY_POLICY_PATH = "/legal/privacy-policy"
DATA_DELETION_PATH = "/legal/data-deletion"
TERMS_OF_SERVICE_PATH = "/legal/terms-of-service"

LEGAL_ROUTES: Dict[str, str] = {
    "privacy_policy": PRIVACY_POLICY_PATH,
    "data_deletion": DATA_DELETION_PATH,
    "terms_of_service": TERMS_OF_SERVICE_PATH,
}

WAMID_DEDUPLICATION_RETENTION_DAYS = 7
FISCAL_RETENTION_YEARS = 10
GDPR_RESPONSE_DEADLINE_DAYS = 30
MINIMUM_AGE_YEARS = 18

_ITALIAN_MONTHS = (
    "gennaio",
    "febbraio",
    "marzo",
    "aprile",
    "maggio",
    "giugno",
    "luglio",
    "agosto",
    "settembre",
    "ottobre",
    "novembre",
    "dicembre",
)


def format_italian_date(raw_date: str) -> str:
    """Formats an ISO date string (YYYY-MM-DD) into readable Italian (e.g. '4 dicembre 2026')."""
    text = (raw_date or "").strip()
    if not text:
        today = date.today()
        return f"{today.day} {_ITALIAN_MONTHS[today.month - 1]} {today.year}"
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
        return f"{parsed.day} {_ITALIAN_MONTHS[parsed.month - 1]} {parsed.year}"
    except ValueError:
        return text


def format_euro_it(amount: float) -> str:
    """Formats a numeric Euro amount using Italian decimal notation (e.g. '25,00 €')."""
    return f"{float(amount):.2f}".replace(".", ",") + " €"


def format_number_it(value: float) -> str:
    """Formats a numeric value cleanly in Italian (strips trailing .00 for integers)."""
    num = float(value)
    if num.is_integer():
        return str(int(num))
    return f"{num:.2f}".replace(".", ",").rstrip("0").rstrip(",")


def get_legal_controller_info() -> Dict[str, Any]:
    """Returns normalized Data Controller identity and contact metadata from settings."""
    business_name = (settings.LEGAL_BUSINESS_NAME or "La Triestina").strip()
    entity_name = (settings.LEGAL_ENTITY_NAME or business_name).strip()
    vat_number = (settings.LEGAL_VAT_NUMBER or "").strip()
    registered_address = (settings.LEGAL_REGISTERED_ADDRESS or "").strip()
    store_address = (settings.LEGAL_STORE_ADDRESS or registered_address).strip()
    privacy_email = (settings.LEGAL_PRIVACY_EMAIL or "").strip()
    pec_email = (settings.LEGAL_PEC_EMAIL or "").strip()
    support_phone = (settings.LEGAL_SUPPORT_PHONE or "").strip()
    website_url = (settings.LEGAL_WEBSITE_URL or "").strip()
    last_updated_iso = (settings.LEGAL_LAST_UPDATED or "2026-12-04").strip()

    return {
        "business_name": business_name,
        "legal_entity_name": entity_name,
        "vat_number": vat_number,
        "registered_address": registered_address,
        "store_address": store_address,
        "privacy_email": privacy_email,
        "pec_email": pec_email,
        "support_phone": support_phone,
        "website_url": website_url,
        "last_updated_iso": last_updated_iso,
        "last_updated_display": format_italian_date(last_updated_iso),
    }


def _format_active_redemption_tiers() -> List[Dict[str, Any]]:
    """Extracts and formats active loyalty redemption tiers sorted by points_required."""
    raw_tiers = settings.LOYALTY_REDEMPTION_TIERS or []
    formatted: List[Dict[str, Any]] = []

    for tier in raw_tiers:
        if not isinstance(tier, dict) or tier.get("active", True) is False:
            continue

        points_required = int(tier.get("points_required") or 0)
        discount_type = str(tier.get("discount_type") or "PERCENTAGE").strip().upper()
        discount_value = float(tier.get("discount_value") or 0.0)
        max_cap = tier.get("max_discount_amount")
        display_text = str(tier.get("display_text") or tier.get("button_label") or "").strip()

        if discount_type == "PERCENTAGE":
            benefit_summary = f"Sconto del {format_number_it(discount_value)}%"
            cap_summary = (
                f"Fino a {format_euro_it(float(max_cap))}"
                if max_cap is not None and str(max_cap).strip() != ""
                else "Nessun massimale"
            )
        else:
            benefit_summary = f"Sconto fisso di {format_euro_it(discount_value)}"
            cap_summary = "Importo fisso"

        formatted.append(
            {
                "code": str(tier.get("code") or ""),
                "points_required": points_required,
                "discount_type": discount_type,
                "discount_value": discount_value,
                "max_discount_amount": float(max_cap) if max_cap is not None and str(max_cap).strip() != "" else None,
                "display_text": display_text or benefit_summary,
                "benefit_summary": benefit_summary,
                "cap_summary": cap_summary,
            }
        )

    formatted.sort(key=lambda t: (t["points_required"], t["code"]))
    return formatted


def get_loyalty_program_summary() -> Dict[str, Any]:
    """
    Returns live operational parameters of the Loyalty Program and GDPR retention jobs
    directly synchronized with application `settings`.
    """
    retention_months = int(settings.WHATSAPP_RETENTION_MONTHS or 60)
    retention_years = retention_months // 12 if retention_months % 12 == 0 else None
    earning_euro = float(settings.LOYALTY_EARNING_EURO_PER_POINT or 1.0)

    return {
        "onboarding_ttl_hours": int(settings.WHATSAPP_ONBOARDING_TTL_HOURS or 72),
        "retention_months": retention_months,
        "retention_years": retention_years,
        "excel_retention_days": int(settings.EXCEL_RETENTION_DAYS or 30),
        "wamid_dedup_days": WAMID_DEDUPLICATION_RETENTION_DAYS,
        "fiscal_retention_years": FISCAL_RETENTION_YEARS,
        "gdpr_response_days": GDPR_RESPONSE_DEADLINE_DAYS,
        "minimum_age_years": MINIMUM_AGE_YEARS,
        "earning_euro_per_point": earning_euro,
        "earning_euro_per_point_display": format_euro_it(earning_euro),
        "birthday_multiplier": int(settings.LOYALTY_BIRTHDAY_MULTIPLIER or 2),
        "birthday_window_days": int(settings.LOYALTY_BIRTHDAY_WINDOW_DAYS or 3),
        "redemption_tiers": _format_active_redemption_tiers(),
    }


def _build_base_context(active_doc: str, page_title: str, meta_description: str) -> Dict[str, Any]:
    controller = get_legal_controller_info()
    program = get_loyalty_program_summary()
    return {
        "active_doc": active_doc,
        "page_title": page_title,
        "meta_description": meta_description,
        "controller": controller,
        "program": program,
        "routes": LEGAL_ROUTES,
    }


def build_privacy_policy_context() -> Dict[str, Any]:
    """Builds the template context for the GDPR Privacy Policy single page."""
    controller = get_legal_controller_info()
    return _build_base_context(
        active_doc="privacy_policy",
        page_title=f"Informativa Privacy (GDPR) — {controller['business_name']}",
        meta_description=(
            f"Informativa sul trattamento dei dati personali ai sensi degli artt. 13 e 14 del "
            f"Regolamento UE 2016/679 (GDPR) per il Programma Fedeltà e il canale WhatsApp Business di "
            f"{controller['business_name']}."
        ),
    )


def build_data_deletion_context() -> Dict[str, Any]:
    """Builds the template context for the User Data Deletion Instructions single page."""
    controller = get_legal_controller_info()
    return _build_base_context(
        active_doc="data_deletion",
        page_title=f"Cancellazione dei Dati Personali — {controller['business_name']}",
        meta_description=(
            f"Istruzioni complete per richiedere la cancellazione e l'anonimizzazione dei dati personali "
            f"(Art. 17 GDPR — Diritto all'Oblio) per il Programma Fedeltà e il canale WhatsApp Business di "
            f"{controller['business_name']}."
        ),
    )


def build_terms_of_service_context() -> Dict[str, Any]:
    """Builds the template context for the Terms of Service single page."""
    controller = get_legal_controller_info()
    return _build_base_context(
        active_doc="terms_of_service",
        page_title=f"Termini e Condizioni di Servizio — {controller['business_name']}",
        meta_description=(
            f"Termini e condizioni generali di utilizzo del Programma Fedeltà e del servizio "
            f"WhatsApp Business di {controller['business_name']}."
        ),
    )

