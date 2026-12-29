"""Offline unit and local-fixture tests for multi-mode CDP runtime, profiles, uploads, and telemetry."""

from __future__ import annotations

import base64
import http.server
import io
import json
import stat
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from websockets.sync.server import serve as ws_serve

from jev_ultrafast import agent as agent_mod
from jev_ultrafast import model
from jev_ultrafast.browser import Browser, StalePage, browser_operation, fingerprint, resolve_browser_mode
from jev_ultrafast.cdp_client import CDPClient, CDPError, ManagedChromium, find_chromium_binary, resolve_cdp_ws_url
from jev_ultrafast.fixtures import resolve_fixture_path, resolve_fixture_paths
from jev_ultrafast.profiles import (
    load_storage_state,
    profile_state_path,
    save_storage_state,
    validate_profile_id,
)
from jev_ultrafast.telemetry import TelemetryCollector, summarize_media_readiness

# Minimal valid 1x1 transparent PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class MockCDPServer:
    """In-process WebSocket server mimicking Chrome DevTools Protocol."""

    def __init__(self, handler):
        self.handler = handler
        self.received: list[dict] = []
        self._connections: list = []
        self._lock = threading.Lock()
        self._server = ws_serve(self._on_connect, "127.0.0.1", 0)
        self.port = self._server.socket.getsockname()[1]
        self.ws_url = f"ws://127.0.0.1:{self.port}/devtools/browser/mock"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _on_connect(self, websocket):
        with self._lock:
            self._connections.append(websocket)
        try:
            for raw in websocket:
                msg = json.loads(raw)
                self.received.append(msg)
                reply = self.handler(msg, websocket)
                if reply is not None:
                    websocket.send(json.dumps(reply))
        except Exception:
            pass
        finally:
            with self._lock:
                if websocket in self._connections:
                    self._connections.remove(websocket)

    def push_event(self, method: str, params: dict, session_id: str | None = None) -> None:
        payload: dict = {"method": method, "params": params}
        if session_id is not None:
            payload["sessionId"] = session_id
        encoded = json.dumps(payload)
        with self._lock:
            conns = list(self._connections)
        for conn in conns:
            conn.send(encoded)

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=2.0)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


# ---------------------------------------------------------------------------
# 1. Browser mode resolution
# ---------------------------------------------------------------------------


