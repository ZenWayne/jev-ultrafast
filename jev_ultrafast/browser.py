"""Observed actions over managed headless Chromium, direct CDP, or Browser Harness."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from browser_harness.admin import ensure_daemon
from browser_harness.helpers import cdp

from .cdp_client import CDPClient, ManagedChromium
from .fixtures import resolve_fixture_paths
from .profiles import (
    build_local_storage_init_script,
    load_storage_state,
    normalize_storage_state,
    profile_state_path,
    sanitize_cookies_for_cdp,
    save_storage_state,
    validate_profile_id,
)
from .telemetry import MEDIA_READINESS_JS, TelemetryCollector, summarize_media_readiness

# Atomically read visible content and controls, preserving actual DOM node identity.
READ_STATE = Path(__file__).with_name("snapshot.js").read_text()
MARKER = f"(() => {{ const state={READ_STATE}; return state?.marker ?? null; }})()"

BROWSER_MODES = ("headless", "cdp", "harness")


class StalePage(ValueError):
    """A decision no longer refers to the observed page."""


def resolve_browser_mode(mode: str | None = None, cdp_url: str | None = None) -> str:
    """Resolve browser runtime mode: headless, cdp, or harness."""
    raw = mode if mode is not None else os.environ.get("JEV_BROWSER_MODE", "")
    cleaned = raw.strip().lower()
    if cleaned:
        if cleaned not in BROWSER_MODES:
            raise ValueError(
                f"Invalid JEV_BROWSER_MODE {raw!r}; expected one of {', '.join(BROWSER_MODES)}"
            )
        return cleaned

    if (cdp_url or "").strip() or os.environ.get("JEV_CDP_URL", "").strip():
        return "cdp"

    headless_env = (
        (sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"))
        or bool(os.environ.get("JEV_CHROME_PATH", "").strip())
        or Path("/.dockerenv").exists()
    )
    return "headless" if headless_env else "harness"


class Browser:
    def __init__(
        self,
        url: str,
        *,
        mode: str | None = None,
        cdp_url: str | None = None,
        chrome_path: str | None = None,
        profile_id: str | None = None,
        profiles_dir: str | Path | None = None,
        fixtures_dir: str | Path | None = None,
        telemetry_enabled: bool = True,
        slow_request_ms: float = 3000.0,
        viewport: tuple[int, int] = (1120, 780),
        navigate_timeout: float = 15.0,
    ):
        self.mode = resolve_browser_mode(mode, cdp_url)
        self.target: str | None = None
        self.session: str | None = None
        self._chromium: ManagedChromium | None = None
        self._client: CDPClient | None = None
        self._raw_call: Callable[..., dict[str, Any]] | None = None
        self._closed = False
        self._storage_init_script_id: str | None = None
        self.after_input: dict[str, Any] | None = None
        self.fixtures_dir = fixtures_dir
        self.profiles_dir = profiles_dir
        self.profile_id = validate_profile_id(profile_id) if profile_id is not None else None
        self.telemetry = TelemetryCollector(slow_request_ms=slow_request_ms)

        try:
            if self.mode == "harness":
                ensure_daemon()
                self._raw_call = lambda method, session_id=None, **params: cdp(
                    method, session_id=session_id, **params
                )
            elif self.mode == "cdp":
                resolved_url = (cdp_url or os.environ.get("JEV_CDP_URL", "")).strip()
                if not resolved_url:
                    raise ValueError("JEV_CDP_URL (or cdp_url) is required when mode='cdp'")
                self._client = CDPClient(resolved_url)
                self._raw_call = self._client.call
            else:
                self._chromium = ManagedChromium(binary=chrome_path, headless=True)
                self._client = CDPClient(self._chromium.ws_url)
                self._raw_call = self._client.call

            self.target = self._raw_call("Target.createTarget", url="about:blank", background=True)["targetId"]
            self.session = self._raw_call("Target.attachToTarget", targetId=self.target, flatten=True)["sessionId"]
            self.telemetry.session_id = self.session

            if self._client is not None and telemetry_enabled:
                self._client.on_event(self.telemetry.handle_event)
                self.call("Runtime.enable")
                self.call("Network.enable")
            self.call("Page.enable")

            width, height = viewport
            self.call(
                "Emulation.setDeviceMetricsOverride",
                width=width,
                height=height,
                deviceScaleFactor=1,
                mobile=False,
            )
            # Keep rAF/menus rendering in an owned background tab, without activating the user's Chrome tab.
            self.call("Emulation.setFocusEmulationEnabled", enabled=True)

            if self.profile_id is not None:
                state_path = profile_state_path(self.profile_id, profiles_dir=self.profiles_dir)
                if state_path.is_file():
                    self.import_storage_state(load_storage_state(self.profile_id, profiles_dir=self.profiles_dir))

            self.call("Page.navigate", url=url)
            deadline = time.monotonic() + navigate_timeout
            while time.monotonic() < deadline:
                try:
                    if self.evaluate("document.readyState") == "complete":
                        break
                except StalePage:
                    pass
                time.sleep(0.02)
        except Exception:
            self.close()
            raise

    def _cdp_call(self, method: str, session_id: str | None = None, **params: Any) -> dict[str, Any]:
        raw = getattr(self, "_raw_call", None)
        if raw is not None:
            return raw(method, session_id=session_id, **params)
        return cdp(method, session_id=session_id, **params)

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        return self._cdp_call(method, session_id=getattr(self, "session", None), **params)

    def evaluate(self, expression: str) -> Any:
        response = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if response.get("exceptionDetails"):
            raise StalePage("Document changed during evaluation")
        return response.get("result", {}).get("value")

    def observe(self, screenshot: bool = True) -> dict[str, Any]:
        if getattr(self, "after_input", None):
            action, self.after_input = self.after_input, None
            # This is read-only and happens after execution was logged, even if navigation interrupts it.
            try:
                self.call(
                    "Runtime.evaluate",
                    expression="""(action => new Promise(resolve => {
                      const field=window.__jevFast?.nodes.get(action.node);
                      const autocomplete=action.kind==='fill' && field?.getAttribute('role')==='combobox';
                      let frames=0, stopped=false;
                      const finish=()=>{stopped=true;resolve()};
                      setTimeout(finish,autocomplete ? 200 : 50);
                      const ready=()=>{
                        if (stopped) return;
                        const ids=(field?.getAttribute('aria-controls')||field?.getAttribute('aria-owns')||'')
                          .split(/\\s+/).filter(Boolean);
                        const roots=ids.length ? ids.map(id=>document.getElementById(id)).filter(Boolean) : [document];
                        const options=roots.flatMap(root=>[...root.querySelectorAll('[role="option"]')]);
                        if (++frames>=2 && (!autocomplete || options.some(e=>{
                          const r=e.getBoundingClientRect();
                          return r.width && r.height && r.bottom>0 && r.top<innerHeight &&
                            e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
                        }))) finish();
                        else requestAnimationFrame(ready);
                      };
                      requestAnimationFrame(ready);
                    }))(""" + json.dumps(action) + ")",
                    awaitPromise=True,
                    returnByValue=True,
                )
            except RuntimeError:
                pass
        for attempt in range(10):
            try:
                return browser_operation(
                    {"operation": "observe", "session": getattr(self, "session", None), "screenshot": screenshot},
                    cdp_call=getattr(self, "_raw_call", None),
                )
            except StalePage:
                if attempt == 9:
                    raise
                time.sleep(0.02)
        raise StalePage("Page did not settle")

    def fresh(self, page: dict[str, Any], action: dict[str, Any] | None = None) -> bool:
        if action is not None and action["kind"] in {"click", "select", "upload"}:
            node = action["node"]
            if type(node) is not int:
                return False
            current = self.evaluate(
                "(() => { const c=window.__jevFast; "
                f"return c ? [c.pageKey(),c.guard(c.nodes.get({node}))] : null; }})()"
            )
            return current == [page["page_key"], page["guards"].get(str(node))]
        return self.evaluate(MARKER) == page["marker"]

    def act(
        self,
        action: dict[str, Any],
        page: dict[str, Any],
        text: str | None = None,
        *,
        files: str | Path | Sequence[str | Path] | None = None,
        wait_sec: float | None = None,
    ) -> dict[str, Any]:
        if not self.fresh(page, action):
            raise StalePage("Page changed since this decision. Observe again.")
        if action["kind"] == "wait":
            if wait_sec is None:
                delay = 0.1
            elif type(wait_sec) not in (int, float) or not math.isfinite(wait_sec) or wait_sec < 0:
                raise ValueError("wait_sec must be >= 0 and finite")
            else:
                delay = float(wait_sec)
            if delay > 0:
                time.sleep(delay)
        request: dict[str, Any] = {
            "operation": "act",
            "session": getattr(self, "session", None),
            "action": action,
            "text": text,
        }
        if files is not None:
            request["files"] = files
        fixtures_dir = getattr(self, "fixtures_dir", None)
        if fixtures_dir is not None:
            request["fixtures_dir"] = fixtures_dir
        result = browser_operation(request, cdp_call=getattr(self, "_raw_call", None))
        self.after_input = action if action["kind"] != "wait" else None
        return result

    def upload_file(
        self,
        action: dict[str, Any],
        page: dict[str, Any],
        files: str | Path | Sequence[str | Path],
    ) -> dict[str, Any]:
        """Attach one or more whitelisted fixture files to an observed file input."""
        return self.act(action, page, files=files)

    def export_storage_state(self) -> dict[str, Any]:
        """Export current session cookies and active-origin localStorage."""
        try:
            cookies_resp = self.call("Network.getAllCookies")
        except RuntimeError:
            cookies_resp = self.call("Storage.getCookies")
        cookies = list(cookies_resp.get("cookies") or [])

        origins: list[dict[str, Any]] = []
        origin_state = self.evaluate(
            """(() => {
              const origin = window.location.origin;
              if (!origin || !origin.startsWith('http')) return null;
              const items = [];
              try {
                for (let i = 0; i < window.localStorage.length; i++) {
                  const key = window.localStorage.key(i);
                  if (key !== null) items.push({name: key, value: String(window.localStorage.getItem(key) ?? '')});
                }
              } catch {
                return null;
              }
              return {origin, localStorage: items};
            })()"""
        )
        if isinstance(origin_state, dict) and origin_state.get("origin"):
            origins.append(origin_state)
        return normalize_storage_state({"cookies": cookies, "origins": origins})

    def import_storage_state(self, state: dict[str, Any]) -> None:
        """Inject cookies and origin-scoped localStorage into the current session."""
        normalized = normalize_storage_state(state)
        cookies = sanitize_cookies_for_cdp(normalized["cookies"])
        if cookies:
            self.call("Network.setCookies", cookies=cookies)

        prev_script_id = getattr(self, "_storage_init_script_id", None)
        if prev_script_id:
            try:
                self.call("Page.removeScriptToEvaluateOnNewDocument", identifier=prev_script_id)
            except RuntimeError:
                pass
            self._storage_init_script_id = None

        script = build_local_storage_init_script(normalized["origins"])
        if script:
            resp = self.call("Page.addScriptToEvaluateOnNewDocument", source=script)
            self._storage_init_script_id = resp.get("identifier") if isinstance(resp, dict) else None
            try:
                self.evaluate(script)
            except (StalePage, RuntimeError):
                pass

    def save_profile(
        self,
        profile_id: str | None = None,
        *,
        profiles_dir: str | Path | None = None,
    ) -> Path:
        target_id = profile_id if profile_id is not None else self.profile_id
        if not target_id:
            raise ValueError("Supply profile_id to save_profile()")
        state = self.export_storage_state()
        return save_storage_state(
            target_id,
            state,
            profiles_dir=profiles_dir if profiles_dir is not None else self.profiles_dir,
        )

    def load_profile(
        self,
        profile_id: str | None = None,
        *,
        profiles_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        target_id = profile_id if profile_id is not None else self.profile_id
        if not target_id:
            raise ValueError("Supply profile_id to load_profile()")
        state = load_storage_state(
            target_id,
            profiles_dir=profiles_dir if profiles_dir is not None else self.profiles_dir,
        )
        self.import_storage_state(state)
        return state

    def telemetry_snapshot(self) -> dict[str, Any]:
        """Return structured console, JS exception, network failure, and WebSocket diagnostics."""
        return self.telemetry.snapshot()

    def probe_media_readiness(self) -> dict[str, Any]:
        """Inspect all <img> and <video> elements in the page for real decode readiness."""
        raw = self.evaluate(MEDIA_READINESS_JS)
        return summarize_media_readiness(raw)

    def close(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True

        client = getattr(self, "_client", None)
        telemetry = getattr(self, "telemetry", None)
        if client is not None and telemetry is not None:
            client.remove_listener(telemetry.handle_event)

        target = getattr(self, "target", None)
        if target:
            self.target = None
            try:
                self._cdp_call("Target.closeTarget", targetId=target)
            except Exception:
                pass

        if client is not None:
            self._client = None
            try:
                client.close()
            except Exception:
                pass

        chromium = getattr(self, "_chromium", None)
        if chromium is not None:
            self._chromium = None
            try:
                chromium.close()
            except Exception:
                pass

    def __enter__(self) -> Browser:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def fingerprint(state: dict[str, Any]) -> str:
    content = {k: state[k] for k in ("url", "text", "actions", "scroll")}
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def browser_operation(
    request: dict[str, Any],
    *,
    cdp_call: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    operation = request["operation"]
    session = request["session"]

    def call(method: str, **params: Any) -> dict[str, Any]:
        if cdp_call is not None:
            return cdp_call(method, session_id=session, **params)
        return cdp(method, session_id=session, **params)

    def evaluate(expression: str, *, return_by_value: bool = True) -> Any:
        result = call("Runtime.evaluate", expression=expression, returnByValue=return_by_value)
        if result.get("exceptionDetails"):
            if operation == "act" and request["action"]["kind"] == "select":
                raise RuntimeError("Dropdown execution was interrupted; inspect before retrying.")
            raise StalePage("Document changed during evaluation")
        if not return_by_value:
            return result.get("result") or {}
        return result.get("result", {}).get("value")

    if operation == "act":
        action = request["action"]
        kind = action["kind"]
        if kind == "scroll":
            call("Input.dispatchMouseEvent", type="mouseWheel", x=550, y=650, deltaX=0, deltaY=action["delta"])
        elif kind == "upload":
            if type(action["node"]) is not int:
                raise ValueError("Invalid observed node")
            files = request.get("files") if request.get("files") is not None else action.get("files")
            resolved_paths = resolve_fixture_paths(
                files,
                fixtures_dir=request.get("fixtures_dir"),
            )
            remote = evaluate(
                """(nodeId => {
                  const e = window.__jevFast?.nodes.get(nodeId);
                  if (!e?.isConnected || e.tagName !== 'INPUT' || e.type !== 'file' ||
                      e.matches(':disabled') || e.closest('[aria-disabled="true"],[inert]')) return null;
                  return e;
                })(""" + json.dumps(action["node"]) + ")",
                return_by_value=False,
            )
            object_id = remote.get("objectId")
            if not object_id:
                raise StalePage("Upload target changed or is unavailable. Observe again.")
            try:
                call(
                    "DOM.setFileInputFiles",
                    files=[str(path) for path in resolved_paths],
                    objectId=object_id,
                )
            finally:
                try:
                    call("Runtime.releaseObject", objectId=object_id)
                except Exception:
                    pass
            return {"executed": action["id"], "files": [path.name for path in resolved_paths]}
        elif kind != "wait":
            if type(action["node"]) is not int:
                raise ValueError("Invalid observed node")
            # Code-owned node IDs refer to actual observed elements, never model-generated selectors.
            target = evaluate("""(action => {
              const e=window.__jevFast?.nodes.get(action.node);
              if (!e?.isConnected || e.matches(':disabled') || e.closest('[aria-disabled="true"],[inert]') ||
                  !e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) return null;
              if (action.kind==='fill' && (e.readOnly || e.getAttribute('aria-readonly')==='true')) return null;
              const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
              if (!r.width || !r.height || x<0 || y<0 || x>=innerWidth || y>=innerHeight) return null;
              if (!e.contains(document.elementFromPoint(x,y))) return null;
              if (action.kind==='select') {
                if (e.tagName!=='SELECT' || ![...e.options].some(o=>o.value===action.value &&
                    !o.disabled && !o.closest('optgroup[disabled]'))) return null;
                e.value=action.value;
                e.dispatchEvent(new Event('input',{bubbles:true}));
                e.dispatchEvent(new Event('change',{bubbles:true}));
              }
              return {x,y};
            })(""" + json.dumps(action) + ")")
            if target is None:
                if kind == "select":
                    raise RuntimeError("Dropdown execution was not confirmed; inspect before retrying.")
                raise StalePage("Target changed or is covered. Observe again.")
            if kind != "select":
                x, y = target["x"], target["y"]
                for event in ("mousePressed", "mouseReleased"):
                    call("Input.dispatchMouseEvent", type=event, x=x, y=y, button="left", clickCount=1)
                if kind == "fill":
                    call(
                        "Input.dispatchKeyEvent",
                        type="keyDown",
                        key="a",
                        code="KeyA",
                        modifiers=4 if sys.platform == "darwin" else 2,
                        commands=["selectAll"],
                    )
                    call(
                        "Input.dispatchKeyEvent",
                        type="keyUp",
                        key="a",
                        code="KeyA",
                        modifiers=4 if sys.platform == "darwin" else 2,
                    )
                    call("Input.insertText", text=request["text"])
        return {"executed": action["id"]}

    info = evaluate(READ_STATE)
    if info is None:
        raise StalePage("Document is navigating")
    info["fingerprint"] = fingerprint(info)
    if request.get("screenshot", True):
        info["screenshot"] = call("Page.captureScreenshot", format="jpeg", quality=72)["data"]
    return info
