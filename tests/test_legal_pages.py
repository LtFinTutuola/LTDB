"""
tests/test_legal_pages.py
-------------------------
Test suite for the public GDPR & Meta WhatsApp Business legal pages:
- Dedicated router isolation (`src/routers/legal_router.py` separate from `frontend_router.py`).
- Unauthenticated public access at HTTP 200 OK with zero redirects and no `auth.js` / internal shell.
- `legal_service` formatting helpers, dynamic settings synchronization, and active tier filtering.
- Mandatory GDPR Art. 13/14, Art. 17 User Data Deletion, and Terms of Service content checks.
"""
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from src.core.auth import get_current_user
from src.core.config import settings
from src.main import app
from src.routers import frontend_router, legal_router
from src.services import legal_service


class TestLegalRouterIsolationAndPublicAccess:
    """Verifies that legal endpoints live in a separate router and work without login or redirects."""

    def test_legal_routes_are_isolated_from_frontend_router(self, db_session: Session):
        legal_paths = {getattr(r, "path", None) for r in legal_router.router.routes}
        frontend_paths = {getattr(r, "path", None) for r in frontend_router.router.routes}

        expected_paths = {
            "/legal/privacy-policy",
            "/legal/data-deletion",
            "/legal/terms-of-service",
        }
        assert expected_paths.issubset(legal_paths)
        assert expected_paths.isdisjoint(frontend_paths)

    def test_all_legal_pages_and_css_are_public_without_login_or_redirect(
        self, db_session: Session
    ):
        app.dependency_overrides.pop(get_current_user, None)
        client = TestClient(app)

        for path in [
            "/legal/privacy-policy",
            "/legal/data-deletion",
            "/legal/terms-of-service",
        ]:
            res = client.get(path, follow_redirects=False)
            assert res.status_code == 200, f"Expected 200 OK on {path}, got {res.status_code}"
            assert "location" not in {k.lower() for k in res.headers.keys()}
            assert "text/html" in res.headers.get("content-type", "")
            html = res.text
            # Must be standalone public pages: no internal app auth interceptor or sidebar shell
            assert "/static/js/auth.js" not in html
            assert 'id="app-shell"' not in html
            assert "/static/css/legal.css" in html
            # Cross-navigation links present on every page
            assert 'href="/legal/privacy-policy"' in html
            assert 'href="/legal/data-deletion"' in html
            assert 'href="/legal/terms-of-service"' in html

        css_res = client.get("/static/css/legal.css", follow_redirects=False)
        assert css_res.status_code == 200
        assert ".legal-card" in css_res.text


