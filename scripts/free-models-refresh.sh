#!/usr/bin/env bash
#
# free-models-refresh.sh — the only entry point allowed to touch the free-model
# catalogue.
#
# Caller contract
# ---------------
# Two systemd timers drive this script:
#   * refresh.timer  -> runs the full pipeline (filter + probe)
#   * probe.timer    -> runs with --skip-filter (probe only)
# Manual use is also supported: run it directly to force a refresh.
#
# Lock semantics
# --------------
# The script takes an exclusive flock on $STATE_DIR/refresh.lock (900s wait) before
# doing anything else. If the lock cannot be acquired it gives up with exit 75 so
# a concurrent timer tick never double-runs the filter or the probe. The wait is
# long on purpose: a probe sweep can hold the lock for up to 600 s, and the
# refresh is the run that must not be starved, or the catalogue ages past the
# probe's 6-hour gate.
#
# The lock is taken BEFORE credentials are loaded, and the catalogue is only ever
# written inside $STATE_DIR (staging lives there too, so the final `mv` never
# crosses a filesystem and stays atomic per file).
#
set -euo pipefail

# Keys are resolved at run time and never written to disk: inherited
# environment first, then the keyring through secret-tool, then a repo .env read
# in place. Only names are ever printed. install.sh sources this file to get the
# same resolution (see the return below).
secret_tool_bin() {
    local c
    for c in "${AH_SECRET_TOOL:-}" "$HOME/.linuxbrew/.linuxbrew/bin/secret-tool" \
        /home/linuxbrew/.linuxbrew/bin/secret-tool /usr/bin/secret-tool \
        /usr/local/bin/secret-tool "$(command -v secret-tool 2>/dev/null || true)"; do
        if [[ -n "$c" && -x "$c" ]]; then
            printf '%s\n' "$c"
            return 0
        fi
    done
    return 1
}

