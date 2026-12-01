"""
scripts/excel_agent/ltdb_forwarder.py
--------------------------------------
Lightweight standalone Edge Forwarder for LTDB.
Designed for Python 3.12 (x86) on Windows and macOS development environments.

Synchronization model (Declarative `full_state`, D1):
- Reads valued Excel rows (`start_row..698`, stopping when A..I are all empty) and pushes
  delta + pending confirmation rows to LTDB (`/api/v1/excel-synchronization/push-batch`).
- Sends `applied_state_hash` inside `agent_status` on every push and control poll.
- Applies LTDB's declarative `full_state` strictly to managed columns ONLY
  (`Col A`, `Col B..I`, `Col L`, `code_column`, `phone_column`, `status_column`) and
  NEVER beyond the valued rows present in `full_state["rows"]`.
- Protects unsynced `LTDB_UI` rows with a pre-write guard so concurrent cashier typing
  in Excel is never overwritten.
"""

import hashlib
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
import urllib.error
import urllib.request

try:
    import openpyxl
except ImportError:
    openpyxl = None


FALLBACK_EXCEL_PATHS = [
    "K:\\Stat € A.xlsx",
    "K:\\Stat € B.xlsx",
]

DEFAULT_FAST_WATCHER_INTERVAL = 0.5
DEFAULT_CONTROL_POLL_INTERVAL = 5.0
DEFAULT_ACTIVE_CONTROL_POLL_INTERVAL = 1.0


def get_file_mtime(file_path: Optional[Path]) -> Optional[float]:
    """Safely returns the filesystem mtime of file_path, or None if inaccessible."""
    if file_path is None:
        return None
    try:
        if not file_path.exists():
            return None
        return float(os.path.getmtime(file_path))
    except Exception:
        return None


def create_agent_state(initial_time: Optional[float] = None) -> Dict[str, Any]:
    """
    Creates the single-thread runtime state dictionary used across 0.5s ticks
    to track file mtime, `applied_state_hash`, and Dual-Speed Timer / remote command state.
    """
    now = float(initial_time) if initial_time is not None else time.time()
    return {
        "last_seen_mtime": None,
        "active_excel_path": None,
        "last_control_poll_time": now,
        "last_push_time": now,
        "last_sync_iso": None,
        "force_sync_requested": False,
        "dirty_rescan": False,
        "has_active_transaction": False,
        "last_failed_push_time": None,
        "last_failed_mtime": None,
        "applied_state_hash": None,
        "cached_rows_by_idx": {},
    }


def setup_logging(base_dir: Path) -> logging.Logger:
    """Configures rotating daily file and console logging."""
    logs_dir = base_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    today_str = date.today().isoformat()
    log_file = logs_dir / f"agent_{today_str}.log"

    logger = logging.getLogger("ltdb_forwarder")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        file_handler = logging.FileHandler(str(log_file), encoding="utf-8")
        file_formatter = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s")
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)

        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(file_formatter)
        logger.addHandler(console_handler)

    return logger


