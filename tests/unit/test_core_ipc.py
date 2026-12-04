"""Comprehensive unit tests for core models, presets, page ranges, config,
history, filesystem utilities, IPC protocol, WorkerManager, worker_entry, and CLI.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from inkflow_pdf.cli import EXIT_BAD_ARGS, EXIT_OK, EXIT_PARTIAL_OR_FAIL, run_cli
from inkflow_pdf.core.config import AppConfig, ConfigManager
from inkflow_pdf.core.fs_utils import (
    FileLockedError,
    RollingFileWriter,
    SingleInstanceLock,
    atomic_replace,
    cleanup_stale_temps,
    get_app_data_dir,
    get_process_rss_mb,
    make_temp_output_path,
    needs_ascii_staging,
    normalize_long_path,
    read_pdf_bytes_safe,
    resolve_output_path,
    staged_ascii_pdf,
)
from inkflow_pdf.core.history import MAX_HISTORY_RECORDS, HistoryStore
from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertMode,
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    DEFAULT_OCR_HUB_URL,
    DocKind,
    ErrorCode,
    FilePreflight,
    HeaderFooterMode,
    HistoryRecord,
    OCRMode,
    OCRProvider,
    PageAnalysis,
    PageType,
    PresetId,
    QueueItemStatus,
    RecognitionZones,
    VALID_OCR_HUB_MODELS,
    ZoneExtractPolicy,
    ZoneRect,
    error_message_zh,
    normalize_ocr_hub_model,
)
from inkflow_pdf.core.page_range import (
    PageRangeError,
    format_page_range,
    parse_page_range,
    parse_page_range_zero_based,
    validate_page_range,
)
from inkflow_pdf.core.presets import PRESETS, apply_preset, get_preset, list_presets
from inkflow_pdf.ipc.protocol import (
    IPC_PREFIX,
    IPCMessage,
    IPCProtocolError,
    MessageType,
    decode_line,
    encode_message,
    make_convert_request,
    make_preflight_request,
    make_progress_event,
)
from inkflow_pdf.ipc.worker_manager import WorkerManager, build_worker_command


# ===========================================================================
# 1. core/models.py
# ===========================================================================


def test_models_roundtrip_all_dataclasses() -> None:
    opts = ConvertOptions(
        mode=ConvertMode.EXACT,
        preset=PresetId.ACADEMIC,
        ocr_mode=OCRMode.FORCE,
        ocr_lang="zh-Hans",
        hf_mode=HeaderFooterMode.IGNORE,
        keep_images=True,
        remove_watermarks=False,
        enhance_tables=True,
        merge_cross_page_tables=False,
        multi_column_strict=True,
        conflict_policy=ConflictPolicy.OVERWRITE,
        output_dir=r"C:\测试 目录\导出_🚀",
        page_range="1-3, 5",
        selected_pages=[1, 2, 3, 5],
    )
    opts_rt = ConvertOptions.from_dict(opts.to_dict())
    assert opts_rt == opts

    opts_copy = opts.copy(mode=ConvertMode.FLOWING, page_range="2")
    assert opts_copy.mode == ConvertMode.FLOWING
    assert opts_copy.page_range == "2"
    assert opts.mode == ConvertMode.EXACT

    pa = PageAnalysis(
        page_index=0,
        page_type=PageType.GARBLED,
        width_pt=612.0,
        height_pt=792.0,
        rotation=90,
        has_crop_diff=True,
        is_oversized=True,
        scale_factor=0.69,
        visible_chars=120,
        garbled_ratio=0.15,
        has_missing_tounicode_fonts=True,
        missing_tounicode_char_ratio=0.42,
        is_dense_vector=True,
        drawing_count=5100,
        notes=["缺ToUnicode"],
    )
    assert PageAnalysis.from_dict(pa.to_dict()) == pa

    pf = FilePreflight(
        file_path=r"D:\文档\中文 路径(测试)_🚀.pdf",
        file_size=123456,
        page_count=3,
        doc_kind=DocKind.HYBRID,
        error_code=ErrorCode.OK,
        garbled_pages=1,
        scanned_pages=1,
        native_pages=1,
        recommended_preset=PresetId.SCAN,
        warnings=["检测到乱码页 𠮷𠀀"],
        page_analyses=[pa],
    )
    assert pf.file_name == "中文 路径(测试)_🚀.pdf"
    assert pf.is_ok
    assert FilePreflight.from_dict(pf.to_dict()) == pf

    prog = ConvertProgress(
        task_id="t1",
        current_page=4,
        total_pages=10,
        percent=40.0,
        stage="ocr",
        message="正在 OCR 第 4 页",
        elapsed_sec=1.23,
        rss_mb=185.5,
    )
    assert ConvertProgress.from_dict(prog.to_dict()) == prog

    rep = ConvertReport(
        task_id="t1",
        source_path=pf.file_path,
        output_path=r"D:\文档\中文 路径(测试)_🚀.docx",
        status=QueueItemStatus.DONE,
        error_code=ErrorCode.OK,
        mode=ConvertMode.FLOWING,
        preset=PresetId.GENERAL,
        total_pages=3,
        converted_pages=3,
        ocr_pages=1,
        tables_detected=2,
        tables_merged=1,
        elapsed_sec=2.5,
        peak_rss_mb=210.0,
        output_size_bytes=45678,
        sanitized=True,
    )
    assert rep.is_success
    assert ConvertReport.from_dict(rep.to_dict()) == rep

    rec = HistoryRecord.from_report(rep, page_range="1-3")
    assert rec.source_name == "中文 路径(测试)_🚀.pdf"
    assert HistoryRecord.from_dict(rec.to_dict()) == rec

    # All error codes have non-empty Chinese messages
    for code in ErrorCode:
        assert error_message_zh(code)


# ===========================================================================
# 2. core/presets.py
# ===========================================================================


def test_presets_frozen_matrix() -> None:
    assert len(PRESETS) == 4
    assert [p.id for p in list_presets()] == [
        PresetId.GENERAL,
        PresetId.ACADEMIC,
        PresetId.TABLE,
        PresetId.SCAN,
    ]

    gen = apply_preset(PresetId.GENERAL)
    assert gen.mode == ConvertMode.FLOWING
    assert gen.ocr_mode == OCRMode.AUTO
    assert gen.hf_mode == HeaderFooterMode.NATIVE
    assert gen.keep_images is True
    assert gen.remove_watermarks is True
    assert gen.enhance_tables is True
    assert gen.merge_cross_page_tables is True
    assert gen.multi_column_strict is False

    acad = apply_preset("academic")
    assert acad.multi_column_strict is True
    assert acad.hf_mode == HeaderFooterMode.NATIVE
    assert acad.enhance_tables is True

    tbl = apply_preset(PresetId.TABLE)
    assert tbl.hf_mode == HeaderFooterMode.IGNORE
    assert tbl.enhance_tables is True
    assert tbl.merge_cross_page_tables is True

    scan = apply_preset(PresetId.SCAN)
    assert scan.mode == ConvertMode.FLOWING
    assert scan.ocr_mode == OCRMode.FORCE
    assert scan.hf_mode == HeaderFooterMode.IGNORE
    assert scan.keep_images is True
    assert scan.remove_watermarks is False
    assert scan.enhance_tables is False
    assert scan.merge_cross_page_tables is False
    assert scan.multi_column_strict is False

    # Base options non-preset fields preserved
    base = ConvertOptions(output_dir="C:/out", page_range="2-4", conflict_policy=ConflictPolicy.SKIP)
    merged = apply_preset(PresetId.SCAN, base=base)
    assert merged.output_dir == "C:/out"
    assert merged.page_range == "2-4"
    assert merged.conflict_policy == ConflictPolicy.SKIP
    assert merged.ocr_mode == OCRMode.FORCE

    with pytest.raises(KeyError):
        get_preset("nonexistent")


# ===========================================================================
# 3. core/page_range.py
# ===========================================================================


def test_page_range_bidirectional_and_validation() -> None:
    pages = parse_page_range("1-5, 8, 12-15", total_pages=20)
    assert pages == [1, 2, 3, 4, 5, 8, 12, 13, 14, 15]
    assert parse_page_range_zero_based("1-3, 5", total_pages=10) == [0, 1, 2, 4]
    assert format_page_range(pages) == "1-5, 8, 12-15"

    # Dedup + sort + Chinese punctuation
    assert parse_page_range("8，3～5、4-6；1", total_pages=10) == [1, 3, 4, 5, 6, 8]
    assert format_page_range([8, 3, 4, 5, 6, 1, 4]) == "1, 3-6, 8"

    # Empty / all
    assert parse_page_range("", total_pages=4) == [1, 2, 3, 4]
    assert parse_page_range("all", total_pages=4) == [1, 2, 3, 4]
    assert parse_page_range("全部", total_pages=4) == [1, 2, 3, 4]
    assert format_page_range([1, 2, 3, 4], total_pages=4, collapse_all=True) == ""
    assert format_page_range([1, 2, 3, 4], total_pages=4, collapse_all=False) == "1-4"

    # Invalid cases
    for bad in ("0", "0-3", "5-2", "1-11", "11", "abc", "1-", "-3", "1--3", ", ,"):
        ok, err = validate_page_range(bad, total_pages=10)
        assert not ok, f"Expected failure for {bad!r}"
        assert err
        with pytest.raises(PageRangeError):
            parse_page_range(bad, total_pages=10)


# ===========================================================================
# 4. core/config.py
# ===========================================================================


def test_config_persistence_clamping_and_corruption(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    mgr = ConfigManager(cfg_file)

    default_cfg = mgr.load()
    assert default_cfg.max_workers == 1
    assert default_cfg.theme == "system"
    assert default_cfg.conflict_policy == ConflictPolicy.AUTO_RENAME

    updated = mgr.update(
        theme="dark",
        max_workers=99,  # must clamp to 2
        default_output_dir=str(tmp_path / "exports"),
        use_source_dir=False,
        conflict_policy=ConflictPolicy.OVERWRITE.value,
    )
    assert updated.max_workers == 2
    assert updated.theme == "dark"
    assert cfg_file.exists()

    reloaded = ConfigManager(cfg_file).load()
    assert reloaded.max_workers == 2
    assert reloaded.theme == "dark"
    assert reloaded.conflict_policy == ConflictPolicy.OVERWRITE
    assert reloaded.to_convert_options().output_dir == str(tmp_path / "exports")

    # Corrupted JSON recovers cleanly
    cfg_file.write_text("{corrupt json", encoding="utf-8")
    recovered = ConfigManager(cfg_file).load()
    assert recovered == AppConfig()
    assert cfg_file.with_suffix(".json.bak").exists()


# ===========================================================================
# 5. core/history.py
# ===========================================================================


def test_history_rolling_500_cap_search_and_privacy(tmp_path: Path) -> None:
    db_file = tmp_path / "history.db"
    store = HistoryStore(db_file)
    assert store.max_records == MAX_HISTORY_RECORDS == 500

    # Verify schema never has password or full_text columns
    with sqlite3.connect(db_file) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(history)").fetchall()}
    assert "password" not in cols
    assert "full_text" not in cols
    assert "content" not in cols

    # Insert 525 records -> cap strictly enforces 500 newest
    for i in range(1, 526):
        status = QueueItemStatus.FAILED if i % 10 == 0 else QueueItemStatus.DONE
        mode = ConvertMode.EXACT if i % 2 == 0 else ConvertMode.FLOWING
        store.add(
            HistoryRecord(
                task_id=f"task-{i}",
                source_path=f"C:/docs/report_{i}.pdf",
                output_path=f"C:/docs/report_{i}.docx",
                status=status,
                error_code=ErrorCode.ERR_INVALID_PDF if status == QueueItemStatus.FAILED else ErrorCode.OK,
                mode=mode,
                preset=PresetId.GENERAL,
                total_pages=5,
                converted_pages=5 if status == QueueItemStatus.DONE else 0,
            )
        )

    assert store.count() == 500
    newest = store.list_records(limit=3)
    assert newest[0].task_id == "task-525"
    assert newest[1].task_id == "task-524"
    # Oldest 25 were pruned
    all_rows = store.list_records(limit=600)
    assert len(all_rows) == 500
    assert all_rows[-1].task_id == "task-26"

    # Search & filter
    found = store.list_records(search="report_520", status=QueueItemStatus.FAILED)
    assert len(found) == 1
    assert found[0].task_id == "task-520"

    assert store.delete(found[0].id or -1) is True
    assert store.count() == 499

    cleared = store.clear()
    assert cleared == 499
    assert store.count() == 0


# ===========================================================================
# 6. core/fs_utils.py
# ===========================================================================


def test_fs_utils_atomic_write_lock_emoji_and_rss(
    tmp_path: Path, isolated_app_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert get_app_data_dir() == isolated_app_data

    # Default app data directory uses %LOCALAPPDATA%\EdiTool when overrides are unset
    fake_local_appdata = tmp_path / "local_appdata"
    monkeypatch.delenv("EDITOOL_DATA_DIR", raising=False)
    monkeypatch.delenv("INKFLOW_DATA_DIR", raising=False)
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(fake_local_appdata))
        assert get_app_data_dir() == fake_local_appdata / "EdiTool"
    editool_override = tmp_path / "editool_override"
    monkeypatch.setenv("EDITOOL_DATA_DIR", str(editool_override))
    assert get_app_data_dir() == editool_override
    monkeypatch.delenv("EDITOOL_DATA_DIR", raising=False)
    monkeypatch.setenv("INKFLOW_DATA_DIR", str(isolated_app_data))
    assert get_app_data_dir() == isolated_app_data

    # SingleInstanceLock mutual exclusion
    lock_name = f"Local\\EdiTool_TestLock_{os.getpid()}_{time.time_ns()}"
    lock1 = SingleInstanceLock(name=lock_name)
    lock2 = SingleInstanceLock(name=lock_name)
    assert lock1.acquire() is True
    assert lock2.acquire() is False
    lock1.release()
    assert lock2.acquire() is True
    lock2.release()

    # Conflict policies
    src_pdf = tmp_path / "中文 路径(测试)_🚀.pdf"
    src_pdf.write_bytes(b"%PDF-1.4\n%fake\n")

    out1, skipped1 = resolve_output_path(src_pdf, conflict_policy=ConflictPolicy.AUTO_RENAME)
    assert not skipped1
    assert out1.name == "中文 路径(测试)_🚀.docx"
    out1.write_bytes(b"existing")

    out2, skipped2 = resolve_output_path(src_pdf, conflict_policy=ConflictPolicy.AUTO_RENAME)
    assert not skipped2
    assert out2.name == "中文 路径(测试)_🚀 (1).docx"

    out3, skipped3 = resolve_output_path(src_pdf, conflict_policy=ConflictPolicy.SKIP)
    assert skipped3 is True
    assert out3 == out1

    out4, skipped4 = resolve_output_path(src_pdf, conflict_policy=ConflictPolicy.OVERWRITE)
    assert not skipped4
    assert out4 == out1

    # Atomic replace normal path
    tmp_file = make_temp_output_path(out2)
    assert tmp_file.name.startswith("~inkflow_") and tmp_file.suffix == ".tmp"
    tmp_file.write_bytes(b"new-docx-bytes")
    final_path = atomic_replace(tmp_file, out2)
    assert final_path == out2
    assert out2.read_bytes() == b"new-docx-bytes"
    assert not tmp_file.exists()

    # Atomic replace locked target -> OVERWRITE raises FileLockedError, AUTO_RENAME falls back
    locked_tmp = make_temp_output_path(out2)
    locked_tmp.write_bytes(b"payload")

    def always_locked(src: object, dst: object) -> None:
        raise PermissionError(13, "WinError 32 locked")

    monkeypatch.setattr(os, "replace", always_locked)
    with pytest.raises(FileLockedError) as exc_info:
        atomic_replace(
            locked_tmp,
            out2,
            conflict_policy=ConflictPolicy.OVERWRITE,
            retries=2,
            base_delay=0.01,
        )
    assert exc_info.value.error_code == ErrorCode.ERR_FILE_LOCKED
    assert not locked_tmp.exists()
    monkeypatch.undo()

    # Non-ASCII / spaces / Emoji safe read & ASCII temp staging
    assert needs_ascii_staging(src_pdf) is True
    assert read_pdf_bytes_safe(src_pdf) == b"%PDF-1.4\n%fake\n"
    with staged_ascii_pdf(src_pdf) as staged:
        assert staged.exists()
        assert staged != src_pdf
        str(staged).encode("ascii")
        assert " " not in str(staged)
        assert staged.read_bytes() == b"%PDF-1.4\n%fake\n"
    assert not staged.exists()

    # RollingFileWriter rotation
    log_file = tmp_path / "worker.log"
    writer = RollingFileWriter(log_file, max_bytes=4096, backup_count=2)
    for _ in range(100):
        writer.writeline("X" * 200)
    assert log_file.exists()
    assert Path(f"{log_file}.1").exists()
    assert log_file.stat().st_size <= 4096 + 256

    # Cleanup stale temps
    stale = make_temp_output_path(out2)
    stale.write_bytes(b"stale")
    assert cleanup_stale_temps(tmp_path) >= 1
    assert not stale.exists()

    # Win32 ctypes RSS (zero psutil)
    if sys.platform == "win32":
        rss = get_process_rss_mb()
        assert rss > 1.0


# ===========================================================================
# 7. ipc/protocol.py
# ===========================================================================


def test_ipc_protocol_encode_decode_and_noise() -> None:
    req = make_convert_request(
        task_id="t-emoji",
        pdf_path=r"C:\测试\文档_𠮷_🚀.pdf",
        output_path=r"C:\测试\文档_𠮷_🚀.docx",
        options=ConvertOptions(mode=ConvertMode.FLOWING, page_range="1-2"),
    )
    line = encode_message(req)
    assert line.startswith(IPC_PREFIX)
    assert line.endswith("\n")
    # Pure ASCII on wire while preserving full Unicode after decode
    line.encode("ascii")

    decoded = decode_line(line)
    assert decoded is not None
    assert decoded.type == MessageType.CONVERT
    assert decoded.task_id == "t-emoji"
    assert decoded.payload["pdf_path"] == r"C:\测试\文档_𠮷_🚀.pdf"

    # Stray third-party stdout noise ignored
    assert decode_line("MuPDF warning: ignoring broken xref\n") is None
    assert decode_line(b"   random console output\r\n") is None

    # Corrupted framed line raises IPCProtocolError
    with pytest.raises(IPCProtocolError):
        decode_line("@@IPC@@{not-valid-json\n")
    with pytest.raises(IPCProtocolError):
        decode_line('@@IPC@@{"type":"unknown_msg"}\n')

    pf_req = make_preflight_request("a.pdf", password="pw", full_scan=True)
    assert decode_line(encode_message(pf_req)) == pf_req

    prog_ev = make_progress_event(
        "r1", ConvertProgress(task_id="t1", current_page=1, total_pages=5, percent=20.0)
    )
    assert decode_line(encode_message(prog_ev)) == prog_ev


# ===========================================================================
# 8. worker_entry.py & WorkerManager (real + mock workers)
# ===========================================================================


def test_real_worker_entry_ping_no_qt_and_build_cmd(tmp_path: Path) -> None:
    assert build_worker_command(frozen=True) == [sys.executable, "--worker"]
    dev_cmd = build_worker_command(frozen=False)
    assert dev_cmd[0] == sys.executable

    log_path = tmp_path / "real_worker.log"
    with WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, "-m", "inkflow_pdf.worker_entry"],
        log_path=log_path,
    ) as wm:
        rss = wm.ping(timeout=8.0)
        if sys.platform == "win32":
            assert rss > 1.0
        assert len(wm.active_pids()) == 1


def _write_mock_worker(tmp_path: Path) -> Path:
    """Write an isolated mock worker script that exercises all IPC edge cases."""
    script = tmp_path / "mock_worker.py"
    script.write_text(
        textwrap.dedent(
            """
            import json
            import os
            import sys
            import threading
            import time
            from pathlib import Path

            from inkflow_pdf.core.models import (
                ConvertMode,
                ConvertProgress,
                ConvertReport,
                DocKind,
                ErrorCode,
                FilePreflight,
                QueueItemStatus,
            )
            from inkflow_pdf.ipc.protocol import (
                MessageType,
                decode_line,
                encode_message,
                make_cancelled_event,
                make_convert_result,
                make_pong_event,
                make_preflight_result,
                make_progress_event,
                make_ready_event,
            )

            raw_fd = os.dup(1)
            os.dup2(2, 1)
            ipc_out = os.fdopen(raw_fd, "w", encoding="utf-8", buffering=1)
            sys.stdout = sys.stderr
            lock = threading.Lock()
            cancel_ev = threading.Event()
            cmd_q = []
            q_cond = threading.Condition()

            def send(msg):
                with lock:
                    ipc_out.write(encode_message(msg))
                    ipc_out.flush()

            def stdin_reader():
                for line in sys.stdin:
                    msg = decode_line(line)
                    if msg is None:
                        continue
                    if msg.type == MessageType.CANCEL:
                        cancel_ev.set()
                        continue
                    with q_cond:
                        cmd_q.append(msg)
                        q_cond.notify()
                with q_cond:
                    cmd_q.append(None)
                    q_cond.notify()

            threading.Thread(target=stdin_reader, daemon=True).start()
            # Emit stray print to prove stdout isolation works
            print("STRAY_THIRD_PARTY_STDOUT_NOISE", flush=True)
            send(make_ready_event(pid=os.getpid(), rss_mb=32.0))

            while True:
                with q_cond:
                    while not cmd_q:
                        q_cond.wait()
                    msg = cmd_q.pop(0)
                if msg is None or msg.type == MessageType.SHUTDOWN:
                    break
                if msg.type == MessageType.PING:
                    send(make_pong_event(msg.request_id, rss_mb=33.0))
                elif msg.type == MessageType.PREFLIGHT:
                    if Path(msg.payload["pdf_path"]).stem == "slow_preflight":
                        time.sleep(15.0)
                    pf = FilePreflight(
                        file_path=msg.payload["pdf_path"],
                        page_count=7,
                        doc_kind=DocKind.NATIVE,
                        error_code=ErrorCode.OK,
                    )
                    send(make_preflight_result(msg.request_id, pf, task_id=msg.task_id, rss_mb=35.0))
                elif msg.type == MessageType.CONVERT:
                    cancel_ev.clear()
                    pdf_path = msg.payload["pdf_path"]
                    out_path = msg.payload["output_path"]
                    behavior = Path(pdf_path).stem

                    if behavior == "stderr_flood":
                        # Dump > 256 KB to stderr to prove anti-deadlock drain thread works
                        chunk = ("MUPDF_VERBOSE_LOG_" + "A" * 1000 + "\\n")
                        for _ in range(280):
                            sys.stderr.write(chunk)
                        sys.stderr.flush()
                        Path(out_path).write_bytes(b"PK\\x03\\x04fake-docx")
                        send(make_progress_event(msg.request_id, ConvertProgress(task_id=msg.task_id, current_page=1, total_pages=1, percent=100.0, stage="saving")))
                        rep = ConvertReport(
                            task_id=msg.task_id,
                            source_path=pdf_path,
                            output_path=out_path,
                            status=QueueItemStatus.DONE,
                            error_code=ErrorCode.OK,
                            total_pages=1,
                            converted_pages=1,
                        )
                        send(make_convert_result(msg.request_id, rep, rss_mb=40.0))

                    elif behavior == "crash_worker":
                        tmp_f = Path(out_path).parent / "~inkflow_crash_leftover.tmp"
                        tmp_f.write_bytes(b"partial")
                        sys.stderr.write("SIMULATED_SEGFAULT\\n")
                        sys.stderr.flush()
                        os._exit(139)

                    elif behavior == "coop_cancel":
                        tmp_f = Path(out_path).parent / "~inkflow_coop.tmp"
                        tmp_f.write_bytes(b"working")
                        send(make_progress_event(msg.request_id, ConvertProgress(task_id=msg.task_id, current_page=1, total_pages=10, percent=10.0, stage="converting")))
                        for _ in range(100):
                            if cancel_ev.is_set():
                                tmp_f.unlink(missing_ok=True)
                                send(make_cancelled_event(msg.request_id, task_id=msg.task_id, rss_mb=35.0))
                                break
                            time.sleep(0.03)

                    elif behavior == "hang_cancel":
                        # Ignore cancel_ev and keep an open file handle to ~inkflow_*.tmp!
                        tmp_f = Path(out_path).parent / "~inkflow_locked_hang.tmp"
                        fh = open(tmp_f, "wb")
                        fh.write(b"locked-while-hanging")
                        fh.flush()
                        send(make_progress_event(msg.request_id, ConvertProgress(task_id=msg.task_id, current_page=1, total_pages=100, percent=1.0, stage="converting")))
                        time.sleep(30.0)
                        fh.close()

                    elif behavior == "big_pages":
                        Path(out_path).write_bytes(b"big")
                        rep = ConvertReport(
                            task_id=msg.task_id,
                            source_path=pdf_path,
                            output_path=out_path,
                            status=QueueItemStatus.DONE,
                            error_code=ErrorCode.OK,
                            total_pages=95,
                            converted_pages=95,
                        )
                        send(make_convert_result(msg.request_id, rep, rss_mb=45.0))

                    elif behavior == "high_rss":
                        Path(out_path).write_bytes(b"rss")
                        rep = ConvertReport(
                            task_id=msg.task_id,
                            source_path=pdf_path,
                            output_path=out_path,
                            status=QueueItemStatus.DONE,
                            error_code=ErrorCode.OK,
                            total_pages=2,
                            converted_pages=2,
                            peak_rss_mb=512.0,
                        )
                        send(make_convert_result(msg.request_id, rep, rss_mb=512.0))

                    else:
                        Path(out_path).write_bytes(b"ok-docx")
                        rep = ConvertReport(
                            task_id=msg.task_id,
                            source_path=pdf_path,
                            output_path=out_path,
                            status=QueueItemStatus.DONE,
                            error_code=ErrorCode.OK,
                            mode=ConvertMode(msg.payload["options"]["mode"]),
                            total_pages=2,
                            converted_pages=2,
                        )
                        send(make_convert_result(msg.request_id, rep, rss_mb=40.0))
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    return script


