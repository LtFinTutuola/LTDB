"""
Regressione Problematica 1 (mancato accorpamento varianti cromatiche):
  A) COLOR_AGNOSTIC non deve ignorare le regole né oscurare l'euristica mascherata del brand;
  B) regole/embedding indipendenti dalla presenza del separatore (Bric's BH109209.002 vs BH109209002).
"""
import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from fastapi import BackgroundTasks

from src.models.pim import (
    ArticleBlueprint,
    Brand,
    Category,
    CodeEmbedding,
    HeuristicMode,
)
from src.models.staging import JobStatus, JobType
from src.models.wms import Article, Batch, MovementReason, Supplier
from src.repositories import staging_repo
from src.repositories.pim_repo import heuristic_repo, select_active_heuristic
from src.schemas.data_ingestion import RevisionOperation
from src.services.data_ingestion_service import (
    _resolve_items_with_photos,
    confirm_and_persist_staging,
)
from src.services.staging_revision_service import revise_staging_data
from src.utils import vendor_code_normalizer as vcn

BRICS_RULE = {
    "type": "DELIMITED",
    "num_segments": 2,
    "color_segment_index": 1,
    "color_position": "TRAILING",
    "root_length": 8,
    "heuristic_mode": "COLOR_MASKED_DELIMITED",
}
RONCATO_RULE = {
    "type": "FIXED",
    "signature": "xxxxxxxx",
    "length": 8,
    "masked_positions": [6, 7],
    "heuristic_mode": "COLOR_MASKED_COMPACT",
    "root_length": 6,
}


def _seed_world(db_session, brand_name):
    brand = Brand(name=brand_name)
    cat = Category(name=f"Cat-{brand_name}", description="Cat")
    sup = Supplier(company_name=f"Sup-{brand_name}")
    reason = db_session.query(MovementReason).filter_by(code="INGESTION").first()
    if not reason:
        db_session.add(MovementReason(code="INGESTION", sign=1))
    db_session.add_all([brand, cat, sup])
    db_session.commit()
    brand.categories.append(cat)
    batch = Batch(supplier_id=sup.id, delivery_note_number="DDT-FIX", document_date=date.today())
    db_session.add(batch)
    db_session.commit()
    return brand, cat, batch


def _bp(brand, cat, h, norm, name="Modello"):
    return ArticleBlueprint(
        brand_id=brand.id,
        category_id=cat.id,
        heuristic_id=h.id if h is not None else None,
        normalized_vendor_code=norm,
        skeleton_vendor_code=vcn.compute_skeleton_code(norm),
        article_name=name,
        description="Desc",
        extended_description="Ext",
        tags=["t"],
    )


# ---------------------------------------------------------------------------
# A) COLOR_AGNOSTIC e selezione dell'euristica attiva
# ---------------------------------------------------------------------------

