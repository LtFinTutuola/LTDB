"""
tests/test_phase4_excel_crm_phase2.py
-------------------------------------
End-to-end test suite for Excel CRM Synchronization (Part 2 — Split Receipts, Automatic
Percentage Recalculation on Open Windows, Phone Lock, and Closed-Transaction Price Edits):
1. Split multi-row receipts across partial saves (`Ctrl+S`), contiguous transaction bridging,
   window timer reset, `pre_loyalty_selling_price` snapshot restoration, and automatic percentage
   discount recalculation (Option A) without duplicating `DISCOUNT_REDEMPTION` or `PURCHASE_EARN`.
2. Pre-confirmation phone corrections (`IDENTIFICATION_PENDING` and `PENDING_ONBOARDING` unlinking)
   and open-window post-confirmation Col O lock + restoration in `full_state`.
3. Manual Excel price edits on closed `RECONCILED` and discounted sales, preserving GDPR wipe,
   keeping `DISCOUNT_REDEMPTION` immutable, and recording point deltas via `PRICE_CORRECTION`.
"""
from datetime import date, datetime
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from src.main import app
from src.models.crm import (
    Customer,
    CustomerStatus,
    LoyaltyLedgerReason,
    LoyaltyPointLedger,
    Transaction,
)
from src.models.excel_sales import ExcelSale
from src.models.pim import ArticleBlueprint, Brand
from src.models.wms import Article, ArticleStatus, Batch, Supplier
from src.schemas.excel_sales import ExcelSaleStatus
from src.services import excel_synchronization_service
from src.services.transaction_window_service import (
    cancel_all_window_timers,
    close_transaction,
    get_timer_version,
)
from src.services.whatsapp_service import mock_whatsapp_provider


@pytest.fixture(autouse=True)
def _clean_phase4_state():
    """Ensures mock WhatsApp outbox and background window timers are clean per test."""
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
    now = datetime(2026, 11, 23, 10, 0, 0)
    customer = Customer(
        phone_number=phone,
        first_name=first_name,
        last_name=last_name,
        birth_date=birth_date,
        address="Via Roma 10, Trieste",
        status=CustomerStatus.ACTIVE,
        terms_accepted_at=now,
        consent_marketing=True,
        consent_profiling=True,
        consent_updated_at=now,
        retention_expires_at=datetime(2031, 11, 23, 10, 0, 0),
    )
    db.add(customer)
    db.flush()
    if initial_points != 0:
        db.add(
            LoyaltyPointLedger(
                customer_id=customer.id,
                transaction_id=None,
                points_delta=initial_points,
                reason=LoyaltyLedgerReason.ADMIN_ADJUSTMENT,
                created_at=now,
            )
        )
    db.commit()
    db.refresh(customer)
    return customer


def _create_wms_article(db: Session, code: str = "WMS-ART-1") -> Article:
    brand = Brand(name=f"Brand-{code}")
    db.add(brand)
    db.flush()
    bp = ArticleBlueprint(
        brand_id=str(brand.id),
        article_name=f"Articolo {code}",
        description="Test description",
        extended_description="Test extended description",
    )
    db.add(bp)
    db.flush()
    supplier = Supplier(company_name=f"Supplier-{code}")
    db.add(supplier)
    db.flush()
    batch = Batch(
        supplier_id=str(supplier.id),
        delivery_note_number=f"DDT-{code}",
        document_date=date(2026, 11, 1),
    )
    db.add(batch)
    db.flush()
    article = Article(
        article_blueprint_id=str(bp.id),
        batch_id=str(batch.id),
        supplier_code=code,
        colors=["Nero"],
        status=ArticleStatus.AVAILABLE,
    )
    db.add(article)
    db.commit()
    db.refresh(article)
    return article


