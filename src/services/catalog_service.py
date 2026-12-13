"""
src/services/catalog_service.py
--------------------------------
Service for direct (non-staging) catalog mutations.
Supports patching a confirmed ArticleBlueprint's mutable fields
and optionally regenerating its embedding vector.
"""
from datetime import date, datetime
from typing import List, Optional
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from src.models.pim import ArticleBlueprint, Brand, Category, ArticlePhoto
from src.models.wms import Article, Batch, Supplier, ArticleStatus, ArticlePrice, ArticleMovement
from src.models.sales import SaleLine
from src.models.excel_sales import ExcelSale
from sqlalchemy import func, inspect, text
from src.repositories.pim_repo import pim_repo
from src.schemas.catalog import (
    CatalogUpdateRequest,
    CatalogUpdateResponse,
    CatalogDeleteResponse,
    SearchResultItem,
)
from src.agents.llm_client import LLMClient
from src.core.logger import get_logger
from src.services.search_service import invalidate_search_cache

logger = get_logger()

# Fields whose change triggers embedding regeneration
_DESCRIPTIVE_FIELDS = {"article_name", "description", "extended_description", "tags", "materials"}


def update_blueprint(db: Session, blueprint_id: str, request: CatalogUpdateRequest) -> CatalogUpdateResponse:
    """
    Apply a partial update to a confirmed ArticleBlueprint (and optionally its Article codes).

    - Only fields explicitly set in the request are modified.
    - tags, if provided, must be a non-empty list.
    - materials can be an empty list or populated list, aligned with staging.
    - If any descriptive field changes, the embedding is regenerated synchronously.
      Embedding failure is non-blocking (logged but does not abort the update).
    """
    logger.log_execution("catalog_service", "update_blueprint_start", "ok",
                         blueprint_id=blueprint_id)

    # --- Fetch ---
    bp: ArticleBlueprint | None = db.query(ArticleBlueprint).filter(
        ArticleBlueprint.id == blueprint_id
    ).first()
    if not bp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Blueprint '{blueprint_id}' not found in the catalog."
        )

    update_data = request.model_dump(exclude_unset=True)
    target_color = update_data.pop("color", None)

    has_vendor_code = "vendor_code" in update_data
    new_vendor_code = update_data.pop("vendor_code", None)
    has_barcode = "barcode" in update_data
    new_barcode = update_data.pop("barcode", None)
    has_articles = "articles" in update_data
    articles_update = update_data.pop("articles", None)
    has_removed_ids = "removed_article_ids" in update_data
    removed_article_ids = update_data.pop("removed_article_ids", None)
    removed_ids_set = {
        str(rid).strip()
        for rid in (removed_article_ids or [])
        if rid is not None and str(rid).strip()
    }

    has_new_color = "new_color" in update_data
    new_color = update_data.pop("new_color", None)
    has_colors = "colors" in update_data
    new_colors_list = update_data.pop("colors", None)

    has_category = "category_name" in update_data
    has_sub_category = "sub_category_name" in update_data
    category_name = update_data.pop("category_name", None)
    sub_category_name = update_data.pop("sub_category_name", None)

    has_quantity = "quantity" in update_data
    new_quantity = update_data.pop("quantity", None)

    wants_color_update = False
    cleaned_new_colors: list[str] = []
    if has_colors and isinstance(new_colors_list, list):
        cleaned_new_colors = [str(c).strip().lower() for c in new_colors_list if str(c).strip()]
        wants_color_update = True
    elif has_new_color:
        if new_color is not None and str(new_color).strip():
            cleaned_new_colors = [s.strip().lower() for s in str(new_color).split(',') if s.strip()]
        else:
            cleaned_new_colors = []
        wants_color_update = True
    elif target_color is not None and not has_quantity and not has_removed_ids and not has_vendor_code and not has_barcode and not has_articles and not has_category and not has_sub_category and not update_data:
        cleaned_new_colors = [s.strip().lower() for s in str(target_color).split(',') if s.strip()]
        wants_color_update = True

    if (not update_data and not has_vendor_code and not has_barcode and not has_articles
            and not has_removed_ids and not has_category and not has_sub_category
            and not has_quantity and not wants_color_update):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields provided for update."
        )

    if "article_name" in update_data:
        if not update_data["article_name"] or not str(update_data["article_name"]).strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Il campo 'article_name' non può essere vuoto."
            )
        clean_name = str(update_data["article_name"]).strip()
        if target_color and str(target_color).strip().lower() != "unknown":
            suffix = f" - {str(target_color).strip()}"
            if clean_name.lower().endswith(suffix.lower()):
                clean_name = clean_name[:-len(suffix)].strip()
        if wants_color_update and cleaned_new_colors:
            suffix_new = f" - {cleaned_new_colors[0]}"
            if clean_name.lower().endswith(suffix_new.lower()):
                clean_name = clean_name[:-len(suffix_new)].strip()
        update_data["article_name"] = clean_name

    # --- Prevent description loss ---
    if "description" in update_data and not update_data["description"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Il campo 'description' non può essere vuoto o nullo durante un aggiornamento."
        )

    # --- Validate lists ---
    if "tags" in update_data and not update_data["tags"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'tags' must be a non-empty list."
        )

    # --- Apply blueprint fields ---
    should_regenerate_embedding = False
    updated_fields_list = list(update_data.keys())
    for field, value in update_data.items():
        setattr(bp, field, value)
        if field in _DESCRIPTIVE_FIELDS:
            should_regenerate_embedding = True

    # --- Apply category & sub-category ---
    if has_category or has_sub_category:
        clean_cat = category_name.strip() if category_name and isinstance(category_name, str) else None
        clean_sub = sub_category_name.strip() if sub_category_name and isinstance(sub_category_name, str) else None

        target_cat = None
        if clean_sub:
            sub_candidates = db.query(Category).filter(
                Category.parent_id.isnot(None),
                (func.lower(Category.name) == clean_sub.lower()) | (func.lower(Category.description) == clean_sub.lower())
            ).all()
            if clean_cat:
                for sc in sub_candidates:
                    parent = db.query(Category).filter(Category.id == sc.parent_id).first()
                    if parent and (parent.name.lower() == clean_cat.lower() or parent.description.lower() == clean_cat.lower()):
                        target_cat = sc
                        break
            if not target_cat and sub_candidates:
                target_cat = sub_candidates[0]
        elif clean_cat:
            macro = db.query(Category).filter(
                Category.parent_id.is_(None),
                (func.lower(Category.name) == clean_cat.lower()) | (func.lower(Category.description) == clean_cat.lower())
            ).first()
            if macro:
                target_cat = macro

        bp.category_id = target_cat.id if target_cat else None
        should_regenerate_embedding = True
        updated_fields_list.append("category")

    newly_activated_articles: list[Article] = []
    code_updated_available_article_ids: set[str] = set()

    brand_obj = bp.brand or (
        db.query(Brand).filter(Brand.id == bp.brand_id).first() if bp.brand_id else None
    )
    brand_has_ean = bool(brand_obj.has_ean) if brand_obj is not None else True

    def _resolve_variant_articles() -> tuple[list[Article], list[Article], Optional[str]]:
        all_arts = db.query(Article).filter(Article.article_blueprint_id == bp.id).all()
        if target_color and str(target_color).strip().lower() != "unknown":
            n_col = str(target_color).strip().lower()
            t_arts = [
                a for a in all_arts
                if n_col in [str(c).strip().lower() for c in (a.colors or [])]
            ]
        else:
            t_arts = all_arts
            n_col = None
        if not t_arts and all_arts:
            t_arts = all_arts
        return all_arts, t_arts, n_col

    # --- Preventive EAN Validation (Option A: strict per-piece EAN when brand.has_ean == True) ---
    if has_quantity or has_articles or has_removed_ids or has_barcode:
        if has_quantity and (new_quantity is None or new_quantity < 0):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La quantità deve essere un numero intero non negativo."
            )

        all_bp_articles, pre_target_articles, _ = _resolve_variant_articles()
        pre_available = [a for a in pre_target_articles if a.status == ArticleStatus.AVAILABLE]
        remaining_after_explicit_removal = [
            a for a in pre_available if str(a.id) not in removed_ids_set
        ]

        final_qty = new_quantity if has_quantity else len(remaining_after_explicit_removal)

        if brand_has_ean and final_qty > 0:
            ean_error_detail = (
                "Tutti i pezzi in giacenza devono avere un codice EAN/barcode valorizzato per questo brand."
            )
            bp_articles_by_id = {str(a.id): a for a in all_bp_articles}

            # Simulate which existing AVAILABLE articles would be deactivated (explicit + FIFO fallback)
            sim_deactivated_ids = set(removed_ids_set)
            sim_diff = final_qty - len(remaining_after_explicit_removal)
            if sim_diff < 0:
                sim_sorted_avail = sorted(
                    remaining_after_explicit_removal,
                    key=lambda a: (1 if (a.ean and str(a.ean).strip()) else 0, a.created_at or datetime.min),
                )
                for art in sim_sorted_avail[:abs(sim_diff)]:
                    sim_deactivated_ids.add(str(art.id))

            if has_articles and isinstance(articles_update, list):
                existing_updated_map: dict[str, Optional[str]] = {}
                new_entries_eans: list[Optional[str]] = []
                for entry in articles_update:
                    entry_id = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", None)
                    entry_bc = entry.get("barcode") if isinstance(entry, dict) else getattr(entry, "barcode", None)
                    clean_ean = str(entry_bc).strip() if entry_bc and str(entry_bc).strip() else None
                    if entry_id and str(entry_id).strip() in bp_articles_by_id:
                        eid = str(entry_id).strip()
                        if eid not in sim_deactivated_ids:
                            existing_updated_map[eid] = clean_ean
                    else:
                        if not entry_id or str(entry_id).strip() not in sim_deactivated_ids:
                            new_entries_eans.append(clean_ean)

                # Every surviving existing AVAILABLE article must end up with a non-empty EAN
                surviving_existing = [
                    a for a in pre_available if str(a.id) not in sim_deactivated_ids
                ]
                for art in surviving_existing:
                    aid = str(art.id)
                    resulting_ean = (
                        existing_updated_map[aid]
                        if aid in existing_updated_map
                        else (art.ean.strip() if art.ean and str(art.ean).strip() else None)
                    )
                    if not resulting_ean:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=ean_error_detail,
                        )

                needed_new_count = max(0, final_qty - len(surviving_existing))
                if len(new_entries_eans) < needed_new_count:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=ean_error_detail,
                    )
                for new_ean in new_entries_eans[:needed_new_count]:
                    if not new_ean:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=ean_error_detail,
                        )
            else:
                explicit_scalar_ean = (
                    new_barcode.strip()
                    if (has_barcode and new_barcode and str(new_barcode).strip())
                    else None
                )
                if has_barcode and not explicit_scalar_ean:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=ean_error_detail,
                    )

                surviving_existing = [
                    a for a in pre_available if str(a.id) not in sim_deactivated_ids
                ]
                for art in surviving_existing:
                    eff_ean = explicit_scalar_ean or (
                        art.ean.strip() if art.ean and str(art.ean).strip() else None
                    )
                    if not eff_ean:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=ean_error_detail,
                        )

                if sim_diff > 0:
                    eligible_unavail = [
                        a for a in pre_target_articles
                        if a.status == ArticleStatus.UNAVAILABLE and str(a.id) not in removed_ids_set
                    ]
                    eligible_unavail.sort(key=lambda a: a.created_at or datetime.min, reverse=True)
                    num_react = min(sim_diff, len(eligible_unavail))
                    for react_art in eligible_unavail[:num_react]:
                        eff_ean = explicit_scalar_ean or (
                            react_art.ean.strip() if react_art.ean and str(react_art.ean).strip() else None
                        )
                        if not eff_ean:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail=ean_error_detail,
                            )
                    rem_new = sim_diff - num_react
                    if rem_new > 0 and not explicit_scalar_ean:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=ean_error_detail,
                        )

    # Extract pending new piece barcodes upfront when `articles` list is provided
    pending_new_barcodes: list[Optional[str]] = []
    existing_article_ean_updates: dict[str, Optional[str]] = {}
    if has_articles and isinstance(articles_update, list):
        existing_bp_ids = {
            str(a.id)
            for a in db.query(Article.id).filter(Article.article_blueprint_id == bp.id).all()
        }
        for entry in articles_update:
            entry_id = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", None)
            entry_bc = entry.get("barcode") if isinstance(entry, dict) else getattr(entry, "barcode", None)
            clean_ean = str(entry_bc).strip() if entry_bc and str(entry_bc).strip() else None
            clean_id = str(entry_id).strip() if entry_id and str(entry_id).strip() else None
            if clean_id and clean_id in existing_bp_ids:
                if clean_id not in removed_ids_set:
                    existing_article_ean_updates[clean_id] = clean_ean
            else:
                pending_new_barcodes.append(clean_ean)

    # --- Apply explicit per-piece removals (`removed_article_ids`) ---
    if removed_ids_set:
        from src.services.wms_service import register_manual_status_movement
        _, target_articles_for_removal, _ = _resolve_variant_articles()
        removed_any = False
        for art in target_articles_for_removal:
            if str(art.id) in removed_ids_set and art.status == ArticleStatus.AVAILABLE:
                art.status = ArticleStatus.UNAVAILABLE
                register_manual_status_movement(
                    db=db,
                    article_id=str(art.id),
                    reason_code="MANUAL_UNLOAD",
                    sign=-1,
                    notes="Scarico manuale singola unità da Magazzino",
                    commit_changes=False,
                )
                removed_any = True
        if removed_any and not has_quantity and "quantity" not in updated_fields_list:
            updated_fields_list.append("quantity")

    # --- Apply quantity (available stock) ---
    if has_quantity:
        articles, target_articles, norm_color = _resolve_variant_articles()
        available_articles = [a for a in target_articles if a.status == ArticleStatus.AVAILABLE]
        current_stock = len(available_articles)
        diff = new_quantity - current_stock

        if diff > 0:
            sup_code = (
                (new_vendor_code.strip() if new_vendor_code and new_vendor_code.strip() else None)
                or next((a.supplier_code for a in target_articles if a.supplier_code), None)
            )
            unavailable_articles = [
                a for a in target_articles
                if a.status == ArticleStatus.UNAVAILABLE and str(a.id) not in removed_ids_set
            ]
            unavailable_articles.sort(key=lambda a: a.created_at or datetime.min, reverse=True)
            num_to_reactivate = min(diff, len(unavailable_articles))
            if num_to_reactivate > 0:
                from src.services.wms_service import register_manual_status_movement
            for idx_react, art in enumerate(unavailable_articles[:num_to_reactivate]):
                art.status = ArticleStatus.AVAILABLE
                if sup_code and not art.supplier_code:
                    art.supplier_code = sup_code
                if has_articles and idx_react < len(pending_new_barcodes):
                    react_ean = pending_new_barcodes[idx_react]
                    if react_ean is not None:
                        art.ean = react_ean
                register_manual_status_movement(
                    db=db,
                    article_id=str(art.id),
                    reason_code="MANUAL_REACTIVATION",
                    sign=1,
                    notes="Ripristino manuale unità da Magazzino",
                    commit_changes=False,
                )
                newly_activated_articles.append(art)

            remaining_diff = diff - num_to_reactivate
            if remaining_diff > 0:
                from src.services.wms_service import register_inbound_movement
                if wants_color_update:
                    color_list = cleaned_new_colors if cleaned_new_colors else None
                elif norm_color:
                    color_list = [norm_color]
                else:
                    color_list = target_articles[0].colors if target_articles and target_articles[0].colors else None

                if has_articles:
                    slice_eans = pending_new_barcodes[num_to_reactivate : num_to_reactivate + remaining_diff]
                    if len(slice_eans) < remaining_diff:
                        slice_eans = slice_eans + [None] * (remaining_diff - len(slice_eans))
                    created_ids = register_inbound_movement(
                        db=db,
                        job_id=f"manual-{str(bp.id)[:8]}",
                        blueprint_id=str(bp.id),
                        quantity=remaining_diff,
                        supplier_code=sup_code,
                        eans=slice_eans,
                        colors=color_list,
                        commit_changes=False,
                    )
                else:
                    ean_code = (
                        new_barcode.strip()
                        if (has_barcode and new_barcode and new_barcode.strip())
                        else None
                    )
                    created_ids = register_inbound_movement(
                        db=db,
                        job_id=f"manual-{str(bp.id)[:8]}",
                        blueprint_id=str(bp.id),
                        quantity=remaining_diff,
                        supplier_code=sup_code,
                        ean=ean_code,
                        colors=color_list,
                        commit_changes=False,
                    )
                if created_ids:
                    created_map = {
                        str(a.id): a
                        for a in db.query(Article).filter(Article.id.in_(created_ids)).all()
                    }
                    for cid in created_ids:
                        if str(cid) in created_map:
                            newly_activated_articles.append(created_map[str(cid)])
        elif diff < 0:
            from src.services.wms_service import register_manual_status_movement
            # Deactivate pieces without EAN first, then oldest to newest (FIFO)
            available_articles.sort(
                key=lambda a: (1 if (a.ean and str(a.ean).strip()) else 0, a.created_at or datetime.min)
            )
            to_deactivate = available_articles[:abs(diff)]
            for art in to_deactivate:
                art.status = ArticleStatus.UNAVAILABLE
                register_manual_status_movement(
                    db=db,
                    article_id=str(art.id),
                    reason_code="MANUAL_UNLOAD",
                    sign=-1,
                    notes="Riduzione quantità manuale da Magazzino",
                    commit_changes=False,
                )
        elif diff == 0 and not target_articles and new_quantity == 0:
            # When stock is 0 and no physical articles exist at all for this variant/blueprint,
            # persist a placeholder Article in UNAVAILABLE status to preserve variant codes
            from src.services.wms_service import register_inbound_movement
            sup_code = new_vendor_code.strip() if new_vendor_code and new_vendor_code.strip() else None
            ean_code = new_barcode.strip() if new_barcode and new_barcode.strip() else None
            if wants_color_update:
                color_list = cleaned_new_colors if cleaned_new_colors else None
            elif norm_color:
                color_list = [norm_color]
            else:
                color_list = None

            created_ids = register_inbound_movement(
                db=db,
                job_id=f"manual-{str(bp.id)[:8]}",
                blueprint_id=str(bp.id),
                quantity=1,
                supplier_code=sup_code,
                ean=ean_code,
                colors=color_list,
                commit_changes=False
            )
            for aid in created_ids:
                art_obj = db.query(Article).filter(Article.id == aid).first()
                if art_obj:
                    art_obj.status = ArticleStatus.UNAVAILABLE

        if "quantity" not in updated_fields_list:
            updated_fields_list.append("quantity")

    # --- Apply article variant fields (color / vendor_code / barcode / articles) ---
    if wants_color_update or has_vendor_code or (has_barcode and not has_articles) or (has_articles and articles_update):
        articles, target_articles, norm_color = _resolve_variant_articles()

        if not target_articles and (wants_color_update or has_vendor_code or (has_barcode and not has_articles)):
            from src.services.wms_service import register_inbound_movement
            sup_code = new_vendor_code.strip() if new_vendor_code and new_vendor_code.strip() else None
            ean_code = new_barcode.strip() if new_barcode and new_barcode.strip() else None
            c_list = cleaned_new_colors if cleaned_new_colors else ([norm_color] if norm_color else None)
            created_ids = register_inbound_movement(
                db=db,
                job_id=f"manual-{str(bp.id)[:8]}",
                blueprint_id=str(bp.id),
                quantity=1,
                supplier_code=sup_code,
                ean=ean_code,
                colors=c_list,
                commit_changes=False
            )
            for aid in created_ids:
                art_obj = db.query(Article).filter(Article.id == aid).first()
                if art_obj:
                    art_obj.status = ArticleStatus.UNAVAILABLE
            target_articles = db.query(Article).filter(Article.id.in_(created_ids)).all()
            articles = target_articles

        for art in target_articles:
            if wants_color_update:
                art.colors = cleaned_new_colors
            if has_vendor_code:
                new_sup_val = new_vendor_code.strip() if new_vendor_code and new_vendor_code.strip() else None
                if art.supplier_code != new_sup_val:
                    art.supplier_code = new_sup_val
                    if art.status == ArticleStatus.AVAILABLE:
                        code_updated_available_article_ids.add(str(art.id))
            if has_barcode and not has_articles:
                new_ean_val = new_barcode.strip() if new_barcode and new_barcode.strip() else None
                if art.ean != new_ean_val:
                    art.ean = new_ean_val
                    if art.status == ArticleStatus.AVAILABLE:
                        code_updated_available_article_ids.add(str(art.id))

        if has_articles and isinstance(articles_update, list):
            articles_by_id = {str(a.id): a for a in articles}
            for eid, clean_ean in existing_article_ean_updates.items():
                if eid in articles_by_id:
                    art_obj = articles_by_id[eid]
                    if art_obj.ean != clean_ean:
                        art_obj.ean = clean_ean
                        if art_obj.status == ArticleStatus.AVAILABLE:
                            code_updated_available_article_ids.add(str(art_obj.id))

            if "barcode" not in updated_fields_list:
                updated_fields_list.append("barcode")

        if wants_color_update:
            updated_fields_list.append("color")
            # Update photo canonical_color_name if matching old target_color
            old_norm_col = norm_color
            new_canonical = cleaned_new_colors[0] if cleaned_new_colors else None
            if old_norm_col and new_canonical and old_norm_col != new_canonical:
                old_photo = db.query(ArticlePhoto).filter(
                    ArticlePhoto.article_blueprint_id == bp.id,
                    func.lower(ArticlePhoto.canonical_color_name) == old_norm_col,
                ).first()
                if old_photo:
                    conflict = db.query(ArticlePhoto).filter(
                        ArticlePhoto.article_blueprint_id == bp.id,
                        func.lower(ArticlePhoto.canonical_color_name) == new_canonical,
                    ).first()
                    if not conflict:
                        old_photo.canonical_color_name = new_canonical
            elif not old_norm_col and new_canonical:
                unknown_photo = db.query(ArticlePhoto).filter(
                    ArticlePhoto.article_blueprint_id == bp.id,
                    func.lower(ArticlePhoto.canonical_color_name) == "unknown",
                ).first()
                if unknown_photo:
                    conflict = db.query(ArticlePhoto).filter(
                        ArticlePhoto.article_blueprint_id == bp.id,
                        func.lower(ArticlePhoto.canonical_color_name) == new_canonical,
                    ).first()
                    if not conflict:
                        unknown_photo.canonical_color_name = new_canonical

        if has_vendor_code:
            updated_fields_list.append("vendor_code")
        if has_barcode:
            updated_fields_list.append("barcode")

    # --- Auto-reconcile pending ORPHAN sales matching restored/added/code-updated AVAILABLE pieces ---
    reconcile_candidate_ids = {
        str(a.id) for a in newly_activated_articles if a.status == ArticleStatus.AVAILABLE
    } | code_updated_available_article_ids
    if reconcile_candidate_ids:
        db.flush()
        from src.services.excel_synchronization_service import reconcile_orphan_sales_for_articles
        reconcile_orphan_sales_for_articles(db, reconcile_candidate_ids)

    db.commit()
    db.refresh(bp)
    invalidate_search_cache()

    logger.log_execution("catalog_service", "update_blueprint_committed", "ok",
                         blueprint_id=blueprint_id, updated_fields=updated_fields_list)

    # --- Regenerate embedding (non-blocking) ---
    if should_regenerate_embedding:
        try:
            from src.services.pim_service import build_blueprint_embedding_text
            text_for_embedding = build_blueprint_embedding_text(db, bp)
            client = LLMClient()
            new_embedding = client.generate_embedding_sync(text_for_embedding)
            pim_repo.save_embedding(db, blueprint_id, new_embedding)
            logger.log_execution("catalog_service", "embedding_regenerated", "ok",
                                 blueprint_id=blueprint_id)
        except Exception as exc:
            logger.log_execution("catalog_service", "embedding_regeneration_failed", "err",
                                 exc=exc, blueprint_id=blueprint_id)

    return CatalogUpdateResponse(
        status="success",
        blueprint_id=blueprint_id,
        updated_fields=updated_fields_list,
    )


