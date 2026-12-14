"""Principals, tokens and scopes (BACKEND_PLAN step 11).

API tokens are `maef_<32 random bytes, urlsafe>` and worker credentials `maefw_<...>`. They are shown
once at creation; the ledger stores only their sha256. Verification looks the hash up, then compares
it in constant time. `admin` implies every scope. Nothing here logs or returns a token after issue.
"""

import hashlib
import hmac
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .ledger import Ledger
from .project import project_root

API_PREFIX = "maef_"
WORKER_PREFIX = "maefw_"

SCOPE_READ = "read"
SCOPE_RUNS = "runs:write"
SCOPE_DECISIONS = "decisions:write"
SCOPE_EXPERIMENTS = "experiments:write"
SCOPE_AUTHORING = "authoring"
SCOPE_ADMIN = "admin"
SCOPES = (SCOPE_READ, SCOPE_RUNS, SCOPE_DECISIONS, SCOPE_EXPERIMENTS, SCOPE_AUTHORING, SCOPE_ADMIN)

DEV_PRINCIPAL = "dev-unauthenticated"
ANONYMOUS = "anonymous"

MISSING_TOKEN_HINT = "Set MAEF_API_TOKEN (create one with `maef admin token create`)."  # noqa: S105  user-facing hint text, not a secret


class AuthError(ValueError):
    pass


@dataclass(frozen=True)
class Principal:
    name: str  # token:<id> | dev-unauthenticated | anonymous
    scopes: frozenset[str]

    def allows(self, scope: str) -> bool:
        return SCOPE_ADMIN in self.scopes or scope in self.scopes


def parse_scopes(text: str) -> tuple[str, ...]:
    scopes = tuple(dict.fromkeys(s.strip() for s in text.split(",") if s.strip()))
    unknown = [s for s in scopes if s not in SCOPES]
    if not scopes or unknown:
        raise AuthError(
            f"scopes must be a comma list of: {', '.join(SCOPES)}"
            + (f" (unknown: {', '.join(unknown)})" if unknown else "")
        )
    return scopes


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


MAX_TTL_DAYS = 3650
_TTL_UNITS = {"m": 60, "h": 3600, "d": 86400}
_TTL_RE = re.compile(r"([0-9]{1,6})([mhd])")


def parse_ttl(text: str) -> timedelta:
    """`90m`, `12h` or `30d` -> timedelta. Anything else (zero, negative, unknown unit, > 10 years) is an error."""
    match = _TTL_RE.fullmatch(text.strip())
    seconds = int(match.group(1)) * _TTL_UNITS[match.group(2)] if match else 0
    if seconds <= 0 or seconds > MAX_TTL_DAYS * 86400:
        raise AuthError(f"ttl must look like 90m, 12h or 30d (at most {MAX_TTL_DAYS}d), not {text!r}")
    return timedelta(seconds=seconds)


def _expired(expires_at: str | None, at: datetime) -> bool:
    """No expiry means never. An unparseable or naive timestamp counts as expired (fail closed)."""
    if expires_at is None:
        return False
    try:
        moment = datetime.fromisoformat(expires_at)
    except ValueError:
        return True
    return moment.tzinfo is None or moment <= at


def issue_api_token(
    ledger: Ledger, name: str, scopes: tuple[str, ...], ttl: timedelta | None = None
) -> tuple[str, str]:
    """-> (token id, token). The token is returned once; only its hash is stored. `ttl` sets `expires_at`."""
    if not name.strip():
        raise AuthError("name must not be empty")
    token = new_token(API_PREFIX)
    expires_at = None if ttl is None else (datetime.now(UTC) + ttl).isoformat(timespec="milliseconds")
    return ledger.register_api_token(name.strip(), scopes, hash_token(token), expires_at), token


def issue_worker_credential(ledger: Ledger, worker_id: str) -> str:
    if not worker_id.strip() or len(worker_id) > 200:
        raise AuthError("worker id must be 1-200 characters")
    token = new_token(WORKER_PREFIX)
    ledger.register_worker_credential(worker_id, hash_token(token))
    return token


# Exactly `Bearer <token>`: capital B, one space, nothing after the token. The charset is what
# `secrets.token_urlsafe` issues; the length cap only bounds what a hostile client can make us hash.
_BEARER_RE = re.compile(r"Bearer ([A-Za-z0-9_-]{1,200})")


def bearer(authorization: str | None) -> str | None:
    match = _BEARER_RE.fullmatch(authorization or "")
    return match.group(1) if match else None


def verify_api_token(ledger: Ledger, token: str | None) -> Principal | None:
    if not token or not token.startswith(API_PREFIX):
        return None
    digest = hash_token(token)
    row = ledger.api_token_by_hash(digest)
    if row is None or not hmac.compare_digest(row["token_hash"], digest):
        return None
    if _expired(row.get("expires_at"), datetime.now(UTC)):
        return None  # same outcome as a revoked or unknown token: no oracle
    return Principal(f"token:{row['id']}", frozenset(row["scopes"]))