def test_worker_manager_stderr_flood_crash_cancel_and_recycle(tmp_path: Path) -> None:
    mock_script = _write_mock_worker(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    log_file = tmp_path / "worker.log"

    with WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, str(mock_script)],
        log_path=log_file,
        log_max_bytes=64 * 1024,
        cancel_grace_sec=0.4,
        kill_wait_sec=0.5,
        recycle_max_pages=80,
        recycle_max_rss_mb=450.0,
        recycle_max_files=3,
    ) as wm:
        # 1. Preflight
        pf = wm.preflight(tmp_path / "normal.pdf")
        assert pf.is_ok
        assert pf.page_count == 7

        # 2. >256KB stderr flood does NOT deadlock
        progress_seen: list[ConvertProgress] = []
        flood_rep = wm.convert(
            "t-flood",
            tmp_path / "stderr_flood.pdf",
            out_dir / "stderr_flood.docx",
            ConvertOptions(),
            on_progress=progress_seen.append,
            timeout=10.0,
        )
        assert flood_rep.is_success
        assert (out_dir / "stderr_flood.docx").exists()
        assert len(progress_seen) == 1
        assert log_file.exists()

        # 3. Crash isolation + self-healing restart + .tmp cleanup
        crash_rep = wm.convert(
            "t-crash",
            tmp_path / "crash_worker.pdf",
            out_dir / "crash_worker.docx",
            ConvertOptions(),
            timeout=10.0,
        )
        assert crash_rep.status == QueueItemStatus.FAILED
        assert crash_rep.error_code == ErrorCode.ERR_WORKER_CRASH
        assert wm.crash_count == 1
        assert list(out_dir.glob("~inkflow_*.tmp")) == []

        # Next task auto-heals on fresh worker!
        ok_rep = wm.convert(
            "t-heal",
            tmp_path / "normal.pdf",
            out_dir / "normal.docx",
            ConvertOptions(),
            timeout=10.0,
        )
        assert ok_rep.is_success

        # 4. Stage 1 cooperative cancel
        started_ev = threading.Event()
        result_box: list[ConvertReport] = []

        def _run_coop() -> None:
            result_box.append(
                wm.convert(
                    "t-coop",
                    tmp_path / "coop_cancel.pdf",
                    out_dir / "coop_cancel.docx",
                    ConvertOptions(),
                    on_progress=lambda _: started_ev.set(),
                )
            )

        th = threading.Thread(target=_run_coop)
        th.start()
        assert started_ev.wait(timeout=5.0)
        t0 = time.perf_counter()
        assert wm.cancel("t-coop") is True
        th.join(timeout=5.0)
        elapsed_coop = time.perf_counter() - t0
        assert not th.is_alive()
        assert elapsed_coop < 1.5
        assert result_box[0].status == QueueItemStatus.CANCELLED
        assert result_box[0].error_code == ErrorCode.ERR_CANCELLED
        assert list(out_dir.glob("~inkflow_*.tmp")) == []

        # 5. Stage 2 forced kill + wait(0.5) + locked .tmp cleanup within <= 2.0s!
        hang_started = threading.Event()
        hang_box: list[ConvertReport] = []

        def _run_hang() -> None:
            hang_box.append(
                wm.convert(
                    "t-hang",
                    tmp_path / "hang_cancel.pdf",
                    out_dir / "hang_cancel.docx",
                    ConvertOptions(),
                    on_progress=lambda _: hang_started.set(),
                )
            )

        th2 = threading.Thread(target=_run_hang)
        th2.start()
        assert hang_started.wait(timeout=5.0)
        t1 = time.perf_counter()
        assert wm.cancel("t-hang") is True
        th2.join(timeout=5.0)
        elapsed_hang = time.perf_counter() - t1
        assert not th2.is_alive()
        assert elapsed_hang <= 2.0
        assert hang_box[0].status == QueueItemStatus.CANCELLED
        assert hang_box[0].error_code == ErrorCode.ERR_CANCELLED
        # Locked ~inkflow_locked_hang.tmp was cleanly removed AFTER proc.wait()!
        assert list(out_dir.glob("~inkflow_*.tmp")) == []

        # 6. Recycle triggers (>80 pages & >450MB RSS)
        recycles_before = wm.recycle_count
        rep_big = wm.convert(
            "t-big",
            tmp_path / "big_pages.pdf",
            out_dir / "big_pages.docx",
            ConvertOptions(),
        )
        assert rep_big.is_success
        assert wm.recycle_count == recycles_before + 1

        rep_rss = wm.convert(
            "t-rss",
            tmp_path / "high_rss.pdf",
            out_dir / "high_rss.docx",
            ConvertOptions(),
        )
        assert rep_rss.is_success
        assert wm.recycle_count == recycles_before + 2

    # Zero lingering worker processes after shutdown
    assert wm.active_pids() == []


