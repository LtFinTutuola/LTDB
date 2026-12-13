from datetime import date, datetime
from unittest.mock import patch

from src.models.excel_sales import ExcelSale, ExcelSaleStatus
from src.models.pim import ArticleBlueprint, Brand, Category
from src.models.wms import Article, ArticleMovement, ArticleStatus, Batch, MovementReason, Supplier
from src.schemas.catalog import CatalogUpdateRequest
from src.services.catalog_service import update_blueprint
from src.services.excel_synchronization_service import get_sale_detail
from src.services.wms_service import register_inbound_movement


def _seed_catalog_context(db_session, *, brand_name: str, has_ean: bool = True):
    brand = Brand(name=brand_name, has_ean=has_ean)
    category = Category(name=f"Cat-{brand_name}", description="Test category")
    db_session.add_all([brand, category])
    db_session.flush()
    bp = ArticleBlueprint(
        brand_id=str(brand.id),
        category_id=str(category.id),
        article_name=f"Articolo {brand_name}",
        description="Desc",
        extended_description="Ext desc",
        tags=[],
        materials=[],
    )
    db_session.add(bp)
    db_session.flush()
    return brand, bp


def test_catalog_manual_unload_and_reactivation_create_article_movements(db_session):
    """
    Manual piece removal (`removed_article_ids`), manual quantity decrement (`diff < 0`),
    and manual reactivation (`diff > 0` on UNAVAILABLE) must all persist explicit
    ArticleMovement records (`MANUAL_UNLOAD` / `MANUAL_REACTIVATION`).
    """
    _, bp = _seed_catalog_context(db_session, brand_name="ManualMovBrand", has_ean=True)
    created_ids = register_inbound_movement(
        db=db_session,
        job_id="manual-mov-01",
        blueprint_id=str(bp.id),
        quantity=3,
        supplier_code="MM-001",
        eans=["8001111111111", "8002222222222", "8003333333333"],
        colors=["black"],
        commit_changes=True,
    )

    # 1. Explicit per-piece removal of piece 0 via removed_article_ids
    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="black",
                quantity=2,
                removed_article_ids=[created_ids[0]],
                articles=[
                    {"id": created_ids[1], "barcode": "8002222222222"},
                    {"id": created_ids[2], "barcode": "8003333333333"},
                ],
            ),
        )

    movs_0 = (
        db_session.query(ArticleMovement)
        .filter(ArticleMovement.article_id == created_ids[0])
        .all()
    )
    codes_0 = [m.reason.code for m in movs_0]
    assert "INGESTION" in codes_0
    assert "MANUAL_UNLOAD" in codes_0
    unload_reason = next(m.reason for m in movs_0 if m.reason.code == "MANUAL_UNLOAD")
    assert unload_reason.sign == -1

    # 2. Manual quantity decrement (diff < 0) deactivates another piece
    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="black",
                quantity=1,
            ),
        )

    all_unloads = (
        db_session.query(ArticleMovement)
        .join(MovementReason, ArticleMovement.reason_id == MovementReason.id)
        .filter(MovementReason.code == "MANUAL_UNLOAD")
        .all()
    )
    assert len(all_unloads) == 2

    # 3. Manual quantity increment (diff > 0) reactivates an UNAVAILABLE piece
    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="black",
                quantity=2,
                articles=[
                    {"id": created_ids[2], "barcode": "8003333333333"},
                    {"id": None, "barcode": "8001111111111"},
                ],
            ),
        )

    reactivations = (
        db_session.query(ArticleMovement)
        .join(MovementReason, ArticleMovement.reason_id == MovementReason.id)
        .filter(MovementReason.code == "MANUAL_REACTIVATION")
        .all()
    )
    assert len(reactivations) == 1
    assert reactivations[0].reason.sign == 1