class TestLegalPagesGdprContentAndService:
    """Verifies GDPR legal accuracy, dynamic settings binding, and service helpers."""

    def test_privacy_policy_contains_mandatory_gdpr_sections(self, db_session: Session):
        app.dependency_overrides.pop(get_current_user, None)
        client = TestClient(app)
        res = client.get("/legal/privacy-policy", follow_redirects=False)
        assert res.status_code == 200
        html = " ".join(res.text.split())

        for expected_fragment in [
            "Regolamento (UE) 2016/679",
            "Titolare del Trattamento",
            "Categorie di Dati Personali Trattati",
            "Art. 6, par. 1, lett. b)",
            "Art. 6, par. 1, lett. c)",
            "Art. 6, par. 1, lett. f)",
            "Art. 6, par. 1, lett. a)",
            "Meta Platforms Ireland Limited",
            "EU-U.S. Data Privacy Framework",
            "Clausole Contrattuali Standard",
            "PENDING_ONBOARDING",
            f"{settings.WHATSAPP_ONBOARDING_TTL_HOURS} ore",
            f"{settings.WHATSAPP_RETENTION_MONTHS} mesi",
            "Garante per la protezione dei dati personali",
            "Art. 17",
            "18 anni",
        ]:
            assert expected_fragment in html, f"Missing GDPR fragment in Privacy Policy: {expected_fragment}"

    def test_data_deletion_page_contains_clear_instructions_and_effects(
        self, db_session: Session
    ):
        app.dependency_overrides.pop(get_current_user, None)
        client = TestClient(app)
        res = client.get("/legal/data-deletion", follow_redirects=False)
        assert res.status_code == 200
        html = " ".join(res.text.split())

        for expected_fragment in [
            "Art. 17 GDPR",
            "Come Richiedere la Cancellazione dei Tuoi Dati",
            "Di persona presso il punto vendita",
            "Via WhatsApp Business",
            "ANONIMO",
            "NULL",
            "irreversibile",
            "Art. 17, par. 3, lett. b)",
            "30 giorni",
            f"{settings.WHATSAPP_ONBOARDING_TTL_HOURS} ore",
        ]:
            assert expected_fragment in html, f"Missing fragment in Data Deletion page: {expected_fragment}"

    def test_terms_of_service_contains_loyalty_rules_and_active_tiers(
        self, db_session: Session
    ):
        app.dependency_overrides.pop(get_current_user, None)
        client = TestClient(app)
        res = client.get("/legal/terms-of-service", follow_redirects=False)
        assert res.status_code == 200
        html = " ".join(res.text.split())

        for expected_fragment in [
            "Termini e Condizioni di Servizio",
            "Programma Fedeltà",
            "WhatsApp Business Platform",
            f"x{settings.LOYALTY_BIRTHDAY_MULTIPLIER}",
            f"{settings.LOYALTY_BIRTHDAY_WINDOW_DAYS} giorni prima",
            "un solo sconto fedeltà per transazione",
            f"{settings.WHATSAPP_RETENTION_MONTHS} mesi",
            "Codice del Consumo",
        ]:
            assert expected_fragment in html, f"Missing fragment in Terms of Service: {expected_fragment}"

    def test_legal_service_reflects_custom_controller_and_filters_inactive_tiers(
        self, db_session: Session, monkeypatch
    ):
        monkeypatch.setattr(settings, "LEGAL_ENTITY_NAME", "La Triestina S.r.l.")
        monkeypatch.setattr(settings, "LEGAL_VAT_NUMBER", "IT01234567890")
        monkeypatch.setattr(settings, "LEGAL_REGISTERED_ADDRESS", "Via Roma 1, 34100 Trieste (TS)")
        monkeypatch.setattr(settings, "LEGAL_PRIVACY_EMAIL", "privacy@latriestina.it")
        monkeypatch.setattr(settings, "LEGAL_PEC_EMAIL", "latriestina@pec.it")
        monkeypatch.setattr(settings, "LEGAL_SUPPORT_PHONE", "+39 040 123456")
        monkeypatch.setattr(settings, "LEGAL_LAST_UPDATED", "2026-12-04")
        monkeypatch.setattr(
            settings,
            "LOYALTY_REDEMPTION_TIERS",
            [
                {
                    "code": "TIER_LEGACY",
                    "points_required": 200,
                    "discount_type": "FIXED",
                    "discount_value": 2.0,
                    "display_text": "Sconto Legacy Disattivato",
                    "active": False,
                },
                {
                    "code": "TIER_1000",
                    "points_required": 1000,
                    "discount_type": "PERCENTAGE",
                    "discount_value": 10.0,
                    "max_discount_amount": 50.0,
                    "display_text": "Sconto 10% (fino a 50 €)",
                    "active": True,
                },
                {
                    "code": "TIER_500",
                    "points_required": 500,
                    "discount_type": "FIXED",
                    "discount_value": 5.0,
                    "display_text": "Sconto fisso 5 €",
                    "active": True,
                },
            ],
        )

        # Unit checks on formatting helpers & context
        assert legal_service.format_italian_date("2026-12-04") == "4 dicembre 2026"
        assert legal_service.format_euro_it(25) == "25,00 €"
        assert legal_service.format_number_it(10.0) == "10"
        assert legal_service.format_number_it(12.5) == "12,5"

        summary = legal_service.get_loyalty_program_summary()
        tier_codes = [t["code"] for t in summary["redemption_tiers"]]
        assert tier_codes == ["TIER_500", "TIER_1000"]

        # End-to-end HTML check with custom metadata
        app.dependency_overrides.pop(get_current_user, None)
        client = TestClient(app)

        privacy_html = client.get("/legal/privacy-policy").text
        assert "La Triestina S.r.l." in privacy_html
        assert "IT01234567890" in privacy_html
        assert "Via Roma 1, 34100 Trieste (TS)" in privacy_html
        assert "mailto:privacy@latriestina.it" in privacy_html
        assert "mailto:latriestina@pec.it" in privacy_html
        assert "tel:+39 040 123456" in privacy_html
        assert "4 dicembre 2026" in privacy_html

        tos_html = client.get("/legal/terms-of-service").text
        assert "Sconto fisso 5 €" in tos_html
        assert "Sconto 10% (fino a 50 €)" in tos_html
        assert "Sconto Legacy Disattivato" not in tos_html
