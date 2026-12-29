"""Offline tests for intranet Web UI static serving, overlay box summaries, and K3s/Docker manifests."""

from __future__ import annotations

import base64
import re
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from jev_ultrafast import demo as demo_mod
from jev_ultrafast.auth import AuthConfig
from jev_ultrafast.cdp_client import _should_disable_sandbox
from jev_ultrafast.runner import _summarize_decision, _summarize_elements
from jev_ultrafast.server import create_server

REPO_ROOT = Path(__file__).resolve().parents[1]
TINY_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
TINY_JPEG_B64 = base64.b64encode(TINY_JPEG_BYTES).decode("ascii")


class _OverlayFakeBrowser:
    def __init__(self, url: str):
        self.url = url
        self.step = 0

    def observe(self, *, screenshot: bool = True) -> dict[str, Any]:
        page: dict[str, Any] = {
            "url": self.url,
            "title": f"Studio Page {self.step}",
            "fingerprint": f"fp-{self.step}",
            "w": 1000,
            "h": 500,
            "actions": [
                {
                    "id": "1",
                    "node": "n1",
                    "kind": "click",
                    "role": "button",
                    "label": "Create Project",
                    "rect": {"x": 100, "y": 50, "w": 200, "h": 40},
                },
                {
                    "id": "2",
                    "node": "n2",
                    "kind": "fill",
                    "role": "textbox",
                    "label": "Prompt",
                    "rect": {"x": 100, "y": 150, "w": 400, "h": 50},
                },
            ],
        }
        if screenshot:
            page["screenshot"] = TINY_JPEG_B64
        return page

    def telemetry_snapshot(self) -> dict[str, Any]:
        return {
            "console_events": [{"level": "error", "text": "Boom console", "url": "app.js", "line_number": 12}],
            "exceptions": [],
            "network_failures": [
                {
                    "kind": "http_error",
                    "method": "POST",
                    "url": "http://127.0.0.1:3000/api/generate",
                    "status": 500,
                    "status_text": "Internal Server Error",
                    "duration_ms": 42.5,
                }
            ],
            "websocket_errors": [],
            "counts": {
                "console_errors": 1,
                "exceptions": 0,
                "network_failures": 1,
                "websocket_errors": 0,
            },
        }

    def close(self) -> None:
        pass


