"""Persistent browser login profile (Storage State: Cookies + localStorage) management."""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

CDP_COOKIE_FIELDS = (
    "name",
    "value",
    "url",
    "domain",
    "path",
    "secure",
    "httpOnly",
    "sameSite",
    "expires",
    "priority",
    "sameParty",
    "sourceScheme",
    "sourcePort",
)


def validate_profile_id(profile_id: str) -> str:
    """Validate a profile identifier to prevent path traversal and injection."""
    if not isinstance(profile_id, str):
        raise ValueError("Profile ID must be a string")
    cleaned = profile_id.strip()
    if (
        not cleaned
        or "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or not PROFILE_ID_RE.match(cleaned)
    ):
        raise ValueError(
            f"Invalid profile ID {profile_id!r}: must match {PROFILE_ID_RE.pattern} without path separators or '..'"
        )
    return cleaned


def default_profiles_dir(profiles_dir: str | Path | None = None) -> Path:
    if profiles_dir is not None:
        return Path(profiles_dir).expanduser().resolve()
    return Path(os.environ.get("JEV_PROFILES_DIR", "profiles")).expanduser().resolve()


def profile_state_path(profile_id: str, *, profiles_dir: str | Path | None = None) -> Path:
    """Resolve profiles/<profile_id>/storage_state.json safely inside profiles_dir."""
    valid_id = validate_profile_id(profile_id)
    base = default_profiles_dir(profiles_dir)
    raw_dir = base / valid_id
    if raw_dir.is_symlink():
        raise ValueError(f"Profile directory must not be a symlink: {profile_id!r}")
    profile_dir = raw_dir.resolve()
    if profile_dir.parent != base:
        raise ValueError(f"Profile path escapes base directory: {profile_id!r}")
    state_path = profile_dir / "storage_state.json"
    if state_path.is_symlink():
        raise ValueError(f"Profile state file must not be a symlink: {profile_id!r}")
    return state_path


def normalize_storage_state(state: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise ValueError("Storage state must be a JSON object")
    cookies = state.get("cookies", [])
    origins = state.get("origins", [])
    if not isinstance(cookies, list) or not isinstance(origins, list):
        raise ValueError("Storage state must contain 'cookies' and 'origins' lists")
    return {
        "version": int(state.get("version", 1)),
        "saved_at": state.get(
            "saved_at",
            datetime.datetime.now(datetime.timezone.utc).isoformat(),
        ),
        "cookies": cookies,
        "origins": origins,
    }


def save_storage_state(
    profile_id: str,
    state: dict[str, Any],
    *,
    profiles_dir: str | Path | None = None,
) -> Path:
    """Atomically persist storage state to profiles/<profile_id>/storage_state.json with 0600 mode."""
    target = profile_state_path(profile_id, profiles_dir=profiles_dir)
    profile_dir = target.parent
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)

    payload = json.dumps(normalize_storage_state(state), indent=2, sort_keys=True).encode("utf-8")
    tmp_path = profile_dir / f".storage_state.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return target


def load_storage_state(
    profile_id: str,
    *,
    profiles_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Load and validate storage state from profiles/<profile_id>/storage_state.json."""
    target = profile_state_path(profile_id, profiles_dir=profiles_dir)
    if not target.is_file():
        raise FileNotFoundError(f"Profile {profile_id!r} not found at {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    return normalize_storage_state(data)


def list_profiles(*, profiles_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Return sanitized metadata for stored profiles without exposing cookie or token values."""
    base = default_profiles_dir(profiles_dir)
    if not base.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(base.iterdir(), key=lambda p: p.name):
        if child.is_symlink() or not child.is_dir():
            continue
        try:
            valid_id = validate_profile_id(child.name)
            state_path = profile_state_path(valid_id, profiles_dir=base)
        except ValueError:
            continue
        if not state_path.is_file() or state_path.is_symlink():
            continue
        try:
            data = normalize_storage_state(json.loads(state_path.read_text(encoding="utf-8")))
            entries.append(
                {
                    "profile_id": valid_id,
                    "saved_at": data.get("saved_at"),
                    "cookie_count": len(data.get("cookies", [])),
                    "origin_count": len(data.get("origins", [])),
                }
            )
        except (OSError, ValueError, json.JSONDecodeError):
            entries.append(
                {
                    "profile_id": valid_id,
                    "saved_at": None,
                    "cookie_count": 0,
                    "origin_count": 0,
                }
            )
    return entries


def delete_profile(
    profile_id: str,
    *,
    profiles_dir: str | Path | None = None,
) -> bool:
    """Safely delete a profile's storage_state.json and empty profile directory."""
    target = profile_state_path(profile_id, profiles_dir=profiles_dir)
    profile_dir = target.parent
    existed = False
    if target.exists():
        target.unlink()
        existed = True
    if profile_dir.is_dir() and not profile_dir.is_symlink():
        for leftover in profile_dir.glob(".storage_state.*.tmp"):
            if not leftover.is_symlink() and leftover.is_file():
                leftover.unlink(missing_ok=True)
        try:
            profile_dir.rmdir()
            existed = True
        except OSError:
            pass
    return existed


def sanitize_cookies_for_cdp(cookies: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter cookie dicts down to fields accepted by CDP Network.setCookies."""
    sanitized: list[dict[str, Any]] = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        if not isinstance(name, str) or not name or not isinstance(value, str):
            continue
        entry: dict[str, Any] = {}
        for field in CDP_COOKIE_FIELDS:
            if field not in cookie or cookie[field] is None:
                continue
            if field == "expires" and isinstance(cookie[field], (int, float)) and cookie[field] <= 0:
                continue
            entry[field] = cookie[field]
        if "domain" not in entry and "url" not in entry:
            continue
        sanitized.append(entry)
    return sanitized


def build_local_storage_init_script(origins: Sequence[dict[str, Any]]) -> str | None:
    """Return a safe JS script that populates localStorage for matching origins."""
    origin_map: dict[str, dict[str, str]] = {}
    for entry in origins:
        if not isinstance(entry, dict):
            continue
        origin = entry.get("origin")
        items = entry.get("localStorage")
        if not isinstance(origin, str) or not origin.startswith(("http://", "https://")):
            continue
        if not isinstance(items, list):
            continue
        kv: dict[str, str] = {}
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("value"), str):
                kv[item["name"]] = item["value"]
        if kv:
            origin_map[origin] = kv

    if not origin_map:
        return None

    encoded = json.dumps(origin_map)
    return (
        "(() => {\n"
        f"  const data = {encoded};\n"
        "  const items = data[window.location.origin];\n"
        "  if (!items) return false;\n"
        "  for (const [k, v] of Object.entries(items)) {\n"
        "    try { window.localStorage.setItem(k, v); } catch {}\n"
        "  }\n"
        "  return true;\n"
        "})()"
    )
