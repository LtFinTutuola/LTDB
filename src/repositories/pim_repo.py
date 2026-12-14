from typing import Optional, List
from datetime import datetime
from fastapi import HTTPException, status
from sqlalchemy.orm import Session, joinedload
from src.models.pim import ArticleBlueprint, Brand, Category, BrandHeuristic, HeuristicMode, CodeEmbedding
from src.schemas.pim import ArticleBlueprintCreate, ArticleBlueprintUpdate, ArticleBlueprintResponse
from src.repositories.base import BaseRepository
from src.core.logger import get_logger

logger = get_logger()

def _heuristic_rank(h) -> int:
    """Priorità di un'euristica come 'default del brand' per i codici nuovi (più alto = più prioritaria).

    4: confermata con regole di mascheramento colore (rules non vuote)
    3: confermata/impostata in una modalità mascherata
    2: COLOR_AGNOSTIC
    1: confermata/altra modalità non PENDING_COHORT
    0: PENDING_COHORT non confermata
    """
    mode = getattr(h, "heuristic_mode", None)
    meta = getattr(h, "heuristic_metadata", None) or {}
    has_rules = bool(meta.get("rules"))
    if has_rules and mode != HeuristicMode.PENDING_COHORT:
        return 4
    if mode in HeuristicMode.MASKED_MODES:
        return 3
    if mode == HeuristicMode.COLOR_AGNOSTIC:
        return 2
    if getattr(h, "heuristic_confirmed", False) or mode not in (None, HeuristicMode.PENDING_COHORT):
        return 1
    return 0


def select_active_heuristic(heuristics) -> Optional[BrandHeuristic]:
    """Euristica 'default' del brand per i codici nuovi.

    Le euristiche COLOR_AGNOSTIC (tipicamente isolate per singolo blueprint dal safeguard HITL)
    non devono oscurare un'euristica con regole di mascheramento colore: a parità di priorità
    vince la più recente per created_at.
    """
    h_list = list(heuristics or [])
    if not h_list:
        return None
    ranked = [h for h in h_list if _heuristic_rank(h) > 0]
    pool = ranked if ranked else h_list
    best_rank = max(_heuristic_rank(h) for h in pool)
    top = [h for h in pool if _heuristic_rank(h) == best_rank]
    if all(getattr(h, "created_at", None) for h in top):
        return sorted(top, key=lambda h: h.created_at)[-1]
    return top[-1]