def test_sale_detail_multi_ean_manually_unloaded_with_variant_stock(db_session):
    """
    Reproduces Test 7 (Okkia Firenze multi-EAN):
    - 6 physical units of color 'black' across 5 distinct EANs; 1 unit (EAN 8056211374739)
      manually unloaded via Warehouse (`removed_article_ids`), leaving 5 AVAILABLE units.
    - 1 extra physical unit of color 'red' on the SAME blueprint (must be excluded from
      the 'black' variant stock & movement timeline).
    """
    _, bp = _seed_catalog_context(db_session, brand_name="OkkiaTest", has_ean=True)
    black_eans = [
        "8056211374739",
        "8056211374746",
        "8056211374753",
        "8056211374753",
        "8056211374760",
        "8056211374777",
    ]
    black_ids = register_inbound_movement(
        db=db_session,
        job_id="okkia-black",
        blueprint_id=str(bp.id),
        quantity=6,
        supplier_code="0K058BK",
        eans=black_eans,
        colors=["black"],
        commit_changes=True,
    )
    # Different color variant on same blueprint — must NOT leak into 'black' timeline/stock
    register_inbound_movement(
        db=db_session,
        job_id="okkia-red",
        blueprint_id=str(bp.id),
        quantity=1,
        supplier_code="0K058RD",
        eans=["8056211379999"],
        colors=["red"],
        commit_changes=True,
    )

    # Manually unload the single piece with EAN 8056211374739
    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="black",
                quantity=5,
                removed_article_ids=[black_ids[0]],
                articles=[
                    {"id": black_ids[1], "barcode": "8056211374746"},
                    {"id": black_ids[2], "barcode": "8056211374753"},
                    {"id": black_ids[3], "barcode": "8056211374753"},
                    {"id": black_ids[4], "barcode": "8056211374760"},
                    {"id": black_ids[5], "barcode": "8056211374777"},
                ],
            ),
        )

    orphan_sale = ExcelSale(
        excel_row_index=10,
        date=date(2026, 12, 13),
        raw_article_code="8056211374739",
        status=ExcelSaleStatus.ORPHAN,
    )
    db_session.add(orphan_sale)
    db_session.commit()

    detail = get_sale_detail(db_session, str(orphan_sale.id))

    assert detail["detail_status"] == "OUT_OF_STOCK"
    assert detail["mismatch_reason_code"] == "MANUALLY_UNLOADED"
    assert detail["inventory"] == 0
    assert detail["code_inventory"] == 0
    assert detail["variant_inventory"] == 5
    assert detail["other_variant_available_count"] == 5
    assert detail["total_units"] == 6
    assert detail["supplier_code"] == "0K058BK"
    assert detail["is_multi_ean"] is True
    assert detail["code_status_breakdown"] == {
        "available": 0,
        "sold": 0,
        "unavailable": 1,
        "lost": 0,
    }

    reason_low = (detail["not_associated_reason"] or "").lower()
    assert "non associato" in reason_low
    assert "scaricato manualmente" in reason_low
    assert "5 altri pezzi" in reason_low
    assert detail["guidance_message"] and "magazzino" in detail["guidance_message"].lower()

    # Check per-EAN breakdown includes all 5 black EANs and excludes red EAN
    breakdown_by_ean = {row["ean"]: row for row in detail["ean_breakdown"]}
    assert "8056211379999" not in breakdown_by_ean
    assert set(breakdown_by_ean.keys()) == set(black_eans)
    assert detail["ean_breakdown"][0]["ean"] == "8056211374739"
    assert detail["ean_breakdown"][0]["is_target_code"] is True
    assert detail["ean_breakdown"][0]["unavailable"] == 1
    assert breakdown_by_ean["8056211374753"]["available"] == 2

    # Check full movement timeline covers all 6 black units + manual unload of target EAN
    timeline = detail["movements_timeline"]
    inbound_total = sum(ev["quantity"] for ev in timeline if ev["event_type"] == "INBOUND")
    unload_events = [ev for ev in timeline if ev["event_type"] == "MANUAL_UNLOAD"]
    assert inbound_total == 6
    assert len(unload_events) == 1
    assert unload_events[0]["ean"] == "8056211374739"
    assert unload_events[0]["is_target_code"] is True
    assert unload_events[0]["label"] == "Scarico manuale"
    assert all(ev["ean"] != "8056211379999" for ev in timeline)