# Allowlist of variable names: AA_API_KEY, OPENROUTER_API_KEY and every env_any /
# env_all entry in model_providers.json. Never PATH, LD_PRELOAD and the like.
key_names() {
    python3 - "$1" <<'PY'
import json, re, sys
names = ["AA_API_KEY", "OPENROUTER_API_KEY"]
def walk(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("env_any", "env_all") and isinstance(value, list):
                names.extend(v for v in value if isinstance(v, str))
            else:
                walk(value)
    elif isinstance(node, list):
        for value in node:
            walk(value)
try:
    with open(sys.argv[1]) as handle:
        walk(json.load(handle))
except FileNotFoundError:
    pass
except (OSError, ValueError) as exc:
    print(f"warning: cannot read {sys.argv[1]}: {type(exc).__name__}", file=sys.stderr)
banned = re.compile(r"^(PATH|HOME|SHELL|IFS|ENV|BASH_ENV|PYTHON.*|LD_.*)$")
for name in dict.fromkeys(names):
    if re.fullmatch(r"[A-Z_][A-Z0-9_]*", name) and not banned.match(name):
        print(name)
PY
}

# Value of $2 in the .env file $1, parsed as data (never sourced): optional
# "export ", KEY=VALUE, whitespace trimmed, one pair of quotes stripped. The
# grammar matches the probe's reader.
dotenv_value() {
    local key value first last found=""
    [[ -f "$1" ]] || return 0
    while IFS='=' read -r key value || [[ -n "$key" ]]; do
        [[ -z "$key" || "$key" =~ ^[[:space:]]*# ]] && continue
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key#export }"
        key="${key//[[:space:]]/}"
        [[ "$key" == "$2" ]] || continue
        value="${value%$'\r'}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        if [[ ${#value} -ge 2 ]]; then
            first="${value:0:1}"
            last="${value: -1}"
            if [[ "$first" == "$last" && ( "$first" == '"' || "$first" == "'" ) ]]; then
                value="${value:1:${#value}-2}"
            fi
        fi
        found="$value"
    done < "$1"
    printf '%s' "$found"
}

# load_keys PROVIDERS_JSON DOTENV: export every allowlisted name that has a
# value, and set KEYS_FOUND to "NAME (source)" entries.
KEYS_FOUND=()
load_keys() {
    local providers="$1" dotenv="$2" name value source tool
    tool="$(secret_tool_bin || true)"
    KEYS_FOUND=()
    for name in $(key_names "$providers"); do
        value="${!name:-}"
        source="environment"
        if [[ -z "$value" && -n "$tool" ]]; then
            # No timeout(1) wrapper: under a systemd unit it breaks the capture.
            value="$("$tool" lookup service "${AH_SECRET_SERVICE:-agent-harnesses}" username "$name" 2>/dev/null || true)"
            source="keyring"
        fi
        if [[ -z "$value" && -n "$dotenv" ]]; then
            value="$(dotenv_value "$dotenv" "$name")"
            source=".env"
        fi
        if [[ -n "$value" ]]; then
            export "$name=$value"
            KEYS_FOUND+=("$name ($source)")
        fi
    done
    # Not a key: the providers the user attests are not billed.
    if [[ -z "${FREE_MODELS_UNBILLED:-}" && -n "$dotenv" ]]; then
        value="$(dotenv_value "$dotenv" FREE_MODELS_UNBILLED)"
        if [[ -n "$value" ]]; then
            export "FREE_MODELS_UNBILLED=$value"
        fi
    fi
}

# Sourced (by install.sh): only the functions above are wanted.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return 0
fi

# Original argv, captured before the parse loop shifts it away: the lock helper
# re-execs this script with the same arguments, so they must survive parsing.
ORIG_ARGS=("$@")

STATE_DIR="${STATE_DIR:-$HOME/.software-factory}"
LOCK_FILE="$STATE_DIR/refresh.lock"
MANIFEST="$STATE_DIR/installed-manifest"
CATALOGUE="$STATE_DIR/free_models.json"
PROBE="$STATE_DIR/free-models-probe.py"
STATE_FILE="$STATE_DIR/free_models_junior.json"

# Anchored manifest lookups: a row is "<path> sha256:<hash>". Anchoring to the
# start of the line (and the " sha256:" separator) prevents a path that is a
# substring of another from matching, and keeps the existence test consistent
# with the anchored awk replacement used when recording.
manifest_hash() {
    awk -v p="$1 sha256:" 'index($0, p) == 1 { sub(/.*sha256:/, ""); print; exit }' "$MANIFEST" 2>/dev/null
}
manifest_has() {
    awk -v p="$1 sha256:" 'index($0, p) == 1 { found = 1 } END { exit(found ? 0 : 1) }' "$MANIFEST" 2>/dev/null
}

usage() {
    cat <<'EOF'
Usage: free-models-refresh.sh [--skip-filter] [--dry-run] [-h|--help]

  --skip-filter   Do not run the catalogue filter; only run the probe
  --dry-run       Print the commands that would run and exit 0
  -h, --help      Show this help and exit 0
EOF
}

SKIP_FILTER=0
DRY_RUN=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --skip-filter) SKIP_FILTER=1 ;;
        --dry-run)     DRY_RUN=1 ;;
        -h|--help)     usage; exit 0 ;;
        *)
            usage >&2
            exit 2
            ;;
    esac
    shift
done

if [ "$DRY_RUN" -eq 1 ]; then
    echo "mkdir -p \"$STATE_DIR\""
    echo "python3 \"$STATE_DIR/free-models-lock.py\" \"$LOCK_FILE\" 900 bash \"$0\" \"\${ORIG_ARGS[@]}\"  # holds exclusive flock on fd 9"
    if [ "$SKIP_FILTER" -eq 0 ]; then
        echo "timeout 900 python3 \"$STATE_DIR/free_model_filter.py\" --require-agent-ready --output-prefix \"$STATE_DIR/staging-\$\$/free_models\""
        echo "# validate staged catalogue, then mv -f each free_models* into \"$STATE_DIR\""
    fi
    echo "python3 \"$PROBE\" --catalogue \"$CATALOGUE\" --state \"$STATE_FILE\" --previous-state \"$STATE_FILE\""
    exit 0
