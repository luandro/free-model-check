#!/usr/bin/env python3
"""Provider registry and key detection for free LLM routes.

model_providers.json lists every provider API key name this project knows, how
to list that provider's free models, or why it is not queried.

A key being present never makes a route free. A route is listed only when the
provider publishes a zero price for it, or documents it as free. "quota-free"
providers can bill the same key, so their routes are also left out until the
user names them in FREE_MODELS_UNBILLED (for example "gemini,groq").

Key values are sent only to the provider's own host and are never printed.

    python3 free_model_providers.py detect
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

REGISTRY_PATH = Path(__file__).resolve().with_name("model_providers.json")
UNBILLED_ENV = "FREE_MODELS_UNBILLED"
USER_AGENT = "free-model-filter/1.0"


def _filter():
    # Imported on use: free_model_filter imports this module.
    import free_model_filter

    return free_model_filter


def load_registry(path: Path = REGISTRY_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_providers(path: Path = REGISTRY_PATH) -> list[dict[str, Any]]:
    return load_registry(path)["providers"]


def _present_key(entry: dict[str, Any], environ: Mapping[str, str]) -> str | None:
    for name in entry.get("env_any") or entry.get("env_all") or []:
        if environ.get(name, "").strip():
            return name
    return None


def _unbilled(entry: dict[str, Any], environ: Mapping[str, str]) -> bool:
    names = re.split(r"[,\s]+", environ.get(UNBILLED_ENV, "").lower())
    return entry["id"] in names


def _attestation_missing(entry: dict[str, Any], environ: Mapping[str, str]) -> bool:
    return entry.get("class") == "quota-free" and not _unbilled(entry, environ)


def detect(environ: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Key names found in the environment and what happens to each. No values."""
    environ = os.environ if environ is None else environ
    registry = load_registry()
    known = set(registry.get("known_non_provider_keys", []))
    found: list[dict[str, Any]] = []

    def add(provider_id: str | None, env_key: str, status: str, reason: str) -> None:
        found.append({"id": provider_id, "env_key": env_key, "status": status, "reason": reason})

    for entry in registry["providers"]:
        known.update(entry.get("env_any", []) + entry.get("env_all", []))
        env_key = _present_key(entry, environ)
        if env_key is None:
            continue
        missing = [n for n in entry.get("env_all", []) if not environ.get(n, "").strip()]
        if missing:
            add(entry["id"], env_key, "incomplete", "also needs " + ", ".join(missing))
        elif entry.get("not_queried"):
            add(entry["id"], env_key, "not-queried", entry["not_queried"])
        elif _attestation_missing(entry, environ):
            add(
                entry["id"],
                env_key,
                "needs-attestation",
                f"the same key can be billed; add {entry['id']} to {UNBILLED_ENV} if the account is not",
            )
        else:
            add(entry["id"], env_key, "queried", entry["free_rule"])

    for name in sorted(environ):
        if name.endswith("_API_KEY") and name not in known and environ[name].strip():
            add(None, name, "unrecognised", "not in model_providers.json; never sent anywhere")
    return found


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    # urllib forwards request headers, keys included, to wherever it is sent.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (new.scheme, new.netloc.lower()) != (old.scheme, old.netloc.lower()):
            raise urllib.error.HTTPError(req.full_url, code, "cross-host redirect refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> Any:
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    )
    with urllib.request.build_opener(_SameHostRedirects).open(req, timeout=timeout) as response:
        # Decimal, so a tiny published price cannot underflow to 0.0 and pass as free.
        return json.loads(response.read().decode("utf-8"), parse_float=Decimal)


def _auth_headers(entry: dict[str, Any], key: str) -> dict[str, str]:
    auth = entry.get("list_auth", "none")
    if auth == "none":
        return {}
    listing = urllib.parse.urlsplit(entry["list_url"])
    base = urllib.parse.urlsplit(entry["base_url"])
    if listing.scheme != "https" or listing.netloc != base.netloc:
        raise RuntimeError(f"{entry['id']}: refusing to send a key outside {base.netloc}")
    if auth == "bearer":
        return {"Authorization": f"Bearer {key}"}
    if auth.startswith("header:"):
        return {auth.split(":", 1)[1]: key}
    raise RuntimeError(f"{entry['id']}: unknown list_auth {auth!r}")


