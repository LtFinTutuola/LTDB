"""
tests/test_edge_forwarder.py
----------------------------
Unit and integration tests for the standalone LTDB Edge Forwarder
(`scripts/excel_agent/ltdb_forwarder.py`) with declarative `full_state` synchronization,
`applied_state_hash` tracking, strict managed-column / valued-row write bounds,
concurrent cashier pre-write guard, and Windows `pywin32` COM + macOS `openpyxl` support.
"""

from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import time
from unittest.mock import MagicMock, patch
import urllib.error

import openpyxl
import pytest

from scripts.excel_agent.ltdb_forwarder import (
    FALLBACK_EXCEL_PATHS,
    apply_full_state_to_excel,
    cleanup_old_files,
    clear_daily_state,
    compute_row_hash,
    create_agent_state,
    execute_agent_commands,
    fetch_remote_config,
    get_candidate_excel_paths,
    get_file_mtime,
    is_file_eligible_for_today,
    load_applied_state_hash,
    load_daily_state,
    load_local_config,
    push_batch_to_ltdb,
    read_excel_rows,
    reconcile_hashes_from_full_state,
    resolve_excel_path,
    run_cycle,
    save_daily_state,
    save_local_config,
    setup_logging,
)


@pytest.fixture
def agent_dir(tmp_path):
    """Sets up a temporary agent directory with valid config.json."""
    config_file = tmp_path / "config.json"
    initial_config = {
        "ltdb_base_url": "http://mock-cloud:8000",
        "config_endpoint": "/api/v1/excel-synchronization/agent-config",
        "push_endpoint": "/api/v1/excel-synchronization/push-batch",
        "http_timeout_seconds": 5,
        "heartbeat_interval_seconds": 180,
        "fallback_config": {
            "excel_file_path": str(tmp_path / "mock_sales.xlsx"),
            "excel_code_column": "N",
            "excel_phone_column": "O",
            "excel_status_column": "P",
            "start_row": 2,
            "excel_polling_interval": 30,
            "retention_days": 30,
        },
    }
    with open(config_file, "w", encoding="utf-8") as f:
        json.dump(initial_config, f, indent=2)
    return tmp_path


def test_setup_logging(tmp_path):
    logger = setup_logging(tmp_path)
    assert logger is not None
    logs_dir = tmp_path / "logs"
    assert logs_dir.exists()
    today_str = date.today().isoformat()
    log_file = logs_dir / f"agent_{today_str}.log"
    logger.info("Test message")
    assert log_file.exists()


def test_load_and_save_local_config(agent_dir):
    cfg = load_local_config(agent_dir)
    assert cfg["ltdb_base_url"] == "http://mock-cloud:8000"

    cfg["ltdb_base_url"] = "http://new-cloud:9000"
    save_local_config(agent_dir, cfg)

    reloaded = load_local_config(agent_dir)
    assert reloaded["ltdb_base_url"] == "http://new-cloud:9000"


@patch("urllib.request.urlopen")
def test_fetch_remote_config_success(mock_urlopen, agent_dir):
    logger = setup_logging(agent_dir)
    local_cfg = load_local_config(agent_dir)

    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.read.return_value = json.dumps(
        {
            "status": "success",
            "data": {
                "excel_file_path": "C:\\Remote\\Sales.xlsx",
                "excel_code_column": "Z",
                "start_row": 1,
                "excel_polling_interval": 15,
                "retention_days": 60,
            },
        }
    ).encode("utf-8")
    mock_urlopen.return_value.__enter__.return_value = mock_response

    remote_cfg = fetch_remote_config(agent_dir, local_cfg, logger)
    assert remote_cfg["excel_code_column"] == "Z"
    assert remote_cfg["retention_days"] == 60

    reloaded = load_local_config(agent_dir)
    assert reloaded["fallback_config"]["excel_code_column"] == "Z"


@patch("urllib.request.urlopen")
def test_fetch_remote_config_offline_fallback(mock_urlopen, agent_dir):
    logger = setup_logging(agent_dir)
    local_cfg = load_local_config(agent_dir)

    mock_urlopen.side_effect = urllib.error.URLError("Server unreachable")
    cfg = fetch_remote_config(agent_dir, local_cfg, logger)
    assert cfg["excel_code_column"] == "N"
    assert cfg["start_row"] == 2