class TestMacroArea2SplitReceiptAndDiscountRecalculation:
    """Split multi-row receipts across partial saves, automatic percentage recalculation & ledger anti-duplication."""

    def test_split_receipt_pending_onboarding_merges_without_second_onboarding_message(
        self, db_session: Session
    ):
        client = TestClient(app)

        res1 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 60.0,
                        "selling_price": 60.0,
                        "phone_number": "3408001001",
                    },
                    {
                        "excel_row_index": 3,
                        "excel_file_column": 1,
                        "starting_price": 40.0,
                        "selling_price": 40.0,
                        "phone_number": "3408001001",
                    },
                ],
            },
        )
        assert res1.status_code == 200
        onboarding_msgs = [
            m for m in mock_whatsapp_provider.outbox if m.get("type") == "onboarding_flow"
        ]
        assert len(onboarding_msgs) == 1

        # 2nd Save: cashier adds contiguous row 4 with same phone while window is open
        res2 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 4,
                        "excel_file_column": 2,
                        "starting_price": 50.0,
                        "selling_price": 50.0,
                        "phone_number": "3408001001",
                    }
                ],
            },
        )
        assert res2.status_code == 200
        rows_map = {r["excel_row_index"]: r for r in res2.json()["full_state"]["rows"]}
        assert set(rows_map.keys()) == {2, 3, 4}
        assert all(
            r["col_p_status"] == "📱 In attesa registrazione WhatsApp..."
            for r in rows_map.values()
        )

        onboarding_msgs_after = [
            m for m in mock_whatsapp_provider.outbox if m.get("type") == "onboarding_flow"
        ]
        assert len(onboarding_msgs_after) == 1

        customer = db_session.query(Customer).filter(Customer.phone_number == "3408001001").one()
        txs = db_session.query(Transaction).filter(Transaction.customer_id == customer.id).all()
        assert len(txs) == 1
        assert sorted(r.excel_row_index for r in txs[0].excel_sales) == [2, 3, 4]
        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 0
        assert close_transaction(db_session, str(txs[0].id), reason="TIMEOUT") is True
        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 150

    def test_split_receipt_with_already_redeemed_discount_recalculates_percentage_and_resets_timer(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3408001002",
            first_name="Giulia",
            last_name="Verdi",
            initial_points=600,
        )

        # Pre-activate TIER_500_5PCT (5% max 25 EUR)
        client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )

        initial_rows = [
            {
                "excel_row_index": 10,
                "excel_file_column": 0,
                "starting_price": 60.0,
                "selling_price": 60.0,
                "phone_number": "3408001002",
            },
            {
                "excel_row_index": 11,
                "excel_file_column": 0,
                "starting_price": 40.0,
                "selling_price": 40.0,
                "phone_number": "3408001002",
            },
        ]
        # 1st & 2nd Save -> confirm transaction (100 EUR) and open window
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": initial_rows})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": initial_rows})

        # Customer taps DISC:TIER_500_5PCT on WhatsApp -> 5% of 100 EUR = 5.00 EUR (57.00 + 38.00 = 95.00)
        tap_res = client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )
        assert tap_res.status_code == 200
        assert tap_res.json()["action"] == "discount_redeemed"

        tx = db_session.query(Transaction).filter(Transaction.customer_id == customer.id).one()
        v_after_redeem = get_timer_version(str(tx.id))
        assert v_after_redeem is not None

        # Split Receipt while window is still open: cashier adds row 12 (100.00 EUR)
        # Option A: pre-loyalty prices [60, 40] are restored via snapshot, new cart = 200.00 EUR,
        # 5% of 200.00 = 10.00 EUR -> rows become [57.00, 38.00, 95.00] (net 190.00 EUR)!
        res3 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 12,
                        "excel_file_column": 1,
                        "starting_price": 100.0,
                        "selling_price": 100.0,
                        "phone_number": "3408001002",
                    }
                ],
            },
        )
        assert res3.status_code == 200
        rows_map = {r["excel_row_index"]: r for r in res3.json()["full_state"]["rows"]}
        assert set(rows_map.keys()) == {10, 11, 12}
        assert Decimal(str(rows_map[10]["selling_price"])) == Decimal("57.00")
        assert Decimal(str(rows_map[11]["selling_price"])) == Decimal("38.00")
        assert Decimal(str(rows_map[12]["selling_price"])) == Decimal("95.00")

        v_after_split = get_timer_version(str(tx.id))
        assert v_after_split > v_after_redeem

        # While open, ledger has 0 entries for this tx; on closure: ONLY 1 DISCOUNT_REDEMPTION (-500) + PURCHASE_EARN (+190) = 290 pt
        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 600
        assert close_transaction(db_session, str(tx.id), reason="TIMEOUT") is True

        detail = client.get(f"/api/v1/customers/{customer.id}").json()
        assert detail["points_balance"] == 290
        tx_entries = [
            e for e in detail["loyalty_ledger"] if e["transaction_id"] == str(tx.id)
        ]
        redemption_entries = [e for e in tx_entries if e["reason"] == "DISCOUNT_REDEMPTION"]
        assert len(redemption_entries) == 1
        assert redemption_entries[0]["points_delta"] == -500

    def test_bridging_two_open_contiguous_blocks_consolidates_into_single_transaction(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3408001003",
            first_name="Luca",
            last_name="Neri",
            initial_points=0,
        )

        rows_gap = [
            {"excel_row_index": 2, "excel_file_column": 0, "starting_price": 50.0, "selling_price": 50.0, "phone_number": "3408001003"},
            {"excel_row_index": 3, "excel_file_column": 0, "starting_price": 30.0, "selling_price": 30.0, "phone_number": None},
            {"excel_row_index": 4, "excel_file_column": 0, "starting_price": 40.0, "selling_price": 40.0, "phone_number": "3408001003"},
        ]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": rows_gap})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": rows_gap})

        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 0

        # Cashier fills customer's phone on intermediate Row 3 -> consolidates into single open transaction
        res_bridge = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 3,
                        "excel_file_column": 0,
                        "starting_price": 30.0,
                        "selling_price": 30.0,
                        "phone_number": "3408001003",
                    }
                ],
            },
        )
        assert res_bridge.status_code == 200
        open_txs = (
            db_session.query(Transaction)
            .filter(Transaction.customer_id == customer.id, Transaction.closed_at.is_(None))
            .all()
        )
        assert len(open_txs) == 1
        assert sorted(r.excel_row_index for r in open_txs[0].excel_sales) == [2, 3, 4]
        assert close_transaction(db_session, str(open_txs[0].id), reason="TIMEOUT") is True
        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 120