def test_sale_detail_multi_ean_already_sold_with_other_variant_stock(db_session):
    """
    When all pieces of a scanned EAN are SOLD while other pieces of the same color
    variant with different EANs remain AVAILABLE, mismatch_reason_code is ALREADY_SOLD
    and other_variant_available_count reflects the remaining stock.
    """
    _, bp = _seed_catalog_context(db_session, brand_name="SoldMultiBrand", has_ean=True)
    ids = register_inbound_movement(
        db=db_session,
        job_id="sold-multi-01",
        blueprint_id=str(bp.id),
        quantity=3,
        supplier_code="SM-100",
        eans=["8000000000011", "8000000000022", "8000000000033"],
        colors=["blu"],
        commit_changes=True,
    )
    sold_art = db_session.query(Article).filter(Article.id == ids[0]).first()
    sold_art.status = ArticleStatus.SOLD
    sale_reason = MovementReason(code="EXCEL_SALE", sign=-1)
    db_session.add(sale_reason)
    db_session.flush()
    db_session.add(ArticleMovement(article_id=str(sold_art.id), reason_id=str(sale_reason.id), notes="Sold"))

    orphan_sale = ExcelSale(
        excel_row_index=20,
        date=date(2026, 12, 13),
        raw_article_code="8000000000011",
        status=ExcelSaleStatus.ORPHAN,
    )
    db_session.add(orphan_sale)
    db_session.commit()

    detail = get_sale_detail(db_session, str(orphan_sale.id))

    assert detail["detail_status"] == "OUT_OF_STOCK"
    assert detail["mismatch_reason_code"] == "ALREADY_SOLD"
    assert detail["code_inventory"] == 0
    assert detail["variant_inventory"] == 2
    assert detail["other_variant_available_count"] == 2
    assert detail["is_multi_ean"] is True
    assert "già venduti" in (detail["not_associated_reason"] or "").lower()
    assert "2 altri pezzi" in (detail["not_associated_reason"] or "").lower()


def test_sale_detail_reconciled_multi_ean_shows_full_variant_timeline_with_barcodes(db_session):
    """
    For a RECONCILED sale on a multi-EAN color variant, get_sale_detail exposes the
    full variant movement timeline (including other EANs and manual unloads) with
    barcode annotations and target-code highlighting.
    """
    _, bp = _seed_catalog_context(db_session, brand_name="RecMultiBrand", has_ean=True)
    ids = register_inbound_movement(
        db=db_session,
        job_id="rec-multi-01",
        blueprint_id=str(bp.id),
        quantity=3,
        supplier_code="RM-200",
        eans=["8011111111111", "8022222222222", "8033333333333"],
        colors=["nero"],
        commit_changes=True,
    )
    # Mark piece 0 as SOLD and reconciled; manually unload piece 2
    art0 = db_session.query(Article).filter(Article.id == ids[0]).first()
    art0.status = ArticleStatus.SOLD
    sale_reason = MovementReason(code="EXCEL_SALE", sign=-1)
    db_session.add(sale_reason)
    db_session.flush()
    db_session.add(ArticleMovement(article_id=str(art0.id), reason_id=str(sale_reason.id), notes="Sold"))
    db_session.commit()

    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="nero",
                quantity=1,
                removed_article_ids=[ids[2]],
                articles=[{"id": ids[1], "barcode": "8022222222222"}],
            ),
        )

    rec_sale = ExcelSale(
        excel_row_index=30,
        date=date(2026, 12, 13),
        raw_article_code="8011111111111",
        article_id=str(art0.id),
        status=ExcelSaleStatus.RECONCILED,
    )
    db_session.add(rec_sale)
    db_session.commit()

    detail = get_sale_detail(db_session, str(rec_sale.id))

    assert detail["detail_status"] == "RECONCILED"
    assert detail["is_multi_ean"] is True
    assert detail["variant_inventory"] == 1
    assert detail["code_inventory"] == 0
    assert detail["total_units"] == 3
    event_types = {ev["event_type"] for ev in detail["movements_timeline"]}
    assert {"INBOUND", "SALE", "MANUAL_UNLOAD"}.issubset(event_types)
    sale_ev = next(ev for ev in detail["movements_timeline"] if ev["event_type"] == "SALE")
    assert sale_ev["ean"] == "8011111111111"
    assert sale_ev["is_target_code"] is True
    unload_ev = next(ev for ev in detail["movements_timeline"] if ev["event_type"] == "MANUAL_UNLOAD")
    assert unload_ev["ean"] == "8033333333333"
    assert unload_ev["is_target_code"] is False


