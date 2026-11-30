"""
src/services/whatsapp_service.py
--------------------------------
Adapter Pattern for WhatsApp Business Platform (WABA) messaging, backed by the
central template catalog in `src/whatsapp_templates.yaml`.
Provides a deterministic, inspectable MockWhatsAppProvider and a live MetaCloudWhatsAppProvider.
"""
from abc import ABC, abstractmethod
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
from typing import Any, Dict, List, Optional
import uuid

import requests

from src.core.config import settings
from src.core.logger import get_logger
from src.core.whatsapp_templates import render

logger = get_logger()


class WhatsAppProvider(ABC):
    """Abstract interface for WhatsApp Business template and interactive message delivery."""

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
        if len(digits) <= 10 or not digits.startswith(prefix):
            return f"{prefix}{digits}"
        return digits

    @abstractmethod
    def send_template(
        self,
        key: str,
        phone_number: str,
        variables: Optional[Dict[str, Any]] = None,
        dynamic_buttons: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Renders `key` from `whatsapp_templates.yaml` and dispatches it to `phone_number`."""
        raise NotImplementedError

    def send_onboarding_flow(self, phone_number: str, flow_token: str) -> Dict[str, Any]:
        """Sends the onboarding WhatsApp Flow template message."""
        template_name = (settings.WHATSAPP_ONBOARDING_TEMPLATE_NAME or "onboarding_flow").strip()
        template_lang = (settings.WHATSAPP_ONBOARDING_TEMPLATE_LANGUAGE or "it").strip()
        res = self.send_template(
            key="onboarding_flow",
            phone_number=phone_number,
            variables={
                "flow_token": flow_token,
                "template_name": template_name,
                "language": template_lang,
            },
        )
        res["flow_token"] = flow_token
        return res

    def send_post_purchase_summary(
        self,
        phone_number: str,
        customer_name: str,
        points_balance: int,
        transaction_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Sends the fixed post-purchase confirmation Meta Template with updated points balance
        and the single 'Mostra i miei sconti' Quick Reply CTA button.
        """
        res = self.send_template(
            key="post_purchase_summary",
            phone_number=phone_number,
            variables={
                "customer_name": customer_name,
                "points_balance": int(points_balance),
            },
        )
        res["points_balance"] = int(points_balance)
        if transaction_id is not None:
            res["transaction_id"] = transaction_id
        return res

    def send_discount_menu(
        self,
        phone_number: str,
        customer_name: str,
        points_balance: int,
        discounts: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Sends the interactive free-form Quick Reply message (within the 24h window opened by
        the customer's CTA tap) containing up to 3 unlocked loyalty discounts.
        """
        discounts_list = "\n".join(f"• {d['display_text']}" for d in discounts)
        dynamic_buttons = [
            {
                "rule_code": str(d["rule_code"]),
                "button_label": str(d["button_label"]),
            }
            for d in discounts
        ]
        res = self.send_template(
            key="discount_menu",
            phone_number=phone_number,
            variables={
                "customer_name": customer_name,
                "points_balance": int(points_balance),
                "discounts_list": discounts_list,
            },
            dynamic_buttons=dynamic_buttons,
        )
        res["points_balance"] = int(points_balance)
        res["discounts"] = list(discounts)
        return res

    def send_text_template(
        self,
        key: str,
        phone_number: str,
        **variables: Any,
    ) -> Dict[str, Any]:
        """Renders and sends a free-form text message defined in `whatsapp_templates.yaml`."""
        return self.send_template(
            key=key,
            phone_number=phone_number,
            variables=dict(variables),
        )

    def send_onboarding_confirmation(
        self,
        phone_number: str,
        customer_name: str,
    ) -> Dict[str, Any]:
        """Sends the welcome confirmation message after WhatsApp Flow activation."""
        res = self.send_template(
            key="onboarding_confirmation",
            phone_number=phone_number,
            variables={"customer_name": customer_name},
        )
        res["customer_name"] = customer_name
        return res


class MockWhatsAppProvider(WhatsAppProvider):
    """
    Deterministic Mock WABA provider for development, staging, and automated testing.
    Renders exact JSON payloads via `whatsapp_templates.yaml` and stores them in `self.outbox`.
    """

    def __init__(self) -> None:
        self.outbox: List[Dict[str, Any]] = []

    def send_template(
        self,
        key: str,
        phone_number: str,
        variables: Optional[Dict[str, Any]] = None,
        dynamic_buttons: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        recipient = self.format_recipient_phone(phone_number)
        rendered_payload = render(
            key=key,
            to=recipient,
            variables=variables,
            dynamic_buttons=dynamic_buttons,
        )
        message_id = f"wamid.mock.{uuid.uuid4()}"
        sent_at = datetime.now(timezone.utc).isoformat()

        outbox_entry: Dict[str, Any] = {
            "type": key,
            "template_key": key,
            "status": "sent",
            "message_id": message_id,
            "phone_number": phone_number,
            "recipient": recipient,
            "variables": dict(variables or {}),
            "dynamic_buttons": list(dynamic_buttons or []),
            "payload": rendered_payload,
            "sent_at": sent_at,
        }
        if variables and "flow_token" in variables:
            outbox_entry["flow_token"] = variables["flow_token"]
        if variables and "points_balance" in variables:
            outbox_entry["points_balance"] = variables["points_balance"]
        if variables and "customer_name" in variables:
            outbox_entry["customer_name"] = variables["customer_name"]

        self.outbox.append(outbox_entry)

        logger.log_execution(
            "whatsapp_service",
            f"mock_send_{key}",
            "ok",
            phone_number=phone_number,
            recipient=recipient,
            message_id=message_id,
            template_key=key,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "template_key": key,
            "payload": rendered_payload,
        }

    def simulate_flow_completion(self, flow_token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Builds a signed webhook payload simulating a customer submitting the WhatsApp Flow.
        Computes the X-Hub-Signature-256 HMAC header using WHATSAPP_WEBHOOK_SECRET.
        """
        body_dict = dict(payload)
        body_dict["flow_token"] = flow_token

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

    def simulate_tap(
        self,
        phone_number: str,
        button_payload: str,
        wamid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Builds an HMAC-signed Meta Cloud API webhook payload simulating a customer tapping:
        - 'SHOW_DISCOUNTS' (template Quick Reply button tap -> `type: "button"`)
        - 'DISC:<rule_code>' (interactive Quick Reply button tap -> `type: "interactive"`)
        """
        recipient = self.format_recipient_phone(phone_number)
        msg_id = wamid or f"wamid.tap.{uuid.uuid4()}"
        clean_payload = str(button_payload or "").strip()

        if clean_payload == "SHOW_DISCOUNTS":
            msg_obj: Dict[str, Any] = {
                "from": recipient,
                "id": msg_id,
                "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "type": "button",
                "button": {
                    "payload": "SHOW_DISCOUNTS",
                    "text": "Mostra i miei sconti",
                },
            }
        else:
            msg_obj = {
                "from": recipient,
                "id": msg_id,
                "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                "type": "interactive",
                "interactive": {
                    "type": "button_reply",
                    "button_reply": {
                        "id": clean_payload,
                        "title": clean_payload[:20],
                    },
                },
            }

        envelope = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": settings.WHATSAPP_BUSINESS_ACCOUNT_ID or "MOCK_WABA_ID",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "messages": [msg_obj],
                            },
                        }
                    ],
                }
            ],
        }

        raw_body = json.dumps(envelope, default=str, separators=(",", ":")).encode("utf-8")
        digest = hmac.new(
            settings.WHATSAPP_WEBHOOK_SECRET.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        signature = f"sha256={digest}"

        logger.log_execution(
            "whatsapp_service",
            "mock_simulate_tap",
            "ok",
            phone_number=phone_number,
            button_payload=clean_payload,
            wamid=msg_id,
        )

        return {
            "raw_body": raw_body,
            "signature": signature,
            "payload": envelope,
            "wamid": msg_id,
        }

    def clear_outbox(self) -> None:
        """Clears the in-memory mock outbox (useful in test fixtures)."""
        self.outbox.clear()


class MetaCloudWhatsAppProvider(WhatsAppProvider):
    """
    Production Meta Cloud API WABA provider connected to the Meta Graph API.
    """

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

    def send_template(
        self,
        key: str,
        phone_number: str,
        variables: Optional[Dict[str, Any]] = None,
        dynamic_buttons: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        recipient = self.format_recipient_phone(phone_number)
        payload = render(
            key=key,
            to=recipient,
            variables=variables,
            dynamic_buttons=dynamic_buttons,
        )
        resp_data = self._post_graph_messages(payload)
        messages = resp_data.get("messages")
        message_id = (
            messages[0].get("id")
            if isinstance(messages, list) and messages and isinstance(messages[0], dict)
            else f"wamid.meta.{uuid.uuid4()}"
        )

        logger.log_execution(
            "whatsapp_service",
            f"meta_send_{key}",
            "ok",
            phone_number=phone_number,
            recipient=recipient,
            message_id=message_id,
            template_key=key,
        )

        return {
            "status": "sent",
            "message_id": message_id,
            "template_key": key,
            "payload": payload,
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
