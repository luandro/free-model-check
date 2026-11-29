---
name: free-models-junior
description: Delegate small, well-scoped coding tasks to free benchmark-strong models discovered by free-model-check, using the state file at ~/.software-factory/free_models_junior.json.
---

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
2. Read `$STATE_DIR/free_models_junior.json`. Reject the whole file (and tell the user to wait for the next probe cycle) when any of these hold:
   - `catalogue_generated_unix` is older than 6 hours
   - `catalogue_generated_unix` is missing, non-numeric, or in the future
   - `catalogue_generation_id` is missing or not of the form `sha256:<hex>`
   - the state's `catalogue_generation_id` does not equal `sha256:<digest>` where `<digest>` is the first field of `sha256sum "$STATE_DIR/free_models.json"` — a new catalogue was published but the probe has not run against it yet
3. Choose a model: keep only models with `agent_ready: true` and a non-null `best_available_route`. Sort by `coding` descending, then `agentic` descending. Take the first whose chosen route's `last_probed` is younger than 2 hours and parseable. Everything else is stale.
4. Build the model id: `"<provider>/<route_model>"` from `best_available_route`, e.g. `opencode/deepseek-v4.1-flash-free` or `kilo/baidu/ernie-5.5-flash-preview:free`. Do not invent ids.
5. Delegate:
   ```bash
   opencode run --model "$MODEL_ID" "$BRIEF"
   ```
   - Pass the brief as ONE argument; never shell-interpolate untrusted text into the command line
   - If the CLI is missing or the model is unknown (check with `opencode models`), pick the next candidate
   - A route proven by the HTTP probe is not proof that opencode can reach that provider: `available: true` means the provider answered, not that a local provider is configured. If opencode has no provider for `best_available_route.provider`, try the model's other eligible routes before giving up: walk `routes[]` for entries with `available: true` and a `last_probed` younger than 2 hours whose `provider` opencode does have, and delegate through the first such route. Skip the model only when no eligible configured route remains
6. Review: read the diff yourself and check it against the stated acceptance criteria. A free-model junior is unproven — never merge unreviewed output.

## State file fields

| Field | Meaning |
|---|---|
| `model` | Model name |
| `coding` | Coding benchmark score |
| `agentic` | Agentic benchmark score |
| `intelligence` | Intelligence benchmark score |
| `agent_ready` | Whether the model is ready for agent use |
| `routes[].available` | `true` / `false` / `null` = unknown |
| `routes[].latency_ms` | Route latency in milliseconds |
| `routes[].last_probed` | Last probe timestamp |
| `best_available_route` | Best available route for the model |
| `catalogue_generated_unix` | Catalogue generation timestamp (Unix) |
| `catalogue_generation_id` | Catalogue generation ID (`sha256:<hex>`) |

## Notes

- `null` availability means unprobed or transient — not dead. Only `available: true` is selectable.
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
