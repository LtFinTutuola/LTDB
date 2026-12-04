"""
tests/test_crm_frontend_and_daily_sales.py
------------------------------------------
Test suite for CRM Phase 5 (Frontend SPA & Daily Sales Transaction Partitioning):
1. HTML route /clienti, /customers redirect, unauthenticated login redirect, and sidebar/mobile nav links.
2. Static delivery and responsive rules for customers.css, customers_page.js, and updated vendite.html / sales_page.js.
3. Strict 3-tier RBAC enforcement across all 8 mutating endpoints in customers_router.py (base read-only vs cassa/admin).
4. Enriched GET /api/v1/excel-synchronization/daily-sales payload for single/multi-row transactions,
   2-step confirmation (IDENTIFICATION_PENDING -> IDENTIFICATION_CONFIRMED), OTP discount, and PENDING_ONBOARDING.
5. Node.js syntax check on all modified/created ES modules + unit tests for computeTransactionSpans and 409 structured errors.
"""
from datetime import date
import json
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from src.core.auth import get_current_user
from src.core.request_context import AuthUser, current_user_var
from src.main import app
from src.models.crm import Customer, CustomerStatus, LoyaltyLedgerReason, LoyaltyPointLedger
from src.services.transaction_window_service import cancel_all_window_timers
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _cleanup_timers_and_outbox():
    mock_whatsapp_provider.clear_outbox()
    cancel_all_window_timers()
    yield
    cancel_all_window_timers()
    mock_whatsapp_provider.clear_outbox()


def _create_active_customer(
    db: Session,
    phone: str = "3401112233",
    first_name: str = "Mario",
    last_name: str = "Rossi",
    birth_date: date = date(1985, 6, 15),
    initial_points: int = 0,
) -> Customer:
    cust = Customer(
        phone_number=phone,
        first_name=first_name,
        last_name=last_name,
        birth_date=birth_date,
        address="Via Mazzini 10, Trieste",
        status=CustomerStatus.ACTIVE,
        consent_marketing=True,
        consent_profiling=False,
    )
    db.add(cust)
    db.flush()
    if initial_points != 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=cust.id,
                transaction_id=None,
                points_delta=initial_points,
                reason=LoyaltyLedgerReason.ADMIN_ADJUSTMENT,
            )
        )
    db.commit()
    db.refresh(cust)
    return cust


class TestCrmFrontendRoutesAndAssets:
    """Verifies /clienti HTML rendering, navigation integration, and static CSS/JS assets."""

    def test_clienti_page_renders_shell_modals_and_injected_configs(self, db_session: Session):
        client = TestClient(app)
        res = client.get("/clienti")
        assert res.status_code == 200
        html = res.text

        # Viewport & mobile shell
        assert '<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">' in html
        assert 'id="mobile-topbar"' in html
        assert '<h1 class="mobile-topbar__page-title">Clienti</h1>' in html
        assert 'id="mobile-bottom-nav"' in html

        # Injected globals
        assert "window.__LTDB_CRM_CONFIG__" in html
        assert "window.__LTDB_USER__" in html
        assert '"redemption_tiers"' in html

        # Core CRM page elements & modals
        assert 'id="customers-page"' in html
        assert 'id="customers-table"' in html
        assert 'id="customers-detail-panel"' in html
        assert 'id="btn-new-customer-whatsapp"' in html
        assert 'id="modal-new-onboarding"' in html
        assert 'id="modal-mock-flow"' in html
        assert 'id="modal-confirm-irreversible"' in html

    def test_customers_alias_redirects_to_clienti(self, db_session: Session):
        client = TestClient(app)
        res = client.get("/customers", follow_redirects=False)
        assert res.status_code == 307
        assert res.headers["location"] == "/clienti"

    def test_unauthenticated_clienti_request_redirects_to_login(self, db_session: Session):
        app.dependency_overrides.pop(get_current_user, None)
        client = TestClient(app)
        res = client.get("/clienti", follow_redirects=False)
        assert res.status_code == 303
        assert res.headers["location"] == "/login?next=/clienti"

    def test_sidebar_and_mobile_nav_include_clienti_under_vendite(self, db_session: Session):
        client = TestClient(app)
        for route in ["/vendite", "/clienti", "/magazzino", "/brands", "/categories"]:
            res = client.get(route)
            assert res.status_code == 200
            html = res.text
            idx_vendite = html.find('href="/vendite"')
            idx_clienti = html.find('href="/clienti"')
            idx_magazzino = html.find('href="/magazzino"')
            assert idx_vendite != -1 and idx_clienti != -1 and idx_magazzino != -1
            assert idx_vendite < idx_clienti < idx_magazzino

    def test_crm_and_vendite_static_assets_served(self, db_session: Session):
        client = TestClient(app)

        res_css = client.get("/static/css/customers.css")
        assert res_css.status_code == 200
        assert ".customers-page" in res_css.text
        assert "@media (max-width: 768px)" in res_css.text

        res_js = client.get("/static/js/customers_page.js")
        assert res_js.status_code == 200
        assert "selectCustomer" in res_js.text
        assert "mockCompleteCustomerOnboarding" in res_js.text
        assert "mockWhatsappTap" in res_js.text
        assert "mockQuickReplyOtp" not in res_js.text

        res_vendite = client.get("/vendite")
        assert res_vendite.status_code == 200
        assert '<th class="col-customer">Cliente</th>' in res_vendite.text
        assert "window.__LTDB_SALES_CONFIG__" in res_vendite.text