def load_local_config(base_dir: Path) -> Dict[str, Any]:
    """Loads config.json from the agent directory."""
    config_path = base_dir / "config.json"
    if not config_path.exists():
        raise FileNotFoundError(f"Missing configuration file at {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_local_config(base_dir: Path, config_data: Dict[str, Any]) -> None:
    """Saves updated configuration to config.json atomically."""
    config_path = base_dir / "config.json"
    tmp_path = base_dir / "config.json.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(config_data, f, indent=2, ensure_ascii=False)
    tmp_path.replace(config_path)


def fetch_remote_config(base_dir: Path, local_config: Dict[str, Any], logger: logging.Logger) -> Dict[str, Any]:
    """
    Downloads runtime configuration from LTDB cloud.
    If the cloud is unreachable, falls back to local `fallback_config`.
    """
    base_url = local_config.get("ltdb_base_url", "http://127.0.0.1:8000").rstrip("/")
    endpoint = local_config.get("config_endpoint", "/api/v1/excel-synchronization/agent-config")
    url = f"{base_url}{endpoint}"
    timeout = local_config.get("http_timeout_seconds", 10)
    fallback = local_config.get("fallback_config", {})

    logger.info(f"Attempting remote configuration handshake with {url}...")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "LTDB-Edge-Forwarder/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            if response.status == 200:
                body = json.loads(response.read().decode("utf-8"))
                remote_data = body.get("data", {})
                logger.info(f"Remote configuration successfully retrieved: {remote_data}")
                local_config["fallback_config"] = remote_data
                save_local_config(base_dir, local_config)
                return remote_data
    except Exception as exc:
        logger.warning(
            f"Could not connect to LTDB at startup ({exc}). "
            f"Using cached fallback configuration: {fallback}"
        )

    return fallback


def cleanup_old_files(base_dir: Path, retention_days: int, logger: logging.Logger) -> None:
    """Deletes state JSON files and log files older than `retention_days`."""
    if retention_days <= 0:
        return

    cutoff_date = date.today() - timedelta(days=retention_days)
    logger.info(f"Running retention cleanup (cutoff: {cutoff_date.isoformat()}, retention: {retention_days} days)")

    state_dir = base_dir / "state"
    if state_dir.exists():
        for item in state_dir.glob("hashes_*.json"):
            date_str = item.stem.replace("hashes_", "")
            try:
                item_date = date.fromisoformat(date_str)
                if item_date < cutoff_date:
                    item.unlink(missing_ok=True)
                    logger.info(f"Removed expired state file: {item.name}")
            except ValueError:
                pass

    logs_dir = base_dir / "logs"
    if logs_dir.exists():
        for item in logs_dir.glob("agent_*.log"):
            date_str = item.stem.replace("agent_", "")
            try:
                item_date = date.fromisoformat(date_str)
                if item_date < cutoff_date:
                    item.unlink(missing_ok=True)
                    logger.info(f"Removed expired log file: {item.name}")
            except ValueError:
                pass


def is_file_eligible_for_today(file_path: Path, logger: Optional[logging.Logger] = None) -> bool:
    """Checks Level 1 (path existence) and Level 2 (`mtime == today`)."""
    try:
        if not file_path.exists():
            if logger:
                logger.debug(f"Level 1: Target file does not exist at {file_path}")
            return False
    except OSError as exc:
        if logger:
            logger.debug(f"Level 1: Cannot access path {file_path}: {exc}")
        return False

    try:
        mtime_timestamp = os.path.getmtime(file_path)
        file_mtime_date = datetime.fromtimestamp(mtime_timestamp).date()
        today = date.today()
        if file_mtime_date != today:
            if logger:
                logger.debug(
                    f"Level 2: File at {file_path} last modified on {file_mtime_date} != today ({today}). Skipping."
                )
            return False
        return True
    except Exception as exc:
        if logger:
            logger.error(f"Error checking file mtime for {file_path}: {exc}")
        return False


def get_candidate_excel_paths(config: Dict[str, Any]) -> List[Path]:
    """Returns candidate Excel file paths to check (configured first, then K: fallbacks)."""
    candidates: List[Path] = []
    configured_str = (config.get("excel_file_path") or "").strip()
    if configured_str:
        candidates.append(Path(configured_str))

    for fallback_str in FALLBACK_EXCEL_PATHS:
        fallback_path = Path(fallback_str)
        if fallback_path not in candidates:
            candidates.append(fallback_path)

    return candidates


def resolve_excel_path(config: Dict[str, Any], logger: Optional[logging.Logger] = None) -> Optional[Path]:
    """Finds the first eligible Excel file path for today among candidate paths."""
    for candidate in get_candidate_excel_paths(config):
        if is_file_eligible_for_today(candidate, logger):
            return candidate
    return None


def _clean_excel_cell_str(val: Any) -> Optional[str]:
    """
    Normalizes an Excel cell value to a stripped string.
    Handles numeric cells stored as float/int (e.g. phone numbers like `3401234567.0`).
    """
    if val is None:
        return None
    if isinstance(val, bool):
        return str(val).strip()
    if isinstance(val, int):
        return str(val).strip()
    if isinstance(val, float):
        if val.is_integer():
            return str(int(val)).strip()
        return str(val).strip()
    cleaned = str(val).strip()
    return cleaned or None


def compute_row_hash(row: Dict[str, Any]) -> str:
    """Computes a deterministic SHA-256 hash for an Excel row (including Col O phone)."""
    row_idx = row.get("excel_row_index")
    start_val = row.get("starting_price")
    sell_val = row.get("selling_price")
    col_idx = row.get("excel_file_column")
    is_exch = "1" if row.get("is_exchange") else "0"
    raw_code = (row.get("raw_article_code") or "").strip()
    phone_str = (row.get("phone_number") or "").strip()

    start_str = f"{float(start_val):.2f}" if start_val is not None else ""
    sell_str = f"{float(sell_val):.2f}" if sell_val is not None else ""
    col_str = str(col_idx) if col_idx is not None else ""

    canonical = f"{row_idx}|{start_str}|{sell_str}|{col_str}|{is_exch}|{raw_code}|{phone_str}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_daily_state(state_dir: Path, target_date: date) -> Dict[str, str]:
    """Loads the map of `{row_index: row_hash}` for the given date."""
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / f"hashes_{target_date.isoformat()}.json"
    if not state_file.exists():
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("rows", {})
    except Exception:
        return {}


def load_pending_rows(state_dir: Path, target_date: date) -> Set[int]:
    """Loads the set of `excel_row_index` values currently in `IDENTIFICATION_PENDING` state."""
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / f"hashes_{target_date.isoformat()}.json"
    if not state_file.exists():
        return set()
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {int(r) for r in data.get("pending_rows", [])}
    except Exception:
        return set()


def load_applied_state_hash(state_dir: Path, target_date: date) -> Optional[str]:
    """Loads the last `applied_state_hash` persisted for `target_date`."""
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / f"hashes_{target_date.isoformat()}.json"
    if not state_file.exists():
        return None
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            val = data.get("applied_state_hash")
            return str(val) if val else None
    except Exception:
        return None


def save_daily_state(
    state_dir: Path,
    target_date: date,
    row_hashes: Dict[str, str],
    pending_rows: Optional[Set[int]] = None,
    applied_state_hash: Optional[str] = None,
) -> None:
    """Saves the map of row hashes, pending identification rows, and `applied_state_hash` atomically."""
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / f"hashes_{target_date.isoformat()}.json"
    tmp_file = state_dir / f"hashes_{target_date.isoformat()}.json.tmp"

    resolved_hash = applied_state_hash
    if resolved_hash is None and state_file.exists():
        resolved_hash = load_applied_state_hash(state_dir, target_date)

    payload: Dict[str, Any] = {
        "date": target_date.isoformat(),
        "last_updated_at": datetime.now().isoformat(),
        "rows": row_hashes,
        "pending_rows": sorted(int(r) for r in (pending_rows or set())),
        "applied_state_hash": resolved_hash,
    }
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    tmp_file.replace(state_file)


def clear_daily_state(state_dir: Path, target_date: date) -> None:
    """Clears the daily hash cache file for `target_date` (used by remote command `force_sync`)."""
    state_file = state_dir / f"hashes_{target_date.isoformat()}.json"
    tmp_file = state_dir / f"hashes_{target_date.isoformat()}.json.tmp"
    state_file.unlink(missing_ok=True)
    tmp_file.unlink(missing_ok=True)


def _col_letter_to_zero_idx(letter: Optional[str], default_letter: str) -> int:
    """
    Converts an Excel column letter ('A'..'Z', 'AA'..'ZZ') to a 0-based index.
    Falls back to `default_letter` if invalid or empty.
    """
    for candidate in (letter, default_letter):
        cleaned = (candidate or "").strip().upper()
        if cleaned and cleaned.isalpha():
            idx_1based = 0
            for ch in cleaned:
                idx_1based = idx_1based * 26 + (ord(ch) - ord("A") + 1)
            return idx_1based - 1
    return ord(default_letter.upper()) - ord("A")


def read_excel_rows(
    file_path: Path,
    start_row: int = 2,
    code_column: str = "N",
    phone_column: str = "O",
    status_column: str = "P",
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """
    Reads rows using `openpyxl` (`read_only=True`, `data_only=True`).
    Streams from `start_row` up to 698, breaking when A-I cells are all None.
    """
    if not openpyxl:
        if logger:
            logger.error("openpyxl is not installed.")
        raise ImportError("openpyxl is required to read Excel files on edge.")

    code_col_idx = _col_letter_to_zero_idx(code_column, "N") if code_column else None
    phone_col_idx = _col_letter_to_zero_idx(phone_column, "O")
    status_col_idx = _col_letter_to_zero_idx(status_column, "P")

    max_col_to_read = max(
        16,
        (code_col_idx + 1) if code_col_idx is not None else 0,
        phone_col_idx + 1,
        status_col_idx + 1,
    )

    wb = openpyxl.load_workbook(str(file_path), read_only=True, data_only=True)
    sheet = wb.active

    extracted_rows: List[Dict[str, Any]] = []

    try:
        for row_idx, row in enumerate(
            sheet.iter_rows(min_row=start_row, max_row=698, min_col=1, max_col=max_col_to_read),
            start=start_row,
        ):
            if all(cell.value is None for cell in row[0:9]):
                break

            starting_price_val = None
            selling_price_val = None
            found_category_col = None
            is_unprocessable = False

            try:
                val_a = row[0].value
                if val_a is not None:
                    starting_price_val = float(val_a)
            except (ValueError, TypeError):
                is_unprocessable = True

            for col_idx in range(1, 9):
                cell = row[col_idx]
                if cell.value is not None:
                    found_category_col = col_idx - 1
                    try:
                        selling_price_val = float(cell.value)
                    except (ValueError, TypeError):
                        is_unprocessable = True
                    break

            is_exchange = False
            if len(row) > 11:
                val_l = row[11].value
                if val_l is not None and str(val_l).strip().upper() == "X":
                    is_exchange = True
            if (starting_price_val is not None and starting_price_val < 0) or (
                selling_price_val is not None and selling_price_val < 0
            ):
                is_exchange = True

            raw_article_code = None
            if code_col_idx is not None and code_col_idx < len(row):
                val_code = row[code_col_idx].value
                if val_code is not None:
                    raw_article_code = str(val_code).strip() or None

            phone_number = None
            if phone_col_idx < len(row):
                phone_number = _clean_excel_cell_str(row[phone_col_idx].value)

            extracted_rows.append(
                {
                    "excel_row_index": row_idx,
                    "excel_file_column": found_category_col,
                    "starting_price": starting_price_val,
                    "selling_price": selling_price_val,
                    "is_exchange": is_exchange,
                    "raw_article_code": raw_article_code,
                    "is_unprocessable": is_unprocessable,
                    "phone_number": phone_number,
                }
            )
    finally:
        wb.close()

    return extracted_rows


def push_batch_to_ltdb(
    base_url: str,
    push_endpoint: str,
    target_date: date,
    rows: List[Dict[str, Any]],
    timeout: int,
    logger: logging.Logger,
    out_full_state: Optional[Dict[str, Any]] = None,
    agent_status: Optional[Dict[str, Any]] = None,
    out_agent_commands: Optional[List[Dict[str, Any]]] = None,
    out_response_meta: Optional[Dict[str, Any]] = None,
) -> Optional[List[int]]:
    """
    Sends rows (or control/status poll if empty) to LTDB cloud API.
    Returns `confirmed_row_indexes` if 200 OK.
    If `out_full_state` (a mutable dict) is provided and LTDB returned a non-null `full_state`,
    updates `out_full_state` with `resp_data["full_state"]`.
    If `out_agent_commands` is provided, appends `resp_data["agent_commands"]`.
    If `out_response_meta` is provided, records response-level flags (`has_active_transaction`).
    Returns None if an HTTP/network error occurred.
    """
    url = f"{base_url.rstrip('/')}{push_endpoint}"
    payload: Dict[str, Any] = {
        "date": target_date.isoformat(),
        "rows": rows,
    }
    if agent_status is not None:
        payload["agent_status"] = agent_status
    payload_bytes = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload_bytes,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "LTDB-Edge-Forwarder/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            if response.status == 200:
                resp_data = json.loads(response.read().decode("utf-8"))
                confirmed = resp_data.get("confirmed_row_indexes", [])
                if out_full_state is not None and isinstance(resp_data.get("full_state"), dict):
                    out_full_state.clear()
                    out_full_state.update(resp_data["full_state"])
                if out_agent_commands is not None:
                    out_agent_commands.extend(resp_data.get("agent_commands", []) or [])
                if out_response_meta is not None and "has_active_transaction" in resp_data:
                    out_response_meta["has_active_transaction"] = bool(
                        resp_data.get("has_active_transaction", False)
                    )
                logger.info(
                    f"Successfully pushed batch to LTDB ({len(rows)} sent, {len(confirmed)} confirmed by cloud)"
                )
                return confirmed
    except urllib.error.HTTPError as http_err:
        if http_err.code == 409:
            logger.warning(
                f"Batch rejected by LTDB (Level 3 Historical file detected): {http_err.reason}"
            )
        else:
            logger.error(f"HTTP error pushing batch to LTDB: {http_err.code} {http_err.reason}")
    except Exception as exc:
        logger.error(f"Connection error pushing batch to LTDB ({url}): {exc}")

    return None


def _invoke_push_batch(response_meta: Dict[str, Any], **kwargs: Any) -> Optional[List[int]]:
    """Calls `push_batch_to_ltdb`, falling back cleanly if a custom test stub omits `out_response_meta`."""
    try:
        return push_batch_to_ltdb(**kwargs, out_response_meta=response_meta)
    except TypeError as exc:
        if "out_response_meta" not in str(exc):
            raise
        return push_batch_to_ltdb(**kwargs)


def _numbers_equal(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        return round(float(a), 2) == round(float(b), 2)
    except (ValueError, TypeError):
        return False


def _strings_equal(a: Any, b: Any) -> bool:
    sa = _clean_excel_cell_str(a) or ""
    sb = _clean_excel_cell_str(b) or ""
    return sa == sb


def _row_matches_sheet_cells(
    sheet_row_values_a_to_i: List[Any],
    state_row: Dict[str, Any],
) -> bool:
    """Checks whether an existing non-empty A..I row in Excel already matches `state_row`."""
    if not _numbers_equal(sheet_row_values_a_to_i[0], state_row.get("starting_price")):
        return False
    cat_col = state_row.get("excel_file_column")
    sell_val = state_row.get("selling_price")
    for idx in range(1, 9):
        expected = sell_val if (cat_col is not None and idx == int(cat_col) + 1) else None
        if not _numbers_equal(sheet_row_values_a_to_i[idx], expected):
            return False
    return True


def _apply_full_state_via_openpyxl(
    excel_path: Path,
    full_state: Dict[str, Any],
    known_row_indices: Set[int],
    code_column: str = "N",
    phone_column: str = "O",
    status_column: str = "P",
    logger: Optional[logging.Logger] = None,
) -> bool:
    """
    Writes LTDB's declarative `full_state` strictly to managed columns (`Col A`, `Col B..I`,
    `Col L`, `code_column`, `phone_column`, `status_column`) and ONLY on the valued rows in
    `full_state["rows"]` via `openpyxl`.
    Returns True if the state is fully applied in Excel (even if 0 cells needed modification),
    or False if deferred (e.g. concurrent cashier typing detected by write-guard or file error).
    """
    rows = full_state.get("rows") or []
    if not rows:
        return True
    if not openpyxl:
        return False

    code_col_1b = _col_letter_to_zero_idx(code_column, "N") + 1 if code_column else None
    phone_col_1b = _col_letter_to_zero_idx(phone_column, "O") + 1
    status_col_1b = _col_letter_to_zero_idx(status_column, "P") + 1

    try:
        wb = openpyxl.load_workbook(str(excel_path))
    except Exception as exc:
        if logger:
            logger.error(f"Failed to open {excel_path} for full_state via openpyxl: {exc}")
        return False

    try:
        sheet = wb.active

        # Pre-write guard: ensure no newly appended LTDB_UI row collides with concurrent cashier typing
        for s_row in rows:
            r_idx = int(s_row["excel_row_index"])
            if r_idx not in known_row_indices:
                live_a_to_i = [sheet.cell(row=r_idx, column=c).value for c in range(1, 10)]
                if any(v is not None for v in live_a_to_i) and not _row_matches_sheet_cells(
                    live_a_to_i, s_row
                ):
                    if logger:
                        logger.warning(
                            f"Write-guard triggered on row {r_idx}: concurrent Excel entry detected; "
                            f"deferring full_state to let LTDB shift UI row on next tick."
                        )
                    wb.close()
                    return False

        modified = False
        for s_row in rows:
            r_idx = int(s_row["excel_row_index"])
            start_val = (
                float(s_row["starting_price"])
                if s_row.get("starting_price") is not None
                else None
            )
            sell_val = (
                float(s_row["selling_price"])
                if s_row.get("selling_price") is not None
                else None
            )
            cat_col = s_row.get("excel_file_column")
            is_exch = bool(s_row.get("is_exchange"))
            raw_code = (s_row.get("raw_article_code") or "").strip() or None
            col_o_val = (s_row.get("col_o_phone") or "").strip() or None
            col_p_val = (s_row.get("col_p_status") or "").strip() or None

            # Col A (1): starting_price
            cur_a = sheet.cell(row=r_idx, column=1).value
            if not _numbers_equal(cur_a, start_val):
                sheet.cell(row=r_idx, column=1).value = start_val
                modified = True

            # Col B..I (2..9): selling_price in target category column, None in other B..I cells
            if cat_col is not None:
                target_col_1b = int(cat_col) + 2
                for col_1b in range(2, 10):
                    desired = sell_val if col_1b == target_col_1b else None
                    cur_v = sheet.cell(row=r_idx, column=col_1b).value
                    if not _numbers_equal(cur_v, desired):
                        sheet.cell(row=r_idx, column=col_1b).value = desired
                        modified = True
            elif sell_val is None:
                for col_1b in range(2, 10):
                    if sheet.cell(row=r_idx, column=col_1b).value is not None:
                        sheet.cell(row=r_idx, column=col_1b).value = None
                        modified = True

            # Col L (12): exchange marker ('X' when positive-price return or already marked; None when not exchange)
            cur_l = _clean_excel_cell_str(sheet.cell(row=r_idx, column=12).value)
            has_neg_price = (start_val is not None and start_val < 0) or (
                sell_val is not None and sell_val < 0
            )
            if not is_exch:
                if cur_l is not None and cur_l.upper() == "X":
                    sheet.cell(row=r_idx, column=12).value = None
                    modified = True
            else:
                if not has_neg_price and (cur_l is None or cur_l.upper() != "X"):
                    sheet.cell(row=r_idx, column=12).value = "X"
                    modified = True

            # Configured code_column (default Col N)
            if code_col_1b is not None:
                cur_code = sheet.cell(row=r_idx, column=code_col_1b).value
                if not _strings_equal(cur_code, raw_code):
                    sheet.cell(row=r_idx, column=code_col_1b).value = raw_code
                    modified = True

            # Configured phone_column (default Col O — None wipes GDPR PII)
            cur_o = sheet.cell(row=r_idx, column=phone_col_1b).value
            if not _strings_equal(cur_o, col_o_val):
                sheet.cell(row=r_idx, column=phone_col_1b).value = col_o_val
                modified = True

            # Configured status_column (default Col P — None wipes GDPR PII)
            cur_p = sheet.cell(row=r_idx, column=status_col_1b).value
            if not _strings_equal(cur_p, col_p_val):
                sheet.cell(row=r_idx, column=status_col_1b).value = col_p_val
                modified = True

        if modified:
            wb.save(str(excel_path))
        wb.close()
        return True
    except Exception as exc:
        if logger:
            logger.error(f"Failed to apply full_state via openpyxl on {excel_path}: {exc}")
        try:
            wb.close()
        except Exception:
            pass
        return False


def _apply_full_state_via_windows_com(
    excel_path: Path,
    full_state: Dict[str, Any],
    known_row_indices: Set[int],
    code_column: str = "N",
    phone_column: str = "O",
    status_column: str = "P",
    logger: Optional[logging.Logger] = None,
    max_retries: int = 10,
) -> Optional[bool]:
    """
    Writes LTDB's declarative `full_state` live into an open Excel workbook via `pywin32` COM,
    touching ONLY managed columns and ONLY valued rows in `full_state["rows"]`.
    Returns:
    - `True` if applied via COM,
    - `False` if aborted due to concurrent cashier write-guard or Edit Mode timeout,
    - `None` if `win32com` is unavailable or workbook is not open in Excel (caller may fallback to openpyxl).
    """
    rows = full_state.get("rows") or []
    if not rows:
        return True

    try:
        import win32com.client  # type: ignore
    except ImportError:
        return None

    code_col_1b = _col_letter_to_zero_idx(code_column, "N") + 1 if code_column else None
    phone_col_1b = _col_letter_to_zero_idx(phone_column, "O") + 1
    status_col_1b = _col_letter_to_zero_idx(status_column, "P") + 1

    target_name = excel_path.name.lower()
    target_resolved = (
        str(excel_path.resolve()).lower() if excel_path.exists() else str(excel_path).lower()
    )

    for attempt in range(1, max_retries + 1):
        try:
            excel_app = win32com.client.GetActiveObject("Excel.Application")
            target_wb = None
            for wb in excel_app.Workbooks:
                wb_full = str(getattr(wb, "FullName", "")).lower()
                wb_name = str(getattr(wb, "Name", "")).lower()
                if wb_full == target_resolved or wb_name == target_name:
                    target_wb = wb
                    break

            if target_wb is None:
                return None

            sheet = target_wb.ActiveSheet

            # Pre-write guard on COM sheet
            for s_row in rows:
                r_idx = int(s_row["excel_row_index"])
                if r_idx not in known_row_indices:
                    live_a_to_i = [sheet.Cells(r_idx, c).Value for c in range(1, 10)]
                    if any(v is not None for v in live_a_to_i) and not _row_matches_sheet_cells(
                        live_a_to_i, s_row
                    ):
                        if logger:
                            logger.warning(
                                f"COM write-guard triggered on row {r_idx}: concurrent Excel entry detected."
                            )
                        return False

            modified = False
            for s_row in rows:
                r_idx = int(s_row["excel_row_index"])
                start_val = (
                    float(s_row["starting_price"])
                    if s_row.get("starting_price") is not None
                    else None
                )
                sell_val = (
                    float(s_row["selling_price"])
                    if s_row.get("selling_price") is not None
                    else None
                )
                cat_col = s_row.get("excel_file_column")
                is_exch = bool(s_row.get("is_exchange"))
                raw_code = (s_row.get("raw_article_code") or "").strip() or None
                col_o_val = (s_row.get("col_o_phone") or "").strip() or None
                col_p_val = (s_row.get("col_p_status") or "").strip() or None

                if not _numbers_equal(sheet.Cells(r_idx, 1).Value, start_val):
                    sheet.Cells(r_idx, 1).Value = start_val
                    modified = True

                if cat_col is not None:
                    target_col_1b = int(cat_col) + 2
                    for col_1b in range(2, 10):
                        desired = sell_val if col_1b == target_col_1b else None
                        if not _numbers_equal(sheet.Cells(r_idx, col_1b).Value, desired):
                            sheet.Cells(r_idx, col_1b).Value = desired
                            modified = True
                elif sell_val is None:
                    for col_1b in range(2, 10):
                        if sheet.Cells(r_idx, col_1b).Value is not None:
                            sheet.Cells(r_idx, col_1b).Value = None
                            modified = True

                cur_l = _clean_excel_cell_str(sheet.Cells(r_idx, 12).Value)
                has_neg_price = (start_val is not None and start_val < 0) or (
                    sell_val is not None and sell_val < 0
                )
                if not is_exch:
                    if cur_l is not None and cur_l.upper() == "X":
                        sheet.Cells(r_idx, 12).Value = None
                        modified = True
                else:
                    if not has_neg_price and (cur_l is None or cur_l.upper() != "X"):
                        sheet.Cells(r_idx, 12).Value = "X"
                        modified = True

                if code_col_1b is not None:
                    if not _strings_equal(sheet.Cells(r_idx, code_col_1b).Value, raw_code):
                        sheet.Cells(r_idx, code_col_1b).Value = raw_code
                        modified = True

                if not _strings_equal(sheet.Cells(r_idx, phone_col_1b).Value, col_o_val):
                    sheet.Cells(r_idx, phone_col_1b).Value = col_o_val
                    modified = True

                if not _strings_equal(sheet.Cells(r_idx, status_col_1b).Value, col_p_val):
                    sheet.Cells(r_idx, status_col_1b).Value = col_p_val
                    modified = True

            if modified:
                target_wb.Save()
            return True
        except Exception as exc:
            if logger:
                logger.warning(
                    f"COM full_state write attempt {attempt}/{max_retries} deferred (Excel Edit Mode / busy): {exc}"
                )
            time.sleep(min(0.5 * attempt, 2.0))

    return False


def apply_full_state_to_excel(
    excel_path: Path,
    full_state: Dict[str, Any],
    known_row_indices: Optional[Set[int]] = None,
    target_os: str = "mac",
    logger: Optional[logging.Logger] = None,
    code_column: str = "N",
    phone_column: str = "O",
    status_column: str = "P",
) -> bool:
    """
    Applies LTDB's declarative `full_state` strictly to managed columns and valued rows.
    Returns True only when the state has been cleanly verified/persisted on `excel_path`.
    """
    if not full_state or not isinstance(full_state, dict):
        return False

    known = set(known_row_indices or set())
    norm_os = (target_os or "mac").strip().lower()
    if norm_os in ("windows", "win", "win32"):
        com_result = _apply_full_state_via_windows_com(
            excel_path=excel_path,
            full_state=full_state,
            known_row_indices=known,
            code_column=code_column,
            phone_column=phone_column,
            status_column=status_column,
            logger=logger,
        )
        if com_result is not None:
            return com_result

    return _apply_full_state_via_openpyxl(
        excel_path=excel_path,
        full_state=full_state,
        known_row_indices=known,
        code_column=code_column,
        phone_column=phone_column,
        status_column=status_column,
        logger=logger,
    )


def reconcile_hashes_from_full_state(
    full_state: Dict[str, Any],
    saved_hashes: Dict[str, str],
    pending_rows: Set[int],
    current_rows_by_idx: Dict[int, Dict[str, Any]],
) -> None:
    """
    Reconciles `saved_hashes`, `pending_rows`, and `current_rows_by_idx` from an applied
    `full_state` so GDPR wipes, spread percentage discounts, and `LTDB_UI` rows never cause
    self-triggering delta pushes on subsequent ticks.
    """
    pending_rows.clear()
    for s_row in full_state.get("rows") or []:
        r_idx = int(s_row["excel_row_index"])
        row_dict = {
            "excel_row_index": r_idx,
            "excel_file_column": s_row.get("excel_file_column"),
            "starting_price": s_row.get("starting_price"),
            "selling_price": s_row.get("selling_price"),
            "is_exchange": bool(s_row.get("is_exchange")),
            "raw_article_code": (s_row.get("raw_article_code") or "").strip() or None,
            "is_unprocessable": False,
            "phone_number": (s_row.get("col_o_phone") or "").strip() or None,
        }
        current_rows_by_idx[r_idx] = row_dict
        saved_hashes[str(r_idx)] = compute_row_hash(row_dict)
        if bool(s_row.get("identification_pending")) or bool(s_row.get("close_on_save")):
            pending_rows.add(r_idx)


def execute_agent_commands(
    commands: List[Dict[str, Any]],
    base_dir: Path,
    runtime_config: Dict[str, Any],
    local_config: Dict[str, Any],
    agent_state: Optional[Dict[str, Any]],
    target_date: date,
    logger: logging.Logger,
) -> None:
    """
    Sequentially executes remote management commands received from LTDB:
    - `update_excel_path`
    - `force_sync`
    - `update_config`
    """
    if not commands:
        return

    state_dir = base_dir / "state"
    fallback_cfg = local_config.setdefault("fallback_config", {})

    for cmd in commands:
        if not isinstance(cmd, dict):
            continue
        cmd_name = str(cmd.get("command") or "").strip().lower()
        if not cmd_name:
            continue

        if cmd_name == "update_excel_path":
            new_path = str(cmd.get("new_excel_path") or cmd.get("excel_file_path") or "").strip()
            if new_path:
                logger.info(f"Executing remote command 'update_excel_path' -> {new_path}")
                runtime_config["excel_file_path"] = new_path
                fallback_cfg["excel_file_path"] = new_path
                save_local_config(base_dir, local_config)
                if agent_state is not None:
                    agent_state["last_seen_mtime"] = None
                    agent_state["active_excel_path"] = None
                    agent_state["applied_state_hash"] = None
                    agent_state["cached_rows_by_idx"] = {}

        elif cmd_name == "force_sync":
            logger.info("Executing remote command 'force_sync': clearing daily hash state and scheduling full scan.")
            clear_daily_state(state_dir, target_date)
            if agent_state is not None:
                agent_state["force_sync_requested"] = True
                agent_state["last_seen_mtime"] = None
                agent_state["applied_state_hash"] = None
                agent_state["cached_rows_by_idx"] = {}

        elif cmd_name == "update_config":
            raw_data = cmd.get("data")
            update_data = (
                raw_data
                if isinstance(raw_data, dict)
                else {k: v for k, v in cmd.items() if k != "command"}
            )
            if update_data:
                logger.info(f"Executing remote command 'update_config' -> {update_data}")
                reset_mtime = False
                runtime_keys = {
                    "excel_file_path",
                    "excel_code_column",
                    "excel_phone_column",
                    "excel_status_column",
                    "start_row",
                    "excel_polling_interval",
                    "active_transaction_polling_interval",
                    "retention_days",
                    "control_polling_interval_seconds",
                    "active_transaction_polling_interval_seconds",
                    "fast_watcher_interval_seconds",
                }
                local_top_keys = {
                    "control_polling_interval_seconds",
                    "active_transaction_polling_interval_seconds",
                    "fast_watcher_interval_seconds",
                    "heartbeat_interval_seconds",
                    "http_timeout_seconds",
                    "target_os",
                }
                structural_keys = {
                    "excel_file_path",
                    "excel_code_column",
                    "excel_phone_column",
                    "excel_status_column",
                    "start_row",
                }
                for key, val in update_data.items():
                    if val is None:
                        continue
                    if key in structural_keys and runtime_config.get(key) != val:
                        reset_mtime = True
                    if key in runtime_keys:
                        runtime_config[key] = val
                        fallback_cfg[key] = val
                    if key in local_top_keys:
                        local_config[key] = val

                save_local_config(base_dir, local_config)
                if reset_mtime and agent_state is not None:
                    agent_state["last_seen_mtime"] = None
                    agent_state["active_excel_path"] = None
                    agent_state["applied_state_hash"] = None
                    agent_state["cached_rows_by_idx"] = {}
        else:
            logger.warning(f"Unknown remote command ignored: {cmd_name}")


def _apply_full_state_and_sync_cache(
    excel_path: Path,
    full_state: Dict[str, Any],
    current_rows_by_idx: Dict[int, Dict[str, Any]],
    saved_hashes: Dict[str, str],
    pending_rows: Set[int],
    state_dir: Path,
    target_date: date,
    target_os: str,
    start_row: int,
    code_col: str,
    phone_col: str,
    status_col: str,
    logger: logging.Logger,
    agent_state: Optional[Dict[str, Any]] = None,
    pre_read_mtime: Optional[float] = None,
) -> bool:
    """
    Applies `full_state` to `excel_path` (if non-empty), updates `saved_hashes`, `pending_rows`,
    and `applied_state_hash` ONLY if the write succeeded, and refreshes `last_seen_mtime`
    (preserving `dirty_rescan = True` if the cashier saved Excel while the HTTP call was in flight).
    """
    if not current_rows_by_idx:
        if agent_state is not None and agent_state.get("cached_rows_by_idx"):
            current_rows_by_idx.update(
                {int(k): dict(v) for k, v in agent_state["cached_rows_by_idx"].items()}
            )
        else:
            try:
                loaded_rows = read_excel_rows(
                    excel_path,
                    start_row=start_row,
                    code_column=code_col,
                    phone_column=phone_col,
                    status_column=status_col,
                    logger=logger,
                )
                for r in loaded_rows:
                    current_rows_by_idx[int(r["excel_row_index"])] = dict(r)
            except Exception:
                pass

    pre_apply_mtime = get_file_mtime(excel_path)
    concurrent_disk_save = bool(
        pre_read_mtime is not None
        and pre_apply_mtime is not None
        and pre_apply_mtime != pre_read_mtime
    )

    known_indices = set(current_rows_by_idx.keys())
    applied_ok = apply_full_state_to_excel(
        excel_path=excel_path,
        full_state=full_state,
        known_row_indices=known_indices,
        target_os=target_os,
        logger=logger,
        code_column=code_col,
        phone_column=phone_col,
        status_column=status_col,
    )
    if not applied_ok:
        save_daily_state(state_dir, target_date, saved_hashes, pending_rows=pending_rows)
        if agent_state is not None and concurrent_disk_save:
            agent_state["dirty_rescan"] = True
        return False

    reconcile_hashes_from_full_state(
        full_state=full_state,
        saved_hashes=saved_hashes,
        pending_rows=pending_rows,
        current_rows_by_idx=current_rows_by_idx,
    )
    new_state_hash = str(full_state.get("state_hash") or "") or None
    save_daily_state(
        state_dir=state_dir,
        target_date=target_date,
        row_hashes=saved_hashes,
        pending_rows=pending_rows,
        applied_state_hash=new_state_hash,
    )

    if agent_state is not None:
        agent_state["applied_state_hash"] = new_state_hash
        agent_state["cached_rows_by_idx"] = {
            k: dict(v) for k, v in current_rows_by_idx.items()
        }
        post_save_mtime = get_file_mtime(excel_path)
        if post_save_mtime is not None:
            agent_state["last_seen_mtime"] = post_save_mtime
        agent_state["active_excel_path"] = str(excel_path)
        if concurrent_disk_save:
            agent_state["dirty_rescan"] = True

    return True


def _get_control_poll_interval(config: Dict[str, Any], local_config: Dict[str, Any]) -> float:
    """Determines the Timer 2 IDLE (Control & Status Polling) interval in seconds."""
    if "control_polling_interval_seconds" in config:
        return float(config["control_polling_interval_seconds"])
    if "control_polling_interval_seconds" in local_config:
        return float(local_config["control_polling_interval_seconds"])
    if "heartbeat_interval_seconds" in local_config:
        return float(local_config["heartbeat_interval_seconds"])
    if "excel_polling_interval" in config:
        return float(config["excel_polling_interval"])
    return DEFAULT_CONTROL_POLL_INTERVAL


def _get_active_control_poll_interval(config: Dict[str, Any], local_config: Dict[str, Any]) -> float:
    """Determines the Timer 2 FAST (active transaction) polling interval in seconds."""
    for src, key in (
        (config, "active_transaction_polling_interval_seconds"),
        (config, "active_transaction_polling_interval"),
        (local_config, "active_transaction_polling_interval_seconds"),
        (local_config, "active_transaction_polling_interval"),
    ):
        if key in src and src[key] is not None:
            return max(0.2, float(src[key]))
    return DEFAULT_ACTIVE_CONTROL_POLL_INTERVAL


def _update_polling_mode(
    agent_state: Optional[Dict[str, Any]],
    response_meta: Dict[str, Any],
    received_full_state: Optional[Dict[str, Any]],
    active_interval: float,
    idle_interval: float,
    logger: logging.Logger,
) -> None:
    """Updates `has_active_transaction` in `agent_state` and logs Dual-Speed mode transitions."""
    if agent_state is None:
        return

    prev_active = bool(agent_state.get("has_active_transaction", False))
    if "has_active_transaction" in response_meta:
        new_active = bool(response_meta["has_active_transaction"])
    elif received_full_state:
        new_active = any(
            bool(r.get("col_o_phone") or r.get("col_p_status"))
            for r in (received_full_state.get("rows") or [])
        )
    else:
        new_active = prev_active

    agent_state["has_active_transaction"] = new_active
    if new_active != prev_active:
        if new_active:
            logger.info(
                f"Control polling mode switched: IDLE ({idle_interval}s) -> ACTIVE ({active_interval}s)"
            )
        else:
            logger.info(
                f"Control polling mode switched: ACTIVE ({active_interval}s) -> IDLE ({idle_interval}s)"
            )


def _build_agent_status(
    configured_str: str,
    excel_path: Optional[Path],
    file_readable: bool,
    agent_state: Optional[Dict[str, Any]],
    state_dir: Path,
    target_date: date,
) -> Dict[str, Any]:
    """Builds the diagnostic status payload (with `applied_state_hash`) sent to LTDB."""
    applied_hash = None
    if agent_state is not None:
        applied_hash = agent_state.get("applied_state_hash")
    if applied_hash is None:
        applied_hash = load_applied_state_hash(state_dir, target_date)
        if agent_state is not None and applied_hash is not None:
            agent_state["applied_state_hash"] = applied_hash

    return {
        "configured_file": configured_str or None,
        "monitored_file": str(excel_path) if excel_path is not None else None,
        "file_readable": bool(file_readable and excel_path is not None),
        "last_sync_at": agent_state.get("last_sync_iso") if agent_state is not None else None,
        "applied_state_hash": applied_hash,
    }


def run_cycle(
    base_dir: Path,
    config: Dict[str, Any],
    local_config: Dict[str, Any],
    logger: logging.Logger,
    last_push_time: float = 0.0,
    agent_state: Optional[Dict[str, Any]] = None,
) -> float:
    """
    Executes a single iteration of the Single-Thread Dual-Timer loop:
    - Timer 1 (Fast Data Watcher, every 0.5s): reads active Excel file on mtime change or `force_sync`,
      pushes delta + pending confirmation rows, applies declarative `full_state` if returned, and
      updates `applied_state_hash` + `last_seen_mtime`.
    - Timer 2 (Control & Status Polling, every 5s): runs ALWAYS, reports `applied_state_hash`,
      executes remote `agent_commands`, and applies `full_state` (GDPR wipes, WhatsApp discounts,
      `LTDB_UI` rows) whenever LTDB signals a hash mismatch.
    """
    today = date.today()
    candidates = get_candidate_excel_paths(config)
    configured_str = (config.get("excel_file_path") or "").strip()

    start_row = int(config.get("start_row", 2))
    code_col = str(config.get("excel_code_column", "N"))
    phone_col = str(config.get("excel_phone_column", "O"))
    status_col = str(config.get("excel_status_column", "P"))
    base_url = local_config.get("ltdb_base_url", "http://127.0.0.1:8000")
    push_endpoint = local_config.get("push_endpoint", "/api/v1/excel-synchronization/push-batch")
    timeout = local_config.get("http_timeout_seconds", 10)
    idle_control_interval = _get_control_poll_interval(config, local_config)
    active_control_interval = _get_active_control_poll_interval(config, local_config)
    target_os = str(
        local_config.get("target_os")
        or ("windows" if sys.platform == "win32" else "mac")
    ).strip().lower()
    state_dir = base_dir / "state"
    now = time.time()

    excel_path: Optional[Path] = None
    for candidate in candidates:
        if is_file_eligible_for_today(candidate, logger):
            excel_path = candidate
            if configured_str and candidate != Path(configured_str):
                logger.info(
                    f"Configured Excel file not active today; fallback reading from: {candidate}"
                )
            break

    current_mtime = get_file_mtime(excel_path) if excel_path is not None else None
    file_readable = excel_path is not None and current_mtime is not None

    force_sync = bool(agent_state.get("force_sync_requested")) if agent_state is not None else False
    dirty_rescan = bool(agent_state.get("dirty_rescan")) if agent_state is not None else False
    mtime_changed = True
    if agent_state is not None and not force_sync and not dirty_rescan:
        last_mtime = agent_state.get("last_seen_mtime")
        last_path = agent_state.get("active_excel_path")
        if (
            excel_path is not None
            and last_mtime is not None
            and last_path == str(excel_path)
            and current_mtime == last_mtime
        ):
            mtime_changed = False
        else:
            last_fail_t = agent_state.get("last_failed_push_time")
            last_fail_m = agent_state.get("last_failed_mtime")
            if (
                last_fail_t is not None
                and last_fail_m is not None
                and current_mtime == last_fail_m
                and (now - float(last_fail_t)) < idle_control_interval
            ):
                mtime_changed = False

    pushed_in_timer1 = False
    current_rows_by_idx: Dict[int, Dict[str, Any]] = {}

    # -----------------------------------------------------------------------
    # TIMER 1: Fast Data Watcher
    # -----------------------------------------------------------------------
    if excel_path is not None and mtime_changed:
        pre_read_mtime = current_mtime
        current_rows = None
        try:
            current_rows = read_excel_rows(
                excel_path,
                start_row=start_row,
                code_column=code_col,
                phone_column=phone_col,
                status_column=status_col,
                logger=logger,
            )
        except Exception as exc:
            logger.error(f"Failed to read Excel file at {excel_path}: {exc}")
            file_readable = False
            for candidate in candidates:
                if candidate == excel_path or not is_file_eligible_for_today(candidate, logger):
                    continue
                try:
                    pre_read_mtime = get_file_mtime(candidate)
                    current_rows = read_excel_rows(
                        candidate,
                        start_row=start_row,
                        code_column=code_col,
                        phone_column=phone_col,
                        status_column=status_col,
                        logger=logger,
                    )
                    excel_path = candidate
                    current_mtime = pre_read_mtime
                    file_readable = True
                    break
                except Exception as fallback_exc:
                    logger.error(f"Failed to read fallback Excel file at {candidate}: {fallback_exc}")

        if current_rows is not None and excel_path is not None:
            if agent_state is not None and force_sync:
                agent_state["force_sync_requested"] = False

            saved_hashes = load_daily_state(state_dir, today)
            pending_rows = load_pending_rows(state_dir, today)

            delta_rows = []
            computed_hashes_by_row: Dict[str, str] = {}

            for row in current_rows:
                row_idx_int = int(row["excel_row_index"])
                row_idx_str = str(row_idx_int)
                current_rows_by_idx[row_idx_int] = dict(row)
                h = compute_row_hash(row)
                computed_hashes_by_row[row_idx_str] = h

                if (
                    row_idx_str not in saved_hashes
                    or saved_hashes[row_idx_str] != h
                    or row_idx_int in pending_rows
                ):
                    delta_rows.append(row)

            if agent_state is not None:
                agent_state["cached_rows_by_idx"] = {
                    k: dict(v) for k, v in current_rows_by_idx.items()
                }

            if delta_rows:
                logger.info(
                    f"Detected {len(delta_rows)} modified/new/pending row(s). Pushing delta to LTDB..."
                )
                received_full_state: Dict[str, Any] = {}
                received_commands: List[Dict[str, Any]] = []
                received_meta: Dict[str, Any] = {}
                agent_status = _build_agent_status(
                    configured_str, excel_path, file_readable, agent_state, state_dir, today
                )
                confirmed_indexes = _invoke_push_batch(
                    received_meta,
                    base_url=base_url,
                    push_endpoint=push_endpoint,
                    target_date=today,
                    rows=delta_rows,
                    timeout=timeout,
                    logger=logger,
                    out_full_state=received_full_state,
                    agent_status=agent_status,
                    out_agent_commands=received_commands,
                )

                if confirmed_indexes is not None:
                    pushed_in_timer1 = True
                    now = time.time()
                    last_push_time = now
                    if agent_state is not None:
                        agent_state["last_push_time"] = now
                        agent_state["last_control_poll_time"] = now
                        agent_state["last_sync_iso"] = datetime.now().isoformat()
                        agent_state["dirty_rescan"] = False
                        agent_state["last_failed_push_time"] = None
                        agent_state["last_failed_mtime"] = None

                    _update_polling_mode(
                        agent_state=agent_state,
                        response_meta=received_meta,
                        received_full_state=received_full_state,
                        active_interval=active_control_interval,
                        idle_interval=idle_control_interval,
                        logger=logger,
                    )

                    for idx in confirmed_indexes:
                        idx_str = str(idx)
                        if idx_str in computed_hashes_by_row:
                            saved_hashes[idx_str] = computed_hashes_by_row[idx_str]

                    if received_full_state:
                        _apply_full_state_and_sync_cache(
                            excel_path=excel_path,
                            full_state=received_full_state,
                            current_rows_by_idx=current_rows_by_idx,
                            saved_hashes=saved_hashes,
                            pending_rows=pending_rows,
                            state_dir=state_dir,
                            target_date=today,
                            target_os=target_os,
                            start_row=start_row,
                            code_col=code_col,
                            phone_col=phone_col,
                            status_col=status_col,
                            logger=logger,
                            agent_state=agent_state,
                            pre_read_mtime=pre_read_mtime,
                        )
                    else:
                        save_daily_state(state_dir, today, saved_hashes, pending_rows=pending_rows)
                        if agent_state is not None:
                            if pre_read_mtime is not None:
                                agent_state["last_seen_mtime"] = pre_read_mtime
                            post_mtime = get_file_mtime(excel_path)
                            if (
                                pre_read_mtime is not None
                                and post_mtime is not None
                                and post_mtime != pre_read_mtime
                            ):
                                agent_state["dirty_rescan"] = True
                            agent_state["active_excel_path"] = str(excel_path)

                    if received_commands:
                        execute_agent_commands(
                            commands=received_commands,
                            base_dir=base_dir,
                            runtime_config=config,
                            local_config=local_config,
                            agent_state=agent_state,
                            target_date=today,
                            logger=logger,
                        )
                    return last_push_time
                else:
                    if agent_state is not None:
                        fail_now = time.time()
                        agent_state["last_failed_push_time"] = fail_now
                        agent_state["last_failed_mtime"] = pre_read_mtime
                        agent_state["last_control_poll_time"] = fail_now
            else:
                if agent_state is not None:
                    agent_state["dirty_rescan"] = False
                    if pre_read_mtime is not None:
                        agent_state["last_seen_mtime"] = pre_read_mtime
                        agent_state["active_excel_path"] = str(excel_path)

    # -----------------------------------------------------------------------
    # TIMER 2: Dual-Speed Control & Status Polling (1.0s Active / 5.0s Idle)
    # -----------------------------------------------------------------------
    is_tx_active = (
        bool(agent_state.get("has_active_transaction", False))
        if agent_state is not None
        else False
    )
    effective_control_interval = (
        active_control_interval if is_tx_active else idle_control_interval
    )

    last_control_time = (
        float(agent_state["last_control_poll_time"])
        if agent_state is not None and "last_control_poll_time" in agent_state
        else last_push_time
    )

    if not pushed_in_timer1 and (now - last_control_time) >= effective_control_interval:
        if agent_state is None and excel_path is None:
            return last_push_time

        logger.debug("Control & Status Polling threshold reached. Polling LTDB...")
        hb_full_state: Dict[str, Any] = {}
        hb_commands: List[Dict[str, Any]] = []
        hb_meta: Dict[str, Any] = {}
        pre_hb_mtime = get_file_mtime(excel_path) if excel_path is not None else None
        agent_status = _build_agent_status(
            configured_str, excel_path, file_readable, agent_state, state_dir, today
        )
        poll_ack = _invoke_push_batch(
            hb_meta,
            base_url=base_url,
            push_endpoint=push_endpoint,
            target_date=today,
            rows=[],
            timeout=timeout,
            logger=logger,
            out_full_state=hb_full_state,
            agent_status=agent_status,
            out_agent_commands=hb_commands,
        )

        now = time.time()
        last_push_time = now
        if agent_state is not None:
            agent_state["last_control_poll_time"] = now
            agent_state["last_push_time"] = now
            if poll_ack is not None:
                agent_state["last_sync_iso"] = datetime.now().isoformat()
                _update_polling_mode(
                    agent_state=agent_state,
                    response_meta=hb_meta,
                    received_full_state=hb_full_state,
                    active_interval=active_control_interval,
                    idle_interval=idle_control_interval,
                    logger=logger,
                )

        if hb_commands:
            execute_agent_commands(
                commands=hb_commands,
                base_dir=base_dir,
                runtime_config=config,
                local_config=local_config,
                agent_state=agent_state,
                target_date=today,
                logger=logger,
            )

        if hb_full_state and excel_path is not None:
            saved_hashes = load_daily_state(state_dir, today)
            pending_rows = load_pending_rows(state_dir, today)
            _apply_full_state_and_sync_cache(
                excel_path=excel_path,
                full_state=hb_full_state,
                current_rows_by_idx=current_rows_by_idx,
                saved_hashes=saved_hashes,
                pending_rows=pending_rows,
                state_dir=state_dir,
                target_date=today,
                target_os=target_os,
                start_row=start_row,
                code_col=code_col,
                phone_col=phone_col,
                status_col=status_col,
                logger=logger,
                agent_state=agent_state,
                pre_read_mtime=pre_hb_mtime,
            )

        return last_push_time

    return last_push_time


def main():
    base_dir = Path(__file__).resolve().parent
    logger = setup_logging(base_dir)
    logger.info("Starting LTDB Edge Forwarder daemon (x86 Python 3.12)...")

    local_config = load_local_config(base_dir)
    runtime_config = fetch_remote_config(base_dir, local_config, logger)

    retention_days = int(runtime_config.get("retention_days", 30))
    cleanup_old_files(base_dir, retention_days, logger)

    fast_tick_interval = float(
        runtime_config.get(
            "fast_watcher_interval_seconds",
            local_config.get("fast_watcher_interval_seconds", DEFAULT_FAST_WATCHER_INTERVAL),
        )
    )
    control_interval = _get_control_poll_interval(runtime_config, local_config)
    agent_state = create_agent_state()
    last_push_time = agent_state["last_push_time"]
    last_cleaned_date = date.today()

    logger.info(
        f"Entering Single-Thread Dual-Timer loop. "
        f"Fast Watcher: {fast_tick_interval}s, Control Polling: {control_interval}s, "
        f"Retention: {retention_days} days."
    )

    while True:
        try:
            today = date.today()
            retention_days = int(runtime_config.get("retention_days", 30))
            if today != last_cleaned_date:
                cleanup_old_files(base_dir, retention_days, logger)
                last_cleaned_date = today

            last_push_time = run_cycle(
                base_dir=base_dir,
                config=runtime_config,
                local_config=local_config,
                logger=logger,
                last_push_time=last_push_time,
                agent_state=agent_state,
            )
            fast_tick_interval = float(
                runtime_config.get(
                    "fast_watcher_interval_seconds",
                    local_config.get("fast_watcher_interval_seconds", DEFAULT_FAST_WATCHER_INTERVAL),
                )
            )
        except Exception as exc:
            logger.error(f"Unexpected error in polling loop: {exc}")

        time.sleep(fast_tick_interval)


if __name__ == "__main__":
    main()
