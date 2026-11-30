"""
src/routers/webhooks_router.py
------------------------------
Public webhook endpoints for Meta WhatsApp Business Platform (WABA).
Authenticated via `hub.verify_token` (GET challenge) and `X-Hub-Signature-256` HMAC (POST).
"""
from typing import Any, Dict, Optional, Union

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from src.core.database import get_db
from src.core.logger import get_logger
from src.schemas.crm import CustomerOut, WebhookAckResponse
from src.services import customer_discount_service, customer_onboarding_service
from src.services.customer_onboarding_service import WebhookVerificationError

logger = get_logger()

router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])


@router.get("/whatsapp", response_class=PlainTextResponse, status_code=status.HTTP_200_OK)
def verify_whatsapp_webhook(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    """Standard Meta WABA webhook verification endpoint (`hub.challenge`)."""
    logger.log_execution(
        "webhooks_router",
        "webhook_challenge_received",
        "ok",
        mode=hub_mode,
        has_verify_token=bool(hub_verify_token),
        has_challenge=bool(hub_challenge),
    )
    try:
        challenge = customer_onboarding_service.verify_webhook_challenge(
            mode=hub_mode,
            verify_token=hub_verify_token,
            challenge=hub_challenge,
        )
        return PlainTextResponse(content=challenge, status_code=status.HTTP_200_OK)
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.post(
    "/whatsapp",
    response_model=Union[CustomerOut, WebhookAckResponse, Dict[str, Any]],
    status_code=status.HTTP_200_OK,
)
async def receive_whatsapp_webhook(
    request: Request,
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    db: Session = Depends(get_db),
):
    """
    Receives WhatsApp webhook events signed with `X-Hub-Signature-256`:
    - Invalid/missing HMAC signature -> `401 Unauthorized`.
    - Once signature is verified, ALWAYS returns `200 OK` (D4) so Meta never enters retry storms
      on business-rule rejections or duplicate `wamid` deliveries:
      * `wamid` deduplication via `whatsapp_processed_messages`.
      * `show_discounts` (`SHOW_DISCOUNTS` CTA tap) -> pre-activates `customer_discounts` & replies.
      * `redeem_discount` (`DISC:<code>` button tap) -> validates open window, spreads discount, replies.
      * `flow_completion` -> activates `PENDING_ONBOARDING` customer.
      * `status_update` / `ignored` -> acknowledged with `200 OK`.
    """
    raw_body = await request.body()
    client_host = request.client.host if request.client else None
    logger.log_execution(
        "webhooks_router",
        "webhook_inbound_received",
        "ok",
        content_length=len(raw_body),
        has_signature=bool(x_hub_signature_256),
        client_host=client_host,
    )
    try:
        customer_onboarding_service.verify_webhook_signature(raw_body, x_hub_signature_256)
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))

    try:
        events = customer_onboarding_service.extract_webhook_events_from_body(raw_body)
    except Exception as exc:
        db.rollback()
        logger.log_execution(
            "webhooks_router",
            "webhook_parse_error_acked",
            "warning",
            error=str(exc),
        )
        return WebhookAckResponse(status="ok", processed_events=0, duplicate_events=0, detail=str(exc))

    if len(events) == 1 and events[0][0] == "status_update":
        return events[0][1]

    processed_count = 0
    duplicate_count = 0
    activated_customer: Optional[Any] = None
    last_detail: Optional[str] = None

    for ev_type, ev_payload, wamid in events:
        if ev_type == "status_update":
            continue

        if wamid and not customer_onboarding_service.mark_webhook_message_processed(db, wamid):
            duplicate_count += 1
            logger.log_execution(
                "webhooks_router",
                "duplicate_wamid_ignored",
                "ok",
                wamid=wamid,
                event_type=ev_type,
            )
            continue

        try:
            if ev_type == "show_discounts":
                res = customer_discount_service.handle_show_discounts(
                    db=db,
                    phone_number=ev_payload.get("phone_number") or "",
                )
                processed_count += 1
                last_detail = res.get("action")
            elif ev_type == "redeem_discount":
                res = customer_discount_service.handle_redeem_discount(
                    db=db,
                    phone_number=ev_payload.get("phone_number") or "",
                    discount_rule_code=ev_payload.get("discount_rule_code") or "",
                )
                processed_count += 1
                last_detail = res.get("action")
            elif ev_type == "flow_completion":
                activated_customer = customer_onboarding_service.complete_onboarding_from_flow(
                    db=db,
                    payload=ev_payload,
                )
                processed_count += 1
                last_detail = "customer_activated"
            else:
                last_detail = str(ev_payload.get("reason", "ignored")) if isinstance(ev_payload, dict) else "ignored"
        except Exception as exc:
            db.rollback()
            last_detail = str(exc)
            logger.log_execution(
                "webhooks_router",
                "webhook_business_event_handled_error",
                "warning",
                event_type=ev_type,
                wamid=wamid,
                error=str(exc),
            )

    if len(events) == 1 and events[0][0] == "flow_completion" and activated_customer is not None:
        return activated_customer

    return WebhookAckResponse(
        status="ok",
        processed_events=processed_count,
        duplicate_events=duplicate_count,
        detail=last_detail,
    )
