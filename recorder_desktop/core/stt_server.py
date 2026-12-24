"""Local OpenAI-compatible STT HTTP host for the Android recorder app.

The server has no Qt dependency so it can be exercised with ordinary unit
tests.  Qt code talks to :class:`SttHost`, which owns the worker lifecycle and
publishes immutable status/request snapshots for the UI.

Only the subset Android needs is implemented: multipart WAV uploads to
``POST /v1/audio/transcriptions`` with Bearer authentication and a JSON
``{"text": ...}`` response.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import queue
import secrets
import shutil
import socket
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import Message
from email.parser import BytesParser
from email.policy import default as _email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from .transcribe import AsrUnavailable, LocalAsr

log = logging.getLogger("recorder_desktop.stt_server")

ENDPOINT_PATH = "/v1/audio/transcriptions"
DEFAULT_PORT = 8765
DEFAULT_MAX_UPLOAD_BYTES = 128 * 1024 * 1024
DEFAULT_MAX_QUEUE = 4
DEFAULT_REQUEST_TIMEOUT_S = 175.0
MAX_HEADER_BYTES = 64 * 1024
MAX_FIELD_BYTES = 64 * 1024
MAX_HISTORY = 50

STATE_STOPPED = "stopped"
STATE_STARTING = "starting"
STATE_RUNNING = "running"
STATE_ERROR = "error"


@dataclass(frozen=True)
class HostStatus:
    state: str = STATE_STOPPED
    error: str = ""
    endpoint: str = ""


@dataclass(frozen=True)
class RequestRecord:
    timestamp: str
    client: str
    filename: str
    status: int
    ok: bool
    duration_ms: int
    chars: int = 0
    error: str = ""


class _HttpFailure(Exception):
    def __init__(
        self,
        status: int,
        error_type: str,
        message: str,
        *,
        close: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.message = message
        self.close = close


def generate_api_key() -> str:
    """Return a fresh URL-safe key that Android can store as its API key."""
    return secrets.token_urlsafe(24)


def validate_bind_host(host: str) -> bool:
    """Accept a concrete loopback/private IPv4 address, never ``0.0.0.0``."""
    try:
        addr = ipaddress.ip_address(host.strip())
    except ValueError:
        return False
    if addr.version != 4 or addr.is_unspecified:
        return False
    return addr.is_loopback or addr.is_private or addr.is_link_local


def local_ipv4_addresses() -> list[str]:
    """Discover concrete local IPv4 addresses suitable for the settings combo."""
    found: set[str] = {"127.0.0.1"}
    try:
        for info in socket.getaddrinfo(
            socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM
        ):
            ip = str(info[4][0])
            if validate_bind_host(ip):
                found.add(ip)
    except OSError:
        pass
    # UDP connect only asks the OS for the preferred source address; it sends
    # no packets.  This catches hosts whose adapter address is not in the
    # hostname's getaddrinfo() result.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            ip = str(probe.getsockname()[0])
            if validate_bind_host(ip):
                found.add(ip)
    except OSError:
        pass
    return sorted(found, key=lambda item: (item == "127.0.0.1", item))


def _endpoint(host: str, port: int) -> str:
    return f"http://{host}:{port}{ENDPOINT_PATH}"


def _short_error(exc: BaseException) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    line = text.splitlines()[0].strip()
    return "".join(ch if ch.isprintable() else " " for ch in line)[:240]


def _safe_filename(value: str | None) -> str:
    raw = (value or "audio.wav").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch if ch.isprintable() else " " for ch in raw).strip()
    return cleaned[:160] or "audio.wav"


@dataclass
class _MultipartUpload:
    fields: dict[str, str]
    filename: str | None
    path: Path | None
    size: int


def _write_part_until_boundary(
    fp: BinaryIO,
    write: Callable[[memoryview], None],
    boundary: bytes,
) -> bool:
    """Copy one multipart part to ``write``; return True after the final part."""
    marker = b"\r\n--" + boundary
    buf = bytearray()
    while True:
        chunk = fp.read(64 * 1024)
        if not chunk:
            raise _HttpFailure(400, "invalid_multipart", "Malformed multipart body.")
        buf.extend(chunk)
        while True:
            idx = buf.find(marker)
            if idx < 0:
                keep = max(0, len(buf) - (len(marker) - 1))
                if keep:
                    write(memoryview(buf)[:keep])
                    del buf[:keep]
                break
            suffix_at = idx + len(marker)
            if len(buf) < suffix_at + 2:
                # Need both suffix bytes before deciding whether this is a
                # delimiter or bytes that merely look like one.
                break
            suffix = bytes(buf[suffix_at : suffix_at + 2])
            if suffix not in (b"\r\n", b"--"):
                # Not a delimiter.  Keep scanning; emit through the leading
                # CRLF so the remaining bytes cannot accidentally match at the
                # same position again.
                write(memoryview(buf)[: idx + 2])
                del buf[: idx + 2]
                continue
            if idx:
                write(memoryview(buf)[:idx])
            del buf[: suffix_at + 2]
            if suffix == b"--":
                return True
            # After a delimiter the raw temp file may be ahead due to read
            # buffering.  Rewind the unread bytes so readline() can read the
            # next part's headers.
            if buf:
                fp.seek(fp.tell() - len(buf))
            return False


def _parse_multipart_body(
    body_path: Path,
    boundary: str,
    workdir: Path,
) -> _MultipartUpload:
    boundary_bytes = boundary.encode("ascii")
    fields: dict[str, str] = {}
    file_path: Path | None = None
    filename: str | None = None
    file_size = 0

    with body_path.open("rb") as fp:
        first = fp.readline(MAX_HEADER_BYTES + 1)
        if len(first) > MAX_HEADER_BYTES or first.rstrip(b"\r\n") != b"--" + boundary_bytes:
            raise _HttpFailure(400, "invalid_multipart", "Malformed multipart body.")
        while True:
            header_lines: list[bytes] = []
            header_total = 0
            while True:
                line = fp.readline(MAX_HEADER_BYTES + 1)
                if len(line) > MAX_HEADER_BYTES:
                    raise _HttpFailure(400, "invalid_multipart", "Malformed multipart body.")
                if not line:
                    raise _HttpFailure(400, "invalid_multipart", "Malformed multipart body.")
                header_total += len(line)
                if header_total > MAX_HEADER_BYTES:
                    raise _HttpFailure(400, "invalid_multipart", "Malformed multipart body.")
                if line in (b"\r\n", b"\n"):
                    break
                header_lines.append(line.rstrip(b"\r\n"))
            if not header_lines:
                raise _HttpFailure(400, "invalid_multipart", "Malformed multipart body.")
            try:
                headers = BytesParser(policy=_email_policy).parsebytes(
                    b"\r\n".join(header_lines) + b"\r\n\r\n"
                )
            except Exception as exc:  # noqa: BLE001 - parser raises several types
                raise _HttpFailure(
                    400, "invalid_multipart", "Malformed multipart headers."
                ) from exc
            if headers.get_content_disposition() != "form-data":
                raise _HttpFailure(400, "invalid_multipart", "Malformed multipart headers.")
            name = headers.get_param("name", header="content-disposition")
            if not isinstance(name, str) or not name:
                raise _HttpFailure(400, "invalid_multipart", "Multipart field has no name.")

            if name == "file":
                if file_path is not None:
                    raise _HttpFailure(
                        400, "invalid_multipart", "Only one audio file is allowed."
                    )
                file_path = workdir / "upload.wav"
                filename = headers.get_filename() or "audio.wav"
                with file_path.open("wb") as out:
                    final = _write_part_until_boundary(fp, out.write, boundary_bytes)
                    file_size = out.tell()
            else:
                data = bytearray()
                part_total = 0

                def _append(view: memoryview) -> None:
                    nonlocal part_total
                    part_total += len(view)
                    if part_total > MAX_FIELD_BYTES:
                        raise _HttpFailure(
                            400, "invalid_request", "Multipart form field is too large."
                        )
                    data.extend(view)

                final = _write_part_until_boundary(fp, _append, boundary_bytes)
                try:
                    fields[name] = bytes(data).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise _HttpFailure(
                        400, "invalid_request", "Multipart form field is not valid UTF-8."
                    ) from exc
            if final:
                break

    return _MultipartUpload(
        fields=fields,
        filename=filename,
        path=file_path,
        size=file_size,
    )


def _is_wav(path: Path) -> bool:
    try:
        with path.open("rb") as fp:
            head = fp.read(12)
    except OSError:
        return False
    return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"


@dataclass
class _Job:
    path: Path
    cleanup_dir: Path
    language: str | None
    done: threading.Event = field(default_factory=threading.Event)
    cancelled: threading.Event = field(default_factory=threading.Event)
    text: str | None = None
    error_status: int = 0
    error_type: str = ""
    error_message: str = ""


class _SttHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _SttRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RecorderDesktopSTT/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Request outcomes are published through RequestRecord; never print
        # default access logs (and therefore never accidentally print tokens).
        log.debug("stt http: " + format, *args)

    @property
    def service(self) -> _RunningServer:
        return self.server.service  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_PUT(self) -> None:  # noqa: N802
        self._handle()

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _send_error_json(
        self, status: int, error_type: str, message: str
    ) -> None:
        headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
        self._send_json(
            status,
            {"error": {"type": error_type, "message": message}},
            extra_headers=headers,
        )

    def _check_auth(self) -> None:
        provided = self.headers.get("Authorization", "")
        parts = provided.split(None, 1)
        valid = (
            len(parts) == 2
            and parts[0].lower() == "bearer"
            and hmac.compare_digest(parts[1].strip(), self.service.api_key)
        )
        if not valid:
            raise _HttpFailure(401, "invalid_api_key", "Invalid or missing API key.")

    def _multipart_boundary(self) -> str:
        content_type = self.headers.get("Content-Type", "")
        msg = Message()
        msg["content-type"] = content_type
        if msg.get_content_type() != "multipart/form-data":
            raise _HttpFailure(
                415,
                "unsupported_media_type",
                "Content-Type must be multipart/form-data.",
            )
        boundary = msg.get_param("boundary")
        if not isinstance(boundary, str) or not boundary:
            raise _HttpFailure(400, "invalid_request", "Multipart boundary is missing.")
        try:
            boundary.encode("ascii")
        except UnicodeEncodeError as exc:
            raise _HttpFailure(400, "invalid_request", "Multipart boundary is invalid.") from exc
        return boundary

    def _content_length(self) -> int:
        raw = self.headers.get("Content-Length")
        if raw is None:
            raise _HttpFailure(
                411,
                "length_required",
                "Content-Length header is required.",
            )
        try:
            length = int(raw)
        except ValueError as exc:
            raise _HttpFailure(400, "invalid_request", "Invalid Content-Length header.") from exc
        if length <= 0:
            raise _HttpFailure(400, "invalid_request", "Request body is empty.")
        return length

    def _drain_oversize_body(self, length: int) -> None:
        """Drain modest oversize uploads before closing.

        On Windows, closing a socket with unread request bytes can turn the
        close into a TCP reset and discard the 413 response.  Draining a small
        bounded amount lets normal clients (including Android's OkHttp) see the
        useful error.  Very large uploads are stopped immediately instead.
        """
        if length > 8 * 1024 * 1024:
            return
        remaining = length
        try:
            self.connection.settimeout(1.0)
            while remaining:
                chunk = self.rfile.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _read_body(self, target: Path, length: int) -> None:
        remaining = length
        with target.open("wb") as out:
            while remaining:
                chunk = self.rfile.read(min(64 * 1024, remaining))
                if not chunk:
                    raise _HttpFailure(
                        400, "incomplete_body", "Incomplete request body."
                    )
                out.write(chunk)
                remaining -= len(chunk)

    def _handle(self) -> None:
        started = time.monotonic()
        client = str(self.client_address[0]) if self.client_address else "?"
        filename = "—"
        workdir: Path | None = None
        submitted = False
        body_consumed = False
        status = 500
        ok = False
        error = ""
        chars = 0

        try:
            if urlsplit(self.path).path != ENDPOINT_PATH:
                raise _HttpFailure(
                    404,
                    "not_found",
                    f"Unknown endpoint. Use POST {ENDPOINT_PATH}.",
                )
            if self.command != "POST":
                raise _HttpFailure(405, "method_not_allowed", "Use POST for this endpoint.")
            self._check_auth()
            boundary = self._multipart_boundary()
            length = self._content_length()
            if length > self.service.max_upload_bytes:
                self._drain_oversize_body(length)
                raise _HttpFailure(
                    413,
                    "request_too_large",
                    "Audio upload is too large.",
                )

            workdir = Path(tempfile.mkdtemp(prefix="recorder-stt-"))
            raw_path = workdir / "request.body"
            self._read_body(raw_path, length)
            body_consumed = True

            upload = _parse_multipart_body(raw_path, boundary, workdir)
            try:
                raw_path.unlink()
            except OSError:
                pass
            filename = _safe_filename(upload.filename)
            fields = upload.fields
            if not (fields.get("model") or "").strip():
                raise _HttpFailure(400, "invalid_request", "Missing model field.")
            response_format = (fields.get("response_format") or "json").strip().lower()
            if response_format != "json":
                raise _HttpFailure(
                    400,
                    "invalid_request",
                    "Only response_format=json is supported.",
                )
            if upload.path is None:
                raise _HttpFailure(400, "invalid_request", "Missing audio file field 'file'.")
            if upload.size < 44 or not _is_wav(upload.path):
                raise _HttpFailure(
                    415,
                    "unsupported_audio",
                    "Only valid WAV audio files are supported.",
                )

            language = (fields.get("language") or "").strip() or None
            job = _Job(path=upload.path, cleanup_dir=workdir, language=language)
            if not self.service.submit(job):
                shutil.rmtree(workdir, ignore_errors=True)
                workdir = None
                raise _HttpFailure(
                    429,
                    "server_busy",
                    "STT server is busy. Please retry shortly.",
                )
            submitted = True

            deadline = time.monotonic() + self.service.request_timeout_s
            while not job.done.wait(0.1):
                if self.service.is_closing():
                    job.cancelled.set()
                    raise _HttpFailure(
                        503,
                        "server_stopping",
                        "STT server is stopping.",
                    )
                if time.monotonic() >= deadline:
                    job.cancelled.set()
                    raise _HttpFailure(
                        503,
                        "transcription_timeout",
                        "Transcription timed out. Try a shorter recording.",
                    )
            if job.error_status:
                raise _HttpFailure(
                    job.error_status,
                    job.error_type or "transcription_error",
                    job.error_message or "Transcription failed.",
                )
            text = job.text or ""
            self._send_json(200, {"text": text})
            status = 200
            ok = True
            chars = len(text)
        except _HttpFailure as exc:
            status = exc.status
            error = exc.message
            if not body_consumed:
                self.close_connection = True
            try:
                self._send_error_json(exc.status, exc.error_type, exc.message)
            except OSError:
                pass
        except (BrokenPipeError, ConnectionError):
            status = 499
            error = "Client disconnected."
        except Exception:  # noqa: BLE001
            log.exception("Unhandled STT server error")
            status = 500
            error = "Internal server error."
            try:
                self._send_error_json(500, "server_error", error)
            except OSError:
                pass
        finally:
            if not body_consumed:
                self.close_connection = True
            if not submitted and workdir is not None:
                shutil.rmtree(workdir, ignore_errors=True)
            self.service.record(
                RequestRecord(
                    timestamp=time.strftime("%H:%M:%S"),
                    client=client,
                    filename=filename,
                    status=status,
                    ok=ok,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    chars=chars,
                    error=error,
                )
            )


class _RunningServer:
    def __init__(
        self,
        asr: LocalAsr,
        host: str,
        port: int,
        api_key: str,
        *,
        max_upload_bytes: int,
        max_queue: int,
        request_timeout_s: float,
        on_record: Callable[[RequestRecord], None],
    ) -> None:
        self._asr = asr
        self.api_key = api_key
        self.max_upload_bytes = max_upload_bytes
        self.request_timeout_s = request_timeout_s
        self._on_record = on_record
        self._closing = threading.Event()
        self._jobs: queue.Queue[_Job] = queue.Queue(maxsize=max_queue)
        self._httpd = _SttHTTPServer((host, port), _SttRequestHandler)
        self._httpd.service = self  # type: ignore[attr-defined]
        bound_host, bound_port = self._httpd.server_address[:2]
        self.endpoint = _endpoint(str(bound_host), int(bound_port))
        self._worker = threading.Thread(
            target=self._infer_loop,
            name="recorder-stt-worker",
            daemon=True,
        )
        self._server_thread = threading.Thread(
            target=self._serve_loop,
            name="recorder-stt-http",
            daemon=True,
        )
        self._worker.start()
        self._server_thread.start()

    def is_closing(self) -> bool:
        return self._closing.is_set()

    def submit(self, job: _Job) -> bool:
        if self._closing.is_set():
            return False
        try:
            self._jobs.put_nowait(job)
        except queue.Full:
            return False
        return True

    def record(self, item: RequestRecord) -> None:
        try:
            self._on_record(item)
        except Exception:  # noqa: BLE001
            log.exception("STT request callback failed")

    def _serve_loop(self) -> None:
        try:
            self._httpd.serve_forever(poll_interval=0.1)
        except Exception:  # noqa: BLE001
            log.exception("STT HTTP loop stopped unexpectedly")

    def _finish_job(self, job: _Job) -> None:
        shutil.rmtree(job.cleanup_dir, ignore_errors=True)
        job.done.set()

    def _infer_loop(self) -> None:
        try:
            while not self._closing.is_set():
                try:
                    job = self._jobs.get(timeout=0.1)
                except queue.Empty:
                    continue
                if self._closing.is_set() or job.cancelled.is_set():
                    if job.error_status == 0:
                        job.error_status = 503
                        job.error_type = "server_stopping"
                        job.error_message = "STT server is stopping."
                    self._finish_job(job)
                    continue
                try:
                    try:
                        result = self._asr.transcribe(
                            job.path, language=job.language
                        )
                        job.text = str(result.get("text") or "").strip()
                    except AsrUnavailable as exc:
                        job.error_status = 503
                        job.error_type = "engine_unavailable"
                        job.error_message = _short_error(exc) or "ASR engine unavailable."
                    except ValueError as exc:
                        job.error_status = 400
                        job.error_type = "invalid_request"
                        job.error_message = _short_error(exc)
                    except Exception:  # noqa: BLE001
                        log.exception("STT inference failed")
                        job.error_status = 500
                        job.error_type = "transcription_error"
                        job.error_message = "Local transcription failed."
                finally:
                    self._finish_job(job)
        finally:
            while True:
                try:
                    pending = self._jobs.get_nowait()
                except queue.Empty:
                    break
                pending.cancelled.set()
                pending.error_status = 503
                pending.error_type = "server_stopping"
                pending.error_message = "STT server is stopping."
                self._finish_job(pending)

    def close(self, *, wait: bool = True) -> None:
        if self._closing.is_set():
            return
        self._closing.set()
        try:
            self._httpd.shutdown()
        except Exception:  # noqa: BLE001
            log.debug("STT HTTP shutdown raised", exc_info=True)
        self._httpd.server_close()
        self._server_thread.join(timeout=2.0 if wait else 0.0)
        self._worker.join(timeout=2.0 if wait else 0.0)


class SttHost:
    """Threaded host lifecycle shared by the desktop UI and unit tests."""

    def __init__(
        self,
        asr: LocalAsr,
        *,
        on_status: Callable[[HostStatus], None] | None = None,
        on_request: Callable[[RequestRecord], None] | None = None,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        max_queue: int = DEFAULT_MAX_QUEUE,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ) -> None:
        self._asr = asr
        self._on_status = on_status
        self._on_request = on_request
        self._max_upload_bytes = max_upload_bytes
        self._max_queue = max_queue
        self._request_timeout_s = request_timeout_s
        self._lock = threading.RLock()
        self._generation = 0
        self._state = STATE_STOPPED
        self._error = ""
        self._endpoint = ""
        self._server: _RunningServer | None = None
        self._history: deque[RequestRecord] = deque(maxlen=MAX_HISTORY)

    def set_callbacks(
        self,
        on_status: Callable[[HostStatus], None] | None = None,
        on_request: Callable[[RequestRecord], None] | None = None,
    ) -> None:
        with self._lock:
            self._on_status = on_status
            self._on_request = on_request

    def status_snapshot(self) -> HostStatus:
        with self._lock:
            return HostStatus(self._state, self._error, self._endpoint)

    def history_snapshot(self) -> list[RequestRecord]:
        with self._lock:
            return list(self._history)

    def _publish_status(
        self,
        snapshot: HostStatus,
        callback: Callable[[HostStatus], None] | None,
    ) -> None:
        if callback is None:
            return
        try:
            callback(snapshot)
        except Exception:  # noqa: BLE001
            log.exception("STT status callback failed")

    def _publish_request(self, record: RequestRecord) -> None:
        with self._lock:
            self._history.append(record)
            callback = self._on_request
        if callback is not None:
            try:
                callback(record)
            except Exception:  # noqa: BLE001
                log.exception("STT request callback failed")

    def start(self, host: str, port: int, api_key: str) -> None:
        host = host.strip()
        api_key = api_key.strip()
        if not validate_bind_host(host):
            raise ValueError("listen address must be a loopback or private IPv4 address")
        if not (0 <= int(port) <= 65535):
            raise ValueError("port must be between 0 and 65535")
        if not api_key:
            raise ValueError("API key is required")
        with self._lock:
            if self._state in (STATE_STARTING, STATE_RUNNING):
                raise RuntimeError("STT server is already active")
            self._generation += 1
            generation = self._generation
            self._state = STATE_STARTING
            self._error = ""
            self._endpoint = _endpoint(host, int(port))
            callback = self._on_status
            snapshot = HostStatus(self._state, self._error, self._endpoint)
        self._publish_status(snapshot, callback)
        threading.Thread(
            target=self._bring_up,
            args=(generation, host, int(port), api_key),
            name="recorder-stt-start",
            daemon=True,
        ).start()

    def _bring_up(self, generation: int, host: str, port: int, api_key: str) -> None:
        try:
            self._asr.preload()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                if generation != self._generation:
                    return
                self._state = STATE_ERROR
                self._error = _short_error(exc)
                callback = self._on_status
                snapshot = HostStatus(self._state, self._error, self._endpoint)
            self._publish_status(snapshot, callback)
            return
        with self._lock:
            if generation != self._generation:
                return

        candidate: _RunningServer | None = None
        try:
            candidate = _RunningServer(
                self._asr,
                host,
                port,
                api_key,
                max_upload_bytes=self._max_upload_bytes,
                max_queue=self._max_queue,
                request_timeout_s=self._request_timeout_s,
                on_record=self._publish_request,
            )
            with self._lock:
                if generation != self._generation:
                    snapshot = None
                else:
                    self._server = candidate
                    self._state = STATE_RUNNING
                    self._error = ""
                    self._endpoint = candidate.endpoint
                    callback = self._on_status
                    snapshot = HostStatus(self._state, self._error, self._endpoint)
            if snapshot is None:
                candidate.close(wait=False)
            else:
                self._publish_status(snapshot, callback)
        except Exception as exc:  # noqa: BLE001
            if candidate is not None:
                candidate.close(wait=False)
            log.warning("Could not start STT server on %s:%s: %s", host, port, exc)
            with self._lock:
                if generation != self._generation:
                    return
                self._state = STATE_ERROR
                self._error = _short_error(exc)
                callback = self._on_status
                snapshot = HostStatus(self._state, self._error, self._endpoint)
            self._publish_status(snapshot, callback)

    def stop(self, *, wait: bool = True) -> None:
        with self._lock:
            self._generation += 1
            server = self._server
            self._server = None
            was_active = self._state != STATE_STOPPED or self._endpoint != ""
            self._state = STATE_STOPPED
            self._error = ""
            self._endpoint = ""
            callback = self._on_status
            snapshot = HostStatus(self._state, self._error, self._endpoint)
        if server is not None:
            server.close(wait=wait)
        if was_active:
            self._publish_status(snapshot, callback)


__all__ = [
    "DEFAULT_PORT",
    "DEFAULT_REQUEST_TIMEOUT_S",
    "ENDPOINT_PATH",
    "HostStatus",
    "RequestRecord",
    "STATE_ERROR",
    "STATE_RUNNING",
    "STATE_STARTING",
    "STATE_STOPPED",
    "SttHost",
    "generate_api_key",
    "local_ipv4_addresses",
    "validate_bind_host",
]
