"""Background test run executor, pause/resume/step/cancel state machine, and SSE event hub."""

from __future__ import annotations

import base64
import math
import queue
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .agent import Agent
from .browser import StalePage
from .environments import SecretRedactor
from .model import CHOICE_BACKENDS
from .profiles import validate_profile_id
from .store import (
    RUN_MODES,
    TERMINAL_STATUSES,
    RunStore,
    utc_now_iso,
    validate_frame_name,
    validate_run_id,
)
from .verifiers import validate_verifier_rules


class RunNotFoundError(KeyError):
    """Raised when a run ID does not exist."""


class InvalidRunStateError(ValueError):
    """Raised when a control command is not valid for the run's current state."""


class RunEventHub:
    """Thread-safe per-run pub/sub hub for SSE streaming."""

    def __init__(self, *, max_queue_size: int = 128):
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[queue.Queue[dict[str, Any]]]] = {}
        self._seq: dict[str, int] = {}

    def subscribe(self, run_id: str) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subscribers.setdefault(run_id, []).append(q)
        return q

    def unsubscribe(self, run_id: str, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            subs = self._subscribers.get(run_id)
            if not subs:
                return
            try:
                subs.remove(q)
            except ValueError:
                pass
            if not subs:
                self._subscribers.pop(run_id, None)

    def publish(self, run_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            seq = self._seq.get(run_id, 0) + 1
            self._seq[run_id] = seq
            subs = list(self._subscribers.get(run_id, ()))
        envelope = {"id": seq, "event": event_type, "data": data}
        for q in subs:
            try:
                q.put_nowait(envelope)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(envelope)
                except queue.Full:
                    pass
        return envelope


class _RunControl:
    def __init__(self, mode: str):
        self.cond = threading.Condition()
        self.mode = mode
        self.started = False
        self.pause_requested = mode == "step"
        self.cancel_requested = False
        self.step_action: str | None = None  # "execute" | "skip"
        self.latest_elements: list[dict[str, Any]] = []
        self.pending_decision: dict[str, Any] | None = None
        self.latest_frame_name: str | None = None
        self.latest_telemetry: dict[str, Any] | None = None


class _RuntimeContext:
    def __init__(self, *, runtime_goal: str | None = None, redactor: SecretRedactor | None = None):
        self.runtime_goal = runtime_goal
        self.redactor = redactor or SecretRedactor()


def _extract_element_boxes(page: dict[str, Any] | None) -> dict[str, dict[str, float]]:
    """Map 1-based element indices to normalized viewport percentage boxes from page.actions."""
    if not isinstance(page, dict):
        return {}
    raw_w = page.get("w")
    raw_h = page.get("h")
    if (
        type(raw_w) not in (int, float)
        or type(raw_h) not in (int, float)
        or not math.isfinite(raw_w)
        or not math.isfinite(raw_h)
        or raw_w <= 0
        or raw_h <= 0
    ):
        return {}
    actions = page.get("actions")
    if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes, bytearray)):
        return {}

    seen_nodes: dict[Any, str] = {}
    boxes: dict[str, dict[str, float]] = {}
    element_ops = {"click", "fill", "select", "upload"}
    next_index = 1
    for action in actions:
        if not isinstance(action, dict):
            continue
        if action.get("kind") not in element_ops:
            continue
        node = action.get("node")
        if node is None:
            node = action.get("id")
        if node not in seen_nodes:
            idx = str(next_index)
            seen_nodes[node] = idx
            next_index += 1
        idx = seen_nodes[node]
        if idx in boxes:
            continue
        rect = action.get("rect")
        if not isinstance(rect, dict):
            continue
        rx, ry, rw, rh = rect.get("x"), rect.get("y"), rect.get("w"), rect.get("h")
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (rx, ry, rw, rh)):
            continue
        if rw <= 0 or rh <= 0:
            continue
        boxes[idx] = {
            "left_pct": round(100.0 * float(rx) / float(raw_w), 3),
            "top_pct": round(100.0 * float(ry) / float(raw_h), 3),
            "width_pct": round(100.0 * float(rw) / float(raw_w), 3),
            "height_pct": round(100.0 * float(rh) / float(raw_h), 3),
        }
    return boxes


