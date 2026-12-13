import asyncio
from datetime import date
import pytest
from fastapi import BackgroundTasks, HTTPException

from src.models.pim import Brand, Category, ArticleBlueprint, BrandHeuristic, HeuristicMode
from src.models.wms import Article, Batch, Supplier, MovementReason
from src.models.staging import JobStatus, JobType
from src.repositories import staging_repo
from src.repositories.pim_repo import pim_repo, heuristic_repo
from src.schemas.data_ingestion import RevisionOperation, SingleItemIngestionRequest
from src.services.data_ingestion_service import (
    _resolve_items_with_photos,
    process_and_stage_single_item,
    process_and_stage_pdf,
    confirm_and_persist_staging,
)
from src.services.staging_revision_service import revise_staging_data
from src.utils import vendor_code_normalizer as vcn
from src.agents.article_blueprints_agent.nodes.model_equivalence_oracle import (
    OracleVerdictOutput,
    OracleEvaluationResult,
    SAME_MODEL,
    DIFFERENT_MODEL,
    AMBIGUOUS,
    evaluate_pair,
    is_generic_article,
    build_article_comparison_context,
    DimensionEvaluationResult,
)
from src.agents.article_blueprints_agent.nodes.oracle_and_induction_node import oracle_and_induction_node
from src.agents.article_blueprints_agent.state import BlueprintsGraphState


# ===========================================================================
# 1. Test Normalizer Deterministico Posizionale (Slicing & Guardrails)
# ===========================================================================

class TestVendorCodeNormalizer:
    def test_character_by_character_slicing_ignores_typographic_boundary(self):
        # 6 lettere + 5 numeri: i primi 8 caratteri identificano il modello, gli ultimi 3 il colore
        res = vcn.induce_positional_mask(["ABCDEF12345", "ABCDEF12678"])
        assert res["status"] == vcn.OK
        rule = res["rule"]
        assert rule["type"] == "FIXED"
        assert rule["masked_positions"] == [8, 9, 10]
        assert vcn.apply_rule("ABCDEF12345", rule) == "ABCDEF12###"
        assert vcn.apply_rule("ABCDEF12999", rule) == "ABCDEF12###"

    def test_strict_minimal_masking_and_monotonic_mask_widening(self):
        # Osservazione iniziale: varia solo l'ultimo carattere -> maschera 1 sola posizione
        res1 = vcn.induce_positional_mask(["ABCDEF12345", "ABCDEF12346"])
        assert res1["status"] == vcn.OK
        rule1 = res1["rule"]
        assert rule1["masked_positions"] == [10]
        assert vcn.apply_rule("ABCDEF12345", rule1) == "ABCDEF1234#"

        # Arriva terza variante ABCDEF12567 -> allargamento monotono a 3 posizioni [8, 9, 10]
        res2 = vcn.induce_positional_mask(["ABCDEF12345", "ABCDEF12567"], existing_rule=rule1)
        assert res2["status"] == vcn.OK
        rule2 = res2["rule"]
        assert rule2["masked_positions"] == [8, 9, 10]
        assert vcn.apply_rule("ABCDEF12567", rule2) == "ABCDEF12###"

    def test_elastic_dual_anchor_variable_length_codes(self):
        res = vcn.induce_positional_mask(["BAG100BK", "BAG100RED"])
        assert res["status"] == vcn.OK
        rule = res["rule"]
        assert rule["type"] == "ELASTIC"
        assert rule["prefix"] == "BAG100"
        assert rule["suffix"] == ""
        assert vcn.apply_rule("BAG100BK", rule) == "BAG100#"
        assert vcn.apply_rule("BAG100GREEN", rule) == "BAG100#"

    def test_delimited_segment_variable_length_codes(self):
        res = vcn.induce_positional_mask(["BAG100-BK", "BAG100-RED"])
        assert res["status"] == vcn.OK
        rule = res["rule"]
        assert rule["type"] == "DELIMITED"
        assert rule["num_segments"] == 2
        assert rule["color_segment_index"] == 1
        assert vcn.apply_rule("BAG100-BK", rule) == "BAG100@#"
        assert vcn.apply_rule("BAG100-GREEN", rule) == "BAG100@#"

    def test_discontinuous_anomaly_rejected(self):
        # Variano sia l'indice 2 sia l'indice 6 e il suffisso -> non contiguo
        res = vcn.induce_positional_mask(["AB1-2023-RED", "AB2-2024-BLK"])
        assert res["status"] == vcn.DISCONTINUOUS_ANOMALY
        assert res["rule"] is None

    def test_negative_constraint_prevents_over_masking(self):
        # Vincolo Q3: LINE12-001 e LINE45-001 sono modelli diversi e NON devono collassare
        res = vcn.induce_positional_mask(
            ["LINE12-001", "LINE45-001"],
            negative_pairs=[["LINE12-001", "LINE45-001"]],
        )
        assert res["status"] == vcn.NEGATIVE_CONSTRAINT_VIOLATION
        assert res["rule"] is None

    def test_insufficient_anchor_rejected(self):
        res = vcn.induce_positional_mask(["A123", "B456"])
        assert res["status"] == vcn.INSUFFICIENT_ANCHOR


# ===========================================================================
# 2. Test Model Equivalence Oracle (Veti Deterministici & Isolamento Codice)
# ===========================================================================

class TestModelEquivalenceOracle:
    def test_stage_2_1_anti_genericity_guard(self):
        generic = {"article_name": "Borsa", "description": "Borsa"}
        rich = {
            "article_name": "Borsa Shopping Meridian",
            "description": "Borsa shopping doppio manico con zip",
            "dimensions": {"width_cm": 32, "height_cm": 25, "depth_cm": 14},
        }
        assert is_generic_article(generic) is True
        assert is_generic_article(rich) is False

    def test_stage_2_2_selective_blindness_context(self):
        item = {
            "vendor_code": "HWVG8416060",
            "supplier_code": "SUPP_CODE_123",
            "category": "borse",
            "sub_category": "borse_shopping",
            "raw_description": "RIGA FATTURA GREZZA",
            "article_name": "Borsa Shopping",
            "description": "Borsa in ecopelle con tracolla",
            "materials": ["ecopelle"],
        }
        ctx = build_article_comparison_context(item)
        assert "HWVG8416060" not in ctx
        assert "SUPP_CODE_123" not in ctx
        assert "borse_shopping" not in ctx
        assert "RIGA FATTURA GREZZA" not in ctx
        assert "Borsa Shopping" in ctx
        assert "ecopelle" in ctx

    def test_stage_3_llm_judge_never_receives_vendor_codes(self):
        captured_prompts = []

        class DummyClient:
            async def call(self, **kwargs):
                captured_prompts.append(kwargs.get("prompt", ""))
                dim = kwargs.get("pipeline_stage", "").replace("Oracle:", "")
                return DimensionEvaluationResult(
                    dimension=dim,
                    extracted_value_x="nero",
                    extracted_value_y="rosso",
                    verdict="MATCH",
                    reasoning="Stessa borsa, colori diversi",
                ).model_dump_json()

        a = {
            "vendor_code": "HWVG8416060_NERO",
            "article_name": "Borsa Tracolla Meridian",
            "description": "Borsa a tracolla con catena e chiusura magnetica",
            "extended_description": "Borsa a tracolla con catena e chiusura magnetica in pelle",
            "materials": ["pelle"],
            "colors": ["nero"],
        }
        b = {
            "vendor_code": "HWVG8416060_ROSSO",
            "article_name": "Borsa Tracolla Meridian",
            "description": "Borsa a tracolla con catena e chiusura magnetica",
            "extended_description": "Borsa a tracolla con catena e chiusura magnetica in pelle",
            "materials": ["pelle"],
            "colors": ["rosso"],
        }
        res = asyncio.run(evaluate_pair(DummyClient(), a, b))
        assert res.verdict == SAME_MODEL
        assert len(captured_prompts) == 5
        assert all("HWVG" not in p for p in captured_prompts)


# ===========================================================================
# 3. Test Fast-Path L0/L1, Lazy Induction N=1 e Rimozione Hard-Block DDT
# ===========================================================================

