import pytest
import os
import asyncio
from fastapi.testclient import TestClient
from src.main import app
from src.core.database import get_db
from src.models.staging import StagingArea, JobStatus

client = TestClient(app)

class MockSessionLocal:
    def __init__(self, session):
        self.session = session
    def __enter__(self):
        return self.session
    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


def _mock_extraction_result():
    return {
        "items": [
            {"item_id": "item-1", "vendor_code": "SUP-001", "quantity": 100, "colors": ["nero"], "article_name": "Borsa Shopper", "article_description": "Borsa tote in pelle nera."},
            {"item_id": "item-2", "vendor_code": "SUP-002", "quantity": 50, "colors": ["marrone"], "article_name": "Borsa Tracolla", "article_description": "Tracolla in tessuto marrone."},
        ],
        "warnings": [],
    }


def _mock_blueprints_result():
    return {
        "items": [
            {"item_id": "item-1", "vendor_code": "SUP-001", "quantity": 100, "colors": ["nero"], "article_blueprint_id": "bp-1"},
            {"item_id": "item-2", "vendor_code": "SUP-002", "quantity": 50, "colors": ["marrone"], "article_blueprint_id": "bp-2"},
        ],
        "blueprints": [
            {
                "id": "bp-1",
                "is_new": True,
                "category": "Borse",
                "sub_category": "Tote / Shopper",
                "article_name": "Borsa Shopper",
                "description": "Borsa tote in pelle nera.",
                "extended_description": "Borsa tote capiente in pelle nera di alta qualità.",
                "tags": ["borsa", "pelle", "nero"],
                "materials": ["pelle"],
            },
            {
                "id": "bp-2",
                "is_new": True,
                "category": "Borse",
                "sub_category": "Tracolla / Crossbody",
                "article_name": "Borsa Tracolla",
                "description": "Tracolla in tessuto marrone.",
                "extended_description": "Borsa a tracolla leggera in tessuto marrone.",
                "tags": ["tracolla", "tessuto", "marrone"],
                "materials": ["tessuto"],
            },
        ],
        "warnings": [],
    }


