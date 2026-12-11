"""
src/routers/settings_router.py
------------------------------
REST API router for reading and updating application settings:
- GET/PUT /api/v1/settings: Admin-only system (DB) & Gemini AI configuration.
- GET/PUT /api/v1/settings/excel: Cash register ('cassa') & Admin Excel configuration,
  automatically queueing remote commands (`update_excel_path`, `update_config`) for the Edge Agent.
"""
from pathlib import Path
from typing import Dict, Any
import yaml
from fastapi import APIRouter, Depends, HTTPException, status

from src.core.auth import require_admin, require_cassa_or_admin
from src.core.config import settings, BASE_DIR
from src.core.logger import get_logger
from src.core.request_context import AuthUser
from src.schemas.settings import (
    ExcelSettingsResponse,
    ExcelSettingsUpdateRequest,
    LoyaltyRedemptionTierSchema,
    LoyaltySettingsResponse,
    LoyaltySettingsUpdateRequest,
    SettingsResponse,
    SettingsUpdateRequest,
    normalize_excel_column_letter,
)
from src.services import excel_synchronization_service

logger = get_logger()

router = APIRouter(prefix="/api/v1/settings", tags=["Settings"])

CONFIG_YAML_PATH = BASE_DIR / "src" / "config.yaml"
GEMINI_YAML_PATH = BASE_DIR / "src" / "agents" / "gemini.yaml"


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _write_yaml(path: Path, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _apply_excel_settings_and_enqueue_commands(
    cfg: Dict[str, Any],
    new_excel_path: str,
    new_code_col: str,
    new_phone_col: str,
    new_status_col: str,
    new_start_row: int,
) -> None:
    """
    Mutates `cfg` with updated Excel settings, syncs in-memory `settings`, and enqueues
    `update_excel_path` / `update_config` remote commands for any modified fields.
    """
    old_excel_path = str(cfg.get("excel_file_path", "")).strip()
    old_code_col = str(cfg.get("excel_code_column", "N") or "N").strip().upper()
    old_phone_col = str(cfg.get("excel_phone_column", "O") or "O").strip().upper()
    old_status_col = str(cfg.get("excel_status_column", "P") or "P").strip().upper()
    old_start_row = int(cfg.get("excel_start_row", 2) or 2)

    cfg["excel_file_path"] = new_excel_path
    cfg["excel_code_column"] = new_code_col
    cfg["excel_phone_column"] = new_phone_col
    cfg["excel_status_column"] = new_status_col
    cfg["excel_start_row"] = int(new_start_row)

    settings.EXCEL_FILE_PATH = new_excel_path.replace("{BASE_DIR}", str(BASE_DIR))
    settings.EXCEL_CODE_COLUMN = new_code_col
    settings.EXCEL_PHONE_COLUMN = new_phone_col
    settings.EXCEL_STATUS_COLUMN = new_status_col
    settings.EXCEL_START_ROW = int(new_start_row)

    if new_excel_path and new_excel_path != old_excel_path:
        excel_synchronization_service.enqueue_agent_command({
            "command": "update_excel_path",
            "new_excel_path": new_excel_path,
        })

    changed_cols: Dict[str, Any] = {}
    if new_code_col and new_code_col != old_code_col:
        changed_cols["excel_code_column"] = new_code_col
    if new_phone_col and new_phone_col != old_phone_col:
        changed_cols["excel_phone_column"] = new_phone_col
    if new_status_col and new_status_col != old_status_col:
        changed_cols["excel_status_column"] = new_status_col
    if int(new_start_row) != old_start_row:
        changed_cols["start_row"] = int(new_start_row)

    if changed_cols:
        excel_synchronization_service.enqueue_agent_command({
            "command": "update_config",
            "data": changed_cols,
        })


@router.get("", response_model=SettingsResponse)
def get_settings(
    _admin: AuthUser = Depends(require_admin),
):
    """Retrieve current configurable settings from config.yaml and gemini.yaml (Admin only)."""
    logger.log_execution("settings_router", "get_settings", "ok")
    try:
        cfg = _read_yaml(CONFIG_YAML_PATH)
        gem = _read_yaml(GEMINI_YAML_PATH)

        return SettingsResponse(
            db_connection_string=str(cfg.get("db_connection_string", "")),
            excel_file_path=str(cfg.get("excel_file_path", "")),
            excel_code_column=str(cfg.get("excel_code_column", "N") or "N"),
            excel_phone_column=str(cfg.get("excel_phone_column", "O") or "O"),
            excel_status_column=str(cfg.get("excel_status_column", "P") or "P"),
            excel_start_row=int(cfg.get("excel_start_row", 2) or 2),
            api_key=str(gem.get("api_key", "")),
            codes_deduction_agent_model=str(gem.get("codes_deduction_agent_model", "")),
        )
    except Exception as exc:
        logger.log_execution("settings_router", "get_settings_error", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Impossibile leggere le impostazioni: {str(exc)}",
        )


@router.put("", response_model=SettingsResponse)
def update_settings(
    request: SettingsUpdateRequest,
    _admin: AuthUser = Depends(require_admin),
):
    """
    Update system & Gemini settings in config.yaml and gemini.yaml (Admin only),
    preserving all untouched keys and updating in-memory settings.
    """
    logger.log_execution("settings_router", "update_settings_request", "ok")
    try:
        cfg = _read_yaml(CONFIG_YAML_PATH)

        cfg["db_connection_string"] = request.db_connection_string.strip()

        new_excel_path = (
            request.excel_file_path.strip()
            if request.excel_file_path is not None
            else str(cfg.get("excel_file_path", "")).strip()
        )
        new_code_col = (
            normalize_excel_column_letter(request.excel_code_column, "Colonna codice articolo")
            if request.excel_code_column is not None
            else str(cfg.get("excel_code_column", "N") or "N").strip().upper()
        )
        new_phone_col = (
            normalize_excel_column_letter(request.excel_phone_column, "Colonna numero di telefono")
            if request.excel_phone_column is not None
            else str(cfg.get("excel_phone_column", "O") or "O").strip().upper()
        )
        new_status_col = (
            normalize_excel_column_letter(request.excel_status_column, "Colonna info cliente")
            if request.excel_status_column is not None
            else str(cfg.get("excel_status_column", "P") or "P").strip().upper()
        )

        new_start_row = (
            int(request.excel_start_row)
            if request.excel_start_row is not None
            else int(cfg.get("excel_start_row", 2) or 2)
        )

        # Ensure the 3 Excel columns remain distinct
        seen_cols: Dict[str, str] = {}
        for label, val in [
            ("Colonna codice articolo", new_code_col),
            ("Colonna numero di telefono", new_phone_col),
            ("Colonna info cliente", new_status_col),
        ]:
            if val in seen_cols:
                raise ValueError(
                    f"Conflitto di mappatura Excel: '{label}' e '{seen_cols[val]}' non possono usare la stessa colonna '{val}'."
                )
            seen_cols[val] = label

        _apply_excel_settings_and_enqueue_commands(
            cfg=cfg,
            new_excel_path=new_excel_path,
            new_code_col=new_code_col,
            new_phone_col=new_phone_col,
            new_status_col=new_status_col,
            new_start_row=new_start_row,
        )
        _write_yaml(CONFIG_YAML_PATH, cfg)

        gem = _read_yaml(GEMINI_YAML_PATH)
        gem["api_key"] = request.api_key.strip()
        gem["codes_deduction_agent_model"] = request.codes_deduction_agent_model.strip()
        _write_yaml(GEMINI_YAML_PATH, gem)

        settings.SQLITE_URL = cfg["db_connection_string"].replace("{BASE_DIR}", str(BASE_DIR))

        logger.log_execution("settings_router", "update_settings_success", "ok")
        return SettingsResponse(
            db_connection_string=cfg["db_connection_string"],
            excel_file_path=cfg["excel_file_path"],
            excel_code_column=cfg["excel_code_column"],
            excel_phone_column=cfg["excel_phone_column"],
            excel_status_column=cfg["excel_status_column"],
            excel_start_row=int(cfg["excel_start_row"]),
            api_key=gem["api_key"],
            codes_deduction_agent_model=gem["codes_deduction_agent_model"],
        )
    except ValueError as val_exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(val_exc),
        )
    except Exception as exc:
        logger.log_execution("settings_router", "update_settings_error", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Impossibile salvare le impostazioni: {str(exc)}",
        )