def _rows(doc: Any, key: str = "data") -> list[dict[str, Any]]:
    rows = doc.get(key) if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("unexpected models response shape")
    return [r for r in rows if isinstance(r, dict)]


def _context(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _text_chat(inputs: Any, outputs: Any) -> bool:
    if isinstance(inputs, str):
        inputs = inputs.split(",")
    if isinstance(outputs, str):
        outputs = outputs.split(",")
    return isinstance(inputs, list) and "text" in inputs and outputs == ["text"]


# AIHubMix states its free-model limits only in the description prose.
_LIMIT_PATTERNS = {
    "rpm": r"(\d[\d,]*)\s+(?:total\s+)?requests\s+per\s+minute",
    "rpd": r"(\d[\d,]*)\s+(?:total\s+)?requests\s+per\s+day",
    "tpd": r"(\d+)\s+million\s+(?:free\s+)?tokens",
}


def _prose_limits(text: str) -> dict[str, int] | None:
    limits = {}
    for name, pattern in _LIMIT_PATTERNS.items():
        match = re.search(pattern, text, re.I)
        if match:
            value = int(match.group(1).replace(",", ""))
            limits[name] = value * 1_000_000 if name == "tpd" else value
    if not limits:
        return None
    # Each model's description states its own figures, and they differ, so the
    # quota is read as per model rather than shared by the whole provider.
    return {**limits, "scope": "model"}


def _aihubmix(entry: dict[str, Any], doc: Any) -> list[dict[str, Any]]:
    fmf = _filter()
    models = []
    for row in _rows(doc):
        if row.get("types") != "llm" or not _text_chat(row.get("input_modalities"), row.get("output_modalities")):
            continue
        if row.get("retire_stage", "active") != "active" or row.get("retired_at") or row.get("deprecated_at"):
            continue
        if not fmf.prices_all_zero(row.get("pricing"), required=(("input",), ("output",))):
            continue
        # pricing can read zero while pricing_lines carries the real fee.
        lines = row.get("pricing_lines") or []
        if not all(isinstance(x, dict) and fmf.price_zero(x.get("cost_usd")) for x in lines):
            continue
        models.append(
            {
                "id": row.get("model_id"),
                "name": row.get("model_name"),
                # "coding-glm-4.7" is AIHubMix's own route name for glm-4.7, as its
                # variant_of shows where it is filled in. It is often left empty.
                "base_model": re.sub(r"^coding-", "", str(row.get("variant_of") or row.get("model_id") or "")),
                "context": _context(row.get("context_length")),
                "tool_call": row.get("tool_call") if isinstance(row.get("tool_call"), bool) else None,
                "limits": _prose_limits(str(row.get("desc") or "")),
            }
        )
    return models


def _zenmux(entry: dict[str, Any], doc: Any) -> list[dict[str, Any]]:
    fmf = _filter()
    models = []
    for row in _rows(doc):
        if not _text_chat(row.get("input_modalities"), row.get("output_modalities")):
            continue
        pricings = row.get("pricings")
        if not isinstance(pricings, dict) or not (pricings.get("prompt") and pricings.get("completion")):
            continue
        if not all(
            isinstance(tiers, list)
            and all(isinstance(t, dict) and fmf.price_zero(t.get("value")) for t in tiers)
            for tiers in pricings.values()
        ):
            continue
        models.append(
            {
                "id": row.get("id"),
                # "Vendor: Model" display names; the vendor is already in the id.
                "name": re.sub(r"^[^:]+:\s+", "", str(row.get("display_name") or "")),
                "context": _context(row.get("context_length")),
                "tool_call": None,
            }
        )
    return models


def _documented(entry: dict[str, Any], doc: Any) -> list[dict[str, Any]]:
    """Documented free models that the provider's list still serves."""
    served: dict[str, dict[str, Any]] = {}
    gemini = isinstance(doc, dict) and "models" in doc
    for row in _rows(doc, "models" if gemini else "data"):
        if row.get("active") is False:
            continue
        methods = row.get("supportedGenerationMethods")
        if methods is not None and "generateContent" not in methods:
            continue
        rid = str(row.get("name" if gemini else "id") or "")
        served[rid[len("models/") :] if rid.startswith("models/") else rid] = row
    models = []
    for known in entry["models"]:
        row = served.get(known["id"])
        if row is None:
            continue
        listed = row.get("inputTokenLimit") or row.get("context_window") or row.get("context_length")
        models.append(
            {
                "id": known["id"],
                "name": row.get("displayName"),
                "context": _context(listed) or known.get("context"),
                "tool_call": known.get("tool_call"),
            }
        )
    if not models:
        # A renamed or retired line-up must show up as a failed source, not as
        # a provider that quietly has nothing free.
        raise RuntimeError("none of the documented free models is in the provider's list")
    return models


ADAPTERS: dict[str, Callable[[dict[str, Any], Any], list[dict[str, Any]]]] = {
    "aihubmix": _aihubmix,
    "zenmux": _zenmux,
    "documented": _documented,
}


def queryable(entry: dict[str, Any], environ: Mapping[str, str]) -> bool:
    """Whether fetch_provider would send a request for this entry."""
    if not entry.get("adapter") or entry.get("not_queried") or _attestation_missing(entry, environ):
        return False
    return entry.get("list_auth", "none") == "none" or _present_key(entry, environ) is not None


def fetch_provider(
    entry: dict[str, Any],
    environ: Mapping[str, str] | None = None,
    http_get: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Free routes of one registry entry, as plain dicts.

    Returns [] without any request when the entry is not queried, needs a key
    that is absent, or is quota-free without attestation. Failures raise
    RuntimeError. http_get(url, headers=...) returns parsed JSON; leave it unset
    outside tests, because the default refuses cross-host redirects.
    """
    environ = os.environ if environ is None else environ
    if not queryable(entry, environ):
        return []
    present = _present_key(entry, environ)
    needs_key = entry.get("list_auth", "none") != "none"
    key = environ[present].strip() if needs_key else ""
    headers = _auth_headers(entry, key)
    try:
        doc = (http_get or http_get_json)(entry["list_url"], headers=headers)
        models = ADAPTERS[entry["adapter"]](entry, doc)
    except Exception as exc:
        message = f"{entry['id']}: {exc}"
        if key:
            message = message.replace(key, "[redacted]")
        # from None: the chained exception may quote the key.
        raise RuntimeError(message) from None

    fmf = _filter()
    routes = []
    for model in models:
        rid = str(model.get("id") or "").strip()
        if not rid or rid in entry.get("exclude", []):
            continue
        name = re.sub(r"\s*\(free\)\s*$", "", str(model.get("name") or rid), flags=re.I)
        routes.append(
            {
                "provider": entry["id"],
                "route_model": rid,
                "model_name": name,
                "api_base": entry["base_url"],
                "aliases": fmf.alias_variants(rid, name, model.get("base_model") or ""),
                "verification": entry["class"],
                "trains_on_prompts": entry.get("trains"),
                "trains_source": entry.get("trains_source"),
                "context": model.get("context"),
                "tool_call": model.get("tool_call"),
                "client": entry.get("client"),
                "env_key": present or (entry.get("env_any") or [None])[0],
                "limits": model.get("limits") or entry.get("limits"),
            }
        )
    return routes


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["detect"]:
        print("usage: free_model_providers.py detect", file=sys.stderr)
        return 2
    found = detect()
    for item in found:
        print(f"{item['env_key']}\t{item['id'] or '-'}\t{item['status']}\t{item['reason']}")
    if not found:
        print("No provider API key names found in the environment.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