class TestCrmStrictRolePermissions:
    """Verifies base (read-only) vs cassa (full customer ops) across all 8 mutating CRM endpoints."""

    def test_base_is_strictly_readonly_while_cassa_manages_full_lifecycle(
        self, db_session: Session
    ):
        client = TestClient(app)
        existing_active = _create_active_customer(
            db_session, phone="3407000001", initial_points=1000
        )

        fake_base = AuthUser(
            id="00000000-0000-0000-0000-000000000071",
            username="reader_base",
            role="base",
            token_version=1,
        )
        fake_cassa = AuthUser(
            id="00000000-0000-0000-0000-000000000072",
            username="cashier_user",
            role="cassa",
            token_version=1,
        )

        def set_user(u: AuthUser):
            def _ov():
                current_user_var.set(u)
                return u

            app.dependency_overrides[get_current_user] = _ov
            current_user_var.set(u)

        # 1. Cassa creates a PENDING_ONBOARDING customer first so we can test resend & mock-flow as 'base'
        set_user(fake_cassa)
        onb_res = client.post(
            "/api/v1/customers/onboarding", json={"phone_number": "3407000002"}
        )
        assert onb_res.status_code == 201
        pending_id = onb_res.json()["customer"]["id"]

        # 2. Switch to 'base': GETs succeed, ALL 8 mutating endpoints return 403
        set_user(fake_base)
        assert client.get("/clienti").status_code == 200
        assert client.get("/api/v1/customers").status_code == 200
        assert client.get(f"/api/v1/customers/{existing_active.id}").status_code == 200

        assert (
            client.post(
                "/api/v1/customers/onboarding", json={"phone_number": "3407000003"}
            ).status_code
            == 403
        )
        assert (
            client.post(f"/api/v1/customers/{pending_id}/resend-whatsapp").status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/customers/{pending_id}/mock-complete-onboarding",
                json={
                    "first_name": "Anna",
                    "last_name": "Bianchi",
                    "birth_date": "1990-05-10",
                    "address": "Via Giulia 5, Trieste",
                    "terms_accepted": True,
                    "consent_marketing": True,
                    "consent_profiling": False,
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/customers/{existing_active.id}/mock-whatsapp-tap",
                json={"button_payload": "SHOW_DISCOUNTS"},
            ).status_code
            == 403
        )
        assert (
            client.get(f"/api/v1/customers/{existing_active.id}/mock-outbox").status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/customers/{existing_active.id}", json={"address": "Via Nuova 1"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/customers/{existing_active.id}/points-adjustment",
                json={"points_delta": 10},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/customers/merge",
                json={
                    "source_customer_id": pending_id,
                    "target_customer_id": existing_active.id,
                },
            ).status_code
            == 403
        )
        assert (
            client.post(f"/api/v1/customers/{existing_active.id}/anonymize").status_code
            == 403
        )

        # 3. Switch back to 'cassa': resend, mock-complete-onboarding, and mock-whatsapp-tap succeed
        set_user(fake_cassa)
        assert (
            client.post(f"/api/v1/customers/{pending_id}/resend-whatsapp").status_code
            == 200
        )
        act_res = client.post(
            f"/api/v1/customers/{pending_id}/mock-complete-onboarding",
            json={
                "first_name": "anna",
                "last_name": "bianchi",
                "birth_date": "1990-05-10",
                "address": "via giulia 5, trieste",
                "terms_accepted": True,
                "consent_marketing": True,
                "consent_profiling": True,
            },
        )
        assert act_res.status_code == 200
        assert act_res.json()["status"] == "ACTIVE"
        assert act_res.json()["first_name"] == "Anna"

        tap_res = client.post(
            f"/api/v1/customers/{existing_active.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        assert tap_res.status_code == 200
        assert tap_res.json()["action"] == "discount_menu_sent"


class TestDailySalesTransactionEnrichment:
    """Verifies GET /api/v1/excel-synchronization/daily-sales enriches rows with Transaction & Customer data."""

    def test_daily_sales_returns_transaction_and_customer_partition_metadata(
        self, db_session: Session
    ):
        client = TestClient(app)
        target_day = "2026-11-24"
        cust = _create_active_customer(
            db_session,
            phone="3408889990",
            first_name="Elena",
            last_name="Conti",
            birth_date=date(1988, 11, 25),  # Within +/- 3 days of 2026-11-24 -> birthday window active!
            initial_points=600,
        )

        # Customer pre-activates available discounts via WhatsApp "Mostra i miei sconti"
        show_resp = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )
        assert show_resp.status_code == 200
        assert show_resp.json()["action"] == "discount_menu_sent"

        # 1st push from Excel:
        # - Row 10: anonymous sale (no phone)
        # - Rows 11 & 12: contiguous multi-row receipt for Elena Conti (1st save -> IDENTIFICATION_PENDING)
        # - Row 13: brand-new phone number -> auto PENDING_ONBOARDING (immediate confirmation with frozen points)
        push_payload_1 = {
            "date": target_day,
            "rows": [
                {
                    "excel_row_index": 10,
                    "excel_file_column": 0,
                    "starting_price": 50.0,
                    "selling_price": 50.0,
                    "is_exchange": False,
                    "raw_article_code": "ANON-1",
                },
                {
                    "excel_row_index": 11,
                    "excel_file_column": 1,
                    "starting_price": 120.0,
                    "selling_price": 100.0,
                    "is_exchange": False,
                    "raw_article_code": "ELENA-1",
                    "phone_number": "3408889990",
                },
                {
                    "excel_row_index": 12,
                    "excel_file_column": 2,
                    "starting_price": 80.0,
                    "selling_price": 80.0,
                    "is_exchange": False,
                    "raw_article_code": "ELENA-2",
                    "phone_number": "3408889990",
                },
                {
                    "excel_row_index": 13,
                    "excel_file_column": 3,
                    "starting_price": 45.0,
                    "selling_price": 45.0,
                    "is_exchange": False,
                    "raw_article_code": "NEW-CUST-1",
                    "phone_number": "3479990001",
                },
            ],
        }
        res_push_1 = client.post("/api/v1/excel-synchronization/push-batch", json=push_payload_1)
        assert res_push_1.status_code == 200

        daily_1 = client.get(
            f"/api/v1/excel-synchronization/daily-sales?target_date={target_day}"
        ).json()["data"]
        assert len(daily_1) == 4

        # Row 10: no transaction
        assert daily_1[0]["excel_row_index"] == 10
        assert daily_1[0]["transaction_id"] is None
        assert daily_1[0]["transaction"] is None

        # Rows 11 & 12: shared transaction in IDENTIFICATION_PENDING
        assert daily_1[1]["transaction_id"] is not None
        assert daily_1[1]["transaction_id"] == daily_1[2]["transaction_id"]
        tx_pending = daily_1[1]["transaction"]
        assert tx_pending["identification_status"] == "IDENTIFICATION_PENDING"
        assert tx_pending["window_open"] is False
        assert tx_pending["items_count"] == 2
        assert tx_pending["customer"]["id"] == cust.id
        assert tx_pending["customer"]["display_name"] == "Elena Conti"
        assert tx_pending["customer"]["is_birthday_window_active"] is True

        # Row 13: new PENDING_ONBOARDING customer (points deferred until closure)
        tx_new = daily_1[3]["transaction"]
        assert tx_new is not None
        assert tx_new["identification_status"] == "IDENTIFICATION_CONFIRMED"
        assert tx_new["points_net_delta"] == 0
        assert tx_new["customer"]["status"] == "PENDING_ONBOARDING"
        assert tx_new["customer"]["display_name"] == "In attesa di compilazione..."

        # 2nd push on rows 11 & 12 (2nd Ctrl+S confirms Elena's transaction and opens the 120s window!)
        res_push_2 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": target_day, "rows": push_payload_1["rows"][1:3]},
        )
        assert res_push_2.status_code == 200

        # Customer taps Quick Reply button on WhatsApp to redeem TIER_500_5PCT (5% of full list 120+80=200 EUR = 10.00 EUR)
        redeem_resp = client.post(
            f"/api/v1/customers/{cust.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert redeem_resp.status_code == 200
        assert redeem_resp.json()["action"] == "discount_redeemed"

        daily_2 = client.get(
            f"/api/v1/excel-synchronization/daily-sales?target_date={target_day}"
        ).json()["data"]
        tx_conf = daily_2[1]["transaction"]
        assert tx_conf["identification_status"] == "IDENTIFICATION_CONFIRMED"
        assert tx_conf["window_open"] is True
        assert tx_conf["loyalty_discount_amount"] == 10.0
        assert tx_conf["net_payable"] == 170.0
        # While open, points are deferred until closure
        assert tx_conf["points_redeemed_total"] == 0
        assert tx_conf["points_earned_total"] == 0

        # Close transaction -> points finalized: -500 redemption + 170 base + 170 birthday bonus = -160 net
        close_res = client.post(f"/api/v1/transactions/{tx_conf['id']}/close")
        assert close_res.status_code == 200
        daily_3 = client.get(
            f"/api/v1/excel-synchronization/daily-sales?target_date={target_day}"
        ).json()["data"]
        tx_closed = daily_3[1]["transaction"]
        assert tx_closed["window_open"] is False
        assert tx_closed["points_redeemed_total"] == 500
        assert tx_closed["points_earned_total"] == 340
        assert tx_closed["points_net_delta"] == -160
        assert tx_closed["customer"]["points_balance"] == 440  # 600 - 160


class TestFrontendJsModulesAndPartitionLogic:
    """Validates JS syntax and unit-tests computeTransactionSpans & api.js 409 conflict parsing in Node."""

    def test_js_modules_syntax_and_transaction_spans_logic(self):
        node_bin = shutil.which("node")
        if not node_bin:
            pytest.skip("Node.js is not installed on system")

        for js_file in [
            "src/static/js/api.js",
            "src/static/js/customers_page.js",
            "src/static/js/sales_page.js",
            "src/static/js/settings_page.js",
        ]:
            chk = subprocess.run([node_bin, "--check", js_file], capture_output=True, text=True)
            assert chk.returncode == 0, f"SyntaxError in {js_file}: {chk.stderr}"

        node_script = """
        // Minimal browser stubs so sales_page.js & api.js can be imported in Node
        const dummyEl = {
            addEventListener() {},
            querySelector() { return null; },
            querySelectorAll() { return []; },
            style: {},
            classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
            dataset: {},
        };
        globalThis.window = {
            location: { pathname: '/vendite', search: '', href: 'http://localhost/vendite', replace() {} },
            innerWidth: 1280,
            history: { replaceState() {} },
        };
        globalThis.document = {
            getElementById() { return dummyEl; },
            querySelector() { return dummyEl; },
            querySelectorAll() { return []; },
            addEventListener() {},
            createElement() { return dummyEl; },
            body: { appendChild() {}, style: {} },
        };
        globalThis.IntersectionObserver = class { observe() {} unobserve() {} };

        const { computeTransactionSpans } = await import('./src/static/js/sales_page.js');
        const api = await import('./src/static/js/api.js');

        // 1. Test computeTransactionSpans across mixed rows
        const spans = computeTransactionSpans([
            { id: '1', transaction_id: null },
            { id: '2', transaction_id: 'tx-A' },
            { id: '3', transaction_id: 'tx-A' },
            { id: '4', transaction_id: 'tx-A' },
            { id: '5', transaction_id: 'tx-B' },
            { id: '6', transaction_id: null },
        ]);

        if (spans[0].spanCount !== 1 || spans[0].groupRole !== null) throw new Error('Row 0 failed');
        if (spans[1].spanCount !== 3 || spans[1].groupRole !== 'start' || spans[1].groupEndRow !== 3) throw new Error('Row 1 failed');
        if (spans[2].spanCount !== 0 || spans[2].groupRole !== 'mid' || spans[2].groupStartRow !== 1) throw new Error('Row 2 failed');
        if (spans[3].spanCount !== 0 || spans[3].groupRole !== 'end' || spans[3].groupEndRow !== 3) throw new Error('Row 3 failed');
        if (spans[4].spanCount !== 1 || spans[4].groupRole !== 'single') throw new Error('Row 4 failed');
        if (spans[5].spanCount !== 1 || spans[5].groupRole !== null) throw new Error('Row 5 failed');

        // 2. Test api.startCustomerOnboarding structured 409 Conflict handling
        globalThis.fetch = async () => ({
            ok: false,
            status: 409,
            headers: { get: () => 'application/json' },
            async json() {
                return {
                    detail: {
                        message: 'Esiste già un profilo cliente (ACTIVE) associato al numero 3401112233',
                        existing_customer: { id: 'cust-123', status: 'ACTIVE' },
                    },
                };
            },
        });

        let caught = null;
        try {
            await api.startCustomerOnboarding('+39 340 1112233');
        } catch (err) {
            caught = err;
        }
        if (!caught || caught.status !== 409) throw new Error('Expected 409 error status');
        if (!caught.message.includes('3401112233')) throw new Error('Expected sanitized detail.message: ' + caught.message);
        if (!caught.detailData || caught.detailData.existing_customer.id !== 'cust-123') {
            throw new Error('Expected detailData.existing_customer to be preserved');
        }
        console.log('ALL_JS_ASSERTIONS_OK');
        """
        res = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"JS unit test failed: {res.stderr}"
        assert "ALL_JS_ASSERTIONS_OK" in res.stdout

    def test_clienti_consents_are_readonly_and_discounts_banner_always_shown(self):
        from pathlib import Path

        client = TestClient(app)
        res = client.get("/clienti")
        assert res.status_code == 200
        html = res.text
        assert 'id="edit-consent-marketing" disabled' in html
        assert 'id="edit-consent-profiling" disabled' in html

        js_src = (
            Path(__file__).resolve().parents[1] / "src" / "static" / "js" / "customers_page.js"
        ).read_text(encoding="utf-8")
        assert "dom.editConsentMkt.disabled = true;" in js_src
        assert "dom.editConsentProf.disabled = true;" in js_src
        assert "if (!discounts.length && !isMock) return;" not in js_src
        assert "Sconti pre-attivati (WhatsApp):" in js_src

    def test_inline_customer_resolution_and_phone_normalization_in_node(self):
        node_bin = shutil.which("node")
        if not node_bin:
            pytest.skip("Node.js is not installed on system")

        node_script = """
        const dummyEl = {
            addEventListener() {},
            querySelector() { return null; },
            querySelectorAll() { return []; },
            style: {},
            classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
            dataset: {},
        };
        globalThis.window = {
            location: { pathname: '/vendite', search: '', href: 'http://localhost/vendite', replace() {} },
            innerWidth: 1280,
            history: { replaceState() {} },
        };
        globalThis.document = {
            getElementById() { return dummyEl; },
            querySelector() { return dummyEl; },
            querySelectorAll() { return []; },
            addEventListener() {},
            createElement() { return dummyEl; },
            body: { appendChild() {}, style: {} },
        };
        globalThis.IntersectionObserver = class { observe() {} unobserve() {} };

        const {
            normalizeCustomerSearchDigits,
            resolveInlineCustomerForSubmit,
        } = await import('./src/static/js/sales_page.js');

        // 1. normalizeCustomerSearchDigits
        if (normalizeCustomerSearchDigits('3801464068') !== '3801464068') throw new Error('Plain phone failed');
        if (normalizeCustomerSearchDigits('380 146 4068') !== '3801464068') throw new Error('Spaced phone failed');
        if (normalizeCustomerSearchDigits('+39 380 146 4068') !== '3801464068') throw new Error('+39 phone failed');
        if (normalizeCustomerSearchDigits('0039 3801464068') !== '3801464068') throw new Error('0039 phone failed');
        if (normalizeCustomerSearchDigits('393801464068') !== '3801464068') throw new Error('12-digit 39 phone failed');
        if (normalizeCustomerSearchDigits('3921234567') !== '3921234567') throw new Error('10-digit 392 mobile must not be stripped');

        const luca = { id: 'cust-luca', first_name: 'Luca', last_name: 'Sarti', phone_number: '3801464068' };
        const luca2 = { id: 'cust-luca2', first_name: 'Luca', last_name: 'Sartini', phone_number: '38014640689' };
        const giulia1 = { id: 'cust-g1', first_name: 'Giulia', last_name: 'Verdi', phone_number: '3408880001' };
        const giulia2 = { id: 'cust-g2', first_name: 'Giulia', last_name: 'Verdi', phone_number: '3408880002' };

        // 2. Empty query -> anonymous sale ('none')
        let fetchCount = 0;
        const mockFetch = (list) => async () => { fetchCount += 1; return list; };
        const resNone = await resolveInlineCustomerForSubmit(
            { customer_query: '   ', selected_customer: null, customer_search_query: '', customer_search_results: [] },
            mockFetch([luca])
        );
        if (resNone.status !== 'none' || resNone.customer !== null || fetchCount !== 0) {
            throw new Error('Empty query should return none without fetching');
        }

        // 3. Cached single match (user typed phone, saw dropdown, clicked Save directly)
        const draftCached = {
            customer_query: '3801464068',
            customer_search_query: '3801464068',
            customer_search_results: [luca],
            selected_customer: null,
        };
        const resCached = await resolveInlineCustomerForSubmit(draftCached, mockFetch([]));
        if (resCached.status !== 'selected' || resCached.customer.id !== 'cust-luca' || draftCached.selected_customer.id !== 'cust-luca' || fetchCount !== 0) {
            throw new Error('Cached single match should auto-select without re-fetching');
        }

        // 4. Unfetched query (user pressed Enter / Save before 200ms debounce elapsed)
        const draftFast = {
            customer_query: '+39 380 146 4068',
            customer_search_query: '',
            customer_search_results: [],
            selected_customer: null,
        };
        const resFast = await resolveInlineCustomerForSubmit(draftFast, mockFetch([luca]));
        if (resFast.status !== 'selected' || resFast.customer.id !== 'cust-luca' || fetchCount !== 1) {
            throw new Error('Fast submit before debounce should fetch and auto-select single match');
        }

        // 5. Multiple matches with exact normalized phone disambiguation
        const draftExactPhone = {
            customer_query: '+39 380 146 4068',
            customer_search_query: '+39 380 146 4068',
            customer_search_results: [luca, luca2],
            selected_customer: null,
        };
        const resExactPhone = await resolveInlineCustomerForSubmit(draftExactPhone, mockFetch([]));
        if (resExactPhone.status !== 'selected' || resExactPhone.customer.id !== 'cust-luca') {
            throw new Error('Exact phone match among multiple candidates should auto-select');
        }

        // 6. Multiple matches with exact full name disambiguation
        const draftExactName = {
            customer_query: 'luca sarti',
            customer_search_query: 'luca sarti',
            customer_search_results: [luca, luca2],
            selected_customer: null,
        };
        const resExactName = await resolveInlineCustomerForSubmit(draftExactName, mockFetch([]));
        if (resExactName.status !== 'selected' || resExactName.customer.id !== 'cust-luca') {
            throw new Error('Exact full name match among multiple candidates should auto-select');
        }

        // 7. Truly ambiguous matches -> must NOT drop customer silently
        const draftAmb = {
            customer_query: 'Giulia Verdi',
            customer_search_query: 'Giulia Verdi',
            customer_search_results: [giulia1, giulia2],
            selected_customer: null,
        };
        const resAmb = await resolveInlineCustomerForSubmit(draftAmb, mockFetch([]));
        if (resAmb.status !== 'ambiguous' || resAmb.customer !== null || draftAmb.selected_customer !== null) {
            throw new Error('Ambiguous matches must return ambiguous');
        }

        // 8. Not found -> must NOT drop customer silently
        const draftNotFound = {
            customer_query: '3499998888',
            customer_search_query: '',
            customer_search_results: [],
            selected_customer: null,
        };
        const resNotFound = await resolveInlineCustomerForSubmit(draftNotFound, mockFetch([]));
        if (resNotFound.status !== 'not_found' || resNotFound.customer !== null) {
            throw new Error('Unmatched query must return not_found');
        }

        console.log('INLINE_RESOLUTION_TESTS_OK');
        """
        res = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"JS resolution test failed: {res.stderr}"
        assert "INLINE_RESOLUTION_TESTS_OK" in res.stdout

    def test_customer_phone_search_supports_partial_39_and_real_392_prefixes(
        self, db_session: Session
    ):
        client = TestClient(app)
        c_luca = _create_active_customer(
            db_session, phone="3801464068", first_name="Luca", last_name="Sarti"
        )
        c_wind = _create_active_customer(
            db_session, phone="3921234567", first_name="Marco", last_name="Neri"
        )

        # Standard, formatted, +39, 0039, full 39, AND partial 39 without '+' (<=10 digits)
        for q in [
            "3801464068",
            "380 146 4068",
            "+39 380 146 4068",
            "00393801464068",
            "393801464068",
            "3938014",
        ]:
            resp = client.get("/api/v1/customers", params={"q": q})
            assert resp.status_code == 200
            ids = [item["id"] for item in resp.json()]
            assert c_luca.id in ids, f"Expected Luca Sarti to match query '{q}'"

        # Real Italian 392 mobile prefix still matches both partially and fully
        for q in ["3921234", "3921234567", "+39 392 123 4567"]:
            resp = client.get("/api/v1/customers", params={"q": q})
            assert resp.status_code == 200
            ids = [item["id"] for item in resp.json()]
            assert c_wind.id in ids, f"Expected Marco Neri (392...) to match query '{q}'"

    def test_excel_inline_draft_and_filler_row_helpers_in_node(self):
        node_bin = shutil.which("node")
        if not node_bin:
            pytest.skip("Node.js is not installed on system")

        node_script = """
        const dummyEl = {
            addEventListener() {},
            querySelector() { return null; },
            querySelectorAll() { return []; },
            style: {},
            classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
            dataset: {},
        };
        globalThis.window = {
            location: { pathname: '/vendite', search: '', href: 'http://localhost/vendite', replace() {} },
            innerWidth: 1280,
            history: { replaceState() {} },
            __LTDB_SALES_CONFIG__: { excel_start_row: 3 },
        };
        globalThis.document = {
            getElementById() { return dummyEl; },
            querySelector() { return dummyEl; },
            querySelectorAll() { return []; },
            addEventListener() {},
            createElement() { return dummyEl; },
            body: { appendChild() {}, style: {} },
        };
        globalThis.IntersectionObserver = class { observe() {} unobserve() {} };

        const {
            createEmptyInlineDraftRow,
            isInlineDraftRowEdited,
            hasInlineDraftContent,
            getNextProgressiveRowNumber,
            computeFillerRowLayout,
            computeFillerRowCount,
            removeInlineDraftRowFromList,
            shouldDeleteDraftRowOnArrowUp,
            createExistingSaleEditDraft,
            buildPayloadItemFromDraftRow,
        } = await import('./src/static/js/sales_page.js');

        // 1. Empty vs edited row detection
        const emptyRow = createEmptyInlineDraftRow();
        if (isInlineDraftRowEdited(emptyRow)) throw new Error('Empty row should not be edited');
        if (hasInlineDraftContent([emptyRow], { customer_query: '', selected_customer: null })) {
            throw new Error('Empty draft should not have content');
        }

        const priceRow = { ...emptyRow, selling_price: '89.50', excel_file_column: 0 };
        if (!isInlineDraftRowEdited(priceRow)) throw new Error('Row with price should be edited');
        if (!hasInlineDraftContent([priceRow], { customer_query: '', selected_customer: null })) {
            throw new Error('Draft with edited row should have content');
        }

        if (!hasInlineDraftContent([emptyRow], { customer_query: 'Mario', selected_customer: null })) {
            throw new Error('Draft with customer query should have content');
        }

        // 2. Progressive row numbering (empty falls back to excel_start_row; non-empty uses max + 1)
        if (getNextProgressiveRowNumber([]) !== 3) {
            throw new Error('Empty sales should start at configured excel_start_row=3');
        }
        if (getNextProgressiveRowNumber([{ excel_row_index: 2 }, { excel_row_index: 9 }]) !== 10) {
            throw new Error('Should continue at max(excel_row_index) + 1 = 10');
        }
        if (getNextProgressiveRowNumber([{}, {}]) !== 3) {
            throw new Error('Fallback positional indexing failed');
        }

        // 3. Filler row layout fills all the way past the bottom of the frame with full 40px rows (scrollable even with 0 sales)
        const layout700 = computeFillerRowLayout(700, 34, 40);
        const totalFillerH700 = layout700.fullRows * 40 + layout700.tailHeight;
        if (layout700.fullRows !== 16 || totalFillerH700 <= (700 - 34 - 40)) {
            throw new Error('Expected 16 full 40px filler rows (640px > 626px) for 700px container, got ' + JSON.stringify(layout700));
        }
        const layoutActive = computeFillerRowLayout(700, 34, 88);
        if (layoutActive.fullRows !== 15) {
            throw new Error('Active bar should shrink filler rows to 15, got ' + layoutActive.fullRows);
        }
        const fillers700 = computeFillerRowCount(700, 1, false);
        const fillers1200 = computeFillerRowCount(1200, 1, false);
        if (fillers1200 <= fillers700) throw new Error('Taller viewport should require more filler rows');
        const fillersSmall = computeFillerRowCount(200, 1, true);
        if (fillersSmall !== 2) throw new Error('200px viewport with 88px active block must fit 2 full rows, got ' + fillersSmall);

        // 4. Individual row deletion (including row 0 in a multi-row draft without closing the transaction)
        const rowA = { ...emptyRow, selling_price: '100', excel_file_column: 0 };
        const rowB = { ...emptyRow, selling_price: '50', excel_file_column: 2 };
        const rowC = { ...emptyRow, selling_price: '25', excel_file_column: 1 };

        const delFirst = removeInlineDraftRowFromList([rowA, rowB], 0);
        if (delFirst.resetAll || delFirst.rows.length !== 1 || delFirst.rows[0].selling_price !== '50' || delFirst.nextFocusRow !== 0) {
            throw new Error('Deleting row 0 from multi-row draft must keep remaining row(s) open');
        }
        const delMid = removeInlineDraftRowFromList([rowA, rowB, rowC], 1);
        if (delMid.resetAll || delMid.rows.length !== 2 || delMid.rows[0].selling_price !== '100' || delMid.rows[1].selling_price !== '25') {
            throw new Error('Deleting middle row must remove only that row');
        }
        const delSole = removeInlineDraftRowFromList([rowA], 0);
        if (!delSole.resetAll || delSole.rows.length !== 1 || isInlineDraftRowEdited(delSole.rows[0])) {
            throw new Error('Deleting the sole draft row must reset to idle empty row');
        }

        // 5. ArrowUp deletes ONLY completely empty rows in multi-row drafts (never edited rows, never sole row, never col 11)
        if (!shouldDeleteDraftRowOnArrowUp([rowA, emptyRow], 1, 2)) {
            throw new Error('ArrowUp on empty row 1 must delete row 1');
        }
        if (!shouldDeleteDraftRowOnArrowUp([emptyRow, rowB], 0, 1)) {
            throw new Error('ArrowUp on empty row 0 in multi-row draft must delete row 0');
        }
        if (shouldDeleteDraftRowOnArrowUp([rowA, rowB], 1, 2)) {
            throw new Error('ArrowUp on edited row must NOT delete it');
        }
        if (shouldDeleteDraftRowOnArrowUp([emptyRow], 0, 1)) {
            throw new Error('ArrowUp on sole row must NOT delete it');
        }
        if (shouldDeleteDraftRowOnArrowUp([emptyRow, rowB], 0, 11)) {
            throw new Error('ArrowUp on shared customer column (11) must NOT delete row 0');
        }

        // 6. Existing sale edit draft initialization
        const editDraft = createExistingSaleEditDraft({
            starting_price: 120,
            selling_price: 95.5,
            excel_file_column: 3,
            raw_article_code: 'BAG-01',
        });
        if (
            editDraft.starting_price !== '120' ||
            editDraft.selling_price !== '95.5' ||
            editDraft.excel_file_column !== 3 ||
            editDraft.raw_article_code !== 'BAG-01'
        ) {
            throw new Error('createExistingSaleEditDraft did not map sale fields properly');
        }

        // 7. Avoid negative discounts: if PL < category price, PL is automatically raised to match category price
        const raisedPL = buildPayloadItemFromDraftRow({
            starting_price: '80',
            selling_price: '100',
            excel_file_column: 0,
            raw_article_code: '',
        });
        if (raisedPL.starting_price !== 100 || raisedPL.selling_price !== 100 || raisedPL.is_exchange) {
            throw new Error('Expected PL=80 with B=100 to auto-adjust PL to 100, got ' + JSON.stringify(raisedPL));
        }
        // Valid discount (PL > category price) is preserved untouched
        const validDiscount = buildPayloadItemFromDraftRow({
            starting_price: '100',
            selling_price: '80',
            excel_file_column: 1,
            raw_article_code: '',
        });
        if (validDiscount.starting_price !== 100 || validDiscount.selling_price !== 80) {
            throw new Error('Valid discount (PL=100, selling=80) must be preserved, got ' + JSON.stringify(validDiscount));
        }
        // Exchange/return with |PL| < |selling_price| also raises |PL|
        const raisedExchange = buildPayloadItemFromDraftRow({
            starting_price: '-60',
            selling_price: '-90',
            excel_file_column: 2,
            raw_article_code: '',
        });
        if (raisedExchange.starting_price !== -90 || raisedExchange.selling_price !== -90 || !raisedExchange.is_exchange) {
            throw new Error('Exchange with PL=-60 and selling=-90 must adjust PL to -90, got ' + JSON.stringify(raisedExchange));
        }

        console.log('EXCEL_UX_HELPERS_OK');
        """
        res = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"Excel UX JS helper test failed: {res.stderr}"
        assert "EXCEL_UX_HELPERS_OK" in res.stdout

