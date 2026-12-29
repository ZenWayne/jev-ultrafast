"""Dual-mode choice engine (TypeSafe SystemOne + OpenAI-compatible fallback) and text helper."""

import json
import math
import os
import time

import httpx

from .questions import CHOICE_SYSTEM_PROMPT, NEXT_ACTION, TARGET, TEXT_VALUE

CLIENT = httpx.Client(http2=True, timeout=25)

CHOICE_BACKENDS = ("auto", "typesafe", "openai_compat")
_FORBIDDEN_CHOICE_KEYS = frozenset(
    {"selector", "xpath", "css", "script", "code", "javascript", "js", "eval", "command"}
)
_ALLOWED_CHOICE_KEYS = frozenset(
    {"operation", "target", "confidence", "operation_probabilities", "target_probabilities", "reason"}
)


def _is_valid_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _reasoning_payload(base, reasoning_env):
    reasoning = {"thinking": {"type": "disabled"}} if "api.deepseek.com/" in base else {"reasoning": {"effort": "low"}}
    if (reasoning_env or "").strip().lower() == "none":
        reasoning = {"reasoning": {"enabled": False}}
    return reasoning


def resolve_choice_backend(backend=None):
    """Resolve active choice backend: 'typesafe' or 'openai_compat'."""
    raw = backend if backend is not None else os.environ.get("CHOICE_BACKEND", "auto")
    cleaned = str(raw).strip().lower() or "auto"
    if cleaned not in CHOICE_BACKENDS:
        raise ValueError(
            f"Invalid CHOICE_BACKEND {raw!r}; expected one of {', '.join(CHOICE_BACKENDS)}"
        )

    has_typesafe = bool(os.environ.get("TYPESAFE_API_KEY", "").strip())
    has_openai_compat = bool(
        os.environ.get("CHOICE_MODEL_API_KEY", "").strip()
        or os.environ.get("TEXT_MODEL_API_KEY", "").strip()
    )

    if cleaned == "typesafe":
        if not has_typesafe:
            raise ValueError("TYPESAFE_API_KEY is required when CHOICE_BACKEND='typesafe'.")
        return "typesafe"
    if cleaned == "openai_compat":
        if not has_openai_compat:
            raise ValueError(
                "CHOICE_MODEL_API_KEY or TEXT_MODEL_API_KEY is required when CHOICE_BACKEND='openai_compat'."
            )
        return "openai_compat"

    if has_typesafe:
        return "typesafe"
    if has_openai_compat:
        return "openai_compat"
    raise ValueError(
        "Configure TYPESAFE_API_KEY, or CHOICE_MODEL_API_KEY / TEXT_MODEL_API_KEY for openai_compat."
    )


def post_json(url, key, body):
    for attempt in range(3):
        try:
            response = CLIENT.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
        except httpx.HTTPError:
            raise RuntimeError("Model connection failed; no action executed.") from None
        if response.status_code in {429, 529, 503} and attempt < 2:
            time.sleep(0.5 * 2**attempt)
            continue
        if response.is_error:
            raise RuntimeError(f"Model provider returned HTTP {response.status_code}; no action executed.")
        return response.json()
    raise RuntimeError("Model unavailable")


