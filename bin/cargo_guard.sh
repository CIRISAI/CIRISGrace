#!/usr/bin/env bash
# Drop-in for the legacy cargo_guard.sh: the same call shape, run through
# `grace sched` (CIRISGrace) instead of a slot flock.
#
#   cargo_guard.sh cargo test --features sqlite ...
#
# Owner: $GRACE_SCHED_OWNER, else the checkout's directory name. Peak:
# $GRACE_SCHED_PEAK_GB if set, else what this kind of job reached before
# (a first job keeps the legacy 11 GB cap). Kind: $GRACE_SCHED_KIND, else the
# directory plus the real command's first three words. Priority: $GRACE_SCHED_PRIORITY (critical|normal|low).
# Old knobs: CARGO_GUARD_MAX_GB becomes the cap, CARGO_GUARD_WAIT_SECS the wait.
set -uo pipefail
[ $# -ge 1 ] || { echo "usage: $0 <cargo|maturin|...> args..." >&2; exit 77; }
here="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# The job's kind keys its learned peak, so it names the real command: leading
# wrappers (nice -n 19, ionice -c3, env A=b, timeout 600, ...) are skipped.
# Every session called `cargo_guard.sh nice -n 19 ionice -c3 cargo ...`, which
# keyed all their history as "nice -n 19" (edge, 2026-11-19).
# A wrapper option that takes its value as the next word (`timeout -s TERM
# 300`, `env -u VAR`) consumes that word too, or the value would be taken
# for the command (Codex on #4).
real=("$@")
wrapper=""
while [ ${#real[@]} -gt 1 ]; do
  case "$wrapper:${real[0]}" in
    nice:-n|nice:--adjustment|ionice:-[cnpPu]|ionice:--class|ionice:--classdata|timeout:-[sk]|\
    timeout:--signal|timeout:--kill-after|stdbuf:-[ioe]|env:-[uCS]|env:--unset|env:--chdir|\
    env:--split-string|taskset:-c|taskset:--cpu-list)
      [ ${#real[@]} -gt 2 ] || break
      real=("${real[@]:2}") ;;
    *:nice|*:ionice|*:env|*:timeout|*:stdbuf|*:chrt|*:taskset|*:setsid)
      wrapper="${real[0]}"; real=("${real[@]:1}") ;;
    *:-*|*:[0-9]*|*:*=*) real=("${real[@]:1}") ;;
    *) break ;;
  esac
done
# A cargo SUBCOMMAND as the command means `cargo` was left out: `test` would
# run the shell builtin and exit 2 in 0 s, a wasted queue turn (server,
# 2026-12-01). Refuse by name instead.
case "${real[0]}" in
  test|build|check|clippy|run|bench|doc|fmt|nextest|install|metadata|tree|update)
    echo "cargo_guard.sh: '${real[0]}' is a cargo subcommand; put \`cargo\` first: cargo_guard.sh cargo ${real[*]}" >&2
    exit 64 ;;
esac

# The shared compile cache. Every session compiled the same persist/edge/
# kernel/verify revs from scratch after every pin move (2026-12 62/47 wave);
# sccache shares those builds across sessions and target dirs. Opt out with
# GRACE_NO_SCCACHE=1; an explicit RUSTC_WRAPPER is kept. Incremental builds
# (CARGO_INCREMENTAL=1) are not cached by sccache but still build.
case "${real[0]##*/}" in
  cargo|maturin|cross|cargo-*)
    if [ -z "${RUSTC_WRAPPER:-}" ] && [ -z "${GRACE_NO_SCCACHE:-}" ] && command -v sccache >/dev/null 2>&1; then
      export RUSTC_WRAPPER=sccache
      export SCCACHE_DIR="${SCCACHE_DIR:-$HOME/.cache/sccache}"
      export SCCACHE_CACHE_SIZE="${SCCACHE_CACHE_SIZE:-40G}"
    fi
    # Disk: when the box runs low, drop this job's target dir's build units
    # that newer builds of the same crate replaced (each pin move leaves a full
    # old generation; the 0.6 server target held ~64 GB of them). Skips any
    # profile another cargo is building in. GRACE_NO_PRUNE=1 opts out.
    tgt="${CARGO_TARGET_DIR:-$PWD/target}"
    if [ -z "${GRACE_NO_PRUNE:-}" ] && [ -f "$tgt/CACHEDIR.TAG" ]; then
      free_gb=$(df -BG --output=avail "$tgt" 2>/dev/null | tail -1 | tr -dc 0-9)
      if [ -n "$free_gb" ] && [ "$free_gb" -lt "${GRACE_PRUNE_BELOW_GB:-80}" ]; then
        PYTHONPATH="$here/..${PYTHONPATH:+:$PYTHONPATH}" python3 -m grace.sched.prune "$tgt" \
          --days 3 --keep 3 --idle-hours 2 >&2 || true
      fi
    fi ;;
esac

kind="${GRACE_SCHED_KIND:-$(basename "$PWD"): ${real[0]##*/} ${real[1]:-} ${real[2]:-}}"
args=(run --owner "${GRACE_SCHED_OWNER:-$(basename "$PWD")}" --priority "${GRACE_SCHED_PRIORITY:-normal}"
      --kind "$kind")
[ -n "${GRACE_SCHED_PEAK_GB:-}" ] && args+=(--peak "$GRACE_SCHED_PEAK_GB")
[ -n "${CARGO_GUARD_MAX_GB:-}" ] && args+=(--cap "$CARGO_GUARD_MAX_GB")
[ -n "${CARGO_GUARD_WAIT_SECS:-}" ] && args+=(--wait "$CARGO_GUARD_WAIT_SECS")
PYTHONPATH="$here/..${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m grace.sched "${args[@]}" -- "$@"
