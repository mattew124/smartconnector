#!/usr/bin/env bats
# Unit tests for deploy.sh. Every outside command is a stand-in that logs its arguments.

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/.." && pwd)"
    SCRIPT="$REPO/deploy.sh"
    WORK="$(mktemp -d)"
    export LOG="$WORK/calls.log"
    : > "$LOG"
    export SMART_STACK_DIR="$WORK/stack" SMART_HOST_DATA_DIR="$WORK/data" SMART_HOST_STATE_DIR="$WORK/state" SMART_HOST_SECRETS_DIR="$WORK/secrets"
    export SMART_DEPLOY_ENV=/dev/null
    export SMART_BIN_DIR="$WORK/bin" SMART_APP_UID=22201 HEALTH_TRIES=3 HEALTH_SLEEP=0
    mkdir -p "$SMART_STACK_DIR" "$SMART_HOST_SECRETS_DIR"
    echo "services: {smartsalary: {}}" > "$SMART_STACK_DIR/docker-compose.yml"
    printf 'SMART_PORTAL_USERNAME=x\n' > "$SMART_HOST_SECRETS_DIR/portal.env"
    printf 'tok\n' > "$SMART_HOST_SECRETS_DIR/connector-token"
    # docker stand-in: "inspect" answers the health status from $HEALTH (default healthy)
    export DOCKER="$WORK/docker"
    cat > "$DOCKER" <<'STUB'
#!/bin/bash
echo "docker $* image=${SMART_IMAGE:-}" >> "$LOG"
case "$1" in
    info) [ -z "${DOCKER_DOWN:-}" ] ;;
    compose) if [[ "$*" == *" ps -q "* ]]; then echo cid123; fi
             if [[ "$*" == *"config --images"* ]]; then echo "${COMPOSE_IMAGE:-ghcr.io/example/smartsalary@sha256:abc}"; fi
             exit 0 ;;
    inspect) echo "${HEALTH:-healthy}" ;;
    *) exit 0 ;;
esac
STUB
    chmod +x "$DOCKER"
    # sudo stand-in: logs, then runs the command without privilege (install -o/-g dropped)
    export SUDO="$WORK/sudo"
    cat > "$SUDO" <<'STUB'
#!/bin/bash
echo "sudo $*" >> "$LOG"
if [ "$1" = install ]; then
    shift; args=(); while [ $# -gt 0 ]; do case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac; done
    exec install "${args[@]}"
fi
exec "$@"
STUB
    chmod +x "$SUDO"
    # python3 stand-in for --dev
    export PYTHON="$WORK/python3"
    cat > "$PYTHON" <<'STUB'
#!/bin/bash
echo "python3 $*" >> "$LOG"
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
    mkdir -p "$3/bin"
    for tool in pip python playwright; do
        printf '#!/bin/bash\necho "%s $*" >> "$LOG"\n[ "$1" = "-c" ] && [ -n "${BROWSER_MISSING:-}" ] && exit 1\nexit 0\n' "$tool" > "$3/bin/$tool"
        chmod +x "$3/bin/$tool"
    done
fi
exit 0
STUB
    chmod +x "$PYTHON"
    export VENV_DIR="$WORK/venv"
}

teardown() {
    rm -rf "$WORK"
}

# --- container deploy (the default) ------------------------------------------------------------

@test "deploy pulls, makes the folders, starts the stack and waits for healthy" {
    run "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -q "docker compose -f $SMART_STACK_DIR/docker-compose.yml pull" "$LOG"
    grep -q "docker compose -f $SMART_STACK_DIR/docker-compose.yml up -d" "$LOG"
    grep -q "sudo install -d -m 700 -o 22201 -g 22201 $SMART_HOST_DATA_DIR" "$LOG"
    grep -q "sudo install -d -m 700 -o 22201 -g 22201 $SMART_HOST_STATE_DIR" "$LOG"
    [ -d "$SMART_HOST_DATA_DIR" ] && [ -d "$SMART_HOST_STATE_DIR" ]
    [[ "$output" == *"healthy"* ]]
}

@test "a local image (no registry) is not pulled" {
    COMPOSE_IMAGE=smartsalary:local run "$SCRIPT"
    [ "$status" -eq 0 ]
    ! grep -q " pull" "$LOG"
    [[ "$output" == *"local image"* ]]
    grep -q "up -d" "$LOG"
}

