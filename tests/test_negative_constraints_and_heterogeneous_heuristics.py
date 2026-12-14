"""
Test per Problematica 1 (Parte 2):
  1) Normalizzazione canonica `@` e matching dei `negative_constraints`;
  2) `induce_positional_mask`: distinzione tra veto diretto sulla coppia in ingresso
     (`violates_input_pair=True`) e conflitto solo su altre coppie storiche (`violates_input_pair=False`,
     `candidate_rule` valorizzata, `rule=None`);
  3) `oracle_and_induction_node`: emissione di card HITL `MASK_UPDATE` (`requires_confirmation=True`,
     nessun auto-attach silente) quando il conflitto riguarda altri modelli vs degradazione a
     `DISAMBIGUATION` quando la coppia in ingresso è essa stessa nei vincoli negativi;
  4) `staging_revision_service`: generazione card HITL `RETROACTIVE_MERGE` anche per coppie storiche
     in `negative_constraints` (incluse varianti con `/` vs `@`), esclusione di coppie rifiutate nella
     stessa sessione e isolamento delle euristiche eterogenee (`COLOR_AGNOSTIC` o regole diverse);
  5) `data_ingestion_service.confirm_and_persist_staging`: pulizia selettiva dei vincoli negativi
     all'accettazione di `RETROACTIVE_MERGE`, registrazione con separatori `@` al rifiuto e
     salvaguardia di codici/`heuristic_id` di blueprint `COLOR_AGNOSTIC` o fuori regola in Fase 0/C.
"""
import asyncio
from datetime import date

from fastapi import BackgroundTasks

from src.agents.article_blueprints_agent.nodes.model_equivalence_oracle import (
    OracleVerdictOutput,
    SAME_MODEL,
)
from src.agents.article_blueprints_agent.nodes.oracle_and_induction_node import (
    oracle_and_induction_node,
)
from src.agents.article_blueprints_agent.state import BlueprintsGraphState
from src.models.pim import (
    ArticleBlueprint,
    Brand,
    BrandHeuristic,
    Category,
    HeuristicMode,
)
from src.models.staging import JobStatus, JobType
from src.models.wms import Article, Batch, MovementReason, Supplier
from src.repositories import staging_repo
from src.repositories.pim_repo import heuristic_repo
from src.schemas.data_ingestion import RevisionOperation
from src.services.data_ingestion_service import confirm_and_persist_staging
from src.services.staging_revision_service import revise_staging_data
from src.utils import vendor_code_normalizer as vcn


def _seed_catalog(db_session, brand_name: str):
    brand = Brand(name=brand_name)
    cat = Category(name=f"Cat-{brand_name}", description="Cat")
    sup = Supplier(company_name=f"Sup-{brand_name}")
    if not db_session.query(MovementReason).filter_by(code="INGESTION").first():
        db_session.add(MovementReason(code="INGESTION", sign=1))
    db_session.add_all([brand, cat, sup])
    db_session.commit()
    brand.categories.append(cat)
    batch = Batch(
        supplier_id=sup.id,
        delivery_note_number="DDT-NC-01",
        document_date=date.today(),
    )
    db_session.add(batch)
    db_session.commit()
    return brand, cat, batch


def _make_bp(brand, cat, norm: str, name: str, heuristic_id=None) -> ArticleBlueprint:
    return ArticleBlueprint(
        brand_id=brand.id,
        category_id=cat.id,
        heuristic_id=str(heuristic_id) if heuristic_id is not None else None,
        normalized_vendor_code=norm,
        skeleton_vendor_code=vcn.compute_skeleton_code(norm),
        article_name=name,
        description=name,
        extended_description=name,
        tags=["accessori"],
    )


# ---------------------------------------------------------------------------
# 1. Normalizer: normalizzazione coppie negative e candidate_rule
# ---------------------------------------------------------------------------