class TestAgnosticDoesNotShadowRules:
    def test_agnostic_with_rules_applies_rules(self):
        h = NS(heuristic_mode="COLOR_AGNOSTIC", heuristic_metadata={"rules": [BRICS_RULE]}, pattern="")
        assert vcn.normalize_code("BH109209.002", h) == "BH109209@#"
        h_fixed = NS(heuristic_mode="COLOR_AGNOSTIC", heuristic_metadata={"rules": [RONCATO_RULE]}, pattern="")
        assert vcn.normalize_code("41296357", h_fixed) == "412963##"

    def test_pure_agnostic_keeps_code_untouched(self):
        h = NS(heuristic_mode="COLOR_AGNOSTIC", heuristic_metadata={"rules": []}, pattern="")
        assert vcn.normalize_code("BG930818", h) == "BG930818"
        assert vcn.normalize_code("BG-9308", h) == "BG@9308"

    def test_select_active_heuristic_priorities(self, db_session):
        brand, cat, batch = _seed_world(db_session, "SelBrand")
        h_masked = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_MASKED_DELIMITED, heuristic_confirmed=True,
            heuristic_metadata={"rules": [BRICS_RULE], "negative_constraints": []},
        )
        h_agn = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_AGNOSTIC, heuristic_confirmed=True,
        )
        h_pending = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.PENDING_COHORT, heuristic_confirmed=False,
        )
        # created_at crescente: masked < agnostic < pending
        now = datetime.utcnow()
        h_masked.created_at = now - timedelta(days=3)
        h_agn.created_at = now - timedelta(days=2)
        h_pending.created_at = now - timedelta(days=1)
        db_session.commit()

        # L'euristica COLOR_AGNOSTIC (più recente) non oscura quella mascherata con regole
        assert select_active_heuristic([h_masked, h_agn, h_pending]).id == h_masked.id
        assert heuristic_repo.get_active_heuristic(db_session, str(brand.id)).id == h_masked.id
        # Senza euristica mascherata: agnostic > pending
        assert select_active_heuristic([h_agn, h_pending]).id == h_agn.id
        # Solo pending: ripiega su pending; lista vuota: None
        assert select_active_heuristic([h_pending]).id == h_pending.id
        assert select_active_heuristic([]) is None

    def test_safeguard_confirm_does_not_demote_heuristic_with_rules(self, db_session):
        brand, cat, batch = _seed_world(db_session, "GuardBrand")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_MASKED_DELIMITED, heuristic_confirmed=True,
            color_segment_index=1,
            heuristic_metadata={"rules": [BRICS_RULE], "negative_constraints": []},
        )
        bp = _bp(brand, cat, h, "BELT100@#", "Cintura")
        db_session.add(bp)
        db_session.commit()
        db_session.add(Article(article_blueprint_id=bp.id, batch_id=batch.id,
                               supplier_code="BELT100.001", colors=["nero"]))
        db_session.commit()

        job_id, rec_id = "job-guard", "rec-guard"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session, job_id=job_id, status=JobStatus.COMPLETED.value,
            data={
                "job_id": job_id,
                "brand_id": str(brand.id),
                "brand_name": brand.name,
                "items": [{
                    "item_id": "it-1", "vendor_code": "BELT100.001",
                    "normalized_vendor_code": "BELT100@#", "barcode": "8700000000099",
                    "quantity": 1, "colors": ["marrone"], "article_blueprint_id": str(bp.id),
                }],
                "blueprints": [{
                    "id": str(bp.id), "is_new": False, "article_name": bp.article_name,
                    "description": bp.description, "extended_description": bp.extended_description,
                    "category": {"id": str(cat.id), "description": cat.name},
                    "tags": ["t"], "materials": [],
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [{
                    "reconciliation_id": rec_id,
                    "kind": "COLOR_AGNOSTIC_SAFEGUARD",
                    "status": "PENDING_USER_CONFIRMATION",
                    "requires_confirmation": True,
                    "heuristic_id": str(h.id),
                    "merge_target_blueprint_id": str(bp.id),
                    "staging_blueprint_ids": [],
                    "existing_colors": ["nero"],
                    "incoming_colors": ["marrone"],
                    "matched_db_blueprints": [{"id": str(bp.id), "variants": [{"supplier_code": "BELT100.001", "colors": ["nero"]}]}],
                    "incoming_items": [{"item_id": "it-1", "vendor_code": "BELT100.001", "colors": ["marrone"]}],
                    "mode_update": HeuristicMode.COLOR_AGNOSTIC,
                }],
            },
        )
        revise_staging_data(db_session, job_id,
                            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id=rec_id)])
        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        db_session.refresh(h)
        db_session.refresh(bp)
        # L'euristica con regole NON viene promossa: resta mascherata, con le sue regole
        assert h.heuristic_mode == HeuristicMode.COLOR_MASKED_DELIMITED
        assert (h.heuristic_metadata or {}).get("rules")
        # Il solo blueprint target passa a un'euristica COLOR_AGNOSTIC isolata
        assert bp.heuristic_id != h.id
        iso = db_session.get(type(h), bp.heuristic_id)
        assert iso.heuristic_mode == HeuristicMode.COLOR_AGNOSTIC
        # L'euristica "attiva" del brand per i codici nuovi resta quella mascherata
        assert heuristic_repo.get_active_heuristic(db_session, str(brand.id)).id == h.id