def verify_worker_token(ledger: Ledger, token: str | None) -> str | None:
    """The worker_id the credential belongs to, or None."""
    if not token or not token.startswith(WORKER_PREFIX):
        return None
    digest = hash_token(token)
    row = ledger.worker_by_hash(digest)
    if row is None or not hmac.compare_digest(row["token_hash"], digest):
        return None
    return row["worker_id"]


def local_ledger() -> Ledger:
    """The ledger the API uses (MAEF_DB), opened directly: the bootstrap CLI is the root of trust."""
    return Ledger.open(os.environ.get("MAEF_DB") or project_root() / "runs" / "maef.db")


# --- Rate limits (per process) ---


def env_positive_int(name: str, default: int) -> int:
    """A positive integer from the environment; unset, malformed or non-positive falls back to `default`."""
    try:
        value = int((os.environ.get(name) or "").strip())
    except ValueError:
        return default
    return value if value > 0 else default


class WindowLimiter:
    """Fixed-window counter per key, thread-safe, in memory (so per process, not per deployment).

    `hit` returns None when the request is allowed, else the whole seconds until the window ends
    (the `Retry-After`). Rejections are only counted: `drain` hands back one `(key, rejected)` per key
    whose window has ended with rejections, so a flood leaves one audit row per key per window.
    Keys are bounded: at `max_keys` expired windows are dropped, then the oldest one.
    """

    def __init__(
        self,
        limit: int,
        window: float = 60.0,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.limit, self.window, self.max_keys, self._clock = limit, window, max_keys, clock
        self._lock = threading.Lock()
        self._entries: dict[str, list[float]] = {}  # key -> [window start, count, rejected]
        self._done: list[tuple[str, int]] = []
        self._next_sweep = 0.0

    def _close(self, key: str) -> None:
        entry = self._entries.pop(key)
        if entry[2]:
            self._done.append((key, int(entry[2])))

    def _entry(self, key: str, now: float) -> list[float]:
        entry = self._entries.get(key)
        if entry is not None and now - entry[0] >= self.window:
            self._close(key)
            entry = None
        if entry is None:
            if len(self._entries) >= self.max_keys:
                self._sweep(now)
                while len(self._entries) >= self.max_keys:
                    self._close(next(iter(self._entries)))
            entry = self._entries[key] = [now, 0.0, 0.0]
        return entry

    def _sweep(self, now: float) -> None:
        for key in [k for k, e in self._entries.items() if now - e[0] >= self.window]:
            self._close(key)

    def _retry_after(self, entry: list[float], now: float) -> int:
        return max(1, math.ceil(entry[0] + self.window - now))

    def hit(self, key: str) -> int | None:
        """Count one request; the retry delay when over the limit, else None."""
        now = self._clock()
        with self._lock:
            entry = self._entry(key, now)
            if entry[1] >= self.limit:
                entry[2] += 1
                return self._retry_after(entry, now)
            entry[1] += 1
            return None

    def blocked(self, key: str) -> int | None:
        """Without counting a hit: the retry delay if `key` is already at its limit (the attempt is
        counted as rejected), else None."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or now - entry[0] >= self.window or entry[1] < self.limit:
                return None
            entry[2] += 1
            return self._retry_after(entry, now)

    def drain(self) -> list[tuple[str, int]]:
        """Closed windows with rejections, each once. Sweeps at most once a second."""
        now = self._clock()
        with self._lock:
            if now >= self._next_sweep:
                self._sweep(now)
                self._next_sweep = now + 1.0
            done, self._done = self._done[: self.max_keys], self._done[self.max_keys :]
            return done

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()
            self._done.clear()
            self._next_sweep = 0.0


# --- Bind guard ---

ALLOW_INSECURE_BIND_ENV = "MAEF_ALLOW_INSECURE_BIND"


def is_loopback_bind(host: str) -> bool:
    from ipaddress import ip_address

    name = host.strip().removeprefix("[").removesuffix("]").removeprefix("::ffff:")
    if name == "localhost":
        return True
    try:
        return ip_address(name).is_loopback
    except ValueError:
        return False


def check_bind(host: str, *, tls: bool, environ: Mapping[str, str] | None = None) -> None:
    """Refuse a non-loopback bind without TLS unless MAEF_ALLOW_INSECURE_BIND=1 (AuthError)."""
    env = os.environ if environ is None else environ
    if is_loopback_bind(host) or tls or env.get(ALLOW_INSECURE_BIND_ENV) == "1":
        return
    raise AuthError(
        f"refusing to listen on {host} without TLS: bearer tokens would cross the network in clear text. "
        f"Pass --ssl-certfile and --ssl-keyfile, terminate TLS in front and set {ALLOW_INSECURE_BIND_ENV}=1, "
        "or bind to 127.0.0.1."
    )
