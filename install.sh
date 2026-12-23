#!/usr/bin/env bash
# install.sh — setup, credentials, scripts, units (steps 1-7)
set -euo pipefail

# Original argv, captured before the parse loop shifts it away: the lock helper
# re-execs this script with the same arguments, so they must survive parsing.
ORIG_ARGS=("$@")

STATE_DIR="${STATE_DIR:-$HOME/.software-factory}"
REPO_ROOT="$(cd "$(dirname "$0")" && pwd)"
MANIFEST="$STATE_DIR/installed-manifest"
LOCK_HELPER="$REPO_ROOT/scripts/free-models-lock.py"

INTERVAL_REFRESH="4h"
INTERVAL_PROBE="30m"
DO_UPDATE=0
DO_UNINSTALL=0
DRY_RUN=0
HARNESS_INTEGRATION=0
# Optional files, installed beside free_model_filter.py when the checkout has them.
OPTIONAL_MODULES=(free_model_providers.py model_providers.json free_model_cache.py
    free_model_changes.py scripts/free-models-pick.py scripts/free-models-roster.py
    scripts/free-models-gate.py)

die() {
    local code="${2:-1}"
    printf 'ERROR: %s\n' "$1" >&2
    exit "$code"
}

usage() {
    cat <<'EOF' >&2
Usage: install.sh [options]
  --interval-refresh X   default 4h; accept 1h..4h (hours only, reject longer)
  --interval-probe X     default 30m; accept 15m..60m (minutes only)
  --harness-integration     add a block to the shared AGENTS.md (default: off)
  --no-harness-integration
  --update
  --uninstall
  --dry-run
  -h | --help
EOF
}

sha_of() { sha256sum "$1" | cut -d' ' -f1; }

# Publish a file by replacing its directory entry instead of writing through
# the existing inode. A destination that is a hard link to an unrelated file
# shares that inode, so an in-place write ("cat >", ": >") truncates the other
# file as well; replacing the entry leaves the other link untouched. It also
# makes the write atomic, so a crash cannot leave a half-written file behind.
# Usage: publish_file <dest> <mode>   (content on stdin)
publish_file() {
    local dest="$1" mode="$2" tmp
    tmp="$(mktemp "$(dirname "$dest")/.publish.XXXXXX")"
    if ! cat >"$tmp"; then
        rm -f "$tmp"
        die "failed to write $dest" 1
    fi
    if ! chmod "$mode" "$tmp"; then
        rm -f "$tmp"
        die "failed to set permissions on $dest" 1
    fi
    mv -f "$tmp" "$dest"
}

# Anchored manifest lookups (a row is "<path> sha256:<hash>"): anchor to the
# line start and the " sha256:" separator so a path that is a substring of
# another cannot match, consistent with the anchored awk recording.
manifest_hash() {
    awk -v p="$1 sha256:" 'index($0, p) == 1 { sub(/.*sha256:/, ""); print; exit }' "$MANIFEST" 2>/dev/null
}
manifest_has() {
    awk -v p="$1 sha256:" 'index($0, p) == 1 { found = 1 } END { exit(found ? 0 : 1) }' "$MANIFEST" 2>/dev/null
}

# Acquire the exclusive lock on $1 (wait $2 seconds) by re-execing this script
# through the python helper. The helper opens the lock O_RDONLY|O_NOFOLLOW|
# O_NONBLOCK (never follows a symlink, never blocks on a FIFO, never truncates),
# verifies the descriptor is a regular file, takes an exclusive flock with a
# bounded wait, and re-execs us with the lock held on fd 9. The repo copy of the
# helper is used because install/uninstall run from the checkout, where it is
# always present. _FREE_MODELS_LOCKED marks the re-exec'd pass so it skips.
acquire_lock() {
    local lock="$1" wait="$2"
    if [[ "${_FREE_MODELS_LOCKED:-0}" == "1" ]]; then
        # The re-exec'd pass must prove the handoff: fd 9 has to be open and
        # name the exact inode at the lock path. A stray _FREE_MODELS_LOCKED=1
        # inherited from the environment (with fd 9 closed or pointing
        # elsewhere) is refused rather than silently skipping the lock. Both
        # stats must succeed: if either is empty (fd 9 closed, path absent) the
        # comparison would otherwise be empty==empty and fail open.
        local fd_id path_id
        fd_id="$(stat -Lc '%d:%i' /proc/self/fd/9 2>/dev/null || true)"
        path_id="$(stat -c '%d:%i' "$lock" 2>/dev/null || true)"
        if [[ -z "$fd_id" || -z "$path_id" || "$fd_id" != "$path_id" ]]; then
            die "lock handoff invalid: fd 9 does not match $lock" 1
        fi
        # Best-effort proof that a flock is actually held on the lock: a second,
        # independent open must fail to take it. If the non-blocking exclusive
        # flock SUCCEEDS, nobody holds the lock and the fd-9 handoff is fake.
        # EWOULDBLOCK (the expected case, our fd 9 holds it) is fine. Skipped
        # entirely when the flock binary is unavailable, and the probe fd is
        # never leaked (the flock utility opens and closes its own).
        local flock_bin=""
        if [[ -x /usr/bin/flock ]]; then
            flock_bin=/usr/bin/flock
        elif command -v flock >/dev/null 2>&1; then
            flock_bin="$(command -v flock)"
        fi
        if [[ -n "$flock_bin" ]]; then
            if "$flock_bin" -n "$lock" true 2>/dev/null; then
                die "lock handoff invalid: no flock held on $lock" 1
            fi
        fi
        return 0
    fi
    if [[ ! -f "$LOCK_HELPER" ]]; then
        die "lock helper missing: $LOCK_HELPER" 77
    fi
    export _FREE_MODELS_LOCKED=1
    exec python3 "$LOCK_HELPER" "$lock" "$wait" bash "$0" "${ORIG_ARGS[@]}"
}

# Older installs wrote key values to $STATE_DIR/free-models.env, inside a git
# repo. Move an owned copy out of it (mode 600) instead of deleting it.
archive_old_env() {
    local old="$STATE_DIR/free-models.env" dir dest tmp
    [[ -e "$old" || -L "$old" ]] || return 0
    if [[ -L "$old" || ! -f "$old" ]] || ! manifest_has "$old"; then
        printf 'WARNING: %s is not an installer-owned file; leaving it alone\n' "$old" >&2
        return 0
    fi
    dir="${XDG_STATE_HOME:-$HOME/.local/state}/free-model-check/archive"
    mkdir -p "$dir"
    chmod 700 "$dir"
    dest="$dir/free-models.env.$(date +%Y%m%dT%H%M%S).$$"
    mv "$old" "$dest"
    chmod 600 "$dest"
    tmp="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
    awk -v p="$old sha256:" 'index($0, p) != 1' "$MANIFEST" >"$tmp"
    mv "$tmp" "$MANIFEST"
    printf 'NOTE: keys are no longer written to disk. Moved %s to %s; it still holds key values.\n' "$old" "$dest" >&2
}

# agent-harnesses requires a snapshot of a file before it is changed.
snapshot_agents() {
    local dir
    dir="$HOME/Dev/agent-harnesses/backups/free-model-check-$(date +%Y%m%d-%H%M%S)-$$"
    mkdir -p "$dir" || die "cannot create $dir" 1
    cp "$1" "$dir/AGENTS.md" || die "cannot snapshot $1 to $dir" 1
    printf 'Snapshot of %s: %s (record the change in agent-harnesses docs)\n' "$1" "$dir" >&2
}

