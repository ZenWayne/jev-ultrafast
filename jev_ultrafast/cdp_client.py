"""Direct CDP WebSocket client and managed headless Chromium subprocess runtime."""

from __future__ import annotations

import atexit
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
from websockets.sync.client import connect as ws_connect

DEVTOOLS_WS_RE = re.compile(r"DevTools listening on (ws://\S+)")

DEFAULT_CHROME_CANDIDATES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


class CDPError(RuntimeError):
    """Raised when a CDP command fails or the connection closes unexpectedly."""

    def __init__(self, method: str, code: int | None, message: str):
        self.method = method
        self.code = code
        self.cdp_message = message
        super().__init__(f"CDP {method} failed ({code}): {message}")


def resolve_cdp_ws_url(cdp_url: str, *, timeout: float = 10.0) -> str:
    """Accept either a ws:// debugger URL or an http:// DevTools endpoint."""
    url = (cdp_url or "").strip()
    if url.startswith(("ws://", "wss://")):
        return url
    if url.startswith(("http://", "https://")):
        version_url = url.rstrip("/") + "/json/version"
        response = httpx.get(version_url, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        ws_url = payload.get("webSocketDebuggerUrl")
        if not ws_url or not isinstance(ws_url, str):
            raise ValueError(f"CDP version endpoint {version_url} returned no webSocketDebuggerUrl")
        return ws_url
    raise ValueError(f"Unsupported CDP URL scheme: {cdp_url!r}")


def find_chromium_binary(explicit_path: str | None = None) -> str:
    """Locate a local Chromium/Chrome executable."""
    candidates: list[str] = []
    if explicit_path:
        candidates.append(explicit_path)
    env_path = os.environ.get("JEV_CHROME_PATH", "").strip()
    if env_path:
        candidates.append(env_path)
    candidates.extend(DEFAULT_CHROME_CANDIDATES)

    for candidate in candidates:
        if os.path.isabs(candidate):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        else:
            found = shutil.which(candidate)
            if found:
                return found

    raise FileNotFoundError(
        "No Chromium/Chrome executable found. Install Chromium/Chrome or set JEV_CHROME_PATH."
    )


class CDPClient:
    """Thread-safe synchronous CDP client over WebSocket with event dispatch."""

    def __init__(
        self,
        ws_url: str,
        *,
        connect_timeout: float = 15.0,
        call_timeout: float = 30.0,
    ):
        self.ws_url = resolve_cdp_ws_url(ws_url, timeout=connect_timeout)
        self.call_timeout = call_timeout
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._next_id = itertools.count(1)
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._listeners: list[Callable[[str, dict[str, Any], str | None], None]] = []
        self._closed = False
        self._ws = ws_connect(self.ws_url, open_timeout=connect_timeout, max_size=None)
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="jev-cdp-reader")
        self._reader.start()

    def on_event(self, callback: Callable[[str, dict[str, Any], str | None], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[str, dict[str, Any], str | None], None]) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def call(
        self,
        method: str,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise CDPError(method, -1, "CDP connection is closed")
            req_id = next(self._next_id)
            done = threading.Event()
            box: dict[str, Any] = {}
            self._pending[req_id] = (done, box)

        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id

        try:
            with self._send_lock:
                self._ws.send(json.dumps(payload))
        except Exception as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            raise CDPError(method, -1, f"Failed to send CDP command: {exc}") from exc

        wait_seconds = self.call_timeout if timeout is None else timeout
        if not done.wait(wait_seconds):
            with self._lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"CDP call timed out after {wait_seconds}s: {method}")

        if box.get("_closed"):
            raise CDPError(method, -1, "CDP connection closed while waiting for response")
        if "error" in box:
            err = box["error"] or {}
            raise CDPError(method, err.get("code"), err.get("message", "Unknown CDP error"))
        return box.get("result") or {}

    def _read_loop(self) -> None:
        try:
            for raw in self._ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if "id" in msg:
                    req_id = msg["id"]
                    with self._lock:
                        pending = self._pending.pop(req_id, None)
                    if pending is not None:
                        done, box = pending
                        box.update(msg)
                        done.set()
                elif "method" in msg:
                    method = msg["method"]
                    params = msg.get("params") or {}
                    session_id = msg.get("sessionId")
                    with self._lock:
                        listeners = list(self._listeners)
                    for listener in listeners:
                        try:
                            listener(method, params, session_id)
                        except Exception:
                            # Keep CDP reader alive even if a listener fails.
                            continue
        except Exception:
            pass
        finally:
            with self._lock:
                self._closed = True
                pending_items = list(self._pending.values())
                self._pending.clear()
            for done, box in pending_items:
                box["_closed"] = True
                done.set()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pending_items = list(self._pending.values())
            self._pending.clear()
        for done, box in pending_items:
            box["_closed"] = True
            done.set()
        try:
            self._ws.close()
        except Exception:
            pass
        if self._reader.is_alive() and threading.current_thread() is not self._reader:
            self._reader.join(timeout=2.0)

    def __enter__(self) -> CDPClient:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def _should_disable_sandbox() -> bool:
    """Detect environments where Chromium's user-namespace sandbox cannot start."""
    env_flag = os.environ.get("JEV_CHROME_NO_SANDBOX", "").strip().lower()
    if env_flag in {"1", "true", "yes"}:
        return True
    if env_flag in {"0", "false", "no"}:
        return False
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    if Path("/.dockerenv").exists():
        return True
    if os.environ.get("KUBERNETES_SERVICE_HOST", "").strip():
        return True
    if os.environ.get("CI", "").strip().lower() in {"1", "true"}:
        return True
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        return True
    apparmor_userns = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    try:
        if apparmor_userns.is_file() and apparmor_userns.read_text().strip() == "1":
            return True
    except OSError:
        pass
    return False


