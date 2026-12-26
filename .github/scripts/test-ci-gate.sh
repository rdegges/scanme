#!/usr/bin/env bash
# Tests for the CI gate scripts: ci-changes.sh (which suites run) and ci-ok.sh (the required
# check). The `lint` job in .github/workflows/ci.yml runs it; it needs only bash and git.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
failures=0

git_() { git -C "$work/repo" -c user.name=test -c user.email=test@example.invalid "$@"; }

git init -q "$work/repo"
mkdir -p "$work/repo/server"
echo base > "$work/repo/server/app.py"
git_ add -A
git_ commit -q -m base
BASE="$(git_ rev-parse HEAD)"

# commit_on_base <path>...: commit a change to each path on top of BASE; print the new commit.
commit_on_base() {
  git_ checkout -q --detach "$BASE"
  for path in "$@"; do
    mkdir -p "$work/repo/$(dirname "$path")"
    echo "$RANDOM" >> "$work/repo/$path"
  done
  git_ add -A
  git_ commit -q -m change
  git_ rev-parse HEAD
}

# changes <want backend> <want ios> <case> [VAR=value...]: run ci-changes.sh with the variables.
changes() {
  local want="backend=$1 ios=$2" name="$3" got
  shift 3
  : > "$work/out"
  if ! (cd "$work/repo" && env -i PATH="$PATH" GITHUB_OUTPUT="$work/out" "$@" \
    bash "$here/ci-changes.sh" > "$work/log" 2>&1); then
    echo "FAIL changes: $name: the script exited non-zero"; sed 's/^/  /' "$work/log"
    failures=$((failures + 1)); return
  fi
  got="$(paste -sd' ' - < "$work/out")"
  if [ "$got" = "$want" ]; then
    echo "ok   changes: $name: $got"
  else
    echo "FAIL changes: $name: got '$got', want '$want'"
    sed 's/^/  /' "$work/log"; failures=$((failures + 1))
  fi
}

pr() { # pr <want backend> <want ios> <path>...: a pull request that changes the paths.
  local backend="$1" ios="$2" head
  shift 2
  head="$(commit_on_base "$@")"
  changes "$backend" "$ios" "pull request changes $*" EVENT_NAME=pull_request BASE_SHA="$BASE" HEAD_SHA="$head"
}

pr true false docs/testing.md
pr true false README.md
pr true false server/app/main.py
pr true false deploy/compose.yaml
pr true false deploy/scripts/upgrade-postgres.sh
pr false true ios/App/Scanme.swift
pr false true ios/README.md
pr true true ios/.ruby-version
pr true true ios/.tool-versions
pr true true .github/dependabot.yml
pr true true .github/workflows/ci.yml
pr true true contracts/api/me.json
pr false false LICENSE
pr false false misc/README.md
pr true true docs/api.md ios/Gemfile

# A move out of server/ still runs the backend, as the old path filter did.
git_ checkout -q --detach "$BASE"
mkdir -p "$work/repo/misc"
git_ mv server/app.py misc/app.py
git_ commit -q -m move
moved="$(git_ rev-parse HEAD)"
changes true false "pull request moves server/app.py to misc/" EVENT_NAME=pull_request BASE_SHA="$BASE" HEAD_SHA="$moved"

