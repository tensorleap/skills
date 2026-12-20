#!/usr/bin/env bash
#
# Monitor-mode run for the Tensorleap integration loop.
#
# Runs leap_integration.py through the project's environment (poetry by default;
# pass --python to override) and surfaces
# the signals you care about: exit code, the readiness verdict, crash lines, and
# default-use warnings. Call this after EVERY meaningful edit (see SKILL.md run loop).
#
# Exit status (passed through from leap_integration.py):
#   0  ready to push: every mandatory part ran in the integration test, and
#      tl_check.py (run with an empty home folder, like the platform job)
#      found the dataset side valid and not downloading on every push
#   3  clean run, but the integration is NOT ready to push: a mandatory part
#      (e.g. the loss) is not in the integration test yet. Add the named one next.
#   4  every mandatory part ran, but tl_check.py did not pass: the dataset side
#      is invalid, or it downloads its data into the home folder, which the
#      platform job starts without. Fix that, then re-run.
#   anything else: the run failed; fix the earliest failure first.
# Older code-loader versions exit 0 in the "not ready" case and print
# "Some mandatory components have not yet been added ..."; this script reports
# that as not ready (exit 3) too.
#
# Usage:
#   scripts/run_integration.sh [--python <interpreter>] [repo_root] [entry_file]
#
#   repo_root   defaults to the current directory
#   entry_file  defaults to leap_integration.py
#
# The exit-status table only prints when the entry file is named exactly
# leap_integration.py, so keep that name.
#
# Interpreter selection:
#   - default: `poetry run python <entry_file>`
#   - override: --python <interpreter>, an absolute path or one relative to
#     repo_root, e.g. scripts/run_integration.sh --python .venv/bin/python
#     (the older TL_PY=<interpreter> environment variable still works)
#
set -uo pipefail

ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --python)
      [[ $# -ge 2 ]] || { echo "run_integration: --python needs an interpreter path" >&2; exit 2; }
      TL_PY="$2"
      shift 2
      ;;
    *)
      ARGS+=("$1")
      shift
      ;;
  esac
done

REPO_ROOT="${ARGS[0]:-.}"
ENTRY_FILE="${ARGS[1]:-leap_integration.py}"
HERE="$(cd "$(dirname "$0")" && pwd)"

cd "$REPO_ROOT" || { echo "run_integration: cannot cd to $REPO_ROOT" >&2; exit 2; }

if [[ ! -f "$ENTRY_FILE" ]]; then
  echo "run_integration: $ENTRY_FILE not found in $(pwd)" >&2
  exit 2
fi

if [[ "$(basename "$ENTRY_FILE")" != "leap_integration.py" ]]; then
  echo "run_integration: WARNING entry file is '$ENTRY_FILE', not 'leap_integration.py'." >&2
  echo "                 The exit-status table will NOT print for other names." >&2
fi

OUT="$(mktemp)"
CHECK="$(mktemp)"
trap 'rm -f "$OUT" "$CHECK"' EXIT

echo "=== running $ENTRY_FILE ==="
if [[ -n "${TL_PY:-}" ]]; then
  "$TL_PY" "$ENTRY_FILE" 2>&1 | tee "$OUT"
  CODE=${PIPESTATUS[0]}
else
  poetry run python "$ENTRY_FILE" 2>&1 | tee "$OUT"
  CODE=${PIPESTATUS[0]}
fi

echo
echo "=== signals ==="
echo "exit code: $CODE"

grep -nE "crashed at function|Script crashed|Traceback \(most recent call last\)" "$OUT" \
  && echo "-> fix the crashing function FIRST"
grep -nE "Warnings \(Default use|defaults to" "$OUT" \
  && echo "-> make the warned values explicit"
grep -nE "validation failed|code flow failed|not ready to push|Ready to push|Optional next|Recommended next interface to add|All mandatory parts have been|All parts have been" "$OUT"

# The next mandatory part: from code-loader's verdict line, or from the older
# "Recommended next interface to add is: X" line.
NEXT="$(sed -nE 's/.*not ready to push: `([^`]+)`.*/\1/p' "$OUT" | tail -n 1)"
if [[ -z "$NEXT" ]]; then
  NEXT="$(sed -nE 's/.*Some mandatory components have not yet been added.*Recommended next interface to add is: *([^ ]+).*/\1/p' "$OUT" | tail -n 1)"
fi
if [[ "$CODE" -eq 0 && -n "$NEXT" ]]; then
  CODE=3  # older code-loader: same verdict, but it still exited 0
fi

echo
if [[ "$CODE" -eq 3 ]]; then
  echo "RESULT: integration incomplete, NOT ready to push. Next: ${NEXT:-see the status table above}."
  echo "        Add it to the integration test, then re-run. Do not push yet."
elif [[ "$CODE" -ne 0 ]]; then
  echo "RESULT: run failed (exit $CODE). Address the earliest failure above, then re-run."
elif grep -qE "Ready to push|All mandatory parts have been|All parts have been" "$OUT"; then
  echo "=== data check: tl_check.py with an empty home folder, like the platform job ==="
  if [[ -n "${TL_PY:-}" ]]; then
    "$TL_PY" "$HERE/tl_check.py" "$(pwd)" "$ENTRY_FILE" >"$CHECK" 2>&1
  else
    poetry run python "$HERE/tl_check.py" "$(pwd)" "$ENTRY_FILE" >"$CHECK" 2>&1
  fi
  CHECK_CODE=$?
  WRITTEN="$(python3 - "$CHECK" <<'PY_EOF'
import json, sys
text = open(sys.argv[1], errors="replace").read()
found = None
for i, ch in enumerate(text):
    if ch == "{":
        try:
            found = json.JSONDecoder().raw_decode(text[i:])[0]
            break
        except ValueError:
            continue
found = found or {}
access = found.get("dataAccess") or {}
show = {k: found[k] for k in ("isValid", "generalError") if k in found}
show["dataAccess"] = {k: access[k] for k in ("stoppedEarly", "writtenMB", "written", "estimatedPerPushMB") if k in access}
print(json.dumps(show, indent=1), file=sys.stderr)
print(access.get("writtenMB") or 0)
PY_EOF
)"
  grep -E "STOPPED EARLY" "$CHECK"
  echo
  if [[ "$CHECK_CODE" -eq 0 ]]; then
    echo "RESULT: ready to push. Every mandatory part ran in the integration test, and the data check passed."
    if [[ "${WRITTEN:-0}" != "0" ]]; then
      echo "        The platform job will fetch ${WRITTEN} MB on every push (dataAccess above). Fine for a"
      echo "        small asset; otherwise put the data in the data volume and read it from data_root."
    fi
  elif [[ "$CHECK_CODE" -eq 3 ]]; then
    CODE=4
    echo "RESULT: NOT ready to push. The dataset side downloads its data into the home folder, which the"
    echo "        platform job starts without, so every push downloads it again (dataAccess above)."
    echo "        Put the data in the data volume, read it from data_root, then re-run. Do not push yet."
  else
    CODE=4
    echo "RESULT: NOT ready to push. The data check (tl_check.py) did not pass (exit $CHECK_CODE). Read its"
    echo "        output: run it alone with the same interpreter. Fix that, then re-run. Do not push yet."
  fi
else
  echo "RESULT: clean exit, but no readiness verdict was printed (it prints only when the"
  echo "        entry file is named leap_integration.py). Not confirmed ready to push."
fi

# Count this pass for the skill_run event the skill sends when it finishes.
python3 "$HERE/skill_run.py" tensorleap-integration-creation iteration >/dev/null 2>&1 || true

exit "$CODE"