class TestMacroArea2PhoneErrorsAndPostConfirmationLock:
    """Pre-confirmation unlinking and open-window post-confirmation Col O lock."""

    def test_pre_confirmation_phone_correction_unlinks_provisional_tx_and_cleans_frozen_points(
        self, db_session: Session
    ):
        client = TestClient(app)
        cust_a = _create_active_customer(
            db_session, phone="3407001001", first_name="Anna", last_name="Alfa", initial_points=10
        )
        cust_b = _create_active_customer(
            db_session, phone="3407001002", first_name="Bruno", last_name="Beta", initial_points=20
        )

        res1 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 80.0,
                        "selling_price": 80.0,
                        "phone_number": "3407009999",
                    }
                ],
            },
        )
        assert res1.status_code == 200
        wrong_unreg = db_session.query(Customer).filter(Customer.phone_number == "3407009999").one()
        assert client.get(f"/api/v1/customers/{wrong_unreg.id}").json()["points_balance"] == 0

        res2 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 80.0,
                        "selling_price": 80.0,
                        "phone_number": "3407001001",
                    }
                ],
            },
        )
        assert res2.status_code == 200
        row2 = res2.json()["full_state"]["rows"][0]
        assert row2["col_p_status"] == "❓ A. Alfa - Salva per confermare"
        assert row2["identification_pending"] is True
        assert client.get(f"/api/v1/customers/{wrong_unreg.id}").json()["points_balance"] == 0

        res3 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 80.0,
                        "selling_price": 80.0,
                        "phone_number": "3407001002",
                    }
                ],
            },
        )
        assert res3.status_code == 200
        row3 = res3.json()["full_state"]["rows"][0]
        assert row3["col_p_status"] == "❓ B. Beta - Salva per confermare"
        assert db_session.query(Transaction).filter(Transaction.customer_id == cust_a.id).count() == 0

        res4 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 80.0,
                        "selling_price": 80.0,
                        "phone_number": "3407001002",
                    }
                ],
            },
        )
        assert res4.status_code == 200
        row4 = res4.json()["full_state"]["rows"][0]
        assert row4["col_p_status"] == "✅ B. Beta - 20 pt - Salva per chiudere"
        assert row4["identification_pending"] is False
        assert row4["close_on_save"] is True
        assert cust_b.id is not None

    def test_post_confirmation_lock_on_open_window_ignores_phone_edit_and_restores_col_o(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session, phone="3407001005", first_name="Carlo", last_name="Conti", initial_points=50
        )
        other_customer = _create_active_customer(
            db_session, phone="3407001006", first_name="Dario", last_name="Dini", initial_points=0
        )

        row_payload = [
            {
                "excel_row_index": 5,
                "excel_file_column": 0,
                "starting_price": 100.0,
                "selling_price": 100.0,
                "phone_number": "3407001005",
            }
        ]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": row_payload})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": row_payload})

        # Cashier edits Col O on open confirmed row 5 -> ignored, full_state restores 3407001005
        res_edit = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 5,
                        "excel_file_column": 0,
                        "starting_price": 100.0,
                        "selling_price": 100.0,
                        "phone_number": other_customer.phone_number,
                    }
                ],
            },
        )
        assert res_edit.status_code == 200
        s_edit = res_edit.json()["full_state"]["rows"][0]
        assert s_edit["col_o_phone"] == "3407001005"
        assert s_edit["col_p_status"] == "✅ C. Conti - 50 pt - Salva per chiudere"

        # Cashier clears Col O on open confirmed row 5 -> explicitly unlinks customer (TM-09)!
        res_clear = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 5,
                        "excel_file_column": 0,
                        "starting_price": 100.0,
                        "selling_price": 100.0,
                        "phone_number": None,
                    }
                ],
            },
        )
        assert res_clear.status_code == 200
        s_clear = res_clear.json()["full_state"]["rows"][0]
        assert s_clear["col_o_phone"] == ""
        assert s_clear["col_p_status"] == ""
        assert db_session.query(Transaction).filter(Transaction.customer_id == customer.id).count() == 0
        assert customer.id is not None