fi

# 2. Ensure the state directory exists.
# 0700: the publish path below relies on no other account being able to write
# here, which is what makes its check-then-link window unreachable in practice.
mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR" 2>/dev/null || true
# Enforce that the state dir is ours and 0700 (not a symlink, not a foreign
# dir): the publish safety argument depends on it, so a STATE_DIR override that
# points elsewhere must fail loudly rather than proceed.
if [ -L "$STATE_DIR" ]; then
    echo "state dir $STATE_DIR is a symlink; refusing to use it" >&2
    exit 1
fi
sd_uid="$(stat -c '%u' "$STATE_DIR" 2>/dev/null || echo '?')"
sd_mode="$(stat -c '%a' "$STATE_DIR" 2>/dev/null || echo '?')"
if [ "$sd_uid" != "$(id -u)" ] || [ "$sd_mode" != "700" ]; then
    echo "state dir $STATE_DIR must be owned by $(id -u) with mode 700 (got $sd_uid:$sd_mode)" >&2
    exit 1
fi

# 3. Acquire the exclusive lock before loading credentials. The helper opens
# the lock O_RDONLY|O_NOFOLLOW|O_NONBLOCK (a symlink is never followed and a
# FIFO never blocks the open), verifies the descriptor is a regular file, takes
# an exclusive flock with a bounded wait, and re-execs this script with the lock
# held on fd 9. The wait comfortably exceeds a probe sweep (up to 600 s): both
# timers can fire on the same minute, and the refresh is the run that must not
# be starved, or the catalogue ages past the probe's 6-hour gate.
if [ "${_FREE_MODELS_LOCKED:-0}" != "1" ]; then
    LOCK_HELPER="$STATE_DIR/free-models-lock.py"
    if [ ! -f "$LOCK_HELPER" ]; then
        echo "lock helper missing: $LOCK_HELPER" >&2
        exit 77
    fi
    export _FREE_MODELS_LOCKED=1
    exec python3 "$LOCK_HELPER" "$LOCK_FILE" 900 bash "$0" "${ORIG_ARGS[@]}"
fi
# The re-exec'd pass must prove the handoff: fd 9 has to be open and name the
# exact inode at the lock path. A stray _FREE_MODELS_LOCKED=1 inherited from the
# environment (fd 9 closed or pointing elsewhere) is refused, not skipped. Both
# stats must succeed: if either is empty (fd 9 closed, path absent) the strings
# would compare equal and fail open.
fd_id="$(stat -Lc '%d:%i' /proc/self/fd/9 2>/dev/null || true)"
path_id="$(stat -c '%d:%i' "$LOCK_FILE" 2>/dev/null || true)"
if [ -z "$fd_id" ] || [ -z "$path_id" ] || [ "$fd_id" != "$path_id" ]; then
    echo "lock handoff invalid: fd 9 does not match $LOCK_FILE" >&2
    exit 1
fi
# Prove the lock is actually held, not just that fd 9 names the lock file: a
# NON-BLOCKING exclusive flock on a fresh independent fd to the same path must
# fail (EWOULDBLOCK) because our fd 9 holds it. If that probe flock SUCCEEDS,
# nobody holds the lock and the handoff is fake. Best-effort: skipped when no
# flock binary is available (the handoff check above is still enforced).
if [ -x /usr/bin/flock ]; then
    FLOCK_BIN=/usr/bin/flock
else
    FLOCK_BIN="$(command -v flock 2>/dev/null || true)"
fi
if [ -n "$FLOCK_BIN" ]; then
    # Read-only probe fd (flock LOCK_EX is valid on a read-only descriptor, as
    # the helper's own O_RDONLY lock shows). The fd is closed again so it never
    # leaks past this check.
    exec {probe_fd}<"$LOCK_FILE"
    set +e
    "$FLOCK_BIN" -n "$probe_fd"
    probe_rc=$?
    set -e
    exec {probe_fd}<&-
    if [ "$probe_rc" -eq 0 ]; then
        echo "lock not held: fd 9 names $LOCK_FILE but a fresh flock succeeded" >&2
        exit 1
    fi
