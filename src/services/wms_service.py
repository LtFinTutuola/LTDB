from typing import List, Optional
from datetime import date
from sqlalchemy.orm import Session
from src.repositories.base import BaseRepository
from src.repositories.wms_repo import wms_repo
from src.schemas.wms import BatchCreate, ArticleCreate, StockUpdate, SupplierCreate
from src.models.wms import Batch, ArticleStatus, Supplier, MovementReason
from src.core.logger import get_logger

logger = get_logger()

batch_repo = BaseRepository[Batch, BatchCreate, BatchCreate](Batch)
supplier_repo = BaseRepository[Supplier, SupplierCreate, SupplierCreate](Supplier)


def _get_or_create_movement_reason(db: Session, code: str, sign: int) -> MovementReason:
    """Returns an existing MovementReason by code or creates it on-demand."""
    existing = db.query(MovementReason).filter(MovementReason.code == code).first()
    if existing:
        return existing
    reason = MovementReason(code=code, sign=sign)
    db.add(reason)
    db.flush()
    return reason


def register_manual_status_movement(
    db: Session,
    article_id: str,
    reason_code: str,
    sign: int,
    notes: str,
    commit_changes: bool = False,
) -> None:
    """
    Records an explicit ArticleMovement when a physical article's availability
    is manually changed in Warehouse (e.g. MANUAL_UNLOAD / MANUAL_REACTIVATION).
    """
    reason = _get_or_create_movement_reason(db, code=reason_code, sign=sign)
    movement_in = StockUpdate(
        article_id=str(article_id),
        reason_id=str(reason.id),
        notes=notes,
    )
    wms_repo.add_movement(db, movement_in=movement_in, commit_changes=commit_changes)

def register_inbound_movement(
    db: Session, 
    job_id: str, 
    blueprint_id: str, 
    quantity: int, 
    supplier_code: Optional[str] = None,
    ean: Optional[str] = None,
    eans: Optional[List[Optional[str]]] = None,
    colors: Optional[list[str]] = None,
    commit_changes: bool = True
) -> List[str]:
    """
    Registers an inbound warehouse movement by creating a batch (if not exists for job_id)
    and creating the specified quantity of physical articles.
    If `eans` is provided, its length must match `quantity` and each physical piece
    receives its corresponding individual EAN.
    """
    if eans is not None and len(eans) != quantity:
        raise ValueError(
            f"Length of 'eans' ({len(eans)}) must match 'quantity' ({quantity})."
        )
    # Create or get Dummy Supplier
    dummy_supplier_name = "DUMMY_SUPPLIER"
    existing_supplier = db.query(Supplier).filter(Supplier.company_name == dummy_supplier_name).first()
    if existing_supplier:
        supplier_id = str(existing_supplier.id)
    else:
        supplier_in = SupplierCreate(company_name=dummy_supplier_name)
        new_supplier = supplier_repo.create(db, obj_in=supplier_in, commit_changes=False)
        supplier_id = str(new_supplier.id)
        
    # Create or get Dummy Reason
    dummy_reason_code = "INGESTION"
    existing_reason = db.query(MovementReason).filter(MovementReason.code == dummy_reason_code).first()
    if existing_reason:
        reason_id = str(existing_reason.id)
    else:
        new_reason = MovementReason(code=dummy_reason_code, sign=1)
        db.add(new_reason)
        db.flush()
        reason_id = str(new_reason.id)
    
    # Check if batch exists
    existing_batch = db.query(Batch).filter(Batch.delivery_note_number == f"DDT-{job_id}").first()
    if existing_batch:
        batch_id = str(existing_batch.id)
    else:
        batch_in = BatchCreate(
            supplier_id=supplier_id,
            delivery_note_number=f"DDT-{job_id}",
            document_date=date.today()
        )
        new_batch = batch_repo.create(db, obj_in=batch_in, commit_changes=False)
        batch_id = str(new_batch.id)
    
    article_ids = []
    default_clean_ean = (str(ean).strip() or None) if ean is not None else None
    for idx in range(quantity):
        if eans is not None:
            raw_piece_ean = eans[idx]
            piece_ean = (str(raw_piece_ean).strip() or None) if raw_piece_ean is not None else None
        else:
            piece_ean = default_clean_ean
        article_in = ArticleCreate(
            article_blueprint_id=blueprint_id,
            batch_id=batch_id,
            supplier_code=supplier_code,
            ean=piece_ean,
            colors=colors,
            status=ArticleStatus.AVAILABLE
        )
        new_article = wms_repo.create(db, obj_in=article_in, commit_changes=False)
        article_ids.append(str(new_article.id))
        
        # Add movement
        movement_in = StockUpdate(
            article_id=str(new_article.id),
            reason_id=reason_id,
            notes="Inbound from Data Ingestion"
        )
        wms_repo.add_movement(db, movement_in=movement_in, commit_changes=False)
        
    if commit_changes:
        db.commit()
    else:
        db.flush()
        
    logger.log_execution("wms_service", "wms_movement_registered", "ok", 
                         batch_id=batch_id, 
                         blueprint_id=blueprint_id, 
                         quantity_requested=quantity, 
                         articles_created=len(article_ids), 
                         article_ids=article_ids)
    return article_ids