def test_resolve_browser_mode_precedence_and_validation(monkeypatch):
    monkeypatch.delenv("JEV_BROWSER_MODE", raising=False)
    monkeypatch.delenv("JEV_CDP_URL", raising=False)
    monkeypatch.delenv("JEV_CHROME_PATH", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")

    assert resolve_browser_mode("headless") == "headless"
    assert resolve_browser_mode("CDP") == "cdp"
    assert resolve_browser_mode("harness") == "harness"

    with pytest.raises(ValueError, match="Invalid JEV_BROWSER_MODE"):
        resolve_browser_mode("invalid")

    monkeypatch.setenv("JEV_BROWSER_MODE", "headless")
    assert resolve_browser_mode() == "headless"

    monkeypatch.delenv("JEV_BROWSER_MODE", raising=False)
    monkeypatch.setenv("JEV_CDP_URL", "ws://127.0.0.1:9222/devtools/browser/1")
    assert resolve_browser_mode() == "cdp"

    monkeypatch.delenv("JEV_CDP_URL", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert resolve_browser_mode() == "headless"


# ---------------------------------------------------------------------------
# 2. CDPClient & ManagedChromium
# ---------------------------------------------------------------------------


def test_cdp_client_call_error_and_events():
    def handle(msg, _ws):
        method = msg["method"]
        if method == "Target.createTarget":
            return {"id": msg["id"], "result": {"targetId": "t-1"}}
        if method == "Runtime.fail":
            return {"id": msg["id"], "error": {"code": -32000, "message": "Boom"}}
        return {"id": msg["id"], "result": {"echo": method, "session": msg.get("sessionId")}}

    events = []
    event_seen = threading.Event()

    def on_event(method, params, session_id):
        events.append((method, params, session_id))
        event_seen.set()

    with MockCDPServer(handle) as server, CDPClient(server.ws_url) as client:
        client.on_event(on_event)
        assert client.call("Target.createTarget", url="about:blank") == {"targetId": "t-1"}
        assert client.call("Page.enable", session_id="s-1") == {"echo": "Page.enable", "session": "s-1"}

        with pytest.raises(CDPError, match="Boom"):
            client.call("Runtime.fail")

        server.push_event("Runtime.consoleAPICalled", {"type": "error", "args": [{"value": "oops"}]}, session_id="s-1")
        assert event_seen.wait(timeout=2.0)
        assert events == [("Runtime.consoleAPICalled", {"type": "error", "args": [{"value": "oops"}]}, "s-1")]


def test_resolve_cdp_ws_url_http_version_endpoint(monkeypatch):
    assert resolve_cdp_ws_url("ws://127.0.0.1:9222/devtools/browser/x") == "ws://127.0.0.1:9222/devtools/browser/x"

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/from-http"}

    monkeypatch.setattr("jev_ultrafast.cdp_client.httpx.get", Mock(return_value=FakeResp()))
    assert resolve_cdp_ws_url("http://127.0.0.1:9222") == "ws://127.0.0.1:9222/devtools/browser/from-http"

    with pytest.raises(ValueError, match="Unsupported CDP URL"):
        resolve_cdp_ws_url("ftp://127.0.0.1:9222")


def test_managed_chromium_launch_and_cleanup(monkeypatch, tmp_path):
    fake_bin = tmp_path / "chromium"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)

    captured_cmd = []

    class FakeProc:
        def __init__(self, cmd, **_kwargs):
            captured_cmd.extend(cmd)
            self.pid = 99999
            self.returncode = None
            self.stderr = io.StringIO("DevTools listening on ws://127.0.0.1:43210/devtools/browser/test\n")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

    terminated = []
    monkeypatch.setattr("jev_ultrafast.cdp_client.subprocess.Popen", FakeProc)
    monkeypatch.setattr(
        ManagedChromium,
        "_terminate_process_group",
        staticmethod(lambda proc, sig: terminated.append(sig)),
    )

    chrome = ManagedChromium(binary=str(fake_bin), headless=True, no_sandbox=False)
    user_data_dir = chrome.user_data_dir
    assert chrome.ws_url == "ws://127.0.0.1:43210/devtools/browser/test"
    assert "--headless=new" in captured_cmd
    assert "--remote-debugging-port=0" in captured_cmd
    assert user_data_dir.is_dir()

    chrome.close()
    assert terminated
    assert not user_data_dir.exists()


def test_managed_chromium_cleans_up_on_premature_exit(monkeypatch, tmp_path):
    fake_bin = tmp_path / "chromium"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)

    created_dirs = []
    orig_mkdtemp = __import__("tempfile").mkdtemp

    def track_mkdtemp(*args, **kwargs):
        d = orig_mkdtemp(*args, **kwargs)
        created_dirs.append(Path(d))
        return d

    class CrashingProc:
        def __init__(self, *_args, **_kwargs):
            self.pid = 99998
            self.returncode = 1
            self.stderr = io.StringIO("fatal: cannot start\n")

        def poll(self):
            return 1

    monkeypatch.setattr("jev_ultrafast.cdp_client.tempfile.mkdtemp", track_mkdtemp)
    monkeypatch.setattr("jev_ultrafast.cdp_client.subprocess.Popen", CrashingProc)

    with pytest.raises(RuntimeError, match="exited prematurely"):
        ManagedChromium(binary=str(fake_bin))

    assert created_dirs and not created_dirs[0].exists()


