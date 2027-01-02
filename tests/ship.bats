#!/usr/bin/env bats
# scripts/ship.sh: merge a pull request only when its checks passed, or never started for billing and the same
# checks pass here. gh, make, docker and git are stand-ins.

setup() {
    export SHIP_QUEUED=1   # a ship-queue installed on this machine stays out of the other tests
    ROOT="$BATS_TEST_DIRNAME/.."
    BIN="$BATS_TEST_TMPDIR/bin"; mkdir -p "$BIN"
    export LOG="$BATS_TEST_TMPDIR/log"; : > "$LOG"
    export CHECKS='test	pass	1s	https://x/runs/1/job/11' STATE=OPEN HEAD_SHA=abc LOCAL_SHA=abc DIRTY='' BEHIND=0
    export ANNOTATION='' MAKE_EXIT=0
    cat > "$BIN/gh" <<'S'
#!/bin/bash
echo "gh $*" >> "$LOG"
case "$1 $2" in
  "pr view") printf '%s %s\n' "$STATE" "$HEAD_SHA" ;;
  "pr checks") printf '%s\n' "$CHECKS"; [[ "$CHECKS" == *fail* || "$CHECKS" == *pending* ]] && exit 1; exit 0 ;;
  "api "*) echo "$ANNOTATION" ;;
esac
S
    cat > "$BIN/git" <<'S'
#!/bin/bash
case "$*" in
  "rev-parse HEAD") echo "$LOCAL_SHA" ;;
  "status --porcelain") printf '%s' "$DIRTY" ;;
  merge-base*) exit "$BEHIND" ;;
esac
S
    printf '#!/bin/bash\necho "make $*" >> "$LOG"; exit "$MAKE_EXIT"\n' > "$BIN/make"
    printf '#!/bin/bash\necho "docker $*" >> "$LOG"\n' > "$BIN/docker"
    chmod +x "$BIN"/*
    PATH="$BIN:$PATH"
}

merged() { grep -q "gh pr merge 7 --squash --match-head-commit abc" "$LOG"; }

@test "green checks merge, without running anything here" {
    run "$ROOT/scripts/ship.sh" 7
    [ "$status" -eq 0 ]; merged; ! grep -q "^make" "$LOG"
}

@test "checks that never started for billing: merged after the same checks pass here" {
    CHECKS='test	fail	7s	https://x/runs/1/job/11' ANNOTATION='The job was not started because recent account payments have failed'
    run "$ROOT/scripts/ship.sh" 7
    [ "$status" -eq 0 ]; merged; grep -q "^make check" "$LOG"; grep -q "^docker build" "$LOG"; grep -q "trivy" "$LOG"
}

@test "billing, but the checks fail here: not merged" {
    CHECKS='test	fail	7s	https://x/runs/1/job/11' ANNOTATION='The job was not started because' MAKE_EXIT=1
    run "$ROOT/scripts/ship.sh" 7
    [ "$status" -ne 0 ]; ! merged
}

@test "a check that ran and failed: not merged" {
    CHECKS='test	fail	9m	https://x/runs/1/job/11' ANNOTATION='Process completed with exit code 1.'
    run "$ROOT/scripts/ship.sh" 7
    [ "$status" -ne 0 ]; ! merged; ! grep -q "^make" "$LOG"
}

@test "a check still running: not merged" {
    CHECKS='test	pending	0	https://x/runs/1/job/11'
    run "$ROOT/scripts/ship.sh" 7
    [ "$status" -ne 0 ]; ! merged
}

@test "refuses when this checkout isn't what the pull request holds, or is behind main" {
    for change in "LOCAL_SHA=zzz" "DIRTY=_M_x" "BEHIND=1" "STATE=MERGED"; do
        : > "$LOG"
        run env "$change" "$ROOT/scripts/ship.sh" 7
        [ "$status" -ne 0 ]; ! merged
    done
}

@test "needs a pull request number" {
    run "$ROOT/scripts/ship.sh"
    [ "$status" -ne 0 ]; [[ "$output" == *"PR="* ]]
}

@test "takes its turn in the machine's ship queue when there is one, bringing the branch up to date" {
    printf '#!/bin/bash\necho "ship-queue $*"\n' > "$BIN/ship-queue"; chmod +x "$BIN/ship-queue"
    unset SHIP_QUEUED
    run "$ROOT/scripts/ship.sh" 7
    [ "$status" -eq 0 ]
    [[ "$output" == "ship-queue --dir $ROOT/scripts --pr 7 --update -- $ROOT/scripts/ship.sh 7" ]]
    ! merged
}
