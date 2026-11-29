"""Durable multi-job scheduler foundation (opt-in, phase 1).

This module is intentionally standard-library only (``psutil`` is imported lazily by
the default resource probe) so it can be tested and reasoned about in isolation.

What it provides
----------------
* ``JobStore`` - a transactional SQLite registry: explicit job IDs, idempotency keys,
  dependency graph with cycle validation, priority, atomic claims with leases and
  heartbeats, stale-lease reconciliation, durable attempt records, cancellation and an
  immutable per-job deadline (enforced by a database trigger, not only by code).
* Provider-aware adaptive concurrency (AIMD, bounded by an explicitly configured
  ceiling), persistent cooldowns, Retry-After handling and a failure classifier that
  separates transient, rate-limit, authentication, credit and permanent failures.
* Resource-claim policy. Shared PC input (mouse/keyboard, the visible browser profile
  and the interactive Blender bridge) is always an exclusive claim. A job without a
  confined workspace is "unconfined" and receives the global exclusive claim, so it
  never runs beside anything else. Parallelism is only possible between jobs that
  declare confined, non-overlapping workspaces and non-conflicting resources.
* ``Dispatcher`` - a bounded thread dispatcher with heartbeats, a resource guard and
  event/next-deadline driven waiting (no busy loop).
* ``LegacyActorLease`` - the adapter the existing single-agent supervisor uses (only
  when ``scheduler.enabled`` is true) to hold the global/PC-input lease for the whole
  lifetime of a legacy desktop actor.

What it deliberately does not do
--------------------------------
* It does not call model providers or hold credentials. Provider identity is a
  configured name with one concurrency ceiling; account/key pools are rejected.
* Confinement is a scheduling declaration, not an OS sandbox. Executors must honor
  their workspace; the shell tool remains able to write anywhere.
* It does not make the legacy actor concurrent. ``agent.ACTIVE`` still allows one
  legacy task at a time; this module only records and enforces its exclusive lease.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

SCHEMA_VERSION = 1
DATABASE_NAME = "scheduler.sqlite3"

# ---------------------------------------------------------------------------
# States and transitions
# ---------------------------------------------------------------------------

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
EXPIRED = "expired"
BLOCKED = "blocked"  # an upstream dependency did not succeed

STATES = frozenset({QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED, EXPIRED, BLOCKED})
TERMINAL = frozenset({SUCCEEDED, FAILED, CANCELLED, EXPIRED, BLOCKED})
TRANSITIONS = {
    QUEUED: frozenset({RUNNING, CANCELLED, EXPIRED, BLOCKED}),
    RUNNING: frozenset({QUEUED, SUCCEEDED, FAILED, CANCELLED, EXPIRED}),
    **{state: frozenset() for state in TERMINAL},
}
UNSUCCESSFUL_TERMINAL = TERMINAL - {SUCCEEDED}

MAX_DEADLINE_HORIZON_SECONDS = 30 * 86400
MAX_RETRY_AFTER_SECONDS = 6 * 3600
MAX_PAYLOAD_BYTES = 1_000_000
CANDIDATE_SCAN_LIMIT = 500


class SchedulerError(RuntimeError):
    """Base class for scheduler contract violations."""


class IdempotencyConflict(SchedulerError):
    """An idempotency key or job ID was reused for a different request."""


class DependencyError(SchedulerError, ValueError):
    """A dependency is unknown or invalid."""


class DependencyCycle(DependencyError):
    def __init__(self, cycle):
        self.cycle = list(cycle)
        super().__init__("Dependency cycle: " + " -> ".join(self.cycle))


class InvalidTransition(SchedulerError):
    pass


class LeaseLost(SchedulerError):
    """The caller no longer owns the job lease; it must stop and not write results."""


def check_transition(old: str, new: str) -> None:
    if old not in STATES or new not in STATES:
        raise InvalidTransition(f"Unknown job state: {old!r} -> {new!r}")
    if new not in TRANSITIONS[old]:
        raise InvalidTransition(f"Job state {old!r} cannot become {new!r}.")


# ---------------------------------------------------------------------------
# Failure classification, Retry-After and backoff
# ---------------------------------------------------------------------------

TRANSIENT = "transient"
RATE_LIMITED = "rate_limited"
AUTH = "auth"
CREDIT = "credit"
PERMANENT = "permanent"
LEASE_LOST = "lease_lost"
CANCELLED_FAILURE = "cancelled"

FAILURE_CATEGORIES = frozenset(
    {TRANSIENT, RATE_LIMITED, AUTH, CREDIT, PERMANENT, LEASE_LOST, CANCELLED_FAILURE}
)
PROVIDER_BLOCKING = frozenset({AUTH, CREDIT})

_CREDIT_TEXT = (
    "insufficient_quota",
    "insufficient quota",
    "insufficient credit",
    "credit balance",
    "out of credits",
    "exceeded your current quota",
    "billing",
    "payment required",
)
_AUTH_TEXT = (
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "unauthorized",
    "unauthenticated",
    "authentication",
    "permission denied",
    "permission_denied",
    "forbidden",
    "access denied",
)
_RATE_TEXT = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "resource_exhausted",
    "requests per minute",
    "tokens per minute",
)
_PERMANENT_TEXT = (
    "context length",
    "context window",
    "maximum context",
    "invalid_request",
    "invalid request",
    "model not found",
    "unsupported",
    "validation error",
)
_HTTP_STATUS = re.compile(r"\bhttp\s*(?:status\s*)?(\d{3})\b")
_RETRY_HINT = re.compile(
    r"(?:retry|try again)\D{0,20}?(\d+(?:\.\d+)?)\s*"
    r"(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?)?\b"
)


@dataclass(frozen=True)
class Failure:
    category: str
    message: str = ""
    status: int | None = None
    retry_after: float | None = None

    def __post_init__(self):
        if self.category not in FAILURE_CATEGORIES:
            raise ValueError(f"Unknown failure category: {self.category!r}")

    @property
    def retryable(self) -> bool:
        return self.category in {TRANSIENT, RATE_LIMITED, LEASE_LOST}


class JobFailure(Exception):
    """Raise from an executor to report an already-classified failure."""

    def __init__(self, failure: Failure):
        super().__init__(failure.message or failure.category)
        self.failure = failure


class JobCancelled(JobFailure):
    """Raise from an executor after it has honored a cancellation request."""

    def __init__(self, message="cancelled"):
        super().__init__(Failure(CANCELLED_FAILURE, message))


def parse_retry_after(value, now: float | None = None) -> float | None:
    """Parse an HTTP Retry-After value (delta-seconds or HTTP-date), bounded."""
    if value is None:
        return None
    now = time.time() if now is None else now
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = moment.timestamp() - now
    if not math.isfinite(seconds):
        return None
    return min(max(0.0, seconds), float(MAX_RETRY_AFTER_SECONDS))


def _retry_after_from(headers, message, now):
    lowered = {}
    try:
        for key, value in dict(headers or {}).items():
            lowered[str(key).lower()] = value
    except (TypeError, ValueError):
        lowered = {}
    if "retry-after-ms" in lowered:
        parsed = parse_retry_after(lowered["retry-after-ms"], now)
        if parsed is not None:
            return min(parsed / 1000.0, float(MAX_RETRY_AFTER_SECONDS))
    if "retry-after" in lowered:
        parsed = parse_retry_after(lowered["retry-after"], now)
        if parsed is not None:
            return parsed
    match = _RETRY_HINT.search(message)
    if match:
        amount = float(match.group(1))
        unit = (match.group(2) or "s").lower()
        if unit.startswith("ms") or unit.startswith("milli"):
            amount /= 1000.0
        elif unit.startswith("m"):
            amount *= 60.0
        return min(max(0.0, amount), float(MAX_RETRY_AFTER_SECONDS))
    return None


def classify_failure(status=None, message="", headers=None, now=None) -> Failure:
    """Classify a provider/executor failure without contacting anything.

    429 "insufficient_quota"-style responses are credit failures, not rate limits:
    retrying them cannot succeed and only wastes the provider's goodwill.
    """
    message = str(message or "")
    low = message.lower()
    if status is None:
        match = _HTTP_STATUS.search(low)
        if match:
            status = int(match.group(1))
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    retry_after = _retry_after_from(headers, low, now)
    credit = any(text in low for text in _CREDIT_TEXT)

    if status == 402 or (credit and status in (None, 400, 403, 429)):
        category = CREDIT
    elif status in (401, 403) or (status is None and any(t in low for t in _AUTH_TEXT)):
        category = AUTH
    elif status == 429 or (status is None and any(t in low for t in _RATE_TEXT)):
        category = RATE_LIMITED
    elif status in (408, 425) or (status is not None and status >= 500):
        category = TRANSIENT
    elif status is not None and 400 <= status < 500:
        category = PERMANENT
    elif status is None and any(t in low for t in _PERMANENT_TEXT):
        category = PERMANENT
    else:
        category = TRANSIENT
    return Failure(category, message[:2000], status, retry_after)


def classify_exception(error: BaseException, now=None) -> Failure:
    if isinstance(error, JobFailure):
        return error.failure
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    headers = getattr(response, "headers", None)
    text = f"{type(error).__name__}: {error}"
    if status is not None:
        return classify_failure(status, text, headers, now)
    if isinstance(error, (TimeoutError, ConnectionError)):
        return Failure(TRANSIENT, text[:2000])
    if isinstance(
        error, (ValueError, TypeError, KeyError, AttributeError, NotImplementedError)
    ):
        failure = classify_failure(None, text, None, now)
        # Programming/data errors repeat deterministically unless the text names an
        # explicit transport or provider condition.
        if failure.category == TRANSIENT and not _HTTP_STATUS.search(text.lower()):
            return Failure(PERMANENT, text[:2000])
        return failure
    if isinstance(error, OSError):
        return Failure(TRANSIENT, text[:2000])
    return classify_failure(None, text, None, now)


def backoff_delay(failures: int, base: float, cap: float, rng=random) -> float:
    """Exponential backoff with equal jitter; never zero, never above ``cap``."""
    failures = max(1, int(failures))
    ceiling = min(float(cap), float(base) * (2 ** min(failures - 1, 30)))
    ceiling = max(ceiling, 0.001)
    return ceiling / 2 + rng.uniform(0, ceiling / 2)


# ---------------------------------------------------------------------------
# Resource claims
# ---------------------------------------------------------------------------

EXCLUSIVE = "exclusive"
SHARED = "shared"
GLOBAL = "*"
PC_INPUT = "pc:input"
BROWSER_PROFILE = "app:browser-profile"
BLENDER_BRIDGE = "app:blender-bridge"

# Capability groups (see runtime_policy.GROUPS) and the shared state they touch.
# "extra" MCP servers have unknown authority and are therefore unconfined.
CAPABILITY_CLAIMS = {
    "core": (),
    "media": (),
    "desktop": (PC_INPUT,),
    "web": (PC_INPUT, BROWSER_PROFILE),
    "browser": (PC_INPUT, BROWSER_PROFILE),
    "blender": (PC_INPUT, BLENDER_BRIDGE),
    "extra": (GLOBAL,),
}
_RESOURCE_KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}:[^\x00-\x1f]{1,1024}")


def normalize_path(value) -> str:
    text = str(value)
    if any(ord(char) < 32 for char in text):
        raise ValueError("Resource path contains a control character.")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError(f"Resource path must be absolute: {text!r}")
    return os.path.normcase(str(path.resolve()))


def confined_workspace(value) -> str:
    """Normalize a confined workspace; filesystem roots are not confinement."""
    normalized = normalize_path(value)
    if Path(normalized) == Path(Path(normalized).anchor):
        raise ValueError("A filesystem root cannot be a confined workspace.")
    return normalized


def resource_claim(key, mode=EXCLUSIVE) -> dict:
    if mode not in (EXCLUSIVE, SHARED):
        raise ValueError("Resource mode must be 'exclusive' or 'shared'.")
    key = str(key)
    if key == GLOBAL:
        if mode != EXCLUSIVE:
            raise ValueError("The global claim is always exclusive.")
        return {"key": GLOBAL, "mode": EXCLUSIVE}
    if key.startswith("path:"):
        return {"key": "path:" + normalize_path(key[5:]), "mode": mode}
    if not _RESOURCE_KEY.fullmatch(key):
        raise ValueError(f"Invalid resource key: {key!r}")
    return {"key": key, "mode": mode}


def repository_write(path) -> dict:
    """Exclusive claim for writes, git index changes, or builds in a repository."""
    return resource_claim("path:" + str(path), EXCLUSIVE)


def path_read(path) -> dict:
    return resource_claim("path:" + str(path), SHARED)


def _within(child: str, parent: str) -> bool:
    prefix = parent.rstrip("\\/") + os.sep
    return child.startswith(prefix)


def claims_overlap(a: str, b: str) -> bool:
    if a == GLOBAL or b == GLOBAL:
        return True
    if a.startswith("path:") and b.startswith("path:"):
        left, right = a[5:], b[5:]
        return left == right or _within(left, right) or _within(right, left)
    return a == b


def claims_conflict(a: dict, b: dict) -> bool:
    return claims_overlap(a["key"], b["key"]) and EXCLUSIVE in (a["mode"], b["mode"])


def effective_claims(workspace=None, resources=(), capabilities=()) -> list[dict]:
    """Apply the explicit parallel-safety policy to a job's declarations."""
    claims = []
    if workspace is None:
        claims.append(resource_claim(GLOBAL))
    else:
        claims.append(resource_claim("path:" + confined_workspace(workspace)))
    if isinstance(capabilities, str):
        capabilities = [capabilities]
    for capability in capabilities:
        if capability not in CAPABILITY_CLAIMS:
            raise ValueError(f"Unknown capability: {capability!r}")
        claims.extend(resource_claim(key) for key in CAPABILITY_CLAIMS[capability])
    if isinstance(resources, (str, dict)):
        resources = [resources]
    for item in resources:
        if isinstance(item, dict):
            unknown = set(item) - {"key", "mode"}
            if unknown:
                raise ValueError(f"Unknown resource fields: {sorted(unknown)}")
            claims.append(resource_claim(item.get("key", ""), item.get("mode", EXCLUSIVE)))
        else:
            claims.append(resource_claim(item))
    merged: dict[str, dict] = {}
    for item in claims:
        if item["key"] not in merged or item["mode"] == EXCLUSIVE:
            merged[item["key"]] = item
    return [merged[key] for key in sorted(merged)]


