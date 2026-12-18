import pytest
from datetime import date
import openpyxl
import os
from tempfile import NamedTemporaryFile

from src.services.excel_synchronization_service import ingest_daily_sales, find_candidates, reconcile_sale
from src.repositories.excel_synchronization_repo import excel_synchronization_repo
from src.schemas.excel_sales import ExcelSaleStatus

def create_mock_excel(rows_data, has_headers_at_699=True):
    wb = openpyxl.Workbook()
    sheet = wb.active
    
    for r_idx, row_vals in enumerate(rows_data, start=1):
        for c_idx, val in enumerate(row_vals, start=1):
            sheet.cell(row=r_idx, column=c_idx, value=val)
            
    if has_headers_at_699:
        # Put headers at 699
        headers = ["PREZZO", "CAT1", "CAT2", "CAT3", "CAT4", "CAT5", "CAT6", "CAT7", "CAT8", "J", "K", "RESO"]
        for c_idx, val in enumerate(headers, start=1):
            sheet.cell(row=699, column=c_idx, value=val)
            
    temp_file = NamedTemporaryFile(delete=False, suffix=".xlsx")
    wb.save(temp_file.name)
    wb.close()
    return temp_file.name


def test_ingest_no_headers_format(db_session):
    # Rows: 1. normal, 2. normal exchange, 3. empty (should stop)
    # A=starting, B-I=selling, L=is_exchange
    rows = [
        [100.0, 90.0, None, None, None, None, None, None, None, None, None, None],
        [50.0, None, 45.0, None, None, None, None, None, None, None, None, "X"],
    ]
    file_path = create_mock_excel(rows)
    target_date = date(2026, 9, 29)
    
    try:
        inserted_ids = ingest_daily_sales(db_session, file_path, target_date)
        assert len(inserted_ids) == 2
        
        # Verify first row
        records = excel_synchronization_repo.get_pending_records(db_session)
        assert len(records) == 2
        r1, r2 = records
        
        assert r1.excel_row_index == 1
        assert r1.excel_file_column == 0
        assert r1.starting_price == 100.0
        assert r1.selling_price == 90.0
        assert r1.is_exchange is False
        assert r1.status == ExcelSaleStatus.ORPHAN
        
        assert r2.excel_row_index == 2
        assert r2.excel_file_column == 1
        assert r2.starting_price == 50.0
        assert r2.selling_price == 45.0
        assert r2.is_exchange is True
        assert r2.status == ExcelSaleStatus.ORPHAN
    finally:
        os.remove(file_path)


def test_unprocessable_row(db_session):
    # Row with bad data
    rows = [
        ["invalid", 90.0, None, None, None, None, None, None, None, None, None, None],
    ]
    file_path = create_mock_excel(rows)
    target_date = date(2026, 9, 29)
    
    try:
        inserted_ids = ingest_daily_sales(db_session, file_path, target_date)
        assert len(inserted_ids) == 1
        
        records = excel_synchronization_repo.get_pending_records(db_session)
        assert len(records) == 1
        r1 = records[0]
        
        assert r1.status == ExcelSaleStatus.UNPROCESSABLE
        assert r1.starting_price is None
        assert r1.selling_price is None
    finally:
        os.remove(file_path)


def test_row_count_resume(db_session):
    # Idempotency / resume
    rows = [
        [10.0, 9.0, None, None, None, None, None, None, None, None, None, None],
        [20.0, 19.0, None, None, None, None, None, None, None, None, None, None],
    ]
    file_path = create_mock_excel(rows)
    target_date = date(2026, 9, 29)
    
    try:
        # Ingest first time: should insert 2 rows
        inserted_ids = ingest_daily_sales(db_session, file_path, target_date)
        assert len(inserted_ids) == 2
        
        # Second time: should insert 0 rows
        inserted_ids2 = ingest_daily_sales(db_session, file_path, target_date)
        assert len(inserted_ids2) == 0
        
        # Add a 3rd row and save
        wb = openpyxl.load_workbook(file_path)
        sheet = wb.active
        sheet.cell(row=3, column=1, value=30.0)
        sheet.cell(row=3, column=3, value=25.0) # Column C
        wb.save(file_path)
        wb.close()
        
        # Third time: should insert 1 row (the 3rd one)
        inserted_ids3 = ingest_daily_sales(db_session, file_path, target_date)
        assert len(inserted_ids3) == 1
        
        records = excel_synchronization_repo.get_pending_records(db_session)
        assert len(records) == 3
        
        r3 = next(r for r in records if r.excel_row_index == 3)
        assert r3.starting_price == 30.0
        assert r3.selling_price == 25.0
        assert r3.excel_file_column == 1
    finally:
        os.remove(file_path)

from src.models.wms import Article, ArticleStatus, ArticleMovement, MovementReason, Batch, Supplier
from src.models.pim import ArticleBlueprint, Brand
from src.schemas.excel_sales import ExcelSaleCreate

def create_base_data(db_session):
    brand = Brand(name="Test Brand")
    db_session.add(brand)
    db_session.commit()
    
    bp = ArticleBlueprint(article_name="Test", description="Test desc", extended_description="Test ext desc", brand_id=str(brand.id))
    db_session.add(bp)
    db_session.commit()
    
    supp = Supplier(company_name="Test Supplier")
    db_session.add(supp)
    db_session.commit()
    
    batch = Batch(supplier_id=str(supp.id), delivery_note_number="123", document_date=date(2023,1,1))
    db_session.add(batch)
    db_session.commit()
    
    return str(bp.id), str(batch.id)

def test_find_candidates_and_reconcile(db_session):
    blueprint1_id, batch_id = create_base_data(db_session)
    
    a1 = Article(article_blueprint_id=blueprint1_id, batch_id=batch_id, supplier_code="VEND-XYZ", colors=["Red"], status=ArticleStatus.AVAILABLE)
    a2 = Article(article_blueprint_id=blueprint1_id, batch_id=batch_id, supplier_code="VEND-XYZ", colors=["Red"], status=ArticleStatus.AVAILABLE)
    a3 = Article(article_blueprint_id=blueprint1_id, batch_id=batch_id, supplier_code="VEND-XYZ", colors=["Blue"], status=ArticleStatus.AVAILABLE)
    a4 = Article(article_blueprint_id=blueprint1_id, batch_id=batch_id, supplier_code="VEND-XYZ", colors=["Blue"], status=ArticleStatus.AVAILABLE)
    db_session.add_all([a1, a2, a3, a4])
    db_session.commit()
    db_session.refresh(a1)
    
    candidates = find_candidates(db_session, "VEND-XYZ", is_exchange=False)
    assert len(candidates) == 2
    colors_returned = {c["colors"][0].lower() for c in candidates}
    assert "red" in colors_returned
    assert "blue" in colors_returned
    
    selected_article_id = str(a1.id)
    
    sale_in = ExcelSaleCreate(date=date(2023, 10, 1), excel_row_index=1, status=ExcelSaleStatus.ORPHAN, is_exchange=False)
    db_sale = excel_synchronization_repo.create(db_session, obj_in=sale_in)
    
    result = reconcile_sale(db_session, str(db_sale.id), selected_article_id)
    assert result["status"] == "ok"
    
    db_session.refresh(db_sale)
    assert db_sale.status == ExcelSaleStatus.RECONCILED
    assert str(db_sale.article_id) == selected_article_id
    
    db_session.refresh(a1)
    assert a1.status == ArticleStatus.SOLD
    
    mov = db_session.query(ArticleMovement).filter(ArticleMovement.article_id == a1.id).first()
    assert mov is not None
    assert mov.reason.code == "EXCEL_SALE"
    assert mov.reason.sign == -1