def test_should_disable_sandbox_detects_ci_and_env_overrides(monkeypatch):
    from jev_ultrafast.cdp_client import _should_disable_sandbox

    monkeypatch.delenv("JEV_CHROME_NO_SANDBOX", raising=False)
    monkeypatch.setenv("CI", "true")
    assert _should_disable_sandbox() is True

    monkeypatch.setenv("JEV_CHROME_NO_SANDBOX", "0")
    assert _should_disable_sandbox() is False

    monkeypatch.setenv("JEV_CHROME_NO_SANDBOX", "1")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert _should_disable_sandbox() is True


# ---------------------------------------------------------------------------
# 3. Profile (Storage State) management
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["", " ", "../etc", "a/b", "a\\b", ".hidden", "foo..bar", "bad\x00id", "a" * 65])
def test_profile_id_rejects_traversal_and_invalid_chars(bad_id):
    with pytest.raises(ValueError, match="Invalid profile ID"):
        validate_profile_id(bad_id)


def test_save_and_load_storage_state_permissions(tmp_path):
    state = {
        "cookies": [{"name": "sid", "value": "secret", "domain": "example.test", "path": "/", "httpOnly": True}],
        "origins": [{"origin": "https://example.test", "localStorage": [{"name": "token", "value": "abc"}]}],
    }
    saved = save_storage_state("video_maker-qa", state, profiles_dir=tmp_path)
    assert saved == tmp_path / "video_maker-qa" / "storage_state.json"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700

    loaded = load_storage_state("video_maker-qa", profiles_dir=tmp_path)
    assert loaded["cookies"] == state["cookies"]
    assert loaded["origins"] == state["origins"]


def test_browser_cdp_mode_profile_export_import_and_telemetry(tmp_path):
    methods_called = []

    def handle(msg, _ws):
        method = msg["method"]
        methods_called.append((method, msg.get("params") or {}))
        if method == "Target.createTarget":
            return {"id": msg["id"], "result": {"targetId": "target-1"}}
        if method == "Target.attachToTarget":
            return {"id": msg["id"], "result": {"sessionId": "session-1"}}
        if method == "Runtime.evaluate":
            expr = (msg.get("params") or {}).get("expression", "")
            if expr == "document.readyState":
                return {"id": msg["id"], "result": {"result": {"value": "complete"}}}
            if "window.localStorage.length" in expr:
                return {
                    "id": msg["id"],
                    "result": {
                        "result": {
                            "value": {
                                "origin": "https://app.local",
                                "localStorage": [{"name": "auth", "value": "jwt-123"}],
                            }
                        }
                    },
                }
            return {"id": msg["id"], "result": {"result": {"value": True}}}
        if method == "Network.getAllCookies":
            return {
                "id": msg["id"],
                "result": {
                    "cookies": [
                        {"name": "session", "value": "xyz", "domain": "app.local", "path": "/", "httpOnly": True}
                    ]
                },
            }
        return {"id": msg["id"], "result": {}}

    save_storage_state(
        "qa_user",
        {
            "cookies": [{"name": "pre", "value": "1", "domain": "app.local", "path": "/"}],
            "origins": [{"origin": "https://app.local", "localStorage": [{"name": "theme", "value": "dark"}]}],
        },
        profiles_dir=tmp_path,
    )

    with MockCDPServer(handle) as server:
        with Browser(
            "https://app.local/dashboard",
            mode="cdp",
            cdp_url=server.ws_url,
            profile_id="qa_user",
            profiles_dir=tmp_path,
        ) as browser:
            assert browser.mode == "cdp"
            called_names = [m for m, _ in methods_called]
            assert "Runtime.enable" in called_names
            assert "Network.enable" in called_names
            assert "Emulation.setFocusEmulationEnabled" in called_names
            assert "Network.setCookies" in called_names
            assert "Page.addScriptToEvaluateOnNewDocument" in called_names
            # Profile injection must happen before Page.navigate
            assert called_names.index("Network.setCookies") < called_names.index("Page.navigate")

            server.push_event(
                "Runtime.consoleAPICalled",
                {"type": "error", "args": [{"value": "API error"}]},
                session_id="session-1",
            )
            server.push_event(
                "Network.responseReceived",
                {"requestId": "r1", "response": {"url": "https://app.local/api", "status": 500, "statusText": "ISE"}},
                session_id="session-1",
            )
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                snap = browser.telemetry_snapshot()
                if snap["counts"]["console_errors"] == 1 and snap["counts"]["network_failures"] == 1:
                    break
                time.sleep(0.02)
            snap = browser.telemetry_snapshot()
            assert snap["counts"]["console_errors"] == 1
            assert snap["counts"]["network_failures"] == 1

            out_path = browser.save_profile("qa_saved", profiles_dir=tmp_path)
            saved = json.loads(out_path.read_text())
            assert saved["cookies"][0]["name"] == "session"
            assert saved["origins"][0]["localStorage"] == [{"name": "auth", "value": "jwt-123"}]

        assert any(m == "Target.closeTarget" for m, _ in methods_called)