# ---------------------------------------------------------------------------
# Dependency graphs
# ---------------------------------------------------------------------------


def find_cycle(graph: dict) -> list | None:
    """Return one cycle path in ``{node: dependencies}``, or None."""
    color: dict = {}
    for root in sorted(graph):
        if color.get(root):
            continue
        color[root] = 1
        path = [root]
        stack = [(root, iter(sorted(graph.get(root, ()))))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                color[node] = 2
                stack.pop()
                path.pop()
                continue
            state = color.get(child, 0)
            if state == 1:
                return path[path.index(child) :] + [child]
            if state == 0:
                color[child] = 1
                path.append(child)
                stack.append((child, iter(sorted(graph.get(child, ())))))
    return None


def topological_order(graph: dict) -> list:
    """Dependencies-first order of ``graph`` nodes (external dependencies ignored)."""
    cycle = find_cycle(graph)
    if cycle:
        raise DependencyCycle(cycle)
    pending = {node: {d for d in deps if d in graph} for node, deps in graph.items()}
    dependents: dict = {node: [] for node in graph}
    for node, deps in pending.items():
        for dep in deps:
            dependents[dep].append(node)
    ready = sorted(node for node, deps in pending.items() if not deps)
    order = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        for child in dependents[node]:
            pending[child].discard(node)
            if not pending[child]:
                ready.append(child)
        ready.sort()
    return order


# ---------------------------------------------------------------------------
# Configuration (opt-in ``scheduler`` object in config.json)
# ---------------------------------------------------------------------------

DEFAULT_SCHEDULER = {
    "enabled": False,
    "max_parallel_jobs": 2,
    "lease_seconds": 120,
    "heartbeat_seconds": 30,
    "max_attempts": 5,
    "backoff_base_seconds": 5,
    "backoff_max_seconds": 900,
    "provider_cooldown_max_seconds": 3600,
    "max_idle_poll_seconds": 30,
    "resource_guard": {
        "min_free_memory_mb": 1024,
        "min_free_disk_mb": 2048,
        "max_cpu_percent": 95,
    },
    "providers": {},
    # Phase 2: opt-in role-aware workers (see supervision.py). Requires enabled=true.
    "multi_agent": {
        "enabled": False,
        "max_subtasks": 6,
        "max_steps": 24,
        "job_timeout_seconds": 1800,
        "review": True,
        "max_active_runs": 4,
        # Phase 3: bounded review -> repair cycles per subtask (0 = review only).
        "max_repair_cycles": 0,
        # Phase 3: explicit user backlog runs (mode "backlog").
        "max_backlog_items": 24,
        "backlog_window": 2,
    },
}
_CREDENTIAL_FIELDS = {
    "api_key",
    "api_keys",
    "key",
    "keys",
    "token",
    "tokens",
    "secret",
    "secrets",
    "credential",
    "credentials",
    "account",
    "accounts",
    "password",
}
_PROVIDER_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_KIND = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _int_range(value, low, high, name):
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(f"{name} must be an integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be an integer.") from error
    if not low <= parsed <= high:
        raise ValueError(f"{name} must be between {low} and {high}.")
    return parsed


def _finite(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be a number.") from error
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite.")
    return parsed


def validate_scheduler_config(raw=None, default_provider=None) -> dict:
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise ValueError("scheduler must be an object.")
    unknown = set(raw) - set(DEFAULT_SCHEDULER)
    if unknown & _CREDENTIAL_FIELDS:
        raise ValueError("scheduler settings must not contain credentials or accounts.")
    if unknown:
        raise ValueError(f"Unknown scheduler settings: {sorted(unknown)}")
    cfg = {**DEFAULT_SCHEDULER, **raw}
    if not isinstance(cfg["enabled"], bool):
        raise ValueError("scheduler.enabled must be true or false.")
    cfg["max_parallel_jobs"] = _int_range(cfg["max_parallel_jobs"], 1, 16, "scheduler.max_parallel_jobs")
    cfg["lease_seconds"] = _int_range(cfg["lease_seconds"], 15, 3600, "scheduler.lease_seconds")
    cfg["heartbeat_seconds"] = _int_range(cfg["heartbeat_seconds"], 1, 1800, "scheduler.heartbeat_seconds")
    if cfg["heartbeat_seconds"] * 2 > cfg["lease_seconds"]:
        raise ValueError("scheduler.heartbeat_seconds must be at most half of lease_seconds.")
    cfg["max_attempts"] = _int_range(cfg["max_attempts"], 1, 50, "scheduler.max_attempts")
    cfg["backoff_base_seconds"] = _int_range(cfg["backoff_base_seconds"], 1, 3600, "scheduler.backoff_base_seconds")
    cfg["backoff_max_seconds"] = _int_range(cfg["backoff_max_seconds"], 1, 86400, "scheduler.backoff_max_seconds")
    if cfg["backoff_max_seconds"] < cfg["backoff_base_seconds"]:
        raise ValueError("scheduler.backoff_max_seconds must be >= backoff_base_seconds.")
    cfg["provider_cooldown_max_seconds"] = _int_range(
        cfg["provider_cooldown_max_seconds"], 1, 86400, "scheduler.provider_cooldown_max_seconds"
    )
    cfg["max_idle_poll_seconds"] = _int_range(cfg["max_idle_poll_seconds"], 1, 300, "scheduler.max_idle_poll_seconds")

    guard = cfg["resource_guard"]
    if not isinstance(guard, dict):
        raise ValueError("scheduler.resource_guard must be an object.")
    unknown = set(guard) - set(DEFAULT_SCHEDULER["resource_guard"])
    if unknown:
        raise ValueError(f"Unknown scheduler.resource_guard settings: {sorted(unknown)}")
    guard = {**DEFAULT_SCHEDULER["resource_guard"], **guard}
    cfg["resource_guard"] = {
        "min_free_memory_mb": _int_range(guard["min_free_memory_mb"], 0, 1_048_576, "min_free_memory_mb"),
        "min_free_disk_mb": _int_range(guard["min_free_disk_mb"], 0, 16_777_216, "min_free_disk_mb"),
        "max_cpu_percent": _int_range(guard["max_cpu_percent"], 1, 100, "max_cpu_percent"),
    }

    providers = cfg["providers"]
    if not isinstance(providers, dict):
        raise ValueError("scheduler.providers must be an object.")
    normalized = {}
    for name, spec in providers.items():
        name = str(name).lower()
        if not _PROVIDER_NAME.fullmatch(name):
            raise ValueError(f"Invalid scheduler provider name: {name!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"scheduler.providers.{name} must be an object.")
        if set(spec) & _CREDENTIAL_FIELDS:
            raise ValueError(
                f"scheduler.providers.{name} must not contain credentials or account "
                "pools; one provider identity has one concurrency ceiling."
            )
        unknown = set(spec) - {"max_concurrency", "allowed"}
        if unknown:
            raise ValueError(f"Unknown scheduler.providers.{name} settings: {sorted(unknown)}")
        allowed = spec.get("allowed", True)
        if not isinstance(allowed, bool):
            raise ValueError(f"scheduler.providers.{name}.allowed must be true or false.")
        normalized[name] = {
            "max_concurrency": _int_range(spec.get("max_concurrency", 1), 1, 8, f"scheduler.providers.{name}.max_concurrency"),
            "allowed": allowed,
        }
    if default_provider:
        default_provider = str(default_provider).lower()
        if _PROVIDER_NAME.fullmatch(default_provider):
            normalized.setdefault(default_provider, {"max_concurrency": 1, "allowed": True})
    cfg["providers"] = normalized

    agents = cfg["multi_agent"]
    if not isinstance(agents, dict):
        raise ValueError("scheduler.multi_agent must be an object.")
    if set(agents) & _CREDENTIAL_FIELDS:
        raise ValueError("scheduler.multi_agent must not contain credentials or accounts.")
    unknown = set(agents) - set(DEFAULT_SCHEDULER["multi_agent"])
    if unknown:
        raise ValueError(f"Unknown scheduler.multi_agent settings: {sorted(unknown)}")
    agents = {**DEFAULT_SCHEDULER["multi_agent"], **agents}
    for name in ("enabled", "review"):
        if not isinstance(agents[name], bool):
            raise ValueError(f"scheduler.multi_agent.{name} must be true or false.")
    cfg["multi_agent"] = {
        "enabled": agents["enabled"],
        "review": agents["review"],
        "max_subtasks": _int_range(agents["max_subtasks"], 1, 12, "scheduler.multi_agent.max_subtasks"),
        "max_steps": _int_range(agents["max_steps"], 4, 200, "scheduler.multi_agent.max_steps"),
        "job_timeout_seconds": _int_range(
            agents["job_timeout_seconds"], 60, 86400, "scheduler.multi_agent.job_timeout_seconds"
        ),
        "max_active_runs": _int_range(agents["max_active_runs"], 1, 32, "scheduler.multi_agent.max_active_runs"),
        "max_repair_cycles": _int_range(
            agents["max_repair_cycles"], 0, 3, "scheduler.multi_agent.max_repair_cycles"
        ),
        "max_backlog_items": _int_range(
            agents["max_backlog_items"], 1, 100, "scheduler.multi_agent.max_backlog_items"
        ),
        "backlog_window": _int_range(agents["backlog_window"], 1, 8, "scheduler.multi_agent.backlog_window"),
    }
    return cfg


def scheduler_config(settings_dict) -> dict | None:
    """Validated scheduler settings when explicitly enabled, otherwise None."""
    if not isinstance(settings_dict, dict) or settings_dict.get("scheduler") is None:
        return None
    cfg = validate_scheduler_config(settings_dict["scheduler"], settings_dict.get("provider"))
    return cfg if cfg["enabled"] else None


def database_path(data_root) -> Path:
    return Path(data_root) / "State" / DATABASE_NAME


# ---------------------------------------------------------------------------
# Durable store
# ---------------------------------------------------------------------------

_STATE_SQL = ", ".join(repr(state) for state in sorted(STATES))
_TERMINAL_SQL = ", ".join(repr(state) for state in sorted(TERMINAL))
_UNSUCCESSFUL_SQL = ", ".join(repr(state) for state in sorted(UNSUCCESSFUL_TERMINAL))

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    spec_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    provider TEXT,
    workspace TEXT,
    claims TEXT NOT NULL,
    priority INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ({_STATE_SQL})),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    not_before REAL NOT NULL,
    deadline REAL NOT NULL,
    max_attempts INTEGER NOT NULL CHECK(max_attempts >= 1),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_token TEXT,
    lease_expires_at REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    cancel_reason TEXT,
    last_error TEXT,
    last_error_category TEXT,
    result TEXT,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(state, priority DESC, created_at, id);
CREATE TABLE IF NOT EXISTS job_deps(
    job_id TEXT NOT NULL REFERENCES jobs(id),
    depends_on TEXT NOT NULL REFERENCES jobs(id),
    PRIMARY KEY(job_id, depends_on),
    CHECK(job_id <> depends_on)
);
CREATE INDEX IF NOT EXISTS job_deps_reverse ON job_deps(depends_on);
CREATE TABLE IF NOT EXISTS attempts(
    job_id TEXT NOT NULL REFERENCES jobs(id),
    attempt_no INTEGER NOT NULL,
    lease_token TEXT NOT NULL UNIQUE,
    worker TEXT NOT NULL,
    claimed_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    finished_at REAL,
    outcome TEXT,
    error_category TEXT,
    error TEXT,
    retry_after REAL,
    PRIMARY KEY(job_id, attempt_no)
);
CREATE TABLE IF NOT EXISTS providers(
    name TEXT PRIMARY KEY,
    allowed INTEGER NOT NULL,
    max_concurrency INTEGER NOT NULL,
    current_limit INTEGER NOT NULL,
    success_streak INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    cooldown_until REAL NOT NULL DEFAULT 0,
    blocked_reason TEXT,
    blocked_at REAL,
    updated_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS jobs_identity_immutable
BEFORE UPDATE OF id, idempotency_key, spec_hash, kind, payload, provider, workspace,
    claims, deadline, created_at, max_attempts ON jobs
WHEN NEW.id IS NOT OLD.id OR NEW.idempotency_key IS NOT OLD.idempotency_key
    OR NEW.spec_hash IS NOT OLD.spec_hash OR NEW.kind IS NOT OLD.kind
    OR NEW.payload IS NOT OLD.payload OR NEW.provider IS NOT OLD.provider
    OR NEW.workspace IS NOT OLD.workspace OR NEW.claims IS NOT OLD.claims
    OR NEW.deadline IS NOT OLD.deadline OR NEW.created_at IS NOT OLD.created_at
    OR NEW.max_attempts IS NOT OLD.max_attempts
BEGIN SELECT RAISE(ABORT, 'job identity and deadline are immutable'); END;
CREATE TRIGGER IF NOT EXISTS jobs_terminal_final
BEFORE UPDATE OF state ON jobs
WHEN OLD.state IN ({_TERMINAL_SQL}) AND NEW.state IS NOT OLD.state
BEGIN SELECT RAISE(ABORT, 'terminal job state is final'); END;
"""


@dataclass(frozen=True)
class Lease:
    job_id: str
    token: str
    attempt_no: int
    worker: str
    kind: str
    payload: object
    provider: str | None
    workspace: str | None
    claims: tuple
    deadline: float
    lease_expires_at: float


@dataclass(frozen=True)
class HeartbeatResult:
    ok: bool
    cancel_requested: bool = False
    reason: str = ""
    lease_expires_at: float | None = None


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class JobStore:
    """Transactional job registry. Every mutating call is one IMMEDIATE transaction.

    A connection is opened per operation, which keeps the store safe to use from
    several threads and processes and leaves no handle open between calls (Windows
    cannot delete or replace an open database file).
    """

    def __init__(self, path, *, config=None, clock=time.time, rng=None, busy_timeout=30.0):
        self.path = Path(path)
        self.config = config if config is not None else validate_scheduler_config({})
        self.clock = clock
        self.rng = rng or random.Random()
        self.busy_timeout = float(busy_timeout)
        self.lease_seconds = float(self.config["lease_seconds"])
        self.max_parallel = int(self.config["max_parallel_jobs"])
        self.max_attempts = int(self.config["max_attempts"])
        self.backoff_base = float(self.config["backoff_base_seconds"])
        self.backoff_max = float(self.config["backoff_max_seconds"])
        self.cooldown_max = float(self.config["provider_cooldown_max_seconds"])
        self.providers = dict(self.config["providers"])
        self._initialize()

    # -- connection management -------------------------------------------------

    def _open(self):
        conn = sqlite3.connect(str(self.path), timeout=self.busy_timeout, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextlib.contextmanager
    def _tx(self, write=True):
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def _initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._open()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
        finally:
            conn.close()
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif int(row["value"]) > SCHEMA_VERSION:
                raise SchedulerError(
                    f"Scheduler database schema {row['value']} is newer than this code "
                    f"({SCHEMA_VERSION}); refusing to downgrade it."
                )
            self._sync_providers(conn, self.clock())

    def _sync_providers(self, conn, now):
        for name, spec in self.providers.items():
            conn.execute(
                """INSERT INTO providers(name, allowed, max_concurrency, current_limit, updated_at)
                   VALUES(?, ?, ?, 1, ?)
                   ON CONFLICT(name) DO UPDATE SET
                       allowed=excluded.allowed,
                       max_concurrency=excluded.max_concurrency,
                       current_limit=MAX(1, MIN(providers.current_limit, excluded.max_concurrency)),
                       updated_at=excluded.updated_at""",
                (name, int(spec["allowed"]), int(spec["max_concurrency"]), now),
            )
        # Permission is configuration: a provider removed from config is not allowed.
        names = sorted(self.providers)
        if names:
            marks = ",".join("?" for _ in names)
            conn.execute(
                f"UPDATE providers SET allowed=0, updated_at=? WHERE name NOT IN ({marks})",
                (now, *names),
            )
        else:
            conn.execute("UPDATE providers SET allowed=0, updated_at=?", (now,))

    # -- submission ---------------------------------------------------------------

    def submit(self, kind, payload=None, *, idempotency_key, deadline, **options) -> str:
        return self.submit_many(
            [{"kind": kind, "payload": payload, "idempotency_key": idempotency_key, "deadline": deadline, **options}]
        )[0]

    def _prepare(self, spec, now):
        allowed = {
            "kind", "payload", "idempotency_key", "deadline", "job_id", "depends_on",
            "priority", "provider", "workspace", "resources", "capabilities",
            "max_attempts", "not_before",
        }
        unknown = set(spec) - allowed
        if unknown:
            raise ValueError(f"Unknown job fields: {sorted(unknown)}")
        kind = str(spec.get("kind") or "")
        if not _KIND.fullmatch(kind):
            raise ValueError(f"Invalid job kind: {kind!r}")
        key = spec.get("idempotency_key")
        if not isinstance(key, str) or not 1 <= len(key) <= 256 or any(ord(c) < 32 for c in key):
            raise ValueError("idempotency_key must be 1-256 printable characters.")
        explicit = spec.get("job_id") is not None
        job_id = str(spec["job_id"]) if explicit else uuid.uuid4().hex
        if not _JOB_ID.fullmatch(job_id):
            raise ValueError(f"Invalid job ID: {job_id!r}")
        try:
            payload_text = _json(spec.get("payload") if spec.get("payload") is not None else {})
        except (TypeError, ValueError) as error:
            raise ValueError("Job payload must be finite JSON data.") from error
        if len(payload_text.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("Job payload is too large; store large inputs in files.")
        deadline = _finite(spec.get("deadline"), "deadline")
        if deadline <= now:
            raise ValueError("Job deadline has already passed.")
        if deadline > now + MAX_DEADLINE_HORIZON_SECONDS:
            raise ValueError("Job deadline is more than 30 days away.")
        deps = spec.get("depends_on") or ()
        if isinstance(deps, str):
            raise ValueError("depends_on must be a list of job IDs.")
        deps = sorted({str(dep) for dep in deps})
        for dep in deps:
            if not _JOB_ID.fullmatch(dep):
                raise DependencyError(f"Invalid dependency ID: {dep!r}")
        if job_id in deps:
            raise DependencyCycle([job_id, job_id])
        priority = _int_range(spec.get("priority", 0), -1000, 1000, "priority")
        provider = spec.get("provider")
        if provider is not None:
            provider = str(provider).lower()
            permission = self.providers.get(provider)
            if permission is None:
                raise ValueError(
                    f"Provider {provider!r} is not configured in scheduler.providers; "
                    "jobs may use only explicitly permitted providers."
                )
            if not permission["allowed"]:
                raise ValueError(f"Provider {provider!r} is not permitted by configuration.")
        workspace = spec.get("workspace")
        workspace = confined_workspace(workspace) if workspace is not None else None
        claims = effective_claims(workspace, spec.get("resources") or (), spec.get("capabilities") or ())
        max_attempts = _int_range(spec.get("max_attempts", self.max_attempts), 1, 50, "max_attempts")
        not_before = _finite(spec.get("not_before", now), "not_before")
        spec_hash = hashlib.sha256(
            _json(
                {
                    "kind": kind,
                    "payload": payload_text,
                    "depends_on": deps,
                    "claims": claims,
                    "workspace": workspace,
                    "provider": provider,
                }
            ).encode("utf-8")
        ).hexdigest()
        return {
            "id": job_id,
            "explicit_id": explicit,
            "idempotency_key": key,
            "spec_hash": spec_hash,
            "kind": kind,
            "payload": payload_text,
            "provider": provider,
            "workspace": workspace,
            "claims": _json(claims),
            "priority": priority,
            "not_before": not_before,
            "deadline": deadline,
            "max_attempts": max_attempts,
            "depends_on": deps,
        }

    def _insert(self, conn, job, now):
        conn.execute(
            """INSERT INTO jobs(id, idempotency_key, spec_hash, kind, payload, provider,
                   workspace, claims, priority, state, created_at, updated_at, not_before,
                   deadline, max_attempts)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)""",
            (
                job["id"], job["idempotency_key"], job["spec_hash"], job["kind"],
                job["payload"], job["provider"], job["workspace"], job["claims"],
                job["priority"], now, now, job["not_before"], job["deadline"],
                job["max_attempts"],
            ),
        )
        for dep in job["depends_on"]:
            conn.execute("INSERT INTO job_deps(job_id, depends_on) VALUES(?, ?)", (job["id"], dep))

    def submit_many(self, specs) -> list[str]:
        """Atomically submit a batch; returns IDs in input order.

        Replaying the same idempotency key with the same request returns the
        original job ID without creating anything. A different request under a used
        key, or a reused job ID, raises IdempotencyConflict.
        """
        now = self.clock()
        prepared = [self._prepare(dict(spec), now) for spec in specs]
        if len({job["id"] for job in prepared}) != len(prepared):
            raise IdempotencyConflict("Duplicate job IDs in one batch.")
        if len({job["idempotency_key"] for job in prepared}) != len(prepared):
            raise IdempotencyConflict("Duplicate idempotency keys in one batch.")
        with self._tx() as conn:
            output, fresh = [], {}
            for job in prepared:
                existing = conn.execute(
                    "SELECT id, spec_hash FROM jobs WHERE idempotency_key=?",
                    (job["idempotency_key"],),
                ).fetchone()
                if existing is not None:
                    if existing["spec_hash"] != job["spec_hash"] or (
                        job["explicit_id"] and existing["id"] != job["id"]
                    ):
                        raise IdempotencyConflict(
                            f"Idempotency key {job['idempotency_key']!r} already identifies "
                            "a different job request."
                        )
                    output.append(existing["id"])
                    continue
                if conn.execute("SELECT 1 FROM jobs WHERE id=?", (job["id"],)).fetchone():
                    raise IdempotencyConflict(f"Job ID {job['id']!r} is already used.")
                fresh[job["id"]] = job
                output.append(job["id"])
            for job in fresh.values():
                for dep in job["depends_on"]:
                    if dep not in fresh and not conn.execute(
                        "SELECT 1 FROM jobs WHERE id=?", (dep,)
                    ).fetchone():
                        raise DependencyError(f"Job {job['id']!r} depends on unknown job {dep!r}.")
            order = topological_order({jid: job["depends_on"] for jid, job in fresh.items()})
            for jid in order:
                self._insert(conn, fresh[jid], now)
            self._propagate_blocked(conn, now)
            return output

    # -- inspection ---------------------------------------------------------------

    @staticmethod
    def _row(conn, job_id):
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def get(self, job_id) -> dict | None:
        with self._tx(write=False) as conn:
            row = self._row(conn, job_id)
            if row is None:
                return None
            data = dict(row)
            data["payload"] = json.loads(data["payload"])
            data["claims"] = json.loads(data["claims"])
            data["result"] = json.loads(data["result"]) if data["result"] else None
            data["cancel_requested"] = bool(data["cancel_requested"])
            data["depends_on"] = [
                r["depends_on"]
                for r in conn.execute(
                    "SELECT depends_on FROM job_deps WHERE job_id=? ORDER BY depends_on", (job_id,)
                )
            ]
            return data

    def state(self, job_id) -> str | None:
        job = self.get(job_id)
        return job["state"] if job else None

    def attempts(self, job_id) -> list[dict]:
        with self._tx(write=False) as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM attempts WHERE job_id=? ORDER BY attempt_no", (job_id,)
                )
            ]

    def list_jobs(self, states=None, limit=200) -> list[dict]:
        limit = _int_range(limit, 1, 10000, "limit")
        with self._tx(write=False) as conn:
            if states:
                states = sorted(set(states))
                marks = ",".join("?" for _ in states)
                rows = conn.execute(
                    f"SELECT id, kind, state, priority, provider, deadline, attempt_count "
                    f"FROM jobs WHERE state IN ({marks}) ORDER BY created_at, id LIMIT ?",
                    (*states, limit),
                )
            else:
                rows = conn.execute(
                    "SELECT id, kind, state, priority, provider, deadline, attempt_count "
                    "FROM jobs ORDER BY created_at, id LIMIT ?",
                    (limit,),
                )
            return [dict(r) for r in rows]

    def provider_status(self, name) -> dict | None:
        with self._tx(write=False) as conn:
            row = conn.execute("SELECT * FROM providers WHERE name=?", (str(name).lower(),)).fetchone()
            return dict(row) if row else None

    def provider_statuses(self) -> list[dict]:
        with self._tx(write=False) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM providers ORDER BY name")]

    def state_counts(self) -> dict:
        with self._tx(write=False) as conn:
            return {
                r["state"]: int(r["n"])
                for r in conn.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")
            }

    def job_summaries(self, prefix, limit=500) -> list[dict]:
        """Jobs whose explicit ID starts with ``prefix`` (payload, result, deps parsed)."""
        prefix = str(prefix)
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", prefix):
            raise ValueError("Invalid job ID prefix.")
        limit = _int_range(limit, 1, 10000, "limit")
        pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._tx(write=False) as conn:
            rows = conn.execute(
                """SELECT id, kind, state, priority, provider, workspace, payload, deadline,
                       attempt_count, max_attempts, created_at, updated_at, finished_at,
                       lease_owner, lease_expires_at, cancel_requested, cancel_reason,
                       last_error, last_error_category, result
                   FROM jobs WHERE id LIKE ? ESCAPE '\\' ORDER BY created_at, id LIMIT ?""",
                (pattern, limit),
            ).fetchall()
            deps: dict = {}
            for r in conn.execute(
                "SELECT job_id, depends_on FROM job_deps WHERE job_id LIKE ? ESCAPE '\\' "
                "ORDER BY depends_on",
                (pattern,),
            ):
                deps.setdefault(r["job_id"], []).append(r["depends_on"])
        output = []
        for row in rows:
            data = dict(row)
            data["payload"] = json.loads(data["payload"])
            data["result"] = json.loads(data["result"]) if data["result"] else None
            data["cancel_requested"] = bool(data["cancel_requested"])
            data["depends_on"] = deps.get(data["id"], [])
            output.append(data)
        return output

    def cancel_queued(self, kind, reason="Cancelled by request.") -> int:
        """Cancel every queued job of ``kind`` (e.g. legacy leases left by a dead process)."""
        now = self.clock()
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE state='queued' AND kind=?", (str(kind),)).fetchall()
            for row in rows:
                self._finish(conn, row, CANCELLED, now, error=str(reason)[:2000], category=CANCELLED_FAILURE)
                conn.execute(
                    "UPDATE jobs SET cancel_requested=1, cancel_reason=? WHERE id=?",
                    (str(reason)[:500], row["id"]),
                )
            self._propagate_blocked(conn, now)
            return len(rows)

    def seconds_until_next_event(self) -> float | None:
        """Time until a timer-driven change could make work claimable (or None)."""
        now = self.clock()
        with self._tx(write=False) as conn:
            values = [
                conn.execute(
                    "SELECT MIN(not_before) FROM jobs WHERE state='queued' AND not_before>?", (now,)
                ).fetchone()[0],
                conn.execute(
                    "SELECT MIN(lease_expires_at) FROM jobs WHERE state='running'"
                ).fetchone()[0],
                conn.execute(
                    "SELECT MIN(deadline) FROM jobs WHERE state IN ('queued', 'running')"
                ).fetchone()[0],
                conn.execute(
                    "SELECT MIN(cooldown_until) FROM providers WHERE cooldown_until>?", (now,)
                ).fetchone()[0],
            ]
        values = [float(v) for v in values if v is not None]
        return max(0.0, min(values) - now) if values else None

    # -- state changes ------------------------------------------------------------

    def _close_attempt(self, conn, token, now, outcome, category=None, error=None, retry_after=None):
        conn.execute(
            """UPDATE attempts SET finished_at=?, outcome=?, error_category=?, error=?,
                   retry_after=? WHERE lease_token=? AND finished_at IS NULL""",
            (now, outcome, category, (error or None) and str(error)[:2000], retry_after, token),
        )

    def _finish(self, conn, row, state, now, *, error=None, category=None, result=None):
        check_transition(row["state"], state)
        cursor = conn.execute(
            """UPDATE jobs SET state=?, lease_owner=NULL, lease_token=NULL,
                   lease_expires_at=NULL, finished_at=?, updated_at=?,
                   last_error=COALESCE(?, last_error),
                   last_error_category=COALESCE(?, last_error_category),
                   result=COALESCE(?, result)
               WHERE id=? AND state=?""",
            (state, now, now, error and str(error)[:2000], category, result, row["id"], row["state"]),
        )
        if cursor.rowcount != 1:
            raise InvalidTransition(f"Job {row['id']} changed concurrently.")
        return state

    def _requeue(self, conn, row, now, delay, *, error=None, category=None):
        retry_at = now + max(0.0, float(delay))
        if retry_at >= row["deadline"]:
            return self._finish(
                conn, row, EXPIRED, now,
                error=(error or "retry") + " (next retry would exceed the immutable deadline)",
                category=category,
            )
        check_transition(row["state"], QUEUED)
        cursor = conn.execute(
            """UPDATE jobs SET state='queued', lease_owner=NULL, lease_token=NULL,
                   lease_expires_at=NULL, not_before=?, updated_at=?,
                   last_error=COALESCE(?, last_error),
                   last_error_category=COALESCE(?, last_error_category)
               WHERE id=? AND state=?""",
            (retry_at, now, error and str(error)[:2000], category, row["id"], row["state"]),
        )
        if cursor.rowcount != 1:
            raise InvalidTransition(f"Job {row['id']} changed concurrently.")
        return QUEUED

    def _backoff(self, failures, cap=None):
        return backoff_delay(failures, self.backoff_base, cap or self.backoff_max, self.rng)

    def _propagate_blocked(self, conn, now):
        total = 0
        bad = _UNSUCCESSFUL_SQL
        while True:
            cursor = conn.execute(
                f"""UPDATE jobs SET state='blocked', finished_at=?, updated_at=?,
                       last_error='A dependency did not succeed.'
                   WHERE state='queued' AND EXISTS (
                       SELECT 1 FROM job_deps d JOIN jobs p ON p.id=d.depends_on
                       WHERE d.job_id=jobs.id AND p.state IN ({bad}))""",
                (now, now),
            )
            if cursor.rowcount <= 0:
                return total
            total += cursor.rowcount

    def _reconcile(self, conn, now) -> dict:
        counts = Counter()
        # Deadline is a hard stop: ask running holders to stop. Their claims remain
        # held until they acknowledge or their lease expires, so exclusivity holds.
        counts["deadline_cancel_requested"] = conn.execute(
            """UPDATE jobs SET cancel_requested=1,
                   cancel_reason=COALESCE(cancel_reason, 'deadline reached'), updated_at=?
               WHERE state='running' AND deadline<=? AND cancel_requested=0""",
            (now, now),
        ).rowcount
        stale = conn.execute(
            "SELECT * FROM jobs WHERE state='running' AND lease_expires_at<=?", (now,)
        ).fetchall()
        for row in stale:
            self._expire_lease(conn, row, now, "Lease expired without a heartbeat.")
            counts["stale_leases"] += 1
        counts["expired"] = conn.execute(
            """UPDATE jobs SET state='expired', finished_at=?, updated_at=?,
                   last_error=COALESCE(last_error, 'Deadline reached before execution.')
               WHERE state='queued' AND deadline<=?""",
            (now, now, now),
        ).rowcount
        counts["cancelled"] = conn.execute(
            """UPDATE jobs SET state='cancelled', finished_at=?, updated_at=?
               WHERE state='queued' AND cancel_requested=1""",
            (now, now),
        ).rowcount
        counts["blocked"] = self._propagate_blocked(conn, now)
        return dict(counts)

    def _expire_lease(self, conn, row, now, reason):
        """Recover a running job whose holder is gone; one attempt is consumed."""
        self._close_attempt(conn, row["lease_token"], now, "lease_lost", LEASE_LOST, reason)
        if row["cancel_requested"]:
            final = EXPIRED if row["deadline"] <= now else CANCELLED
            return self._finish(conn, row, final, now, error=row["cancel_reason"], category=LEASE_LOST)
        if row["attempt_count"] >= row["max_attempts"]:
            return self._finish(
                conn, row, FAILED, now,
                error=f"{reason} Retry ceiling reached ({row['attempt_count']}/{row['max_attempts']}).",
                category=LEASE_LOST,
            )
        return self._requeue(
            conn, row, now, self._backoff(row["attempt_count"]),
            error=f"{reason} Worker presumed dead.", category=LEASE_LOST,
        )

    def reconcile(self) -> dict:
        with self._tx() as conn:
            return self._reconcile(conn, self.clock())

    def running_leases(self, kind=None) -> list[dict]:
        with self._tx(write=False) as conn:
            query = "SELECT id, kind, lease_owner, lease_expires_at FROM jobs WHERE state='running'"
            rows = conn.execute(query + (" AND kind=?" if kind else ""), (kind,) if kind else ())
            return [dict(r) for r in rows]

    def revoke_lease(self, job_id, reason="Lease holder is no longer running.") -> str | None:
        """Recover a lease early when its owner is verifiably dead (else wait for expiry)."""
        now = self.clock()
        with self._tx() as conn:
            row = self._row(conn, job_id)
            if row is None or row["state"] != RUNNING:
                return row["state"] if row else None
            state = self._expire_lease(conn, row, now, reason)
            self._propagate_blocked(conn, now)
            return state

    def _grant(self, conn, row, worker, now) -> Lease:
        check_transition(row["state"], RUNNING)
        attempt = int(row["attempt_count"]) + 1
        token = uuid.uuid4().hex
        expires = now + self.lease_seconds
        cursor = conn.execute(
            """UPDATE jobs SET state='running', attempt_count=?, lease_owner=?, lease_token=?,
                   lease_expires_at=?, updated_at=? WHERE id=? AND state='queued'""",
            (attempt, worker, token, expires, now, row["id"]),
        )
        if cursor.rowcount != 1:
            raise InvalidTransition(f"Job {row['id']} changed concurrently.")
        conn.execute(
            """INSERT INTO attempts(job_id, attempt_no, lease_token, worker, claimed_at, heartbeat_at)
               VALUES(?, ?, ?, ?, ?, ?)""",
            (row["id"], attempt, token, worker, now, now),
        )
        return Lease(
            job_id=row["id"], token=token, attempt_no=attempt, worker=worker,
            kind=row["kind"], payload=json.loads(row["payload"]), provider=row["provider"],
            workspace=row["workspace"], claims=tuple(json.loads(row["claims"])),
            deadline=float(row["deadline"]), lease_expires_at=expires,
        )

    def _provider_rows(self, conn):
        return {r["name"]: r for r in conn.execute("SELECT * FROM providers")}

    def claim(self, worker, *, kinds=None, job_ids=None, admit=True, max_parallel=None) -> Lease | None:
        """Atomically reconcile, choose and lease the best eligible job (or None).

        Order: priority DESC, created_at, id. A job is eligible when it is queued,
        not cancelled, past ``not_before``, before its deadline, all dependencies
        succeeded, its provider is permitted/not blocked/not cooling down/below its
        adaptive limit, and none of its claims conflict with a running job's claims.
        If the best candidate needs the global claim and is waiting only on
        conflicts, lower-priority work is not admitted (drain) so it cannot starve.
        """
        worker = str(worker)
        if not worker or len(worker) > 200:
            raise ValueError("worker must be a short identifier.")
        with self._tx() as conn:
            # Sample only after acquiring the write transaction: otherwise a
            # waiting claimant can appear to start before its predecessor ended.
            now = self.clock()
            self._reconcile(conn, now)
            if not admit:
                return None
            limit = self.max_parallel if max_parallel is None else int(max_parallel)
            running = conn.execute("SELECT id, provider, claims FROM jobs WHERE state='running'").fetchall()
            if len(running) >= limit:
                return None
            active = [claim for r in running for claim in json.loads(r["claims"])]
            provider_running = Counter(r["provider"] for r in running if r["provider"])
            providers = self._provider_rows(conn)
            candidates = conn.execute(
                """SELECT * FROM jobs WHERE state='queued' AND cancel_requested=0
                       AND not_before<=? AND deadline>?
                       AND NOT EXISTS (SELECT 1 FROM job_deps d JOIN jobs p ON p.id=d.depends_on
                                       WHERE d.job_id=jobs.id AND p.state<>'succeeded')
                   ORDER BY priority DESC, created_at ASC, id ASC LIMIT ?""",
                (now, now, CANDIDATE_SCAN_LIMIT),
            ).fetchall()
            for row in candidates:
                claims = json.loads(row["claims"])
                unconfined = any(item["key"] == GLOBAL for item in claims)
                conflicted = any(
                    claims_conflict(mine, theirs) for mine in claims for theirs in active
                )
                if conflicted and unconfined:
                    # Drain: a waiting unconfined job (including the legacy actor,
                    # whichever worker will run it) stops lower-priority admissions.
                    break
                if conflicted:
                    continue
                provider = row["provider"]
                if provider:
                    status = providers.get(provider)
                    if (
                        status is None
                        or not status["allowed"]
                        or status["blocked_reason"]
                        or status["cooldown_until"] > now
                        or provider_running[provider] >= status["current_limit"]
                    ):
                        continue
                if (kinds is not None and row["kind"] not in kinds) or (
                    job_ids is not None and row["id"] not in job_ids
                ):
                    if unconfined and kinds is not None and job_ids is None:
                        # Reserved: an unconfined job that could start now belongs to
                        # another worker (the legacy actor polls for its own job). A
                        # kind-filtered dispatcher that is woken first must not take
                        # lower-priority work, or the desktop lease could starve.
                        break
                    continue
                return self._grant(conn, row, worker, now)
            return None

    def _held(self, conn, lease):
        row = self._row(conn, lease.job_id)
        if row is None or row["state"] != RUNNING or row["lease_token"] != lease.token:
            raise LeaseLost(f"Lease for job {lease.job_id} is no longer held.")
        return row

    def heartbeat(self, lease, lease_seconds=None) -> HeartbeatResult:
        """Extend a held lease. A still-RUNNING row with our token is safe to extend
        even after nominal expiry: any claim() would have reconciled it first."""
        now = self.clock()
        extension = self.lease_seconds if lease_seconds is None else float(lease_seconds)
        with self._tx() as conn:
            try:
                row = self._held(conn, lease)
            except LeaseLost as error:
                return HeartbeatResult(False, True, str(error))
            cancel = bool(row["cancel_requested"])
            reason = row["cancel_reason"] or ""
            if row["deadline"] <= now and not cancel:
                conn.execute(
                    "UPDATE jobs SET cancel_requested=1, cancel_reason='deadline reached' WHERE id=?",
                    (row["id"],),
                )
                cancel, reason = True, "deadline reached"
            expires = now + extension
            conn.execute(
                "UPDATE jobs SET lease_expires_at=?, updated_at=? WHERE id=? AND lease_token=?",
                (expires, now, row["id"], lease.token),
            )
            conn.execute("UPDATE attempts SET heartbeat_at=? WHERE lease_token=?", (now, lease.token))
            return HeartbeatResult(True, cancel, reason, expires)

    def complete(self, lease, result=None) -> str:
        try:
            result_text = _json(result)
        except (TypeError, ValueError) as error:
            raise ValueError("Job result must be finite JSON data.") from error
        with self._tx() as conn:
            now = self.clock()
            row = self._held(conn, lease)
            # The immutable deadline is authoritative: late output is retained for
            # inspection but is not accepted as success.
            state = SUCCEEDED if now < row["deadline"] else EXPIRED
            self._close_attempt(conn, lease.token, now, state)
            self._finish(
                conn, row, state, now, result=result_text,
                error=None if state == SUCCEEDED else "Completed after the deadline.",
            )
            # A job that finished without sending a request (e.g. a skipped repair)
            # says nothing about the provider and must not raise its limit.
            idle = isinstance(result, dict) and result.get("provider_idle") is True
            if row["provider"] and state == SUCCEEDED and not idle:
                self._provider_success(conn, row["provider"], now)
            self._propagate_blocked(conn, now)
            return state

    def fail(self, lease, failure) -> str:
        now = self.clock()
        if isinstance(failure, BaseException):
            failure = classify_exception(failure, now)
        elif not isinstance(failure, Failure):
            raise TypeError("failure must be a Failure or exception.")
        with self._tx() as conn:
            row = self._held(conn, lease)
            self._close_attempt(
                conn, lease.token, now, "failed", failure.category, failure.message, failure.retry_after
            )
            provider = row["provider"]
            if row["cancel_requested"] or failure.category == CANCELLED_FAILURE:
                final = EXPIRED if row["deadline"] <= now else CANCELLED
                state = self._finish(
                    conn, row, final, now,
                    error=row["cancel_reason"] or failure.message or "cancelled",
                    category=CANCELLED_FAILURE,
                )
            else:
                if provider:
                    self._provider_failure(conn, provider, failure, now)
                if failure.category == PERMANENT or (
                    failure.category in PROVIDER_BLOCKING and not provider
                ):
                    state = self._finish(conn, row, FAILED, now, error=failure.message, category=failure.category)
                elif row["attempt_count"] >= row["max_attempts"]:
                    state = self._finish(
                        conn, row, FAILED, now,
                        error=f"Retry ceiling reached ({row['attempt_count']}/{row['max_attempts']}): {failure.message}",
                        category=failure.category,
                    )
                else:
                    delay = self._backoff(row["attempt_count"])
                    if failure.retry_after is not None:
                        delay = max(delay, failure.retry_after)
                    if provider:
                        cooldown = conn.execute(
                            "SELECT cooldown_until FROM providers WHERE name=?", (provider,)
                        ).fetchone()
                        if cooldown is not None:
                            delay = max(delay, float(cooldown[0]) - now)
                    state = self._requeue(conn, row, now, delay, error=failure.message, category=failure.category)
            self._propagate_blocked(conn, now)
            return state

    def ack_cancel(self, lease, message="cancelled") -> str:
        return self.fail(lease, Failure(CANCELLED_FAILURE, message))

    def cancel(self, job_id, reason="Cancelled by request.") -> str:
        """Cancel queued work immediately; ask a running holder to stop.

        Returns the resulting state (RUNNING means cancellation is pending until the
        holder acknowledges or its lease expires). Dependents become BLOCKED.
        """
        now = self.clock()
        with self._tx() as conn:
            self._reconcile(conn, now)
            row = self._row(conn, job_id)
            if row is None:
                raise KeyError(job_id)
            if row["state"] in TERMINAL:
                return row["state"]
            if row["state"] == QUEUED:
                self._finish(conn, row, CANCELLED, now, error=str(reason)[:2000], category=CANCELLED_FAILURE)
                conn.execute("UPDATE jobs SET cancel_requested=1, cancel_reason=? WHERE id=?", (str(reason)[:500], job_id))
                self._propagate_blocked(conn, now)
                return CANCELLED
            conn.execute(
                "UPDATE jobs SET cancel_requested=1, cancel_reason=?, updated_at=? WHERE id=?",
                (str(reason)[:500], now, job_id),
            )
            return RUNNING

    def supersede(self, lease, deadline) -> Lease:
        """Atomically end a held lease and lease a copy with a new deadline.

        Deadlines are immutable; extending work (e.g. a resumed legacy task) creates
        a successor job. Both happen in one transaction so no other job can take the
        released claims in between. If the successor would conflict with another
        running job, the transaction rolls back and the original lease is kept.
        """
        now = self.clock()
        deadline = _finite(deadline, "deadline")
        if deadline <= now or deadline > now + MAX_DEADLINE_HORIZON_SECONDS:
            raise ValueError("Successor deadline must be in the future and within 30 days.")
        with self._tx() as conn:
            row = self._held(conn, lease)
            old_state = SUCCEEDED if now < row["deadline"] else EXPIRED
            self._close_attempt(conn, lease.token, now, "superseded")
            successor_id = uuid.uuid4().hex
            self._finish(conn, row, old_state, now, result=_json({"superseded_by": successor_id}))
            successor = {
                "id": successor_id,
                "idempotency_key": f"supersedes:{row['id']}",
                "spec_hash": row["spec_hash"],
                "kind": row["kind"],
                "payload": row["payload"],
                "provider": row["provider"],
                "workspace": row["workspace"],
                "claims": row["claims"],
                "priority": row["priority"],
                "not_before": now,
                "deadline": deadline,
                "max_attempts": row["max_attempts"],
                "depends_on": [],
            }
            self._insert(conn, successor, now)
            claims = json.loads(row["claims"])
            others = conn.execute("SELECT claims FROM jobs WHERE state='running'").fetchall()
            if any(
                claims_conflict(mine, theirs)
                for other in others
                for theirs in json.loads(other["claims"])
                for mine in claims
            ):
                raise SchedulerError("Successor lease conflicts with another running job.")
            return self._grant(conn, self._row(conn, successor_id), lease.worker, now)

    # -- provider adaptive concurrency ------------------------------------------------

    def _provider_success(self, conn, name, now):
        row = conn.execute("SELECT * FROM providers WHERE name=?", (name,)).fetchone()
        if row is None:
            return
        streak = row["success_streak"] + 1
        limit = row["current_limit"]
        if streak >= limit and limit < row["max_concurrency"]:
            limit, streak = limit + 1, 0  # additive increase
        conn.execute(
            """UPDATE providers SET success_streak=?, consecutive_failures=0,
                   current_limit=?, updated_at=? WHERE name=?""",
            (streak, limit, now, name),
        )

    def _provider_failure(self, conn, name, failure, now):
        row = conn.execute("SELECT * FROM providers WHERE name=?", (name,)).fetchone()
        if row is None:
            return
        failures = row["consecutive_failures"] + 1
        limit = row["current_limit"]
        cooldown = float(row["cooldown_until"])
        blocked, blocked_at = row["blocked_reason"], row["blocked_at"]
        if failure.category in PROVIDER_BLOCKING:
            # Never retry around an authentication/credit/permission refusal, and
            # never rotate to another identity. A person must clear this block.
            blocked = f"{failure.category}: {failure.message}"[:500]
            blocked_at = now
            limit = 1
        elif failure.category == RATE_LIMITED:
            wait = backoff_delay(failures, self.backoff_base, self.cooldown_max, self.rng)
            if failure.retry_after is not None:
                wait = max(wait, failure.retry_after)
            cooldown = max(cooldown, now + wait)
            limit = max(1, limit // 2)  # multiplicative decrease
        elif failure.category in (TRANSIENT, LEASE_LOST):
            if failures >= 3:
                wait = backoff_delay(failures - 2, self.backoff_base, self.cooldown_max, self.rng)
                cooldown = max(cooldown, now + wait)
                limit = max(1, limit - 1)
        else:
            return  # request-specific permanent errors say nothing about the provider
        conn.execute(
            """UPDATE providers SET consecutive_failures=?, success_streak=0, current_limit=?,
                   cooldown_until=?, blocked_reason=?, blocked_at=?, updated_at=? WHERE name=?""",
            (failures, limit, cooldown, blocked, blocked_at, now, name),
        )

    def clear_provider_block(self, name) -> bool:
        """Explicit human action after fixing credentials/credit. Cooldowns remain."""
        with self._tx() as conn:
            return conn.execute(
                """UPDATE providers SET blocked_reason=NULL, blocked_at=NULL,
                       consecutive_failures=0, updated_at=? WHERE name=?""",
                (self.clock(), str(name).lower()),
            ).rowcount == 1


# ---------------------------------------------------------------------------
# Resource guard
# ---------------------------------------------------------------------------


class ResourceGuard:
    """Admit new work only when the machine has headroom. Fails closed."""

    def __init__(self, min_free_memory_mb=1024, min_free_disk_mb=2048, max_cpu_percent=95,
                 disk_path=None, probe=None):
        self.min_free_memory_mb = float(min_free_memory_mb)
        self.min_free_disk_mb = float(min_free_disk_mb)
        self.max_cpu_percent = float(max_cpu_percent)
        self.disk_path = str(disk_path or Path.cwd().anchor or os.sep)
        self.probe = probe or self._sample

    @classmethod
    def from_config(cls, cfg, disk_path=None, probe=None):
        guard = cfg["resource_guard"]
        return cls(guard["min_free_memory_mb"], guard["min_free_disk_mb"], guard["max_cpu_percent"],
                   disk_path=disk_path, probe=probe)

    def _sample(self):
        import psutil

        return {
            "memory_available_mb": psutil.virtual_memory().available / 2**20,
            "disk_free_mb": psutil.disk_usage(self.disk_path).free / 2**20,
            # Non-blocking: compares with the previous call.
            "cpu_percent": psutil.cpu_percent(interval=None),
        }

    def check(self):
        try:
            sample = self.probe()
            memory = float(sample["memory_available_mb"])
            disk = float(sample["disk_free_mb"])
            cpu = float(sample["cpu_percent"])
        except Exception as error:  # noqa: BLE001 - any probe failure must deny admission
            return False, f"Resource probe failed: {error}"
        if memory < self.min_free_memory_mb:
            return False, f"Low memory: {memory:.0f} MB available."
        if disk < self.min_free_disk_mb:
            return False, f"Low disk space: {disk:.0f} MB free."
        if cpu > self.max_cpu_percent:
            return False, f"CPU busy: {cpu:.0f}%."
        return True, ""


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


class JobContext:
    """Passed to executors: heartbeats in the background and exposes stop signals."""

    def __init__(self, store, lease, heartbeat_seconds, shutdown):
        self.store = store
        self.lease = lease
        self.heartbeat_seconds = float(heartbeat_seconds)
        self._shutdown = shutdown
        self._halt = threading.Event()
        self._signal = threading.Event()
        self.cancel_requested = False
        self.lost = False
        self._thread = threading.Thread(target=self._beat, daemon=True, name=f"lease-{lease.job_id}")

    @property
    def job_id(self):
        return self.lease.job_id

    @property
    def workspace(self):
        return self.lease.workspace

    def should_stop(self) -> bool:
        return (
            self.cancel_requested
            or self.lost
            or self._shutdown.is_set()
            or self.store.clock() >= self.lease.deadline
        )

    def wait(self, seconds) -> bool:
        """Sleep cooperatively; returns True when the executor should stop."""
        self._signal.wait(max(0.0, float(seconds)))
        return self.should_stop()

    def start(self):
        self._thread.start()

    def _beat(self):
        while not self._halt.wait(self.heartbeat_seconds):
            try:
                result = self.store.heartbeat(self.lease)
            except sqlite3.Error:
                continue  # transient database contention; the lease has slack
            if not result.ok:
                self.lost = True
                self._signal.set()
                return
            if result.cancel_requested:
                self.cancel_requested = True
                self._signal.set()

    def stop(self):
        self._halt.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)


class Dispatcher:
    """Run claimable jobs on a bounded set of threads.

    ``executors`` maps job kind -> ``callable(payload, context) -> JSON result``.
    Executors must be cooperative: check ``context.should_stop()`` and raise
    ``JobCancelled`` when stopping. Python threads cannot be killed safely; a
    non-cooperative executor keeps running after its lease is lost, so executors that
    touch shared state must poll ``should_stop`` between steps.
    """

    def __init__(self, store, executors, *, worker_id=None, guard=None,
                 heartbeat_seconds=None, max_idle_seconds=None, min_idle_seconds=0.5,
                 guard_retry_seconds=10.0):
        self.store = store
        self.executors = dict(executors)
        if not self.executors:
            raise ValueError("At least one executor is required.")
        self.worker_id = worker_id or f"dispatcher-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.guard = guard
        self.heartbeat_seconds = float(heartbeat_seconds or store.config["heartbeat_seconds"])
        self.max_idle = float(max_idle_seconds or store.config["max_idle_poll_seconds"])
        self.min_idle = float(min_idle_seconds)
        self.guard_retry = float(guard_retry_seconds)
        self.last_guard_reason = ""
        self.last_round_at = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._active: dict[str, tuple[threading.Thread, JobContext]] = {}

    @property
    def active_count(self):
        with self._lock:
            return len(self._active)

    def wake(self):
        self._wake.set()

    def interrupt(self, job_id) -> bool:
        """Deliver a stop to a job running here now, without waiting for a heartbeat.

        Call after ``store.cancel(job_id)`` so the durable request exists. The
        executor still decides when it has stopped and acknowledges; claims stay
        held until then.
        """
        with self._lock:
            entry = self._active.get(str(job_id))
        if entry is None:
            return False
        context = entry[1]
        context.cancel_requested = True
        context._signal.set()
        return True

    def running_job_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._active)

    def dispatch_available(self) -> int:
        started = 0
        while not self._stop.is_set():
            with self._lock:
                if len(self._active) >= self.store.max_parallel:
                    break
            admitted, reason = self.guard.check() if self.guard else (True, "")
            self.last_guard_reason = reason
            lease = self.store.claim(self.worker_id, kinds=set(self.executors), admit=admitted)
            if lease is None:
                break
            context = JobContext(self.store, lease, self.heartbeat_seconds, self._stop)
            thread = threading.Thread(
                target=self._execute, args=(lease, context), daemon=True, name=f"job-{lease.job_id}"
            )
            with self._lock:
                self._active[lease.job_id] = (thread, context)
            thread.start()
            started += 1
        return started

    def _execute(self, lease, context):
        context.start()
        try:
            try:
                result = self.executors[lease.kind](lease.payload, context)
                outcome = ("complete", result)
            except Exception as error:  # noqa: BLE001 - classified and recorded durably
                failure = classify_exception(error, self.store.clock())
                if (
                    failure.category == CANCELLED_FAILURE
                    and self._stop.is_set()
                    and not context.cancel_requested
                ):
                    # Dispatcher shutdown is an interruption, not a user cancellation.
                    failure = Failure(TRANSIENT, "Interrupted by dispatcher shutdown.")
                outcome = ("fail", failure)
            context.stop()
            if context.lost:
                return  # someone else may own the job now; never write a stale result
            try:
                if outcome[0] == "complete":
                    self.store.complete(lease, outcome[1])
                else:
                    self.store.fail(lease, outcome[1])
            except LeaseLost:
                pass
            except ValueError as error:  # e.g. non-JSON result
                with contextlib.suppress(LeaseLost):
                    self.store.fail(lease, Failure(PERMANENT, f"Invalid executor result: {error}"))
        finally:
            context.stop()
            with self._lock:
                self._active.pop(lease.job_id, None)
            self._wake.set()

    def _idle_timeout(self, admitted):
        delay = self.store.seconds_until_next_event()
        timeout = self.max_idle if delay is None else min(self.max_idle, max(self.min_idle, delay))
        if not admitted:
            timeout = max(timeout, min(self.guard_retry, self.max_idle))
        return timeout

    def run(self, stop_event=None):
        """Dispatch until stopped. Sleeps until the next timer or a completion."""
        stop_event = stop_event or threading.Event()
        while not (stop_event.is_set() or self._stop.is_set()):
            self.last_round_at = time.time()
            try:
                self.dispatch_available()
            except sqlite3.OperationalError:
                pass  # locked by another process for longer than busy_timeout
            timeout = self._idle_timeout(not self.last_guard_reason)
            self._wake.wait(timeout)
            self._wake.clear()

    def shutdown(self, timeout=10.0):
        self._stop.set()
        self._wake.set()
        with self._lock:
            threads = [thread for thread, _ in self._active.values()]
        end = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, end - time.monotonic()))
        return self.active_count == 0


# ---------------------------------------------------------------------------
# Legacy single-actor adapter
# ---------------------------------------------------------------------------

LEGACY_KIND = "legacy_actor"
LEGACY_CAPABILITIES = ("desktop", "web", "blender")


class LegacyActorLease:
    """Hold the global + shared-PC-input lease for one legacy actor session.

    The legacy actor runs arbitrary shell commands, drives the mouse/keyboard,
    browser and live Blender, so it is unconfined: its registry job claims GLOBAL
    plus the explicit PC-input resources. No scheduler job can overlap it.
    """

    def __init__(self, store, task_id, deadline_fn, *, heartbeat_seconds=30.0,
                 notify=None, background=True):
        self.store = store
        self.task_id = str(task_id)
        self.deadline_fn = deadline_fn
        self.heartbeat_seconds = float(heartbeat_seconds)
        self.notify = notify or (lambda text: None)
        self.background = background
        self.worker_id = f"legacy-supervisor-{os.getpid()}"
        self.job_id = None
        self.lease = None
        self._halt = threading.Event()
        self._thread = None
        self._warned = False

    def _deadline(self):
        try:
            return float(self.deadline_fn() or 0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _owner_dead(owner) -> bool:
        """True only when a previous legacy supervisor's PID verifiably no longer exists.

        PID reuse can only make this answer False (wait for natural lease expiry),
        never wrongly revoke a live holder's lease.
        """
        match = re.fullmatch(r"legacy-supervisor-(\d+)", str(owner or ""))
        if not match or int(match.group(1)) == os.getpid():
            return False
        try:
            import psutil
        except ImportError:
            return False
        return not psutil.pid_exists(int(match.group(1)))

    def _reclaim_dead_supervisor_leases(self):
        for job in self.store.running_leases(LEGACY_KIND):
            if job["id"] != self.job_id and self._owner_dead(job["lease_owner"]):
                self.store.revoke_lease(job["id"], "Previous supervisor process exited.")
                self.notify(f"Recovered the PC lease from exited supervisor job {job['id']}.")

    def _try_acquire(self) -> bool:
        deadline = self._deadline()
        if deadline <= self.store.clock():
            return True  # nothing will run; the supervisor ends the task itself
        self._reclaim_dead_supervisor_leases()
        if self.job_id is None:
            self.job_id = self.store.submit(
                LEGACY_KIND,
                {"task_id": self.task_id},
                idempotency_key=f"legacy-actor:{self.task_id}:{uuid.uuid4().hex}",
                deadline=deadline,
                priority=1000,
                max_attempts=1,
                capabilities=LEGACY_CAPABILITIES,
            )
        self.lease = self.store.claim(self.worker_id, job_ids={self.job_id}, max_parallel=10**6)
        if self.lease is None and self.store.state(self.job_id) in TERMINAL:
            self.job_id = None
        return self.lease is not None

    def acquire(self, stop_event=None, wait_seconds=None) -> bool:
        """Wait (bounded) for the exclusive lease. A crashed holder's lease expires
        within ``lease_seconds``, so the default wait covers stale-lease recovery."""
        wait = self.store.lease_seconds * 2 + 5 if wait_seconds is None else float(wait_seconds)
        end = time.monotonic() + wait
        try:
            while True:
                if self._try_acquire():
                    if self.background:
                        self._thread = threading.Thread(target=self._run, daemon=True, name="legacy-pc-lease")
                        self._thread.start()
                    return True
                remaining = end - time.monotonic()
                if remaining <= 0 or (stop_event is not None and stop_event.is_set()):
                    break
                pause = min(2.0, remaining)
                if stop_event is not None:
                    stop_event.wait(pause)
                else:
                    time.sleep(pause)
        except BaseException:
            # A queued legacy job reserves the PC against the dispatcher; never
            # leave one behind when acquisition itself fails.
            self._abandon_queued()
            raise
        self._abandon_queued()
        return False

    def _abandon_queued(self):
        if self.job_id is not None and self.lease is None:
            with contextlib.suppress(SchedulerError, KeyError, sqlite3.Error):
                self.store.cancel(self.job_id, "Legacy actor could not obtain the PC lease.")
            self.job_id = None

    def holder(self):
        """Describe running jobs that block the legacy lease (for error messages)."""
        return [job for job in self.store.list_jobs([RUNNING]) if job["id"] != self.job_id]

    def _run(self):
        while not self._halt.wait(self.heartbeat_seconds):
            try:
                self.tick()
            except (sqlite3.Error, SchedulerError, ValueError) as error:
                if not self._warned:
                    self._warned = True
                    self.notify(f"Scheduler heartbeat problem (will retry): {error}")

    def tick(self):
        deadline = self._deadline()
        now = self.store.clock()
        if self.lease is None:
            if deadline > now:
                if self._try_acquire():
                    self.notify("Re-acquired the exclusive PC lease.")
            return
        result = self.store.heartbeat(self.lease)
        if not result.ok:
            self.lease, self.job_id = None, None
            self.notify("Exclusive PC lease was lost (for example after sleep); re-acquiring.")
            if deadline > now:
                self._try_acquire()
            return
        self._warned = False
        if result.cancel_requested and deadline > self.lease.deadline and deadline > now:
            # The task was resumed with more time. Keep exclusivity atomically.
            self.lease = self.store.supersede(self.lease, deadline)
            self.job_id = self.lease.job_id

    def release(self, task_status=None):
        self._halt.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=10)
        if self.lease is not None:
            with contextlib.suppress(LeaseLost):
                self.store.complete(self.lease, {"task_status": task_status})
        elif self.job_id is not None:
            with contextlib.suppress(SchedulerError, KeyError):
                self.store.cancel(self.job_id, "Legacy actor ended before leasing.")
        self.lease, self.job_id = None, None


def legacy_lease_from_settings(cfg, data_root, task_id, deadline_fn, notify=None):
    """Return an unacquired LegacyActorLease when the scheduler is enabled, else None."""
    sc = scheduler_config(cfg)
    if sc is None:
        return None
    store = JobStore(database_path(data_root), config=sc)
    return LegacyActorLease(
        store, task_id, deadline_fn, heartbeat_seconds=sc["heartbeat_seconds"], notify=notify
    )