class TestFastPathAndLazyInduction:
    def _seed_brand_and_category(self, db_session, name="BrandTest"):
        brand = Brand(name=name)
        cat = Category(name="Borse", description="Borse")
        reason = db_session.query(MovementReason).filter_by(code="CARICO_DDT").first()
        if not reason:
            reason = MovementReason(code="CARICO_DDT", sign=1)
            db_session.add(reason)
        db_session.add_all([brand, cat])
        db_session.commit()
        brand.categories.append(cat)
        db_session.commit()
        return brand, cat

    def test_single_item_n1_lazy_induction_creates_pending_cohort_passthrough(self, db_session, monkeypatch):
        brand, cat = self._seed_brand_and_category(db_session, "BrandLazyN1")

        class _SessionCtx:
            def __enter__(self):
                return db_session
            def __exit__(self, *args):
                pass

        monkeypatch.setattr("src.services.data_ingestion_service.SessionLocal", lambda: _SessionCtx())

        async def _mock_aexecute(self, input_data):
            bp = input_data["new_blueprints"][0]
            it = bp["cluster_items"][0]
            return {
                "items": [{
                    "item_id": it["item_id"],
                    "vendor_code": it["vendor_code"],
                    "normalized_vendor_code": it["normalized_vendor_code"],
                    "barcode": it.get("barcode") or "",
                    "quantity": it["quantity"],
                    "colors": it["colors"],
                    "article_blueprint_id": bp["id"],
                }],
                "blueprints": [{
                    "id": bp["id"],
                    "is_new": True,
                    "article_name": "Borsa Aria",
                    "description": "Borsa a mano",
                    "extended_description": "Borsa a mano in pelle",
                    "category": "Borse",
                    "sub_category": None,
                    "tags": ["borsa"],
                    "materials": ["pelle"],
                    "dimensions": None,
                }],
                "photo_proposals": [],
                "warnings": [],
                "heuristic_reconciliations": [],
            }

        monkeypatch.setattr("src.services.data_ingestion_service.ArticleBlueprintsAgent.aexecute", _mock_aexecute)

        req = SingleItemIngestionRequest(
            brand_id=str(brand.id),
            vendor_code="ARIA001BLK",
            article_name="Borsa Aria",
            barcodes=["8001111111111", "8002222222222"],
            quantity=2,
            colors=["nero"],
        )
        job_id = "job-n1-lazy"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        asyncio.run(process_and_stage_single_item(job_id, req))

        job = staging_repo.get_job(db_session, job_id)
        assert job.status == JobStatus.COMPLETED.value
        assert job.data["items"][0]["normalized_vendor_code"] == "ARIA001BLK"

        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        h = heuristic_repo.get_active_heuristic(db_session, str(brand.id))
        assert h is not None
        assert h.heuristic_mode == HeuristicMode.PENDING_COHORT
        assert h.heuristic_confirmed is False
        bp = pim_repo.get_blueprint_by_normalized_code(db_session, str(brand.id), "ARIA001BLK")
        assert bp is not None

    def test_ddt_import_does_not_block_when_brand_has_no_heuristics(self, db_session, monkeypatch, tmp_path):
        brand, _ = self._seed_brand_and_category(db_session, "BrandNoHeuristicDDT")
        pdf = tmp_path / "sample.pdf"
        pdf.write_bytes(b"%PDF-1.4 dummy")

        class _SessionCtx:
            def __enter__(self):
                return db_session
            def __exit__(self, *args):
                pass

        monkeypatch.setattr("src.services.data_ingestion_service.SessionLocal", lambda: _SessionCtx())
        monkeypatch.setattr(
            "src.services.data_ingestion_service.DataExtractionAgent.aexecute",
            lambda self, inp: asyncio.sleep(0, result={
                "items": [{"item_id": "it-1", "vendor_code": "NEW001", "quantity": 1, "colors": ["blu"]}],
                "warnings": [],
            }),
        )
        monkeypatch.setattr(
            "src.services.data_ingestion_service.ArticleBlueprintsAgent.aexecute",
            lambda self, inp: asyncio.sleep(0, result={
                "items": [{
                    "item_id": "it-1", "vendor_code": "NEW001", "normalized_vendor_code": "NEW001",
                    "barcode": "", "quantity": 1, "colors": ["blu"],
                    "article_blueprint_id": inp["new_blueprints"][0]["id"],
                }],
                "blueprints": [{
                    "id": inp["new_blueprints"][0]["id"], "is_new": True,
                    "article_name": "Borsa Blu", "description": "Borsa",
                    "extended_description": "Borsa", "category": "Borse", "sub_category": None,
                    "tags": ["borsa"], "materials": ["pelle"], "dimensions": None,
                }],
                "photo_proposals": [], "warnings": [], "heuristic_reconciliations": [],
            }),
        )

        job_id = "job-ddt-no-heur"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.DDT_IMPORT.value, file_path=str(pdf))
        asyncio.run(process_and_stage_pdf(job_id, str(pdf), str(brand.id)))
        job = staging_repo.get_job(db_session, job_id)
        assert job.status == JobStatus.COMPLETED.value

    def test_fast_path_l0_and_pending_cohort_different_color_diversion(self, db_session):
        brand, cat = self._seed_brand_and_category(db_session, "BrandFastPathL0")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id), pattern="",
            heuristic_mode=HeuristicMode.PENDING_COHORT, heuristic_confirmed=False,
        )
        bp = ArticleBlueprint(
            brand_id=brand.id, category_id=cat.id, normalized_vendor_code="MOD777",
            article_name="Zaino Urban", description="Zaino", extended_description="Zaino", tags=["zaino"],
        )
        sup = Supplier(company_name="Sup")
        db_session.add_all([bp, sup])
        db_session.commit()
        batch = Batch(supplier_id=sup.id, delivery_note_number="B1", document_date=date.today())
        db_session.add(batch)
        db_session.commit()
        art = Article(article_blueprint_id=bp.id, batch_id=batch.id, supplier_code="MOD777", colors=["nero"])
        db_session.add(art)
        db_session.commit()

        # 1) Stesso supplier_code e stesso colore -> Fast-Path L0 istantaneo
        r_items, ur_items, _, _, _ = _resolve_items_with_photos(
            db_session, str(brand.id),
            [{"item_id": "1", "vendor_code": "MOD777", "colors": ["nero"], "quantity": 1}],
            [h],
        )
        assert len(r_items) == 1 and len(ur_items) == 0

        # 2) Stesso supplier_code ma colore DIVERSO mentre in PENDING_COHORT -> risolto su bp esistente con Safeguard HITL
        r_items2, ur_items2, _, hw2, _ = _resolve_items_with_photos(
            db_session, str(brand.id),
            [{"item_id": "2", "vendor_code": "MOD777", "colors": ["rosso"], "quantity": 1}],
            [h],
        )
        assert len(r_items2) == 1 and len(ur_items2) == 0
        sg_rec = r_items2[0].get("_safeguard_reconciliation")
        assert sg_rec is not None
        assert sg_rec["kind"] == "COLOR_AGNOSTIC_SAFEGUARD"
        assert sg_rec["status"] == "PENDING_USER_CONFIRMATION"
        assert sg_rec["requires_confirmation"] is True
        assert sg_rec["existing_colors"] == ["nero"]
        assert sg_rec["incoming_colors"] == ["rosso"]
        assert len(hw2) == 1


# ===========================================================================
# 4. Test Flusso End-to-End Induzione Q1-Q4 e Guardrail HITL
# ===========================================================================

