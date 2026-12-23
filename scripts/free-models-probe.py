#!/usr/bin/env python3
"""Probe the free-model routes that are apt for a junior dev agent.

Reads the catalogue published by ``free_model_filter.py``, keeps the agent-ready
models above the intelligence floor (plus the unscored "unproven" lane), probes
their zero-priced and quota-free routes inside a hard wall-clock budget, and
writes a state file that junior-dev skills read.  Standard library only.

Probes spend the same free allowance the juniors use, so each route remembers
when it may next be probed (see ``schedule``).

Every probe runs in its own process group so that a hung socket cannot outlive
the sweep.  The child is this same script re-executed with the hidden
``--probe-one`` flag: it signals readiness on an inherited fd, reads one JSON
request from stdin, and writes one JSON result to stdout.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

DEFAULT_CATALOGUE = "~/.software-factory/free_models.json"
DEFAULT_STATE = "~/.software-factory/free_models_junior.json"
DEFAULT_ENV_FILE = "~/.software-factory/free-models.env"
DEFAULT_SWEEP_BUDGET = 600.0
DEFAULT_REQUEST_TIMEOUT = 30.0
MAX_CATALOGUE_AGE_SECONDS = 6 * 3600
CLOCK_SKEW_SECONDS = 300
# Fallback intelligence floor when the catalogue does not publish its own
# (summary.intelligence_floor). Matches the filter's DEFAULT_MIN_INTELLIGENCE.
QUALITY_FLOOR = 25.0
PROBE_PROMPT = "What is the weather in Rio Branco? Use the provided tool."
# The CLI runs with all tools denied, so it is asked for one exact word instead.
CLI_PROMPT = "Reply with exactly the word: ok"
PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}
# Reasoning models spend output budget before they emit the tool call.
PROBE_MAX_TOKENS = 1024
PROBED_VERIFICATIONS = ("zero-priced", "quota-free")
# Under the 90 minutes between every third timer tick, so jitter cannot push a
# route to the next tick and past the pick script's two-hour limit.
DEFAULT_INTERVAL = 85 * 60
BACKOFF_SECONDS = (30 * 60, 3600, 2 * 3600, 4 * 3600)
# gone/unsupported routes, and auth routes whose key changed only in the
# environment (undetectable without storing something derived from the key).
SLOW_RETRY_SECONDS = 24 * 3600
DAILY_PROBE_CAP = 16
OPENCODE_MODELS_TIMEOUT = 30.0
READY_FD_ENV = "FREE_MODELS_PROBE_READY_FD"
READY_WAIT_SECONDS = 30.0
KILL_GRACE_SECONDS = 5.0
DRAIN_SECONDS = 1.0
MAX_BODY_BYTES = 1 << 20
STREAM_CAP_BYTES = 1 << 20

# Provider base URLs; "opencode" is a CLI probe and has no base URL.
PROVIDER_BASES = {
    "openrouter": "https://openrouter.ai/api/v1",
    "kilo": "https://ai-gateway.kilo.ai/api/v1",
    # No key or wallet: free models are reached anonymously on the same
    # OpenAI-compatible endpoint as the paid ones.
    "blockrun": "https://blockrun.ai/api/v1",
}
ENV_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD")
_QUOTA_RE = re.compile(
    r"usage limit|rate.?limit|quota|too many requests|\b429\b|insufficient (credit|balance|funds)",
    re.IGNORECASE,
)
_NETWORK_RE = re.compile(
    r"ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENETUNREACH|getaddrinfo|dns error|"
    r"name resolution|name or service not known|network is unreachable|fetch failed|unable to connect",
    re.IGNORECASE,
)
_AUTH_RE = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|invalid api key|authentication", re.IGNORECASE)
_GONE_RE = re.compile(r"\b(404|410)\b|model ?not ?found|no such model", re.IGNORECASE)
# ANSI escape sequences (CSI colour/reset, OSC) that wrap CLI output.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-B]")


class CatalogueError(Exception):
    """The catalogue is missing, unreadable, malformed, or stale."""


class CrossHostRedirect(Exception):
    """A redirect that would leave the host the probe started on."""

    def __init__(self, status: int, location: str) -> None:
        """Record the redirect status and target for the classifier."""
        super().__init__(f"redirect {status} to {location}")
        self.status = status


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow same-host redirects only; refuse cross-host ones."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Raise CrossHostRedirect when the redirect target changes host.

        The scheme is compared too: following an HTTPS to HTTP redirect on the
        same host would resend the bearer token in plaintext, because urllib
        copies the Authorization header across 301/302/303.
        """
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        old_host = (old.hostname or "").lower()
        new_host = (new.hostname or "").lower()
        # Port is compared too: the bearer token must not follow a redirect to
        # another port on the same host, which may be a different service.
        old_port = old.port if old.port is not None else (443 if old.scheme == "https" else 80)
        new_port = new.port if new.port is not None else (443 if new.scheme == "https" else 80)
        if new_host != old_host or new.scheme != old.scheme or new_port != old_port:
            raise CrossHostRedirect(code, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def elapsed_ms(started: float) -> int:
    """Milliseconds elapsed since a time.monotonic() reading."""
    return round((time.monotonic() - started) * 1000)


def utc_timestamp() -> str:
    """Current UTC time as ISO-8601 with a trailing Z, second precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def redact(text: str, secrets: Sequence[str]) -> str:
    """Replace any credential that appears in captured output.

    Provider errors and CLI stderr are copied into the state file and printed
    by --verbose, so a provider that echoes a token back must not leak it.
    """
    cleaned = text
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def first_line(value: bytes | str, secrets: Sequence[str] = ()) -> str:
    """First non-empty line of a child's output, redacted then trimmed.

    Redaction happens before truncation so a secret straddling the 200-character
    cut cannot leave a recognisable prefix behind.
    """
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    for line in text.splitlines():
        # Strip ANSI escape sequences (colour/reset codes) so a bare reset like
        # "\x1b[0m" is not mistaken for the error message.
        cleaned = " ".join(_ANSI_RE.sub("", line).split())
        if cleaned:
            return redact(cleaned, secrets)[:200]
    return ""


def short_reason(exc: Any, secrets: Sequence[str] = ()) -> str:
    """Short, secret-free reason for a network or OS error.

    Redaction runs before the length cut so a credential straddling the
    boundary cannot leave a recognisable prefix.
    """
    text = redact(" ".join(str(exc or "").split()), secrets)
    lowered = text.lower()
    if isinstance(exc, socket.gaierror) or "name or service not known" in lowered:
        return "dns error"
    if "temporary failure in name resolution" in lowered or "nodename nor servname" in lowered:
        return "dns error"
    if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in lowered:
        return "timeout"
    if "connection refused" in lowered:
        return "connection refused"
    if "connection reset" in lowered:
        return "connection reset"
    if "network is unreachable" in lowered or "no route to host" in lowered:
        return "network unreachable"
    return text[:120] or "connection error"


def as_number(value: Any) -> float | None:
    """A finite float when value is a real number, else None (bools excluded).

    Integers too large for a float are rejected rather than raising OverflowError,
    so a hostile catalogue value fails the freshness gate instead of crashing.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def error_message(value: Any, secrets: Sequence[str] = ()) -> str:
    """Short text for a JSON ``error`` field, redacted before truncation."""
    if isinstance(value, dict):
        for key in ("message", "error", "detail"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return redact(" ".join(inner.split()), secrets)[:200]
        value = json.dumps(value, ensure_ascii=False)
    text = redact(" ".join(str(value).split()), secrets)
    return (text or "body error")[:200]


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def unquote_value(value: str) -> str:
    """Strip one pair of matching single or double quotes."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines as data; blank lines and # comments are ignored."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not ENV_KEY_PATTERN.fullmatch(key):
            continue
        values[key] = unquote_value(value.strip())
    return values


def load_credentials(env_path: Path, repo_env: Path) -> dict[str, str]:
    """Keys from the dedicated env file, falling back to the repo .env.

    The repo fallback is only used when this script is actually running from a
    checkout, identified by the repo's own ``free_model_filter.py`` marker at the
    computed root (NOT a bare ``.git``, which a dotfile ``$HOME`` often has). An
    installed copy lives in the state dir with no such marker, so its computed
    "repo root" would be ``$HOME`` and the fallback would read ``~/.env`` --
    outside the 0700 state dir and possibly world-readable. In that case only the
    dedicated env file is used.
    """
    if env_path.is_file():
        return read_env_file(env_path)
    if (repo_env.parent / "free_model_filter.py").exists() and repo_env.is_file():
        return read_env_file(repo_env)
    return {}


# ---------------------------------------------------------------------------
# Catalogue loading and model selection
# ---------------------------------------------------------------------------


def load_catalogue(path: Path, expect_sha256: str | None = None) -> tuple[dict[str, Any], bytes]:
    """Read the catalogue bytes and decode them as a JSON object.

    When ``expect_sha256`` is given (a bare hex digest), the bytes actually read
    must match it. Checking here rather than in the caller closes the gap between
    a separate hash pass and this read.
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CatalogueError(f"cannot read catalogue {path}: {exc.strerror or exc}") from exc
    if expect_sha256:
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expect_sha256:
            raise CatalogueError(
                f"catalogue {path} changed while being read; refusing to probe it"
            )
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise CatalogueError(f"catalogue {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CatalogueError(f"catalogue {path} is not a JSON object")
    summary = data.get("summary")
    if isinstance(summary, dict) and summary.get("offline") is True:
        raise CatalogueError(f"catalogue {path} was built offline; prices are not verified")
    return data, raw


def catalogue_generated_unix(catalogue: dict[str, Any]) -> float:
    """Validate the catalogue freshness gate and return its generated_unix."""
    summary = catalogue.get("summary")
    value = summary.get("generated_unix") if isinstance(summary, dict) else None
    generated = as_number(value)
    if generated is None:
        raise CatalogueError("catalogue summary.generated_unix is missing or not a number")
    now = time.time()
    if generated > now + CLOCK_SKEW_SECONDS:
        raise CatalogueError(
            "catalogue summary.generated_unix is "
            f"{int(generated - now)}s in the future (clock skew tolerance {CLOCK_SKEW_SECONDS}s)"
        )
    age = now - generated
    if age > MAX_CATALOGUE_AGE_SECONDS:
        raise CatalogueError(
            f"catalogue is stale: generated {int(age)}s ago "
            f"(limit {MAX_CATALOGUE_AGE_SECONDS}s); run free_model_filter.py again"
        )
    return generated


def model_name(record: dict[str, Any]) -> str:
    """Display name from a catalogue model record."""
    model = record.get("model") if isinstance(record.get("model"), dict) else {}
    return str(model.get("name") or model.get("llmstats_id") or "")


def agent_ready(record: dict[str, Any]) -> bool:
    """True when the catalogue marks the model agent-ready."""
    readiness = record.get("agent_readiness")
    return isinstance(readiness, dict) and readiness.get("status") is True


def score(record: dict[str, Any], field: str) -> float | None:
    """One benchmark score of a catalogue record, or None."""
    quality = record.get("quality")
    return as_number(quality.get(field)) if isinstance(quality, dict) else None


def model_sort_key(record: dict[str, Any]) -> tuple[float, float, float, str]:
    """Rank order: intelligence, then coding, then agentic, then name."""
    values = (score(record, field) for field in ("intelligence", "coding", "agentic"))
    keys = [float("inf") if value is None else -value for value in values]
    return keys[0], keys[1], keys[2], model_name(record).casefold()


def select_models(catalogue: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(lane, record) pairs: the ranked models in order, then the unproven ones."""
    summary = catalogue.get("summary")
    floor = as_number(summary.get("intelligence_floor")) if isinstance(summary, dict) else None
    floor = QUALITY_FLOOR if floor is None else floor

    def ready(key: str) -> list[dict[str, Any]]:
        records = catalogue.get(key)
        if not isinstance(records, list):
            return []
        return [r for r in records if isinstance(r, dict) and agent_ready(r)]

    ranked = [
        r for r in ready("models")
        if (value := score(r, "intelligence")) is not None and value >= floor
    ]
    ranked.sort(key=model_sort_key)
    unproven = sorted(ready("unproven"), key=model_sort_key)
    return [("ranked", r) for r in ranked] + [("unproven", r) for r in unproven]


# ---------------------------------------------------------------------------
# Probe planning (parent side)
# ---------------------------------------------------------------------------


def probe_result(
    state: str,
    http_status: int | None = None,
    error: str | None = None,
    latency_ms: int | None = None,
    retry_after: int | None = None,
    network: str | None = None,
) -> dict[str, Any]:
    """The normalized probe result shape shared by child and parent.

    ``network`` is "error" or "timeout" when no response was received at all.
    """
    return {
        "state": state,
        "http_status": http_status,
        "error": error,
        "latency_ms": latency_ms,
        "retry_after": retry_after,
        "network": network,
    }


def http_request(
    base: str, route_model: str, timeout: float, token: str | None
) -> dict[str, Any]:
    """Describe the chat-completion POST for one HTTP provider route."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return {
        "mode": "http",
        "url": f"{base}/chat/completions",
        "headers": headers,
        "body": {
            "model": route_model,
            "messages": [{"role": "user", "content": PROBE_PROMPT}],
            "max_tokens": PROBE_MAX_TOKENS,
            "tools": [PROBE_TOOL],
            "temperature": 0,
            "stream": False,
        },
        "timeout": timeout,
    }


def load_providers() -> dict[str, dict[str, Any]]:
    """Entries of model_providers.json by id; empty when it is absent or invalid."""
    here = Path(__file__).resolve().parent
    for path in (here / "model_providers.json", here.parent / "model_providers.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        entries = data.get("providers") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            return {}
        return {str(e.get("id")).lower(): e for e in entries if isinstance(e, dict) and e.get("id")}
    return {}


def url_origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an https URL, or None for anything else."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or 443
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or parts.username:
        return None
    return parts.scheme, parts.hostname.lower(), port


def plan_probe(
    route: dict[str, Any],
    credentials: dict[str, str],
    timeout: float,
    providers: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Build the child request for a route, or an immediate classification."""
    provider = str(route.get("provider") or "")
    route_model = str(route.get("route_model") or "")
    key = provider.strip().lower()
    if key == "opencode" or route.get("client") == "opencode":
        binary = opencode_binary(credentials)
        if not binary:
            return None, probe_result("unprobed", error="no opencode binary")
        if not os.path.isabs(binary):
            return None, probe_result("unprobed", error="opencode binary is not an absolute path")
        command = [binary, "run", "--standalone", "--archived", "--auto",
                   "--model", f"{(providers.get(key) or {}).get('opencode_provider') or key}/{route_model}",
                   CLI_PROMPT]
        request = {"mode": "cli", "command": command, "timeout": timeout}
        # The CLI's stderr is captured into state, so every credential must be
        # redactable, not just the OpenRouter token.
        request["secrets"] = [
            value for name, value in credentials.items()
            if value and _SECRET_NAME_RE.search(name)
        ]
        return request, None
    if key == "openrouter":
        base, env_key = PROVIDER_BASES[key], "OPENROUTER_API_KEY"
    elif key in PROVIDER_BASES:
        base, env_key = PROVIDER_BASES[key], ""
    else:
        # The catalogue is not trusted to say where a key goes: host and key
        # name must both match this provider's model_providers.json entry.
        base = str(route.get("api_base") or "").rstrip("/")
        env_key = str(route.get("env_key") or "")
        entry = providers.get(key)
        if not entry:
            return None, probe_result("unsupported", error=f"unlisted provider: {provider or 'unknown'}")
        origin = url_origin(base)
        if origin is None or origin != url_origin(str(entry.get("base_url") or "")):
            return None, probe_result("unsupported", error="api_base host differs from model_providers.json")
        if env_key and env_key not in (entry.get("env_any") or []):
            return None, probe_result("unsupported", error="env_key not listed in model_providers.json")
    token = credentials.get(env_key, "").strip() if env_key else ""
    if env_key and not token:
        return None, probe_result("unprobed", error="no api key")
    request = http_request(base, route_model, timeout, token or None)
    if token:
        request["secrets"] = [token]
    return request, None


def opencode_binary(credentials: dict[str, str]) -> str:
    """Configured or discovered opencode executable, or an empty string."""
    return credentials.get("OPENCODE_BIN", "").strip() or shutil.which("opencode") or ""


def opencode_models(credentials: dict[str, str]) -> set[str] | None:
    """"provider/model" ids from `opencode models`, or None when unavailable."""
    binary = opencode_binary(credentials)
    if not os.path.isabs(binary):
        return None
    try:
        done = subprocess.run(
            [binary, "models"], capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=OPENCODE_MODELS_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    if done.returncode != 0:
        return None
    ids = {line.strip() for line in _ANSI_RE.sub("", done.stdout).splitlines()}
    return {line for line in ids if "/" in line and " " not in line} or None


def route_entry(route: dict[str, Any], callable_ids: set[str] | None,
                opencode_provider: str | None = None) -> dict[str, Any]:
    """The output record for one catalogue route, before probing.

    ``callable_ids`` is what opencode can call; when unknown, only its own
    provider is assumed.
    """
    provider = str(route.get("provider") or "")
    route_model = str(route.get("route_model") or "")
    # opencode may know a provider by another id (gemini is "google").
    model_id = f"{opencode_provider or provider}/{route_model}"
    can_call = provider == "opencode" if callable_ids is None else model_id in callable_ids
    variant = route.get("variant")
    invocations = {}
    if can_call:
        invocations["opencode"] = f"{model_id}#{variant}" if variant else model_id
    entry = {
        "provider": provider,
        "route_model": route_model,
        "model_name": str(route.get("model_name") or route_model),
        "state": "unprobed",
        "available": None,
        "latency_ms": None,
        "http_status": None,
        "error": None,
        "last_probed": None,
        "last_ok": None,
        "next_probe_after": None,
        "failures": 0,
        "probe_day": None,
        "probes_today": 0,
        "key_present": None,
        "invocations": invocations,
    }
    for field in ("verification", "trains_on_prompts", "context", "variant", "client",
                  "env_key", "limits", "match_method", "match_confidence"):
        entry[field] = route.get(field)
    # Benchmark joins done outside AA prefix these two with their source.
    for field in ("match_method", "match_confidence"):
        if entry[field] is None:
            entry[field] = route.get(f"llmstats_{field}", route.get(f"stealthmark_{field}"))
    return entry


def verbose_line(entry: dict[str, Any]) -> str:
    """One stderr line describing a route probe outcome."""
    return (
        f"{entry.get('provider')}/{entry.get('route_model')} "
        f"state={entry.get('state')} status={entry.get('http_status')} "
        f"latency_ms={entry.get('latency_ms')} error={entry.get('error')}"
    )


# ---------------------------------------------------------------------------
# Probe execution (child side)
# ---------------------------------------------------------------------------


def retry_after_unix(headers: Any, now: float | None = None) -> int | None:
    """When the provider says to come back: Retry-After or X-RateLimit-Reset."""
    if headers is None:
        return None
    now = time.time() if now is None else now
    for name in ("Retry-After", "X-RateLimit-Reset"):
        text = str(headers.get(name) or "").strip()
        if not text:
            continue
        try:
            value = float(text)
        except ValueError:
            try:
                value = parsedate_to_datetime(text).timestamp()
            except (TypeError, ValueError, IndexError, OverflowError):
                continue
        if not math.isfinite(value) or value < 0:
            continue
        if value > 1e12:  # epoch milliseconds
            value /= 1000
        if value < 1e9:  # a delay, not a timestamp
            value += now
        return int(min(value, now + SLOW_RETRY_SECONDS))
    return None


def classify_http_error(status: int, latency_ms: int, text: str = "",
                        headers: Any = None,
                        secrets: Sequence[str] = ()) -> dict[str, Any]:
    """Map an error status (and its body text) to a route state.

    A 401/403 is a problem with OUR credentials, not the route, so it is
    "auth" rather than "gone" -- otherwise one bad key would mark every route of
    that provider dead.
    """
    retry = None
    if status in (401, 403):
        state, reason = "auth", "auth failed (provider key)"
    elif status in (404, 410):
        state, reason = "gone", f"http {status}"
    elif status in (402, 429):
        state, reason = "quota", "rate limited" if status == 429 else "payment required"
        retry = retry_after_unix(headers)
    elif status >= 500 or status == 408:
        state, reason = "transient", "server error"
        retry = retry_after_unix(headers) if status == 503 else None
    elif _QUOTA_RE.search(text):
        state, reason = "quota", "quota exhausted"
        retry = retry_after_unix(headers)
    elif status in (400, 422):
        state, reason = "unsupported", f"http {status}"
    elif 300 <= status < 400:
        # A same-host redirect was refused on purpose; anything else here is a
        # redirect the probe declined to follow rather than a dead route.
        state, reason = "transient", f"unfollowed redirect {status}"
    else:
        state, reason = "transient", f"http {status}"
    detail = error_message(text, secrets) if text.strip() else ""
    if detail:
        reason = f"{reason}: {detail}"[:200]
    return probe_result(state, status, reason, latency_ms, retry)


def classify_body_error(error: Any, status: int, latency_ms: int, headers: Any,
                        secrets: Sequence[str]) -> dict[str, Any]:
    """Classify an error reported inside a 200 body, by its own code if any."""
    message = error_message(error, secrets)
    code = error.get("code", error.get("status")) if isinstance(error, dict) else None
    try:
        code = int(code)
    except (TypeError, ValueError, OverflowError):
        code = None
    if code is not None and 400 <= code < 600:
        result = classify_http_error(code, latency_ms, message, headers, secrets)
        result["http_status"] = status
        return result
    state = "quota" if _QUOTA_RE.search(message) else "transient"
    return probe_result(state, status, message, latency_ms)


def tool_call_ok(message: dict[str, Any]) -> bool:
    """True only when the first tool call is get_weather with a city string."""
    try:
        function = message["tool_calls"][0]["function"]
        if function["name"] != PROBE_TOOL["function"]["name"]:
            return False
        arguments = function["arguments"]
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        return bool(arguments["city"].strip())
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return False


def classify_chat_body(raw: bytes, status: int, latency_ms: int,
                       secrets: Sequence[str] = (), headers: Any = None) -> dict[str, Any]:
    """Classify a 200 chat-completion body by its JSON shape."""
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return probe_result("transient", status, "invalid json body", latency_ms)
    if not isinstance(payload, dict):
        return probe_result("transient", status, "invalid json body", latency_ms)
    choices = payload.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    choice = choice if isinstance(choice, dict) else {}
    error = payload.get("error")
    if error is None:
        error = choice.get("error")
    if error is not None:
        return classify_body_error(error, status, latency_ms, headers, secrets)
    message = choice.get("message")
    if not isinstance(message, dict):
        return probe_result("transient", status, "no choices in body", latency_ms)
    if tool_call_ok(message):
        return probe_result("ok", status, None, latency_ms)
    if choice.get("finish_reason") in ("length", "error"):
        reason = f"no tool call, finish_reason {choice['finish_reason']}"
        return probe_result("transient", status, reason, latency_ms)
    if message.get("content") or message.get("tool_calls"):
        return probe_result("unsupported", status, "no usable tool call", latency_ms)
    return probe_result("transient", status, "empty message in body", latency_ms)


def run_http_probe(request: dict[str, Any], timeout: float,
                   secrets: Sequence[str] = ()) -> dict[str, Any]:
    """POST one chat-completion request and classify the response."""
    url = str(request.get("url") or "")
    if not url.startswith(("http://", "https://")):
        return probe_result("unprobed", error="bad probe url")
    raw_headers = request.get("headers")
    headers = (
        {str(key): str(value) for key, value in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    raw_body = request.get("body")
    body = json.dumps(raw_body if isinstance(raw_body, dict) else {}).encode("utf-8")
    prepared = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(SafeRedirectHandler())
    started = time.monotonic()
    try:
        with opener.open(prepared, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or response.getcode())
            reply_headers = response.headers
            payload = response.read(MAX_BODY_BYTES)
    except CrossHostRedirect as exc:
        return probe_result("transient", exc.status, "unfollowed cross-host redirect")
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(MAX_BODY_BYTES).decode("utf-8", "replace")
        except (OSError, ValueError, AttributeError):
            text = ""
        return classify_http_error(int(exc.code), elapsed_ms(started), text, exc.headers, secrets)
    except (urllib.error.URLError, OSError) as exc:
        reason = short_reason(getattr(exc, "reason", exc), secrets)
        kind = "timeout" if reason == "timeout" else "error"
        return probe_result("transient", error=reason, network=kind)
    latency = elapsed_ms(started)
    if status != 200:
        return classify_http_error(status, latency, "", reply_headers)
    return classify_chat_body(payload, status, latency, secrets, reply_headers)


def classify_cli(returncode: int, stdout: str, stderr: str, secrets: Sequence[str] = (),
                 own_provider: bool = True,
                 latency_ms: int | None = None) -> dict[str, Any]:
    """Classify a finished `opencode run` from its exit code and all its output."""
    out = _ANSI_RE.sub("", stdout or "").strip()
    if returncode == 0 and re.fullmatch(r"[\W_]*ok[\W_]*", out, re.IGNORECASE):
        return probe_result("ok", latency_ms=latency_ms)
    lines = _ANSI_RE.sub("", f"{stderr or ''}\n{stdout or ''}").splitlines()

    def found(pattern: re.Pattern[str]) -> str:
        line = next((line for line in lines if pattern.search(line)), "")
        return first_line(line, secrets)

    # A bwrap setup failure means the route was never reached.
    bwrap = next((line for line in lines if line.startswith("bwrap:")), "")
    if returncode != 0 and bwrap:
        return probe_result("unprobed", error=first_line(bwrap, secrets))
    for pattern, state in ((_QUOTA_RE, "quota"), (_NETWORK_RE, "transient"),
                           (_AUTH_RE, "auth"), (_GONE_RE, "gone")):
        reason = found(pattern)
        if not reason:
            continue
        # The sandbox hides the user's config, so a third-party provider that is
        # "not found" may only be unconfigured here.
        if state == "gone" and not own_provider:
            state = "unsupported"
        return probe_result(state, error=reason, latency_ms=latency_ms,
                            network="error" if pattern is _NETWORK_RE else None)
    if returncode == 0:
        reason = "no affirmative response" if out else "empty stdout"
    else:
        reason = first_line(stderr or "", secrets) or f"exit {returncode}"
    return probe_result("transient", error=reason, latency_ms=latency_ms)


def run_cli_probe(request: dict[str, Any], timeout: float,
                  secrets: Sequence[str] = ()) -> dict[str, Any]:
    """Run the OpenCode CLI for one route and classify the outcome.

    The CLI runs inside a PID namespace, which is the only reliable containment
    here: the namespace init is the CLI itself, so tearing it down takes every
    descendant with it, including one that called setsid().  When bwrap is
    unavailable the route is left unprobed, because a bare CLI probe could leave
    processes running after the sweep.
    """
    command = request.get("command")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) for part in command)
    ):
        return probe_result("unprobed", error="bad probe command")
    # The binary must be an absolute path: a bare name would resolve through
    # PATH and a relative one could pick a workspace executable.
    if not os.path.isabs(command[0]):
        return probe_result("unprobed", error="opencode binary is not an absolute path")
    sandbox = build_cli_sandbox(os.getcwd())
    argv = namespace_command(command, sandbox)
    if argv is None:
        cleanup_cli_sandbox(sandbox)
        return probe_result("unprobed", error="no pid namespace available (bwrap missing)")
    # bwrap registers its parent-death signal during startup, so a deadline that
    # lands before that registration cannot be caught by --die-with-parent. That
    # window is covered by the caller's process-group kill of this worker, not by
    # kill_live_children: this set only holds probe-worker pids.
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
            env=sandbox["env"],
        )
    except OSError as exc:
        cleanup_cli_sandbox(sandbox)
        return probe_result("unprobed", error=short_reason(exc))
    # bwrap is the namespace init (PID 1 in the namespace) and --die-with-parent
    # ties its lifetime to this worker, so a deadline kill tears the tree down.
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_group(process.pid)
        try:
            stdout, stderr = process.communicate(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
    finally:
        if process.poll() is None:
            terminate_group(process.pid)
        close_pipes(process)
        cleanup_cli_sandbox(sandbox)
    latency = elapsed_ms(started)
    own = "--model" not in command or command[command.index("--model") + 1].startswith("opencode/")
    if timed_out:
        # The CLI retries quota errors until killed, so read what it printed.
        result = classify_cli(1, stdout, stderr, secrets, own)
        if result["state"] == "quota":
            return result
        return probe_result("transient", error="timeout", network="timeout")
    return classify_cli(process.returncode, stdout, stderr, secrets, own, latency)


def namespace_command(command: list[str], sandbox: dict[str, Any]) -> list[str] | None:
    """Wrap argv in a PID namespace via bwrap, or None when unavailable.

    The host filesystem is bound read-only; /tmp stays a writable host bind.
    The OpenCode data dir (auth/DB) is bound read-write so the CLI can run, and
    cache/runtime are fresh tmpfs. ~/.ssh is masked with an empty tmpfs. Network
    is left open because the CLI must reach the model API.

    Note: this is filesystem/credential containment, not tool denial. The
    OpenCode CLI talks to the user's background service, which loads the user's
    real config, so per-tool permission rules cannot be enforced here; the
    protection is that the child environment carries none of the probe's
    provider keys and ~/.ssh is unreadable.
    """
    binary = shutil.which("bwrap")
    if not binary:
        return None
    argv = [
        binary,
        "--unshare-pid",
        # bwrap becomes PID 1 of the new namespace and --die-with-parent ties
        # its lifetime to the probe worker, so a deadline kill tears it down.
        "--die-with-parent",
        "--as-pid-1",
        # ro-bind / FIRST, then --dev/--proc: binding / read-only after --dev
        # would overmount /dev read-only and break /dev/null (EACCES), which
        # makes the standalone server fail to spawn.
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    if os.path.isdir("/tmp"):
        argv += ["--bind", "/tmp", "/tmp"]
    # Mask the user's SSH keys with an empty tmpfs.
    ssh_dir = os.path.expanduser("~/.ssh")
    if os.path.isdir(ssh_dir):
        argv += ["--tmpfs", ssh_dir]
    # The OpenCode data dir (auth/DB) must stay writable for the CLI to run.
    data_home = sandbox.get("data_home")
    if data_home and os.path.isdir(data_home):
        argv += ["--bind", data_home, data_home]
    # Throwaway state/config/cache/runtime tmpfs so the CLI never touches the
    # real XDG trees (and the host service.json is not used).
    for key in ("state", "config", "cache", "runtime"):
        argv += ["--tmpfs", sandbox[key]]
    argv += list(command)
    return argv


def build_cli_sandbox(state_dir: str) -> dict[str, Any]:
    """Build a throwaway sandbox for the OpenCode CLI probe.

    The probe runs an untrusted free model, so the OpenCode CLI is started with
    ``--standalone --archived --auto`` (a private server that loads OUR config,
    not the user's background service) and an inline, highest-precedence config
    that DENIES ALL TOOLS (``permissions``/``policies``). The model can therefore
    only emit text -- it cannot run shell, read/write files, or fetch URLs.

    The child environment drops the probe's provider keys (AA_API_KEY,
    OPENROUTER_API_KEY, ...), isolates XDG_STATE_HOME (so the host service.json
    is not used) and XDG_CONFIG_HOME, and disables project/Claude-Code config.
    The OpenCode data dir (auth/DB) is kept so the CLI can authenticate.
    """
    base = tempfile.mkdtemp(prefix="fm-probe-")
    state = os.path.join(base, "state")
    config = os.path.join(base, "config")
    cache = os.path.join(base, "cache")
    runtime = os.path.join(base, "runtime")
    for path in (state, config, cache, runtime):
        os.makedirs(path, exist_ok=True)
    os.chmod(runtime, 0o700)
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    deny = {
        "mcp": {"servers": {}},
        "plugins": [],
        "skills": [],
        "instructions": [],
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "policies": [{"action": "tool.use:*", "effect": "deny"}],
    }
    # Minimal environment: no provider keys, isolated state/config, inline deny.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/root"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "XDG_DATA_HOME": data_home,
        "XDG_STATE_HOME": state,
        "XDG_CONFIG_HOME": config,
        "XDG_CACHE_HOME": cache,
        "XDG_RUNTIME_DIR": runtime,
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_CONFIG_CONTENT": json.dumps(deny),
    }
    return {
        "base": base,
        "state": state,
        "config": config,
        "cache": cache,
        "runtime": runtime,
        "data_home": data_home,
        "env": env,
        "secrets": state_dir,
    }


def cleanup_cli_sandbox(sandbox: dict[str, Any]) -> None:
    """Remove the throwaway sandbox directory tree."""
    base = sandbox.get("base")
    if base:
        shutil.rmtree(base, ignore_errors=True)


def close_pipes(process: subprocess.Popen[str]) -> None:
    """Close the child's pipes so an escaped descendant cannot block us."""
    for stream in (process.stdout, process.stderr):
        try:
            if stream is not None:
                stream.close()
        except OSError:
            pass


def dispatch_probe(request: dict[str, Any], timeout: float,
                   secrets: Sequence[str] = ()) -> dict[str, Any]:
    """Run the probe described by one child request."""
    mode = request.get("mode")
    if mode == "http":
        return run_http_probe(request, timeout, secrets)
    if mode == "cli":
        return run_cli_probe(request, timeout, secrets)
    return probe_result("unprobed", error="bad probe request")


def send_ready() -> None:
    """Signal the parent that this child is alive and about to wait for work."""
    fd_text = os.environ.pop(READY_FD_ENV, "")
    if not fd_text:
        return
    try:
        fd = int(fd_text)
    except ValueError:
        return
    try:
        os.write(fd, b"ready")
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def probe_one_main() -> int:
    """Hidden child mode: one probe request on stdin, one JSON line on stdout."""
    send_ready()
    try:
        request = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        request = {}
    if not isinstance(request, dict):
        request = {}
    timeout = DEFAULT_REQUEST_TIMEOUT
    declared = as_number(request.get("timeout"))
    if declared is not None and declared > 0:
        timeout = declared
    raw_secrets = request.get("secrets")
    secrets = (
        [str(item) for item in raw_secrets if isinstance(item, str) and item]
        if isinstance(raw_secrets, list)
        else []
    )
    try:
        result = dispatch_probe(request, timeout, secrets)
    except Exception as exc:  # noqa: BLE001 - the child must always answer
        result = probe_result("transient", error=f"probe crashed: {type(exc).__name__}")
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


# ---------------------------------------------------------------------------
# Probe orchestration (parent side)
# ---------------------------------------------------------------------------

# Probe children are tracked so the sweep can take their groups down. In a
# PID namespace the group kill is sufficient; the set is a belt-and-braces
# record for the case where a child is still starting up.
_LIVE_CHILDREN: set[int] = set()


def register_child(child: subprocess.Popen[bytes]) -> None:
    """Remember a probe child so cleanup can reach it later."""
    _LIVE_CHILDREN.add(child.pid)


def kill_live_children() -> None:
    """Terminate every still-registered probe child and its group.

    The group is signalled even when the leader has already exited, because a
    descendant that outlived its parent is exactly what needs killing.
    """
    for pid in sorted(_LIVE_CHILDREN):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                continue
    _LIVE_CHILDREN.clear()


def spawn_probe_child(ready_fd: int) -> subprocess.Popen[bytes]:
    """Start this script in child mode with its own session and group."""
    env = dict(os.environ)
    env[READY_FD_ENV] = str(ready_fd)
    command = [sys.executable, str(Path(__file__).resolve()), "--probe-one"]
    return subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
        pass_fds=(ready_fd,),
    )


def send_request(child: subprocess.Popen[bytes], request: dict[str, Any],
                 deadline: float) -> bool:
    """Write the JSON request to the child's stdin without blocking forever.

    The pipe is set non-blocking and drained with ``select`` bounded by the
    sweep deadline: a child that never reads must not stall the parent.
    """
    stream = child.stdin
    if stream is None:
        return False
    payload = json.dumps(request).encode("utf-8")
    fd = stream.fileno()
    if not set_nonblocking(fd):
        # Without O_NONBLOCK a write could block forever on a child that never
        # reads; refuse rather than risk hanging the sweep.
        try:
            stream.close()
        except OSError:
            pass
        return False
    sent = 0
    wrote = True
    try:
        while sent < len(payload):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _readable, writable, _ = select.select([], [fd], [], remaining)
            if not writable:
                return False
            sent += os.write(fd, payload[sent:])
    except (BrokenPipeError, OSError):
        wrote = False
    finally:
        try:
            stream.close()
        except OSError:
            pass
    return wrote


def set_nonblocking(fd: int) -> bool:
    """Put a file descriptor into non-blocking mode; False when unsupported."""
    try:
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        return True
    except OSError:
        return False


def wait_for_ready(fd: int, deadline: float) -> bool:
    """Wait for the child's readiness byte, bounded by the deadline."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        try:
            readable, _, _ = select.select([fd], [], [], remaining)
        except OSError:
            return False
        if not readable:
            return False
        try:
            return bool(os.read(fd, 16))
        except OSError:
            return False


def read_streams(
    child: subprocess.Popen[bytes], deadline: float
) -> tuple[bytes, bytes, bool]:
    """Read stdout and stderr until EOF or the deadline; report which came first."""
    stdout, stderr = child.stdout, child.stderr
    if stdout is None or stderr is None:
        return b"", b"", child.poll() is not None
    out_buffer = bytearray()
    err_buffer = bytearray()
    open_fds: dict[int, bytearray] = {
        stdout.fileno(): out_buffer,
        stderr.fileno(): err_buffer,
    }
    while open_fds:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        try:
            readable, _, _ = select.select(list(open_fds), [], [], remaining)
        except OSError:
            break
        if not readable:
            break
        for fd in readable:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                open_fds.pop(fd, None)
                continue
            buffer = open_fds[fd]
            room = STREAM_CAP_BYTES - len(buffer)
            if room > 0:
                buffer.extend(chunk[:room])
    return bytes(out_buffer), bytes(err_buffer), not open_fds


def terminate_group(pgid: int) -> None:
    """SIGTERM a process group, then SIGKILL only if it is still there.

    Polls for the group to exit instead of sleeping the full grace period, so a
    child that dies promptly does not add a fixed multi-second delay.
    """
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except OSError:
            return  # the group is gone
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def terminate_process_group(child: subprocess.Popen[bytes]) -> None:
    """SIGTERM the child's group, then SIGKILL if it is still there after 5 s."""
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return
    try:
        child.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(child.pid, 0)
    except OSError:
        return
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        child.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def reap_child(child: subprocess.Popen[bytes]) -> None:
    """Wait for an already-finished child without blocking for long."""
    try:
        child.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def normalize_probe_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Coerce a child's JSON result into the documented types."""
    def whole(key: str) -> int | None:
        number = as_number(payload.get(key))
        return None if number is None else int(number)

    state = payload.get("state")
    error = payload.get("error")
    network = payload.get("network")
    return probe_result(
        state if state in ("ok", "quota", "auth", "gone", "transient", "unsupported") else "unprobed",
        whole("http_status"),
        str(error)[:200] if isinstance(error, str) and error else None,
        whole("latency_ms"),
        whole("retry_after"),
        network if network in ("error", "timeout") else None,
    )


def child_secrets(request: dict[str, Any]) -> list[str]:
    """The redaction list a child request carries, for parent-side use."""
    raw = request.get("secrets")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def parse_probe_output(stdout: bytes, stderr: bytes,
                       secrets: Sequence[str] = ()) -> dict[str, Any]:
    """Read the child's JSON result, falling back to a stderr-derived failure."""
    for line in reversed(stdout.decode("utf-8", "replace").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and "state" in payload:
            return normalize_probe_result(payload)
    return probe_result("unprobed", error=first_line(stderr, secrets) or "probe failed")


def failed_probe(
    child: subprocess.Popen[bytes], fallback: str, already_killed: bool = False,
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Kill a stuck child, collect its stderr, and classify the failure.

    The whole cleanup is bounded so a hung child cannot stretch the sweep past
    its deadline: SIGKILL is immediate and the stderr drain is short.
    """
    if not already_killed:
        terminate_process_group(child)
    _out, err, _finished = read_streams(child, time.monotonic() + DRAIN_SECONDS)
    reason = first_line(err, secrets) or fallback
    if fallback == "request timeout":
        return probe_result("transient", error=reason, network="timeout")
    return probe_result("unprobed", error=reason)


def probe_in_child(request: dict[str, Any], deadline: float,
                   request_timeout: float) -> dict[str, Any]:
    """Run one probe in its own process group and return its classification.

    The parent's wait is bounded by the earlier of the sweep deadline and a
    per-request monotonic deadline (``request_timeout`` plus a small grace for
    teardown). urllib's timeout limits each blocking socket operation, not the
    whole ``response.read()``, so a server that trickles bytes could otherwise
    hold the parent until the sweep deadline and starve every later route. A
    request that overruns its own timeout is terminated and reported as a
    request timeout; the sweep then continues with the next route.
    """
    if deadline - time.monotonic() <= 0.0:
        return probe_result("unprobed", error="sweep deadline")
    ready_r, ready_w = os.pipe()
    child: subprocess.Popen[bytes] | None = None
    try:
        try:
            child = spawn_probe_child(ready_w)
        except OSError as exc:
            return probe_result("unprobed", error=short_reason(exc))
        register_child(child)
        os.close(ready_w)
        ready_w = -1
        # The child is registered before the request goes out, so a deadline or
        # interrupt during its startup still finds it.
        if not send_request(child, request, deadline):
            return failed_probe(child, "probe failed to start", secrets=child_secrets(request))
        ready_deadline = min(deadline, time.monotonic() + READY_WAIT_SECONDS)
        if not wait_for_ready(ready_r, ready_deadline):
            return failed_probe(child, "probe did not start", secrets=child_secrets(request))
        # Cap the wait at the earlier of the sweep deadline and this request's
        # own deadline. A slow body that dribbles bytes must not consume the
        # whole sweep budget and starve later routes.
        request_deadline = min(
            deadline, time.monotonic() + request_timeout + KILL_GRACE_SECONDS
        )
        out, err, finished = read_streams(child, request_deadline)
        if not finished:
            timed_out = request_deadline < deadline
            reason = "request timeout" if timed_out else "sweep deadline"
            return failed_probe(child, reason, secrets=child_secrets(request))
        reap_child(child)
        return parse_probe_output(out, err, child_secrets(request))
    finally:
        if ready_w != -1:
            try:
                os.close(ready_w)
            except OSError:
                pass
        try:
            os.close(ready_r)
        except OSError:
            pass
        if child is not None:
            # Always signal the group, even if the leader already exited: a
            # descendant outliving its parent is the case that matters.
            terminate_process_group(child)
            _LIVE_CHILDREN.discard(child.pid)


# ---------------------------------------------------------------------------
# Sweep and state assembly
# ---------------------------------------------------------------------------


def parse_utc(value: Any) -> float:
    """Unix time of a utc_timestamp() string; 0 when absent or malformed."""
    try:
        parsed = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return 0.0
    return parsed.replace(tzinfo=timezone.utc).timestamp()


def previous_routes(state_path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Route records of the last published state, by (provider, route_model)."""
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return {
            (str(route["provider"]), str(route["route_model"])): route
            for model in data["models"]
            for route in model["routes"]
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def previous_spend(state_path: Path, today: str) -> dict[str, int]:
    """Probes already made today per provider, including routes no longer listed."""
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if "probe_spend" not in data:  # written before the counter existed
            totals: dict[str, int] = {}
            for old in (route for model in data["models"] for route in model["routes"]):
                if old.get("probe_day") == today:
                    name = str(old["provider"])
                    totals[name] = totals.get(name, 0) + int(old.get("probes_today") or 0)
            return totals
        spend = data["probe_spend"]
        if spend["day"] == today:
            return {str(name): int(count) for name, count in spend["providers"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def prune_previous(previous_path: Path, state_path: Path,
                   done: dict[tuple[str, str], dict[str, Any]], stamp: dict[str, Any]) -> bool:
    """Copy the previous state without what the current catalogue rules out.

    An offline sweep keeps the previous probe results, but only for routes that
    are still listed as free and attested: a new price or a withdrawn attestation
    does not depend on this sweep's network. What is left matches the current
    catalogue, so it carries that catalogue's stamp; otherwise the roster would
    refuse it and keep a route that now costs money. True when a state was written.
    """
    changed = False
    try:
        data = json.loads(previous_path.read_text(encoding="utf-8"))
        for model in data["models"]:
            kept = []
            for route in model["routes"]:
                current = done.get((route["provider"], route["route_model"]))
                if current is None:
                    changed = True
                    continue
                if current.get("attested") is False and route.get("attested") is not False:
                    route, changed = current, True
                kept.append(route)
            model["routes"] = kept
            model["best_available_route"] = best_route(kept)
        data["models"] = [model for model in data["models"] if model["routes"]]
        data.update(stamp)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    if changed:
        write_json_atomic(state_path, data)
    return changed


def daily_cap(limits: Any) -> tuple[int, int | None]:
    """(per-route cap, provider-wide cap or None) for probes per UTC day.

    Probes never take more than a quarter of a declared requests-per-day limit,
    which is shared by the whole provider unless its scope is "model".
    """
    limits = limits if isinstance(limits, dict) else {}
    rpd = as_number(limits.get("rpd"))
    if rpd is None:
        return DAILY_PROBE_CAP, None
    share = int(rpd) // 4
    return min(DAILY_PROBE_CAP, share), None if limits.get("scope") == "model" else share


def schedule(entry: dict[str, Any], result: dict[str, Any], now: float) -> None:
    """Fold a probe result into a route entry and set when to probe it next."""
    state = result["state"]
    entry.update(
        state=state, http_status=result["http_status"], error=result["error"],
        latency_ms=result["latency_ms"],
    )
    if state == "ok":
        entry["failures"] = 0
        entry["last_ok"] = entry["last_probed"]
        wait = DEFAULT_INTERVAL
    elif state in ("quota", "transient"):
        entry["failures"] += 1
        wait = BACKOFF_SECONDS[min(entry["failures"], len(BACKOFF_SECONDS)) - 1]
    else:
        entry["failures"] = 0
        wait = SLOW_RETRY_SECONDS
    entry["next_probe_after"] = result["retry_after"] or int(now + wait)


def derive_available(entry: dict[str, Any]) -> None:
    """available: true for ok, false for gone, otherwise unknown."""
    entry["available"] = {"ok": True, "gone": False}.get(entry["state"])


class Sweep:
    """One pass over the routes, sharing the previous state and probe budget."""

    CARRIED = ("state", "http_status", "error", "latency_ms", "last_probed",
               "next_probe_after", "failures")

    def __init__(self, previous: dict[tuple[str, str], dict[str, Any]],
                 credentials: dict[str, str], credentials_unix: float, deadline: float,
                 request_timeout: float, verbose: bool,
                 callable_ids: set[str] | None, state_path: Path) -> None:
        self.previous = previous
        self.credentials = credentials
        self.credentials_unix = credentials_unix
        self.deadline = deadline
        self.request_timeout = request_timeout
        self.verbose = verbose
        self.callable_ids = callable_ids
        self.providers = load_providers()
        self.today = utc_timestamp()[:10]
        self.done: dict[tuple[str, str], dict[str, Any]] = {}
        # "error", "timeout" or None (got an answer), one per probe run.
        self.network: list[str | None] = []
        # Kept apart from the routes: a route that leaves the catalogue takes its
        # own counter with it, but its probes still used the provider's allowance.
        self.spent = previous_spend(state_path, self.today)

    def offline(self) -> bool:
        """True when every probe run failed without reaching a server.

        A lone timeout is more likely one slow route than a dead network.
        """
        return (
            bool(self.network)
            and all(self.network)
            and ("error" in self.network or len(self.network) > 1)
        )

    def route(self, route: dict[str, Any]) -> dict[str, Any]:
        """The state entry for one catalogue route, probing it when due."""
        listed = self.providers.get(str(route.get("provider") or "").lower()) or {}
        entry = route_entry(route, self.callable_ids, listed.get("opencode_provider"))
        key = (entry["provider"], entry["route_model"])
        if key not in self.done:
            self.fill(entry, route, self.previous.get(key) or {}, listed)
            derive_available(entry)
            self.done[key] = entry
            if self.verbose:
                print(verbose_line(entry), file=sys.stderr)
        return self.done[key]

    def fill(self, entry: dict[str, Any], route: dict[str, Any], old: dict[str, Any],
             listed: dict[str, Any]) -> None:
        """Set an entry's state from a new probe or from the previous one."""
        entry["last_ok"] = old.get("last_ok")
        if old.get("probe_day") == self.today:
            entry["probe_day"] = self.today
            entry["probes_today"] = int(old.get("probes_today") or 0)
        verification = str(route.get("verification") or "")
        if verification not in PROBED_VERIFICATIONS:
            entry["error"] = f"skipped: {verification or 'unverified'} routes are never probed"
            return
        # Checked again here: the catalogue may predate a withdrawn attestation.
        attested = re.split(r"[,\s]+", self.credentials.get("FREE_MODELS_UNBILLED", "").lower())
        if verification == "quota-free" and entry["provider"].lower() not in attested:
            entry["attested"] = False
            entry["last_ok"] = None
            entry["error"] = "skipped: the key could be billed; provider not in FREE_MODELS_UNBILLED"
            return
        request, immediate = plan_probe(route, self.credentials, self.request_timeout, self.providers)
        entry["key_present"] = bool((request or {}).get("secrets"))
        if immediate is not None:
            entry["state"], entry["error"] = immediate["state"], immediate["error"]
            return
        carried = {name: old[name] for name in self.CARRIED if name in old}
        carried["failures"] = int(carried.get("failures") or 0)
        now = time.time()
        waiting = (as_number(old.get("next_probe_after")) or 0) > now
        if old.get("state") == "auth" and (
            old.get("key_present") != entry["key_present"]
            or self.credentials_unix > parse_utc(old.get("last_probed"))
        ):
            waiting = False
        route_cap, provider_cap = daily_cap(route.get("limits") or listed.get("limits"))
        spent = self.spent.get(entry["provider"], 0)
        capped = entry["probes_today"] >= route_cap or (
            provider_cap is not None and spent >= provider_cap
        )
        if waiting or capped or time.monotonic() >= self.deadline:
            entry.update(carried)
            if not old:
                entry["error"] = "daily probe cap" if capped else "sweep deadline"
            return
        result = probe_in_child(request or {}, self.deadline, self.request_timeout)
        if result["state"] == "unprobed":
            entry.update(carried)
            entry["error"] = result["error"]
            return
        entry["failures"] = carried["failures"]
        entry["last_probed"] = utc_timestamp()
        entry["probe_day"] = self.today
        entry["probes_today"] += 1
        self.spent[entry["provider"]] = spent + 1
        self.network.append(result["network"])
        schedule(entry, result, time.time())


def best_route(routes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Best available route: one opencode can call, then lowest latency."""
    candidates = [route for route in routes if route.get("available") is True]
    if not candidates:
        return None

    def sort_key(route: dict[str, Any]) -> tuple[int, int, int, str, str]:
        """Prefer callable, measured latency, provider name, then route model."""
        latency = route.get("latency_ms")
        measured = isinstance(latency, int) and not isinstance(latency, bool)
        return (
            0 if "opencode" in route.get("invocations", {}) else 1,
            0 if measured else 1,
            int(latency) if measured else 0,
            str(route.get("provider") or ""),
            str(route.get("route_model") or ""),
        )

    chosen = min(candidates, key=sort_key)
    return {
        "provider": str(chosen.get("provider") or ""),
        "route_model": str(chosen.get("route_model") or ""),
        # Carry the freshness the skill filters on, so it does not have to join
        # back into routes[] to find it.
        "last_probed": chosen.get("last_probed"),
        "latency_ms": chosen.get("latency_ms"),
        "invocations": chosen.get("invocations", {}),
    }


def model_entry(
    record: dict[str, Any], routes: list[dict[str, Any]],
    lane: str = "ranked", rank: int | None = None,
) -> dict[str, Any]:
    """Build one output model record from a catalogue entry and its probes."""
    model = record.get("model") if isinstance(record.get("model"), dict) else {}
    quality = record.get("quality") if isinstance(record.get("quality"), dict) else {}
    return {
        "model": model_name(record),
        "llmstats_id": model.get("llmstats_id"),
        "organization": model.get("organization") or model.get("creator"),
        "coding": as_number(quality.get("coding")),
        "agentic": as_number(quality.get("agentic")),
        "intelligence": as_number(quality.get("intelligence")),
        "agent_ready": agent_ready(record),
        "rank": rank,
        "rank_basis": "intelligence",
        "lane": lane,
        "score_source": quality.get("score_source"),
        "score_inherited_from": quality.get("score_inherited_from"),
        "routes": routes,
        "best_available_route": best_route(routes),
    }


def summary_counts(models: list[dict[str, Any]], routes_probed: int) -> dict[str, int]:
    """Count routes by trust level across every swept model."""
    available = unknown = dead = 0
    for model in models:
        for route in model["routes"]:
            value = route.get("available")
            if value is True:
                available += 1
            elif value is False:
                dead += 1
            else:
                unknown += 1
    return {
        "models": len(models),
        "routes_probed": routes_probed,
        "available": available,
        "unknown": unknown,
        "dead": dead,
    }


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON via a temp file in the same directory, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def source_repo_root() -> Path:
    """Repository root holding this script (scripts/ + one level up)."""
    return Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the documented command line."""
    parser = argparse.ArgumentParser(
        prog="free-models-probe.py",
        description="Probe free-model routes and write the junior-dev state file.",
    )
    parser.add_argument("--catalogue", default=DEFAULT_CATALOGUE, help="catalogue JSON path")
    parser.add_argument("--state", default=DEFAULT_STATE, help="state JSON output path")
    parser.add_argument(
        "--previous-state",
        default=None,
        help="state to read probe schedules from, when --state is a temporary path",
    )
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="credentials env file")
    parser.add_argument(
        "--expect-sha256",
        default=None,
        help="require the catalogue bytes to match this bare hex digest",
    )
    parser.add_argument(
        "--sweep-budget",
        type=float,
        default=DEFAULT_SWEEP_BUDGET,
        help="total wall-clock budget for the sweep, in seconds",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT,
        help="per-request timeout, in seconds",
    )
    parser.add_argument("--verbose", action="store_true", help="print one line per route")
    args = parser.parse_args(argv)
    if not math.isfinite(args.sweep_budget) or args.sweep_budget <= 0:
        parser.error("--sweep-budget must be a positive number of seconds")
    if not math.isfinite(args.request_timeout) or args.request_timeout <= 0:
        parser.error("--request-timeout must be a positive number of seconds")
    return args


def run_sweep(argv: list[str]) -> int:
    """Load, select, probe within the budget, and publish the state file."""
    started = time.monotonic()
    args = parse_args(argv)
    catalogue_path = Path(os.path.expanduser(args.catalogue))
    state_path = Path(os.path.expanduser(args.state))
    env_path = Path(os.path.expanduser(args.env_file))
    repo_env = source_repo_root() / ".env"
    # The wrapper probes into a temp file, then publishes under its lock and
    # records the hash. Writing the managed file itself would race the timer and
    # make every later run refuse it.
    if ((state_path.parent / "installed-manifest").exists()
            and state_path.name == "free_models_junior.json"):
        print(f"free-models-probe: {state_path} is managed by the timers; "
              "run free-models-refresh.sh --skip-filter instead", file=sys.stderr)
        return 2
    try:
        # The caller may have verified a hash it read separately; pass it so the
        # check is made against the exact bytes parsed here, not a second read.
        catalogue, raw_bytes = load_catalogue(catalogue_path, args.expect_sha256)
        catalogue_unix = catalogue_generated_unix(catalogue)
    except CatalogueError as exc:
        print(f"free-models-probe: {exc}", file=sys.stderr)
        return 3
    # The environment wins over the env file.
    credentials = load_credentials(env_path, repo_env)
    credentials.update((name, value) for name, value in os.environ.items() if value.strip())
    credentials_unix = 0.0
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    for path in (env_path, repo_env, Path(data_home) / "opencode" / "auth.json"):
        try:
            credentials_unix = max(credentials_unix, path.stat().st_mtime)
        except OSError:
            pass
    previous_path = Path(os.path.expanduser(args.previous_state or args.state))
    sweep = Sweep(
        previous_routes(previous_path),
        credentials, credentials_unix,
        started + float(args.sweep_budget), float(args.request_timeout),
        bool(args.verbose), opencode_models(credentials), previous_path,
    )
    models: list[dict[str, Any]] = []
    try:
        for position, (lane, record) in enumerate(select_models(catalogue), 1):
            raw_routes = record.get("free_routes")
            routes = [
                sweep.route(route)
                for route in (raw_routes if isinstance(raw_routes, list) else [])
                if isinstance(route, dict)
            ]
            # Ranked models come first, so their position is their rank.
            rank = position if lane == "ranked" else None
            models.append(model_entry(record, routes, lane, rank))
    finally:
        # Whether the sweep finished, hit its deadline, or was interrupted, no
        # probe child may outlive this process.
        kill_live_children()
    stamp = {
        "catalogue_generated_unix": int(catalogue_unix),
        "catalogue_generation_id": "sha256:" + hashlib.sha256(raw_bytes).hexdigest(),
    }
    if sweep.offline():
        if prune_previous(previous_path, state_path, sweep.done, stamp):
            print("free-models-probe: no network; previous results kept for routes still listed as free",
                  file=sys.stderr)
            return 0
        print(
            f"free-models-probe: all {len(sweep.network)} probes failed with network errors; "
            f"keeping the previous state at {args.previous_state or state_path}",
            file=sys.stderr,
        )
        return 5
    payload = {
        "schema_version": 2,
        "generated_unix": int(time.time()),
        **stamp,
        "source_repo": str(source_repo_root()) if (source_repo_root() / ".git").exists() else "",
        "sweep_budget_seconds": float(args.sweep_budget),
        "probe_spend": {"day": sweep.today, "providers": sweep.spent},
        "models": models,
    }
    write_json_atomic(state_path, payload)
    print(json.dumps(summary_counts(models, len(sweep.network))))
    return 0


def exit_code(exc: SystemExit) -> int:
    """Translate an argparse SystemExit into a return code."""
    code = exc.code
    if code is None:
        return 0
    return code if isinstance(code, int) else 2


def main(argv: list[str] | None = None) -> int:
    """Dispatch the hidden child mode, or run the sweep."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    try:
        if "--probe-one" in args_list:
            return probe_one_main()
        return run_sweep(args_list)
    except KeyboardInterrupt:
        print("free-models-probe: interrupted", file=sys.stderr)
        return 130
    except SystemExit as exc:
        return exit_code(exc)
    except Exception:  # noqa: BLE001 - top-level guard for unexpected failures
        traceback.print_exc()
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
