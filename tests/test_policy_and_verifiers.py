"""Offline unit tests for dual-mode choice policy, long async waits, budgets, uploads, and E2E verifiers."""

from __future__ import annotations

import json
import time
from copy import deepcopy
from unittest.mock import Mock

import pytest

from jev_ultrafast import agent as agent_mod
from jev_ultrafast import model
from jev_ultrafast.browser import Browser, fingerprint
from jev_ultrafast.verifiers import evaluate_verifiers, verify_browser


def sample_page(*, url: str = "https://app.internal/projects/p-123", text: str = "Project Ready") -> dict:
    state = {
        "url": url,
        "title": "MiraShot Studio",
        "text": text,
        "scroll": {"y": 0, "height": 780},
        "actions": [
            {"id": "e1", "kind": "fill", "label": "Prompt", "role": "textbox", "value": "", "node": 10},
            {"id": "e2", "kind": "click", "label": "Open Prompt", "role": "textbox", "value": "", "node": 10},
            {"id": "e3", "kind": "click", "label": "Generate Video", "role": "button", "value": "", "node": 20},
            {
                "id": "e4",
                "kind": "select",
                "label": "Aspect Ratio → 16:9",
                "role": "combobox",
                "value": "16:9",
                "current_value": "9:16",
                "node": 30,
            },
            {
                "id": "e5",
                "kind": "upload",
                "label": "Reference Image",
                "role": "file",
                "value": "",
                "accept": "image/*",
                "multiple": False,
                "node": 40,
            },
            {"id": "wait", "kind": "wait", "label": "Wait for the page to update"},
        ],
    }
    state["fingerprint"] = fingerprint(state)
    return state


