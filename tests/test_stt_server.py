"""Local STT HTTP host tests (no real model or network beyond loopback)."""

from __future__ import annotations

import http.client
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from recorder_desktop.core import transcribe as transcribe_module
from recorder_desktop.core.stt_server import (
    ENDPOINT_PATH,
    STATE_ERROR,
    STATE_RUNNING,
    STATE_STOPPED,
    SttHost,
    generate_api_key,
    validate_bind_host,
)
from recorder_desktop.core.transcribe import AsrUnavailable, LocalAsr


def make_wav(frames: int = 1600) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * frames)
    return out.getvalue()


WAV = make_wav()


def make_multipart(
    *,
    file_bytes: bytes = WAV,
    filename: str = "录音 (1).wav",
    model: str | None = "sensevoice",
    language: str | None = "zh",
    response_format: str | None = "json",
    boundary: str = "----RecorderTestBoundary7MA4YWxkTrZu0gW",
) -> tuple[bytes, str]:
    chunks: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii")
        )
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")

    if model is not None:
        add_field("model", model)
    chunks.append(f"--{boundary}\r\n".encode("ascii"))
    chunks.append(
        (
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(b"\r\n")
    if language is not None:
        add_field("language", language)
    if response_format is not None:
        add_field("response_format", response_format)
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class FakeAsr:
    def __init__(self) -> None:
        self.preload_calls = 0
        self.calls: list[dict] = []
        self.reply = "你好，世界"
        self.fail_preload: BaseException | None = None

    def preload(self) -> None:
        self.preload_calls += 1
        if self.fail_preload is not None:
            raise self.fail_preload

    def transcribe(self, path: Path, *, language: str | None = None) -> dict:
        data = Path(path).read_bytes()
        self.calls.append(
            {
                "path": Path(path),
                "dirname": Path(path).parent,
                "data": data,
                "language": language,
            }
        )
        if language == "xx":
            raise ValueError("language=xx not supported")
        return {"text": self.reply}


class SttServerProtocolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeAsr()
        self.statuses = []
        self.records = []
        self.host = SttHost(
            self.fake,
            on_status=self.statuses.append,
            on_request=self.records.append,
        )
        self.key = "test-secret-key"
        self.host.start("127.0.0.1", 0, self.key)
        self.assertTrue(
            wait_for(lambda: self.host.status_snapshot().state == STATE_RUNNING),
            self.statuses,
        )
        parts = urlsplit(self.host.status_snapshot().endpoint)
        self.hostname = parts.hostname or "127.0.0.1"
        self.port = parts.port
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        self.host.stop(wait=True)

    def request(
        self,
        method: str = "POST",
        path: str = ENDPOINT_PATH,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, bytes, dict[str, str]]:
        conn = http.client.HTTPConnection(
            self.hostname, self.port, timeout=timeout
        )
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def post_audio(
        self,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
        auth: str | None = "valid",
        path: str = ENDPOINT_PATH,
    ) -> tuple[int, bytes, dict[str, str]]:
        if body is None:
            body, content_type = make_multipart()
        headers = {
            "Content-Type": content_type or "multipart/form-data; boundary=x",
            "Content-Length": str(len(body)),
        }
        if auth == "valid":
            headers["Authorization"] = f"Bearer {self.key}"
        elif auth is not None:
            headers["Authorization"] = auth
        return self.request("POST", path, body=body, headers=headers)

    def test_valid_android_shaped_upload(self) -> None:
        body, content_type = make_multipart()
        status, raw, _ = self.post_audio(body=body, content_type=content_type)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw), {"text": "你好，世界"})
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.fake.preload_calls, 1)
        call = self.fake.calls[0]
        self.assertEqual(call["data"], WAV)
        self.assertEqual(call["language"], "zh")
        self.assertEqual(call["path"].suffix, ".wav")
        self.assertFalse(call["dirname"].exists(), "request temp dir should be cleaned")
        self.assertTrue(self.records)
        record = self.records[-1]
        self.assertTrue(record.ok)
        self.assertEqual(record.status, 200)
        self.assertEqual(record.chars, 5)
        self.assertEqual(record.filename, "录音 (1).wav")
        self.assertNotIn(self.key, repr(record))

    def test_empty_transcript_is_success_with_empty_text(self) -> None:
        self.fake.reply = "   "
        status, raw, _ = self.post_audio()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"text": ""})

    def test_http_connection_can_be_reused_for_two_uploads(self) -> None:
        body, content_type = make_multipart()
        conn = http.client.HTTPConnection(self.hostname, self.port, timeout=5)
        try:
            for _ in range(2):
                conn.request(
                    "POST",
                    ENDPOINT_PATH,
                    body=body,
                    headers={
                        "Authorization": f"Bearer {self.key}",
                        "Content-Type": content_type,
                    },
                )
                response = conn.getresponse()
                raw = response.read()
                self.assertEqual(response.status, 200, raw)
                self.assertEqual(json.loads(raw), {"text": "你好，世界"})
        finally:
            conn.close()
        self.assertEqual(len(self.fake.calls), 2)

    def test_auth_missing_wrong_and_malformed(self) -> None:
        for auth in (None, "Bearer wrong", "Basic abc", "Bearer"):
            with self.subTest(auth=auth):
                status, raw, _ = self.post_audio(auth=auth)
                self.assertEqual(status, 401)
                error = json.loads(raw)["error"]
                self.assertEqual(error["type"], "invalid_api_key")
        self.assertEqual(self.fake.calls, [])

    def test_wrong_path_and_method(self) -> None:
        status, raw, _ = self.post_audio(path="/v1/models")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(raw)["error"]["type"], "not_found")
        status, raw, _ = self.request(
            "GET",
            ENDPOINT_PATH,
            headers={"Authorization": f"Bearer {self.key}"},
        )
        self.assertEqual(status, 405)
        self.assertEqual(json.loads(raw)["error"]["type"], "method_not_allowed")

    def test_request_validation_errors(self) -> None:
        wrong_ct = self.post_audio(
            body=b"{}", content_type="application/json", auth="valid"
        )
        self.assertEqual(wrong_ct[0], 415)

        no_model = make_multipart(model=None)
        response = self.post_audio(body=no_model[0], content_type=no_model[1])
        self.assertEqual(response[0], 400)
        self.assertIn("model", json.loads(response[1])["error"]["message"])

        bad_format = make_multipart(response_format="verbose_json")
        response = self.post_audio(body=bad_format[0], content_type=bad_format[1])
        self.assertEqual(response[0], 400)
        self.assertIn("response_format", json.loads(response[1])["error"]["message"])

        bad_audio = make_multipart(file_bytes=b"not a wav")
        response = self.post_audio(body=bad_audio[0], content_type=bad_audio[1])
        self.assertEqual(response[0], 415)
        self.assertEqual(json.loads(response[1])["error"]["type"], "unsupported_audio")

        bad_lang = make_multipart(language="xx")
        calls_before = len(self.fake.calls)
        response = self.post_audio(body=bad_lang[0], content_type=bad_lang[1])
        self.assertEqual(response[0], 400)
        self.assertEqual(len(self.fake.calls), calls_before + 1)
        self.assertEqual(self.fake.calls[-1]["language"], "xx")

    def test_body_too_large_returns_413(self) -> None:
        host = SttHost(FakeAsr(), max_upload_bytes=512)
        host.start("127.0.0.1", 0, self.key)
        self.addCleanup(host.stop)
        self.assertTrue(
            wait_for(lambda: host.status_snapshot().state == STATE_RUNNING)
        )
        parts = urlsplit(host.status_snapshot().endpoint)
        body, ctype = make_multipart()
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
        try:
            conn.request(
                "POST",
                ENDPOINT_PATH,
                body=body,
                headers={
                    "Authorization": f"Bearer {self.key}",
                    "Content-Type": ctype,
                },
            )
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.status, 413, raw)
            self.assertEqual(json.loads(raw)["error"]["type"], "request_too_large")
        finally:
            conn.close()

    def test_stop_releases_port(self) -> None:
        self.host.stop(wait=True)
        self.assertEqual(self.host.status_snapshot().state, STATE_STOPPED)
        self.assertIsNone(self.host._server)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", self.port))

    def test_stop_while_loading_never_opens_socket(self) -> None:
        fake = BlockingPreloadAsr()
        host = SttHost(fake)
        self.addCleanup(host.stop)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        host.start("127.0.0.1", port, "key")
        self.assertTrue(fake.entered.wait(timeout=3))
        host.stop(wait=False)
        fake.release.set()
        self.assertTrue(wait_for(lambda: not fake.thread_alive(), timeout=3))
        self.assertEqual(host.status_snapshot().state, STATE_STOPPED)
        self.assertIsNone(host._server)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)

    def test_large_audio_with_boundary_like_bytes_round_trips(self) -> None:
        boundary = "----RecorderTestBoundary7MA4YWxkTrZu0gW"
        payload = bytearray(WAV[:44])
        payload.extend(b"\r\n--" + boundary.encode("ascii") + b"X")
        payload.extend(b"\x11" * (64 * 1024 - 5 - len(payload)))
        self.assertEqual(len(payload), 64 * 1024 - 5)
        body, content_type = make_multipart(file_bytes=bytes(payload), boundary=boundary)
        status, raw, _ = self.post_audio(body=body, content_type=content_type)
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.fake.calls[-1]["data"], bytes(payload))

    def test_preload_failure_becomes_error_without_listening(self) -> None:
        fake = FakeAsr()
        fake.fail_preload = AsrUnavailable("model is not available")
        host = SttHost(fake)
        self.addCleanup(host.stop)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        host.start("127.0.0.1", port, "key")
        self.assertTrue(wait_for(lambda: host.status_snapshot().state == STATE_ERROR))
        status = host.status_snapshot()
        self.assertIn("model is not available", status.error)
        self.assertIsNone(host._server)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0)

    def test_helpers(self) -> None:
        self.assertTrue(validate_bind_host("127.0.0.1"))
        self.assertTrue(validate_bind_host("192.168.1.50"))
        self.assertTrue(validate_bind_host("10.0.0.8"))
        self.assertFalse(validate_bind_host("0.0.0.0"))
        self.assertFalse(validate_bind_host("8.8.8.8"))
        self.assertFalse(validate_bind_host("localhost"))
        self.assertTrue(generate_api_key())
        self.assertNotEqual(generate_api_key(), generate_api_key())