# ---------------------------------------------------------------------------
# 4. Controlled UPLOAD_FILE & fixture whitelist
# ---------------------------------------------------------------------------


def test_fixture_whitelist_validation(tmp_path):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    sample = fixtures / "sample.png"
    sample.write_bytes(TINY_PNG)
    nested = fixtures / "video" / "clip.mp4"
    nested.parent.mkdir()
    nested.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    bad_ext = fixtures / "secret.py"
    bad_ext.write_text("print('no')")

    outside = tmp_path / "outside.png"
    outside.write_bytes(TINY_PNG)
    escape_link = fixtures / "escape.png"
    escape_link.symlink_to(outside)

    assert resolve_fixture_path("sample.png", fixtures_dir=fixtures) == sample.resolve()
    assert resolve_fixture_paths(["sample.png", "video/clip.mp4"], fixtures_dir=fixtures) == [
        sample.resolve(),
        nested.resolve(),
    ]

    with pytest.raises(ValueError, match="Path traversal"):
        resolve_fixture_path("../outside.png", fixtures_dir=fixtures)

    with pytest.raises(ValueError, match="outside allowed fixtures directory"):
        resolve_fixture_path(str(outside), fixtures_dir=fixtures)

    with pytest.raises(ValueError, match="outside allowed fixtures directory"):
        resolve_fixture_path("escape.png", fixtures_dir=fixtures)

    with pytest.raises(ValueError, match="extension"):
        resolve_fixture_path("secret.py", fixtures_dir=fixtures)

    with pytest.raises(FileNotFoundError):
        resolve_fixture_path("missing.png", fixtures_dir=fixtures)


def test_browser_operation_upload_file_and_model_action_space(tmp_path):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    sample = fixtures / "avatar.png"
    sample.write_bytes(TINY_PNG)

    calls = []

    def fake_cdp(method, session_id=None, **params):
        calls.append((method, session_id, params))
        if method == "Runtime.evaluate":
            return {"result": {"objectId": "obj-42"}}
        return {}

    action = {"id": "e1", "kind": "upload", "label": "Upload poster", "role": "file", "node": 7, "value": ""}
    res = browser_operation(
        {
            "operation": "act",
            "session": "sess-1",
            "action": action,
            "files": "avatar.png",
            "fixtures_dir": fixtures,
        },
        cdp_call=fake_cdp,
    )
    assert res == {"executed": "e1", "files": ["avatar.png"]}
    assert [c[0] for c in calls] == ["Runtime.evaluate", "DOM.setFileInputFiles", "Runtime.releaseObject"]
    assert calls[1][2] == {"files": [str(sample.resolve())], "objectId": "obj-42"}

    # Disallowed path must fail before any CDP call
    calls.clear()
    with pytest.raises(ValueError, match="Path traversal"):
        browser_operation(
            {
                "operation": "act",
                "session": "sess-1",
                "action": action,
                "files": "../etc/passwd",
                "fixtures_dir": fixtures,
            },
            cdp_call=fake_cdp,
        )
    assert calls == []

    # Missing/stale upload target raises StalePage
    def missing_cdp(method, session_id=None, **params):
        return {"result": {"type": "object", "subtype": "null"}}

    with pytest.raises(StalePage, match="Upload target"):
        browser_operation(
            {
                "operation": "act",
                "session": "sess-1",
                "action": action,
                "files": "avatar.png",
                "fixtures_dir": fixtures,
            },
            cdp_call=missing_cdp,
        )

    # Model action space maps upload -> UPLOAD_FILE
    elements, targets, _controls = model.action_space([action, {"id": "wait", "kind": "wait", "label": "Wait"}])
    assert elements[0]["operations"] == ["UPLOAD_FILE"]
    assert targets["UPLOAD_FILE"]["1"]["id"] == "e1"