fi
# fd 9 is the exclusive lock, held for the lifetime of this process.

# 4. Installation-state check.
if [ ! -f "$MANIFEST" ]; then
    echo "free-models-junior is not installed (no manifest); nothing to do" >&2
    exit 0
fi
# The installer marks a finished install with a [complete] section whose only
# line is "1". Accept nothing looser, so a malformed marker cannot pass.
if ! awk '
    /^\[complete\]$/ { in_complete = 1; next }
    /^\[/ { in_complete = 0 }
    in_complete && NF { count++; value = $0 }
    END { exit !(count == 1 && value == "1") }
' "$MANIFEST"; then
    echo "install is partial; refusing to run" >&2
    exit 76
fi

# python3 is required for the filter, the validator and the probe.
if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required but was not found in PATH" >&2
    exit 77
fi

# 5. Resolve keys into the environment (names only are printed).
load_keys "$STATE_DIR/model_providers.json" "${FREE_MODELS_ENV_FILE:-}"
echo "keys found: ${KEYS_FOUND[*]:-none}" >&2

# The user manager has no network-online.target, so wait here for connectivity
# (a boot or resume tick). Give up after FREE_MODELS_NET_WAIT seconds and let the
# run fail on its own.
net_wait="${FREE_MODELS_NET_WAIT:-120}"
waited=0
while [ "$waited" -lt "$net_wait" ]; do
    if python3 - <<'PY'
import sys, urllib.error, urllib.request
try:
    urllib.request.urlopen(urllib.request.Request("https://models.dev/", method="HEAD"), timeout=5)
except urllib.error.HTTPError:
    pass
except Exception:
    sys.exit(1)
PY
    then
        break
    fi
    sleep 5
    waited=$((waited + 10))
done
if [ "$net_wait" -gt 0 ] && [ "$waited" -ge "$net_wait" ]; then
    echo "warning: no network after ${net_wait}s; trying anyway" >&2
fi

# 6. Filter step (unless --skip-filter).
if [ "$SKIP_FILTER" -eq 0 ]; then
    STAGE="$STATE_DIR/staging-$$"
    # Mirror the install-side staging check: never follow a symlink or reuse a
    # non-empty directory left by a killed run (the EXIT trap does not fire on
    # SIGKILL, and PID reuse could otherwise feed stale files into the publish).
    if [ -L "$STAGE" ]; then
        echo "staging path $STAGE is a symlink; refusing to use it" >&2
        exit 1
    fi
    if [ -e "$STAGE" ] && [ ! -d "$STAGE" ]; then
        echo "staging path $STAGE exists and is not a directory" >&2
        exit 1
    fi
    if [ -d "$STAGE" ]; then
        if ! stage_entries="$(ls -A "$STAGE" 2>/dev/null)"; then
            echo "staging dir $STAGE is not readable; refusing to use it" >&2
            exit 1
        fi
        if [ -n "$stage_entries" ]; then
            echo "staging dir $STAGE is not empty; refusing to use it" >&2
            exit 1
        fi
    fi
    mkdir -p "$STAGE"
    trap 'rm -rf "$STAGE"' EXIT

    rc=0
    timeout 900 python3 "$STATE_DIR/free_model_filter.py" --require-agent-ready --output-prefix "$STAGE/free_models" \
        --previous "$CATALOGUE" || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "catalogue refresh failed; keeping previous catalogue" >&2
        exit 78
    fi

    # Validate the staged catalogue: JSON, numeric summary.generated_unix, models list.
    vrc=0
    python3 - "$STAGE/free_models.json" <<'PY' || vrc=$?
import json, sys
path = sys.argv[1]
try:
    with open(path) as f:
        data = json.load(f)
except Exception:
    sys.exit(1)
summary = data.get("summary")
if not isinstance(summary, dict):
    sys.exit(1)
gu = summary.get("generated_unix")
if isinstance(gu, bool) or not isinstance(gu, (int, float)):
    sys.exit(1)
if not isinstance(data.get("models"), list):
    sys.exit(1)
PY
    if [ "$vrc" -ne 0 ]; then
        echo "staged catalogue failed validation; keeping previous catalogue" >&2
        exit 79
    fi

    # Keep the previous catalogue when the new one is empty, or smaller because a
    # feed failed. The second case is accepted once the previous catalogue is over
    # 5 hours old (the probe refuses it at 6), so a feed that stays dead cannot freeze the pipeline.
    grc=0
    python3 "$STATE_DIR/free-models-gate.py" --max-hold-hours 5 "$CATALOGUE" "$STAGE/free_models.json" || grc=$?
    if [ "$grc" -ne 0 ]; then
        echo "rejecting the new catalogue; keeping previous catalogue" >&2
        exit 80
    fi

    # Publish atomically: mv each staged free_models* regular file into $STATE_DIR.
    # A destination this installer does not own is never overwritten: a refresh
    # must not claim a pre-existing catalogue, or uninstall would later delete it.
    # A skipped file is removed from staging so the next run starts clean.
    # Copy the previous catalogue before it is replaced, to report what changed.
    if [ -f "$CATALOGUE" ]; then
        cp "$CATALOGUE" "$STAGE/previous.json"
    fi

    for f in "$STAGE"/free_models*; do
        if [ -f "$f" ]; then
            dest="$STATE_DIR/$(basename "$f")"
            # -L as well as -e: a dangling symlink reads as absent to -e but is
            # still a user-owned path that must not be replaced.
            if [ -e "$dest" ] || [ -L "$dest" ]; then
                # Overwrite only a file we own AND whose content is unchanged
                # since we recorded it. A user replacement is never clobbered.
                recorded="$(manifest_hash "$dest")"
                current="$(sha256sum "$dest" 2>/dev/null | cut -d' ' -f1)" || true
                if [ -z "$recorded" ] || [ "$recorded" != "$current" ]; then
                    echo "warning: $dest is not ours or was modified; not overwriting" >&2
                    rm -f "$f"
                    continue
                fi
            fi
            # Publish in one atomic step. When the destination is already ours
            # (verified above, plain file, unchanged content) a forced link
            # replaces it; when it is absent a plain link creates it. Either way
            # the kernel decides under the lock, so there is no check-then-write
            # window: if the path changed, ln fails and the staged file is kept.
            staged_hash="$(sha256sum "$f" | cut -d' ' -f1)"
            set +e
            if [ -L "$dest" ]; then
                echo "warning: $dest is a symlink; not overwriting" >&2
                rm -f "$f"
                continue
            fi
            if [ -e "$dest" ]; then
                ln -T -f "$f" "$dest" 2>/dev/null
            else
                ln -T "$f" "$dest" 2>/dev/null
            fi
            publish_rc=$?
            set -e
            if [ "$publish_rc" -ne 0 ]; then
                echo "warning: cannot publish $dest; keeping the previous file" >&2
                rm -f "$f"
                continue
            fi
            rm -f "$f"
            # Record or refresh ownership, so uninstall can verify the hash and a
            # later refresh does not treat the file as unowned. The row goes into
            # [files]; appending at the end of the file would land it in whatever
            # section happens to be last.
            dest_hash="$staged_hash"
            tmp_manifest="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
            # Anchored existence test, identical to the replacement below: an
            # unanchored grep could report a row present (substring match) that
            # the anchored awk then fails to replace, silently diverging.
            if awk -v old="$dest sha256:" 'index($0, old) == 1 { found=1 } END { exit(found ? 0 : 1) }' "$MANIFEST" 2>/dev/null; then
                awk -v old="$dest sha256:" -v new="$dest sha256:$dest_hash" '
                    index($0, old) == 1 { print new; next }
                    { print }
                ' "$MANIFEST" >"$tmp_manifest"
            else
                awk -v row="$dest sha256:$dest_hash" '
                    /^\[/ {
                        if (inside) { print row; inside = 0 }
                        inside = ($0 == "[files]")
                        print
                        next
                    }
                    { print }
                    END { if (inside) print row }
                ' "$MANIFEST" >"$tmp_manifest"
            fi
            mv "$tmp_manifest" "$MANIFEST"
        fi
    done

    if [ -f "$STATE_DIR/free_model_changes.py" ] && [ -f "$STAGE/previous.json" ]; then
        timeout 60 python3 "$STATE_DIR/free_model_changes.py" "$STAGE/previous.json" "$CATALOGUE" >&2 ||
            echo "warning: could not compute catalogue changes" >&2
    fi

    rm -rf "$STAGE"
    trap - EXIT
fi

# Update the roster, when there is one. FREE_MODELS_ROSTER in the environment or
# the .env says what may be added: "private" (the default) only free routes known
# not to train on prompts, "any" every free route, "off" leaves the roster alone.
# When the .env is not known (a run by hand) or cannot be read, so is the setting,
# and nothing is touched. A failure must not fail the refresh: the next run tries again.
update_roster() {
    local mode="${FREE_MODELS_ROSTER:-}"
    local args=(--apply --roster "$STATE_DIR/roster.json" --state "$STATE_FILE")
    [ -f "$STATE_DIR/roster.json" ] || return 0
    if [ -z "$mode" ]; then
        [ -n "${FREE_MODELS_ENV_FILE:-}" ] || return 0
        if [ -e "$FREE_MODELS_ENV_FILE" ] && [ ! -r "$FREE_MODELS_ENV_FILE" ]; then
            echo "warning: cannot read $FREE_MODELS_ENV_FILE; roster not updated" >&2
            return 0
        fi
        mode="$(dotenv_value "$FREE_MODELS_ENV_FILE" FREE_MODELS_ROSTER)" || return 0
    fi
    case "$mode" in
        off) return 0 ;;
        ''|private) ;;
        any) args+=(--allow-training) ;;
        *)
            echo "warning: FREE_MODELS_ROSTER must be private, any or off; roster not updated" >&2
            return 0
            ;;
    esac
    timeout 60 python3 "$STATE_DIR/free-models-roster.py" "${args[@]}" >&2 ||
        echo "warning: roster not updated; the next run tries again" >&2
}

