"""Target environment management, server-side secret encryption, template rendering, and log redaction."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from .auth import BLOCKED_HOSTNAMES, BLOCKED_IP_NETWORKS
from .profiles import validate_profile_id
from .store import RunStore, utc_now_iso

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

REDACTED_MASK = "******"
MAX_VARIABLES_PER_ENV = 64
MAX_VARIABLE_VALUE_LEN = 2000
MAX_SECRETS_PER_ENV = 64
MAX_SECRET_VALUE_LEN = 4000

_SENSITIVE_FIELD_RE = re.compile(
    r"(password|passwd|passcode|pwd|secret|token|api[_\s-]?key|密码|口令|密钥)",
    re.IGNORECASE,
)


class SecretDecryptionError(ValueError):
    """Raised when an encrypted secret cannot be authenticated or decrypted."""


class TemplateRenderError(ValueError):
    """Raised when template rendering fails due to missing or forbidden variables."""

    def __init__(self, message: str, *, missing_variables: Sequence[str] = ()):
        self.missing_variables = list(missing_variables)
        super().__init__(message)


class EnvironmentNotFoundError(KeyError):
    """Raised when an environment ID does not exist."""


class DuplicateResourceError(ValueError):
    """Raised when attempting to create a resource with an already-existing ID."""


class BuiltinResourceError(ValueError):
    """Raised when attempting a disallowed destructive operation on a built-in resource."""


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + padding)


def validate_slug(value: Any, *, kind: str = "id") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{kind} must be a string")
    cleaned = value.strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or not SLUG_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid {kind} {value!r}: must match {SLUG_RE.pattern} without path separators or '..'")
    return cleaned


def validate_var_name(name: Any, *, kind: str = "variable") -> str:
    if not isinstance(name, str) or not VAR_NAME_RE.match(name):
        raise ValueError(f"Invalid {kind} name {name!r}: must match {VAR_NAME_RE.pattern}")
    return name


def validate_variables_dict(variables: Any) -> dict[str, str]:
    if variables is None:
        return {}
    if not isinstance(variables, dict):
        raise ValueError("variables must be a JSON object")
    if len(variables) > MAX_VARIABLES_PER_ENV:
        raise ValueError(f"variables cannot exceed {MAX_VARIABLES_PER_ENV} entries")
    result: dict[str, str] = {}
    for k, v in variables.items():
        valid_key = validate_var_name(k, kind="variable")
        if not isinstance(v, str):
            raise ValueError(f"Variable {valid_key!r} value must be a string")
        if len(v) > MAX_VARIABLE_VALUE_LEN:
            raise ValueError(f"Variable {valid_key!r} exceeds {MAX_VARIABLE_VALUE_LEN} characters")
        result[valid_key] = v
    return result


def validate_environment_base_url(url: Any) -> str:
    """Validate base_url syntax and hard SSRF denylist without blocking allowlist-pending remote envs."""
    if not isinstance(url, str):
        raise ValueError("base_url must be a string")
    cleaned = url.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("base_url is empty or contains control characters")
    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid base_url: {exc}") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Unsupported base_url scheme {parsed.scheme!r}; only http/https allowed")
    if "\\" in parsed.netloc or "\\" in cleaned.split("?", 1)[0].split("#", 1)[0]:
        raise ValueError("base_url must not contain backslashes")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("base_url must not contain embedded userinfo/credentials")
    if not parsed.hostname:
        raise ValueError("base_url must include a valid host")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in base_url: {exc}") from exc

    host = parsed.hostname.rstrip(".").lower()
    if host in BLOCKED_HOSTNAMES or any(host.endswith(f".{b}") for b in BLOCKED_HOSTNAMES):
        raise ValueError(f"base_url host {host!r} is blocked by SSRF policy")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if any(ip in net for net in BLOCKED_IP_NETWORKS):
            raise ValueError(f"base_url IP {host!r} is blocked by SSRF policy")
    return cleaned.rstrip("/")


class SecretBox:
    """Stdlib-only Encrypt-then-MAC authenticated encryption (HMAC-SHA256-CTR + HMAC-SHA256)."""

    PREFIX = "enc:v1:"

    def __init__(self, master_key: bytes):
        if not isinstance(master_key, (bytes, bytearray)) or len(master_key) < 16:
            raise ValueError("master_key must be at least 16 bytes")
        self._master_key = hmac.new(bytes(master_key), b"jev-secrets-master-v1", hashlib.sha256).digest()

    @classmethod
    def from_env_or_db_path(
        cls,
        db_path: str | Path = ":memory:",
        *,
        secrets_key: str | bytes | None = None,
    ) -> SecretBox:
        if secrets_key is not None:
            raw = secrets_key.encode("utf-8") if isinstance(secrets_key, str) else bytes(secrets_key)
            if not raw:
                raise ValueError("secrets_key must not be empty")
            return cls(raw)

        env_key = os.environ.get("JEV_SECRETS_KEY", "").strip()
        if env_key:
            return cls(env_key.encode("utf-8"))

        db_str = str(db_path)
        if db_str == ":memory:":
            return cls(secrets.token_bytes(32))

        key_path = Path(db_str).expanduser().resolve().parent / ".jev_secrets.key"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        if key_path.is_symlink():
            raise ValueError(f"Secret key file must not be a symlink: {key_path}")
        if key_path.is_file():
            raw = key_path.read_bytes().strip()
            if len(raw) >= 16:
                return cls(raw)

        generated = secrets.token_urlsafe(32).encode("ascii")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(key_path, flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(generated)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(key_path, 0o600)
            except Exception:
                try:
                    key_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return cls(generated)
        except FileExistsError:
            if key_path.is_symlink():
                raise ValueError(f"Secret key file must not be a symlink: {key_path}") from None
            raw = key_path.read_bytes().strip()
            return cls(raw)

    def _derive_keys(self, nonce: bytes) -> tuple[bytes, bytes]:
        enc_key = hmac.new(self._master_key, b"enc:v1:" + nonce, hashlib.sha256).digest()
        mac_key = hmac.new(self._master_key, b"mac:v1:" + nonce, hashlib.sha256).digest()
        return enc_key, mac_key

    @staticmethod
    def _xor_stream(enc_key: bytes, data: bytes) -> bytes:
        out = bytearray(len(data))
        offset = 0
        counter = 0
        while offset < len(data):
            block = hmac.new(enc_key, counter.to_bytes(4, "big"), hashlib.sha256).digest()
            chunk_len = min(len(block), len(data) - offset)
            for i in range(chunk_len):
                out[offset + i] = data[offset + i] ^ block[i]
            offset += chunk_len
            counter += 1
        return bytes(out)

    def encrypt(self, plaintext: str, *, aad: bytes = b"") -> str:
        if not isinstance(plaintext, str):
            raise ValueError("Secret plaintext must be a string")
        nonce = secrets.token_bytes(16)
        enc_key, mac_key = self._derive_keys(nonce)
        ciphertext = self._xor_stream(enc_key, plaintext.encode("utf-8"))
        aad_framed = len(aad).to_bytes(4, "big") + aad
        tag = hmac.new(mac_key, b"v1|" + aad_framed + nonce + ciphertext, hashlib.sha256).digest()
        return self.PREFIX + _b64url_encode(nonce + ciphertext + tag)

    def decrypt(self, token: str, *, aad: bytes = b"") -> str:
        if not isinstance(token, str) or not token.startswith(self.PREFIX):
            raise SecretDecryptionError("Unsupported or malformed secret ciphertext")
        try:
            blob = _b64url_decode(token[len(self.PREFIX) :])
        except Exception as exc:
            raise SecretDecryptionError("Invalid base64 secret ciphertext") from exc
        if len(blob) < 16 + 32:
            raise SecretDecryptionError("Truncated secret ciphertext")
        nonce = blob[:16]
        tag = blob[-32:]
        ciphertext = blob[16:-32]
        enc_key, mac_key = self._derive_keys(nonce)
        aad_framed = len(aad).to_bytes(4, "big") + aad
        expected_tag = hmac.new(mac_key, b"v1|" + aad_framed + nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            raise SecretDecryptionError("Secret authentication failed (wrong key or tampered ciphertext)")
        plaintext = self._xor_stream(enc_key, ciphertext)
        try:
            return plaintext.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SecretDecryptionError("Decrypted secret is not valid UTF-8") from exc


def is_sensitive_field_label(label: str | None) -> bool:
    return bool(isinstance(label, str) and label and _SENSITIVE_FIELD_RE.search(label))


class SecretRedactor:
    """Redacts known runtime secret values and sensitive field inputs from logs, DB rows, and SSE events."""

    def __init__(self, secret_values: Sequence[str] = (), *, mask: str = REDACTED_MASK):
        self.mask = mask
        tokens: set[str] = set()
        for value in secret_values:
            if not isinstance(value, str) or not value:
                continue
            tokens.add(value)
            encoded = quote(value, safe="")
            if encoded and encoded != value:
                tokens.add(encoded)
            encoded_plus = quote_plus(value)
            if encoded_plus and encoded_plus != value:
                tokens.add(encoded_plus)
        self._tokens = tuple(sorted(tokens, key=len, reverse=True))

    @property
    def has_secrets(self) -> bool:
        return bool(self._tokens)

    def redact_text(self, text: str) -> str:
        if not self._tokens or not text:
            return text
        result = text
        for token in self._tokens:
            if token in result:
                result = result.replace(token, self.mask)
        return result

    def redact_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, list):
            return [self.redact_obj(item) for item in obj]
        if isinstance(obj, tuple):
            return [self.redact_obj(item) for item in obj]
        if isinstance(obj, dict):
            return {k: self.redact_obj(v) for k, v in obj.items()}
        return obj

    def redact_action_payload(self, action: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(action, dict):
            return None
        redacted = self.redact_obj(action)
        if (
            redacted.get("kind") == "fill"
            and redacted.get("text") is not None
            and is_sensitive_field_label(redacted.get("action"))
        ):
            redacted["text"] = self.mask
        return redacted


@dataclass(frozen=True)
class RenderedGoal:
    runtime_goal: str
    display_goal: str
    used_secret_keys: tuple[str, ...]
    secret_values: tuple[str, ...]


def render_template(
    template: str,
    variables: Mapping[str, str],
    *,
    forbidden_keys: AbstractSet[str] = frozenset(),
) -> str:
    """Single-pass non-recursive {{VAR}} substitution with fail-fast missing/forbidden variable checks."""
    if not isinstance(template, str):
        raise TemplateRenderError("Template must be a string")
    missing: list[str] = []
    forbidden_used: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in forbidden_keys:
            if key not in forbidden_used:
                forbidden_used.append(key)
            return match.group(0)
        if key in variables:
            return str(variables[key])
        if key not in missing:
            missing.append(key)
        return match.group(0)

    rendered = PLACEHOLDER_RE.sub(_replace, template)
    if forbidden_used:
        raise TemplateRenderError(
            f"Secret variables cannot be interpolated in this field: {', '.join(forbidden_used)}",
            missing_variables=forbidden_used,
        )
    if missing:
        raise TemplateRenderError(
            f"Missing template variable(s): {', '.join(missing)}",
            missing_variables=missing,
        )
    return rendered


def render_goal_for_execution(
    template: str,
    *,
    variables: Mapping[str, str],
    secrets_map: Mapping[str, str] | None = None,
) -> RenderedGoal:
    """Render both an in-memory runtime_goal (with secrets) and a safe display_goal (secrets masked)."""
    if not isinstance(template, str):
        raise TemplateRenderError("Goal template must be a string")
    sec = secrets_map or {}
    missing: list[str] = []
    used_secret_keys: list[str] = []
    used_secret_values: list[str] = []

    def _replace_runtime(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in sec:
            val = str(sec[key])
            if key not in used_secret_keys:
                used_secret_keys.append(key)
            if val and val not in used_secret_values:
                used_secret_values.append(val)
            return val
        if key in variables:
            return str(variables[key])
        if key not in missing:
            missing.append(key)
        return match.group(0)

    runtime_goal = PLACEHOLDER_RE.sub(_replace_runtime, template)
    if missing:
        raise TemplateRenderError(
            f"Missing template variable(s): {', '.join(missing)}",
            missing_variables=missing,
        )

    def _replace_display(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in sec:
            return REDACTED_MASK
        if key in variables:
            return str(variables[key])
        return match.group(0)

    display_goal = PLACEHOLDER_RE.sub(_replace_display, template)
    if used_secret_values:
        display_goal = SecretRedactor(used_secret_values).redact_text(display_goal)

    return RenderedGoal(
        runtime_goal=runtime_goal,
        display_goal=display_goal,
        used_secret_keys=tuple(used_secret_keys),
        secret_values=tuple(used_secret_values),
    )


def render_verifiers(
    verifiers: Sequence[dict[str, Any]],
    *,
    variables: Mapping[str, str],
    forbidden_keys: AbstractSet[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Recursively render string values inside declarative verifier rules (forbidding secrets)."""

    def _walk(value: Any) -> Any:
        if isinstance(value, str):
            return render_template(value, variables, forbidden_keys=forbidden_keys)
        if isinstance(value, list):
            return [_walk(item) for item in value]
        if isinstance(value, dict):
            return {k: _walk(v) for k, v in value.items()}
        return value

    return [_walk(rule) for rule in verifiers]