@router.get("/excel", response_model=ExcelSettingsResponse)
def get_excel_settings(
    _user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Retrieve Excel file & column mapping settings (accessible to 'cassa' and 'admin').
    Never exposes DB connection strings or Gemini API credentials.
    """
    logger.log_execution("settings_router", "get_excel_settings", "ok")
    try:
        cfg = _read_yaml(CONFIG_YAML_PATH)
        return ExcelSettingsResponse(
            excel_file_path=str(cfg.get("excel_file_path", "")),
            excel_code_column=str(cfg.get("excel_code_column", "N") or "N").strip().upper(),
            excel_phone_column=str(cfg.get("excel_phone_column", "O") or "O").strip().upper(),
            excel_status_column=str(cfg.get("excel_status_column", "P") or "P").strip().upper(),
            excel_start_row=int(cfg.get("excel_start_row", 2) or 2),
        )
    except Exception as exc:
        logger.log_execution("settings_router", "get_excel_settings_error", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Impossibile leggere le impostazioni Excel: {str(exc)}",
        )


@router.put("/excel", response_model=ExcelSettingsResponse)
def update_excel_settings(
    request: ExcelSettingsUpdateRequest,
    _user: AuthUser = Depends(require_cassa_or_admin),
):
    """
    Update Excel file path & column letters in config.yaml (accessible to 'cassa' and 'admin')
    and automatically enqueue remote commands for the standalone Edge Forwarder.
    """
    logger.log_execution("settings_router", "update_excel_settings_request", "ok")
    try:
        cfg = _read_yaml(CONFIG_YAML_PATH)
        resolved_start_row = (
            int(request.excel_start_row)
            if request.excel_start_row is not None
            else int(cfg.get("excel_start_row", 2) or 2)
        )
        _apply_excel_settings_and_enqueue_commands(
            cfg=cfg,
            new_excel_path=request.excel_file_path,
            new_code_col=request.excel_code_column,
            new_phone_col=request.excel_phone_column,
            new_status_col=request.excel_status_column,
            new_start_row=resolved_start_row,
        )
        _write_yaml(CONFIG_YAML_PATH, cfg)

        logger.log_execution("settings_router", "update_excel_settings_success", "ok")
        return ExcelSettingsResponse(
            excel_file_path=cfg["excel_file_path"],
            excel_code_column=cfg["excel_code_column"],
            excel_phone_column=cfg["excel_phone_column"],
            excel_status_column=cfg["excel_status_column"],
            excel_start_row=int(cfg["excel_start_row"]),
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.log_execution("settings_router", "update_excel_settings_error", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Impossibile salvare le impostazioni Excel: {str(exc)}",
        )


@router.get("/loyalty", response_model=LoyaltySettingsResponse)
def get_loyalty_settings(
    _admin: AuthUser = Depends(require_admin),
):
    """Retrieve Loyalty program & discount redemption tiers configuration (Admin only)."""
    logger.log_execution("settings_router", "get_loyalty_settings", "ok")
    try:
        cfg = _read_yaml(CONFIG_YAML_PATH)
        loyalty_cfg = cfg.get("loyalty") or {}
        raw_tiers = loyalty_cfg.get("redemption_tiers")
        if raw_tiers is None:
            raw_tiers = settings.LOYALTY_REDEMPTION_TIERS or []

        tiers = [
            LoyaltyRedemptionTierSchema(
                code=str(t.get("code", "")),
                points_required=int(t.get("points_required", 1)),
                discount_type=str(t.get("discount_type", "PERCENTAGE")).upper(),
                discount_value=float(t.get("discount_value", 5.0)),
                max_discount_amount=(
                    float(t["max_discount_amount"])
                    if t.get("max_discount_amount") is not None
                    else None
                ),
                button_label=str(t.get("button_label") or t.get("label") or "")[:20],
                display_text=str(t.get("display_text") or t.get("label") or ""),
                active=bool(t.get("active", True)),
                stackable=bool(t.get("stackable", True)),
            )
            for t in raw_tiers
            if isinstance(t, dict) and t.get("code")
        ]

        return LoyaltySettingsResponse(
            earning_euro_per_point=float(
                loyalty_cfg.get("earning_euro_per_point", settings.LOYALTY_EARNING_EURO_PER_POINT)
            ),
            birthday_multiplier=int(
                loyalty_cfg.get("birthday_multiplier", settings.LOYALTY_BIRTHDAY_MULTIPLIER)
            ),
            birthday_window_days=int(
                loyalty_cfg.get("birthday_window_days", settings.LOYALTY_BIRTHDAY_WINDOW_DAYS)
            ),
            max_discount_buttons=int(
                loyalty_cfg.get("max_discount_buttons", settings.LOYALTY_MAX_DISCOUNT_BUTTONS)
            ),
            redemption_window_seconds=int(
                loyalty_cfg.get("redemption_window_seconds", settings.LOYALTY_REDEMPTION_WINDOW_SECONDS)
            ),
            pending_confirmation_timeout_seconds=int(
                loyalty_cfg.get(
                    "pending_confirmation_timeout_seconds",
                    settings.LOYALTY_PENDING_CONFIRMATION_TIMEOUT_SECONDS,
                )
            ),
            manual_window_max_minutes=int(
                loyalty_cfg.get("manual_window_max_minutes", settings.LOYALTY_MANUAL_WINDOW_MAX_MINUTES)
            ),
            redemption_tiers=tiers,
        )
    except Exception as exc:
        logger.log_execution("settings_router", "get_loyalty_settings_error", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Impossibile leggere le impostazioni del programma fedeltà: {str(exc)}",
        )


@router.put("/loyalty", response_model=LoyaltySettingsResponse)
def update_loyalty_settings(
    request: LoyaltySettingsUpdateRequest,
    _admin: AuthUser = Depends(require_admin),
):
    """
    Update Loyalty program parameters & discount redemption tiers in config.yaml (Admin only)
    and hot-reload in-memory `settings` without requiring a server restart.
    """
    logger.log_execution("settings_router", "update_loyalty_settings_request", "ok")
    try:
        cfg = _read_yaml(CONFIG_YAML_PATH)
        serialized_tiers = []
        for t in request.redemption_tiers:
            tier_dict: Dict[str, Any] = {
                "code": t.code,
                "points_required": int(t.points_required),
                "discount_type": t.discount_type,
                "discount_value": float(t.discount_value),
            }
            if t.max_discount_amount is not None:
                tier_dict["max_discount_amount"] = float(t.max_discount_amount)
            tier_dict["button_label"] = t.button_label
            tier_dict["display_text"] = t.display_text
            tier_dict["active"] = bool(t.active)
            tier_dict["stackable"] = bool(t.stackable)
            serialized_tiers.append(tier_dict)

        loyalty_cfg = dict(cfg.get("loyalty") or {})
        loyalty_cfg["earning_euro_per_point"] = float(request.earning_euro_per_point)
        loyalty_cfg["birthday_multiplier"] = int(request.birthday_multiplier)
        loyalty_cfg["birthday_window_days"] = int(request.birthday_window_days)
        loyalty_cfg["max_discount_buttons"] = int(request.max_discount_buttons)
        loyalty_cfg["redemption_window_seconds"] = int(request.redemption_window_seconds)
        loyalty_cfg["pending_confirmation_timeout_seconds"] = int(
            request.pending_confirmation_timeout_seconds
        )
        loyalty_cfg["manual_window_max_minutes"] = int(request.manual_window_max_minutes)
        loyalty_cfg["redemption_tiers"] = serialized_tiers
        cfg["loyalty"] = loyalty_cfg

        _write_yaml(CONFIG_YAML_PATH, cfg)

        # Hot-reload in-memory settings
        settings.LOYALTY_EARNING_EURO_PER_POINT = float(request.earning_euro_per_point)
        settings.LOYALTY_BIRTHDAY_MULTIPLIER = int(request.birthday_multiplier)
        settings.LOYALTY_BIRTHDAY_WINDOW_DAYS = int(request.birthday_window_days)
        settings.LOYALTY_MAX_DISCOUNT_BUTTONS = int(request.max_discount_buttons)
        settings.LOYALTY_REDEMPTION_WINDOW_SECONDS = int(request.redemption_window_seconds)
        settings.LOYALTY_PENDING_CONFIRMATION_TIMEOUT_SECONDS = int(
            request.pending_confirmation_timeout_seconds
        )
        settings.LOYALTY_MANUAL_WINDOW_MAX_MINUTES = int(request.manual_window_max_minutes)
        settings.LOYALTY_REDEMPTION_TIERS = serialized_tiers

        logger.log_execution(
            "settings_router",
            "update_loyalty_settings_success",
            "ok",
            tiers_count=len(serialized_tiers),
        )
        return LoyaltySettingsResponse(
            earning_euro_per_point=request.earning_euro_per_point,
            birthday_multiplier=request.birthday_multiplier,
            birthday_window_days=request.birthday_window_days,
            max_discount_buttons=request.max_discount_buttons,
            redemption_window_seconds=request.redemption_window_seconds,
            pending_confirmation_timeout_seconds=request.pending_confirmation_timeout_seconds,
            manual_window_max_minutes=request.manual_window_max_minutes,
            redemption_tiers=request.redemption_tiers,
        )
    except ValueError as val_exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(val_exc),
        )
    except Exception as exc:
        logger.log_execution("settings_router", "update_loyalty_settings_error", "err", exc=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Impossibile salvare le impostazioni del programma fedeltà: {str(exc)}",
        )
