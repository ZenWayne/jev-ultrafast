"""The complete agent loop. Typed choices, observable state, bounded execution."""

from __future__ import annotations

import base64
import math
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .browser import Browser, StalePage
from .model import CHOICE_BACKENDS, action_space, choose, field_context, field_text
from .questions import (
    DEFAULT_MAX_CONSECUTIVE_WAITS,
    DEFAULT_WAIT_BACKOFF_FACTOR,
    DEFAULT_WAIT_MAX_SEC,
    DEFAULT_WAIT_MIN_SEC,
    MAX_STEPS,
)
from .verifiers import validate_verifier_rules, verify_browser


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _fixture_basenames(files: Any) -> list[str]:
    if files is None:
        return []
    if isinstance(files, (str, Path)):
        return [Path(files).name]
    if isinstance(files, dict):
        names: list[str] = []
        for value in files.values():
            for name in _fixture_basenames(value):
                if name not in names:
                    names.append(name)
        return names
    if isinstance(files, Sequence) and not isinstance(files, (bytes, bytearray)):
        return [Path(item).name for item in files]
    return []


class Agent:
    def __init__(
        self,
        url: str,
        goals: str | Sequence[str],
        *,
        record_dir: str | Path | None = None,
        screenshots: bool = False,
        max_steps: int = MAX_STEPS,
        max_decisions: int | None = None,
        timeout_sec: float | None = None,
        choice_backend: str | None = None,
        upload_files: str | Path | Sequence[str | Path] | dict[str, Any] | None = None,
        wait_min_sec: float = DEFAULT_WAIT_MIN_SEC,
        wait_max_sec: float = DEFAULT_WAIT_MAX_SEC,
        wait_backoff_factor: float = DEFAULT_WAIT_BACKOFF_FACTOR,
        max_consecutive_waits: int = DEFAULT_MAX_CONSECUTIVE_WAITS,
        max_wait_steps: int | None = None,
        browser_kwargs: dict[str, Any] | None = None,
        verifiers: Sequence[dict[str, Any]] | None = None,
    ):
        task = goals.strip() if isinstance(goals, str) else "\n".join(goals).strip()
        if not task:
            raise ValueError("Supply a task")
        if not _is_int(max_steps) or max_steps < 1:
            raise ValueError("max_steps must be an integer >= 1")
        resolved_max_decisions = max_steps * 2 if max_decisions is None else max_decisions
        if not _is_int(resolved_max_decisions) or resolved_max_decisions < 1:
            raise ValueError("max_decisions must be an integer >= 1")
        if timeout_sec is not None and (not _is_finite_number(timeout_sec) or timeout_sec <= 0):
            raise ValueError("timeout_sec must be a finite number > 0")
        if (
            not _is_finite_number(wait_min_sec)
            or not _is_finite_number(wait_max_sec)
            or wait_min_sec < 0
            or wait_max_sec < wait_min_sec
        ):
            raise ValueError("wait_min_sec must be >= 0 and wait_max_sec >= wait_min_sec")
        if not _is_finite_number(wait_backoff_factor) or wait_backoff_factor < 1.0:
            raise ValueError("wait_backoff_factor must be a finite number >= 1.0")
        if not _is_int(max_consecutive_waits) or max_consecutive_waits < 1:
            raise ValueError("max_consecutive_waits must be an integer >= 1")
        resolved_max_wait_steps = (
            max(max_consecutive_waits * 5, 200) if max_wait_steps is None else max_wait_steps
        )
        if not _is_int(resolved_max_wait_steps) or resolved_max_wait_steps < 1:
            raise ValueError("max_wait_steps must be an integer >= 1")
        if choice_backend is not None:
            cleaned_backend = str(choice_backend).strip().lower() or "auto"
            if cleaned_backend not in CHOICE_BACKENDS:
                raise ValueError(
                    f"Invalid choice_backend {choice_backend!r}; expected one of {', '.join(CHOICE_BACKENDS)}"
                )
        if verifiers is not None:
            validate_verifier_rules(verifiers)

        plan = [task]
        self.pending_text = None
        self.max_steps = max_steps
        self.max_decisions = resolved_max_decisions
        self.timeout_sec = float(timeout_sec) if timeout_sec is not None else None
        self.choice_backend = choice_backend
        self.upload_files = upload_files
        self.wait_min_sec = float(wait_min_sec)
        self.wait_max_sec = float(wait_max_sec)
        self.wait_backoff_factor = float(wait_backoff_factor)
        self.max_consecutive_waits = max_consecutive_waits
        self.max_wait_steps = resolved_max_wait_steps
        self.verifiers = list(verifiers) if verifiers is not None else None

        self.browser = Browser(url, **(browser_kwargs or {}))
        self.record_dir = Path(record_dir) if record_dir else None
        self.screenshots = screenshots or bool(record_dir)
        try:
            page = self.browser.observe(screenshot=self.screenshots)
        except Exception:
            self.browser.close()
            raise
        self.state = dict(
            browser=self.browser,
            goal="\n".join(plan),
            page=page,
            decision=None,
            history=[],
            status="ready",
            stop_reason=None,
            plan=plan,
            plan_index=0,
            decisions=[],
            text_calls=[],
            action_steps=0,
            wait_steps=0,
            consecutive_waits=0,
            max_steps=self.max_steps,
            timeout_sec=self.timeout_sec,
            verification=None,
            elapsed_ms=0,
            started_at=None,
            record=bool(self.record_dir),
        )
        if self.record_dir:
            self.record_dir.mkdir(parents=True, exist_ok=True)
            (self.record_dir / "000000.jpg").write_bytes(base64.b64decode(page["screenshot"]))

    def _max_steps(self) -> int:
        return int(getattr(self, "max_steps", MAX_STEPS))

    def _max_decisions(self) -> int:
        return int(getattr(self, "max_decisions", self._max_steps() * 2))

    def _timeout_sec(self) -> float | None:
        return getattr(self, "timeout_sec", None)

    def _wait_min_sec(self) -> float:
        return float(getattr(self, "wait_min_sec", DEFAULT_WAIT_MIN_SEC))

    def _wait_max_sec(self) -> float:
        return float(getattr(self, "wait_max_sec", DEFAULT_WAIT_MAX_SEC))

    def _wait_backoff_factor(self) -> float:
        return float(getattr(self, "wait_backoff_factor", DEFAULT_WAIT_BACKOFF_FACTOR))

    def _max_consecutive_waits(self) -> int:
        return int(getattr(self, "max_consecutive_waits", DEFAULT_MAX_CONSECUTIVE_WAITS))

    def _max_wait_steps(self) -> int:
        return int(getattr(self, "max_wait_steps", max(self._max_consecutive_waits() * 5, 200)))

    def _remaining_timeout_sec(self) -> float | None:
        timeout = self._timeout_sec()
        started_at = self.state.get("started_at")
        if timeout is None or started_at is None:
            return None
        return timeout - (time.perf_counter() - started_at)

    def _check_timeout(self) -> bool:
        remaining = self._remaining_timeout_sec()
        if remaining is not None and remaining <= 0:
            self.state["decision"] = None
            self.state["status"] = "blocked"
            self.state["stop_reason"] = "timeout"
            self.state["elapsed_ms"] = round((time.perf_counter() - self.state["started_at"]) * 1000)
            return True
        return False

    def _next_wait_sec(self) -> float:
        consecutive = int(self.state.get("consecutive_waits", 0))
        delay = min(
            self._wait_max_sec(),
            self._wait_min_sec() * (self._wait_backoff_factor() ** consecutive),
        )
        remaining = self._remaining_timeout_sec()
        if remaining is not None:
            delay = min(delay, max(0.0, remaining))
        return round(delay, 3)

    def _resolve_upload_files(self, action: dict[str, Any]) -> Any:
        configured = getattr(self, "upload_files", None)
        if configured is None:
            return None
        if isinstance(configured, dict):
            label = str(action.get("label", "")).lower()
            default_value = None
            wildcard_value = None
            for key, value in configured.items():
                key_norm = str(key).strip().lower()
                if key_norm == "*":
                    wildcard_value = value
                elif key_norm == "default":
                    default_value = value
                elif key_norm and key_norm in label:
                    return value
            if wildcard_value is not None:
                return wildcard_value
            return default_value
        return configured

    def snapshot(self) -> dict[str, Any]:
        return {
            **{k: v for k, v in self.state.items() if k != "browser"},
            "elements": action_space(self.state["page"]["actions"])[0],
        }

    def verify(self, rules: Sequence[dict[str, Any]] | None = None) -> dict[str, Any]:
        target_rules = list(rules) if rules is not None else list(getattr(self, "verifiers", None) or [])
        report = verify_browser(
            self.state["browser"],
            target_rules,
            agent_status=self.state["status"],
        )
        self.state["verification"] = report
        return report

    def command(self, name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        state = self.state
        if name == "tick":
            if self._check_timeout():
                return self.snapshot()
            try:
                self.command("predict", {})
                if state["status"] in {"done", "blocked"}:
                    return self.snapshot()
                return self.command("act", {"fingerprint": state["page"]["fingerprint"]})
            except StalePage:
                state["decision"] = None
                state["status"] = "ready"
                state["page"] = state["browser"].observe(screenshot=self.screenshots)
                state["elapsed_ms"] = round((time.perf_counter() - state["started_at"]) * 1000)
                return self.snapshot()
        elif name == "predict":
            if not state["browser"]:
                raise ValueError("Start a demo first")
            if state["started_at"] is None:
                state["started_at"] = time.perf_counter()
            if self._check_timeout():
                return self.snapshot()
            if not state["browser"].fresh(state["page"]):
                state["page"] = state["browser"].observe(screenshot=self.screenshots)
            state["decision"] = None
            if state["status"] in {"done", "blocked"}:
                raise ValueError("This run has stopped. Start a fresh demo.")
            wait_steps = sum(1 for h in state["history"] if h.get("kind") == "wait")
            non_wait_decisions = max(0, len(state["decisions"]) - wait_steps)
            if non_wait_decisions >= self._max_decisions():
                state["status"] = "blocked"
                state["stop_reason"] = "decision_budget"
                raise ValueError("Reached the demo's model-call budget")
            choose_kwargs: dict[str, Any] = {}
            choice_backend = getattr(self, "choice_backend", None)
            if choice_backend is not None:
                choose_kwargs["backend"] = choice_backend
            available_fixtures = _fixture_basenames(getattr(self, "upload_files", None))
            if available_fixtures:
                choose_kwargs["available_fixtures"] = available_fixtures
            state["decision"] = choose(state["page"], state["goal"], state["history"], **choose_kwargs)
            state["decisions"].append(
                {
                    **state["decision"],
                    "fingerprint": state["page"]["fingerprint"],
                    "elapsed_ms": round((time.perf_counter() - state["started_at"]) * 1000),
                }
            )
            state["status"] = "predicted"
        elif name == "act":
            if self._check_timeout():
                return self.snapshot()
            decision, page = state["decision"], state["page"]
            if not decision or body.get("fingerprint") != page["fingerprint"]:
                raise ValueError("Observe and choose before acting")
            # Consume once, before any mutation or model call. A retry cannot double-click.
            state["decision"] = None
            selected = decision["choice"]
            if selected in {"DONE", "BLOCKED"}:
                if not state["browser"].fresh(page):
                    state["status"] = "ready"
                    raise StalePage("Page changed since the decision. Choose again.")
                state["status"] = "done" if selected == "DONE" else "blocked"
                state["stop_reason"] = "done" if selected == "DONE" else "blocked"
                state["plan_index"] = int(selected == "DONE")
                state["elapsed_ms"] = round((time.perf_counter() - state["started_at"]) * 1000)
                return self.snapshot()
            action = next(a for a in page["actions"] if a["id"] == selected)
            is_wait = action["kind"] == "wait"
            if is_wait and int(state.get("wait_steps", 0)) >= self._max_wait_steps():
                state["status"] = "blocked"
                state["stop_reason"] = "wait_limit"
                state["elapsed_ms"] = round((time.perf_counter() - state["started_at"]) * 1000)
                return self.snapshot()
            action_steps = sum(1 for h in state["history"] if h.get("kind") != "wait")
            if not is_wait and action_steps >= self._max_steps():
                state["status"] = "blocked"
                state["stop_reason"] = "step_budget"
                raise ValueError(f"Stopped at the {self._max_steps()}-action demo budget")
            text, helper = None, None
            if action["kind"] == "fill":
                if not state["browser"].fresh(page):
                    raise StalePage("Page changed before text generation. Choose again.")
                context = field_context(state["goal"], action, page, state["history"])
                if self.pending_text and self.pending_text[0] == context:
                    _, text, helper = self.pending_text
                else:
                    text, helper = field_text(context)
                    self.pending_text = (context, text, helper)
                    state["text_calls"].append({**helper, "field": action["label"], "value": text})
            # Browser.act checks freshness immediately before input, including after text generation.
            uploaded_files: list[str] | None = None
            wait_sec: float | None = None
            if action["kind"] == "upload":
                files = body.get("files") if body.get("files") is not None else action.get("files")
                if files is None:
                    files = self._resolve_upload_files(action)
                if files is None:
                    raise ValueError("UPLOAD_FILE requires whitelisted fixture 'files' in the act request.")
                act_result = state["browser"].act(action, page, text=text, files=files)
                if isinstance(act_result, dict) and isinstance(act_result.get("files"), list):
                    uploaded_files = list(act_result["files"])
                else:
                    uploaded_files = _fixture_basenames(files)
            elif is_wait:
                wait_sec = self._next_wait_sec()
                state["browser"].act(action, page, text=text, wait_sec=wait_sec)
            else:
                state["browser"].act(action, page, text=text)
            self.pending_text = None
            state["elapsed_ms"] = round((time.perf_counter() - state["started_at"]) * 1000)
            # Record execution before observing. A stale post-action observation must not erase the action.
            history_entry: dict[str, Any] = {
                "step": len(state["history"]) + 1,
                "action": action["label"],
                "kind": action["kind"],
                "choice": selected,
                "probability": decision["probabilities"][selected],
                "confidence": decision["confidence"],
                "latency_ms": decision["latency_ms"],
                "text": text,
                "text_helper": helper["model"] if helper else None,
                "text_latency_ms": helper["latency_ms"] if helper else 0,
                "operation": decision["operation"],
                "target": decision["target"],
                "page_changed": None,
                "url": page["url"],
                "usage": decision["usage"],
                "executed_ms": round((time.perf_counter() - state["started_at"]) * 1000),
                "elapsed_ms": state["elapsed_ms"],
            }
            if uploaded_files is not None:
                history_entry["files"] = uploaded_files
            if wait_sec is not None:
                history_entry["wait_sec"] = wait_sec
            state["history"].append(history_entry)
            if is_wait:
                state["wait_steps"] = int(state.get("wait_steps", 0)) + 1
            else:
                state["action_steps"] = int(state.get("action_steps", 0)) + 1

            state["page"] = state["browser"].observe(screenshot=self.screenshots)
            state["elapsed_ms"] = round((time.perf_counter() - state["started_at"]) * 1000)
            page_changed = state["page"]["fingerprint"] != page["fingerprint"]
            state["history"][-1].update(
                page_changed=page_changed,
                url=state["page"]["url"],
                elapsed_ms=state["elapsed_ms"],
            )
            if state["record"]:
                (self.record_dir / f"{state['elapsed_ms']:06d}.jpg").write_bytes(
                    base64.b64decode(state["page"]["screenshot"])
                )
            if is_wait:
                state["consecutive_waits"] = 0 if page_changed else int(state.get("consecutive_waits", 0)) + 1
                if (
                    state["consecutive_waits"] >= self._max_consecutive_waits()
                    or state["wait_steps"] >= self._max_wait_steps()
                ):
                    state["status"] = "blocked"
                    state["stop_reason"] = "wait_limit"
                else:
                    state["status"] = "ready"
            else:
                state["consecutive_waits"] = 0
                repeated = state["history"][-3:]
                if len(repeated) == 3 and all(h["page_changed"] is False and h["kind"] != "wait" for h in repeated):
                    state["status"] = "blocked"
                    state["stop_reason"] = "no_progress"
                else:
                    state["status"] = "ready"
        else:
            raise ValueError("Unknown command")
        return self.snapshot()

    def run(self):
        while self.state["status"] not in {"done", "blocked"}:
            snap = self.command("tick")
            if (
                self.state["status"] in {"done", "blocked"}
                and getattr(self, "verifiers", None) is not None
                and self.state.get("verification") is None
            ):
                self.verify()
                snap = self.snapshot()
            yield snap
        if getattr(self, "verifiers", None) is not None and self.state.get("verification") is None:
            self.verify()

    def close(self) -> None:
        self.browser.close()

    def __enter__(self) -> Agent:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()