# ---------------------------------------------------------------------------
# 5. TelemetryCollector & media readiness
# ---------------------------------------------------------------------------


def test_telemetry_collector_captures_console_network_ws_and_filters_session():
    collector = TelemetryCollector(session_id="s1", slow_request_ms=500.0)

    # Event for another session is ignored
    collector.handle_event("Runtime.consoleAPICalled", {"type": "error", "args": [{"value": "other"}]}, session_id="s2")
    assert collector.snapshot()["counts"]["console_errors"] == 0

    # Console error, warning, and ignored info
    collector.handle_event("Runtime.consoleAPICalled", {"type": "log", "args": [{"value": "ok"}]}, session_id="s1")
    collector.handle_event(
        "Runtime.consoleAPICalled",
        {
            "type": "warning",
            "args": [{"value": "deprecated"}],
            "stackTrace": {"callFrames": [{"url": "https://app.local/a.js", "lineNumber": 12}]},
        },
        session_id="s1",
    )
    collector.handle_event(
        "Runtime.consoleAPICalled",
        {"type": "error", "args": [{"value": "failed"}, {"description": "TypeError"}]},
        session_id="s1",
    )
    collector.handle_event(
        "Runtime.exceptionThrown",
        {
            "timestamp": 10.0,
            "exceptionDetails": {
                "text": "Uncaught",
                "url": "https://app.local/a.js",
                "lineNumber": 42,
                "exception": {"description": "ReferenceError: x is not defined"},
            },
        },
        session_id="s1",
    )

    # Network 404 + slow request + loadingFailed
    collector.handle_event(
        "Network.requestWillBeSent",
        {"requestId": "req-1", "request": {"url": "https://app.local/api/jobs", "method": "POST"}, "timestamp": 100.0},
        session_id="s1",
    )
    collector.handle_event(
        "Network.responseReceived",
        {
            "requestId": "req-1",
            "timestamp": 100.8,
            "type": "Fetch",
            "response": {"url": "https://app.local/api/jobs", "status": 502, "statusText": "Bad Gateway"},
        },
        session_id="s1",
    )
    collector.handle_event(
        "Network.requestWillBeSent",
        {"requestId": "req-2", "request": {"url": "https://cors.local/data", "method": "GET"}, "timestamp": 101.0},
        session_id="s1",
    )
    collector.handle_event(
        "Network.loadingFailed",
        {
            "requestId": "req-2",
            "timestamp": 101.2,
            "errorText": "net::ERR_FAILED",
            "blockedReason": "cors",
            "canceled": False,
        },
        session_id="s1",
    )

    # WebSocket lifecycle
    collector.handle_event(
        "Network.webSocketCreated",
        {"requestId": "ws-1", "url": "wss://app.local/ws", "timestamp": 200.0},
        session_id="s1",
    )
    collector.handle_event(
        "Network.webSocketHandshakeResponseReceived",
        {"requestId": "ws-1", "response": {"status": 101}},
        session_id="s1",
    )
    collector.handle_event(
        "Network.webSocketFrameError",
        {"requestId": "ws-1", "errorMessage": "Unexpected EOF", "timestamp": 205.0},
        session_id="s1",
    )
    collector.handle_event(
        "Network.webSocketClosed",
        {"requestId": "ws-1", "timestamp": 206.0},
        session_id="s1",
    )

    snap = collector.snapshot()
    assert snap["counts"] == {
        "console_errors": 1,
        "console_warnings": 1,
        "exceptions": 1,
        "network_failures": 2,
        "slow_requests": 1,
        "websockets_total": 1,
        "websocket_errors": 1,
    }
    assert snap["network_failures"][0]["status"] == 502
    assert snap["network_failures"][0]["duration_ms"] == 800.0
    assert snap["network_failures"][1]["blocked_reason"] == "cors"
    assert snap["websockets"][0]["status"] == "closed"
    assert snap["websockets"][0]["errors"] == ["Unexpected EOF"]


