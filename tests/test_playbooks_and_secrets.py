"""Offline unit and HTTP integration tests for JEV-4 environments, secrets, playbooks, and suites."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from jev_ultrafast.auth import AuthConfig
from jev_ultrafast.environments import (
    REDACTED_MASK,
    EnvironmentStore,
    SecretBox,
    SecretDecryptionError,
    SecretRedactor,
    TemplateRenderError,
    render_goal_for_execution,
    render_template,
)
from jev_ultrafast.playbooks import BUILTIN_PLAYBOOKS, SUITE_TERMINAL_STATUSES
from jev_ultrafast.server import create_server
from jev_ultrafast.store import TERMINAL_STATUSES
from jev_ultrafast.verifiers import validate_verifier_rules

TINY_JPEG_B64 = base64.b64encode(
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
).decode("ascii")


class FakeBrowser:
    def __init__(self, *, url: str = "http://127.0.0.1:30080/studio", saved_profiles: list[str] | None = None):
        self.url = url
        self.saved_profiles = saved_profiles if saved_profiles is not None else []
        self.closed = False

    def observe(self, *, screenshot: bool = False) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": "MiraShot Studio",
            "fingerprint": "fp-final",
            "actions": [],
            "screenshot": TINY_JPEG_B64 if screenshot else None,
        }

    def telemetry_snapshot(self) -> dict[str, Any]:
        return {
            "counts": {"console_errors": 0, "exceptions": 0, "http_5xx": 0, "websocket_errors": 0},
            "console_events": [],
            "exceptions": [],
            "network_failures": [],
            "websocket_errors": [],
        }

    def save_profile(self, profile_id: str, *, profiles_dir: Path | None = None) -> None:
        self.saved_profiles.append(profile_id)

    def close(self) -> None:
        self.closed = True


class RecordingFakeAgent:
    """Offline fake Agent that records runtime_goal, simulates password typing, and emits deterministic verdicts."""

    def __init__(
        self,
        run: dict[str, Any],
        *,
        verdict_label: str = "PASS",
        typed_password: str | None = None,
        field_label: str = "Password",
        step_delay: float = 0.0,
        saved_profiles: list[str] | None = None,
    ):
        self.run = run
        self.screenshots = True
        self.verdict_label = verdict_label
        self.typed_password = typed_password
        self.field_label = field_label
        self.step_delay = step_delay
        self._step = 0
        self.browser = FakeBrowser(url=run["target_url"], saved_profiles=saved_profiles)
        self.state: dict[str, Any] = {
            "browser": self.browser,
            "goal": run["goal"],
            "page": {
                "url": run["target_url"],
                "title": "Login",
                "fingerprint": "fp-0",
                "actions": [],
                "screenshot": TINY_JPEG_B64,
            },
            "decision": None,
            "history": [],
            "status": "ready",
            "stop_reason": None,
            "elapsed_ms": 0,
        }

    def snapshot(self) -> dict[str, Any]:
        elements = [
            {
                "id": "e1",
                "role": "textbox",
                "label": self.field_label,
                "value": self.typed_password if (self._step > 0 and self.typed_password) else "",
            }
        ]
        return {**{k: v for k, v in self.state.items() if k != "browser"}, "elements": elements}

    def command(self, name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.step_delay > 0:
            time.sleep(self.step_delay)
        if name == "predict":
            if self._step == 0 and self.typed_password is not None:
                self.state["decision"] = {
                    "operation": "TYPE_TEXT",
                    "target": "e1",
                    "choice": "e1",
                    "confidence": 0.99,
                    "latency_ms": 5,
                    "backend": "fake",
                }
            else:
                self.state["decision"] = {
                    "operation": "DONE",
                    "target": None,
                    "choice": "DONE",
                    "confidence": 0.99,
                    "latency_ms": 3,
                    "backend": "fake",
                }
            self.state["status"] = "predicted"
            return self.snapshot()

        if name == "act":
            decision = self.state["decision"]
            self.state["decision"] = None
            if decision["choice"] == "DONE":
                self.state["status"] = "done"
                self.state["stop_reason"] = "done"
                return self.snapshot()
            self._step += 1
            self.state["history"].append(
                {
                    "step": self._step,
                    "action": self.field_label,
                    "kind": "fill",
                    "text": self.typed_password,
                    "page_changed": True,
                }
            )
            self.state["page"] = {
                "url": "http://127.0.0.1:30080/studio",
                "title": f"Studio (entered {self.typed_password})",
                "fingerprint": f"fp-{self._step}",
                "actions": [],
                "screenshot": TINY_JPEG_B64,
            }
            self.state["elapsed_ms"] = 25
            self.state["status"] = "ready"
            return self.snapshot()

        raise ValueError(f"Unsupported command {name}")

    def verify(self, rules: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "verdict": self.verdict_label,
            "verified": True,
            "rule_count": len(rules),
            "note": f"Verified with secret={self.typed_password}" if self.typed_password else "Verified",
        }

    def close(self) -> None:
        self.browser.close()


def _start_test_server(tmp_path: Path, *, agent_factory: Any = None, allowlist: str | None = None):
    cfg = AuthConfig(
        bind_host="127.0.0.1",
        port=0,
        admin_username="admin",
        admin_password="admin-test-password",
        session_secret="test-session-secret-0123456789abcdef",
        target_allowlist=allowlist,
    )
    server = create_server(
        auth_config=cfg,
        db_path=tmp_path / "workbench.sqlite3",
        artifacts_dir=tmp_path / "artifacts",
        profiles_dir=tmp_path / "profiles",
        agent_factory=agent_factory,
        resolve_dns=False,
        secrets_key="test-master-secrets-key-0123456789",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    return server, thread, base_url


def _login(client: httpx.Client, base_url: str) -> str:
    resp = client.post(
        f"{base_url}/api/auth/login",
        json={"username": "admin", "password": "admin-test-password"},
    )
    assert resp.status_code == 200
    return resp.json()["csrf_token"]


def _wait_suite_done(client: httpx.Client, base_url: str, suite_id: str, *, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"{base_url}/api/suites/{suite_id}")
        assert resp.status_code == 200
        suite = resp.json()["suite_run"]
        if suite["status"] in SUITE_TERMINAL_STATUSES:
            return suite
        time.sleep(0.05)
    raise TimeoutError(f"Suite {suite_id} did not finish within {timeout}s")


def _wait_run_done(client: httpx.Client, base_url: str, run_id: str, *, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"{base_url}/api/runs/{run_id}")
        assert resp.status_code == 200
        detail = resp.json()
        if detail["run"]["status"] in TERMINAL_STATUSES:
            return detail
        time.sleep(0.05)
    raise TimeoutError(f"Run {run_id} did not finish within {timeout}s")


def test_secret_box_encrypt_decrypt_tamper_and_keyfile_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("JEV_SECRETS_KEY", raising=False)
    box = SecretBox(b"super-secret-master-key-bytes")
    ct1 = box.encrypt("my-password-123", aad=b"env1:TEST_PASSWORD")
    ct2 = box.encrypt("my-password-123", aad=b"env1:TEST_PASSWORD")
    assert ct1.startswith("enc:v1:")
    assert ct1 != ct2  # random nonce each time
    assert "my-password-123" not in ct1
    assert box.decrypt(ct1, aad=b"env1:TEST_PASSWORD") == "my-password-123"

    # Wrong AAD fails authentication
    with pytest.raises(SecretDecryptionError):
        box.decrypt(ct1, aad=b"env2:TEST_PASSWORD")

    # Tampered ciphertext fails authentication
    tampered = ct1[:-2] + ("AA" if ct1[-2:] != "AA" else "BB")
    with pytest.raises(SecretDecryptionError):
        box.decrypt(tampered, aad=b"env1:TEST_PASSWORD")

    # Wrong master key fails authentication
    other_box = SecretBox(b"different-master-key-bytes-1234")
    with pytest.raises(SecretDecryptionError):
        other_box.decrypt(ct1, aad=b"env1:TEST_PASSWORD")

    # File-backed DB auto-generates 0600 key file that survives restart
    db_path = tmp_path / "persist.sqlite3"
    store1 = EnvironmentStore(db_path)
    store1.update_environment("video-maker-local-k3s", secrets_patch={"TEST_ACCOUNT_PASSWORD": "RestartSecret!42"})
    store1.close()

    key_file = tmp_path / ".jev_secrets.key"
    assert key_file.is_file()
    assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600

    store2 = EnvironmentStore(db_path)
    try:
        secrets_out = store2.resolve_runtime_secrets("video-maker-local-k3s")
        assert secrets_out["TEST_ACCOUNT_PASSWORD"] == "RestartSecret!42"
    finally:
        store2.close()


def test_template_rendering_and_security_boundaries():
    # Non-recursive single-pass substitution prevents template injection
    rendered = render_template("Hello {{A}} and {{B}}", {"A": "{{B}}", "B": "world"})
    assert rendered == "Hello {{B}} and world"

    # Missing variables fail fast
    with pytest.raises(TemplateRenderError) as exc_info:
        render_template("Use {{MISSING_ONE}} and {{MISSING_TWO}}", {"OTHER": "x"})
    assert exc_info.value.missing_variables == ["MISSING_ONE", "MISSING_TWO"]

    # Forbidden secret keys in URL/verifier fields fail fast
    with pytest.raises(TemplateRenderError):
        render_template("/login?pw={{TEST_ACCOUNT_PASSWORD}}", {}, forbidden_keys={"TEST_ACCOUNT_PASSWORD"})

    # Dual goal rendering: runtime has plaintext, display has constant mask
    goal = render_goal_for_execution(
        "Login with {{TEST_ACCOUNT_EMAIL}} / {{TEST_ACCOUNT_PASSWORD}} on {{PROJECT_PREFIX}}",
        variables={"PROJECT_PREFIX": "smoke"},
        secrets_map={"TEST_ACCOUNT_EMAIL": "qa@example.com", "TEST_ACCOUNT_PASSWORD": "TopSecret!99"},
    )
    assert "TopSecret!99" in goal.runtime_goal
    assert "qa@example.com" in goal.runtime_goal
    assert "TopSecret!99" not in goal.display_goal
    assert "qa@example.com" not in goal.display_goal
    assert goal.display_goal == f"Login with {REDACTED_MASK} / {REDACTED_MASK} on smoke"

    # Redactor masks plaintext, URL-encoded secret, and password field labels
    redactor = SecretRedactor(["TopSecret!99"])
    assert redactor.redact_text("pw=TopSecret%2199&raw=TopSecret!99") == f"pw={REDACTED_MASK}&raw={REDACTED_MASK}"
    masked_action = redactor.redact_action_payload(
        {"action": "请输入登录密码", "kind": "fill", "text": "any-untracked-pw"}
    )
    assert masked_action is not None and masked_action["text"] == REDACTED_MASK


def test_environments_api_crud_secret_desensitization_and_ssrf(tmp_path: Path):
    server, _thread, base_url = _start_test_server(tmp_path)
    try:
        with httpx.Client() as client:
            # Unauthenticated access rejected
            assert client.get(f"{base_url}/api/environments").status_code == 401

            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            # Built-ins seeded
            resp = client.get(f"{base_url}/api/environments")
            assert resp.status_code == 200
            env_ids = {e["id"] for e in resp.json()["environments"]}
            assert {"video-maker-local-k3s", "mirashot-cn", "mirashot-global", "custom-web"} <= env_ids

            # Missing CSRF rejected on mutating endpoints
            assert (
                client.post(
                    f"{base_url}/api/environments",
                    json={"id": "no-csrf", "name": "No CSRF", "base_url": "http://127.0.0.1:9000"},
                ).status_code
                == 403
            )

            # SSRF cloud metadata blocked on base_url
            bad_env = client.post(
                f"{base_url}/api/environments",
                headers=headers,
                json={"id": "imds-env", "name": "IMDS", "base_url": "http://169.254.169.254/latest"},
            )
            assert bad_env.status_code == 400

            # Create custom environment with secrets
            secret_pw = "UltraSecretPass#2026"
            created = client.post(
                f"{base_url}/api/environments",
                headers=headers,
                json={
                    "id": "staging-local",
                    "name": "Staging Local",
                    "base_url": "http://127.0.0.1:30081/",
                    "default_profile_id": "staging-local",
                    "variables": {"PROJECT_PREFIX": "stg"},
                    "secrets": {
                        "TEST_ACCOUNT_EMAIL": "qa@local.test",
                        "TEST_ACCOUNT_PASSWORD": secret_pw,
                    },
                },
            )
            assert created.status_code == 201
            assert secret_pw not in created.text
            assert "qa@local.test" not in created.text
            env_obj = created.json()["environment"]
            assert env_obj["base_url"] == "http://127.0.0.1:30081"
            assert env_obj["secrets"]["TEST_ACCOUNT_PASSWORD"]["has_value"] is True
            assert "ciphertext" not in env_obj["secrets"]["TEST_ACCOUNT_PASSWORD"]

            # Raw SQLite row must NOT contain plaintext secret
            conn = sqlite3.connect(tmp_path / "workbench.sqlite3")
            raw_secrets_json = conn.execute(
                "SELECT secrets_json FROM environments WHERE id = 'staging-local'"
            ).fetchone()[0]
            conn.close()
            assert secret_pw not in raw_secrets_json
            assert "enc:v1:" in raw_secrets_json

            # PUT patch semantics: omitting secrets preserves existing; adding API_TOKEN keeps others; null deletes
            upd1 = client.put(
                f"{base_url}/api/environments/staging-local",
                headers=headers,
                json={"name": "Staging Updated"},
            )
            assert upd1.status_code == 200
            assert set(upd1.json()["environment"]["secrets"].keys()) == {
                "TEST_ACCOUNT_EMAIL",
                "TEST_ACCOUNT_PASSWORD",
            }

            upd2 = client.put(
                f"{base_url}/api/environments/staging-local",
                headers=headers,
                json={"secrets": {"API_TOKEN": "tok-999", "TEST_ACCOUNT_EMAIL": None}},
            )
            assert upd2.status_code == 200
            assert set(upd2.json()["environment"]["secrets"].keys()) == {"TEST_ACCOUNT_PASSWORD", "API_TOKEN"}
            assert "tok-999" not in upd2.text

            # Empty secret string rejected with 400
            bad_patch = client.put(
                f"{base_url}/api/environments/staging-local",
                headers=headers,
                json={"secrets": {"TEST_ACCOUNT_PASSWORD": "   "}},
            )
            assert bad_patch.status_code == 400

            # Deleting built-in returns 409; deleting custom succeeds
            del_builtin = client.delete(f"{base_url}/api/environments/video-maker-local-k3s", headers=headers)
            assert del_builtin.status_code == 409
            assert client.delete(f"{base_url}/api/environments/staging-local", headers=headers).status_code == 200
            assert client.get(f"{base_url}/api/environments/staging-local").status_code == 404
    finally:
        server.close_all()


def test_playbooks_builtins_crud_and_clone(tmp_path: Path):
    # Verify all built-in playbooks have valid verifiers and no CSS selector hacks
    assert len(BUILTIN_PLAYBOOKS) == 5
    for pb in BUILTIN_PLAYBOOKS:
        validate_verifier_rules(pb["verifiers"])
        assert "querySelector" not in pb["goal_template"]
        assert "xpath" not in pb["goal_template"].lower()

    server, _thread, base_url = _start_test_server(tmp_path)
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            resp = client.get(f"{base_url}/api/playbooks?category=video_maker")
            assert resp.status_code == 200
            vm_ids = [p["id"] for p in resp.json()["playbooks"]]
            assert vm_ids == [
                "vm-01-auth-and-studio",
                "vm-02-create-project-and-chat",
                "vm-03-shot-image-generation-e2e",
                "vm-04-shot-video-and-timeline-preview-e2e",
            ]

            # Edit built-in playbook online
            upd = client.put(
                f"{base_url}/api/playbooks/vm-02-create-project-and-chat",
                headers=headers,
                json={"timeout_sec": 240.0},
            )
            assert upd.status_code == 200
            assert upd.json()["playbook"]["timeout_sec"] == 240.0

            # Clone built-in playbook into editable/deletable custom playbook
            cloned = client.post(
                f"{base_url}/api/playbooks/vm-01-auth-and-studio/clone",
                headers=headers,
                json={"id": "vm-01-custom", "name": "Custom Auth"},
            )
            assert cloned.status_code == 201
            assert cloned.json()["playbook"]["is_builtin"] is False
            assert cloned.json()["playbook"]["save_profile"] is True

            # Built-in cannot be deleted (409), cloned custom can be deleted (200)
            assert client.delete(f"{base_url}/api/playbooks/vm-01-auth-and-studio", headers=headers).status_code == 409
            assert client.delete(f"{base_url}/api/playbooks/vm-01-custom", headers=headers).status_code == 200
    finally:
        server.close_all()


def test_suite_secret_injection_and_full_log_redaction(tmp_path: Path):
    secret_email = "e2e-admin@mirashot.local"
    secret_password = "P@ssw0rd!VerySecret#88"
    captured_runs: list[dict[str, Any]] = []
    saved_profiles: list[str] = []

    def agent_factory(run: dict[str, Any]) -> RecordingFakeAgent:
        captured_runs.append(dict(run))
        return RecordingFakeAgent(
            run,
            verdict_label="PASS",
            typed_password=secret_password,
            field_label="Password",
            saved_profiles=saved_profiles,
        )

    server, _thread, base_url = _start_test_server(tmp_path, agent_factory=agent_factory)
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            # Configure secrets on built-in local K3s environment
            put_resp = client.put(
                f"{base_url}/api/environments/video-maker-local-k3s",
                headers=headers,
                json={
                    "secrets": {
                        "TEST_ACCOUNT_EMAIL": secret_email,
                        "TEST_ACCOUNT_PASSWORD": secret_password,
                    }
                },
            )
            assert put_resp.status_code == 200

            # Run full 4-step video_maker suite serially
            run_resp = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "title": "MiraShot Local Full Smoke",
                    "environment_id": "video-maker-local-k3s",
                    "playbook_ids": [
                        "vm-01-auth-and-studio",
                        "vm-02-create-project-and-chat",
                        "vm-03-shot-image-generation-e2e",
                        "vm-04-shot-video-and-timeline-preview-e2e",
                    ],
                },
            )
            assert run_resp.status_code == 201
            assert secret_password not in run_resp.text
            assert secret_email not in run_resp.text
            suite_id = run_resp.json()["suite_run"]["id"]

            suite = _wait_suite_done(client, base_url, suite_id)
            assert suite["status"] == "passed"
            assert suite["summary"]["total"] == 4
            assert suite["summary"]["passed"] == 4
            assert suite["summary"]["short_circuited"] is False
            assert len(captured_runs) == 4

            # Verify Agent received real plaintext password in memory for step 1 login
            assert secret_email in captured_runs[0]["goal"]
            assert secret_password in captured_runs[0]["goal"]

            # Verify shared profile propagation: all 4 steps used same profile_id, step 1 saved profile
            assert all(r["profile_id"] == "video-maker-local-k3s" for r in captured_runs)
            assert captured_runs[0]["save_profile_id"] == "video-maker-local-k3s"
            assert saved_profiles == ["video-maker-local-k3s"]

            # Verify suite API response and every child run API response contain ZERO plaintext secrets
            suite_json = json.dumps(suite, ensure_ascii=False)
            assert secret_password not in suite_json
            assert secret_email not in suite_json

            for item in suite["items"]:
                assert item["status"] == "passed"
                assert item["run_id"]
                assert item["step_count"] >= 1
                run_detail = client.get(f"{base_url}/api/runs/{item['run_id']}").json()
                run_detail_text = json.dumps(run_detail, ensure_ascii=False)
                assert secret_password not in run_detail_text
                assert secret_email not in run_detail_text
                fill_steps = [s for s in run_detail["steps"] if (s.get("action") or {}).get("kind") == "fill"]
                assert fill_steps
                assert fill_steps[0]["action"]["text"] == REDACTED_MASK

            # Direct SQLite audit across ALL tables: plaintext password MUST NOT exist anywhere in DB!
            conn = sqlite3.connect(tmp_path / "workbench.sqlite3")
            for table in ("runs", "run_steps", "environments", "playbooks", "suite_runs"):
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                dump = json.dumps(rows, ensure_ascii=False)
                assert secret_password not in dump, f"Plaintext password leaked into SQLite table {table}!"
                assert secret_email not in dump, f"Plaintext secret email leaked into SQLite table {table}!"
            conn.close()
    finally:
        server.close_all()


def test_suite_short_circuit_and_continue_on_failure_and_ssrf(tmp_path: Path):
    executed_playbooks: list[str] = []

    def agent_factory(run: dict[str, Any]) -> RecordingFakeAgent:
        pb_id = (run.get("config") or {}).get("playbook_id")
        executed_playbooks.append(str(pb_id))
        verdict = "FAIL" if pb_id == "vm-02-create-project-and-chat" else "PASS"
        return RecordingFakeAgent(run, verdict_label=verdict)

    server, _thread, base_url = _start_test_server(tmp_path, agent_factory=agent_factory)
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            # 1) Missing required secrets on vm-01 fails fast with 400 before creating suite
            missing_resp = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "environment_id": "video-maker-local-k3s",
                    "playbook_ids": ["vm-01-auth-and-studio"],
                },
            )
            assert missing_resp.status_code == 400

            # 2) Remote environment not in default JEV_TARGET_ALLOWLIST fails fast with 403
            ssrf_resp = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "environment_id": "mirashot-cn",
                    "playbook_ids": ["vm-02-create-project-and-chat"],
                },
            )
            assert ssrf_resp.status_code == 403

            # Set credentials for local K3s
            client.put(
                f"{base_url}/api/environments/video-maker-local-k3s",
                headers=headers,
                json={
                    "secrets": {
                        "TEST_ACCOUNT_EMAIL": "qa@local",
                        "TEST_ACCOUNT_PASSWORD": "pw-12345",
                    }
                },
            )

            # 3) stop_on_failure=True short-circuits after vm-02 fails
            executed_playbooks.clear()
            sc_resp = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "environment_id": "video-maker-local-k3s",
                    "playbook_ids": [
                        "vm-01-auth-and-studio",
                        "vm-02-create-project-and-chat",
                        "vm-03-shot-image-generation-e2e",
                        "vm-04-shot-video-and-timeline-preview-e2e",
                    ],
                    "stop_on_failure": True,
                },
            )
            assert sc_resp.status_code == 201
            sc_suite = _wait_suite_done(client, base_url, sc_resp.json()["suite_run"]["id"])
            assert sc_suite["status"] == "failed"
            assert sc_suite["summary"]["short_circuited"] is True
            assert sc_suite["summary"]["passed"] == 1
            assert sc_suite["summary"]["failed"] == 1
            assert sc_suite["summary"]["skipped"] == 2
            assert executed_playbooks == ["vm-01-auth-and-studio", "vm-02-create-project-and-chat"]
            assert sc_suite["items"][2]["status"] == "skipped"
            assert sc_suite["items"][2]["skip_reason"] == "short_circuited_after:vm-02-create-project-and-chat:failed"
            assert sc_suite["items"][3]["status"] == "skipped"

            # 4) stop_on_failure=False continues through all 4 playbooks
            executed_playbooks.clear()
            cont_resp = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "environment_id": "video-maker-local-k3s",
                    "playbook_ids": [
                        "vm-01-auth-and-studio",
                        "vm-02-create-project-and-chat",
                        "vm-03-shot-image-generation-e2e",
                        "vm-04-shot-video-and-timeline-preview-e2e",
                    ],
                    "stop_on_failure": False,
                },
            )
            assert cont_resp.status_code == 201
            cont_suite = _wait_suite_done(client, base_url, cont_resp.json()["suite_run"]["id"])
            assert cont_suite["status"] == "failed"
            assert cont_suite["summary"]["short_circuited"] is False
            assert cont_suite["summary"]["passed"] == 3
            assert cont_suite["summary"]["failed"] == 1
            assert cont_suite["summary"]["skipped"] == 0
            assert len(executed_playbooks) == 4

            # 5) GET /api/suites lists history
            list_resp = client.get(f"{base_url}/api/suites")
            assert list_resp.status_code == 200
            assert list_resp.json()["total"] == 2
    finally:
        server.close_all()


def test_single_run_with_playbook_and_suite_cancel(tmp_path: Path):
    secret_pw = "SingleRunSecret!77"

    def agent_factory(run: dict[str, Any]) -> RecordingFakeAgent:
        return RecordingFakeAgent(run, verdict_label="PASS", typed_password=secret_pw, step_delay=0.12)

    server, _thread, base_url = _start_test_server(tmp_path, agent_factory=agent_factory)
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            client.put(
                f"{base_url}/api/environments/video-maker-local-k3s",
                headers=headers,
                json={
                    "secrets": {
                        "TEST_ACCOUNT_EMAIL": "single@local",
                        "TEST_ACCOUNT_PASSWORD": secret_pw,
                    }
                },
            )

            # Single run via POST /api/runs using environment_id + playbook_id
            run_resp = client.post(
                f"{base_url}/api/runs",
                headers=headers,
                json={
                    "environment_id": "video-maker-local-k3s",
                    "playbook_id": "vm-01-auth-and-studio",
                },
            )
            assert run_resp.status_code == 201
            assert secret_pw not in run_resp.text
            run_id = run_resp.json()["run"]["id"]
            detail = _wait_run_done(client, base_url, run_id)
            assert detail["run"]["status"] == "passed"
            assert secret_pw not in json.dumps(detail, ensure_ascii=False)

            # Start a 3-step suite and cancel it mid-flight
            suite_resp = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "environment_id": "video-maker-local-k3s",
                    "playbook_ids": [
                        "vm-01-auth-and-studio",
                        "vm-02-create-project-and-chat",
                        "vm-03-shot-image-generation-e2e",
                    ],
                },
            )
            assert suite_resp.status_code == 201
            suite_id = suite_resp.json()["suite_run"]["id"]
            time.sleep(0.05)
            cancel_resp = client.post(f"{base_url}/api/suites/{suite_id}/cancel", headers=headers)
            assert cancel_resp.status_code == 200
            final_suite = _wait_suite_done(client, base_url, suite_id)
            assert final_suite["status"] == "cancelled"
            assert any(item["status"] == "skipped" for item in final_suite["items"])
    finally:
        server.close_all()


def test_review_round1_regressions_secrets_precedence_symlinks_and_input_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("JEV_SECRETS_KEY", raising=False)

    # F1: Encrypted secrets take precedence over plaintext variables and remain masked in display_goal
    rendered = render_goal_for_execution(
        "Use {{TEST_ACCOUNT_PASSWORD}} and {{PROJECT_PREFIX}}",
        variables={"TEST_ACCOUNT_PASSWORD": "plaintext-override", "PROJECT_PREFIX": "smoke"},
        secrets_map={"TEST_ACCOUNT_PASSWORD": "RealEncryptedSecret!1"},
    )
    assert "RealEncryptedSecret!1" in rendered.runtime_goal
    assert "plaintext-override" not in rendered.runtime_goal
    assert "RealEncryptedSecret!1" not in rendered.display_goal
    assert "plaintext-override" not in rendered.display_goal
    assert rendered.display_goal == f"Use {REDACTED_MASK} and smoke"

    # F5: Symlinked .jev_secrets.key is rejected; AAD with '|' cannot collide
    target_key = tmp_path / "other.key"
    target_key.write_bytes(b"0123456789abcdef0123456789abcdef")
    sym_dir = tmp_path / "symdb"
    sym_dir.mkdir()
    (sym_dir / ".jev_secrets.key").symlink_to(target_key)
    with pytest.raises(ValueError, match="symlink"):
        SecretBox.from_env_or_db_path(sym_dir / "db.sqlite3")

    box = SecretBox(b"super-secret-master-key-bytes")
    ct = box.encrypt("val", aad=b"a|b")
    with pytest.raises(SecretDecryptionError):
        box.decrypt(ct, aad=b"a")

    # F2, F3, F4: HTTP input validation for malformed types and explicit nulls
    server, _thread, base_url = _start_test_server(tmp_path)
    try:
        with httpx.Client() as client:
            csrf = _login(client, base_url)
            headers = {"X-CSRF-Token": csrf}

            # F2: Non-string title / profile_id / environment_id in POST /api/suites/run -> 400 (not 500)
            for bad_payload in (
                {"playbook_ids": ["vm-02-create-project-and-chat"], "title": 123},
                {"playbook_ids": ["vm-02-create-project-and-chat"], "profile_id": 456},
                {"playbook_ids": ["vm-02-create-project-and-chat"], "environment_id": 789},
            ):
                resp = client.post(f"{base_url}/api/suites/run", headers=headers, json=bad_payload)
                assert resp.status_code == 400, f"Expected 400 for {bad_payload}, got {resp.status_code}"

            # F3: Non-string environment_id / playbook_id / target_url in POST /api/runs -> 400
            for bad_run in (
                {"environment_id": 123, "goal": "test"},
                {"playbook_id": 123},
                {"environment_id": "video-maker-local-k3s", "target_url": 123, "goal": "test"},
                {"environment_id": "video-maker-local-k3s", "url_path": ["bad"], "goal": "test"},
            ):
                resp = client.post(f"{base_url}/api/runs", headers=headers, json=bad_run)
                assert resp.status_code == 400, f"Expected 400 for {bad_run}, got {resp.status_code}"

            # F4: Explicit null on required fields in PUT /api/environments/{id} and PUT /api/playbooks/{id} -> 400
            for bad_env_put in ({"name": None}, {"base_url": None}, {"variables": None}, {"secrets": None}):
                resp = client.put(
                    f"{base_url}/api/environments/video-maker-local-k3s",
                    headers=headers,
                    json=bad_env_put,
                )
                assert resp.status_code == 400, f"Expected 400 for {bad_env_put}, got {resp.status_code}"

            for bad_pb_put in (
                {"name": None},
                {"goal_template": None},
                {"save_profile": None},
                {"verifiers": None},
                {"default_variables": None},
            ):
                resp = client.put(
                    f"{base_url}/api/playbooks/vm-02-create-project-and-chat",
                    headers=headers,
                    json=bad_pb_put,
                )
                assert resp.status_code == 400, f"Expected 400 for {bad_pb_put}, got {resp.status_code}"

            # Verify verifiers and default_variables were NOT wiped by the rejected PUTs
            pb_after = client.get(f"{base_url}/api/playbooks/vm-02-create-project-and-chat").json()["playbook"]
            assert len(pb_after["verifiers"]) == 3
            assert "STORY_PROMPT" in pb_after["default_variables"]

            # R2 F6: Rendered goal empty/whitespace or exceeding max length fails fast with 400 on suite submit
            empty_goal_suite = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "playbook_ids": ["custom-freeform"],
                    "variables": {"TARGET_URL": "http://127.0.0.1:30080/", "GOAL": "   "},
                },
            )
            assert empty_goal_suite.status_code == 400

            # Over-length rendered goal (> 4000 chars) via custom playbook + variables fails fast with 400
            long_pb = client.post(
                f"{base_url}/api/playbooks",
                headers=headers,
                json={
                    "id": "long-goal-pb",
                    "name": "Long Goal",
                    "url_path": "/",
                    "goal_template": "{{A}} {{B}} {{C}}",
                },
            )
            assert long_pb.status_code == 201
            overlong_suite = client.post(
                f"{base_url}/api/suites/run",
                headers=headers,
                json={
                    "environment_id": "video-maker-local-k3s",
                    "playbook_ids": ["long-goal-pb"],
                    "variables": {"A": "x" * 1800, "B": "y" * 1800, "C": "z" * 1000},
                },
            )
            assert overlong_suite.status_code == 400
    finally:
        server.close_all()
