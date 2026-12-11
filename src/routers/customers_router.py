"""
src/routers/customers_router.py
-------------------------------
CRM Customers router:
- WhatsApp Onboarding, Resend Flow, Mock Flow Completion, and Mock 2-Step WhatsApp Tap Simulator.
- Customer Search, Full Profile Detail with KPIs & `customer_discounts`, Demographic/Consent Patch,
  Admin Manual Points Adjustment, GDPR Anonymization, and Profile Merge.
"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from src.core.auth import get_current_user, require_cassa_or_admin
from src.core.config import settings
from src.core.database import get_db
from src.core.logger import get_logger
from src.core.request_context import AuthUser
from src.models.crm import CustomerStatus
from src.repositories.crm_repo import crm_customer_repo
from src.schemas.crm import (
    CustomerDetailOut,
    CustomerHardDeleteResponse,
    CustomerListItemOut,
    CustomerMergeRequest,
    CustomerOnboardingRequest,
    CustomerOnboardingResponse,
    CustomerOut,
    CustomerPatchRequest,
    CustomerPointsAdjustmentRequest,
    MockWhatsAppTapRequest,
    MockWhatsAppTapResponse,
    WhatsAppFlowCompletionPayload,
)
from src.services import customer_onboarding_service, loyalty_service
from src.services.customer_onboarding_service import (
    CustomerAlreadyExistsError,
    CustomerNotFoundError,
)
from src.services.loyalty_service import CustomerDeletionBlockedError
from src.services.whatsapp_service import mock_whatsapp_provider

logger = get_logger()

router = APIRouter(prefix="/api/v1/customers", tags=["Customers"])


@router.get(
    "",
    response_model=List[CustomerListItemOut],
    status_code=status.HTTP_200_OK,
)
def list_customers(
    q: Optional[str] = Query(
        None,
        description="Ricerca per nome, cognome o numero di telefono (anche parziale)",
    ),
    status_filter: Optional[CustomerStatus] = Query(
        None,
        alias="status",
        description="Filtra per stato del profilo cliente",
    ),
    birthday_this_week: bool = Query(
        False,
        description="Se True, restituisce solo i clienti attivi nella finestra compleanno (+/- 3 giorni)",
    ),
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(get_current_user),
):
    """Searches and filters CRM customers, including dynamically calculated `points_balance`."""
    try:
        return loyalty_service.list_customers(
            db=db,
            q=q,
            status=status_filter,
            birthday_this_week=birthday_this_week,
        )
    except Exception as exc:
        logger.log_execution("customers_router", "list_customers", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/onboarding",
    response_model=CustomerOnboardingResponse,
    status_code=status.HTTP_201_CREATED,
)
def start_customer_onboarding(
    payload: CustomerOnboardingRequest,
    response: Response,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Initiates customer onboarding via WhatsApp Flow from the cash register."""
    try:
        customer, delivery, is_resent = customer_onboarding_service.initiate_onboarding(
            db=db,
            raw_phone=payload.phone_number,
        )
        response.status_code = status.HTTP_200_OK if is_resent else status.HTTP_201_CREATED
        return CustomerOnboardingResponse(
            customer=CustomerOut.model_validate(customer),
            whatsapp_delivery=delivery,
            is_resent=is_resent,
        )
    except CustomerAlreadyExistsError as exc:
        existing_out = CustomerOut.model_validate(exc.customer).model_dump(mode="json")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "existing_customer": existing_out,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("customers_router", "start_customer_onboarding", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/merge",
    response_model=CustomerDetailOut,
    status_code=status.HTTP_200_OK,
)
def merge_customer_profiles(
    payload: CustomerMergeRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Cassa/Admin operation: merges `source_customer_id` into `target_customer_id`."""
    try:
        return loyalty_service.merge_customers(db=db, payload=payload)
    except CustomerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("customers_router", "merge_customer_profiles", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.get(
    "/{customer_id}",
    response_model=CustomerDetailOut,
    status_code=status.HTTP_200_OK,
)
def get_customer_detail(
    customer_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(get_current_user),
):
    """Returns full customer profile including KPIs, `discounts`, transactions, and ledger."""
    try:
        return loyalty_service.get_customer_detail(db=db, customer_id=customer_id)
    except CustomerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except Exception as exc:
        logger.log_execution("customers_router", "get_customer_detail", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.patch(
    "/{customer_id}",
    response_model=CustomerDetailOut,
    status_code=status.HTTP_200_OK,
)
def update_customer_profile(
    customer_id: str,
    payload: CustomerPatchRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Cassa/Admin operation: updates customer demographic data and GDPR consent flags."""
    try:
        return loyalty_service.update_customer(
            db=db,
            customer_id=customer_id,
            payload=payload,
        )
    except CustomerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except CustomerAlreadyExistsError as exc:
        db.rollback()
        existing_out = CustomerOut.model_validate(exc.customer).model_dump(mode="json")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "existing_customer": existing_out,
            },
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("customers_router", "update_customer_profile", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{customer_id}/points-adjustment",
    response_model=CustomerDetailOut,
    status_code=status.HTTP_200_OK,
)
def adjust_customer_points(
    customer_id: str,
    payload: CustomerPointsAdjustmentRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Cassa/Admin operation: inserts an immutable `ADMIN_ADJUSTMENT` entry into `loyalty_point_ledger`."""
    try:
        return loyalty_service.adjust_customer_points(
            db=db,
            customer_id=customer_id,
            points_delta=payload.points_delta,
            send_notification=payload.send_notification,
        )
    except CustomerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("customers_router", "adjust_customer_points", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{customer_id}/anonymize",
    response_model=CustomerDetailOut,
    status_code=status.HTTP_200_OK,
)
def anonymize_customer_profile(
    customer_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Cassa/Admin GDPR Right-to-be-Forgotten operation."""
    try:
        return loyalty_service.anonymize_customer(db=db, customer_id=customer_id)
    except CustomerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("customers_router", "anonymize_customer_profile", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.delete(
    "/{customer_id}",
    response_model=CustomerHardDeleteResponse,
    status_code=status.HTTP_200_OK,
)
def delete_customer_permanently(
    customer_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Cassa/Admin permanent hard-delete for profiles with 0 transactions and 0 ledger movements."""
    try:
        return loyalty_service.delete_customer_permanently(
            db=db,
            customer_id=customer_id,
        )
    except CustomerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except CustomerDeletionBlockedError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("customers_router", "delete_customer_permanently", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{customer_id}/resend-whatsapp",
    response_model=CustomerOnboardingResponse,
    status_code=status.HTTP_200_OK,
)
def resend_customer_onboarding_whatsapp(
    customer_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Re-sends the WhatsApp Flow to a PENDING_ONBOARDING customer and resets their 72h TTL."""
    try:
        customer, delivery = customer_onboarding_service.resend_onboarding_whatsapp(
            db=db,
            customer_id=customer_id,
        )
        return CustomerOnboardingResponse(
            customer=CustomerOut.model_validate(customer),
            whatsapp_delivery=delivery,
            is_resent=True,
        )
    except CustomerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution(
            "customers_router", "resend_customer_onboarding_whatsapp", "err", exc=exc
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{customer_id}/mock-complete-onboarding",
    response_model=CustomerOut,
    status_code=status.HTTP_200_OK,
)
def mock_complete_customer_onboarding(
    customer_id: str,
    payload: WhatsAppFlowCompletionPayload,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Development/Test helper with Mock WABA: simulates WhatsApp Flow onboarding submission."""
    if (settings.WHATSAPP_PROVIDER or "").strip().lower() != "mock":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Il simulatore WhatsApp è disponibile solo con WHATSAPP_PROVIDER='mock'.",
        )
    try:
        customer = customer_onboarding_service.simulate_mock_onboarding_completion(
            db=db,
            customer_id=customer_id,
            payload=payload,
        )
        return customer
    except CustomerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution(
            "customers_router", "mock_complete_customer_onboarding", "err", exc=exc
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{customer_id}/mock-whatsapp-tap",
    response_model=MockWhatsAppTapResponse,
    status_code=status.HTTP_200_OK,
)
def mock_whatsapp_tap(
    customer_id: str,
    payload: MockWhatsAppTapRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Development/Test helper (enabled ONLY when `WHATSAPP_PROVIDER == 'mock'`):
    Simulates a customer tapping either `"SHOW_DISCOUNTS"` or `"DISC:<code>"` in WhatsApp
    by generating an HMAC-signed webhook payload and running the full webhook pipeline.
    """
    try:
        return customer_onboarding_service.simulate_mock_whatsapp_tap(
            db=db,
            customer_id=customer_id,
            button_payload=payload.button_payload,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except CustomerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("customers_router", "mock_whatsapp_tap", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.get(
    "/{customer_id}/mock-outbox",
    response_model=Dict[str, Any],
    status_code=status.HTTP_200_OK,
)
def get_customer_mock_outbox(
    customer_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Development/Test helper (enabled ONLY when `WHATSAPP_PROVIDER == 'mock'`):
    Returns the recent simulated WhatsApp messages delivered to this customer's phone number.
    """
    if (settings.WHATSAPP_PROVIDER or "").strip().lower() != "mock":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="L'outbox simulato WhatsApp è disponibile solo con WHATSAPP_PROVIDER='mock'.",
        )
    customer = crm_customer_repo.get(db, customer_id)
    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Cliente '{customer_id}' non trovato",
        )
    phone = (customer.phone_number or "").strip()
    msgs = [
        m
        for m in mock_whatsapp_provider.outbox
        if phone and (m.get("phone_number") == phone or str(m.get("to") or "").endswith(phone))
    ]
    return {"status": "ok", "messages": msgs[-20:]}
