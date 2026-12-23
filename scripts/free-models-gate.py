#!/usr/bin/env python3
"""Refuse a catalogue that is empty, or smaller because a feed failed.

Usage: free-models-gate.py [--strict] OLD.json NEW.json

Shared by the refresh script and the Pages workflow. A partial catalogue is
accepted once OLD is over 24 hours old, so a feed that stays dead cannot freeze
the pipeline. An unreadable OLD passes, unless --strict is given and a source
failed: then nothing shows that the new catalogue is complete.

Exit codes: 0 accept, 1 reject.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any

MAX_HOLD_SECONDS = 24 * 3600


def all_models(catalogue: dict[str, Any]) -> list[dict[str, Any]]:
    return catalogue["models"] + catalogue.get("unproven", [])


def failed_sources(summary: dict[str, Any]) -> set[str]:
    failed = {n for n, s in (summary.get("sources") or {}).items() if not s.get("ok", True)}
    return failed | {e.split(":", 1)[0] for e in summary.get("source_errors") or []}


def routes(models: list[dict[str, Any]]) -> dict[tuple[Any, Any], Any]:
    return {(r.get("provider"), r.get("route_model")): r.get("source")
            for m in models for r in m.get("free_routes", [])}


def rejection(old: dict[str, Any] | None, new: dict[str, Any], now: float, strict: bool) -> str | None:
    """Why NEW must not replace OLD, or None."""
    failed = failed_sources(new["summary"])
    if old is None:
        if strict and (failed or not new["models"]):
            return f"no previous catalogue to compare with, and incomplete: {', '.join(sorted(failed)) or 'empty'}"
        return None
    if old["models"] and not new["models"]:
        return "new catalogue is empty"
    kept = routes(all_models(new))
    lost = {source for route, source in routes(all_models(old)).items() if route not in kept}
    age = now - ((old.get("summary") or {}).get("generated_unix") or 0)
    if failed & lost and age < MAX_HOLD_SECONDS:
        return f"routes lost because of failed sources: {', '.join(sorted(failed & lost))}"
    return None


def main(argv: list[str]) -> int:
    strict = "--strict" in argv
    old_path, new_path = [a for a in argv if a != "--strict"]
    try:
        with open(old_path, encoding="utf-8") as handle:
            old = json.load(handle)
        all_models(old)
    except (OSError, ValueError, KeyError, TypeError):
        old = None
    with open(new_path, encoding="utf-8") as handle:
        new = json.load(handle)
    reason = rejection(old, new, time.time(), strict)
    if reason:
        print(f"free-models-gate: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
