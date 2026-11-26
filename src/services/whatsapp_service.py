"""
src/services/whatsapp_service.py
--------------------------------
Adapter Pattern for WhatsApp Business Platform (WABA) onboarding flow delivery.
Provides a deterministic, inspectable MockWhatsAppProvider for Phase 1/2 and
a MetaCloudWhatsAppProvider interface ready for live WABA integration.
"""
from abc import ABC, abstractmethod
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
from typing import Any, Dict, List
import uuid

import requests

from src.core.config import settings
from src.core.logger import get_logger

logger = get_logger()


class WhatsAppProvider(ABC):
    """Abstract interface for WhatsApp Business onboarding flow and loyalty notification providers."""

    @abstractmethod
    def send_onboarding_flow(self, phone_number: str, flow_token: str) -> Dict[str, Any]:
        """
        Sends the onboarding WhatsApp Flow message to the specified normalized phone number.
        Returns a dictionary with delivery metadata (`status`, `message_id`, `flow_token`).
        """
        raise NotImplementedError

    @abstractmethod
    def send_post_purchase_summary(
        self,
        phone_number: str,
        customer_name: str,
        points_balance: int,
        transaction_id: str,
        quick_replies: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Sends the post-purchase WhatsApp summary with updated points balance and up to 3
        Quick Reply buttons for the highest unlocked discount tiers.
        """
        raise NotImplementedError

    @abstractmethod
    def send_redemption_otp(
        self,
        phone_number: str,
        otp_code: str,
        tier_code: str,
        tier_label: str,
    ) -> Dict[str, Any]:
        """
        Sends the generated 6-digit discount redemption OTP code to the customer in WhatsApp chat.
        """
        raise NotImplementedError

    @abstractmethod
    def send_onboarding_confirmation(
        self,
        phone_number: str,
        customer_name: str,
    ) -> Dict[str, Any]:
        """
        Sends an automatic welcome/confirmation message in WhatsApp chat immediately
        after the customer submits the onboarding Flow and their profile is activated.
        """
        raise NotImplementedError


class MockWhatsAppProvider(WhatsAppProvider):
    """
    Deterministic Mock WABA provider for development, staging, and automated testing.
    Stores sent messages in an in-memory outbox and logs every dispatch.
    """

    def __init__(self) -> None:
        self.outbox: List[Dict[str, Any]] = []

    def send_onboarding_flow(self, phone_number: str, flow_token: str) -> Dict[str, Any]:
        message_id = f"wamid.mock.{uuid.uuid4()}"
        sent_at = datetime.now(timezone.utc).isoformat()

        outbox_entry = {
            "type": "onboarding_flow",
            "status": "sent",
            "message_id": message_id,
            "phone_number": phone_number,
            "flow_token": flow_token,
            "sent_at": sent_at,
        }
        self.outbox.append(outbox_entry)

        logger.log_execution(
            "whatsapp_service",
            "mock_send_onboarding_flow",
            "ok",
            phone_number=phone_number,
            message_id=message_id,
            flow_token=flow_token,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "flow_token": flow_token,
        }

    def send_post_purchase_summary(
        self,
        phone_number: str,
        customer_name: str,
        points_balance: int,
        transaction_id: str,
        quick_replies: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        message_id = f"wamid.mock.{uuid.uuid4()}"
        sent_at = datetime.now(timezone.utc).isoformat()

        outbox_entry = {
            "type": "post_purchase_summary",
            "status": "sent",
            "message_id": message_id,
            "phone_number": phone_number,
            "customer_name": customer_name,
            "points_balance": points_balance,
            "transaction_id": transaction_id,
            "quick_replies": list(quick_replies),
            "sent_at": sent_at,
        }
        self.outbox.append(outbox_entry)

        logger.log_execution(
            "whatsapp_service",
            "mock_send_post_purchase_summary",
            "ok",
            phone_number=phone_number,
            message_id=message_id,
            transaction_id=transaction_id,
            points_balance=points_balance,
            quick_replies_count=len(quick_replies),
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "transaction_id": transaction_id,
            "points_balance": points_balance,
            "quick_replies": list(quick_replies),
        }

    def send_redemption_otp(
        self,
        phone_number: str,
        otp_code: str,
        tier_code: str,
        tier_label: str,
    ) -> Dict[str, Any]:
        message_id = f"wamid.mock.{uuid.uuid4()}"
        sent_at = datetime.now(timezone.utc).isoformat()

        outbox_entry = {
            "type": "redemption_otp",
            "status": "sent",
            "message_id": message_id,
            "phone_number": phone_number,
            "otp_code": otp_code,
            "tier_code": tier_code,
            "tier_label": tier_label,
            "sent_at": sent_at,
        }
        self.outbox.append(outbox_entry)

        logger.log_execution(
            "whatsapp_service",
            "mock_send_redemption_otp",
            "ok",
            phone_number=phone_number,
            message_id=message_id,
            tier_code=tier_code,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "otp_code": otp_code,
            "tier_code": tier_code,
        }

    def send_onboarding_confirmation(
        self,
        phone_number: str,
        customer_name: str,
    ) -> Dict[str, Any]:
        message_id = f"wamid.mock.{uuid.uuid4()}"
        sent_at = datetime.now(timezone.utc).isoformat()

        outbox_entry = {
            "type": "onboarding_confirmation",
            "status": "sent",
            "message_id": message_id,
            "phone_number": phone_number,
            "customer_name": customer_name,
            "sent_at": sent_at,
        }
        self.outbox.append(outbox_entry)

        logger.log_execution(
            "whatsapp_service",
            "mock_send_onboarding_confirmation",
            "ok",
            phone_number=phone_number,
            message_id=message_id,
            customer_name=customer_name,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "customer_name": customer_name,
        }

    def simulate_flow_completion(self, flow_token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Builds a signed webhook payload simulating a customer submitting the WhatsApp Flow.
        Computes the X-Hub-Signature-256 HMAC header using WHATSAPP_WEBHOOK_SECRET.
        """
        body_dict = dict(payload)
        body_dict["flow_token"] = flow_token

        # Serialize deterministically (converting date objects if present)
        raw_body = json.dumps(body_dict, default=str, separators=(",", ":")).encode("utf-8")
        digest = hmac.new(
            settings.WHATSAPP_WEBHOOK_SECRET.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        signature = f"sha256={digest}"

        logger.log_execution(
            "whatsapp_service",
            "mock_simulate_flow_completion",
            "ok",
            flow_token=flow_token,
        )

        return {
            "raw_body": raw_body,
            "signature": signature,
            "payload": body_dict,
        }

    def simulate_quick_reply_click(
        self, phone_number: str, discount_rule_code: str
    ) -> Dict[str, Any]:
        """
        Builds a signed webhook payload simulating a customer tapping a discount Quick Reply button.
        Computes the X-Hub-Signature-256 HMAC header using WHATSAPP_WEBHOOK_SECRET.
        """
        body_dict = {
            "event_type": "quick_reply",
            "phone_number": phone_number,
            "discount_rule_code": discount_rule_code,
        }
        raw_body = json.dumps(body_dict, default=str, separators=(",", ":")).encode("utf-8")
        digest = hmac.new(
            settings.WHATSAPP_WEBHOOK_SECRET.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        signature = f"sha256={digest}"

        logger.log_execution(
            "whatsapp_service",
            "mock_simulate_quick_reply_click",
            "ok",
            phone_number=phone_number,
            discount_rule_code=discount_rule_code,
        )

        return {
            "raw_body": raw_body,
            "signature": signature,
            "payload": body_dict,
        }

    def clear_outbox(self) -> None:
        """Clears the in-memory mock outbox (useful in test fixtures)."""
        self.outbox.clear()


class MetaCloudWhatsAppProvider(WhatsAppProvider):
    """
    Production Meta Cloud API WABA provider connected to the Meta Graph API.
    """

    @staticmethod
    def format_recipient_phone(phone_number: str) -> str:
        """
        Formats a stored LTDB phone number (e.g. '3401234567' or '3921234567') into the
        international E.164 digits format required by Meta Graph API (e.g. '393401234567').
        """
        digits = re.sub(r"\D+", "", (phone_number or "").strip())
        if digits.startswith("00"):
            digits = digits[2:]
        prefix = re.sub(r"\D+", "", (settings.WHATSAPP_DEFAULT_COUNTRY_PREFIX or "39").strip()) or "39"
        # Italian normalized numbers stored by normalize_phone_number have 9 or 10 digits
        if len(digits) <= 10 or not digits.startswith(prefix):
            return f"{prefix}{digits}"
        return digits

    def _post_graph_messages(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Executes an authenticated POST request to the Meta Graph API /messages endpoint."""
        phone_number_id = (settings.WHATSAPP_PHONE_NUMBER_ID or "").strip()
        access_token = (settings.WHATSAPP_ACCESS_TOKEN or "").strip()
        api_version = (settings.WHATSAPP_API_VERSION or "v21.0").strip()

        if not phone_number_id or not access_token:
            raise RuntimeError(
                "Configurazione Meta Cloud API incompleta: specificare whatsapp.phone_number_id e whatsapp.access_token."
            )

        url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        response = requests.post(url, headers=headers, json=payload, timeout=15)
        try:
            resp_data = response.json()
        except Exception:
            resp_data = {"raw": response.text}

        if response.status_code >= 400:
            err_detail = resp_data.get("error", {}).get("message") if isinstance(resp_data, dict) else None
            msg = err_detail or f"HTTP {response.status_code}: {response.text}"
            logger.log_execution(
                "whatsapp_service",
                "meta_cloud_send_error",
                "err",
                status_code=response.status_code,
                error=msg,
            )
            raise RuntimeError(f"Errore invio WhatsApp tramite Meta Cloud API: {msg}")

        return resp_data if isinstance(resp_data, dict) else {}

    def send_onboarding_flow(self, phone_number: str, flow_token: str) -> Dict[str, Any]:
        recipient = self.format_recipient_phone(phone_number)
        template_name = (settings.WHATSAPP_ONBOARDING_TEMPLATE_NAME or "onboarding_flow").strip()
        template_lang = (settings.WHATSAPP_ONBOARDING_TEMPLATE_LANGUAGE or "it").strip()

        payload = {
            "messaging_product": "whatsapp",
            "to": recipient,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": template_lang},
                "components": [
                    {
                        "type": "button",
                        "sub_type": "flow",
                        "index": "0",
                        "parameters": [
                            {
                                "type": "action",
                                "action": {
                                    "flow_token": flow_token,
                                },
                            }
                        ],
                    }
                ],
            },
        }

        resp_data = self._post_graph_messages(payload)
        messages = resp_data.get("messages")
        message_id = (
            messages[0].get("id")
            if isinstance(messages, list) and messages and isinstance(messages[0], dict)
            else f"wamid.meta.{uuid.uuid4()}"
        )

        logger.log_execution(
            "whatsapp_service",
            "meta_send_onboarding_flow",
            "ok",
            phone_number=phone_number,
            recipient=recipient,
            message_id=message_id,
            flow_token=flow_token,
            template_name=template_name,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "flow_token": flow_token,
        }

    def send_post_purchase_summary(
        self,
        phone_number: str,
        customer_name: str,
        points_balance: int,
        transaction_id: str,
        quick_replies: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        recipient = self.format_recipient_phone(phone_number)
        body_text = (
            f"Ciao {customer_name}, grazie per il tuo acquisto! "
            f"Il tuo nuovo saldo fedeltà è di {points_balance} punti."
        )

        buttons = []
        for qr in (quick_replies or [])[:3]:
            code = str(qr.get("code", "")).strip()
            label = str(qr.get("label") or code).strip()[:20]
            if code:
                buttons.append(
                    {
                        "type": "reply",
                        "reply": {
                            "id": f"REDEEM_TIER:{code}",
                            "title": label,
                        },
                    }
                )

        if buttons:
            payload: Dict[str, Any] = {
                "messaging_product": "whatsapp",
                "to": recipient,
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {"text": body_text},
                    "action": {"buttons": buttons},
                },
            }
        else:
            payload = {
                "messaging_product": "whatsapp",
                "to": recipient,
                "type": "text",
                "text": {"body": body_text},
            }

        resp_data = self._post_graph_messages(payload)
        messages = resp_data.get("messages")
        message_id = (
            messages[0].get("id")
            if isinstance(messages, list) and messages and isinstance(messages[0], dict)
            else f"wamid.meta.{uuid.uuid4()}"
        )

        logger.log_execution(
            "whatsapp_service",
            "meta_send_post_purchase_summary",
            "ok",
            phone_number=phone_number,
            recipient=recipient,
            message_id=message_id,
            points_balance=points_balance,
            transaction_id=transaction_id,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "points_balance": points_balance,
            "quick_replies": list(quick_replies),
        }

    def send_redemption_otp(
        self,
        phone_number: str,
        otp_code: str,
        tier_code: str,
        tier_label: str,
    ) -> Dict[str, Any]:
        recipient = self.format_recipient_phone(phone_number)
        body_text = (
            f"Ecco il tuo codice OTP per lo sconto ({tier_label}): {otp_code}\n"
            f"Comunicalo in cassa al prossimo acquisto."
        )
        payload = {
            "messaging_product": "whatsapp",
            "to": recipient,
            "type": "text",
            "text": {"body": body_text},
        }

        resp_data = self._post_graph_messages(payload)
        messages = resp_data.get("messages")
        message_id = (
            messages[0].get("id")
            if isinstance(messages, list) and messages and isinstance(messages[0], dict)
            else f"wamid.meta.{uuid.uuid4()}"
        )

        logger.log_execution(
            "whatsapp_service",
            "meta_send_redemption_otp",
            "ok",
            phone_number=phone_number,
            recipient=recipient,
            message_id=message_id,
            tier_code=tier_code,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "otp_code": otp_code,
            "tier_code": tier_code,
        }

    def send_onboarding_confirmation(
        self,
        phone_number: str,
        customer_name: str,
    ) -> Dict[str, Any]:
        recipient = self.format_recipient_phone(phone_number)
        body_text = (
            f"Benvenuto a bordo, {customer_name}! 💙\n\n"
            f"Il tuo profilo fedeltà La Triestina è ufficialmente attivo."
        )
        payload = {
            "messaging_product": "whatsapp",
            "to": recipient,
            "type": "text",
            "text": {"body": body_text},
        }

        resp_data = self._post_graph_messages(payload)
        messages = resp_data.get("messages")
        message_id = (
            messages[0].get("id")
            if isinstance(messages, list) and messages and isinstance(messages[0], dict)
            else f"wamid.meta.{uuid.uuid4()}"
        )

        logger.log_execution(
            "whatsapp_service",
            "meta_send_onboarding_confirmation",
            "ok",
            phone_number=phone_number,
            recipient=recipient,
            message_id=message_id,
            customer_name=customer_name,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "customer_name": customer_name,
        }


# Singleton instances so tests and endpoints inspect the same mock outbox
mock_whatsapp_provider = MockWhatsAppProvider()
meta_cloud_whatsapp_provider = MetaCloudWhatsAppProvider()


def get_whatsapp_provider() -> WhatsAppProvider:
    """Returns the configured WhatsAppProvider implementation."""
    provider_name = (settings.WHATSAPP_PROVIDER or "mock").strip().lower()
    if provider_name == "mock":
        return mock_whatsapp_provider
    if provider_name == "meta_cloud":
        return meta_cloud_whatsapp_provider
    raise ValueError(f"Provider WhatsApp non supportato: '{settings.WHATSAPP_PROVIDER}'")