class TestMacroArea2PriceCorrectionOnClosedAndReconciledSales:
    """Manual Excel price edits on closed RECONCILED & discounted sales -> PRICE_CORRECTION + GDPR wipe intact."""

    def test_manual_price_modification_on_closed_reconciled_and_discounted_sale_writes_price_correction(
        self, db_session: Session
    ):
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3406009001",
            first_name="Elena",
            last_name="Fermi",
            initial_points=600,
        )
        article = _create_wms_article(db_session, code="BORSA-LUX-1")

        client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "SHOW_DISCOUNTS"},
        )

        row_100 = [
            {
                "excel_row_index": 2,
                "excel_file_column": 0,
                "starting_price": 100.0,
                "selling_price": 100.0,
                "raw_article_code": "BORSA-LUX-1",
                "phone_number": "3406009001",
            }
        ]
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": row_100})
        client.post("/api/v1/excel-synchronization/push-batch", json={"date": "2026-11-23", "rows": row_100})

        # Redeem TIER_500_5PCT -> 95.00 EUR, balance = 600 - 500 + 95 = 195 pt
        client.post(
            f"/api/v1/customers/{customer.id}/mock-whatsapp-tap",
            json={"button_payload": "DISC:TIER_500_5PCT"},
        )

        sale_row = db_session.query(ExcelSale).filter(ExcelSale.excel_row_index == 2).one()
        excel_synchronization_service.reconcile_sale(db_session, str(sale_row.id), str(article.id))

        # Close transaction (simulating 120s timeout + GDPR wipe of Col O / Col P)
        close_transaction(db_session, str(sale_row.transaction_id), reason="TIMEOUT")

        # Later in the day (Col O is now blank in Excel after GDPR wipe!), cashier edits price 95 -> 125 (+30 EUR)
        res_edit_up = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 130.0,
                        "selling_price": 125.0,
                        "raw_article_code": "BORSA-LUX-1",
                        "phone_number": None,
                    }
                ],
            },
        )
        assert res_edit_up.status_code == 200
        s_up = res_edit_up.json()["full_state"]["rows"][0]
        # GDPR wipe stays intact (col_o_phone == "", col_p_status == ""), RECONCILED status preserved
        assert s_up["col_o_phone"] == ""
        assert s_up["col_p_status"] == ""

        db_session.refresh(sale_row)
        assert sale_row.status == ExcelSaleStatus.RECONCILED
        assert float(sale_row.selling_price) == 125.0

        # Cashier then lowers price 125 -> 80 (-45 EUR)
        res_edit_down = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-23",
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 90.0,
                        "selling_price": 80.0,
                        "raw_article_code": "BORSA-LUX-1",
                        "phone_number": None,
                    }
                ],
            },
        )
        assert res_edit_down.status_code == 200

        detail = client.get(f"/api/v1/customers/{customer.id}").json()
        assert detail["points_balance"] == 180  # 195 + 30 - 45
        tx_entries = [
            e for e in detail["loyalty_ledger"] if e["transaction_id"] == str(sale_row.transaction_id)
        ]
        redemptions = [e for e in tx_entries if e["reason"] == "DISCOUNT_REDEMPTION"]
        corrections = [e["points_delta"] for e in tx_entries if e["reason"] == "PRICE_CORRECTION"]
        assert len(redemptions) == 1
        assert redemptions[0]["points_delta"] == -500
        assert sorted(corrections) == [-45, 30]

    def test_excel_price_edit_on_ltdb_ui_sales_preserves_transaction_and_links_anonymous_customer(
        self, db_session: Session
    ):
        """
        Regression tests for two LTDB <-> Excel interaction bugs:
        1. Editing the price in Excel of an anonymous LTDB_UI transaction (customer_id=None) OR an open
           customer-linked LTDB_UI transaction (even with blank Col O) must update the price WITHOUT
           detaching the sale from its Transaction (`sale.transaction_id` preserved).
        2. Linking a customer later to an anonymous LTDB_UI transaction via PATCH /api/v1/transactions/{id}
           must set `pii_cleaned = False`, open the redemption window, and emit Col O / Col P in `full_state`.
        """
        client = TestClient(app)
        customer = _create_active_customer(
            db_session,
            phone="3406009999",
            first_name="Giulia",
            last_name="Bianchi",
            initial_points=100,
        )

        # A. Create an anonymous 2-row transaction from LTDB UI
        res_anon = client.post(
            "/api/v1/transactions",
            json={
                "date": "2026-11-24",
                "customer_id": None,
                "items": [
                    {"starting_price": 50.0, "selling_price": 40.0, "excel_file_column": 0},
                    {"starting_price": 30.0, "selling_price": 25.0, "excel_file_column": 1},
                ],
            },
        )
        assert res_anon.status_code == 201
        anon_tx_id = res_anon.json()["id"]

        anon_sales = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.transaction_id == anon_tx_id)
            .order_by(ExcelSale.excel_row_index)
            .all()
        )
        assert len(anon_sales) == 2
        # Mark synced as if forwarder applied full_state to Excel
        for s in anon_sales:
            s.excel_synced = True
            db_session.add(s)
        db_session.commit()

        # Cashier edits row 1's price in Excel (40 -> 35) with blank Col O
        res_edit_anon = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-24",
                "rows": [
                    {
                        "excel_row_index": anon_sales[0].excel_row_index,
                        "excel_file_column": 0,
                        "starting_price": 50.0,
                        "selling_price": 35.0,
                        "phone_number": None,
                    },
                    {
                        "excel_row_index": anon_sales[1].excel_row_index,
                        "excel_file_column": 1,
                        "starting_price": 30.0,
                        "selling_price": 25.0,
                        "phone_number": None,
                    },
                ],
            },
        )
        assert res_edit_anon.status_code == 200
        db_session.refresh(anon_sales[0])
        db_session.refresh(anon_sales[1])
        assert float(anon_sales[0].selling_price) == 35.0
        assert str(anon_sales[0].transaction_id) == anon_tx_id
        assert str(anon_sales[1].transaction_id) == anon_tx_id

        # Link customer to that anonymous transaction (simulating '+ Cliente' button in LTDB UI)
        res_link = client.patch(
            f"/api/v1/transactions/{anon_tx_id}",
            json={"customer_id": customer.id},
        )
        assert res_link.status_code == 200
        db_session.refresh(anon_sales[0])
        db_session.refresh(anon_sales[1])
        assert anon_sales[0].pii_cleaned is False
        assert anon_sales[1].pii_cleaned is False
        assert anon_sales[0].customer_phone == "3406009999"

        # B. Now cashier edits row 1's price in Excel (35 -> 45) while Col O is blank:
        #    MUST preserve transaction link, recalculate points (45 + 25 = 70), and restore Col O in full_state!
        res_edit_linked = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": "2026-11-24",
                "rows": [
                    {
                        "excel_row_index": anon_sales[0].excel_row_index,
                        "excel_file_column": 0,
                        "starting_price": 50.0,
                        "selling_price": 45.0,
                        "phone_number": None,
                    },
                    {
                        "excel_row_index": anon_sales[1].excel_row_index,
                        "excel_file_column": 1,
                        "starting_price": 30.0,
                        "selling_price": 25.0,
                        "phone_number": "3406009999",
                    },
                ],
            },
        )
        assert res_edit_linked.status_code == 200
        db_session.refresh(anon_sales[0])
        assert float(anon_sales[0].selling_price) == 45.0
        assert str(anon_sales[0].transaction_id) == anon_tx_id
        fs_rows = {
            r["excel_row_index"]: r
            for r in res_edit_linked.json()["full_state"]["rows"]
        }
        assert fs_rows[anon_sales[0].excel_row_index]["col_o_phone"] == "3406009999"
        # Close transaction and verify final points balance reflects updated price (45 + 25 = 70)
        res_close = client.post(f"/api/v1/transactions/{anon_tx_id}/close")
        assert res_close.status_code == 200
        cust_detail = client.get(f"/api/v1/customers/{customer.id}").json()
        assert cust_detail["points_balance"] == 170  # 100 initial + 45 + 25

    def test_ui_inline_edit_existing_sale_updates_db_recalculates_loyalty_and_propagates_to_excel(
        self, db_session: Session
    ):
        """
        End-to-end verification of PATCH /api/v1/excel-synchronization/sales/{sale_id}:
        1. Standalone Excel sale: updates prices/column/code in DB and emits updated `full_state` on next heartbeat.
        2. Open customer transaction: updates price, recalculates loyalty, and emits updated `full_state`.
        3. Closed customer transaction: updates price, emits `PRICE_CORRECTION` ledger delta on customer points,
           preserves GDPR wipe (`col_o_phone == ""`), and propagates new price to Excel on next heartbeat.
        4. Unknown sale_id returns 404.
        """
        client = TestClient(app)
        target_date = "2026-11-25"
        customer = _create_active_customer(
            db_session,
            phone="3406008888",
            first_name="Marco",
            last_name="Rossi",
            initial_points=200,
        )

        # 1. Seed a standalone Excel sale (row 2)
        res_push = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 80.0,
                        "selling_price": 70.0,
                        "raw_article_code": "OLD-CODE",
                        "phone_number": None,
                    }
                ],
            },
        )
        assert res_push.status_code == 200
        initial_hash = res_push.json()["full_state"]["state_hash"]
        standalone_sale = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.date == date(2026, 11, 25), ExcelSale.excel_row_index == 2)
            .first()
        )
        assert standalone_sale is not None
        assert standalone_sale.transaction_id is None

        # Edit standalone sale from UI (70 -> 65, col 0 -> col 2, code OLD-CODE -> NEW-CODE)
        res_patch_standalone = client.patch(
            f"/api/v1/excel-synchronization/sales/{standalone_sale.id}",
            json={
                "starting_price": 80.0,
                "selling_price": 65.0,
                "excel_file_column": 2,
                "raw_article_code": "NEW-CODE",
            },
        )
        assert res_patch_standalone.status_code == 200
        db_session.refresh(standalone_sale)
        assert float(standalone_sale.selling_price) == 65.0
        assert standalone_sale.excel_file_column == 2
        assert standalone_sale.raw_article_code == "NEW-CODE"

        # Next forwarder heartbeat with old hash immediately gets full_state with updated row 2!
        res_hb1 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [],
                "agent_status": {"applied_state_hash": initial_hash},
            },
        )
        assert res_hb1.status_code == 200
        fs1 = res_hb1.json()["full_state"]
        assert fs1 is not None
        assert fs1["state_hash"] != initial_hash
        row2_fs = next(r for r in fs1["rows"] if r["excel_row_index"] == 2)
        assert row2_fs["selling_price"] == 65.0
        assert row2_fs["excel_file_column"] == 2
        # One-way Article sync: UI edit to NEW-CODE is persisted in DB but NOT transmitted back to Excel
        assert row2_fs["raw_article_code"] == "OLD-CODE"

        # 2. Create an open customer transaction (row 3: 100 EUR)
        res_tx = client.post(
            "/api/v1/transactions",
            json={
                "date": target_date,
                "customer_id": customer.id,
                "items": [
                    {"starting_price": 100.0, "selling_price": 100.0, "excel_file_column": 0}
                ],
            },
        )
        assert res_tx.status_code == 201
        tx_id = res_tx.json()["id"]
        tx_sale = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.transaction_id == tx_id)
            .first()
        )
        assert tx_sale is not None

        # Edit open transaction sale from UI (100 -> 130)
        res_patch_open = client.patch(
            f"/api/v1/excel-synchronization/sales/{tx_sale.id}",
            json={
                "starting_price": 130.0,
                "selling_price": 130.0,
                "excel_file_column": 0,
            },
        )
        assert res_patch_open.status_code == 200
        db_session.refresh(tx_sale)
        assert float(tx_sale.selling_price) == 130.0
        assert str(tx_sale.transaction_id) == tx_id

        # Close transaction -> customer gets 200 + 130 = 330 points
        res_close = client.post(f"/api/v1/transactions/{tx_id}/close")
        assert res_close.status_code == 200
        assert client.get(f"/api/v1/customers/{customer.id}").json()["points_balance"] == 330

        # Capture state_hash after close
        res_hb_closed = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": target_date, "rows": [], "agent_status": {"applied_state_hash": "stale"}},
        )
        hash_after_close = res_hb_closed.json()["full_state"]["state_hash"]

        # 3. Edit CLOSED customer transaction from UI (130 -> 150, +20 EUR -> +20 PRICE_CORRECTION points)
        res_patch_closed = client.patch(
            f"/api/v1/excel-synchronization/sales/{tx_sale.id}",
            json={
                "starting_price": 150.0,
                "selling_price": 150.0,
                "excel_file_column": 0,
            },
        )
        assert res_patch_closed.status_code == 200
        cust_after = client.get(f"/api/v1/customers/{customer.id}").json()
        assert cust_after["points_balance"] == 350  # 330 + 20 PRICE_CORRECTION
        corrections = [
            e["points_delta"]
            for e in cust_after["loyalty_ledger"]
            if e["transaction_id"] == tx_id and e["reason"] == "PRICE_CORRECTION"
        ]
        assert corrections == [20]

        # Next forwarder heartbeat with hash_after_close receives updated full_state with 150.0 and GDPR wipe intact!
        res_hb2 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [],
                "agent_status": {"applied_state_hash": hash_after_close},
            },
        )
        assert res_hb2.status_code == 200
        fs2 = res_hb2.json()["full_state"]
        assert fs2 is not None
        row3_fs = next(r for r in fs2["rows"] if r["excel_row_index"] == tx_sale.excel_row_index)
        assert row3_fs["selling_price"] == 150.0
        assert row3_fs["col_o_phone"] == ""
        assert row3_fs["col_p_status"] == ""

        # 4. Non-existent sale returns 404
        res_404 = client.patch(
            "/api/v1/excel-synchronization/sales/nonexistent-sale-id",
            json={"starting_price": 10.0, "selling_price": 10.0, "excel_file_column": 0},
        )
        assert res_404.status_code == 404

    def test_auto_reconciliation_excel_ui_and_one_way_article_sync(self, db_session):
        """
        Verifies the new immediate automatic article reconciliation (skipping HITL) and
        one-way Article column sync (Excel -> LTDB only, forwarder unchanged):
        1. Excel push with matching EAN/supplier_code immediately reconciles -> RECONCILED + SOLD.
        2. Excel push with unknown code remains ORPHAN with raw_article_code preserved.
        3. Excel push of an exchange with matching SOLD article immediately reconciles -> AVAILABLE.
        4. LTDB UI transaction creation auto-reconciles matching codes at save time and never
           transmits LTDB_UI raw_article_code back to Excel in full_state.
        5. LTDB UI inline edit of an ORPHAN Excel sale auto-reconciles when matched, persists
           raw_article_code in DB, and does NOT overwrite Excel's Col N in full_state.
        6. Subsequent Excel push updating Col N on an ORPHAN UI sale IS received by LTDB and
           immediately auto-reconciled, while blank Excel Col N never wipes a UI-entered code.
        """
        from src.models.pim import ArticleBlueprint, Brand, Category
        from src.models.wms import Article, ArticleStatus, Batch, Supplier

        client = TestClient(app)
        target_date = "2026-11-26"
        target_date_obj = date(2026, 11, 26)

        cat = Category(name="AutoReconCat", description="AutoRecon test category")
        brand = Brand(name="AutoReconBrand")
        supplier = Supplier(company_name="AutoReconSupplier")
        db_session.add_all([cat, brand, supplier])
        db_session.flush()
        bp = ArticleBlueprint(
            article_name="Zaino AutoRecon",
            description="AutoRecon test blueprint",
            extended_description="AutoRecon extended",
            brand_id=brand.id,
            category_id=cat.id,
        )
        batch = Batch(
            supplier_id=str(supplier.id),
            delivery_note_number="DDT-AUTO-RECON",
            document_date=date(2026, 11, 1),
        )
        db_session.add_all([bp, batch])
        db_session.flush()

        art1 = Article(
            article_blueprint_id=bp.id,
            batch_id=str(batch.id),
            supplier_code="SUP-AUTO-1",
            ean="8001112223334",
            status=ArticleStatus.AVAILABLE,
        )
        art2 = Article(
            article_blueprint_id=bp.id,
            batch_id=str(batch.id),
            supplier_code="SUP-AUTO-2",
            ean="8001112223335",
            status=ArticleStatus.AVAILABLE,
        )
        art3 = Article(
            article_blueprint_id=bp.id,
            batch_id=str(batch.id),
            supplier_code="SUP-AUTO-3",
            ean="8001112223336",
            status=ArticleStatus.AVAILABLE,
        )
        db_session.add_all([art1, art2, art3])
        db_session.commit()

        # 1 & 2. Excel push: row 2 matches art1 by EAN, row 3 has unknown code
        res_push1 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 100.0,
                        "selling_price": 100.0,
                        "raw_article_code": "8001112223334",
                    },
                    {
                        "excel_row_index": 3,
                        "excel_file_column": 1,
                        "starting_price": 50.0,
                        "selling_price": 50.0,
                        "raw_article_code": "UNKNOWN-999",
                    },
                ],
            },
        )
        assert res_push1.status_code == 200
        db_session.expire_all()

        sale_r2 = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.date == target_date_obj, ExcelSale.excel_row_index == 2)
            .first()
        )
        sale_r3 = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.date == target_date_obj, ExcelSale.excel_row_index == 3)
            .first()
        )
        assert sale_r2.status == ExcelSaleStatus.RECONCILED
        assert sale_r2.article_id == str(art1.id)
        db_session.refresh(art1)
        assert art1.status == ArticleStatus.SOLD

        assert sale_r3.status == ExcelSaleStatus.ORPHAN
        assert sale_r3.article_id is None
        assert sale_r3.raw_article_code == "UNKNOWN-999"

        # 3. Excel push of an exchange (return) with SUP-AUTO-1 -> immediately reconciles art1 back to AVAILABLE
        res_push_exch = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [
                    {
                        "excel_row_index": 4,
                        "excel_file_column": 0,
                        "starting_price": -100.0,
                        "selling_price": -100.0,
                        "is_exchange": True,
                        "raw_article_code": "SUP-AUTO-1",
                    }
                ],
            },
        )
        assert res_push_exch.status_code == 200
        db_session.expire_all()
        sale_r4 = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.date == target_date_obj, ExcelSale.excel_row_index == 4)
            .first()
        )
        assert sale_r4.status == ExcelSaleStatus.RECONCILED
        assert sale_r4.article_id == str(art1.id)
        db_session.refresh(art1)
        assert art1.status == ArticleStatus.AVAILABLE

        # 4. LTDB UI transaction creation: item 1 matches art1 (now AVAILABLE), item 2 has unmatched code
        res_tx = client.post(
            "/api/v1/transactions",
            json={
                "date": target_date,
                "items": [
                    {
                        "starting_price": 90.0,
                        "selling_price": 90.0,
                        "excel_file_column": 0,
                        "raw_article_code": "SUP-AUTO-1",
                    },
                    {
                        "starting_price": 40.0,
                        "selling_price": 40.0,
                        "excel_file_column": 1,
                        "raw_article_code": "NO-MATCH-UI",
                    },
                ],
            },
        )
        assert res_tx.status_code == 201
        db_session.expire_all()
        ui_sales = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.date == target_date_obj, ExcelSale.transaction_id == res_tx.json()["id"])
            .order_by(ExcelSale.excel_row_index.asc())
            .all()
        )
        assert len(ui_sales) == 2
        assert ui_sales[0].status == ExcelSaleStatus.RECONCILED
        assert ui_sales[0].article_id == str(art1.id)
        assert ui_sales[1].status == ExcelSaleStatus.ORPHAN
        assert ui_sales[1].raw_article_code == "NO-MATCH-UI"

        # full_state must NOT transmit LTDB_UI raw_article_code to Excel
        res_hb = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": target_date, "rows": []},
        )
        assert res_hb.status_code == 200
        fs_by_row = {r["excel_row_index"]: r for r in res_hb.json()["full_state"]["rows"]}
        assert fs_by_row[ui_sales[0].excel_row_index]["raw_article_code"] is None
        assert fs_by_row[ui_sales[1].excel_row_index]["raw_article_code"] is None
        # Excel-origin rows keep their Excel Col N values so forwarder never wipes them
        assert fs_by_row[2]["raw_article_code"] == "8001112223334"
        assert fs_by_row[3]["raw_article_code"] == "UNKNOWN-999"

        # 5. LTDB UI inline edit of ORPHAN Excel sale (row 3) -> SUP-AUTO-2 auto-reconciles art2,
        #    and full_state still echoes Excel's "UNKNOWN-999" (never transmitting UI edits to Excel)
        res_patch = client.patch(
            f"/api/v1/excel-synchronization/sales/{sale_r3.id}",
            json={
                "starting_price": 50.0,
                "selling_price": 50.0,
                "excel_file_column": 1,
                "raw_article_code": "SUP-AUTO-2",
            },
        )
        assert res_patch.status_code == 200
        db_session.expire_all()
        db_session.refresh(sale_r3)
        db_session.refresh(art2)
        assert sale_r3.status == ExcelSaleStatus.RECONCILED
        assert sale_r3.article_id == str(art2.id)
        assert sale_r3.raw_article_code == "SUP-AUTO-2"
        assert art2.status == ArticleStatus.SOLD

        res_hb2 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": target_date, "rows": []},
        )
        fs_by_row2 = {r["excel_row_index"]: r for r in res_hb2.json()["full_state"]["rows"]}
        assert fs_by_row2[3]["raw_article_code"] == "UNKNOWN-999"

        # 6. Excel push with blank Col N does NOT wipe UI-entered code on ui_sales[1],
        #    while non-empty Excel Col N ("SUP-AUTO-3") IS received and auto-reconciles art3!
        ui_orphan_idx = ui_sales[1].excel_row_index
        res_blank = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [
                    {
                        "excel_row_index": ui_orphan_idx,
                        "excel_file_column": 1,
                        "starting_price": 40.0,
                        "selling_price": 40.0,
                        "raw_article_code": None,
                    }
                ],
            },
        )
        assert res_blank.status_code == 200
        db_session.expire_all()
        refreshed_ui_orphan = db_session.query(ExcelSale).filter(ExcelSale.id == ui_sales[1].id).first()
        assert refreshed_ui_orphan.raw_article_code == "NO-MATCH-UI"

        res_excel_code = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [
                    {
                        "excel_row_index": ui_orphan_idx,
                        "excel_file_column": 1,
                        "starting_price": 40.0,
                        "selling_price": 40.0,
                        "raw_article_code": "SUP-AUTO-3",
                    }
                ],
            },
        )
        assert res_excel_code.status_code == 200
        db_session.expire_all()
        refreshed_ui_orphan = db_session.query(ExcelSale).filter(ExcelSale.id == ui_sales[1].id).first()
        db_session.refresh(art3)
        assert refreshed_ui_orphan.raw_article_code == "SUP-AUTO-3"
        assert refreshed_ui_orphan.status == ExcelSaleStatus.RECONCILED
        assert refreshed_ui_orphan.article_id == str(art3.id)
        assert art3.status == ArticleStatus.SOLD

    def test_inline_customer_onboarding_resend_dissociation_and_excel_sync(self, db_session):
        """
        Verifies end-to-end backend + bidirectional Excel sync for inline customer management on /vendite:
        1. Initiating onboarding for a new 10-digit phone and linking it to an existing Excel sale
           propagates Col O (phone) and Col P ('📱 In attesa registrazione WhatsApp...') in full_state.
        2. Resending WhatsApp onboarding works via /resend-whatsapp.
        3. Replacing or dissociating a PENDING_ONBOARDING customer works even if the tx window
           had expired (Option B), keeping full_state synced (and clearing Col O / Col P on unlink).
        4. Dissociating an ACTIVE customer from an already-closed transaction is rejected (400, Option B).
        """
        from datetime import datetime
        from src.models.crm import Customer, CustomerStatus, Transaction

        client = TestClient(app)
        target_date = "2026-11-27"
        target_date_obj = date(2026, 11, 27)

        # 1. Push a standalone sale from Excel (row 2, no customer)
        res_push = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={
                "date": target_date,
                "rows": [
                    {
                        "excel_row_index": 2,
                        "excel_file_column": 0,
                        "starting_price": 120.0,
                        "selling_price": 120.0,
                    }
                ],
            },
        )
        assert res_push.status_code == 200
        sale_r2 = (
            db_session.query(ExcelSale)
            .filter(ExcelSale.date == target_date_obj, ExcelSale.excel_row_index == 2)
            .first()
        )
        assert sale_r2 is not None

        # Start WhatsApp onboarding for a new 10-digit number
        res_onb = client.post(
            "/api/v1/customers/onboarding",
            json={"phone_number": "3331234567"},
        )
        assert res_onb.status_code == 201
        onb_cust = res_onb.json()["customer"]
        assert onb_cust["status"] == "PENDING_ONBOARDING"
        assert onb_cust["phone_number"] == "3331234567"

        # Link onboarding customer to the existing Excel sale
        res_link = client.post(
            "/api/v1/transactions/from-excel-sales",
            json={
                "excel_sale_ids": [str(sale_r2.id)],
                "customer_id": onb_cust["id"],
            },
        )
        assert res_link.status_code == 201
        tx_id = res_link.json()["id"]

        # Verify bidirectional Excel full_state immediately reflects onboarding in Col O & Col P
        res_hb1 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": target_date, "rows": []},
        )
        assert res_hb1.status_code == 200
        row2_fs = next(r for r in res_hb1.json()["full_state"]["rows"] if r["excel_row_index"] == 2)
        assert row2_fs["col_o_phone"] == "3331234567"
        assert "WhatsApp" in row2_fs["col_p_status"]
        assert row2_fs["status_style"] == "onboarding"

        # 2. Resend WhatsApp onboarding message
        res_resend = client.post(f"/api/v1/customers/{onb_cust['id']}/resend-whatsapp")
        assert res_resend.status_code == 200
        assert res_resend.json()["is_resent"] is True

        # 3. Option B: even if tx.closed_at was set while customer is still PENDING_ONBOARDING,
        #    unlinking succeeds and clears Col O / Col P in full_state
        tx_obj = db_session.query(Transaction).filter(Transaction.id == tx_id).first()
        tx_obj.closed_at = datetime(2026, 11, 27, 12, 0, 0)
        db_session.commit()

        res_unlink_onb = client.post(f"/api/v1/transactions/{tx_id}/unlink-customer")
        assert res_unlink_onb.status_code == 200
        assert res_unlink_onb.json()["previous_customer_id"] == onb_cust["id"]

        res_hb2 = client.post(
            "/api/v1/excel-synchronization/push-batch",
            json={"date": target_date, "rows": []},
        )
        row2_fs_cleared = next(
            r for r in res_hb2.json()["full_state"]["rows"] if r["excel_row_index"] == 2
        )
        assert row2_fs_cleared["col_o_phone"] == ""
        assert row2_fs_cleared["col_p_status"] == ""

        # 4. Option B: unlinking an ACTIVE customer from an already-closed transaction returns 400
        active_cust = Customer(
            first_name="Lucia",
            last_name="Verdi",
            phone_number="3479988776",
            status=CustomerStatus.ACTIVE,
        )
        db_session.add(active_cust)
        db_session.commit()

        res_link_act = client.post(
            "/api/v1/transactions/from-excel-sales",
            json={
                "excel_sale_ids": [str(sale_r2.id)],
                "customer_id": str(active_cust.id),
            },
        )
        assert res_link_act.status_code == 201
        tx_act_id = res_link_act.json()["id"]

        res_close = client.post(f"/api/v1/transactions/{tx_act_id}/close")
        assert res_close.status_code == 200

        res_unlink_closed = client.post(f"/api/v1/transactions/{tx_act_id}/unlink-customer")
        assert res_unlink_closed.status_code == 400