# ===========================================================================
# 9. cli.py
# ===========================================================================


def test_cli_exit_codes_presets_and_json_report(tmp_path: Path) -> None:
    mock_script = _write_mock_worker(tmp_path)
    out_dir = tmp_path / "cli_out"
    pdf_ok = tmp_path / "normal.pdf"
    pdf_ok.write_bytes(b"%PDF-1.4\n")
    report_json = tmp_path / "report.json"

    # Bad --pages -> exit code 2
    assert run_cli(["convert", str(pdf_ok), "--pages", "9-2"]) == EXIT_BAD_ARGS

    # Success with mock worker & JSON report -> exit code 0
    with WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, str(mock_script)],
        log_path=tmp_path / "cli_worker.log",
    ) as wm:
        code = run_cli(
            [
                "convert",
                str(pdf_ok),
                "-o",
                str(out_dir),
                "--preset",
                "scan",
                "--mode",
                "exact",
                "--pages",
                "1-2",
                "--json-report",
                str(report_json),
                "--quiet",
            ],
            worker_manager=wm,
        )
        assert code == EXIT_OK
        assert (out_dir / "normal.docx").exists()
        data = json.loads(report_json.read_text(encoding="utf-8"))
        assert data["app"] == "EdiTool"
        assert data["exit_code"] == 0
        assert data["summary"]["succeeded"] == 1
        assert data["results"][0]["mode"] == "exact"

        # Partial failure (1 ok + 1 missing) -> exit code 1
        code_partial = run_cli(
            [
                "convert",
                str(pdf_ok),
                str(tmp_path / "missing.pdf"),
                "-o",
                str(out_dir),
                "--conflict",
                "overwrite",
                "--json-report",
                str(report_json),
                "--quiet",
            ],
            worker_manager=wm,
        )
        assert code_partial == EXIT_PARTIAL_OR_FAIL
        data2 = json.loads(report_json.read_text(encoding="utf-8"))
        assert data2["summary"]["total"] == 2
        assert data2["summary"]["succeeded"] == 1
        assert data2["summary"]["failed"] == 1
        assert data2["results"][1]["error_code"] == ErrorCode.ERR_FILE_NOT_FOUND.value


def test_models_pure_stdlib_and_worker_zero_qt() -> None:
    """Verify core/models.py uses only stdlib and worker_entry never imports PySide6."""
    import inkflow_pdf.core.models as models_mod

    source = Path(models_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    non_stdlib = imported - sys.stdlib_module_names
    assert not non_stdlib, f"Non-stdlib imports in core/models.py: {non_stdlib}"

    # Subprocess verification that importing worker_entry never loads PySide6
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, inkflow_pdf.worker_entry; assert 'PySide6' not in sys.modules; print('ZERO_QT_OK')",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "ZERO_QT_OK" in probe.stdout


def test_fs_utils_auto_rename_on_lock_and_long_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "locked_doc.docx"
    target.write_bytes(b"old")
    tmp_file = make_temp_output_path(target)
    tmp_file.write_bytes(b"fresh")

    real_replace = os.replace

    def locked_only_on_target(src: object, dst: object) -> None:
        if Path(str(dst)) == target:
            raise PermissionError(13, "locked")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", locked_only_on_target)
    renamed = atomic_replace(
        tmp_file,
        target,
        conflict_policy=ConflictPolicy.AUTO_RENAME,
        retries=2,
        base_delay=0.01,
    )
    assert renamed.name == "locked_doc (1).docx"
    assert renamed.read_bytes() == b"fresh"

    if sys.platform == "win32":
        long_p = str(tmp_path / ("a" * 260) / "doc.pdf")
        norm = normalize_long_path(long_p)
        assert norm.startswith("\\\\?\\")


def test_worker_manager_recycle_by_file_count_and_concurrency(tmp_path: Path) -> None:
    mock_script = _write_mock_worker(tmp_path)
    out_dir = tmp_path / "conc_out"
    out_dir.mkdir()

    # File-count recycling (max_files=2)
    with WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, str(mock_script)],
        log_path=tmp_path / "recycle_files.log",
        recycle_max_files=2,
    ) as wm:
        r1 = wm.convert("f1", tmp_path / "a.pdf", out_dir / "a.docx", ConvertOptions())
        assert r1.is_success
        pid1 = wm.active_pids()[0]
        r2 = wm.convert("f2", tmp_path / "b.pdf", out_dir / "b.docx", ConvertOptions())
        assert r2.is_success
        assert wm.recycle_count >= 1
        r3 = wm.convert("f3", tmp_path / "c.pdf", out_dir / "c.docx", ConvertOptions())
        assert r3.is_success
        assert wm.active_pids()[0] != pid1

    # Concurrency max_workers=2
    with WorkerManager(
        max_workers=2,
        worker_cmd=[sys.executable, str(mock_script)],
        log_path=tmp_path / "conc.log",
    ) as wm2:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(
                    wm2.convert,
                    f"c{i}",
                    tmp_path / f"doc_{i}.pdf",
                    out_dir / f"doc_{i}.docx",
                    ConvertOptions(),
                )
                for i in range(4)
            ]
            reports = [f.result(timeout=10.0) for f in futs]
        assert all(r.is_success for r in reports)
        assert wm2.spawn_count <= 2


def test_cli_preset_scan_preserves_ocr_force(tmp_path: Path) -> None:
    """Ensure --preset scan without --ocr preserves OCRMode.FORCE."""
    captured: list[ConvertOptions] = []

    class _DummyWM:
        def convert(
            self,
            task_id: str,
            pdf_path: Path,
            output_path: Path,
            options: ConvertOptions,
            **kwargs: object,
        ) -> ConvertReport:
            captured.append(options)
            return ConvertReport(
                task_id=task_id,
                source_path=str(pdf_path),
                output_path=str(output_path),
                status=QueueItemStatus.DONE,
                error_code=ErrorCode.OK,
                mode=options.mode,
                preset=options.preset,
                ocr_mode=options.ocr_mode,
                total_pages=1,
                converted_pages=1,
            )

        def shutdown(self) -> None:
            pass

        def cancel_all(self) -> None:
            pass

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    code = run_cli(
        ["convert", str(pdf), "--preset", "scan", "--quiet"],
        worker_manager=_DummyWM(),  # type: ignore[arg-type]
    )
    assert code == EXIT_OK
    assert len(captured) == 1
    assert captured[0].ocr_mode == OCRMode.FORCE
    assert captured[0].hf_mode == HeaderFooterMode.IGNORE
    assert captured[0].remove_watermarks is False