def test_summarize_media_readiness():
    report = summarize_media_readiness(
        {
            "images": [
                {"src": "/ok.png", "complete": True, "natural_width": 128, "ready": True},
                {"src": "/broken.png", "complete": True, "natural_width": 0, "ready": False},
            ],
            "videos": [
                {"src": "/ok.mp4", "ready_state": 4, "duration": 5.2, "error": None, "ready": True},
                {"src": "/bad.mp4", "ready_state": 0, "duration": None, "error": {"code": 4}, "ready": False},
            ],
        }
    )
    assert report["summary"] == {
        "total_images": 2,
        "ready_images": 1,
        "broken_images": 1,
        "total_videos": 2,
        "ready_videos": 1,
        "broken_videos": 1,
    }


# ---------------------------------------------------------------------------
# 6. Real local headless Chromium integration (auto-skipped if no Chrome binary)
# ---------------------------------------------------------------------------


def _has_local_chromium() -> bool:
    try:
        find_chromium_binary()
        return True
    except FileNotFoundError:
        return False


@pytest.mark.skipif(not _has_local_chromium(), reason="No local Chromium/Chrome binary available")
def test_real_headless_chromium_upload_profile_and_telemetry(tmp_path):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    sample_png = fixtures / "test_frame.png"
    sample_png.write_bytes(TINY_PNG)

    html = """<!doctype html>
<html>
<head><title>JEV Runtime Test</title></head>
<body>
  <h1>Runtime Harness</h1>
  <div class="upload-box">
    <label for="poster-input" style="display:inline-block;padding:8px;background:#eee;">Choose Poster</label>
    <input id="poster-input" type="file" accept="image/png" style="display:none" />
  </div>
  <img id="good-img" src="/ok.png" width="10" height="10" />
  <img id="bad-img" src="/missing.png" width="10" height="10" />
  <script>
    console.error("synthetic console error");
    fetch("/api/fail-500").catch(() => {});
  </script>
</body>
</html>"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            if self.path == "/":
                body = html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Set-Cookie", "jev_sid=tok123; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/ok.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(TINY_PNG)))
                self.end_headers()
                self.wfile.write(TINY_PNG)
            elif self.path == "/api/fail-500":
                self.send_response(500)
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/"

    try:
        profiles_dir = tmp_path / "profiles"
        with Browser(url, mode="headless", fixtures_dir=fixtures, profiles_dir=profiles_dir) as browser:
            page = browser.observe(screenshot=False)
            upload_actions = [a for a in page["actions"] if a["kind"] == "upload"]
            assert len(upload_actions) == 1
            assert "Choose Poster" in upload_actions[0]["label"]

            res = browser.upload_file(upload_actions[0], page, "test_frame.png")
            assert res["files"] == ["test_frame.png"]

            after = browser.observe(screenshot=False)
            upload_after = next(a for a in after["actions"] if a["kind"] == "upload")
            assert upload_after["value"] == "test_frame.png"

            # Set localStorage and save profile
            browser.evaluate("window.localStorage.setItem('workspace_id', 'ws-42')")
            saved_path = browser.save_profile("e2e_local")
            assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600

            # Wait briefly for async fetch 500 + broken image 404
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                snap = browser.telemetry_snapshot()
                if snap["counts"]["console_errors"] >= 1 and snap["counts"]["network_failures"] >= 1:
                    break
                time.sleep(0.05)

            snap = browser.telemetry_snapshot()
            assert snap["counts"]["console_errors"] >= 1
            assert any(f.get("status") == 500 for f in snap["network_failures"])

            media = browser.probe_media_readiness()
            assert media["summary"]["total_images"] == 2
            assert media["summary"]["ready_images"] == 1
            assert media["summary"]["broken_images"] == 1

        # Re-open fresh headless browser with saved profile and verify cookie + localStorage restored
        with Browser(url, mode="headless", profile_id="e2e_local", profiles_dir=profiles_dir) as browser2:
            assert browser2.evaluate("window.localStorage.getItem('workspace_id')") == "ws-42"
            assert "jev_sid=tok123" in browser2.evaluate("document.cookie")
    finally:
        httpd.shutdown()
        thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 7. Review Round 1 regression tests
# ---------------------------------------------------------------------------


def test_profile_rejects_sibling_dir_symlink_and_dangling_state_symlink(tmp_path):
    save_storage_state("bob", {"cookies": [], "origins": []}, profiles_dir=tmp_path)
    (tmp_path / "alice").symlink_to(tmp_path / "bob")
    with pytest.raises(ValueError, match="symlink"):
        profile_state_path("alice", profiles_dir=tmp_path)

    charlie_dir = tmp_path / "charlie"
    charlie_dir.mkdir()
    (charlie_dir / "storage_state.json").symlink_to(tmp_path / "does-not-exist.json")
    with pytest.raises(ValueError, match="symlink"):
        profile_state_path("charlie", profiles_dir=tmp_path)


def test_agent_act_forwards_files_for_upload_and_rejects_missing_files():
    upload_action = {
        "id": "e1",
        "kind": "upload",
        "label": "Upload poster",
        "role": "file",
        "node": 5,
        "value": "",
    }
    page_state = {
        "url": "https://app.local/",
        "title": "Upload",
        "text": "Upload",
        "scroll": {"y": 0},
        "actions": [upload_action, {"id": "wait", "kind": "wait", "label": "Wait"}],
    }
    page_state["fingerprint"] = fingerprint(page_state)

    def make_agent():
        a = agent_mod.Agent.__new__(agent_mod.Agent)
        a.screenshots = False
        a.pending_text = None
        a.state = {
            "browser": Mock(fresh=Mock(return_value=True), observe=Mock(return_value=page_state)),
            "page": page_state,
            "decision": {
                "choice": "e1",
                "operation": "UPLOAD_FILE",
                "target": "1",
                "confidence": 1.0,
                "probabilities": {"e1": 1.0},
                "latency_ms": 5,
                "usage": {},
            },
            "goal": "Upload poster",
            "history": [],
            "decisions": [],
            "status": "predicted",
            "started_at": time.perf_counter(),
            "record": False,
            "text_calls": [],
        }
        return a

    runner_missing = make_agent()
    with pytest.raises(ValueError, match="UPLOAD_FILE requires"):
        runner_missing.command("act", {"fingerprint": page_state["fingerprint"]})
    runner_missing.state["browser"].act.assert_not_called()

    runner_ok = make_agent()
    runner_ok.command("act", {"fingerprint": page_state["fingerprint"], "files": "poster.png"})
    runner_ok.state["browser"].act.assert_called_once_with(
        upload_action, page_state, text=None, files="poster.png"
    )


def test_cdp_client_close_wakes_pending_call_and_closes_ws_after_remote_drop():
    # 1. Calling close() while a call is pending wakes it promptly
    def slow_handler(_msg, _ws):
        return None  # Never replies

    with MockCDPServer(slow_handler) as server:
        client = CDPClient(server.ws_url, call_timeout=10.0)
        errors: list[Exception] = []

        def worker():
            try:
                client.call("Page.enable")
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.05)
        started = time.monotonic()
        client.close()
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert time.monotonic() - started < 2.0
        assert errors and isinstance(errors[0], CDPError)

    # 2. Remote drop sets _closed=True, yet explicit close() still invokes _ws.close()
    def noop_handler(msg, _ws):
        return {"id": msg["id"], "result": {}}

    with MockCDPServer(noop_handler) as server:
        client = CDPClient(server.ws_url)
        client._closed = True
        orig_close = client._ws.close
        ws_close_mock = Mock(side_effect=orig_close)
        client._ws.close = ws_close_mock
        client.close()
        ws_close_mock.assert_called_once()


def test_browser_init_tolerates_stale_page_during_navigate_and_replaces_storage_script():
    eval_calls = 0
    methods: list[tuple[str, dict]] = []
    script_seq = 0

    def handle(msg, _ws):
        nonlocal eval_calls, script_seq
        method = msg["method"]
        params = msg.get("params") or {}
        methods.append((method, params))
        if method == "Target.createTarget":
            return {"id": msg["id"], "result": {"targetId": "t-nav"}}
        if method == "Target.attachToTarget":
            return {"id": msg["id"], "result": {"sessionId": "s-nav"}}
        if method == "Page.addScriptToEvaluateOnNewDocument":
            script_seq += 1
            return {"id": msg["id"], "result": {"identifier": f"script-{script_seq}"}}
        if method == "Runtime.evaluate":
            if params.get("expression") == "document.readyState":
                eval_calls += 1
                if eval_calls == 1:
                    return {"id": msg["id"], "result": {"exceptionDetails": {"text": "Execution context destroyed"}}}
                return {"id": msg["id"], "result": {"result": {"value": "complete"}}}
            return {"id": msg["id"], "result": {"result": {"value": True}}}
        return {"id": msg["id"], "result": {}}

    with MockCDPServer(handle) as server:
        with Browser("https://app.local/", mode="cdp", cdp_url=server.ws_url) as browser:
            assert eval_calls == 2
            browser.import_storage_state(
                {
                    "cookies": [],
                    "origins": [{"origin": "https://app.local", "localStorage": [{"name": "a", "value": "1"}]}],
                }
            )
            browser.import_storage_state(
                {
                    "cookies": [],
                    "origins": [{"origin": "https://app.local", "localStorage": [{"name": "b", "value": "2"}]}],
                }
            )
            removed = [p for m, p in methods if m == "Page.removeScriptToEvaluateOnNewDocument"]
            assert removed == [{"identifier": "script-1"}]


def test_telemetry_ws_handshake_failure_and_bounded_ws_errors():
    collector = TelemetryCollector(session_id="s1", max_events=3)
    collector.handle_event(
        "Network.webSocketCreated",
        {"requestId": "ws-fail", "url": "wss://app.local/ws", "timestamp": 1.0},
        session_id="s1",
    )
    collector.handle_event(
        "Network.webSocketHandshakeResponseReceived",
        {"requestId": "ws-fail", "response": {"status": 403}, "timestamp": 1.1},
        session_id="s1",
    )
    for i in range(5):
        collector.handle_event(
            "Network.webSocketFrameError",
            {"requestId": "ws-fail", "errorMessage": f"err-{i}", "timestamp": 2.0 + i},
            session_id="s1",
        )
    snap = collector.snapshot()
    assert snap["counts"]["websocket_errors"] == 3  # capped at max_events=3
    assert len(snap["websockets"][0]["errors"]) == 3
    assert snap["websockets"][0]["errors"] == ["err-2", "err-3", "err-4"]

    # Verify handshake failure alone is counted as a websocket error
    collector2 = TelemetryCollector(session_id="s1")
    collector2.handle_event(
        "Network.webSocketCreated",
        {"requestId": "ws-401", "url": "wss://app.local/ws"},
        session_id="s1",
    )
    collector2.handle_event(
        "Network.webSocketHandshakeResponseReceived",
        {"requestId": "ws-401", "response": {"status": 401}},
        session_id="s1",
    )
    snap2 = collector2.snapshot()
    assert snap2["counts"]["websocket_errors"] == 1
    assert snap2["websocket_errors"][0]["http_status"] == 401
    assert snap2["websockets"][0]["status"] == "handshake_failed"
