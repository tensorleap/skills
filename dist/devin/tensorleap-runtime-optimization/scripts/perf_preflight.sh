#!/usr/bin/env bash
#
# Server-validation gate for the runtime-optimization skill.
#
# CHECK-ONLY. Answers one question: can this session push the optimized integration
# and run a validation Evaluate? It never installs, authenticates, or starts anything.
# The skill's local phases (floor, profiling, lossless fixes) do NOT need a server, so
# a non-zero exit here only disables the validation push; it does not stop the skill.
# One exception: on skill-folder installs (the ones that ship a VERSION file)
# step 0 may refresh the skill's OWN files — see self_update.sh.
#
# A remote server is fine: the validation push goes to whichever server the CLI is
# logged into (the user's own). A localhost URL is probed with `server info`.
#
# Usage:   scripts/perf_preflight.sh [integration-root]     (default: .)
# CLI:     default `leap`; override with TL_CLI (e.g. TL_CLI=leapdev)
#
# Exit codes:
#   0  ready — CLI present, authenticated, server reachable, leap.yaml found
#   2  validation push unavailable (no CLI, or no leap.yaml in the integration root):
#      continue with the local phases, and say in the report that the result was
#      not validated on a server
#   3  not authenticated — guide `leap auth login`, then re-run
#   6  the CLI points at localhost but no server answers — ask whether the server is
#      remote (reachable through a port-forward) or needs to be started
#  14  local server not ready to store an evaluation: its disk 85% full or more, or
#      Elasticsearch red — free disk space (or troubleshoot the server), then re-run;
#      unattended: skip the push and report the result as not server-validated
#
set -uo pipefail

TL_CLI="${TL_CLI:-leap}"
ROOT="${1:-.}"

pass(){ printf '  [PASS] %-22s %s\n' "$1" "$2"; }
fail(){ printf '  [FAIL] %-22s %s\n' "$1" "$2"; }
note(){ printf '         -> %s\n' "$1"; }

# 0. Skill self-update (see self_update.sh).
if [[ -z "${TL_SKILL_NO_UPDATE:-}" && -f "$(dirname "$0")/self_update.sh" ]]; then
  bash "$(dirname "$0")/self_update.sh"; rc=$?
  [[ $rc -eq 10 ]] && TL_SKILL_NO_UPDATE=1 exec "$0" "$@"
fi

# Skills level this skill needs from the server (see compat_check.sh). The installed skill
# carries the shared helper next to this script; a source checkout keeps it in skills/_shared.
HERE="$(dirname "$0")"
for c in "$HERE/compat_check.sh" "$HERE/../../_shared/scripts/compat_check.sh"; do
  if [[ -f "$c" ]]; then TL_CLI="$TL_CLI" bash "$c" 0; break; fi
done

echo "Tensorleap server-validation preflight"

# 1. leap.yaml — the push target ------------------------------------------------
if [[ ! -f "$ROOT/leap.yaml" ]]; then
  fail "leap.yaml" "not found in $ROOT"
  note "The validation push needs the integration's leap.yaml."
  echo; echo "VALIDATION PUSH UNAVAILABLE — continue locally; report the result as not server-validated."
  exit 2
fi
pass "leap.yaml" "$ROOT/leap.yaml"

# 2. CLI on PATH ---------------------------------------------------------------
if ! command -v "$TL_CLI" >/dev/null 2>&1; then
  fail "CLI present" "'$TL_CLI' not found on PATH"
  note "Install the Tensorleap CLI to enable the validation push."
  echo; echo "VALIDATION PUSH UNAVAILABLE — continue locally; report the result as not server-validated."
  exit 2
fi
pass "CLI present" "$(command -v "$TL_CLI")"

# 3. Auth + server endpoint ----------------------------------------------------
WHO="$("$TL_CLI" auth whoami 2>&1)"
URL="$(printf '%s\n' "$WHO" | sed -n 's/^API Url:[[:space:]]*//p' | head -1)"
EMAIL="$(printf '%s\n' "$WHO" | sed -n 's/^User email:[[:space:]]*//p' | head -1)"
if [[ -z "$URL" || -z "$EMAIL" ]]; then
  fail "Authenticated" "not logged in${URL:+ to $URL}"
  note "Log in: $TL_CLI auth login ${URL:-<url>} --non-interactive   (prints a sign-in link; then re-run this gate)"
  exit 3
fi
pass "Authenticated" "$EMAIL"

HOST="$(printf '%s' "$URL" | sed -e 's#^[a-zA-Z][a-zA-Z0-9+.-]*://##' -e 's#/.*$##' -e 's#:.*$##' | tr 'A-Z' 'a-z')"
case "$HOST" in
  localhost|127.0.0.1|::1|0.0.0.0)
    INFO="$("$TL_CLI" server info 2>&1)"
    if printf '%s\n' "$INFO" | grep -qiE "no installation information|not running|cluster not found"; then
      fail "Server online" "no local server answered at $URL"
      echo
      echo "NO LOCAL SERVER — ask whether the server is remote (a port-forward can use any"
      echo "local port) or must be started ($TL_CLI server run). Re-run this gate after."
      exit 6
    fi
    pass "Server" "local ($URL)"
    LOCAL=1
    ;;
  *)
    pass "Server" "remote ($URL)"
    LOCAL=0
    ;;