docs="$(commit_on_base docs/testing.md)"
zero=0000000000000000000000000000000000000000
missing=1234567890abcdef1234567890abcdef12345678
changes true false "push to main changes docs/" EVENT_NAME=push FORCED=false BEFORE_SHA="$BASE" HEAD_SHA="$docs"
changes true true "push creates a branch (all-zero before)" EVENT_NAME=push FORCED=false BEFORE_SHA="$zero" HEAD_SHA="$docs"
changes true true "force-push" EVENT_NAME=push FORCED=true BEFORE_SHA="$BASE" HEAD_SHA="$docs"
changes true true "push without a forced flag" EVENT_NAME=push BEFORE_SHA="$BASE" HEAD_SHA="$docs"
changes true true "push whose before commit is not in the clone" EVENT_NAME=push FORCED=false BEFORE_SHA="$missing" HEAD_SHA="$docs"
changes true true "pull request without a base" EVENT_NAME=pull_request HEAD_SHA="$docs"
changes true true "pull request with a malformed base" EVENT_NAME=pull_request BASE_SHA="main" HEAD_SHA="$docs"
changes true true "pull request without a head" EVENT_NAME=pull_request BASE_SHA="$BASE"
changes true true "workflow_dispatch" EVENT_NAME=workflow_dispatch HEAD_SHA="$docs"
changes true true "no event" HEAD_SHA="$docs"

# gate <want exit> <case> [VAR=value...]: run ci-ok.sh with the job results.
gate() {
  local want="$1" name="$2" got=0
  shift 2
  env -i PATH="$PATH" "$@" bash "$here/ci-ok.sh" > "$work/log" 2>&1 || got=$?
  if [ "$got" = "$want" ]; then
    echo "ok   ci-ok: $name: exit $got"
  else
    echo "FAIL ci-ok: $name: exit $got, want $want"; sed 's/^/  /' "$work/log"
    failures=$((failures + 1))
  fi
}

ok=(CHANGES_RESULT=success LINT_RESULT=success)
gate 0 "both suites ran and passed" "${ok[@]}" \
  BACKEND_WANTED=true BACKEND_RESULT=success IOS_WANTED=true IOS_RESULT=success
gate 0 "docs-only: backend passed, ios skipped by changes" "${ok[@]}" \
  BACKEND_WANTED=true BACKEND_RESULT=success IOS_WANTED=false IOS_RESULT=skipped
gate 0 "nothing to run" "${ok[@]}" \
  BACKEND_WANTED=false BACKEND_RESULT=skipped IOS_WANTED=false IOS_RESULT=skipped
gate 1 "backend failed" "${ok[@]}" \
  BACKEND_WANTED=true BACKEND_RESULT=failure IOS_WANTED=false IOS_RESULT=skipped
gate 1 "ios failed" "${ok[@]}" \
  BACKEND_WANTED=true BACKEND_RESULT=success IOS_WANTED=true IOS_RESULT=failure
gate 1 "ios cancelled" "${ok[@]}" \
  BACKEND_WANTED=true BACKEND_RESULT=success IOS_WANTED=true IOS_RESULT=cancelled
gate 1 "lint failed" CHANGES_RESULT=success LINT_RESULT=failure \
  BACKEND_WANTED=true BACKEND_RESULT=success IOS_WANTED=true IOS_RESULT=success
gate 1 "lint cancelled" CHANGES_RESULT=success LINT_RESULT=cancelled \
  BACKEND_WANTED=false BACKEND_RESULT=skipped IOS_WANTED=false IOS_RESULT=skipped
gate 1 "changes failed, so both suites were skipped" CHANGES_RESULT=failure LINT_RESULT=success \
  BACKEND_RESULT=skipped IOS_RESULT=skipped
gate 1 "changes cancelled" CHANGES_RESULT=cancelled LINT_RESULT=success \
  BACKEND_RESULT=skipped IOS_RESULT=skipped
gate 1 "changes passed but gave no decision" "${ok[@]}" \
  BACKEND_WANTED= BACKEND_RESULT=skipped IOS_WANTED=false IOS_RESULT=skipped
gate 1 "changes asked for ios, but ios was skipped" "${ok[@]}" \
  BACKEND_WANTED=false BACKEND_RESULT=skipped IOS_WANTED=true IOS_RESULT=skipped
gate 1 "no results at all"

if [ "$failures" -ne 0 ]; then
  echo "$failures CI gate test(s) failed"
  exit 1
fi
echo "All CI gate tests passed"