def delete_catalog_item(
    db: Session,
    blueprint_id: str,
    color: str | None = None,
) -> CatalogDeleteResponse:
    """
    Delete a specific color variant of an ArticleBlueprint (or the entire blueprint
    if `color` is omitted or no other color variants remain).
    Cleans up dependent ArticlePrice, ArticleMovement, SaleLine, ExcelSale, and ArticlePhoto records.
    """
    logger.log_execution(
        "catalog_service",
        "delete_catalog_item_start",
        "ok",
        blueprint_id=blueprint_id,
        color=color,
    )

    bp: ArticleBlueprint | None = (
        db.query(ArticleBlueprint).filter(ArticleBlueprint.id == blueprint_id).first()
    )
    if not bp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Blueprint '{blueprint_id}' not found in the catalog.",
        )

    all_articles = db.query(Article).filter(Article.article_blueprint_id == bp.id).all()

    norm_color = color.strip().lower() if color and color.strip() else None
    if norm_color and norm_color != "unknown":
        target_articles = [
            a for a in all_articles
            if norm_color in [str(c).strip().lower() for c in (a.colors or [])]
        ]
        db.query(ArticlePhoto).filter(
            ArticlePhoto.article_blueprint_id == bp.id,
            ArticlePhoto.canonical_color_name == norm_color,
        ).delete()
    else:
        target_articles = all_articles

    deleted_articles_count = len(target_articles)
    for art in target_articles:
        db.query(ArticlePrice).filter(ArticlePrice.article_id == art.id).delete()
        db.query(ArticleMovement).filter(ArticleMovement.article_id == art.id).delete()
        db.query(SaleLine).filter(SaleLine.article_id == art.id).delete()
        db.query(ExcelSale).filter(ExcelSale.article_id == art.id).update(
            {ExcelSale.article_id: None}
        )
        db.delete(art)

    db.flush()

    remaining_articles = (
        db.query(Article).filter(Article.article_blueprint_id == bp.id).count()
    )

    deleted_blueprint = False
    if not norm_color or norm_color == "unknown" or remaining_articles == 0:
        db.query(ArticlePhoto).filter(ArticlePhoto.article_blueprint_id == bp.id).delete()
        # Legacy table with an FK to article_blueprints and no ORM model: clean it up
        # explicitly (when present) to avoid FOREIGN KEY violations.
        if inspect(db.connection()).has_table("blueprint_embedding_meta"):
            db.execute(
                text("DELETE FROM blueprint_embedding_meta WHERE blueprint_id = :bp_id"),
                {"bp_id": bp.id},
            )
        db.delete(bp)
        deleted_blueprint = True

    db.commit()
    invalidate_search_cache()

    logger.log_execution(
        "catalog_service",
        "delete_catalog_item_committed",
        "ok",
        blueprint_id=blueprint_id,
        color=norm_color,
        deleted_blueprint=deleted_blueprint,
        deleted_articles_count=deleted_articles_count,
    )

    return CatalogDeleteResponse(
        blueprint_id=blueprint_id,
        deleted_blueprint=deleted_blueprint,
        deleted_articles_count=deleted_articles_count,
    )

def list_latest_items(
    db: Session,
    limit: int = 50,
    offset: int = 0,
    in_stock_only: bool = False,
    sort_by: str = "date",
    sort_dir: str = "desc",
) -> dict:
    from src.services.catalog_query_service import query_paginated_catalog_variants

    return query_paginated_catalog_variants(
        db=db,
        limit=limit,
        offset=offset,
        in_stock_only=in_stock_only,
        sort_by=sort_by,
        sort_dir=sort_dir,
    )