def test_sale_detail_mono_ean_and_no_ean_keep_slim_timeline_without_barcode_column(db_session):
    """
    Mono-EAN variants and no-EAN brands (has_ean=False, e.g. The Bridge) must keep
    `is_multi_ean=False` and slim 4-key timeline items (no `ean` / `is_target_code`).
    """
    _, bp_mono = _seed_catalog_context(db_session, brand_name="MonoBrand", has_ean=True)
    mono_ids = register_inbound_movement(
        db=db_session,
        job_id="mono-01",
        blueprint_id=str(bp_mono.id),
        quantity=2,
        supplier_code="MONO-1",
        ean="8099999999999",
        colors=["marrone"],
        commit_changes=True,
    )
    sale_mono = ExcelSale(
        excel_row_index=40,
        date=date(2026, 12, 13),
        raw_article_code="8099999999999",
        article_id=mono_ids[0],
        status=ExcelSaleStatus.RECONCILED,
    )

    _, bp_no_ean = _seed_catalog_context(db_session, brand_name="TheBridgeTest", has_ean=False)
    no_ean_ids = register_inbound_movement(
        db=db_session,
        job_id="no-ean-01",
        blueprint_id=str(bp_no_ean.id),
        quantity=2,
        supplier_code="TB-500",
        ean=None,
        colors=["cuoio"],
        commit_changes=True,
    )
    sale_no_ean = ExcelSale(
        excel_row_index=41,
        date=date(2026, 12, 13),
        raw_article_code="TB-500",
        article_id=no_ean_ids[0],
        status=ExcelSaleStatus.RECONCILED,
    )

    db_session.add_all([sale_mono, sale_no_ean])
    db_session.commit()

    for sale in (sale_mono, sale_no_ean):
        detail = get_sale_detail(db_session, str(sale.id))
        assert detail["is_multi_ean"] is False
        assert len(detail["movements_timeline"]) >= 1
        for ev in detail["movements_timeline"]:
            assert set(ev.keys()) == {"date", "event_type", "label", "quantity"}


