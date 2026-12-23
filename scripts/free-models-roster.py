#!/usr/bin/env python3
"""Propose changes to roles.junior.chain_free in the software-factory roster.

Usage: free-models-roster.py [--roster PATH] [--state PATH] [--apply] [--allow-training]

The default is a dry run that prints a unified diff. Only entries marked
"managed_by": "free-model-check" are touched; hand-written ones stay as they are.

Exit codes: 0 done (with or without changes), 2 unusable state or roster.
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
import time
from datetime import date
from pathlib import Path
from typing import Any

DEFAULT_ROSTER = "~/.software-factory/roster.json"
MANAGER = "free-model-check"
HOLD_DAYS = 7
NOT_OK_SECONDS = 48 * 3600
HARNESS = "opencode"


def _load_pick() -> Any:
    """The sibling pick script owns the state checks and the ranking order."""
    spec = importlib.util.spec_from_file_location(
        "free_models_pick", Path(__file__).resolve().parent / "free-models-pick.py")
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(module)
    return module


pick = _load_pick()


class RosterError(Exception):
    """The roster cannot be read or safely written."""


def is_managed(entry: Any) -> bool:
    return (isinstance(entry, dict) and entry.get("managed_by") == MANAGER
            and str(entry.get("id", "")).startswith("fm-"))


def status_date(status: str) -> date | None:
    """The latest YYYY-MM-DD named in a status line."""
    found = []
    for text in re.findall(r"\d{4}-\d{2}-\d{2}", status):
        try:
            found.append(date.fromisoformat(text))
        except ValueError:
            pass
    return max(found, default=None)


def hand_models(junior: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Base ids already listed by hand, and those listed as dead."""
    entries = []
    for key in ("chain_free", "chain_fallback", "hard"):
        value = junior.get(key)
        entries += value if isinstance(value, list) else [value]
    hand = {pick.base_id(str(e["model"])) for e in entries
            if isinstance(e, dict) and e.get("model") and not is_managed(e)}
    dead = {pick.base_id(text.split()[0]) for text in junior.get("dead") or []
            if isinstance(text, str) and text.split()}
    return hand, dead


def propose(roster: dict[str, Any], state: dict[str, Any], now: float,
            allow_training: bool) -> tuple[list[Any], list[str]]:
    """Return the new chain_free list and notes for the user."""
    junior = roster.get("roles", {}).get("junior")
    if not isinstance(junior, dict) or not isinstance(junior.get("chain_free"), list):
        raise RosterError("roster has no roles.junior.chain_free list")
    chain = junior["chain_free"]
    notes: list[str] = []
    today = date.fromtimestamp(now)
    ok_status = f"ok {today.isoformat()} ({MANAGER})"

    # Every opencode route in the state, keyed by id without #variant, in rank order.
    routes: dict[str, tuple[int, dict[str, Any], dict[str, Any]]] = {}
    # The same by provider/route_model, which stays when opencode is unavailable.
    by_route: dict[str, tuple[int, dict[str, Any], dict[str, Any]]] = {}
    ordered = sorted(state["models"], key=lambda m: pick.sort_key(m, "general"))
    for position, model in enumerate(ordered):
        for route in model["routes"]:
            model_id = pick.invocation(route, HARNESS)
            # A route that lost its invocation is still the same route.
            key = pick.base_id(model_id or f"{route.get('provider')}/{route.get('route_model')}")
            routes.setdefault(key, (position, model, route))
            by_route.setdefault(f"{route.get('provider')}/{route.get('route_model')}", (position, model, route))

    def find(entry: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, Any]] | None:
        return routes.get(pick.base_id(str(entry.get("model", "")))) or by_route.get(str(entry.get("route")))

    hand, dead = hand_models(junior)

    managed: list[dict[str, Any]] = []
    for original in chain:
        if not is_managed(original):
            continue
        entry = dict(original)
        found = find(entry)
        # Checked before the hold below: cost and privacy outrank an edited status.
        # A route that got a price simply leaves the free catalogue, so a missing
        # one can no longer be assumed free. It is added back if it returns.
        if found is None:
            notes.append(f"removing {entry['id']}: no longer listed as free")
            continue
        _position, _model, route = found
        if route.get("attested") is False:
            notes.append(f"removing {entry['id']}: its key could be billed (FREE_MODELS_UNBILLED)")
            continue
        if route.get("trains_on_prompts") is not False and not allow_training:
            notes.append(f"removing {entry['id']}: may train on prompts")
            continue
        status = str(entry.get("status", ""))
        if status != entry.get("managed_status"):
            edited = status_date(status) or status_date(str(entry.get("held_since", "")))
            if edited is None:
                entry["held_since"] = today.isoformat()
                edited = today
            if (today - edited).days < HOLD_DAYS:
                managed.append(entry)
                continue
        if route.get("state") == "gone":
            notes.append(f"removing {entry['id']}: route is gone")
            continue
        if pick.route_ok(route):
            entry.pop("not_ok_since", None)
            entry.pop("held_since", None)
            if status != entry.get("managed_status"):
                entry["status"] = entry["managed_status"] = ok_status
            model_id = pick.invocation(route, HARNESS)
            if model_id:
                entry["model"] = model_id
        else:
            last_ok = pick.unix_time(route.get("last_ok"))
            if last_ok is None:
                last_ok = pick.unix_time(entry.get("not_ok_since"))
                if last_ok is None:
                    entry["not_ok_since"] = last_ok = int(now)
            if now - last_ok > NOT_OK_SECONDS:
                notes.append(f"removing {entry['id']}: not ok for 48 h")
                continue
        managed.append(entry)

    present = hand | dead | {pick.base_id(str(e.get("model", ""))) for e in managed}
    ids = {str(e.get("id")) for e in chain if isinstance(e, dict)}
    skipped_training = 0
    for key, (_position, model, route) in routes.items():
        model_id = pick.invocation(route, HARNESS)
        probed = pick.unix_time(route.get("last_probed"))
        if (key in present or model_id is None or not pick.route_ok(route)
                or model.get("agent_ready") is not True or model.get("lane") == "unproven"
                or probed is None or now - probed > pick.MAX_PROBE_AGE_SECONDS):
            continue
        if route.get("trains_on_prompts") is not False and not allow_training:
            skipped_training += 1
            continue
        slug = "fm-" + re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")
        entry_id, serial = slug, 2
        while entry_id in ids:
            entry_id, serial = f"{slug}-{serial}", serial + 1
        ids.add(entry_id)
        managed.append({
            "id": entry_id,
            "cli": "opencode",
            "model": model_id,
            "route": f"{route.get('provider')}/{route.get('route_model')}",
            "tier": "free",
            "status": ok_status,
            "managed_by": MANAGER,
            "managed_status": ok_status,
            "note": f"{model.get('model')}, intelligence {model.get('intelligence')}",
        })
    if skipped_training:
        notes.append(f"skipped {skipped_training} route(s) that may train on prompts "
                     "(--allow-training to include)")

    def rank(entry: dict[str, Any]) -> int:
        found = find(entry)
        return found[0] if found else len(ordered)

    managed.sort(key=rank)
    return [e for e in chain if not is_managed(e)] + managed, notes