def test_reconcile_exchange(db_session):
    blueprint1_id, batch_id = create_base_data(db_session)
    
    a1 = Article(article_blueprint_id=blueprint1_id, batch_id=batch_id, supplier_code="VEND-RET", colors=["Green"], status=ArticleStatus.SOLD)
    db_session.add(a1)
    db_session.commit()
    db_session.refresh(a1)
    
    sale_in = ExcelSaleCreate(date=date(2023, 10, 2), excel_row_index=1, status=ExcelSaleStatus.ORPHAN, is_exchange=True)
    db_sale = excel_synchronization_repo.create(db_session, obj_in=sale_in)
    
    result = reconcile_sale(db_session, str(db_sale.id), str(a1.id))
    assert result["status"] == "ok"
    
    db_session.refresh(a1)
    assert a1.status == ArticleStatus.AVAILABLE
    
    mov = db_session.query(ArticleMovement).filter(ArticleMovement.article_id == a1.id).first()
    assert mov is not None
    assert mov.reason.code == "EXCEL_RETURN"
    assert mov.reason.sign == 1

def test_get_pending_sales(db_session):
    from src.services.excel_synchronization_service import get_pending_sales
    
    sale_in = ExcelSaleCreate(date=date(2023, 10, 5), excel_row_index=1, status=ExcelSaleStatus.ORPHAN, is_exchange=False)
    sale_in2 = ExcelSaleCreate(date=date(2023, 10, 5), excel_row_index=2, status=ExcelSaleStatus.UNPROCESSABLE, is_exchange=False)
    sale_in3 = ExcelSaleCreate(date=date(2023, 10, 6), excel_row_index=1, status=ExcelSaleStatus.ORPHAN, is_exchange=False)
    
    excel_synchronization_repo.bulk_create(db_session, [sale_in, sale_in2, sale_in3])
    
    res = get_pending_sales(db_session, target_date=date(2023, 10, 5))
    assert len(res) == 2
    
    res2 = get_pending_sales(db_session, target_date=date(2023, 10, 6))
    assert len(res2) == 1
    
    # Check default today (should be 0 since we only added for past dates)
    res3 = get_pending_sales(db_session)
    assert len(res3) == 0

def test_find_candidates_by_ean(db_session):
    blueprint1_id, batch_id = create_base_data(db_session)
    
    a1 = Article(article_blueprint_id=blueprint1_id, batch_id=batch_id, supplier_code="VEND-ABC", ean="1234567890123", colors=["Red"], status=ArticleStatus.AVAILABLE)
    db_session.add(a1)
    db_session.commit()
    db_session.refresh(a1)
    
    candidates = find_candidates(db_session, search_code="1234567890123", is_exchange=False)
    assert len(candidates) == 1
    assert candidates[0]["article_id"] == str(a1.id)

def test_ingest_captures_raw_code(db_session, monkeypatch):
    from src.core.config import settings
    monkeypatch.setattr(settings, "EXCEL_CODE_COLUMN", "N") # Zero based index 13
    
    rows_data = [
        # A      B     C     D     E     F     G     H     I     J     K     L     M     N
        [100.0, 90.0, None, None, None, None, None, None, None, None, None, None, None, "1234567890123"]
    ]
    
    file_path = create_mock_excel(rows_data, has_headers_at_699=False)
    target_date = date(2023, 11, 1)
    
    try:
        inserted_ids = ingest_daily_sales(db_session, file_path, target_date)
        assert len(inserted_ids) == 1
        
        records = excel_synchronization_repo.get_pending_records(db_session, target_date=target_date)
        assert len(records) == 1
        assert records[0].raw_article_code == "1234567890123"
        assert records[0].status == ExcelSaleStatus.ORPHAN
    finally:
        os.remove(file_path)

def test_ingest_no_raw_code_column(db_session, monkeypatch):
    from src.core.config import settings
    monkeypatch.setattr(settings, "EXCEL_CODE_COLUMN", "")
    
    rows_data = [
        # A      B     C     D     E     F     G     H     I     J     K     L     M     N
        [100.0, 90.0, None, None, None, None, None, None, None, None, None, None, None, "1234567890123"]
    ]
    
    file_path = create_mock_excel(rows_data, has_headers_at_699=False)
    target_date = date(2023, 11, 2)
    
    try:
        inserted_ids = ingest_daily_sales(db_session, file_path, target_date)
        assert len(inserted_ids) == 1
        
        records = excel_synchronization_repo.get_pending_records(db_session, target_date=target_date)
        assert len(records) == 1
        assert records[0].raw_article_code is None
        assert records[0].status == ExcelSaleStatus.ORPHAN
    finally:
        os.remove(file_path)

def test_pending_sales_includes_raw_code(db_session):
    sale_in = ExcelSaleCreate(date=date(2023, 11, 3), excel_row_index=1, status=ExcelSaleStatus.ORPHAN, is_exchange=False, raw_article_code="VEND-XYZ")
    excel_synchronization_repo.create(db_session, obj_in=sale_in)
    
    from src.services.excel_synchronization_service import get_pending_sales
    res = get_pending_sales(db_session, target_date=date(2023, 11, 3))
    assert len(res) == 1
    assert res[0]["raw_article_code"] == "VEND-XYZ"

def test_get_daily_sales_returns_all_statuses(db_session):
    from src.services.excel_synchronization_service import get_daily_sales
    sale1 = ExcelSaleCreate(date=date(2023, 11, 4), excel_row_index=1, status=ExcelSaleStatus.ORPHAN, is_exchange=False)
    sale2 = ExcelSaleCreate(date=date(2023, 11, 4), excel_row_index=2, status=ExcelSaleStatus.RECONCILED, is_exchange=False)
    sale3 = ExcelSaleCreate(date=date(2023, 11, 4), excel_row_index=3, status=ExcelSaleStatus.UNPROCESSABLE, is_exchange=False)
    excel_synchronization_repo.bulk_create(db_session, [sale1, sale2, sale3])
    
    res = get_daily_sales(db_session, target_date=date(2023, 11, 4))
    assert len(res) == 3
    assert res[0]["status"] == ExcelSaleStatus.ORPHAN
    assert res[1]["status"] == ExcelSaleStatus.RECONCILED
    assert res[2]["status"] == ExcelSaleStatus.UNPROCESSABLE

from fastapi.testclient import TestClient
from src.main import app

def test_daily_sales_route_200(db_session):
    client = TestClient(app)
    response = client.get("/api/v1/excel-synchronization/daily-sales?target_date=2023-11-04")
    assert response.status_code == 200
    assert response.json()["status"] == "success"

def test_vendite_route_200(db_session):
    client = TestClient(app)
    response = client.get("/vendite")
    assert response.status_code == 200
    assert b"Vendite - La Triestina" in response.content

