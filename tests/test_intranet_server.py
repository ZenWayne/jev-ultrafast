"""Offline tests for intranet auth, CSRF, rate limiting, SSRF guard, SQLite store, runner, and SSE."""

from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from jev_ultrafast.auth import (
    AuthConfig,
    AuthManager,
    StartupAuthError,
    TargetAllowlist,
    TargetNotAllowedError,
    validate_target_url,
)
from jev_ultrafast.browser import StalePage
from jev_ultrafast.profiles import load_storage_state, save_storage_state
from jev_ultrafast.server import create_server
from jev_ultrafast.server import main as server_main
from jev_ultrafast.store import RunStore

TINY_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
TINY_JPEG_B64 = base64.b64encode(TINY_JPEG_BYTES).decode("ascii")


class FakeBrowser:
    def __init__(self, url: str, *, profiles_dir: Path | None = None):
        self.url = url
        self.profiles_dir = profiles_dir
        self.saved_profiles: list[str] = []
        self.closed = False
        self.step = 0

    def observe(self, *, screenshot: bool = True) -> dict[str, Any]:
        page: dict[str, Any] = {
            "url": self.url,
            "title": f"Step {self.step}",
            "fingerprint": f"fp-{self.step}",
            "actions": [
                {"id": "1", "kind": "click", "role": "button", "label": "Continue"},
            ],
        }
        if screenshot:
            page["screenshot"] = TINY_JPEG_B64
        return page

    def telemetry_snapshot(self) -> dict[str, Any]:
        return {
            "console_events": [],
            "exceptions": [],
            "network_failures": [],
            "slow_requests": [],
            "websockets": [],
            "websocket_errors": [],
            "counts": {
                "console_errors": 0,
                "console_warnings": 0,
                "exceptions": 0,
                "network_failures": 0,
                "slow_requests": 0,
                "websockets_total": 0,
                "websocket_errors": 0,
            },
        }

    def save_profile(self, profile_id: str, *, profiles_dir: Path | None = None) -> Path:
        self.saved_profiles.append(profile_id)
        return save_storage_state(
            profile_id,
            {
                "cookies": [{"name": "sid", "value": "secret-session-cookie", "domain": "127.0.0.1"}],
                "origins": [{"origin": "http://127.0.0.1:3000", "localStorage": [{"name": "tok", "value": "abc"}]}],
            },
            profiles_dir=profiles_dir or self.profiles_dir,
        )

    def close(self) -> None:
        self.closed = True