class TestHeuristicInductionAndHITL:
    def _setup_catalog(self, db_session, brand_name="GuessHITL"):
        brand = Brand(name=brand_name)
        cat = Category(name="Borse", description="Borse")
        reason = db_session.query(MovementReason).filter_by(code="CARICO_DDT").first()
        if not reason:
            reason = MovementReason(code="CARICO_DDT", sign=1)
            db_session.add(reason)
        sup = Supplier(company_name=f"Sup-{brand_name}")
        db_session.add_all([brand, cat, sup])
        db_session.commit()
        brand.categories.append(cat)
        batch = Batch(supplier_id=sup.id, delivery_note_number="DDT-1", document_date=date.today())
        db_session.add(batch)
        db_session.commit()
        return brand, cat, batch

    def test_q1_against_existing_db_blueprint_triggers_hitl_confirm_and_retroactive_realign(
        self, db_session, monkeypatch
    ):
        brand, cat, batch = self._setup_catalog(db_session, "BrandHITLConfirm")
        # Blueprint già presente in DB (inserito al passo N=1 in passthrough ABCDEF12345)
        bp_db = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="ABCDEF12345",
            article_name="Borsa Shopping Meridian",
            description="Borsa shopping doppio manico con zip",
            extended_description="Borsa shopping doppio manico con zip in pelle",
            tags=["borsa", "meridian"],
            materials=["pelle"],
        )
        db_session.add(bp_db)
        db_session.commit()
        art_db = Article(
            article_blueprint_id=bp_db.id,
            batch_id=batch.id,
            supplier_code="ABCDEF12345",
            colors=["nero"],
        )
        db_session.add(art_db)
        heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id), pattern="",
            heuristic_mode=HeuristicMode.PENDING_COHORT, heuristic_confirmed=False,
        )

        # Mock dell'Oracolo: certifica SAME_MODEL + DIFFERENT_COLOR
        async def _mock_eval(client, a, b):
            return OracleVerdictOutput(
                verdict=SAME_MODEL, color_relation="DIFFERENT_COLOR", reasoning="Stesso modello"
            )

        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.evaluate_pair",
            _mock_eval,
        )
        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.embed_entity",
            lambda e, c=None: asyncio.sleep(0, result=None),
        )

        cohort = pim_repo.get_brand_cohort(db_session, str(brand.id))
        state = BlueprintsGraphState(
            brand_id=str(brand.id),
            brand_name=brand.name,
            brand_cohort=cohort,
            brand_heuristic={"mode": HeuristicMode.PENDING_COHORT, "rules": [], "negative_constraints": []},
            new_blueprints=[{
                "id": "staged-bp-new",
                "is_new": True,
                "article_name": "Borsa Shopping Meridian",
                "description": "Borsa shopping doppio manico con zip",
                "extended_description": "Borsa shopping doppio manico con zip in pelle",
                "category": {"id": str(cat.id), "description": cat.name},
                "sub_category": None,
                "tags": ["borsa"],
                "materials": ["pelle"],
                "dimensions": None,
                "cluster_items": [{
                    "item_id": "item-red-1",
                    "vendor_code": "ABCDEF12678",
                    "normalized_vendor_code": "ABCDEF12678",
                    "barcode": "1234567890123",
                    "quantity": 3,
                    "colors": ["rosso"],
                }],
            }],
        )
        out = asyncio.run(oracle_and_induction_node(state))
        recs = out["heuristic_reconciliations"]
        assert len(recs) == 1
        rec = recs[0]
        assert rec["requires_confirmation"] is True
        assert rec["status"] == "PENDING_USER_CONFIRMATION"
        assert rec["proposed_heuristic_update"]["new_mask_preview"] == "ABCDEF12###"

        # Costruiamo il job di staging con la proposta in stato PENDING_USER_CONFIRMATION
        job_id = "job-hitl-confirm"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "item-red-1",
                    "vendor_code": "ABCDEF12678",
                    "normalized_vendor_code": "ABCDEF12678",
                    "barcode": "1234567890123",
                    "barcodes": ["1234567890123", "1234567890123", "1234567890123"],
                    "quantity": 3,
                    "colors": ["rosso"],
                    "article_blueprint_id": "staged-bp-new",
                }],
                "blueprints": [{
                    "id": "staged-bp-new",
                    "is_new": True,
                    "article_name": "Borsa Shopping Meridian",
                    "description": "Borsa shopping doppio manico con zip",
                    "extended_description": "Borsa shopping doppio manico con zip in pelle",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["borsa"],
                    "materials": ["pelle"],
                    "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": recs,
                "warnings": [],
                "job_id": job_id,
                "brand_id": str(brand.id),
            },
        )

        # Tentativo di conferma con HITL pendente -> bloccato con 409
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))
        assert exc_info.value.status_code == 409

        # L'utente conferma che sono varianti cromatiche tramite l'operazione di revisione
        updated_data = revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id=rec["reconciliation_id"])],
        )
        assert updated_data["heuristic_reconciliations"][0]["status"] == "ACCEPTED"
        assert updated_data["items"][0]["article_blueprint_id"] == str(bp_db.id)
        assert updated_data["items"][0]["normalized_vendor_code"] == "ABCDEF12###"

        # Ora la conferma procede, riallinea retroattivamente bp_db e aggiorna l'euristica
        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        db_session.refresh(bp_db)
        assert bp_db.normalized_vendor_code == "ABCDEF12###"
        assert len(bp_db.articles) == 4
        assert {a.supplier_code for a in bp_db.articles} == {"ABCDEF12345", "ABCDEF12678"}
        active_h = heuristic_repo.get_active_heuristic(db_session, str(brand.id))
        assert active_h.heuristic_mode in (HeuristicMode.COLOR_MASKED, HeuristicMode.COLOR_MASKED_COMPACT)
        assert active_h.heuristic_confirmed is True
        assert active_h.heuristic_metadata["rules"][0]["masked_positions"] == [8, 9, 10]

    def test_q1_hitl_rejection_keeps_separate_blueprint_and_stores_negative_constraint(
        self, db_session, monkeypatch
    ):
        brand, cat, batch = self._setup_catalog(db_session, "BrandHITLReject")
        bp_db = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="ABCDEF12345",
            article_name="Borsa Shopping Meridian",
            description="Borsa shopping doppio manico",
            extended_description="Borsa shopping doppio manico",
            tags=["borsa"],
            materials=["pelle"],
        )
        db_session.add(bp_db)
        db_session.commit()
        db_session.add(Article(
            article_blueprint_id=bp_db.id, batch_id=batch.id,
            supplier_code="ABCDEF12345", colors=["nero"],
        ))
        heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id), pattern="",
            heuristic_mode=HeuristicMode.PENDING_COHORT, heuristic_confirmed=False,
        )

        rec_id = "rec-reject-1"
        job_id = "job-hitl-reject"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "item-other-1",
                    "vendor_code": "ABCDEF12678",
                    "normalized_vendor_code": "ABCDEF12678",
                    "barcode": "9999999999999",
                    "quantity": 1,
                    "colors": ["rosso"],
                    "article_blueprint_id": "staged-bp-separate",
                }],
                "blueprints": [{
                    "id": "staged-bp-separate",
                    "is_new": True,
                    "article_name": "Borsa Meridian Mini",
                    "description": "Borsa mini",
                    "extended_description": "Borsa mini in pelle",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["borsa"],
                    "materials": ["pelle"],
                    "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [{
                    "reconciliation_id": rec_id,
                    "status": "PENDING_USER_CONFIRMATION",
                    "requires_confirmation": True,
                    "kind": "MASK_UPDATE",
                    "staging_blueprint_ids": ["staged-bp-separate"],
                    "incoming_items": [{"item_id": "item-other-1", "vendor_code": "ABCDEF12678", "colors": ["rosso"]}],
                    "matched_db_blueprints": [{
                        "id": str(bp_db.id),
                        "article_name": bp_db.article_name,
                        "normalized_vendor_code": "ABCDEF12345",
                        "new_normalized_vendor_code": "ABCDEF12###",
                        "variants": [{"supplier_code": "ABCDEF12345", "colors": ["nero"]}],
                    }],
                    "rule_update": {"type": "FIXED", "signature": "xxxxxxxxxxx", "length": 11, "masked_positions": [8, 9, 10]},
                    "merge_target_blueprint_id": str(bp_db.id),
                }],
                "warnings": [],
                "job_id": job_id,
                "brand_id": str(brand.id),
            },
        )

        # L'utente rifiuta (sono articoli diversi!)
        revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id=rec_id)],
        )
        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        # Il blueprint in DB resta intatto con codice non mascherato e viene creato un secondo blueprint separato
        db_session.refresh(bp_db)
        assert bp_db.normalized_vendor_code == "ABCDEF12345"
        bp_second = pim_repo.get_blueprint_by_normalized_code(db_session, str(brand.id), "ABCDEF12678")
        assert bp_second is not None and bp_second.id != bp_db.id

        # Il vincolo negativo Q3 è registrato nell'euristica del brand
        active_h = heuristic_repo.get_active_heuristic(db_session, str(brand.id))
        assert ["ABCDEF12345", "ABCDEF12678"] in (active_h.heuristic_metadata or {}).get("negative_constraints", [])

    def test_in_batch_induction_with_empty_db_cohort_does_not_require_hitl(self, monkeypatch):
        async def _mock_eval(client, a, b):
            return OracleVerdictOutput(
                verdict=SAME_MODEL, color_relation="DIFFERENT_COLOR", reasoning="Stesso modello nel DDT"
            )

        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.evaluate_pair",
            _mock_eval,
        )

        state = BlueprintsGraphState(
            brand_id="brand-empty-db",
            brand_name="BrandInBatch",
            brand_cohort=[],  # Nessun blueprint pre-esistente in DB
            brand_heuristic={"mode": HeuristicMode.PENDING_COHORT, "rules": [], "negative_constraints": []},
            new_blueprints=[
                {
                    "id": "cl-1", "is_new": True,
                    "article_name": "Portafoglio Zip", "description": "Portafoglio grande con zip",
                    "cluster_items": [{"item_id": "i1", "vendor_code": "WALLET01BLK", "normalized_vendor_code": "WALLET01BLK", "colors": ["nero"], "quantity": 1}],
                },
                {
                    "id": "cl-2", "is_new": True,
                    "article_name": "Portafoglio Zip", "description": "Portafoglio grande con zip",
                    "cluster_items": [{"item_id": "i2", "vendor_code": "WALLET01RED", "normalized_vendor_code": "WALLET01RED", "colors": ["rosso"], "quantity": 1}],
                },
            ],
        )
        out = asyncio.run(oracle_and_induction_node(state))
        # I due cluster del DDT vengono fusi in uno solo con codice WALLET01### senza richiedere HITL
        assert len(out["new_blueprints"]) == 1
        merged_cluster = out["new_blueprints"][0]
        assert len(merged_cluster["cluster_items"]) == 2
        assert all(it["normalized_vendor_code"] == "WALLET01###" for it in merged_cluster["cluster_items"])
        recs = out["heuristic_reconciliations"]
        assert len(recs) == 1
        assert recs[0]["requires_confirmation"] is False
        assert recs[0]["status"] == "NOT_REQUIRED"

    def test_q2_color_agnostic_and_q4_identical_code_disambiguation(self, monkeypatch):
        cohort = [{
            "id": "bp-existing-1",
            "normalized_vendor_code": "AGNOSTIC01",
            "article_name": "Cintura Reversibile",
            "description": "Cintura in pelle con fibbia",
            "dimensions": None,
            "tags": ["cintura"],
            "materials": ["pelle"],
            "category_name": "accessori",
            "embedding": None,
            "variants": [{"supplier_code": "AGNOSTIC01", "colors": ["nero"]}],
        }]

        # Caso Q2: stesso codice fornitore, stesso modello, colore diverso -> Safeguard HITL se non già COLOR_AGNOSTIC
        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.evaluate_pair",
            lambda client, a, b: asyncio.sleep(0, result=OracleEvaluationResult(
                verdict=SAME_MODEL, raw_score=90, final_score=90, color_relation="DIFFERENT",
                reasoning="Stesso modello", code_verdict="IDENTICAL"
            )),
        )
        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.embed_entity",
            lambda e, c=None: asyncio.sleep(0, result=None),
        )
        state_q2 = BlueprintsGraphState(
            brand_id="b-1", brand_name="B", brand_cohort=cohort,
            brand_heuristic={"mode": HeuristicMode.PENDING_COHORT, "rules": [], "negative_constraints": []},
            new_blueprints=[{
                "id": "cl-q2", "is_new": True,
                "article_name": "Cintura Reversibile", "description": "Cintura in pelle con fibbia",
                "cluster_items": [{"item_id": "i-q2", "vendor_code": "AGNOSTIC01", "normalized_vendor_code": "AGNOSTIC01", "colors": ["marrone"], "quantity": 1}],
            }],
        )
        out_q2 = asyncio.run(oracle_and_induction_node(state_q2))
        assert len(out_q2["new_blueprints"]) == 1
        rec_q2 = out_q2["heuristic_reconciliations"][0]
        assert rec_q2["kind"] == "COLOR_AGNOSTIC_SAFEGUARD"
        assert rec_q2["status"] == "PENDING_USER_CONFIRMATION"
        assert rec_q2["requires_confirmation"] is True
        assert rec_q2["mode_update"] == HeuristicMode.COLOR_AGNOSTIC

        # Se l'euristica è già COLOR_AGNOSTIC -> attach automatico senza safeguard
        state_q2_agnostic = BlueprintsGraphState(
            brand_id="b-1", brand_name="B", brand_cohort=cohort,
            brand_heuristic={"mode": HeuristicMode.COLOR_AGNOSTIC, "rules": [], "negative_constraints": []},
            new_blueprints=[{
                "id": "cl-q2-agno", "is_new": True,
                "article_name": "Cintura Reversibile", "description": "Cintura in pelle con fibbia",
                "cluster_items": [{"item_id": "i-q2-agno", "vendor_code": "AGNOSTIC01", "normalized_vendor_code": "AGNOSTIC01", "colors": ["marrone"], "quantity": 1}],
            }],
        )
        out_q2_agnostic = asyncio.run(oracle_and_induction_node(state_q2_agnostic))
        assert len(out_q2_agnostic["new_blueprints"]) == 0

        # Caso Q4: stesso codice fornitore ma descrizioni divergenti -> DISAMBIGUATION (R6: niente UNRELIABLE_SKU automatico)
        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.evaluate_pair",
            lambda client, a, b: asyncio.sleep(0, result=OracleEvaluationResult(
                verdict=AMBIGUOUS, raw_score=20, final_score=36, color_relation="DIFFERENT",
                ambiguity_reason="IDENTICAL_CODE_NOT_SAME", reasoning="Codici identici ma descrizioni divergenti",
                code_verdict="IDENTICAL"
            )),
        )
        state_q4 = BlueprintsGraphState(
            brand_id="b-1", brand_name="B", brand_cohort=cohort,
            brand_heuristic={"mode": HeuristicMode.PENDING_COHORT, "rules": [], "negative_constraints": []},
            new_blueprints=[{
                "id": "cl-q4", "is_new": True,
                "article_name": "Zaino Tecnico", "description": "Zaino porta pc",
                "cluster_items": [{"item_id": "i-q4", "vendor_code": "AGNOSTIC01", "normalized_vendor_code": "AGNOSTIC01", "colors": ["blu"], "quantity": 1}],
            }],
        )
        out_q4 = asyncio.run(oracle_and_induction_node(state_q4))
        assert len(out_q4["new_blueprints"]) == 1
        rec_q4 = out_q4["heuristic_reconciliations"][0]
        assert rec_q4["kind"] == "DISAMBIGUATION"
        assert rec_q4["status"] == "PENDING_USER_CONFIRMATION"
        assert rec_q4["requires_confirmation"] is True
        assert rec_q4["oracle"]["ambiguity_reason"] == "IDENTICAL_CODE_NOT_SAME"

    def test_resolve_blueprint_ref_populates_full_metadata(self, db_session):
        brand, cat, batch = self._setup_catalog(db_session, "BrandMetaResolve")
        cat.description = "Descrizione estesa macro Borse"
        sub_cat = Category(name="SubBorse", description="Borse a Spalla", parent_id=cat.id)
        db_session.add(sub_cat)
        db_session.commit()

        bp_db = ArticleBlueprint(
            brand_id=brand.id,
            category_id=sub_cat.id,
            normalized_vendor_code="MD20_SHOULDER",
            article_name="Mandarina Duck MD20 Shoulder",
            description="Borsa a tracolla classica",
            extended_description="Borsa a tracolla classica in jacquard resistente",
            tags=["tracolla", "md20"],
            materials=["poliestere", "metallo"],
        )
        db_session.add(bp_db)
        db_session.commit()

        staging_data = {"blueprints": [], "items": []}
        from src.services.staging_revision_service import _resolve_blueprint_ref
        resolved_id = _resolve_blueprint_ref(str(bp_db.id), {}, staging_data, db_session, 0, "test")

        assert resolved_id == str(bp_db.id)
        assert len(staging_data["blueprints"]) == 1
        staged_bp = staging_data["blueprints"][0]
        assert staged_bp["id"] == str(bp_db.id)
        assert staged_bp["is_new"] is False
        assert staged_bp["article_name"] == "Mandarina Duck MD20 Shoulder"
        assert staged_bp["category"] == {"id": str(cat.id), "description": cat.name}
        assert staged_bp["sub_category"] == {"id": str(sub_cat.id), "description": sub_cat.name}
        assert staged_bp["tags"] == ["tracolla", "md20"]
        assert staged_bp["materials"] == ["poliestere", "metallo"]
        assert staged_bp["extended_description"] == "Borsa a tracolla classica in jacquard resistente"
        assert staged_bp["normalized_vendor_code"] == "MD20_SHOULDER"

    def test_resolve_blueprint_ref_macro_only_uses_category_name(self, db_session):
        brand, cat, _ = self._setup_catalog(db_session, "BrandMacroResolve")
        cat.description = "Descrizione lunga della macro categoria Borse"
        db_session.commit()

        bp_db = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="MACRO_ONLY_01",
            article_name="Borsa Macro",
            description="Borsa",
            extended_description="Borsa estesa",
            tags=["borsa"],
            materials=["pelle"],
        )
        db_session.add(bp_db)
        db_session.commit()

        staging_data = {"blueprints": [], "items": []}
        from src.services.staging_revision_service import _resolve_blueprint_ref
        resolved_id = _resolve_blueprint_ref(str(bp_db.id), {}, staging_data, db_session, 0, "test")

        assert resolved_id == str(bp_db.id)
        staged_bp = staging_data["blueprints"][0]
        assert staged_bp["category"] == {"id": str(cat.id), "description": cat.name}
        assert staged_bp["sub_category"] is None

    def test_enrich_reconciliations_with_photos_populates_db_and_incoming_photos(self, db_session):
        brand, cat, batch = self._setup_catalog(db_session, "BrandPhotoEnrich")
        bp_db = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="MD20_PHOTO",
            article_name="Mandarina Duck MD20 Photo",
            description="Desc",
            extended_description="ExtDesc",
            tags=[],
        )
        db_session.add(bp_db)
        db_session.commit()

        from src.repositories.photo_repo import photo_repo
        photo = photo_repo.create_photo(db_session, str(bp_db.id), "nero", b"fake-jpeg-data")
        assert photo is not None

        from src.services.data_ingestion_service import _enrich_reconciliations_with_photos
        reconciliations = [
            {
                "reconciliation_id": "rec-photo-test",
                "matched_db_blueprints": [
                    {
                        "id": str(bp_db.id),
                        "article_name": "Mandarina Duck MD20 Photo",
                        "variants": [{"supplier_code": "MD20_PHOTO", "colors": ["nero"]}],
                    }
                ],
                "incoming_items": [{"item_id": "item-1", "vendor_code": "MD20_PHOTO_RED"}],
            }
        ]

        enriched = _enrich_reconciliations_with_photos(db_session, reconciliations)
        matched_bp = enriched[0]["matched_db_blueprints"][0]
        assert matched_bp["photo_url"] == f"/api/v1/ingestion/photos/{photo.id}"
        assert matched_bp["variants"][0]["photo_url"] == f"/api/v1/ingestion/photos/{photo.id}"


