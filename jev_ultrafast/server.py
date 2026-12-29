"""Intranet authenticated HTTP & SSE server for the Jev Ultrafast E2E test workbench."""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
from collections.abc import Callable, Sequence
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .auth import (
    SESSION_COOKIE_NAME,
    AuthConfig,
    AuthManager,
    LoginRateLimitedError,
    SessionInfo,
    StartupAuthError,
    TargetAllowlist,
    TargetNotAllowedError,
)
from .environments import (
    BuiltinResourceError,
    DuplicateResourceError,
    EnvironmentNotFoundError,
    EnvironmentStore,
    SecretDecryptionError,
    TemplateRenderError,
    render_goal_for_execution,
    resolve_target_url,
    validate_variables_dict,
)
from .playbooks import (
    InvalidSuiteStateError,
    PlaybookNotFoundError,
    PlaybookStore,
    SuiteRunner,
    SuiteRunNotFoundError,
    prepare_playbook_execution,
)
from .profiles import default_profiles_dir, delete_profile, list_profiles
from .runner import InvalidRunStateError, RunManager, RunNotFoundError
from .store import TERMINAL_STATUSES, RunStore

MAX_JSON_BODY_BYTES = 262_144  # 256 KiB
STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/fixture.html": ("fixture.html", "text/html; charset=utf-8"),
}


def load_environment(env_path: Path | None = None) -> None:
    path = env_path or (Path.cwd() / ".env")
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def _format_sse(event_type: str, data: dict[str, Any], *, event_id: int | None = None) -> bytes:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_type}")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    lines.append(f"data: {payload}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class IntranetHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        auth: AuthManager,
        allowlist: TargetAllowlist,
        store: RunStore,
        runner: RunManager,
        env_store: EnvironmentStore,
        playbook_store: PlaybookStore,
        suite_runner: SuiteRunner,
        profiles_dir: Path,
        resolve_dns: bool = True,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
    ):
        self.auth = auth
        self.allowlist = allowlist
        self.store = store
        self.runner = runner
        self.env_store = env_store
        self.playbook_store = playbook_store
        self.suite_runner = suite_runner
        self.profiles_dir = profiles_dir
        self.resolve_dns = resolve_dns
        self.dns_resolver = dns_resolver
        super().__init__(server_address, IntranetRequestHandler)

    def close_all(self) -> None:
        self.suite_runner.shutdown()
        self.runner.shutdown()
        self.store.close()
        self.server_close()


