from typing import List, Optional, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import func
from src.models.wms import Article, ArticleMovement, ArticlePrice, ArticleStatus
from src.models.pim import ArticleBlueprint
from src.schemas.wms import ArticleCreate, StockUpdate
from src.repositories.base import BaseRepository

class ArticleRepository(BaseRepository[Article, ArticleCreate, ArticleCreate]):
    def __init__(self):
        super().__init__(Article)

    def get_by_ean(self, db: Session, ean: str) -> List[Article]:
        return db.query(self.model).filter(self.model.ean == ean).all()

    def get_by_supplier_code(self, db: Session, supplier_code: str) -> List[Article]:
        return db.query(self.model).filter(self.model.supplier_code == supplier_code).all()

    def get_article_by_supplier_code_and_brand(
        self, db: Session, brand_id: str, supplier_code: str
    ) -> Optional[Article]:
        """
        Lookup an Article by its raw supplier_code (vendor code including color code),
        scoped to a specific brand via the ArticleBlueprint join.
        Used for Caso A photo resolution.
        """
        return (
            db.query(Article)
            .join(ArticleBlueprint, Article.article_blueprint_id == ArticleBlueprint.id)
            .filter(
                ArticleBlueprint.brand_id == brand_id,
                Article.supplier_code == supplier_code,
            )
            .first()
        )

    def get_articles_by_supplier_code_and_brand(
        self, db: Session, brand_id: str, supplier_code: str
    ) -> List[Article]:
        """
        Lookup all Articles by raw supplier_code scoped to a specific brand via ArticleBlueprint.
        Used by two-phase SQL lookup and color safeguard checks.
        """
        return (
            db.query(Article)
            .join(ArticleBlueprint, Article.article_blueprint_id == ArticleBlueprint.id)
            .filter(
                ArticleBlueprint.brand_id == brand_id,
                Article.supplier_code == supplier_code,
            )
            .order_by(Article.created_at.asc())
            .all()
        )

    def replace_color_across_brand_articles(
        self,
        db: Session,
        brand_id: str,
        old_colors: List[str],
        new_colors: List[str],
        commit_changes: bool = False,
    ) -> int:
        """
        Retroactively replace an erroneous color set across all WMS Articles of a brand
        and align associated ArticlePhoto.canonical_color_name values.
        """
        from src.core.logger import get_logger
        from src.models.pim import ArticlePhoto

        logger = get_logger()
        old_set = {str(c).strip().lower() for c in (old_colors or []) if c and str(c).strip()}
        new_list = list(dict.fromkeys(
            str(c).strip().lower() for c in (new_colors or []) if c and str(c).strip()
        ))
        if not brand_id or not old_set or not new_list or old_set == set(new_list):
            return 0

        articles = (
            db.query(Article)
            .join(ArticleBlueprint, Article.article_blueprint_id == ArticleBlueprint.id)
            .filter(ArticleBlueprint.brand_id == brand_id)
            .all()
        )

        updated_count = 0
        affected_bp_ids: set[str] = set()
        for art in articles:
            art_set = {str(c).strip().lower() for c in (art.colors or []) if c and str(c).strip()}
            if art_set == old_set:
                art.colors = list(new_list)
                updated_count += 1
                affected_bp_ids.add(str(art.article_blueprint_id))

        if affected_bp_ids:
            target_photo_color = new_list[0]
            photos = (
                db.query(ArticlePhoto)
                .filter(ArticlePhoto.article_blueprint_id.in_(list(affected_bp_ids)))
                .all()
            )
            by_bp: dict[str, list[ArticlePhoto]] = {}
            for ph in photos:
                by_bp.setdefault(str(ph.article_blueprint_id), []).append(ph)
            for bp_photos in by_bp.values():
                has_target = any(
                    (p.canonical_color_name or "").strip().lower() == target_photo_color
                    for p in bp_photos
                )
                for ph in bp_photos:
                    c_low = (ph.canonical_color_name or "").strip().lower()
                    if c_low in old_set and c_low != target_photo_color:
                        if has_target:
                            db.delete(ph)
                        else:
                            ph.canonical_color_name = target_photo_color
                            has_target = True

        if updated_count > 0:
            if commit_changes:
                db.commit()
            else:
                db.flush()
            logger.log_execution(
                "wms_repo",
                "retroactive_color_replaced",
                "ok",
                brand_id=brand_id,
                old_colors=sorted(old_set),
                new_colors=new_list,
                updated_count=updated_count,
            )
        return updated_count

    def get_current_stock(self, db: Session, article_id: str) -> int:
        """
        Calculates the aggregated physical stock by reading the append-only ledger.
        """
        result = (
            db.query(func.sum(ArticleMovement.reason.property.mapper.class_.sign)) # Needs explicit join
            .join(ArticleMovement.reason)
            .filter(ArticleMovement.article_id == article_id)
            .scalar()
        )
        return result or 0

    def add_movement(self, db: Session, movement_in: StockUpdate, commit_changes: bool = True) -> ArticleMovement:
        """
        Adds a new movement to the append-only ledger.
        """
        db_movement = ArticleMovement(
            article_id=movement_in.article_id,
            reason_id=movement_in.reason_id,
            notes=movement_in.notes
        )
        db.add(db_movement)
        if commit_changes:
            db.commit()
            db.refresh(db_movement)
        else:
            db.flush()
        return db_movement
    def _query_articles_matching_code(
        self,
        db: Session,
        search_code: str,
        target_status: Optional[ArticleStatus] = None,
    ) -> List[Article]:
        """
        Shared deterministic physical-article lookup for sales reconciliation and WMS code checks:
          1. Normalize Excel float/scientific artifacts via `normalize_excel_article_code`.
          2. Exact case-insensitive match on `Article.ean` or `Article.supplier_code`.
          3. Fallback: separator-stripped match on `Article.supplier_code` (both sides stripped,
             WITHOUT color mask or `ArticleBlueprint` lookup).
          4. Fallback: checksum-gated EAN-13 `LIKE` match (`13 <-> 24` digits, e.g. Armani Exchange).
        """
        from sqlalchemy import and_, or_, func
        from src.utils.article_code_normalizer import (
            SQL_CODE_SEPARATORS,
            extract_valid_ean13_prefix,
            normalize_excel_article_code,
            strip_code_separators,
        )

        norm_code = normalize_excel_article_code(search_code)
        if not norm_code:
            return []

        code_lower = norm_code.lower()

        def _exec(condition) -> List[Article]:
            q = db.query(self.model).filter(condition)
            if target_status is not None:
                q = q.filter(self.model.status == target_status)
            return q.order_by(self.model.created_at.asc()).all()

        # Step 1: Exact match on EAN or supplier_code
        exact_hits = _exec(
            or_(
                func.lower(self.model.ean) == code_lower,
                func.lower(self.model.supplier_code) == code_lower,
            )
        )
        if exact_hits:
            return exact_hits

        # Step 2: Separator-stripped supplier_code match on both sides (NO color mask)
        stripped_query = strip_code_separators(norm_code)
        if len(stripped_query) >= 3:
            sql_stripped_supplier = func.lower(self.model.supplier_code)
            for sep in SQL_CODE_SEPARATORS:
                sql_stripped_supplier = func.replace(sql_stripped_supplier, sep, "")
            stripped_hits = _exec(sql_stripped_supplier == stripped_query)
            if stripped_hits:
                return stripped_hits

        # Step 3: Checksum-verified EAN-13 LIKE fallback (bidirectional 13 <-> >13 digits)
        ean13 = extract_valid_ean13_prefix(norm_code)
        if ean13:
            if len(norm_code) == 13:
                like_cond = and_(
                    self.model.ean.like(f"{ean13}%"),
                    func.length(self.model.ean) > 13,
                )
            else:
                like_cond = or_(
                    self.model.ean == ean13,
                    self.model.ean.like(f"{ean13}%"),
                )
            ean_like_hits = _exec(like_cond)
            if ean_like_hits:
                return ean_like_hits

        return []

    def get_reconciliation_candidates(self, db: Session, search_code: str, is_exchange: bool) -> List[Article]:
        from src.models.wms import ArticleStatus

        target_status = ArticleStatus.SOLD if is_exchange else ArticleStatus.AVAILABLE
        return self._query_articles_matching_code(db, search_code, target_status=target_status)

    def get_articles_by_code(self, db: Session, search_code: str) -> List[Article]:
        """
        Returns all physical Article rows matching `search_code` (exact EAN/supplier_code,
        separator-stripped supplier_code, or checksum-verified EAN-13 prefix) regardless of status.
        """
        return self._query_articles_matching_code(db, search_code, target_status=None)

    def find_existing_codes_in_wms(self, db: Session, raw_codes: List[str]) -> set:
        """
        Batch-checks which raw article codes exist in the `articles` table (in ANY status),
        honoring Excel float/scientific normalization, separator-stripped `supplier_code`
        (without color mask), and checksum-verified EAN-13 `LIKE` fallback.
        Returns the set of lowercase raw/normalized codes that matched at least one Article.
        """
        from sqlalchemy import or_, func
        from src.utils.article_code_normalizer import (
            SQL_CODE_SEPARATORS,
            extract_valid_ean13_prefix,
            normalize_excel_article_code,
            strip_code_separators,
        )

        # Map each distinct raw input (lowercased) to its normalized code, stripped code, and EAN-13 prefix
        entries = []
        exact_tokens = set()
        stripped_tokens = set()
        ean13_prefixes = set()

        seen_raw_low = set()
        for c in raw_codes:
            raw_clean = (c or "").strip()
            if not raw_clean:
                continue
            raw_low = raw_clean.lower()
            if raw_low in seen_raw_low:
                continue
            seen_raw_low.add(raw_low)

            norm = normalize_excel_article_code(raw_clean) or raw_clean
            norm_low = norm.lower()
            stripped = strip_code_separators(norm)
            ean13 = extract_valid_ean13_prefix(norm)

            exact_tokens.add(norm_low)
            if len(stripped) >= 3:
                stripped_tokens.add(stripped)
            if ean13:
                ean13_prefixes.add(ean13)

            entries.append((raw_low, norm_low, stripped if len(stripped) >= 3 else "", ean13))

        if not entries:
            return set()

        sql_stripped_supplier = func.lower(self.model.supplier_code)
        for sep in SQL_CODE_SEPARATORS:
            sql_stripped_supplier = func.replace(sql_stripped_supplier, sep, "")

        filters = [
            func.lower(self.model.ean).in_(exact_tokens),
            func.lower(self.model.supplier_code).in_(exact_tokens),
        ]
        if stripped_tokens:
            filters.append(sql_stripped_supplier.in_(stripped_tokens))
        for p13 in ean13_prefixes:
            filters.append(self.model.ean.like(f"{p13}%"))

        rows = (
            db.query(
                func.lower(self.model.supplier_code),
                func.lower(self.model.ean),
                sql_stripped_supplier,
            )
            .filter(or_(*filters))
            .all()
        )

        db_exact = set()
        db_stripped_sup = set()
        db_eans = []
        for sup_low, ean_low, sup_stripped in rows:
            if sup_low:
                db_exact.add(sup_low)
            if ean_low:
                db_exact.add(ean_low)
                db_eans.append(ean_low)
            if sup_stripped:
                db_stripped_sup.add(sup_stripped)

        matched_codes = set()
        for raw_low, norm_low, stripped, ean13 in entries:
            is_match = (
                norm_low in db_exact
                or (bool(stripped) and stripped in db_stripped_sup)
                or (
                    bool(ean13)
                    and any(e == ean13 or e.startswith(ean13) for e in db_eans)
                )
            )
            if is_match:
                matched_codes.add(raw_low)
                matched_codes.add(norm_low)

        return matched_codes

wms_repo = ArticleRepository()
