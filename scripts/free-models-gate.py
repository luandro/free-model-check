#!/usr/bin/env python3
"""Refuse a catalogue that is empty, or smaller because a feed failed.

Usage: free-models-gate.py [--strict] [--max-hold-hours N] OLD.json NEW.json

Shared by the refresh script and the Pages workflow. A partial catalogue is
accepted once OLD is over N hours old (default 24), so a feed that stays dead
cannot freeze the pipeline. Locally N is 5: the probe and pick scripts refuse a
catalogue older than 6 hours, and holding it longer would stop every provider. An unreadable OLD passes, unless --strict is given and a source
failed: then nothing shows that the new catalogue is complete.

Exit codes: 0 accept, 1 reject.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any


def all_models(catalogue: dict[str, Any]) -> list[dict[str, Any]]:
    return catalogue["models"] + catalogue.get("unproven", [])


def failed_sources(summary: dict[str, Any]) -> set[str]:
    failed = {n for n, s in (summary.get("sources") or {}).items() if not s.get("ok", True)}
    return failed | {e.split(":", 1)[0] for e in summary.get("source_errors") or []}


def routes(models: list[dict[str, Any]]) -> dict[tuple[Any, Any], Any]:
    return {(r.get("provider"), r.get("route_model")): r.get("source")
            for m in models for r in m.get("free_routes", [])}


def rejection(old: dict[str, Any] | None, new: dict[str, Any], now: float, strict: bool,
              max_hold: float = 24 * 3600) -> str | None:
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
    if failed & lost and age < max_hold:
        return f"routes lost because of failed sources: {', '.join(sorted(failed & lost))}"
    return None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="free-models-gate.py")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--max-hold-hours", type=float, default=24)
    parser.add_argument("old")
    parser.add_argument("new")
    args = parser.parse_args(argv)
    try:
        with open(args.old, encoding="utf-8") as handle:
            old = json.load(handle)
        all_models(old)
    except (OSError, ValueError, KeyError, TypeError):
        old = None
    with open(args.new, encoding="utf-8") as handle:
        new = json.load(handle)
    reason = rejection(old, new, time.time(), args.strict, args.max_hold_hours * 3600)
    if reason:
        print(f"free-models-gate: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