class TestNegativePairNormalizationAndInduction:
    def test_normalize_and_match_across_separators(self):
        assert vcn.normalize_negative_pair("ca2849b2/r", "ca2849b2-n") == [
            "CA2849B2@N",
            "CA2849B2@R",
        ]
        assert vcn.normalize_negative_pair("CA2849B2/N", "CA2849B2.N") is None
        assert vcn.pairs_match_negative(
            {"CA2849B2@N"},
            {"CA2849B2@R"},
            [["CA2849B2/N", "CA2849B2/R"]],
        ) is True
        assert vcn.pairs_match_negative(
            {"CA2849B2@N"},
            {"CA2849B2@MO"},
            [["CA2849B2/N", "CA2849B2/R"]],
        ) is False

    def test_induce_direct_input_violation_flags_violates_input_pair(self):
        res = vcn.induce_positional_mask(
            ["LINE12-001", "LINE45-001"],
            negative_pairs=[["LINE12/001", "LINE45-001"]],
        )
        assert res["status"] == vcn.NEGATIVE_CONSTRAINT_VIOLATION
        assert res["rule"] is None
        assert res["violates_input_pair"] is True
        assert res["candidate_rule"] is not None
        assert res["violated_pairs"] == [["LINE12/001", "LINE45-001"]]

    def test_induce_other_model_violation_compact_exposes_candidate_rule(self):
        # Calvin Klein: LV04D8102GCCI vs LV04D8102GUB1 non sono in negative_pairs,
        # ma esiste un vincolo storico su un altro modello compatto LV04D1246G*.
        res = vcn.induce_positional_mask(
            ["LV04D8102GCCI", "LV04D8102GUB1"],
            negative_pairs=[["LV04D1246G01D", "LV04D1246GBAX"]],
        )
        assert res["status"] == vcn.NEGATIVE_CONSTRAINT_VIOLATION
        assert res["rule"] is None
        assert res["violates_input_pair"] is False
        assert res["violated_pairs"] == [["LV04D1246G01D", "LV04D1246GBAX"]]
        cand = res["candidate_rule"]
        assert cand["type"] == "FIXED"
        assert cand["masked_positions"] == [10, 11, 12]
        assert vcn.apply_rule("LV04D8102GCCI", cand) == "LV04D8102G###"

    def test_induce_other_model_violation_delimited_with_slash_exposes_candidate_rule(self):
        # Piquadro: CA2849B2/N vs CA2849B2/R confligge solo con vincoli storici CA1814B2/N vs CA1814B2/MO.
        res = vcn.induce_positional_mask(
            ["CA2849B2/N", "CA2849B2/R"],
            negative_pairs=[["CA1814B2/N", "CA1814B2/MO"]],
        )
        assert res["status"] == vcn.NEGATIVE_CONSTRAINT_VIOLATION
        assert res["rule"] is None
        assert res["violates_input_pair"] is False
        assert res["violated_pairs"] == [["CA1814B2/N", "CA1814B2/MO"]]
        cand = res["candidate_rule"]
        assert cand["type"] == "DELIMITED"
        assert vcn.apply_rule("CA2849B2/MO", cand) == "CA2849B2@#"


# ---------------------------------------------------------------------------
# 2. Oracle Node: MASK_UPDATE HITL vs DISAMBIGUATION
# ---------------------------------------------------------------------------