def test_get_daily_aggregations(db_session):
    from src.schemas.excel_sales import ExcelSaleCreate, ExcelSaleStatus
    from src.services.excel_synchronization_service import get_daily_aggregations
    from src.repositories.excel_synchronization_repo import excel_synchronization_repo
    from datetime import date, timedelta
    
    test_date = date(2024, 1, 4) # A Thursday
    hist_date_1 = test_date - timedelta(days=7) # Thursday
    hist_date_2 = test_date - timedelta(days=1) # Wednesday
    
    sales = [
        # Today
        ExcelSaleCreate(date=test_date, excel_row_index=1, excel_file_column=0, status=ExcelSaleStatus.ORPHAN, starting_price=240, selling_price=100, is_exchange=False, raw_article_code="A"),
        ExcelSaleCreate(date=test_date, excel_row_index=2, excel_file_column=0, status=ExcelSaleStatus.ORPHAN, starting_price=240, selling_price=150, is_exchange=True, raw_article_code="B"),
        ExcelSaleCreate(date=test_date, excel_row_index=3, excel_file_column=1, status=ExcelSaleStatus.ORPHAN, starting_price=210, selling_price=200, is_exchange=False, raw_article_code="C"),
        
        # Hist 1 (Same DOW)
        ExcelSaleCreate(date=hist_date_1, excel_row_index=4, excel_file_column=0, status=ExcelSaleStatus.ORPHAN, starting_price=240, selling_price=200, is_exchange=False, raw_article_code="A"),
        
        # Hist 2 (Diff DOW)
        ExcelSaleCreate(date=hist_date_2, excel_row_index=5, excel_file_column=0, status=ExcelSaleStatus.ORPHAN, starting_price=240, selling_price=220, is_exchange=False, raw_article_code="A"),
    ]
    
    excel_synchronization_repo.bulk_create(db_session, sales)
    db_session.commit()
    
    res = get_daily_aggregations(db_session, test_date)
    
    assert "columns" in res
    assert "pl_column" in res
    assert "pnl_summary" in res
    
    cols = {c["col_index"]: c for c in res["columns"]}
    
    col_0 = cols[0]
    assert col_0["total_revenue"] == 250
    assert col_0["total_list_price"] == 480
    assert col_0["discount"] == 230
    assert col_0["total_sales"] == 2
    assert col_0["avg_price"] == 125
    assert "target_date_dow" in res
    
    pnl = res["pnl_summary"]
    
    # Today's Net Discounted should be 250 + 200 = 450
    assert pnl["net_discounted"]["today"] == 450
    
    # DOW Avg Net Discounted:
    # 2 days (test_date, hist_date_1)
    # Total revenue for DOW = 450 (today) + 200 (hist1) = 650
    # Avg = 325
    assert pnl["net_discounted"]["dow_avg"] == 325
    
    # General Avg Net Discounted:
    # 3 days total
    # Total revenue = 450 + 200 + 220 = 870
    # Avg = 870 / 3 = 290
    assert pnl["net_discounted"]["general_avg"] == 290
    
    # Diff checks
    assert pnl["net_discounted"]["dow_diff"] == 125  # 450 - 325
    assert pnl["net_discounted"]["general_diff"] == 160  # 450 - 290
    
    # Constant check
    assert pnl["sg_media_giorno"]["is_constant"] is True
    assert pnl["sg_media_giorno"]["today"] == 500
    assert pnl["sg_media_giorno"]["dow_avg"] == 500
    assert pnl["sg_media_giorno"]["dow_diff"] == 0

def test_get_sale_detail_success(db_session):
    from src.schemas.excel_sales import ExcelSaleCreate, ExcelSaleStatus
    from src.services.excel_synchronization_service import get_sale_detail
    from src.repositories.excel_synchronization_repo import excel_synchronization_repo
    from src.models.pim import Brand, ArticleBlueprint, Category
    from src.models.wms import Article, Batch, Supplier, ArticleStatus
    import uuid
    from datetime import date
    
    brand = Brand(name="TestBrand")
    db_session.add(brand)
    db_session.flush()
    
    category = Category(name="TestCat", description="Test")
    db_session.add(category)
    db_session.flush()
    
    bp = ArticleBlueprint(
        brand_id=str(brand.id),
        category_id=str(category.id),
        article_name="Test Article Detail",
        description="Desc",
        extended_description="Ext Desc",
        tags=[],
        materials=[]
    )
    db_session.add(bp)
    db_session.flush()
    
    supplier = Supplier(company_name="TestSupplier")
    db_session.add(supplier)
    db_session.flush()
    
    batch = Batch(supplier_id=str(supplier.id), delivery_note_number="123", document_date=date.today())
    db_session.add(batch)
    db_session.flush()
    
    # We add one SOLD article to associate with the sale, and one AVAILABLE article to simulate inventory
    article_sold = Article(article_blueprint_id=str(bp.id), batch_id=str(batch.id), colors=["red"], status=ArticleStatus.SOLD)
    article_avail = Article(article_blueprint_id=str(bp.id), batch_id=str(batch.id), colors=["red"], status=ArticleStatus.AVAILABLE)
    db_session.add_all([article_sold, article_avail])
    db_session.flush()
    
    sale = ExcelSaleCreate(date=date(2023, 11, 4), excel_row_index=1, status=ExcelSaleStatus.RECONCILED, is_exchange=False)
    db_sale = excel_synchronization_repo.bulk_create(db_session, [sale])[0]
    db_sale.article_id = str(article_sold.id)
    db_session.commit()
    
    detail = get_sale_detail(db_session, str(db_sale.id))
    assert detail["article_name"] == "Test Article Detail"
    assert detail["inventory"] == 1
    assert detail["colors"] == ["red"]
    assert detail["is_exchange"] is False

def test_sale_detail_route_200(db_session):
    from src.schemas.excel_sales import ExcelSaleCreate, ExcelSaleStatus
    from src.repositories.excel_synchronization_repo import excel_synchronization_repo
    from src.models.pim import Brand, ArticleBlueprint, Category
    from src.models.wms import Article, Batch, Supplier, ArticleStatus
    import uuid
    from datetime import date
    
    brand = Brand(name="TestBrand2")
    db_session.add(brand)
    db_session.flush()
    
    bp = ArticleBlueprint(
        brand_id=str(brand.id),
        article_name="Route Article",
        description="Desc",
        extended_description="Ext Desc",
        tags=[],
        materials=[]
    )
    db_session.add(bp)
    db_session.flush()
    
    supplier = Supplier(company_name="TestSupplier2")
    db_session.add(supplier)
    db_session.flush()
    
    batch = Batch(supplier_id=str(supplier.id), delivery_note_number="124", document_date=date.today())
    db_session.add(batch)
    db_session.flush()
    
    article = Article(article_blueprint_id=str(bp.id), batch_id=str(batch.id), colors=["blue"], status=ArticleStatus.SOLD)
    db_session.add(article)
    db_session.flush()
    
    sale = ExcelSaleCreate(date=date(2023, 11, 4), excel_row_index=2, status=ExcelSaleStatus.RECONCILED, is_exchange=False)
    db_sale = excel_synchronization_repo.bulk_create(db_session, [sale])[0]
    db_sale.article_id = str(article.id)
    db_session.commit()
    
    client = TestClient(app)
    response = client.get(f"/api/v1/excel-synchronization/sale-detail/{db_sale.id}")
    assert response.status_code == 200
    assert response.json()["article_name"] == "Route Article"
    assert response.json()["inventory"] == 0

def test_get_sync_status(db_session):
    client = TestClient(app)
    response = client.get("/api/v1/excel-synchronization/status")
    assert response.status_code == 200
    data = response.json()
    assert "data" in data
    assert "last_attempt_at" in data["data"]