def test_real_worker_preflight_and_convert_no_openblas_stdin_deadlock(
    sample_pdf: Path, tmp_path: Path
) -> None:
    """Regression test: real worker_entry must not deadlock on Windows anonymous
    stdin pipe when importing numpy/cv2 (libscipy_openblas64_.dll DllMain) during
    first preflight or conversion."""
    out_docx = tmp_path / "sample_out.docx"
    with WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, "-m", "inkflow_pdf.worker_entry"],
        log_path=tmp_path / "real_e2e_worker.log",
    ) as wm:
        t0 = time.perf_counter()
        pf = wm.preflight(sample_pdf, timeout=10.0)
        assert pf.is_ok
        assert pf.page_count == 2
        assert (time.perf_counter() - t0) < 8.0

        t1 = time.perf_counter()
        rep = wm.convert(
            "real-conv-1",
            sample_pdf,
            out_docx,
            ConvertOptions(mode=ConvertMode.FLOWING),
            timeout=15.0,
        )
        assert rep.is_success, f"Conversion failed: {rep.error_code} {rep.error_message}"
        assert out_docx.exists() and out_docx.stat().st_size > 0
        assert (time.perf_counter() - t1) < 12.0


# ===========================================================================
# 10. V1.1 Single-File Architecture, Metadata & Zero-Leak Worker Guarantees
# ===========================================================================


def _is_win_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return int(code.value) == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(h)


def test_v110_version_brand_and_lean_dependency_manifests(tmp_path: Path) -> None:
    """Verify v2.0.1 brand/version constants, PEP 508 markers, icon_gen, and version_info."""
    import importlib.util
    import tomllib
    import inkflow_pdf

    repo_root = Path(__file__).resolve().parents[2]

    def _load_pkg_script(name: str):
        spec = importlib.util.spec_from_file_location(name, repo_root / "packaging" / f"{name}.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    icon_gen = _load_pkg_script("icon_gen")
    version_info = _load_pkg_script("version_info")

    assert inkflow_pdf.__version__ == "2.0.1"
    assert inkflow_pdf.__app_name__ == "EdiTool"
    assert inkflow_pdf.__app_dir_name__ == "EdiTool"

    pyproj = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproj["project"]["version"] == "2.0.1"
    assert "Windows & macOS" in pyproj["project"]["description"]
    deps = [d.lower() for d in pyproj["project"]["dependencies"]]
    dev_deps = [d.lower() for d in pyproj["project"]["optional-dependencies"]["dev"]]
    assert any(d.startswith("numpy>=2.0") for d in deps)
    assert not any("pdf2docx" in d for d in deps)
    assert not any("opencv" in d for d in deps)
    assert any("opencv-python-headless>=4.10.0,<5.1" in d for d in dev_deps)

    winrt_deps = [d for d in deps if d.startswith("winrt-")]
    assert len(winrt_deps) == 5
    assert all("sys_platform == 'win32'" in d for d in winrt_deps)
    assert any("pyobjc-core>=10.3" in d and "sys_platform == 'darwin'" in d for d in deps)
    assert any("pyobjc-framework-cocoa>=10.3" in d and "sys_platform == 'darwin'" in d for d in deps)
    assert any("pyobjc-framework-vision>=10.3" in d and "sys_platform == 'darwin'" in d for d in deps)
    assert any(
        "cryptography>=36.0.0,<49" in d
        and "sys_platform == 'darwin'" in d
        and "platform_machine == 'x86_64'" in d
        for d in deps
    )

    req_txt = (repo_root / "requirements.txt").read_text(encoding="utf-8").lower()
    req_dev_txt = (repo_root / "requirements-dev.txt").read_text(encoding="utf-8").lower()
    assert "numpy>=2.0.0" in req_txt
    assert "pdf2docx" not in req_txt
    assert "opencv-python-headless" not in req_txt
    assert "opencv-python-headless>=4.10.0,<5.1" in req_dev_txt
    assert "pyobjc-framework-vision>=10.3; sys_platform == 'darwin'" in req_txt

    ico_out = icon_gen.generate_app_ico(tmp_path / "test_app.ico")
    assert ico_out.is_file() and ico_out.stat().st_size > 4096
    assert tuple(icon_gen.inspect_ico_sizes(ico_out)) == icon_gen.ICO_SIZES == (16, 24, 32, 48, 64, 128, 256)

    ver_out, ver_str = version_info.generate_version_info(tmp_path / "version_info.txt")
    assert ver_str == "2.0.1"
    assert version_info.parse_version_quad(ver_str) == (2, 0, 1, 0)
    ver_content = ver_out.read_text(encoding="utf-8")
    assert "2.0.1.0" in ver_content
    assert "EdiTool.exe" in ver_content
    assert "EdiTool" in ver_content


def test_worker_manager_preserves_pyi_env_and_binds_job_to_worker_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure _PYI_* env vars are preserved for --onefile _MEIPASS reuse and
    Win32 Job Object binds ONLY worker subprocesses (never parent GUI process)."""
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\Temp\_MEI123456")
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", r"C:\Apps\EdiTool.exe")
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)

    env_dump = tmp_path / "worker_env.json"
    probe_worker = tmp_path / "env_probe_worker.py"
    probe_worker.write_text(
        textwrap.dedent(
            f"""
            import json, os, sys
            from pathlib import Path
            from inkflow_pdf.ipc.protocol import (
                MessageType, decode_line, encode_message, make_pong_event, make_ready_event
            )
            dump = {{
                k: os.environ.get(k)
                for k in (
                    "_PYI_APPLICATION_HOME_DIR",
                    "_PYI_ARCHIVE_FILE",
                    "_PYI_PARENT_PROCESS_LEVEL",
                    "PYINSTALLER_RESET_ENVIRONMENT",
                )
            }}
            Path({str(env_dump)!r}).write_text(json.dumps(dump), encoding="utf-8")
            sys.stdout.write(encode_message(make_ready_event(pid=os.getpid(), rss_mb=20.0)))
            sys.stdout.flush()
            for line in sys.stdin:
                msg = decode_line(line)
                if msg is None:
                    continue
                if msg.type == MessageType.SHUTDOWN:
                    break
                if msg.type == MessageType.PING:
                    sys.stdout.write(encode_message(make_pong_event(msg.request_id, rss_mb=21.0)))
                    sys.stdout.flush()
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )

    with WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, str(probe_worker)],
        log_path=tmp_path / "pyi_env_worker.log",
    ) as wm:
        assert wm.ping(timeout=5.0) == 21.0
        pids = wm.active_pids()
        assert len(pids) == 1
        worker_pid = pids[0]

        if sys.platform == "win32":
            assert wm.has_job_object is True
            assert wm.is_pid_in_job(worker_pid) is True
            # CRITICAL: GUI / parent process itself must NEVER be inside the KILL_ON_JOB_CLOSE job!
            assert wm.is_pid_in_job(os.getpid()) is False

    observed = json.loads(env_dump.read_text(encoding="utf-8"))
    assert observed["_PYI_APPLICATION_HOME_DIR"] == r"C:\Temp\_MEI123456"
    assert observed["_PYI_ARCHIVE_FILE"] == r"C:\Apps\EdiTool.exe"
    assert observed["_PYI_PARENT_PROCESS_LEVEL"] == "1"
    assert observed["PYINSTALLER_RESET_ENVIRONMENT"] is None