# 7. Probe.
if [ ! -f "$PROBE" ]; then
    echo "probe script not found at $PROBE" >&2
    exit 77
fi
# Clear a temp file left by a run that was killed mid-sweep. Only our own
# pid-stamped name is touched: a plain non-symlink file whose suffix is exactly
# one all-digit segment. A glob delete would destroy an unrelated file, and
# checking only the last segment would still catch "tmp.keep.123".
for stale in "$STATE_DIR"/free_models_junior.json.tmp.*; do
    if [[ -f "$stale" && ! -L "$stale" ]]; then
        case "${stale##*/free_models_junior.json.tmp.}" in
            *[!0-9]*|'') continue ;;
        esac
        rm -f "$stale"
    fi
done

prc=0
# Never probe a catalogue this installer does not own: without a manifest row it
# was here before us, may be malformed, and may not even be a free-model report.
cat_recorded="$(manifest_hash "$CATALOGUE")"
cat_current="$(sha256sum "$CATALOGUE" 2>/dev/null | cut -d' ' -f1)" || true
if [ -z "$cat_recorded" ] || [ "$cat_recorded" != "$cat_current" ]; then
    # No manifest row, or the file changed since we recorded it: it is not ours
    # to probe, it may be malformed, and it may not be a free-model report.
    # Exit non-zero (74: "cannot probe") so systemd surfaces the problem instead
    # of recording a silent success.
    echo "warning: $CATALOGUE is not owned or was modified; skipping the probe" >&2
    exit 74
