"""Line-delimited JSON IPC protocol framed with ``@@IPC@@<json>\\n``.

Designed to survive stray third-party stdout writes: any line not beginning
with ``IPC_PREFIX`` is ignored by ``decode_line()``. Uses ASCII-escaped JSON so
non-ASCII paths, CJK text, and supplementary Unicode characters (e.g. ``𠮷``,
``🚀``) traverse Windows pipes losslessly regardless of system codepage.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from inkflow_pdf import __version__
from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    ErrorCode,
    FilePreflight,
    PageAnalysis,
)

IPC_PREFIX = "@@IPC@@"


class IPCProtocolError(ValueError):
    """Raised when a framed ``@@IPC@@`` line cannot be decoded into a valid message."""


class MessageType(str, Enum):
    """All host <-> worker IPC message types."""

    # Host -> Worker
    PING = "ping"
    PREFLIGHT = "preflight"
    CONVERT = "convert"
    CANCEL = "cancel"
    SHUTDOWN = "shutdown"

    # Worker -> Host
    READY = "ready"
    PONG = "pong"
    PREFLIGHT_RESULT = "preflight_result"
    PROGRESS = "progress"
    CONVERT_RESULT = "convert_result"
    CANCELLED = "cancelled"
    ERROR = "error"
    LOG = "log"


def new_request_id() -> str:
    """Generate a compact unique request identifier."""
    return uuid.uuid4().hex[:12]


@dataclass
class IPCMessage:
    """Framed IPC envelope."""

    type: MessageType
    request_id: str = ""
    task_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type.value,
            "request_id": self.request_id,
            "task_id": self.task_id,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IPCMessage:
        raw_type = data.get("type")
        if not isinstance(raw_type, str):
            raise IPCProtocolError(f"Missing or invalid IPC message type: {raw_type!r}")
        try:
            msg_type = MessageType(raw_type)
        except ValueError as exc:
            raise IPCProtocolError(f"Unknown IPC message type: {raw_type!r}") from exc

        payload = data.get("payload")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            raise IPCProtocolError("IPC payload must be a JSON object")

        return cls(
            type=msg_type,
            request_id=str(data.get("request_id", "")),
            task_id=str(data.get("task_id", "")),
            payload=payload,
        )


def encode_message(msg: IPCMessage | Mapping[str, Any]) -> str:
    """Encode an IPCMessage (or dict) as a single ``@@IPC@@<json>\\n`` line."""
    data = msg.to_dict() if isinstance(msg, IPCMessage) else dict(msg)
    serialized = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    return f"{IPC_PREFIX}{serialized}\n"


def decode_line(line: str | bytes) -> IPCMessage | None:
    """Decode one line from the worker pipe.

    Returns ``None`` if the line does not carry the ``@@IPC@@`` prefix (e.g.
    stray third-party console noise). Raises ``IPCProtocolError`` if a prefixed
    line is malformed.
    """
    if isinstance(line, bytes):
        text = line.decode("utf-8", errors="replace")
    else:
        text = line

    stripped = text.rstrip("\r\n")
    if not stripped.startswith(IPC_PREFIX):
        return None

    json_part = stripped[len(IPC_PREFIX) :]
    try:
        parsed = json.loads(json_part)
    except json.JSONDecodeError as exc:
        raise IPCProtocolError(f"Malformed IPC JSON payload: {exc}") from exc

    if not isinstance(parsed, dict):
        raise IPCProtocolError("IPC JSON body must be an object")

    return IPCMessage.from_dict(parsed)


# ---------------------------------------------------------------------------
# Typed Host -> Worker message builders
# ---------------------------------------------------------------------------


def make_ping_request(request_id: str | None = None) -> IPCMessage:
    return IPCMessage(
        type=MessageType.PING,
        request_id=request_id or new_request_id(),
        payload={},
    )


def make_preflight_request(
    pdf_path: str,
    password: str = "",
    full_scan: bool = False,
    request_id: str | None = None,
    task_id: str = "",
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.PREFLIGHT,
        request_id=request_id or new_request_id(),
        task_id=task_id,
        payload={
            "pdf_path": pdf_path,
            "password": password,
            "full_scan": bool(full_scan),
        },
    )


def make_convert_request(
    task_id: str,
    pdf_path: str,
    output_path: str,
    options: ConvertOptions,
    password: str = "",
    page_analyses: list[PageAnalysis] | None = None,
    request_id: str | None = None,
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.CONVERT,
        request_id=request_id or new_request_id(),
        task_id=task_id,
        payload={
            "pdf_path": pdf_path,
            "output_path": output_path,
            "options": options.to_dict(),
            "password": password,
            "page_analyses": (
                [p.to_dict() for p in page_analyses]
                if page_analyses is not None
                else None
            ),
        },
    )


def make_cancel_request(
    task_id: str = "", request_id: str | None = None
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.CANCEL,
        request_id=request_id or new_request_id(),
        task_id=task_id,
        payload={},
    )


def make_shutdown_request(request_id: str | None = None) -> IPCMessage:
    return IPCMessage(
        type=MessageType.SHUTDOWN,
        request_id=request_id or new_request_id(),
        payload={},
    )


# ---------------------------------------------------------------------------
# Typed Worker -> Host message builders
# ---------------------------------------------------------------------------


def make_ready_event(pid: int, rss_mb: float = 0.0, version: str = __version__) -> IPCMessage:
    return IPCMessage(
        type=MessageType.READY,
        payload={
            "pid": int(pid),
            "rss_mb": float(rss_mb),
            "version": version,
        },
    )


def make_pong_event(request_id: str, rss_mb: float = 0.0) -> IPCMessage:
    return IPCMessage(
        type=MessageType.PONG,
        request_id=request_id,
        payload={"rss_mb": float(rss_mb)},
    )


def make_preflight_result(
    request_id: str,
    preflight: FilePreflight,
    task_id: str = "",
    rss_mb: float = 0.0,
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.PREFLIGHT_RESULT,
        request_id=request_id,
        task_id=task_id,
        payload={
            "preflight": preflight.to_dict(),
            "rss_mb": float(rss_mb),
        },
    )


def make_progress_event(
    request_id: str,
    progress: ConvertProgress,
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.PROGRESS,
        request_id=request_id,
        task_id=progress.task_id,
        payload={"progress": progress.to_dict()},
    )


def make_convert_result(
    request_id: str,
    report: ConvertReport,
    rss_mb: float = 0.0,
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.CONVERT_RESULT,
        request_id=request_id,
        task_id=report.task_id,
        payload={
            "report": report.to_dict(),
            "rss_mb": float(rss_mb),
        },
    )


def make_cancelled_event(
    request_id: str,
    task_id: str = "",
    rss_mb: float = 0.0,
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.CANCELLED,
        request_id=request_id,
        task_id=task_id,
        payload={"rss_mb": float(rss_mb)},
    )


def make_error_event(
    request_id: str,
    error_code: ErrorCode,
    message: str,
    task_id: str = "",
    details: str = "",
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.ERROR,
        request_id=request_id,
        task_id=task_id,
        payload={
            "error_code": error_code.value,
            "message": message,
            "details": details,
        },
    )


def make_log_event(
    level: str,
    message: str,
    request_id: str = "",
    task_id: str = "",
) -> IPCMessage:
    return IPCMessage(
        type=MessageType.LOG,
        request_id=request_id,
        task_id=task_id,
        payload={"level": level, "message": message},
    )


__all__ = [
    "IPC_PREFIX",
    "IPCMessage",
    "IPCProtocolError",
    "MessageType",
    "decode_line",
    "encode_message",
    "make_cancel_request",
    "make_cancelled_event",
    "make_convert_request",
    "make_convert_result",
    "make_error_event",
    "make_log_event",
    "make_ping_request",
    "make_pong_event",
    "make_preflight_request",
    "make_preflight_result",
    "make_progress_event",
    "make_ready_event",
    "make_shutdown_request",
    "new_request_id",
]
