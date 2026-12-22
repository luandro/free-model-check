#!/usr/bin/env python3
"""Compare two free_models.json catalogues and say what changed. Stdlib only.

Events are per route (provider + model id + endpoint), except score changes
(per model) and the Artificial Analysis index version.

A route missing because its feed failed is reported as a failed source, never
as vanished. "price-gained" needs positive evidence: the new catalogue must
list the route in a "priced_routes" array ({"provider", "route_model"}); a
route that merely disappears is only "vanished".
"""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from free_model_cache import atomic_write

HISTORY_MAX_BYTES = 1_000_000
SCORE_KEYS = ("intelligence", "coding", "agentic")
EVENT_TYPES = ("index-version-changed", "price-gained", "vanished", "appeared", "score-changed")


def default_history() -> Path:
    base = os.environ.get("XDG_STATE_HOME", "")
    root = Path(base) if os.path.isabs(base) else Path.home() / ".local" / "state"
    return root / "free-model-check" / "history.jsonl"


def _records(catalogue: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for section in ("models", "unproven"):
        yield from catalogue.get(section) or []


def _model_key(record: dict[str, Any]) -> str:
    model = record.get("model") or {}
    for field in ("aa_slug", "llmstats_id", "stealthmark_id", "name"):
        if model.get(field):
            return str(model[field])
    return ""


def _route_key(route: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(route.get("provider") or "").lower(),
        str(route.get("route_model") or ""),
        str(route.get("api_base") or "").lower(),
    )


def _routes(catalogue: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record in _records(catalogue):
        for route in record.get("free_routes") or []:
            out[_route_key(route)] = {
                "model": (record.get("model") or {}).get("name") or _model_key(record),
                "provider": route.get("provider"),
                "route_model": route.get("route_model"),
                "source": route.get("source"),
            }
    return out


def failed_sources(catalogue: dict[str, Any]) -> dict[str, str]:
    """Source name to error for every feed that failed in that run."""
    summary = catalogue.get("summary") or {}
    failed: dict[str, str] = {}
    for message in summary.get("source_errors") or []:
        name, _, error = str(message).partition(":")
        failed[name.strip()] = error.strip()
    for name, info in (summary.get("sources") or {}).items():
        if isinstance(info, dict) and info.get("ok") is False:
            failed[name] = str(info.get("error") or failed.get(name) or "failed")
    return failed


def _scores(catalogue: dict[str, Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    out = {}
    for record in _records(catalogue):
        quality = record.get("quality") or {}
        name = (record.get("model") or {}).get("name") or _model_key(record)
        out[_model_key(record)] = (name, {key: quality.get(key) for key in SCORE_KEYS})
    return out


def compare(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    old_summary, new_summary = old.get("summary") or {}, new.get("summary") or {}
    failed, failed_before = failed_sources(new), failed_sources(old)
    requested = new_summary.get("sources_requested")
    old_routes, new_routes = _routes(old), _routes(new)
    priced = {_route_key(route)[:2] for route in new.get("priced_routes") or []}
    events: list[dict[str, Any]] = []

    before_version = old_summary.get("artificial_analysis_index_version")
    after_version = new_summary.get("artificial_analysis_index_version")
    if None not in (before_version, after_version) and before_version != after_version:
        events.append({"type": "index-version-changed", "old": before_version, "new": after_version})

    unchecked: dict[str, int] = {}
    for key in sorted(old_routes.keys() - new_routes.keys()):
        route = old_routes[key]
        source = route["source"]
        if key[:2] in priced:
            events.append({"type": "price-gained", **route})
        elif source in failed or (requested not in (None, "all") and source != requested):
            unchecked[source] = unchecked.get(source, 0) + 1
        else:
            events.append({"type": "vanished", **route})

    for key in sorted(new_routes.keys() - old_routes.keys()):
        event = {"type": "appeared", **new_routes[key]}
        if event["source"] in failed_before:
            event["after_source_failure"] = True
        events.append(event)

    old_scores, new_scores = _scores(old), _scores(new)
    for key in sorted(old_scores.keys() & new_scores.keys()):
        before, after = old_scores[key][1], new_scores[key][1]
        if before != after:
            events.append({"type": "score-changed", "model": new_scores[key][0], "old": before, "new": after})

    events.sort(key=lambda event: EVENT_TYPES.index(event["type"]))
    return {
        "old_generated_unix": old_summary.get("generated_unix"),
        "new_generated_unix": new_summary.get("generated_unix"),
        "events": events,
        "source_failed": [
            {"source": name, "error": failed.get(name, "not requested"), "routes_unchecked": unchecked.get(name, 0)}
            for name in sorted(failed.keys() | unchecked.keys())
        ],
    }


def _clean(value: Any) -> str:
    """Feed text is untrusted: keep control characters out of the terminal."""
    return "".join(ch for ch in str(value) if ch.isprintable())


def format_text(report: dict[str, Any]) -> str:
    lines = [
        f"source failed: {f['source']}: {f['error'][:200]} ({f['routes_unchecked']} route(s) not checked)"
        for f in report["source_failed"]
    ]
    for event in report["events"]:
        kind = event["type"]
        if kind == "index-version-changed":
            line = f"{kind}: {event['old']} to {event['new']}; scores are not comparable"
        elif kind == "score-changed":
            diff = ", ".join(
                f"{key} {event['old'][key]} to {event['new'][key]}"
                for key in SCORE_KEYS
                if event["old"][key] != event["new"][key]
            )
            line = f"{kind}: {event['model']}: {diff}"
        else:
            line = f"{kind}: {event['model']} ({event['provider']}/{event['route_model']})"
            if event.get("after_source_failure"):
                line += " (its source had failed in the previous run)"
        lines.append(line)
    return "\n".join(_clean(line) for line in lines) or "no changes"


def append_history(path: Path, report: dict[str, Any], max_bytes: int = HISTORY_MAX_BYTES) -> None:
    """Append one JSON line, dropping the oldest lines beyond `max_bytes`."""
    record = {"ts": int(time.time()), **report}
    record["source_failed"] = [dict(f, error=f["error"][:200]) for f in report["source_failed"]]
    line = json.dumps(record, separators=(",", ":")).encode("utf-8")
    if len(line) >= max_bytes:
        counts: dict[str, int] = {}
        for event in report["events"]:
            counts[event["type"]] = counts.get(event["type"], 0) + 1
        record = {"ts": record["ts"], "truncated": True, "counts": counts}
        line = json.dumps(record, separators=(",", ":")).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lines = path.read_bytes().splitlines()
    except FileNotFoundError:
        lines = []
    lines.append(line)
    size = sum(len(item) + 1 for item in lines)
    drop = 0
    while size > max_bytes and drop < len(lines) - 1:
        size -= len(lines[drop]) + 1
        drop += 1
    atomic_write(path, b"".join(item + b"\n" for item in lines[drop:]))


def notify(report: dict[str, Any]) -> None:
    """Desktop notification, only when something changed and notify-send exists."""
    command = shutil.which("notify-send")
    if not command or not (report["events"] or report["source_failed"]):
        return
    lines = format_text(report).splitlines()
    if len(lines) > 6:
        lines = lines[:5] + [f"and {len(lines) - 5} more"]
    try:
        subprocess.run(
            [command, "--", "free-model-check", html.escape("\n".join(lines), quote=False)],
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass  # no notification daemon is not a failure


def load_catalogue(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("not a catalogue: no models list")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare two free_models.json catalogues.")
    parser.add_argument("old", type=Path, help="previous catalogue")
    parser.add_argument("new", type=Path, help="current catalogue")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--history", type=Path, help="JSONL history file (default: XDG state directory)")
    parser.add_argument("--no-history", action="store_true", help="do not record this comparison")
    parser.add_argument("--notify", action="store_true", help="send changes through notify-send")
    args = parser.parse_args(argv)

    if not args.old.exists():
        print(f"No previous catalogue at {args.old}; nothing to compare.", file=sys.stderr)
        return 0
    try:
        report = compare(load_catalogue(args.old), load_catalogue(args.new))
    except (OSError, ValueError) as exc:
        print(f"Cannot compare catalogues: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2) if args.json else format_text(report))
    status = 0
    if not args.no_history:
        try:
            append_history(args.history or default_history(), report)
        except OSError as exc:
            print(f"Cannot write history: {exc}", file=sys.stderr)
            status = 1
    if args.notify:
        notify(report)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