def test_cleanup_old_files_retention(agent_dir):
    logger = setup_logging(agent_dir)
    state_dir = agent_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = agent_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    today = date.today()
    old_date = today - timedelta(days=40)
    recent_date = today - timedelta(days=10)

    (state_dir / f"hashes_{old_date.isoformat()}.json").write_text("{}", encoding="utf-8")
    (state_dir / f"hashes_{recent_date.isoformat()}.json").write_text("{}", encoding="utf-8")
    (logs_dir / f"agent_{old_date.isoformat()}.log").write_text("old log", encoding="utf-8")
    (logs_dir / f"agent_{recent_date.isoformat()}.log").write_text("recent log", encoding="utf-8")

    cleanup_old_files(agent_dir, retention_days=30, logger=logger)

    assert not (state_dir / f"hashes_{old_date.isoformat()}.json").exists()
    assert not (logs_dir / f"agent_{old_date.isoformat()}.log").exists()
    assert (state_dir / f"hashes_{recent_date.isoformat()}.json").exists()
    assert (logs_dir / f"agent_{recent_date.isoformat()}.log").exists()


def test_is_file_eligible_for_today(tmp_path):
    logger = setup_logging(tmp_path)
    excel_file = tmp_path / "test.xlsx"

    assert is_file_eligible_for_today(excel_file, logger) is False
    excel_file.write_text("dummy", encoding="utf-8")
    assert is_file_eligible_for_today(excel_file, logger) is True

    yesterday_timestamp = (datetime.now() - timedelta(days=1)).timestamp()
    os.utime(str(excel_file), (yesterday_timestamp, yesterday_timestamp))
    assert is_file_eligible_for_today(excel_file, logger) is False


def test_compute_row_hash_determinism_and_phone():
    row1 = {
        "excel_row_index": 5,
        "starting_price": 100.0,
        "selling_price": 90.0,
        "excel_file_column": 1,
        "is_exchange": False,
        "raw_article_code": "ART-123",
        "phone_number": "3401234567",
    }
    row2 = {
        **row1,
        "raw_article_code": "  ART-123  ",
    }
    row3 = {
        **row1,
        "selling_price": 85.0,
    }
    row4 = {
        **row1,
        "phone_number": "3409998888",
    }

    assert compute_row_hash(row1) == compute_row_hash(row2)
    assert compute_row_hash(row1) != compute_row_hash(row3)
    assert compute_row_hash(row1) != compute_row_hash(row4)


def test_daily_state_and_applied_hash_persistence(tmp_path):
    today = date(2026, 10, 20)
    state_dir = tmp_path / "state"

    assert load_daily_state(state_dir, today) == {}
    assert load_applied_state_hash(state_dir, today) is None

    save_daily_state(state_dir, today, {"2": "hash2", "3": "hash3"}, applied_state_hash="abc123hash")
    loaded = load_daily_state(state_dir, today)
    assert loaded["2"] == "hash2"
    assert load_applied_state_hash(state_dir, today) == "abc123hash"

    clear_daily_state(state_dir, today)
    assert load_daily_state(state_dir, today) == {}
    assert load_applied_state_hash(state_dir, today) is None


def test_read_excel_rows_and_negative_exchange(tmp_path):
    file_path = tmp_path / "test_read.xlsx"
    wb = openpyxl.Workbook()
    sheet = wb.active

    sheet.cell(row=1, column=1, value="PREZZO")
    sheet.cell(row=2, column=1, value=120.0)
    sheet.cell(row=2, column=2, value=100.0)
    sheet.cell(row=2, column=14, value="CODE1")
    sheet.cell(row=2, column=15, value=3401234567)

    sheet.cell(row=3, column=1, value=-50.0)
    sheet.cell(row=3, column=3, value=-45.0)
    sheet.cell(row=3, column=15, value="+39 340-1234567")

    wb.save(str(file_path))
    wb.close()

    rows = read_excel_rows(file_path, start_row=2, code_column="N")
    assert len(rows) == 2
    assert rows[0]["excel_row_index"] == 2
    assert rows[0]["phone_number"] == "3401234567"
    assert rows[0]["is_exchange"] is False
    assert "redemption_otp" not in rows[0]

    assert rows[1]["excel_row_index"] == 3
    assert rows[1]["is_exchange"] is True
    assert rows[1]["phone_number"] == "+39 340-1234567"