def resolve_target_url(
    url_path: str,
    *,
    base_url: str | None,
    variables: Mapping[str, str],
    forbidden_keys: AbstractSet[str] = frozenset(),
) -> str:
    """Resolve a playbook url_path template against base_url and non-secret variables."""
    rendered = render_template(url_path, variables, forbidden_keys=forbidden_keys).strip()
    if rendered.startswith(("http://", "https://")):
        return rendered
    if not base_url:
        raise TemplateRenderError(
            f"Relative url_path {url_path!r} requires an environment base_url or an absolute URL"
        )
    base = base_url.rstrip("/")
    if not rendered or rendered == "/":
        return f"{base}/"
    if rendered.startswith("/"):
        return f"{base}{rendered}"
    return f"{base}/{rendered}"


BUILTIN_ENVIRONMENTS: tuple[dict[str, Any], ...] = (
    {
        "id": "video-maker-local-k3s",
        "name": "Video Maker Local K3s",
        "description": "Local K3s NodePort stack for video_maker (MiraShot) E2E smoke testing.",
        "base_url": "http://127.0.0.1:30080",
        "default_profile_id": "video-maker-local-k3s",
        "variables": {"PROJECT_PREFIX": "e2e-k3s"},
    },
    {
        "id": "mirashot-cn",
        "name": "MiraShot CN",
        "description": "MiraShot China environment (requires adding domain to JEV_TARGET_ALLOWLIST before running).",
        "base_url": "https://cn.mirashot.com",
        "default_profile_id": "mirashot-cn",
        "variables": {"PROJECT_PREFIX": "e2e-cn"},
    },
    {
        "id": "mirashot-global",
        "name": "MiraShot Global",
        "description": "MiraShot Global environment (requires adding domain to JEV_TARGET_ALLOWLIST before running).",
        "base_url": "https://app.mirashot.com",
        "default_profile_id": "mirashot-global",
        "variables": {"PROJECT_PREFIX": "e2e-global"},
    },
    {
        "id": "custom-web",
        "name": "Custom Web Project",
        "description": "Generic local or intranet web application target.",
        "base_url": "http://127.0.0.1:8000",
        "default_profile_id": None,
        "variables": {},
    },
)


