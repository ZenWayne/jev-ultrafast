"""Intranet authentication, HMAC session cookies, CSRF protection, login rate limiting, and SSRF allowlist."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

DEFAULT_BIND_HOST = "0.0.0.0"
DEFAULT_PORT = 8766
DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_SESSION_TTL_SEC = 86400
DEFAULT_TARGET_ALLOWLIST = "127.0.0.1,localhost,::1,100.64.0.0/10,192.168.0.0/16,10.0.0.0/8"

SESSION_COOKIE_NAME = "jev_session"

BLOCKED_IP_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local & AWS/GCP/Azure IMDS (169.254.169.254)
    ipaddress.ip_network("0.0.0.0/8"),       # Unspecified IPv4
    ipaddress.ip_network("fe80::/10"),       # IPv6 link-local
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
    ipaddress.ip_network("::/128"),          # Unspecified IPv6
)

BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)


class StartupAuthError(ValueError):
    """Raised when server startup configuration violates security policy."""


class TargetNotAllowedError(ValueError):
    """Raised when a target URL is blocked by SSRF or allowlist policy."""


class LoginRateLimitedError(RuntimeError):
    """Raised when an IP exceeds login failure thresholds."""

    def __init__(self, retry_after_sec: float):
        self.retry_after_sec = max(1, int(round(retry_after_sec)))
        super().__init__(f"Too many failed login attempts. Try again in {self.retry_after_sec}s.")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    cleaned = value.strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off", ""}:
        return False
    return default


def is_loopback_host(host: str) -> bool:
    """Return True only for loopback bind addresses (127.0.0.0/8, ::1, localhost)."""
    cleaned = (host or "").strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + padding)


@dataclass(frozen=True)
class SessionInfo:
    username: str
    sid: str
    csrf_token: str
    issued_at: int
    expires_at: int


@dataclass
class AuthConfig:
    bind_host: str = DEFAULT_BIND_HOST
    port: int = DEFAULT_PORT
    admin_username: str = DEFAULT_ADMIN_USERNAME
    admin_password: str | None = None
    auto_generate_password: bool = False
    session_secret: str | None = None
    session_ttl_sec: int = DEFAULT_SESSION_TTL_SEC
    cookie_secure: bool = False
    trust_proxy: bool = False
    rate_limit_max_failures: int = 5
    rate_limit_window_sec: float = 300.0
    rate_limit_base_backoff_sec: float = 2.0
    rate_limit_max_backoff_sec: float = 300.0
    target_allowlist: str | Sequence[str] | None = None

    @classmethod
    def from_env(cls) -> AuthConfig:
        raw_port = os.environ.get("JEV_PORT", str(DEFAULT_PORT)).strip()
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise StartupAuthError(f"Invalid JEV_PORT {raw_port!r}: must be an integer") from exc
        if not (0 <= port <= 65535):
            raise StartupAuthError(f"Invalid JEV_PORT {port}: must be between 0 and 65535")

        raw_ttl = os.environ.get("JEV_SESSION_TTL_SEC", str(DEFAULT_SESSION_TTL_SEC)).strip()
        try:
            ttl = int(raw_ttl)
        except ValueError as exc:
            raise StartupAuthError(f"Invalid JEV_SESSION_TTL_SEC {raw_ttl!r}: must be an integer") from exc

        return cls(
            bind_host=os.environ.get("JEV_BIND_HOST", DEFAULT_BIND_HOST).strip() or DEFAULT_BIND_HOST,
            port=port,
            admin_username=os.environ.get("JEV_ADMIN_USERNAME", DEFAULT_ADMIN_USERNAME).strip()
            or DEFAULT_ADMIN_USERNAME,
            admin_password=os.environ.get("JEV_ADMIN_PASSWORD"),
            auto_generate_password=_parse_bool(os.environ.get("JEV_AUTO_GENERATE_PASSWORD"), False),
            session_secret=os.environ.get("JEV_SESSION_SECRET"),
            session_ttl_sec=ttl,
            cookie_secure=_parse_bool(os.environ.get("JEV_COOKIE_SECURE"), False),
            trust_proxy=_parse_bool(os.environ.get("JEV_TRUST_PROXY"), False),
            target_allowlist=os.environ.get("JEV_TARGET_ALLOWLIST"),
        )


class LoginRateLimiter:
    """Thread-safe per-IP login failure rate limiter with exponential backoff."""

    def __init__(
        self,
        *,
        max_failures: int = 5,
        window_sec: float = 300.0,
        base_backoff_sec: float = 2.0,
        max_backoff_sec: float = 300.0,
        clock: Callable[[], float] | None = None,
    ):
        if max_failures < 1:
            raise ValueError("max_failures must be >= 1")
        if window_sec <= 0:
            raise ValueError("window_sec must be > 0")
        if base_backoff_sec <= 0 or max_backoff_sec < base_backoff_sec:
            raise ValueError("Invalid backoff configuration")
        self.max_failures = max_failures
        self.window_sec = float(window_sec)
        self.base_backoff_sec = float(base_backoff_sec)
        self.max_backoff_sec = float(max_backoff_sec)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}

    def _prune(self, now: float) -> None:
        if len(self._state) <= 4096:
            return
        cutoff = now - self.window_sec
        stale = [
            ip
            for ip, rec in self._state.items()
            if rec["locked_until"] <= now and all(ts < cutoff for ts in rec["failures"])
        ]
        for ip in stale:
            self._state.pop(ip, None)

    def check(self, client_ip: str) -> float:
        now = self._clock()
        with self._lock:
            rec = self._state.get(client_ip)
            if not rec:
                return 0.0
            remaining = rec["locked_until"] - now
            return remaining if remaining > 0 else 0.0

    def record_failure(self, client_ip: str) -> float:
        now = self._clock()
        cutoff = now - self.window_sec
        with self._lock:
            self._prune(now)
            rec = self._state.setdefault(client_ip, {"failures": [], "locked_until": 0.0})
            failures = [ts for ts in rec["failures"] if ts >= cutoff]
            failures.append(now)
            rec["failures"] = failures
            if len(failures) >= self.max_failures:
                exponent = len(failures) - self.max_failures
                backoff = min(self.max_backoff_sec, self.base_backoff_sec * (2**exponent))
                rec["locked_until"] = now + backoff
                return backoff
            return 0.0

    def record_success(self, client_ip: str) -> None:
        with self._lock:
            self._state.pop(client_ip, None)


class AuthManager:
    """Manages admin password verification, HMAC-SHA256 session cookies, CSRF tokens, and revocation."""

    def __init__(
        self,
        config: AuthConfig,
        *,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
    ):
        self.config = config
        if not config.admin_username or not config.admin_username.strip():
            raise StartupAuthError("JEV_ADMIN_USERNAME must not be empty")
        if config.session_ttl_sec < 60:
            raise StartupAuthError("JEV_SESSION_TTL_SEC must be >= 60")

        self.admin_username = config.admin_username.strip()
        self.generated_password: str | None = None

        raw_password = config.admin_password
        if raw_password is None or not raw_password.strip():
            if not is_loopback_host(config.bind_host) and not config.auto_generate_password:
                raise StartupAuthError(
                    f"Refusing to start on non-loopback host {config.bind_host!r} without JEV_ADMIN_PASSWORD. "
                    "Set JEV_ADMIN_PASSWORD or enable JEV_AUTO_GENERATE_PASSWORD=true."
                )
            raw_password = secrets.token_urlsafe(24)
            self.generated_password = raw_password

        self._password_pepper = secrets.token_bytes(32)
        self._password_digest = self._hash_secret(raw_password)

        raw_secret = (config.session_secret or "").strip()
        self._session_secret = raw_secret.encode("utf-8") if raw_secret else secrets.token_bytes(32)
        self.ephemeral_session_secret = not bool(raw_secret)

        self._wall_clock = wall_clock or time.time
        self.rate_limiter = LoginRateLimiter(
            max_failures=config.rate_limit_max_failures,
            window_sec=config.rate_limit_window_sec,
            base_backoff_sec=config.rate_limit_base_backoff_sec,
            max_backoff_sec=config.rate_limit_max_backoff_sec,
            clock=clock,
        )
        self._revoked_lock = threading.Lock()
        self._revoked_sids: dict[str, int] = {}

    def _hash_secret(self, value: str) -> bytes:
        return hmac.new(self._password_pepper, value.encode("utf-8"), hashlib.sha256).digest()

    def authenticate(self, username: str, password: str, *, client_ip: str) -> bool:
        retry_after = self.rate_limiter.check(client_ip)
        if retry_after > 0:
            raise LoginRateLimitedError(retry_after)

        user_ok = isinstance(username, str) and hmac.compare_digest(username.strip(), self.admin_username)
        pass_ok = isinstance(password, str) and hmac.compare_digest(
            self._hash_secret(password), self._password_digest
        )
        if user_ok and pass_ok:
            self.rate_limiter.record_success(client_ip)
            return True

        self.rate_limiter.record_failure(client_ip)
        return False

    def issue_session(self, username: str) -> tuple[str, SessionInfo]:
        now = int(self._wall_clock())
        exp = now + int(self.config.session_ttl_sec)
        info = SessionInfo(
            username=username,
            sid=secrets.token_hex(16),
            csrf_token=secrets.token_urlsafe(24),
            issued_at=now,
            expires_at=exp,
        )
        payload = {
            "sub": info.username,
            "sid": info.sid,
            "csrf": info.csrf_token,
            "iat": info.issued_at,
            "exp": info.expires_at,
        }
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        sig = hmac.new(self._session_secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        token = f"{payload_b64}.{_b64url_encode(sig)}"
        return token, info

    def verify_session(self, token: str | None) -> SessionInfo | None:
        if not isinstance(token, str) or "." not in token:
            return None
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig_b64 = parts
        if not payload_b64 or not sig_b64:
            return None

        try:
            payload_ascii = payload_b64.encode("ascii")
        except UnicodeEncodeError:
            return None

        expected_sig = _b64url_encode(
            hmac.new(self._session_secret, payload_ascii, hashlib.sha256).digest()
        )
        if not hmac.compare_digest(sig_b64, expected_sig):
            return None

        try:
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None

        username = payload.get("sub")
        sid = payload.get("sid")
        csrf = payload.get("csrf")
        iat = payload.get("iat")
        exp = payload.get("exp")
        if (
            not isinstance(username, str)
            or not isinstance(sid, str)
            or not isinstance(csrf, str)
            or type(iat) is not int
            or type(exp) is not int
        ):
            return None

        now = int(self._wall_clock())
        if exp <= now:
            return None

        with self._revoked_lock:
            if sid in self._revoked_sids:
                return None

        return SessionInfo(
            username=username,
            sid=sid,
            csrf_token=csrf,
            issued_at=iat,
            expires_at=exp,
        )

    def revoke_session(self, session: SessionInfo) -> None:
        now = int(self._wall_clock())
        with self._revoked_lock:
            expired = [sid for sid, exp in self._revoked_sids.items() if exp <= now]
            for sid in expired:
                self._revoked_sids.pop(sid, None)
            self._revoked_sids[session.sid] = session.expires_at

    def verify_csrf(self, session: SessionInfo, token: str | None) -> bool:
        if not isinstance(token, str) or not token:
            return False
        return hmac.compare_digest(session.csrf_token, token)

    def build_session_cookie(self, token: str, *, secure: bool = False) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}={token}",
            "HttpOnly",
            "SameSite=Lax",
            "Path=/",
            f"Max-Age={int(self.config.session_ttl_sec)}",
        ]
        if secure or self.config.cookie_secure:
            parts.append("Secure")
        return "; ".join(parts)

    def build_clear_cookie(self, *, secure: bool = False) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}=",
            "HttpOnly",
            "SameSite=Lax",
            "Path=/",
            "Max-Age=0",
        ]
        if secure or self.config.cookie_secure:
            parts.append("Secure")
        return "; ".join(parts)


def _normalize_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    normalized = _normalize_ip(ip)
    return any(normalized in network for network in BLOCKED_IP_NETWORKS)


def _is_blocked_hostname(hostname: str) -> bool:
    lowered = hostname.rstrip(".").lower()
    if lowered in BLOCKED_HOSTNAMES:
        return True
    return any(lowered.endswith(f".{blocked}") for blocked in BLOCKED_HOSTNAMES)


def _default_dns_resolver(hostname: str) -> list[str]:
    ips: list[str] = []
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return ips
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            ips.append(sockaddr[0])
    return ips


class TargetAllowlist:
    """Allowlist and SSRF guard for target URLs."""

    def __init__(self, rules: str | Sequence[str] | None = None):
        if rules is None:
            raw_items = DEFAULT_TARGET_ALLOWLIST.split(",")
        elif isinstance(rules, str):
            raw_items = [item.strip() for item in rules.split(",") if item.strip()]
            if not raw_items:
                raw_items = DEFAULT_TARGET_ALLOWLIST.split(",")
        else:
            raw_items = [str(item).strip() for item in rules if str(item).strip()]

        self.networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        self.exact_domains: set[str] = set()
        self.wildcard_suffixes: list[str] = []

        for item in raw_items:
            cleaned = item.strip().lower()
            if not cleaned:
                continue
            if cleaned.startswith("*."):
                suffix = cleaned[2:].rstrip(".")
                if suffix:
                    self.wildcard_suffixes.append(suffix)
                continue
            if "/" in cleaned:
                self.networks.append(ipaddress.ip_network(cleaned, strict=False))
                continue
            try:
                ip = _normalize_ip(ipaddress.ip_address(cleaned.strip("[]")))
                prefix = 32 if isinstance(ip, ipaddress.IPv4Address) else 128
                self.networks.append(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))
                continue
            except ValueError:
                pass
            self.exact_domains.add(cleaned.rstrip("."))

    def _matches_ip(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        normalized = _normalize_ip(ip)
        return any(normalized in network for network in self.networks)

    def _matches_domain(self, hostname: str) -> bool:
        lowered = hostname.rstrip(".").lower()
        if lowered in self.exact_domains:
            return True
        return any(lowered.endswith(f".{suffix}") and lowered != suffix for suffix in self.wildcard_suffixes)

    def validate(
        self,
        url: str,
        *,
        resolve_dns: bool = True,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
    ) -> str:
        if not isinstance(url, str):
            raise TargetNotAllowedError("Target URL must be a string")
        cleaned = url.strip()
        if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise TargetNotAllowedError("Target URL is empty or contains control characters")

        try:
            parsed = urlsplit(cleaned)
        except ValueError as exc:
            raise TargetNotAllowedError(f"Invalid target URL: {exc}") from exc
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise TargetNotAllowedError(f"Unsupported target URL scheme {parsed.scheme!r}; only http/https allowed")
        if "\\" in parsed.netloc or "\\" in cleaned.split("?", 1)[0].split("#", 1)[0]:
            raise TargetNotAllowedError("Target URL must not contain backslashes")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise TargetNotAllowedError("Target URL must not contain embedded userinfo/credentials")
        if not parsed.hostname:
            raise TargetNotAllowedError("Target URL must include a valid host")
        try:
            _ = parsed.port
        except ValueError as exc:
            raise TargetNotAllowedError(f"Invalid port in target URL: {exc}") from exc

        host = parsed.hostname.lower()
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None

        if ip is not None:
            if _is_blocked_ip(ip):
                raise TargetNotAllowedError(f"Target IP {host!r} is blocked by SSRF policy")
            if not self._matches_ip(ip):
                raise TargetNotAllowedError(f"Target IP {host!r} is not in JEV_TARGET_ALLOWLIST")
            return cleaned

        if _is_blocked_hostname(host):
            raise TargetNotAllowedError(f"Target host {host!r} is blocked by SSRF policy")
        if not self._matches_domain(host):
            raise TargetNotAllowedError(f"Target host {host!r} is not in JEV_TARGET_ALLOWLIST")

        if resolve_dns:
            resolver = dns_resolver or _default_dns_resolver
            for resolved in resolver(host):
                try:
                    resolved_ip = ipaddress.ip_address(resolved)
                except ValueError:
                    continue
                if _is_blocked_ip(resolved_ip):
                    raise TargetNotAllowedError(
                        f"Target host {host!r} resolved to blocked IP {resolved!r}"
                    )

        return cleaned


def validate_target_url(
    url: str,
    *,
    allowlist: TargetAllowlist | str | Sequence[str] | None = None,
    resolve_dns: bool = True,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
) -> str:
    """Validate a target URL against SSRF denylists and the configured allowlist."""
    guard = allowlist if isinstance(allowlist, TargetAllowlist) else TargetAllowlist(allowlist)
    return guard.validate(url, resolve_dns=resolve_dns, dns_resolver=dns_resolver)