def test_sale_detail_legacy_unavailable_without_movement_synthesizes_manual_unload(db_session):
    """
    Historical UNAVAILABLE pieces deactivated before MANUAL_UNLOAD tracking existed
    (no MANUAL_UNLOAD ArticleMovement in DB) must still trigger MANUALLY_UNLOADED
    and synthesize a 'Scarico manuale' event in movements_timeline.
    """
    _, bp = _seed_catalog_context(db_session, brand_name="LegacyUnavailBrand", has_ean=True)
    supplier = Supplier(company_name="LegacySup")
    db_session.add(supplier)
    db_session.flush()
    batch = Batch(
        supplier_id=str(supplier.id),
        delivery_note_number="DDT-LEGACY",
        document_date=date(2026, 10, 1),
    )
    db_session.add(batch)
    db_session.flush()

    art_unavail = Article(
        article_blueprint_id=str(bp.id),
        batch_id=str(batch.id),
        supplier_code="LEG-01",
        ean="8077777777771",
        colors=["verde"],
        status=ArticleStatus.UNAVAILABLE,
    )
    art_unavail.created_at = datetime(2026, 10, 1, 9, 0, 0)
    art_unavail.updated_at = datetime(2026, 12, 10, 14, 0, 0)

    art_avail = Article(
        article_blueprint_id=str(bp.id),
        batch_id=str(batch.id),
        supplier_code="LEG-01",
        ean="8077777777772",
        colors=["verde"],
        status=ArticleStatus.AVAILABLE,
    )
    art_avail.created_at = datetime(2026, 10, 1, 9, 0, 0)

    db_session.add_all([art_unavail, art_avail])
    db_session.flush()

    orphan_sale = ExcelSale(
        excel_row_index=50,
        date=date(2026, 12, 13),
        raw_article_code="8077777777771",
        status=ExcelSaleStatus.ORPHAN,
    )
    db_session.add(orphan_sale)
    db_session.commit()

    detail = get_sale_detail(db_session, str(orphan_sale.id))

    assert detail["detail_status"] == "OUT_OF_STOCK"
    assert detail["mismatch_reason_code"] == "MANUALLY_UNLOADED"
    assert detail["variant_inventory"] == 1
    assert detail["other_variant_available_count"] == 1
    assert detail["is_multi_ean"] is True

    unload_events = [ev for ev in detail["movements_timeline"] if ev["event_type"] == "MANUAL_UNLOAD"]
    assert len(unload_events) == 1
    assert unload_events[0]["date"] == "2026-12-10"
    assert unload_events[0]["label"] == "Scarico manuale"
    assert unload_events[0]["ean"] == "8077777777771"
    assert unload_events[0]["is_target_code"] is True



def test_update_blueprint_reactivation_auto_reconciles_orphan_sale_okkia_case(db_session):
    """
    Reproduces the OKKIA Firenze case from 20261213_142421_log.txt (L57):
    When an operator restores a previously UNAVAILABLE piece via Warehouse
    (`update_blueprint`), any matching ORPHAN ExcelSale for that EAN must be
    automatically reconciled in the same transaction.
    """
    _, bp = _seed_catalog_context(db_session, brand_name="OkkiaRestore", has_ean=True)
    eans = [
        "8056211374739",
        "8056211374746",
        "8056211374753",
        "8056211374753",
        "8056211374760",
        "8056211374777",
    ]
    ids = register_inbound_movement(
        db=db_session,
        job_id="okkia-restore-01",
        blueprint_id=str(bp.id),
        quantity=6,
        supplier_code="0K058BK",
        eans=eans,
        colors=["black"],
        commit_changes=True,
    )

    # First unload piece 0 (8056211374739)
    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="black",
                quantity=5,
                removed_article_ids=[ids[0]],
                articles=[
                    {"id": ids[1], "barcode": "8056211374746"},
                    {"id": ids[2], "barcode": "8056211374753"},
                    {"id": ids[3], "barcode": "8056211374753"},
                    {"id": ids[4], "barcode": "8056211374760"},
                    {"id": ids[5], "barcode": "8056211374777"},
                ],
            ),
        )

    # Create waiting ORPHAN sale for 8056211374739
    orphan_sale = ExcelSale(
        excel_row_index=60,
        date=date(2026, 12, 13),
        raw_article_code="8056211374739",
        status=ExcelSaleStatus.ORPHAN,
    )
    db_session.add(orphan_sale)
    db_session.commit()

    # Now operator removes 8056211374777 and restores 8056211374739 (exact log L57 action)
    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="black",
                quantity=5,
                removed_article_ids=[ids[5]],
                articles=[
                    {"id": ids[1], "barcode": "8056211374746"},
                    {"id": ids[2], "barcode": "8056211374753"},
                    {"id": ids[3], "barcode": "8056211374753"},
                    {"id": ids[4], "barcode": "8056211374760"},
                    {"id": None, "barcode": "8056211374739"},
                ],
            ),
        )

    db_session.refresh(orphan_sale)
    assert orphan_sale.status == ExcelSaleStatus.RECONCILED
    assert orphan_sale.article_id == ids[0]

    restored_art = db_session.query(Article).filter(Article.id == ids[0]).first()
    assert restored_art.status == ArticleStatus.SOLD

    detail = get_sale_detail(db_session, str(orphan_sale.id))
    assert detail["detail_status"] == "RECONCILED"
    assert detail["variant_inventory"] == 4
    event_types = {ev["event_type"] for ev in detail["movements_timeline"]}
    assert {"INBOUND", "MANUAL_UNLOAD", "MANUAL_REACTIVATION", "SALE"}.issubset(event_types)