def validate_choice(answer, ids, *, provider="TypeSafe"):
    try:
        probabilities = answer["probabilities"]
        numbers = [*probabilities.values(), answer["confidence"]]
        valid = (
            answer["choice"] in ids
            and set(probabilities) == set(ids)
            and all(_is_valid_number(n) and 0 <= n <= 1 for n in numbers)
            and abs(sum(probabilities.values()) - 1) < 0.02
            and probabilities[answer["choice"]] >= max(probabilities.values()) - 1e-6
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError(f"Invalid {provider} response; no action executed.")
    return answer


def normalize_probabilities(raw_probs, chosen, ids, *, confidence=None):
    """Validate and normalize a probability distribution over observed choice IDs."""
    id_list = list(ids)
    if not id_list or chosen not in id_list:
        raise ValueError("Invalid OpenAI-compat response: unknown choice; no action executed.")

    if raw_probs is not None:
        if not isinstance(raw_probs, dict) or not raw_probs:
            raise ValueError("Invalid OpenAI-compat response: probabilities must be a non-empty object.")
        if any(not isinstance(k, str) or k not in id_list for k in raw_probs):
            raise ValueError("Invalid OpenAI-compat response: unknown key in probabilities.")
        if any(not _is_valid_number(v) or v < 0 for v in raw_probs.values()):
            raise ValueError("Invalid OpenAI-compat response: probabilities must be finite non-negative numbers.")
        total = sum(float(v) for v in raw_probs.values())
        if not math.isfinite(total) or total <= 0:
            raise ValueError("Invalid OpenAI-compat response: probabilities sum must be finite and positive.")
        probs = {k: float(raw_probs.get(k, 0.0)) / total for k in id_list}
        if probs[chosen] < max(probs.values()) - 1e-6:
            raise ValueError("Invalid OpenAI-compat response: chosen option does not have highest probability.")
        return probs

    if confidence is None:
        conf = 0.85
    else:
        if not _is_valid_number(confidence) or not (0 <= confidence <= 1):
            raise ValueError("Invalid OpenAI-compat response: confidence must be in [0, 1].")
        conf = float(confidence)

    if len(id_list) == 1:
        return {chosen: 1.0}

    p_chosen = max(conf, 1.0 / len(id_list))
    p_other = (1.0 - p_chosen) / (len(id_list) - 1)
    return {k: (p_chosen if k == chosen else p_other) for k in id_list}


def action_space(actions):
    """One index per observed element; each operation has its own valid target choices."""
    elements, indices, targets, controls = [], {}, {}, {}
    operations = {"click": "CLICK", "fill": "TYPE_TEXT", "select": "SELECT", "upload": "UPLOAD_FILE"}
    for action in actions:
        kind = action["kind"]
        if kind not in operations:
            controls[action["id"].upper()] = action
            continue
        node = action["node"]
        if node not in indices:
            index = str(len(elements) + 1)
            indices[node] = index
            element = {k: action[k] for k in ("role", "value", "checked", "selected", "expanded") if k in action}
            element.update(index=index, label=action["label"].split(" → ")[0], operations=[])
            if kind == "select":
                element["value"] = action.get("current_value", "")
                element["options"] = []
            elements.append(element)
        index = indices[node]
        operation = operations[kind]
        group = targets.setdefault(operation, {})
        element = elements[int(index) - 1]
        if operation not in element["operations"]:
            element["operations"].append(operation)
        target = index
        if kind == "select":
            target = f"{index}:{len(element['options']) + 1}"
            element["options"].append({"index": target, "label": action["label"], "value": action["value"]})
        group[target] = action
    return elements, targets, controls


def _build_operation_spec(targets, controls):
    labels = {
        "CLICK": "Click an element, button, menu option, autocomplete suggestion, or calendar day.",
        "TYPE_TEXT": "Enter or replace text in an editable field. A small LLM will supply the value from the goal.",
        "SELECT": "Select an observed dropdown value.",
        "UPLOAD_FILE": "Attach a whitelisted test fixture file to a file input.",
    }
    operations = {key: labels[key] for key in targets}
    operations.update({key: value["label"] for key, value in controls.items()})
    operations.update(DONE="Every requirement is visibly satisfied.", BLOCKED="No supported operation can progress.")
    target_criteria = {
        operation: {
            index: {
                "element": f"[{index}] {a['label']}",
                "current_value": a.get("current_value", a.get("value", "")),
                **{k: a[k] for k in ("role", "checked", "selected", "expanded", "accept", "multiple") if k in a},
            }
            for index, a in candidates.items()
        }
        for operation, candidates in targets.items()
    }
    return operations, target_criteria


def _recent_actions_payload(history):
    items = []
    for h in history[-10:]:
        entry = {k: h.get(k) for k in ("action", "kind", "text", "page_changed")}
        if h.get("files"):
            entry["files"] = h["files"]
        items.append(entry)
    return items


def _choose_typesafe(
    state,
    goal,
    history,
    elements,
    targets,
    controls,
    operations,
    target_criteria,
    *,
    available_fixtures=None,
):
    questions = {
        "operation": {"type": "choice", "criteria": operations, "instructions": {"goal": goal, "rules": NEXT_ACTION}}
    }
    for operation, criteria in target_criteria.items():
        questions[operation.lower() + "_target"] = {
            "type": "choice",
            "criteria": criteria,
            "instructions": {"goal": goal, "operation": operation, "rules": [NEXT_ACTION, TARGET]},
        }
    state_payload = {
        "page": {k: state[k] for k in ("url", "title", "text")},
        "elements": elements,
        "recent_actions": _recent_actions_payload(history),
    }
    if available_fixtures:
        state_payload["available_fixtures"] = list(available_fixtures)
    body = {
        "model": os.environ.get("TYPESAFE_MODEL", "").strip() or "jev-latest",
        "state": state_payload,
        "questions": questions,
    }
    started = time.perf_counter()
    result = post_json("https://api.typesafe.ai/v1/systemone", os.environ["TYPESAFE_API_KEY"], body)
    operation_answer = validate_choice(result["answers"].get("operation", {}), operations, provider="TypeSafe")
    operation = operation_answer["choice"]
    target = None
    target_answer = None
    probabilities = {}
    if operation in targets:
        # Unused target heads cannot cause an action. Validate the head selected by the operation.
        target_answer = validate_choice(
            result["answers"].get(operation.lower() + "_target", {}),
            targets[operation],
            provider="TypeSafe",
        )
        target = target_answer["choice"]
        choice = targets[operation][target]["id"]
        probabilities = {a["id"]: target_answer["probabilities"][index] for index, a in targets[operation].items()}
    else:
        choice = controls[operation]["id"] if operation in controls else operation
        probabilities[choice] = operation_answer["probabilities"][operation]
    return {
        "choice": choice,
        "operation": operation,
        "target": target,
        "confidence": operation_answer["confidence"],
        "probabilities": probabilities,
        "operation_probabilities": operation_answer["probabilities"],
        "target_probabilities": target_answer["probabilities"] if target_answer else {},
        "target_confidence": target_answer["confidence"] if target_answer else None,
        "raw_answers": result["answers"],
        "model": result["model"],
        "backend": "typesafe",
        "usage": result.get("usage", {}),
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "request": body,
    }


def _choose_openai_compat(
    state,
    goal,
    history,
    elements,
    targets,
    controls,
    operations,
    target_criteria,
    *,
    available_fixtures=None,
):
    key = (
        os.environ.get("CHOICE_MODEL_API_KEY", "").strip()
        or os.environ.get("TEXT_MODEL_API_KEY", "").strip()
    )
    if not key:
        raise ValueError(
            "CHOICE_MODEL_API_KEY or TEXT_MODEL_API_KEY is required when CHOICE_BACKEND='openai_compat'."
        )
    base = (
        os.environ.get("CHOICE_MODEL_BASE_URL", "").strip()
        or os.environ.get("TEXT_MODEL_BASE_URL", "").strip()
        or "https://api.deepseek.com/v1"
    ).rstrip("/")
    model_name = (
        os.environ.get("CHOICE_MODEL", "").strip()
        or os.environ.get("TEXT_MODEL", "").strip()
        or "deepseek-chat"
    )
    reasoning_env = (
        os.environ.get("CHOICE_MODEL_REASONING", "").strip()
        or os.environ.get("TEXT_MODEL_REASONING", "").strip()
    )
    reasoning = _reasoning_payload(base, reasoning_env)

    user_payload = {
        "goal": goal,
        "rules": {"next_action": NEXT_ACTION, "target": TARGET},
        "page": {
            "url": state["url"],
            "title": state["title"],
            "text": state["text"][:6000],
        },
        "elements": elements,
        "operations": operations,
        "targets": target_criteria,
        "recent_actions": _recent_actions_payload(history),
    }
    if available_fixtures:
        user_payload["available_fixtures"] = list(available_fixtures)

    body = {
        "model": model_name,
        "max_tokens": 512,
        "response_format": {"type": "json_object"},
        **reasoning,
        "messages": [
            {"role": "system", "content": CHOICE_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload)},
        ],
    }

    started = time.perf_counter()
    result = post_json(base + "/chat/completions", key, body)
    try:
        raw_content = result["choices"][0]["message"]["content"]
        output = json.loads(raw_content)
    except (KeyError, IndexError, TypeError, ValueError):
        raise ValueError("Invalid OpenAI-compat response: unreadable JSON; no action executed.") from None

    if not isinstance(output, dict):
        raise ValueError("Invalid OpenAI-compat response: expected JSON object; no action executed.")

    forbidden = _FORBIDDEN_CHOICE_KEYS.intersection(output)
    if forbidden:
        raise ValueError(
            f"Invalid OpenAI-compat response: forbidden selector/code field(s) {sorted(forbidden)}; no action executed."
        )
    unknown_keys = set(output) - _ALLOWED_CHOICE_KEYS
    if unknown_keys:
        raise ValueError(
            f"Invalid OpenAI-compat response: unexpected field(s) {sorted(unknown_keys)}; no action executed."
        )

    operation = output.get("operation")
    if not isinstance(operation, str) or operation not in operations:
        raise ValueError("Invalid OpenAI-compat response: unknown operation; no action executed.")

    confidence = output.get("confidence")
    if confidence is not None and (not _is_valid_number(confidence) or not (0 <= confidence <= 1)):
        raise ValueError("Invalid OpenAI-compat response: confidence must be in [0, 1]; no action executed.")

    target = None
    if operation in targets:
        raw_target = output.get("target")
        if isinstance(raw_target, str):
            target = raw_target
        elif type(raw_target) is int:
            target = str(raw_target)
        else:
            raise ValueError("Invalid OpenAI-compat response: missing or invalid target; no action executed.")
        if target not in targets[operation]:
            raise ValueError(
                f"Invalid OpenAI-compat response: target {target!r} is not an observed candidate "
                f"for {operation}; no action executed."
            )
    else:
        raw_target = output.get("target")
        if raw_target not in (None, ""):
            raise ValueError(
                f"Invalid OpenAI-compat response: control operation {operation} must not specify "
                "a target; no action executed."
            )

    op_probs = normalize_probabilities(
        output.get("operation_probabilities"),
        operation,
        operations,
        confidence=confidence,
    )
    op_conf = float(confidence) if confidence is not None else op_probs[operation]
    operation_answer = validate_choice(
        {"choice": operation, "confidence": op_conf, "probabilities": op_probs},
        operations,
        provider="OpenAI-compat",
    )

    target_answer = None
    probabilities = {}
    if operation in targets:
        t_probs = normalize_probabilities(
            output.get("target_probabilities"),
            target,
            targets[operation],
            confidence=confidence,
        )
        t_conf = float(confidence) if confidence is not None else t_probs[target]
        target_answer = validate_choice(
            {"choice": target, "confidence": t_conf, "probabilities": t_probs},
            targets[operation],
            provider="OpenAI-compat",
        )
        choice = targets[operation][target]["id"]
        probabilities = {a["id"]: target_answer["probabilities"][index] for index, a in targets[operation].items()}
    else:
        choice = controls[operation]["id"] if operation in controls else operation
        probabilities[choice] = operation_answer["probabilities"][operation]

    return {
        "choice": choice,
        "operation": operation,
        "target": target,
        "confidence": operation_answer["confidence"],
        "probabilities": probabilities,
        "operation_probabilities": operation_answer["probabilities"],
        "target_probabilities": target_answer["probabilities"] if target_answer else {},
        "target_confidence": target_answer["confidence"] if target_answer else None,
        "raw_answers": output,
        "model": result.get("model", model_name),
        "backend": "openai_compat",
        "usage": result.get("usage", {}),
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "request": body,
    }