esac

# 4. Local server only: host disk and Elasticsearch -----------------------------
# Elasticsearch stops writing new indices when its disk is 90% full: the push still succeeds,
# and the evaluation then hangs in Data Loader Preparation with no error. A remote server's
# disk is not this machine's, so these checks are skipped there. TL_SKIP_LOCAL_CHECKS=1 skips them too.
skip(){ printf '  [SKIP] %-22s %s\n' "$1" "$2"; }
# kubectl through the CLI, bounded: --request-timeout covers the API call, timeout/gtimeout (or,
# without either, a background watchdog) the rest.
TO="$(command -v timeout || command -v gtimeout || true)"
bounded(){
  if [[ -n "$TO" ]]; then "$TO" 30 "$@"; return; fi
  "$@" & local pid=$!
  ( sleep 30; kill "$pid" 2>/dev/null ) >/dev/null 2>&1 & local dog=$!
  wait "$pid"; local rc=$?
  kill "$dog" 2>/dev/null; wait "$dog" 2>/dev/null
  return "$rc"
}
kc(){ bounded "$TL_CLI" server tools kubectl --request-timeout=20s "$@"; }
if [[ "$LOCAL" == 1 && "${TL_SKIP_LOCAL_CHECKS:-0}" == 1 ]]; then
  skip "Host disk" "TL_SKIP_LOCAL_CHECKS=1"
  skip "Elasticsearch" "TL_SKIP_LOCAL_CHECKS=1"
elif [[ "$LOCAL" == 1 ]]; then
  # The server's data dir, found the way leap finds it: the first of $TL_DATA_DIR, the installer's
  # profile.d line and this user's leap config that holds an install (manifests/params.yaml).
  DATA_DIR=""
  for d in "${TL_DATA_DIR:-}" \
    "$(sed -n 's/^export TL_DATA_DIR=//p' "${_TL_PROFILE_D:-/etc/profile.d/tensorleap.sh}" 2>/dev/null | head -1 | sed 's/[[:space:]#].*//' | tr -d "\"'")" \
    "$(sed -n 's/^data_dir:[[:space:]]*//p' "$HOME/.config/tensorleap/config.yaml" 2>/dev/null | head -1)"; do
    if [[ -n "$d" && -f "$d/manifests/params.yaml" ]]; then DATA_DIR="$d"; break; fi
  done
  # _TL_PROFILE_D and _TL_DEFAULT_DATA_DIR: overrides for the tests only
  DATA_DIR="${DATA_DIR:-${_TL_DEFAULT_DATA_DIR:-/var/lib/tensorleap/standalone}}"
  # The disk Elasticsearch writes to, asked of its pod; the host's data dir when kubectl can't answer.
  DISK_WHERE="Elasticsearch data volume"
  DISK_PCT="$(kc -n tensorleap exec tl-elasticsearch-es-master-0 -- df -P /usr/share/elasticsearch/data 2>/dev/null \
              | awk 'NR==2 {gsub("%","",$5); print $5}')"
  if [[ ! "$DISK_PCT" =~ ^[0-9]+$ && -d "$DATA_DIR" ]]; then
    DISK_WHERE="$DATA_DIR"
    DISK_PCT="$(df -P "$DATA_DIR" 2>/dev/null | awk 'NR==2 {gsub("%","",$5); print $5}')"
  fi
  if [[ ! "$DISK_PCT" =~ ^[0-9]+$ ]]; then
    skip "Host disk" "usage of $DISK_WHERE not readable here"
  elif [[ "$DISK_PCT" -ge 85 ]]; then
    fail "Host disk" "${DISK_PCT}% used on $DISK_WHERE (Elasticsearch stops writing at 90%)"
    note "Free disk space (docker system prune, old datasets) to below 85%, then re-run this gate."
    echo; echo "STOP — free disk space before the validation push."
    exit 14
  else
    pass "Host disk" "${DISK_PCT}% used on $DISK_WHERE"
  fi
  ES="$(kc -n tensorleap get elasticsearch -o 'jsonpath={.items[0].status.health}' 2>/dev/null)"
  case "$ES" in
    green|yellow) pass "Elasticsearch" "$ES" ;;
    red)
      fail "Elasticsearch" "red: new data can't be written"
      note "Often a full disk. Free space, wait for yellow or green, then re-run this gate;"
      note "if it stays red, it is a server problem: use the tensorleap-troubleshoot skill."
      echo; echo "STOP — the server can't store an evaluation now."
      exit 14
      ;;
    *) skip "Elasticsearch" "health not readable here (kubectl failed or timed out)" ;;
  esac
fi

echo
echo "READY — the optimized integration can be pushed and validated on $URL."
exit 0