def test_get_historical_aggregations_service(db_session):
    from datetime import date, timedelta
    from src.schemas.excel_sales import ExcelSaleCreate, ExcelSaleStatus
    from src.services.excel_synchronization_service import get_historical_aggregations
    from src.repositories.excel_synchronization_repo import excel_synchronization_repo

    target_date = date(2026, 10, 18)  # Sunday (dow=0)
    day_minus_2 = target_date - timedelta(days=2)  # within 7 days
    day_minus_15 = target_date - timedelta(days=15)  # within 30 days, outside 7 days
    day_minus_40 = target_date - timedelta(days=40)  # outside 30 days

    sales = [
        ExcelSaleCreate(
            date=target_date,
            excel_row_index=1,
            excel_file_column=0,  # B
            status=ExcelSaleStatus.ORPHAN,
            starting_price=150,
            selling_price=120,
            is_exchange=False,
        ),
        ExcelSaleCreate(
            date=target_date,
            excel_row_index=2,
            excel_file_column=6,  # BORSELLI
            status=ExcelSaleStatus.RECONCILED,
            starting_price=90,
            selling_price=80,
            is_exchange=False,
        ),
        ExcelSaleCreate(
            date=target_date,
            excel_row_index=3,
            excel_file_column=0,
            status=ExcelSaleStatus.UNPROCESSABLE,  # should be ignored
            starting_price=500,
            selling_price=500,
            is_exchange=False,
        ),
        ExcelSaleCreate(
            date=day_minus_2,
            excel_row_index=1,
            excel_file_column=1,  # Sam/AT
            status=ExcelSaleStatus.ORPHAN,
            starting_price=300,
            selling_price=250,
            is_exchange=False,
        ),
        ExcelSaleCreate(
            date=day_minus_15,
            excel_row_index=1,
            excel_file_column=3,  # PP
            status=ExcelSaleStatus.ORPHAN,
            starting_price=110,
            selling_price=95,
            is_exchange=False,
        ),
        ExcelSaleCreate(
            date=day_minus_40,
            excel_row_index=1,
            excel_file_column=0,
            status=ExcelSaleStatus.ORPHAN,
            starting_price=999,
            selling_price=999,
            is_exchange=False,
        ),
    ]
    excel_synchronization_repo.bulk_create(db_session, sales)
    db_session.commit()

    res = get_historical_aggregations(db_session, target_date)

    assert res["target_date"] == "2026-10-18"
    assert len(res["last_7_days"]) == 7
    assert len(res["last_30_days"]) == 30

    # First item in last_7_days is target_date (most recent on the left)
    dates_7 = [d["date"] for d in res["last_7_days"]]
    assert dates_7 == sorted(dates_7, reverse=True)
    today_7 = res["last_7_days"][0]
    assert today_7["date"] == "2026-10-18"
    assert today_7["dow"] == 0
    assert today_7["total_revenue"] == 200.0
    cats = {c["header"]: c["total_revenue"] for c in today_7["categories"]}
    assert cats["B"] == 120.0
    assert cats["BORSELLI"] == 80.0
    assert cats["Sam/AT"] == 0.0
    assert len(today_7["categories"]) == 8

    # Day - 2 in last_7_days
    d2_7 = next(d for d in res["last_7_days"] if d["date"] == day_minus_2.isoformat())
    assert d2_7["total_revenue"] == 250.0
    d2_cats = {c["header"]: c["total_revenue"] for c in d2_7["categories"]}
    assert d2_cats["Sam/AT"] == 250.0

    # Day - 15 in last_30_days
    d15_30 = next(d for d in res["last_30_days"] if d["date"] == day_minus_15.isoformat())
    assert d15_30["total_revenue"] == 95.0
    assert d15_30["dow_avg"] == 95.0

    # General average across the 4 valid distinct sales days (200 + 250 + 95 + 999 = 1544 / 4 = 386.0)
    assert res["general_avg"] == 386.0
    assert today_7["dow_avg"] == 200.0

    # Day - 40 is excluded from the 30-day window
    all_30_dates = {d["date"] for d in res["last_30_days"]}
    assert day_minus_40.isoformat() not in all_30_dates


def test_history_endpoint_and_vendite_storico_tab(db_session):
    client = TestClient(app)

    # Check API endpoint
    res_api = client.get("/api/v1/excel-synchronization/history?target_date=2026-10-18")
    assert res_api.status_code == 200
    payload = res_api.json()
    assert payload["status"] == "success"
    assert len(payload["data"]["last_7_days"]) == 7
    assert len(payload["data"]["last_30_days"]) == 30

    # Check /vendite template has active daily sales view, desktop tabs (Vendite, Giornata, Storico), and mobile title
    res_page = client.get("/vendite")
    assert res_page.status_code == 200
    assert '<button class="tab" data-tab="history">Storico</button>' in res_page.text
    assert '<button class="tab" data-tab="stats">Giornata</button>' in res_page.text
    assert 'sales-desktop-tabs' in res_page.text
    assert 'sales-mobile-title' in res_page.text
    assert 'Vendite di giornata' in res_page.text
    assert 'id="history-view"' in res_page.text
    assert 'id="history-7days-grid"' in res_page.text
    assert 'id="history-30days-chart"' in res_page.text


def test_agent_config_endpoint(db_session):
    from src.services.excel_synchronization_service import get_agent_config

    expected = get_agent_config()
    client = TestClient(app)
    res = client.get("/api/v1/excel-synchronization/agent-config")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    cfg = data["data"]
    assert "excel_file_path" in cfg
    assert "excel_code_column" in cfg
    assert cfg["start_row"] == expected["start_row"]
    assert cfg["excel_polling_interval"] == expected["excel_polling_interval"]
    assert cfg["retention_days"] == expected["retention_days"]


def test_push_batch_endpoint_insert_and_update(db_session):
    client = TestClient(app)
    target_date = "2026-10-20"

    # 1. Push 2 new rows
    payload = {
        "date": target_date,
        "rows": [
            {
                "excel_row_index": 2,
                "excel_file_column": 1,
                "starting_price": 100.0,
                "selling_price": 90.0,
                "is_exchange": False,
                "raw_article_code": "CODE-A"
            },
            {
                "excel_row_index": 3,
                "excel_file_column": 2,
                "starting_price": 50.0,
                "selling_price": 45.0,
                "is_exchange": True,
                "raw_article_code": "CODE-B"
            }
        ]
    }
    res = client.post("/api/v1/excel-synchronization/push-batch", json=payload)
    assert res.status_code == 200
    resp_data = res.json()
    assert resp_data["status"] == "success"
    assert resp_data["confirmed_row_indexes"] == [2, 3]
    assert len(resp_data["inserted_ids"]) == 2

    # Verify DB records
    records = excel_synchronization_repo.get_pending_records(db_session, target_date=date(2026, 10, 20))
    assert len(records) == 2
    r2 = next(r for r in records if r.excel_row_index == 2)
    assert r2.starting_price == 100.0
    assert r2.selling_price == 90.0
    assert r2.raw_article_code == "CODE-A"

    # 2. Push update for row 2 (e.g. price correction) and row 4 (new)
    update_payload = {
        "date": target_date,
        "rows": [
            {
                "excel_row_index": 2,
                "excel_file_column": 1,
                "starting_price": 100.0,
                "selling_price": 85.0,  # Updated price
                "is_exchange": False,
                "raw_article_code": "CODE-A"
            },
            {
                "excel_row_index": 4,
                "excel_file_column": 0,
                "starting_price": 20.0,
                "selling_price": 18.0,
                "is_exchange": False,
                "raw_article_code": "CODE-C"
            }
        ]
    }
    res2 = client.post("/api/v1/excel-synchronization/push-batch", json=update_payload)
    assert res2.status_code == 200
    resp2_data = res2.json()
    assert resp2_data["confirmed_row_indexes"] == [2, 4]

    db_session.expire_all()
    records2 = excel_synchronization_repo.get_pending_records(db_session, target_date=date(2026, 10, 20))
    assert len(records2) == 3
    r2_updated = next(r for r in records2 if r.excel_row_index == 2)
    assert r2_updated.selling_price == 85.0