fi
# Probe to a staging path, then publish only if the state file is ours or absent.
# A pre-existing state file is never replaced by a scheduled sweep.
if [ -e "$STATE_FILE" ] || [ -L "$STATE_FILE" ]; then
    # Overwrite only when the content is unchanged since we recorded it.
    recorded="$(manifest_hash "$STATE_FILE")"
    current="$(sha256sum "$STATE_FILE" 2>/dev/null | cut -d' ' -f1)" || true
    if [ -z "$recorded" ] || [ "$recorded" != "$current" ]; then
        echo "warning: $STATE_FILE is not ours or was modified; not overwriting" >&2
        exit 74
    fi
fi
PROBE_TMP="$STATE_FILE.tmp.$$"
timeout 700 python3 "$PROBE" --catalogue "$CATALOGUE" --state "$PROBE_TMP" --previous-state "$STATE_FILE" \
    --expect-sha256 "$cat_recorded" || prc=$?
if [ "$prc" -eq 5 ]; then
    # Offline sweep: the probe wrote nothing. The next tick tries again.
    rm -f "$PROBE_TMP"
    echo "probe found no network; keeping the previous state" >&2
    # An earlier run may have published a removal that did not reach the roster.
    update_roster
    exit 0
fi
if [ "$prc" -ne 0 ]; then
    rm -f "$PROBE_TMP"
    echo "probe failed (exit $prc)" >&2
    exit "$prc"
