from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Body
from sqlalchemy.orm import Session
from pydantic import BaseModel
from datetime import date
import time

from src.core.database import get_db
from src.core.config import settings
from src.core.auth import require_cassa_or_admin
from src.core.request_context import AuthUser
from src.services import excel_synchronization_service
from src.core.logger import get_logger

from src.schemas.excel_sales import (
    ExcelAgentConfigResponse,
    ExcelAgentConfigData,
    ExcelPushBatchRequest,
    ExcelPushBatchResponse,
    ExcelSaleUpdateRequest,
)
from src.services.excel_synchronization_service import (
    HistoricalFileError,
    MassOverwriteError,
)

logger = get_logger()

edge_router = APIRouter(prefix="/api/v1/excel-synchronization", tags=["Excel Edge Synchronization"])
router = APIRouter(prefix="/api/v1/excel-synchronization", tags=["Excel Synchronization"])


@edge_router.get("/agent-config", response_model=ExcelAgentConfigResponse, status_code=status.HTTP_200_OK)
def get_agent_config():
    """
    Returns runtime configuration parameters for the standalone edge agent.
    """
    try:
        config_data = excel_synchronization_service.get_agent_config()
        logger.log_execution("excel_synchronization_router", "get_agent_config", "ok")
        return ExcelAgentConfigResponse(status="success", data=ExcelAgentConfigData(**config_data))
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_agent_config", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@edge_router.post("/push-batch", response_model=ExcelPushBatchResponse, status_code=status.HTTP_200_OK)
def push_batch(
    payload: ExcelPushBatchRequest,
    db: Session = Depends(get_db)
):
    """
    Receives pushed sales rows from the standalone edge agent, validates them,
    and updates/inserts them into the database idempotently.
    """
    target_date = payload.date or date.today()
    start_time = time.time()
    try:
        result = excel_synchronization_service.ingest_pushed_sales(
            db=db,
            rows=payload.rows,
            target_date=target_date,
            agent_status=payload.agent_status.model_dump() if payload.agent_status is not None else None,
        )
        latency_ms = int((time.time() - start_time) * 1000)
        push_log_kwargs: Dict[str, Any] = {
            "path": "/api/v1/excel-synchronization/push-batch",
            "latency_ms": latency_ms,
            "confirmed_count": len(result["confirmed_row_indexes"]),
            "inserted_count": len(result["inserted_ids"]),
        }
        if result.get("created_count", 0) > 0 or result.get("updated_count", 0) > 0:
            push_log_kwargs["payload"] = payload.model_dump(mode="json")
        if result.get("full_state") is not None:
            push_log_kwargs["full_state"] = result["full_state"].model_dump(mode="json")
        logger.log_execution(
            "excel_synchronization_router",
            "push_batch",
            "ok",
            **push_log_kwargs,
        )
        return ExcelPushBatchResponse(
            status="success",
            message=f"Successfully processed {len(result['confirmed_row_indexes'])} rows",
            confirmed_row_indexes=result["confirmed_row_indexes"],
            inserted_ids=result["inserted_ids"],
            full_state=result.get("full_state"),
            agent_commands=result.get("agent_commands", []),
            has_active_transaction=bool(result.get("has_active_transaction", False)),
        )
    except HistoricalFileError as e:
        db.rollback()
        logger.log_execution("excel_synchronization_router", "push_batch_historical_rejected", "warning",
                             error=str(e), matched_date=str(e.matched_date),
                             payload=payload.model_dump(mode="json"))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e)
        )
    except MassOverwriteError as e:
        db.rollback()
        logger.log_execution("excel_synchronization_router", "push_batch_mass_overwrite_rejected", "warning",
                             error=str(e), overwritten_count=e.overwritten_count, threshold=e.threshold,
                             payload=payload.model_dump(mode="json"))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e)
        )
    except Exception as e:
        db.rollback()
        logger.log_execution("excel_synchronization_router", "push_batch", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/poll-rows", status_code=status.HTTP_200_OK)
def poll_rows(
    file_path: Optional[str] = Body(None),
    target_date: Optional[date] = Body(None),
    db: Session = Depends(get_db)
):
    """
    Manually triggers Excel ingestion for testing purposes, bypassing the polling loop.
    """
    path_to_use = file_path or settings.EXCEL_FILE_PATH
    date_to_use = target_date or date.today()
    
    if not path_to_use:
        raise HTTPException(status_code=400, detail="No excel file path configured or provided")
        
    start_time = time.time()
    try:
        inserted_ids = excel_synchronization_service.ingest_daily_sales(db, path_to_use, date_to_use)
        latency_ms = int((time.time() - start_time) * 1000)
        logger.log_execution("excel_synchronization_router", "poll_rows", "ok", 
                             path="/api/v1/excel-synchronization/poll-rows", latency_ms=latency_ms,
                             inserted_count=len(inserted_ids))
        return {
            "status": "success", 
            "message": f"Processed {len(inserted_ids)} new rows from Excel",
            "inserted_ids": inserted_ids
        }
    except Exception as e:
        db.rollback()
        logger.log_execution("excel_synchronization_router", "poll_rows", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/force-sync", status_code=status.HTTP_200_OK)
def force_agent_sync(
    _current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Queues a `force_sync` remote command for the standalone Edge Agent so that on its
    next Control Poll it clears its daily hash cache and performs a full rescan & push.
    Accessible to 'cassa' operators and 'admin' users.
    """
    try:
        cmd = {"command": "force_sync"}
        excel_synchronization_service.enqueue_agent_command(cmd)
        logger.log_execution("excel_synchronization_router", "force_agent_sync", "ok")
        return {
            "status": "success",
            "message": "Comando force_sync accodato per l'Edge Agent.",
            "queued_command": cmd,
        }
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "force_agent_sync", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/status", status_code=status.HTTP_200_OK)
def get_sync_status():
    """
    Returns the current status of the background polling loop.
    """
    try:
        status_data = excel_synchronization_service.get_sync_status()
        return {"status": "success", "data": status_data}
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_sync_status", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/pending-sales", status_code=status.HTTP_200_OK)
def get_pending_sales(
    target_date: Optional[date] = None,
    db: Session = Depends(get_db)
):
    """
    Returns a list of all orphan and unprocessable Excel sales records for the specified date.
    If no date is specified, it returns the records for the current date.
    """
    try:
        sales = excel_synchronization_service.get_pending_sales(db, target_date)
        return {"status": "success", "data": sales}
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_pending_sales", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/daily-sales", status_code=status.HTTP_200_OK)
def get_daily_sales(
    target_date: date,
    db: Session = Depends(get_db)
):
    """
    Returns a list of all Excel sales records for the specified date.
    """
    try:
        sales = excel_synchronization_service.get_daily_sales(db, target_date)
        return {"status": "success", "data": sales}
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_daily_sales", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/reconciliation-candidates", status_code=status.HTTP_200_OK)
async def get_reconciliation_candidates(
    search_code: str,
    is_exchange: bool = False,
    db: Session = Depends(get_db)
):
    """
    Gets reconciliation candidates grouped by color (FIFO order) using unified search.
    """
    try:
        candidates = await excel_synchronization_service.find_candidates_async(db, search_code, is_exchange)
        if not candidates:
            raise HTTPException(status_code=404, detail="No reconciliation candidates found")
        return {"status": "success", "data": candidates}
    except HTTPException:
        raise
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_reconciliation_candidates", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))

class ReconcileRequest(BaseModel):
    article_id: str

@router.post("/reconcile/{sale_id}", status_code=status.HTTP_200_OK)
def reconcile_sale(
    sale_id: str,
    request: ReconcileRequest,
    db: Session = Depends(get_db)
):
    """
    Reconciles an ExcelSale with a physical WMS Article (dual-write transaction).
    """
    try:
        result = excel_synchronization_service.reconcile_sale(db, sale_id, request.article_id)
        return result
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.log_execution("excel_synchronization_router", "reconcile_sale", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/aggregations", status_code=status.HTTP_200_OK)
def get_daily_aggregations(
    target_date: date,
    db: Session = Depends(get_db)
):
    """
    Returns Excel-like sales aggregations and PnL for the specified date.
    """
    try:
        aggregations = excel_synchronization_service.get_daily_aggregations(db, target_date)
        return {"status": "success", "data": aggregations}
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_daily_aggregations", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history", status_code=status.HTTP_200_OK)
def get_historical_aggregations(
    target_date: date,
    db: Session = Depends(get_db)
):
    """
    Returns 7-day (total + categories) and 30-day (total only) historical sales aggregations
    starting from target_date backwards.
    """
    try:
        history = excel_synchronization_service.get_historical_aggregations(db, target_date)
        return {"status": "success", "data": history}
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_historical_aggregations", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sale-detail/{sale_id}", status_code=status.HTTP_200_OK)
def get_sale_detail(
    sale_id: str,
    db: Session = Depends(get_db)
):
    """
    Returns the details of a reconciled sale, including inventory.
    """
    try:
        detail = excel_synchronization_service.get_sale_detail(db, sale_id)
        return detail
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.log_execution("excel_synchronization_router", "get_sale_detail", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/sales/{sale_id}", status_code=status.HTTP_200_OK)
def update_excel_sale(
    sale_id: str,
    payload: ExcelSaleUpdateRequest,
    db: Session = Depends(get_db),
    current_user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Updates an existing sale row from the LTDB Sales page UI, recalculating loyalty points/discounts
    and ensuring the change is propagated to Excel on the next forwarder sync cycle.
    """
    try:
        updated = excel_synchronization_service.update_excel_sale_from_ui(
            db=db,
            sale_id=sale_id,
            payload=payload,
        )
        return {"status": "success", "data": updated}
    except LookupError as e:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        db.rollback()
        logger.log_execution("excel_synchronization_router", "update_excel_sale", "err", exc=e)
        raise HTTPException(status_code=500, detail=str(e))