def test_extract_endpoint(db_session, tmp_path, monkeypatch):
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr("src.services.data_ingestion_service.SessionLocal", lambda: MockSessionLocal(db_session))

    async def mock_extraction_aexecute(self, input_data):
        return _mock_extraction_result()

    async def mock_blueprints_aexecute(self, input_data):
        return _mock_blueprints_result()

    monkeypatch.setattr(
        "src.services.data_ingestion_service.DataExtractionAgent.aexecute",
        mock_extraction_aexecute,
    )
    monkeypatch.setattr(
        "src.services.data_ingestion_service.ArticleBlueprintsAgent.aexecute",
        mock_blueprints_aexecute,
    )

    monkeypatch.setattr(
        "src.services.data_ingestion_service.category_repo.get_brand_hierarchy",
        lambda db, brand: {
            "Borse": {"description": "Borse da donna", "sub_categories": {"Tote / Shopper": "Borsa grande"}}
        },
    )
    monkeypatch.setattr(
        "src.services.data_ingestion_service.pim_repo.get_embeddings_by_brand",
        lambda db, brand: [],
    )

    # Seed a brand and category for the test
    from src.models.pim import Brand, Category, BrandHeuristic
    test_brand = Brand(name="Samsonite")
    db_session.add(test_brand)
    db_session.commit()
    
    test_heuristic = BrandHeuristic(brand_id=test_brand.id, pattern=r"^(?P<model_code>.*)$")
    db_session.add(test_heuristic)
    test_cat = Category(name="Borse", description="Borse da donna")
    db_session.add(test_cat)
    test_sub = Category(name="Tote / Shopper", description="Borsa grande", parent_id=test_cat.id)
    db_session.add(test_sub)
    db_session.commit()
    brand_id_str = str(test_brand.id)

    dummy_pdf = tmp_path / "test_doc.pdf"
    dummy_pdf.write_text("dummy content")

    response = client.post(
        "/api/v1/ingestion/extract",
        json={"file_path": str(dummy_pdf), "brand_id": brand_id_str},
    )
    assert response.status_code == 202
    data = response.json()
    assert "job_id" in data
    job_id = data["job_id"]

    # Verify staging area has job
    job = db_session.query(StagingArea).filter(StagingArea.id == job_id).first()
    assert job is not None
    assert job.status == JobStatus.COMPLETED.value

    response = client.get(f"/api/v1/ingestion/extract/{job_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == JobStatus.COMPLETED.name
    assert "items" in data["data"]
    assert len(data["data"]["items"]) == 2
    assert "blueprints" in data["data"]
    assert len(data["data"]["blueprints"]) == 2

    app.dependency_overrides.clear()


def test_extract_endpoint_fail_fast_category_error(db_session, tmp_path, monkeypatch):
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr("src.services.data_ingestion_service.SessionLocal", lambda: MockSessionLocal(db_session))

    async def mock_extraction_aexecute(self, input_data):
        return _mock_extraction_result()

    async def mock_blueprints_aexecute(self, input_data):
        res = _mock_blueprints_result()
        res["blueprints"][0]["category"] = "NonExistentCategory"
        return res

    monkeypatch.setattr(
        "src.services.data_ingestion_service.DataExtractionAgent.aexecute",
        mock_extraction_aexecute,
    )
    monkeypatch.setattr(
        "src.services.data_ingestion_service.ArticleBlueprintsAgent.aexecute",
        mock_blueprints_aexecute,
    )

    monkeypatch.setattr(
        "src.services.data_ingestion_service.category_repo.get_brand_hierarchy",
        lambda db, brand: {},
    )
    monkeypatch.setattr(
        "src.services.data_ingestion_service.pim_repo.get_embeddings_by_brand",
        lambda db, brand: [],
    )

    from src.models.pim import Brand, BrandHeuristic
    from src.agents.base import AgentException
    test_brand = Brand(name="Samsonite Fail")
    db_session.add(test_brand)
    db_session.commit()
    
    test_heuristic = BrandHeuristic(brand_id=test_brand.id, pattern=r"^(?P<model_code>.*)$")
    db_session.add(test_heuristic)
    db_session.commit()
    brand_id_str = str(test_brand.id)

    dummy_pdf = tmp_path / "test_doc_fail.pdf"
    dummy_pdf.write_text("dummy content")

    with pytest.raises(AgentException, match="does not exist, extraction aborted"):
        client.post(
            "/api/v1/ingestion/extract",
            json={"file_path": str(dummy_pdf), "brand_id": brand_id_str},
        )
    
    job = db_session.query(StagingArea).filter(StagingArea.file_path == str(dummy_pdf)).first()
    assert job is not None
    assert job.status == JobStatus.ERROR.value
    assert "does not exist, extraction aborted" in job.data["error"]

    app.dependency_overrides.clear()


def test_extract_endpoint_file_not_found(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    response = client.post(
        "/api/v1/ingestion/extract",
        json={"file_path": "/nonexistent/path/doc.pdf", "brand_id": "00000000-0000-0000-0000-000000000000"},
    )
    assert response.status_code == 404
    app.dependency_overrides.clear()


def test_extract_endpoint_invalid_file_format(tmp_path, db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    dummy_txt = tmp_path / "test_doc.txt"
    dummy_txt.write_text("invalid format content")

    response = client.post(
        "/api/v1/ingestion/extract",
        json={"file_path": str(dummy_txt), "brand_id": "00000000-0000-0000-0000-000000000000"},
    )
    assert response.status_code == 400
    assert "Invalid file format" in response.json()["detail"]
    app.dependency_overrides.clear()


def test_extract_endpoint_missing_brand(tmp_path, db_session):
    """Omitting the brand_id field should return a 422 Unprocessable Entity."""
    app.dependency_overrides[get_db] = lambda: db_session
    dummy_pdf = tmp_path / "test_doc.pdf"
    dummy_pdf.write_text("dummy content")

    response = client.post(
        "/api/v1/ingestion/extract",
        json={"file_path": str(dummy_pdf)},  # missing brand_id
    )
    assert response.status_code == 422
    app.dependency_overrides.clear()


def test_confirm_endpoint(db_session, monkeypatch):
    app.dependency_overrides[get_db] = lambda: db_session

    from src.models.pim import Brand, Category
    dummy_brand = Brand(name="DUMMY_BRAND")
    db_session.add(dummy_brand)
    
    dummy_category = Category(name="Borse", description="Borse da donna")
    db_session.add(dummy_category)
    db_session.commit()

    # Pre-create a completed job in the database with brand_id in job.data
    job_id = "test_job_123"
    job = StagingArea(
        id=job_id,
        file_path="some/file.pdf",
        status=JobStatus.COMPLETED.value,
        data={
            "brand_id": str(dummy_brand.id),
            "items": [
                {
                    "vendor_code": "TEST-CODE-001",
                    "article_name": "Official Item Name",
                    "product_short_description": "Test Item",
                    "barcode": "8888888888888",
                    "colors": ["Blue"],
                    "quantity": 5,
                    "category": {
                        "id": str(dummy_category.id),
                        "description": dummy_category.name
                    }
                }
            ]
        }
    )
    db_session.add(job)
    db_session.commit()

    # Confirm with empty payload (defaults to saved job data)
    response = client.post(f"/api/v1/ingestion/confirm/{job_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "success"

    from src.models.pim import ArticleBlueprint, Brand
    from src.models.wms import Article, ArticleMovement

    blueprint = db_session.query(ArticleBlueprint).filter(ArticleBlueprint.article_name == "Official Item Name").first()
    assert blueprint is not None
    assert blueprint.description == "Test Item"
    assert blueprint.article_name == "Official Item Name"

    brand = db_session.query(Brand).filter(Brand.id == blueprint.brand_id).first()
    assert brand.name == "DUMMY_BRAND"

    articles = db_session.query(Article).filter(Article.article_blueprint_id == str(blueprint.id)).all()
    assert len(articles) == 5
    assert articles[0].supplier_code == "TEST-CODE-001"
    assert articles[0].ean == "8888888888888"
    assert articles[0].colors == ["blue"]

    movements = db_session.query(ArticleMovement).all()
    assert len(movements) == 5

    # Ensure the job was deleted from the staging area
    deleted_job = db_session.query(StagingArea).filter(StagingArea.id == job_id).first()
    assert deleted_job is None

    app.dependency_overrides.clear()


def test_confirm_endpoint_bipartite_staging_with_empty_payload(db_session, monkeypatch):
    app.dependency_overrides[get_db] = lambda: db_session

    from src.models.pim import Brand, Category, ArticleBlueprint
    from src.models.wms import Article, ArticleMovement
    from src.agents.llm_client import LLMClient

    dummy_brand = Brand(name="DUMMY_BRAND_BIPARTITE")
    db_session.add(dummy_brand)
    
    dummy_category = Category(name="Valigie", description="Valigie da viaggio")
    db_session.add(dummy_category)
    db_session.commit()

    # Mock sync embedding generation
    monkeypatch.setattr(LLMClient, "generate_embedding_sync", lambda self, text, model_name="gemini-embedding-001": [0.1, 0.2, 0.3])

    job_id = "test_job_bipartite_123"
    bp_id = "bp_uuid_001"
    job = StagingArea(
        id=job_id,
        file_path="some/bipartite.pdf",
        status=JobStatus.COMPLETED.value,
        data={
            "brand_id": str(dummy_brand.id),
            "items": [
                {
                    "item_id": "item_1",
                    "vendor_code": "MJ-001",
                    "barcode": "1111111111111",
                    "colors": ["Red"],
                    "quantity": 3,
                    "article_blueprint_id": bp_id
                },
                {
                    "item_id": "item_2",
                    "vendor_code": "MJ-002",
                    "barcode": "2222222222222",
                    "colors": ["Blue"],
                    "quantity": 2,
                    "article_blueprint_id": bp_id
                }
            ],
            "blueprints": [
                {
                    "id": bp_id,
                    "is_new": True,
                    "category": {
                        "id": str(dummy_category.id),
                        "description": dummy_category.name
                    },
                    "sub_category": None,
                    "article_name": "American Tourister Bipartite Bag",
                    "description": "Short desc",
                    "extended_description": "Extended desc",
                    "tags": ["bag", "travel"],
                    "materials": ["polyester"]
                }
            ]
        }
    )
    db_session.add(job)
    db_session.commit()

    # Confirm with empty payload
    response = client.post(f"/api/v1/ingestion/confirm/{job_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "success"

    blueprint = db_session.query(ArticleBlueprint).filter(ArticleBlueprint.article_name == "American Tourister Bipartite Bag").first()
    assert blueprint is not None
    assert blueprint.description == "Short desc"
    assert blueprint.embedding == [0.1, 0.2, 0.3]

    articles = db_session.query(Article).filter(Article.article_blueprint_id == str(blueprint.id)).all()
    assert len(articles) == 5

    deleted_job = db_session.query(StagingArea).filter(StagingArea.id == job_id).first()
    assert deleted_job is None

    app.dependency_overrides.clear()



def test_confirm_endpoint_job_not_found(db_session):
    app.dependency_overrides[get_db] = lambda: db_session

    response = client.post("/api/v1/ingestion/confirm/non_existent_job")
    assert response.status_code == 404
    assert "Job not found" in response.json()["detail"]
    app.dependency_overrides.clear()


def test_confirm_endpoint_job_not_completed(db_session):
    app.dependency_overrides[get_db] = lambda: db_session

    job_id = "test_job_accepted"
    job = StagingArea(id=job_id, file_path="some/file.pdf", status=JobStatus.ACCEPTED.value, data={})
    db_session.add(job)
    db_session.commit()

    response = client.post(f"/api/v1/ingestion/confirm/{job_id}")
    assert response.status_code == 400
    assert "Job is not yet completed" in response.json()["detail"]
    app.dependency_overrides.clear()


def test_confirm_endpoint_persistence_failure(db_session, monkeypatch):
    app.dependency_overrides[get_db] = lambda: db_session

    from src.models.pim import Brand, Category
    dummy_brand = Brand(name="DUMMY_BRAND")
    db_session.add(dummy_brand)
    
    dummy_category = Category(name="Borse", description="Borse da donna")
    db_session.add(dummy_category)
    db_session.commit()

    job_id = "test_job_fail"
    job = StagingArea(
        id=job_id,
        file_path="some/file.pdf",
        status=JobStatus.COMPLETED.value,
        data={
            "brand_id": str(dummy_brand.id),
            "items": [
                {
                    "vendor_code": "TEST-CODE-001",
                    "product_short_description": "Test Item",
                    "quantity": 5,
                    "category": {
                        "id": str(dummy_category.id),
                        "description": dummy_category.name
                    }
                }
            ]
        }
    )
    db_session.add(job)
    db_session.commit()

    # Monkeypatch to force an exception during confirm_and_persist_staging
    def mock_raise(*args, **kwargs):
        raise Exception("Mock DB Failure")

    monkeypatch.setattr("src.services.data_ingestion_service.get_or_create_product", mock_raise)

    response = client.post(f"/api/v1/ingestion/confirm/{job_id}")
    assert response.status_code == 500
    assert "Mock DB Failure" in response.json()["detail"]

    # Ensure the job is NOT deleted from the staging area when confirmation fails
    remaining_job = db_session.query(StagingArea).filter(StagingArea.id == job_id).first()
    assert remaining_job is not None

    app.dependency_overrides.clear()


def test_confirm_endpoint_staging_cleanup_failure_preserves_ingestion(db_session, monkeypatch):
    app.dependency_overrides[get_db] = lambda: db_session

    from src.models.pim import Brand, Category, ArticleBlueprint
    from src.models.wms import Article, ArticleMovement
    from src.agents.llm_client import LLMClient

    dummy_brand = Brand(name="DUMMY_BRAND_CLEANUP_FAIL")
    db_session.add(dummy_brand)
    
    dummy_category = Category(name="Borse", description="Borse da viaggio")
    db_session.add(dummy_category)
    db_session.commit()

    monkeypatch.setattr(LLMClient, "generate_embedding_sync", lambda self, text, model_name="gemini-embedding-001": [0.1, 0.2, 0.3])

    job_id = "test_job_cleanup_fail"
    bp_id = "bp_uuid_cleanup"
    job = StagingArea(
        id=job_id,
        file_path="some/cleanup_fail.pdf",
        status=JobStatus.COMPLETED.value,
        data={
            "brand_id": str(dummy_brand.id),
            "items": [
                {
                    "item_id": "item_cleanup_1",
                    "vendor_code": "CL-001",
                    "barcode": "9999999999999",
                    "colors": ["Green"],
                    "quantity": 4,
                    "article_blueprint_id": bp_id
                }
            ],
            "blueprints": [
                {
                    "id": bp_id,
                    "is_new": True,
                    "category": {
                        "id": str(dummy_category.id),
                        "description": dummy_category.name
                    },
                    "sub_category": None,
                    "article_name": "Cleanup Fail Test Bag",
                    "description": "Desc cleanup",
                    "extended_description": "Extended desc cleanup",
                    "tags": ["bag"],
                    "materials": ["leather"]
                }
            ]
        }
    )
    db_session.add(job)
    db_session.commit()

    # Monkeypatch delete_job to raise an exception when attempting to clean up staging area
    def mock_delete_job_raise(*args, **kwargs):
        raise Exception("Mock Staging Cleanup Failure")

    monkeypatch.setattr("src.repositories.staging_repo.delete_job", mock_delete_job_raise)

    response = client.post(f"/api/v1/ingestion/confirm/{job_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "success"

    # Verify that despite staging cleanup failure, ingestion data WAS committed!
    blueprint = db_session.query(ArticleBlueprint).filter(ArticleBlueprint.article_name == "Cleanup Fail Test Bag").first()
    assert blueprint is not None
    assert blueprint.description == "Desc cleanup"

    articles = db_session.query(Article).filter(Article.article_blueprint_id == str(blueprint.id)).all()
    assert len(articles) == 4
    assert articles[0].supplier_code == "CL-001"
    assert articles[0].ean == "9999999999999"

    # Verify that the staging job is still present because delete_job failed
    remaining_job = db_session.query(StagingArea).filter(StagingArea.id == job_id).first()
    assert remaining_job is not None

    app.dependency_overrides.clear()

def test_process_single_item_endpoint(db_session, monkeypatch):
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr("src.services.data_ingestion_service.SessionLocal", lambda: MockSessionLocal(db_session))

    async def mock_extraction_aexecute(self, input_data):
        return {"items": [{"item_id": "uuid-single", "vendor_code": "SNGL-01", "quantity": 1}], "warnings": []}

    async def mock_blueprints_aexecute(self, input_data):
        return {
            "items": [{"item_id": "uuid-single", "vendor_code": "SNGL-01", "quantity": 1, "article_blueprint_id": "bp-sngl"}],
            "blueprints": [{"id": "bp-sngl", "is_new": True, "category": {"id": "test-cat", "description": "Borse"}}],
            "warnings": []
        }

# Removed SingleItemExtractionAgent monkeypatch
    monkeypatch.setattr("src.services.data_ingestion_service.ArticleBlueprintsAgent.aexecute", mock_blueprints_aexecute)
    monkeypatch.setattr("src.services.data_ingestion_service.category_repo.get_brand_hierarchy", lambda db, brand: {})
    monkeypatch.setattr("src.services.data_ingestion_service.pim_repo.get_embeddings_by_brand", lambda db, brand: [])

    from src.models.pim import Brand, Category, BrandHeuristic
    test_brand = Brand(name="Single Brand")
    db_session.add(test_brand)
    db_session.commit()
    
    test_heuristic = BrandHeuristic(brand_id=test_brand.id, pattern=r"^(?P<model_code>.*)$")
    db_session.add(test_heuristic)
    test_cat = Category(name="Borse", description="Borse")
    db_session.add(test_cat)
    db_session.commit()

    response = client.post(
        "/api/v1/ingestion/single-item",
        json={
            "brand_id": str(test_brand.id),
            "vendor_code": "SNGL-01",
            "article_name": "Hint desc",
            "barcode": "8001234567890",
            "quantity": 1,
            "colors": ["Rosso"]
        }
    )
    assert response.status_code == 202
    data = response.json()
    assert "job_id" in data
    assert "message" in data

    app.dependency_overrides.clear()

@pytest.mark.asyncio
async def test_process_and_stage_single_item_success(db_session, monkeypatch):
    monkeypatch.setattr("src.services.data_ingestion_service.SessionLocal", lambda: MockSessionLocal(db_session))
    
    from src.models.pim import Brand, Category, BrandHeuristic
    test_brand = Brand(name="Single Brand Service")
    db_session.add(test_brand)
    db_session.commit()
    
    test_heuristic = BrandHeuristic(brand_id=test_brand.id, pattern=r"^(?P<model_code>.*)$")
    db_session.add(test_heuristic)
    test_cat = Category(name="Borse", description="Borse")
    db_session.add(test_cat)
    db_session.commit()

    async def mock_extraction_aexecute(self, input_data):
        return {"items": [{"item_id": "uuid-single", "vendor_code": "SNGL-02", "quantity": 1}], "warnings": []}

    async def mock_blueprints_aexecute(self, input_data):
        return {
            "items": [{"item_id": "uuid-single", "vendor_code": "SNGL-02", "quantity": 1, "article_blueprint_id": "bp-sngl"}],
            "blueprints": [{"id": "bp-sngl", "is_new": True, "category": {"id": str(test_cat.id), "description": "Borse"}}],
            "warnings": []
        }

# Removed SingleItemExtractionAgent monkeypatch
    monkeypatch.setattr("src.services.data_ingestion_service.ArticleBlueprintsAgent.aexecute", mock_blueprints_aexecute)
    monkeypatch.setattr("src.services.data_ingestion_service.category_repo.get_brand_hierarchy", lambda db, brand: {})
    monkeypatch.setattr("src.services.data_ingestion_service.pim_repo.get_embeddings_by_brand", lambda db, brand: [])
    
    from src.schemas.data_ingestion import SingleItemIngestionRequest
    request = SingleItemIngestionRequest(
        brand_id=str(test_brand.id),
        vendor_code="SNGL-02",
        article_name="Hint desc",
        barcode="8001234567891",
        colors=["Rosso"]
    )
    
    from src.services.data_ingestion_service import accept_single_item_job, process_and_stage_single_item
    job_id = accept_single_item_job(db_session, request)
    
    await process_and_stage_single_item(job_id, request)
    
    from src.models.staging import StagingArea, JobStatus
    job = db_session.query(StagingArea).filter_by(id=job_id).first()
    assert job is not None
    assert job.status == JobStatus.COMPLETED.value
    assert "items" in job.data
    assert job.data["items"][0]["vendor_code"] == "SNGL-02"

@pytest.mark.asyncio
async def test_process_and_stage_single_item_failure(db_session, monkeypatch):
    monkeypatch.setattr("src.services.data_ingestion_service.SessionLocal", lambda: MockSessionLocal(db_session))
    
    from src.models.pim import Brand, BrandHeuristic
    test_brand = Brand(name="Single Brand Error")
    db_session.add(test_brand)
    db_session.commit()
    
    test_heuristic = BrandHeuristic(brand_id=test_brand.id, pattern=r"^(?P<model_code>.*)$")
    db_session.add(test_heuristic)
    db_session.commit()

    async def mock_blueprints_aexecute(self, input_data):
        from src.agents.base import AgentException
        raise AgentException(message="Simulated error", output=None)

    monkeypatch.setattr("src.services.data_ingestion_service.ArticleBlueprintsAgent.aexecute", mock_blueprints_aexecute)
    monkeypatch.setattr("src.services.data_ingestion_service.category_repo.get_brand_hierarchy", lambda db, brand: {})
    monkeypatch.setattr("src.services.data_ingestion_service.pim_repo.get_embeddings_by_brand", lambda db, brand: [])
    
    from src.schemas.data_ingestion import SingleItemIngestionRequest
    request = SingleItemIngestionRequest(
        brand_id=str(test_brand.id),
        vendor_code="ERR-01",
        article_name="Hint desc",
        barcode="8001234567892",
        colors=["Rosso"]
    )
    
    from src.services.data_ingestion_service import accept_single_item_job, process_and_stage_single_item
    job_id = accept_single_item_job(db_session, request)
    
    from src.agents.base import AgentException
    with pytest.raises(AgentException):
        await process_and_stage_single_item(job_id, request)
        
    from src.models.staging import StagingArea, JobStatus
    job = db_session.query(StagingArea).filter_by(id=job_id).first()
    assert job is not None
    assert job.status == JobStatus.ERROR.value
    assert "Simulated error" in job.data["error"]

    app.dependency_overrides.clear()


def test_get_job_existing_blueprint_name_and_description(db_session):
    """Verify that get_job returns article_name and description for blueprints even when is_new is False."""
    from src.models.pim import Brand, ArticleBlueprint
    from src.services.data_ingestion_service import get_job

    brand = Brand(name="JobStatusBrand")
    db_session.add(brand)
    db_session.commit()

    existing_bp = ArticleBlueprint(
        brand_id=str(brand.id),
        article_name="Existing Blueprint Name",
        description="Existing Blueprint Description",
        extended_description="Extended info",
        tags=["tag1"],
        materials=["leather"],
    )
    db_session.add(existing_bp)
    db_session.commit()

    bp_id = str(existing_bp.id)
    job_id = "job_existing_bp_test"

    job = StagingArea(
        id=job_id,
        file_path="some/path.pdf",
        status=JobStatus.COMPLETED.value,
        data={
            "brand_id": str(brand.id),
            "items": [
                {
                    "item_id": "item_1",
                    "vendor_code": "V-001",
                    "article_blueprint_id": bp_id,
                    "quantity": 1,
                }
            ],
            "blueprints": [
                {
                    "id": bp_id,
                    "is_new": False,
                    "article_name": "Existing Blueprint Name",
                    "description": "Existing Blueprint Description",
                }
            ],
        },
    )
    db_session.add(job)
    db_session.commit()

    result = get_job(db_session, job_id)
    assert result["status"] == "COMPLETED"
    assert "data" in result
    blueprints = result["data"].get("blueprints", [])
    assert len(blueprints) == 1
    bp = blueprints[0]
    assert bp["id"] == bp_id
    assert bp["is_new"] is False
    assert bp["article_name"] == "Existing Blueprint Name"
    assert bp["description"] == "Existing Blueprint Description"
    assert bp["extended_description"] == "Extended info"
    assert bp["tags"] == ["tag1"]
    assert bp["materials"] == ["leather"]

    # Also test fallback enrichment if article_name/description were omitted in stored job data
    job_id_omitted = "job_existing_bp_omitted_test"
    job_omitted = StagingArea(
        id=job_id_omitted,
        file_path="some/path2.pdf",
        status=JobStatus.COMPLETED.value,
        data={
            "brand_id": str(brand.id),
            "items": [],
            "blueprints": [
                {
                    "id": bp_id,
                    "is_new": False,
                }
            ],
        },
    )
    db_session.add(job_omitted)
    db_session.commit()

    result_omitted = get_job(db_session, job_id_omitted)
    bp_omitted = result_omitted["data"]["blueprints"][0]
    assert bp_omitted["id"] == bp_id
    assert bp_omitted["is_new"] is False
    assert bp_omitted["article_name"] == "Existing Blueprint Name"
    assert bp_omitted["description"] == "Existing Blueprint Description"
    assert bp_omitted["extended_description"] == "Extended info"
    assert bp_omitted["tags"] == ["tag1"]
    assert bp_omitted["materials"] == ["leather"]


def test_single_item_request_whitespace_stripping():
    from src.schemas.data_ingestion import SingleItemIngestionRequest

    req = SingleItemIngestionRequest(
        brand_id="test-brand-id",
        vendor_code="  HWVG 871  234  ",
        article_name="  Borsa a Spalla  ",
        barcode="  800 0000 000 17  ",
        quantity=2,
        colors=[" Rosso ", " Blu Notte "]
    )
    assert req.vendor_code == "HWVG 871 234"
    assert req.barcode == "800000000017"
    assert req.colors == ["rosso", "blu notte"]


def test_staging_photo_upload_success(db_session):
    from fastapi.testclient import TestClient
    from src.main import app
    from src.models.staging import StagingArea, JobStatus, JobType
    from src.core.database import get_db

    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app)

    job_id = "test-job-upload-photo"
    job = StagingArea(
        id=job_id,
        status=JobStatus.COMPLETED,
        job_type=JobType.SINGLE_ITEM_IMPORT,
        data={
            "brand_id": "b-1",
            "items": [{"item_id": "item-1", "article_blueprint_id": "bp-1", "colors": ["nero"]}],
            "blueprints": [{"id": "bp-1", "article_name": "Bag"}],
            "photo_proposals": [{"item_id": "item-1", "photo_url": "old_url", "photo_source": "auto"}]
        }
    )
    db_session.add(job)
    db_session.commit()

    raw_bytes = b"my_manual_photo_bytes_999"
    res = client.post(
        f"/api/v1/ingestion/staging/{job_id}/photo-upload/item-1",
        content=raw_bytes,
        headers={"Content-Type": "image/jpeg"}
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    assert data["data"]["item_id"] == "item-1"
    assert data["data"]["photo_source"] == "manual_upload"
    assert data["data"]["photo_url"].startswith("data:image/jpeg;base64,")

    app.dependency_overrides.clear()


def test_staging_photo_upload_empty_content_fails(db_session):
    from fastapi.testclient import TestClient
    from src.main import app
    from src.models.staging import StagingArea, JobStatus, JobType
    from src.core.database import get_db

    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app)

    job_id = "test-job-upload-empty"
    job = StagingArea(
        id=job_id,
        status=JobStatus.COMPLETED,
        job_type=JobType.SINGLE_ITEM_IMPORT,
        data={"items": [{"item_id": "item-1"}]}
    )
    db_session.add(job)
    db_session.commit()

    res = client.post(
        f"/api/v1/ingestion/staging/{job_id}/photo-upload/item-1",
        content=b"",
        headers={"Content-Type": "image/jpeg"}
    )
    assert res.status_code == 400
    app.dependency_overrides.clear()


def test_resolve_items_with_photos_existing_blueprint_category_and_subcategory(db_session):
    from src.models.pim import Brand, Category, BrandHeuristic, ArticleBlueprint
    from src.services.data_ingestion_service import _resolve_items_with_photos

    brand = Brand(name="Test Brand Categories")
    db_session.add(brand)
    db_session.commit()

    macro_cat = Category(name="Borse", description="Macro categoria borse", parent_id=None)
    db_session.add(macro_cat)
    db_session.commit()

    sub_cat = Category(name="Bauletto", description="Sotto categoria bauletto", parent_id=macro_cat.id)
    db_session.add(sub_cat)
    db_session.commit()

    heuristic = BrandHeuristic(
        brand_id=brand.id,
        pattern=r"^(?P<model_code>[A-Z0-9]+)#(?P<color_code>[A-Z0-9]+)$",
        explanation="Test pattern",
        heuristic_mode="COLOR_MASKED",
        heuristic_confirmed=True,
    )
    db_session.add(heuristic)
    db_session.commit()

    bp = ArticleBlueprint(
        brand_id=brand.id,
        normalized_vendor_code="ART123#####",
        article_name="Bauletto Monogram",
        description="Borsa a bauletto",
        extended_description="Descrizione estesa",
        tags=["borsa", "bauletto"],
        materials=["pelle"],
        category_id=sub_cat.id
    )
    db_session.add(bp)
    db_session.commit()

    extracted_items = [
        {
            "item_id": "test-item-cat-1",
            "vendor_code": "ART123#NERO",
            "quantity": 2,
            "colors": ["nero"]
        }
    ]

    resolved_items, unresolved_items, resolved_blueprints, heuristic_warnings, photo_only_items = _resolve_items_with_photos(
        db_session, brand.id, extracted_items, [heuristic]
    )

    assert len(resolved_items) == 1
    assert str(bp.id) in resolved_blueprints
    bp_data = resolved_blueprints[str(bp.id)]
    assert bp_data["category"] == {"id": str(macro_cat.id), "description": "Borse"}
    assert bp_data["sub_category"] == {"id": str(sub_cat.id), "description": "Bauletto"}


def test_resolve_items_with_photos_existing_blueprint_macro_only_category(db_session):
    from src.models.pim import Brand, Category, BrandHeuristic, ArticleBlueprint
    from src.services.data_ingestion_service import _resolve_items_with_photos

    brand = Brand(name="Test Brand Macro Only")
    db_session.add(brand)
    db_session.commit()

    macro_cat = Category(name="Accessori", description="Macro categoria accessori", parent_id=None)
    db_session.add(macro_cat)
    db_session.commit()

    heuristic = BrandHeuristic(
        brand_id=brand.id,
        pattern=r"^(?P<model_code>[A-Z0-9]+)$",
        explanation="Test pattern"
    )
    db_session.add(heuristic)
    db_session.commit()

    bp = ArticleBlueprint(
        brand_id=brand.id,
        normalized_vendor_code="ACC001",
        article_name="Portachiavi",
        description="Portachiavi in metallo",
        extended_description="Descrizione estesa portachiavi",
        tags=["portachiavi"],
        materials=["metallo"],
        category_id=macro_cat.id
    )
    db_session.add(bp)
    db_session.commit()

    extracted_items = [
        {
            "item_id": "test-item-macro-1",
            "vendor_code": "ACC001",
            "quantity": 5,
            "colors": []
        }
    ]

    resolved_items, unresolved_items, resolved_blueprints, heuristic_warnings, photo_only_items = _resolve_items_with_photos(
        db_session, brand.id, extracted_items, [heuristic]
    )

    assert len(resolved_items) == 1
    assert str(bp.id) in resolved_blueprints
    bp_data = resolved_blueprints[str(bp.id)]
    assert bp_data["category"] == {"id": str(macro_cat.id), "description": "Accessori"}
    assert bp_data["sub_category"] is None


def test_get_job_enriches_existing_blueprint_categories(db_session):
    from src.models.pim import Brand, Category, ArticleBlueprint
    from src.models.staging import StagingArea, JobStatus, JobType
    from src.services.data_ingestion_service import get_job

    brand = Brand(name="Test Brand Job Enrich")
    db_session.add(brand)
    db_session.commit()

    macro_cat = Category(name="Zaini", description="Macro categoria zaini", parent_id=None)
    db_session.add(macro_cat)
    db_session.commit()

    sub_cat = Category(name="Zaino Tecnico", description="Sotto categoria zaino", parent_id=macro_cat.id)
    db_session.add(sub_cat)
    db_session.commit()

    bp = ArticleBlueprint(
        brand_id=brand.id,
        normalized_vendor_code="ZAINO123#",
        article_name="Zaino Outdoor",
        description="Zaino per trekking",
        extended_description="Descrizione estesa zaino",
        tags=["zaino"],
        materials=["nylon"],
        category_id=sub_cat.id
    )
    db_session.add(bp)
    db_session.commit()

    job_id = "test-job-enrich-cats"
    staged_data = {
        "items": [{"item_id": "it-1", "article_blueprint_id": str(bp.id)}],
        "blueprints": [
            {
                "id": str(bp.id),
                "is_new": False,
                "category": None,
                "sub_category": None
            }
        ]
    }
    job = StagingArea(
        id=job_id,
        status=JobStatus.COMPLETED,
        job_type=JobType.DDT_IMPORT,
        data=staged_data
    )
    db_session.add(job)
    db_session.commit()

    result = get_job(db_session, job_id)
    assert result["status"] == "COMPLETED"
    bp_res = result["data"]["blueprints"][0]
    assert bp_res["category"] == {"id": str(macro_cat.id), "description": "Zaini"}
    assert bp_res["sub_category"] == {"id": str(sub_cat.id), "description": "Zaino Tecnico"}
    assert bp_res["article_name"] == "Zaino Outdoor"
    assert bp_res["description"] == "Zaino per trekking"


@pytest.mark.asyncio
async def test_stage_extracted_items_hydrates_agent_matched_existing_blueprints(db_session, monkeypatch):
    from src.models.pim import Brand, Category, ArticleBlueprint
    from src.services.data_ingestion_service import _stage_extracted_items

    brand = Brand(name="Mandarina Duck Test")
    db_session.add(brand)
    db_session.commit()

    cat = Category(name="Borse", description="Borse donna")
    db_session.add(cat)
    db_session.commit()

    sub_cat = Category(name="Tracolla", description="Borse a tracolla", parent_id=cat.id)
    db_session.add(sub_cat)
    db_session.commit()

    existing_bp = ArticleBlueprint(
        brand_id=brand.id,
        normalized_vendor_code="P10QMT56###",
        article_name="Mandarina Duck MD20 Shoulder Bag",
        description="MD20 Hobo Bag",
        extended_description="Tracolla Mandarina Duck linea MD20 in tessuto mitrix.",
        tags=["borsa", "tracolla", "md20"],
        materials=["mitrix", "poliestere"],
        category_id=sub_cat.id,
    )
    db_session.add(existing_bp)
    db_session.commit()

    class MockArticleBlueprintsAgent:
        async def aexecute(self, input_data):
            return {
                "items": [
                    {
                        "item_id": "item-cold-1",
                        "vendor_code": "P10QMT56651",
                        "article_blueprint_id": str(existing_bp.id),
                        "quantity": 1,
                        "colors": ["nero"],
                    }
                ],
                "blueprints": [
                    {
                        "id": str(existing_bp.id),
                        "is_new": False,
                        "article_name": "Mandarina Duck MD20 Shoulder Bag",
                        "description": "MD20 Hobo Bag",
                        # Simulates agent previously mistakenly returning subcategory in category
                        "category": {"id": str(sub_cat.id), "description": "Tracolla"},
                        "sub_category": None,
                    }
                ],
                "photo_proposals": [],
                "warnings": [],
                "heuristic_reconciliations": [],
            }

    monkeypatch.setattr(
        "src.services.data_ingestion_service.ArticleBlueprintsAgent",
        MockArticleBlueprintsAgent,
    )

    extracted_items = [
        {
            "item_id": "item-cold-1",
            "vendor_code": "P10QMT56651",
            "quantity": 1,
            "colors": ["nero"],
        }
    ]

    res = await _stage_extracted_items(
        db=db_session,
        job_id="job-cold-test",
        brand_id=str(brand.id),
        brand_name=brand.name,
        categories={},
        heuristics=[],
        extracted_items=extracted_items,
        extraction_warnings=[],
    )

    blueprints = res["blueprints"]
    assert res["brand_id"] == str(brand.id)
    assert res["brand_name"] == brand.name
    assert len(blueprints) == 1
    staged_bp = blueprints[0]
    assert staged_bp["id"] == str(existing_bp.id)
    assert staged_bp["is_new"] is False
    assert staged_bp["tags"] == ["borsa", "tracolla", "md20"]
    assert staged_bp["materials"] == ["mitrix", "poliestere"]
    assert staged_bp["extended_description"] == "Tracolla Mandarina Duck linea MD20 in tessuto mitrix."
    assert staged_bp["category"] == {"id": str(cat.id), "description": "Borse"}
    assert staged_bp["sub_category"] == {"id": str(sub_cat.id), "description": "Tracolla"}


def test_get_job_repairs_corrupted_categories_for_existing_blueprint(db_session):
    """Verifica che get_job ripari una categoria erroneamente salvata uguale alla sotto-categoria."""
    from src.models.pim import Brand, Category, ArticleBlueprint
    from src.models.staging import StagingArea, JobStatus, JobType
    from src.services.data_ingestion_service import get_job

    brand = Brand(name="RepairBrand")
    db_session.add(brand)
    db_session.commit()

    macro_cat = Category(name="Borse", description="Borse donna")
    db_session.add(macro_cat)
    db_session.commit()

    sub_cat = Category(name="Hobo Bag", description="Borse hobo", parent_id=macro_cat.id)
    db_session.add(sub_cat)
    db_session.commit()

    existing_bp = ArticleBlueprint(
        brand_id=str(brand.id),
        article_name="Mandarina Duck MD20",
        description="Borsa MD20",
        extended_description="Descrizione estesa MD20",
        category_id=sub_cat.id,
    )
    db_session.add(existing_bp)
    db_session.commit()

    job_id = "job-corrupted-categories-test"
    job = StagingArea(
        id=job_id,
        file_path="some/file.pdf",
        status=JobStatus.COMPLETED.value,
        data={
            "brand_id": str(brand.id),
            "items": [],
            "blueprints": [
                {
                    "id": str(existing_bp.id),
                    "is_new": False,
                    "category": {"id": str(sub_cat.id), "description": "Hobo Bag"},
                    "sub_category": {"id": str(sub_cat.id), "description": "Hobo Bag"},
                }
            ],
        },
    )
    db_session.add(job)
    db_session.commit()

    result = get_job(db_session, job_id)
    bp = result["data"]["blueprints"][0]
    assert bp["category"] == {"id": str(macro_cat.id), "description": "Borse"}
    assert bp["sub_category"] == {"id": str(sub_cat.id), "description": "Hobo Bag"}