# ---------------------------------------------------------------------------
# B) Regole indipendenti dal separatore
# ---------------------------------------------------------------------------

class TestSeparatorAgnosticRules:
    def test_induction_records_root_length_for_trailing_color(self):
        res = vcn.induce_positional_mask(["BH109209.001", "BH109209.002"])
        assert res["status"] == vcn.OK
        assert res["rule"]["root_length"] == 8
        assert res["rule"]["color_position"] == "TRAILING"

    @pytest.mark.parametrize("code", ["BH109209.002", "BH109209-002", "BH109209 002", "BH109209002"])
    def test_delimited_rule_same_canonical_form_with_or_without_separator(self, code):
        masked = vcn.apply_rule(code, BRICS_RULE)
        assert masked == "BH109209@#"
        assert vcn.compute_skeleton_code(masked) == "BH109209"

    def test_legacy_delimited_rule_without_root_length_is_unchanged(self):
        legacy = {"type": "DELIMITED", "num_segments": 2, "color_segment_index": 1,
                  "heuristic_mode": "COLOR_MASKED_DELIMITED"}
        assert vcn.apply_rule("BH109209.002", legacy) == "BH109209@#"
        assert vcn.apply_rule("BH109209002", legacy) is None

    def test_compact_fallback_rejects_codes_too_short_or_with_long_color(self):
        assert vcn.apply_rule("BH10920", BRICS_RULE) is None          # troppo corto
        assert vcn.apply_rule("BH109209123456", BRICS_RULE) is None   # colore > 5 caratteri

    def test_fixed_rule_tolerates_separator_differences(self):
        assert vcn.apply_rule("41296357", RONCATO_RULE) == "412963##"
        assert vcn.apply_rule("412963-57", RONCATO_RULE) == "412963##"
        got_bag = {"type": "FIXED", "signature": "xxxxxxxx-xxx", "length": 12, "masked_positions": [9, 10, 11]}
        assert vcn.apply_rule("BA0301MO-622", got_bag) == "BA0301MO-###"
        assert vcn.apply_rule("BA0301MO745", got_bag) == "BA0301MO-###"

    def test_elastic_rule_tolerates_missing_separator(self):
        rule = {"type": "ELASTIC", "prefix": "EK000043@", "suffix": "", "root_length": 8}
        assert vcn.apply_rule("EK000043-008", rule) == "EK000043@#"
        assert vcn.apply_rule("EK000043008", rule) == "EK000043@#"

    def test_embedding_score_is_symmetric_on_separator_presence(self):
        h = NS(heuristic_mode="COLOR_MASKED_DELIMITED", color_segment_index=1)
        emb_delim = NS(separator_count=1, root_length=8, root_blocks_pattern="[ALPHA:2][NUM:6]",
                       root_prefix_anchor="BH10", color_length_min=3, color_length_max=3)
        s_with, root_w, masked_w = vcn.score_embedding_compatibility("BH109209@002", emb_delim, h)
        s_without, root_wo, masked_wo = vcn.score_embedding_compatibility("BH109209002", emb_delim, h)
        assert s_with >= 0.8 and s_without >= 0.8
        assert masked_w == masked_wo == "BH109209@#"
        assert root_w == root_wo == "BH109209"

        # embedding "compatto" (0 separatori) contro codice con separatore (direzione storica)
        hc = NS(heuristic_mode="COLOR_MASKED_COMPACT", color_segment_index=None)
        emb_compact = NS(separator_count=0, root_length=8, root_blocks_pattern="[ALPHA:2][NUM:6]",
                         root_prefix_anchor="BH10", color_length_min=3, color_length_max=3)
        s_c, _, masked_c = vcn.score_embedding_compatibility("BH109209@002", emb_compact, hc)
        assert s_c >= 0.7 and masked_c