class TestOracleNodeNegativeConstraintsHITL:
    def _mock_oracle(self, monkeypatch):
        async def _mock_eval(client, a, b):
            return OracleVerdictOutput(
                verdict=SAME_MODEL,
                color_relation="DIFFERENT_COLOR",
                reasoning="Stesso modello con colore diverso",
                final_score=108.0,
            )

        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.evaluate_pair",
            _mock_eval,
        )
        monkeypatch.setattr(
            "src.agents.article_blueprints_agent.nodes.oracle_and_induction_node.embed_entity",
            lambda e, c=None: asyncio.sleep(0, result=None),
        )

    def test_emits_mask_update_hitl_when_only_other_models_violated(self, monkeypatch):
        self._mock_oracle(monkeypatch)
        cohort = [{
            "id": "bp-ck-1",
            "article_name": "Graphic Logo Scarf",
            "normalized_vendor_code": "LV04D8102GCCI",
            "variants": [{"supplier_code": "LV04D8102GCCI", "colors": ["blu"]}],
        }]
        state = BlueprintsGraphState(
            brand_id="brand-ck",
            brand_name="Calvin Klein",
            brand_cohort=cohort,
            brand_heuristic={
                "mode": HeuristicMode.PENDING_COHORT,
                "rules": [],
                "negative_constraints": [["LV04D1246G01D", "LV04D1246GBAX"]],
            },
            new_blueprints=[{
                "id": "staged-ck-2",
                "is_new": True,
                "article_name": "Graphic Logo Scarf",
                "description": "Sciarpa con logo",
                "extended_description": "Sciarpa con logo Calvin Klein",
                "cluster_items": [{
                    "item_id": "it-ck-2",
                    "vendor_code": "LV04D8102GUB1",
                    "normalized_vendor_code": "LV04D8102GUB1",
                    "colors": ["nero"],
                    "quantity": 2,
                }],
            }],
        )

        out = asyncio.run(oracle_and_induction_node(state))
        recs = out["heuristic_reconciliations"]
        assert len(recs) == 1
        rec = recs[0]
        assert rec["kind"] == "MASK_UPDATE"
        assert rec["status"] == "PENDING_USER_CONFIRMATION"
        assert rec["requires_confirmation"] is True
        assert rec["rule_update"] is not None
        assert rec["rule_update"]["masked_positions"] == [10, 11, 12]
        assert rec["conflicting_negative_pairs"] == [["LV04D1246G01D", "LV04D1246GBAX"]]
        # Nessun auto-attach silente: il cluster resta separato fino a conferma utente
        assert any(bp["id"] == "staged-ck-2" for bp in out["new_blueprints"])

    def test_degrades_to_disambiguation_when_input_pair_is_negated(self, monkeypatch):
        self._mock_oracle(monkeypatch)
        cohort = [{
            "id": "bp-ck-1",
            "article_name": "Graphic Logo Scarf",
            "normalized_vendor_code": "LV04D8102GCCI",
            "variants": [{"supplier_code": "LV04D8102GCCI", "colors": ["blu"]}],
        }]
        state = BlueprintsGraphState(
            brand_id="brand-ck",
            brand_name="Calvin Klein",
            brand_cohort=cohort,
            brand_heuristic={
                "mode": HeuristicMode.PENDING_COHORT,
                "rules": [],
                "negative_constraints": [["LV04D8102GCCI", "LV04D8102GUB1"]],
            },
            new_blueprints=[{
                "id": "staged-ck-2",
                "is_new": True,
                "article_name": "Graphic Logo Scarf",
                "description": "Sciarpa con logo",
                "extended_description": "Sciarpa con logo Calvin Klein",
                "cluster_items": [{
                    "item_id": "it-ck-2",
                    "vendor_code": "LV04D8102GUB1",
                    "normalized_vendor_code": "LV04D8102GUB1",
                    "colors": ["nero"],
                    "quantity": 2,
                }],
            }],
        )

        out = asyncio.run(oracle_and_induction_node(state))
        recs = out["heuristic_reconciliations"]
        assert len(recs) == 1
        rec = recs[0]
        assert rec["kind"] == "DISAMBIGUATION"
        assert rec["requires_confirmation"] is True
        assert rec["rule_update"] is None


# ---------------------------------------------------------------------------
# 3. Retroactive HITL, heterogeneous isolation & persistence lifecycle
# ---------------------------------------------------------------------------