class ArticleBlueprintRepository(BaseRepository[ArticleBlueprint, ArticleBlueprintCreate, ArticleBlueprintUpdate]):
    def __init__(self):
        super().__init__(ArticleBlueprint)

    def create(self, db: Session, *, obj_in: ArticleBlueprintCreate, commit_changes: bool = True) -> ArticleBlueprint:
        from src.utils.vendor_code_normalizer import compute_skeleton_code
        obj_in_data = obj_in.model_dump(exclude_unset=True)
        if "skeleton_vendor_code" not in obj_in_data or not obj_in_data["skeleton_vendor_code"]:
            if obj_in_data.get("normalized_vendor_code"):
                obj_in_data["skeleton_vendor_code"] = compute_skeleton_code(obj_in_data["normalized_vendor_code"])
        db_obj = self.model(**obj_in_data)
        db.add(db_obj)
        if commit_changes:
            db.commit()
            db.refresh(db_obj)
        else:
            db.flush()
        return db_obj

    def update(self, db: Session, *, db_obj: ArticleBlueprint, obj_in: ArticleBlueprintUpdate, commit_changes: bool = True) -> ArticleBlueprint:
        from src.utils.vendor_code_normalizer import compute_skeleton_code
        obj_data = obj_in.model_dump(exclude_unset=True)
        for field, value in obj_data.items():
            setattr(db_obj, field, value)
        if "normalized_vendor_code" in obj_data and "skeleton_vendor_code" not in obj_data:
            db_obj.skeleton_vendor_code = compute_skeleton_code(db_obj.normalized_vendor_code) if db_obj.normalized_vendor_code else None
        db.add(db_obj)
        if commit_changes:
            db.commit()
            db.refresh(db_obj)
        else:
            db.flush()
        return db_obj

    def get_by_skeleton_code(
        self, db: Session, brand_id: str, skeleton_code: str, exclude_color_agnostic: bool = False
    ) -> List[ArticleBlueprint]:
        """
        Indicizzato su (brand_id, skeleton_vendor_code).
        Se exclude_color_agnostic=True, esclude i blueprint la cui euristica associata
        è esplicitamente COLOR_AGNOSTIC.
        """
        query = db.query(ArticleBlueprint).filter(
            ArticleBlueprint.brand_id == brand_id,
            ArticleBlueprint.skeleton_vendor_code == skeleton_code,
        )
        if exclude_color_agnostic:
            query = query.outerjoin(BrandHeuristic, ArticleBlueprint.heuristic_id == BrandHeuristic.id).filter(
                (ArticleBlueprint.heuristic_id.is_(None)) | (BrandHeuristic.heuristic_mode != HeuristicMode.COLOR_AGNOSTIC)
            )
        return query.all()

    def get_embeddings_by_brand(self, db: Session, brand_id: str) -> list[dict]:
        """
        Retrieve lightweight dictionary list of all blueprints for a brand where embedding is not null.
        """
        blueprints = (
            db.query(
                ArticleBlueprint.id,
                ArticleBlueprint.embedding,
                ArticleBlueprint.category_id,
                ArticleBlueprint.article_name,
                ArticleBlueprint.description,
                ArticleBlueprint.dimensions
            )
            .filter(ArticleBlueprint.brand_id == brand_id)
            .filter(ArticleBlueprint.embedding.isnot(None))
            .all()
        )
        result = [
            {
                "id": str(bp.id),
                "embedding": bp.embedding,
                "category_id": str(bp.category_id) if bp.category_id else None,
                "article_name": bp.article_name,
                "description": bp.description,
                "dimensions": bp.dimensions
            }
            for bp in blueprints
        ]
        logger.log_execution("pim_repo", "db_embeddings_fetched", "ok", brand_id=brand_id, count=len(result))
        return result

    def save_embedding(self, db: Session, blueprint_id: str, embedding: list[float], commit_changes: bool = True) -> None:
        """
        Update embedding vector for an existing article blueprint.
        """
        logger.log_execution("pim_repo", "embedding_saved", "ok", blueprint_id=blueprint_id, vector_dim=len(embedding) if embedding else 0)
        bp = db.query(ArticleBlueprint).filter(ArticleBlueprint.id == blueprint_id).first()
        if bp:
            bp.embedding = embedding
            if commit_changes:
                db.commit()
            else:
                db.flush()

    def get_blueprint_by_normalized_code(
        self, db: Session, brand_id: str, normalized_vendor_code: str
    ) -> Optional[ArticleBlueprint]:
        """
        Deterministic lookup by composite unique key (brand_id, normalized_vendor_code).
        Returns the ArticleBlueprint or None if not found.
        """
        return (
            db.query(ArticleBlueprint)
            .filter(
                ArticleBlueprint.brand_id == brand_id,
                ArticleBlueprint.normalized_vendor_code == normalized_vendor_code,
            )
            .first()
        )

    def get_brand_cohort(self, db: Session, brand_id: str) -> list[dict]:
        """
        Coorte completa dei blueprint di un brand (con varianti cromatiche e scheda prodotto),
        usata dall'Oracolo di Equivalenza e dalla riconciliazione retroattiva delle euristiche.
        """
        from sqlalchemy.orm import selectinload
        blueprints = (
            db.query(ArticleBlueprint)
            .options(
                selectinload(ArticleBlueprint.articles),
                joinedload(ArticleBlueprint.heuristic),
                joinedload(ArticleBlueprint.category).joinedload(Category.parent),
            )
            .filter(ArticleBlueprint.brand_id == brand_id)
            .all()
        )
        cohort = []
        for bp in blueprints:
            cat_dict = None
            sub_cat_dict = None
            if bp.category:
                if bp.category.parent_id:
                    parent_cat = bp.category.parent or db.query(Category).filter_by(id=bp.category.parent_id).first()
                    if parent_cat:
                        cat_dict = {"id": str(parent_cat.id), "description": parent_cat.name}
                        sub_cat_dict = {"id": str(bp.category.id), "description": bp.category.name}
                    else:
                        cat_dict = {"id": str(bp.category.id), "description": bp.category.name}
                        sub_cat_dict = None
                else:
                    cat_dict = {"id": str(bp.category.id), "description": bp.category.name}
                    sub_cat_dict = None

            cohort.append({
                "id": str(bp.id),
                "heuristic_id": str(bp.heuristic_id) if bp.heuristic_id else None,
                "heuristic_mode": bp.heuristic.heuristic_mode if bp.heuristic else None,
                "normalized_vendor_code": bp.normalized_vendor_code,
                "article_name": bp.article_name,
                "description": bp.description,
                "extended_description": bp.extended_description,
                "dimensions": bp.dimensions,
                "tags": list(bp.tags or []),
                "materials": list(bp.materials or []),
                "category": cat_dict,
                "sub_category": sub_cat_dict,
                "category_id": str(bp.category_id) if bp.category_id else None,
                "category_name": bp.category.name if bp.category else None,
                "embedding": bp.embedding,
                "variants": [
                    {"supplier_code": a.supplier_code, "colors": list(a.colors or [])}
                    for a in bp.articles
                ],
            })
        return cohort

    def get_all_embeddings(self, db: Session) -> list[dict]:
        """
        Retrieve lightweight dict list of ALL blueprints (cross-brand) where embedding is not null.
        Used for cross-brand similarity search.

        Note: Uses both SQL and Python-level filtering because SQLite JSON columns
        may not respond reliably to .isnot(None) for JSON-typed NULL values.
        """
        blueprints = (
            db.query(
                ArticleBlueprint.id,
                ArticleBlueprint.embedding,
                ArticleBlueprint.category_id,
                ArticleBlueprint.article_name,
                ArticleBlueprint.description,
                ArticleBlueprint.dimensions,
            )
            .filter(ArticleBlueprint.embedding.isnot(None))
            .all()
        )
        result = [
            {
                "id": str(bp.id),
                "embedding": bp.embedding,
                "category_id": str(bp.category_id) if bp.category_id else None,
                "article_name": bp.article_name,
                "description": bp.description,
                "dimensions": bp.dimensions,
            }
            for bp in blueprints
            if bp.embedding is not None  # Python-level safety net for SQLite JSON null quirk
        ]
        logger.log_execution("pim_repo", "db_all_embeddings_fetched", "ok", count=len(result))
        return result

    def search_by_filters(self, db: Session, filters: dict) -> list[ArticleBlueprint]:
        """
        Dynamic filter-based query on ArticleBlueprint.
        Supported filter keys: brand_name (ilike), category_name (ilike).
        Additional JSON-field filtering (colors, tags, status) is handled
        in Python by the search_service layer after this call.
        """
        from src.models.pim import Brand, Category  # local import to avoid circularity

        query = db.query(ArticleBlueprint).join(Brand, ArticleBlueprint.brand_id == Brand.id)

        brand_name = filters.get("brand_name")
        if brand_name:
            query = query.filter(Brand.name.ilike(f"%{brand_name}%"))

        category_name = filters.get("category_name")
        if category_name:
            query = query.join(Category, ArticleBlueprint.category_id == Category.id).filter(
                Category.name.ilike(f"%{category_name}%")
            )

        return query.limit(200).all()

    def search_by_exact_code(self, db: Session, code: str) -> list[dict]:
        """
        Deterministic lookup by exact EAN, supplier_code, normalized_vendor_code,
        or normalized code patterns (e.g. prefix matching, '#' wildcard resolution).
        Returns a list of dicts: [{"blueprint_id": str, "allowed_colors": list[str] | None}].
        """
        import re
        from sqlalchemy import func, or_
        from src.models.wms import Article
        from src.utils import vendor_code_normalizer as vcn
        from src.utils.article_code_normalizer import (
            extract_valid_ean13_prefix,
            normalize_excel_article_code,
        )

        clean_code = normalize_excel_article_code(code) or ""
        if not clean_code:
            return []

        code_lower = clean_code.lower()
        sterilized_query = vcn.sterilize_separators(clean_code)
        skeleton_query = vcn.compute_skeleton_code(clean_code).lower()
        matches_by_bp: dict[str, Optional[set[str]]] = {}

        # 1. Primary check: Article-level exact or skeleton match (isolates specific color variant allowed_colors)
        # 1a. Direct exact match on Article.ean or Article.supplier_code
        matched_articles = (
            db.query(Article)
            .filter(
                or_(
                    func.lower(Article.ean) == code_lower,
                    func.lower(Article.supplier_code) == code_lower,
                    func.lower(Article.supplier_code) == sterilized_query.lower(),
                )
            )
            .all()
        )
        # 1b. Skeleton match on Article.supplier_code (e.g. 'P10QMTZ4551' -> 'P10QMTZ4-551', '0130250114' -> '01302501-14')
        if not matched_articles and len(skeleton_query) >= 3:
            sql_stripped_supplier = func.lower(Article.supplier_code)
            for sep in ("-", " ", "/", "_", ".", "@"):
                sql_stripped_supplier = func.replace(sql_stripped_supplier, sep, "")
            matched_articles = (
                db.query(Article)
                .filter(sql_stripped_supplier == skeleton_query)
                .all()
            )
        # 1c. Checksum-verified EAN-13 LIKE fallback (bidirectional 13 <-> 24 digits, e.g. Armani Exchange)
        if not matched_articles:
            ean13 = extract_valid_ean13_prefix(clean_code)
            if ean13:
                if len(clean_code) == 13:
                    matched_articles = (
                        db.query(Article)
                        .filter(
                            Article.ean.like(f"{ean13}%"),
                            func.length(Article.ean) > 13,
                        )
                        .all()
                    )
                else:
                    matched_articles = (
                        db.query(Article)
                        .filter(
                            or_(
                                Article.ean == ean13,
                                Article.ean.like(f"{ean13}%"),
                            )
                        )
                        .all()
                    )

        for art in matched_articles:
            bp_id = str(art.article_blueprint_id)
            art_colors = [c.lower() for c in (art.colors or []) if c]
            if bp_id not in matches_by_bp:
                matches_by_bp[bp_id] = set(art_colors) if art_colors else None
            else:
                if matches_by_bp[bp_id] is not None:
                    if art_colors:
                        matches_by_bp[bp_id].update(art_colors)
                    else:
                        matches_by_bp[bp_id] = None

        # 2. Primary check: Blueprint-level exact match (returns all colors allowed_colors = None)
        # Matches when user searches model root, e.g. "P10QMTZ4" or "013025"
        if not matches_by_bp:
            matched_bps = (
                db.query(ArticleBlueprint)
                .filter(
                    or_(
                        func.lower(ArticleBlueprint.normalized_vendor_code).in_([code_lower, sterilized_query.lower()]),
                        func.lower(ArticleBlueprint.skeleton_vendor_code) == skeleton_query,
                    )
                )
                .all()
            )
            for bp in matched_bps:
                bp_id = str(bp.id)
                matches_by_bp[bp_id] = None

        # 3. Enhanced check: Fallback prefix / wildcard matching if Step 1 & 2 found nothing
        if not matches_by_bp and len(clean_code) >= 3 and not re.search(r"\s{2,}", clean_code):
            # 3a. Prefix match on Article.supplier_code (literal or stripped)
            sql_stripped_supplier = func.lower(Article.supplier_code)
            for sep in ("-", " ", "/", "_", ".", "@"):
                sql_stripped_supplier = func.replace(sql_stripped_supplier, sep, "")

            prefix_articles = (
                db.query(Article)
                .filter(
                    or_(
                        Article.supplier_code.ilike(f"{clean_code}%"),
                        sql_stripped_supplier.like(f"{skeleton_query}%"),
                    )
                )
                .all()
            )
            for art in prefix_articles:
                bp_id = str(art.article_blueprint_id)
                art_colors = [c.lower() for c in (art.colors or []) if c]
                if bp_id not in matches_by_bp:
                    matches_by_bp[bp_id] = set(art_colors) if art_colors else None
                elif matches_by_bp[bp_id] is not None and art_colors:
                    matches_by_bp[bp_id].update(art_colors)

            # 3b. Prefix match on ArticleBlueprint
            if not matches_by_bp:
                prefix_bps = (
                    db.query(ArticleBlueprint)
                    .filter(
                        or_(
                            ArticleBlueprint.normalized_vendor_code.ilike(f"{clean_code}%"),
                            ArticleBlueprint.normalized_vendor_code.ilike(f"{sterilized_query}%"),
                            ArticleBlueprint.skeleton_vendor_code.ilike(f"{skeleton_query}%"),
                        )
                    )
                    .all()
                )
                for bp in prefix_bps:
                    bp_id = str(bp.id)
                    matches_by_bp[bp_id] = None

            # 3c. Wildcard '#' pattern matching or prefix parent blueprint match
            if not matches_by_bp:
                all_bps = db.query(ArticleBlueprint).all()
                clean_alnum = skeleton_query
                for bp in all_bps:
                    bp_code = (bp.normalized_vendor_code or "").strip()
                    bp_skel = (bp.skeleton_vendor_code or vcn.compute_skeleton_code(bp_code)).lower()
                    bp_id = str(bp.id)

                    if "#" in bp_code:
                        sterilized_bp = vcn.sterilize_separators(bp_code)
                        regex_pattern = "^" + re.sub(r"(?:\\#)+", r"[a-zA-Z0-9]+", re.escape(sterilized_bp)) + "$"
                        if re.match(regex_pattern, sterilized_query, re.IGNORECASE) or re.match(regex_pattern, clean_code, re.IGNORECASE):
                            matches_by_bp[bp_id] = None
                            continue

                    if bp_skel and len(bp_skel) >= 5 and clean_alnum.startswith(bp_skel):
                        matches_by_bp[bp_id] = None

        result = [
            {
                "blueprint_id": bp_id,
                "allowed_colors": sorted(list(colors)) if colors is not None else None,
            }
            for bp_id, colors in matches_by_bp.items()
        ]
        logger.log_execution(
            "pim_repo",
            "exact_code_search",
            "ok",
            code=clean_code,
            matches_count=len(result),
            matches=result,
        )
        return result

    def get_catalog_taxonomy_for_search(self, db: Session) -> dict:
        """
        Retrieve all Brand names and the complete Category/Sub-category hierarchy
        for contextualizing the WarehouseSearchAgent query planner.
        """
        brands = [b.name for b in db.query(Brand).order_by(Brand.name).all()]
        macro_cats = (
            db.query(Category)
            .filter(Category.parent_id.is_(None))
            .order_by(Category.name)
            .all()
        )
        categories_hierarchy: dict = {}
        for macro in macro_cats:
            subs = (
                db.query(Category)
                .filter(Category.parent_id == macro.id)
                .order_by(Category.name)
                .all()
            )
            categories_hierarchy[macro.name] = {
                "description": macro.description,
                "sub_categories": {s.name: s.description for s in subs},
            }

        taxonomy = {"brands": brands, "categories": categories_hierarchy}
        logger.log_execution(
            "pim_repo",
            "search_taxonomy_fetched",
            "ok",
            brand_count=len(brands),
            macro_category_count=len(categories_hierarchy),
        )
        return taxonomy

    def get_candidate_blueprints_by_sql_plan(
        self,
        db: Session,
        brand_name: Optional[str] = None,
        category_name: Optional[str] = None,
        in_stock_only: bool = False,
        keywords: Optional[list[str]] = None,
        raw_query: Optional[str] = None,
    ) -> list[dict]:
        """
        Execute a deterministic SQLAlchemy filter query based on the structured SearchQueryPlan
        with multi-field keyword scoring and batch relationship loading to prevent N+1 queries.
        Automatically expands macro-categories to include all child sub-categories.
        """
        import re
        from collections import defaultdict
        from sqlalchemy import func, or_
        from sqlalchemy.orm import joinedload
        from src.models.wms import Article, ArticleStatus

        query = (
            db.query(ArticleBlueprint)
            .options(
                joinedload(ArticleBlueprint.brand),
                joinedload(ArticleBlueprint.category),
            )
            .join(Brand, ArticleBlueprint.brand_id == Brand.id)
        )

        has_brand_filter = False
        if brand_name and brand_name.strip():
            clean_brand = brand_name.strip()
            exact_brand = db.query(Brand).filter(func.lower(Brand.name) == clean_brand.lower()).first()
            if exact_brand:
                query = query.filter(ArticleBlueprint.brand_id == exact_brand.id)
                has_brand_filter = True
            else:
                query = query.filter(Brand.name.ilike(f"%{clean_brand}%"))
                has_brand_filter = True

        has_category_filter = False
        if category_name and category_name.strip():
            clean_cat = category_name.strip()
            matched_cats = (
                db.query(Category)
                .filter(func.lower(Category.name) == clean_cat.lower())
                .all()
            )
            if not matched_cats:
                matched_cats = (
                    db.query(Category)
                    .filter(Category.name.ilike(f"%{clean_cat}%"))
                    .all()
                )
            if not matched_cats:
                logger.log_execution(
                    "pim_repo",
                    "sql_plan_candidates_fetched",
                    "ok",
                    brand_name=brand_name,
                    category_name=category_name,
                    in_stock_only=in_stock_only,
                    count=0,
                    reason="category_not_found",
                )
                return []

            target_cat_ids: set[str] = set()
            for cat in matched_cats:
                target_cat_ids.add(str(cat.id))
                if cat.parent_id is None:
                    child_cats = db.query(Category).filter(Category.parent_id == cat.id).all()
                    for child in child_cats:
                        target_cat_ids.add(str(child.id))

            query = query.filter(ArticleBlueprint.category_id.in_(list(target_cat_ids)))
            has_category_filter = True

        # Extract search tokens from keywords or raw_query
        stopwords = {
            "di", "con", "il", "la", "i", "gli", "le", "in", "per", "e", "ed", "da", "su",
            "a", "un", "uno", "una", "del", "della", "delle", "dei", "degli", "dello", "che"
        }
        search_tokens: list[str] = []
        if keywords:
            search_tokens.extend([k.strip().lower() for k in keywords if k and k.strip().lower() not in stopwords])
        if raw_query:
            tokens_from_query = [
                t.lower() for t in re.findall(r"[a-zA-Z0-9àèéìòùÀÈÉÌÒÙ#*]+", raw_query)
                if t.lower() not in stopwords and len(t) >= 2
            ]
            for t in tokens_from_query:
                if t not in search_tokens:
                    search_tokens.append(t)

        # If no brand and no category filter was applied, and search tokens exist, filter by keyword match
        if not has_brand_filter and not has_category_filter and search_tokens:
            keyword_clauses = []
            for tok in search_tokens:
                keyword_clauses.append(ArticleBlueprint.article_name.ilike(f"%{tok}%"))
                keyword_clauses.append(ArticleBlueprint.description.ilike(f"%{tok}%"))
                keyword_clauses.append(ArticleBlueprint.normalized_vendor_code.ilike(f"%{tok}%"))
            query = query.filter(or_(*keyword_clauses))

        blueprints: list[ArticleBlueprint] = query.all()
        if not blueprints:
            return []

        # Batch load all related articles for candidate blueprints (prevents N+1 queries)
        bp_ids = [bp.id for bp in blueprints]
        all_articles = db.query(Article).filter(Article.article_blueprint_id.in_(bp_ids)).all()
        articles_by_bp: dict[str, list[Article]] = defaultdict(list)
        for a in all_articles:
            articles_by_bp[str(a.article_blueprint_id)].append(a)

        # Batch load parent categories to avoid lazy-loading parent lookups
        parent_cat_ids = {bp.category.parent_id for bp in blueprints if bp.category and bp.category.parent_id}
        parent_cats_map = {
            str(c.id): c for c in db.query(Category).filter(Category.id.in_(list(parent_cat_ids))).all()
        } if parent_cat_ids else {}

        raw_query_clean = (raw_query or "").strip().lower()
        results: list[dict] = []
        for bp in blueprints:
            articles = articles_by_bp.get(str(bp.id), [])
            if in_stock_only:
                eligible_articles = [a for a in articles if a.status == ArticleStatus.AVAILABLE]
                if not eligible_articles:
                    continue
            else:
                eligible_articles = articles

            available_colors: set[str] = set()
            for a in eligible_articles:
                for c in (a.colors or []):
                    if c and str(c).strip():
                        available_colors.add(str(c).strip().lower())

            brand_obj = bp.brand
            cat_obj = bp.category
            main_cat_name: Optional[str] = None
            sub_cat_name: Optional[str] = None
            if cat_obj:
                if cat_obj.parent_id:
                    sub_cat_name = cat_obj.name
                    parent_cat = parent_cats_map.get(str(cat_obj.parent_id))
                    main_cat_name = parent_cat.name if parent_cat else None
                else:
                    main_cat_name = cat_obj.name

            # Compute lexical relevance score
            score = 0.0
            name_lower = (bp.article_name or "").lower()
            desc_lower = (bp.description or "").lower()
            code_lower = (bp.normalized_vendor_code or "").lower()
            tags_lower = [str(t).lower() for t in (bp.tags or [])]
            materials_lower = [str(m).lower() for m in (bp.materials or [])]

            if raw_query_clean and raw_query_clean in name_lower:
                score += 40.0
            for tok in search_tokens:
                if tok in name_lower:
                    score += 20.0
                if tok in code_lower:
                    score += 25.0
                if any(tok in t for t in tags_lower):
                    score += 10.0
                if any(tok in m for m in materials_lower):
                    score += 10.0
                if tok in desc_lower:
                    score += 5.0

            results.append(
                {
                    "id": str(bp.id),
                    "article_name": bp.article_name,
                    "brand_name": brand_obj.name if brand_obj else "Unknown",
                    "category_name": main_cat_name,
                    "sub_category_name": sub_cat_name,
                    "description": bp.description,
                    "extended_description": bp.extended_description,
                    "tags": list(bp.tags or []),
                    "materials": list(bp.materials or []),
                    "embedding": bp.embedding,
                    "available_colors": sorted(list(available_colors)),
                    "lexical_score": round(score, 2),
                }
            )

        # Sort results by lexical score if search tokens were present
        if search_tokens or raw_query_clean:
            results.sort(key=lambda item: item.get("lexical_score", 0.0), reverse=True)

        logger.log_execution(
            "pim_repo",
            "sql_plan_candidates_fetched",
            "ok",
            brand_name=brand_name,
            category_name=category_name,
            in_stock_only=in_stock_only,
            count=len(results),
        )
        return results