@patch("urllib.request.urlopen")
def test_push_batch_to_ltdb_success_full_state_and_conflict(mock_urlopen, tmp_path):
    logger = setup_logging(tmp_path)
    today = date(2026, 10, 20)

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = json.dumps(
        {
            "status": "success",
            "confirmed_row_indexes": [2],
            "full_state": {
                "date": "2026-10-20",
                "state_hash": "hash_v1",
                "rows": [{"excel_row_index": 2, "excel_file_column": 0, "starting_price": 100.0, "selling_price": 95.0, "is_exchange": False, "raw_article_code": None, "col_o_phone": "", "col_p_status": "", "identification_pending": False}],
            },
        }
    ).encode("utf-8")
    mock_urlopen.return_value.__enter__.return_value = mock_resp

    out_fs = {}
    confirmed = push_batch_to_ltdb(
        base_url="http://mock-cloud:8000",
        push_endpoint="/api/v1/excel-synchronization/push-batch",
        target_date=today,
        rows=[{"excel_row_index": 2}],
        timeout=5,
        logger=logger,
        out_full_state=out_fs,
    )
    assert confirmed == [2]
    assert out_fs["state_hash"] == "hash_v1"

    mock_urlopen.side_effect = urllib.error.HTTPError(
        url="http://mock-cloud:8000/push-batch",
        code=409,
        msg="Conflict - Historical file detected",
        hdrs={},
        fp=None,
    )
    rejected = push_batch_to_ltdb(
        base_url="http://mock-cloud:8000",
        push_endpoint="/api/v1/excel-synchronization/push-batch",
        target_date=today,
        rows=[{"excel_row_index": 2}],
        timeout=5,
        logger=logger,
    )
    assert rejected is None


def test_fallback_and_candidate_paths(tmp_path):
    assert "K:\\Stat € A.xlsx" in FALLBACK_EXCEL_PATHS
    assert "K:\\Stat € B.xlsx" in FALLBACK_EXCEL_PATHS

    candidates = get_candidate_excel_paths({"excel_file_path": "C:\\Custom\\Path.xlsx"})
    assert candidates[0] == Path("C:\\Custom\\Path.xlsx")

    file_a = tmp_path / "Stat € A.xlsx"
    file_b = tmp_path / "Stat € B.xlsx"
    with patch("scripts.excel_agent.ltdb_forwarder.FALLBACK_EXCEL_PATHS", [str(file_a), str(file_b)]):
        assert resolve_excel_path({}) is None
        file_b.write_text("dummy", encoding="utf-8")
        assert resolve_excel_path({}) == file_b
        file_a.write_text("dummy", encoding="utf-8")
        assert resolve_excel_path({}) == file_a


@patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb")
def test_run_cycle_resends_identification_pending_rows_on_second_save(mock_push, agent_dir):
    logger = setup_logging(agent_dir)
    local_cfg = load_local_config(agent_dir)
    runtime_cfg = local_cfg["fallback_config"]

    excel_file = Path(runtime_cfg["excel_file_path"])
    wb = openpyxl.Workbook()
    sheet = wb.active
    sheet.cell(row=2, column=1, value=100.0)
    sheet.cell(row=2, column=2, value=100.0)
    sheet.cell(row=2, column=15, value="3401234567")
    wb.save(str(excel_file))
    wb.close()

    def first_push_side_effect(**kwargs):
        out_fs = kwargs.get("out_full_state")
        if out_fs is not None:
            out_fs.update(
                {
                    "date": date.today().isoformat(),
                    "state_hash": "hash_pending",
                    "rows": [
                        {
                            "excel_row_index": 2,
                            "excel_file_column": 0,
                            "starting_price": 100.0,
                            "selling_price": 100.0,
                            "is_exchange": False,
                            "raw_article_code": None,
                            "col_o_phone": "3401234567",
                            "col_p_status": "M. Rossi - Salva il file per confermare",
                            "identification_pending": True,
                        }
                    ],
                }
            )
        return [2]

    mock_push.side_effect = first_push_side_effect
    run_cycle(agent_dir, runtime_cfg, local_cfg, logger, last_push_time=0.0)
    assert mock_push.call_count == 1

    # 2nd Save: row 2 MUST be re-sent because identification_pending=True
    def second_push_side_effect(**kwargs):
        out_fs = kwargs.get("out_full_state")
        if out_fs is not None:
            out_fs.update(
                {
                    "date": date.today().isoformat(),
                    "state_hash": "hash_confirmed",
                    "rows": [
                        {
                            "excel_row_index": 2,
                            "excel_file_column": 0,
                            "starting_price": 100.0,
                            "selling_price": 100.0,
                            "is_exchange": False,
                            "raw_article_code": None,
                            "col_o_phone": "3401234567",
                            "col_p_status": "M. Rossi (100 pt)",
                            "identification_pending": False,
                        }
                    ],
                }
            )
        return [2]

    mock_push.reset_mock()
    mock_push.side_effect = second_push_side_effect
    run_cycle(agent_dir, runtime_cfg, local_cfg, logger, last_push_time=time.time())
    assert mock_push.call_count == 1

    # 3rd cycle: no longer pending and hash matches -> 0 pushes
    mock_push.reset_mock()
    run_cycle(agent_dir, runtime_cfg, local_cfg, logger, last_push_time=time.time())
    assert mock_push.call_count == 0


