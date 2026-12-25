#!/usr/bin/env bash
# The `ci-ok` job in .github/workflows/ci.yml runs this; .github/scripts/test-ci-gate.sh tests it.
# It passes only when `changes` and `lint` succeeded, and each suite either succeeded after
# `changes` asked for it or was skipped after `changes` said it was not needed. Any other
# result, including failure, cancelled, or a missing decision, fails the gate.
set -uo pipefail

failed=0

expect() { # expect <job> <result> <wanted result>
  if [ "$2" = "$3" ]; then
    echo "ok: $1 is $2"
  else
    echo "::error::$1 is '$2', expected '$3'"
    failed=1
  fi
}

suite() { # suite <job> <changes decision> <result>
  case "$2" in
    true) expect "$1" "$3" success ;;
    false) expect "$1" "$3" skipped ;;
    *)
      echo "::error::changes gave no decision for $1 (got '$2'; $1 is '$3')"
      failed=1
      ;;
  esac
}

expect changes "${CHANGES_RESULT:-}" success
expect lint "${LINT_RESULT:-}" success
suite backend "${BACKEND_WANTED:-}" "${BACKEND_RESULT:-}"
suite ios "${IOS_WANTED:-}" "${IOS_RESULT:-}"

exit "$failed"
