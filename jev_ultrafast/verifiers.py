"""Independent read-only E2E final-state verifiers. A DONE choice is not proof of success."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

from .model import action_space

MEDIA_VERIFIER_TYPES = frozenset({"images_decoded", "video_playable"})
SUPPORTED_VERIFIER_TYPES = frozenset(
    {
        "url_contains",
        "url_regex",
        "text_present",
        "text_absent",
        "element_visible",
        "no_uncaught_js_errors",
        "no_http_5xx",
        "images_decoded",
        "video_playable",
    }
)


def _compile_regex(pattern: Any, *, ignore_case: bool = False, field: str = "pattern") -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern:
        raise ValueError(f"Verifier {field!r} must be a non-empty regex string")
    flags = re.IGNORECASE if ignore_case else 0
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"Invalid verifier regex {pattern!r}: {exc}") from None


def _compile_patterns(patterns: Any, *, field: str) -> list[re.Pattern[str]]:
    if patterns is None:
        return []
    if not isinstance(patterns, Sequence) or isinstance(patterns, (str, bytes, bytearray)):
        raise ValueError(f"Verifier {field!r} must be a list of regex strings")
    return [_compile_regex(item, field=field) for item in patterns]


def _extract_values(rule: dict[str, Any]) -> list[str]:
    if "values" in rule and rule["values"] is not None:
        raw = rule["values"]
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)) or not raw:
            raise ValueError("Verifier 'values' must be a non-empty list of strings")
        if any(not isinstance(v, str) or not v for v in raw):
            raise ValueError("Verifier 'values' entries must be non-empty strings")
        return list(raw)
    value = rule.get("value")
    if not isinstance(value, str) or not value:
        raise ValueError("Verifier requires a non-empty string 'value' or 'values'")
    return [value]


def _require_int(value: Any, *, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"Verifier {name!r} must be an integer >= {minimum}")
    return value


def _finite_number(value: Any) -> float | None:
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    return None


def validate_verifier_rules(rules: Sequence[dict[str, Any]]) -> None:
    """Validate declarative verifier rules fail-fast before running browser/agent operations."""
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes, bytearray)):
        raise ValueError("rules must be a sequence of verifier rule objects")
    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise ValueError(f"Verifier rule at index {idx} must be a dict")
        rule_type = rule.get("type")
        if rule_type not in SUPPORTED_VERIFIER_TYPES:
            raise ValueError(
                f"Unknown verifier type {rule_type!r} at index {idx}; supported: {sorted(SUPPORTED_VERIFIER_TYPES)}"
            )
        if rule_type == "url_contains":
            needle = rule.get("value")
            if not isinstance(needle, str) or not needle:
                raise ValueError("url_contains requires a non-empty string 'value'")
        elif rule_type == "url_regex":
            _compile_regex(rule.get("pattern"), ignore_case=bool(rule.get("ignore_case", False)))
        elif rule_type == "text_present":
            _extract_values(rule)
            if str(rule.get("match", "all")).lower() not in {"all", "any"}:
                raise ValueError("text_present 'match' must be 'all' or 'any'")
        elif rule_type == "text_absent":
            _extract_values(rule)
        elif rule_type == "element_visible":
            role = rule.get("role")
            label_contains = rule.get("label_contains")
            label_regex = rule.get("label_regex")
            value_contains = rule.get("value_contains")
            if not any(v is not None for v in (role, label_contains, label_regex, value_contains)):
                raise ValueError(
                    "element_visible requires at least one of 'role', 'label_contains', "
                    "'label_regex', or 'value_contains'"
                )
            if role is not None and (not isinstance(role, str) or not role.strip()):
                raise ValueError("element_visible 'role' must be a non-empty string")
            if label_contains is not None and (not isinstance(label_contains, str) or not label_contains):
                raise ValueError("element_visible 'label_contains' must be a non-empty string")
            if value_contains is not None and (not isinstance(value_contains, str) or not value_contains):
                raise ValueError("element_visible 'value_contains' must be a non-empty string")
            if label_regex is not None:
                _compile_regex(label_regex, ignore_case=bool(rule.get("ignore_case", True)), field="label_regex")
            _require_int(rule.get("min_count", 1), name="min_count", minimum=1)
        elif rule_type == "no_uncaught_js_errors":
            _compile_patterns(rule.get("ignore_patterns"), field="ignore_patterns")
        elif rule_type == "no_http_5xx":
            _compile_patterns(rule.get("ignore_url_patterns"), field="ignore_url_patterns")
        elif rule_type == "images_decoded":
            _require_int(rule.get("min_ready", 1), name="min_ready", minimum=0)
            src_contains = rule.get("src_contains")
            alt_contains = rule.get("alt_contains")
            if src_contains is not None and (not isinstance(src_contains, str) or not src_contains):
                raise ValueError("images_decoded 'src_contains' must be a non-empty string")
            if alt_contains is not None and (not isinstance(alt_contains, str) or not alt_contains):
                raise ValueError("images_decoded 'alt_contains' must be a non-empty string")
        elif rule_type == "video_playable":
            _require_int(rule.get("min_ready", 1), name="min_ready", minimum=0)
            min_duration = rule.get("min_duration", 0.0)
            if _finite_number(min_duration) is None or float(min_duration) < 0:
                raise ValueError("video_playable 'min_duration' must be a finite number >= 0")
            src_contains = rule.get("src_contains")
            if src_contains is not None and (not isinstance(src_contains, str) or not src_contains):
                raise ValueError("video_playable 'src_contains' must be a non-empty string")


def _verify_url_contains(rule: dict[str, Any], page: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    needle = rule.get("value")
    if not isinstance(needle, str) or not needle:
        raise ValueError("url_contains requires a non-empty string 'value'")
    case_sensitive = bool(rule.get("case_sensitive", True))
    url = str(page.get("url", ""))
    passed = (needle in url) if case_sensitive else (needle.lower() in url.lower())
    message = f"URL contains {needle!r}" if passed else f"URL {url!r} does not contain {needle!r}"
    return passed, message, {"url": url, "expected": needle, "case_sensitive": case_sensitive}


def _verify_url_regex(rule: dict[str, Any], page: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    regex = _compile_regex(rule.get("pattern"), ignore_case=bool(rule.get("ignore_case", False)))
    url = str(page.get("url", ""))
    match = regex.search(url)
    passed = match is not None
    message = f"URL matches /{regex.pattern}/" if passed else f"URL {url!r} does not match /{regex.pattern}/"
    return passed, message, {"url": url, "pattern": regex.pattern, "match": match.group(0) if match else None}


def _verify_text_present(rule: dict[str, Any], page: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    values = _extract_values(rule)
    match_mode = str(rule.get("match", "all")).lower()
    if match_mode not in {"all", "any"}:
        raise ValueError("text_present 'match' must be 'all' or 'any'")
    case_sensitive = bool(rule.get("case_sensitive", False))
    include_title = bool(rule.get("include_title", True))

    haystack = str(page.get("text", ""))
    if include_title and page.get("title"):
        haystack = f"{page['title']}\n{haystack}"
    target_text = haystack if case_sensitive else haystack.lower()

    matched = [v for v in values if (v if case_sensitive else v.lower()) in target_text]
    missing = [v for v in values if v not in matched]
    passed = (len(missing) == 0) if match_mode == "all" else (len(matched) > 0)
    message = (
        f"Found required text: {matched}"
        if passed
        else f"Missing required text ({match_mode}): {missing}"
    )
    return passed, message, {"matched": matched, "missing": missing, "match": match_mode}


def _verify_text_absent(rule: dict[str, Any], page: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    values = _extract_values(rule)
    case_sensitive = bool(rule.get("case_sensitive", False))
    include_title = bool(rule.get("include_title", True))

    haystack = str(page.get("text", ""))
    if include_title and page.get("title"):
        haystack = f"{page['title']}\n{haystack}"
    target_text = haystack if case_sensitive else haystack.lower()

    found = [v for v in values if (v if case_sensitive else v.lower()) in target_text]
    passed = len(found) == 0
    message = "No forbidden text present" if passed else f"Unexpected forbidden text found: {found}"
    return passed, message, {"found": found, "checked": values}


def _verify_element_visible(rule: dict[str, Any], page: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    role = rule.get("role")
    label_contains = rule.get("label_contains")
    label_regex = rule.get("label_regex")
    value_contains = rule.get("value_contains")
    if not any(v is not None for v in (role, label_contains, label_regex, value_contains)):
        raise ValueError(
            "element_visible requires at least one of 'role', 'label_contains', 'label_regex', or 'value_contains'"
        )
    if role is not None and (not isinstance(role, str) or not role.strip()):
        raise ValueError("element_visible 'role' must be a non-empty string")
    if label_contains is not None and (not isinstance(label_contains, str) or not label_contains):
        raise ValueError("element_visible 'label_contains' must be a non-empty string")
    if value_contains is not None and (not isinstance(value_contains, str) or not value_contains):
        raise ValueError("element_visible 'value_contains' must be a non-empty string")
    compiled_label = (
        _compile_regex(label_regex, ignore_case=bool(rule.get("ignore_case", True)), field="label_regex")
        if label_regex is not None
        else None
    )
    min_count = _require_int(rule.get("min_count", 1), name="min_count", minimum=1)

    elements = page.get("elements")
    if elements is None:
        elements = action_space(page.get("actions") or [])[0]

    matches = []
    for el in elements:
        el_role = "" if el.get("role") is None else str(el.get("role"))
        el_label = "" if el.get("label") is None else str(el.get("label"))
        el_value = "" if el.get("value") is None else str(el.get("value"))
        if role is not None and el_role.lower() != role.strip().lower():
            continue
        if label_contains is not None and label_contains.lower() not in el_label.lower():
            continue
        if compiled_label is not None and not compiled_label.search(el_label):
            continue
        if value_contains is not None and value_contains.lower() not in el_value.lower():
            continue
        matches.append({"index": el.get("index"), "role": el_role, "label": el_label, "value": el_value})

    passed = len(matches) >= min_count
    message = (
        f"Found {len(matches)} matching visible element(s) (min {min_count})"
        if passed
        else f"Expected at least {min_count} matching visible element(s), found {len(matches)}"
    )
    return passed, message, {"matched_count": len(matches), "min_count": min_count, "matches": matches[:10]}


def _verify_no_uncaught_js_errors(
    rule: dict[str, Any],
    telemetry: dict[str, Any] | None,
) -> tuple[bool, str, dict[str, Any]]:
    include_console = bool(rule.get("include_console_errors", False))
    ignore_patterns = _compile_patterns(rule.get("ignore_patterns"), field="ignore_patterns")
    if telemetry is None:
        return False, "Telemetry data unavailable for no_uncaught_js_errors", {"error_count": None, "errors": []}

    offenders: list[dict[str, Any]] = []
    for exc in telemetry.get("exceptions") or []:
        haystack = f"{exc.get('text', '')} {exc.get('description', '')} {exc.get('url', '')}"
        if any(p.search(haystack) for p in ignore_patterns):
            continue
        offenders.append(
            {
                "source": "exception",
                "text": exc.get("text", ""),
                "description": exc.get("description", ""),
                "url": exc.get("url", ""),
            }
        )
    if include_console:
        for evt in telemetry.get("console_events") or []:
            if evt.get("level") != "error":
                continue
            haystack = f"{evt.get('text', '')} {evt.get('url', '')}"
            if any(p.search(haystack) for p in ignore_patterns):
                continue
            offenders.append(
                {
                    "source": "console.error",
                    "text": evt.get("text", ""),
                    "url": evt.get("url", ""),
                }
            )

    passed = len(offenders) == 0
    message = (
        "No uncaught JS errors recorded"
        if passed
        else f"Detected {len(offenders)} JS error(s)"
    )
    return passed, message, {"error_count": len(offenders), "errors": offenders[:10]}


def _verify_no_http_5xx(
    rule: dict[str, Any],
    telemetry: dict[str, Any] | None,
) -> tuple[bool, str, dict[str, Any]]:
    ignore_urls = _compile_patterns(rule.get("ignore_url_patterns"), field="ignore_url_patterns")
    fail_on_loading_failed = bool(rule.get("fail_on_loading_failed", False))
    if telemetry is None:
        return False, "Telemetry data unavailable for no_http_5xx", {"failure_count": None, "failures": []}

    offenders: list[dict[str, Any]] = []
    for item in telemetry.get("network_failures") or []:
        url = str(item.get("url", ""))
        if any(p.search(url) for p in ignore_urls):
            continue
        kind = item.get("kind")
        status = item.get("status")
        if kind == "http_error" and isinstance(status, int) and status >= 500:
            offenders.append(
                {
                    "kind": kind,
                    "method": item.get("method", ""),
                    "url": url,
                    "status": status,
                    "duration_ms": item.get("duration_ms"),
                }
            )
        elif fail_on_loading_failed and kind == "loading_failed" and not item.get("canceled"):
            offenders.append(
                {
                    "kind": kind,
                    "method": item.get("method", ""),
                    "url": url,
                    "error_text": item.get("error_text", ""),
                    "duration_ms": item.get("duration_ms"),
                }
            )

    passed = len(offenders) == 0
    message = (
        "No HTTP 5xx failures recorded"
        if passed
        else f"Detected {len(offenders)} HTTP 5xx / network failure(s)"
    )
    return passed, message, {"failure_count": len(offenders), "failures": offenders[:10]}


def _verify_images_decoded(
    rule: dict[str, Any],
    media: dict[str, Any] | None,
) -> tuple[bool, str, dict[str, Any]]:
    min_ready = _require_int(rule.get("min_ready", 1), name="min_ready", minimum=0)
    require_visible = bool(rule.get("require_visible", True))
    allow_broken = bool(rule.get("allow_broken", False))
    src_contains = rule.get("src_contains")
    alt_contains = rule.get("alt_contains")
    if src_contains is not None and not isinstance(src_contains, str):
        raise ValueError("images_decoded 'src_contains' must be a string")
    if alt_contains is not None and not isinstance(alt_contains, str):
        raise ValueError("images_decoded 'alt_contains' must be a string")

    if media is None:
        return False, "Media readiness data unavailable for images_decoded", {"matched_total": 0, "ready_count": 0}

    matched = []
    for img in media.get("images") or []:
        if require_visible and not img.get("visible", False):
            continue
        src_blob = f"{img.get('src', '')} {img.get('current_src', '')}"
        if src_contains and src_contains not in src_blob:
            continue
        if alt_contains and alt_contains.lower() not in str(img.get("alt", "")).lower():
            continue
        matched.append(img)

    ready = []
    broken = []
    for img in matched:
        width = _finite_number(img.get("natural_width"))
        if img.get("complete") is True and width is not None and width > 0:
            ready.append(img)
        else:
            broken.append(img)
    passed = len(ready) >= min_ready and (allow_broken or len(broken) == 0)
    message = (
        f"Decoded {len(ready)}/{len(matched)} matching image(s) (min {min_ready})"
        if passed
        else (
            f"Image decode check failed: {len(ready)} ready, {len(broken)} broken "
            f"(min {min_ready}, allow_broken={allow_broken})"
        )
    )
    return passed, message, {
        "matched_total": len(matched),
        "ready_count": len(ready),
        "broken_count": len(broken),
        "broken_samples": [
            {
                "src": img.get("current_src") or img.get("src", ""),
                "complete": img.get("complete"),
                "natural_width": img.get("natural_width"),
            }
            for img in broken[:10]
        ],
    }


def _verify_video_playable(
    rule: dict[str, Any],
    media: dict[str, Any] | None,
) -> tuple[bool, str, dict[str, Any]]:
    min_ready = _require_int(rule.get("min_ready", 1), name="min_ready", minimum=0)
    require_visible = bool(rule.get("require_visible", True))
    allow_broken = bool(rule.get("allow_broken", False))
    min_duration = rule.get("min_duration", 0.0)
    if type(min_duration) not in (int, float) or not math.isfinite(min_duration) or min_duration < 0:
        raise ValueError("video_playable 'min_duration' must be a finite number >= 0")
    src_contains = rule.get("src_contains")
    if src_contains is not None and not isinstance(src_contains, str):
        raise ValueError("video_playable 'src_contains' must be a string")

    if media is None:
        return False, "Media readiness data unavailable for video_playable", {"matched_total": 0, "ready_count": 0}

    matched = []
    for video in media.get("videos") or []:
        if require_visible and not video.get("visible", False):
            continue
        src_blob = f"{video.get('src', '')} {video.get('current_src', '')}"
        if src_contains and src_contains not in src_blob:
            continue
        matched.append(video)

    ready = []
    not_ready = []
    for video in matched:
        raw_ready_state = _finite_number(video.get("ready_state"))
        duration = _finite_number(video.get("duration"))
        has_valid_duration = duration is not None and duration > 0 and duration >= float(min_duration)
        has_error = bool(video.get("error"))
        if raw_ready_state is not None and raw_ready_state >= 2 and has_valid_duration and not has_error:
            ready.append(video)
        else:
            not_ready.append(video)

    passed = len(ready) >= min_ready and (allow_broken or len(not_ready) == 0)
    message = (
        f"Playable {len(ready)}/{len(matched)} matching video(s) (min {min_ready})"
        if passed
        else f"Video playback check failed: {len(ready)} playable, {len(not_ready)} not ready (min {min_ready})"
    )
    return passed, message, {
        "matched_total": len(matched),
        "ready_count": len(ready),
        "not_ready_count": len(not_ready),
        "samples": [
            {
                "src": v.get("current_src") or v.get("src", ""),
                "ready_state": v.get("ready_state"),
                "duration": v.get("duration"),
                "error": v.get("error"),
            }
            for v in (not_ready if not_ready else ready)[:10]
        ],
    }


def evaluate_verifiers(
    rules: Sequence[dict[str, Any]],
    *,
    page: dict[str, Any],
    telemetry: dict[str, Any] | None = None,
    media: dict[str, Any] | None = None,
    agent_status: str | None = None,
) -> dict[str, Any]:
    """Evaluate declarative read-only E2E verifier rules and produce a PASS/FAIL/BLOCKED report."""
    validate_verifier_rules(rules)

    results: list[dict[str, Any]] = []
    for idx, rule in enumerate(rules):
        rule_type = rule["type"]
        if rule_type == "url_contains":
            passed, message, evidence = _verify_url_contains(rule, page)
        elif rule_type == "url_regex":
            passed, message, evidence = _verify_url_regex(rule, page)
        elif rule_type == "text_present":
            passed, message, evidence = _verify_text_present(rule, page)
        elif rule_type == "text_absent":
            passed, message, evidence = _verify_text_absent(rule, page)
        elif rule_type == "element_visible":
            passed, message, evidence = _verify_element_visible(rule, page)
        elif rule_type == "no_uncaught_js_errors":
            passed, message, evidence = _verify_no_uncaught_js_errors(rule, telemetry)
        elif rule_type == "no_http_5xx":
            passed, message, evidence = _verify_no_http_5xx(rule, telemetry)
        elif rule_type == "images_decoded":
            passed, message, evidence = _verify_images_decoded(rule, media)
        else:
            passed, message, evidence = _verify_video_playable(rule, media)

        results.append(
            {
                "index": idx,
                "type": rule_type,
                "passed": passed,
                "message": message,
                "evidence": evidence,
            }
        )

    passed_count = sum(1 for item in results if item["passed"])
    failed_count = len(results) - passed_count

    if not results:
        verdict = "BLOCKED" if agent_status == "blocked" else "FAIL"
        reason = "No verifier rules supplied; DONE alone is not proof of success."
    elif failed_count == 0:
        verdict = "PASS"
        reason = f"All {passed_count} independent verifier rule(s) passed."
    elif agent_status == "blocked":
        verdict = "BLOCKED"
        reason = f"Agent stopped as blocked with {failed_count} failed verifier rule(s)."
    else:
        verdict = "FAIL"
        reason = f"{failed_count} of {len(results)} independent verifier rule(s) failed."

    return {
        "verdict": verdict,
        "passed": verdict == "PASS",
        "reason": reason,
        "agent_status": agent_status,
        "summary": {
            "total": len(results),
            "passed": passed_count,
            "failed": failed_count,
        },
        "results": results,
    }


def verify_browser(
    browser: Any,
    rules: Sequence[dict[str, Any]],
    *,
    agent_status: str | None = None,
    page: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    media: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Perform a fresh read-only inspection on a Browser instance and evaluate verifier rules."""
    validate_verifier_rules(rules)

    observed_page = page if page is not None else browser.observe(screenshot=False)
    resolved_telemetry = telemetry
    if resolved_telemetry is None and hasattr(browser, "telemetry_snapshot"):
        resolved_telemetry = browser.telemetry_snapshot()

    needs_media = any(isinstance(r, dict) and r.get("type") in MEDIA_VERIFIER_TYPES for r in rules)
    resolved_media = media
    if resolved_media is None and needs_media and hasattr(browser, "probe_media_readiness"):
        resolved_media = browser.probe_media_readiness()

    return evaluate_verifiers(
        rules,
        page=observed_page,
        telemetry=resolved_telemetry,
        media=resolved_media,
        agent_status=agent_status,
    )