def test_push_batch_heartbeat_empty_rows(db_session):
    client = TestClient(app)
    payload = {
        "date": "2026-10-20",
        "rows": []
    }
    res = client.post("/api/v1/excel-synchronization/push-batch", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    assert data["confirmed_row_indexes"] == []
    assert data["inserted_ids"] == []


def test_push_batch_unprocessable_row(db_session):
    client = TestClient(app)
    target_date = "2026-10-20"
    payload = {
        "date": target_date,
        "rows": [
            {
                "excel_row_index": 10,
                "excel_file_column": 0,
                "starting_price": None,
                "selling_price": None,
                "is_exchange": False,
                "raw_article_code": "INVALID",
                "is_unprocessable": True
            }
        ]
    }
    res = client.post("/api/v1/excel-synchronization/push-batch", json=payload)
    assert res.status_code == 200
    records = excel_synchronization_repo.get_pending_records(db_session, target_date=date(2026, 10, 20))
    r10 = next(r for r in records if r.excel_row_index == 10)
    assert r10.status == ExcelSaleStatus.UNPROCESSABLE


def test_push_batch_historical_pattern_rejected(db_session):
    client = TestClient(app)
    past_date = date(2026, 10, 15)
    today = date(2026, 10, 20)

    # Pre-populate 10 historical records on past_date
    hist_sales = []
    for i in range(1, 11):
        hist_sales.append(
            ExcelSaleCreate(
                date=past_date,
                excel_row_index=i,
                excel_file_column=0,
                status=ExcelSaleStatus.ORPHAN,
                starting_price=100.0 + i,
                selling_price=90.0 + i,
                is_exchange=False,
                raw_article_code=f"CODE-{i}"
            )
        )
    excel_synchronization_repo.bulk_create(db_session, hist_sales)
    db_session.commit()

    # 1. Pushing 9 identical rows for today -> should be accepted (< 10 threshold)
    payload_9 = {
        "date": str(today),
        "rows": [
            {
                "excel_row_index": i,
                "excel_file_column": 0,
                "starting_price": 100.0 + i,
                "selling_price": 90.0 + i,
                "is_exchange": False,
                "raw_article_code": f"CODE-{i}"
            }
            for i in range(1, 10)
        ]
    }
    res_9 = client.post("/api/v1/excel-synchronization/push-batch", json=payload_9)
    assert res_9.status_code == 200
    assert len(res_9.json()["confirmed_row_indexes"]) == 9

    # Clean up today's records for clean testing
    for r in excel_synchronization_repo.get_all_by_date(db_session, today):
        db_session.delete(r)
    db_session.commit()

    # 2. Pushing 10 identical rows for today matching past_date -> rejected with 409
    payload_10 = {
        "date": str(today),
        "rows": [
            {
                "excel_row_index": i,
                "excel_file_column": 0,
                "starting_price": 100.0 + i,
                "selling_price": 90.0 + i,
                "is_exchange": False,
                "raw_article_code": f"CODE-{i}"
            }
            for i in range(1, 11)
        ]
    }
    res_10 = client.post("/api/v1/excel-synchronization/push-batch", json=payload_10)
    assert res_10.status_code == 409
    assert "Historical file pattern detected" in res_10.json()["detail"]
    assert str(past_date) in res_10.json()["detail"]

    # Verify no records were inserted for today
    today_records = excel_synchronization_repo.get_all_by_date(db_session, today)
    assert len(today_records) == 0


def test_find_candidates_with_whitespace_and_casing(db_session):
    blueprint_id, batch_id = create_base_data(db_session)
    
    art = Article(
        article_blueprint_id=blueprint_id,
        batch_id=batch_id,
        supplier_code="ABC-999-XYZ",
        ean="8050164357849",
        colors=["Nero"],
        status=ArticleStatus.AVAILABLE,
    )
    db_session.add(art)
    db_session.commit()
    db_session.refresh(art)

    # 1. Barcode with leading and trailing whitespaces
    res_barcode_spaces = find_candidates(db_session, search_code="  8050164357849  ", is_exchange=False)
    assert len(res_barcode_spaces) >= 1
    assert res_barcode_spaces[0]["article_id"] == str(art.id)

    # 2. Lowercase supplier code
    res_supplier_lower = find_candidates(db_session, search_code="abc-999-xyz", is_exchange=False)
    assert len(res_supplier_lower) >= 1
    assert res_supplier_lower[0]["article_id"] == str(art.id)

    # 3. Supplier code with whitespace
    res_supplier_spaces = find_candidates(db_session, search_code="  ABC-999-XYZ  ", is_exchange=False)
    assert len(res_supplier_spaces) >= 1
    assert res_supplier_spaces[0]["article_id"] == str(art.id)


def test_find_candidates_unified_search_by_article_name(db_session):
    from unittest.mock import patch, MagicMock, AsyncMock
    from src.agents.warehouse_search_agent.state import SearchQueryPlan

    blueprint_id, batch_id = create_base_data(db_session)
    
    art = Article(
        article_blueprint_id=blueprint_id,
        batch_id=batch_id,
        supplier_code="UNIQUE-SUPP-123",
        ean="9998887776665",
        colors=["Rosso"],
        status=ArticleStatus.AVAILABLE,
    )
    db_session.add(art)
    db_session.commit()
    db_session.refresh(art)

    mock_plan = SearchQueryPlan(
        brand="Test Brand",
        category=None,
        color=None,
        keywords=["test"],
    )

    with patch("src.agents.warehouse_search_agent.nodes.query_plan_node.LLMClient") as MockPlanLLM:
        mock_client = MagicMock()
        mock_client.call = AsyncMock(return_value=mock_plan.model_dump_json())
        MockPlanLLM.return_value = mock_client

        candidates = find_candidates(db_session, search_code="test", is_exchange=False)
        assert len(candidates) >= 1
        matching_cand = next((c for c in candidates if c["article_id"] == str(art.id)), None)
        assert matching_cand is not None
        assert "Test" in matching_cand["article_name"]


def test_find_candidates_exchange_returns_only_sold_articles(db_session):
    blueprint_id, batch_id = create_base_data(db_session)
    
    sold_art = Article(
        article_blueprint_id=blueprint_id,
        batch_id=batch_id,
        supplier_code="RET-CODE-456",
        ean="1112223334445",
        colors=["Giallo"],
        status=ArticleStatus.SOLD,
    )
    avail_art = Article(
        article_blueprint_id=blueprint_id,
        batch_id=batch_id,
        supplier_code="RET-CODE-456",
        ean="1112223334445",
        colors=["Giallo"],
        status=ArticleStatus.AVAILABLE,
    )
    db_session.add_all([sold_art, avail_art])
    db_session.commit()
    db_session.refresh(sold_art)
    db_session.refresh(avail_art)

    # When is_exchange=True (return/exchange), must only pick SOLD article
    candidates_exchange = find_candidates(db_session, search_code="RET-CODE-456", is_exchange=True)
    assert len(candidates_exchange) == 1
    assert candidates_exchange[0]["article_id"] == str(sold_art.id)

    # When is_exchange=False (normal sale), must only pick AVAILABLE article
    candidates_sale = find_candidates(db_session, search_code="RET-CODE-456", is_exchange=False)
    assert len(candidates_sale) == 1
    assert candidates_sale[0]["article_id"] == str(avail_art.id)


def test_reconciliation_candidates_endpoint(db_session):
    from fastapi.testclient import TestClient
    from src.main import app
    client = TestClient(app)

    blueprint_id, batch_id = create_base_data(db_session)
    
    art = Article(
        article_blueprint_id=blueprint_id,
        batch_id=batch_id,
        supplier_code="ROUTER-SUPP-789",
        ean="5556667778889",
        colors=["Blu"],
        status=ArticleStatus.AVAILABLE,
    )
    db_session.add(art)
    db_session.commit()
    db_session.refresh(art)

    # Query with barcode and spaces via HTTP endpoint
    response = client.get("/api/v1/excel-synchronization/reconciliation-candidates?search_code=%205556667778889%20&is_exchange=false")
    assert response.status_code == 200
    data = response.json()["data"]
    assert len(data) >= 1
    assert data[0]["article_id"] == str(art.id)
    assert "inventory" in data[0]


def test_sale_detail_three_cases_and_aggregated_movements_timeline(db_session):
    """
    Verifies the restructured right-panel article detail endpoint and daily sales match status:
    1. RECONCILED with 5 sibling units (x5 inserted date X, x1 sold date Y, x1 sold date Z)
       -> inventory == 3, aggregated timeline with exact quantities & chronological order.
    2. OUT_OF_STOCK (ORPHAN sale whose barcode exists in WMS with 0 AVAILABLE units)
       -> article_match_status == 'OUT_OF_STOCK', detail_status == 'OUT_OF_STOCK',
          not_associated_reason populated, full sibling movements timeline included.
    3. NOT_FOUND (ORPHAN sale whose barcode does not exist in WMS)
       -> article_match_status == 'NOT_FOUND', detail_status == 'NOT_FOUND'.
    4. NO_CODE (ORPHAN sale without barcode)
       -> article_match_status is None, detail_status == 'NO_CODE'.
    """
    from datetime import date, datetime
    from src.models.pim import Brand, ArticleBlueprint, Category
    from src.models.wms import Article, ArticleMovement, ArticleStatus, Batch, MovementReason, Supplier
    from src.repositories.excel_synchronization_repo import excel_synchronization_repo
    from src.schemas.excel_sales import ExcelSaleCreate, ExcelSaleStatus
    from src.services.excel_synchronization_service import get_daily_sales

    brand = Brand(name="TimelineBrand")
    cat = Category(name="TimelineCat", description="Test")
    supplier = Supplier(company_name="TimelineSupplier")
    db_session.add_all([brand, cat, supplier])
    db_session.flush()

    bp_bag = ArticleBlueprint(
        brand_id=str(brand.id),
        category_id=str(cat.id),
        article_name="Borsa Pelle x5",
        description="Desc",
        extended_description="Ext",
        tags=[],
        materials=[],
    )
    bp_oos = ArticleBlueprint(
        brand_id=str(brand.id),
        category_id=str(cat.id),
        article_name="Zaino Esaurito",
        description="Desc",
        extended_description="Ext",
        tags=[],
        materials=[],
    )
    batch = Batch(
        supplier_id=str(supplier.id),
        delivery_note_number="DDT-TIMELINE",
        document_date=date(2026, 11, 1),
    )
    reason_in = MovementReason(code="INGESTION", sign=1)
    reason_sale = MovementReason(code="EXCEL_SALE", sign=-1)
    db_session.add_all([bp_bag, bp_oos, batch, reason_in, reason_sale])
    db_session.flush()

    # 1. Create 5 sibling units of "Borsa Pelle x5": 3 AVAILABLE, 2 SOLD on different dates
    bag_units = []
    for idx in range(5):
        art = Article(
            article_blueprint_id=str(bp_bag.id),
            batch_id=str(batch.id),
            supplier_code="BORSA-5X",
            ean="8009990001111",
            colors=["nero"],
            status=ArticleStatus.SOLD if idx < 2 else ArticleStatus.AVAILABLE,
        )
        db_session.add(art)
        db_session.flush()
        bag_units.append(art)
        m_in = ArticleMovement(article_id=str(art.id), reason_id=str(reason_in.id), notes="In")
        m_in.created_at = datetime(2026, 11, 1, 9, 0, 0)
        db_session.add(m_in)

    m_sale_1 = ArticleMovement(article_id=str(bag_units[0].id), reason_id=str(reason_sale.id), notes="Sale 1")
    m_sale_1.created_at = datetime(2026, 11, 10, 15, 0, 0)
    m_sale_2 = ArticleMovement(article_id=str(bag_units[1].id), reason_id=str(reason_sale.id), notes="Sale 2")
    m_sale_2.created_at = datetime(2026, 11, 20, 16, 0, 0)
    db_session.add_all([m_sale_1, m_sale_2])

    # 2. Create 2 sibling units of "Zaino Esaurito": both SOLD
    for _ in range(2):
        art_oos = Article(
            article_blueprint_id=str(bp_oos.id),
            batch_id=str(batch.id),
            supplier_code="ZAINO-OOS",
            ean="8009990002222",
            colors=["blu"],
            status=ArticleStatus.SOLD,
        )
        db_session.add(art_oos)
        db_session.flush()
        m_in = ArticleMovement(article_id=str(art_oos.id), reason_id=str(reason_in.id), notes="In OOS")
        m_in.created_at = datetime(2026, 10, 1, 10, 0, 0)
        m_out = ArticleMovement(article_id=str(art_oos.id), reason_id=str(reason_sale.id), notes="Sold OOS")
        m_out.created_at = datetime(2026, 10, 15, 11, 0, 0)
        db_session.add_all([m_in, m_out])

    target_day = date(2026, 11, 20)
    created_sales = excel_synchronization_repo.bulk_create(
        db_session,
        [
            ExcelSaleCreate(
                date=target_day,
                excel_row_index=2,
                status=ExcelSaleStatus.RECONCILED,
                is_exchange=False,
                raw_article_code="8009990001111",
            ),
            ExcelSaleCreate(
                date=target_day,
                excel_row_index=3,
                status=ExcelSaleStatus.ORPHAN,
                is_exchange=False,
                raw_article_code="8009990002222",
            ),
            ExcelSaleCreate(
                date=target_day,
                excel_row_index=4,
                status=ExcelSaleStatus.ORPHAN,
                is_exchange=False,
                raw_article_code="NON-ESISTE-999",
            ),
            ExcelSaleCreate(
                date=target_day,
                excel_row_index=5,
                status=ExcelSaleStatus.ORPHAN,
                is_exchange=False,
                raw_article_code=None,
            ),
        ],
    )
    created_sales[0].article_id = str(bag_units[1].id)
    db_session.commit()

    # Check get_daily_sales article_match_status classification
    daily = get_daily_sales(db_session, target_day)
    by_row = {s["excel_row_index"]: s for s in daily}
    assert by_row[2]["article_match_status"] == "RECONCILED"
    assert by_row[3]["article_match_status"] == "OUT_OF_STOCK"
    assert by_row[4]["article_match_status"] == "NOT_FOUND"
    assert by_row[5]["article_match_status"] is None

    client = TestClient(app)

    # Case 1: RECONCILED
    res1 = client.get(f"/api/v1/excel-synchronization/sale-detail/{created_sales[0].id}")
    assert res1.status_code == 200
    d1 = res1.json()
    assert d1["detail_status"] == "RECONCILED"
    assert d1["article_name"] == "Borsa Pelle x5"
    assert d1["inventory"] == 3
    assert d1["total_units"] == 5
    assert d1["not_associated_reason"] is None
    assert d1["movements_timeline"] == [
        {"date": "2026-11-01", "event_type": "INBOUND", "label": "Inserimento", "quantity": 5},
        {"date": "2026-11-10", "event_type": "SALE", "label": "Vendita", "quantity": 1},
        {"date": "2026-11-20", "event_type": "SALE", "label": "Vendita", "quantity": 1},
    ]

    # Case 2: OUT_OF_STOCK
    res2 = client.get(f"/api/v1/excel-synchronization/sale-detail/{created_sales[1].id}")
    assert res2.status_code == 200
    d2 = res2.json()
    assert d2["detail_status"] == "OUT_OF_STOCK"
    assert d2["article_name"] == "Zaino Esaurito"
    assert d2["inventory"] == 0
    assert d2["total_units"] == 2
    assert "non associato" in (d2["not_associated_reason"] or "").lower()
    assert d2["movements_timeline"] == [
        {"date": "2026-10-01", "event_type": "INBOUND", "label": "Inserimento", "quantity": 2},
        {"date": "2026-10-15", "event_type": "SALE", "label": "Vendita", "quantity": 2},
    ]

    # Case 3: NOT_FOUND
    res3 = client.get(f"/api/v1/excel-synchronization/sale-detail/{created_sales[2].id}")
    assert res3.status_code == 200
    d3 = res3.json()
    assert d3["detail_status"] == "NOT_FOUND"
    assert d3["raw_article_code"] == "NON-ESISTE-999"
    assert d3["article_name"] is None
    assert d3["movements_timeline"] == []

    # Case 4: NO_CODE
    res4 = client.get(f"/api/v1/excel-synchronization/sale-detail/{created_sales[3].id}")
    assert res4.status_code == 200
    assert res4.json()["detail_status"] == "NO_CODE"


def test_heartbeat_matching_hash_skips_update_when_no_unsynced_ui_rows(db_session):
    """
    Regression test for SQLite 'database is locked' under forwarder heartbeats:
    when applied_state_hash matches computed_state.state_hash and there are NO unsynced
    LTDB_UI rows, ingest_pushed_sales must NOT execute any UPDATE on excel_sales.
    """
    from sqlalchemy import event
    from src.models.excel_sales import ExcelSale, ExcelSaleOrigin
    from src.services.excel_synchronization_service import build_full_state, ingest_pushed_sales

    target_day = date(2026, 12, 10)
    sale = ExcelSale(
        date=target_day,
        excel_row_index=10,
        origin=ExcelSaleOrigin.EXCEL,
        excel_synced=True,
        selling_price=120.0,
        raw_article_code="ART-HB-1",
    )
    db_session.add(sale)
    db_session.commit()

    initial_state = build_full_state(db_session, target_day)
    executed_sql: list[str] = []

    def _capture_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement.strip().upper())

    event.listen(db_session.bind, "before_cursor_execute", _capture_sql)
    try:
        res = ingest_pushed_sales(
            db=db_session,
            rows=[],
            target_date=target_day,
            agent_status={
                "applied_state_hash": initial_state.state_hash,
                "file_readable": True,
            },
        )
    finally:
        event.remove(db_session.bind, "before_cursor_execute", _capture_sql)

    assert res["full_state"] is None
    update_statements = [s for s in executed_sql if s.startswith("UPDATE EXCEL_SALES")]
    assert update_statements == []