def test_update_blueprint_restock_auto_reconciles_orphan_sale_armani_case(db_session):
    """
    Reproduces the Armani Exchange Shopping Bag case from 20261213_142421_log.txt (L123):
    When an operator increases quantity from 0 to 1 in Warehouse creating a new AVAILABLE
    piece (24-char EAN), a waiting ORPHAN sale matching it (including via 13-digit EAN
    LIKE fallback) is automatically reconciled while unrelated ORPHAN sales stay untouched.
    """
    _, bp = _seed_catalog_context(db_session, brand_name="ArmaniRestore", has_ean=True)
    # Seed 1 already-SOLD piece so stock is 0
    ids = register_inbound_movement(
        db=db_session,
        job_id="armani-01",
        blueprint_id=str(bp.id),
        quantity=1,
        supplier_code="XW000285-AF26995-M6027",
        ean="805664393328310900000000",
        colors=["antagonist/script"],
        commit_changes=True,
    )
    existing = db_session.query(Article).filter(Article.id == ids[0]).first()
    existing.status = ArticleStatus.SOLD
    db_session.commit()

    # Waiting ORPHAN sale with 13-digit prefix of the 24-char Armani barcode
    orphan_armani = ExcelSale(
        excel_row_index=70,
        date=date(2026, 12, 13),
        raw_article_code="8056643933283",
        status=ExcelSaleStatus.ORPHAN,
    )
    unrelated_orphan = ExcelSale(
        excel_row_index=71,
        date=date(2026, 12, 13),
        raw_article_code="9999999999999",
        status=ExcelSaleStatus.ORPHAN,
    )
    db_session.add_all([orphan_armani, unrelated_orphan])
    db_session.commit()

    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="antagonist/script",
                vendor_code="XW000285-AF26995-M6027",
                quantity=1,
                articles=[{"id": None, "barcode": "805664393328310900000000"}],
            ),
        )

    db_session.refresh(orphan_armani)
    db_session.refresh(unrelated_orphan)
    assert orphan_armani.status == ExcelSaleStatus.RECONCILED
    assert orphan_armani.article_id is not None
    assert orphan_armani.article_id != ids[0]
    assert unrelated_orphan.status == ExcelSaleStatus.ORPHAN
    assert unrelated_orphan.article_id is None


def test_update_blueprint_barcode_correction_auto_reconciles_orphan_sale(db_session):
    """
    When an operator corrects a typo in an existing AVAILABLE piece's barcode in
    Warehouse so it now matches a waiting ORPHAN sale, the sale is auto-reconciled.
    """
    _, bp = _seed_catalog_context(db_session, brand_name="TypoFixBrand", has_ean=True)
    ids = register_inbound_movement(
        db=db_session,
        job_id="typofix-01",
        blueprint_id=str(bp.id),
        quantity=1,
        supplier_code="TF-01",
        ean="8000000000999",
        colors=["nero"],
        commit_changes=True,
    )
    orphan_sale = ExcelSale(
        excel_row_index=80,
        date=date(2026, 12, 13),
        raw_article_code="8000000000123",
        status=ExcelSaleStatus.ORPHAN,
    )
    db_session.add(orphan_sale)
    db_session.commit()

    with patch("src.services.catalog_service.LLMClient"):
        update_blueprint(
            db_session,
            str(bp.id),
            CatalogUpdateRequest(
                color="nero",
                quantity=1,
                articles=[{"id": ids[0], "barcode": "8000000000123"}],
            ),
        )

    db_session.refresh(orphan_sale)
    assert orphan_sale.status == ExcelSaleStatus.RECONCILED
    assert orphan_sale.article_id == ids[0]