class CategoryRepository:
    """
    Repository for querying the brand-category hierarchy.

    Returns the structured dict expected by DataIngestionAgent:
        {
            "<MacroCategoryName>": {
                "description": "...",
                "sub_categories": {"<SubCategoryName>": "...", ...}
            },
            ...
        }
    """

    def get_brand_hierarchy(self, db: Session, brand_id: str) -> dict:
        """
        Build the complete category hierarchy for a given brand.

        Args:
            db:         SQLAlchemy session.
            brand_id:   The brand ID string from the extraction request.

        Returns:
            Nested dict mapping macro-category names → CategoryNode-compatible dicts.

        Raises:
            HTTPException(404): If the brand is not found in the database.
        """
        brand: Optional[Brand] = (
            db.query(Brand)
            .options(
                joinedload(Brand.categories).joinedload(Category.subcategories)
            )
            .filter(Brand.id == brand_id)
            .first()
        )
        if not brand:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Brand ID '{brand_id}' not found in the database. "
                       "Please ensure the brand hierarchy has been seeded."
            )

        hierarchy: dict = {}
        # brand.categories contains the macro-level categories linked via BrandCategory
        for macro_cat in brand.categories:
            # Only process top-level categories (parent_id is None)
            if macro_cat.parent_id is not None:
                continue

            # Query sub-categories directly to avoid relying on the lazy-loaded
            # adjacency-list relationship (which has a known remote_side config issue)
            subs = (
                db.query(Category)
                .filter(Category.parent_id == macro_cat.id)
                .all()
            )
            sub_categories: dict[str, str] = {
                sub.name: sub.description for sub in subs
            }

            hierarchy[macro_cat.name] = {
                "description": macro_cat.description,
                "sub_categories": sub_categories,
            }

        total_subs = sum(len(h["sub_categories"]) for h in hierarchy.values())
        logger.log_execution("category_repo", "category_hierarchy_fetched", "ok", brand_id=brand_id, macro_categories=len(hierarchy), total_sub_categories=total_subs, hierarchy=hierarchy)
        return hierarchy