class TestFastPathAcrossSeparatorFormats:
    @pytest.mark.parametrize("mode", [HeuristicMode.COLOR_MASKED_DELIMITED, HeuristicMode.COLOR_AGNOSTIC])
    def test_bric_no_dot_import_attaches_to_dotted_blueprint(self, db_session, mode):
        """Regressione Bric's: BH109209.002 (con punto) già a DB; BH109209001 (senza punto) deve agganciarsi."""
        brand, cat, batch = _seed_world(db_session, f"BricsFP-{mode}")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id), heuristic_mode=mode, heuristic_confirmed=True,
            color_segment_index=1,
            heuristic_metadata={"rules": [BRICS_RULE], "negative_constraints": []},
        )
        bp = _bp(brand, cat, h, "BH109209@#", "Porta carte MonteRosa")
        db_session.add(bp)
        db_session.commit()
        db_session.add(Article(article_blueprint_id=bp.id, batch_id=batch.id,
                               supplier_code="BH109209.002", colors=["brown"]))
        db_session.commit()
        heuristic_repo.recalculate_embeddings_for_heuristic(db_session, str(brand.id), str(h.id))

        res, unres, _, _, _ = _resolve_items_with_photos(
            db_session, str(brand.id),
            [{"item_id": "it-b1", "vendor_code": "BH109209001", "colors": ["black"], "quantity": 1}],
            [h],
        )
        assert len(unres) == 0 and len(res) == 1
        assert res[0]["article_blueprint_id"] == str(bp.id)
        assert res[0]["normalized_vendor_code"] == "BH109209@#"
        assert "_safeguard_reconciliation" not in res[0]

    def test_roncato_agnostic_with_fixed_rule_attaches_new_color(self, db_session):
        brand, cat, batch = _seed_world(db_session, "RoncatoFP")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id), heuristic_mode=HeuristicMode.COLOR_AGNOSTIC,
            heuristic_confirmed=True,
            heuristic_metadata={"rules": [RONCATO_RULE], "negative_constraints": []},
        )
        bp = _bp(brand, cat, h, "412013##", "Compact Shopper")
        db_session.add(bp)
        db_session.commit()
        db_session.add(Article(article_blueprint_id=bp.id, batch_id=batch.id,
                               supplier_code="41201381", colors=["nerofumo"]))
        db_session.commit()

        res, unres, _, _, _ = _resolve_items_with_photos(
            db_session, str(brand.id),
            [{"item_id": "it-r1", "vendor_code": "41201361", "colors": ["pink"], "quantity": 1}],
            [h],
        )
        assert len(unres) == 0 and res[0]["article_blueprint_id"] == str(bp.id)


class TestEmbeddingsRootLength:
    def test_embeddings_split_root_from_color_for_agnostic_with_fixed_rule(self, db_session):
        brand, cat, batch = _seed_world(db_session, "RoncatoEmb")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id), heuristic_mode=HeuristicMode.COLOR_AGNOSTIC,
            heuristic_confirmed=True,
            heuristic_metadata={"rules": [RONCATO_RULE], "negative_constraints": []},
        )
        bp = _bp(brand, cat, h, "412013##")
        db_session.add(bp)
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp.id, batch_id=batch.id, supplier_code=c, colors=["x"])
            for c in ("41201381", "41201301", "41201312")
        ])
        db_session.commit()
        heuristic_repo.recalculate_embeddings_for_heuristic(db_session, str(brand.id), str(h.id))
        embs = db_session.query(CodeEmbedding).filter_by(heuristic_id=h.id).all()
        assert embs, "attesi code_embeddings"
        for e in embs:
            assert e.root_length == 6          # non più root_length == total_length == 8
            assert e.color_length_min == e.color_length_max == 2

    def test_embeddings_mixed_separator_formats_share_root_length(self, db_session):
        brand, cat, batch = _seed_world(db_session, "BricsEmb")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id), heuristic_mode=HeuristicMode.COLOR_MASKED_DELIMITED,
            heuristic_confirmed=True, color_segment_index=1,
            heuristic_metadata={"rules": [BRICS_RULE], "negative_constraints": []},
        )
        bp = _bp(brand, cat, h, "BH109209@#")
        db_session.add(bp)
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp.id, batch_id=batch.id, supplier_code=c, colors=["x"])
            for c in ("BH109209.002", "BH109209001")
        ])
        db_session.commit()
        heuristic_repo.recalculate_embeddings_for_heuristic(db_session, str(brand.id), str(h.id))
        embs = db_session.query(CodeEmbedding).filter_by(heuristic_id=h.id).all()
        assert {e.root_length for e in embs} == {8}
        assert {e.color_length_min for e in embs} == {3}


