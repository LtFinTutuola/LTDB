"""
src/routers/transactions_router.py
----------------------------------
CRM Transactions & Active Sales router:
- POST /api/v1/transactions: Create a new Transaction from LTDB UI (`LTDB_UI` origin, progressive
  `excel_row_index`, `MANUAL` redemption window when customer is linked, optional WMS reconciliation).
- POST /api/v1/transactions/from-excel-sales: Group existing orphan `excel_sales` rows into a Transaction
  (opening a `MANUAL` redemption window when customer is linked).
- GET /api/v1/transactions/{transaction_id}: Retrieve full transaction details.
- PATCH /api/v1/transactions/{transaction_id}: Modify an existing Transaction (customer, date, or items),
  automatically recalculating any active percentage discount on open windows (`PRICE_CORRECTION`).
- POST /api/v1/transactions/{transaction_id}/close: Explicitly close a Transaction's redemption window
  from LTDB UI (`MANUAL_UI`), triggering `post_purchase_summary` WhatsApp dispatch and GDPR wipe.
"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from src.core.auth import get_current_user, require_cassa_or_admin
from src.core.database import get_db
from src.core.logger import get_logger
from src.core.request_context import AuthUser
from src.schemas.crm import (
    TransactionCreateRequest,
    TransactionFromExcelSalesRequest,
    TransactionOut,
    TransactionUnlinkCustomerResponse,
    TransactionUpdateRequest,
)
from src.services import loyalty_service
from src.services.customer_onboarding_service import CustomerNotFoundError
from src.services.loyalty_service import TransactionNotFoundError

logger = get_logger()

router = APIRouter(prefix="/api/v1/transactions", tags=["Transactions"])


@router.post(
    "",
    response_model=TransactionOut,
    status_code=status.HTTP_201_CREATED,
)
def create_transaction(
    payload: TransactionCreateRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Creates a new Transaction from LTDB UI (`LTDB_UI` origin, progressive `excel_row_index`)."""
    try:
        return loyalty_service.create_transaction(db=db, payload=payload)
    except CustomerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("transactions_router", "create_transaction", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/from-excel-sales",
    response_model=TransactionOut,
    status_code=status.HTTP_201_CREATED,
)
def create_transaction_from_excel_sales(
    payload: TransactionFromExcelSalesRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Groups one or more existing orphan `excel_sales` rows into a new Transaction."""
    try:
        return loyalty_service.create_transaction_from_excel_sales(db=db, payload=payload)
    except CustomerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution(
            "transactions_router", "create_transaction_from_excel_sales", "err", exc=exc
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.get(
    "/{transaction_id}",
    response_model=TransactionOut,
    status_code=status.HTTP_200_OK,
)
def get_transaction(
    transaction_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(get_current_user),
):
    """Returns full details of a Transaction including economic aggregates, items, and ledger."""
    try:
        return loyalty_service.get_transaction_detail(db=db, transaction_id=transaction_id)
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except Exception as exc:
        logger.log_execution("transactions_router", "get_transaction", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.patch(
    "/{transaction_id}",
    response_model=TransactionOut,
    status_code=status.HTTP_200_OK,
)
def update_transaction(
    transaction_id: str,
    payload: TransactionUpdateRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """Modifies an existing Transaction and recalculates spread discount / ledger delta."""
    try:
        return loyalty_service.update_transaction(
            db=db,
            transaction_id=transaction_id,
            payload=payload,
        )
    except (TransactionNotFoundError, CustomerNotFoundError) as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("transactions_router", "update_transaction", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{transaction_id}/close",
    response_model=TransactionOut,
    status_code=status.HTTP_200_OK,
)
def close_transaction_endpoint(
    transaction_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Explicitly closes a Transaction's discount redemption window (`MANUAL_UI`), sending the
    post-purchase WhatsApp confirmation summary and scheduling GDPR cleanup of Col O / Col P.
    """
    try:
        return loyalty_service.close_transaction_from_ui(db=db, transaction_id=transaction_id)
    except TransactionNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("transactions_router", "close_transaction", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{transaction_id}/unlink-customer",
    response_model=TransactionUnlinkCustomerResponse,
    status_code=status.HTTP_200_OK,
)
def unlink_customer_and_split_endpoint(
    transaction_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Unlinks the customer from an open Transaction, restores pre-loyalty prices, releases any
    applied loyalty discount, and splits all rows into standalone unlinked sales.
    """
    try:
        return loyalty_service.unlink_customer_and_split_transaction(
            db=db,
            transaction_id=transaction_id,
        )
    except TransactionNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("transactions_router", "unlink_customer_and_split", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post(
    "/{transaction_id}/items/{sale_id}/detach",
    response_model=TransactionOut,
    status_code=status.HTTP_200_OK,
)
def detach_transaction_item_endpoint(
    transaction_id: str,
    sale_id: str,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Detaches a single `ExcelSale` row from an open multi-row Transaction ("Separa transazione"),
    converting it into a standalone unlinked sale and recalculating any active discount from scratch
    on the remaining rows.
    """
    try:
        return loyalty_service.detach_item_from_transaction(
            db=db,
            transaction_id=transaction_id,
            sale_id=sale_id,
        )
    except TransactionNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        db.rollback()
        logger.log_execution("transactions_router", "detach_transaction_item", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
