#!/bin/bash
# Squash-merge a pull request into main: scripts/ship.sh <number>, from a clean checkout of its branch.
# Merges only when every check passed. Checks GitHub never started (the Actions billing limit) are run here
# instead, and must pass; a check that ran and failed, or is still running, is never merged over.
set -euo pipefail
pr=${1:-}
[[ $pr =~ ^[0-9]+$ ]] || { echo "usage: make ship PR=<number>" >&2; exit 2; }
# It also merges a main that has moved on into the branch and waits for the new checks.
# One merge at a time across checkouts, where the machine has a queue for it.
if [ -z "${SHIP_QUEUED:-}" ] && command -v ship-queue >/dev/null 2>&1; then
    exec ship-queue --dir "$(dirname "$0")" --pr "$pr" --update -- "$0" "$@"
fi
cd "$(dirname "$0")/.."
refuse() { echo "ship: $*: not merged" >&2; exit 1; }

read -r state head < <(gh pr view "$pr" --json state,headRefOid --jq '"\(.state) \(.headRefOid)"')
[[ $state == OPEN ]] || refuse "#$pr is $state"
[[ $(git rev-parse HEAD) == "$head" ]] || refuse "check out #$pr's latest commit first"
[[ -z $(git status --porcelain) ]] || refuse "the checkout has uncommitted changes"
git fetch -q origin main
git merge-base --is-ancestor origin/main HEAD || refuse "the branch is behind main: merge main into it first"

run_here() {
    echo "ship: GitHub didn't start the checks (billing): running them here"
    local trivy=ghcr.io/aquasecurity/trivy:0.76.2
    make check
    docker build -q -t smartsalary:ship .
    docker build -q --target slim -t smartsalary:ship-slim .
    docker run --rm -v "$PWD":/src:ro -w /src "$trivy" fs --scanners vuln,secret,misconfig \
        --severity HIGH,CRITICAL --ignore-unfixed --skip-dirs tests,.git,.venv,.claude --exit-code 1 --quiet .
    local image
    for image in smartsalary:ship smartsalary:ship-slim; do
        docker run --rm -v /var/run/docker.sock:/var/run/docker.sock "$trivy" image \
            --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 --quiet "$image"
    done
}

if ! checks=$(gh pr checks "$pr"); then
    grep -qP '\tpending\t' <<<"$checks" && refuse "checks are still running"
    failed=$(grep -P '\tfail\t' <<<"$checks") || refuse "couldn't read the checks"
    while IFS=$'\t' read -r name _ _ link _; do
        note=$(gh api "repos/{owner}/{repo}/check-runs/${link##*/}/annotations" --jq '.[].message')
        [[ $note == *"job was not started"* ]] || refuse "the $name check failed"
    done <<<"$failed"
    run_here
fi
gh pr merge "$pr" --squash --match-head-commit "$head"