class FakeAgent:
    """Deterministic offline Agent double for testing runner state machine and SSE."""

    def __init__(
        self,
        run: dict[str, Any],
        *,
        profiles_dir: Path | None = None,
        total_clicks: int = 2,
        step_delay_sec: float = 0.0,
        verify_verdict: str = "PASS",
    ):
        self.run = run
        self.screenshots = True
        self.total_clicks = total_clicks
        self.step_delay_sec = step_delay_sec
        self.verify_verdict = verify_verdict
        self.browser = FakeBrowser(run["target_url"], profiles_dir=profiles_dir)
        self.act_calls = 0
        self.predict_calls = 0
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

    def snapshot(self) -> dict[str, Any]:
        return {
            **{k: v for k, v in self.state.items() if k != "browser"},
            "elements": [
                {"id": "1", "role": "button", "label": "Continue", "value": None},
            ],
        }

    def command(self, name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.step_delay_sec > 0:
            time.sleep(self.step_delay_sec)
        if name == "predict":
            self.predict_calls += 1
            if self.act_calls >= self.total_clicks:
                self.state["decision"] = {
                    "operation": "DONE",
                    "target": None,
                    "choice": "DONE",
                    "confidence": 0.99,
                    "latency_ms": 12,
                    "backend": "fake",
                    "probabilities": {"DONE": 0.99},
                    "operation_probabilities": {"DONE": 0.99},
                    "target_probabilities": {},
                }
            else:
                self.state["decision"] = {
                    "operation": "CLICK",
                    "target": "1",
                    "choice": "1",
                    "confidence": 0.95,
                    "latency_ms": 15,
                    "backend": "fake",
                    "probabilities": {"1": 0.95},
                    "operation_probabilities": {"CLICK": 0.95},
                    "target_probabilities": {"1": 0.95},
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
            self.act_calls += 1
            self.browser.step += 1
            self.state["page"] = self.browser.observe(screenshot=True)
            self.state["elapsed_ms"] += 25
            self.state["history"].append(
                {
                    "step": len(self.state["history"]) + 1,
                    "action": "Continue",
                    "kind": "click",
                    "choice": "1",
                    "page_changed": True,
                    "url": self.state["page"]["url"],
                    "elapsed_ms": self.state["elapsed_ms"],
                }
            )
            self.state["status"] = "ready"
            return self.snapshot()

        raise ValueError(f"Unknown command {name}")

    def verify(self, rules: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "verdict": self.verify_verdict,
            "verified": True,
            "agent_status": self.state["status"],
            "rules_count": len(rules),
        }

    def close(self) -> None:
        self.browser.close()


def _start_test_server(
    tmp_path: Path,
    *,
    password: str = "s3cr3t-pass!",
    allowlist: str = "127.0.0.1,localhost,100.64.0.0/10,192.168.0.0/16,*.mirashot.com,*.kuanzw.com",
    agent_factory: Any = None,
    clock: Any = None,
    dns_resolver: Any = None,
    rate_limit_max_failures: int = 3,
):
    profiles_dir = tmp_path / "profiles"
    artifacts_dir = tmp_path / "artifacts"
    db_path = tmp_path / "runs.sqlite3"
    factory = agent_factory or (lambda run: FakeAgent(run, profiles_dir=profiles_dir))

    cfg = AuthConfig(
        bind_host="127.0.0.1",
        port=0,
        admin_username="admin",
        admin_password=password,
        session_secret="test-session-secret-0123456789",
        target_allowlist=allowlist,
        rate_limit_max_failures=rate_limit_max_failures,
        rate_limit_base_backoff_sec=5.0,
    )
    server = create_server(
        auth_config=cfg,
        db_path=db_path,
        artifacts_dir=artifacts_dir,
        profiles_dir=profiles_dir,
        agent_factory=factory,
        resolve_dns=True,
        dns_resolver=dns_resolver or (lambda _host: []),
        clock=clock,
        sse_heartbeat_sec=0.2,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    return server, thread, base_url, db_path, profiles_dir


def _stop_test_server(server: Any, thread: threading.Thread) -> None:
    server.shutdown()
    thread.join(timeout=3.0)
    server.close_all()


def _login(client: httpx.Client, base_url: str, username: str = "admin", password: str = "s3cr3t-pass!") -> str:
    resp = client.post(f"{base_url}/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["authenticated"] is True
    return data["csrf_token"]


def _wait_for_status(
    client: httpx.Client,
    base_url: str,
    run_id: str,
    expected: set[str],
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"{base_url}/api/runs/{run_id}")
        assert resp.status_code == 200
        last = resp.json()
        if last["run"]["status"] in expected:
            return last
        time.sleep(0.03)
    raise AssertionError(f"Run {run_id} did not reach {expected}; last={last.get('run', {}).get('status')}")


def _parse_sse_events(lines: list[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    cur_event: str | None = None
    cur_data: list[str] = []
    cur_id: str | None = None
    for line in lines:
        if line == "":
            if cur_event is not None or cur_data:
                events.append(
                    {
                        "id": cur_id,
                        "event": cur_event or "message",
                        "data": json.loads("\n".join(cur_data)) if cur_data else None,
                    }
                )
            cur_event = None
            cur_data = []
            cur_id = None
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            cur_data.append(line.split(":", 1)[1].strip())
        elif line.startswith("id:"):
            cur_id = line.split(":", 1)[1].strip()
    return events


def test_non_loopback_startup_protection_and_auto_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AuthConfig(bind_host="0.0.0.0", port=0, admin_password="")
    with pytest.raises(StartupAuthError, match="Refusing to start on non-loopback"):
        AuthManager(cfg)

    monkeypatch.setenv("JEV_BIND_HOST", "0.0.0.0")
    monkeypatch.delenv("JEV_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("JEV_AUTO_GENERATE_PASSWORD", raising=False)
    assert server_main(["--db-path", str(tmp_path / "cli.sqlite3")]) == 2

    auto_cfg = AuthConfig(bind_host="0.0.0.0", port=0, admin_password=None, auto_generate_password=True)
    auth = AuthManager(auto_cfg)
    assert auth.generated_password is not None
    assert len(auth.generated_password) >= 24
    assert auth.authenticate("admin", auth.generated_password, client_ip="10.0.0.2") is True


def test_ssrf_allowlist_and_metadata_blocking() -> None:
    allowlist = TargetAllowlist("127.0.0.1,localhost,100.64.0.0/10,192.168.0.0/16,*.mirashot.com,*.kuanzw.com")

    assert validate_target_url("http://127.0.0.1:3000/app", allowlist=allowlist, resolve_dns=False)
    assert validate_target_url("http://100.64.10.20:8080/", allowlist=allowlist, resolve_dns=False)
    assert validate_target_url("http://192.168.1.100:3000/", allowlist=allowlist, resolve_dns=False)
    assert validate_target_url("https://studio.mirashot.com/projects", allowlist=allowlist, resolve_dns=False)
    assert validate_target_url("https://e2e.kuanzw.com/", allowlist=allowlist, resolve_dns=False)

    blocked_urls = [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<h1>x</h1>",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://0.0.0.0:8766/",
        "http://169.254.169.254\\@127.0.0.1/latest/meta-data/",
        "http://user:pass@127.0.0.1:3000/",
        "https://evil-mirashot.com/",
        "https://example.com/",
    ]
    for bad in blocked_urls:
        with pytest.raises(TargetNotAllowedError):
            validate_target_url(bad, allowlist=allowlist, resolve_dns=False)

    # DNS rebinding / alias pointing to AWS/GCP metadata IP must be blocked even for allowlisted domain.
    with pytest.raises(TargetNotAllowedError, match="resolved to blocked IP"):
        validate_target_url(
            "https://rebind.mirashot.com/",
            allowlist=allowlist,
            resolve_dns=True,
            dns_resolver=lambda _host: ["169.254.169.254"],
        )


def test_auth_cookie_csrf_logout_and_rate_limit(tmp_path: Path) -> None:
    now = [1000.0]
    server, thread, base_url, _, _ = _start_test_server(
        tmp_path,
        clock=lambda: now[0],
        rate_limit_max_failures=3,
    )
    try:
        with httpx.Client() as client:
            assert client.get(f"{base_url}/healthz").status_code == 200
            assert client.get(f"{base_url}/api/auth/me").status_code == 401
            assert client.get(f"{base_url}/api/profiles").status_code == 401
            assert client.get(f"{base_url}/api/runs").status_code == 401
            assert client.get(f"{base_url}/api/runs/run_1/stream").status_code == 401
            assert client.get(f"{base_url}/api/runs/run_1/frames/step_0000.jpg").status_code == 401

            # Trigger IP rate limiting after 3 failed login attempts
            for _ in range(3):
                bad = client.post(f"{base_url}/api/auth/login", json={"username": "admin", "password": "wrong"})
                assert bad.status_code == 401

            limited = client.post(f"{base_url}/api/auth/login", json={"username": "admin", "password": "s3cr3t-pass!"})
            assert limited.status_code == 429
            assert int(limited.headers["Retry-After"]) >= 1

            # Advance clock past backoff window -> login succeeds and resets failure counter
            now[0] += 10.0
            login_resp = client.post(
                f"{base_url}/api/auth/login",
                json={"username": "admin", "password": "s3cr3t-pass!"},
            )
            assert login_resp.status_code == 200
            set_cookie = login_resp.headers["set-cookie"]
            assert "HttpOnly" in set_cookie
            assert "SameSite=Lax" in set_cookie
            csrf = login_resp.json()["csrf_token"]
            saved_cookie = client.cookies.get("jev_session")
            assert saved_cookie

            me = client.get(f"{base_url}/api/auth/me")
            assert me.status_code == 200
            assert me.json()["username"] == "admin"
            assert me.json()["csrf_token"] == csrf

            # Missing or wrong CSRF token on state-changing endpoint -> 403
            no_csrf = client.post(
                f"{base_url}/api/runs",
                json={"target_url": "http://127.0.0.1:3000", "goal": "Open home"},
            )
            assert no_csrf.status_code == 403
            bad_csrf = client.post(
                f"{base_url}/api/runs",
                headers={"X-CSRF-Token": "invalid-token"},
                json={"target_url": "http://127.0.0.1:3000", "goal": "Open home"},
            )
            assert bad_csrf.status_code == 403

            # SSRF blocked URL with valid CSRF -> 403
            ssrf = client.post(
                f"{base_url}/api/runs",
                headers={"X-CSRF-Token": csrf},
                json={"target_url": "http://169.254.169.254/latest/meta-data/", "goal": "Read metadata"},
            )
            assert ssrf.status_code == 403

            # Logout revokes session so replaying old cookie fails with 401
            out = client.post(f"{base_url}/api/auth/logout", headers={"X-CSRF-Token": csrf})
            assert out.status_code == 200
            assert out.json()["authenticated"] is False

            replay = httpx.get(f"{base_url}/api/auth/me", cookies={"jev_session": saved_cookie})
            assert replay.status_code == 401
    finally:
        _stop_test_server(server, thread)


def test_profiles_list_sanitized_and_delete(tmp_path: Path) -> None:
    server, thread, base_url, _, profiles_dir = _start_test_server(tmp_path)
    try:
        save_storage_state(
            "qa-account",
            {
                "cookies": [{"name": "auth_token", "value": "SUPER-SECRET-VALUE", "domain": "127.0.0.1"}],
                "origins": [
                    {
                        "origin": "http://127.0.0.1:3000",
                        "localStorage": [{"name": "jwt", "value": "TOP-SECRET-JWT"}],
                    }
                ],
            },
            profiles_dir=profiles_dir,
        )
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            listed = client.get(f"{base_url}/api/profiles")
            assert listed.status_code == 200
            assert "SUPER-SECRET-VALUE" not in listed.text
            assert "TOP-SECRET-JWT" not in listed.text
            profiles = listed.json()["profiles"]
            assert len(profiles) == 1
            assert profiles[0]["profile_id"] == "qa-account"
            assert profiles[0]["cookie_count"] == 1
            assert profiles[0]["origin_count"] == 1

            # Path traversal rejected
            bad_del = client.delete(f"{base_url}/api/profiles/..%2Fsecret", headers={"X-CSRF-Token": csrf})
            assert bad_del.status_code == 400

            # Valid delete
            ok_del = client.delete(f"{base_url}/api/profiles/qa-account", headers={"X-CSRF-Token": csrf})
            assert ok_del.status_code == 200
            assert ok_del.json() == {"deleted": True, "profile_id": "qa-account"}
            assert client.get(f"{base_url}/api/profiles").json()["profiles"] == []
            missing_del = client.delete(f"{base_url}/api/profiles/qa-account", headers={"X-CSRF-Token": csrf})
            assert missing_del.status_code == 404
    finally:
        _stop_test_server(server, thread)


def test_auto_run_sse_frames_verifiers_profile_save_and_sqlite_replay(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "profiles"
    server, thread, base_url, db_path, _ = _start_test_server(
        tmp_path,
        agent_factory=lambda run: FakeAgent(
            run,
            profiles_dir=profiles_dir,
            total_clicks=2,
            step_delay_sec=0.02,
            verify_verdict="FAIL" if "force-fail" in run["goal"] else "PASS",
        ),
    )
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)

            # Submit auto run with verifiers and save_profile_id
            create = client.post(
                f"{base_url}/api/runs",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": "Login & verify",
                    "target_url": "http://127.0.0.1:3000/login",
                    "goal": "Sign in and verify dashboard",
                    "mode": "auto",
                    "save_profile_id": "saved-login",
                    "verifiers": [{"type": "url_contains", "value": "127.0.0.1"}],
                },
            )
            assert create.status_code == 201, create.text
            run_id = create.json()["run"]["id"]

            # Subscribe to SSE stream until terminal 'done' event
            raw_lines: list[str] = []
            with client.stream("GET", f"{base_url}/api/runs/{run_id}/stream", timeout=5.0) as stream:
                assert stream.status_code == 200
                assert "text/event-stream" in stream.headers["content-type"]
                for line in stream.iter_lines():
                    raw_lines.append(line)
                    if line == "event: done":
                        # read remaining data line and blank separator
                        continue

            events = _parse_sse_events(raw_lines)
            event_types = [e["event"] for e in events]
            assert "snapshot" in event_types
            assert "done" in event_types

            detail = _wait_for_status(client, base_url, run_id, {"passed"})
            assert detail["run"]["verdict"]["verdict"] == "PASS"
            assert detail["run"]["verdict"]["profile_saved"] == "saved-login"
            assert len(detail["steps"]) == 4  # step 0 + 2 clicks + DONE
            assert detail["steps"][-1]["decision"]["operation"] == "DONE"
            assert detail["steps"][-1]["action"]["kind"] == "DONE"
            assert detail["steps"][-1]["page_changed"] is None

            # Profile was persisted on disk
            saved_state = load_storage_state("saved-login", profiles_dir=profiles_dir)
            assert len(saved_state["cookies"]) == 1

            # Authenticated frame download succeeds; unauthenticated returns 401
            frame_url = detail["steps"][0]["frame_url"]
            assert frame_url
            frame_resp = client.get(f"{base_url}{frame_url}")
            assert frame_resp.status_code == 200
            assert frame_resp.content == TINY_JPEG_BYTES
            assert httpx.get(f"{base_url}{frame_url}").status_code == 401

            # Verifier FAIL overrides agent DONE -> status='failed'
            fail_create = client.post(
                f"{base_url}/api/runs",
                headers={"X-CSRF-Token": csrf},
                json={
                    "target_url": "http://127.0.0.1:3000/",
                    "goal": "force-fail check",
                    "verifiers": [{"type": "url_contains", "value": "dashboard"}],
                },
            )
            assert fail_create.status_code == 201
            fail_id = fail_create.json()["run"]["id"]
            fail_detail = _wait_for_status(client, base_url, fail_id, {"failed"})
            assert fail_detail["run"]["verdict"]["verdict"] == "FAIL"

            # List runs endpoint
            runs_resp = client.get(f"{base_url}/api/runs")
            assert runs_resp.status_code == 200
            assert runs_resp.json()["total"] == 2
    finally:
        _stop_test_server(server, thread)

    # Reopen SQLite store from disk to verify durable persistence & replay
    reopened = RunStore(db_path)
    try:
        runs, total = reopened.list_runs()
        assert total == 2
        passed_run = next(r for r in runs if r["status"] == "passed")
        steps = reopened.list_steps(passed_run["id"])
        assert len(steps) >= 3
        assert steps[0]["frame_name"] == "step_0000.jpg"
    finally:
        reopened.close()


def test_step_mode_skip_execute_pause_resume_and_cancel(tmp_path: Path) -> None:
    created_agents: list[FakeAgent] = []

    def factory(run: dict[str, Any]) -> FakeAgent:
        agent = FakeAgent(
            run,
            profiles_dir=tmp_path / "profiles",
            total_clicks=2,
            step_delay_sec=0.05 if "slow" in run["goal"] else 0.0,
        )
        created_agents.append(agent)
        return agent

    server, thread, base_url, _, _ = _start_test_server(tmp_path, agent_factory=factory)
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            # 1) Step mode: predicts -> pauses -> skip -> execute -> resume -> finishes
            r1 = client.post(
                f"{base_url}/api/runs",
                headers=headers,
                json={"target_url": "http://127.0.0.1:3000", "goal": "Step mode test", "mode": "step"},
            )
            assert r1.status_code == 201
            run1_id = r1.json()["run"]["id"]

            paused1 = _wait_for_status(client, base_url, run1_id, {"paused"})
            assert paused1["live"]["pending_decision"]["operation"] == "CLICK"
            assert created_agents[0].act_calls == 0

            # Skip predicted action -> should NOT execute act, re-predicts and stays paused
            skip_resp = client.post(f"{base_url}/api/runs/{run1_id}/step", headers=headers, json={"action": "skip"})
            assert skip_resp.status_code == 200
            deadline = time.monotonic() + 3.0
            while created_agents[0].predict_calls < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert created_agents[0].act_calls == 0
            _wait_for_status(client, base_url, run1_id, {"paused"})

            # Execute single step
            exec_resp = client.post(f"{base_url}/api/runs/{run1_id}/step", headers=headers, json={"action": "execute"})
            assert exec_resp.status_code == 200
            deadline = time.monotonic() + 3.0
            while created_agents[0].act_calls < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            _wait_for_status(client, base_url, run1_id, {"paused"})
            assert created_agents[0].act_calls == 1

            # Resume into auto mode to complete remaining steps
            res_resp = client.post(f"{base_url}/api/runs/{run1_id}/resume", headers=headers)
            assert res_resp.status_code == 200
            done1 = _wait_for_status(client, base_url, run1_id, {"passed"})
            assert done1["run"]["status"] == "passed"
            assert created_agents[0].browser.closed is True

            # 2) Running task pause -> cancel
            r2 = client.post(
                f"{base_url}/api/runs",
                headers=headers,
                json={"target_url": "http://127.0.0.1:3000", "goal": "slow cancel test", "mode": "step"},
            )
            assert r2.status_code == 201
            run2_id = r2.json()["run"]["id"]
            _wait_for_status(client, base_url, run2_id, {"paused"})

            cancel_resp = client.post(f"{base_url}/api/runs/{run2_id}/cancel", headers=headers)
            assert cancel_resp.status_code == 200
            cancelled = _wait_for_status(client, base_url, run2_id, {"cancelled"})
            assert cancelled["run"]["stop_reason"] == "cancelled"
            assert created_agents[1].browser.closed is True
    finally:
        _stop_test_server(server, thread)


def test_review_regressions_auth_validation_queued_cancel_and_stale_page(tmp_path: Path) -> None:
    # 1) Non-ASCII cookie must return None (401), never raise UnicodeEncodeError
    auth = AuthManager(AuthConfig(bind_host="127.0.0.1", admin_password="pw", session_secret="sec"))
    assert auth.verify_session("héllo.sig") is None

    # 2) Invalid allowlist CIDR and max_concurrent_runs < 1 raise StartupAuthError
    with pytest.raises(StartupAuthError):
        create_server(
            auth_config=AuthConfig(
                bind_host="127.0.0.1",
                port=0,
                admin_password="pw",
                target_allowlist="10.0.0.0/999",
            ),
            db_path=tmp_path / "bad_cidr.sqlite3",
        )
    with pytest.raises(StartupAuthError):
        create_server(
            auth_config=AuthConfig(bind_host="127.0.0.1", port=0, admin_password="pw"),
            db_path=tmp_path / "bad_conc.sqlite3",
            max_concurrent_runs=0,
        )

    # 3) StalePage during act re-observes and re-predicts without blindly retrying; queued cancel doesn't leak controls
    created_goals: list[str] = []

    class StaleOnceAgent(FakeAgent):
        def __init__(self, run: dict[str, Any], *, profiles_dir: Path | None = None):
            super().__init__(run, profiles_dir=profiles_dir, total_clicks=1)
            self._raised_stale = False

        def command(self, name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            if name == "act" and not self._raised_stale:
                self._raised_stale = True
                self.state["decision"] = None
                raise StalePage("Page mutated before click")
            return super().command(name, body)

    def factory(run: dict[str, Any]) -> FakeAgent:
        created_goals.append(run["goal"])
        if "stale" in run["goal"]:
            return StaleOnceAgent(run, profiles_dir=tmp_path / "profiles")
        return FakeAgent(run, profiles_dir=tmp_path / "profiles", total_clicks=1)

    server, thread, base_url, _, _ = _start_test_server(tmp_path, agent_factory=factory)
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            # Malformed field types & invalid choice_backend return 400 cleanly
            for bad_payload in [
                {"target_url": "http://127.0.0.1:3000", "goal": "x", "title": 123},
                {"target_url": "http://127.0.0.1:3000", "goal": "x", "mode": ["auto"]},
                {"target_url": "http://127.0.0.1:3000", "goal": "x", "choice_backend": "bogus"},
            ]:
                resp = client.post(f"{base_url}/api/runs", headers=headers, json=bad_payload)
                assert resp.status_code == 400, f"Expected 400 for {bad_payload}, got {resp.status_code}"

            # StalePage run recovers cleanly and completes
            stale_resp = client.post(
                f"{base_url}/api/runs",
                headers=headers,
                json={"target_url": "http://127.0.0.1:3000", "goal": "stale recovery test"},
            )
            assert stale_resp.status_code == 201
            stale_id = stale_resp.json()["run"]["id"]
            stale_detail = _wait_for_status(client, base_url, stale_id, {"passed"})
            assert stale_detail["run"]["status"] == "passed"

            # Block the single worker with a step-mode run, enqueue a second run, and cancel the queued run
            blocker = client.post(
                f"{base_url}/api/runs",
                headers=headers,
                json={"target_url": "http://127.0.0.1:3000", "goal": "blocker", "mode": "step"},
            )
            blocker_id = blocker.json()["run"]["id"]
            _wait_for_status(client, base_url, blocker_id, {"paused"})

            # Unhashable step action returns 400 cleanly
            bad_step = client.post(
                f"{base_url}/api/runs/{blocker_id}/step",
                headers=headers,
                json={"action": ["execute"]},
            )
            assert bad_step.status_code == 400

            queued = client.post(
                f"{base_url}/api/runs",
                headers=headers,
                json={"target_url": "http://127.0.0.1:3000", "goal": "should-never-start"},
            )
            queued_id = queued.json()["run"]["id"]
            cancel_q = client.post(f"{base_url}/api/runs/{queued_id}/cancel", headers=headers)
            assert cancel_q.status_code == 200
            assert cancel_q.json()["run"]["status"] == "cancelled"
            assert queued_id not in server.runner._controls

            # Release blocker so worker drains the queue and confirms cancelled run never starts
            client.post(f"{base_url}/api/runs/{blocker_id}/cancel", headers=headers)
            _wait_for_status(client, base_url, blocker_id, {"cancelled"})
            time.sleep(0.1)
            assert "should-never-start" not in created_goals
            assert client.get(f"{base_url}/api/runs/{queued_id}").json()["run"]["status"] == "cancelled"
    finally:
        _stop_test_server(server, thread)


def test_review_round2_malformed_ipv6_url_and_xff_rate_limit(tmp_path: Path) -> None:
    # 1) Malformed IPv6 URLs must raise TargetNotAllowedError (403) instead of uncaught ValueError (500)
    allowlist = TargetAllowlist("127.0.0.1,localhost,::1")
    for bad_url in ("http://[::1/", "http://127.0.0.1]/"):
        with pytest.raises(TargetNotAllowedError):
            validate_target_url(bad_url, allowlist=allowlist, resolve_dns=False)

    # 2) With trust_proxy=True, rate limiting must key off the rightmost X-Forwarded-For entry
    #    so clients cannot spoof the leftmost entry to bypass LoginRateLimiter.
    cfg = AuthConfig(
        bind_host="127.0.0.1",
        port=0,
        admin_username="admin",
        admin_password="s3cr3t-pass!",
        session_secret="test-session-secret-0123456789",
        trust_proxy=True,
        rate_limit_max_failures=2,
        rate_limit_base_backoff_sec=30.0,
    )
    server = create_server(
        auth_config=cfg,
        db_path=tmp_path / "r2.sqlite3",
        artifacts_dir=tmp_path / "artifacts",
        profiles_dir=tmp_path / "profiles",
        agent_factory=lambda run: FakeAgent(run, profiles_dir=tmp_path / "profiles"),
        resolve_dns=False,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    try:
        with httpx.Client() as client:
            # Spoofed leftmost XFF changes on every request, but proxy-appended rightmost IP is constant
            for spoofed in ("198.51.100.1", "198.51.100.2"):
                resp = client.post(
                    f"{base_url}/api/auth/login",
                    headers={"X-Forwarded-For": f"{spoofed}, 10.20.30.40"},
                    json={"username": "admin", "password": "wrong"},
                )
                assert resp.status_code == 401

            blocked = client.post(
                f"{base_url}/api/auth/login",
                headers={"X-Forwarded-For": "198.51.100.3, 10.20.30.40"},
                json={"username": "admin", "password": "s3cr3t-pass!"},
            )
            assert blocked.status_code == 429

            # Different real client IP behind proxy can still log in and gets 403 on malformed IPv6 target_url
            login_ok = client.post(
                f"{base_url}/api/auth/login",
                headers={"X-Forwarded-For": "10.20.30.41"},
                json={"username": "admin", "password": "s3cr3t-pass!"},
            )
            assert login_ok.status_code == 200
            csrf = login_ok.json()["csrf_token"]
            bad_ipv6_resp = client.post(
                f"{base_url}/api/runs",
                headers={"X-CSRF-Token": csrf, "X-Forwarded-For": "10.20.30.41"},
                json={"target_url": "http://[::1/", "goal": "test"},
            )
            assert bad_ipv6_resp.status_code == 403
    finally:
        _stop_test_server(server, thread)