def test_worker_manager_close_during_spawn_race_leaves_zero_orphans(tmp_path: Path) -> None:
    """Regression test for lock-outside _spawn_slot() race: shutting down while a
    worker is still starting up must immediately terminate the newcomer and leave 0 orphans."""
    pid_file = tmp_path / "slow_spawn_pid.txt"
    slow_worker = tmp_path / "slow_spawn_worker.py"
    slow_worker.write_text(
        textwrap.dedent(
            f"""
            import os, sys, time
            from pathlib import Path
            from inkflow_pdf.ipc.protocol import encode_message, make_ready_event
            Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
            time.sleep(0.45)
            sys.stdout.write(encode_message(make_ready_event(pid=os.getpid(), rss_mb=18.0)))
            sys.stdout.flush()
            time.sleep(10.0)
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )

    wm = WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, str(slow_worker)],
        log_path=tmp_path / "race_worker.log",
    )
    err_box: list[BaseException] = []

    def _bg_ping() -> None:
        try:
            wm.ping(timeout=5.0)
        except BaseException as exc:
            err_box.append(exc)

    th = threading.Thread(target=_bg_ping)
    th.start()

    # Wait until Popen has started the child inside _spawn_slot() (before READY)
    deadline = time.monotonic() + 5.0
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pid_file.exists(), "Slow worker failed to start"
    spawned_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Trigger shutdown right in the middle of lock-outside _spawn_slot()!
    wm.shutdown(timeout=1.5)
    th.join(timeout=3.0)
    assert not th.is_alive()
    assert len(err_box) == 1
    assert isinstance(err_box[0], RuntimeError)
    assert wm.active_pids() == []

    # Confirm the half-spawned process was killed and reaped (zero orphan)
    wait_deadline = time.monotonic() + 1.5
    while _is_win_pid_alive(spawned_pid) and time.monotonic() < wait_deadline:
        time.sleep(0.05)
    assert not _is_win_pid_alive(spawned_pid)


def test_worker_manager_preflight_interrupts_fast_on_shutdown(tmp_path: Path) -> None:
    """Verify preflight() aborts within <0.8s when shutdown() is called instead of hanging."""
    mock_script = _write_mock_worker(tmp_path)
    wm = WorkerManager(
        max_workers=1,
        worker_cmd=[sys.executable, str(mock_script)],
        log_path=tmp_path / "pf_abort.log",
    )
    pf_box: list[FilePreflight] = []

    def _run_pf() -> None:
        pf_box.append(wm.preflight(tmp_path / "slow_preflight.pdf", timeout=20.0))

    th = threading.Thread(target=_run_pf)
    th.start()

    deadline = time.monotonic() + 5.0
    while not wm.active_pids() and time.monotonic() < deadline:
        time.sleep(0.02)
    worker_pid = wm.active_pids()[0]
    time.sleep(0.1)

    t0 = time.perf_counter()
    wm.shutdown(timeout=2.0)
    elapsed = time.perf_counter() - t0
    th.join(timeout=2.0)

    assert not th.is_alive()
    assert elapsed < 0.8, f"shutdown() during preflight took too long: {elapsed:.2f}s"
    assert len(pf_box) == 1
    assert pf_box[0].error_code == ErrorCode.ERR_CANCELLED
    assert wm.crash_count == 0
    assert not _is_win_pid_alive(worker_pid)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Object test")
def test_win32_job_object_kills_worker_when_parent_abruptly_killed(tmp_path: Path) -> None:
    """Prove that if a parent process hosting WorkerManager is forcefully killed
    (TerminateProcess / Task Manager), the Windows kernel immediately terminates its worker."""
    mock_script = _write_mock_worker(tmp_path)
    host_script = tmp_path / "job_host.py"
    host_script.write_text(
        textwrap.dedent(
            f"""
            import sys, time
            from inkflow_pdf.ipc.worker_manager import WorkerManager
            wm = WorkerManager(
                max_workers=1,
                worker_cmd=[sys.executable, {str(mock_script)!r}],
                log_path={str(tmp_path / 'job_host_worker.log')!r},
            )
            wm.ping(timeout=5.0)
            w_pid = wm.active_pids()[0]
            print(f"WORKER_PID={{w_pid}}", flush=True)
            time.sleep(30.0)
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    repo_src = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = repo_src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    host_proc = subprocess.Popen(
        [sys.executable, str(host_script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
    )
    try:
        assert host_proc.stdout is not None
        line = host_proc.stdout.readline().strip()
        assert line.startswith("WORKER_PID="), f"Unexpected host output: {line!r}"
        worker_pid = int(line.split("=", 1)[1])
        assert _is_win_pid_alive(worker_pid)

        # Hard-kill parent (bypasses all Python finally / atexit handlers!)
        host_proc.kill()
        host_proc.wait(timeout=3.0)

        # Kernel Job Object must reap worker_pid automatically
        deadline = time.monotonic() + 2.0
        while _is_win_pid_alive(worker_pid) and time.monotonic() < deadline:
            time.sleep(0.03)
        assert not _is_win_pid_alive(worker_pid), (
            f"Orphan worker PID {worker_pid} survived parent kill — Job Object failed!"
        )
    finally:
        if host_proc.poll() is None:
            host_proc.kill()
            host_proc.wait(timeout=2.0)


# ===========================================================================
# 11. V1.2 Core Contracts, Config Persistence, Book Preflight & CLI Flags
# ===========================================================================


def test_v120_models_and_ir_frozen_contracts() -> None:
    """Verify V1.2.0 frozen contract fields, defaults, round-trip, and backward compatibility."""
    from inkflow_pdf.engine.ir import ConvertStats, PageGeometry, PageIR, ParagraphBlock

    # ConvertOptions defaults & roundtrip
    default_opts = ConvertOptions()
    assert default_opts.dpi_ocr == 300
    assert default_opts.body_only is False
    assert default_opts.body_only_keep_toc is False

    custom_opts = ConvertOptions(
        dpi_ocr=320,
        body_only=True,
        body_only_keep_toc=True,
    )
    assert ConvertOptions.from_dict(custom_opts.to_dict()) == custom_opts
    # Legacy dict without V1.2 keys deserializes safely
    legacy_opts = ConvertOptions.from_dict({"mode": "flowing", "preset": "general"})
    assert legacy_opts.dpi_ocr == 300
    assert legacy_opts.body_only is False
    assert legacy_opts.body_only_keep_toc is False

    # FilePreflight looks_like_book
    pf_default = FilePreflight(file_path="book.pdf")
    assert pf_default.looks_like_book is False
    pf_book = FilePreflight(file_path="book.pdf", page_count=200, looks_like_book=True)
    assert FilePreflight.from_dict(pf_book.to_dict()) == pf_book
    assert FilePreflight.from_dict({"file_path": "old.pdf"}).looks_like_book is False

    # ConvertReport skipped_non_body_pages
    rep_default = ConvertReport()
    assert rep_default.skipped_non_body_pages == 0
    rep_book = ConvertReport(
        task_id="b1",
        total_pages=100,
        converted_pages=82,
        skipped_non_body_pages=18,
    )
    assert ConvertReport.from_dict(rep_book.to_dict()) == rep_book
    assert ConvertReport.from_dict({"task_id": "legacy"}).skipped_non_body_pages == 0

    # IR frozen fields (ParagraphBlock, PageIR, ConvertStats)
    p_def = ParagraphBlock(text="正文", bbox=(0.0, 0.0, 100.0, 20.0))
    assert p_def.tab_stops == []
    assert p_def.tab_stop_right_pt == 0.0
    assert p_def.tab_leader == ""
    assert p_def.is_toc_entry is False
    assert p_def.is_toc_subtitle is False
    assert p_def.is_footnote is False
    assert p_def.left_indent_pt == 0.0

    p_toc = ParagraphBlock(
        text="第一章 导论\t001",
        bbox=(54.0, 100.0, 420.0, 118.0),
        tab_stops=[(366.0, "right", "dot")],
        tab_stop_right_pt=366.0,
        tab_leader="dot",
        is_toc_entry=True,
        is_toc_subtitle=False,
        is_footnote=False,
        left_indent_pt=24.0,
    )
    assert p_toc.tab_stops == [(366.0, "right", "dot")]
    assert p_toc.tab_stop_right_pt == 366.0
    assert p_toc.tab_leader == "dot"
    assert p_toc.is_toc_entry is True
    assert p_toc.left_indent_pt == 24.0

    page_ir = PageIR(page_index=0, geometry=PageGeometry(page_index=0))
    assert page_ir.page_role == "body"
    assert page_ir.book_role == ""
    assert page_ir.header_text == ""
    assert page_ir.footer_text == ""
    assert page_ir.footer_page_num == ""

    stats = ConvertStats(total_pages=50, converted_pages=40, skipped_non_body_pages=10)
    assert stats.skipped_non_body_pages == 10


def test_v120_config_body_only_persistence(tmp_path: Path) -> None:
    """Verify AppConfig persists body_only and body_only_keep_toc cleanly."""
    cfg_file = tmp_path / "v12_config.json"
    mgr = ConfigManager(cfg_file)

    cfg = mgr.load()
    assert cfg.body_only is False
    assert cfg.body_only_keep_toc is False
    opts = cfg.to_convert_options()
    assert opts.body_only is False
    assert opts.body_only_keep_toc is False

    opts.body_only = True
    opts.body_only_keep_toc = True
    cfg.update_from_options(opts)
    mgr.save(cfg)

    reloaded = ConfigManager(cfg_file).load()
    assert reloaded.body_only is True
    assert reloaded.body_only_keep_toc is True
    reloaded_opts = reloaded.to_convert_options()
    assert reloaded_opts.body_only is True
    assert reloaded_opts.body_only_keep_toc is True

    # Backward compatibility: legacy config.json without body_only keys
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    raw.pop("body_only", None)
    raw.pop("body_only_keep_toc", None)
    cfg_file.write_text(json.dumps(raw), encoding="utf-8")
    legacy_reloaded = ConfigManager(cfg_file).load()
    assert legacy_reloaded.body_only is False
    assert legacy_reloaded.body_only_keep_toc is False


def test_v120_preflight_looks_like_book(tmp_path: Path) -> None:
    """Verify preflight looks_like_book heuristic across book/scanned/slide/short PDFs."""
    import io
    import pymupdf
    from PIL import Image
    from inkflow_pdf.engine.preflight import analyze_pdf

    # 1. 45-page portrait book with multi-chapter TOC -> True
    book_toc_pdf = tmp_path / "book_toc.pdf"
    doc = pymupdf.open()
    for i in range(45):
        p = doc.new_page(width=420, height=595)  # standard portrait book ratio ~1.42
        p.insert_text((50, 80), f"Chapter page {i + 1} body paragraph text.", fontsize=11)
    doc.set_toc([[1, f"Chapter {c}", c * 7 + 1] for c in range(1, 7)])
    doc.save(str(book_toc_pdf))
    doc.close()

    pf_toc = analyze_pdf(book_toc_pdf)
    assert pf_toc.is_ok
    assert pf_toc.page_count == 45
    assert pf_toc.has_toc is True
    assert pf_toc.looks_like_book is True

    # 2. 45-page portrait scanned book (full-page image, no text, no TOC) -> True
    scan_book_pdf = tmp_path / "book_scan.pdf"
    img_buf = io.BytesIO()
    Image.new("L", (40, 60), color=240).save(img_buf, format="PNG")
    img_bytes = img_buf.getvalue()
    doc = pymupdf.open()
    for _ in range(45):
        p = doc.new_page(width=420, height=595)
        p.insert_image(p.rect, stream=img_bytes)
    doc.save(str(scan_book_pdf))
    doc.close()

    pf_scan = analyze_pdf(scan_book_pdf)
    assert pf_scan.is_ok
    assert pf_scan.doc_kind == DocKind.SCANNED
    assert pf_scan.looks_like_book is True

    # 3. 45-page landscape slide deck with TOC -> False
    slides_pdf = tmp_path / "slides.pdf"
    doc = pymupdf.open()
    for i in range(45):
        p = doc.new_page(width=960, height=540)
        p.insert_text((60, 80), f"Slide {i + 1}", fontsize=18)
    doc.set_toc([[1, f"Section {c}", c * 7 + 1] for c in range(1, 7)])
    doc.save(str(slides_pdf))
    doc.close()

    pf_slides = analyze_pdf(slides_pdf)
    assert pf_slides.is_ok
    assert pf_slides.looks_like_book is False

    # 4. 10-page short portrait document with TOC -> False
    short_pdf = tmp_path / "short.pdf"
    doc = pymupdf.open()
    for i in range(10):
        p = doc.new_page(width=420, height=595)
        p.insert_text((50, 80), f"Short doc page {i + 1}", fontsize=11)
    doc.set_toc([[1, f"Part {c}", c] for c in range(1, 7)])
    doc.save(str(short_pdf))
    doc.close()

    pf_short = analyze_pdf(short_pdf)
    assert pf_short.is_ok
    assert pf_short.looks_like_book is False


def test_v120_cli_body_only_flags_and_json_report(tmp_path: Path) -> None:
    """Verify CLI --body-only / --keep-toc-in-body mapping and JSON skipped_non_body_pages."""
    captured: list[ConvertOptions] = []

    class _DummyBookWM:
        def convert(
            self,
            task_id: str,
            pdf_path: Path,
            output_path: Path,
            options: ConvertOptions,
            **kwargs: object,
        ) -> ConvertReport:
            captured.append(options)
            skipped = 14 if options.body_only else 0
            return ConvertReport(
                task_id=task_id,
                source_path=str(pdf_path),
                output_path=str(output_path),
                status=QueueItemStatus.DONE,
                error_code=ErrorCode.OK,
                mode=options.mode,
                preset=options.preset,
                ocr_mode=options.ocr_mode,
                total_pages=100,
                converted_pages=100 - skipped,
                skipped_non_body_pages=skipped,
            )

        def shutdown(self) -> None:
            pass

        def cancel_all(self) -> None:
            pass

    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    report_body = tmp_path / "report_body.json"
    report_default = tmp_path / "report_default.json"

    # With --body-only and --keep-toc-in-body
    code1 = run_cli(
        [
            "convert",
            str(pdf),
            "--body-only",
            "--keep-toc-in-body",
            "--json-report",
            str(report_body),
            "--quiet",
        ],
        worker_manager=_DummyBookWM(),  # type: ignore[arg-type]
    )
    assert code1 == EXIT_OK
    assert len(captured) == 1
    assert captured[0].body_only is True
    assert captured[0].body_only_keep_toc is True
    data1 = json.loads(report_body.read_text(encoding="utf-8"))
    assert data1["version"] == "2.0.1"
    assert data1["summary"]["skipped_non_body_pages"] == 14
    assert data1["results"][0]["skipped_non_body_pages"] == 14

    # Default without flags -> both False
    code2 = run_cli(
        [
            "convert",
            str(pdf),
            "--json-report",
            str(report_default),
            "--quiet",
        ],
        worker_manager=_DummyBookWM(),  # type: ignore[arg-type]
    )
    assert code2 == EXIT_OK
    assert len(captured) == 2
    assert captured[1].body_only is False
    assert captured[1].body_only_keep_toc is False
    data2 = json.loads(report_default.read_text(encoding="utf-8"))
    assert data2["summary"]["skipped_non_body_pages"] == 0
    assert data2["results"][0]["skipped_non_body_pages"] == 0


# ===========================================================================
# 12. V1.3 OCRProvider, OCR Hub Contracts, CLI Flags & Crypto Stub Rthook
# ===========================================================================


def test_v130_ocr_provider_and_convert_options_contracts(tmp_path: Path) -> None:
    """Verify 4-state OCRProvider enum, custom/winrt aliases, fast default, and key privacy."""
    assert OCRProvider.AUTO.value == "auto"
    assert OCRProvider.OFFICIAL.value == "official"
    assert OCRProvider.OCR_HUB.value == "ocr_hub"
    assert OCRProvider.LOCAL.value == "local"
    assert OCRProvider("custom") == OCRProvider.OCR_HUB
    assert OCRProvider("CUSTOM") == OCRProvider.OCR_HUB
    assert OCRProvider("winrt") == OCRProvider.LOCAL
    assert OCRProvider("WINRT") == OCRProvider.LOCAL
    assert VALID_OCR_HUB_MODELS == ("accurate", "fast")
    assert normalize_ocr_hub_model("fast") == "fast"
    assert normalize_ocr_hub_model("FAST") == "fast"
    assert normalize_ocr_hub_model("accurate") == "accurate"
    assert normalize_ocr_hub_model("ACCURATE") == "accurate"
    assert normalize_ocr_hub_model("invalid-tier") == "fast"
    assert normalize_ocr_hub_model(None) == "fast"

    # Defaults (custom OCR Hub URL is strictly empty by default in v1.3.2)
    d = ConvertOptions()
    assert d.ocr_provider == OCRProvider.AUTO
    assert d.ocr_hub_url == DEFAULT_OCR_HUB_URL == ""
    assert d.ocr_hub_key == ""
    assert d.ocr_hub_model == "fast"

    # Legacy "winrt", "custom", and invalid model normalization on construction & from_dict
    legacy = ConvertOptions(ocr_provider="winrt", ocr_hub_model="turbo")  # type: ignore[arg-type]
    assert legacy.ocr_provider == OCRProvider.LOCAL
    assert legacy.ocr_hub_model == "fast"

    custom_alias = ConvertOptions(ocr_provider="custom", ocr_hub_model="accurate")  # type: ignore[arg-type]
    assert custom_alias.ocr_provider == OCRProvider.OCR_HUB
    assert custom_alias.ocr_hub_model == "accurate"

    official_opts = ConvertOptions(ocr_provider=OCRProvider.OFFICIAL)
    assert ConvertOptions.from_dict(official_opts.to_dict()) == official_opts
    assert official_opts.to_dict()["ocr_provider"] == "official"

    from_legacy_dict = ConvertOptions.from_dict(
        {"ocr_provider": "winrt", "ocr_hub_model": "unknown"}
    )
    assert from_legacy_dict.ocr_provider == OCRProvider.LOCAL
    assert from_legacy_dict.ocr_hub_url == ""
    assert from_legacy_dict.ocr_hub_key == ""
    assert from_legacy_dict.ocr_hub_model == "fast"

    # Full IPC roundtrip includes ocr_hub_key, while public/history never leaks it
    secret_key = "sk-ocrhub-super-secret-token"
    hub_opts = ConvertOptions(
        ocr_provider=OCRProvider.OCR_HUB,
        ocr_hub_url="192.168.1.50:18620",
        ocr_hub_key=secret_key,
        ocr_hub_model="accurate",
    )
    ipc_dict = hub_opts.to_dict()
    assert ipc_dict["ocr_provider"] == "ocr_hub"
    assert ipc_dict["ocr_hub_url"] == "192.168.1.50:18620"
    assert ipc_dict["ocr_hub_key"] == secret_key
    assert ipc_dict["ocr_hub_model"] == "accurate"
    assert ConvertOptions.from_dict(ipc_dict) == hub_opts

    pub_dict = hub_opts.to_public_dict()
    assert "ocr_hub_key" not in pub_dict
    assert secret_key not in json.dumps(pub_dict)

    # Preset application preserves OCR Hub configuration
    preset_merged = apply_preset(PresetId.SCAN, base=hub_opts)
    assert preset_merged.ocr_mode == OCRMode.FORCE
    assert preset_merged.ocr_provider == OCRProvider.OCR_HUB
    assert preset_merged.ocr_hub_url == "192.168.1.50:18620"
    assert preset_merged.ocr_hub_key == secret_key
    assert preset_merged.ocr_hub_model == "accurate"

    # HistoryStore & ConvertReport never store ocr_hub_key
    rep = ConvertReport(
        task_id="t-sec",
        source_path="doc.pdf",
        output_path="doc.docx",
        status=QueueItemStatus.DONE,
        error_code=ErrorCode.OK,
    )
    assert "ocr_hub_key" not in rep.to_dict()
    store = HistoryStore(tmp_path / "sec_history.db")
    store.add_report(rep)
    rec = store.list_records(limit=1)[0]
    assert "ocr_hub_key" not in rec.to_dict()


def test_v130_app_config_ocr_hub_persistence_and_legacy_migration(tmp_path: Path) -> None:
    """Verify AppConfig persists 4-state OCRProvider & OCR Hub fields without overwriting custom URL."""
    cfg_file = tmp_path / "v13_config.json"
    mgr = ConfigManager(cfg_file)

    cfg = mgr.load()
    assert cfg.ocr_provider == OCRProvider.AUTO
    assert cfg.ocr_hub_url == ""
    assert cfg.ocr_hub_key == ""
    assert cfg.ocr_hub_model == "fast"

    opts = cfg.to_convert_options()
    opts.ocr_provider = OCRProvider.OCR_HUB
    opts.ocr_hub_url = "https://ocr.example.com:8443"
    opts.ocr_hub_key = "hub-secret-123"
    opts.ocr_hub_model = "accurate"
    cfg.update_from_options(opts)
    mgr.save(cfg)

    reloaded = ConfigManager(cfg_file).load()
    assert reloaded.ocr_provider == OCRProvider.OCR_HUB
    assert reloaded.ocr_hub_url == "https://ocr.example.com:8443"
    assert reloaded.ocr_hub_key == "hub-secret-123"
    assert reloaded.ocr_hub_model == "accurate"
    reloaded_opts = reloaded.to_convert_options()
    assert reloaded_opts.ocr_provider == OCRProvider.OCR_HUB
    assert reloaded_opts.ocr_hub_url == "https://ocr.example.com:8443"
    assert reloaded_opts.ocr_hub_key == "hub-secret-123"
    assert reloaded_opts.ocr_hub_model == "accurate"

    # Switching to OFFICIAL / AUTO preserves user's saved custom ocr_hub_url & ocr_hub_key
    reloaded_opts.ocr_provider = OCRProvider.OFFICIAL
    reloaded.update_from_options(reloaded_opts)
    mgr.save(reloaded)
    official_reloaded = ConfigManager(cfg_file).load()
    assert official_reloaded.ocr_provider == OCRProvider.OFFICIAL
    assert official_reloaded.ocr_hub_url == "https://ocr.example.com:8443"
    assert official_reloaded.ocr_hub_key == "hub-secret-123"

    # Legacy config.json missing V1.3 fields or using "winrt" / "custom"
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    raw["ocr_provider"] = "custom"
    cfg_file.write_text(json.dumps(raw), encoding="utf-8")
    assert ConfigManager(cfg_file).load().ocr_provider == OCRProvider.OCR_HUB

    raw["ocr_provider"] = "winrt"
    raw["ocr_hub_model"] = "bogus"
    cfg_file.write_text(json.dumps(raw), encoding="utf-8")
    winrt_cfg = ConfigManager(cfg_file).load()
    assert winrt_cfg.ocr_provider == OCRProvider.LOCAL
    assert winrt_cfg.ocr_hub_model == "fast"

    for k in ("ocr_provider", "ocr_hub_url", "ocr_hub_key", "ocr_hub_model"):
        raw.pop(k, None)
    cfg_file.write_text(json.dumps(raw), encoding="utf-8")
    missing_cfg = ConfigManager(cfg_file).load()
    assert missing_cfg.ocr_provider == OCRProvider.AUTO
    assert missing_cfg.ocr_hub_url == ""
    assert missing_cfg.ocr_hub_key == ""
    assert missing_cfg.ocr_hub_model == "fast"


def test_v132_custom_ocr_url_empty_default_official_sanitization_and_legacy_migration(
    tmp_path: Path,
) -> None:
    """Verify v1.3.2 empty default custom URL, 43.155.231.14 sanitization, and legacy 127.0.0.1:18620 migration."""
    assert ConvertOptions().ocr_hub_url == ""
    assert AppConfig().ocr_hub_url == ""

    # 1. Official server host (43.155.231.14) must NEVER enter ConvertOptions or AppConfig or disk
    official_variants = (
        "43.155.231.14",
        "43.155.231.14:18620",
        "http://43.155.231.14:18620",
        "https://43.155.231.14:18620/v1/ocr",
        "ocrhub://43.155.231.14:18620/",
        "  http://43.155.231.14:18620  ",
    )
    for raw_off in official_variants:
        opts = ConvertOptions(ocr_provider=OCRProvider.OCR_HUB, ocr_hub_url=raw_off)
        assert opts.ocr_hub_url == ""
        assert opts.to_dict()["ocr_hub_url"] == ""
        assert ConvertOptions.from_dict({"ocr_provider": "ocr_hub", "ocr_hub_url": raw_off}).ocr_hub_url == ""

        cfg = AppConfig(ocr_provider=OCRProvider.OCR_HUB, ocr_hub_url=raw_off)
        assert cfg.ocr_hub_url == ""
        assert cfg.to_dict()["ocr_hub_url"] == ""
        assert AppConfig.from_dict({"ocr_provider": "ocr_hub", "ocr_hub_url": raw_off}).ocr_hub_url == ""

        cfg_mut = AppConfig()
        cfg_mut.ocr_hub_url = raw_off
        assert cfg_mut.ocr_hub_url == ""

    cfg_path = tmp_path / "sanitized_config.json"
    mgr = ConfigManager(cfg_path)
    mgr.update(ocr_provider="ocr_hub", ocr_hub_url="http://43.155.231.14:18620")
    disk_text = cfg_path.read_text(encoding="utf-8")
    assert "43.155.231.14" not in disk_text
    assert ConfigManager(cfg_path).load().ocr_hub_url == ""

    # 2. Legacy v1.3.0/v1.3.1 default ("127.0.0.1:18620" / "http://127.0.0.1:18620") migrated to ""
    #    whenever ocr_provider != OCRProvider.OCR_HUB
    for prov in ("auto", "official", "local", "winrt", None):
        for legacy_url in ("127.0.0.1:18620", "http://127.0.0.1:18620", "http://127.0.0.1:18620/"):
            payload: dict[str, object] = {"ocr_hub_url": legacy_url}
            if prov is not None:
                payload["ocr_provider"] = prov
            migrated = AppConfig.from_dict(payload)
            assert migrated.ocr_hub_url == "", f"Failed to clear {legacy_url!r} for provider={prov!r}"

    # 3. If user was ALREADY actively using custom mode ("ocr_hub" / "custom"), preserve their local 127.0.0.1:18620
    kept_hub = AppConfig.from_dict({"ocr_provider": "ocr_hub", "ocr_hub_url": "127.0.0.1:18620"})
    assert kept_hub.ocr_provider == OCRProvider.OCR_HUB
    assert kept_hub.ocr_hub_url == "127.0.0.1:18620"

    kept_custom_alias = AppConfig.from_dict(
        {"ocr_provider": "custom", "ocr_hub_url": "http://127.0.0.1:18620/"}
    )
    assert kept_custom_alias.ocr_provider == OCRProvider.OCR_HUB
    assert kept_custom_alias.ocr_hub_url == "http://127.0.0.1:18620/"

    # 4. Non-default custom LAN/HTTPS URL is preserved even when ocr_provider != OCR_HUB
    kept_lan = AppConfig.from_dict({"ocr_provider": "auto", "ocr_hub_url": "192.168.1.50:18620"})
    assert kept_lan.ocr_provider == OCRProvider.AUTO
    assert kept_lan.ocr_hub_url == "192.168.1.50:18620"


def test_v130_cli_ocr_engine_and_hub_flags(tmp_path: Path) -> None:
    """Verify CLI --ocr-engine (auto/official/ocr_hub/custom/local) and --ocr-hub-* flags."""
    from inkflow_pdf.cli import _build_parser

    captured: list[ConvertOptions] = []

    class _DummyHubWM:
        def convert(
            self,
            task_id: str,
            pdf_path: Path,
            output_path: Path,
            options: ConvertOptions,
            **kwargs: object,
        ) -> ConvertReport:
            captured.append(options)
            return ConvertReport(
                task_id=task_id,
                source_path=str(pdf_path),
                output_path=str(output_path),
                status=QueueItemStatus.DONE,
                error_code=ErrorCode.OK,
                mode=options.mode,
                preset=options.preset,
                ocr_mode=options.ocr_mode,
                total_pages=1,
                converted_pages=1,
            )

        def shutdown(self) -> None:
            pass

        def cancel_all(self) -> None:
            pass

    pdf = tmp_path / "hub_cli.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")

    code = run_cli(
        [
            "convert",
            str(pdf),
            "--ocr-engine",
            "ocr_hub",
            "--ocr-hub-url",
            "10.0.0.8:18620",
            "--ocr-hub-key",
            "cli-key-99",
            "--ocr-hub-model",
            "fast",
            "--quiet",
        ],
        worker_manager=_DummyHubWM(),  # type: ignore[arg-type]
    )
    assert code == EXIT_OK
    assert len(captured) == 1
    assert captured[0].ocr_provider == OCRProvider.OCR_HUB
    assert captured[0].ocr_hub_url == "10.0.0.8:18620"
    assert captured[0].ocr_hub_key == "cli-key-99"
    assert captured[0].ocr_hub_model == "fast"

    # Explicit --ocr-hub-url without --ocr-engine automatically promotes ocr_provider to OCR_HUB
    code_url_only = run_cli(
        ["convert", str(pdf), "--ocr-hub-url", "127.0.0.1:19000", "--quiet"],
        worker_manager=_DummyHubWM(),  # type: ignore[arg-type]
    )
    assert code_url_only == EXIT_OK
    assert captured[1].ocr_provider == OCRProvider.OCR_HUB
    assert captured[1].ocr_hub_url == "127.0.0.1:19000"

    # Explicit --ocr-engine auto alongside --ocr-hub-url preserves AUTO
    code_explicit_auto = run_cli(
        [
            "convert",
            str(pdf),
            "--ocr-engine",
            "auto",
            "--ocr-hub-url",
            "127.0.0.1:19000",
            "--quiet",
        ],
        worker_manager=_DummyHubWM(),  # type: ignore[arg-type]
    )
    assert code_explicit_auto == EXIT_OK
    assert captured[2].ocr_provider == OCRProvider.AUTO

    # --ocr-engine official and --ocr-engine custom
    assert (
        run_cli(
            ["convert", str(pdf), "--ocr-engine", "official", "--quiet"],
            worker_manager=_DummyHubWM(),  # type: ignore[arg-type]
        )
        == EXIT_OK
    )
    assert captured[3].ocr_provider == OCRProvider.OFFICIAL

    assert (
        run_cli(
            [
                "convert",
                str(pdf),
                "--ocr-engine",
                "custom",
                "--ocr-hub-url",
                "10.0.0.9:18620",
                "--quiet",
            ],
            worker_manager=_DummyHubWM(),  # type: ignore[arg-type]
        )
        == EXIT_OK
    )
    assert captured[4].ocr_provider == OCRProvider.OCR_HUB
    assert captured[4].ocr_hub_url == "10.0.0.9:18620"

    # Invalid enum choices exit with code 2
    assert run_cli(["convert", str(pdf), "--ocr-engine", "bad_engine"]) == EXIT_BAD_ARGS
    assert run_cli(["convert", str(pdf), "--ocr-hub-model", "bad_model"]) == EXIT_BAD_ARGS

    # Minimalist CLI help check (never exposes official IP or verbose disclaimers)
    parser = _build_parser()
    help_top = parser.format_help()
    assert "绝不落盘" not in help_top
    assert "43.155.231.14" not in help_top


def test_v130_rthook_stub_crypto_pdfplumber_table_extract() -> None:
    """Verify packaging/rthook_stub_crypto.py allows pdfplumber table extraction
    in a clean subprocess where cryptography/cffi are completely blocked."""
    repo_root = Path(__file__).resolve().parents[2]
    rthook_path = repo_root / "packaging" / "rthook_stub_crypto.py"
    assert rthook_path.is_file()

    script = textwrap.dedent(
        f"""
        import importlib.abc
        import io
        import runpy
        import sys

        class _CryptoBlocker(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path, target=None):
                if fullname in ("cryptography", "cffi", "_cffi_backend") or fullname.startswith(
                    ("cryptography.", "cffi.")
                ):
                    raise ImportError(f"Blocked {{fullname}}")
                return None

        sys.meta_path.insert(0, _CryptoBlocker())
        runpy.run_path({str(rthook_path)!r}, run_name="__main__")

        import pymupdf
        import pdfplumber

        doc = pymupdf.open()
        page = doc.new_page(width=400, height=300)
        # Draw a 2x2 grid table
        for x in (50, 180, 310):
            page.draw_line((x, 60), (x, 140))
        for y in (60, 100, 140):
            page.draw_line((50, y), (310, y))
        page.insert_text((65, 85), "HeaderA", fontsize=11)
        page.insert_text((195, 85), "HeaderB", fontsize=11)
        page.insert_text((65, 125), "Val1", fontsize=11)
        page.insert_text((195, 125), "Val2", fontsize=11)
        pdf_bytes = doc.tobytes()
        doc.close()

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            tables = pdf.pages[0].extract_tables()
            assert len(tables) == 1, f"Expected 1 table, got {{tables}}"
            assert tables[0][0] == ["HeaderA", "HeaderB"]
            assert tables[0][1] == ["Val1", "Val2"]
        assert "_cffi_backend" not in sys.modules
        print("CRYPTO_STUB_TABLE_OK")
        """
    )

    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "CRYPTO_STUB_TABLE_OK" in proc.stdout


def test_v150_recognition_zones_ipc_roundtrip_and_contracts() -> None:
    """Verify ZoneRect clamping/transforms, RecognitionZones & ConvertOptions IPC roundtrip."""
    # ZoneRect clamping, min span enforcement, 4-decimal rounding
    clamped = ZoneRect(-0.5, 0.999, 0.01, 1.4)
    assert clamped.x0 == 0.0
    assert clamped.x1 == 0.05
    assert clamped.y0 == 0.985
    assert clamped.y1 == 1.0

    precise = ZoneRect(0.081234, 0.10555, 0.959876, 0.89444)
    assert precise == ZoneRect(0.0812, 0.1056, 0.9599, 0.8944)
    mirrored = precise.mirrored_x()
    assert mirrored == ZoneRect(0.0401, 0.1056, 0.9188, 0.8944)
    assert mirrored.mirrored_x() == precise

    assert precise.to_pt_bbox(500.0, 1000.0) == pytest.approx((40.6, 105.6, 479.95, 894.4))
    px_box = precise.to_px_bbox(1000, 2000)
    assert px_box == (81, 211, 960, 1789)
    assert ZoneRect.from_dict(precise.to_dict()) == precise

    zones = RecognitionZones(
        enabled=True,
        body=ZoneRect(0.08, 0.11, 0.94, 0.89),
        header_policy=ZoneExtractPolicy.SEPARATE,
        header=ZoneRect(0.08, 0.03, 0.94, 0.08),
        footer_policy=ZoneExtractPolicy.IGNORE,
        footer=None,
        mirror_even_pages=True,
        anchor_page_parity=1,
    )
    assert RecognitionZones.from_dict(zones.to_dict()) == zones

    # ConvertOptions with zones=None stays None
    opts_none = ConvertOptions(zones=None)
    assert opts_none.to_dict()["zones"] is None
    assert ConvertOptions.from_dict(opts_none.to_dict()).zones is None

    # ConvertOptions with zones=RecognitionZones roundtrips cleanly through IPC wire
    opts_with_zones = ConvertOptions(
        mode=ConvertMode.FLOWING,
        ocr_mode=OCRMode.FORCE,
        zones=zones,
    )
    opts_rt = ConvertOptions.from_dict(opts_with_zones.to_dict())
    assert opts_rt == opts_with_zones
    assert isinstance(opts_rt.zones, RecognitionZones)
    assert opts_rt.zones == zones

    req = make_convert_request(
        task_id="t-zones",
        pdf_path=r"C:\docs\book_scan.pdf",
        output_path=r"C:\docs\book_scan.docx",
        options=opts_with_zones,
    )
    decoded = decode_line(encode_message(req))
    assert decoded is not None
    decoded_opts = ConvertOptions.from_dict(decoded.payload["options"])
    assert decoded_opts == opts_with_zones
    assert decoded_opts.zones == zones
    assert decoded_opts.zones is not None
    assert decoded_opts.zones.header_policy == ZoneExtractPolicy.SEPARATE

    # IR backward-compatible extensions
    from inkflow_pdf.engine.ir import HeaderFooterSpec, PageGeometry, PageIR

    hf = HeaderFooterSpec()
    assert hf.odd_even_different is False
    assert hf.different_first_page is False
    assert hf.page_num_start is None
    assert hf.has_header_rule is False
    assert hf.even_header_left == ""
    page_ir = PageIR(page_index=0, geometry=PageGeometry(page_index=0))
    assert page_ir.has_page_header is True

    # UI contract extensions
    from inkflow_pdf.ui.contracts import (
        ICON_NAMES,
        PREVIEW_KIND_MAX_EDGE,
        PREVIEW_MAX_EDGE_SILHOUETTE,
        PreviewKind,
        QueueItemState,
    )

    assert ICON_NAMES[-1] == "crop"
    assert PreviewKind.SILHOUETTE.value == "silhouette"
    assert PREVIEW_MAX_EDGE_SILHOUETTE == 800
    assert PREVIEW_KIND_MAX_EDGE[PreviewKind.SILHOUETTE] == 800

    global_opts = ConvertOptions()
    item_disabled = QueueItemState(
        item_id="i-off",
        file_path="C:/a.pdf",
        zones=RecognitionZones(enabled=False),
    )
    spec_off = item_disabled.to_task_spec(global_opts)
    assert spec_off.options is not None
    assert spec_off.options.zones is None

    item_enabled = QueueItemState(
        item_id="i-on",
        file_path="C:/b.pdf",
        zones=zones,
    )
    spec_on = item_enabled.to_task_spec(global_opts)
    assert spec_on.options is not None
    assert spec_on.options.zones == zones
    assert spec_on.options.zones is not zones
    assert global_opts.zones is None


# ===========================================================================
# 13. V1.6 macOS System Base, Portable Guards, Lockfile, Office Locks & IPC
# ===========================================================================


def test_v160_darwin_app_data_dir_and_app_portable_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify macOS Application Support dir, .app portable base dir, and restricted path guards."""
    from inkflow_pdf.core import fs_utils

    monkeypatch.delenv("EDITOOL_DATA_DIR", raising=False)
    monkeypatch.delenv("INKFLOW_DATA_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")

    fake_home = tmp_path / "mac_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Non-portable -> ~/Library/Application Support/EdiTool
    monkeypatch.setattr(fs_utils, "is_portable_mode", lambda: False)
    app_data = fs_utils.get_app_data_dir()
    assert app_data == fake_home / "Library" / "Application Support" / "EdiTool"
    assert app_data.is_dir()

    # Frozen .app bundle -> get_exe_dir() keeps MacOS dir, get_portable_base_dir() returns .app sibling
    bundle_parent = tmp_path / "PortableApps"
    bin_path = bundle_parent / "EdiTool.app" / "Contents" / "MacOS" / "EdiTool"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(bin_path))
    assert fs_utils.get_exe_dir() == bin_path.parent.resolve()
    assert fs_utils.get_portable_base_dir() == bundle_parent.resolve()
    assert fs_utils.can_enable_portable_mode() is True

    # Restricted macOS locations must return False
    for bad_dir in (
        Path("/private/var/folders/xx/AppTranslocation/1234/d"),
        Path("/Volumes/EdiTool"),
        Path("/Applications"),
        fake_home / "Applications",
    ):
        monkeypatch.setattr(fs_utils, "get_portable_base_dir", lambda d=bad_dir: d)
        assert fs_utils.can_enable_portable_mode() is False, f"Should reject {bad_dir}"


def test_v160_single_instance_lock_custom_name_hash_and_non_inheritable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify non-win32 SingleInstanceLock maps custom names to hashed lockfiles & sets cloexec."""
    import hashlib
    from inkflow_pdf.core import fs_utils

    monkeypatch.setenv("EDITOOL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")

    # Inject a lightweight fcntl stub on Windows so POSIX lock path can be exercised directly
    if "fcntl" not in sys.modules:
        import types

        locked_fds: set[int] = set()
        fake_fcntl = types.ModuleType("fcntl")
        fake_fcntl.LOCK_EX = 2  # type: ignore[attr-defined]
        fake_fcntl.LOCK_NB = 4  # type: ignore[attr-defined]
        fake_fcntl.LOCK_UN = 8  # type: ignore[attr-defined]

        def _flock(fd: int, op: int) -> None:
            if op & 8:
                locked_fds.discard(fd)
                return
            if fd in locked_fds:
                raise OSError(11, "locked")
            locked_fds.add(fd)

        fake_fcntl.flock = _flock  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)

    default_lock = SingleInstanceLock()
    assert default_lock._resolve_lock_file_path() == tmp_path / "instance.lock"

    custom_a = SingleInstanceLock(name="EdiTool_Custom_A")
    custom_b = SingleInstanceLock(name="EdiTool_Custom_B")
    expected_a = (
        tmp_path
        / f"instance_{hashlib.sha1(b'EdiTool_Custom_A').hexdigest()[:12]}.lock"
    )
    assert custom_a._resolve_lock_file_path() == expected_a
    assert custom_a._resolve_lock_file_path() != custom_b._resolve_lock_file_path()

    assert custom_a.acquire() is True
    assert custom_b.acquire() is True  # distinct names do not collide
    assert custom_a._file_fh is not None
    assert os.get_inheritable(custom_a._file_fh.fileno()) is False  # type: ignore[attr-defined]
    custom_a.release()
    custom_b.release()


def test_v160_macos_office_lock_detection_and_atomic_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Word/WPS ~$ lockfile rules, mtime/process checks, and atomic_replace fallback."""
    from inkflow_pdf.core import fs_utils

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(fs_utils, "_has_active_macos_office_process", lambda: False)

    # Word lockfile length variants: <=6, ==7, >=8 + WPS
    assert [p.name for p in fs_utils._macos_office_lock_candidates(tmp_path / "short.docx")] == [
        "~$short.docx"
    ]
    assert [p.name for p in fs_utils._macos_office_lock_candidates(tmp_path / "reports.docx")] == [
        "~$reports.docx",
        "~$eports.docx",
    ]
    assert [p.name for p in fs_utils._macos_office_lock_candidates(tmp_path / "annual_rep.docx")] == [
        "~$annual_rep.docx",
        "~$nual_rep.docx",
    ]

    target = tmp_path / "annual_rep.docx"
    target.write_bytes(b"existing-docx")
    word_lock = tmp_path / "~$nual_rep.docx"
    word_lock.write_bytes(b"lock")

    # Fresh lock (<3s) blocks atomic_replace even without ps process match
    tmp_out = make_temp_output_path(target)
    tmp_out.write_bytes(b"new-payload")
    renamed = atomic_replace(
        tmp_out,
        target,
        conflict_policy=ConflictPolicy.AUTO_RENAME,
        retries=2,
        base_delay=0.01,
    )
    assert renamed.name == "annual_rep (1).docx"
    assert renamed.read_bytes() == b"new-payload"

    # OVERWRITE raises FileLockedError
    tmp_out2 = make_temp_output_path(target)
    tmp_out2.write_bytes(b"new-payload-2")
    with pytest.raises(FileLockedError):
        atomic_replace(
            tmp_out2,
            target,
            conflict_policy=ConflictPolicy.OVERWRITE,
            retries=2,
            base_delay=0.01,
        )

    # Stale lock (>3s) with no active Office process does NOT block
    old_ts = time.time() - 60.0
    os.utime(word_lock, (old_ts, old_ts))
    tmp_out3 = make_temp_output_path(target)
    tmp_out3.write_bytes(b"unlocked-overwrite")
    replaced = atomic_replace(
        tmp_out3,
        target,
        conflict_policy=ConflictPolicy.OVERWRITE,
        retries=1,
        base_delay=0.01,
    )
    assert replaced == target
    assert target.read_bytes() == b"unlocked-overwrite"

    # Stale lock WITH active Office process blocks again
    monkeypatch.setattr(fs_utils, "_has_active_macos_office_process", lambda: True)
    assert fs_utils._is_macos_file_in_use(target) is True

    # proc_listpidspath external PID detection (when no Office lock file exists)
    word_lock.unlink()
    monkeypatch.setattr(fs_utils, "_has_active_macos_office_process", lambda: False)

    def _make_fake_lib(pids: list[int]) -> object:
        def _proc_listpidspath(
            ptype: int, typeinfo: int, path: bytes, flags: int, buf: object, bufsize: int
        ) -> int:
            for idx, pid_val in enumerate(pids):
                buf[idx] = pid_val  # type: ignore[index]
            return len(pids) * 4

        return types.SimpleNamespace(proc_listpidspath=_proc_listpidspath)

    import types

    monkeypatch.setattr(
        fs_utils.ctypes, "CDLL", lambda p: _make_fake_lib([os.getpid()])
    )
    assert fs_utils._is_macos_file_in_use(target) is False

    monkeypatch.setattr(
        fs_utils.ctypes, "CDLL", lambda p: _make_fake_lib([os.getpid(), os.getpid() + 100])
    )
    assert fs_utils._is_macos_file_in_use(target) is True


def test_v160_darwin_rss_nfc_temp_dir_presets_and_case_insensitive_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify macOS proc_pid_rusage RSS parsing, NFC dedup, /tmp fallback, presets, and CLI."""
    import struct
    import types
    import unicodedata
    from inkflow_pdf.core import fs_utils

    # 1. Mock darwin proc_pid_rusage + resource.getrusage
    monkeypatch.setattr(sys, "platform", "darwin")

    def _fake_proc_pid_rusage(pid: int, flavor: int, buf: object) -> int:
        assert flavor == 4
        payload = bytearray(512)
        struct.pack_into("<Q", payload, 64, 48 * 1048576)
        struct.pack_into("<Q", payload, 240, 96 * 1048576)
        for i, b in enumerate(payload):
            buf[i] = b  # type: ignore[index]
        return 0

    fake_lib = types.SimpleNamespace(proc_pid_rusage=_fake_proc_pid_rusage)
    monkeypatch.setattr(fs_utils.ctypes, "CDLL", lambda path: fake_lib)

    fake_resource = types.ModuleType("resource")
    fake_resource.RUSAGE_SELF = 0  # type: ignore[attr-defined]
    fake_resource.getrusage = lambda who: types.SimpleNamespace(ru_maxrss=110 * 1048576)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "resource", fake_resource)

    assert fs_utils.get_process_rss_mb(os.getpid()) == 48.0
    assert fs_utils.get_process_peak_rss_mb(os.getpid()) == 110.0
    assert fs_utils.get_process_peak_rss_mb(999999) == 96.0

    # 2. NFC normalization in sanitize_filename_stem & drain_ipc_inbox
    nfd_name = unicodedata.normalize("NFD", "café_测试")
    nfc_name = unicodedata.normalize("NFC", "café_测试")
    assert fs_utils.sanitize_filename_stem(nfd_name) == nfc_name

    monkeypatch.setenv("EDITOOL_DATA_DIR", str(tmp_path / "ipc_data"))
    fs_utils.enqueue_ipc_paths([f"/tmp/{nfd_name}.pdf", f"/tmp/{nfc_name}.pdf"])
    paths, should_focus = fs_utils.drain_ipc_inbox()
    assert should_focus is True
    assert len(paths) == 1

    # 3. _pick_ascii_temp_dir POSIX /tmp fallback when TEMP is non-ASCII
    monkeypatch.setattr(fs_utils.tempfile, "gettempdir", lambda: str(tmp_path / "中文目录"))
    orig_mkdir = Path.mkdir

    def _safe_tmp_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self == Path("/tmp"):
            return
        orig_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", _safe_tmp_mkdir)
    assert fs_utils._pick_ascii_temp_dir() == Path("/tmp")

    # 4. Presets neutral text (no hardcoded Windows)
    scan_spec = get_preset(PresetId.SCAN)
    assert "本地离线 OCR" in scan_spec.description_zh
    assert "Windows" not in scan_spec.description_zh

    # 5. CLI case-insensitive .PDF scan
    scan_dir = tmp_path / "scan_dir"
    scan_dir.mkdir()
    (scan_dir / "lower.pdf").write_bytes(b"%PDF-1.4\n")
    (scan_dir / "upper.PDF").write_bytes(b"%PDF-1.4\n")
    (scan_dir / "notes.txt").write_text("ignore", encoding="utf-8")
    from inkflow_pdf.cli import _expand_input_paths

    found = _expand_input_paths([str(scan_dir)])
    assert [p.name for p in found] == ["lower.pdf", "upper.PDF"]


def test_v160_posix_worker_manager_and_worker_entry_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify POSIX process-group kill, parent PID guard, kqueue watchdog, and EOF timer."""
    import io
    import signal
    import types
    from inkflow_pdf import worker_entry
    from inkflow_pdf.ipc import worker_manager as wm_mod

    # 1. WorkerManager._kill_process_tree uses os.killpg on POSIX with proc.kill() fallback
    monkeypatch.setattr(sys, "platform", "darwin")
    killed_pg: list[tuple[int, int]] = []
    fallback_killed: list[bool] = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed_pg.append((pid, sig)), raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)

    class _FakeProc:
        pid = 43210

        def kill(self) -> None:
            fallback_killed.append(True)

    wm_mod._kill_process_tree(_FakeProc())  # type: ignore[arg-type]
    assert killed_pg == [(43210, 9)]
    assert fallback_killed == []

    def _raise_killpg(pid: int, sig: int) -> None:
        raise ProcessLookupError("gone")

    monkeypatch.setattr(os, "killpg", _raise_killpg, raising=False)
    wm_mod._kill_process_tree(_FakeProc())  # type: ignore[arg-type]
    assert fallback_killed == [True]

    # 2. worker_entry._check_parent_pid_or_exit exits immediately on ppid==1 or mismatch
    exit_codes: list[int] = []
    monkeypatch.setattr(os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))

    monkeypatch.setattr(os, "getppid", lambda: 1, raising=False)
    with pytest.raises(SystemExit) as e1:
        worker_entry._check_parent_pid_or_exit()
    assert e1.value.code == 0

    monkeypatch.setattr(os, "getppid", lambda: 5000, raising=False)
    monkeypatch.setenv("EDITOOL_PARENT_PID", "9999")
    with pytest.raises(SystemExit) as e2:
        worker_entry._check_parent_pid_or_exit()
    assert e2.value.code == 0

    monkeypatch.setenv("EDITOOL_PARENT_PID", "5000")
    worker_entry._check_parent_pid_or_exit()  # matches -> does not exit
    assert exit_codes == []

    # 3. Unexpected stdin EOF triggers cancel and arms 0.8s os._exit(1) timer
    ch = worker_entry._IPCChannel(io.StringIO())
    session = worker_entry._WorkerSession(ch, io.StringIO(""))
    cancel_ev = threading.Event()
    session._active_cancel_event = cancel_ev
    armed: list[tuple[float, int]] = []
    monkeypatch.setattr(
        session,
        "_arm_hard_exit_timer",
        lambda delay_sec=0.8, exit_code=1: armed.append((delay_sec, exit_code)),  # type: ignore[return-value]
    )
    session._stdin_reader_loop()
    assert cancel_ev.is_set()
    assert armed == [(0.8, 1)]

    # Graceful SHUTDOWN does NOT arm hard exit timer
    shutdown_line = encode_message(
        IPCMessage(type=MessageType.SHUTDOWN, request_id="s1")
    )
    session2 = worker_entry._WorkerSession(ch, io.StringIO(shutdown_line))
    armed2: list[tuple[float, int]] = []
    monkeypatch.setattr(
        session2,
        "_arm_hard_exit_timer",
        lambda delay_sec=0.8, exit_code=1: armed2.append((delay_sec, exit_code)),  # type: ignore[return-value]
    )
    session2._stdin_reader_loop()
    assert armed2 == []

    # 4. Darwin kqueue parent exit watchdog triggers cancel + 0.8s hard exit timer
    kqueue_calls: list[object] = []

    class _FakeKqueue:
        def control(self, changelist: object, max_events: int, timeout: object = None) -> list[object]:
            kqueue_calls.append((changelist, max_events, timeout))
            return [object()] if changelist is None else []

        def close(self) -> None:
            kqueue_calls.append("closed")

    monkeypatch.setattr(worker_entry.select, "kqueue", _FakeKqueue, raising=False)
    monkeypatch.setattr(
        worker_entry.select,
        "kevent",
        lambda ident, filter=0, flags=0, fflags=0: ("kevent", ident, filter, flags, fflags),
        raising=False,
    )
    monkeypatch.setattr(worker_entry.select, "KQ_FILTER_PROC", -5, raising=False)
    monkeypatch.setattr(worker_entry.select, "KQ_EV_ADD", 1, raising=False)
    monkeypatch.setattr(worker_entry.select, "KQ_EV_ONESHOT", 16, raising=False)
    monkeypatch.setattr(worker_entry.select, "KQ_NOTE_EXIT", 0x80000000, raising=False)
    monkeypatch.setattr(os, "getppid", lambda: 5000, raising=False)

    session3 = worker_entry._WorkerSession(ch, io.StringIO(""))
    cancel_ev3 = threading.Event()
    session3._active_cancel_event = cancel_ev3
    armed3: list[tuple[float, int]] = []
    monkeypatch.setattr(
        session3,
        "_arm_hard_exit_timer",
        lambda delay_sec=0.8, exit_code=1: armed3.append((delay_sec, exit_code)),  # type: ignore[return-value]
    )
    session3._parent_kqueue_watcher_loop(5000)
    assert cancel_ev3.is_set()
    assert armed3 == [(0.8, 1)]
    assert "closed" in kqueue_calls