@patch("scripts.excel_agent.ltdb_forwarder.read_excel_rows", wraps=read_excel_rows)
@patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb")
def test_com_write_full_state_retries_edit_mode_and_aligns_mtime_and_hash(
    mock_push, spy_read, agent_dir, monkeypatch
):
    import sys
    import types

    logger = setup_logging(agent_dir)
    local_cfg = load_local_config(agent_dir)
    local_cfg["target_os"] = "windows"
    runtime_cfg = local_cfg["fallback_config"]
    agent_state = create_agent_state()

    excel_file = Path(runtime_cfg["excel_file_path"])
    wb = openpyxl.Workbook()
    sheet = wb.active
    sheet.cell(row=2, column=1, value=100.0)
    sheet.cell(row=2, column=2, value=100.0)
    sheet.cell(row=2, column=15, value="3401112233")
    wb.save(str(excel_file))
    wb.close()

    com_cells_written = {(2, 1): 100.0, (2, 2): 100.0, (2, 15): "3401112233"}
    com_attempts = {"count": 0}
    save_calls = {"count": 0}

    class FakeCell:
        def __init__(self, r, c):
            self.r = r
            self.c = c

        @property
        def Value(self):
            return com_cells_written.get((self.r, self.c))

        @Value.setter
        def Value(self, val):
            com_cells_written[(self.r, self.c)] = val

    class FakeSheet:
        def Cells(self, r, c):
            return FakeCell(r, c)

    class FakeWorkbook:
        FullName = str(excel_file.resolve())
        Name = excel_file.name
        _first_sheet = FakeSheet()
        ActiveSheet = _first_sheet

        def Worksheets(self, idx):
            assert idx == 1
            return self._first_sheet

        def Save(self):
            save_calls["count"] += 1
            bumped_mtime = (get_file_mtime(excel_file) or time.time()) + 5.0
            os.utime(str(excel_file), (bumped_mtime, bumped_mtime))

    class FakeExcelApp:
        Workbooks = [FakeWorkbook()]

    def fake_get_active_object(prog_id):
        assert prog_id == "Excel.Application"
        com_attempts["count"] += 1
        if com_attempts["count"] == 1:
            raise RuntimeError("COMError (-2146777998): Excel is in cell Edit Mode")
        return FakeExcelApp()

    win32com_mod = types.ModuleType("win32com")
    win32com_client_mod = types.ModuleType("win32com.client")
    win32com_client_mod.GetActiveObject = fake_get_active_object
    win32com_mod.client = win32com_client_mod
    monkeypatch.setitem(sys.modules, "win32com", win32com_mod)
    monkeypatch.setitem(sys.modules, "win32com.client", win32com_client_mod)

    def push_side_effect(**kwargs):
        out_fs = kwargs.get("out_full_state")
        if out_fs is not None:
            out_fs.update(
                {
                    "date": date.today().isoformat(),
                    "state_hash": "hash_com_v1",
                    "rows": [
                        {
                            "excel_row_index": 2,
                            "excel_file_column": 0,
                            "starting_price": 100.0,
                            "selling_price": 85.0,
                            "is_exchange": False,
                            "raw_article_code": None,
                            "col_o_phone": "3401112233",
                            "col_p_status": "M. Rossi (180 pt)",
                            "identification_pending": False,
                        }
                    ],
                }
            )
        return [2]

    mock_push.side_effect = push_side_effect

    with patch("scripts.excel_agent.ltdb_forwarder.time.sleep"):
        run_cycle(agent_dir, runtime_cfg, local_cfg, logger, agent_state=agent_state)

    assert com_attempts["count"] == 2
    assert save_calls["count"] == 1
    assert com_cells_written[(2, 2)] == 85.0
    assert com_cells_written[(2, 16)] == "M. Rossi (180 pt)"
    assert agent_state["applied_state_hash"] == "hash_com_v1"
    assert agent_state["last_seen_mtime"] == get_file_mtime(excel_file)

    spy_read.reset_mock()
    mock_push.reset_mock()
    run_cycle(agent_dir, runtime_cfg, local_cfg, logger, agent_state=agent_state)
    assert spy_read.call_count == 0
    assert mock_push.call_count == 0