def choose(state, goal, history, *, backend=None, available_fixtures=None):
    elements, targets, controls = action_space(state["actions"])
    operations, target_criteria = _build_operation_spec(targets, controls)
    resolved_backend = resolve_choice_backend(backend)
    if resolved_backend == "typesafe":
        try:
            return _choose_typesafe(
                state,
                goal,
                history,
                elements,
                targets,
                controls,
                operations,
                target_criteria,
                available_fixtures=available_fixtures,
            )
        except RuntimeError:
            raw_mode = (backend if backend is not None else os.environ.get("CHOICE_BACKEND", "auto")).strip().lower()
            allow_fallback = os.environ.get("CHOICE_FALLBACK_ON_ERROR", "").strip().lower() in {"1", "true", "yes"}
            has_openai = bool(
                os.environ.get("CHOICE_MODEL_API_KEY", "").strip()
                or os.environ.get("TEXT_MODEL_API_KEY", "").strip()
            )
            if (raw_mode in {"", "auto"}) and allow_fallback and has_openai:
                decision = _choose_openai_compat(
                    state,
                    goal,
                    history,
                    elements,
                    targets,
                    controls,
                    operations,
                    target_criteria,
                    available_fixtures=available_fixtures,
                )
                decision["fallback_from"] = "typesafe"
                return decision
            raise
    return _choose_openai_compat(
        state,
        goal,
        history,
        elements,
        targets,
        controls,
        operations,
        target_criteria,
        available_fixtures=available_fixtures,
    )


