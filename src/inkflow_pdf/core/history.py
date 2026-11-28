"""SQLite conversion history store with 500-record rolling retention.

Persists metadata under ``%LOCALAPPDATA%\\EdiTool\\history.db`` (or
``EdiTool_Data\\history.db`` when ``portable.flag`` is active; injectable for
tests). Strictly prohibits persisting passwords or document body text, and
explicitly closes SQLite connections after every transaction for zero handle leaks.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterator

from inkflow_pdf.core.fs_utils import get_app_data_dir
from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertReport,
    ErrorCode,
    HistoryRecord,
    OCRMode,
    PresetId,
    QueueItemStatus,
    utc_now_iso,
)

MAX_HISTORY_RECORDS = 500

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL DEFAULT '',
    source_path TEXT NOT NULL DEFAULT '',
    source_name TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'done',
    error_code TEXT NOT NULL DEFAULT 'OK',
    error_message TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'flowing',
    preset TEXT NOT NULL DEFAULT 'general',
    ocr_mode TEXT NOT NULL DEFAULT 'auto',
    page_range TEXT NOT NULL DEFAULT '',
    total_pages INTEGER NOT NULL DEFAULT 0,
    converted_pages INTEGER NOT NULL DEFAULT 0,
    ocr_pages INTEGER NOT NULL DEFAULT 0,
    tables_detected INTEGER NOT NULL DEFAULT 0,
    elapsed_sec REAL NOT NULL DEFAULT 0.0,
    output_size_bytes INTEGER NOT NULL DEFAULT 0,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_history_created_at ON history(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_history_status ON history(status);
CREATE INDEX IF NOT EXISTS idx_history_source_name ON history(source_name);
"""


class HistoryStore:
    """Thread-safe SQLite store for conversion history with rolling cap."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        max_records: int = MAX_HISTORY_RECORDS,
    ) -> None:
        if db_path is not None:
            self.path = Path(db_path)
        else:
            self.path = get_app_data_dir() / "history.db"
        self.max_records = max(1, int(max_records))
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """Yield a transactional SQLite connection and deterministically close it."""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock:
            with self._session() as conn:
                conn.executescript(_SCHEMA_SQL)

    def add(self, record: HistoryRecord) -> int:
        """Insert a history record and prune oldest rows beyond ``max_records``."""
        created_at = record.created_at or utc_now_iso()
        warnings_json = json.dumps(
            [str(w) for w in record.warnings], ensure_ascii=False
        )
        with self._lock:
            with self._session() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO history (
                        task_id, source_path, source_name, output_path,
                        status, error_code, error_message,
                        mode, preset, ocr_mode, page_range,
                        total_pages, converted_pages, ocr_pages, tables_detected,
                        elapsed_sec, output_size_bytes, warnings_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.task_id,
                        record.source_path,
                        record.source_name,
                        record.output_path,
                        record.status.value,
                        record.error_code.value,
                        record.error_message,
                        record.mode.value,
                        record.preset.value,
                        record.ocr_mode.value,
                        record.page_range,
                        int(record.total_pages),
                        int(record.converted_pages),
                        int(record.ocr_pages),
                        int(record.tables_detected),
                        float(record.elapsed_sec),
                        int(record.output_size_bytes),
                        warnings_json,
                        created_at,
                    ),
                )
                row_id = int(cur.lastrowid or 0)
                self._prune_conn(conn, self.max_records)
        record.id = row_id
        record.created_at = created_at
        return row_id

    def add_report(
        self, report: ConvertReport, page_range: str = ""
    ) -> int:
        """Convenience helper to persist a ``ConvertReport`` directly."""
        return self.add(HistoryRecord.from_report(report, page_range=page_range))

    def _prune_conn(self, conn: sqlite3.Connection, cap: int) -> int:
        cur = conn.execute(
            """
            DELETE FROM history
            WHERE id NOT IN (
                SELECT id FROM history ORDER BY id DESC LIMIT ?
            )
            """,
            (int(cap),),
        )
        return int(cur.rowcount or 0)

    def prune(self, max_records: int | None = None) -> int:
        cap = max(1, int(max_records if max_records is not None else self.max_records))
        with self._lock:
            with self._session() as conn:
                return self._prune_conn(conn, cap)

    def get(self, record_id: int) -> HistoryRecord | None:
        with self._lock:
            with self._session() as conn:
                row = conn.execute(
                    "SELECT * FROM history WHERE id = ?", (int(record_id),)
                ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def _build_where(
        self,
        search: str = "",
        status: QueueItemStatus | str | None = None,
        mode: ConvertMode | str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if search and search.strip():
            needle = f"%{search.strip()}%"
            clauses.append(
                "(source_name LIKE ? OR source_path LIKE ? OR output_path LIKE ? OR error_message LIKE ?)"
            )
            params.extend([needle, needle, needle, needle])

        if status is not None and str(status).strip():
            st_val = status.value if isinstance(status, QueueItemStatus) else str(status).strip().lower()
            clauses.append("status = ?")
            params.append(st_val)

        if mode is not None and str(mode).strip():
            mode_val = mode.value if isinstance(mode, ConvertMode) else str(mode).strip().lower()
            clauses.append("mode = ?")
            params.append(mode_val)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def list_records(
        self,
        search: str = "",
        status: QueueItemStatus | str | None = None,
        mode: ConvertMode | str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[HistoryRecord]:
        """Return newest-first history records with optional search & filters."""
        where, params = self._build_where(search=search, status=status, mode=mode)
        query = f"SELECT * FROM history {where} ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, int(limit)), max(0, int(offset))])

        with self._lock:
            with self._session() as conn:
                rows = conn.execute(query, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def count(
        self,
        search: str = "",
        status: QueueItemStatus | str | None = None,
        mode: ConvertMode | str | None = None,
    ) -> int:
        where, params = self._build_where(search=search, status=status, mode=mode)
        query = f"SELECT COUNT(*) AS cnt FROM history {where}"
        with self._lock:
            with self._session() as conn:
                row = conn.execute(query, params).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def delete(self, record_id: int) -> bool:
        with self._lock:
            with self._session() as conn:
                cur = conn.execute(
                    "DELETE FROM history WHERE id = ?", (int(record_id),)
                )
        return (cur.rowcount or 0) > 0

    def clear(self) -> int:
        with self._lock:
            with self._session() as conn:
                cur = conn.execute("DELETE FROM history")
        return int(cur.rowcount or 0)

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> HistoryRecord:
        try:
            warnings = json.loads(row["warnings_json"] or "[]")
            if not isinstance(warnings, list):
                warnings = []
        except (TypeError, ValueError, json.JSONDecodeError):
            warnings = []

        return HistoryRecord.from_dict(
            {
                "id": row["id"],
                "task_id": row["task_id"],
                "source_path": row["source_path"],
                "source_name": row["source_name"],
                "output_path": row["output_path"],
                "status": row["status"],
                "error_code": row["error_code"],
                "error_message": row["error_message"],
                "mode": row["mode"],
                "preset": row["preset"],
                "ocr_mode": row["ocr_mode"],
                "page_range": row["page_range"],
                "total_pages": row["total_pages"],
                "converted_pages": row["converted_pages"],
                "ocr_pages": row["ocr_pages"],
                "tables_detected": row["tables_detected"],
                "elapsed_sec": row["elapsed_sec"],
                "output_size_bytes": row["output_size_bytes"],
                "warnings": warnings,
                "created_at": row["created_at"],
            }
        )


__all__ = [
    "HistoryStore",
    "MAX_HISTORY_RECORDS",
]