def test_heartbeat_matching_hash_marks_unsynced_ui_rows_once_then_skips_writes(db_session):
    """
    Verifies that when unsynced LTDB_UI rows exist and applied_state_hash matches,
    the first heartbeat marks them excel_synced=True and commits, while subsequent
    heartbeats perform zero UPDATE statements.
    """
    from sqlalchemy import event
    from src.models.excel_sales import ExcelSale, ExcelSaleOrigin
    from src.services.excel_synchronization_service import build_full_state, ingest_pushed_sales

    target_day = date(2026, 12, 10)
    ui_sale = ExcelSale(
        date=target_day,
        excel_row_index=11,
        origin=ExcelSaleOrigin.LTDB_UI,
        excel_synced=False,
        selling_price=85.0,
        raw_article_code="ART-UI-SYNC-1",
    )
    db_session.add(ui_sale)
    db_session.commit()

    state = build_full_state(db_session, target_day)

    # First heartbeat: marks LTDB_UI row as synced and commits
    res1 = ingest_pushed_sales(
        db=db_session,
        rows=[],
        target_date=target_day,
        agent_status={"applied_state_hash": state.state_hash, "file_readable": True},
    )
    assert res1["full_state"] is None
    db_session.refresh(ui_sale)
    assert ui_sale.excel_synced is True

    # Second heartbeat: no unsynced LTDB_UI rows left -> zero UPDATE queries emitted
    executed_sql: list[str] = []

    def _capture_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement.strip().upper())

    event.listen(db_session.bind, "before_cursor_execute", _capture_sql)
    try:
        res2 = ingest_pushed_sales(
            db=db_session,
            rows=[],
            target_date=target_day,
            agent_status={"applied_state_hash": state.state_hash, "file_readable": True},
        )
    finally:
        event.remove(db_session.bind, "before_cursor_execute", _capture_sql)

    assert res2["full_state"] is None
    assert [s for s in executed_sql if s.startswith("UPDATE EXCEL_SALES")] == []