class SlowAsr(FakeAsr):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.guard = threading.Lock()
        self.active = 0
        self.peak = 0
        self.counter = 0

    def transcribe(self, path: Path, *, language: str | None = None) -> dict:
        with self.guard:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.counter += 1
            number = self.counter
        self.entered.set()
        try:
            self.release.wait(timeout=5)
            return {"text": f"result-{number}"}
        finally:
            with self.guard:
                self.active -= 1


class SttServerQueueTest(unittest.TestCase):
    def test_requests_are_serialized_and_bounded(self) -> None:
        fake = SlowAsr()
        records = []
        host = SttHost(fake, on_request=records.append, max_queue=1)
        self.addCleanup(host.stop)
        host.start("127.0.0.1", 0, "key")
        self.assertTrue(wait_for(lambda: host.status_snapshot().state == STATE_RUNNING))
        parts = urlsplit(host.status_snapshot().endpoint)
        hostname, port = parts.hostname, parts.port

        def post() -> tuple[int, bytes]:
            body, ctype = make_multipart()
            conn = http.client.HTTPConnection(hostname, port, timeout=5)
            try:
                conn.request(
                    "POST",
                    ENDPOINT_PATH,
                    body=body,
                    headers={
                        "Authorization": "Bearer key",
                        "Content-Type": ctype,
                    },
                )
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()

        results: list[tuple[int, bytes]] = []
        first = threading.Thread(target=lambda: results.append(post()))
        first.start()
        self.assertTrue(fake.entered.wait(timeout=3), "first request never reached ASR")
        second = threading.Thread(target=lambda: results.append(post()))
        second.start()
        self.assertTrue(
            wait_for(lambda: host._server._jobs.qsize() == 1),
            "second request was not queued",
        )
        third_status, third_raw = post()
        self.assertEqual(third_status, 429, third_raw)
        fake.release.set()
        first.join(timeout=3)
        second.join(timeout=3)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(len(results), 2)
        for status, raw in results:
            self.assertEqual(status, 200, raw)
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.peak, 1)
        self.assertEqual(len(records), 3)
        self.assertTrue(records[-1].ok)


class BlockingPreloadAsr(FakeAsr):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def preload(self) -> None:
        self.preload_calls += 1
        self.entered.set()
        self.release.wait(timeout=5)
        self.finished.set()

    def thread_alive(self) -> bool:
        if not self.finished.is_set():
            return True
        # Let the startup thread observe the changed generation and return.
        time.sleep(0.05)
        return False


class SharedEngineSerializationTest(unittest.TestCase):
    def test_auto_import_and_server_share_engine_lock(self) -> None:
        lock = threading.Lock()
        active = 0
        peak = 0

        def fake_transcribe(path, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.08)
            with lock:
                active -= 1
            return {"text": "ok"}

        with tempfile.TemporaryDirectory() as td:
            asr = LocalAsr(td)
            with mock.patch.object(
                transcribe_module._asr,
                "transcribe_file_sync",
                side_effect=fake_transcribe,
            ) as patched:
                errors = []

                def call() -> None:
                    try:
                        asr.transcribe(Path("fake.wav"))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)

                threads = [threading.Thread(target=call) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=3)
                self.assertEqual(errors, [])
                self.assertEqual(patched.call_count, 2)
                self.assertEqual(peak, 1)


if __name__ == "__main__":
    unittest.main()