def test_apply_full_state_touches_only_managed_columns_and_valued_rows_and_honors_write_guard(
    tmp_path,
):
    """
    Verifies D1 strict write boundary:
    - Header row 1, unmanaged columns (`Col J`, `Col K`, `Col M`, `Col Q`) and rows beyond
      `full_state.rows` (e.g. formula row 20) are NEVER touched or overwritten.
    - Closed row (`col_o_phone=""`, `col_p_status=""`) has Col O & Col P wiped to `None`.
    - Pre-write guard aborts `apply_full_state_to_excel` if a newly appended `LTDB_UI` row
      index already contains concurrent cashier data on disk.
    """
    excel_file = tmp_path / "bounded.xlsx"
    wb = openpyxl.Workbook()
    sh = wb.active
    sh.cell(row=1, column=1, value="HEADER_PL")
    sh.cell(row=2, column=1, value=100.0)
    sh.cell(row=2, column=2, value=100.0)
    sh.cell(row=2, column=10, value="UNMANAGED_COL_J")
    sh.cell(row=2, column=13, value="UNMANAGED_COL_M")
    sh.cell(row=2, column=15, value="3401112233")
    sh.cell(row=2, column=16, value="M. Rossi (100 pt)")
    sh.cell(row=2, column=17, value="NOTES_COL_Q")
    sh.cell(row=20, column=1, value="=SUM(A2:A19)")
    wb.save(str(excel_file))
    wb.close()

    # 1. Apply GDPR wipe + discounted price on row 2 and append UI row 3
    fs_ok = {
        "date": "2026-11-27",
        "state_hash": "h1",
        "rows": [
            {
                "excel_row_index": 2,
                "excel_file_column": 0,
                "starting_price": 100.0,
                "selling_price": 90.0,
                "is_exchange": False,
                "raw_article_code": "ART-2",
                "col_o_phone": "",
                "col_p_status": "",
                "identification_pending": False,
            },
            {
                "excel_row_index": 3,
                "excel_file_column": 1,
                "starting_price": 50.0,
                "selling_price": 45.0,
                "is_exchange": False,
                "raw_article_code": "UI-ART-3",
                "col_o_phone": "3409990000",
                "col_p_status": "L. Verdi (45 pt)",
                "identification_pending": False,
            },
        ],
    }
    assert apply_full_state_to_excel(excel_file, fs_ok, known_row_indices={2}, target_os="mac") is True

    wb_check = openpyxl.load_workbook(str(excel_file))
    sc = wb_check.active
    assert sc.cell(row=1, column=1).value == "HEADER_PL"
    assert float(sc.cell(row=2, column=2).value) == 90.0
    assert sc.cell(row=2, column=15).value is None  # GDPR wiped!
    assert sc.cell(row=2, column=16).value is None  # GDPR wiped!
    assert sc.cell(row=2, column=10).value == "UNMANAGED_COL_J"
    assert sc.cell(row=2, column=13).value == "UNMANAGED_COL_M"
    assert sc.cell(row=2, column=17).value == "NOTES_COL_Q"
    assert sc.cell(row=20, column=1).value == "=SUM(A2:A19)"
    assert float(sc.cell(row=3, column=3).value) == 45.0
    assert sc.cell(row=3, column=14).value == "UI-ART-3"

    # 2. Simulate concurrent cashier typing on row 4 before LTDB_UI row 4 arrives
    sc.cell(row=4, column=1, value=200.0)
    sc.cell(row=4, column=2, value=190.0)
    wb_check.save(str(excel_file))
    wb_check.close()

    fs_collision = {
        "date": "2026-11-27",
        "state_hash": "h2",
        "rows": fs_ok["rows"]
        + [
            {
                "excel_row_index": 4,
                "excel_file_column": 0,
                "starting_price": 75.0,
                "selling_price": 75.0,
                "is_exchange": False,
                "raw_article_code": "UI-COLLIDING",
                "col_o_phone": "",
                "col_p_status": "",
                "identification_pending": False,
            }
        ],
    }
    # Write-guard must abort (return False) and preserve cashier's 200.0 / 190.0 on row 4!
    assert (
        apply_full_state_to_excel(excel_file, fs_collision, known_row_indices={2, 3}, target_os="mac")
        is False
    )
    wb_guard = openpyxl.load_workbook(str(excel_file))
    assert float(wb_guard.active.cell(row=4, column=1).value) == 200.0
    assert float(wb_guard.active.cell(row=4, column=2).value) == 190.0
    wb_guard.close()


@patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb")
def test_remote_commands_and_custom_columns(mock_push, agent_dir):
    logger = setup_logging(agent_dir)
    local_cfg = load_local_config(agent_dir)
    local_cfg["target_os"] = "mac"
    runtime_cfg = dict(local_cfg["fallback_config"])
    agent_state = create_agent_state()

    execute_agent_commands(
        commands=[
            {
                "command": "update_config",
                "data": {
                    "excel_code_column": "M",
                    "excel_phone_column": "R",
                    "excel_status_column": "S",
                },
            }
        ],
        base_dir=agent_dir,
        runtime_config=runtime_cfg,
        local_config=local_cfg,
        agent_state=agent_state,
        target_date=date.today(),
        logger=logger,
    )
    assert runtime_cfg["excel_phone_column"] == "R"
    assert runtime_cfg["excel_status_column"] == "S"

    excel_file = Path(runtime_cfg["excel_file_path"])
    wb = openpyxl.Workbook()
    sh = wb.active
    sh.cell(row=2, column=1, value=100.0)
    sh.cell(row=2, column=2, value=100.0)
    sh.cell(row=2, column=13, value="CUSTOM-CODE-99")
    sh.cell(row=2, column=18, value="3405556677")
    wb.save(str(excel_file))
    wb.close()

    def push_side_effect(**kwargs):
        sent = kwargs["rows"]
        assert sent[0]["raw_article_code"] == "CUSTOM-CODE-99"
        assert sent[0]["phone_number"] == "3405556677"
        out_fs = kwargs.get("out_full_state")
        if out_fs is not None:
            out_fs.update(
                {
                    "date": date.today().isoformat(),
                    "state_hash": "custom_cols_h1",
                    "rows": [
                        {
                            "excel_row_index": 2,
                            "excel_file_column": 0,
                            "starting_price": 100.0,
                            "selling_price": 90.0,
                            "is_exchange": False,
                            "raw_article_code": "CUSTOM-CODE-99",
                            "col_o_phone": "3405556677",
                            "col_p_status": "G. Verdi (250 pt)",
                            "identification_pending": False,
                        }
                    ],
                }
            )
        return [2]

    mock_push.side_effect = push_side_effect
    run_cycle(agent_dir, runtime_cfg, local_cfg, logger, agent_state=agent_state)

    wb_after = openpyxl.load_workbook(str(excel_file))
    sh_after = wb_after.active
    assert float(sh_after.cell(row=2, column=2).value) == 90.0
    assert str(sh_after.cell(row=2, column=18).value) == "3405556677"
    assert str(sh_after.cell(row=2, column=19).value) == "G. Verdi (250 pt)"
    wb_after.close()