class TestRetroactiveReconciliationAndHeterogeneousIsolation:
    def test_retroactive_merge_re_evaluates_historical_negatives_and_ignores_unrelated_heuristics(self, db_session):
        brand, cat, batch = _seed_catalog(db_session, "BrandHeteroRetro")

        h_active = heuristic_repo.create_heuristic(
            db_session,
            brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.PENDING_COHORT,
            heuristic_confirmed=False,
            heuristic_metadata={
                "rules": [],
                # Coppia storica salvata con separatore '/' (bug secondario)
                "negative_constraints": [["CA1814B2/N", "CA1814B2/MO"]],
            },
        )
        h_agnostic = heuristic_repo.create_heuristic(
            db_session,
            brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_AGNOSTIC,
            heuristic_confirmed=True,
            heuristic_metadata={"rules": [], "negative_constraints": []},
        )
        h_other_rule = heuristic_repo.create_heuristic(
            db_session,
            brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_MASKED_COMPACT,
            heuristic_confirmed=True,
            heuristic_metadata={
                "rules": [{"type": "FIXED", "length": 11, "masked_positions": [8, 9, 10], "signature": "xxxxxxxxxxx"}],
                "negative_constraints": [],
            },
        )

        bp_target = _make_bp(brand, cat, "CA2849B2@N", "Cartella Target", heuristic_id=h_active.id)
        bp_neg_1 = _make_bp(brand, cat, "CA1814B2@N", "Borsello Nero", heuristic_id=h_active.id)
        bp_neg_2 = _make_bp(brand, cat, "CA1814B2@MO", "Borsello Mogano", heuristic_id=h_active.id)
        # Blueprint su euristica COLOR_AGNOSTIC isolata (anche se avesse separatore '/', non va toccato)
        bp_agnostic = _make_bp(brand, cat, "AGNOSTIC@A", "Portachiavi Agnostic", heuristic_id=h_agnostic.id)
        bp_agnostic_2 = _make_bp(brand, cat, "AGNOSTIC@B", "Portachiavi Agnostic 2", heuristic_id=h_agnostic.id)
        # Blueprint fuori regola rispetto alla regola DELIMITED confermata su active_h
        bp_other = _make_bp(brand, cat, "LEGACY55", "Modello Altro", heuristic_id=h_other_rule.id)

        db_session.add_all([bp_target, bp_neg_1, bp_neg_2, bp_agnostic, bp_agnostic_2, bp_other])
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp_target.id, batch_id=batch.id, supplier_code="CA2849B2/N", colors=["nero"]),
            Article(article_blueprint_id=bp_neg_1.id, batch_id=batch.id, supplier_code="CA1814B2/N", colors=["nero"]),
            Article(article_blueprint_id=bp_neg_2.id, batch_id=batch.id, supplier_code="CA1814B2/MO", colors=["mogano"]),
            Article(article_blueprint_id=bp_agnostic.id, batch_id=batch.id, supplier_code="AGNOSTIC/A", colors=["blu"]),
            Article(article_blueprint_id=bp_agnostic_2.id, batch_id=batch.id, supplier_code="AGNOSTIC/B", colors=["rosso"]),
            Article(article_blueprint_id=bp_other.id, batch_id=batch.id, supplier_code="LEGACY55", colors=["verde"]),
        ])
        db_session.commit()

        delim_rule = vcn.induce_positional_mask(["CA2849B2/N", "CA2849B2/R"])["rule"]
        job_id = "job-retro-neg-reval"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "it-p-2",
                    "vendor_code": "CA2849B2/R",
                    "normalized_vendor_code": "CA2849B2@R",
                    "barcode": "8024671999991",
                    "quantity": 1,
                    "colors": ["rosso"],
                    "article_blueprint_id": "staged-p2",
                }],
                "blueprints": [{
                    "id": "staged-p2",
                    "is_new": True,
                    "article_name": "Cartella Target",
                    "description": "Cartella",
                    "extended_description": "Cartella",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["cartella"],
                    "materials": ["pelle"],
                    "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [
                    {
                        "reconciliation_id": "rec-mask-p",
                        "kind": "MASK_UPDATE",
                        "status": "PENDING_USER_CONFIRMATION",
                        "requires_confirmation": True,
                        "staging_blueprint_ids": ["staged-p2"],
                        "merge_target_blueprint_id": str(bp_target.id),
                        "incoming_items": [{
                            "item_id": "it-p-2",
                            "vendor_code": "CA2849B2/R",
                            "article_name": "Cartella Target",
                            "colors": ["rosso"],
                        }],
                        "matched_db_blueprints": [{
                            "id": str(bp_target.id),
                            "article_name": "Cartella Target",
                            "variants": [{"supplier_code": "CA2849B2/N"}],
                        }],
                        "rule_update": delim_rule,
                        "mode_update": HeuristicMode.COLOR_MASKED_DELIMITED,
                        "color_segment_index": 1,
                        "proposed_heuristic_update": {"new_mask_preview": "CA2849B2@#"},
                        "negative_pairs": [],
                    },
                    {
                        # Simulazione coppia già rifiutata nella sessione corrente -> NON va rigenerata
                        "reconciliation_id": "rec-sess-rej",
                        "kind": "DISAMBIGUATION",
                        "status": "REJECTED",
                        "negative_pairs": [["SESSREJ@A", "SESSREJ@B"]],
                    },
                ],
                "warnings": [],
                "job_id": job_id,
                "brand_id": str(brand.id),
            },
        )

        updated = revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id="rec-mask-p")],
        )
        retro_merges = [
            r for r in updated["heuristic_reconciliations"] if r.get("kind") == "RETROACTIVE_MERGE"
        ]
        # Deve essere generata la card solo per CA1814B2@N + CA1814B2@MO (non per AGNOSTIC@A/B)
        assert len(retro_merges) == 1
        m_rec = retro_merges[0]
        assert m_rec["requires_confirmation"] is True
        assert m_rec["status"] == "PENDING_USER_CONFIRMATION"
        assert m_rec["replaces_negative_constraint"] is True
        assert m_rec["target_normalized_code"] == "CA1814B2@#"
        assert m_rec["incoming_items"][0]["vendor_code"].startswith("CA1814B2/")
        assert m_rec["matched_db_blueprints"][0]["raw_vendor_code"].startswith("CA1814B2/")

        # Approva la card RETROACTIVE_MERGE -> merge + pulizia del vincolo storico con '/'
        revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id=m_rec["reconciliation_id"])],
        )
        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        db_session.expire_all()
        bps = {str(b.id): b for b in db_session.query(ArticleBlueprint).filter_by(brand_id=brand.id).all()}
        # Uno dei due blueprint confluisce nell'altro con codice normalizzato CA1814B2@#
        surviving_neg_ids = {str(bp_neg_1.id), str(bp_neg_2.id)} & set(bps.keys())
        assert len(surviving_neg_ids) == 1
        merged_neg_bp = bps[next(iter(surviving_neg_ids))]
        assert merged_neg_bp.normalized_vendor_code == "CA1814B2@#"
        assert {a.supplier_code for a in merged_neg_bp.articles} == {"CA1814B2/N", "CA1814B2/MO"}

        # I blueprint AGNOSTIC e fuori-regola restano intatti sia nei codici sia nell'heuristic_id
        assert bps[str(bp_agnostic.id)].normalized_vendor_code == "AGNOSTIC@A"
        assert bps[str(bp_agnostic.id)].heuristic_id == str(h_agnostic.id)
        assert bps[str(bp_agnostic_2.id)].normalized_vendor_code == "AGNOSTIC@B"
        assert bps[str(bp_agnostic_2.id)].heuristic_id == str(h_agnostic.id)
        assert bps[str(bp_other.id)].normalized_vendor_code == "LEGACY55"
        assert bps[str(bp_other.id)].heuristic_id == str(h_other_rule.id)

        # Il vincolo negativo storico (anche salvato con '/') è stato rimosso
        refreshed_active = db_session.query(BrandHeuristic).filter_by(id=h_active.id).one()
        assert refreshed_active.heuristic_metadata["negative_constraints"] == []

    def test_reject_retroactive_merge_normalizes_separators_and_avoids_session_duplicate(self, db_session):
        brand, cat, batch = _seed_catalog(db_session, "BrandRejectRetroNorm")
        h_active = heuristic_repo.create_heuristic(
            db_session,
            brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.PENDING_COHORT,
            heuristic_confirmed=False,
            heuristic_metadata={
                "rules": [],
                "negative_constraints": [["CA1814B2/N", "CA1814B2/MO"]],
            },
        )
        bp_target = _make_bp(brand, cat, "CA2849B2@N", "Cartella", heuristic_id=h_active.id)
        bp_1 = _make_bp(brand, cat, "CA1814B2@N", "Borsello 1", heuristic_id=h_active.id)
        bp_2 = _make_bp(brand, cat, "CA1814B2@MO", "Borsello 2", heuristic_id=h_active.id)
        db_session.add_all([bp_target, bp_1, bp_2])
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp_target.id, batch_id=batch.id, supplier_code="CA2849B2/N", colors=["nero"]),
            Article(article_blueprint_id=bp_1.id, batch_id=batch.id, supplier_code="CA1814B2/N", colors=["nero"]),
            Article(article_blueprint_id=bp_2.id, batch_id=batch.id, supplier_code="CA1814B2/MO", colors=["mogano"]),
        ])
        db_session.commit()

        delim_rule = vcn.induce_positional_mask(["CA2849B2/N", "CA2849B2/R"])["rule"]
        job_id = "job-retro-neg-rej"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session,
            job_id=job_id,
            status=JobStatus.COMPLETED.value,
            data={
                "items": [{
                    "item_id": "it-r-2",
                    "vendor_code": "CA2849B2/R",
                    "normalized_vendor_code": "CA2849B2@R",
                    "barcode": "8024671999992",
                    "quantity": 1,
                    "colors": ["rosso"],
                    "article_blueprint_id": "staged-r2",
                }],
                "blueprints": [{
                    "id": "staged-r2",
                    "is_new": True,
                    "article_name": "Cartella",
                    "description": "Cartella",
                    "extended_description": "Cartella",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "sub_category": None,
                    "tags": ["cartella"],
                    "materials": ["pelle"],
                    "dimensions": None,
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [{
                    "reconciliation_id": "rec-mask-r",
                    "kind": "MASK_UPDATE",
                    "status": "PENDING_USER_CONFIRMATION",
                    "requires_confirmation": True,
                    "staging_blueprint_ids": ["staged-r2"],
                    "merge_target_blueprint_id": str(bp_target.id),
                    "incoming_items": [{
                        "item_id": "it-r-2",
                        "vendor_code": "CA2849B2/R",
                        "article_name": "Cartella",
                        "colors": ["rosso"],
                    }],
                    "matched_db_blueprints": [{
                        "id": str(bp_target.id),
                        "article_name": "Cartella",
                        "variants": [{"supplier_code": "CA2849B2/N"}],
                    }],
                    "rule_update": delim_rule,
                    "mode_update": HeuristicMode.COLOR_MASKED_DELIMITED,
                    "color_segment_index": 1,
                    "proposed_heuristic_update": {"new_mask_preview": "CA2849B2@#"},
                    "negative_pairs": [],
                }],
                "warnings": [],
                "job_id": job_id,
                "brand_id": str(brand.id),
            },
        )

        upd = revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id="rec-mask-r")],
        )
        m_rec = [r for r in upd["heuristic_reconciliations"] if r.get("kind") == "RETROACTIVE_MERGE"][0]

        upd_rej = revise_staging_data(
            db_session,
            job_id,
            [RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id=m_rec["reconciliation_id"])],
        )
        rej_rec = [r for r in upd_rej["heuristic_reconciliations"] if r["reconciliation_id"] == m_rec["reconciliation_id"]][0]
        assert rej_rec["negative_pairs"] == [["CA1814B2@MO", "CA1814B2@N"]]

        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))
        db_session.expire_all()

        # I due blueprint restano separati e il vincolo non viene duplicato in metadata
        assert db_session.query(ArticleBlueprint).filter_by(brand_id=brand.id).count() == 3
        refreshed_active = db_session.query(BrandHeuristic).filter_by(id=h_active.id).one()
        assert len(refreshed_active.heuristic_metadata["negative_constraints"]) == 1