class _OverlayFakeAgent:
    def __init__(self, run: dict[str, Any]):
        self.screenshots = True
        self.browser = _OverlayFakeBrowser(run["target_url"])
        page = self.browser.observe(screenshot=True)
        self.state: dict[str, Any] = {
            "browser": self.browser,
            "goal": run["goal"],
            "page": page,
            "decision": None,
            "history": [],
            "status": "ready",
            "stop_reason": None,
            "elapsed_ms": 0,
        }
        self._done = False

    def snapshot(self) -> dict[str, Any]:
        return {
            **{k: v for k, v in self.state.items() if k != "browser"},
            "elements": [
                {"index": "1", "role": "button", "label": "Create Project", "operations": ["CLICK"]},
                {"index": "2", "role": "textbox", "label": "Prompt", "operations": ["TYPE_TEXT"]},
            ],
        }

    def command(self, name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if name == "predict":
            if self._done:
                self.state["decision"] = {
                    "operation": "DONE",
                    "target": None,
                    "choice": "DONE",
                    "confidence": 0.98,
                    "latency_ms": 11,
                    "backend": "openai_compat",
                    "operation_probabilities": {"DONE": 0.98, "CLICK": 0.02},
                    "target_probabilities": {},
                }
            else:
                self.state["decision"] = {
                    "operation": "CLICK",
                    "target": "1",
                    "choice": "1",
                    "target_confidence": 0.91,
                    "latency_ms": 18,
                    "backend": "typesafe",
                    "operation_probabilities": {"CLICK": 0.93, "WAIT": 0.07},
                    "target_probabilities": {"1": 0.91, "2": 0.09},
                }
            self.state["status"] = "predicted"
            return self.snapshot()

        if name == "act":
            decision = self.state["decision"]
            assert decision is not None
            self.state["decision"] = None
            if decision["choice"] == "DONE":
                self.state["status"] = "done"
                self.state["stop_reason"] = "done"
                return self.snapshot()
            self._done = True
            self.browser.step += 1
            self.state["page"] = self.browser.observe(screenshot=True)
            self.state["elapsed_ms"] += 30
            self.state["history"].append(
                {
                    "step": 1,
                    "action": "Create Project",
                    "kind": "click",
                    "choice": "1",
                    "page_changed": True,
                }
            )
            self.state["status"] = "ready"
            return self.snapshot()
        raise ValueError(f"Unknown command {name}")

    def close(self) -> None:
        self.browser.close()


def _start_ui_server(tmp_path: Path):
    cfg = AuthConfig(
        bind_host="127.0.0.1",
        port=0,
        admin_username="admin",
        admin_password="test-ui-password!",
        session_secret="ui-test-session-secret-0123456789",
        target_allowlist="127.0.0.1,localhost",
    )
    server = create_server(
        auth_config=cfg,
        db_path=tmp_path / "ui.sqlite3",
        artifacts_dir=tmp_path / "artifacts",
        profiles_dir=tmp_path / "profiles",
        agent_factory=lambda run: _OverlayFakeAgent(run),
        resolve_dns=False,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, thread, f"http://{host}:{port}"


def _stop_ui_server(server: Any, thread: threading.Thread) -> None:
    server.shutdown()
    thread.join(timeout=3.0)
    server.close_all()


def test_static_web_ui_assets_served_without_auth_and_with_security_headers(tmp_path: Path):
    server, thread, base_url = _start_ui_server(tmp_path)
    try:
        with httpx.Client(timeout=5.0) as client:
            for path, expected_ct, marker in [
                ("/", "text/html", "Jev Ultrafast"),
                ("/index.html", "text/html", "login-form"),
                ("/app.js", "text/javascript", "/api/auth/login"),
                ("/style.css", "text/css", ".workspace"),
                ("/fixture.html", "text/html", "<html"),
            ]:
                resp = client.get(f"{base_url}{path}")
                assert resp.status_code == 200, f"GET {path} returned {resp.status_code}"
                assert expected_ct in resp.headers["content-type"]
                assert resp.headers["x-content-type-options"] == "nosniff"
                assert resp.headers["x-frame-options"] == "DENY"
                assert resp.headers["referrer-policy"] == "no-referrer"
                assert marker in resp.text

            # API routes remain strictly protected
            assert client.get(f"{base_url}/api/runs").status_code == 401
            assert client.get(f"{base_url}/api/environments").status_code == 401
    finally:
        _stop_ui_server(server, thread)


def test_summarize_elements_and_decision_preserve_boxes_and_confidence():
    page = {
        "w": 1000,
        "h": 500,
        "actions": [
            {"id": "a1", "node": "n1", "kind": "click", "rect": {"x": 100, "y": 50, "w": 250, "h": 50}},
            {"id": "a2", "node": "n1", "kind": "fill", "rect": {"x": 100, "y": 50, "w": 250, "h": 50}},
            {"id": "a3", "node": "n2", "kind": "click", "rect": {"x": 500, "y": 250, "w": 100, "h": 25}},
        ],
    }
    elements = [
        {"index": "1", "role": "textbox", "label": "Email", "operations": ["CLICK", "TYPE_TEXT"]},
        {"index": "2", "role": "button", "label": "Sign in", "operations": ["CLICK"]},
    ]
    summarized = _summarize_elements(elements, page=page)
    assert len(summarized) == 2
    assert summarized[0]["index"] == "1"
    assert summarized[0]["id"] == "1"
    assert summarized[0]["operations"] == ["CLICK", "TYPE_TEXT"]
    assert summarized[0]["box"] == {"left_pct": 10.0, "top_pct": 10.0, "width_pct": 25.0, "height_pct": 10.0}
    assert summarized[1]["box"] == {"left_pct": 50.0, "top_pct": 50.0, "width_pct": 10.0, "height_pct": 5.0}

    decision = _summarize_decision(
        {
            "operation": "CLICK",
            "target": "2",
            "choice": "a3",
            "target_confidence": 0.87,
            "latency_ms": 22,
            "backend": "typesafe",
            "operation_probabilities": {"CLICK": 0.9},
            "target_probabilities": {"2": 0.87},
        }
    )
    assert decision is not None
    assert decision["confidence"] == 0.87
    assert decision["target_confidence"] == 0.87
    assert decision["target_probabilities"] == {"2": 0.87}


def test_run_steps_persist_element_boxes_and_telemetry_for_ui_replay(tmp_path: Path):
    server, thread, base_url = _start_ui_server(tmp_path)
    try:
        with httpx.Client(timeout=5.0) as client:
            login = client.post(
                f"{base_url}/api/auth/login",
                json={"username": "admin", "password": "test-ui-password!"},
            )
            assert login.status_code == 200
            csrf = login.json()["csrf_token"]

            created = client.post(
                f"{base_url}/api/runs",
                headers={"X-CSRF-Token": csrf},
                json={"target_url": "http://127.0.0.1:3000/studio", "goal": "Create a project"},
            )
            assert created.status_code == 201
            run_id = created.json()["run"]["id"]

            detail = None
            for _ in range(50):
                detail = client.get(f"{base_url}/api/runs/{run_id}").json()
                if detail["run"]["status"] in {"passed", "failed", "blocked", "cancelled"}:
                    break
                time.sleep(0.05)

            assert detail is not None
            assert detail["run"]["status"] == "passed"
            assert len(detail["steps"]) >= 2
            step0 = detail["steps"][0]
            assert step0["elements_summary"][0]["box"] == {
                "left_pct": 10.0,
                "top_pct": 10.0,
                "width_pct": 20.0,
                "height_pct": 8.0,
            }
            telemetry = detail["run"]["telemetry_summary"]
            assert telemetry["counts"]["console_errors"] == 1
            assert telemetry["counts"]["network_failures"] == 1
            assert telemetry["recent_errors"]["network_failures"][0]["status"] == 500
    finally:
        _stop_ui_server(server, thread)


def test_dockerfile_and_k3s_manifest_contract():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "python:3.12" in dockerfile
    assert "chromium" in dockerfile
    assert "fonts-noto-cjk" in dockerfile
    assert "uv sync --frozen" in dockerfile
    assert "JEV_BROWSER_MODE=headless" in dockerfile
    assert "JEV_CHROME_NO_SANDBOX=true" in dockerfile
    assert "/healthz" in dockerfile

    k8s_yaml = (REPO_ROOT / "deploy" / "k8s" / "jev-ultrafast.yaml").read_text(encoding="utf-8")
    assert "name: jev-qa" in k8s_yaml
    assert 'JEV_CHROME_NO_SANDBOX: "true"' in k8s_yaml
    assert 'infra.video-maker.internal/gc-protect: "true"' in k8s_yaml
    assert "type: NodePort" in k8s_yaml
    assert "nodePort: 30866" in k8s_yaml
    assert "mountPath: /dev/shm" in k8s_yaml
    assert "medium: Memory" in k8s_yaml
    assert "type: Recreate" in k8s_yaml
    assert "kind: Ingress" not in k8s_yaml
    # Ensure no real plaintext API keys or hardcoded secret literals exist in manifest
    assert not re.search(r"sk-[A-Za-z0-9]{16,}", k8s_yaml)
    assert "kind: Secret" not in k8s_yaml


def test_should_disable_sandbox_detects_kubernetes_pod(monkeypatch):
    monkeypatch.delenv("JEV_CHROME_NO_SANDBOX", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    monkeypatch.setattr("jev_ultrafast.cdp_client.os.geteuid", lambda: 1000)
    monkeypatch.setattr("jev_ultrafast.cdp_client.Path.exists", lambda _self: False)
    monkeypatch.setattr("jev_ultrafast.cdp_client.Path.is_file", lambda _self: False)
    assert _should_disable_sandbox() is True


def test_original_loopback_demo_serves_isolated_demo_assets(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), demo_mod.Handler)
    port = server.server_address[1]
    monkeypatch.setattr(demo_mod, "PORT", port)
    monkeypatch.setattr(demo_mod, "ORIGIN", f"http://127.0.0.1:{port}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=5.0) as client:
            index_resp = client.get(f"http://127.0.0.1:{port}/")
            assert index_resp.status_code == 200
            assert f'content="{demo_mod.TOKEN}"' in index_resp.text
            assert "login-form" not in index_resp.text

            js_resp = client.get(f"http://127.0.0.1:{port}/app.js")
            assert js_resp.status_code == 200
            assert "X-Demo-Token" in js_resp.text

            css_resp = client.get(f"http://127.0.0.1:{port}/style.css")
            assert css_resp.status_code == 200

            fixture_resp = client.get(f"http://127.0.0.1:{port}/fixture.html")
            assert fixture_resp.status_code == 200
            assert "<html" in fixture_resp.text
    finally:
        server.shutdown()
        thread.join(timeout=3.0)
        server.server_close()