def test_multisheet_workbook_always_reads_and_writes_first_sheet_only(tmp_path):
    """
    Regression test for multi-sheet cash register workbooks:
    Even when the workbook is saved with Sheet 2 active (`wb.active == Sheet2`),
    `read_excel_rows` and `apply_full_state_to_excel` MUST read and write strictly
    on the first sheet (`wb.worksheets[0]`) and never touch Sheet 2.
    """
    excel_file = tmp_path / "Stat € A.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.worksheets[0]
    ws1.title = "VenditeOggi"
    ws1.cell(row=2, column=1, value=155.0)
    ws1.cell(row=2, column=2, value=108.0)
    ws1.cell(row=2, column=14, value="190231962717")

    ws2 = wb.create_sheet("AltroFoglio")
    ws2.cell(row=2, column=1, value=39.0)
    ws2.cell(row=2, column=9, value=35.0)
    ws2.cell(row=3, column=1, value=29.9)
    ws2.cell(row=3, column=5, value=25.0)

    # Simulate cashier saving the workbook while viewing Sheet 2
    wb.active = 1
    wb.save(str(excel_file))
    wb.close()

    # 1. read_excel_rows must read ONLY Sheet 1 (1 row, 155 -> 108), ignoring Sheet 2
    rows = read_excel_rows(excel_file, start_row=2)
    assert len(rows) == 1
    assert rows[0]["starting_price"] == 155.0
    assert rows[0]["selling_price"] == 108.0
    assert rows[0]["raw_article_code"] == "190231962717"

    # 2. apply_full_state_to_excel (openpyxl) must write ONLY to Sheet 1, leaving Sheet 2 untouched
    ok = apply_full_state_to_excel(
        excel_path=excel_file,
        full_state={
            "date": date.today().isoformat(),
            "state_hash": "h_sheet1",
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 155.0,
                    "selling_price": 99.0,
                    "is_exchange": False,
                    "raw_article_code": "190231962717",
                    "col_o_phone": "",
                    "col_p_status": "",
                }
            ],
        },
        known_row_indices={2},
        target_os="mac",
    )
    assert ok is True

    wb_check = openpyxl.load_workbook(str(excel_file))
    assert float(wb_check.worksheets[0].cell(row=2, column=2).value) == 99.0
    assert float(wb_check.worksheets[1].cell(row=2, column=1).value) == 39.0
    assert float(wb_check.worksheets[1].cell(row=2, column=9).value) == 35.0
    assert float(wb_check.worksheets[1].cell(row=3, column=1).value) == 29.9
    wb_check.close()