def array_items(text: str, start: int) -> tuple[list[tuple[Any, str]], int]:
    """(value, source text) for each item of the JSON array opening at start."""
    decoder = json.JSONDecoder()
    items: list[tuple[Any, str]] = []
    position = start + 1
    while True:
        while text[position] in " \t\r\n,":
            position += 1
        if text[position] == "]":
            return items, position + 1
        value, end = decoder.raw_decode(text, position)
        items.append((value, text[position:end]))
        position = end


def splice(text: str, roster: dict[str, Any], chain: list[Any]) -> str:
    """Replace only the chain_free array, so the rest of the file keeps its bytes."""
    expected = json.loads(text)
    expected["roles"]["junior"]["chain_free"] = chain
    for match in re.finditer(r'"chain_free"\s*:\s*(?=\[)', text):
        items, end = array_items(text, match.end())
        line = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
        outer = line[:len(line) - len(line.lstrip())]
        inner = outer + "  "
        rendered = []
        for entry in chain:
            source = next((src for value, src in items
                           if json.dumps(value) == json.dumps(entry)), None)
            if source is None:
                source = json.dumps(entry, indent=2, ensure_ascii=False).replace("\n", "\n" + inner)
            rendered.append(inner + source)
        array = "[\n" + ",\n".join(rendered) + "\n" + outer + "]" if rendered else "[]"
        updated = text[:match.end()] + array + text[end:]
        if json.loads(updated) == expected:
            return updated
    raise RosterError("could not rewrite roles.junior.chain_free safely")


def read_roster(path: Path) -> tuple[bytes, str, dict[str, Any]]:
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        roster = json.loads(text)
    except (OSError, ValueError) as exc:
        raise RosterError(f"cannot read {path}: {exc}") from exc
    if not isinstance(roster, dict) or not isinstance(roster.get("roles"), dict):
        raise RosterError(f"{path} is not a roster")
    return raw, text, roster


def write_roster(path: Path, original: bytes, updated: str) -> Path:
    """Back up, write a same-mode temp file, re-check the hash, rename. Returns the backup."""
    mode = stat.S_IMODE(path.stat().st_mode)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup, serial = path.with_name(f"{path.name}.bak-fm-{stamp}"), 2
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-fm-{stamp}-{serial}")
        serial += 1
    with open(backup, "xb") as handle:
        os.fchmod(handle.fileno(), mode)
        handle.write(original)
    fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(updated.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        if json.loads(Path(temp_name).read_bytes()) != json.loads(updated):
            raise RosterError("temp file failed validation; roster not changed")
        # Agents edit the roster without taking our lock.
        if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(original).digest():
            raise RosterError("roster changed while we worked; not overwritten, run again")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return backup


def run(args: argparse.Namespace, path: Path) -> int:
    now = time.time()
    state = pick.load_state(Path(args.state).expanduser(), now)
    original, text, roster = read_roster(path)
    chain, notes = propose(roster, state, now, args.allow_training)
    for note in notes:
        print(f"free-models-roster: {note}", file=sys.stderr)
    if chain == roster["roles"]["junior"]["chain_free"]:
        print("free-models-roster: no changes", file=sys.stderr)
        return 0
    updated = splice(text, roster, chain)
    if args.apply:
        backup = write_roster(path, original, updated)
        print(f"free-models-roster: wrote {path} (backup {backup})", file=sys.stderr)
    else:
        sys.stdout.writelines(difflib.unified_diff(
            text.splitlines(True), updated.splitlines(True), str(path), f"{path} (proposed)"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="free-models-roster.py",
                                     description="Propose junior chain_free changes.")
    parser.add_argument("--roster", default=DEFAULT_ROSTER, help="roster JSON path")
    parser.add_argument("--state", default=pick.DEFAULT_STATE, help="junior state JSON path")
    parser.add_argument("--apply", action="store_true", help="write instead of printing a diff")
    parser.add_argument("--allow-training", action="store_true",
                        help="also add routes that may train on prompts")
    args = parser.parse_args(argv)
    path = Path(args.roster).expanduser()
    try:
        path = path.resolve(strict=True)
        if not args.apply:
            return run(args, path)
        with open(path.with_name(path.name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return run(args, path)
    except (pick.UnusableState, RosterError, OSError) as exc:
        print(f"free-models-roster: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