fi
# Re-check ownership after the sweep: the state file may have been created or
# edited while the probe ran, and it must not be overwritten then.
if [ -e "$STATE_FILE" ] || [ -L "$STATE_FILE" ]; then
    recorded_now="$(manifest_hash "$STATE_FILE")"
    current_now="$(sha256sum "$STATE_FILE" 2>/dev/null | cut -d' ' -f1)" || true
    if [ -z "$recorded_now" ] || [ "$recorded_now" != "$current_now" ]; then
        echo "warning: $STATE_FILE changed during the sweep; not overwriting" >&2
        rm -f "$PROBE_TMP"
        exit 0
    fi
fi
state_hash="$(sha256sum "$PROBE_TMP" | cut -d' ' -f1)"
# -f: the destination is normally our own state file, verified above. A symlink
# is refused, and the hash above is taken from the staged file, so a link at the
# destination cannot pass as the bytes we recorded.
if [ -L "$STATE_FILE" ]; then
    echo "warning: $STATE_FILE is a symlink; not overwriting" >&2
    rm -f "$PROBE_TMP"
    exit 0
fi
set +e
if [ -e "$STATE_FILE" ]; then
    ln -T -f "$PROBE_TMP" "$STATE_FILE" 2>/dev/null
else
    ln -T "$PROBE_TMP" "$STATE_FILE" 2>/dev/null
fi
publish_rc=$?
set -e
if [ "$publish_rc" -ne 0 ]; then
    echo "warning: cannot publish $STATE_FILE; keeping the previous state" >&2
    rm -f "$PROBE_TMP"
    exit 0
fi
rm -f "$PROBE_TMP"
# Record or refresh the state file's hash so uninstall can verify it.
tmp_manifest="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
if manifest_has "$STATE_FILE"; then
    awk -v old="$STATE_FILE sha256:" -v new="$STATE_FILE sha256:$state_hash" '
        index($0, old) == 1 { print new; next }
        { print }
    ' "$MANIFEST" >"$tmp_manifest"
else
    awk -v row="$STATE_FILE sha256:$state_hash" '
        /^\[/ {
            if (inside) { print row; inside = 0 }
            inside = ($0 == "[files]")
            print
            next
        }
        { print }
        END { if (inside) print row }
    ' "$MANIFEST" >"$tmp_manifest"
fi
mv "$tmp_manifest" "$MANIFEST"

# 8. Roster.
update_roster

# 9. Success.
cat_mtime="$(stat -c %Y "$CATALOGUE")"
state_mtime="$(stat -c %Y "$STATE_FILE")"
echo "refresh ok: catalogue mtime $cat_mtime generated_unix $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["summary"]["generated_unix"])' "$CATALOGUE" 2>/dev/null || echo unknown) state mtime $state_mtime"
exit 0
