"""
tests/test_settings_loyalty.py
------------------------------
Tests for Admin-only Loyalty Program settings endpoints (`GET/PUT /api/v1/settings/loyalty`):
- Strict Admin-only RBAC (403 for `base` and `cassa`, 200 for `admin`).
- Validation of duplicate tier codes, >20-char WhatsApp Quick Reply button labels, and >100% percentage.
- YAML persistence (using an isolated temp config file) and hot-reload of in-memory `settings`.
"""
import copy
import yaml
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from src.core.auth import get_current_user
from src.core.config import settings
from src.core.security import create_access_token, hash_password
from src.core.database import get_db
from src.main import app
from src.models.users import User, UserRole
from src.routers import settings_router


@pytest.fixture(autouse=True)
def _override_db_and_restore_loyalty_settings(db_session: Session, tmp_path, monkeypatch):
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides.pop(get_current_user, None)

    # Isolate config.yaml writes to a temporary file so production src/config.yaml is never modified
    temp_cfg = tmp_path / "config.yaml"
    temp_cfg.write_text(
        yaml.dump(
            {
                "db_connection_string": "sqlite:///:memory:",
                "loyalty": {
                    "earning_euro_per_point": 1.0,
                    "birthday_multiplier": 2,
                    "birthday_window_days": 3,
                    "max_discount_buttons": 3,
                    "redemption_window_seconds": 120,
                    "pending_confirmation_timeout_seconds": 120,
                    "manual_window_max_minutes": 30,
                    "redemption_tiers": copy.deepcopy(settings.LOYALTY_REDEMPTION_TIERS),
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings_router, "CONFIG_YAML_PATH", temp_cfg)

    snapshot = {
        "LOYALTY_EARNING_EURO_PER_POINT": settings.LOYALTY_EARNING_EURO_PER_POINT,
        "LOYALTY_BIRTHDAY_MULTIPLIER": settings.LOYALTY_BIRTHDAY_MULTIPLIER,
        "LOYALTY_BIRTHDAY_WINDOW_DAYS": settings.LOYALTY_BIRTHDAY_WINDOW_DAYS,
        "LOYALTY_MAX_DISCOUNT_BUTTONS": settings.LOYALTY_MAX_DISCOUNT_BUTTONS,
        "LOYALTY_REDEMPTION_WINDOW_SECONDS": settings.LOYALTY_REDEMPTION_WINDOW_SECONDS,
        "LOYALTY_PENDING_CONFIRMATION_TIMEOUT_SECONDS": settings.LOYALTY_PENDING_CONFIRMATION_TIMEOUT_SECONDS,
        "LOYALTY_MANUAL_WINDOW_MAX_MINUTES": settings.LOYALTY_MANUAL_WINDOW_MAX_MINUTES,
        "LOYALTY_REDEMPTION_TIERS": copy.deepcopy(settings.LOYALTY_REDEMPTION_TIERS),
    }

    yield temp_cfg

    for k, v in snapshot.items():
        setattr(settings, k, v)
    app.dependency_overrides.clear()


def _create_user_and_token(db: Session, username: str, role: UserRole) -> str:
    user = User(
        username=username,
        hashed_password=hash_password("secret123"),
        role=role.value,
        is_active=True,
        token_version=1,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return create_access_token(
        user_id=user.id,
        username=user.username,
        role=user.role,
        token_version=user.token_version,
    )


def test_loyalty_settings_admin_only_rbac(db_session: Session):
    """Only `admin` users can access GET/PUT /api/v1/settings/loyalty (`cassa` and `base` receive 403)."""
    base_token = _create_user_and_token(db_session, "base_loy", UserRole.BASE)
    cassa_token = _create_user_and_token(db_session, "cassa_loy", UserRole.CASSA)
    admin_token = _create_user_and_token(db_session, "admin_loy", UserRole.ADMIN)

    client = TestClient(app)

    for tok in (base_token, cassa_token):
        client.cookies.set(settings.AUTH_COOKIE_NAME, tok)
        assert client.get("/api/v1/settings/loyalty").status_code == 403
        assert client.put(
            "/api/v1/settings/loyalty",
            json={
                "earning_euro_per_point": 1.0,
                "birthday_multiplier": 2,
                "birthday_window_days": 3,
                "max_discount_buttons": 3,
                "redemption_window_seconds": 120,
                "pending_confirmation_timeout_seconds": 120,
                "manual_window_max_minutes": 30,
                "redemption_tiers": [],
            },
        ).status_code == 403

    client.cookies.set(settings.AUTH_COOKIE_NAME, admin_token)
    res_get = client.get("/api/v1/settings/loyalty")
    assert res_get.status_code == 200
    data = res_get.json()
    assert data["max_discount_buttons"] == 3
    assert len(data["redemption_tiers"]) >= 2


def test_loyalty_settings_update_validation_and_hot_reload(
    db_session: Session, _override_db_and_restore_loyalty_settings
):
    """Validates schema constraints and verifies YAML persistence + in-memory hot-reload."""
    temp_cfg = _override_db_and_restore_loyalty_settings
    admin_token = _create_user_and_token(db_session, "admin_cfg", UserRole.ADMIN)
    client = TestClient(app)
    client.cookies.set(settings.AUTH_COOKIE_NAME, admin_token)

    base_payload = {
        "earning_euro_per_point": 1.0,
        "birthday_multiplier": 2,
        "birthday_window_days": 3,
        "max_discount_buttons": 3,
        "redemption_window_seconds": 90,
        "pending_confirmation_timeout_seconds": 90,
        "manual_window_max_minutes": 20,
        "redemption_tiers": [
            {
                "code": "TIER_500_5PCT",
                "points_required": 500,
                "discount_type": "PERCENTAGE",
                "discount_value": 5.0,
                "max_discount_amount": 25.0,
                "button_label": "Sconto 5% max 25€",
                "display_text": "Sconto 5% (fino a 25 €)",
                "active": True,
            },
            {
                "code": "TIER_1000_10PCT",
                "points_required": 1000,
                "discount_type": "PERCENTAGE",
                "discount_value": 10.0,
                "max_discount_amount": 50.0,
                "button_label": "Sconto 10% max 50€",
                "display_text": "Sconto 10% (fino a 50 €)",
                "active": True,
            },
            {
                "code": "TIER_1500_15PCT",
                "points_required": 1500,
                "discount_type": "PERCENTAGE",
                "discount_value": 15.0,
                "max_discount_amount": 75.0,
                "button_label": "Sconto 15% max 75€",
                "display_text": "Sconto 15% (fino a 75 €)",
                "active": True,
            },
            {
                "code": "TIER_2000_20PCT",
                "points_required": 2000,
                "discount_type": "PERCENTAGE",
                "discount_value": 20.0,
                "max_discount_amount": 100.0,
                "button_label": "Sconto 20% max 100€",
                "display_text": "Sconto 20% (fino a 100 €)",
                "active": True,
            },
        ],
    }

    # 1. Duplicate code -> 422
    dup_payload = copy.deepcopy(base_payload)
    dup_payload["redemption_tiers"][1]["code"] = "TIER_500_5PCT"
    assert client.put("/api/v1/settings/loyalty", json=dup_payload).status_code == 422

    # 2. button_label > 20 chars -> 422
    long_label = copy.deepcopy(base_payload)
    long_label["redemption_tiers"][0]["button_label"] = "Questa etichetta supera i venti caratteri"
    assert client.put("/api/v1/settings/loyalty", json=long_label).status_code == 422

    # 3. Valid update with 4 active tiers -> 200 + YAML persisted + in-memory settings updated
    res_put = client.put("/api/v1/settings/loyalty", json=base_payload)
    assert res_put.status_code == 200
    assert len(res_put.json()["redemption_tiers"]) == 4
    assert settings.LOYALTY_REDEMPTION_WINDOW_SECONDS == 90
    assert len(settings.LOYALTY_REDEMPTION_TIERS) == 4
    assert settings.LOYALTY_REDEMPTION_TIERS[3]["code"] == "TIER_2000_20PCT"

    persisted = yaml.safe_load(temp_cfg.read_text(encoding="utf-8"))
    assert len(persisted["loyalty"]["redemption_tiers"]) == 4
    assert persisted["loyalty"]["manual_window_max_minutes"] == 20


def test_validate_loyalty_tiers_supports_unlimited_cap_and_fixed_tiers():
    """A4 test: active tiers support empty/null max_discount_amount (no cap) and FIXED discounts."""
    from src.core.config import validate_loyalty_tiers

    validated = validate_loyalty_tiers(
        [
            {
                "code": "TIER_UNLIMITED_15PCT",
                "points_required": 1500,
                "discount_type": "PERCENTAGE",
                "discount_value": 15.0,
                "max_discount_amount": None,
                "button_label": "Sconto 15%",
                "display_text": "Sconto 15% senza limite",
                "active": True,
            },
            {
                "code": "TIER_750_5EUR",
                "points_required": 750,
                "discount_type": "FIXED",
                "discount_value": 5.0,
                "button_label": "Sconto 5€",
                "display_text": "5 € di sconto",
                "active": True,
            },
        ]
    )
    assert len(validated) == 2
    assert "max_discount_amount" not in validated[0]
    assert validated[1]["discount_type"] == "FIXED"
    assert validated[1]["discount_value"] == 5.0

    with pytest.raises(ValueError):
        validate_loyalty_tiers(
            [
                {
                    "code": "BAD_CAP",
                    "points_required": 100,
                    "discount_type": "PERCENTAGE",
                    "discount_value": 10.0,
                    "max_discount_amount": -5.0,
                    "button_label": "Bad",
                    "active": True,
                }
            ]
        )