def test_push_batch_logs_payload_on_inserts_updates_and_emitted_full_state(db_session, monkeypatch):
    """
    Verifies extended bidirectional audit logging:
    - Insert push logs `payload_rows`, router `payload`, and emitted `full_state` (no `previous_values`).
    - Idempotent no-op push (matching applied_state_hash) stays compact (no payload / no full_state).
    - Update push logs `previous_values`, `payload_rows`, router `payload`, and emitted `full_state`.
    - Idle heartbeat (matching applied_state_hash) stays compact; heartbeat that emits `full_state` logs `full_state`.
    """
    from src.routers import excel_synchronization_router
    from src.services import excel_synchronization_service

    client = TestClient(app)

    captured_logs: list[dict] = []
    orig_service_log = excel_synchronization_service.logger.log_execution
    orig_router_log = excel_synchronization_router.logger.log_execution

    def _spy_service(component, event, status="ok", **kwargs):
        captured_logs.append({"component": component, "event": event, "status": status, **kwargs})
        return orig_service_log(component, event, status, **kwargs)

    def _spy_router(component, event, status="ok", **kwargs):
        captured_logs.append({"component": component, "event": event, "status": status, **kwargs})
        return orig_router_log(component, event, status, **kwargs)

    monkeypatch.setattr(excel_synchronization_service.logger, "log_execution", _spy_service)
    monkeypatch.setattr(excel_synchronization_router.logger, "log_execution", _spy_router)

    target_day = "2026-12-14"

    # 1. Insert push: MUST log payload_rows, router payload, and emitted full_state (no previous_values)
    captured_logs.clear()
    res_insert = client.post(
        "/api/v1/excel-synchronization/push-batch",
        json={
            "date": target_day,
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 100.0,
                    "selling_price": 100.0,
                    "is_exchange": False,
                    "raw_article_code": "OLD-CODE-1",
                    "is_unprocessable": False,
                }
            ],
        },
    )
    assert res_insert.status_code == 200
    state_hash_1 = res_insert.json()["full_state"]["state_hash"]
    ingest_log_1 = next(e for e in captured_logs if e["event"] == "ingest_pushed_sales")
    router_log_1 = next(e for e in captured_logs if e["event"] == "push_batch")
    assert ingest_log_1["records_inserted"] == 1
    assert ingest_log_1["records_updated"] == 0
    assert "previous_values" not in ingest_log_1
    assert ingest_log_1["payload_rows"][0]["selling_price"] == 100.0
    assert ingest_log_1["full_state"]["state_hash"] == state_hash_1
    assert router_log_1["payload"]["rows"][0]["selling_price"] == 100.0
    assert router_log_1["full_state"]["state_hash"] == state_hash_1

    # 2. Idempotent no-op push with matching applied_state_hash: compact (no payload, no full_state)
    captured_logs.clear()
    res_noop = client.post(
        "/api/v1/excel-synchronization/push-batch",
        json={
            "date": target_day,
            "agent_status": {"applied_state_hash": state_hash_1},
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 100.0,
                    "selling_price": 100.0,
                    "is_exchange": False,
                    "raw_article_code": "OLD-CODE-1",
                    "is_unprocessable": False,
                }
            ],
        },
    )
    assert res_noop.status_code == 200
    ingest_log_2 = next(e for e in captured_logs if e["event"] == "ingest_pushed_sales")
    router_log_2 = next(e for e in captured_logs if e["event"] == "push_batch")
    assert ingest_log_2["records_inserted"] == 0
    assert ingest_log_2["records_updated"] == 0
    assert "previous_values" not in ingest_log_2
    assert "payload_rows" not in ingest_log_2
    assert "full_state" not in ingest_log_2
    assert "payload" not in router_log_2
    assert "full_state" not in router_log_2

    # 3. Update push: MUST log previous_values, payload_rows, router payload, and emitted full_state
    captured_logs.clear()
    res_update = client.post(
        "/api/v1/excel-synchronization/push-batch",
        json={
            "date": target_day,
            "agent_status": {"applied_state_hash": state_hash_1},
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 4,
                    "starting_price": 100.0,
                    "selling_price": 29.0,
                    "is_exchange": False,
                    "raw_article_code": "NEW-CODE-1",
                    "is_unprocessable": False,
                }
            ],
        },
    )
    assert res_update.status_code == 200
    state_hash_2 = res_update.json()["full_state"]["state_hash"]
    ingest_log_3 = next(e for e in captured_logs if e["event"] == "ingest_pushed_sales")
    router_log_3 = next(e for e in captured_logs if e["event"] == "push_batch")
    assert ingest_log_3["records_updated"] == 1
    assert len(ingest_log_3["previous_values"]) == 1
    prev = ingest_log_3["previous_values"][0]
    assert prev["excel_row_index"] == 2
    assert prev["excel_file_column"] == 0
    assert prev["selling_price"] == 100.0
    assert prev["raw_article_code"] == "OLD-CODE-1"
    assert len(ingest_log_3["payload_rows"]) == 1
    assert ingest_log_3["payload_rows"][0]["selling_price"] == 29.0
    assert ingest_log_3["payload_rows"][0]["raw_article_code"] == "NEW-CODE-1"
    assert ingest_log_3["full_state"]["state_hash"] == state_hash_2
    assert "payload" in router_log_3
    assert router_log_3["payload"]["date"] == target_day
    assert router_log_3["payload"]["rows"][0]["selling_price"] == 29.0
    assert router_log_3["full_state"]["state_hash"] == state_hash_2

    # 4a. Idle heartbeat (matching applied_state_hash): must NOT log payload or full_state
    captured_logs.clear()
    res_hb_idle = client.post(
        "/api/v1/excel-synchronization/push-batch",
        json={
            "date": target_day,
            "agent_status": {"applied_state_hash": state_hash_2},
            "rows": [],
        },
    )
    assert res_hb_idle.status_code == 200
    hb_log_idle = next(e for e in captured_logs if e["event"] == "heartbeat_received")
    router_log_4a = next(e for e in captured_logs if e["event"] == "push_batch")
    assert "full_state" not in hb_log_idle
    assert "payload" not in router_log_4a
    assert "full_state" not in router_log_4a

    # 4b. Heartbeat with hash mismatch (LTDB pushes full_state to Excel): MUST log full_state
    captured_logs.clear()
    res_hb_sync = client.post(
        "/api/v1/excel-synchronization/push-batch",
        json={
            "date": target_day,
            "agent_status": {"applied_state_hash": "stale_hash"},
            "rows": [],
        },
    )
    assert res_hb_sync.status_code == 200
    hb_log_sync = next(e for e in captured_logs if e["event"] == "heartbeat_received")
    router_log_4b = next(e for e in captured_logs if e["event"] == "push_batch")
    assert hb_log_sync["full_state"]["state_hash"] == state_hash_2
    assert router_log_4b["full_state"]["state_hash"] == state_hash_2
    assert "payload" not in router_log_4b


