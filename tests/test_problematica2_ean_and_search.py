"""
tests/test_problematica2_ean_and_search.py
------------------------------------------
Comprehensive test coverage for Problematica 2 bugfixes:
  1. Brand-level `has_ean` flag (model, Alembic migration, CRUD API, frontend injection).
  2. Multi-barcode per physical piece across Single-Item Import, Staging Area, and WMS.
  3. Warehouse `PATCH /api/v1/catalog/{blueprint_id}` strict EAN Option A, inherited
     `supplier_code`, and explicit per-piece deactivation (`removed_article_ids`).
  4. Bug 4: Both-sides separator-stripped `Article.supplier_code` lookup without color mask.
  5. Bug 5: LTDB-side Excel float/scientific `raw_article_code` normalization (preserving
     untouched forwarder echo in `build_full_state`) + checksum-gated EAN-13 `LIKE` fallback
     in both `wms_repo` and `pim_repo`.
  6. Standalone idempotent database remediation script (`remediate_ean_and_sales_codes.py`).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa
from sqlalchemy import text

from alembic import command
from alembic.config import Config

from scripts.various.remediate_ean_and_sales_codes import run_remediation
from src.agents.article_blueprints_agent.nodes.format_output_node import _clean_item
from src.main import app
from src.models.excel_sales import ExcelSale, ExcelSaleOrigin, ExcelSaleStatus
from src.models.pim import ArticleBlueprint, Brand, Category
from src.models.staging import JobStatus, JobType, StagingArea
from src.models.wms import Article, ArticleStatus, Batch, Supplier
from src.repositories import staging_repo
from src.repositories.pim_repo import pim_repo
from src.repositories.wms_repo import wms_repo
from src.schemas.catalog import ArticleBarcodeUpdate, CatalogUpdateRequest
from src.schemas.data_ingestion import RevisionOperation, SingleItemIngestionRequest
from src.schemas.crm import TransactionCreateRequest, TransactionItemIn
from src.schemas.excel_sales import (
    ExcelRowPushItem,
    ExcelSaleUpdateRequest,
)
from src.services import (
    catalog_service,
    data_ingestion_service,
    excel_synchronization_service,
    loyalty_service,
    staging_revision_service,
)
from src.utils.article_code_normalizer import (
    extract_valid_ean13_prefix,
    normalize_excel_article_code,
    strip_code_separators,
)


def _seed_wms_basics(db_session, brand_name="TestBrandEan", has_ean=True):
    brand = Brand(name=brand_name, has_ean=has_ean)
    cat = Category(name=f"Cat-{brand_name}", description="Categoria test")
    sup = Supplier(company_name=f"Sup-{brand_name}")
    db_session.add_all([brand, cat, sup])
    db_session.flush()
    batch = Batch(
        supplier_id=sup.id,
        delivery_note_number=f"DDT-{brand_name}",
        document_date=date(2026, 12, 1),
    )
    db_session.add(batch)
    db_session.commit()
    return brand, cat, batch


# ===========================================================================
# 1. Brand `has_ean` Flag, CRUD API, Frontend Injection & Alembic Migration
# ===========================================================================

class TestBrandHasEanFlagAndMigration:
    def test_brand_crud_has_ean_lifecycle_and_frontend_injection(self, db_session):
        client = TestClient(app)

        # 1. Create brand with default has_ean (True)
        res_default = client.post("/api/v1/catalog/brands", json={"name": "Samsonite Test"})
        assert res_default.status_code == 201
        b_def = res_default.json()
        assert b_def["has_ean"] is True

        # 2. Create brand with explicit has_ean=False (e.g. The Bridge)
        res_no_ean = client.post(
            "/api/v1/catalog/brands",
            json={"name": "The Bridge", "has_ean": False},
        )
        assert res_no_ean.status_code == 201
        b_no_ean = res_no_ean.json()
        assert b_no_ean["has_ean"] is False

        # 3. GET /brands and /brands/details expose has_ean
        list_res = client.get("/api/v1/catalog/brands")
        assert list_res.status_code == 200
        by_name = {b["name"]: b["has_ean"] for b in list_res.json()}
        assert by_name["Samsonite Test"] is True
        assert by_name["The Bridge"] is False

        details_res = client.get("/api/v1/catalog/brands/details")
        assert details_res.status_code == 200
        det_by_name = {b["name"]: b["has_ean"] for b in details_res.json()}
        assert det_by_name["Samsonite Test"] is True
        assert det_by_name["The Bridge"] is False

        # 4. Toggle has_ean via PUT /brands/{id}
        upd_res = client.put(
            f"/api/v1/catalog/brands/{b_no_ean['id']}",
            json={"has_ean": True},
        )
        assert upd_res.status_code == 200
        assert upd_res.json()["has_ean"] is True

        # Flip back to False and verify /magazzino window.__LTDB_BRANDS__ & /brands HTML
        client.put(f"/api/v1/catalog/brands/{b_no_ean['id']}", json={"has_ean": False})
        mag_res = client.get("/magazzino")
        assert mag_res.status_code == 200
        assert '"has_ean": false' in mag_res.text
        assert '"has_ean": true' in mag_res.text

        brands_html = client.get("/brands")
        assert brands_html.status_code == 200
        assert 'id="brand-has-ean"' in brands_html.text
        assert 'id="mob-brand-has-ean"' in brands_html.text

    def test_alembic_migration_sets_the_bridge_has_ean_false(self, tmp_path, monkeypatch):
        repo_root = Path(__file__).resolve().parent.parent
        db_file = tmp_path / "alembic_has_ean_test.db"
        sqlite_url = f"sqlite:///{db_file}"

        monkeypatch.setattr("src.core.config.settings.SQLITE_URL", sqlite_url)
        alembic_cfg = Config(str(repo_root / "alembic.ini"))
        alembic_cfg.set_main_option("script_location", str(repo_root / "alembic"))

        # Upgrade to revision immediately preceding a8b9c0d1e2f3
        command.upgrade(alembic_cfg, "f7a8b9c0d1e2")

        engine = sa.create_engine(sqlite_url)
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO brands (id, name, created_at, updated_at) VALUES "
                        "('b-bridge', 'The Bridge', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                        "('b-piquadro', 'Piquadro', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )

            command.upgrade(alembic_cfg, "head")
            with engine.connect() as conn:
                rows = dict(
                    conn.execute(text("SELECT name, has_ean FROM brands")).fetchall()
                )
                assert bool(rows["The Bridge"]) is False
                assert bool(rows["Piquadro"]) is True

            # Downgrade and re-upgrade cleanly
            command.downgrade(alembic_cfg, "f7a8b9c0d1e2")
            cols_after_down = {c["name"] for c in sa.inspect(engine).get_columns("brands")}
            assert "has_ean" not in cols_after_down

            command.upgrade(alembic_cfg, "head")
            cols_after_up = {c["name"] for c in sa.inspect(engine).get_columns("brands")}
            assert "has_ean" in cols_after_up
        finally:
            engine.dispose()


# ===========================================================================
# 2. Single-Item Ingestion & Staging Area Multi-Barcode Lifecycle
# ===========================================================================

class TestSingleItemIngestionAndStagingMultiBarcode:
    def test_single_item_rejects_missing_barcodes_when_brand_has_ean_true(self, db_session):
        brand, _, _ = _seed_wms_basics(db_session, "StrictImportBrand", has_ean=True)
        client = TestClient(app)

        # 1. Quantity=1 without barcode -> 400
        r1 = client.post(
            "/api/v1/ingestion/single-item",
            json={
                "brand_id": str(brand.id),
                "vendor_code": "MOD-001",
                "quantity": 1,
                "colors": ["nero"],
            },
        )
        assert r1.status_code == 400

        # 2. Quantity=3 with only scalar barcode (no 3-item barcodes list) -> 400 (no silent duplication!)
        r2 = client.post(
            "/api/v1/ingestion/single-item",
            json={
                "brand_id": str(brand.id),
                "vendor_code": "MOD-001",
                "barcode": "8001111111111",
                "quantity": 3,
                "colors": ["nero"],
            },
        )
        assert r2.status_code == 400

        # 3. Quantity=2 with one empty barcode in barcodes -> 400
        r3 = client.post(
            "/api/v1/ingestion/single-item",
            json={
                "brand_id": str(brand.id),
                "vendor_code": "MOD-001",
                "barcodes": ["8001111111111", ""],
                "quantity": 2,
                "colors": ["nero"],
            },
        )
        assert r3.status_code == 400

    @pytest.mark.asyncio
    async def test_multi_barcode_end_to_end_staging_revision_and_wms_persistence(self, db_session):
        brand, cat, _ = _seed_wms_basics(db_session, "MultiEanBeltBrand", has_ean=True)

        # Verify format_output_node._clean_item preserves `barcodes`
        cleaned_node_item = _clean_item({
            "item_id": "it-1",
            "vendor_code": "BELT-01",
            "quantity": 3,
            "colors": ["nero"],
            "barcodes": [" 8001000000011 ", "8001000000028", "8001000000035"],
            "article_blueprint_id": "bp-1",
        })
        assert cleaned_node_item["barcodes"] == [
            "8001000000011",
            "8001000000028",
            "8001000000035",
        ]
        assert cleaned_node_item["barcode"] == "8001000000011"

        # Accept single-item job with 2 distinct barcodes
        req = SingleItemIngestionRequest(
            brand_id=str(brand.id),
            vendor_code="BELT-01",
            barcodes=["8001000000011", "8001000000028"],
            quantity=2,
            colors=["nero"],
        )
        job_id = data_ingestion_service.accept_single_item_job(db_session, req)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "job_id": job_id,
                "job_type": JobType.SINGLE_ITEM_IMPORT.value,
                "brand_id": str(brand.id),
                "brand_name": brand.name,
                "brand_has_ean": True,
                "items": [{
                    "item_id": "item-belt-1",
                    "vendor_code": "BELT-01",
                    "normalized_vendor_code": "BELT-01",
                    "barcode": "8001000000011",
                    "barcodes": ["8001000000011", "8001000000028"],
                    "quantity": 2,
                    "colors": ["nero"],
                    "article_blueprint_id": "bp-belt-new",
                }],
                "blueprints": [{
                    "id": "bp-belt-new",
                    "is_new": True,
                    "article_name": "Cintura Pelle",
                    "description": "Cintura reversibile",
                    "extended_description": "Cintura reversibile in pelle",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["cintura"],
                    "materials": ["pelle"],
                }],
            },
        )

        # Increase quantity to 3 in Staging WITHOUT passing barcodes -> appends None (no auto-prefill!)
        revised = staging_revision_service.revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="update_item", item_id="item-belt-1", fields={"quantity": 3})],
        )
        assert revised["items"][0]["barcodes"] == ["8001000000011", "8001000000028", None]

        # Confirming while piece #3 has None barcode MUST fail with HTTP 400!
        with pytest.raises(HTTPException) as exc_confirm:
            await data_ingestion_service.confirm_and_persist_staging(
                db_session, job_id, BackgroundTasks()
            )
        assert exc_confirm.value.status_code == 400

        # Fill piece #3's distinct barcode via staging revision, then confirm
        staging_revision_service.revise_staging_data(
            db_session,
            job_id,
            [
                RevisionOperation(
                    op="update_item",
                    item_id="item-belt-1",
                    fields={"barcodes": ["8001000000011", "8001000000028", "8001000000035"]},
                )
            ],
        )
        await data_ingestion_service.confirm_and_persist_staging(
            db_session, job_id, BackgroundTasks()
        )

        created_articles = db_session.query(Article).all()
        assert len(created_articles) == 3
        assert sorted(a.ean for a in created_articles) == [
            "8001000000011",
            "8001000000028",
            "8001000000035",
        ]
        assert all(a.supplier_code == "BELT-01" for a in created_articles)

    @pytest.mark.asyncio
    async def test_the_bridge_has_ean_false_allows_import_without_barcodes(self, db_session):
        brand, cat, _ = _seed_wms_basics(db_session, "The Bridge", has_ean=False)

        req = SingleItemIngestionRequest(
            brand_id=str(brand.id),
            vendor_code="04402001-14",
            quantity=2,
            colors=["marrone"],
        )
        job_id = data_ingestion_service.accept_single_item_job(db_session, req)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "job_id": job_id,
                "job_type": JobType.SINGLE_ITEM_IMPORT.value,
                "brand_id": str(brand.id),
                "brand_name": brand.name,
                "brand_has_ean": False,
                "items": [{
                    "item_id": "item-tb-1",
                    "vendor_code": "04402001-14",
                    "normalized_vendor_code": "04402001-14",
                    "barcode": "",
                    "barcodes": [None, None],
                    "quantity": 2,
                    "colors": ["marrone"],
                    "article_blueprint_id": "bp-tb-new",
                }],
                "blueprints": [{
                    "id": "bp-tb-new",
                    "is_new": True,
                    "article_name": "Portafoglio Story Uomo",
                    "description": "Portafoglio in cuoio",
                    "extended_description": "Portafoglio The Bridge in cuoio toscano",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["portafoglio"],
                    "materials": ["cuoio"],
                }],
            },
        )
        await data_ingestion_service.confirm_and_persist_staging(
            db_session, job_id, BackgroundTasks()
        )
        arts = db_session.query(Article).all()
        assert len(arts) == 2
        assert all(a.ean is None for a in arts)
        assert all(a.supplier_code == "04402001-14" for a in arts)


# ===========================================================================
# 3. Warehouse PATCH: Option A Strict EAN, Inherited Vendor Code & Explicit Removal
# ===========================================================================

class TestWarehouseCatalogUpdateAndPerPieceRemoval:
    def test_option_a_blocks_legacy_null_ean_with_positive_qty_and_allows_zero_qty(self, db_session):
        brand, cat, batch = _seed_wms_basics(db_session, "SamsoniteLegacy", has_ean=True)
        bp = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            article_name="Ombrello Samsonite",
            description="Ombrello pieghevole",
            extended_description="Ombrello pieghevole",
            tags=["ombrello"],
            materials=["poliestere"],
        )
        db_session.add(bp)
        db_session.flush()

        art = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="108962-2864",
            ean=None,
            colors=["blu"],
            status=ArticleStatus.AVAILABLE,
        )
        db_session.add(art)
        db_session.commit()

        # 1. Saving with quantity=1 and still empty barcode -> 400
        with pytest.raises(HTTPException) as exc1:
            catalog_service.update_blueprint(
                db_session,
                bp.id,
                CatalogUpdateRequest(
                    color="blu",
                    quantity=1,
                    articles=[ArticleBarcodeUpdate(id=str(art.id), barcode="")],
                ),
            )
        assert exc1.value.status_code == 400

        # 2. Setting quantity=0 is allowed even without EAN
        res_zero = catalog_service.update_blueprint(
            db_session,
            bp.id,
            CatalogUpdateRequest(color="blu", quantity=0, articles=[]),
        )
        assert res_zero.status == "success"
        db_session.refresh(art)
        assert art.status == ArticleStatus.UNAVAILABLE

        # 3. Restoring quantity=2 with explicit per-piece barcodes succeeds and inherits supplier_code!
        res_restock = catalog_service.update_blueprint(
            db_session,
            bp.id,
            CatalogUpdateRequest(
                color="blu",
                quantity=2,
                articles=[
                    ArticleBarcodeUpdate(id=None, barcode="5414847851230"),
                    ArticleBarcodeUpdate(id=None, barcode="5414847851230"),
                ],
            ),
        )
        assert res_restock.status == "success"
        avail_arts = (
            db_session.query(Article)
            .filter(
                Article.article_blueprint_id == bp.id,
                Article.status == ArticleStatus.AVAILABLE,
            )
            .all()
        )
        assert len(avail_arts) == 2
        assert all(a.ean == "5414847851230" for a in avail_arts)
        assert all(a.supplier_code == "108962-2864" for a in avail_arts)

    def test_explicit_removed_article_ids_deactivates_exact_piece_in_multi_ean_variant(self, db_session):
        brand, cat, batch = _seed_wms_basics(db_session, "TommyHilfigerBelts", has_ean=True)
        bp = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            article_name="Cintura New Denton",
            description="Cintura in pelle",
            extended_description="Cintura in pelle multi-taglia",
            tags=["cintura"],
            materials=["pelle"],
        )
        db_session.add(bp)
        db_session.flush()

        now = datetime(2026, 12, 1, 10, 0, 0)
        art_95 = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="AM0AM08551-BDS",
            ean="8720114410015",
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
            created_at=now - timedelta(minutes=10),
        )
        art_100 = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="AM0AM08551-BDS",
            ean="8720114410022",
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
            created_at=now - timedelta(minutes=5),
        )
        art_105 = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="AM0AM08551-BDS",
            ean="8720114410039",
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
            created_at=now,
        )
        db_session.add_all([art_95, art_100, art_105])
        db_session.commit()

        # Explicitly remove the middle piece (art_100) AND simultaneously add a new size 110 piece!
        res = catalog_service.update_blueprint(
            db_session,
            bp.id,
            CatalogUpdateRequest(
                color="nero",
                quantity=3,
                removed_article_ids=[str(art_100.id)],
                articles=[
                    ArticleBarcodeUpdate(id=str(art_95.id), barcode="8720114410015"),
                    ArticleBarcodeUpdate(id=str(art_105.id), barcode="8720114410039"),
                    ArticleBarcodeUpdate(id=None, barcode="8720114410046"),
                ],
            ),
        )
        assert res.status == "success"

        db_session.refresh(art_95)
        db_session.refresh(art_100)
        db_session.refresh(art_105)
        assert art_100.status == ArticleStatus.UNAVAILABLE
        assert art_100.ean == "8720114410022"  # Preserved, never deleted or overwritten!
        assert art_95.status == ArticleStatus.AVAILABLE
        assert art_105.status == ArticleStatus.AVAILABLE

        avail_eans = sorted(
            a.ean
            for a in db_session.query(Article)
            .filter(
                Article.article_blueprint_id == bp.id,
                Article.status == ArticleStatus.AVAILABLE,
            )
            .all()
        )
        assert avail_eans == ["8720114410015", "8720114410039", "8720114410046"]

    def test_frontend_apply_all_and_explicit_remove_assets_served(self, db_session):
        client = TestClient(app)

        mag_html = client.get("/magazzino").text
        assert 'id="btn-edit-apply-all-barcodes"' in mag_html
        assert 'id="btn-mob-apply-all-barcodes"' in mag_html

        wh_js = client.get("/static/js/warehouse.js").text
        assert "btn-remove-piece-row" in wh_js
        assert "removed_article_ids" in wh_js
        assert "usa il tasto ✕ sulla singola riga" in wh_js

        imp_js = client.get("/static/js/imports.js").text
        assert "btn-single-apply-all-barcodes" in imp_js
        assert "barcodes:" in imp_js

        stg_js = client.get("/static/js/staging.js").text
        assert "btn-staging-apply-all-barcodes" in stg_js
        assert "btn-mob-staging-apply-all" in stg_js


# ===========================================================================
# 4. Bug 4: Separator-Stripped `supplier_code` Match WITHOUT Color Mask
# ===========================================================================

class TestBug4StrippedSupplierCodeWithoutColorMask:
    def test_both_sides_stripped_supplier_code_matches_and_blocks_color_masked_roots(self, db_session):
        brand, cat, batch = _seed_wms_basics(db_session, "BricsWalletBrand", has_ean=True)
        bp = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="BH109202###",
            skeleton_vendor_code="BH109202",
            article_name="Portafoglio Bric's",
            description="Portafoglio",
            extended_description="Portafoglio in pelle",
            tags=["portafoglio"],
        )
        db_session.add(bp)
        db_session.flush()

        art_brics = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="BH109202.001",
            ean="8016623109206",
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
        )
        art_roncato = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="0130150114",
            ean="8008957555110",
            colors=["marrone"],
            status=ArticleStatus.SOLD,
        )
        db_session.add_all([art_brics, art_roncato])
        db_session.commit()

        # 1. Compact or differently delimited vendor code matches BH109202.001 on both sides
        for query_variant in ("BH109202001", "BH109202-001", "bh109202/001"):
            cands = wms_repo.get_reconciliation_candidates(db_session, query_variant, is_exchange=False)
            assert [a.id for a in cands] == [art_brics.id]
            by_code = wms_repo.get_articles_by_code(db_session, query_variant)
            assert [a.id for a in by_code] == [art_brics.id]

        # 2. Batch check `find_existing_codes_in_wms` finds both AVAILABLE and SOLD stripped codes
        found_set = wms_repo.find_existing_codes_in_wms(
            db_session, ["BH109202001", "01301501-14", "013015-01", "BH109202###"]
        )
        assert "bh109202001" in found_set
        assert "01301501-14" in found_set

        # 3. Color-truncated root ("013015-01") and masked blueprint code ("BH109202###") MUST NOT match!
        assert "013015-01" not in found_set
        assert "bh109202###" not in found_set
        assert wms_repo.get_reconciliation_candidates(db_session, "013015-01", is_exchange=True) == []
        assert wms_repo.get_articles_by_code(db_session, "BH109202###") == []


# ===========================================================================
# 5. Bug 5: LTDB Excel Float/Scientific Normalization & EAN-13 `LIKE` Fallback
# ===========================================================================

class TestBug5ExcelNormalizationAndEan13LikeFallback:
    def test_article_code_normalizer_unit_cases(self):
        assert normalize_excel_article_code(None) is None
        assert normalize_excel_article_code("   ") is None
        assert normalize_excel_article_code("8058988424440.0") == "8058988424440"
        assert normalize_excel_article_code("8058988424440.00") == "8058988424440"
        assert normalize_excel_article_code("8.05898842444e+12") == "8058988424440"
        assert normalize_excel_article_code("8.0566439538231e+23") == "805664395382310000000000"

        # Alphanumeric vendor codes without '+'/'-' exponent sign must remain completely untouched
        assert normalize_excel_article_code("123E5") == "123E5"
        assert normalize_excel_article_code("42E10") == "42E10"
        assert normalize_excel_article_code("BH109202.001") == "BH109202.001"
        assert normalize_excel_article_code("1.5e-2") == "1.5e-2"

        # Checksum-gated EAN-13 prefix extraction
        # 8056643953823 has valid modulo-10 check digit 3
        assert extract_valid_ean13_prefix("8056643953823") == "8056643953823"
        assert extract_valid_ean13_prefix("805664395382310099988877") == "8056643953823"
        # Guess 16-digit non-EAN code fails EAN-13 checksum -> None (zero false prefix matches!)
        assert extract_valid_ean13_prefix("0140361919854268") is None
        assert extract_valid_ean13_prefix("0140361919854") is None
        assert strip_code_separators("BH109202.001") == "bh109202001"

    def test_bidirectional_ean13_24digit_fallback_and_non_ean_exclusion(self, db_session):
        brand_ax, cat_ax, batch_ax = _seed_wms_basics(db_session, "Armani Exchange", has_ean=True)
        bp_ax = ArticleBlueprint(
            brand_id=brand_ax.id,
            category_id=cat_ax.id,
            article_name="Borsa Armani Exchange",
            description="Tracolla AX",
            extended_description="Tracolla AX",
            tags=["tracolla"],
        )
        bp_guess = ArticleBlueprint(
            brand_id=brand_ax.id,
            category_id=cat_ax.id,
            article_name="Portafoglio Guess",
            description="Portafoglio",
            extended_description="Portafoglio",
            tags=["portafoglio"],
        )
        db_session.add_all([bp_ax, bp_guess])
        db_session.flush()

        # DB holds 24-digit Armani Exchange barcode (first 13 digits = valid EAN-13 8056643953823)
        art_ax_24 = Article(
            article_blueprint_id=bp_ax.id,
            batch_id=batch_ax.id,
            supplier_code="942912-CC783",
            ean="805664395382310099988877",
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
        )
        # DB holds 16-digit Guess non-EAN barcode (first 13 digits fail EAN-13 checksum)
        art_guess_16 = Article(
            article_blueprint_id=bp_guess.id,
            batch_id=batch_ax.id,
            supplier_code="SWVG87-001",
            ean="0140361919854268",
            colors=["rosso"],
            status=ArticleStatus.AVAILABLE,
        )
        db_session.add_all([art_ax_24, art_guess_16])
        db_session.commit()

        # 1. Searching 13-digit EAN-13 finds the 24-digit Armani Exchange piece in BOTH wms_repo & pim_repo!
        assert [a.id for a in wms_repo.get_reconciliation_candidates(db_session, "8056643953823", False)] == [art_ax_24.id]
        assert "8056643953823" in wms_repo.find_existing_codes_in_wms(db_session, ["8056643953823"])
        pim_hits = pim_repo.search_by_exact_code(db_session, "8056643953823")
        assert len(pim_hits) == 1
        assert pim_hits[0]["blueprint_id"] == str(bp_ax.id)
        assert pim_hits[0]["allowed_colors"] == ["nero"]

        # 2. Searching corrupted Excel scientific float "8.0566439538231e+23" ALSO finds art_ax_24!
        assert [
            a.id for a in wms_repo.get_reconciliation_candidates(db_session, "8.0566439538231e+23", False)
        ] == [art_ax_24.id]
        pim_sci_hits = pim_repo.search_by_exact_code(db_session, "8.0566439538231e+23")
        assert len(pim_sci_hits) == 1 and pim_sci_hits[0]["blueprint_id"] == str(bp_ax.id)

        # 3. Reverse direction: DB holds 13-digit EAN, incoming scan has 24-digit tag
        art_ax_24.ean = "8056643953823"
        db_session.commit()
        assert [
            a.id
            for a in wms_repo.get_reconciliation_candidates(
                db_session, "805664395382310099988877", False
            )
        ] == [art_ax_24.id]
        assert len(pim_repo.search_by_exact_code(db_session, "805664395382310099988877")) == 1

        # 4. Non-EAN 16-digit Guess code is NEVER matched by 13-digit prefix (checksum gate)
        assert wms_repo.get_reconciliation_candidates(db_session, "0140361919854", False) == []
        assert pim_repo.search_by_exact_code(db_session, "0140361919854") == []

    def test_excel_push_and_ui_sales_normalize_code_and_preserve_forwarder_echo(self, db_session):
        brand, cat, batch = _seed_wms_basics(db_session, "PiquadroPushTest", has_ean=True)
        bp = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            article_name="Zaino Piquadro",
            description="Zaino",
            extended_description="Zaino",
            tags=["zaino"],
        )
        db_session.add(bp)
        db_session.flush()

        art1 = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="CA3214B2-N",
            ean="8058988424440",
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
        )
        art2 = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="CA3214B2-BLU",
            ean="805664395382310099988877",
            colors=["blu"],
            status=ArticleStatus.AVAILABLE,
        )
        db_session.add_all([art1, art2])
        db_session.commit()

        sale_date = date(2026, 12, 11)
        push_rows = [
            ExcelRowPushItem(
                excel_row_index=5,
                excel_file_column=0,
                starting_price=250.0,
                selling_price=250.0,
                is_exchange=False,
                raw_article_code="8058988424440.0",
            ),
            ExcelRowPushItem(
                excel_row_index=6,
                excel_file_column=0,
                starting_price=180.0,
                selling_price=180.0,
                is_exchange=False,
                raw_article_code="8.0566439538231e+23",
            ),
        ]
        res = excel_synchronization_service.ingest_pushed_sales(
            db_session, rows=push_rows, target_date=sale_date
        )

        sales = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.date == sale_date)
            .order_by(ExcelSale.excel_row_index.asc())
            .all()
        )
        assert len(sales) == 2

        # Stored normalized in LTDB DB AND auto-reconciled immediately!
        assert sales[0].raw_article_code == "8058988424440"
        assert sales[0].status == ExcelSaleStatus.RECONCILED
        assert sales[0].article_id == art1.id

        assert sales[1].raw_article_code == "805664395382310000000000"
        assert sales[1].status == ExcelSaleStatus.RECONCILED
        assert sales[1].article_id == art2.id

        # FullState echoes back the untouched raw string from Excel so ltdb_forwarder never loops!
        full_state = res["full_state"] or excel_synchronization_service.build_full_state(
            db_session, sale_date
        )
        by_row = {r.excel_row_index: r for r in full_state.rows}
        assert by_row[5].raw_article_code == "8058988424440.0"
        assert by_row[6].raw_article_code == "8.0566439538231e+23"

        # Also verify LTDB UI transaction creation & inline sale update normalize float codes
        tx_out = loyalty_service.create_transaction(
            db_session,
            TransactionCreateRequest(
                date=sale_date,
                customer_id=None,
                items=[
                    TransactionItemIn(
                        excel_file_column=1,
                        starting_price=99.0,
                        selling_price=99.0,
                        is_exchange=False,
                        raw_article_code="8012345678905.0",
                    )
                ],
            ),
        )
        ui_sale_id = tx_out.items[0].id
        ui_sale = db_session.query(ExcelSale).filter(ExcelSale.id == ui_sale_id).first()
        assert ui_sale.raw_article_code == "8012345678905"

        excel_synchronization_service.update_excel_sale_from_ui(
            db_session,
            ui_sale_id,
            ExcelSaleUpdateRequest(
                excel_file_column=1,
                starting_price=99.0,
                selling_price=99.0,
                is_exchange=False,
                raw_article_code="8.05898842444e+12",
            ),
        )
        db_session.refresh(ui_sale)
        assert ui_sale.raw_article_code == "8058988424440"


# ===========================================================================
# 6. One-Time Database Remediation Script (`remediate_ean_and_sales_codes.py`)
# ===========================================================================

class TestRemediationScript:
    def test_remediation_dry_run_and_apply_idempotency(self, db_session):
        # 1. Brand 'The Bridge' mistakenly still has_ean=True, plus standard brand 'Piquadro'
        bridge, cat, batch = _seed_wms_basics(db_session, "The Bridge", has_ean=True)
        piquadro = Brand(name="Piquadro", has_ean=True)
        db_session.add(piquadro)
        db_session.flush()

        # Blueprint A: Trapped mono-EAN variant (1 SOLD with EAN + 2 AVAILABLE with ean=None & supplier_code=None)
        bp_trapped = ArticleBlueprint(
            brand_id=piquadro.id,
            category_id=cat.id,
            article_name="Cartella Piquadro",
            description="Cartella",
            extended_description="Cartella",
            tags=["cartella"],
        )
        # Blueprint B: Ambiguous multi-EAN variant (2 distinct EANs + 1 NULL -> must be skipped!)
        bp_ambig = ArticleBlueprint(
            brand_id=piquadro.id,
            category_id=cat.id,
            article_name="Cintura Multi Taglia",
            description="Cintura",
            extended_description="Cintura",
            tags=["cintura"],
        )
        # Blueprint C: Legacy zero-EAN variant on has_ean=True brand (must be reported, not fabricated)
        bp_zero = ArticleBlueprint(
            brand_id=piquadro.id,
            category_id=cat.id,
            article_name="Ombrello Legacy",
            description="Ombrello",
            extended_description="Ombrello",
            tags=["ombrello"],
        )
        # Blueprint D: The Bridge zero-EAN variant (has_ean becomes False -> NOT flagged as unremediable)
        bp_bridge = ArticleBlueprint(
            brand_id=bridge.id,
            category_id=cat.id,
            article_name="Borsa Story",
            description="Borsa",
            extended_description="Borsa",
            tags=["borsa"],
        )
        db_session.add_all([bp_trapped, bp_ambig, bp_zero, bp_bridge])
        db_session.flush()

        a_sold = Article(
            article_blueprint_id=bp_trapped.id,
            batch_id=batch.id,
            supplier_code="CA4021W92-N",
            ean="8024671500012",
            colors=["nero"],
            status=ArticleStatus.SOLD,
        )
        a_null_1 = Article(
            article_blueprint_id=bp_trapped.id,
            batch_id=batch.id,
            supplier_code=None,
            ean=None,
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
        )
        a_null_2 = Article(
            article_blueprint_id=bp_trapped.id,
            batch_id=batch.id,
            supplier_code="CA4021W92-N",
            ean=None,
            colors=["nero"],
            status=ArticleStatus.AVAILABLE,
        )

        amb_1 = Article(
            article_blueprint_id=bp_ambig.id,
            batch_id=batch.id,
            supplier_code="BELT-99",
            ean="8000000000011",
            colors=["blu"],
            status=ArticleStatus.SOLD,
        )
        amb_2 = Article(
            article_blueprint_id=bp_ambig.id,
            batch_id=batch.id,
            supplier_code="BELT-99",
            ean="8000000000028",
            colors=["blu"],
            status=ArticleStatus.SOLD,
        )
        amb_null = Article(
            article_blueprint_id=bp_ambig.id,
            batch_id=batch.id,
            supplier_code="BELT-99",
            ean=None,
            colors=["blu"],
            status=ArticleStatus.AVAILABLE,
        )

        z_null = Article(
            article_blueprint_id=bp_zero.id,
            batch_id=batch.id,
            supplier_code="UMB-01",
            ean=None,
            colors=["grigio"],
            status=ArticleStatus.AVAILABLE,
        )
        tb_null = Article(
            article_blueprint_id=bp_bridge.id,
            batch_id=batch.id,
            supplier_code="04123401-14",
            ean=None,
            colors=["cuoio"],
            status=ArticleStatus.AVAILABLE,
        )

        corrupted_sale = ExcelSale(
            date=date(2026, 11, 20),
            excel_row_index=1,
            excel_file_column=0,
            status=ExcelSaleStatus.ORPHAN,
            starting_price=120.0,
            selling_price=120.0,
            is_exchange=False,
            raw_article_code="8.0566439538231e+23",
            origin=ExcelSaleOrigin.EXCEL,
        )
        db_session.add_all(
            [a_sold, a_null_1, a_null_2, amb_1, amb_2, amb_null, z_null, tb_null, corrupted_sale]
        )
        db_session.commit()

        # 1. DRY-RUN: reports exact counts without mutating DB
        dry_report = run_remediation(db_session, apply_changes=False)
        assert dry_report["mode"] == "DRY_RUN"
        assert dry_report["the_bridge_updated"] is True
        assert dry_report["remediated_variants_count"] == 1
        assert dry_report["remediated_articles_count"] == 2
        assert dry_report["remediated_available_articles_count"] == 2
        assert dry_report["remediated_supplier_codes_count"] == 1
        assert len(dry_report["skipped_ambiguous_multi_ean_variants"]) == 1
        assert len(dry_report["unremediable_zero_ean_variants"]) == 1
        assert dry_report["unremediable_zero_ean_variants"][0]["blueprint_id"] == str(bp_zero.id)
        assert dry_report["normalized_sales_codes_count"] == 1

        db_session.refresh(a_null_1)
        db_session.refresh(bridge)
        db_session.refresh(corrupted_sale)
        assert a_null_1.ean is None  # Untouched in dry-run!
        assert bridge.has_ean is True
        assert corrupted_sale.raw_article_code == "8.0566439538231e+23"

        # 2. APPLY: commits all changes cleanly
        apply_report = run_remediation(db_session, apply_changes=True)
        assert apply_report["mode"] == "APPLY"
        assert apply_report["remediated_articles_count"] == 2
        assert apply_report["normalized_sales_codes_count"] == 1

        db_session.expire_all()
        assert bridge.has_ean is False
        assert a_null_1.ean == "8024671500012"
        assert a_null_1.supplier_code == "CA4021W92-N"
        assert a_null_2.ean == "8024671500012"
        assert amb_null.ean is None  # Ambiguous multi-EAN untouched
        assert z_null.ean is None
        assert corrupted_sale.raw_article_code == "805664395382310000000000"

        # 3. IDEMPOTENCY: second apply finds 0 remaining mutations
        second_report = run_remediation(db_session, apply_changes=True)
        assert second_report["the_bridge_updated"] is False
        assert second_report["remediated_articles_count"] == 0
        assert second_report["normalized_sales_codes_count"] == 0

    def test_remediation_cli_dry_run_opens_sqlite_file_readonly(self, tmp_path, monkeypatch, capsys):
        import sys
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from src.models.base import Base
        from scripts.various.remediate_ean_and_sales_codes import main as remediation_main

        db_file = tmp_path / "cli_remediation_test.db"
        engine = create_engine(f"sqlite:///{db_file}")
        Base.metadata.create_all(bind=engine)
        SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        with SessionLocal() as s:
            s.add(Brand(name="The Bridge", has_ean=True))
            s.commit()
        engine.dispose()

        monkeypatch.setattr(
            sys,
            "argv",
            ["remediate_ean_and_sales_codes.py", "--db-path", str(db_file), "--dry-run"],
        )
        rc = remediation_main()
        assert rc == 0
        captured = capsys.readouterr()
        assert "DRY_RUN" in captured.out
        assert "The Bridge" in captured.out