def _cleanup_managed_chromium(ref: weakref.ReferenceType[ManagedChromium]) -> None:
    instance = ref()
    if instance is not None:
        instance.close()


class ManagedChromium:
    """Owns a headless Chromium subprocess and cleans up process group + temp profile on exit."""

    def __init__(
        self,
        *,
        binary: str | None = None,
        extra_args: Sequence[str] = (),
        headless: bool = True,
        startup_timeout: float = 15.0,
        no_sandbox: bool | None = None,
    ):
        self.binary = find_chromium_binary(binary)
        self.user_data_dir = Path(tempfile.mkdtemp(prefix="jev-chromium-"))
        self.proc: subprocess.Popen[str] | None = None
        self.ws_url: str = ""
        self._closed = False
        self._stderr_lines: list[str] = []
        self._ws_ready = threading.Event()
        self._atexit_cb: Callable[[], None] | None = None

        cmd = [
            self.binary,
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--mute-audio",
            "--disable-features=Translate",
        ]
        if headless:
            cmd.append("--headless=new")

        use_no_sandbox = _should_disable_sandbox() if no_sandbox is None else no_sandbox
        if use_no_sandbox:
            cmd.append("--no-sandbox")
        cmd.extend(extra_args)

        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            self._drain_thread = threading.Thread(
                target=self._drain_stderr, daemon=True, name="jev-chromium-stderr"
            )
            self._drain_thread.start()

            deadline = time.monotonic() + startup_timeout
            while not self._ws_ready.is_set():
                if self.proc.poll() is not None:
                    tail = "\n".join(self._stderr_lines[-10:])
                    raise RuntimeError(
                        f"Chromium exited prematurely (code {self.proc.returncode}): {tail}"
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    tail = "\n".join(self._stderr_lines[-10:])
                    raise TimeoutError(
                        f"Timed out waiting for Chromium DevTools endpoint after {startup_timeout}s: {tail}"
                    )
                self._ws_ready.wait(min(0.1, remaining))

            if not self.ws_url:
                lines = self._stderr_lines
                excerpt = "\n".join(lines[:5] + ["..."] + lines[-10:]) if len(lines) > 15 else "\n".join(lines)
                raise RuntimeError(
                    f"Chromium exited prematurely (code {self.proc.poll()}): {excerpt}"
                )

            ref = weakref.ref(self)
            self._atexit_cb = lambda: _cleanup_managed_chromium(ref)
            atexit.register(self._atexit_cb)
        except Exception:
            self.close()
            raise

    def _drain_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                stripped = line.strip()
                if stripped and len(self._stderr_lines) < 200:
                    self._stderr_lines.append(stripped)
                if not self.ws_url:
                    match = DEVTOOLS_WS_RE.search(line)
                    if match:
                        self.ws_url = match.group(1)
                        self._ws_ready.set()
        except Exception:
            pass
        finally:
            if not self._ws_ready.is_set():
                self._ws_ready.set()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._atexit_cb is not None:
            try:
                atexit.unregister(self._atexit_cb)
            except Exception:
                pass
            self._atexit_cb = None

        proc = self.proc
        self.proc = None
        if proc is not None:
            if proc.poll() is None:
                self._terminate_process_group(proc, signal.SIGTERM)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    self._terminate_process_group(proc, signal.SIGKILL)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

        shutil.rmtree(self.user_data_dir, ignore_errors=True)

    @staticmethod
    def _terminate_process_group(proc: subprocess.Popen[str], sig: int) -> None:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, sig)
            elif sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def __enter__(self) -> ManagedChromium:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()