def test_com_targets_worksheets_1_and_strict_full_path_only(tmp_path, monkeypatch):
    """
    Verifies Windows COM write safety:
    - Ignores an open workbook with the same filename (`Name`) in a different folder (`FullName`).
    - Writes strictly to `Worksheets(1)` even when `ActiveSheet` is `Worksheets(2)`.
    """
    import sys
    import types

    target_dir = tmp_path / "cassa"
    other_dir = tmp_path / "altro"
    target_dir.mkdir()
    other_dir.mkdir()

    target_file = target_dir / "Stat € A.xlsx"
    other_file = other_dir / "Stat € A.xlsx"
    target_file.write_bytes(b"placeholder")
    other_file.write_bytes(b"placeholder")

    sheet1_writes: dict[tuple[int, int], object] = {}
    sheet2_writes: dict[tuple[int, int], object] = {}
    other_wb_writes: dict[tuple[int, int], object] = {}
    saves = {"target": 0, "other": 0}

    class FakeCell:
        def __init__(self, store, r, c):
            self.store = store
            self.r = r
            self.c = c

        @property
        def Value(self):
            return self.store.get((self.r, self.c))

        @Value.setter
        def Value(self, v):
            self.store[(self.r, self.c)] = v

    class FakeSheet:
        def __init__(self, store):
            self.store = store

        def Cells(self, r, c):
            return FakeCell(self.store, r, c)

    class OtherWorkbook:
        FullName = str(other_file.resolve())
        Name = other_file.name
        _s1 = FakeSheet(other_wb_writes)
        ActiveSheet = _s1

        def Worksheets(self, idx):
            assert idx == 1
            return self._s1

        def Save(self):
            saves["other"] += 1

    class TargetWorkbook:
        FullName = str(target_file.resolve())
        Name = target_file.name
        _s1 = FakeSheet(sheet1_writes)
        _s2 = FakeSheet(sheet2_writes)
        # User is currently viewing Sheet 2!
        ActiveSheet = _s2

        def Worksheets(self, idx):
            return self._s1 if idx == 1 else self._s2

        def Save(self):
            saves["target"] += 1

    class FakeExcelApp:
        # Put the identically-named other workbook FIRST to prove Name-only matching is gone
        Workbooks = [OtherWorkbook(), TargetWorkbook()]

    win32com_mod = types.ModuleType("win32com")
    win32com_client_mod = types.ModuleType("win32com.client")
    win32com_client_mod.GetActiveObject = lambda _: FakeExcelApp()
    win32com_mod.client = win32com_client_mod
    monkeypatch.setitem(sys.modules, "win32com", win32com_mod)
    monkeypatch.setitem(sys.modules, "win32com.client", win32com_client_mod)

    ok = apply_full_state_to_excel(
        excel_path=target_file,
        full_state={
            "date": date.today().isoformat(),
            "state_hash": "com_strict_h1",
            "rows": [
                {
                    "excel_row_index": 2,
                    "excel_file_column": 0,
                    "starting_price": 120.0,
                    "selling_price": 100.0,
                    "is_exchange": False,
                    "raw_article_code": "EAN-123",
                    "col_o_phone": "",
                    "col_p_status": "",
                }
            ],
        },
        known_row_indices={2},
        target_os="windows",
    )
    assert ok is True
    assert saves["target"] == 1
    assert saves["other"] == 0
    assert other_wb_writes == {}
    assert sheet2_writes == {}
    assert sheet1_writes[(2, 1)] == 120.0
    assert sheet1_writes[(2, 2)] == 100.0
    assert sheet1_writes[(2, 14)] == "EAN-123"


@patch("scripts.excel_agent.ltdb_forwarder.push_batch_to_ltdb")
def test_run_cycle_locks_active_excel_path_for_today_and_never_switches_midday(
    mock_push, agent_dir, tmp_path
):
    """
    Once `run_cycle` locks onto today's active Excel file (e.g. `Stat € B.xlsx`),
    saving a higher-priority fallback file (`Stat € A.xlsx`) later in the same day
    MUST NOT cause the forwarder to switch files mid-day.
    """
    logger = setup_logging(agent_dir)
    local_cfg = load_local_config(agent_dir)
    file_a = tmp_path / "Stat € A.xlsx"
    file_b = tmp_path / "Stat € B.xlsx"

    wb_b = openpyxl.Workbook()
    ws_b = wb_b.worksheets[0]
    ws_b.cell(row=2, column=1, value=80.0)
    ws_b.cell(row=2, column=2, value=75.0)
    wb_b.save(str(file_b))
    wb_b.close()

    runtime_cfg = dict(local_cfg["fallback_config"])
    runtime_cfg["excel_file_path"] = str(file_a)  # file_a does not exist yet
    agent_state = create_agent_state()

    mock_push.return_value = [2]
    with patch("scripts.excel_agent.ltdb_forwarder.FALLBACK_EXCEL_PATHS", [str(file_a), str(file_b)]):
        run_cycle(agent_dir, runtime_cfg, local_cfg, logger, agent_state=agent_state)
        assert agent_state["active_excel_path"] == str(file_b)
        assert agent_state["active_excel_date"] == date.today().isoformat()
        assert mock_push.call_count == 1

        # Later in the day, someone creates/saves file_a (higher priority in candidates)
        wb_a = openpyxl.Workbook()
        ws_a = wb_a.worksheets[0]
        ws_a.cell(row=2, column=1, value=19.9)
        ws_a.cell(row=2, column=9, value=10.0)
        wb_a.save(str(file_a))
        wb_a.close()

        mock_push.reset_mock()
        run_cycle(agent_dir, runtime_cfg, local_cfg, logger, agent_state=agent_state)
        # Forwarder MUST stay locked on file_b and NOT push file_a's rows!
        assert agent_state["active_excel_path"] == str(file_b)
        assert mock_push.call_count == 0
