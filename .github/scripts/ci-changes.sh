#!/usr/bin/env bash
# Decide which CI suites a change needs. The `changes` job in .github/workflows/ci.yml runs it,
# and .github/scripts/test-ci-gate.sh tests it.
#
# It writes backend=true|false and ios=true|false to $GITHUB_OUTPUT. It compares the commit
# under test (HEAD_SHA) with the pull request's base (BASE_SHA) or the push's BEFORE_SHA. When
# it cannot compare (no base, a new branch, a force-push, an unknown event, a failed diff), it
# runs every suite. A broken detector must never skip a suite.
#
# The rules are the old path filters of backend.yml and ios.yml. The backend tests read
# .github/**, ios/.ruby-version, ios/.tool-versions, and deploy/** (test_toolchain_pins.py and
# test_worker_split_deploy.py), and ci.yml calls both suites, so .github/** runs both. Both
# suites check the API contract in contracts/** (test_api_contract.py and ScanmeKitChecks).
set -euo pipefail

out="${GITHUB_OUTPUT:-/dev/stdout}"
sha='^([0-9a-f]{40}|[0-9a-f]{64})$'

run_all() {
  echo "Run every suite: $1"
  printf 'backend=true\nios=true\n' >> "$out"
  exit 0
}

case "${EVENT_NAME:-}" in
  pull_request)
    base="${BASE_SHA:-}"
    ;;
  push)
    if [ "${FORCED:-}" != "false" ]; then run_all "force-push, or no forced flag (FORCED='${FORCED:-}')"; fi
    base="${BEFORE_SHA:-}"
    ;;
  *)
    run_all "event '${EVENT_NAME:-}' has no base to compare with"
    ;;
esac

if ! [[ "$base" =~ $sha ]]; then run_all "no base commit (got '$base')"; fi
if [[ "$base" =~ ^0+$ ]]; then run_all "new branch (the before commit is all zeros)"; fi
if ! [[ "${HEAD_SHA:-}" =~ $sha ]]; then run_all "no head commit (got '${HEAD_SHA:-}')"; fi

# --no-renames lists a moved file under its old and its new path, as the path filters did.
if ! files="$(git diff --no-renames --name-only "$base" "$HEAD_SHA" --)"; then
  run_all "git diff $base $HEAD_SHA failed"
fi

backend=false
ios=false
while IFS= read -r file; do
  case "$file" in
    .github/* | contracts/* | ios/.ruby-version | ios/.tool-versions) backend=true ios=true ;;
    ios/*) ios=true ;;
    server/* | docs/* | deploy/* | README.md) backend=true ;;
  esac
done <<< "$files"

echo "::group::Files changed between $base and $HEAD_SHA"
printf '%s\n' "$files"
echo "::endgroup::"
echo "backend=$backend ios=$ios"
printf 'backend=%s\nios=%s\n' "$backend" "$ios" >> "$out"
