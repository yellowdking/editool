"""Pure-stdlib OCR Hub (`OHP-v1`) client, backend, probe, and auto-fallback router.

Key guarantees:
- Zero third-party runtime dependencies beyond ``PIL.Image`` (uses ``http.client``,
  ``ssl``, ``hmac``, ``hashlib``, ``secrets``, ``ipaddress``, ``socket``, ``urllib.parse``).
- Persistent thread-safe HTTP/1.1 Keep-Alive connection via ``http.client`` (naturally
  bypasses system/Clash HTTP proxies for localhost/LAN/VPS endpoints, separates
  ``connect_timeout`` and ``read_timeout``, and reconnects once on stale socket drop).
- Full built-in ``OHP-v1`` zero-key two-stage handshake (``POST /v1/handshake``,
  automatic ``409`` clock-skew calibration, 60s early ticket refresh, ``401`` single
  re-handshake retry) plus optional ``api_key`` HMAC-SHA256 request signing.
- Remote ``HTTP 429`` token-bucket rate-limit backoff retry (``1.2s -> 2.0s -> 2.2s ->
  2.5s -> 3.0s`` with cooperative cancellation awareness; skips retry on IP ban ``"请求受限"``).
- ``AutoFallbackOCRBackend`` + ``resolve_ocr_backend`` with 15s offline negative TTL
  cache and ``<0.5s`` local probe so offline desktops and CI incur zero regression.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import ssl
import sys
import threading
import time
from typing import Any, Callable, Iterator, Sequence
import urllib.parse

from PIL import Image

from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces

from . import get_default_ocr_backend
from .base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    NullOCRBackend,
    OCRBackend,
    OCRHubProbeResult,
    OCRLine,
    OCRPageResult,
    OCRWord,
    PixelBBox,
    _to_pil_image,
)

logger = logging.getLogger(__name__)

DEFAULT_OCR_HUB_PORT = 18620
DEFAULT_OCR_HUB_URL = ""
_LOCAL_OCR_HUB_URL = f"127.0.0.1:{DEFAULT_OCR_HUB_PORT}"
OFFICIAL_OCR_HUB_URL = "43.155.231.14:18620"
_OFFICIAL_OCR_HUB_HOST = "43.155.231.14"
OHP_VERSION = "OHP-v1"
OHP_PROTOCOL_KEY = b"ocr-hub-protocol-v1:9f4c2e7a1b8d3065e4a9c7d2f1803b56"
CLIENT_NAME = "ocr-hub-sdk/1"

_TICKET_REFRESH_MARGIN_S = 60.0
_OFFLINE_NEGATIVE_TTL_S = 15.0
_DEFAULT_429_BACKOFF: tuple[float, ...] = (1.2, 2.0, 2.2, 2.5, 3.0)
_BATCH_MAX_SIZE = 16
_ULTRA_LONG_ASPECT_RATIO = 2.8
_ULTRA_LONG_SHORT_SIDE_MAX = 1800
_ULTRA_LONG_LONG_SIDE_MAX = 12000
_RESCUE_CONF_MIN = 0.42
_RESCUE_CONF_MAX = 0.76
_RESCUE_MIN_TEXT_LEN = 2
_RESCUE_MIN_BOX_H = 8.0
_RESCUE_MAX_BOX_H = 180.0
_RESCUE_MAX_LINES = 12
_RESCUE_PAD_PX = 4
_RESCUE_CONF_GAIN = 0.02

_STRIP_PATH_SUFFIXES: tuple[str, ...] = (
    "/v1/ocr/batch",
    "/v1/chat/completions",
    "/v1/handshake",
    "/v1/models",
    "/v1/health",
    "/v1/ocr",
    "/healthz",
    "/health",
    "/v1",
)

_NEGATIVE_CACHE_LOCK = threading.Lock()
_NEGATIVE_PROBE_CACHE: dict[tuple[str, str], float] = {}


def clear_ocr_hub_probe_cache() -> None:
    """Clear the process-wide 15s offline negative probe cache."""
    with _NEGATIVE_CACHE_LOCK:
        _NEGATIVE_PROBE_CACHE.clear()


def _is_negatively_cached(cache_key: tuple[str, str]) -> bool:
    now_m = time.monotonic()
    with _NEGATIVE_CACHE_LOCK:
        ts = _NEGATIVE_PROBE_CACHE.get(cache_key)
        if ts is None:
            return False
        if (now_m - ts) < _OFFLINE_NEGATIVE_TTL_S:
            return True
        _NEGATIVE_PROBE_CACHE.pop(cache_key, None)
        return False


def _mark_negative_cache(cache_key: tuple[str, str]) -> None:
    with _NEGATIVE_CACHE_LOCK:
        _NEGATIVE_PROBE_CACHE[cache_key] = time.monotonic()


def _clear_negative_cache_key(cache_key: tuple[str, str]) -> None:
    with _NEGATIVE_CACHE_LOCK:
        _NEGATIVE_PROBE_CACHE.pop(cache_key, None)


class _OCRHubTransportError(RuntimeError):
    """Internal categorized OCR Hub error carrying a concise UI-safe short message."""

    def __init__(
        self,
        short_message: str,
        *,
        status_code: int = 0,
        detail: str = "",
        kind: str = "error",
    ) -> None:
        super().__init__(detail or short_message)
        self.short_message = short_message
        self.status_code = int(status_code)
        self.detail = detail
        self.kind = kind


@dataclass(slots=True)
class _TicketState:
    ticket: str
    session_key: str
    expires_at_mono: float
    clock_offset_s: float


def compute_handshake_proof(
    ts: int | str,
    client_nonce: str,
    client_name: str = CLIENT_NAME,
) -> str:
    """Compute Stage-1 ``OHP-v1`` handshake proof (``X-OCR-Proof``)."""
    msg = f"{OHP_VERSION}|handshake|{int(ts)}|{client_nonce}|{client_name}"
    return hmac.new(OHP_PROTOCOL_KEY, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def derive_session_key(client_nonce: str, server_nonce: str) -> str:
    """Derive Stage-2 ``OHP-v1`` session HMAC key from ``(client_nonce, server_nonce)``."""
    msg = f"{OHP_VERSION}|session|{client_nonce}|{server_nonce}"
    return hmac.new(OHP_PROTOCOL_KEY, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def sign_request_headers(
    secret_key: str,
    method: str,
    path_with_query: str,
    body: bytes,
    *,
    ticket: str = "",
    timestamp: int | None = None,
) -> dict[str, str]:
    """Compute ``OHP-v1`` / ``api_key`` HMAC-SHA256 request headers with fresh nonce."""
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    nonce = secrets.token_hex(12)
    norm_path = path_with_query if path_with_query.startswith("/") else f"/{path_with_query}"
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{ts}\n{nonce}\n{method.upper()}\n{norm_path}\n{body_hash}"
    sig = hmac.new(
        secret_key.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    hdrs: dict[str, str] = {
        "X-OCR-Timestamp": ts,
        "X-OCR-Nonce": nonce,
        "X-OCR-Signature": sig,
    }
    if ticket:
        hdrs["X-OCR-Ticket"] = ticket
    return hdrs


def parse_ocr_hub_endpoint(
    raw_url: str,
    default_port: int = DEFAULT_OCR_HUB_PORT,
) -> tuple[str, str, int, str, str]:
    """Normalize endpoint into ``(scheme, host, port, base_path, base_url)``.

    Supports bare ``host``, ``host:port``, ``[::1]:18620``, ``http(s)://...``, and
    ``ocrhub(s)://...``. Defaults to port ``18620`` (``443`` for ``https`` without port),
    strips accidental ``/v1/ocr`` / ``/v1/models`` / ``/health`` suffixes, and maps
    ``"localhost"`` on HTTP to ``"127.0.0.1"`` to avoid Windows IPv6 ``::1`` 1s SYN delay.
    """
    raw = (raw_url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("地址无效")

    try:
        def_port = int(default_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("地址无效") from exc
    if not (1 <= def_port <= 65535):
        raise ValueError("地址无效")

    lower = raw.lower()
    if lower.startswith("ocrhub://"):
        rest = raw[len("ocrhub://") :]
        if not rest:
            raise ValueError("地址无效")
        norm = f"http://{rest}"
    elif lower.startswith("ocrhubs://"):
        rest = raw[len("ocrhubs://") :]
        if not rest:
            raise ValueError("地址无效")
        norm = f"https://{rest}"
    elif "://" not in raw:
        try:
            ip6 = ipaddress.IPv6Address(raw)
            norm = f"http://[{ip6}]"
        except ValueError:
            norm = f"http://{raw}"
    else:
        norm = raw

    split = urllib.parse.urlsplit(norm)
    eff_scheme = split.scheme.lower()
    if eff_scheme not in ("http", "https") or not split.hostname:
        raise ValueError("地址无效")

    host_clean = split.hostname.strip()
    if not host_clean or ".." in host_clean:
        raise ValueError("地址无效")

    try:
        raw_port = split.port
    except ValueError as exc:
        raise ValueError("地址无效") from exc

    eff_port = int(raw_port) if raw_port is not None else (443 if eff_scheme == "https" else def_port)
    if not (1 <= eff_port <= 65535):
        raise ValueError("地址无效")

    # Prefer IPv4 127.0.0.1 for "localhost" to avoid Windows dual-stack ::1 1s SYN delay
    if host_clean.lower() == "localhost" and eff_scheme == "http":
        host_clean = "127.0.0.1"

    path = re.sub(r"/+", "/", split.path or "").rstrip("/")
    for _ in range(2):
        matched = False
        lower_path = path.lower()
        for suffix in _STRIP_PATH_SUFFIXES:
            if lower_path.endswith(suffix):
                path = path[: len(path) - len(suffix)].rstrip("/")
                matched = True
                break
        if not matched:
            break
    base_path = path

    netloc_host = f"[{host_clean}]" if ":" in host_clean else host_clean
    if eff_scheme == "https" and eff_port == 443 and raw_port is None:
        netloc = netloc_host
    else:
        netloc = f"{netloc_host}:{eff_port}"
    base_url = f"{eff_scheme}://{netloc}{base_path}"
    return (eff_scheme, host_clean, eff_port, base_path, base_url)


class _DirectHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 connection preferring IPv4 ``127.0.0.1`` when host is ``localhost``."""

    def connect(self) -> None:
        target_host = "127.0.0.1" if self.host.lower() == "localhost" else self.host
        self.sock = socket.create_connection(
            (target_host, self.port),
            self.timeout,
            self.source_address,
        )
        with contextlib.suppress(OSError):
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class _DirectHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS/1.1 connection preserving SNI ``self.host`` while connecting IPv4 on ``localhost``."""

    def connect(self) -> None:
        target_host = "127.0.0.1" if self.host.lower() == "localhost" else self.host
        raw_sock = socket.create_connection(
            (target_host, self.port),
            self.timeout,
            self.source_address,
        )
        with contextlib.suppress(OSError):
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


def _build_https_ssl_context() -> ssl.SSLContext:
    """Create default HTTPS SSLContext with macOS ``/etc/ssl/cert.pem`` fallback."""
    ctx = ssl.create_default_context()
    if sys.platform == "darwin":
        verify_paths = ssl.get_default_verify_paths()
        cafile = getattr(verify_paths, "cafile", None)
        if (not cafile or not os.path.exists(cafile)) and os.path.exists("/etc/ssl/cert.pem"):
            ctx.load_verify_locations(cafile="/etc/ssl/cert.pem")
    return ctx


class _KeepAliveTransport:
    """Thread-safe HTTP/1.1 Keep-Alive connection wrapper with split connect/read timeouts."""

    def __init__(self, scheme: str, host: str, port: int) -> None:
        self.scheme = scheme
        self.host = host
        self.port = int(port)
        self._lock = threading.RLock()
        self._conn: http.client.HTTPConnection | None = None
        self._ssl_ctx: ssl.SSLContext | None = (
            _build_https_ssl_context() if scheme == "https" else None
        )

    def _new_conn(self, connect_timeout: float) -> http.client.HTTPConnection:
        cto = max(0.1, float(connect_timeout))
        if self.scheme == "https":
            assert self._ssl_ctx is not None
            return _DirectHTTPSConnection(
                self.host,
                self.port,
                timeout=cto,
                context=self._ssl_ctx,
            )
        return _DirectHTTPConnection(self.host, self.port, timeout=cto)

    def _close_unlocked(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def request(
        self,
        method: str,
        wire_path: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        connect_timeout: float = 4.0,
        read_timeout: float = 60.0,
    ) -> tuple[int, str, bytes]:
        """Send an HTTP/1.1 request over Keep-Alive, reconnecting once if socket dropped."""
        target = wire_path if wire_path.startswith("/") else f"/{wire_path}"
        upper_method = method.upper()
        rto = max(0.1, float(read_timeout))

        with self._lock:
            for attempt in range(2):
                conn = self._conn
                reused = conn is not None and conn.sock is not None
                if not reused:
                    self._close_unlocked()
                    conn = self._new_conn(connect_timeout=connect_timeout)
                    try:
                        conn.connect()
                    except (TimeoutError, socket.timeout) as exc:
                        self._close_unlocked()
                        raise _OCRHubTransportError("连接超时", kind="timeout") from exc
                    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                        self._close_unlocked()
                        raise _OCRHubTransportError("未连接", kind="connect") from exc
                    self._conn = conn

                assert conn is not None
                try:
                    if conn.sock is not None:
                        conn.sock.settimeout(rto)
                    req_headers: dict[str, str] = {"Connection": "keep-alive"}
                    if headers:
                        req_headers.update(headers)
                    payload = body if upper_method not in ("GET", "HEAD") else None
                    conn.request(upper_method, target, body=payload, headers=req_headers)
                    resp = conn.getresponse()
                    resp_bytes = resp.read()
                    status = int(resp.status)
                    ctype = str(resp.getheader("Content-Type") or "")
                    conn_hdr = str(resp.getheader("Connection") or "").lower()
                    if resp.will_close or "close" in conn_hdr:
                        self._close_unlocked()
                    return status, ctype, resp_bytes
                except (
                    http.client.RemoteDisconnected,
                    http.client.CannotSendRequest,
                    http.client.BadStatusLine,
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                ) as exc:
                    self._close_unlocked()
                    if attempt == 0:
                        continue
                    raise _OCRHubTransportError("未连接", kind="connect") from exc
                except (TimeoutError, socket.timeout) as exc:
                    self._close_unlocked()
                    raise _OCRHubTransportError("连接超时", kind="timeout") from exc
                except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                    self._close_unlocked()
                    if reused and attempt == 0:
                        continue
                    raise _OCRHubTransportError("未连接", kind="connect") from exc

        raise _OCRHubTransportError("未连接", kind="connect")


def _parse_json_dict(raw: bytes) -> dict[str, Any] | None:
    if not raw:
        return None
    with contextlib.suppress(ValueError, UnicodeDecodeError):
        obj = json.loads(raw.decode("utf-8"))
        if isinstance(obj, dict):
            return obj
    return None


def _parse_error_detail(raw: bytes) -> str:
    obj = _parse_json_dict(raw)
    if obj is not None and obj.get("detail") is not None:
        return str(obj["detail"]).strip()
    return ""


def _status_to_short_error(status: int) -> str:
    if status == 401:
        return "认证失败"
    if status == 403:
        return "禁止访问"
    if status == 429:
        return "请求受限"
    return "服务异常"


def _sleep_cancellable(seconds: float, cancel_event: threading.Event | None) -> bool:
    """Sleep up to ``seconds``; return True if cancelled early."""
    dur = max(0.0, float(seconds))
    if dur <= 0.0:
        return bool(cancel_event is not None and cancel_event.is_set())
    if cancel_event is not None:
        return bool(cancel_event.wait(timeout=dur))
    time.sleep(dur)
    return False


class _OHPSessionClient:
    """Thread-safe ``OHP-v1`` + optional ``api_key`` session client over Keep-Alive HTTP/1.1."""

    def __init__(
        self,
        url: str,
        *,
        api_key: str = "",
        connect_timeout: float = 4.0,
        read_timeout: float = 60.0,
        backoff_schedule: Sequence[float] = _DEFAULT_429_BACKOFF,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.scheme, self.host, self.port, self.base_path, self.base_url = (
            parse_ocr_hub_endpoint(url)
        )
        self.api_key = (api_key or "").strip()
        self.connect_timeout = max(0.1, float(connect_timeout))
        self.read_timeout = max(0.2, float(read_timeout))
        self.backoff_schedule: tuple[float, ...] = tuple(float(x) for x in backoff_schedule)
        self.cancel_event = cancel_event
        self._lock = threading.RLock()
        self._ticket_state: _TicketState | None = None
        self._transport = _KeepAliveTransport(self.scheme, self.host, self.port)
        self._transport_pool: list[_KeepAliveTransport] = [self._transport]
        self._pool_busy: list[bool] = [False]
        self._pool_cond = threading.Condition()
        self._max_pool_slots = 2

    @contextlib.contextmanager
    def _acquire_transport(self) -> Iterator[_KeepAliveTransport]:
        slot_idx = -1
        with self._pool_cond:
            while True:
                for idx, busy in enumerate(self._pool_busy):
                    if not busy:
                        self._pool_busy[idx] = True
                        slot_idx = idx
                        break
                if slot_idx >= 0:
                    break
                if len(self._transport_pool) < self._max_pool_slots:
                    extra = _KeepAliveTransport(self.scheme, self.host, self.port)
                    self._transport_pool.append(extra)
                    self._pool_busy.append(True)
                    slot_idx = len(self._transport_pool) - 1
                    break
                self._pool_cond.wait(timeout=0.5)
            transport = self._transport_pool[slot_idx]
        try:
            yield transport
        finally:
            with self._pool_cond:
                if 0 <= slot_idx < len(self._pool_busy):
                    self._pool_busy[slot_idx] = False
                self._pool_cond.notify_all()

    def close(self) -> None:
        with self._pool_cond:
            transports = list(self._transport_pool)
        for t in transports:
            t.close()
        with self._lock:
            self._ticket_state = None

    def check_liveness(
        self,
        *,
        connect_timeout: float = 0.45,
        read_timeout: float = 0.45,
    ) -> bool:
        """Unauthenticated fast liveness check against ``GET {base_path}/health``."""
        with self._acquire_transport() as transport:
            status, _, raw = transport.request(
                "GET",
                f"{self.base_path}/health",
                headers={"Accept": "application/json"},
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
            )
        if status != 200:
            return False
        obj = _parse_json_dict(raw)
        return bool(obj is not None and obj.get("status") == "ok")

    def handshake(
        self,
        *,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
    ) -> _TicketState:
        """Execute Stage-1 ``POST /v1/handshake`` with automatic ``409`` clock-skew recovery."""
        cto = self.connect_timeout if connect_timeout is None else max(0.1, float(connect_timeout))
        rto = (
            min(self.read_timeout, 10.0)
            if read_timeout is None
            else max(0.2, float(read_timeout))
        )

        with self._lock:
            clock_offset = (
                self._ticket_state.clock_offset_s if self._ticket_state is not None else 0.0
            )
            for skew_attempt in range(2):
                client_nonce = secrets.token_hex(16)
                ts = int(time.time() + clock_offset)
                proof = compute_handshake_proof(ts, client_nonce, CLIENT_NAME)
                body = json.dumps(
                    {
                        "client_nonce": client_nonce,
                        "ts": ts,
                        "client": CLIENT_NAME,
                    },
                    separators=(",", ":"),
                ).encode("utf-8")

                with self._acquire_transport() as transport:
                    status, _, resp_bytes = transport.request(
                        "POST",
                        f"{self.base_path}/v1/handshake",
                        body=body,
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                            "X-OCR-Proof": proof,
                        },
                        connect_timeout=cto,
                        read_timeout=rto,
                    )

                if status == 409 and skew_attempt == 0:
                    err_obj = _parse_json_dict(resp_bytes)
                    srv_time = err_obj.get("server_time") if err_obj else None
                    if isinstance(srv_time, (int, float)) and not isinstance(srv_time, bool):
                        clock_offset = float(srv_time) - time.time()
                        continue

                if status != 200:
                    detail = _parse_error_detail(resp_bytes)
                    raise _OCRHubTransportError(
                        _status_to_short_error(status),
                        status_code=status,
                        detail=detail,
                    )

                data = _parse_json_dict(resp_bytes)
                if data is None:
                    raise _OCRHubTransportError("服务异常", status_code=200)

                ticket = str(data.get("ticket") or "").strip()
                server_nonce = str(data.get("server_nonce") or "").strip()
                if not ticket or not server_nonce:
                    raise _OCRHubTransportError("服务异常", status_code=200)

                try:
                    expires_in = float(data.get("expires_in") or 600.0)
                except (TypeError, ValueError):
                    expires_in = 600.0
                srv_time = data.get("server_time")
                if isinstance(srv_time, (int, float)) and not isinstance(srv_time, bool):
                    clock_offset = float(srv_time) - time.time()

                state = _TicketState(
                    ticket=ticket,
                    session_key=derive_session_key(client_nonce, server_nonce),
                    expires_at_mono=time.monotonic() + max(30.0, expires_in),
                    clock_offset_s=clock_offset,
                )
                self._ticket_state = state
                return state

        raise _OCRHubTransportError("认证失败", status_code=409)

    def _get_ticket(
        self,
        *,
        force: bool = False,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
    ) -> _TicketState:
        with self._lock:
            if not force and self._ticket_state is not None:
                remaining = self._ticket_state.expires_at_mono - time.monotonic()
                if remaining > _TICKET_REFRESH_MARGIN_S:
                    return self._ticket_state
            return self.handshake(connect_timeout=connect_timeout, read_timeout=read_timeout)

    def request_signed(
        self,
        method: str,
        canonical_path: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
        force_handshake: bool = False,
        retry_429: bool = True,
    ) -> tuple[int, str, bytes]:
        """Send an ``OHP-v1`` or ``api_key`` signed request with ``401`` re-handshake & ``429`` backoff."""
        cto = self.connect_timeout if connect_timeout is None else max(0.1, float(connect_timeout))
        rto = self.read_timeout if read_timeout is None else max(0.2, float(read_timeout))
        norm_path = canonical_path if canonical_path.startswith("/") else f"/{canonical_path}"
        wire_path = f"{self.base_path}{norm_path}" if self.base_path else norm_path
        max_429 = len(self.backoff_schedule) if retry_429 else 0

        for rate_attempt in range(max_429 + 1):
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise _OCRHubTransportError("已取消", kind="cancelled")

            status = 0
            ctype = ""
            resp_bytes = b""

            for auth_attempt in range(2):
                req_hdrs: dict[str, str] = {}
                if headers:
                    req_hdrs.update(headers)

                if self.api_key:
                    ticket_used = ""
                    req_hdrs.update(
                        sign_request_headers(self.api_key, method, norm_path, body)
                    )
                else:
                    need_force = (
                        force_handshake
                        if (rate_attempt == 0 and auth_attempt == 0)
                        else (auth_attempt > 0)
                    )
                    st = self._get_ticket(
                        force=need_force,
                        connect_timeout=cto,
                        read_timeout=min(rto, 10.0),
                    )
                    ticket_used = st.ticket
                    ts = int(time.time() + st.clock_offset_s)
                    req_hdrs.update(
                        sign_request_headers(
                            st.session_key,
                            method,
                            norm_path,
                            body,
                            ticket=st.ticket,
                            timestamp=ts,
                        )
                    )

                with self._acquire_transport() as transport:
                    status, ctype, resp_bytes = transport.request(
                        method,
                        wire_path,
                        body=body,
                        headers=req_hdrs,
                        connect_timeout=cto,
                        read_timeout=rto,
                    )

                if status == 401 and not self.api_key and auth_attempt == 0:
                    with self._lock:
                        if self._ticket_state is not None and self._ticket_state.ticket == ticket_used:
                            self._ticket_state = None
                    continue
                break

            if 200 <= status < 300:
                return status, ctype, resp_bytes

            detail = _parse_error_detail(resp_bytes)
            if status == 429:
                # Never retry IP authentication ban ("请求受限")
                if detail == "请求受限" or not retry_429 or rate_attempt >= max_429:
                    raise _OCRHubTransportError(
                        "请求受限",
                        status_code=429,
                        detail=detail,
                        kind="rate_limit",
                    )
                delay = self.backoff_schedule[rate_attempt]
                logger.info(
                    "OCR Hub HTTP 429 (%s), backing off %.1fs (%d/%d)...",
                    detail or "rate_limited",
                    delay,
                    rate_attempt + 1,
                    max_429,
                )
                if _sleep_cancellable(delay, self.cancel_event):
                    raise _OCRHubTransportError("已取消", kind="cancelled")
                continue

            raise _OCRHubTransportError(
                _status_to_short_error(status),
                status_code=status,
                detail=detail,
            )

        raise _OCRHubTransportError("请求受限", status_code=429)


def _pil_to_rgb_white_bg(pil_img: Image.Image) -> Image.Image:
    """Convert PIL Image to opaque RGB (compositing transparency onto white)."""
    if pil_img.mode in ("RGBA", "LA", "PA") or (
        pil_img.mode == "P" and "transparency" in pil_img.info
    ):
        rgba = pil_img.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(canvas, rgba).convert("RGB")
    if pil_img.mode != "RGB":
        return pil_img.convert("RGB")
    return pil_img


def _extract_line_pixel_bbox(
    item: dict[str, Any],
    inv_sx: float,
    inv_sy: float,
    orig_w: int,
    orig_h: int,
) -> PixelBBox | None:
    """Extract ``(x0, y0, x1, y1)`` from 4-point ``box`` polygon or ``[x, y, w, h]`` ``rect``."""
    raw_box = item.get("box")
    if isinstance(raw_box, (list, tuple)) and len(raw_box) >= 4:
        xs: list[float] = []
        ys: list[float] = []
        valid_pts = True
        for pt in raw_box:
            if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                valid_pts = False
                break
            try:
                xs.append(float(pt[0]))
                ys.append(float(pt[1]))
            except (TypeError, ValueError):
                valid_pts = False
                break
        if valid_pts and xs and ys:
            x0 = max(0.0, min(float(orig_w), min(xs) * inv_sx))
            y0 = max(0.0, min(float(orig_h), min(ys) * inv_sy))
            x1 = max(x0, min(float(orig_w), max(xs) * inv_sx))
            y1 = max(y0, min(float(orig_h), max(ys) * inv_sy))
            return (x0, y0, x1, y1)

    raw_rect = item.get("rect")
    if isinstance(raw_rect, (list, tuple)) and len(raw_rect) >= 4:
        try:
            rx = float(raw_rect[0])
            ry = float(raw_rect[1])
            rw = float(raw_rect[2])
            rh = float(raw_rect[3])
        except (TypeError, ValueError):
            return None
        x0 = max(0.0, min(float(orig_w), rx * inv_sx))
        y0 = max(0.0, min(float(orig_h), ry * inv_sy))
        x1 = max(x0, min(float(orig_w), (rx + rw) * inv_sx))
        y1 = max(y0, min(float(orig_h), (ry + rh) * inv_sy))
        return (x0, y0, x1, y1)

    return None


def _extract_scaled_box_points(
    item: dict[str, Any],
    inv_sx: float,
    inv_sy: float,
) -> list[tuple[float, float]] | None:
    """Return scaled 4+ polygon points ``[(x, y), ...]`` from ``item['box']``, or None."""
    raw_box = item.get("box")
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) < 4:
        return None
    pts: list[tuple[float, float]] = []
    for pt in raw_box:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return None
        try:
            pts.append((float(pt[0]) * inv_sx, float(pt[1]) * inv_sy))
        except (TypeError, ValueError):
            return None
    return pts


def _extract_scaled_rect_corners(
    item: dict[str, Any],
    inv_sx: float,
    inv_sy: float,
) -> list[tuple[float, float]] | None:
    """Return scaled 4 corners from ``item['rect'] = [x, y, w, h]``, or None."""
    raw_rect = item.get("rect")
    if not isinstance(raw_rect, (list, tuple)) or len(raw_rect) < 4:
        return None
    try:
        rx = float(raw_rect[0]) * inv_sx
        ry = float(raw_rect[1]) * inv_sy
        rw = float(raw_rect[2]) * inv_sx
        rh = float(raw_rect[3]) * inv_sy
    except (TypeError, ValueError):
        return None
    return [
        (rx, ry),
        (rx + rw, ry),
        (rx + rw, ry + rh),
        (rx, ry + rh),
    ]


def _unrotate_point_to_upright(
    xo: float,
    yo: float,
    orientation_deg: int,
    orig_w: int,
    orig_h: int,
) -> tuple[float, float]:
    """Map original-image point ``(xo, yo)`` back to upright coordinates for CW ``orientation_deg``."""
    if orientation_deg == 90:
        return (float(orig_h) - yo, xo)
    if orientation_deg == 180:
        return (float(orig_w) - xo, float(orig_h) - yo)
    if orientation_deg == 270:
        return (yo, float(orig_w) - xo)
    return (xo, yo)


def _detect_and_unrotate_v05_lines(
    raw_items: Sequence[Any],
    inv_sx: float,
    inv_sy: float,
    orig_w: int,
    orig_h: int,
) -> tuple[list[OCRLine], int, int, int]:
    """Detect ``ocr-hub v0.5.0`` page orientation from ``box`` baseline vectors and unrotate to upright."""
    valid_entries: list[tuple[dict[str, Any], str, float]] = []
    vote_weights: dict[int, float] = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
    vote_counts: dict[int, int] = {0: 0, 90: 0, 180: 0, 270: 0}
    max_w_len = 0.0
    max_w_by_ang: dict[int, float] = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}

    for item in raw_items or ():
        if not isinstance(item, dict):
            continue
        raw_txt = str(item.get("text") or "").strip()
        if not raw_txt:
            continue
        clean_txt = clean_cjk_fake_spaces(raw_txt, preserve_toc_spaces=True).strip()
        if not clean_txt:
            continue

        raw_score = item.get("score")
        try:
            score = float(1.0 if raw_score is None else raw_score)
        except (TypeError, ValueError):
            score = 1.0

        valid_entries.append((item, clean_txt, score))

        pts = _extract_scaled_box_points(item, inv_sx, inv_sy)
        if pts is None:
            continue
        dx = pts[1][0] - pts[0][0]
        dy = pts[1][1] - pts[0][1]
        w_len = math.hypot(dx, dy)
        if w_len < 8.0:
            continue
        h_len = math.hypot(pts[3][0] - pts[0][0], pts[3][1] - pts[0][1])

        if abs(dx) >= abs(dy):
            cand_ang = 0 if dx > 0 else 180
        else:
            cand_ang = 90 if dy < 0 else 270

        if cand_ang != 0 and len(clean_txt) >= 2 and w_len < h_len * 0.75:
            continue

        vote_weights[cand_ang] += w_len
        vote_counts[cand_ang] += 1
        if w_len > max_w_len:
            max_w_len = w_len
        if w_len > max_w_by_ang[cand_ang]:
            max_w_by_ang[cand_ang] = w_len

    total_weight = sum(vote_weights.values())
    total_count = sum(vote_counts.values())
    orientation_deg = 0
    if total_weight > 0.0 and total_count > 0 and max_w_len >= 16.0:
        for cand in (90, 180, 270):
            if (
                max_w_by_ang[cand] >= 16.0
                and (vote_weights[cand] / total_weight) >= 0.65
                and (vote_counts[cand] / total_count) >= 0.60
            ):
                orientation_deg = cand
                break

    if orientation_deg in (90, 270):
        up_w, up_h = int(orig_h), int(orig_w)
    else:
        up_w, up_h = int(orig_w), int(orig_h)

    ocr_lines: list[OCRLine] = []
    for item, clean_txt, score in valid_entries:
        if orientation_deg in (90, 180, 270):
            pts = _extract_scaled_box_points(item, inv_sx, inv_sy)
            if pts is None:
                pts = _extract_scaled_rect_corners(item, inv_sx, inv_sy)
            if pts is not None:
                uxs: list[float] = []
                uys: list[float] = []
                for xo, yo in pts:
                    xu, yu = _unrotate_point_to_upright(xo, yo, orientation_deg, orig_w, orig_h)
                    uxs.append(max(0.0, min(float(up_w), xu)))
                    uys.append(max(0.0, min(float(up_h), yu)))
                x0 = min(uxs)
                y0 = min(uys)
                x1 = max(x0, max(uxs))
                y1 = max(y0, max(uys))
                px_bbox: PixelBBox = (x0, y0, x1, y1)
            else:
                px_bbox = (0.0, 0.0, float(up_w), float(up_h))
        else:
            extracted = _extract_line_pixel_bbox(item, inv_sx, inv_sy, orig_w, orig_h)
            px_bbox = extracted if extracted is not None else (0.0, 0.0, float(up_w), float(up_h))

        word = OCRWord(text=clean_txt, bbox=px_bbox, confidence=score)
        ocr_lines.append(
            OCRLine(
                text=clean_txt,
                bbox=px_bbox,
                words=[word],
                confidence=score,
            )
        )

    return ocr_lines, up_w, up_h, orientation_deg


def _prepare_hub_jpeg(
    pil_img: Image.Image,
    max_image_dimension: int,
) -> tuple[bytes, int, int, float, float, list[str], Image.Image]:
    """Convert ``pil_img`` to RGB JPEG bytes, preserving short side on ultra-long strips."""
    orig_w, orig_h = pil_img.size
    rgb_img = _pil_to_rgb_white_bg(pil_img)
    warnings: list[str] = []
    work_img = rgb_img

    long_side = max(orig_w, orig_h)
    short_side = max(1, min(orig_w, orig_h))
    if long_side / float(short_side) >= _ULTRA_LONG_ASPECT_RATIO:
        if short_side > _ULTRA_LONG_SHORT_SIDE_MAX or long_side > _ULTRA_LONG_LONG_SIDE_MAX:
            scale = min(
                _ULTRA_LONG_SHORT_SIDE_MAX / float(short_side),
                _ULTRA_LONG_LONG_SIDE_MAX / float(long_side),
            )
            new_w = max(1, int(round(orig_w * scale)))
            new_h = max(1, int(round(orig_h * scale)))
            work_img = rgb_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            warnings.append(
                f"OCR 超长图像 ({orig_w}x{orig_h})，已按短边上限降采样至 {new_w}x{new_h} 后反算坐标。"
            )
    else:
        max_dim = int(max_image_dimension)
        if orig_w > max_dim or orig_h > max_dim:
            scale = min(max_dim / float(orig_w), max_dim / float(orig_h))
            new_w = max(1, int(round(orig_w * scale)))
            new_h = max(1, int(round(orig_h * scale)))
            work_img = rgb_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            warnings.append(
                f"OCR 图像超限 ({orig_w}x{orig_h})，已降采样至 {new_w}x{new_h} 后反算坐标。"
            )

    work_w, work_h = work_img.size
    inv_sx = orig_w / float(max(1, work_w))
    inv_sy = orig_h / float(max(1, work_h))

    buf = io.BytesIO()
    work_img.save(buf, format="JPEG", quality=88, subsampling=0)
    return buf.getvalue(), orig_w, orig_h, inv_sx, inv_sy, warnings, rgb_img


def _build_multipart_form_data(files: Sequence[tuple[str, bytes]]) -> tuple[bytes, str]:
    """Encode raw JPEG payloads as ``multipart/form-data`` with field name ``files``."""
    boundary = f"----InkFlowOCRBatch{secrets.token_hex(12)}"
    parts: list[bytes] = []
    for filename, payload in files:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files"; filename="{filename}"\r\n'
                f"Content-Type: image/jpeg\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(payload)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), boundary


def _extract_batch_results(data: dict[str, Any] | None) -> list[Any] | None:
    """Extract per-image result list from ``results`` / ``items`` / ``pages``."""
    if data is None:
        return None
    for key in ("items", "results", "pages"):
        val = data.get(key)
        if isinstance(val, list):
            return val
    return None


def _index_batch_items(raw_list: Sequence[Any], expected_count: int) -> list[Any]:
    """Align ``/v1/ocr/batch`` items by explicit ``index`` when present, else positional order."""
    aligned: list[Any] = [None] * expected_count
    unindexed: list[Any] = []
    for pos, item in enumerate(raw_list):
        if (
            isinstance(item, dict)
            and isinstance(item.get("index"), int)
            and not isinstance(item.get("index"), bool)
        ):
            idx = int(item["index"])
            if 0 <= idx < expected_count and aligned[idx] is None:
                aligned[idx] = item
                continue
        if pos < expected_count and aligned[pos] is None:
            aligned[pos] = item
        else:
            unindexed.append(item)
    if unindexed:
        u_iter = iter(unindexed)
        for i in range(expected_count):
            if aligned[i] is None:
                nxt = next(u_iter, None)
                if nxt is None:
                    break
                aligned[i] = nxt
    return aligned


def _unwrap_batch_item_payload(item_obj: Any) -> tuple[dict[str, Any] | None, str]:
    """Unwrap real ``ocr-hub`` ``{"ok": ..., "result": {...}, "error": ...}`` or flat item dict."""
    if not isinstance(item_obj, dict):
        return (None, "OCR 批处理返回项缺失。")
    if item_obj.get("ok") is False:
        err = str(item_obj.get("error") or "OCR 批处理识别失败。").strip()
        return (None, err or "OCR 批处理识别失败。")
    inner = item_obj.get("result")
    if isinstance(inner, dict):
        return (inner, str(item_obj.get("error") or "").strip())
    if item_obj.get("error") and not isinstance(item_obj.get("lines"), list):
        return (None, str(item_obj.get("error")).strip())
    return (item_obj, "")


def _upright_rgb_for_orientation(rgb_img: Image.Image, orientation_deg: int) -> Image.Image:
    """Rotate original RGB image to match unrotated ``OCRPageResult`` coordinates."""
    if orientation_deg == 90:
        return rgb_img.transpose(Image.Transpose.ROTATE_270)
    if orientation_deg == 180:
        return rgb_img.transpose(Image.Transpose.ROTATE_180)
    if orientation_deg == 270:
        return rgb_img.transpose(Image.Transpose.ROTATE_90)
    return rgb_img


def _collect_rescue_candidates(
    rgb_img: Image.Image,
    page_result: OCRPageResult,
) -> list[tuple[OCRLine, bytes]]:
    """Collect 1..12 low-confidence lines (0.42 <= conf < 0.76) as padded tight JPEG crops."""
    matched: list[OCRLine] = []
    for line in page_result.lines:
        conf = float(line.confidence)
        if not (_RESCUE_CONF_MIN <= conf < _RESCUE_CONF_MAX):
            continue
        if len(line.text.strip()) < _RESCUE_MIN_TEXT_LEN:
            continue
        x0, y0, x1, y1 = line.bbox
        box_w = float(x1) - float(x0)
        box_h = float(y1) - float(y0)
        if box_w < 4.0 or not (_RESCUE_MIN_BOX_H <= box_h <= _RESCUE_MAX_BOX_H):
            continue
        matched.append(line)

    if not (1 <= len(matched) <= _RESCUE_MAX_LINES):
        return []

    upright_img = _upright_rgb_for_orientation(rgb_img, page_result.orientation_deg)
    up_w, up_h = upright_img.size
    if up_w <= 0 or up_h <= 0:
        return []

    candidates: list[tuple[OCRLine, bytes]] = []
    for line in matched:
        x0, y0, x1, y1 = line.bbox
        cx0 = max(0, int(math.floor(x0)) - _RESCUE_PAD_PX)
        cy0 = max(0, int(math.floor(y0)) - _RESCUE_PAD_PX)
        cx1 = min(up_w, int(math.ceil(x1)) + _RESCUE_PAD_PX)
        cy1 = min(up_h, int(math.ceil(y1)) + _RESCUE_PAD_PX)
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        crop = upright_img.crop((cx0, cy0, cx1, cy1))
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=90, subsampling=0)
        candidates.append((line, buf.getvalue()))
    return candidates


def _extract_rescued_text_and_score(item_obj: Any) -> tuple[str, float]:
    """Parse cleaned text and confidence score from one ``/v1/ocr/batch`` result item."""
    payload, _ = _unwrap_batch_item_payload(item_obj)
    if payload is None:
        return ("", 0.0)

    item_lines = payload.get("lines")
    if isinstance(item_lines, list) and item_lines:
        texts: list[str] = []
        weighted_sum = 0.0
        total_weight = 0
        for li in item_lines:
            if not isinstance(li, dict):
                continue
            raw_t = str(li.get("text") or "").strip()
            clean_t = clean_cjk_fake_spaces(raw_t, preserve_toc_spaces=True).strip()
            if not clean_t:
                continue
            raw_s = li.get("score")
            if raw_s is None:
                raw_s = payload.get("score")
            try:
                sc = float(0.0 if raw_s is None else raw_s)
            except (TypeError, ValueError):
                sc = 0.0
            texts.append(clean_t)
            w = max(1, len(clean_t))
            weighted_sum += sc * w
            total_weight += w
        if texts and total_weight > 0:
            joined = clean_cjk_fake_spaces(" ".join(texts), preserve_toc_spaces=True).strip()
            return (joined, weighted_sum / float(total_weight))

    raw_text = str(payload.get("text") or "").strip()
    clean_text = clean_cjk_fake_spaces(raw_text, preserve_toc_spaces=True).strip()
    if not clean_text:
        return ("", 0.0)
    try:
        score = float(payload.get("score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    return (clean_text, score)


class OCRHubBackend(OCRBackend):
    """Remote / local ``ocr-hub`` PP-OCRv6 backend over persistent HTTP/1.1 Keep-Alive."""

    needs_stroke_enhancement: bool = False
    preferred_dpi: int = 220
    max_image_dimension: int = 3840
    adaptive_accurate_rescue: bool = True

    def __init__(
        self,
        url: str = _LOCAL_OCR_HUB_URL,
        *,
        api_key: str = "",
        model: str = "fast",
        connect_timeout: float = 4.0,
        read_timeout: float = 60.0,
        backoff_schedule: Sequence[float] = _DEFAULT_429_BACKOFF,
        cancel_event: threading.Event | None = None,
        adaptive_accurate_rescue: bool = True,
    ) -> None:
        self._raw_url = url
        self._model = "accurate" if str(model or "").strip().lower() == "accurate" else "fast"
        self.adaptive_accurate_rescue = bool(adaptive_accurate_rescue)
        self._lock = threading.RLock()
        self._closed = False
        self._probed = False
        self._available = False
        self._unavailable_reason = ""
        self._batch_unsupported = False
        self._client: _OHPSessionClient | None = None

        try:
            self._client = _OHPSessionClient(
                url,
                api_key=api_key,
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
                backoff_schedule=backoff_schedule,
                cancel_event=cancel_event,
            )
        except ValueError:
            self._probed = True
            self._available = False
            self._unavailable_reason = "OCR Hub 不可用（地址无效）"

    @property
    def name(self) -> str:
        return "ocr_hub"

    @property
    def base_url(self) -> str:
        return self._client.base_url if self._client is not None else ""

    def _probe_ready(
        self,
        *,
        connect_timeout: float | None = None,
        read_timeout: float = 5.0,
        force_handshake: bool = False,
    ) -> bool:
        with self._lock:
            if self._closed or self._client is None:
                self._available = False
                if not self._unavailable_reason:
                    self._unavailable_reason = "OCR Hub 不可用（未连接）"
                self._probed = True
                return False

            try:
                _, _, resp_bytes = self._client.request_signed(
                    "GET",
                    "/v1/models",
                    headers={"Accept": "application/json"},
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                    force_handshake=force_handshake,
                    retry_429=False,
                )
                obj = _parse_json_dict(resp_bytes)
                if obj is None or ("data" not in obj and "models" not in obj and "object" not in obj):
                    raise _OCRHubTransportError("服务异常", status_code=200)
                self._available = True
                self._unavailable_reason = ""
                self._probed = True
                _clear_negative_cache_key((self._client.base_url, self._client.api_key))
                return True
            except _OCRHubTransportError as exc:
                self._available = False
                self._unavailable_reason = f"OCR Hub 不可用（{exc.short_message}）"
                self._probed = True
                return False

    def is_available(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            if not self._probed:
                return self._probe_ready()
            return self._available

    def available_languages(self) -> list[str]:
        if not self.is_available():
            return []
        return ["zh-Hans", "zh-Hant", "en-US"]

    def unavailable_reason(self) -> str:
        with self._lock:
            if not self._probed and not self._closed:
                self._probe_ready()
            return self._unavailable_reason

    def _snapshot_client(self) -> tuple[_OHPSessionClient, str, bool]:
        with self._lock:
            if self._closed or self._client is None:
                raise _OCRHubTransportError(
                    "未连接" if self._closed else "地址无效",
                    kind="closed",
                )
            return self._client, self._model, self._batch_unsupported

    def _mark_available_ok(self) -> None:
        with self._lock:
            self._probed = True
            self._available = True
            self._unavailable_reason = ""

    def _apply_adaptive_accurate_rescue(
        self,
        client: _OHPSessionClient,
        model: str,
        page_pairs: Sequence[tuple[Image.Image, OCRPageResult]],
    ) -> None:
        """Silently refine 1..12 low-confidence lines per page via a single ``accurate`` micro-batch."""
        if not self.adaptive_accurate_rescue or model != "fast":
            return
        with self._lock:
            if self._closed or self._batch_unsupported:
                return

        candidates: list[tuple[OCRLine, bytes]] = []
        for rgb_img, page_result in page_pairs:
            candidates.extend(_collect_rescue_candidates(rgb_img, page_result))
        if not candidates:
            return

        rescue_path = "/v1/ocr/batch?format=json&model=accurate&preprocess=false&sort=false"
        rescue_rto = min(client.read_timeout, 15.0)
        for offset in range(0, len(candidates), _BATCH_MAX_SIZE):
            chunk = candidates[offset : offset + _BATCH_MAX_SIZE]
            mp_files = [(f"rescue_{idx}.jpg", jpg) for idx, (_, jpg) in enumerate(chunk)]
            mp_body, boundary = _build_multipart_form_data(mp_files)
            try:
                _, _, resp_bytes = client.request_signed(
                    "POST",
                    rescue_path,
                    body=mp_body,
                    headers={
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Accept": "application/json",
                    },
                    read_timeout=rescue_rto,
                    retry_429=False,
                )
            except _OCRHubTransportError as exc:
                if exc.status_code in (404, 405, 501):
                    with self._lock:
                        self._batch_unsupported = True
                return
            except Exception:
                return

            raw_list = _extract_batch_results(_parse_json_dict(resp_bytes))
            if not raw_list:
                return

            aligned_list = _index_batch_items(raw_list, len(chunk))
            for (line, _), item_obj in zip(chunk, aligned_list):
                new_text, new_score = _extract_rescued_text_and_score(item_obj)
                if new_text and new_score > float(line.confidence) + _RESCUE_CONF_GAIN:
                    line.text = new_text
                    line.confidence = new_score
                    line.words = [OCRWord(text=new_text, bbox=line.bbox, confidence=new_score)]

    def recognize_or_raise(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        """Recognize ``image`` via ``POST /v1/ocr``, raising ``_OCRHubTransportError`` on failure."""
        t0 = time.perf_counter()
        pil_img = _to_pil_image(image)
        orig_w, orig_h = pil_img.size

        if orig_w <= 0 or orig_h <= 0:
            return OCRPageResult(
                lines=[],
                image_width=orig_w,
                image_height=orig_h,
                backend_name=self.name,
                warnings=["输入图像尺寸无效（宽或高为 0）。"],
            )

        client, model, _ = self._snapshot_client()
        jpeg_bytes, orig_w, orig_h, inv_sx, inv_sy, warnings, rgb_img = _prepare_hub_jpeg(
            pil_img, self.max_image_dimension
        )

        query_path = f"/v1/ocr?format=json&model={model}&preprocess=true&sort=true"
        _, _, resp_bytes = client.request_signed(
            "POST",
            query_path,
            body=jpeg_bytes,
            headers={
                "Content-Type": "image/jpeg",
                "Accept": "application/json",
            },
            retry_429=True,
        )

        data = _parse_json_dict(resp_bytes)
        if data is None or not isinstance(data.get("lines", []), list):
            raise _OCRHubTransportError("服务异常", status_code=200)

        self._mark_available_ok()

        ocr_lines, up_w, up_h, orientation_deg = _detect_and_unrotate_v05_lines(
            data.get("lines") or [],
            inv_sx,
            inv_sy,
            orig_w,
            orig_h,
        )

        result = OCRPageResult(
            lines=ocr_lines,
            image_width=up_w,
            image_height=up_h,
            language=lang_hint or "zh-Hans",
            angle_deg=0.0,
            orientation_deg=orientation_deg,
            backend_name=self.name,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            warnings=warnings,
        )
        self._apply_adaptive_accurate_rescue(client, model, [(rgb_img, result)])
        result.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return result

    def _recognize_batch_fallback_or_raise(
        self,
        images: Sequence[Any],
        lang_hint: str = "zh-Hans",
    ) -> list[OCRPageResult]:
        """Fallback for older servers without ``/v1/ocr/batch`` using 2-slot Keep-Alive concurrency."""
        img_list = list(images)
        if not img_list:
            return []
        if len(img_list) == 1:
            return [self.recognize_or_raise(img_list[0], lang_hint=lang_hint)]
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="ocr-hub-fb") as pool:
            futs = [pool.submit(self.recognize_or_raise, img, lang_hint) for img in img_list]
            return [fut.result() for fut in futs]

    def recognize_batch_or_raise(
        self,
        images: Sequence[Any],
        lang_hint: str = "zh-Hans",
    ) -> list[OCRPageResult]:
        """Recognize ``images`` via ``POST /v1/ocr/batch`` (multipart JPEG), auto-chunked <= 16."""
        img_list = list(images)
        if not img_list:
            return []

        all_results: list[OCRPageResult] = []
        for offset in range(0, len(img_list), _BATCH_MAX_SIZE):
            chunk = img_list[offset : offset + _BATCH_MAX_SIZE]
            client, model, batch_unsupported = self._snapshot_client()
            if batch_unsupported:
                all_results.extend(self._recognize_batch_fallback_or_raise(chunk, lang_hint=lang_hint))
                continue

            t0 = time.perf_counter()
            chunk_out: list[OCRPageResult | None] = [None] * len(chunk)
            valid_entries: list[tuple[int, bytes, int, int, float, float, list[str], Image.Image]] = []

            for idx, img in enumerate(chunk):
                pil_img = _to_pil_image(img)
                orig_w, orig_h = pil_img.size
                if orig_w <= 0 or orig_h <= 0:
                    chunk_out[idx] = OCRPageResult(
                        lines=[],
                        image_width=orig_w,
                        image_height=orig_h,
                        backend_name=self.name,
                        warnings=["输入图像尺寸无效（宽或高为 0）。"],
                    )
                    continue
                jpg, ow, oh, inv_sx, inv_sy, warns, rgb_img = _prepare_hub_jpeg(
                    pil_img, self.max_image_dimension
                )
                valid_entries.append((idx, jpg, ow, oh, inv_sx, inv_sy, warns, rgb_img))

            if valid_entries:
                mp_files = [(f"page_{i}.jpg", entry[1]) for i, entry in enumerate(valid_entries)]
                mp_body, boundary = _build_multipart_form_data(mp_files)
                batch_path = (
                    f"/v1/ocr/batch?format=json&model={model}&preprocess=true&sort=true"
                )
                try:
                    _, _, resp_bytes = client.request_signed(
                        "POST",
                        batch_path,
                        body=mp_body,
                        headers={
                            "Content-Type": f"multipart/form-data; boundary={boundary}",
                            "Accept": "application/json",
                        },
                        retry_429=True,
                    )
                except _OCRHubTransportError as exc:
                    if exc.status_code in (404, 405, 501):
                        with self._lock:
                            self._batch_unsupported = True
                        all_results.extend(
                            self._recognize_batch_fallback_or_raise(chunk, lang_hint=lang_hint)
                        )
                        continue
                    raise

                data = _parse_json_dict(resp_bytes)
                raw_list = _extract_batch_results(data)
                if data is None or raw_list is None:
                    raise _OCRHubTransportError("服务异常", status_code=200)

                self._mark_available_ok()

                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                aligned_list = _index_batch_items(raw_list, len(valid_entries))
                rescue_pairs: list[tuple[Image.Image, OCRPageResult]] = []
                for pos, (orig_idx, _, ow, oh, inv_sx, inv_sy, warns, rgb_img) in enumerate(
                    valid_entries
                ):
                    payload, err_msg = _unwrap_batch_item_payload(aligned_list[pos])
                    if payload is None:
                        chunk_out[orig_idx] = OCRPageResult(
                            lines=[],
                            image_width=ow,
                            image_height=oh,
                            language=lang_hint or "zh-Hans",
                            backend_name=self.name,
                            elapsed_ms=elapsed_ms,
                            warnings=list(warns) + [err_msg],
                        )
                        continue

                    item_lines = payload.get("lines")
                    ocr_lines, up_w, up_h, orientation_deg = _detect_and_unrotate_v05_lines(
                        item_lines if isinstance(item_lines, list) else [],
                        inv_sx,
                        inv_sy,
                        ow,
                        oh,
                    )
                    res_obj = OCRPageResult(
                        lines=ocr_lines,
                        image_width=up_w,
                        image_height=up_h,
                        language=lang_hint or "zh-Hans",
                        angle_deg=0.0,
                        orientation_deg=orientation_deg,
                        backend_name=self.name,
                        elapsed_ms=elapsed_ms,
                        warnings=list(warns),
                    )
                    chunk_out[orig_idx] = res_obj
                    rescue_pairs.append((rgb_img, res_obj))

                if rescue_pairs:
                    self._apply_adaptive_accurate_rescue(client, model, rescue_pairs)

            for item in chunk_out:
                if item is not None:
                    all_results.append(item)

        return all_results

    def recognize(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        pil_img = _to_pil_image(image)
        orig_w, orig_h = pil_img.size
        try:
            return self.recognize_or_raise(pil_img, lang_hint=lang_hint)
        except _OCRHubTransportError as exc:
            with self._lock:
                self._available = False
                self._unavailable_reason = f"OCR Hub 不可用（{exc.short_message}）"
            return OCRPageResult(
                lines=[],
                image_width=orig_w,
                image_height=orig_h,
                backend_name=self.name,
                warnings=[self._unavailable_reason],
            )

    def recognize_batch(
        self,
        images: Sequence[Any],
        lang_hint: str = "zh-Hans",
    ) -> list[OCRPageResult]:
        img_list = list(images)
        if not img_list:
            return []
        try:
            return self.recognize_batch_or_raise(img_list, lang_hint=lang_hint)
        except _OCRHubTransportError as exc:
            with self._lock:
                self._available = False
                self._unavailable_reason = f"OCR Hub 不可用（{exc.short_message}）"
                reason = self._unavailable_reason
            out: list[OCRPageResult] = []
            for img in img_list:
                pil_img = _to_pil_image(img)
                out.append(
                    OCRPageResult(
                        lines=[],
                        image_width=pil_img.size[0],
                        image_height=pil_img.size[1],
                        backend_name=self.name,
                        warnings=[reason],
                    )
                )
            return out

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._client is not None:
                self._client.close()


class AutoFallbackOCRBackend(OCRBackend):
    """Wraps an active ``OCRHubBackend`` and transparently falls back to local ``WinRTOCRBackend`` on mid-run disconnect."""

    def __init__(
        self,
        hub_backend: OCRHubBackend,
        *,
        fallback_factory: Callable[[], OCRBackend] = get_default_ocr_backend,
        cache_key: tuple[str, str] | None = None,
    ) -> None:
        self._hub = hub_backend
        self._fallback_factory = fallback_factory
        self._cache_key = cache_key
        self._lock = threading.RLock()
        self._hub_failed = False
        self._local: OCRBackend | None = None

    def _active_local(self) -> OCRBackend:
        with self._lock:
            if self._local is None:
                self._local = self._fallback_factory()
            return self._local

    @property
    def name(self) -> str:
        with self._lock:
            if self._hub_failed:
                return self._active_local().name
            return self._hub.name

    @property
    def needs_stroke_enhancement(self) -> bool:  # type: ignore[override]
        with self._lock:
            if self._hub_failed:
                return bool(getattr(self._active_local(), "needs_stroke_enhancement", False))
            return bool(self._hub.needs_stroke_enhancement)

    @property
    def preferred_dpi(self) -> int:  # type: ignore[override]
        with self._lock:
            if self._hub_failed:
                return int(getattr(self._active_local(), "preferred_dpi", 300))
            return int(self._hub.preferred_dpi)

    @property
    def max_image_dimension(self) -> int:  # type: ignore[override]
        with self._lock:
            if self._hub_failed:
                return int(getattr(self._active_local(), "max_image_dimension", 3600))
            return int(self._hub.max_image_dimension)

    def is_available(self) -> bool:
        with self._lock:
            if not self._hub_failed and self._hub.is_available():
                return True
            self._hub_failed = True
            return self._active_local().is_available()

    def available_languages(self) -> list[str]:
        with self._lock:
            if not self._hub_failed and self._hub.is_available():
                return self._hub.available_languages()
            return self._active_local().available_languages()

    def unavailable_reason(self) -> str:
        with self._lock:
            if not self._hub_failed and self._hub.is_available():
                return ""
            local_reason = self._active_local().unavailable_reason()
            return local_reason or self._hub.unavailable_reason() or DEFAULT_OCR_UNAVAILABLE_GUIDE

    def recognize(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        with self._lock:
            use_hub = not self._hub_failed

        if use_hub:
            try:
                return self._hub.recognize_or_raise(image, lang_hint=lang_hint)
            except _OCRHubTransportError as exc:
                if exc.kind == "cancelled":
                    pil_img = _to_pil_image(image)
                    return OCRPageResult(
                        lines=[],
                        image_width=pil_img.size[0],
                        image_height=pil_img.size[1],
                        backend_name=self._hub.name,
                    )
                logger.warning(
                    "OCR Hub disconnected mid-run (%s); smoothly falling back to local OCR.",
                    exc.short_message,
                )
                with self._lock:
                    self._hub_failed = True
                    if self._cache_key is not None:
                        _mark_negative_cache(self._cache_key)
                self._hub.close()

        local = self._active_local()
        work_image = image
        # On the mid-run transition page, enhance_scan_for_ocr was skipped for OCR Hub;
        # apply it before handing off to WinRTOCRBackend so thin Songti strokes stay crisp.
        if use_hub and getattr(local, "needs_stroke_enhancement", False):
            with contextlib.suppress(Exception):
                from .image_enhance import enhance_scan_for_ocr

                work_image = enhance_scan_for_ocr(image)
        return local.recognize(work_image, lang_hint=lang_hint)

    def recognize_batch(
        self,
        images: Sequence[Any],
        lang_hint: str = "zh-Hans",
    ) -> list[OCRPageResult]:
        img_list = list(images)
        if not img_list:
            return []

        results: list[OCRPageResult] = []
        offset = 0
        transitioned_from_hub = False

        while offset < len(img_list):
            chunk = img_list[offset : offset + _BATCH_MAX_SIZE]
            with self._lock:
                use_hub = not self._hub_failed
            if not use_hub:
                break

            try:
                results.extend(self._hub.recognize_batch_or_raise(chunk, lang_hint=lang_hint))
                offset += len(chunk)
            except _OCRHubTransportError as exc:
                if exc.kind == "cancelled":
                    for rem_img in img_list[offset:]:
                        pil_img = _to_pil_image(rem_img)
                        results.append(
                            OCRPageResult(
                                lines=[],
                                image_width=pil_img.size[0],
                                image_height=pil_img.size[1],
                                backend_name=self._hub.name,
                            )
                        )
                    return results
                logger.warning(
                    "OCR Hub batch disconnected mid-run (%s); smoothly falling back to local OCR for %d remaining images.",
                    exc.short_message,
                    len(img_list) - offset,
                )
                transitioned_from_hub = True
                with self._lock:
                    self._hub_failed = True
                    if self._cache_key is not None:
                        _mark_negative_cache(self._cache_key)
                self._hub.close()
                break

        if offset < len(img_list):
            local = self._active_local()
            need_enhance = transitioned_from_hub and bool(
                getattr(local, "needs_stroke_enhancement", False)
            )
            for rem_img in img_list[offset:]:
                work_image = rem_img
                if need_enhance:
                    with contextlib.suppress(Exception):
                        from .image_enhance import enhance_scan_for_ocr

                        work_image = enhance_scan_for_ocr(rem_img)
                results.append(local.recognize(work_image, lang_hint=lang_hint))

        return results

    def close(self) -> None:
        # Close owned OCRHubBackend socket, never the process-wide singleton WinRT backend!
        self._hub.close()


def _env_hub_url() -> str:
    return (
        os.environ.get("EDITOOL_OCR_HUB_URL")
        or os.environ.get("OCR_HUB_URL")
        or ""
    ).strip()


def _is_test_or_ci_isolated() -> bool:
    """Return True inside pytest or GitHub Actions unless explicitly opted into official OCR."""
    allow = os.environ.get("EDITOOL_ALLOW_OFFICIAL_OCR_IN_TESTS", "").strip().lower()
    if allow in ("1", "true", "yes"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        return True
    return False


def _is_loopback_host(host: str) -> bool:
    """Return True if ``host`` resolves to a local loopback address."""
    h = (host or "").strip().strip("[]").lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(h).is_loopback
    return False


def probe_ocr_hub(
    url: str = "",
    api_key: str = "",
    timeout: float = 6.0,
    *,
    use_official: bool = False,
) -> OCRHubProbeResult:
    """Test OCR Hub connectivity & authentication via fresh handshake + signed ``GET /v1/models``.

    When ``use_official=True``, probes ``EDITOOL_OCR_HUB_URL`` or ``OFFICIAL_OCR_HUB_URL``.
    When ``use_official=False`` (default, custom mode), an empty ``url`` immediately returns
    ``OCRHubProbeResult(ok=False, latency_ms=0, message="请填写地址")`` without probing official.
    """
    env_url = _env_hub_url()
    if use_official:
        if not env_url and _is_test_or_ci_isolated():
            return OCRHubProbeResult(ok=False, latency_ms=0, message="未连接", version="")
        target_url = env_url or OFFICIAL_OCR_HUB_URL
        if env_url and not api_key:
            api_key = (
                os.environ.get("EDITOOL_OCR_HUB_KEY")
                or os.environ.get("OCR_HUB_API_KEY")
                or ""
            ).strip()
    else:
        cleaned_url = (url or "").strip()
        if not cleaned_url:
            return OCRHubProbeResult(ok=False, latency_ms=0, message="请填写地址", version="")
        target_url = cleaned_url

    try:
        _, _, _, _, base_url = parse_ocr_hub_endpoint(target_url)
    except ValueError:
        return OCRHubProbeResult(ok=False, latency_ms=0, message="地址无效", version="")

    _, _, _, _, official_base_url = parse_ocr_hub_endpoint(OFFICIAL_OCR_HUB_URL)
    if base_url == official_base_url and _is_test_or_ci_isolated():
        env_base = ""
        if env_url:
            with contextlib.suppress(ValueError):
                env_base = parse_ocr_hub_endpoint(env_url)[4]
        if env_base != official_base_url:
            return OCRHubProbeResult(ok=False, latency_ms=0, message="未连接", version="")

    eff_timeout = max(0.2, float(timeout or 6.0))
    cto = min(3.5, eff_timeout)
    t0 = time.perf_counter()
    client: _OHPSessionClient | None = None
    try:
        client = _OHPSessionClient(
            target_url,
            api_key=api_key,
            connect_timeout=cto,
            read_timeout=eff_timeout,
        )
        _, _, resp_bytes = client.request_signed(
            "GET",
            "/v1/models",
            headers={"Accept": "application/json"},
            connect_timeout=cto,
            read_timeout=eff_timeout,
            force_handshake=True,
            retry_429=False,
        )
        obj = _parse_json_dict(resp_bytes)
        if obj is None or ("data" not in obj and "models" not in obj and "object" not in obj):
            return OCRHubProbeResult(ok=False, latency_ms=0, message="服务异常", version="")

        ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
        version = str(obj.get("version") or "").strip()
        _clear_negative_cache_key((client.base_url, client.api_key))
        return OCRHubProbeResult(
            ok=True,
            latency_ms=ms,
            message=f"已连通 {ms}ms",
            version=version,
        )
    except _OCRHubTransportError as exc:
        return OCRHubProbeResult(
            ok=False,
            latency_ms=0,
            message=exc.short_message,
            version="",
        )
    except Exception:
        return OCRHubProbeResult(ok=False, latency_ms=0, message="服务异常", version="")
    finally:
        if client is not None:
            client.close()


def _resolve_hub_settings(options: Any) -> tuple[str, str, str, str]:
    """Extract ``(provider, url, api_key, model)`` from ``options`` + environment fallbacks."""
    raw_provider = getattr(options, "ocr_provider", "auto") if options is not None else "auto"
    if hasattr(raw_provider, "value"):
        raw_provider = raw_provider.value
    p_str = str(raw_provider or "auto").strip().lower()
    if p_str in ("local", "winrt", "offline"):
        provider = "local"
    elif p_str == "official":
        provider = "official"
    elif p_str in ("ocr_hub", "ocrhub", "hub", "remote", "custom"):
        provider = "ocr_hub"
    else:
        provider = "auto"

    env_url = _env_hub_url()
    env_key = (
        os.environ.get("EDITOOL_OCR_HUB_KEY")
        or os.environ.get("OCR_HUB_API_KEY")
        or ""
    ).strip()
    env_model = (
        os.environ.get("EDITOOL_OCR_HUB_MODEL")
        or os.environ.get("OCR_HUB_MODEL")
        or ""
    ).strip().lower()

    if provider in ("auto", "official"):
        eff_url = env_url or OFFICIAL_OCR_HUB_URL
        eff_key = env_key if env_url else ""
        if not env_url:
            explicit_official_model = (
                os.environ.get("EDITOOL_OCR_HUB_MODEL") or ""
            ).strip().lower()
            eff_model = "accurate" if explicit_official_model == "accurate" else "fast"
        elif env_model in ("accurate", "fast"):
            eff_model = env_model
        else:
            raw_model = (
                getattr(options, "ocr_hub_model", "fast") if options is not None else "fast"
            )
            if hasattr(raw_model, "value"):
                raw_model = raw_model.value
            eff_model = (
                "accurate" if str(raw_model or "").strip().lower() == "accurate" else "fast"
            )
        return provider, eff_url, eff_key, eff_model

    opt_url = str(getattr(options, "ocr_hub_url", "") or "").strip() if options is not None else ""
    if _OFFICIAL_OCR_HUB_HOST in opt_url:
        opt_url = ""
    eff_url = opt_url or env_url

    opt_key = str(getattr(options, "ocr_hub_key", "") or "").strip() if options is not None else ""
    eff_key = opt_key or env_key

    if env_model in ("accurate", "fast"):
        eff_model = env_model
    else:
        raw_model = (
            getattr(options, "ocr_hub_model", "fast") if options is not None else "fast"
        )
        if hasattr(raw_model, "value"):
            raw_model = raw_model.value
        eff_model = (
            "accurate" if str(raw_model or "").strip().lower() == "accurate" else "fast"
        )

    return provider, eff_url, eff_key, eff_model


def resolve_ocr_backend(
    options: Any = None,
    *,
    cancel_event: threading.Event | None = None,
    fallback_factory: Callable[[], OCRBackend] = get_default_ocr_backend,
) -> OCRBackend:
    """Resolve the active OCR backend for ``options`` (``auto`` / ``official`` / ``ocr_hub`` / ``local``)."""
    provider, eff_url, eff_key, eff_model = _resolve_hub_settings(options)

    if provider == "local":
        return fallback_factory()

    env_url = _env_hub_url()
    if provider == "official":
        if not env_url and _is_test_or_ci_isolated():
            return NullOCRBackend(reason="OCR Hub 不可用（未连接）")
        hub_off = OCRHubBackend(
            eff_url,
            api_key=eff_key,
            model=eff_model,
            cancel_event=cancel_event,
        )
        if hub_off.is_available():
            return hub_off
        reason = hub_off.unavailable_reason() or "OCR Hub 不可用（未连接）"
        hub_off.close()
        return NullOCRBackend(reason=reason)

    if provider == "ocr_hub":
        if not eff_url:
            return NullOCRBackend(reason="未填写自定义 OCR 服务地址")
        hub = OCRHubBackend(
            eff_url,
            api_key=eff_key,
            model=eff_model,
            cancel_event=cancel_event,
        )
        if hub.is_available():
            return hub
        reason = hub.unavailable_reason() or "OCR Hub 不可用（未连接）"
        hub.close()
        return NullOCRBackend(reason=reason)

    # provider == "auto": 0ms test/CI isolation without explicit env_url;
    # <0.5s loopback sniff or 1-step WAN handshake+models probe with 15s negative TTL cache
    if not env_url and _is_test_or_ci_isolated():
        return fallback_factory()

    try:
        _, host, _, _, base_url = parse_ocr_hub_endpoint(eff_url)
    except ValueError:
        return fallback_factory()

    cache_key = (base_url, eff_key)
    if _is_negatively_cached(cache_key):
        return fallback_factory()

    hub_auto = OCRHubBackend(
        eff_url,
        api_key=eff_key,
        model=eff_model,
        cancel_event=cancel_event,
    )
    try:
        assert hub_auto._client is not None
        if _is_loopback_host(host):
            alive = hub_auto._client.check_liveness(
                connect_timeout=0.35,
                read_timeout=0.45,
            )
            ready = alive and hub_auto._probe_ready(
                connect_timeout=0.35,
                read_timeout=0.45,
            )
        else:
            ready = hub_auto._probe_ready(
                connect_timeout=2.0,
                read_timeout=4.0,
            )
        if ready:
            return AutoFallbackOCRBackend(
                hub_auto,
                fallback_factory=fallback_factory,
                cache_key=cache_key,
            )
    except Exception:
        pass

    hub_auto.close()
    _mark_negative_cache(cache_key)
    return fallback_factory()


__all__ = [
    "AutoFallbackOCRBackend",
    "CLIENT_NAME",
    "DEFAULT_OCR_HUB_PORT",
    "DEFAULT_OCR_HUB_URL",
    "OCRHubBackend",
    "OFFICIAL_OCR_HUB_URL",
    "OHP_PROTOCOL_KEY",
    "OHP_VERSION",
    "clear_ocr_hub_probe_cache",
    "compute_handshake_proof",
    "derive_session_key",
    "parse_ocr_hub_endpoint",
    "probe_ocr_hub",
    "resolve_ocr_backend",
    "sign_request_headers",
]