def _loads_json(raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class EnvironmentStore:
    """SQLite-backed store for target environments and encrypted server-side secrets."""

    def __init__(
        self,
        store: RunStore | str | Path,
        *,
        secret_box: SecretBox | None = None,
        secrets_key: str | bytes | None = None,
        seed_builtins: bool = True,
    ):
        if isinstance(store, RunStore):
            self._owns_store = False
            self._store = store
        else:
            self._owns_store = True
            self._store = RunStore(store)
        self._conn: sqlite3.Connection = self._store.conn
        self._lock: threading.RLock = self._store.lock
        self.secret_box = secret_box or SecretBox.from_env_or_db_path(
            self._store.db_path, secrets_key=secrets_key
        )
        self._init_schema()
        if seed_builtins:
            self.seed_builtins()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS environments (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    base_url TEXT NOT NULL,
                    default_profile_id TEXT,
                    variables_json TEXT NOT NULL DEFAULT '{}',
                    secrets_json TEXT NOT NULL DEFAULT '{}',
                    is_builtin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def seed_builtins(self) -> None:
        now = utc_now_iso()
        with self._lock:
            for item in BUILTIN_ENVIRONMENTS:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO environments (
                        id, name, description, base_url, default_profile_id,
                        variables_json, secrets_json, is_builtin, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '{}', 1, ?, ?)
                    """,
                    (
                        item["id"],
                        item["name"],
                        item["description"],
                        item["base_url"],
                        item["default_profile_id"],
                        _dumps_json(item["variables"]),
                        now,
                        now,
                    ),
                )
            self._conn.commit()

    @staticmethod
    def _aad(env_id: str, secret_key: str) -> bytes:
        return f"{env_id}:{secret_key}".encode("utf-8")

    def _encrypt_secrets_patch(
        self,
        env_id: str,
        existing: dict[str, dict[str, Any]],
        patch: Any,
        *,
        now: str,
    ) -> dict[str, dict[str, Any]]:
        if patch is None:
            return dict(existing)
        if not isinstance(patch, dict):
            raise ValueError("secrets must be a JSON object")
        merged = dict(existing)
        for key, raw_val in patch.items():
            valid_key = validate_var_name(key, kind="secret")
            if raw_val is None:
                merged.pop(valid_key, None)
                continue
            if not isinstance(raw_val, str) or not raw_val.strip():
                raise ValueError(
                    f"Secret {valid_key!r} must be a non-empty string (or null to delete)"
                )
            if len(raw_val) > MAX_SECRET_VALUE_LEN:
                raise ValueError(f"Secret {valid_key!r} exceeds {MAX_SECRET_VALUE_LEN} characters")
            merged[valid_key] = {
                "ciphertext": self.secret_box.encrypt(raw_val, aad=self._aad(env_id, valid_key)),
                "updated_at": now,
            }
        if len(merged) > MAX_SECRETS_PER_ENV:
            raise ValueError(f"secrets cannot exceed {MAX_SECRETS_PER_ENV} entries")
        return merged

    @staticmethod
    def _row_to_public(row: sqlite3.Row) -> dict[str, Any]:
        raw_secrets = _loads_json(row["secrets_json"], {})
        sanitized_secrets = {
            key: {
                "has_value": True,
                "updated_at": meta.get("updated_at") if isinstance(meta, dict) else None,
            }
            for key, meta in sorted(raw_secrets.items())
            if isinstance(meta, dict) and meta.get("ciphertext")
        }
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "base_url": row["base_url"],
            "default_profile_id": row["default_profile_id"],
            "variables": _loads_json(row["variables_json"], {}),
            "secrets": sanitized_secrets,
            "is_builtin": bool(row["is_builtin"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_environments(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM environments ORDER BY is_builtin DESC, id ASC"
            ).fetchall()
            return [self._row_to_public(row) for row in rows]

    def get_environment(self, env_id: str) -> dict[str, Any] | None:
        try:
            valid_id = validate_slug(env_id, kind="environment_id")
        except ValueError:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM environments WHERE id = ?", (valid_id,)).fetchone()
            return self._row_to_public(row) if row is not None else None

    def create_environment(
        self,
        *,
        env_id: str,
        name: str,
        base_url: str,
        description: str = "",
        default_profile_id: str | None = None,
        variables: dict[str, str] | None = None,
        secrets_map: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        valid_id = validate_slug(env_id, kind="environment_id")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        valid_url = validate_environment_base_url(base_url)
        if default_profile_id is not None and not isinstance(default_profile_id, str):
            raise ValueError("default_profile_id must be a string or null")
        valid_profile = validate_profile_id(default_profile_id) if default_profile_id else None
        valid_vars = validate_variables_dict(variables)
        now = utc_now_iso()
        encrypted_secrets = self._encrypt_secrets_patch(valid_id, {}, secrets_map, now=now)

        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO environments (
                        id, name, description, base_url, default_profile_id,
                        variables_json, secrets_json, is_builtin, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        valid_id,
                        name.strip(),
                        description.strip(),
                        valid_url,
                        valid_profile,
                        _dumps_json(valid_vars),
                        _dumps_json(encrypted_secrets),
                        now,
                        now,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise DuplicateResourceError(f"Environment {valid_id!r} already exists") from exc
            row = self._conn.execute("SELECT * FROM environments WHERE id = ?", (valid_id,)).fetchone()
            assert row is not None
            return self._row_to_public(row)

    def update_environment(
        self,
        env_id: str,
        *,
        name: Any = ...,
        description: Any = ...,
        base_url: Any = ...,
        default_profile_id: Any = ...,
        variables: Any = ...,
        secrets_patch: Any = ...,
    ) -> dict[str, Any]:
        valid_id = validate_slug(env_id, kind="environment_id")
        now = utc_now_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM environments WHERE id = ?", (valid_id,)).fetchone()
            if row is None:
                raise EnvironmentNotFoundError(f"Environment {valid_id!r} not found")

            new_name = row["name"]
            if name is not ...:
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("name must be a non-empty string")
                new_name = name.strip()

            new_description = row["description"]
            if description is not ...:
                if not isinstance(description, str):
                    raise ValueError("description must be a string")
                new_description = description.strip()

            new_url = row["base_url"]
            if base_url is not ...:
                new_url = validate_environment_base_url(base_url)

            new_profile = row["default_profile_id"]
            if default_profile_id is not ...:
                if default_profile_id is not None and not isinstance(default_profile_id, str):
                    raise ValueError("default_profile_id must be a string or null")
                new_profile = validate_profile_id(default_profile_id) if default_profile_id else None

            new_vars = _loads_json(row["variables_json"], {})
            if variables is not ...:
                if not isinstance(variables, dict):
                    raise ValueError("variables must be a JSON object")
                new_vars = validate_variables_dict(variables)

            existing_secrets = _loads_json(row["secrets_json"], {})
            if secrets_patch is not ...:
                if not isinstance(secrets_patch, dict):
                    raise ValueError("secrets must be a JSON object")
                new_secrets = self._encrypt_secrets_patch(valid_id, existing_secrets, secrets_patch, now=now)
            else:
                new_secrets = existing_secrets

            self._conn.execute(
                """
                UPDATE environments
                SET name = ?, description = ?, base_url = ?, default_profile_id = ?,
                    variables_json = ?, secrets_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_name,
                    new_description,
                    new_url,
                    new_profile,
                    _dumps_json(new_vars),
                    _dumps_json(new_secrets),
                    now,
                    valid_id,
                ),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM environments WHERE id = ?", (valid_id,)).fetchone()
            assert updated is not None
            return self._row_to_public(updated)

    def delete_environment(self, env_id: str) -> bool:
        valid_id = validate_slug(env_id, kind="environment_id")
        with self._lock:
            row = self._conn.execute("SELECT is_builtin FROM environments WHERE id = ?", (valid_id,)).fetchone()
            if row is None:
                return False
            if row["is_builtin"]:
                raise BuiltinResourceError(f"Cannot delete built-in environment {valid_id!r}")
            self._conn.execute("DELETE FROM environments WHERE id = ?", (valid_id,))
            self._conn.commit()
            return True

    def resolve_runtime_secrets(self, env_id: str) -> dict[str, str]:
        """Server-side only: decrypt and return plaintext secrets for execution injection."""
        valid_id = validate_slug(env_id, kind="environment_id")
        with self._lock:
            row = self._conn.execute("SELECT secrets_json FROM environments WHERE id = ?", (valid_id,)).fetchone()
            if row is None:
                raise EnvironmentNotFoundError(f"Environment {valid_id!r} not found")
            raw_secrets = _loads_json(row["secrets_json"], {})

        resolved: dict[str, str] = {}
        for key, meta in raw_secrets.items():
            if not isinstance(meta, dict) or not meta.get("ciphertext"):
                continue
            resolved[key] = self.secret_box.decrypt(meta["ciphertext"], aad=self._aad(valid_id, key))
        return resolved

    def close(self) -> None:
        if self._owns_store:
            self._store.close()