# ---------------------------------------------------------------------------
# C) Migrazione e bonifica dati (scripts/various/migrate_historical_heuristics.py)
# ---------------------------------------------------------------------------

class TestHistoricalHeuristicsMigration:
    def test_migration_fixes_agnostic_with_rules_tommy_okkia_and_preserves_guess(self, db_session):
        from scripts.various.migrate_historical_heuristics import migrate_database

        # 1. Bric's: COLOR_AGNOSTIC con regola DELIMITED senza root_length + 2 BP duplicati
        b_brics, c_brics, bt_brics = _seed_world(db_session, "Bric's")
        h_brics = heuristic_repo.create_heuristic(
            db_session, brand_id=str(b_brics.id),
            heuristic_mode=HeuristicMode.COLOR_AGNOSTIC, heuristic_confirmed=True,
            color_segment_index=1,
            heuristic_metadata={
                "rules": [{"type": "DELIMITED", "num_segments": 2, "color_segment_index": 1, "heuristic_mode": "COLOR_MASKED_DELIMITED"}],
                "negative_constraints": [],
            },
        )
        bp_b1 = _bp(b_brics, c_brics, h_brics, "BH109209.002", "Card Holder")
        bp_b2 = _bp(b_brics, c_brics, h_brics, "BH109209001", "Card Holder 2")
        bp_b1.created_at = datetime.utcnow() - timedelta(days=2)
        bp_b2.created_at = datetime.utcnow() - timedelta(days=1)
        db_session.add_all([bp_b1, bp_b2])
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp_b1.id, batch_id=bt_brics.id, supplier_code="BH109209.002", colors=["brown"]),
            Article(article_blueprint_id=bp_b2.id, batch_id=bt_brics.id, supplier_code="BH109209001", colors=["black"]),
        ])

        # 2. Guess: COLOR_AGNOSTIC puro (rules=[]) -> NON toccato
        b_guess, c_guess, bt_guess = _seed_world(db_session, "Guess")
        h_guess = heuristic_repo.create_heuristic(
            db_session, brand_id=str(b_guess.id),
            heuristic_mode=HeuristicMode.COLOR_AGNOSTIC, heuristic_confirmed=True,
            heuristic_metadata={"rules": [], "negative_constraints": []},
        )

        # 3. Okkia: COLOR_AGNOSTIC in allow-list -> PENDING_COHORT
        b_okkia, _, _ = _seed_world(db_session, "Okkia")
        h_okkia = heuristic_repo.create_heuristic(
            db_session, brand_id=str(b_okkia.id),
            heuristic_mode=HeuristicMode.COLOR_AGNOSTIC, heuristic_confirmed=True,
            heuristic_metadata={"rules": [], "negative_constraints": []},
        )

        # 4. Tommy Hilfiger: FIXED degradata [10] -> [10, 11, 12]
        b_th, c_th, bt_th = _seed_world(db_session, "Tommy Hilfiger")
        h_th = heuristic_repo.create_heuristic(
            db_session, brand_id=str(b_th.id),
            heuristic_mode=HeuristicMode.COLOR_MASKED_COMPACT, heuristic_confirmed=True,
            heuristic_metadata={"rules": [{"type": "FIXED", "masked_positions": [10]}], "negative_constraints": []},
        )
        bp_th = _bp(b_th, c_th, h_th, "AM0AM13414BDS", "TH Belt")
        db_session.add(bp_th)
        db_session.commit()
        db_session.add_all([
            Article(article_blueprint_id=bp_th.id, batch_id=bt_th.id, supplier_code="AM0AM13414BDS", colors=["bds"]),
            Article(article_blueprint_id=bp_th.id, batch_id=bt_th.id, supplier_code="AM0AM13414C1G", colors=["c1g"]),
        ])
        db_session.commit()

        # Dry-run: non modifica nulla in DB
        dry_plans = migrate_database(db_session, apply=False)
        db_session.refresh(h_brics)
        db_session.refresh(h_okkia)
        assert h_brics.heuristic_mode == HeuristicMode.COLOR_AGNOSTIC
        assert h_okkia.heuristic_mode == HeuristicMode.COLOR_AGNOSTIC
        assert len(dry_plans) == 4

        # Apply
        apply_plans = migrate_database(db_session, apply=True)
        db_session.refresh(h_brics)
        db_session.refresh(h_guess)
        db_session.refresh(h_okkia)
        db_session.refresh(h_th)
        db_session.refresh(bp_b1)
        db_session.refresh(bp_b2)
        db_session.refresh(bp_th)

        assert h_brics.heuristic_mode == HeuristicMode.COLOR_MASKED_DELIMITED
        assert h_brics.heuristic_metadata["rules"][0]["root_length"] == 8
        assert h_brics.heuristic_metadata["rules"][0]["color_position"] == "TRAILING"
        # Nessun merge distruttivo: bp_b1 riallineato, bp_b2 ancora esistente e segnalato
        assert bp_b1.normalized_vendor_code == "BH109209@#"
        assert bp_b1.skeleton_vendor_code == "BH109209"
        assert db_session.get(ArticleBlueprint, bp_b2.id) is not None
        brics_plan = next(p for p in apply_plans if p["brand_name"] == "Bric's")
        assert len(brics_plan["retroactive_merge_candidates"]) == 1

        # Guess intatto
        assert h_guess.heuristic_mode == HeuristicMode.COLOR_AGNOSTIC
        assert h_guess.heuristic_confirmed is True

        # Okkia resettato a PENDING_COHORT
        assert h_okkia.heuristic_mode == HeuristicMode.PENDING_COHORT
        assert h_okkia.heuristic_confirmed is False

        # Tommy Hilfiger riparato a [10, 11, 12]
        th_rule = h_th.heuristic_metadata["rules"][0]
        assert th_rule["masked_positions"] == [10, 11, 12]
        assert th_rule["length"] == 13
        assert th_rule["root_length"] == 10
        assert bp_th.normalized_vendor_code == "AM0AM13414###"

        # Idempotenza: una seconda esecuzione non produce aggiornamenti di euristiche
        second = migrate_database(db_session, apply=False)
        assert all(p["heuristic_update"] is None for p in second)