def _summarize_elements(
    elements: Sequence[dict[str, Any]] | None,
    *,
    page: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not elements:
        return []
    boxes = _extract_element_boxes(page)
    result: list[dict[str, Any]] = []
    for idx_pos, item in enumerate(list(elements)[:60], start=1):
        if not isinstance(item, dict):
            continue
        raw_index = item.get("index")
        raw_id = item.get("id")
        index_str = str(raw_index) if raw_index is not None else (str(raw_id) if raw_id is not None else str(idx_pos))
        ops = item.get("operations")
        operations = (
            [str(op) for op in ops if isinstance(op, str)]
            if isinstance(ops, Sequence) and not isinstance(ops, (str, bytes, bytearray))
            else []
        )
        entry: dict[str, Any] = {
            "id": raw_id if raw_id is not None else index_str,
            "index": index_str,
            "role": item.get("role") or item.get("kind"),
            "label": str(item.get("label") or "")[:160],
            "value": str(item.get("value") or "")[:120] if item.get("value") is not None else None,
        }
        if operations:
            entry["operations"] = operations
        box = item.get("box") if isinstance(item.get("box"), dict) else boxes.get(index_str)
        if box is not None:
            entry["box"] = box
        result.append(entry)
    return result


def _summarize_decision(decision: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(decision, dict):
        return None
    confidence = decision.get("confidence")
    target_confidence = decision.get("target_confidence")
    if confidence is None and target_confidence is not None:
        confidence = target_confidence
    return {
        "operation": decision.get("operation"),
        "target": decision.get("target"),
        "choice": decision.get("choice"),
        "confidence": confidence,
        "target_confidence": target_confidence if target_confidence is not None else confidence,
        "latency_ms": decision.get("latency_ms", 0),
        "backend": decision.get("backend"),
        "probabilities": decision.get("probabilities"),
        "operation_probabilities": decision.get("operation_probabilities"),
        "target_probabilities": decision.get("target_probabilities"),
    }


def _collect_telemetry(agent: Any) -> dict[str, Any] | None:
    browser = getattr(agent, "browser", None)
    if browser is None:
        state = getattr(agent, "state", None)
        if isinstance(state, dict):
            browser = state.get("browser")
    if browser is None or not hasattr(browser, "telemetry_snapshot"):
        return None
    try:
        snap = browser.telemetry_snapshot()
    except Exception:
        return None
    if not isinstance(snap, dict):
        return None
    return {
        "counts": snap.get("counts") or {},
        "recent_errors": {
            "console": [e for e in (snap.get("console_events") or []) if e.get("level") == "error"][-50:],
            "exceptions": list(snap.get("exceptions") or [])[-50:],
            "network_failures": list(snap.get("network_failures") or [])[-50:],
            "websocket_errors": list(snap.get("websocket_errors") or [])[-50:],
        },
    }


def _default_agent_factory(run: dict[str, Any], *, profiles_dir: Path | None) -> Agent:
    config = run.get("config") or {}
    browser_kwargs: dict[str, Any] = {}
    if run.get("profile_id"):
        browser_kwargs["profile_id"] = run["profile_id"]
    if profiles_dir is not None:
        browser_kwargs["profiles_dir"] = profiles_dir

    kwargs: dict[str, Any] = {
        "screenshots": True,
        "browser_kwargs": browser_kwargs or None,
    }
    for key in ("max_steps", "timeout_sec", "choice_backend", "upload_files", "verifiers"):
        if config.get(key) is not None:
            kwargs[key] = config[key]
    return Agent(run["target_url"], run["goal"], **kwargs)


class RunManager:
    """Queues and executes browser agent runs with pause/resume/step/cancel and SSE updates."""

    def __init__(
        self,
        store: RunStore,
        *,
        artifacts_dir: str | Path = "artifacts",
        profiles_dir: str | Path | None = None,
        max_concurrent_runs: int = 1,
        agent_factory: Callable[[dict[str, Any]], Any] | None = None,
        sse_heartbeat_sec: float = 15.0,
    ):
        if max_concurrent_runs < 1:
            raise ValueError("max_concurrent_runs must be >= 1")
        self.store = store
        self.artifacts_dir = Path(artifacts_dir).expanduser().resolve()
        self.profiles_dir = Path(profiles_dir).expanduser().resolve() if profiles_dir is not None else None
        self.sse_heartbeat_sec = float(sse_heartbeat_sec)
        self.events = RunEventHub()
        self._agent_factory = agent_factory or (lambda run: _default_agent_factory(run, profiles_dir=self.profiles_dir))

        self._controls_lock = threading.Lock()
        self._controls: dict[str, _RunControl] = {}
        self._runtime_contexts: dict[str, _RuntimeContext] = {}
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._shutdown = threading.Event()
        self._workers: list[threading.Thread] = []

        for idx in range(max_concurrent_runs):
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"jev-run-worker-{idx}",
                daemon=True,
            )
            worker.start()
            self._workers.append(worker)

    def frame_path(self, run_id: str, frame_name: str) -> Path:
        valid_run = validate_run_id(run_id)
        valid_frame = validate_frame_name(frame_name)
        run_dir = (self.artifacts_dir / "runs" / valid_run).resolve()
        expected_parent = (self.artifacts_dir / "runs").resolve()
        if run_dir.parent != expected_parent:
            raise ValueError("Invalid run artifact path")
        target = (run_dir / valid_frame).resolve()
        if target.parent != run_dir:
            raise ValueError("Invalid frame artifact path")
        return target

    def _save_frame(self, run_id: str, step_index: int, screenshot_b64: str | None) -> str | None:
        if not isinstance(screenshot_b64, str) or not screenshot_b64:
            return None
        try:
            raw = base64.b64decode(screenshot_b64)
        except Exception:
            return None
        frame_name = f"step_{step_index:04d}.jpg"
        target = self.frame_path(run_id, frame_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return frame_name

    def submit_run(
        self,
        *,
        target_url: str,
        goal: str,
        title: str | None = None,
        mode: str = "auto",
        profile_id: str | None = None,
        save_profile_id: str | None = None,
        max_steps: int | None = None,
        timeout_sec: float | None = None,
        choice_backend: str | None = None,
        verifiers: Sequence[dict[str, Any]] | None = None,
        upload_files: Any = None,
        runtime_goal: str | None = None,
        secret_values: Sequence[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        cleaned_goal = goal.strip()
        if len(cleaned_goal) > 4000:
            raise ValueError("goal must be <= 4000 characters")
        cleaned_runtime_goal: str | None = None
        if runtime_goal is not None:
            if not isinstance(runtime_goal, str) or not runtime_goal.strip():
                raise ValueError("runtime_goal must be a non-empty string")
            cleaned_runtime_goal = runtime_goal.strip()
            if len(cleaned_runtime_goal) > 4000:
                raise ValueError("runtime_goal must be <= 4000 characters")
        if title is not None and not isinstance(title, str):
            raise ValueError("title must be a string")
        if not isinstance(mode, str) or mode not in RUN_MODES:
            raise ValueError(f"Invalid mode {mode!r}; expected 'auto' or 'step'")

        valid_profile = validate_profile_id(profile_id) if profile_id else None
        valid_save_profile = validate_profile_id(save_profile_id) if save_profile_id else None
        if verifiers is not None:
            validate_verifier_rules(verifiers)

        redactor = SecretRedactor(secret_values or ())

        config: dict[str, Any] = {}
        if max_steps is not None:
            if type(max_steps) is not int or max_steps < 1:
                raise ValueError("max_steps must be an integer >= 1")
            config["max_steps"] = max_steps
        if timeout_sec is not None:
            if type(timeout_sec) not in (int, float) or not math.isfinite(timeout_sec) or timeout_sec <= 0:
                raise ValueError("timeout_sec must be a finite positive number")
            config["timeout_sec"] = float(timeout_sec)
        if choice_backend is not None:
            if not isinstance(choice_backend, str):
                raise ValueError("choice_backend must be a string")
            cleaned_backend = choice_backend.strip().lower()
            if cleaned_backend not in CHOICE_BACKENDS:
                raise ValueError(
                    f"Invalid choice_backend {choice_backend!r}; expected one of {', '.join(CHOICE_BACKENDS)}"
                )
            config["choice_backend"] = cleaned_backend
        if verifiers is not None:
            config["verifiers"] = redactor.redact_obj(list(verifiers))
        if upload_files is not None:
            config["upload_files"] = upload_files
        if metadata:
            for k, v in metadata.items():
                if v is not None and k not in config:
                    config[k] = redactor.redact_obj(v)

        safe_goal = redactor.redact_text(cleaned_goal)
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        cleaned_title = redactor.redact_text((title or "").strip() or safe_goal[:80])
        run = self.store.create_run(
            run_id=run_id,
            title=cleaned_title,
            target_url=redactor.redact_text(target_url),
            goal=safe_goal,
            mode=mode,
            status="queued",
            profile_id=valid_profile,
            save_profile_id=valid_save_profile,
            config=config,
        )
        ctrl = _RunControl(mode=mode)
        rt_ctx = _RuntimeContext(runtime_goal=cleaned_runtime_goal, redactor=redactor)
        with self._controls_lock:
            self._controls[run_id] = ctrl
            self._runtime_contexts[run_id] = rt_ctx

        self.events.publish(run_id, "status", {"run": run})
        self._queue.put(run_id)
        return run

    def get_run_detail(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        steps = self.store.list_steps(run_id)
        with self._controls_lock:
            ctrl = self._controls.get(run_id)
        live: dict[str, Any] = {}
        if ctrl is not None:
            with ctrl.cond:
                live = {
                    "elements": list(ctrl.latest_elements),
                    "pending_decision": ctrl.pending_decision,
                    "latest_frame_name": ctrl.latest_frame_name,
                    "latest_frame_url": (
                        f"/api/runs/{run_id}/frames/{ctrl.latest_frame_name}" if ctrl.latest_frame_name else None
                    ),
                    "telemetry": ctrl.latest_telemetry,
                }
        return {"run": run, "steps": steps, "live": live}

    def pause_run(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        if run["status"] in TERMINAL_STATUSES:
            raise InvalidRunStateError(f"Cannot pause run in terminal state {run['status']!r}")
        if run["status"] == "queued":
            raise InvalidRunStateError("Cannot pause a queued run before it starts")
        with self._controls_lock:
            ctrl = self._controls.get(run_id)
        if ctrl is not None:
            with ctrl.cond:
                ctrl.pause_requested = True
                ctrl.cond.notify_all()
        updated = self.store.get_run(run_id) or run
        return updated

    def resume_run(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        if run["status"] in TERMINAL_STATUSES:
            raise InvalidRunStateError(f"Cannot resume run in terminal state {run['status']!r}")
        if run["status"] not in {"paused", "running"}:
            raise InvalidRunStateError(f"Cannot resume run in state {run['status']!r}")
        with self._controls_lock:
            ctrl = self._controls.get(run_id)
        if ctrl is not None:
            with ctrl.cond:
                ctrl.mode = "auto"
                ctrl.pause_requested = False
                if ctrl.pending_decision is not None:
                    ctrl.step_action = "execute"
                ctrl.cond.notify_all()
        updated = self.store.update_run(run_id, mode="auto")
        return updated

    def step_run(self, run_id: str, *, action: str = "execute") -> dict[str, Any]:
        if not isinstance(action, str) or action not in {"execute", "skip"}:
            raise ValueError("step action must be 'execute' or 'skip'")
        run = self.store.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        if run["status"] != "paused":
            raise InvalidRunStateError(f"step is only allowed when run is paused (current: {run['status']!r})")
        with self._controls_lock:
            ctrl = self._controls.get(run_id)
        if ctrl is None:
            raise InvalidRunStateError("Run control context is no longer active")
        with ctrl.cond:
            ctrl.mode = "step"
            ctrl.pause_requested = True
            ctrl.step_action = action
            ctrl.cond.notify_all()
        return self.store.get_run(run_id) or run

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        if run["status"] == "cancelled":
            return run
        if run["status"] in TERMINAL_STATUSES:
            raise InvalidRunStateError(f"Cannot cancel run in terminal state {run['status']!r}")

        with self._controls_lock:
            ctrl = self._controls.get(run_id)

        cancel_immediately = False
        if ctrl is not None:
            with ctrl.cond:
                ctrl.cancel_requested = True
                ctrl.cond.notify_all()
                cancel_immediately = not ctrl.started
        elif run["status"] == "queued":
            cancel_immediately = True

        if cancel_immediately:
            with self._controls_lock:
                self._controls.pop(run_id, None)
                self._runtime_contexts.pop(run_id, None)
            updated = self.store.update_run(
                run_id,
                status="cancelled",
                stop_reason="cancelled",
                finished_at=utc_now_iso(),
            )
            self.events.publish(run_id, "status", {"run": updated})
            self.events.publish(run_id, "done", {"run": updated})
            return updated

        return self.store.get_run(run_id) or run

    def _worker_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                run_id = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if run_id is None:
                self._queue.task_done()
                break
            try:
                self._execute_run(run_id)
            finally:
                self._queue.task_done()

    def _wait_if_paused(self, run_id: str, ctrl: _RunControl) -> str:
        """Block while paused. Returns 'cancel', 'execute', 'skip', or 'resume'."""
        with ctrl.cond:
            if ctrl.cancel_requested:
                return "cancel"
            if not ctrl.pause_requested and ctrl.mode == "auto":
                return "resume"
        paused_run = self.store.update_run(run_id, status="paused")
        self.events.publish(run_id, "status", {"run": paused_run})
        with ctrl.cond:
            while not self._shutdown.is_set():
                if ctrl.cancel_requested:
                    return "cancel"
                if ctrl.step_action is not None:
                    action = ctrl.step_action
                    ctrl.step_action = None
                    return action
                if not ctrl.pause_requested and ctrl.mode == "auto":
                    return "resume"
                ctrl.cond.wait(timeout=0.25)
            return "cancel"

    def _execute_run(self, run_id: str) -> None:
        with self._controls_lock:
            ctrl = self._controls.get(run_id)
            rt_ctx = self._runtime_contexts.get(run_id) or _RuntimeContext()
        redactor = rt_ctx.redactor
        run = self.store.get_run(run_id)
        if run is None or ctrl is None:
            with self._controls_lock:
                self._runtime_contexts.pop(run_id, None)
            return
        with ctrl.cond:
            if ctrl.cancel_requested or run["status"] == "cancelled":
                with self._controls_lock:
                    self._controls.pop(run_id, None)
                    self._runtime_contexts.pop(run_id, None)
                return
            ctrl.started = True

        started_mono = time.perf_counter()
        run = self.store.update_run(run_id, status="running", started_at=utc_now_iso())
        self.events.publish(run_id, "status", {"run": run})

        agent: Any = None
        step_counter = 0
        try:
            agent_run = dict(run, goal=rt_ctx.runtime_goal) if rt_ctx.runtime_goal is not None else run
            agent = self._agent_factory(agent_run)
            snap = agent.snapshot()
            initial_page = snap.get("page") or {}
            initial_frame = self._save_frame(run_id, 0, initial_page.get("screenshot"))
            initial_elements = redactor.redact_obj(_summarize_elements(snap.get("elements"), page=initial_page))
            initial_telemetry = redactor.redact_obj(_collect_telemetry(agent))
            with ctrl.cond:
                ctrl.latest_elements = initial_elements
                ctrl.latest_frame_name = initial_frame
                ctrl.latest_telemetry = initial_telemetry

            step0 = self.store.append_step(
                run_id,
                step_index=0,
                url=redactor.redact_obj(initial_page.get("url")),
                page_title=redactor.redact_obj(initial_page.get("title")),
                elements_summary=initial_elements,
                decision=None,
                action={"kind": "observe", "action": "Initial page observation"},
                page_changed=None,
                frame_name=initial_frame,
                latency_ms=0,
                elapsed_ms=0,
            )
            self.events.publish(run_id, "step", {"step": step0})

            while agent.state.get("status") not in {"done", "blocked"}:
                with ctrl.cond:
                    if ctrl.cancel_requested or self._shutdown.is_set():
                        break
                    need_pause_before_predict = ctrl.pause_requested and ctrl.mode == "auto"

                if need_pause_before_predict:
                    signal = self._wait_if_paused(run_id, ctrl)
                    if signal == "cancel":
                        break
                    running_run = self.store.update_run(run_id, status="running")
                    self.events.publish(run_id, "status", {"run": running_run})

                # Predict next action
                try:
                    pred_snap = agent.command("predict", {})
                except ValueError as exc:
                    if agent.state.get("status") in {"done", "blocked"}:
                        break
                    raise exc

                decision_summary = redactor.redact_obj(_summarize_decision(pred_snap.get("decision")))
                elements_summary = redactor.redact_obj(
                    _summarize_elements(pred_snap.get("elements"), page=pred_snap.get("page"))
                )
                with ctrl.cond:
                    ctrl.latest_elements = elements_summary
                    ctrl.pending_decision = decision_summary
                    latest_frame = ctrl.latest_frame_name

                self.events.publish(
                    run_id,
                    "prediction",
                    {
                        "elements": elements_summary,
                        "decision": decision_summary,
                        "frame_name": latest_frame,
                        "frame_url": f"/api/runs/{run_id}/frames/{latest_frame}" if latest_frame else None,
                    },
                )

                if agent.state.get("status") in {"done", "blocked"}:
                    break

                # Pause before executing if in step mode or pause was requested
                with ctrl.cond:
                    should_wait = ctrl.cancel_requested or ctrl.mode == "step" or ctrl.pause_requested

                if should_wait:
                    signal = self._wait_if_paused(run_id, ctrl)
                    if signal == "cancel":
                        break
                    if signal == "skip":
                        agent.state["decision"] = None
                        with ctrl.cond:
                            ctrl.pending_decision = None
                        try:
                            agent.state["page"] = agent.state["browser"].observe(screenshot=agent.screenshots)
                        except StalePage:
                            pass
                        continue
                    running_run = self.store.update_run(run_id, status="running")
                    self.events.publish(run_id, "status", {"run": running_run})

                # Execute the predicted action once; never blindly retry mutations on StalePage.
                fingerprint = (agent.state.get("page") or {}).get("fingerprint")
                prev_history_len = len(agent.state.get("history") or [])
                try:
                    act_snap = agent.command("act", {"fingerprint": fingerprint})
                except StalePage:
                    agent.state["decision"] = None
                    agent.state["status"] = "ready"
                    agent.state["page"] = agent.state["browser"].observe(screenshot=agent.screenshots)
                    with ctrl.cond:
                        ctrl.pending_decision = None
                    continue
                except ValueError as exc:
                    if agent.state.get("status") in {"done", "blocked"}:
                        break
                    raise exc

                with ctrl.cond:
                    ctrl.pending_decision = None

                history = act_snap.get("history") or []
                last_entry = history[-1] if len(history) > prev_history_len else None
                page_after = act_snap.get("page") or {}
                step_counter += 1
                frame_name = self._save_frame(run_id, step_counter, page_after.get("screenshot"))
                elements_after = redactor.redact_obj(_summarize_elements(act_snap.get("elements"), page=page_after))
                telemetry_after = redactor.redact_obj(_collect_telemetry(agent))
                elapsed_ms = int(act_snap.get("elapsed_ms") or round((time.perf_counter() - started_mono) * 1000))

                with ctrl.cond:
                    ctrl.latest_elements = elements_after
                    if frame_name:
                        ctrl.latest_frame_name = frame_name
                    ctrl.latest_telemetry = telemetry_after

                raw_action_payload = (
                    {
                        "action": last_entry.get("action"),
                        "kind": last_entry.get("kind"),
                        "text": last_entry.get("text"),
                        "files": last_entry.get("files"),
                        "wait_sec": last_entry.get("wait_sec"),
                    }
                    if last_entry
                    else {"kind": decision_summary.get("operation") if decision_summary else "terminal"}
                )
                action_payload = redactor.redact_action_payload(raw_action_payload)
                step_record = self.store.append_step(
                    run_id,
                    step_index=step_counter,
                    url=redactor.redact_obj(page_after.get("url")),
                    page_title=redactor.redact_obj(page_after.get("title")),
                    elements_summary=elements_after,
                    decision=decision_summary,
                    action=action_payload,
                    page_changed=last_entry.get("page_changed") if last_entry else None,
                    frame_name=frame_name,
                    latency_ms=int((decision_summary or {}).get("latency_ms") or 0),
                    elapsed_ms=elapsed_ms,
                )
                self.events.publish(run_id, "step", {"step": step_record})
                if telemetry_after is not None:
                    self.events.publish(run_id, "telemetry", {"telemetry": telemetry_after})

            # Post-loop finalization
            elapsed_ms = round((time.perf_counter() - started_mono) * 1000)
            with ctrl.cond:
                was_cancelled = ctrl.cancel_requested or self._shutdown.is_set()

            telemetry_final = redactor.redact_obj(_collect_telemetry(agent))
            if was_cancelled:
                final_run = self.store.update_run(
                    run_id,
                    status="cancelled",
                    stop_reason="cancelled",
                    telemetry_summary=telemetry_final,
                    finished_at=utc_now_iso(),
                    elapsed_ms=elapsed_ms,
                )
                self.events.publish(run_id, "status", {"run": final_run})
                self.events.publish(run_id, "done", {"run": final_run})
                return

            config = run.get("config") or {}
            verifiers = config.get("verifiers")
            if verifiers is not None:
                verdict = agent.verify(verifiers)
                verdict_label = str(verdict.get("verdict", "FAIL")).upper()
                if verdict_label == "PASS":
                    final_status = "passed"
                elif verdict_label == "BLOCKED":
                    final_status = "blocked"
                else:
                    final_status = "failed"
            else:
                agent_status = agent.state.get("status")
                if agent_status == "done":
                    final_status = "passed"
                    verdict = {
                        "verdict": "PASS",
                        "verified": False,
                        "note": "No independent verifiers configured; agent reported DONE.",
                    }
                else:
                    final_status = "blocked"
                    verdict = {
                        "verdict": "BLOCKED",
                        "verified": False,
                        "stop_reason": agent.state.get("stop_reason"),
                    }

            save_profile_id = run.get("save_profile_id")
            if save_profile_id and hasattr(agent, "browser") and hasattr(agent.browser, "save_profile"):
                try:
                    agent.browser.save_profile(save_profile_id, profiles_dir=self.profiles_dir)
                    verdict["profile_saved"] = save_profile_id
                except Exception as exc:
                    verdict["profile_save_error"] = redactor.redact_text(str(exc))

            verdict = redactor.redact_obj(verdict)
            final_run = self.store.update_run(
                run_id,
                status=final_status,
                stop_reason=agent.state.get("stop_reason"),
                verdict=verdict,
                telemetry_summary=telemetry_final,
                finished_at=utc_now_iso(),
                elapsed_ms=elapsed_ms,
            )
            self.events.publish(run_id, "verdict", {"verdict": verdict})
            self.events.publish(run_id, "status", {"run": final_run})
            self.events.publish(run_id, "done", {"run": final_run})
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started_mono) * 1000)
            final_run = self.store.update_run(
                run_id,
                status="failed",
                stop_reason="error",
                error_message=redactor.redact_text(str(exc)),
                finished_at=utc_now_iso(),
                elapsed_ms=elapsed_ms,
            )
            self.events.publish(run_id, "status", {"run": final_run})
            self.events.publish(run_id, "done", {"run": final_run})
        finally:
            if agent is not None:
                try:
                    agent.close()
                except Exception:
                    pass
            with self._controls_lock:
                self._controls.pop(run_id, None)
                self._runtime_contexts.pop(run_id, None)

    def shutdown(self, *, timeout: float = 5.0) -> None:
        self._shutdown.set()
        with self._controls_lock:
            controls = list(self._controls.values())
        for ctrl in controls:
            with ctrl.cond:
                ctrl.cancel_requested = True
                ctrl.cond.notify_all()
        for _ in self._workers:
            self._queue.put(None)
        for worker in self._workers:
            worker.join(timeout=timeout)