@test "--build builds the image from this checkout and starts that instead of pulling" {
    run "$SCRIPT" --build
    [ "$status" -eq 0 ]
    grep -q "docker build -t smartsalary:local $REPO" "$LOG"
    ! grep -q " pull" "$LOG"
    grep -q "up -d image=smartsalary:local" "$LOG"
}

@test "it stops before starting anything when a rendered secret is missing" {
    rm -f "$SMART_HOST_SECRETS_DIR/portal.env"
    run "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"portal.env"* ]]
    [[ "$output" == *"SMART_PORTAL_USERNAME"* ]]
    ! grep -q "up -d" "$LOG"
}

@test "it says so when Docker is not reachable" {
    DOCKER_DOWN=1 run "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"Docker"* ]]
}

@test "it fails when the stack has no compose file" {
    rm -f "$SMART_STACK_DIR/docker-compose.yml"
    run "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"docker-compose.yml"* ]]
}

@test "an unhealthy container fails the deploy and points at the logs" {
    HEALTH=unhealthy run "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"logs"* ]]
}

@test "it installs the smartsalary command, pointing at the stack" {
    run "$SCRIPT"
    [ "$status" -eq 0 ]
    [ -x "$SMART_BIN_DIR/smartsalary" ]
    grep -q "$SMART_STACK_DIR/docker-compose.yml" "$SMART_BIN_DIR/smartsalary"
    grep -q "python /app/smart.py" "$SMART_BIN_DIR/smartsalary"
}

# --- --dev: a virtual environment to work on the code -------------------------------------------

@test "--dev builds the venv, checks the browser and runs the tests, touching no container" {
    run "$SCRIPT" --dev
    [ "$status" -eq 0 ]
    grep -q "python3 -m venv $VENV_DIR" "$LOG"
    grep -q "pip install -q --upgrade pip" "$LOG"
    grep -q "pip install -q -r $REPO/requirements-dev.txt" "$LOG"
    grep -q "python -m pytest -q $REPO/tests" "$LOG"
    ! grep -q "playwright install" "$LOG"
    ! grep -q "^docker" "$LOG"
}

@test "--dev installs Chromium when it won't launch" {
    BROWSER_MISSING=1 run "$SCRIPT" --dev
    [ "$status" -eq 0 ]
    grep -q "playwright install chromium" "$LOG"
}

@test "--dev does not reinstall unchanged requirements" {
    "$SCRIPT" --dev --no-tests
    : > "$LOG"
    run "$SCRIPT" --dev --no-tests
    [ "$status" -eq 0 ]
    ! grep -q "pip install" "$LOG"
}

@test "--dev refuses an old python" {
    printf '#!/bin/bash\n[ "$1" = "-c" ] && exit 1\nexit 0\n' > "$PYTHON"
    run "$SCRIPT" --dev
    [ "$status" -ne 0 ]
    [[ "$output" == *"3.11"* ]]
}

@test "unknown option prints usage" {
    run "$SCRIPT" --bogus
    [ "$status" -ne 0 ]
    [[ "$output" == *"Usage:"* ]]
}

@test "signed-token keys are enough: the old shared token file is not needed" {
    rm -f "$SMART_HOST_SECRETS_DIR/connector-token"
    mkdir -p "$SMART_HOST_SECRETS_DIR/claims-keys"
    printf 'key\n' > "$SMART_HOST_SECRETS_DIR/claims-keys/live.pub"
    run "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -q "up -d" "$LOG"
}

@test "it stops when there is neither a caller's key nor a token" {
    rm -f "$SMART_HOST_SECRETS_DIR/connector-token"
    run "$SCRIPT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"claims-keys"* ]]
    ! grep -q "up -d" "$LOG"
}

@test "deploy.env beside the script supplies settings, and the environment still wins" {
    printf ': "${SMART_BIN_DIR:=/nonexistent}"\n: "${SMART_APP_UID:=1234}"\n' > "$WORK/deploy.env"
    unset SMART_APP_UID
    SMART_DEPLOY_ENV="$WORK/deploy.env" run "$SCRIPT"
    [ "$status" -eq 0 ]
    grep -q "sudo install -d -m 700 -o 1234 -g 1234 $SMART_HOST_DATA_DIR" "$LOG"
    [ -x "$SMART_BIN_DIR/smartsalary" ]
}
