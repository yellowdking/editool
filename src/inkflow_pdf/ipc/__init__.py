"""Subprocess IPC protocol and worker lifecycle management."""

from __future__ import annotations

from inkflow_pdf.ipc.protocol import (
    IPC_PREFIX,
    IPCMessage,
    IPCProtocolError,
    MessageType,
    decode_line,
    encode_message,
    make_cancel_request,
    make_cancelled_event,
    make_convert_request,
    make_convert_result,
    make_error_event,
    make_log_event,
    make_ping_request,
    make_pong_event,
    make_preflight_request,
    make_preflight_result,
    make_progress_event,
    make_ready_event,
    make_shutdown_request,
)
from inkflow_pdf.ipc.worker_manager import WorkerManager, build_worker_command

__all__ = [
    "IPC_PREFIX",
    "IPCMessage",
    "IPCProtocolError",
    "MessageType",
    "WorkerManager",
    "build_worker_command",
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
]