def openai_reply(payload: dict, *, model_name: str = "deepseek-chat") -> dict:
    return {
        "model": model_name,
        "choices": [{"message": {"content": json.dumps(payload)}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 25},
    }


# ---------------------------------------------------------------------------
# 1. Dual-mode backend resolution & OpenAI-compatible choice engine
# ---------------------------------------------------------------------------


def test_resolve_choice_backend_auto_and_explicit(monkeypatch):
    for key in ("CHOICE_BACKEND", "TYPESAFE_API_KEY", "CHOICE_MODEL_API_KEY", "TEXT_MODEL_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ValueError, match="TYPESAFE_API_KEY"):
        model.resolve_choice_backend()

    monkeypatch.setenv("TEXT_MODEL_API_KEY", "sk-text")
    assert model.resolve_choice_backend() == "openai_compat"
    assert model.resolve_choice_backend("openai_compat") == "openai_compat"
    with pytest.raises(ValueError, match="TYPESAFE_API_KEY"):
        model.resolve_choice_backend("typesafe")

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")
    assert model.resolve_choice_backend() == "typesafe"
    assert model.resolve_choice_backend("openai_compat") == "openai_compat"

    with pytest.raises(ValueError, match="Invalid CHOICE_BACKEND"):
        model.resolve_choice_backend("unknown_backend")


def test_openai_compat_valid_click_select_upload_and_control(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("CHOICE_MODEL_API_KEY", "sk-choice")
    monkeypatch.setenv("CHOICE_MODEL_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("CHOICE_MODEL", "google/gemini-2.5-flash")
    monkeypatch.setenv("CHOICE_MODEL_REASONING", "none")

    captured = []

    def fake_post(url, key, body):
        captured.append((url, key, body))
        return openai_reply(
            {
                "operation": "CLICK",
                "target": "2",
                "confidence": 0.91,
                "operation_probabilities": {"CLICK": 9.1, "WAIT": 0.9},
                "target_probabilities": {"2": 9.1, "1": 0.9},
                "reason": "Click Generate Video",
            },
            model_name="google/gemini-2.5-flash",
        )

    monkeypatch.setattr(model, "post_json", fake_post)
    d = model.choose(sample_page(), "Generate a video", [], available_fixtures=["hero.png"])
    assert d["backend"] == "openai_compat"
    assert d["operation"] == "CLICK"
    assert d["target"] == "2"
    assert d["choice"] == "e3"
    assert d["model"] == "google/gemini-2.5-flash"
    assert pytest.approx(sum(d["operation_probabilities"].values()), abs=1e-6) == 1.0
    assert pytest.approx(sum(d["target_probabilities"].values()), abs=1e-6) == 1.0
    assert captured[0][0] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured[0][1] == "sk-choice"
    assert captured[0][2]["reasoning"] == {"enabled": False}
    user_payload = json.loads(captured[0][2]["messages"][1]["content"])
    assert user_payload["available_fixtures"] == ["hero.png"]

    # SELECT target index format "3:1" with omitted probability dicts (synthesized from confidence)
    monkeypatch.setattr(
        model,
        "post_json",
        Mock(return_value=openai_reply({"operation": "SELECT", "target": "3:1", "confidence": 0.8})),
    )
    d_sel = model.choose(sample_page(), "Use 16:9", [])
    assert d_sel["operation"] == "SELECT"
    assert d_sel["target"] == "3:1"
    assert d_sel["choice"] == "e4"

    # UPLOAD_FILE target index (integer coerced safely to observed string index)
    monkeypatch.setattr(
        model,
        "post_json",
        Mock(return_value=openai_reply({"operation": "UPLOAD_FILE", "target": 4, "confidence": 0.9})),
    )
    d_up = model.choose(sample_page(), "Upload hero.png", [])
    assert d_up["operation"] == "UPLOAD_FILE"
    assert d_up["target"] == "4"
    assert d_up["choice"] == "e5"

    # Control operation WAIT with null target
    monkeypatch.setattr(
        model,
        "post_json",
        Mock(return_value=openai_reply({"operation": "WAIT", "target": None, "confidence": 0.75})),
    )
    d_wait = model.choose(sample_page(), "Wait for render", [])
    assert d_wait["operation"] == "WAIT"
    assert d_wait["target"] is None
    assert d_wait["choice"] == "wait"


@pytest.mark.parametrize(
    "payload",
    [
        {"operation": "CLICK", "target": "999", "confidence": 0.9},
        {"operation": "CLICK", "target": "button#submit", "confidence": 0.9},
        {"operation": "CLICK", "target": True, "confidence": 0.9},
        {"operation": "INVENTED_OP", "target": None, "confidence": 0.9},
        {"operation": "WAIT", "target": "1", "confidence": 0.9},
        {"operation": "CLICK", "target": "2", "selector": "#gen-btn", "confidence": 0.9},
        {"operation": "CLICK", "target": "2", "script": "document.click()", "confidence": 0.9},
        {"operation": "CLICK", "target": "2", "extra_field": 123, "confidence": 0.9},
        {"operation": "CLICK", "target": "2", "confidence": 1.5},
        {"operation": "CLICK", "target": "2", "confidence": True},
        {
            "operation": "CLICK",
            "target": "2",
            "operation_probabilities": {"CLICK": 0.2, "WAIT": 0.8},
        },
        {
            "operation": "CLICK",
            "target": "2",
            "target_probabilities": {"2": 0.9, "999": 0.1},
        },
        {
            "operation": "CLICK",
            "target": "2",
            "target_probabilities": {"2": -0.5, "1": 1.0},
        },
    ],
)
def test_openai_compat_rejects_invalid_or_unsafe_responses(monkeypatch, payload):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("TEXT_MODEL_API_KEY", "sk-text")
    monkeypatch.setattr(model, "post_json", Mock(return_value=openai_reply(payload)))

    with pytest.raises(ValueError, match="Invalid OpenAI-compat"):
        model.choose(sample_page(), "Generate video", [])


def test_auto_runtime_fallback_from_typesafe_to_openai_compat(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")
    monkeypatch.setenv("TEXT_MODEL_API_KEY", "sk-text")
    monkeypatch.setenv("CHOICE_FALLBACK_ON_ERROR", "true")

    calls = []

    def fake_post(url, key, body):
        calls.append(url)
        if "typesafe.ai" in url:
            raise RuntimeError("Model provider returned HTTP 503; no action executed.")
        return openai_reply({"operation": "WAIT", "target": None, "confidence": 0.88})

    monkeypatch.setattr(model, "post_json", fake_post)
    d = model.choose(sample_page(), "Wait for render", [])
    assert d["backend"] == "openai_compat"
    assert d["fallback_from"] == "typesafe"
    assert d["choice"] == "wait"
    assert len(calls) == 2

    # When CHOICE_FALLBACK_ON_ERROR is disabled, RuntimeError propagates directly
    monkeypatch.setenv("CHOICE_FALLBACK_ON_ERROR", "false")
    with pytest.raises(RuntimeError, match="HTTP 503"):
        model.choose(sample_page(), "Wait for render", [])


# ---------------------------------------------------------------------------
# 2. Long async waits, budget controls & UPLOAD_FILE wiring
# ---------------------------------------------------------------------------


def make_mock_agent(
    *,
    page: dict | None = None,
    max_steps: int = 60,
    timeout_sec: float | None = None,
    wait_min_sec: float = 0.5,
    wait_max_sec: float = 3.0,
    wait_backoff_factor: float = 1.5,
    max_consecutive_waits: int = 40,
    upload_files=None,
    verifiers=None,
):
    p = page or sample_page()
    fake_browser = Mock()
    fake_browser.fresh.return_value = True
    fake_browser.observe.return_value = p
    fake_browser.act.return_value = {"executed": "ok"}
    fake_browser.telemetry_snapshot.return_value = {
        "console_events": [],
        "exceptions": [],
        "network_failures": [],
        "slow_requests": [],
        "websockets": [],
        "websocket_errors": [],
        "counts": {},
    }
    fake_browser.probe_media_readiness.return_value = {"images": [], "videos": [], "summary": {}}

    a = agent_mod.Agent.__new__(agent_mod.Agent)
    a.browser = fake_browser
    a.record_dir = None
    a.screenshots = False
    a.pending_text = None
    a.max_steps = max_steps
    a.max_decisions = max_steps * 2
    a.timeout_sec = timeout_sec
    a.choice_backend = None
    a.upload_files = upload_files
    a.wait_min_sec = wait_min_sec
    a.wait_max_sec = wait_max_sec
    a.wait_backoff_factor = wait_backoff_factor
    a.max_consecutive_waits = max_consecutive_waits
    a.verifiers = verifiers
    a.state = {
        "browser": fake_browser,
        "goal": "Generate video and verify playback",
        "page": p,
        "decision": None,
        "history": [],
        "status": "ready",
        "stop_reason": None,
        "plan": ["Generate video and verify playback"],
        "plan_index": 0,
        "decisions": [],
        "text_calls": [],
        "action_steps": 0,
        "wait_steps": 0,
        "consecutive_waits": 0,
        "max_steps": max_steps,
        "timeout_sec": timeout_sec,
        "verification": None,
        "elapsed_ms": 0,
        "started_at": time.perf_counter(),
        "record": False,
    }
    return a


def wait_decision():
    return {
        "choice": "wait",
        "operation": "WAIT",
        "target": None,
        "confidence": 0.9,
        "probabilities": {"wait": 0.9},
        "latency_ms": 5,
        "usage": {},
    }


def click_decision(choice_id="e3", target="2"):
    return {
        "choice": choice_id,
        "operation": "CLICK",
        "target": target,
        "confidence": 0.95,
        "probabilities": {choice_id: 0.95},
        "latency_ms": 5,
        "usage": {},
    }


def test_async_wait_backoff_does_not_burn_action_budget_and_resets_on_change():
    a = make_mock_agent(
        max_steps=3,
        wait_min_sec=0.5,
        wait_max_sec=3.0,
        wait_backoff_factor=2.0,
        max_consecutive_waits=10,
    )
    # 5 consecutive WAITs exceed max_steps=3, yet must NOT exhaust action_steps budget!
    observed_delays = []
    for _ in range(5):
        a.state["decision"] = wait_decision()
        a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
        observed_delays.append(a.browser.act.call_args.kwargs["wait_sec"])

    assert observed_delays == [0.5, 1.0, 2.0, 3.0, 3.0]
    assert a.state["wait_steps"] == 5
    assert a.state["action_steps"] == 0
    assert a.state["consecutive_waits"] == 5
    assert a.state["status"] == "ready"

    # Next WAIT observes a page change -> resets consecutive_waits back to 0
    next_page = sample_page(text="Generation 50%")
    a.browser.observe.return_value = next_page
    a.state["decision"] = wait_decision()
    a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
    assert a.state["consecutive_waits"] == 0
    assert a.state["history"][-1]["page_changed"] is True

    # Subsequent WAIT starts from wait_min_sec again
    a.state["decision"] = wait_decision()
    a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
    assert a.browser.act.call_args.kwargs["wait_sec"] == 0.5


def test_max_consecutive_waits_stops_hung_page():
    a = make_mock_agent(max_consecutive_waits=3, wait_min_sec=0.5, wait_max_sec=1.0)
    for _ in range(3):
        a.state["decision"] = wait_decision()
        a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
    assert a.state["status"] == "blocked"
    assert a.state["stop_reason"] == "wait_limit"


def test_timeout_sec_stops_cleanly_without_browser_mutation():
    a = make_mock_agent(timeout_sec=1.0)
    a.state["started_at"] = time.perf_counter() - 2.0  # already elapsed
    snap = a.command("tick")
    assert snap["status"] == "blocked"
    assert snap["stop_reason"] == "timeout"
    a.browser.act.assert_not_called()


def test_custom_max_steps_enforces_non_wait_action_budget():
    a = make_mock_agent(max_steps=2)
    for i in range(2):
        changed = sample_page(text=f"Step {i + 1}")
        a.browser.observe.return_value = changed
        a.state["decision"] = click_decision()
        a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})

    assert a.state["action_steps"] == 2
    a.state["decision"] = click_decision()
    with pytest.raises(ValueError, match="2-action demo budget"):
        a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
    assert a.state["status"] == "blocked"
    assert a.state["stop_reason"] == "step_budget"


def test_upload_file_wiring_in_agent_uses_configured_fixtures():
    a = make_mock_agent(upload_files={"reference": "fixtures/hero.png", "*": "fixtures/fallback.png"})
    a.browser.act.return_value = {"executed": "e5", "files": ["hero.png"]}
    a.state["decision"] = {
        "choice": "e5",
        "operation": "UPLOAD_FILE",
        "target": "4",
        "confidence": 0.96,
        "probabilities": {"e5": 0.96},
        "latency_ms": 8,
        "usage": {},
    }
    a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
    assert a.browser.act.call_args.kwargs["files"] == "fixtures/hero.png"
    assert a.state["history"][-1]["files"] == ["hero.png"]

    # Without configured fixtures or explicit body files, raises ValueError
    a_no_files = make_mock_agent(upload_files=None)
    a_no_files.state["decision"] = deepcopy(a.state["history"][-1])
    a_no_files.state["decision"] = {
        "choice": "e5",
        "operation": "UPLOAD_FILE",
        "target": "4",
        "confidence": 0.96,
        "probabilities": {"e5": 0.96},
        "latency_ms": 8,
        "usage": {},
    }
    with pytest.raises(ValueError, match="UPLOAD_FILE requires whitelisted fixture"):
        a_no_files.command("act", {"fingerprint": a_no_files.state["page"]["fingerprint"]})


def test_browser_act_respects_custom_wait_sec(monkeypatch):
    b = Browser.__new__(Browser)
    b.fresh = Mock(return_value=True)
    sleep_mock = Mock()
    op_mock = Mock(return_value={"executed": "wait"})
    monkeypatch.setattr("jev_ultrafast.browser.time.sleep", sleep_mock)
    monkeypatch.setattr("jev_ultrafast.browser.browser_operation", op_mock)

    b.act({"id": "wait", "kind": "wait"}, sample_page(), wait_sec=1.25)
    sleep_mock.assert_called_once_with(1.25)

    with pytest.raises(ValueError, match="wait_sec must be >= 0"):
        b.act({"id": "wait", "kind": "wait"}, sample_page(), wait_sec=-0.1)


def test_agent_run_auto_executes_verifiers_on_done(monkeypatch):
    rules = [{"type": "url_contains", "value": "/projects/p-123"}]
    a = make_mock_agent(verifiers=rules)
    monkeypatch.setattr(
        agent_mod,
        "choose",
        Mock(
            return_value={
                "choice": "DONE",
                "operation": "DONE",
                "target": None,
                "confidence": 0.99,
                "probabilities": {"DONE": 0.99},
                "latency_ms": 5,
                "usage": {},
            }
        ),
    )
    states = list(a.run())
    assert states[-1]["status"] == "done"
    assert a.state["verification"]["verdict"] == "PASS"
    assert a.state["verification"]["passed"] is True


# ---------------------------------------------------------------------------
# 3. Independent E2E Final-State Verifiers (all 6 categories, positive & negative)
# ---------------------------------------------------------------------------


def clean_telemetry() -> dict:
    return {
        "console_events": [{"level": "warning", "text": "minor warning", "url": "https://app.internal/app.js"}],
        "exceptions": [],
        "network_failures": [
            {"kind": "http_error", "method": "GET", "url": "https://app.internal/favicon.ico", "status": 404}
        ],
        "slow_requests": [],
        "websockets": [],
        "websocket_errors": [],
        "counts": {},
    }


def healthy_media() -> dict:
    return {
        "images": [
            {
                "src": "/assets/shot-1.png",
                "current_src": "https://app.internal/assets/shot-1.png",
                "alt": "Storyboard shot 1",
                "complete": True,
                "natural_width": 1280,
                "natural_height": 720,
                "visible": True,
                "ready": True,
            }
        ],
        "videos": [
            {
                "src": "/exports/final.mp4",
                "current_src": "https://app.internal/exports/final.mp4",
                "ready_state": 4,
                "duration": 12.5,
                "error": None,
                "visible": True,
                "ready": True,
            }
        ],
    }


def test_all_six_verifier_categories_pass():
    page = sample_page(
        url="https://app.internal/projects/proj-42/export",
        text="Export completed successfully\nFinal video ready",
    )
    rules = [
        {"type": "url_contains", "value": "/projects/proj-42"},
        {"type": "url_regex", "pattern": r"/projects/proj-\d+/export$"},
        {"type": "text_present", "values": ["Export completed", "Final video ready"]},
        {"type": "text_absent", "value": "Internal Server Error"},
        {"type": "element_visible", "role": "button", "label_contains": "Generate Video", "min_count": 1},
        {"type": "no_uncaught_js_errors"},
        {"type": "no_http_5xx"},
        {"type": "images_decoded", "min_ready": 1, "src_contains": "shot-1.png"},
        {"type": "video_playable", "min_ready": 1, "min_duration": 5.0},
    ]
    report = evaluate_verifiers(
        rules,
        page=page,
        telemetry=clean_telemetry(),
        media=healthy_media(),
        agent_status="done",
    )
    assert report["verdict"] == "PASS"
    assert report["passed"] is True
    assert report["summary"] == {"total": 9, "passed": 9, "failed": 0}


def test_verifiers_negative_cases_and_done_is_not_proof():
    page = sample_page(
        url="https://app.internal/projects/error",
        text="Generation failed: timeout",
    )
    bad_telemetry = {
        "console_events": [{"level": "error", "text": "Unhandled rejection", "url": "app.js"}],
        "exceptions": [
            {"text": "Uncaught TypeError", "description": "Cannot read properties of null", "url": "app.js"}
        ],
        "network_failures": [
            {"kind": "http_error", "method": "POST", "url": "https://app.internal/api/render", "status": 502},
            {
                "kind": "loading_failed",
                "method": "GET",
                "url": "https://app.internal/api/stream",
                "error_text": "net::ERR_CONNECTION_RESET",
                "canceled": False,
            },
        ],
    }
    bad_media = {
        "images": [
            {"src": "/broken.png", "complete": True, "natural_width": 0, "visible": True, "ready": False},
        ],
        "videos": [
            {"src": "/broken.mp4", "ready_state": 1, "duration": 0.0, "error": {"code": 4}, "visible": True},
        ],
    }
    rules = [
        {"type": "url_contains", "value": "/export"},
        {"type": "url_regex", "pattern": r"/projects/\d+"},
        {"type": "text_present", "value": "Export completed"},
        {"type": "text_absent", "value": "Generation failed"},
        {"type": "element_visible", "role": "button", "label_contains": "Download MP4"},
        {"type": "no_uncaught_js_errors", "include_console_errors": True},
        {"type": "no_http_5xx", "fail_on_loading_failed": True},
        {"type": "images_decoded", "min_ready": 1},
        {"type": "video_playable", "min_ready": 1},
    ]
    # Even when agent_status == "done", failed verifiers yield FAIL!
    report = evaluate_verifiers(
        rules,
        page=page,
        telemetry=bad_telemetry,
        media=bad_media,
        agent_status="done",
    )
    assert report["verdict"] == "FAIL"
    assert report["passed"] is False
    assert report["summary"] == {"total": 9, "passed": 0, "failed": 9}

    # When agent_status == "blocked" with failing rules -> BLOCKED
    blocked_report = evaluate_verifiers(
        rules[:2],
        page=page,
        telemetry=bad_telemetry,
        media=bad_media,
        agent_status="blocked",
    )
    assert blocked_report["verdict"] == "BLOCKED"
    assert blocked_report["passed"] is False

    # Empty rules with agent_status == "done" MUST NOT pass
    empty_report = evaluate_verifiers([], page=page, agent_status="done")
    assert empty_report["verdict"] == "FAIL"
    assert empty_report["passed"] is False


def test_verifiers_ignore_patterns_and_fail_closed_when_data_missing():
    telemetry = {
        "exceptions": [{"text": "ResizeObserver loop limit exceeded", "description": "", "url": "app.js"}],
        "console_events": [],
        "network_failures": [
            {"kind": "http_error", "method": "GET", "url": "https://analytics.internal/ping", "status": 503}
        ],
    }
    report = evaluate_verifiers(
        [
            {"type": "no_uncaught_js_errors", "ignore_patterns": ["ResizeObserver"]},
            {"type": "no_http_5xx", "ignore_url_patterns": [r"analytics\.internal"]},
        ],
        page=sample_page(),
        telemetry=telemetry,
        agent_status="done",
    )
    assert report["verdict"] == "PASS"

    # Missing telemetry / media fails closed
    missing_report = evaluate_verifiers(
        [
            {"type": "no_uncaught_js_errors"},
            {"type": "no_http_5xx"},
            {"type": "images_decoded"},
            {"type": "video_playable"},
        ],
        page=sample_page(),
        telemetry=None,
        media=None,
        agent_status="done",
    )
    assert missing_report["verdict"] == "FAIL"
    assert missing_report["summary"]["failed"] == 4


def test_verify_browser_probes_media_only_when_needed():
    browser = Mock()
    browser.observe.return_value = sample_page()
    browser.telemetry_snapshot.return_value = clean_telemetry()
    browser.probe_media_readiness.return_value = healthy_media()

    report_no_media = verify_browser(browser, [{"type": "url_contains", "value": "/projects/"}], agent_status="done")
    assert report_no_media["verdict"] == "PASS"
    browser.probe_media_readiness.assert_not_called()

    report_with_media = verify_browser(browser, [{"type": "video_playable", "min_ready": 1}], agent_status="done")
    assert report_with_media["verdict"] == "PASS"
    browser.probe_media_readiness.assert_called_once()


def test_verifier_rejects_unknown_type_and_bad_regex():
    with pytest.raises(ValueError, match="Unknown verifier type"):
        evaluate_verifiers([{"type": "css_eval"}], page=sample_page())

    with pytest.raises(ValueError, match="Invalid verifier regex"):
        evaluate_verifiers([{"type": "url_regex", "pattern": "[unclosed"}], page=sample_page())


# ---------------------------------------------------------------------------
# 4. Round 1 review regression tests
# ---------------------------------------------------------------------------


def test_agent_run_yields_verification_on_terminal_snapshot_and_empty_verifiers_fail_closed(monkeypatch):
    rules = [{"type": "url_contains", "value": "/projects/p-123"}]
    a = make_mock_agent(verifiers=rules)
    done_decision = {
        "choice": "DONE",
        "operation": "DONE",
        "target": None,
        "confidence": 0.99,
        "probabilities": {"DONE": 0.99},
        "latency_ms": 5,
        "usage": {},
    }
    monkeypatch.setattr(agent_mod, "choose", Mock(return_value=done_decision))
    states = list(a.run())
    assert states[-1]["status"] == "done"
    assert states[-1]["verification"] is not None
    assert states[-1]["verification"]["verdict"] == "PASS"

    # Explicit empty verifiers=[] must still run verify() and fail closed
    a_empty = make_mock_agent(verifiers=[])
    states_empty = list(a_empty.run())
    assert states_empty[-1]["status"] == "done"
    assert states_empty[-1]["verification"] is not None
    assert states_empty[-1]["verification"]["verdict"] == "FAIL"
    assert states_empty[-1]["verification"]["passed"] is False


def test_max_wait_steps_bounds_ticking_clock_wait_loop():
    a = make_mock_agent(max_consecutive_waits=50, wait_min_sec=0.1, wait_max_sec=0.1)
    a.max_wait_steps = 4
    for i in range(4):
        # Simulate a live clock changing the page on every single WAIT so consecutive_waits keeps resetting
        a.browser.observe.return_value = sample_page(text=f"Elapsed 00:0{i + 1}")
        a.state["decision"] = wait_decision()
        a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
    assert a.state["consecutive_waits"] == 0
    assert a.state["wait_steps"] == 4
    assert a.state["status"] == "blocked"
    assert a.state["stop_reason"] == "wait_limit"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout_sec": float("nan")},
        {"timeout_sec": float("inf")},
        {"wait_min_sec": float("nan")},
        {"wait_max_sec": float("inf")},
        {"wait_backoff_factor": float("nan")},
        {"max_steps": True},
        {"max_consecutive_waits": True},
        {"max_wait_steps": 0},
    ],
)
def test_agent_init_rejects_non_finite_and_bool_budgets_before_launching_browser(monkeypatch, kwargs):
    browser_ctor = Mock()
    monkeypatch.setattr(agent_mod, "Browser", browser_ctor)
    with pytest.raises(ValueError):
        agent_mod.Agent("https://app.internal", "Test goal", **kwargs)
    browser_ctor.assert_not_called()


def test_agent_init_and_verify_browser_validate_verifiers_fail_fast(monkeypatch):
    browser_ctor = Mock()
    monkeypatch.setattr(agent_mod, "Browser", browser_ctor)
    with pytest.raises(ValueError, match="Unknown verifier type"):
        agent_mod.Agent("https://app.internal", "Test goal", verifiers=[{"type": "css_eval"}])
    browser_ctor.assert_not_called()

    fake_browser = Mock()
    with pytest.raises(ValueError, match="Invalid verifier regex"):
        verify_browser(fake_browser, [{"type": "url_regex", "pattern": "[bad"}])
    fake_browser.observe.assert_not_called()


@pytest.mark.parametrize("bad_wait", [float("nan"), float("inf"), True])
def test_browser_act_rejects_non_finite_and_bool_wait_sec(monkeypatch, bad_wait):
    b = Browser.__new__(Browser)
    b.fresh = Mock(return_value=True)
    sleep_mock = Mock()
    monkeypatch.setattr("jev_ultrafast.browser.time.sleep", sleep_mock)
    with pytest.raises(ValueError, match="wait_sec must be >= 0 and finite"):
        b.act({"id": "wait", "kind": "wait"}, sample_page(), wait_sec=bad_wait)
    sleep_mock.assert_not_called()


def test_normalize_probabilities_rejects_sum_overflow():
    with pytest.raises(ValueError, match="finite and positive"):
        model.normalize_probabilities({"CLICK": 1e308, "WAIT": 1e308}, "CLICK", ["CLICK", "WAIT"])


def test_verifiers_reject_bool_media_fields_and_upload_ignores_empty_key():
    bad_media = {
        "images": [{"src": "/a.png", "complete": True, "natural_width": True, "visible": True}],
        "videos": [{"src": "/a.mp4", "ready_state": "invalid", "duration": 10.0, "error": None, "visible": True}],
    }
    report = evaluate_verifiers(
        [{"type": "images_decoded", "min_ready": 1}, {"type": "video_playable", "min_ready": 1}],
        page=sample_page(),
        media=bad_media,
        agent_status="done",
    )
    assert report["verdict"] == "FAIL"
    assert report["summary"]["failed"] == 2

    a = make_mock_agent(upload_files={"": "fixtures/wrong.png", "DEFAULT": "fixtures/default.png"})
    resolved = a._resolve_upload_files({"label": "Reference Image"})
    assert resolved == "fixtures/default.png"


# ---------------------------------------------------------------------------
# 5. Round 2 review regression tests
# ---------------------------------------------------------------------------


def test_blank_choice_model_reasoning_falls_back_to_text_model_reasoning(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("TEXT_MODEL_API_KEY", "sk-text")
    monkeypatch.setenv("TEXT_MODEL_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("TEXT_MODEL", "inception/mercury-2.5")
    monkeypatch.setenv("TEXT_MODEL_REASONING", "none")
    # Mirrors .env.example where CHOICE_MODEL_REASONING= is present as an empty string
    monkeypatch.setenv("CHOICE_MODEL_REASONING", "")

    captured = []

    def fake_post(url, key, body):
        captured.append(body)
        return openai_reply({"operation": "WAIT", "target": None, "confidence": 0.9})

    monkeypatch.setattr(model, "post_json", fake_post)
    d = model.choose(sample_page(), "Wait for video", [])
    assert d["operation"] == "WAIT"
    assert captured[0]["reasoning"] == {"enabled": False}


def test_agent_init_validates_choice_backend_before_launching_browser(monkeypatch):
    browser_ctor = Mock()
    monkeypatch.setattr(agent_mod, "Browser", browser_ctor)
    with pytest.raises(ValueError, match="Invalid choice_backend"):
        agent_mod.Agent("https://app.internal", "Test goal", choice_backend="openai")
    browser_ctor.assert_not_called()


def test_max_wait_steps_and_decision_budget_enforce_terminal_stop_state():
    # Pre-wait guard stops cleanly even if a previous post-wait observe() raised StalePage
    a = make_mock_agent(max_consecutive_waits=50, wait_min_sec=0.1, wait_max_sec=0.1)
    a.max_wait_steps = 2
    a.state["wait_steps"] = 2
    a.state["decision"] = wait_decision()
    snap = a.command("act", {"fingerprint": a.state["page"]["fingerprint"]})
    assert snap["status"] == "blocked"
    assert snap["stop_reason"] == "wait_limit"
    a.browser.act.assert_not_called()

    # Decision budget in predict sets blocked + decision_budget before raising
    a2 = make_mock_agent(max_steps=1)
    a2.max_decisions = 1
    a2.state["decisions"] = [click_decision()]
    with pytest.raises(ValueError, match="model-call budget"):
        a2.command("predict", {})
    assert a2.state["status"] == "blocked"
    assert a2.state["stop_reason"] == "decision_budget"


def test_video_min_duration_inclusive_and_element_visible_ignores_none_fields():
    media = {
        "images": [],
        "videos": [
            {"src": "/clip.mp4", "ready_state": 3, "duration": 5.0, "error": None, "visible": True},
        ],
    }
    report = evaluate_verifiers(
        [{"type": "video_playable", "min_ready": 1, "min_duration": 5.0}],
        page=sample_page(),
        media=media,
        agent_status="done",
    )
    assert report["verdict"] == "PASS"

    page_with_none = sample_page()
    page_with_none["elements"] = [{"index": "1", "role": "button", "label": "Submit", "value": None}]
    report_el = evaluate_verifiers(
        [{"type": "element_visible", "value_contains": "none"}],
        page=page_with_none,
        agent_status="done",
    )
    assert report_el["verdict"] == "FAIL"
    assert report_el["results"][0]["evidence"]["matched_count"] == 0