# ---------------------------------------------------------------------------
# D) Regressione C2 / C7: reject & confirm DISAMBIGUATION con regola già attiva
# ---------------------------------------------------------------------------

class TestDisambiguationWithActiveBrandRule:
    def test_reject_disambiguation_preserves_mask_and_enables_fast_path_for_next_color(self, db_session):
        """Regressione C2/C7: rifiutare un falso positivo non deve togliere la maschera al nuovo modello."""
        brand, cat, batch = _seed_world(db_session, "BricsC2Reg")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_MASKED_DELIMITED, heuristic_confirmed=True,
            color_segment_index=1,
            heuristic_metadata={"rules": [BRICS_RULE], "negative_constraints": []},
        )
        other_bp = _bp(brand, cat, h, "BH109211@#", "Astuccio MonteRosa")
        db_session.add(other_bp)
        db_session.commit()
        db_session.add(Article(article_blueprint_id=other_bp.id, batch_id=batch.id,
                               supplier_code="BH109211002", colors=["brown"]))
        db_session.commit()

        job_id, rec_id = "job-c2-rej", "rec-c2-rej"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session, job_id=job_id, status=JobStatus.COMPLETED.value,
            data={
                "job_id": job_id, "brand_id": str(brand.id), "brand_name": brand.name,
                "items": [{
                    "item_id": "it-1", "vendor_code": "BH109210001",
                    "normalized_vendor_code": "BH109210@#", "barcode": "8016623875200",
                    "quantity": 1, "colors": ["black"], "article_blueprint_id": "st-bp-1",
                }],
                "blueprints": [{
                    "id": "st-bp-1", "is_new": True, "article_name": "Bustina portachiavi",
                    "description": "Desc", "extended_description": "Ext",
                    "category": {"id": str(cat.id), "description": cat.name},
                    "tags": ["t"], "materials": [],
                }],
                "photo_proposals": [],
                "heuristic_reconciliations": [{
                    "reconciliation_id": rec_id, "kind": "DISAMBIGUATION",
                    "status": "PENDING_USER_CONFIRMATION", "requires_confirmation": True,
                    "staging_blueprint_ids": ["st-bp-1"],
                    "incoming_items": [{"item_id": "it-1", "vendor_code": "BH109210001"}],
                    "merge_target_blueprint_id": str(other_bp.id),
                    "matched_db_blueprints": [{
                        "id": str(other_bp.id),
                        "normalized_vendor_code": "BH109211@#",
                        "variants": [{"supplier_code": "BH109211002", "colors": ["brown"]}],
                    }],
                }],
            },
        )

        revised = revise_staging_data(
            db_session, job_id,
            [RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id=rec_id)],
        )
        # Deve preservare BH109210@# (non degradare a BH109210001)
        assert revised["items"][0]["normalized_vendor_code"] == "BH109210@#"
        asyncio.run(confirm_and_persist_staging(db_session, job_id, BackgroundTasks()))

        created_bp = (
            db_session.query(ArticleBlueprint)
            .filter_by(brand_id=brand.id, normalized_vendor_code="BH109210@#")
            .first()
        )
        assert created_bp is not None
        assert created_bp.skeleton_vendor_code == "BH109210"

        # Il 2° colore BH109210002 deve agganciarsi in Fast-Path automatico!
        res, unres, _, _, _ = _resolve_items_with_photos(
            db_session, str(brand.id),
            [{"item_id": "it-2", "vendor_code": "BH109210002", "colors": ["brown"], "quantity": 1}],
            [h],
        )
        assert len(unres) == 0 and len(res) == 1
        assert res[0]["article_blueprint_id"] == str(created_bp.id)

    def test_reject_disambiguation_falls_back_to_raw_if_rule_collides_with_rejected_target(self, db_session):
        """Se la regola del brand collasserebbe i due articoli rifiutati, deve fare fallback al codice grezzo."""
        brand, cat, batch = _seed_world(db_session, "CollideBrand")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_MASKED_DELIMITED, heuristic_confirmed=True,
            color_segment_index=1,
            heuristic_metadata={"rules": [BRICS_RULE], "negative_constraints": []},
        )
        same_mask_bp = _bp(brand, cat, h, "BH109210@#", "Modello A")
        db_session.add(same_mask_bp)
        db_session.commit()

        job_id, rec_id = "job-col-rej", "rec-col-rej"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session, job_id=job_id, status=JobStatus.COMPLETED.value,
            data={
                "job_id": job_id, "brand_id": str(brand.id), "brand_name": brand.name,
                "items": [{
                    "item_id": "it-1", "vendor_code": "BH109210002",
                    "normalized_vendor_code": "BH109210@#", "quantity": 1,
                    "colors": ["brown"], "article_blueprint_id": "st-bp-1",
                }],
                "blueprints": [{"id": "st-bp-1", "is_new": True, "article_name": "Modello B"}],
                "heuristic_reconciliations": [{
                    "reconciliation_id": rec_id, "kind": "DISAMBIGUATION",
                    "status": "PENDING_USER_CONFIRMATION", "requires_confirmation": True,
                    "staging_blueprint_ids": ["st-bp-1"],
                    "incoming_items": [{"item_id": "it-1", "vendor_code": "BH109210002"}],
                    "merge_target_blueprint_id": str(same_mask_bp.id),
                    "matched_db_blueprints": [{
                        "id": str(same_mask_bp.id),
                        "normalized_vendor_code": "BH109210@#",
                        "variants": [{"supplier_code": "BH109210001", "colors": ["black"]}],
                    }],
                }],
            },
        )
        revised = revise_staging_data(
            db_session, job_id,
            [RevisionOperation(op="reject_heuristic_reconciliation", reconciliation_id=rec_id)],
        )
        assert revised["items"][0]["normalized_vendor_code"] == "BH109210002"

    def test_confirm_disambiguation_reuses_existing_brand_rule_without_spurious_induction(self, db_session):
        """Regressione C2: confermare BH109210002 vs BH109210001 non deve indurre FIXED [10] su Bric's."""
        brand, cat, batch = _seed_world(db_session, "BricsNoSpurious")
        h = heuristic_repo.create_heuristic(
            db_session, brand_id=str(brand.id),
            heuristic_mode=HeuristicMode.COLOR_MASKED_DELIMITED, heuristic_confirmed=True,
            color_segment_index=1,
            heuristic_metadata={"rules": [BRICS_RULE], "negative_constraints": []},
        )
        existing_bp = _bp(brand, cat, h, "BH109210001", "Bustina portachiavi")
        db_session.add(existing_bp)
        db_session.commit()
        db_session.add(Article(article_blueprint_id=existing_bp.id, batch_id=batch.id,
                               supplier_code="BH109210001", colors=["black"]))
        db_session.commit()

        job_id, rec_id = "job-c2-conf", "rec-c2-conf"
        staging_repo.create_job(db_session, job_id=job_id, job_type=JobType.SINGLE_ITEM_IMPORT.value)
        staging_repo.update_job(
            db_session, job_id=job_id, status=JobStatus.COMPLETED.value,
            data={
                "job_id": job_id, "brand_id": str(brand.id), "brand_name": brand.name,
                "items": [{
                    "item_id": "it-2", "vendor_code": "BH109210002",
                    "normalized_vendor_code": "BH109210@#", "quantity": 1,
                    "colors": ["brown"], "article_blueprint_id": "st-bp-2",
                }],
                "blueprints": [{"id": "st-bp-2", "is_new": True, "article_name": "Bustina portachiavi"}],
                "heuristic_reconciliations": [{
                    "reconciliation_id": rec_id, "kind": "DISAMBIGUATION",
                    "status": "PENDING_USER_CONFIRMATION", "requires_confirmation": True,
                    "staging_blueprint_ids": ["st-bp-2"],
                    "incoming_items": [{"item_id": "it-2", "vendor_code": "BH109210002"}],
                    "merge_target_blueprint_id": str(existing_bp.id),
                    "matched_db_blueprints": [{
                        "id": str(existing_bp.id),
                        "normalized_vendor_code": "BH109210001",
                        "variants": [{"supplier_code": "BH109210001", "colors": ["black"]}],
                    }],
                }],
            },
        )
        revised = revise_staging_data(
            db_session, job_id,
            [RevisionOperation(op="confirm_heuristic_reconciliation", reconciliation_id=rec_id)],
        )
        rec = revised["heuristic_reconciliations"][0]
        assert rec["status"] == "ACCEPTED"
        assert rec.get("rule_update") is None  # Nessuna regola spuria FIXED [10]!
        # Nessuna card RETROACTIVE_MERGE spuria generata
        assert len(revised["heuristic_reconciliations"]) == 1
        assert revised["items"][0]["article_blueprint_id"] == str(existing_bp.id)
        assert revised["items"][0]["normalized_vendor_code"] == "BH109210@#"