def field_context(goal, action, page, history):
    return {
        "goal": goal,
        "field": {k: action.get(k) for k in ("label", "role", "value")},
        "page": {"title": page["title"], "text": page["text"][:6000]},
        "recent_actions": [{k: h.get(k) for k in ("action", "text")} for h in history[-6:]],
    }


def field_text(context):
    key = os.environ.get("TEXT_MODEL_API_KEY")
    if not key:
        raise ValueError("TYPE_TEXT needs TEXT_MODEL_API_KEY; no text is hardcoded or guessed by the executor.")
    base = (os.environ.get("TEXT_MODEL_BASE_URL", "").strip() or "https://api.deepseek.com/v1").rstrip("/")
    model = os.environ.get("TEXT_MODEL", "").strip() or "deepseek-chat"
    reasoning = _reasoning_payload(base, os.environ.get("TEXT_MODEL_REASONING", "").strip())
    started = time.perf_counter()
    result = post_json(
        base + "/chat/completions",
        key,
        {
            "model": model,
            "max_tokens": 1024,
            "response_format": {"type": "json_object"},
            **reasoning,
            "messages": [
                {"role": "system", "content": TEXT_VALUE},
                {
                    "role": "user",
                    "content": json.dumps(context),
                },
            ],
        },
    )
    try:
        output = json.loads(result["choices"][0]["message"]["content"])
        value = output["text"]
        if set(output) != {"text"} or not isinstance(value, str) or not value.strip() or len(value) > 2000:
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise ValueError("Text helper returned no valid field value; nothing typed.") from None
    return value, {
        "model": model,
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "usage": result.get("usage", {}),
    }