def test_mass_overwrite_guard_blocks_anomalous_batch_and_preserves_db(db_session, monkeypatch):
    """
    Verifies that a single push-batch attempting to overwrite prices/columns on >= MASS_OVERWRITE_THRESHOLD
    existing rows is rejected with HTTP 409 Conflict, rolls back all changes, and logs previous_values + payload.
    """
    from src.models.excel_sales import ExcelSale
    from src.routers import excel_synchronization_router
    from src.services import excel_synchronization_service

    client = TestClient(app)
    target_day = "2026-12-18"

    # Insert 6 original sales
    original_rows = [
        {
            "excel_row_index": i,
            "excel_file_column": 0,
            "starting_price": 100.0 + i,
            "selling_price": 90.0 + i,
            "is_exchange": False,
            "raw_article_code": f"EAN-000{i}",
            "is_unprocessable": False,
        }
        for i in range(2, 8)
    ]
    res_init = client.post(
        "/api/v1/excel-synchronization/push-batch",
        json={"date": target_day, "rows": original_rows},
    )
    assert res_init.status_code == 200

    captured_logs: list[dict] = []
    orig_service_log = excel_synchronization_service.logger.log_execution
    orig_router_log = excel_synchronization_router.logger.log_execution

    def _spy_service(component, event, status="ok", **kwargs):
        captured_logs.append({"component": component, "event": event, "status": status, **kwargs})
        return orig_service_log(component, event, status, **kwargs)

    def _spy_router(component, event, status="ok", **kwargs):
        captured_logs.append({"component": component, "event": event, "status": status, **kwargs})
        return orig_router_log(component, event, status, **kwargs)

    monkeypatch.setattr(excel_synchronization_service.logger, "log_execution", _spy_service)
    monkeypatch.setattr(excel_synchronization_router.logger, "log_execution", _spy_router)

    # Attempt to overwrite 5 existing rows at once (e.g. from another Excel sheet)
    corrupted_rows = [
        {
            "excel_row_index": i,
            "excel_file_column": 7,
            "starting_price": 19.9,
            "selling_price": 10.0,
            "is_exchange": False,
            "raw_article_code": None,
            "is_unprocessable": False,
        }
        for i in range(2, 7)
    ]
    res_blocked = client.post(
        "/api/v1/excel-synchronization/push-batch",
        json={"date": target_day, "rows": corrupted_rows},
    )
    assert res_blocked.status_code == 409
    assert "Mass overwrite blocked" in res_blocked.json()["detail"]

    # Verify DB was NOT modified (rollback worked)
    db_session.expire_all()
    saved = (
        db_session.query(ExcelSale)
        .filter(ExcelSale.date == date(2026, 12, 18))
        .order_by(ExcelSale.excel_row_index.asc())
        .all()
    )
    assert len(saved) == 6
    for rec in saved:
        i = rec.excel_row_index
        assert float(rec.starting_price) == 100.0 + i
        assert float(rec.selling_price) == 90.0 + i
        assert rec.excel_file_column == 0

    # Verify audit logs captured both previous_values and incoming payload
    svc_warn = next(e for e in captured_logs if e["event"] == "mass_overwrite_blocked")
    rtr_warn = next(e for e in captured_logs if e["event"] == "push_batch_mass_overwrite_rejected")
    assert svc_warn["overwritten_count"] == 5
    assert len(svc_warn["previous_values"]) == 5
    assert len(svc_warn["payload_rows"]) == 5
    assert len(rtr_warn["payload"]["rows"]) == 5