# Replaced by part 3; present now so --uninstall is not silently ignored.
do_uninstall() {
    # Bail out before touching the filesystem: a bare --uninstall on a machine
    # that never installed must not create STATE_DIR or refresh.lock. The lock
    # and the state dir are only set up once we know there is a manifest.
    if [[ ! -f "$MANIFEST" ]]; then
        printf 'nothing to uninstall\n'
        return 0
    fi

    mkdir -p "$STATE_DIR"
    chmod 700 "$STATE_DIR" 2>/dev/null || true

    # Acquire the lock through the hardened helper (O_NOFOLLOW|O_NONBLOCK open,
    # regular-file check, bounded flock), same as the install path.
    acquire_lock "$STATE_DIR/refresh.lock" 120

    archive_old_env

    local -a units=()
    local -a unit_hashes=()
    local -a files=()
    local -a file_hashes=()
    local -a file_types=()
    local agents_md_path=""
    local agents_md_block_sha=""
    local in_section=""

    while IFS= read -r line; do
        [[ -z "$line" ]] && continue
        if [[ "$line" == \[*] ]]; then
            in_section="${line//[\[\]]/}"
            continue
        fi
        case "$in_section" in
            units)
                local unit="${line%% sha256:*}"
                local hash="${line#*sha256:}"
                [[ "$line" == *"sha256:"* ]] || continue
                units+=("$unit")
                unit_hashes+=("$hash")
                ;;
            files)
                local path="${line%% sha256:*}"
                path="${path%% symlink:*}"
                local hash=""
                local type=""
                if [[ "$line" == *"sha256:"* ]]; then
                    hash="${line#*sha256:}"
                    type="file"
                elif [[ "$line" == *"symlink:"* ]]; then
                    hash="${line#*symlink:}"
                    type="symlink"
                else
                    continue
                fi
                files+=("$path")
                file_hashes+=("$hash")
                file_types+=("$type")
                ;;
            agents_md)
                if [[ "$line" == path=* ]]; then
                    agents_md_path="${line#path=}"
                elif [[ "$line" == block_sha256=* ]]; then
                    agents_md_block_sha="${line#block_sha256=}"
                fi
                ;;
        esac
    done < "$MANIFEST"

    local -a removed_units=()
    local -a skipped_units=()
    local -a removed_files=()
    local -a skipped_files=()
    local agents_md_removed=0
    local agents_md_skipped=0

    local i=0
    while [[ $i -lt ${#units[@]} ]]; do
        local unit="${units[i]}"
        local expected_hash="${unit_hashes[i]}"
        local unit_path="$HOME/.config/systemd/user/$unit"

        if [[ -f "$unit_path" ]]; then
            local current_hash
            current_hash="$(sha_of "$unit_path")"
            if [[ "$current_hash" == "$expected_hash" ]]; then
                systemctl --user disable --now "$unit" >/dev/null 2>&1 || true
                removed_units+=("$unit")
            else
                printf 'WARNING: %s was modified after install; leaving it alone\n' "$unit" >&2
                skipped_units+=("$unit")
            fi
        else
            printf 'WARNING: %s not found; leaving it alone\n' "$unit" >&2
            skipped_units+=("$unit")
        fi
        i=$((i + 1))
    done

    systemctl --user daemon-reload >/dev/null 2>&1 || true

    i=0
    while [[ $i -lt ${#units[@]} ]]; do
        local unit="${units[i]}"
        local expected_hash="${unit_hashes[i]}"
        local unit_path="$HOME/.config/systemd/user/$unit"

        if [[ -f "$unit_path" ]]; then
            local current_hash
            current_hash="$(sha_of "$unit_path")"
            if [[ "$current_hash" == "$expected_hash" ]]; then
                rm -f "$unit_path"
            fi
        fi
        i=$((i + 1))
    done

    # The unit files are gone now: tell systemd so it drops the stale units.
    systemctl --user daemon-reload >/dev/null 2>&1 || true

    i=0
    while [[ $i -lt ${#files[@]} ]]; do
        local path="${files[i]}"
        local expected="${file_hashes[i]}"
        local type="${file_types[i]}"

        # The lock file is ephemeral infrastructure, never an owned artifact.
        # A legacy manifest that lists it must not let uninstall delete it: that
        # would drop the lock mid-run and let a concurrent tick lock a fresh
        # inode. Leave it in place and do not count it as "skipped", so it does
        # not force the manifest to be kept. (Increment i before continue: the
        # loop's i++ lives at the bottom, which continue would skip.)
        if [[ "$path" == "$STATE_DIR/refresh.lock" ]]; then
            i=$((i + 1))
            continue
        fi

        if [[ -e "$path" || -L "$path" ]]; then
            local match=0
            if [[ "$type" == "file" ]]; then
                if [[ -f "$path" ]]; then
                    local current_hash
                    current_hash="$(sha_of "$path")"
                    [[ "$current_hash" == "$expected" ]] && match=1
                fi
            elif [[ "$type" == "symlink" && "$expected" == "dir" ]]; then
                # An owned directory: remove it only when empty.
                if [[ -d "$path" && -z "$(ls -A "$path" 2>/dev/null)" ]]; then
                    rmdir "$path" && match=1
                fi
            elif [[ "$type" == "symlink" ]]; then
                if [[ -L "$path" ]]; then
                    local target
                    target="$(readlink "$path")"
                    [[ "$target" == "$expected" ]] && match=1
                fi
            fi
            if [[ $match -eq 1 ]]; then
                rm -f "$path"
                removed_files+=("$path")
            else
                printf 'WARNING: %s was modified after install; leaving it alone\n' "$path" >&2
                skipped_files+=("$path")
            fi
        else
            # Already gone: nothing to remove. Not a "skip" -- counting a
            # missing file as skipped would needlessly retain the manifest.
            :
        fi
        i=$((i + 1))
    done

    if [[ -n "$agents_md_path" && -n "$agents_md_block_sha" ]]; then
        if [[ -f "$agents_md_path" ]]; then
            local begin_mark='<!-- free-models-junior:begin -->'
            local end_mark='<!-- free-models-junior:end -->'
            local begin_count
            begin_count=$(grep -cxF "$begin_mark" "$agents_md_path" 2>/dev/null | head -1) || true
            begin_count="${begin_count:-0}"
            end_count=$(grep -cxF "$end_mark" "$agents_md_path" 2>/dev/null | head -1) || true
            end_count="${end_count:-0}"

            if [[ $begin_count -eq 1 && $end_count -eq 1 ]]; then
                local tmp_block
                tmp_block="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
                awk -v begin="$begin_mark" -v end="$end_mark" '
                    $0 == begin { in_block=1; next }
                    $0 == end   { in_block=0; next }
                    in_block   { print }
                ' "$agents_md_path" >"$tmp_block"
                local block_hash
                block_hash="$(sha_of "$tmp_block")"
                rm -f "$tmp_block"

                if [[ "$block_hash" == "$agents_md_block_sha" ]]; then
                    local tmp_agents
                    tmp_agents="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
                    # The append path writes a blank line before the begin
                    # marker; strip that same single blank line here so repeated
                    # install/uninstall cycles do not accumulate blank lines. A
                    # one-line buffer lets us drop the blank only when it is the
                    # line immediately preceding the begin marker.
                    awk -v begin="$begin_mark" -v end="$end_mark" '
                        function flush() { if (have) { print buf; have = 0 } }
                        $0 == begin {
                            if (have && buf == "") { have = 0 } else { flush() }
                            skipping = 1
                            next
                        }
                        $0 == end   { skipping = 0; next }
                        skipping    { next }
                        { flush(); buf = $0; have = 1 }
                        END { flush() }
                    ' "$agents_md_path" >"$tmp_agents"
                    # Preserve the original mode across the atomic mv (mktemp is 0600).
                    local agents_mode
                    agents_mode="$(stat -Lc '%a' "$agents_md_path" 2>/dev/null || true)"
                    snapshot_agents "$agents_md_path"
                    mv "$tmp_agents" "$agents_md_path"
                    if [[ -n "$agents_mode" ]]; then chmod "$agents_mode" "$agents_md_path" 2>/dev/null || true; fi
                    agents_md_removed=1
                else
                    printf 'WARNING: AGENTS.md block was modified; leaving it alone\n' >&2
                    agents_md_skipped=1
                fi
            else
                printf 'WARNING: AGENTS.md block was modified; leaving it alone\n' >&2
                agents_md_skipped=1
            fi
        else
            agents_md_skipped=1
        fi
    fi

    # Generated outputs need no separate pass: the [files] loop above already
    # covers every path the installer or the wrapper recorded, and it applies the
    # same hash check. A second loop here only produced duplicate warnings.

    # Keep the manifest when anything was skipped: deleting it would leave the
    # surviving files unowned, so a re-run could not adopt or remove them.
    if [[ ${#skipped_files[@]} -eq 0 && ${#skipped_units[@]} -eq 0 ]]; then
        rm -f "$MANIFEST"
    else
        printf 'Manifest kept because some artifacts were left in place\n' >&2
    fi
    # Remove the installer-owned scratch trees, but only when empty: a stray
    # file means the user put something there.
    local scratch
    for scratch in "$STATE_DIR/backups" "$STATE_DIR/skills"; do
        if [[ -d "$scratch" ]]; then
            if [[ -z "$(ls -A "$scratch" 2>/dev/null)" ]]; then
                rmdir "$scratch"
            else
                printf 'WARNING: %s is not empty; leaving it alone\n' "$scratch" >&2
            fi
        fi
    done
    # Remove the bootstrap staging dir only when it holds nothing but this
    # installer's own free_models* files. Anything else — a subdirectory, a
    # backup, an unreadable entry — means it is not ours to delete.
    local stage="$STATE_DIR/staging-bootstrap"
    if [[ -d "$stage" ]]; then
        # Only plain regular files named exactly free_models.json/.csv or
        # free_models_<lane>.json/.csv are ours. A free_models_backup file,
        # a directory, or a symlink means the dir is not ours to delete.
        local unexpected
        unexpected="$(find "$stage" -mindepth 1 -maxdepth 1 \
            -regextype posix-extended \
            \( ! -type f -o ! -regex '.*/free_models(_(unmatched|diagnostics|unbenchmarked|stealthmark|published))?\.(json|csv)' \) \
            -print 2>/dev/null)"
        if [[ -n "$unexpected" ]]; then
            printf 'WARNING: %s has unexpected content; leaving it alone\n' "$stage" >&2
        else
            rm -rf "$stage"
        fi
    fi
    # Clean leftover scratch this installer owns. Be conservative: only remove
    # a stale per-pid staging dir when it is empty, and only remove a stale
    # temp file when it is a plain non-symlink regular file. No broad glob
    # delete; every candidate is guarded with -f/-d and ! -L.
    local stale
    for stale in "$STATE_DIR"/staging-*; do
        [[ -d "$stale" && ! -L "$stale" ]] || continue
        # Match only staging-<pid> (all-digit suffix): a name like
        # staging-bootstrap or staging-1x is not a per-pid scratch dir.
        [[ "${stale##*/}" =~ ^staging-[0-9]+$ ]] || continue
        # Only an empty staging-<pid> dir is ours to drop; a non-empty one may
        # hold a crashed run's output, which is not safe to discard here.
        if [[ -z "$(ls -A "$stale" 2>/dev/null)" ]]; then
            rmdir "$stale"
        fi
    done
    for stale in "$STATE_DIR"/.fm-tmp.*; do
        [[ -f "$stale" && ! -L "$stale" ]] || continue
        rm -f "$stale"
    done

    printf 'Removed units:\n'
    for u in "${removed_units[@]}"; do printf '  %s\n' "$u"; done
    printf 'Skipped units:\n'
    for u in "${skipped_units[@]}"; do printf '  %s\n' "$u"; done
    printf 'Removed files:\n'
    for f in "${removed_files[@]}"; do printf '  %s\n' "$f"; done
    printf 'Skipped files:\n'
    for f in "${skipped_files[@]}"; do printf '  %s\n' "$f"; done
    if [[ $agents_md_removed -eq 1 ]]; then
        printf 'Removed AGENTS.md block\n'
    elif [[ $agents_md_skipped -eq 1 ]]; then
        printf 'Skipped AGENTS.md block\n'
    fi
}

# Rewrite the manifest with one line added to its named section. Appending to the
# end of the file would drop the row into whatever section happens to be last, so
# the file is rebuilt section by section instead.
manifest_add() {
    local section="${1//[\[\]]/}" line="$2" tmp
    tmp="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
    if [[ ! -f "$MANIFEST" ]]; then
        printf '[meta]\nversion=1\nstate_dir=%s\nrepo=%s\n' "$STATE_DIR" "$REPO_ROOT" >"$tmp"
    else
        cat "$MANIFEST" >"$tmp"
    fi
    # Drop an existing row for the same path first, so --update replaces rather
    # than duplicates. The match is anchored to the whole first field: an
    # unanchored substring would let a short key (the [complete] row's "1")
    # delete unrelated rows. A row that is just the key (no trailing space, as
    # the [complete] "1" row is) is matched whole-line so it dedups against
    # itself instead of accumulating duplicates.
    # Extract the complete path: split off the " sha256:" / " symlink:" metadata
    # rather than the first space, so a STATE_DIR containing spaces is not
    # truncated and does not cause other paths' ownership rows to be dropped.
    local key="${line%% sha256:*}"
    key="${key%% symlink:*}"
    awk -v key="$key" '
        $0 == key { next }
        index($0, key " ") == 1 { next }
        { print }
    ' "$tmp" >"$tmp.dedup" 2>/dev/null || true
    mv "$tmp.dedup" "$tmp"
    if grep -qxF "[$section]" "$tmp" 2>/dev/null; then
        # Insert the row at the end of its own section: after the header until
        # the next header (or EOF).
        awk -v want="[$section]" -v row="$line" '
            /^\[/ {
                if (inside) { print row; inside = 0 }
                inside = ($0 == want)
                print
                next
            }
            { print }
            END { if (inside) print row }
        ' "$tmp" >"$tmp.new" && mv "$tmp.new" "$tmp"
    else
        printf '\n[%s]\n%s\n' "$section" "$line" >>"$tmp"
    fi
    mv "$tmp" "$MANIFEST"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --interval-refresh) [[ $# -ge 2 ]] || die "--interval-refresh needs a value"; INTERVAL_REFRESH="$2"; shift 2 ;;
        --interval-probe) [[ $# -ge 2 ]] || die "--interval-probe needs a value"; INTERVAL_PROBE="$2"; shift 2 ;;
        --harness-integration) HARNESS_INTEGRATION=1; shift ;;
        --no-harness-integration) HARNESS_INTEGRATION=0; shift ;;
        --update) DO_UPDATE=1; shift ;;
        --uninstall) DO_UNINSTALL=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage; die "unknown flag: $1" 2 ;;
    esac
done

parse_interval() {
    local interval="$1" min="$2" max="$3" unit="$4" name="$5" value expr
    # The bounds are expressed in the unit the flag uses: minutes for the probe
    # (15..60) and hours for the refresh (1..4). Comparing across units would
    # accept "1m" as a refresh interval and reject a valid "1h" probe.
    if [[ "$interval" =~ ^([0-9]+)m$ ]]; then
        value="${BASH_REMATCH[1]}"
        [[ "$unit" == "m" ]] || die "$name interval must be in hours, got: $interval"
        (( value >= min && value <= max )) || die "$name interval ${value}m outside range ${min}m..${max}m"
        (( 60 % value == 0 )) || die "$name interval ${value}m must divide 60"
        # 60m is the one-hour case; *:0/60 is rejected by systemd, so spell it
        # as an hourly expression instead. The minute field must be a single
        # 00 (not *, which would fire every minute).
        if [[ "$value" == "60" ]]; then
            expr="*-*-* *:00:00"
        else
            expr="*:0/${value}"
        fi
    elif [[ "$interval" =~ ^([0-9]+)h$ ]]; then
        value="${BASH_REMATCH[1]}"
        [[ "$unit" == "h" ]] || die "$name interval must be in minutes, got: $interval"
        (( value >= min && value <= max )) || die "$name interval ${value}h outside range ${min}h..${max}h"
        (( 24 % value == 0 )) || die "$name interval ${value}h must divide 24"
        expr="*-*-* 00/${value}:00:00"
    else
        die "$name interval must be like 30m or 1h, got: $interval"
    fi
    systemd-analyze calendar "$expr" >/dev/null || die "$name interval validation failed: $expr"
    printf '%s\n' "$expr"
}

# Minutes and hours are different units: 30m is valid while 30h is not, so each
# bound is expressed in the unit the flag actually uses.
REFRESH_EXPR="$(parse_interval "$INTERVAL_REFRESH" 1 4 h refresh)"
PROBE_EXPR="$(parse_interval "$INTERVAL_PROBE" 15 60 m probe)"

if [[ $(id -u) -eq 0 ]]; then die "refusing to run as root"; fi

if [[ $DO_UNINSTALL -eq 1 ]]; then
    # Dry-run is checked first: a combined --uninstall --dry-run must not touch
    # anything, and uninstall would otherwise run for real.
    if [[ $DRY_RUN -eq 1 ]]; then
        printf 'DRY RUN: would uninstall from %s\n' "$STATE_DIR"
        exit 0
    fi
    do_uninstall
    exit $?
fi

if [[ $DRY_RUN -eq 1 ]]; then
    # Resolve the same canonical path the real run would, so dry-run does not
    # name a different file than the one that gets the managed block.
    dry_agents="$HOME/Dev/agent-harnesses/instructions/AGENTS.md"
    if [[ -L "$HOME/.claude/CLAUDE.md" ]]; then
        dry_resolved="$(readlink -f "$HOME/.claude/CLAUDE.md" || true)"
        [[ -n "$dry_resolved" ]] && dry_agents="$dry_resolved"
    fi
    cat <<EOF
DRY RUN — no changes will be made
  state dir:      $STATE_DIR
  repo:           $REPO_ROOT
  refresh:        $INTERVAL_REFRESH ($REFRESH_EXPR)
  probe:          $INTERVAL_PROBE ($PROBE_EXPR)
  opencode bin:   $(command -v opencode 2>/dev/null || echo '<not found>')
  harness AGENTS: $dry_agents
  harness integration: $([[ $HARNESS_INTEGRATION -eq 1 ]] && echo yes || echo no)
EOF
    exit 0
fi

# Step 1: Prerequisites
python3 --version | grep -qE 'Python 3\.(1[0-9]|[2-9][0-9])' || die "python3 >= 3.10 required"
OPENCODE_BIN="$(command -v opencode)" || die "opencode not found in PATH"
OPENCODE_BIN="$(readlink -f "$OPENCODE_BIN")"
command -v systemctl >/dev/null || die "systemctl not found"
command -v systemd-analyze >/dev/null || die "systemd-analyze not found"

# Step 2
mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR" 2>/dev/null || true
# Enforce that the state dir is ours and 0700 (not a symlink, not a foreign
# dir): the publish safety argument depends on it.
if [[ -L "$STATE_DIR" ]]; then
    die "$STATE_DIR is a symlink; refusing to use it" 1
fi
sd_uid="$(stat -c '%u' "$STATE_DIR" 2>/dev/null || echo '?')"
sd_mode="$(stat -c '%a' "$STATE_DIR" 2>/dev/null || echo '?')"
if [[ "$sd_uid" != "$(id -u)" || "$sd_mode" != "700" ]]; then
    die "$STATE_DIR must be owned by $(id -u) with mode 700 (got $sd_uid:$sd_mode)" 1
fi

# Step 3: Lock via the hardened helper (O_NOFOLLOW|O_NONBLOCK open, regular-file
# check, bounded flock), which re-execs this script with the lock on fd 9. The
# lock file is ephemeral infrastructure and is deliberately NOT added to the
# manifest: uninstall must never delete it (that would drop the lock mid-run and
# let a concurrent tick lock a fresh inode), and install must never adopt a
# pre-existing lock file as an owned artifact.
acquire_lock "$STATE_DIR/refresh.lock" 120

# Step 4: Preflight
# Preflight checks the recorded parent directories as well as their children:
# the skill directories are owned artifacts (recorded as "symlink:dir"), and a
# symlinked one would let the child SKILL.md check pass straight through it, so
# the later "install" would write through the symlink into another directory.
preflight_paths=(
    "$STATE_DIR/free-models-probe.py"
    "$STATE_DIR/free-models-refresh.sh"
    "$STATE_DIR/free-models-lock.py"
    "$STATE_DIR/free_model_filter.py"
    "$STATE_DIR/skills"
    "$STATE_DIR/skills/free-models-junior"
    "$STATE_DIR/skills/free-models-junior/SKILL.md"
    "$HOME/.config/systemd/user/free-models-refresh.service"
    "$HOME/.config/systemd/user/free-models-refresh.timer"
    "$HOME/.config/systemd/user/free-models-probe.service"
    "$HOME/.config/systemd/user/free-models-probe.timer"
)
[[ -f "$REPO_ROOT/scripts/free-models-gate.py" ]] || die "scripts/free-models-gate.py is missing"
for module in "${OPTIONAL_MODULES[@]}"; do
    [[ -f "$REPO_ROOT/$module" ]] && preflight_paths+=("$STATE_DIR/${module##*/}")
done

manifest_rows() {
    # Print the rows of one section. sed's range form runs to EOF when the
    # section is last, so '1d;$d' would delete its final data row; awk tracks
    # the section explicitly instead.
    local want="$1"
    awk -v want="[$want]" '
        /^\[/ { inside = ($0 == want); next }
        inside && NF { print }
    ' "$MANIFEST" 2>/dev/null
}

declare -A owned=()
declare -A owned_meta=()
if [[ -f "$MANIFEST" ]]; then
    # [files] rows hold absolute paths; [units] rows hold bare unit names, so
    # each is normalised to the path preflight compares against. The metadata
    # after the path (sha256: / symlink:) is kept so preflight can re-verify
    # that the artifact on disk is still the one this installer wrote.
    while IFS= read -r line; do
        [[ "$line" == /* ]] || continue
        path="${line%% sha256:*}"
        path="${path%% symlink:*}"
        owned["$path"]=1
        if [[ "$line" == *" sha256:"* ]]; then
            owned_meta["$path"]="sha256:${line##* sha256:}"
        elif [[ "$line" == *" symlink:"* ]]; then
            owned_meta["$path"]="symlink:${line##* symlink:}"
        fi
    done < <(manifest_rows files)
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        unit_name="${line%% *}"
        [[ "$unit_name" == *.service || "$unit_name" == *.timer ]] || continue
        unit_path="$HOME/.config/systemd/user/$unit_name"
        owned["$unit_path"]=1
        if [[ "$line" == *" sha256:"* ]]; then
            owned_meta["$unit_path"]="sha256:${line##* sha256:}"
        fi
    done < <(manifest_rows units)
fi

# The bootstrap writes into STATE_DIR, so its destinations must be checked in
# preflight too: a non-empty or unreadable staging dir has to abort before any
# script or unit is published.
if [[ -e "$STATE_DIR/staging-bootstrap" && ! -d "$STATE_DIR/staging-bootstrap" ]]; then
    die "$STATE_DIR/staging-bootstrap exists and is not a directory" 1
fi
if [[ -d "$STATE_DIR/staging-bootstrap" ]]; then
    if ! stage_entries="$(ls -A "$STATE_DIR/staging-bootstrap" 2>/dev/null)"; then
        die "$STATE_DIR/staging-bootstrap is not readable" 1
    fi
    if [[ -n "$stage_entries" ]]; then
        die "$STATE_DIR/staging-bootstrap is not empty; refusing to use it" 1
    fi
fi

for path in "${preflight_paths[@]}"; do
    if [[ -e "$path" || -L "$path" ]]; then
        [[ -n "${owned[$path]:-}" ]] || die "refusing to overwrite $path (not owned by this installer)"
        # Ownership is necessary but not sufficient: a path this installer once
        # wrote can be swapped for a symlink (or edited) behind its back, and
        # the writes below (cat >, install) would follow that symlink and clobber
        # an unrelated file. Re-verify the artifact's type and hash against the
        # manifest, exactly as uninstall does, so a diverged path fails closed.
        meta="${owned_meta[$path]:-}"
        case "$meta" in
            sha256:*)
                if [[ ! -f "$path" || -L "$path" ]]; then
                    die "refusing to overwrite $path (type changed since install; not a regular file)"
                fi
                if [[ "$(sha_of "$path")" != "${meta#sha256:}" ]]; then
                    # Deliberately fatal even under --update: the artifact was
                    # modified after install, so its bytes are no longer the ones
                    # this installer wrote. It may also be a hard link to an
                    # unrelated file, and "cat >" would truncate that file's
                    # inode. The safe repair is to remove or restore the file
                    # and re-run, not to overwrite it blindly.
                    die "refusing to overwrite $path (modified since install; remove or restore it, then re-run)"
                fi
                ;;
            symlink:dir)
                if [[ ! -d "$path" || -L "$path" ]]; then
                    die "refusing to overwrite $path (type changed since install; not a directory)"
                fi
                ;;
            symlink:*)
                if [[ ! -L "$path" ]]; then
                    die "refusing to overwrite $path (type changed since install; not a symlink)"
                fi
                ;;
            *)
                # No recorded metadata (e.g. a legacy manifest): fall back to the
                # ownership check alone rather than blocking a legitimate update.
                ;;
        esac
        [[ $DO_UPDATE -eq 1 ]] || die "refusing to overwrite $path (use --update)"
    fi
done

AGENTS_MD_PATH="$HOME/Dev/agent-harnesses/instructions/AGENTS.md"
if [[ -L "$HOME/.claude/CLAUDE.md" ]]; then
    resolved="$(readlink -f "$HOME/.claude/CLAUDE.md" || true)"
    [[ -n "$resolved" ]] && AGENTS_MD_PATH="$resolved"
fi
[[ -e "$AGENTS_MD_PATH" ]] || {
    if [[ $HARNESS_INTEGRATION -eq 1 ]]; then
        die "AGENTS.md not found at $AGENTS_MD_PATH"
    fi
    # With harness integration disabled the file is never touched, so its
    # absence must not block installing the scripts, units, and bootstrap.
}

# Step 5: Credentials. Checked before anything changes, so a missing
# key cannot break a working install. Nothing is written: keys are resolved now for the
# bootstrap, and again by the wrapper on every run.
# /dev/null: following it makes shellcheck read its "return when sourced" as ours.
# shellcheck source=/dev/null
source "$REPO_ROOT/scripts/free-models-refresh.sh"
shell_unbilled="${FREE_MODELS_UNBILLED:-}"
load_keys "$REPO_ROOT/model_providers.json" "$REPO_ROOT/.env"
printf 'Keys found: %s\n' "${KEYS_FOUND[*]:-none}"
for found in "${KEYS_FOUND[@]}"; do
    if [[ "$found" == *" (environment)" ]]; then
        printf 'NOTE: %s comes from this shell; the timers see it only if it is also in the keyring, the repo .env or the systemd user environment\n' "${found%% *}" >&2
    fi
done
[[ -n "${AA_API_KEY:-}" ]] || die "AA_API_KEY not found in the environment, the keyring or $REPO_ROOT/.env"
export OPENCODE_BIN
# A provider list, not a secret, so it may go in the units for the timers. The
# character check keeps it from adding lines to a unit file. Only a value from this
# shell: the timers read .env themselves, so removing it there takes effect at once.
UNBILLED_LINE=""
if [[ -n "$shell_unbilled" ]]; then
    [[ "$shell_unbilled" =~ ^[A-Za-z0-9_,\ -]+$ ]] || die "FREE_MODELS_UNBILLED must be a list of provider ids"
    UNBILLED_LINE="Environment=\"FREE_MODELS_UNBILLED=$shell_unbilled\""
fi

# Clear [complete] immediately after preflight, before any script,
# or unit is (re)written: a crash mid-install must not leave a mixed install
# still marked complete, which would make the timers treat a partial install as
# done. A re-install (plain or --update) must not inherit a stale marker.
if [[ -f "$MANIFEST" ]] && grep -qxF '[complete]' "$MANIFEST"; then
    # Rewrite the manifest without the [complete] section.
    tmp_manifest="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
    awk '
        BEGIN { skip=0 }
        /^\[complete\]/ { skip=1; next }
        /^\[/ && skip { skip=0 }
        !skip { print }
    ' "$MANIFEST" >"$tmp_manifest" && mv "$tmp_manifest" "$MANIFEST"
fi

archive_old_env

# Step 6: Install scripts
# Install scripts: the filter is copied as well, so the timers do not depend on
# the checkout surviving. Installing from a git worktree would otherwise leave
# both timers and the skill pointing at a path that disappears when it is pruned.
install -m 0755 "$REPO_ROOT/scripts/free-models-probe.py" "$STATE_DIR/free-models-probe.py"
manifest_add "[files]" "$STATE_DIR/free-models-probe.py sha256:$(sha_of "$STATE_DIR/free-models-probe.py")"
install -m 0755 "$REPO_ROOT/scripts/free-models-refresh.sh" "$STATE_DIR/free-models-refresh.sh"
manifest_add "[files]" "$STATE_DIR/free-models-refresh.sh sha256:$(sha_of "$STATE_DIR/free-models-refresh.sh")"
install -m 0755 "$REPO_ROOT/scripts/free-models-lock.py" "$STATE_DIR/free-models-lock.py"
manifest_add "[files]" "$STATE_DIR/free-models-lock.py sha256:$(sha_of "$STATE_DIR/free-models-lock.py")"
install -m 0644 "$REPO_ROOT/free_model_filter.py" "$STATE_DIR/free_model_filter.py"
manifest_add "[files]" "$STATE_DIR/free_model_filter.py sha256:$(sha_of "$STATE_DIR/free_model_filter.py")"
for module in "${OPTIONAL_MODULES[@]}"; do
    [[ -f "$REPO_ROOT/$module" ]] || continue
    dest="$STATE_DIR/${module##*/}"
    install -m 0644 "$REPO_ROOT/$module" "$dest"
    manifest_add "[files]" "$dest sha256:$(sha_of "$dest")"
done
# The skill is read through the symlink, so it must not live only in the repo.
install -d "$STATE_DIR/skills/free-models-junior"
install -m 0644 "$REPO_ROOT/scripts/skills/free-models-junior/SKILL.md" \
    "$STATE_DIR/skills/free-models-junior/SKILL.md"
manifest_add "[files]" "$STATE_DIR/skills/free-models-junior/SKILL.md sha256:$(sha_of "$STATE_DIR/skills/free-models-junior/SKILL.md")"
# The directories are ours too, so an empty leftover tree is removed on uninstall.
manifest_add "[files]" "$STATE_DIR/skills/free-models-junior symlink:dir"
manifest_add "[files]" "$STATE_DIR/skills symlink:dir"

# Step 7: Write four units
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"

publish_file "$UNIT_DIR/free-models-refresh.service" 644 <<EOF
[Unit]
Description=Refresh free model catalogue and rebuild the junior state file

[Service]
Type=oneshot
Environment=STATE_DIR="$STATE_DIR"
Environment="OPENCODE_BIN=$OPENCODE_BIN"
Environment="FREE_MODELS_ENV_FILE=$REPO_ROOT/.env"
$UNBILLED_LINE
ExecStart="$STATE_DIR/free-models-refresh.sh"
# Unquoted: systemd takes quotes here as part of the path and rejects the unit.
WorkingDirectory=$STATE_DIR
# Exit 75 means another run held the lock: routine, not a failure.
SuccessExitStatus=75
# A failed refresh (feed down, rejected catalogue) is retried well before the
# next tick. Ownership and partial-install errors need the user, not a retry.
Restart=on-failure
RestartSec=20min
RestartPreventExitStatus=74 76 77
# A run that hangs (e.g. a probe child that will not die) must not hold the
# lock forever and starve every later tick.
TimeoutStartSec=3600
EOF
manifest_add "[units]" "free-models-refresh.service sha256:$(sha_of "$UNIT_DIR/free-models-refresh.service")"

publish_file "$UNIT_DIR/free-models-refresh.timer" 644 <<EOF
[Unit]
Description=Refresh free model catalogue ($INTERVAL_REFRESH)

[Timer]
OnCalendar=$REFRESH_EXPR
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
EOF
manifest_add "[units]" "free-models-refresh.timer sha256:$(sha_of "$UNIT_DIR/free-models-refresh.timer")"

publish_file "$UNIT_DIR/free-models-probe.service" 644 <<EOF
[Unit]
Description=Probe free model availability

[Service]
Type=oneshot
Environment=STATE_DIR="$STATE_DIR"
Environment="OPENCODE_BIN=$OPENCODE_BIN"
Environment="FREE_MODELS_ENV_FILE=$REPO_ROOT/.env"
$UNBILLED_LINE
ExecStart="$STATE_DIR/free-models-refresh.sh" --skip-filter
# Unquoted: systemd takes quotes here as part of the path and rejects the unit.
WorkingDirectory=$STATE_DIR
SuccessExitStatus=75
TimeoutStartSec=1800
EOF
manifest_add "[units]" "free-models-probe.service sha256:$(sha_of "$UNIT_DIR/free-models-probe.service")"

publish_file "$UNIT_DIR/free-models-probe.timer" 644 <<EOF
[Unit]
Description=Probe free model availability ($INTERVAL_PROBE)

[Timer]
OnCalendar=$PROBE_EXPR
Persistent=true
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
EOF
manifest_add "[units]" "free-models-probe.timer sha256:$(sha_of "$UNIT_DIR/free-models-probe.timer")"

# Step 8: Skill symlink
mkdir -p "$HOME/.agents/skills"
SKILL_LINK="$HOME/.agents/skills/free-models-junior"
# Point at the installed copy: a symlink into the repo would dangle if the
# checkout is a worktree that later gets pruned.
SKILL_TARGET="$STATE_DIR/skills/free-models-junior"
if [[ -L "$SKILL_LINK" ]]; then
    # Resolve both sides: if any component of STATE_DIR/HOME is itself a
    # symlink, readlink -f canonicalises the link target but not the literal
    # SKILL_TARGET, so an owned, correctly-pointed link would read as mismatched.
    current_target="$(readlink -f "$SKILL_LINK")"
    want_target="$(readlink -f "$SKILL_TARGET")"
    if [[ "$current_target" != "$want_target" ]]; then
        # An owned link (recorded in the manifest) pointing somewhere else is
        # re-pointed rather than fatal: the installer moved the target, and
        # --update is the documented repair. An unowned link is never touched,
        # with or without --update.
        if manifest_has "$SKILL_LINK"; then
            ln -sfn "$SKILL_TARGET" "$SKILL_LINK"
            # Record the new target so uninstall can verify and remove the link
            # (otherwise the stale row keeps the manifest and skips the link).
            manifest_add "[files]" "$SKILL_LINK symlink:$SKILL_TARGET"
        else
            die "skill link $SKILL_LINK exists but points to $current_target (expected $SKILL_TARGET)"
        fi
    fi
elif [[ -e "$SKILL_LINK" ]]; then
    # Check if owned in manifest
    owned_skill=0
    if [[ -f "$MANIFEST" ]]; then
        while IFS= read -r line; do
            [[ "$line" == /* ]] || continue
            path="${line%% sha256:*}"
            path="${path%% symlink:*}"
            [[ "$path" == "$SKILL_LINK" ]] && owned_skill=1
        done < <(manifest_rows files)
    fi
    [[ $owned_skill -eq 1 ]] || die "skill link target $SKILL_LINK exists and is not owned by manifest"
    # Already owned: leave it, and do not re-record it as a fresh claim.
else
    ln -s "$SKILL_TARGET" "$SKILL_LINK"
    manifest_add "[files]" "$SKILL_LINK symlink:$SKILL_TARGET"
fi

# Step 9: AGENTS.md block
if [[ $HARNESS_INTEGRATION -eq 1 ]]; then
    BEGIN_MARK='<!-- free-models-junior:begin -->'
    END_MARK='<!-- free-models-junior:end -->'
    AGENTS_BODY="For free coding models, read \`${STATE_DIR}/free_models_junior.json\` and use the \`free-models-junior\` skill to delegate junior tasks."
    # Count marker occurrences. grep -c prints 0 and exits 1 on no match, which
    # under `set -e` would abort the install; the `|| true` keeps it benign.
    begin_count=$(grep -cxF "$BEGIN_MARK" "$AGENTS_MD_PATH" 2>/dev/null | head -1) || true
    end_count=$(grep -cxF "$END_MARK" "$AGENTS_MD_PATH" 2>/dev/null | head -1) || true
    begin_count="${begin_count:-0}"
    end_count="${end_count:-0}"
    # True only when this installer created the block. A pre-existing block is
    # left alone and never recorded, so uninstall cannot delete user content.
    agents_block_owned=0
    if [[ $begin_count -eq 1 && $end_count -eq 1 ]]; then
        if grep -qxF "path=$AGENTS_MD_PATH" "$MANIFEST" 2>/dev/null; then
            # We recorded this block at install time. Replace it only while the
            # enclosed text still matches that hash; otherwise the user edited it
            # and it is no longer ours to rewrite.
            tmp_now="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
            awk -v begin="$BEGIN_MARK" -v end="$END_MARK" '
                $0 == begin { inside=1; next }
                $0 == end   { inside=0; next }
                inside     { print }
            ' "$AGENTS_MD_PATH" >"$tmp_now"
            now_sha="$(sha_of "$tmp_now")"
            rm -f "$tmp_now"
            recorded_sha="$(sed -n 's/^block_sha256=//p' "$MANIFEST" | tail -1)"
            if [[ -z "$recorded_sha" ]]; then
                # No recorded hash means we cannot prove the block is still ours.
                printf 'WARNING: AGENTS.md block ownership is unknown; leaving it alone\n' >&2
            elif [[ "$now_sha" != "$recorded_sha" ]]; then
                printf 'WARNING: AGENTS.md block was edited; leaving it alone\n' >&2
            else
                # Replace the enclosed lines, keeping the markers. The body is
                # byte-identical to the append path so the recorded hash holds.
                tmp_agents="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
                awk -v begin="$BEGIN_MARK" -v end="$END_MARK" -v block="$AGENTS_BODY" '
                    $0 == begin { print; print block; skipping=1; next }
                    $0 == end   { skipping=0; print; next }
                    skipping    { next }
                    { print }
                ' "$AGENTS_MD_PATH" >"$tmp_agents"
                # mktemp creates 0600; restore the original mode so the shared
                # instructions file keeps its permissions across the atomic mv.
                agents_mode="$(stat -Lc '%a' "$AGENTS_MD_PATH" 2>/dev/null || true)"
                snapshot_agents "$AGENTS_MD_PATH"
                mv "$tmp_agents" "$AGENTS_MD_PATH"
                if [[ -n "$agents_mode" ]]; then chmod "$agents_mode" "$AGENTS_MD_PATH" 2>/dev/null || true; fi
                agents_block_owned=1
            fi
        else
            printf 'WARNING: AGENTS.md already has a free-models-junior block; leaving it alone\n' >&2
        fi
    else
        snapshot_agents "$AGENTS_MD_PATH"
        # Append block
        {
            printf '\n'
            printf '%s\n' "$BEGIN_MARK"
            printf '%s\n' "$AGENTS_BODY"
            printf '%s\n' "$END_MARK"
        } >>"$AGENTS_MD_PATH"
        agents_block_owned=1
    fi
    # Record hash of enclosed text
    # Extract lines between markers to temp file
    tmp_block="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
    awk -v begin="$BEGIN_MARK" -v end="$END_MARK" '
        $0 == begin { in_block=1; next }
        $0 == end { in_block=0; next }
        in_block { print }
    ' "$AGENTS_MD_PATH" >"$tmp_block"
    block_sha="$(sha_of "$tmp_block")"
    rm -f "$tmp_block"
    if [[ $agents_block_owned -eq 1 ]]; then
        # Record path= and block_sha256= under [agents_md], replacing any previous
        # values so a re-run does not append duplicates.
        tmp_manifest="$(mktemp "$STATE_DIR/.fm-tmp.XXXXXXXXXX")"
        {
            cat "$MANIFEST"
            grep -qxF '[agents_md]' "$MANIFEST" 2>/dev/null || printf '\n[agents_md]\n'
            printf 'path=%s\n' "$AGENTS_MD_PATH"
            printf 'block_sha256=%s\n' "$block_sha"
        } >"$tmp_manifest"
        # Drop earlier path=/block_sha256= lines inside the section, keeping the last.
        awk '
            /^path=/ { path=$0; next }
            /^block_sha256=/ { sha=$0; next }
            { print }
            END {
                if (path != "") print path
                if (sha != "") print sha
            }
        ' "$tmp_manifest" >"$tmp_manifest.new" && mv "$tmp_manifest.new" "$MANIFEST"
        rm -f "$tmp_manifest"
    fi
fi

# Step 10: Bootstrap
# The filter reads AA_API_KEY from its environment; the values parsed from .env
# are shell variables, so they must be exported before the non-interactive run.
export AA_API_KEY
if [[ -n "${OPENROUTER_API_KEY:-}" ]]; then export OPENROUTER_API_KEY; fi

# Stage inside the state dir under a name this installer owns. Preflight already
# rejected a non-empty staging dir, so this is a plain mkdir.
STAGE="$STATE_DIR/staging-bootstrap"
mkdir -p "$STAGE"
# Publish only when the destination does not already exist, so a pre-existing
# catalogue is never overwritten and later claimed by uninstall.
# Bootstrap skips the probe when the catalogue was not published by THIS run. A
# manifest entry from an earlier run is not evidence, so track publication here.
CATALOGUE_PUBLISHED=0
# The exact digest published for free_models.json this run (empty if not
# published), so the bootstrap probe pins to the published bytes.
cat_published_hash=""
# Publish a staged file to $STATE_DIR without ever clobbering an existing path.
# Uses a hard link, which fails atomically when the destination exists, so there
# is no check-then-rename window and no fallback that could race. Returns 0 when
# published, 1 when the destination already exists.
# Publish a staged file to $STATE_DIR without ever clobbering an existing path.
# The state dir is created 0700 by the installer, so no other account can write
# to it; the remaining check-then-link window is therefore only reachable by a
# process running as this user, which is out of scope. Within that boundary:
#   - replace=1 (an --update of an owned path) uses -f after re-verifying the
#     recorded hash against a plain file;
#   - otherwise a plain ln -T is used, which fails atomically if anything exists.
publish_no_clobber() {
    local src="$1" dest="$2" replace="${3:-0}"
    # -T treats the destination as a plain file: without it, a symlink to a
    # directory would receive the link inside that directory and report success.
    # With replace=1 (an --update of an owned path) -f is required, because the
    # destination normally exists. The helper re-verifies ownership itself rather
    # than trusting the caller: the recorded hash must match a plain file.
    if [ "$replace" = "1" ] && [ -e "$dest" ] && [ ! -L "$dest" ]; then
        # Ownership is proven by an anchored [files] row for this exact path,
        # not by hash equality: after a crash between publish and record the
        # bytes may differ from the recorded digest, and --update is the
        # explicit, user-driven recovery path (the caller only passes replace=1
        # on --update for a path that already has a row).
        local rec
        rec="$(awk -v p="$dest sha256:" 'index($0, p) == 1 { sub(/.*sha256:/, ""); print; exit }' "$MANIFEST" 2>/dev/null)" || true
        if [ -n "$rec" ]; then
            if ln -T -f "$src" "$dest" 2>/dev/null; then
                rm -f "$src"
                return 0
            fi
        fi
    elif [ ! -e "$dest" ] && [ ! -L "$dest" ]; then
        if ln -T "$src" "$dest" 2>/dev/null; then
            rm -f "$src"
            return 0
        fi
    fi
    # Distinguish "already there" from "the filesystem refused the link": the
    # caller must not treat a hard-link-capability failure as a harmless skip.
    if [[ -e "$dest" || -L "$dest" ]]; then
        return 1
    fi
    return 2
}

publish_catalogue() {
    local src
    for src in "$STAGE"/free_models*; do
        [[ -f "$src" ]] || continue
        local dest="$STATE_DIR/${src##*/}"
        # Hash the staged bytes before publishing, so the recorded digest
        # describes exactly what we are about to move.
        local src_hash
        src_hash="$(sha_of "$src")"
        # On --update an owned destination is replaced; otherwise the
        # non-clobbering path is used so a foreign file is never touched.
        local replace=0
        if [[ $DO_UPDATE -eq 1 && -e "$dest" && ! -L "$dest" ]]; then
            # A symlink is never replaced, and the hash is only trusted for a
            # plain file: sha256sum would otherwise follow the link. Adopt on
            # --update whenever the path is an owned artifact (has a [files]
            # row), even if its bytes diverged from the recorded hash (e.g. a
            # crash between publish and record left new bytes under an old
            # hash). --update is the explicit, user-driven recovery path; a
            # foreign file with no row is still never overwritten.
            local rec
            rec="$(manifest_hash "$dest")"
            [[ -n "$rec" ]] && replace=1
        fi
        # errexit is disabled around the call so a non-zero rc reaches the check.
        set +e
        publish_no_clobber "$src" "$dest" "$replace"
        publish_rc=$?
        set -e
        if [[ $publish_rc -ne 0 ]]; then
            if [[ $publish_rc -eq 2 ]]; then
                die "cannot publish $dest: hard links are unavailable here" 1
            fi
            printf 'WARNING: %s already exists; not overwriting\n' "$dest" >&2
            # Drop the skipped file so a later --update does not see a non-empty
            # staging dir and refuse to proceed.
            rm -f "$src"
            continue
        fi
        manifest_add "[files]" "$dest sha256:$src_hash"
        # Only the catalogue itself counts: publishing a sibling CSV must not
        # make bootstrap probe a pre-existing free_models.json. Record the exact
        # digest we published so the bootstrap probe can pin to it without
        # rehashing the destination (which a concurrent replacement could change).
        if [[ "$(basename "$dest")" == "free_models.json" ]]; then
            CATALOGUE_PUBLISHED=1
            cat_published_hash="$src_hash"
        fi
    done
}
# Stage inside the state dir under a name this installer owns. Preflight already
# rejected a non-empty staging dir, so this is a plain mkdir.
STAGE="$STATE_DIR/staging-bootstrap"
mkdir -p "$STAGE"
# R6: preflight proved the staging dir started empty, so this run owns it and
# everything in it is ours. Install an EXIT trap that, on failure, removes only
# the free_models* files this run wrote so a failed bootstrap does not leave a
# non-empty staging dir that would make the NEXT --update's preflight refuse it
# forever. Only plain regular files are removed (never a symlink); the dir is
# dropped only when empty of foreign files (rmdir enforces that). The trap is
# cleared on the success path, where the dir is already rm -rf'd.
cleanup_staging_on_failure() {
    local f
    for f in "$STAGE"/free_models*; do
        if [[ -f "$f" && ! -L "$f" ]]; then
            rm -f "$f"
        fi
    done
    rmdir "$STAGE" 2>/dev/null || true
}
trap cleanup_staging_on_failure EXIT
stage_ready=0
if [[ $stage_ready -eq 0 ]]; then
    # On --update with an owned, unchanged catalogue there is nothing to rebuild:
    # the timer already refreshed it, so re-running the filter would spend minutes
    # and an AA request only to discard every byte at publish time.
    # Anchored lookup (a row that starts with "<path> sha256:"), so a row for a
    # different path merely ending in the catalogue path cannot authorize it.
    cat_recorded="$(awk -v p="$STATE_DIR/free_models.json sha256:" 'index($0, p) == 1 { sub(/.*sha256:/, ""); print; exit }' "$MANIFEST" 2>/dev/null)" || true
    # Only hash the catalogue when --update is set and the path is a plain,
    # non-symlink regular file: a FIFO or other special file would block in
    # open() and hang the installer before the filter timeout. A missing or
    # special file simply falls through to the filter as before.
    cat_current=""
    if [[ $DO_UPDATE -eq 1 && -f "$STATE_DIR/free_models.json" && ! -L "$STATE_DIR/free_models.json" ]]; then
        cat_current="$(sha256sum "$STATE_DIR/free_models.json" 2>/dev/null | cut -d' ' -f1)" || true
    fi
    # Require a plain file (not a symlink whose target happens to match) and a
    # matching recorded digest before trusting the existing catalogue.
    if [[ $DO_UPDATE -eq 1 && -n "$cat_recorded" && "$cat_recorded" == "$cat_current" \
          && -f "$STATE_DIR/free_models.json" && ! -L "$STATE_DIR/free_models.json" ]]; then
        # Reuse only a catalogue that also passes the probe's freshness gate:
        # summary.generated_unix present, not in the future, and no older than
        # the probe's six-hour limit. A stale owned catalogue falls through to
        # the filter so --update actually repairs it.
        if python3 - "$STATE_DIR/free_models.json" <<'PY'
import json, sys, time
with open(sys.argv[1]) as handle:
    data = json.load(handle)
summary = data.get("summary")
if not isinstance(summary, dict):
    raise SystemExit(1)
generated = summary.get("generated_unix")
if isinstance(generated, bool) or not isinstance(generated, (int, float)):
    raise SystemExit(1)
now = time.time()
if generated > now or (now - generated) > 6 * 3600:
    raise SystemExit(1)
PY
        then
            printf 'NOTE: catalogue already owned, unchanged, and fresh; skipping the filter\n' >&2
            CATALOGUE_PUBLISHED=1
            cat_published_hash="$cat_recorded"
            stage_ready=1
        fi
    fi
fi
if [[ $stage_ready -eq 0 ]]; then
    timeout 900 python3 "$STATE_DIR/free_model_filter.py" --require-agent-ready \
        --output-prefix "$STAGE/free_models" --previous "$STATE_DIR/free_models.json" || die "catalogue bootstrap failed" 1
    # Validate the staged catalogue before publishing anything.
    python3 - "$STAGE/free_models.json" <<'PY' || die "bootstrap JSON validation failed" 1
import json, sys
with open(sys.argv[1]) as handle:
    data = json.load(handle)
summary = data.get("summary")
if not isinstance(summary, dict):
    raise SystemExit("summary missing")
generated = summary.get("generated_unix")
if isinstance(generated, bool) or not isinstance(generated, (int, float)):
    raise SystemExit("generated_unix missing or not a number")
if not isinstance(data.get("models"), list):
    raise SystemExit("models missing or not a list")
PY
    # Same rule as the scheduled refresh. When it says no, the existing catalogue
    # stays and the timers try again.
    if python3 "$STATE_DIR/free-models-gate.py" --max-hold-hours 5 \
        "$STATE_DIR/free_models.json" "$STAGE/free_models.json"; then
        # Publish regular files only, recording each one.
        publish_catalogue
    fi
fi
# The probe writes the state file directly. Claim it only when this bootstrap
# created it, so a pre-existing state file is never adopted for deletion.
state_existed=0
# -L as well as -e: a dangling symlink is still a path we must not replace.
if [[ -e "$STATE_DIR/free_models_junior.json" || -L "$STATE_DIR/free_models_junior.json" ]]; then state_existed=1; fi
if [[ $CATALOGUE_PUBLISHED -ne 1 ]]; then
    # No usable catalogue was published by THIS run (for example every publish
    # was skipped because a foreign file was in the way): leave the existing
    # state alone rather than probing a catalogue this install does not own.
    printf 'WARNING: no catalogue published by this run; skipping the bootstrap probe\n' >&2
    rm -rf "$STAGE"
    trap - EXIT
    stage_ready=0
else
    # Probe to a staging path first: a pre-existing state file must not be
    # replaced by a writer, and a failed sweep must not destroy it. Pin the
    # probe to the exact published bytes with --expect-sha256 (the digest we
    # published this run), as the scheduled refresh does -- never a rehash of
    # the destination, which a concurrent replacement could have changed.
    cat_hash="$cat_published_hash"
    PROBE_STATE="$STAGE/free_models_junior.json"
    probe_rc=0
    timeout 700 python3 "$STATE_DIR/free-models-probe.py" \
        --catalogue "$STATE_DIR/free_models.json" \
        --expect-sha256 "$cat_hash" \
        --state "$PROBE_STATE" --previous-state "$STATE_DIR/free_models_junior.json" || probe_rc=$?
    if [[ $probe_rc -ne 0 ]]; then
        # A stale or pre-existing catalogue is not fatal: keep what is there and
        # let the scheduled refresh sort it out.
        printf 'WARNING: bootstrap probe failed (exit %d); keeping existing state\n' "$probe_rc" >&2
        rm -f "$PROBE_STATE"
    elif [[ -f "$PROBE_STATE" ]]; then
        # Publish when the state file is absent, or on --update when it is an
        # owned artifact (anchored [files] row) so a crash between publish and
        # record is recoverable. A foreign file with no row is never overwritten.
        replace=0
        if [[ $state_existed -eq 1 ]]; then
            if [[ $DO_UPDATE -eq 1 ]] && awk -v p="$STATE_DIR/free_models_junior.json sha256:" 'index($0,p)==1{f=1} END{exit(f?0:1)}' "$MANIFEST" 2>/dev/null; then
                replace=1
            else
                replace=-1
            fi
        fi
        if [[ $replace -ge 0 ]]; then
            probe_hash="$(sha_of "$PROBE_STATE")"
            set +e
            publish_no_clobber "$PROBE_STATE" "$STATE_DIR/free_models_junior.json" "$replace"
            publish_rc=$?
            set -e
            if [[ $publish_rc -eq 0 ]]; then
                manifest_add "[files]" "$STATE_DIR/free_models_junior.json sha256:$probe_hash"
            elif [[ $publish_rc -eq 2 ]]; then
                die "cannot publish $STATE_DIR/free_models_junior.json: hard links are unavailable here" 1
            else
                printf 'WARNING: %s already exists; not overwriting\n' \
                    "$STATE_DIR/free_models_junior.json" >&2
                rm -f "$PROBE_STATE"
            fi
        else
            printf 'WARNING: %s already exists; not overwriting\n' "$STATE_DIR/free_models_junior.json" >&2
            rm -f "$PROBE_STATE"
        fi
    fi
    rm -rf "$STAGE"
    trap - EXIT
fi

# Step 11: Timers
timers_ok=1
# Also the only check of the unit files themselves: a unit systemd rejects would
# otherwise look like a missing user bus.
systemd-analyze --user verify "$UNIT_DIR"/free-models-{refresh,probe}.{service,timer} >&2 || timers_ok=0
systemctl --user daemon-reload || {
    timers_ok=0
    printf 'WARNING: systemctl --user daemon-reload failed\n' >&2
}
if ! systemctl --user enable --now free-models-refresh.timer free-models-probe.timer; then
    # A sandbox or a host without a reachable user bus lands here. The units are
    # written and the manifest is accurate, so finish, then exit 3.
    timers_ok=0
    printf 'WARNING: could not enable timers; run "systemctl --user enable --now free-models-refresh.timer free-models-probe.timer" later\n' >&2
fi

# Step 12: Complete + summary
manifest_add "[complete]" "1"
printf 'State dir: %s\n' "$STATE_DIR"
printf 'Repo: %s\n' "$REPO_ROOT"
printf 'Refresh interval: %s\n' "$INTERVAL_REFRESH"
printf 'Probe interval: %s\n' "$INTERVAL_PROBE"
systemctl --user list-timers 'free-models-*' || true
printf 'Uninstall with: ./install.sh --uninstall\n'
if [[ $timers_ok -ne 1 ]]; then
    printf 'ERROR: installed, but the timers are not running; nothing will refresh by itself\n' >&2
    exit 3
fi
