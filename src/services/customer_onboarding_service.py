"""
src/services/customer_onboarding_service.py
-------------------------------------------
Business logic for CRM customer WhatsApp onboarding, webhook verification,
inbound event parsing, `wamid` deduplication, flow completion/activation,
and automated lifecycle maintenance (72h & 60 months).
"""
import calendar
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.logger import get_logger
from src.models.crm import Customer, CustomerStatus
from src.models.whatsapp import WhatsAppProcessedMessage
from src.repositories.crm_repo import crm_customer_repo
from src.schemas.crm import (
    LifecycleMaintenanceResult,
    MockWhatsAppTapResponse,
    WhatsAppFlowCompletionPayload,
)
from src.services.whatsapp_service import get_whatsapp_provider, mock_whatsapp_provider

logger = get_logger()


class CustomerAlreadyExistsError(Exception):
    """Raised when onboarding is requested for a phone number already ACTIVE or INACTIVE_EXPIRED."""

    def __init__(self, customer: Customer) -> None:
        self.customer = customer
        super().__init__(
            f"Esiste già un profilo cliente ({customer.status.value}) associato al numero {customer.phone_number}"
        )


class CustomerNotFoundError(Exception):
    """Raised when a customer ID is not found in the database."""

    pass


class WebhookVerificationError(Exception):
    """Raised when webhook challenge token or HMAC signature validation fails."""

    pass


