# free-model-check

Find genuinely free, benchmark-strong LLM routes from live provider catalogues.

`free_model_filter.py` combines free-route discovery, Artificial Analysis (AA)
benchmarks, StealthMark proxy ratings, and `models.dev` capability metadata. It
is strict about free-ness: by default a route is listed only when the provider
publishes a zero price for every billable dimension, or when you hold a key for a
free tier that you have said cannot bill you (see
[How free-ness is decided](#how-free-ness-is-decided)).

## Quick start

```bash
# 1. Offline self-test (no key or network required)
python3 free_model_filter.py --self-test

# 2. Provide the Artificial Analysis key
export AA_API_KEY="..."

# 3. Build the report
python3 free_model_filter.py
```

With `uv` (export the key first, or pass `--aa-api-key`):

```bash
uv run --script free_model_filter.py
```

If you keep a local `.env`, pass it explicitly:

```bash
uv run --script --env-file .env free_model_filter.py
```

If `AA_API_KEY` is missing, an interactive run prompts for it. Non-interactive
runs exit with a clear error.

## Provider keys

Keys are detected from environment variable names. To see what would be used:

```bash
python3 free_model_providers.py detect
```

It prints the variable name, provider, status (`queried`, `needs-attestation`,
`incomplete`, `not-queried` or `unrecognised`) and reason. Values are never
printed. The providers it knows are listed in `model_providers.json`. A key is
sent only to its own provider's host, and an unrecognised key is never sent.
AIHubMix and ZenMux publish their model lists openly, so they are read without a
key.

Some free tiers share a key with a billed account (Gemini, for example). Those
routes stay out until you name the providers whose accounts are unbilled:

```bash
export FREE_MODELS_UNBILLED="gemini,groq"
```

## Cache

Benchmark data is cached for 12 to 24 hours under `~/.cache/free-model-check`
(`$XDG_CACHE_HOME` if set), and a copy up to 7 days old is served, marked stale,
when its source fails. Price data is reused only after the server answers
`304 Not Modified`. Request headers and keys are not stored.

| Flag | Effect |
|---|---|
| `--refresh` | Ignore stored responses and fetch again. |
| `--offline` | Build from the cache only. The result is marked unusable: probing, `pick` and `roster` refuse it. |
| `--no-cache` | Fetch directly and store nothing. |
| `--cache-dir` | Use another cache directory. |

## Automated free-model junior pipeline

`./install.sh` sets up two systemd **user** timers and keeps a state file under
`~/.software-factory/`:

- `free-models-refresh.timer` rebuilds the catalogue every 4 hours by default,
  and retries 20 minutes after a failure.
- `free-models-probe.timer` wakes every 30 minutes, probes the routes that are
  due and rewrites `~/.software-factory/free_models_junior.json`.

The refresh runs every 4 hours because the probe refuses to run against a
catalogue older than 6 hours, which leaves two hours of head-room. A refresh that
comes back empty, or that loses routes because a source failed, is rejected and
the previous catalogue is kept (a partial one is accepted once the previous one
is over 5 hours old, because nothing uses a catalogue older than 6).

Only `zero-priced` and `quota-free` routes are probed, over HTTPS with the
route's own key (Kilo anonymously), or through the OpenCode CLI
(`OPENCODE_BIN`). An OpenCode probe is a full `opencode run`, not a one-token
request. A route is normally probed every 90 minutes, at most 16 times a day,
with backoff on quota and transient errors and within published daily limits.

| Probe state | Meaning | `available` |
|---|---|---|
| `ok` | Answered. | `true` |
| `gone` | The model no longer exists. | `false` |
| `quota` | Rate limit or allowance exhausted. | `null` |
| `auth` | Key refused. | `null` |
| `transient` | Timeout or server error. | `null` |
| `unsupported` | Cannot do what the probe asks. | `null` |
| `unprobed` | Not tried yet, or its key is missing. | `null` |

Juniors are ranked by intelligence, then coding, then agentic. A missing coding
or agentic score never excludes a model. Free, agent-ready models without a
score are kept apart in an `unproven` lane with no rank, in name order. A probe shows that a
route answers, not that the model codes well.

### The software factory

The software factory reads `~/.software-factory/free_models_junior.json`
directly; there is no separate export. It relies on:

- top level: `schema_version` (2), `generated_unix`, `catalogue_generated_unix`
  and `models[]`;
- each model: `lane` (`ranked` or `unproven`), `rank`, `intelligence`, `coding`,
  `agentic`, `agent_ready`, `specialized_source` and `routes[]`;
- each route: `provider`, `route_model`, `state`, `last_probed`, `last_ok`,
  `verification`, and `attested` when it is `false`.

An `unproven` model has no `rank` or `intelligence`. It carries `coding` and
`agentic` when llm-stats has them, and `specialized_source` is then
`llm-stats`; otherwise all three are `null`. These values do not order the lane.
For these models there is no fuzzy matching. An llm-stats row counts only when one
of its names equals the route's id or display name, ignoring the vendor, the free
marker, punctuation and the `v` of `v1.1`; `+`, the dot between digits and
bracketed words count. On AIHubMix a leading `coding-` is ignored too, as it is
AIHubMix's own route name. Among equal rows, also those without an overall index,
the lowest value wins. The fields are `null` when one of those rows lacks the
value, when any route of the model has no equal row, or when the names do
not hold the same numbers (a snapshot date such as `1214`, for example).

Renaming one of these fields, or changing what it means, needs a new
`schema_version`. `tests/fixtures/factory_source_v2.json` is the sample that the
factory's tests use too.

### Picking a model

The installer copies these to `~/.software-factory/`; they also run from
`scripts/`.

```bash
python3 scripts/free-models-pick.py --for coding --private
```

`pick` prints one model id for a harness (`--harness`, default `opencode`).
`--private` accepts only routes known not to train on prompts; unknown does not
qualify. Other flags: `--exclude ID`, `--include-unproven`, `--min-context`,
`--json`, `--list`. Exit 1 means nothing is eligible; exit 2 means the state is
missing, stale (catalogue over 6 hours) or unusable. A route must also have been
probed within 2 hours.

```bash
python3 scripts/free-models-roster.py            # dry run: prints a diff
python3 scripts/free-models-roster.py --apply    # writes the roster
```

`roster` removes an entry it owns as soon as the route leaves the free catalogue,
which is what a new price looks like. It maintains only the entries it owns in
`roles.junior.chain_free` of `~/.software-factory/roster.json`; hand-written
entries are left alone. It adds
no route that may train on prompts unless `--allow-training` is passed.

You do not need to run it: when `~/.software-factory/roster.json` exists, the
timers update it after every probe. Only free routes are ever added.
`FREE_MODELS_ROSTER` in the repository's `.env` says which ones:

| Value | Effect |
|---|---|
| `private` or unset | Free routes known not to train on prompts. |
| `any` | Every free route, also those that train on prompts or do not say. |
| `off` | Leave the roster alone. |

This setting wins over a manual `--apply`: the next timer run adds or removes
entries to match it. The previous roster is kept beside it as
`roster.json.bak-fm-*` each time the file changes.

### What changed between two catalogues

```bash
python3 free_model_changes.py old.json new.json [--json] [--no-history] [--notify]
```

The refresh runs this itself. History is appended to
`~/.local/state/free-model-check/history.jsonl` (`$XDG_STATE_HOME` if set).

### Installing

```bash
./install.sh                        # install and bootstrap
./install.sh --harness-integration  # also add the block to the shared AGENTS.md
./install.sh --update               # replace owned artifacts
./install.sh --uninstall            # remove everything the installer created
./install.sh --dry-run              # show planned actions
systemctl --user list-timers 'free-models-*'
```

The installer does not copy keys to disk. Each run looks for them in its
environment, then the desktop keyring (`secret-tool`, service
`agent-harnesses`, username = variable name), then the checkout's `.env`, which
is read in place. The timers do not inherit your shell, so a key that exists only
there is not seen by them: put it in the keyring or in `.env`.
The timers read `FREE_MODELS_UNBILLED` from `.env` on every run. If you set it in
the shell when installing, it is stored in the units; rerun `./install.sh --update`
after changing it. A `free-models.env` left by an older install is moved to
`~/.local/state/free-model-check/archive`.

OpenRouter allows 50 free requests a day, shared by all its models, on accounts
that never bought 10 credits. Probes use at most 12 of them, best-ranked models
first, so its routes are confirmed as working for only part of the day. If your
account has the higher limit (1000), raise `rpd` in `model_providers.json`.

Harness integration is opt-in. With `--harness-integration` the
`free-models-junior` skill is symlinked into `~/.agents/skills/` and a managed
block is appended to the shared AGENTS.md, after a backup. A later run without the
flag leaves the block; `--uninstall` removes it.

Every artifact the installer creates is recorded in
`~/.software-factory/installed-manifest`, so `--uninstall` removes only what the
installer created, verifying content hashes first. The catalogue is staged inside
`~/.software-factory/` and moved into place atomically.

| Path | Purpose |
|---|---|
| `~/.software-factory/free_models.json` | Catalogue produced by the filter |
| `~/.software-factory/free_models_junior.json` | Probe state read by `pick`, `roster` and the skill |
| `~/.software-factory/installed-manifest` | Ownership record for uninstall |
| `~/.config/systemd/user/free-models-*` | Timers and services |

Junior delegation is best for scoped tasks with explicit acceptance criteria, and
every junior diff must be reviewed.

## Requirements

- Python 3.10+
- PyYAML (installed automatically by `uv`; otherwise `pip install pyyaml`)
- An Artificial Analysis API key (`AA_API_KEY`)

## Usage

```bash
# Default: all sources, verified zero-priced routes, intelligence floor 25
python3 free_model_filter.py

# One discovery source
python3 free_model_filter.py --source openrouter
python3 free_model_filter.py --source opencode
python3 free_model_filter.py --source kilo
python3 free_model_filter.py --source blockrun

# A keyed provider from model_providers.json works the same way
python3 free_model_filter.py --source groq

# Filter by provider/host substring
python3 free_model_filter.py --provider deepseek

# Raise the intelligence floor
python3 free_model_filter.py --min-intelligence 30

# Include free models with no score at all
python3 free_model_filter.py --include-unscored

# Include unverified F24 free-tier and stale mirror routes (labelled)
python3 free_model_filter.py --include-free-tier

# List every AA-scored free model, disabling quality floors
python3 free_model_filter.py --all
```

## GitHub Pages

A GitHub Action, scheduled every six hours, rebuilds the report and deploys it to:

https://luandro.github.io/free-model-check/

GitHub can delay or drop scheduled runs, so check the edition date. The page
shows a banner when the edition is over 24 hours old or the build recorded
warnings.

The workflow requires the `AA_API_KEY` repository secret and GitHub Pages set to
**GitHub Actions** as the source. It runs the self-test, then
`free_model_filter.py --include-unscored` so the page can show both AA-scored and
unscored free models in separate sections. If the build fails, nothing is deployed
and the previous page stays up. An Artificial Analysis rate limit (HTTP 429) is a
warning; any other failure fails the run. A failed Pages deploy is retried once.

The reports under `site/data/` are a committed snapshot and are not deployed. The
root-level `free_models*.json` and `free_models*.csv` reports stay ignored.

The page itself is a printed register rather than a dashboard: slate paper, two
rule weights, tabular figures, no cards and no colour used as decoration. It is
checked against the Hallmark gates (Almanac theme) and lints clean.

## Configuration

| Flag | Default | Purpose |
|---|---:|---|
| `--min-intelligence` | `25` | Hide scored models below this intelligence value. |
| `--min-specialized` | `25` | Floor for `max(Coding, Agentic)` when AA serves those indices. |
| `--source` | `all` | `all`, `f24`, `openrouter`, `opencode`, `kilo`, or `blockrun`. |
| `--include-unscored` | off | Show free models with no score in the unbenchmarked section. |
| `--include-free-tier` | off | Include F24 free-tier and stale mirror routes; they stay labelled. |
| `--include-useful` | off | Include the lower `useful` tier. |
| `--require-agent-ready` | off | Require tool calling and a minimum context. |
| `--min-context` | `65536` | Context required for agent-readiness. |
| `--sort-by` | `score` | `score`, `coding`, `intelligence`, or `agentic`. |
| `--min-published` | `0` | Floor for the llm-stats published composite. Separate from `--min-intelligence`. |
| `--llmstats-match-threshold` | `0.82` | Minimum route to llm-stats model match confidence. |
| `--skip-llmstats` | off | Do not fetch llm-stats. |
| `--all` | off | Disable quality floors and list every AA-scored free model. |

## Output

All outputs use the `--output-prefix` prefix (default `free_models`) and are
gitignored.

| File | Contents |
|---|---|
| `free_models.json` / `.csv` | Selected AA-scored models and their free routes. The JSON also holds the `unproven` list and `summary.sources` / `summary.warnings`. |
| `free_models_stealthmark.json` / `.csv` | Free routes scored by StealthMark where AA has no entry. |
| `free_models_published.json` / `.csv` | Free routes with an llm-stats published composite and no AA or StealthMark score. |
| `free_models_unbenchmarked.json` / `.csv` | Free, agent-ready models with no score; populated with `--include-unscored`. |
| `free_models_diagnostics.json` | AA-matched models rejected by quality or readiness gates. |
| `free_models_unmatched.json` | Free routes not confidently matched to AA. |

## How free-ness is decided

| Level | Default | Meaning |
|---|---|---|
| `zero-priced` | included | The provider publishes `0` for every required and remaining billable field: tokens, requests, images, audio, cache, and context tiers. |
| `free-tier` | `--include-free-tier` | F24 SALES scanner assertion using your own provider key; usage may bill at list price. |
| `mirror-listed` | `--include-free-tier` | A stale third-party mirror claims zero cost that the provider does not confirm. |
| `quota-free` | with a key and `FREE_MODELS_UNBILLED` | An official recurring free allowance. Included only when its key is set and you list the provider in `FREE_MODELS_UNBILLED`. |

Pricing is parsed with `Decimal` so a tiny published price such as `1e-999`
cannot underflow to `0.0`. Absent or empty pricing objects are rejected. OpenRouter
routes must also declare text-only output modalities and must not mention prose
prices.

Each route also records `trains_on_prompts` as `true`, `false` or `null`
(unknown), with `trains_source` linking the terms. Treat unknown as unsafe for
private code. A route marked `client: opencode` may only be called through
OpenCode.

## Intelligence floor

The default floor is **25**. AA-scored and StealthMark-scored models below it are
hidden. Models with no score at all are hidden unless `--include-unscored` is
passed. `--include-useful` and `--all` opt into a lower tier. The floor is
printed at the top of the console report and stored in
`summary.intelligence_floor`.

## StealthMark proxy

StealthMark measures visual-SVG generation and planning games, not coding. Its
`General` score is used only as an intelligence-shaped proxy for free models that
AA does not list. StealthMark results are kept in a separate output and console
section, are labelled `stealthmark-proxy`, never override an AA score, and reject
partial runs.

## Published composite and calibrated placement

llm-stats.com publishes one composite score built from ranked benchmark
evidence, with per-benchmark provenance. It is a **different scale** from the AA
intelligence index — over the models present in both it runs roughly 10 to 18
points higher — so it is never written into the AA columns and never compared with
`--min-intelligence`.

It fills the gap AA leaves: a model released days ago has no AA entry yet, and its
maker's own benchmark table is the only published evidence.

**Calibrated placement.** A least-squares fit maps the composite onto the AA
index, fitted only on AA entries that are the model's canonical row (effort
variants and dated snapshots excluded, and counted in the summary). A model whose
**lower prediction bound** clears `--min-intelligence` joins the register with an
estimate and an 80% prediction interval, tagged `calibrated`. One that does not
stays in the published section on its own scale, with no calibrated number
written onto it.

The band is a prediction interval for a new observation, not the spread of the
fitted residuals: it carries a leverage term, so it widens away from the sample
mean, and it uses the residual standard error with n−2 degrees of freedom.

**Rank intervals.** A rank is reported as a median with an 80% interval, not a bare
number. Each model's score posterior is simulated 4000 times and the field is
re-ranked on every draw, so an estimated row shows where it actually lands: a
wide band can overlap several measured models. Measured
rows are treated as exact, which is optimistic — AA does not publish the
per-model variance that would let their own uncertainty in.

Lane order is fixed: AA claims a model first, then StealthMark, then llm-stats.
A route never appears in two lanes. The Coding and Agentic columns are filled from
llm-stats wherever AA publishes neither — which is everywhere on the free tier —
and are marked `ls` and kept out of the ranking score.

| Source | Scale | Measures |
|---|---|---|
| Artificial Analysis | intelligence index, 0–100 | independent composite |
| StealthMark | General, 0–100 | visual and planning, anonymous runs |
| llm-stats | composite, 0–100, relative | ranked benchmark evidence |

## Development

```bash
python3 free_model_filter.py --self-test
python3 -m unittest discover -s tests
git ls-files '*.py' | xargs python3 -m py_compile
git ls-files '*.sh' | xargs shellcheck
ruff check free_model_filter.py   # if ruff is installed
```

CI runs the self-test, compile, unit tests, `bash -n` and shellcheck on every
push and pull request.

## Security

`.env`, API keys, private keys, and generated reports are gitignored. Each key is
sent only to its own provider. The installer, cache and state files do not store
key values. Never commit `.env` or a key.

## Data sources

- Artificial Analysis: https://artificialanalysis.ai/
- OpenRouter: https://openrouter.ai/
- OpenCode Zen: https://opencode.ai/
- F24 SALES: https://www.f24-sales.com/
- models.dev: https://models.dev/
- StealthMark: https://stealthmodels.com/
- llm-stats: https://llm-stats.com/ (methodology: https://llm-stats.com/methodology/llm-stats-score)
- Kilo Gateway: https://kilo.ai/docs/gateway/models-and-providers
- BlockRun: https://blockrun.ai/free
- AIHubMix: https://aihubmix.com/
- ZenMux: https://zenmux.ai/
- Gemini and Groq (with a key): see `source_url` in `model_providers.json`

## Contributing

Open an issue or pull request with a focused change. Run the self-test before
submitting.

## License

MIT. See [LICENSE](LICENSE).