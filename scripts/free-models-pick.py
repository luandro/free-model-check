#!/usr/bin/env python3
"""Print one usable free model id from the junior state file.

Usage: free-models-pick.py [--for coding|general] [--private] [--harness NAME]
                           [--exclude ID] [--include-unproven] [--min-context N]
                           [--json] [--list]

Exit codes: 0 picked, 1 nothing eligible, 2 unusable state. Reasons go to stderr.

free-models-roster.py loads this file for the state checks and ordering.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_STATE = "~/.software-factory/free_models_junior.json"
MAX_CATALOGUE_AGE_SECONDS = 6 * 3600
MAX_PROBE_AGE_SECONDS = 2 * 3600
CLOCK_SKEW_SECONDS = 300


class UnusableState(Exception):
    """The state file cannot be trusted."""


def number(value: Any) -> float | None:
    """A finite JSON number, else None (bool is not a number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def unix_time(value: Any) -> float | None:
    """Read a unix number or an ISO-8601 timestamp; None when unparseable."""
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.timestamp() if parsed.tzinfo else None
    return number(value)


def read_json(path: Path) -> tuple[dict[str, Any], bytes]:
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise UnusableState(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise UnusableState(f"{path} is not a JSON object")
    return data, raw


def load_state(path: Path, now: float) -> dict[str, Any]:
    """Load the junior state and refuse anything stale, old-format or mismatched."""
    state, _raw = read_json(path)
    version = state.get("schema_version", 1)
    if version != 2:
        raise UnusableState(
            f"{path} has schema_version {version}; version 2 is required. "
            "Update the install and run a refresh and probe."
        )
    models = state.get("models")
    if not isinstance(models, list) or not all(
        isinstance(model, dict)
        and isinstance(model.get("routes"), list)
        and all(isinstance(route, dict) for route in model["routes"])
        for model in models
    ):
        raise UnusableState(f"{path} has a malformed models list")
    generated = number(state.get("catalogue_generated_unix"))
    if generated is None or generated > now + CLOCK_SKEW_SECONDS:
        raise UnusableState("catalogue_generated_unix is missing or in the future")
    if now - generated > MAX_CATALOGUE_AGE_SECONDS:
        raise UnusableState("catalogue is older than 6 hours; run a refresh")
    catalogue, raw = read_json(path.with_name("free_models.json"))
    if state.get("catalogue_generation_id") != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise UnusableState(
            "catalogue_generation_id does not match free_models.json; wait for the next probe"
        )
    summary = catalogue.get("summary")
    if state.get("offline") is True or (isinstance(summary, dict) and summary.get("offline") is True):
        raise UnusableState("catalogue was built offline; prices are not verified")
    return state


def sort_key(model: dict[str, Any], purpose: str) -> tuple[Any, ...]:
    """Ranked models by score, a missing one last, then the unproven ones by name."""
    order = ("coding", "agentic", "intelligence") if purpose == "coding" else (
        "intelligence", "coding", "agentic")
    unproven = model.get("lane") == "unproven"
    key: list[Any] = [unproven]
    for name in order:
        score = None if unproven else number(model.get(name))
        key.append(math.inf if score is None else -score)
    key.append(str(model.get("model") or ""))
    return tuple(key)


def invocation(route: dict[str, Any], harness: str) -> str | None:
    table = route.get("invocations")
    value = table.get(harness) if isinstance(table, dict) else None
    return value if isinstance(value, str) and value else None


def route_ok(route: dict[str, Any]) -> bool:
    return route.get("available") is True and route.get("state") in (None, "ok")


def base_id(model_id: str) -> str:
    """A model id without its #variant."""
    return model_id.split("#", 1)[0]


def candidates(state: dict[str, Any], args: argparse.Namespace,
               now: float) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Eligible routes in pick order, plus counts of why others were refused."""
    found: list[dict[str, Any]] = []
    refused: dict[str, int] = {}
    seen: set[str] = set()
    excluded = set(args.exclude)

    def refuse(reason: str) -> None:
        refused[reason] = refused.get(reason, 0) + 1

    for model in sorted(state["models"], key=lambda item: sort_key(item, args.purpose)):
        usable: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for route in model["routes"]:
            model_id = invocation(route, args.harness)
            probed = unix_time(route.get("last_probed"))
            context = number(route.get("context"))
            if model.get("agent_ready") is not True:
                refuse("not agent-ready")
            elif model.get("lane") == "unproven" and not args.include_unproven:
                refuse("unproven (use --include-unproven)")
            elif not route_ok(route):
                refuse("not available")
            elif model_id is None:
                refuse(f"no {args.harness} invocation")
            elif probed is None or not -CLOCK_SKEW_SECONDS <= now - probed <= MAX_PROBE_AGE_SECONDS:
                refuse("probe older than 2 hours")
            elif args.private and route.get("trains_on_prompts") is not False:
                refuse("may train on prompts")
            elif args.min_context and (context is None or context < args.min_context):
                refuse("context too small or unknown")
            elif model_id in excluded or base_id(model_id) in excluded:
                refuse("excluded")
            else:
                latency = number(route.get("latency_ms"))
                usable.append(((
                    route.get("trains_on_prompts") is not False,
                    math.inf if latency is None else latency,
                    model_id,
                ), {
                    "id": model_id,
                    "model": model.get("model"),
                    "rank": model.get("rank"),
                    "lane": model.get("lane"),
                    "intelligence": model.get("intelligence"),
                    "coding": model.get("coding"),
                    "agentic": model.get("agentic"),
                    "provider": route.get("provider"),
                    "route_model": route.get("route_model"),
                    "trains_on_prompts": route.get("trains_on_prompts"),
                    "context": route.get("context"),
                    "variant": route.get("variant"),
                    "env_key": route.get("env_key"),
                    "last_probed": route.get("last_probed"),
                }))
        for _key, entry in sorted(usable, key=lambda item: item[0]):
            if entry["id"] not in seen:
                seen.add(entry["id"])
                found.append(entry)
    return found, refused


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="free-models-pick.py",
                                     description="Print one usable free model id.")
    parser.add_argument("--state", default=DEFAULT_STATE, help="junior state JSON path")
    parser.add_argument("--for", dest="purpose", choices=("coding", "general"), default="general")
    parser.add_argument("--private", action="store_true",
                        help="only routes known not to train on prompts")
    parser.add_argument("--harness", default="opencode")
    parser.add_argument("--exclude", action="append", default=[], metavar="ID")
    parser.add_argument("--include-unproven", action="store_true")
    parser.add_argument("--min-context", type=int, default=0, metavar="N")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--list", action="store_true", help="print every eligible id")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now = time.time()
    try:
        state = load_state(Path(args.state).expanduser(), now)
    except UnusableState as exc:
        print(f"free-models-pick: {exc}", file=sys.stderr)
        return 2
    found, refused = candidates(state, args, now)
    if not found:
        detail = ", ".join(f"{count} {reason}" for reason, count in sorted(refused.items()))
        print(f"free-models-pick: nothing eligible ({detail or 'no routes in state'})",
              file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(found if args.list else found[0], indent=2))
    else:
        for entry in found if args.list else found[:1]:
            print(entry["id"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
