# free-model-check

Find genuinely free, benchmark-strong LLM routes from live provider catalogues.

`free_model_filter.py` combines free-route discovery, Artificial Analysis (AA)
benchmarks, StealthMark proxy ratings, and `models.dev` capability metadata. It
is strict about free-ness: a route is listed only when the provider publishes a
zero price for every billable dimension.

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

## Automated free-model junior pipeline

`./install.sh` sets up two systemd **user** timers and keeps a state file under
`~/.software-factory/`:

- `free-models-refresh.timer` rebuilds the catalogue every 4 hours by default.
- `free-models-probe.timer` probes each zero-priced route every 30 minutes with a
  one-token completion and rewrites
  `~/.software-factory/free_models_junior.json`.

The refresh runs every 4 hours because the probe refuses to run against a
catalogue older than 6 hours, so the refresh keeps two hours of head-room for
jitter.

The probe is provider-aware: OpenRouter over HTTPS with `OPENROUTER_API_KEY`,
Kilo anonymously over HTTPS, OpenCode through its CLI (`OPENCODE_BIN`). Only
routes verified `zero-priced` are ever probed; free-tier and mirror-listed routes
are never touched with credentials.

Availability is tri-state: `true` (reachable), `false` (confirmed dead or auth
failure), `null` (unknown: rate-limited, timeout, or skipped). Only `true` routes
are selectable.

The skill `free-models-junior` is symlinked into `~/.agents/skills/` and appended
as a managed block to the canonical shared AGENTS.md unless
`--no-harness-integration` is passed.

Every artifact the installer creates is recorded in
`~/.software-factory/installed-manifest`, so `--uninstall` removes only what the
installer created, verifying content hashes first.

Credentials are read from `.env` and copied to
`~/.software-factory/free-models.env` with mode 0600, because systemd user timers
do not inherit an interactive shell. Rotate a key by editing `.env` and running
`./install.sh --update`.

The catalogue filter never writes into the checkout: output is staged inside
`~/.software-factory/` and moved into place atomically, so a failed refresh keeps
the previous catalogue.

```bash
./install.sh                      # install and bootstrap
./install.sh --update             # re-read keys, replace owned artifacts
./install.sh --uninstall          # remove everything the installer created
./install.sh --dry-run            # show planned actions
systemctl --user list-timers 'free-models-*'
```

| Path | Purpose |
|---|---|
| `~/.software-factory/free_models.json` | Catalogue produced by the filter |
| `~/.software-factory/free_models_junior.json` | Probe state read by the skill |
| `~/.software-factory/free-models.env` | Credentials for systemd (0600) |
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

A scheduled GitHub Action rebuilds the report every six hours and deploys the
ranking to:

https://luandro.github.io/free-model-check/

The workflow requires the `AA_API_KEY` repository secret and GitHub Pages set to
**GitHub Actions** as the source. It runs `free_model_filter.py
--include-unscored` so the page can show both AA-scored and unscored free models
in separate sections.

If Artificial Analysis rate-limits a run (HTTP 429), the workflow deploys the
last known good report from `site/data/` instead of publishing an empty page.
Those three files are the only generated artifacts tracked in git; the root-level
`free_models*.json` and `free_models*.csv` reports stay ignored.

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
| `free_models.json` / `.csv` | Selected AA-scored models and their free routes. |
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

Pricing is parsed with `Decimal` so a tiny published price such as `1e-999`
cannot underflow to `0.0`. Absent or empty pricing objects are rejected. OpenRouter
routes must also declare text-only output modalities and must not mention prose
prices.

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
re-ranked on every draw, so an estimated row shows where it actually lands:
ERNIE reads `1 (1–5)`, because its band overlaps every measured model. Measured
rows are treated as exact, which is optimistic — AA does not publish the
per-model variance that would let their own uncertainty in.

Lane order is fixed: AA claims a model first, then StealthMark, then llm-stats.
A route never appears in two lanes. The Coding and Agentic columns are filled from
llm-stats wherever AA publishes neither — which is everywhere on the free tier —
and are marked `ls` and kept out of the ranking score.

| Source | Scale | Measures | Covers ERNIE 5.5 Flash? |
|---|---|---|---|
| Artificial Analysis | intelligence index, 0–100 | independent composite | not yet |
| StealthMark | General, 0–100 | visual and planning, anonymous runs | no |
| llm-stats | composite, 0–100, relative | ranked benchmark evidence | yes, 52.3 |

## Development

```bash
python3 -m py_compile free_model_filter.py
python3 free_model_filter.py --self-test
ruff check free_model_filter.py   # if ruff is installed
bash -n install.sh && bash -n scripts/free-models-refresh.sh  # syntax check
python3 -m py_compile scripts/free-models-probe.py
```

## Security

`.env`, API keys, private keys, and generated reports are gitignored. The AA key
is sent only to the Artificial Analysis API. Never commit `.env` or a key.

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

## Contributing

Open an issue or pull request with a focused change. Run the self-test before
submitting.

## License

MIT. See [LICENSE](LICENSE).