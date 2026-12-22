---
name: free-models-junior
description: Delegate small, well-scoped coding tasks to free benchmark-strong models discovered by free-model-check, using the state file at ~/.software-factory/free_models_junior.json.
disable-model-invocation: true
---

**Juniors stop here.** If the environment variable `SF_ROLE` is `junior` (check with `printf '%s' "$SF_ROLE"`), do not use this skill: a junior must not delegate. Do the task yourself.

## What it is

Free, benchmark-strong models as junior developers for scoped tasks; the list is
refreshed automatically by systemd timers. `STATE_DIR` below defaults to `~/.software-factory`.

## When to use

- Small, well-defined tasks: bug fixes, boilerplate, small refactors, test scaffolding
- Trying a change cheaply before spending premium tokens
- Parallel junior work while a senior reviews

## When NOT to use

- Architecture decisions, multi-file redesigns, anything needing repo-wide judgement
- Tasks that must not leave the machine (the provider sees the prompt)

## Procedure

1. Verify the install is complete. Read `$STATE_DIR/installed-manifest` and refuse to continue unless it has a `[complete]` section whose only line is `1`. Otherwise the install is partial or an update is mid-flight: stop, the state file cannot be trusted.
2. Pick a model:
   ```bash
   MODEL_ID=$(python3 "$STATE_DIR/free-models-pick.py" --for coding --harness opencode --state "$STATE_DIR/free_models_junior.json")
   ```
   - Add `--private` when the code must not be used for training. Only routes with `trains_on_prompts: false` qualify then; `null` means unknown and does not.
   - `--exclude ID` (repeatable) skips a model that failed; `--json` prints the route details.
   - Exit 1 means nothing is eligible, exit 2 means the state is missing, stale or mismatched. In both cases report the reason printed on stderr and stop. Do not choose a model by hand or invent an id.
3. Delegate:
   ```bash
   SF_ROLE=junior opencode run --model "$MODEL_ID" "$BRIEF"
   ```
   - Pass the brief as ONE argument; never shell-interpolate untrusted text into the command line
   - A `#variant` suffix is part of the id; pass it unchanged
   - If the CLI is missing or the model is unknown, pick again with `--exclude "$MODEL_ID"`
4. Review: read the diff yourself and check it against the stated acceptance criteria. A free-model junior is unproven — never merge unreviewed output.

## State file fields

`free_models_junior.json` (`schema_version` 2). `pick` reads it for you.

| Field | Meaning |
|---|---|
| `model` | Model name |
| `rank` | 1-based rank by `rank_basis` (intelligence, then coding, then agentic); `null` for unproven |
| `lane` | `ranked` or `unproven` (free and agent-ready, but no score) |
| `intelligence`, `coding`, `agentic` | Benchmark scores; missing ones never exclude a model |
| `score_source`, `score_inherited_from` | Where the score came from |
| `agent_ready` | Whether the model is ready for agent use |
| `available` | `true` when `ok`, `false` when `gone`, otherwise `null` |
| `routes[].state` | `ok`, `quota`, `auth`, `gone`, `transient`, `unsupported` or `unprobed` |
| `routes[].trains_on_prompts` | `true` / `false` / `null` = unknown; unknown is not for private code |
| `routes[].verification` | `zero-priced`, `quota-free`, `free-tier` or `mirror-listed` |
| `routes[].context`, `variant`, `limits` | Context window, effort variant, published limits |
| `routes[].client` | `opencode` when the provider only permits that client |
| `routes[].env_key` | Name of the key variable the route needs (never the value) |
| `routes[].match_method`, `match_confidence` | How the route was matched to the score |
| `routes[].last_ok`, `next_probe_after`, `last_probed`, `latency_ms` | Probe history and schedule |
| `routes[].invocations` | Model id per harness, only for harnesses that can call the route |
| `best_available_route` | Best available route for the model |
| `catalogue_generated_unix`, `catalogue_generation_id` | Catalogue this state was probed from |

## Notes

- `null` availability means unprobed, over quota or transient — not dead. Only `available: true` is selectable.
- If nothing is available, start a refresh with
  `systemctl --user start free-models-refresh.service`, or wait for the next
  30-minute probe. Do not run `~/.software-factory/free-models-refresh.sh`
  directly: the installed copy expects `STATE_DIR` from its systemd unit.
- If the catalogue is unowned (a `free_models.json` that predates installation, which bootstrap preserves and refresh refuses to overwrite or probe — the run exits non-zero and the file is never usable), back it up, remove the conflicting copy, then reinstall so bootstrap can create usable state:
  ```bash
  mv "$STATE_DIR/free_models.json" "$STATE_DIR/free_models.json.bak"
  # then re-run the installer so bootstrap regenerates the catalogue
  ```
- Do not edit the state file.
- A one-token probe proves reachability, not coding quality.
- Paths: state `STATE_DIR/free_models_junior.json`, catalogue `STATE_DIR/free_models.json`, lock `STATE_DIR/refresh.lock`, wrapper `STATE_DIR/free-models-refresh.sh` (STATE_DIR defaults to `~/.software-factory`).