class IntranetRequestHandler(BaseHTTPRequestHandler):
    server: IntranetHTTPServer  # type: ignore[assignment]

    def log_message(self, *_args: Any) -> None:
        pass

    def _client_ip(self) -> str:
        if self.server.auth.config.trust_proxy:
            forwarded = self.headers.get("X-Forwarded-For", "").strip()
            if forwarded:
                hops = [part.strip() for part in forwarded.split(",") if part.strip()]
                if hops:
                    return hops[-1]
        return str(self.client_address[0])

    def _is_secure_request(self) -> bool:
        if self.server.auth.config.cookie_secure:
            return True
        if self.server.auth.config.trust_proxy:
            proto = self.headers.get("X-Forwarded-Proto", "").strip().lower()
            if proto == "https":
                return True
        return False

    def _send_bytes(
        self,
        status: int,
        content: bytes,
        *,
        content_type: str,
        cache_control: str = "no-store",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(content)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            raw,
            content_type="application/json; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _read_json_body(self, *, required: bool = True) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            if not required:
                return {}
            raise ValueError("Missing Content-Length header")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0:
            raise ValueError("Invalid Content-Length header")
        if length > MAX_JSON_BODY_BYTES:
            raise OverflowError(f"Request body exceeds {MAX_JSON_BODY_BYTES} bytes limit")
        if length == 0:
            if not required:
                return {}
            raise ValueError("Request body must not be empty")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid JSON request body") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    def _session_from_cookie(self) -> SessionInfo | None:
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        cookie: SimpleCookie[str] = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except Exception:
            return None
        morsel = cookie.get(SESSION_COOKIE_NAME)
        if morsel is None:
            return None
        return self.server.auth.verify_session(morsel.value)

    def _require_auth(self) -> SessionInfo | None:
        session = self._session_from_cookie()
        if session is None:
            self._send_json(401, {"error": "Authentication required"})
            return None
        return session

    def _require_auth_and_csrf(self) -> SessionInfo | None:
        session = self._require_auth()
        if session is None:
            return None
        csrf_header = self.headers.get("X-CSRF-Token")
        if not self.server.auth.verify_csrf(session, csrf_header):
            self._send_json(403, {"error": "Invalid or missing CSRF token"})
            return None
        return session

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return

        if path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            target = (STATIC_DIR / filename).resolve()
            if target.parent != STATIC_DIR.resolve() or not target.is_file():
                self._send_json(404, {"error": "Static asset not found"})
                return
            self._send_bytes(
                200,
                target.read_bytes(),
                content_type=content_type,
                cache_control="no-cache",
            )
            return

        if path == "/api/auth/me":
            session = self._require_auth()
            if session is None:
                return
            self._send_json(
                200,
                {
                    "authenticated": True,
                    "username": session.username,
                    "csrf_token": session.csrf_token,
                    "expires_at": session.expires_at,
                },
            )
            return

        if path == "/api/profiles":
            if self._require_auth() is None:
                return
            profiles = list_profiles(profiles_dir=self.server.profiles_dir)
            self._send_json(200, {"profiles": profiles})
            return

        if path == "/api/environments":
            if self._require_auth() is None:
                return
            self._send_json(200, {"environments": self.server.env_store.list_environments()})
            return

        if path.startswith("/api/environments/"):
            rest = path.removeprefix("/api/environments/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 1:
                if self._require_auth() is None:
                    return
                env = self.server.env_store.get_environment(parts[0])
                if env is None:
                    self._send_json(404, {"error": "Environment not found"})
                    return
                self._send_json(200, {"environment": env})
                return

        if path == "/api/playbooks":
            if self._require_auth() is None:
                return
            qs = parse_qs(parsed.query)
            category = qs.get("category", [None])[0]
            self._send_json(200, {"playbooks": self.server.playbook_store.list_playbooks(category=category)})
            return

        if path.startswith("/api/playbooks/"):
            rest = path.removeprefix("/api/playbooks/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 1:
                if self._require_auth() is None:
                    return
                pb = self.server.playbook_store.get_playbook(parts[0])
                if pb is None:
                    self._send_json(404, {"error": "Playbook not found"})
                    return
                self._send_json(200, {"playbook": pb})
                return

        if path == "/api/suites":
            if self._require_auth() is None:
                return
            qs = parse_qs(parsed.query)
            try:
                limit = int(qs.get("limit", ["50"])[0])
                offset = int(qs.get("offset", ["0"])[0])
                status = qs.get("status", [None])[0]
                suites, total = self.server.suite_runner.list_suite_runs(
                    limit=limit, offset=offset, status=status
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"suite_runs": suites, "total": total})
            return

        if path.startswith("/api/suites/"):
            rest = path.removeprefix("/api/suites/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 1:
                if self._require_auth() is None:
                    return
                try:
                    suite = self.server.suite_runner.get_suite_run(parts[0])
                except SuiteRunNotFoundError:
                    self._send_json(404, {"error": "Suite run not found"})
                    return
                self._send_json(200, {"suite_run": suite})
                return

        if path == "/api/runs":
            if self._require_auth() is None:
                return
            qs = parse_qs(parsed.query)
            try:
                limit = int(qs.get("limit", ["50"])[0])
                offset = int(qs.get("offset", ["0"])[0])
                status = qs.get("status", [None])[0]
                runs, total = self.server.store.list_runs(limit=limit, offset=offset, status=status)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"runs": runs, "total": total})
            return

        if path.startswith("/api/runs/"):
            rest = path.removeprefix("/api/runs/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]

            if len(parts) == 1:
                if self._require_auth() is None:
                    return
                try:
                    detail = self.server.runner.get_run_detail(parts[0])
                except RunNotFoundError:
                    self._send_json(404, {"error": "Run not found"})
                    return
                self._send_json(200, detail)
                return

            if len(parts) == 2 and parts[1] == "stream":
                if self._require_auth() is None:
                    return
                self._handle_sse_stream(parts[0])
                return

            if len(parts) == 3 and parts[1] == "frames":
                if self._require_auth() is None:
                    return
                self._handle_frame_download(parts[0], parts[2])
                return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/auth/login":
            self._handle_login()
            return

        if path == "/api/auth/logout":
            session = self._require_auth_and_csrf()
            if session is None:
                return
            self.server.auth.revoke_session(session)
            cookie_hdr = self.server.auth.build_clear_cookie(secure=self._is_secure_request())
            self._send_json(200, {"authenticated": False}, extra_headers={"Set-Cookie": cookie_hdr})
            return

        if path == "/api/runs":
            if self._require_auth_and_csrf() is None:
                return
            self._handle_create_run()
            return

        if path == "/api/environments":
            if self._require_auth_and_csrf() is None:
                return
            self._handle_create_environment()
            return

        if path == "/api/playbooks":
            if self._require_auth_and_csrf() is None:
                return
            self._handle_create_playbook()
            return

        if path.startswith("/api/playbooks/"):
            rest = path.removeprefix("/api/playbooks/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 2 and parts[1] == "clone":
                if self._require_auth_and_csrf() is None:
                    return
                self._handle_clone_playbook(parts[0])
                return

        if path == "/api/suites/run":
            if self._require_auth_and_csrf() is None:
                return
            self._handle_run_suite()
            return

        if path.startswith("/api/suites/"):
            rest = path.removeprefix("/api/suites/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 2 and parts[1] == "cancel":
                if self._require_auth_and_csrf() is None:
                    return
                self._handle_cancel_suite(parts[0])
                return

        if path.startswith("/api/runs/"):
            rest = path.removeprefix("/api/runs/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 2 and parts[1] in {"pause", "resume", "step", "cancel"}:
                if self._require_auth_and_csrf() is None:
                    return
                self._handle_run_control(parts[0], parts[1])
                return

        self._send_json(404, {"error": "Not found"})

    def do_PUT(self) -> None:
        path = urlparse(self.path).path

        if path.startswith("/api/environments/"):
            rest = path.removeprefix("/api/environments/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 1:
                if self._require_auth_and_csrf() is None:
                    return
                self._handle_update_environment(parts[0])
                return

        if path.startswith("/api/playbooks/"):
            rest = path.removeprefix("/api/playbooks/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 1:
                if self._require_auth_and_csrf() is None:
                    return
                self._handle_update_playbook(parts[0])
                return

        self._send_json(404, {"error": "Not found"})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/profiles/"):
            if self._require_auth_and_csrf() is None:
                return
            profile_id = unquote(path.removeprefix("/api/profiles/"))
            try:
                deleted = delete_profile(profile_id, profiles_dir=self.server.profiles_dir)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            if not deleted:
                self._send_json(404, {"error": "Profile not found"})
                return
            self._send_json(200, {"deleted": True, "profile_id": profile_id})
            return

        if path.startswith("/api/environments/"):
            rest = path.removeprefix("/api/environments/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 1:
                if self._require_auth_and_csrf() is None:
                    return
                try:
                    deleted = self.server.env_store.delete_environment(parts[0])
                except BuiltinResourceError as exc:
                    self._send_json(409, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                if not deleted:
                    self._send_json(404, {"error": "Environment not found"})
                    return
                self._send_json(200, {"deleted": True, "id": parts[0]})
                return

        if path.startswith("/api/playbooks/"):
            rest = path.removeprefix("/api/playbooks/")
            parts = [unquote(p) for p in rest.split("/") if p != ""]
            if len(parts) == 1:
                if self._require_auth_and_csrf() is None:
                    return
                try:
                    deleted = self.server.playbook_store.delete_playbook(parts[0])
                except BuiltinResourceError as exc:
                    self._send_json(409, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                if not deleted:
                    self._send_json(404, {"error": "Playbook not found"})
                    return
                self._send_json(200, {"deleted": True, "id": parts[0]})
                return

        self._send_json(404, {"error": "Not found"})

    def _handle_login(self) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self._send_json(400, {"error": "username and password must be strings"})
            return

        client_ip = self._client_ip()
        try:
            ok = self.server.auth.authenticate(username, password, client_ip=client_ip)
        except LoginRateLimitedError as exc:
            self._send_json(
                429,
                {"error": str(exc), "retry_after_sec": exc.retry_after_sec},
                extra_headers={"Retry-After": str(exc.retry_after_sec)},
            )
            return

        if not ok:
            self._send_json(401, {"error": "Invalid username or password"})
            return

        token, session = self.server.auth.issue_session(self.server.auth.admin_username)
        cookie_hdr = self.server.auth.build_session_cookie(token, secure=self._is_secure_request())
        self._send_json(
            200,
            {
                "authenticated": True,
                "username": session.username,
                "csrf_token": session.csrf_token,
                "expires_at": session.expires_at,
            },
            extra_headers={"Set-Cookie": cookie_hdr},
        )

    def _handle_create_run(self) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        env_id = body.get("environment_id")
        playbook_id = body.get("playbook_id")
        raw_variables = body.get("variables")

        if env_id is not None and not isinstance(env_id, str):
            self._send_json(400, {"error": "environment_id must be a string"})
            return
        if playbook_id is not None and not isinstance(playbook_id, str):
            self._send_json(400, {"error": "playbook_id must be a string"})
            return

        env_id_clean = env_id.strip() if isinstance(env_id, str) else ""
        playbook_id_clean = playbook_id.strip() if isinstance(playbook_id, str) else ""

        if playbook_id_clean or env_id_clean:
            try:
                override_vars = validate_variables_dict(raw_variables)
                environment = None
                runtime_secrets: dict[str, str] = {}
                if env_id_clean:
                    environment = self.server.env_store.get_environment(env_id_clean)
                    if environment is None:
                        self._send_json(404, {"error": f"Environment {env_id_clean!r} not found"})
                        return
                    runtime_secrets = self.server.env_store.resolve_runtime_secrets(environment["id"])

                if playbook_id_clean:
                    pb = self.server.playbook_store.get_playbook(playbook_id_clean)
                    if pb is None:
                        self._send_json(404, {"error": f"Playbook {playbook_id_clean!r} not found"})
                        return
                    plan = prepare_playbook_execution(
                        pb,
                        environment=environment,
                        runtime_secrets=runtime_secrets,
                        override_variables=override_vars,
                        allowlist=self.server.allowlist,
                        resolve_dns=self.server.resolve_dns,
                        dns_resolver=self.server.dns_resolver,
                    )
                    profile_id = body.get("profile_id") or (
                        environment.get("default_profile_id") if environment else None
                    )
                    save_profile_id = body.get("save_profile_id")
                    if save_profile_id is None and plan.save_profile and profile_id:
                        save_profile_id = profile_id
                    run = self.server.runner.submit_run(
                        target_url=plan.target_url,
                        goal=plan.display_goal,
                        title=body.get("title") or plan.playbook_name,
                        mode=body.get("mode", "auto"),
                        profile_id=profile_id,
                        save_profile_id=save_profile_id,
                        max_steps=body.get("max_steps") if body.get("max_steps") is not None else plan.max_steps,
                        timeout_sec=(
                            body.get("timeout_sec") if body.get("timeout_sec") is not None else plan.timeout_sec
                        ),
                        choice_backend=body.get("choice_backend"),
                        verifiers=body.get("verifiers") if body.get("verifiers") is not None else plan.verifiers,
                        upload_files=body.get("upload_files"),
                        runtime_goal=plan.runtime_goal,
                        secret_values=plan.secret_values,
                        metadata={
                            "environment_id": environment["id"] if environment else None,
                            "playbook_id": plan.playbook_id,
                        },
                    )
                else:
                    assert environment is not None
                    merged_vars = {
                        "BASE_URL": str(environment["base_url"]).rstrip("/"),
                        "ENV_ID": str(environment["id"]),
                        "ENV_NAME": str(environment["name"]),
                        **(environment.get("variables") or {}),
                        **override_vars,
                    }
                    raw_target_url = body.get("target_url")
                    raw_url_path = body.get("url_path")
                    if raw_target_url is not None and not isinstance(raw_target_url, str):
                        raise ValueError("target_url must be a string")
                    if raw_url_path is not None and not isinstance(raw_url_path, str):
                        raise ValueError("url_path must be a string")
                    raw_url = (raw_target_url or "").strip() or (raw_url_path or "").strip() or "/"
                    resolved_url = resolve_target_url(
                        raw_url,
                        base_url=environment["base_url"],
                        variables=merged_vars,
                        forbidden_keys=frozenset(runtime_secrets.keys()),
                    )
                    target_url = self.server.allowlist.validate(
                        resolved_url,
                        resolve_dns=self.server.resolve_dns,
                        dns_resolver=self.server.dns_resolver,
                    )
                    rendered_goal = render_goal_for_execution(
                        body.get("goal", ""),
                        variables=merged_vars,
                        secrets_map=runtime_secrets,
                    )
                    all_secrets = tuple(
                        dict.fromkeys([*rendered_goal.secret_values, *(v for v in runtime_secrets.values() if v)])
                    )
                    profile_id = body.get("profile_id") or environment.get("default_profile_id")
                    run = self.server.runner.submit_run(
                        target_url=target_url,
                        goal=rendered_goal.display_goal,
                        title=body.get("title"),
                        mode=body.get("mode", "auto"),
                        profile_id=profile_id,
                        save_profile_id=body.get("save_profile_id"),
                        max_steps=body.get("max_steps"),
                        timeout_sec=body.get("timeout_sec"),
                        choice_backend=body.get("choice_backend"),
                        verifiers=body.get("verifiers"),
                        upload_files=body.get("upload_files"),
                        runtime_goal=rendered_goal.runtime_goal,
                        secret_values=all_secrets,
                        metadata={"environment_id": environment["id"]},
                    )
            except TargetNotAllowedError as exc:
                self._send_json(403, {"error": str(exc)})
                return
            except (TemplateRenderError, SecretDecryptionError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
                return

            self._send_json(201, {"run": run})
            return

        raw_url = body.get("target_url")
        try:
            target_url = self.server.allowlist.validate(
                raw_url,
                resolve_dns=self.server.resolve_dns,
                dns_resolver=self.server.dns_resolver,
            )
        except TargetNotAllowedError as exc:
            self._send_json(403, {"error": str(exc)})
            return

        try:
            run = self.server.runner.submit_run(
                target_url=target_url,
                goal=body.get("goal", ""),
                title=body.get("title"),
                mode=body.get("mode", "auto"),
                profile_id=body.get("profile_id"),
                save_profile_id=body.get("save_profile_id"),
                max_steps=body.get("max_steps"),
                timeout_sec=body.get("timeout_sec"),
                choice_backend=body.get("choice_backend"),
                verifiers=body.get("verifiers"),
                upload_files=body.get("upload_files"),
            )
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        self._send_json(201, {"run": run})

    def _handle_create_environment(self) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            env = self.server.env_store.create_environment(
                env_id=body.get("id", ""),
                name=body.get("name", ""),
                base_url=body.get("base_url", ""),
                description=body.get("description", ""),
                default_profile_id=body.get("default_profile_id"),
                variables=body.get("variables"),
                secrets_map=body.get("secrets"),
            )
        except DuplicateResourceError as exc:
            self._send_json(409, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(201, {"environment": env})

    def _handle_update_environment(self, env_id: str) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            env = self.server.env_store.update_environment(
                env_id,
                name=body["name"] if "name" in body else ...,
                description=body["description"] if "description" in body else ...,
                base_url=body["base_url"] if "base_url" in body else ...,
                default_profile_id=body["default_profile_id"] if "default_profile_id" in body else ...,
                variables=body["variables"] if "variables" in body else ...,
                secrets_patch=body["secrets"] if "secrets" in body else ...,
            )
        except EnvironmentNotFoundError:
            self._send_json(404, {"error": "Environment not found"})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(200, {"environment": env})

    def _handle_create_playbook(self) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            pb = self.server.playbook_store.create_playbook(
                playbook_id=body.get("id", ""),
                name=body.get("name", ""),
                description=body.get("description", ""),
                category=body.get("category", "custom"),
                url_path=body.get("url_path", "/"),
                goal_template=body.get("goal_template", ""),
                verifiers=body.get("verifiers"),
                default_variables=body.get("default_variables"),
                max_steps=body.get("max_steps"),
                timeout_sec=body.get("timeout_sec"),
                save_profile=body.get("save_profile", False),
            )
        except DuplicateResourceError as exc:
            self._send_json(409, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(201, {"playbook": pb})

    def _handle_update_playbook(self, playbook_id: str) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            pb = self.server.playbook_store.update_playbook(
                playbook_id,
                name=body["name"] if "name" in body else ...,
                description=body["description"] if "description" in body else ...,
                category=body["category"] if "category" in body else ...,
                url_path=body["url_path"] if "url_path" in body else ...,
                goal_template=body["goal_template"] if "goal_template" in body else ...,
                verifiers=body["verifiers"] if "verifiers" in body else ...,
                default_variables=body["default_variables"] if "default_variables" in body else ...,
                max_steps=body["max_steps"] if "max_steps" in body else ...,
                timeout_sec=body["timeout_sec"] if "timeout_sec" in body else ...,
                save_profile=body["save_profile"] if "save_profile" in body else ...,
            )
        except PlaybookNotFoundError:
            self._send_json(404, {"error": "Playbook not found"})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(200, {"playbook": pb})

    def _handle_clone_playbook(self, source_id: str) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            pb = self.server.playbook_store.clone_playbook(
                source_id,
                new_id=body.get("id", ""),
                name=body.get("name"),
                description=body.get("description"),
            )
        except PlaybookNotFoundError:
            self._send_json(404, {"error": "Playbook not found"})
            return
        except DuplicateResourceError as exc:
            self._send_json(409, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(201, {"playbook": pb})

    def _handle_run_suite(self) -> None:
        try:
            body = self._read_json_body(required=True)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            suite_run = self.server.suite_runner.submit_suite(
                playbook_ids=body.get("playbook_ids"),
                environment_id=body.get("environment_id"),
                title=body.get("title"),
                profile_id=body.get("profile_id"),
                variables=body.get("variables"),
                mode=body.get("mode", "auto"),
                choice_backend=body.get("choice_backend"),
                stop_on_failure=body.get("stop_on_failure", True),
            )
        except (EnvironmentNotFoundError, PlaybookNotFoundError) as exc:
            self._send_json(404, {"error": str(exc)})
            return
        except TargetNotAllowedError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except (TemplateRenderError, SecretDecryptionError, ValueError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(201, {"suite_run": suite_run})

    def _handle_cancel_suite(self, suite_run_id: str) -> None:
        try:
            suite_run = self.server.suite_runner.cancel_suite(suite_run_id)
        except SuiteRunNotFoundError:
            self._send_json(404, {"error": "Suite run not found"})
            return
        except InvalidSuiteStateError as exc:
            self._send_json(409, {"error": str(exc)})
            return
        self._send_json(200, {"suite_run": suite_run})

    def _handle_run_control(self, run_id: str, action: str) -> None:
        try:
            body = self._read_json_body(required=False)
        except OverflowError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        try:
            if action == "pause":
                run = self.server.runner.pause_run(run_id)
            elif action == "resume":
                run = self.server.runner.resume_run(run_id)
            elif action == "step":
                step_action = body.get("action", "execute")
                run = self.server.runner.step_run(run_id, action=step_action)
            else:
                run = self.server.runner.cancel_run(run_id)
        except RunNotFoundError:
            self._send_json(404, {"error": "Run not found"})
            return
        except InvalidRunStateError as exc:
            self._send_json(409, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        self._send_json(200, {"run": run})

    def _handle_frame_download(self, run_id: str, frame_name: str) -> None:
        try:
            target = self.server.runner.frame_path(run_id, frame_name)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        if not target.is_file() or target.is_symlink():
            self._send_json(404, {"error": "Frame not found"})
            return
        mime = "image/png" if target.suffix.lower() == ".png" else "image/jpeg"
        self._send_bytes(
            200,
            target.read_bytes(),
            content_type=mime,
            cache_control="private, max-age=3600",
        )

    def _handle_sse_stream(self, run_id: str) -> None:
        if self.server.store.get_run(run_id) is None:
            self._send_json(404, {"error": "Run not found"})
            return

        q = self.server.runner.events.subscribe(run_id)
        try:
            detail = self.server.runner.get_run_detail(run_id)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

            self.wfile.write(_format_sse("snapshot", detail))
            self.wfile.flush()

            if detail["run"]["status"] in TERMINAL_STATUSES:
                self.wfile.write(_format_sse("done", {"run": detail["run"]}))
                self.wfile.flush()
                return

            heartbeat = max(0.1, self.server.runner.sse_heartbeat_sec)
            while True:
                try:
                    envelope = q.get(timeout=heartbeat)
                except queue.Empty:
                    current = self.server.store.get_run(run_id)
                    if current is not None and current["status"] in TERMINAL_STATUSES:
                        self.wfile.write(_format_sse("done", {"run": current}))
                        self.wfile.flush()
                        return
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue

                self.wfile.write(
                    _format_sse(
                        envelope["event"],
                        envelope["data"],
                        event_id=envelope.get("id"),
                    )
                )
                self.wfile.flush()
                if envelope["event"] == "done":
                    return
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            self.server.runner.events.unsubscribe(run_id, q)


def create_server(
    *,
    auth_config: AuthConfig | None = None,
    db_path: str | Path | None = None,
    artifacts_dir: str | Path | None = None,
    profiles_dir: str | Path | None = None,
    max_concurrent_runs: int | None = None,
    agent_factory: Callable[[dict[str, Any]], Any] | None = None,
    resolve_dns: bool = True,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
    clock: Callable[[], float] | None = None,
    wall_clock: Callable[[], float] | None = None,
    sse_heartbeat_sec: float = 15.0,
    secrets_key: str | bytes | None = None,
) -> IntranetHTTPServer:
    cfg = auth_config or AuthConfig.from_env()
    auth = AuthManager(cfg, clock=clock, wall_clock=wall_clock)
    try:
        allowlist = TargetAllowlist(cfg.target_allowlist)
    except ValueError as exc:
        raise StartupAuthError(f"Invalid JEV_TARGET_ALLOWLIST: {exc}") from exc

    resolved_db = db_path if db_path is not None else os.environ.get("JEV_DB_PATH", "data/jev_workbench.sqlite3")
    resolved_artifacts = (
        artifacts_dir if artifacts_dir is not None else os.environ.get("JEV_ARTIFACTS_DIR", "artifacts")
    )
    resolved_profiles = default_profiles_dir(profiles_dir)
    if max_concurrent_runs is None:
        raw_conc = os.environ.get("JEV_MAX_CONCURRENT_RUNS", "1").strip()
        try:
            max_concurrent_runs = int(raw_conc)
        except ValueError as exc:
            raise StartupAuthError(f"Invalid JEV_MAX_CONCURRENT_RUNS {raw_conc!r}") from exc
    if max_concurrent_runs < 1:
        raise StartupAuthError("JEV_MAX_CONCURRENT_RUNS must be >= 1")

    store = RunStore(resolved_db)
    env_store = EnvironmentStore(store, secrets_key=secrets_key)
    playbook_store = PlaybookStore(store)
    runner = RunManager(
        store,
        artifacts_dir=resolved_artifacts,
        profiles_dir=resolved_profiles,
        max_concurrent_runs=max_concurrent_runs,
        agent_factory=agent_factory,
        sse_heartbeat_sec=sse_heartbeat_sec,
    )
    suite_runner = SuiteRunner(
        run_store=store,
        env_store=env_store,
        playbook_store=playbook_store,
        runner=runner,
        allowlist=allowlist,
        resolve_dns=resolve_dns,
        dns_resolver=dns_resolver,
    )
    try:
        return IntranetHTTPServer(
            (cfg.bind_host, cfg.port),
            auth=auth,
            allowlist=allowlist,
            store=store,
            runner=runner,
            env_store=env_store,
            playbook_store=playbook_store,
            suite_runner=suite_runner,
            profiles_dir=resolved_profiles,
            resolve_dns=resolve_dns,
            dns_resolver=dns_resolver,
        )
    except Exception:
        suite_runner.shutdown()
        runner.shutdown()
        store.close()
        raise


def main(argv: Sequence[str] | None = None) -> int:
    load_environment()
    parser = argparse.ArgumentParser(description="Jev Ultrafast intranet E2E test workbench server")
    parser.add_argument("--host", default=None, help="Bind host (overrides JEV_BIND_HOST)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (overrides JEV_PORT)")
    parser.add_argument(
        "--auto-password",
        action="store_true",
        help="Auto-generate a one-time high-entropy admin password if JEV_ADMIN_PASSWORD is unset",
    )
    parser.add_argument("--db-path", default=None, help="SQLite DB path (overrides JEV_DB_PATH)")
    parser.add_argument("--artifacts-dir", default=None, help="Artifacts directory (overrides JEV_ARTIFACTS_DIR)")
    parser.add_argument("--profiles-dir", default=None, help="Profiles directory (overrides JEV_PROFILES_DIR)")
    args = parser.parse_args(argv)

    try:
        cfg = AuthConfig.from_env()
        if args.host is not None:
            cfg.bind_host = args.host
        if args.port is not None:
            cfg.port = args.port
        if args.auto_password:
            cfg.auto_generate_password = True
        server = create_server(
            auth_config=cfg,
            db_path=args.db_path,
            artifacts_dir=args.artifacts_dir,
            profiles_dir=args.profiles_dir,
        )
    except StartupAuthError as exc:
        print(f"Startup rejected: {exc}", file=sys.stderr, flush=True)
        return 2

    host, port = server.server_address[:2]
    print(f"Jev Ultrafast Intranet Server listening on http://{host}:{port}", flush=True)
    if server.auth.generated_password is not None:
        print(
            f"[ONE-TIME ADMIN CREDENTIALS] username={server.auth.admin_username} "
            f"password={server.auth.generated_password}",
            file=sys.stderr,
            flush=True,
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