def _utc_now_naive() -> datetime:
    """Returns current UTC time as a naive datetime (matching SQLite DateTime columns)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _add_months(base_dt: datetime, months: int) -> datetime:
    """Adds a calendar number of months to base_dt, clamping day to month end (e.g. Feb 29 -> Feb 28)."""
    total_month = (base_dt.month - 1) + months
    target_year = base_dt.year + (total_month // 12)
    target_month = (total_month % 12) + 1
    max_day = calendar.monthrange(target_year, target_month)[1]
    target_day = min(base_dt.day, max_day)
    return base_dt.replace(year=target_year, month=target_month, day=target_day)


def normalize_phone_number(raw_phone: str) -> str:
    """
    Sterilizes a phone number string into a single canonical national format:
    - Removes spaces, hyphens, dots, parentheses.
    - Strips Italian international prefix (`+39`, `0039`, or leading `39` on >10-digit E.164 `wa_id`).
    - Validates that the result is a numeric string of 9 to 15 digits.
    """
    if not raw_phone or not isinstance(raw_phone, str):
        raise ValueError("Il numero di telefono è obbligatorio")

    cleaned = re.sub(r"[\s\-\.\(\)]+", "", raw_phone.strip())

    if cleaned.startswith("+39"):
        cleaned = cleaned[3:]
    elif cleaned.startswith("0039"):
        cleaned = cleaned[4:]
    elif cleaned.startswith("+"):
        cleaned = cleaned[1:]

    # Strip bare country prefix (e.g. '393801464068' sent by Meta Webhook `from`)
    prefix = re.sub(r"\D+", "", (settings.WHATSAPP_DEFAULT_COUNTRY_PREFIX or "39").strip()) or "39"
    if cleaned.isdigit() and cleaned.startswith(prefix) and len(cleaned) > 10:
        candidate = cleaned[len(prefix) :]
        if 9 <= len(candidate) <= 10:
            cleaned = candidate

    if not cleaned.isdigit() or not (9 <= len(cleaned) <= 15):
        raise ValueError(
            "Formato numero di telefono non valido: inserire un numero composto da 9 a 15 cifre"
        )

    return cleaned


def normalize_title_case(raw_text: str, field_label: str) -> str:
    """Collapses whitespace and normalizes a string to Title Case."""
    if not raw_text or not isinstance(raw_text, str):
        raise ValueError(f"Il campo '{field_label}' è obbligatorio")
    collapsed = " ".join(raw_text.strip().split())
    if not collapsed:
        raise ValueError(f"Il campo '{field_label}' non può essere vuoto")
    return collapsed.title()


def mark_webhook_message_processed(
    db: Session,
    wamid: Optional[str],
    now: Optional[datetime] = None,
) -> bool:
    """
    Records `wamid` in `whatsapp_processed_messages`.
    Returns True if `wamid` is new (or None), False if `wamid` was already processed.
    """
    clean_id = (wamid or "").strip()
    if not clean_id:
        return True

    existing = (
        db.query(WhatsAppProcessedMessage)
        .filter(WhatsAppProcessedMessage.wamid == clean_id)
        .first()
    )
    if existing is not None:
        return False

    try:
        with db.begin_nested():
            db.add(
                WhatsAppProcessedMessage(
                    wamid=clean_id,
                    received_at=now or _utc_now_naive(),
                )
            )
            db.flush()
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def initiate_onboarding(
    db: Session,
    raw_phone: str,
    now: Optional[datetime] = None,
) -> Tuple[Customer, Dict[str, Any], bool]:
    """
    Initiates or re-sends WhatsApp onboarding from the cash register:
    - If phone belongs to ACTIVE or INACTIVE_EXPIRED -> raises CustomerAlreadyExistsError (409).
    - If phone belongs to PENDING_ONBOARDING -> regenerates token, extends TTL +72h, resends Flow (200).
    - If phone is new -> creates PENDING_ONBOARDING record with TTL +72h, sends Flow (201).
    """
    current_dt = now or _utc_now_naive()
    phone_number = normalize_phone_number(raw_phone)
    ttl_delta = timedelta(hours=settings.WHATSAPP_ONBOARDING_TTL_HOURS)
    provider = get_whatsapp_provider()

    existing = crm_customer_repo.get_by_phone_number(db, phone_number)
    if existing is not None:
        if existing.status in (CustomerStatus.ACTIVE, CustomerStatus.INACTIVE_EXPIRED):
            logger.log_execution(
                "customer_onboarding_service",
                "onboarding_conflict",
                "warning",
                phone_number=phone_number,
                existing_customer_id=existing.id,
                existing_status=existing.status.value,
            )
            raise CustomerAlreadyExistsError(existing)

        if existing.status == CustomerStatus.PENDING_ONBOARDING:
            new_token = secrets.token_urlsafe(32)
            delivery = provider.send_onboarding_flow(phone_number, new_token)
            existing.whatsapp_flow_token = new_token
            existing.retention_expires_at = current_dt + ttl_delta
            db.add(existing)
            db.commit()
            db.refresh(existing)

            logger.log_execution(
                "customer_onboarding_service",
                "onboarding_resent_existing_pending",
                "ok",
                customer_id=existing.id,
                phone_number=phone_number,
            )
            return existing, delivery, True

    flow_token = secrets.token_urlsafe(32)
    delivery = provider.send_onboarding_flow(phone_number, flow_token)
    new_customer = Customer(
        phone_number=phone_number,
        status=CustomerStatus.PENDING_ONBOARDING,
        whatsapp_flow_token=flow_token,
        retention_expires_at=current_dt + ttl_delta,
    )
    db.add(new_customer)
    db.commit()
    db.refresh(new_customer)

    logger.log_execution(
        "customer_onboarding_service",
        "onboarding_created",
        "ok",
        customer_id=new_customer.id,
        phone_number=phone_number,
    )
    return new_customer, delivery, False


def resend_onboarding_whatsapp(
    db: Session,
    customer_id: str,
    now: Optional[datetime] = None,
) -> Tuple[Customer, Dict[str, Any]]:
    """
    Re-sends the WhatsApp onboarding Flow to an existing PENDING_ONBOARDING customer
    and resets their 72-hour expiration window.
    """
    current_dt = now or _utc_now_naive()
    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")

    if customer.status != CustomerStatus.PENDING_ONBOARDING:
        raise ValueError(
            f"Impossibile re-inviare il modulo WhatsApp: il cliente è in stato '{customer.status.value}'"
        )

    if not customer.phone_number:
        raise ValueError("Il cliente non possiede un numero di telefono valido")

    new_token = secrets.token_urlsafe(32)
    provider = get_whatsapp_provider()
    delivery = provider.send_onboarding_flow(customer.phone_number, new_token)

    customer.whatsapp_flow_token = new_token
    customer.retention_expires_at = current_dt + timedelta(
        hours=settings.WHATSAPP_ONBOARDING_TTL_HOURS
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)

    logger.log_execution(
        "customer_onboarding_service",
        "resend_onboarding_whatsapp",
        "ok",
        customer_id=customer.id,
        phone_number=customer.phone_number,
    )
    return customer, delivery


def verify_webhook_challenge(
    mode: Optional[str],
    verify_token: Optional[str],
    challenge: Optional[str],
) -> str:
    """
    Validates Meta's GET webhook verification challenge (hub.mode, hub.verify_token, hub.challenge).
    """
    expected_token = settings.WHATSAPP_VERIFY_TOKEN
    if (
        mode != "subscribe"
        or not verify_token
        or not challenge
        or not hmac.compare_digest(verify_token, expected_token)
    ):
        logger.log_security(
            "customer_onboarding_service",
            "webhook_challenge_failed",
            "warning",
            mode=mode,
        )
        raise WebhookVerificationError("Verifica webhook fallita: verify_token o mode non validi")

    logger.log_execution("customer_onboarding_service", "webhook_challenge_verified", "ok")
    return challenge


def verify_webhook_signature(raw_body: bytes, signature_header: Optional[str]) -> None:
    """
    Validates X-Hub-Signature-256 (`sha256=<hmac>`) on the raw webhook request body
    using WHATSAPP_WEBHOOK_SECRET.
    """
    if not signature_header or not signature_header.startswith("sha256="):
        logger.log_security(
            "customer_onboarding_service",
            "webhook_signature_missing",
            "warning",
        )
        raise WebhookVerificationError("Header X-Hub-Signature-256 mancante o malformato")

    provided_digest = signature_header.split("sha256=", 1)[1].strip()
    expected_digest = hmac.new(
        settings.WHATSAPP_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(provided_digest, expected_digest):
        logger.log_security(
            "customer_onboarding_service",
            "webhook_signature_invalid",
            "warning",
        )
        raise WebhookVerificationError("Firma HMAC X-Hub-Signature-256 non valida")


def _coerce_flow_bool(val: Any) -> bool:
    """Coerces native Meta WhatsApp Flow checkbox/boolean values (bool, string, or CheckboxGroup list)."""
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    if isinstance(val, (list, tuple, set)):
        return len(val) > 0
    if isinstance(val, (int, float)):
        return val != 0
    s = str(val).strip().lower()
    return s in ("true", "1", "yes", "si", "sì", "on", "accepted", "checked")


def _coerce_flow_birth_date(val: Any) -> Any:
    """Normalizes Meta WhatsApp Flow DatePicker values (ISO, DD/MM/YYYY, or epoch ms) into YYYY-MM-DD."""
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()
    if val is None:
        return val
    if isinstance(val, (int, float)):
        # Meta Flows DatePicker v3+ may send epoch milliseconds
        ts = float(val) / 1000.0 if abs(float(val)) > 1e11 else float(val)
        return datetime.fromtimestamp(ts, tz=timezone.utc).date()
    s = str(val).strip()
    if not s:
        return val
    if s.lstrip("-").isdigit():
        num = int(s)
        ts = float(num) / 1000.0 if abs(num) > 1e11 else float(num)
        return datetime.fromtimestamp(ts, tz=timezone.utc).date()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return val


def _parse_flow_dict(data: Dict[str, Any], sender_phone: Optional[str] = None) -> WhatsAppFlowCompletionPayload:
    flow_data = dict(data)
    if sender_phone and not flow_data.get("phone_number"):
        flow_data["phone_number"] = str(sender_phone)

    # Support grouped CheckboxGroup `consents` list (e.g. ["terms", "marketing", "profiling"])
    raw_consents = flow_data.get("consents")
    if isinstance(raw_consents, list):
        lowered = {str(x).strip().lower() for x in raw_consents}
        if "terms_accepted" not in flow_data and any(
            k in lowered for k in ("terms", "terms_accepted", "privacy", "regolamento")
        ):
            flow_data["terms_accepted"] = True
        if "consent_marketing" not in flow_data and any(
            k in lowered for k in ("marketing", "consent_marketing")
        ):
            flow_data["consent_marketing"] = True
        if "consent_profiling" not in flow_data and any(
            k in lowered for k in ("profiling", "profilazione", "consent_profiling")
        ):
            flow_data["consent_profiling"] = True

    if "terms_accepted" in flow_data:
        flow_data["terms_accepted"] = _coerce_flow_bool(flow_data["terms_accepted"])
    flow_data["consent_marketing"] = _coerce_flow_bool(flow_data.get("consent_marketing"))
    flow_data["consent_profiling"] = _coerce_flow_bool(flow_data.get("consent_profiling"))
    if "birth_date" in flow_data:
        flow_data["birth_date"] = _coerce_flow_birth_date(flow_data["birth_date"])

    try:
        return WhatsAppFlowCompletionPayload(**flow_data)
    except Exception as exc:
        raise ValueError(f"Dati del modulo WhatsApp Flow non validi: {exc}") from exc


def extract_flow_payload_from_webhook_body(raw_body: bytes) -> WhatsAppFlowCompletionPayload:
    """
    Parses an incoming webhook JSON body containing a WhatsApp Flow completion payload.
    """
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Payload JSON webhook non valido: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Il payload del webhook deve essere un oggetto JSON")

    sender_phone: Optional[str] = None
    if "entry" in data and isinstance(data["entry"], list) and data["entry"]:
        first_entry = data["entry"][0]
        if isinstance(first_entry, dict) and "changes" in first_entry and first_entry["changes"]:
            first_change = first_entry["changes"][0]
            if isinstance(first_change, dict) and isinstance(first_change.get("value"), dict):
                value_obj = first_change["value"]
                messages = value_obj.get("messages")
                if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                    msg = messages[0]
                    sender_phone = msg.get("from")
                    interactive = msg.get("interactive")
                    if isinstance(interactive, dict) and isinstance(interactive.get("nfm_reply"), dict):
                        raw_resp = interactive["nfm_reply"].get("response_json")
                        if isinstance(raw_resp, str):
                            try:
                                data = json.loads(raw_resp)
                            except Exception as exc:
                                raise ValueError(
                                    f"Formato response_json in nfm_reply non valido: {exc}"
                                ) from exc
                        elif isinstance(raw_resp, dict):
                            data = dict(raw_resp)
                elif "flow_response" in value_obj and isinstance(value_obj["flow_response"], dict):
                    data = dict(value_obj["flow_response"])
                else:
                    data = dict(value_obj)

    if not isinstance(data, dict):
        raise ValueError("Dati del modulo WhatsApp Flow non validi")

    return _parse_flow_dict(data, sender_phone=sender_phone)


def extract_webhook_events_from_body(
    raw_body: bytes,
) -> List[Tuple[str, Any, Optional[str]]]:
    """
    Inspects an HMAC-verified WhatsApp webhook JSON body and returns a list of
    `(event_type, payload, wamid)` tuples across all entries/changes/messages:
    - `("status_update", {"status": "ignored", "statuses_count": N}, None)`
    - `("show_discounts", {"phone_number": str}, wamid)` when button payload == 'SHOW_DISCOUNTS'
    - `("redeem_discount", {"phone_number": str, "discount_rule_code": str}, wamid)` when payload starts with 'DISC:'
    - `("flow_completion", WhatsAppFlowCompletionPayload, wamid)` for WhatsApp Flow submissions
    - `("ignored", dict, wamid)` for free-text or unrecognized messages
    """
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Payload JSON webhook non valido: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Il payload del webhook deve essere un oggetto JSON")

    events: List[Tuple[str, Any, Optional[str]]] = []

    if "entry" in data and isinstance(data["entry"], list):
        for entry in data["entry"]:
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes") or []:
                if not isinstance(change, dict):
                    continue
                value_obj = change.get("value")
                if not isinstance(value_obj, dict):
                    continue

                statuses_list = value_obj.get("statuses")
                messages_list = value_obj.get("messages")

                if isinstance(statuses_list, list) and not messages_list:
                    events.append(
                        (
                            "status_update",
                            {"status": "ignored", "statuses_count": len(statuses_list)},
                            None,
                        )
                    )
                    continue

                if isinstance(messages_list, list) and messages_list:
                    for msg in messages_list:
                        if not isinstance(msg, dict):
                            continue
                        wamid = str(msg.get("id")).strip() if msg.get("id") else None
                        sender_phone = str(msg.get("from") or "").strip() or None
                        msg_type = msg.get("type")

                        # 1. WhatsApp Flow nfm_reply
                        interactive = msg.get("interactive")
                        if (
                            msg_type == "interactive"
                            and isinstance(interactive, dict)
                            and isinstance(interactive.get("nfm_reply"), dict)
                        ):
                            raw_resp = interactive["nfm_reply"].get("response_json")
                            if isinstance(raw_resp, str):
                                parsed_dict = json.loads(raw_resp)
                            elif isinstance(raw_resp, dict):
                                parsed_dict = dict(raw_resp)
                            else:
                                raise ValueError("response_json mancante in nfm_reply")
                            flow_payload = _parse_flow_dict(parsed_dict, sender_phone=sender_phone)
                            events.append(("flow_completion", flow_payload, wamid))
                            continue

                        # 2. Template Quick Reply (`type: "button"`) or Interactive Reply (`button_reply`)
                        btn_payload: Optional[str] = None
                        if msg_type == "button" and isinstance(msg.get("button"), dict):
                            btn_payload = (
                                msg["button"].get("payload") or msg["button"].get("text")
                            )
                        elif msg_type == "interactive" and isinstance(interactive, dict):
                            btn_reply = interactive.get("button_reply")
                            if isinstance(btn_reply, dict):
                                btn_payload = btn_reply.get("id") or btn_reply.get("title")

                        if btn_payload is not None:
                            clean_btn = str(btn_payload).strip()
                            if clean_btn == "SHOW_DISCOUNTS":
                                events.append(
                                    ("show_discounts", {"phone_number": sender_phone}, wamid)
                                )
                            elif clean_btn.startswith("DISC:"):
                                rule_code = clean_btn.split("DISC:", 1)[1].strip()
                                events.append(
                                    (
                                        "redeem_discount",
                                        {
                                            "phone_number": sender_phone,
                                            "discount_rule_code": rule_code,
                                        },
                                        wamid,
                                    )
                                )
                            else:
                                events.append(
                                    (
                                        "ignored",
                                        {"reason": "unrecognized_button", "payload": clean_btn},
                                        wamid,
                                    )
                                )
                            continue

                        events.append(
                            ("ignored", {"reason": f"message_type:{msg_type}"}, wamid)
                        )
                    continue

                if "flow_response" in value_obj and isinstance(value_obj["flow_response"], dict):
                    events.append(
                        ("flow_completion", _parse_flow_dict(value_obj["flow_response"]), None)
                    )

        return events

    # Flat payload support (e.g. simulated flow completion or direct flat tap)
    wamid_flat = str(data.get("wamid")).strip() if data.get("wamid") else None
    if data.get("event_type") == "show_discounts" or data.get("payload") == "SHOW_DISCOUNTS":
        return [("show_discounts", {"phone_number": data.get("phone_number")}, wamid_flat)]
    if data.get("event_type") == "redeem_discount" or str(data.get("payload") or "").startswith("DISC:"):
        raw_code = str(data.get("discount_rule_code") or data.get("payload") or "")
        if raw_code.startswith("DISC:"):
            raw_code = raw_code.split("DISC:", 1)[1].strip()
        return [
            (
                "redeem_discount",
                {"phone_number": data.get("phone_number"), "discount_rule_code": raw_code},
                wamid_flat,
            )
        ]

    return [("flow_completion", extract_flow_payload_from_webhook_body(raw_body), wamid_flat)]


def complete_onboarding_from_flow(
    db: Session,
    payload: WhatsAppFlowCompletionPayload,
    now: Optional[datetime] = None,
    today: Optional[date] = None,
) -> Customer:
    """
    Validates WhatsApp Flow form data and activates a PENDING_ONBOARDING customer:
    - Verifies flow_token matches a PENDING_ONBOARDING customer.
    - Verifies terms_accepted == True.
    - Verifies customer age >= 18 years.
    - Normalizes first_name, last_name, address in Title Case.
    - Sets status = ACTIVE, records GDPR timestamps/flags, and computes 60-month retention.
    """
    current_dt = now or _utc_now_naive()
    current_date = today or current_dt.date()

    if not payload.flow_token and not payload.phone_number:
        raise ValueError("Token del modulo WhatsApp Flow (flow_token) mancante")

    customer = None
    if payload.flow_token:
        customer = crm_customer_repo.get_by_flow_token(db, payload.flow_token)

    if (not customer or customer.status != CustomerStatus.PENDING_ONBOARDING) and payload.phone_number:
        try:
            norm_phone = normalize_phone_number(payload.phone_number)
            by_phone = crm_customer_repo.get_by_phone_number(db, norm_phone)
            if by_phone and by_phone.status == CustomerStatus.PENDING_ONBOARDING:
                customer = by_phone
        except ValueError:
            pass

    if not customer or customer.status != CustomerStatus.PENDING_ONBOARDING:
        raise ValueError("Token WhatsApp Flow non valido o cliente non in attesa di onboarding")

    if not payload.terms_accepted:
        raise ValueError(
            "È obbligatorio accettare il regolamento fedeltà e l'informativa privacy"
        )

    bdate = payload.birth_date
    age = (
        current_date.year
        - bdate.year
        - ((current_date.month, current_date.day) < (bdate.month, bdate.day))
    )
    if age < 18:
        raise ValueError(
            "Registrazione rifiutata: il programma fedeltà è riservato ai clienti maggiorenni (età >= 18 anni)"
        )

    first_name = normalize_title_case(payload.first_name, "first_name")
    last_name = normalize_title_case(payload.last_name, "last_name")
    address = normalize_title_case(payload.address, "address")

    purchase_date = customer.last_purchase_date
    if purchase_date is None:
        latest_tx_date = crm_customer_repo.get_latest_transaction_date(db, customer.id)
        if latest_tx_date is not None:
            purchase_date = latest_tx_date
            customer.last_purchase_date = latest_tx_date

    if purchase_date is not None:
        anchor_dt = datetime(
            purchase_date.year,
            purchase_date.month,
            purchase_date.day,
            current_dt.hour,
            current_dt.minute,
            current_dt.second,
        )
    else:
        anchor_dt = current_dt

    customer.first_name = first_name
    customer.last_name = last_name
    customer.birth_date = bdate
    customer.address = address
    customer.status = CustomerStatus.ACTIVE
    customer.terms_accepted_at = current_dt
    customer.consent_marketing = bool(payload.consent_marketing)
    customer.consent_profiling = bool(payload.consent_profiling)
    customer.consent_updated_at = current_dt
    customer.whatsapp_flow_token = None
    customer.retention_expires_at = _add_months(anchor_dt, settings.WHATSAPP_RETENTION_MONTHS)

    db.add(customer)
    db.flush()

    from src.services.loyalty_service import credit_retroactive_birthday_bonus_on_activation

    credit_retroactive_birthday_bonus_on_activation(
        db=db,
        customer=customer,
        activation_date=current_date,
        now=current_dt,
    )

    db.commit()
    db.refresh(customer)

    logger.log_execution(
        "customer_onboarding_service",
        "customer_activated",
        "ok",
        customer_id=customer.id,
        phone_number=customer.phone_number,
        consent_marketing=customer.consent_marketing,
        consent_profiling=customer.consent_profiling,
    )

    if customer.phone_number:
        try:
            first_name_label = (customer.first_name or "").strip() or "Cliente"
            provider = get_whatsapp_provider()
            provider.send_onboarding_confirmation(customer.phone_number, first_name_label)
        except Exception as exc:
            logger.log_execution(
                "customer_onboarding_service",
                "onboarding_confirmation_whatsapp_error",
                "warning",
                customer_id=customer.id,
                phone_number=customer.phone_number,
                exc=exc,
            )

    return customer


def simulate_mock_onboarding_completion(
    db: Session,
    customer_id: str,
    payload: WhatsAppFlowCompletionPayload,
    now: Optional[datetime] = None,
    today: Optional[date] = None,
) -> Customer:
    """
    Dev/Test helper that simulates a customer completing the WhatsApp Flow.
    """
    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")

    if customer.status != CustomerStatus.PENDING_ONBOARDING or not customer.whatsapp_flow_token:
        raise ValueError("Il cliente non è in stato PENDING_ONBOARDING o non ha un flow_token attivo")

    simulated = mock_whatsapp_provider.simulate_flow_completion(
        flow_token=customer.whatsapp_flow_token,
        payload=payload.model_dump(),
    )

    verify_webhook_signature(simulated["raw_body"], simulated["signature"])
    parsed_payload = extract_flow_payload_from_webhook_body(simulated["raw_body"])
    return complete_onboarding_from_flow(db, parsed_payload, now=now, today=today)


def simulate_mock_whatsapp_tap(
    db: Session,
    customer_id: str,
    button_payload: str,
    now: Optional[datetime] = None,
) -> MockWhatsAppTapResponse:
    """
    Dev/Test helper (enabled ONLY when `WHATSAPP_PROVIDER == 'mock'`):
    Generates an HMAC-signed webhook payload for `button_payload` ('SHOW_DISCOUNTS' or 'DISC:<code>')
    and executes the full webhook pipeline end-to-end.
    """
    from src.services import customer_discount_service

    if (settings.WHATSAPP_PROVIDER or "").strip().lower() != "mock":
        raise PermissionError(
            "Il simulatore di tap WhatsApp è disponibile esclusivamente con provider 'mock'."
        )

    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise CustomerNotFoundError(f"Cliente '{customer_id}' non trovato")
    if not customer.phone_number:
        raise ValueError("Il cliente non possiede un numero di telefono valido")

    simulated = mock_whatsapp_provider.simulate_tap(
        phone_number=customer.phone_number,
        button_payload=button_payload,
    )
    verify_webhook_signature(simulated["raw_body"], simulated["signature"])
    events = extract_webhook_events_from_body(simulated["raw_body"])
    if not events:
        raise ValueError("Nessun evento estratto dal payload simulato")

    ev_type, ev_payload, wamid = events[0]
    mark_webhook_message_processed(db, wamid, now=now)

    if ev_type == "show_discounts":
        res = customer_discount_service.handle_show_discounts(
            db=db,
            phone_number=ev_payload["phone_number"],
        )
    elif ev_type == "redeem_discount":
        res = customer_discount_service.handle_redeem_discount(
            db=db,
            phone_number=ev_payload["phone_number"],
            discount_rule_code=ev_payload["discount_rule_code"],
            now=now,
        )
    else:
        raise ValueError(f"Payload pulsante non riconosciuto per il simulatore: '{button_payload}'")

    return MockWhatsAppTapResponse(
        status="ok",
        event_type=ev_type,
        action=res.get("action"),
        template_sent=res.get("template_sent"),
        customer_id=res.get("customer_id"),
        transaction_id=res.get("transaction_id"),
        whatsapp_delivery=res.get("whatsapp_delivery"),
    )


def run_customer_lifecycle_maintenance(
    db: Session,
    now: Optional[datetime] = None,
) -> LifecycleMaintenanceResult:
    """
    Periodic maintenance job for customer lifecycle & GDPR compliance:
    1. 72h Expiration (PENDING_ONBOARDING with retention_expires_at < now):
       - Unlinks any associated Transactions (customer_id = NULL).
       - Deletes provisional LoyaltyPointLedger & CustomerDiscount entries.
       - Hard-deletes the Customer record.
    2. 60-Month Retention Expiration (ACTIVE with retention_expires_at < now):
       - Transitions status to INACTIVE_EXPIRED.
    3. Purges `whatsapp_processed_messages` older than 7 days.
    """
    current_dt = now or _utc_now_naive()

    expired_pending = crm_customer_repo.get_expired_pending_customers(db, current_dt)
    purged_count = 0
    for pending_customer in expired_pending:
        crm_customer_repo.purge_expired_pending_customer(db, pending_customer)
        purged_count += 1

    expired_active = crm_customer_repo.get_expired_active_customers(db, current_dt)
    expired_active_count = 0
    for active_customer in expired_active:
        active_customer.status = CustomerStatus.INACTIVE_EXPIRED
        db.add(active_customer)
        expired_active_count += 1

    purged_msgs = crm_customer_repo.purge_old_processed_messages(
        db, current_dt - timedelta(days=7)
    )

    if purged_count > 0 or expired_active_count > 0 or purged_msgs > 0:
        db.commit()
    else:
        db.flush()

    logger.log_execution(
        "customer_onboarding_service",
        "lifecycle_maintenance_completed",
        "ok",
        purged_pending_count=purged_count,
        expired_active_count=expired_active_count,
        purged_messages_count=purged_msgs,
    )
    return LifecycleMaintenanceResult(
        purged_pending_count=purged_count,
        expired_active_count=expired_active_count,
        purged_messages_count=purged_msgs,
    )