class BrandHeuristicRepository:
    @staticmethod
    def _derive_mode(pattern: str) -> str:
        if not pattern:
            return HeuristicMode.PENDING_COHORT
        return HeuristicMode.COLOR_MASKED if "(?P<color_code>" in pattern else HeuristicMode.COLOR_AGNOSTIC

    def create_heuristic(
        self,
        db: Session,
        brand_id: str,
        pattern: str = "",
        explanation: str = None,
        commit_changes: bool = True,
        heuristic_mode: Optional[str] = None,
        heuristic_confirmed: Optional[bool] = None,
        color_segment_index: Optional[int] = None,
        heuristic_metadata: Optional[dict] = None,
    ) -> BrandHeuristic:
        logger.log_execution("pim_repo", "create_brand_heuristic", "ok", brand_id=brand_id, pattern=pattern)
        mode = heuristic_mode or self._derive_mode(pattern)
        heuristic = BrandHeuristic(
            brand_id=brand_id,
            pattern=pattern or "",
            explanation=explanation,
            heuristic_mode=mode,
            heuristic_confirmed=bool(heuristic_confirmed) if heuristic_confirmed is not None else mode != HeuristicMode.PENDING_COHORT,
            color_segment_index=color_segment_index,
            heuristic_metadata=heuristic_metadata,
        )
        db.add(heuristic)
        if commit_changes:
            db.commit()
            db.refresh(heuristic)
        else:
            db.flush()
        return heuristic

    def update_heuristic(
        self,
        db: Session,
        heuristic_id: str,
        pattern: Optional[str] = None,
        explanation: Optional[str] = None,
        commit_changes: bool = True,
        heuristic_mode: Optional[str] = None,
        heuristic_confirmed: Optional[bool] = None,
        color_segment_index: Optional[int] = None,
        heuristic_metadata: Optional[dict] = None,
    ) -> Optional[BrandHeuristic]:
        heuristic = db.query(BrandHeuristic).filter(BrandHeuristic.id == heuristic_id).first()
        if not heuristic:
            return None
        if pattern is not None:
            heuristic.pattern = pattern
            if heuristic_mode is None:
                heuristic.heuristic_mode = self._derive_mode(pattern)
                heuristic.heuristic_confirmed = heuristic.heuristic_mode != HeuristicMode.PENDING_COHORT
        if explanation is not None:
            heuristic.explanation = explanation
        if heuristic_mode is not None:
            heuristic.heuristic_mode = heuristic_mode
        if heuristic_confirmed is not None:
            heuristic.heuristic_confirmed = heuristic_confirmed
        if color_segment_index is not None:
            heuristic.color_segment_index = color_segment_index
        if heuristic_metadata is not None:
            heuristic.heuristic_metadata = heuristic_metadata
        if commit_changes:
            db.commit()
            db.refresh(heuristic)
        else:
            db.flush()
        logger.log_execution("pim_repo", "update_brand_heuristic", "ok", heuristic_id=heuristic_id, pattern=heuristic.pattern)
        return heuristic

    def get_embeddings_by_brand(self, db: Session, brand_id: str) -> list[CodeEmbedding]:
        return db.query(CodeEmbedding).filter(CodeEmbedding.brand_id == brand_id).all()

    def get_embeddings_by_heuristic(self, db: Session, heuristic_id: str) -> list[CodeEmbedding]:
        return db.query(CodeEmbedding).filter(CodeEmbedding.heuristic_id == heuristic_id).all()

    def recalculate_embeddings_for_heuristic(
        self, db: Session, brand_id: str, heuristic_id: str, commit_changes: bool = True
    ) -> list[CodeEmbedding]:
        """
        Ricalcola a cascata i code_embeddings per l'euristica specificata a partire
        dai Blueprint collegati (heuristic_id) e dai relativi Article (supplier_code).
        Applica la Garbage Collection (DELETE) sugli embedding orfani non più rappresentati.
        """
        from src.utils.vendor_code_normalizer import (
            extract_root_and_color,
            compute_root_blocks_pattern,
            compute_root_prefix_anchor,
            compute_skeleton_code,
        )
        heuristic = db.query(BrandHeuristic).filter(BrandHeuristic.id == heuristic_id).first()
        if not heuristic:
            return []

        blueprints = db.query(ArticleBlueprint).filter(
            ArticleBlueprint.brand_id == brand_id,
            ArticleBlueprint.heuristic_id == heuristic_id,
        ).all()

        codes = []
        for bp in blueprints:
            art_codes = [art.supplier_code for art in bp.articles if art.supplier_code]
            if art_codes:
                codes.extend(art_codes)
            elif bp.normalized_vendor_code:
                codes.append(bp.normalized_vendor_code)

        if not codes:
            db.query(CodeEmbedding).filter(CodeEmbedding.heuristic_id == heuristic_id).delete()
            if commit_changes:
                db.commit()
            return []

        h_rules = (heuristic.heuristic_metadata or {}).get("rules") if heuristic.heuristic_metadata else None
        h_root_len = (heuristic.heuristic_metadata or {}).get("root_length") if heuristic.heuristic_metadata else None

        groups: dict[tuple[int, int, str], dict] = {}
        for raw in set(codes):
            sterilized, root_str, color_segment = extract_root_and_color(
                raw,
                heuristic_mode=heuristic.heuristic_mode,
                color_segment_index=heuristic.color_segment_index,
                root_length=h_root_len,
                rules=h_rules,
            )
            clean_code_val = compute_skeleton_code(sterilized)
            clean_root = compute_skeleton_code(root_str)
            root_len = len(clean_root)
            if not root_len:
                continue
            color_len = len(compute_skeleton_code(color_segment))
            if color_len == 0 and "#" in color_segment:
                color_len = max(1, color_segment.count("#"))
            total_len = len(clean_code_val)
            if total_len < root_len + color_len:
                total_len = root_len + color_len
            sep_count = len(sterilized.split("@")) - 1
            pattern = compute_root_blocks_pattern(root_str)
            anchor = compute_root_prefix_anchor(root_str)

            key = (sep_count, root_len, pattern)
            if key not in groups:
                groups[key] = {
                    "total_lengths": [total_len],
                    "color_lengths": [color_len] if color_len > 0 else [1],
                    "root_length": root_len,
                    "separator_count": sep_count,
                    "root_blocks_pattern": pattern,
                    "root_prefix_anchor": anchor,
                    "sample_raw_code": raw,
                }
            else:
                groups[key]["total_lengths"].append(total_len)
                if color_len > 0:
                    groups[key]["color_lengths"].append(color_len)

        existing_embeddings = db.query(CodeEmbedding).filter(CodeEmbedding.heuristic_id == heuristic_id).all()
        existing_by_key = {
            (e.separator_count, e.root_length, e.root_blocks_pattern): e
            for e in existing_embeddings
        }

        active_keys = set(groups.keys())
        updated_embeddings = []

        for key, gdata in groups.items():
            tot_min = min(gdata["total_lengths"])
            tot_max = max(gdata["total_lengths"])
            col_min = min(gdata["color_lengths"])
            col_max = max(gdata["color_lengths"])

            if key in existing_by_key:
                emb = existing_by_key[key]
                emb.total_length_min = min(emb.total_length_min, tot_min)
                emb.total_length_max = max(emb.total_length_max, tot_max)
                emb.color_length_min = min(emb.color_length_min, col_min)
                emb.color_length_max = max(emb.color_length_max, col_max)
                emb.root_prefix_anchor = gdata["root_prefix_anchor"]
                emb.sample_raw_code = gdata["sample_raw_code"]
                emb.updated_at = datetime.utcnow()
                updated_embeddings.append(emb)
            else:
                now = datetime.utcnow()
                emb = CodeEmbedding(
                    heuristic_id=heuristic_id,
                    brand_id=brand_id,
                    total_length_min=tot_min,
                    total_length_max=tot_max,
                    root_length=gdata["root_length"],
                    color_length_min=col_min,
                    color_length_max=col_max,
                    separator_count=gdata["separator_count"],
                    root_blocks_pattern=gdata["root_blocks_pattern"],
                    root_prefix_anchor=gdata["root_prefix_anchor"],
                    sample_raw_code=gdata["sample_raw_code"],
                    created_at=now,
                    updated_at=now,
                )
                db.add(emb)
                updated_embeddings.append(emb)

        # Rettifica 2.B: Garbage collection degli embedding orfani
        for key, emb in existing_by_key.items():
            if key not in active_keys:
                db.delete(emb)

        if commit_changes:
            db.commit()
            for emb in updated_embeddings:
                db.refresh(emb)
        else:
            db.flush()

        return updated_embeddings

    def get_active_heuristic(self, db: Session, brand_id: str) -> Optional[BrandHeuristic]:
        """Euristica attiva del brand = la più recente confermata/attiva (o altrimenti l'ultima inserita)."""
        return select_active_heuristic(self.get_heuristics_by_brand(db, brand_id))

    def get_heuristics_by_brand(self, db: Session, brand_id: str) -> list[BrandHeuristic]:
        return db.query(BrandHeuristic).filter(BrandHeuristic.brand_id == brand_id).all()

    def find_matching_heuristic(self, db: Session, brand_id: str, sample_codes: list[str]) -> Optional[BrandHeuristic]:
        """
        Identify which BrandHeuristic record matches the provided sample codes (or fallback to the most recent heuristic for the brand).
        """
        import re
        heuristics = self.get_heuristics_by_brand(db, brand_id)
        if not heuristics:
            return None
        for h in heuristics:
            if not h.pattern:
                continue
            try:
                compiled = re.compile(h.pattern)
                if any(compiled.search(c) for c in sample_codes if c):
                    return h
            except re.error:
                continue
        return heuristics[-1]


pim_repo = ArticleBlueprintRepository()
category_repo = CategoryRepository()
heuristic_repo = BrandHeuristicRepository()