class TestOracleV3ScenariosAndHITL:
    def test_disambiguation_confirm_chains_mask_update_when_retroactive(self, db_session):
        staging_data = {
            "job_id": "job-hitl-1",
            "brand_id": "brand-1",
            "items": [
                {
                    "item_id": "item-new-1",
                    "vendor_code": "P10QMT71803",
                    "normalized_vendor_code": "P10QMT71803",
                    "article_blueprint_id": "cl-temp-1",
                    "colors": ["sin"],
                }
            ],
            "blueprints": [
                {
                    "id": "cl-temp-1",
                    "is_new": True,
                    "article_name": "Zaino MD20",
                },
                {
                    "id": "bp-db-target",
                    "is_new": False,
                    "article_name": "Mandarina Duck MD20 Zaino",
                    "normalized_vendor_code": "P10QMT7109K",
                    "variants": [{"supplier_code": "P10QMT7109K", "colors": ["taupe"]}],
                }
            ],
            "heuristic_reconciliations": [
                {
                    "reconciliation_id": "rec-disam-1",
                    "kind": "DISAMBIGUATION",
                    "status": "PENDING_USER_CONFIRMATION",
                    "requires_confirmation": True,
                    "staging_blueprint_ids": ["cl-temp-1"],
                    "incoming_items": [{"item_id": "item-new-1", "vendor_code": "P10QMT71803"}],
                    "matched_db_blueprints": [{"id": "bp-db-target", "article_name": "Mandarina Duck MD20 Zaino"}],
                    "affected_db_blueprints": [{"id": "bp-db-target", "new_normalized_vendor_code": "P10QMT71###"}],
                    "merge_target_blueprint_id": "bp-db-target",
                    "rule_update": {"type": "FIXED", "length": 11, "start": 8, "end": 11, "signature": "AAAAAAAA999"},
                    "proposed_heuristic_update": {"new_mask_preview": "P10QMT71###"},
                }
            ],
        }

        job_id = "job-hitl-1"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(db_session, job_id=job_id, status=JobStatus.COMPLETED.value, data=staging_data)

        # Step 1: Utente conferma la DISAMBIGUATION ("Sì, stesso modello")
        op1 = RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id="rec-disam-1")
        updated_1 = revise_staging_data(db_session, job_id, [op1])

        # L'articolo è stato unito al blueprint target DB
        assert updated_1["items"][0]["article_blueprint_id"] == "bp-db-target"
        # Il record DISAMBIGUATION originale è ACCEPTED
        assert updated_1["heuristic_reconciliations"][0]["status"] == "ACCEPTED"
        # È stato creato il secondo record di MASK_UPDATE con origin="DISAMBIGUATION" in attesa (seconda conferma HITL)
        assert len(updated_1["heuristic_reconciliations"]) == 2
        chained = updated_1["heuristic_reconciliations"][1]
        assert chained["kind"] == "MASK_UPDATE"
        assert chained["origin"] == "DISAMBIGUATION"
        assert chained["status"] == "PENDING_USER_CONFIRMATION"
        assert chained["requires_confirmation"] is True

        # Step 2 (S11): Utente rifiuta l'allargamento retroattivo della maschera
        chained_id = chained["reconciliation_id"]
        op2 = RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id=chained_id)
        updated_2 = revise_staging_data(db_session, job_id, [op2])

        # Principio S11: l'unione resta valida!
        assert updated_2["items"][0]["article_blueprint_id"] == "bp-db-target"
        assert updated_2["heuristic_reconciliations"][1]["status"] == "REJECTED"
        assert updated_2["heuristic_reconciliations"][1]["rule_update"] is None
        assert updated_2["heuristic_reconciliations"][1]["negative_pairs"] == []

    def test_disambiguation_rejected_stores_negative_constraints(self, db_session):
        staging_data = {
            "job_id": "job-hitl-2",
            "brand_id": "brand-1",
            "items": [
                {
                    "item_id": "item-new-1",
                    "vendor_code": "P10QMT71803",
                    "normalized_vendor_code": "P10QMT71803",
                    "article_blueprint_id": "cl-temp-1",
                }
            ],
            "blueprints": [
                {"id": "cl-temp-1", "is_new": True, "article_name": "Zaino MD20"},
                {"id": "bp-db-target", "is_new": False, "article_name": "Mandarina Duck MD20 Zaino"}
            ],
            "heuristic_reconciliations": [
                {
                    "reconciliation_id": "rec-disam-2",
                    "kind": "DISAMBIGUATION",
                    "status": "PENDING_USER_CONFIRMATION",
                    "requires_confirmation": True,
                    "staging_blueprint_ids": ["cl-temp-1"],
                    "incoming_items": [{"item_id": "item-new-1", "vendor_code": "P10QMT71803"}],
                    "matched_db_blueprints": [{
                        "id": "bp-db-target",
                        "article_name": "Mandarina Duck MD20 Zaino",
                        "variants": [{"supplier_code": "P10QMT7109K"}],
                    }],
                    "merge_target_blueprint_id": "bp-db-target",
                }
            ],
        }

        job_id = "job-hitl-2"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(db_session, job_id=job_id, status=JobStatus.COMPLETED.value, data=staging_data)

        # Utente rifiuta la DISAMBIGUATION ("No, sono modelli diversi")
        op = RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id="rec-disam-2")
        updated = revise_staging_data(db_session, job_id, [op])

        rec = updated["heuristic_reconciliations"][0]
        assert rec["status"] == "REJECTED"
        # I modelli restano separati
        assert updated["items"][0]["article_blueprint_id"] == "cl-temp-1"
        # Viene registrato il vincolo negativo (decisione umana)
        assert ["P10QMT7109K", "P10QMT71803"] in rec["negative_pairs"]

    def test_clean_reasoning_substitutes_article_codes(self):
        from src.agents.article_blueprints_agent.nodes.model_equivalence_oracle import _clean_reasoning
        raw = "L'Articolo X è uno zaino mentre l'Articolo Y è una borsa. La tipologia dell'Articolo X differisce dall'Articolo Y."
        cleaned = _clean_reasoning(raw, "P10QMT7109K", "P10QMT71803")
        assert "Articolo X" not in cleaned
        assert "Articolo Y" not in cleaned
        assert "P10QMT7109K" in cleaned
        assert "P10QMT71803" in cleaned

    def test_clean_reasoning_handles_bare_x_and_y_with_prepositions(self):
        from src.agents.article_blueprints_agent.nodes.model_equivalence_oracle import _clean_reasoning
        # Caso reale riscontrato nel log
        raw = (
            "Entrambi gli articoli sono borse a tracolla in pelle martellata. "
            "La differenza tra 'design compatto' e 'struttura a tripla pochette' non costituisce un conflitto, "
            "poiché la descrizione di X è generica e quella di Y specifica l'organizzazione interna, risultando compatibili."
        )
        cleaned = _clean_reasoning(raw, "P10FZT1209K", "P10FZT1123")
        assert "di X" not in cleaned
        assert "di Y" not in cleaned
        assert "dell'articolo P10FZT1209K" in cleaned
        assert "dell'articolo P10FZT1123" in cleaned

        # Caso con X a inizio frase e preposizioni in/su/per
        raw2 = "X presenta una tracolla regolabile, mentre in Y non è specificata. Il materiale di X corrisponde a quello di Y."
        cleaned2 = _clean_reasoning(raw2, "P10FZT1209K", "P10FZT1123")
        assert cleaned2.startswith("L'articolo P10FZT1209K")
        assert "nell'articolo P10FZT1123" in cleaned2
        assert "dell'articolo P10FZT1209K" in cleaned2
        assert "dell'articolo P10FZT1123" in cleaned2

    def test_enrich_reconciliations_populates_raw_vendor_code(self, db_session):
        from datetime import date
        from src.services.data_ingestion_service import _enrich_reconciliations_with_photos
        from src.agents.article_blueprints_agent.nodes.oracle_and_induction_node import _db_bp_view
        from src.models.pim import Brand, ArticleBlueprint
        from src.models.wms import Supplier, Batch, Article

        # Creazione blueprint e articolo con raw vendor code
        brand = Brand(name="Test Brand Raw")
        db_session.add(brand)
        db_session.flush()

        supplier = Supplier(company_name="Test Supplier Raw")
        db_session.add(supplier)
        db_session.flush()

        batch = Batch(
            supplier_id=supplier.id,
            delivery_note_number="DDT-RAW-001",
            document_date=date.today(),
        )
        db_session.add(batch)
        db_session.flush()

        bp = ArticleBlueprint(
            brand_id=brand.id,
            article_name="Tracolla Tritty",
            normalized_vendor_code="P10FZT12",  # mascherato
            description="Borsa",
            extended_description="Borsa tracolla",
            tags=["tracolla"],
            materials=["pelle"],
        )
        db_session.add(bp)
        db_session.flush()

        art = Article(
            article_blueprint_id=bp.id,
            batch_id=batch.id,
            supplier_code="P10FZT1209K",  # raw vendor code
            ean="8033748492012",
        )
        db_session.add(art)
        db_session.commit()

        # Verifica _db_bp_view
        bp_dict = {
            "id": str(bp.id),
            "article_name": bp.article_name,
            "normalized_vendor_code": bp.normalized_vendor_code,
            "variants": [{"supplier_code": "P10FZT1209K", "colors": ["nero"]}],
        }
        view = _db_bp_view(bp_dict)
        assert view["raw_vendor_code"] == "P10FZT1209K"

        # Verifica _enrich_reconciliations_with_photos
        recs = [
            {
                "reconciliation_id": "rec-1",
                "matched_db_blueprints": [
                    {
                        "id": str(bp.id),
                        "article_name": bp.article_name,
                        "normalized_vendor_code": "P10FZT12",
                        # variants vuote per testare query fallback su DB
                    }
                ],
            }
        ]
        enriched = _enrich_reconciliations_with_photos(db_session, recs)
        assert enriched[0]["matched_db_blueprints"][0]["raw_vendor_code"] == "P10FZT1209K"

    def test_mask_update_reconciliation_carries_oracle_metadata(self, db_session):
        from src.agents.article_blueprints_agent.nodes.oracle_and_induction_node import oracle_and_induction_node
        from src.agents.article_blueprints_agent.state import BlueprintsGraphState

        cohort = [
            {
                "id": "bp-db-1",
                "article_name": "Zaino MD20",
                "normalized_vendor_code": "P10QMT7109K",
                "variants": [{"supplier_code": "P10QMT7109K", "colors": ["nero"]}],
            }
        ]
        state = BlueprintsGraphState(
            brand_id="brand-md",
            brand_name="Mandarina Duck",
            brand_cohort=cohort,
            brand_heuristic={
                "mode": "COLOR_MASKED",
                "rules": [{"type": "FIXED", "length": 11, "masked_positions": [8, 9, 10], "signature": "xxxxxxxxxxx"}],
                "negative_constraints": [],
            },
            new_blueprints=[
                {
                    "id": "cl-new",
                    "is_new": True,
                    "article_name": "Zaino MD20",
                    "description": "Zaino MD20 Mandarina Duck",
                    "cluster_items": [{"item_id": "it-new", "vendor_code": "P10QMT71803", "colors": ["sin"], "quantity": 1}],
                }
            ],
        )
        res = asyncio.run(oracle_and_induction_node(state))
        recs = res.get("heuristic_reconciliations", [])
        assert len(recs) >= 1
        rec = recs[0]
        assert rec["kind"] in ("MASK_UPDATE", "DISAMBIGUATION")
        assert rec.get("oracle") is not None
        assert "dimensions" in rec["oracle"]
        assert "final_score" in rec["oracle"]

    def test_matched_db_blueprints_orders_target_cand_first(self, monkeypatch):
        """Verifica che quando la coorte ha più blueprint e una maschera tocca entrambi,
        il candidato target dell'Oracolo (cand) compaia sempre come primo elemento in matched_db_blueprints."""
        from src.agents.article_blueprints_agent.nodes.oracle_and_induction_node import oracle_and_induction_node
        from src.agents.article_blueprints_agent.state import BlueprintsGraphState

        async def _mock_eval(client, a, b):
            # Se il candidato è bp-2 (zaino) ritorna SAME_MODEL, se è bp-1 (borsa) ritorna DIFFERENT_MODEL
            cand_code = b.get("variants", [{}])[0].get("supplier_code", "")
            if cand_code == "P10QMT7109K":
                return OracleVerdictOutput(
                    verdict=SAME_MODEL,
                    color_relation="DIFFERENT_COLOR",
                    reasoning="Entrambi zaini",
                    final_score=104.0,
                    dimensions={},
                )
            return OracleVerdictOutput(
                verdict=DIFFERENT_MODEL,
                color_relation="UNKNOWN",
                reasoning="Borsa vs zaino",
                final_score=-10.0,
                dimensions={},
            )

        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.evaluate_pair",
            _mock_eval,
        )

        cohort = [
            {
                "id": "bp-db-1",
                "article_name": "Shoulder Bag",
                "normalized_vendor_code": "P10QMT56651",
                "variants": [{"supplier_code": "P10QMT56651", "colors": ["nero"]}],
            },
            {
                "id": "bp-db-2",
                "article_name": "Zaino porta pc",
                "normalized_vendor_code": "P10QMT7109K",
                "variants": [{"supplier_code": "P10QMT7109K", "colors": ["nero"]}],
            },
        ]
        state = BlueprintsGraphState(
            brand_id="brand-md",
            brand_name="Mandarina Duck",
            brand_cohort=cohort,
            brand_heuristic={"mode": "COLOR_MASKED", "rules": [], "negative_constraints": []},
            new_blueprints=[
                {
                    "id": "cl-new-zaino",
                    "is_new": True,
                    "article_name": "Zaino",
                    "description": "Zaino Mandarina Duck",
                    "cluster_items": [{"item_id": "it-new-1", "vendor_code": "P10QMT71803", "colors": ["rosso"], "quantity": 1}],
                }
            ],
        )

        res = asyncio.run(oracle_and_induction_node(state))
        recs = res.get("heuristic_reconciliations", [])
        assert len(recs) == 1
        rec = recs[0]
        assert rec["merge_target_blueprint_id"] == "bp-db-2"
        # Il primo elemento di matched_db_blueprints DEVE essere bp-db-2 (il target), non bp-db-1
        assert len(rec["matched_db_blueprints"]) >= 1
        assert rec["matched_db_blueprints"][0]["id"] == "bp-db-2"

    def test_rejection_negative_pairs_restricted_to_merge_target(self):
        """Verifica che rifiutando una riconciliazione con merge_target_blueprint_id,
        il vincolo negativo sia registrato solo con il blueprint target e non con altri blueprint a magazzino."""
        from src.services.staging_revision_service import _record_negative_constraints_on_rejection

        rec = {
            "reconciliation_id": "rec-1",
            "merge_target_blueprint_id": "bp-target",
            "incoming_items": [{"vendor_code": "P10QMT71803"}],
            "matched_db_blueprints": [
                {
                    "id": "bp-target",
                    "article_name": "Zaino porta pc",
                    "variants": [{"supplier_code": "P10QMT7109K"}],
                },
                {
                    "id": "bp-unrelated-shoulder-bag",
                    "article_name": "Shoulder Bag",
                    "variants": [{"supplier_code": "P10QMT56651"}],
                },
            ],
            "negative_pairs": [],
        }

        _record_negative_constraints_on_rejection(rec)
        # La coppia negativa deve coinvolgere SOLO P10QMT71803 e P10QMT7109K (il target)
        assert rec["negative_pairs"] == [["P10QMT7109K", "P10QMT71803"]]
        # P10QMT56651 (la borsa) NON deve comparire nei vincoli negativi
        for pair in rec["negative_pairs"]:
            assert "P10QMT56651" not in pair

    def _setup_catalog(self, db_session, brand_name="GuessHITL"):
        brand = Brand(name=brand_name)
        cat = Category(name="Borse", description="Borse")
        reason = db_session.query(MovementReason).filter_by(code="CARICO_DDT").first()
        if not reason:
            reason = MovementReason(code="CARICO_DDT", sign=1)
            db_session.add(reason)
        sup = Supplier(company_name=f"Sup-{brand_name}")
        db_session.add_all([brand, cat, sup])
        db_session.commit()
        brand.categories.append(cat)
        batch = Batch(supplier_id=sup.id, delivery_note_number="DDT-1", document_date=date.today())
        db_session.add(batch)
        db_session.commit()
        return brand, cat, batch

    def test_mask_invalidation_replaces_previous_rule_without_union(self):
        """Verifica che l'induzione di una nuova maschera posizionale NON faccia l'unione insiemistica
        con la regola precedente (niente trascinamento di posizioni spurie come [7, 8] | [8, 9, 10])."""
        old_rule = {
            "type": "FIXED",
            "length": 11,
            "masked_positions": [7, 8],
            "signature": vcn.compute_invariant_signature("P10FZT12001"),
        }
        res = vcn.induce_positional_mask(
            ["P10QMT7109K", "P10QMT71803"],
            existing_rule=old_rule,
            negative_pairs=[],
        )
        assert res["status"] == vcn.OK
        new_rule = res["rule"]
        # Deve contenere SOLO [8, 9, 10] e NON la posizione 7 della regola precedente
        assert new_rule["masked_positions"] == [8, 9, 10]

        merged_rules = vcn.merge_rule([old_rule], new_rule)
        assert len(merged_rules) == 1
        assert merged_rules[0]["masked_positions"] == [8, 9, 10]

        # P10QMT7109K (Zaino) e P10QMT72A46 (Camera Bag) rimangono distinti dopo la maschera!
        assert vcn.apply_rules("P10QMT7109K", merged_rules) == "P10QMT71###"
        assert vcn.apply_rules("P10QMT72A46", merged_rules) == "P10QMT72###"

    def test_retroactive_split_requires_hitl_and_executes_when_accepted(self, db_session):
        """Simula lo scenario Mandarina Duck (Job 1-8):
        - BP1 ('Mellow Leather Crossover') contiene erroneamente P10FZT12001 e P10FZT13B01 per via della vecchia maschera [7, 8].
        - BP2 ('MD20 Zaino porta pc') contiene P10QMT7109K.
        - Arriva P10QMT71803 che induce la nuova maschera [8, 9, 10] su BP2.
        - Alla conferma della nuova maschera viene generata una card HITL RETROACTIVE_SPLIT per BP1.
        - Finché la card RETROACTIVE_SPLIT è pendente, confirm_and_persist_staging restituisce 409.
        - Dopo l'approvazione utente dello split, BP1 viene diviso in due blueprint distinti e P10QMT72A46 non fa più short-circuit errato."""
        brand, cat, batch = self._setup_catalog(db_session, "MandarinaDuckSplitAccept")

        old_rule = {
            "type": "FIXED",
            "length": 11,
            "masked_positions": [7, 8],
            "signature": vcn.compute_invariant_signature("P10FZT12001"),
        }
        heuristic_repo.create_heuristic(
            db_session,
            brand_id=str(brand.id),
            pattern=vcn.rule_to_regex(old_rule),
            heuristic_mode=HeuristicMode.COLOR_MASKED,
            heuristic_confirmed=True,
            heuristic_metadata={"rules": [old_rule], "negative_constraints": []},
        )

        # BP1: contiene 2 articoli con 8° carattere diverso ('2' vs '3') fusi dalla vecchia maschera [7, 8]
        bp_mellow = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="P10FZT1##01",
            article_name="Mellow Leather Crossover",
            description="Borsa a tracolla Mellow",
            extended_description="Borsa a tracolla in pelle martellata",
            tags=["borsa", "mellow"],
            materials=["pelle"],
        )
        # BP2: Zaino MD20
        bp_zaino = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="P10QMT7109K",
            article_name="MD20 Zaino porta pc",
            description="Zaino porta pc MD20",
            extended_description="Zaino in tessuto tecnico",
            tags=["zaino", "md20"],
            materials=["poliestere"],
        )
        db_session.add_all([bp_mellow, bp_zaino])
        db_session.commit()

        art_mellow_12 = Article(
            article_blueprint_id=bp_mellow.id,
            batch_id=batch.id,
            supplier_code="P10FZT12001",
            colors=["black"],
        )
        art_mellow_13 = Article(
            article_blueprint_id=bp_mellow.id,
            batch_id=batch.id,
            supplier_code="P10FZT13B01",
            colors=["espresso"],
        )
        art_zaino_1 = Article(
            article_blueprint_id=bp_zaino.id,
            batch_id=batch.id,
            supplier_code="P10QMT7109K",
            colors=["taupe"],
        )
        db_session.add_all([art_mellow_12, art_mellow_13, art_zaino_1])
        db_session.commit()

        new_rule = {
            "type": "FIXED",
            "length": 11,
            "masked_positions": [8, 9, 10],
            "signature": vcn.compute_invariant_signature("P10QMT7109K"),
        }
        rec_mask = {
            "reconciliation_id": "rec-mask-md20",
            "kind": "MASK_UPDATE",
            "status": "PENDING_USER_CONFIRMATION",
            "requires_confirmation": True,
            "staging_blueprint_ids": ["staged-zaino-sin"],
            "merge_target_blueprint_id": str(bp_zaino.id),
            "incoming_items": [{
                "item_id": "it-zaino-sin",
                "vendor_code": "P10QMT71803",
                "article_name": "MD20 Zaino porta pc",
                "colors": ["sin"],
            }],
            "matched_db_blueprints": [{
                "id": str(bp_zaino.id),
                "article_name": "MD20 Zaino porta pc",
                "normalized_vendor_code": "P10QMT7109K",
                "variants": [{"supplier_code": "P10QMT7109K", "colors": ["taupe"]}],
            }],
            "rule_update": new_rule,
            "proposed_heuristic_update": {
                "new_mask_preview": "P10QMT71###",
                "explanation": "Posizioni 9-11 identificano il colore.",
            },
            "negative_pairs": [],
        }

        job_id = "job-md-retro-split-accept"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "it-zaino-sin",
                    "vendor_code": "P10QMT71803",
                    "normalized_vendor_code": "P10QMT71803",
                    "barcode": "8059999000001",
                    "quantity": 1,
                    "colors": ["sin"],
                    "article_blueprint_id": "staged-zaino-sin",
                }],
                "blueprints": [{
                    "id": "staged-zaino-sin",
                    "is_new": True,
                    "article_name": "MD20 Zaino porta pc",
                    "description": "Zaino porta pc MD20",
                    "extended_description": "Zaino in tessuto tecnico",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["zaino"],
                    "materials": ["poliestere"],
                    "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [rec_mask],
                "warnings": [],
                "job_id": job_id,
                "brand_id": str(brand.id),
            },
        )

        # Passo 1: L'utente conferma la riconciliazione di P10QMT71803 con BP2
        updated_data = revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id="rec-mask-md20")],
        )
        recs_after_step1 = updated_data["heuristic_reconciliations"]
        # Deve essere stata generata la card HITL di RETROACTIVE_SPLIT per bp_mellow!
        split_recs = [r for r in recs_after_step1 if r.get("kind") == "RETROACTIVE_SPLIT"]
        assert len(split_recs) == 1
        split_rec = split_recs[0]
        assert split_rec["status"] == "PENDING_USER_CONFIRMATION"
        assert split_rec["requires_confirmation"] is True
        assert split_rec["split_source_blueprint_id"] == str(bp_mellow.id)
        assert split_rec["split_normalized_code"] == "P10FZT13###"

        # Finché la card RETROACTIVE_SPLIT non viene decisa dall'utente, la conferma finale è bloccata (409)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))
        assert exc_info.value.status_code == 409

        # Passo 2: L'utente approva anche la card RETROACTIVE_SPLIT
        updated_data_2 = revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id=split_rec["reconciliation_id"])],
        )
        split_rec_after = [r for r in updated_data_2["heuristic_reconciliations"] if r.get("kind") == "RETROACTIVE_SPLIT"][0]
        assert split_rec_after["status"] == "ACCEPTED"

        # Passo 3: Conferma e persistenza finale
        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        # Verifica stato DB:
        # 1) Ora devono esistere 3 blueprint per il brand: P10FZT12###, P10FZT13### e P10QMT71###
        all_bps = db_session.query(ArticleBlueprint).filter_by(brand_id=brand.id).all()
        norm_map = {bp.normalized_vendor_code: bp for bp in all_bps}
        assert set(norm_map.keys()) == {"P10FZT12###", "P10FZT13###", "P10QMT71###"}

        bp_12 = norm_map["P10FZT12###"]
        bp_13 = norm_map["P10FZT13###"]
        bp_71 = norm_map["P10QMT71###"]
        assert {a.supplier_code for a in bp_12.articles} == {"P10FZT12001"}
        assert {a.supplier_code for a in bp_13.articles} == {"P10FZT13B01"}
        assert {a.supplier_code for a in bp_71.articles} == {"P10QMT7109K", "P10QMT71803"}

        # 2) Verifica che l'importazione successiva di P10QMT72A46 (Camera Bag) NON faccia short-circuit su P10QMT71###!
        active_h = heuristic_repo.get_active_heuristic(db_session, str(brand.id))
        r_items, ur_items, _, _, _ = _resolve_items_with_photos(
            db_session,
            str(brand.id),
            [{"item_id": "it-cam", "vendor_code": "P10QMT72A46", "colors": ["scarab"], "quantity": 1}],
            [active_h],
        )
        assert len(r_items) == 0
        assert len(ur_items) == 1
        assert ur_items[0]["normalized_vendor_code"] == "P10QMT72###"

    def test_retroactive_split_rejected_leaves_historical_blueprint_intact(self, db_session):
        """Verifica che se l'utente RIFIUTA lo split retroattivo di un blueprint storico,
        quel blueprint storico rimane intatto con entrambi i suoi articoli, mentre la nuova
        maschera viene comunque applicata al brand e al blueprint confermato."""
        brand, cat, batch = self._setup_catalog(db_session, "MandarinaDuckSplitReject")

        old_rule = {
            "type": "FIXED",
            "length": 11,
            "masked_positions": [7, 8],
            "signature": vcn.compute_invariant_signature("P10FZT12001"),
        }
        heuristic_repo.create_heuristic(
            db_session,
            brand_id=str(brand.id),
            pattern=vcn.rule_to_regex(old_rule),
            heuristic_mode=HeuristicMode.COLOR_MASKED,
            heuristic_confirmed=True,
            heuristic_metadata={"rules": [old_rule], "negative_constraints": []},
        )

        bp_mellow = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="P10FZT1##01",
            article_name="Mellow Leather Crossover",
            description="Borsa a tracolla Mellow",
            extended_description="Borsa a tracolla in pelle",
            tags=["borsa"],
            materials=["pelle"],
        )
        bp_zaino = ArticleBlueprint(
            brand_id=brand.id,
            category_id=cat.id,
            normalized_vendor_code="P10QMT7109K",
            article_name="MD20 Zaino porta pc",
            description="Zaino porta pc MD20",
            extended_description="Zaino tecnico",
            tags=["zaino"],
            materials=["poliestere"],
        )
        db_session.add_all([bp_mellow, bp_zaino])
        db_session.commit()

        db_session.add_all([
            Article(article_blueprint_id=bp_mellow.id, batch_id=batch.id, supplier_code="P10FZT12001", colors=["black"]),
            Article(article_blueprint_id=bp_mellow.id, batch_id=batch.id, supplier_code="P10FZT13B01", colors=["espresso"]),
            Article(article_blueprint_id=bp_zaino.id, batch_id=batch.id, supplier_code="P10QMT7109K", colors=["taupe"]),
        ])
        db_session.commit()

        new_rule = {
            "type": "FIXED",
            "length": 11,
            "masked_positions": [8, 9, 10],
            "signature": vcn.compute_invariant_signature("P10QMT7109K"),
        }
        rec_mask = {
            "reconciliation_id": "rec-mask-md20-rej",
            "kind": "MASK_UPDATE",
            "status": "PENDING_USER_CONFIRMATION",
            "requires_confirmation": True,
            "staging_blueprint_ids": ["staged-zaino-sin-2"],
            "merge_target_blueprint_id": str(bp_zaino.id),
            "incoming_items": [{
                "item_id": "it-zaino-sin-2",
                "vendor_code": "P10QMT71803",
                "article_name": "MD20 Zaino porta pc",
                "colors": ["sin"],
            }],
            "matched_db_blueprints": [{
                "id": str(bp_zaino.id),
                "article_name": "MD20 Zaino porta pc",
                "normalized_vendor_code": "P10QMT7109K",
                "variants": [{"supplier_code": "P10QMT7109K", "colors": ["taupe"]}],
            }],
            "rule_update": new_rule,
            "proposed_heuristic_update": {"new_mask_preview": "P10QMT71###"},
            "negative_pairs": [],
        }

        job_id = "job-md-retro-split-reject"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "it-zaino-sin-2",
                    "vendor_code": "P10QMT71803",
                    "normalized_vendor_code": "P10QMT71803",
                    "barcode": "8059999000002",
                    "quantity": 1,
                    "colors": ["sin"],
                    "article_blueprint_id": "staged-zaino-sin-2",
                }],
                "blueprints": [{
                    "id": "staged-zaino-sin-2",
                    "is_new": True,
                    "article_name": "MD20 Zaino porta pc",
                    "description": "Zaino porta pc MD20",
                    "extended_description": "Zaino tecnico",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["zaino"],
                    "materials": ["poliestere"],
                    "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [rec_mask],
                "warnings": [],
                "job_id": job_id,
                "brand_id": str(brand.id),
            },
        )

        # L'utente conferma la maschera ma RIFIUTA lo split retroattivo di bp_mellow
        updated_1 = revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id="rec-mask-md20-rej")],
        )
        split_rec = [r for r in updated_1["heuristic_reconciliations"] if r.get("kind") == "RETROACTIVE_SPLIT"][0]

        revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id=split_rec["reconciliation_id"])],
        )

        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        all_bps = db_session.query(ArticleBlueprint).filter_by(brand_id=brand.id).all()
        assert len(all_bps) == 2
        db_session.refresh(bp_mellow)
        db_session.refresh(bp_zaino)
        assert bp_mellow.normalized_vendor_code == "P10FZT1##01"
        assert {a.supplier_code for a in bp_mellow.articles} == {"P10FZT12001", "P10FZT13B01"}
        assert bp_zaino.normalized_vendor_code == "P10QMT71###"
        assert {a.supplier_code for a in bp_zaino.articles} == {"P10QMT7109K", "P10QMT71803"}

    def test_retroactive_merge_hitl_accept_and_reject(self, db_session):
        """Verifica la generazione e l'esecuzione (sia in caso di approvazione che di rifiuto)
        delle card HITL RETROACTIVE_MERGE quando una nuova maschera fa collidere due blueprint storici."""
        # --- Caso A: Approvazione del RETROACTIVE_MERGE ---
        brand_a, cat_a, batch_a = self._setup_catalog(db_session, "BrandRetroMergeAccept")
        bp_target = ArticleBlueprint(
            brand_id=brand_a.id, category_id=cat_a.id, normalized_vendor_code="P10FZT12001",
            article_name="Mellow Crossover", description="Borsa", extended_description="Borsa", tags=["borsa"],
        )
        bp_hist_1 = ArticleBlueprint(
            brand_id=brand_a.id, category_id=cat_a.id, normalized_vendor_code="P10QMT7109K",
            article_name="Zaino MD20 Taupe", description="Zaino", extended_description="Zaino", tags=["zaino"],
        )
        bp_hist_2 = ArticleBlueprint(
            brand_id=brand_a.id, category_id=cat_a.id, normalized_vendor_code="P10QMT71999",
            article_name="Zaino MD20 Blue", description="Zaino", extended_description="Zaino", tags=["zaino"],
        )
        db_session.add_all([bp_target, bp_hist_1, bp_hist_2])
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp_target.id, batch_id=batch_a.id, supplier_code="P10FZT12001", colors=["black"]),
            Article(article_blueprint_id=bp_hist_1.id, batch_id=batch_a.id, supplier_code="P10QMT7109K", colors=["taupe"]),
            Article(article_blueprint_id=bp_hist_2.id, batch_id=batch_a.id, supplier_code="P10QMT71999", colors=["blue"]),
        ])
        db_session.commit()

        rule_8910 = {
            "type": "FIXED",
            "length": 11,
            "masked_positions": [8, 9, 10],
            "signature": vcn.compute_invariant_signature("P10FZT12001"),
        }
        rec_init = {
            "reconciliation_id": "rec-init-a",
            "kind": "MASK_UPDATE",
            "status": "PENDING_USER_CONFIRMATION",
            "requires_confirmation": True,
            "staging_blueprint_ids": ["staged-a"],
            "merge_target_blueprint_id": str(bp_target.id),
            "incoming_items": [{"item_id": "it-a", "vendor_code": "P10FZT12B01", "article_name": "Mellow Crossover", "colors": ["espresso"]}],
            "matched_db_blueprints": [{"id": str(bp_target.id), "article_name": "Mellow Crossover", "variants": [{"supplier_code": "P10FZT12001"}]}],
            "rule_update": rule_8910,
            "proposed_heuristic_update": {"new_mask_preview": "P10FZT12###"},
            "negative_pairs": [],
        }
        job_a = "job-retro-merge-accept"
        staging_repo.create_job(db_session, job_id=job_a, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_a,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "it-a", "vendor_code": "P10FZT12B01", "normalized_vendor_code": "P10FZT12B01",
                    "barcode": "8050000000011", "quantity": 1, "colors": ["espresso"], "article_blueprint_id": "staged-a",
                }],
                "blueprints": [{
                    "id": "staged-a", "is_new": True, "article_name": "Mellow Crossover", "description": "Borsa",
                    "extended_description": "Borsa", "category": {"id": str(cat_a.id), "description": cat_a.name},
                    "sub_category": None, "tags": ["borsa"], "materials": ["pelle"], "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [rec_init],
                "warnings": [],
                "job_id": job_a,
                "brand_id": str(brand_a.id),
            },
        )

        upd_a = revise_staging_data(
            db_session, job_a,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id="rec-init-a")],
        )
        merge_recs = [r for r in upd_a["heuristic_reconciliations"] if r.get("kind") == "RETROACTIVE_MERGE"]
        assert len(merge_recs) == 1
        merge_rec = merge_recs[0]
        assert merge_rec["status"] == "PENDING_USER_CONFIRMATION"

        # Approva il merge retroattivo
        revise_staging_data(
            db_session, job_a,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id=merge_rec["reconciliation_id"])],
        )
        asyncio.run(confirm_and_persist_staging(db_session, job_a, BackgroundTasks()))

        bps_a = db_session.query(ArticleBlueprint).filter_by(brand_id=brand_a.id).all()
        assert len(bps_a) == 2
        norm_map_a = {bp.normalized_vendor_code: bp for bp in bps_a}
        assert set(norm_map_a.keys()) == {"P10FZT12###", "P10QMT71###"}
        assert {a.supplier_code for a in norm_map_a["P10QMT71###"].articles} == {"P10QMT7109K", "P10QMT71999"}

        # --- Caso B: Rifiuto del RETROACTIVE_MERGE ---
        import copy
        brand_b, cat_b, batch_b = self._setup_catalog(db_session, "BrandRetroMergeReject")
        bp_target_b = ArticleBlueprint(
            brand_id=brand_b.id, category_id=cat_b.id, normalized_vendor_code="P10FZT12001",
            article_name="Mellow Crossover", description="Borsa", extended_description="Borsa", tags=["borsa"],
        )
        bp_hist_b1 = ArticleBlueprint(
            brand_id=brand_b.id, category_id=cat_b.id, normalized_vendor_code="P10QMT7109K",
            article_name="Zaino MD20 Taupe", description="Zaino", extended_description="Zaino", tags=["zaino"],
        )
        bp_hist_b2 = ArticleBlueprint(
            brand_id=brand_b.id, category_id=cat_b.id, normalized_vendor_code="P10QMT71999",
            article_name="Borsa MD20 Special", description="Borsa", extended_description="Borsa", tags=["borsa"],
        )
        db_session.add_all([bp_target_b, bp_hist_b1, bp_hist_b2])
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp_target_b.id, batch_id=batch_b.id, supplier_code="P10FZT12001", colors=["black"]),
            Article(article_blueprint_id=bp_hist_b1.id, batch_id=batch_b.id, supplier_code="P10QMT7109K", colors=["taupe"]),
            Article(article_blueprint_id=bp_hist_b2.id, batch_id=batch_b.id, supplier_code="P10QMT71999", colors=["blue"]),
        ])
        db_session.commit()

        rec_init_b = copy.deepcopy(rec_init)
        rec_init_b["reconciliation_id"] = "rec-init-b"
        rec_init_b["merge_target_blueprint_id"] = str(bp_target_b.id)
        rec_init_b["matched_db_blueprints"][0]["id"] = str(bp_target_b.id)

        job_b = "job-retro-merge-reject"
        staging_repo.create_job(db_session, job_id=job_b, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_b,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "it-b", "vendor_code": "P10FZT12B01", "normalized_vendor_code": "P10FZT12B01",
                    "barcode": "8050000000022", "quantity": 1, "colors": ["espresso"], "article_blueprint_id": "staged-a",
                }],
                "blueprints": [{
                    "id": "staged-a", "is_new": True, "article_name": "Mellow Crossover", "description": "Borsa",
                    "extended_description": "Borsa", "category": {"id": str(cat_b.id), "description": cat_b.name},
                    "sub_category": None, "tags": ["borsa"], "materials": ["pelle"], "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [rec_init_b],
                "warnings": [],
                "job_id": job_b,
                "brand_id": str(brand_b.id),
            },
        )

        upd_b = revise_staging_data(
            db_session, job_b,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id="rec-init-b")],
        )
        merge_rec_b = [r for r in upd_b["heuristic_reconciliations"] if r.get("kind") == "RETROACTIVE_MERGE"][0]

        # Rifiuta il merge retroattivo
        revise_staging_data(
            db_session, job_b,
            [RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id=merge_rec_b["reconciliation_id"])],
        )
        asyncio.run(confirm_and_persist_staging(db_session, job_b, BackgroundTasks()))

        bps_b = db_session.query(ArticleBlueprint).filter_by(brand_id=brand_b.id).all()
        # Tutti e 3 i blueprint rimangono separati e unici!
        assert len(bps_b) == 3
        active_hb = heuristic_repo.get_active_heuristic(db_session, str(brand_b.id))
        negs_b = active_hb.heuristic_metadata.get("negative_constraints", [])
        assert ["P10QMT7109K", "P10QMT71999"] in negs_b or ["P10QMT71999", "P10QMT7109K"] in negs_b




