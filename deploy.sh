#!/bin/bash
# =============================================================================
# deploy.sh — deploy (or update) smartsalary. Idempotent: run it after every git pull.
#
#   deploy.sh [--build]                  the container (default)
#   deploy.sh --dev [--no-browser] [--no-tests]   a local venv, to work on the code
#
# Container deploy:
#   1. checks Docker and the stack's compose file ($SMART_STACK_DIR/docker-compose.yml)
#   2. pulls the image the compose file pins (--build: builds smartsalary:local from
#      this checkout and starts that instead, for testing a change before CI)
#   3. makes the data folder (persistent) and the state folder (tmpfs: the session)
#      for the container's uid, 0700
#   4. checks the Vault-secrets exist (portal.env, and a caller's public key
#      in claims-keys/ or the old connector-token) and stops if not, saying how
#   5. starts the stack and waits until the container reports healthy
#   6. installs `smartsalary` in ~/.local/bin: runs smart.py inside the container
#
# Settings: the variables below, from the environment or from deploy.env beside this script
# (not committed; write each as : "${SMART_STACK_DIR:=/path}" so the environment still wins).
#
# It never signs in, never contacts Smart, and never reads or prints a secret
# (it only checks the files are there and not empty).
# =============================================================================

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SMART_DEPLOY_ENV="${SMART_DEPLOY_ENV:-$REPO/deploy.env}"
# shellcheck source=/dev/null
if [ -f "$SMART_DEPLOY_ENV" ]; then . "$SMART_DEPLOY_ENV"; fi
SMART_STACK_DIR="${SMART_STACK_DIR:-$REPO}"
SMART_BASE_DIR="${SMART_BASE_DIR:-$HOME/.local/share/smartsalary-container}"
SMART_HOST_DATA_DIR="${SMART_HOST_DATA_DIR:-$SMART_BASE_DIR/data}"
SMART_HOST_STATE_DIR="${SMART_HOST_STATE_DIR:-$SMART_BASE_DIR/state}"
SMART_HOST_SECRETS_DIR="${SMART_HOST_SECRETS_DIR:-$SMART_BASE_DIR/secrets}"
SMART_APP_UID="${SMART_APP_UID:-22201}"
SMART_BIN_DIR="${SMART_BIN_DIR:-$HOME/.local/bin}"
DOCKER="${DOCKER:-docker}"
SUDO="${SUDO:-sudo}"
PYTHON="${PYTHON:-python3}"
VENV_DIR="${VENV_DIR:-$REPO/.venv}"
HEALTH_TRIES="${HEALTH_TRIES:-45}"
HEALTH_SLEEP="${HEALTH_SLEEP:-2}"
LOCAL_IMAGE="smartsalary:local"
export SMART_APP_UID SMART_HOST_DATA_DIR SMART_HOST_STATE_DIR SMART_HOST_SECRETS_DIR   # read by docker-compose.yml

MODE=container; BUILD=0; BROWSER=1; TESTS=1
for arg in "$@"; do
    case "$arg" in
        --build)      BUILD=1 ;;
        --dev)        MODE=dev ;;
        --no-browser) BROWSER=0 ;;
        --no-tests)   TESTS=0 ;;
        *) echo "Usage: deploy.sh [--build] | deploy.sh --dev [--no-browser] [--no-tests]" >&2; exit 1 ;;
    esac
done

info()  { echo "[INFO] $*"; }
ok()    { echo "[OK] $*"; }
error() { echo "[ERROR] $*" >&2; exit 1; }

deploy_dev() {
    "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
        || error "Python 3.11 or later is needed (found: $("$PYTHON" --version 2>&1 || echo none))."
    if [ ! -x "$VENV_DIR/bin/python" ]; then
        "$PYTHON" -m venv "$VENV_DIR"
        ok "Made $VENV_DIR."
    fi
    local want have
    want="$(cat "$REPO/requirements.txt" "$REPO/requirements-dev.txt" | sha256sum | cut -d' ' -f1)"
    have="$(cat "$VENV_DIR/.requirements.sha256" 2>/dev/null || true)"
    if [ "$want" != "$have" ]; then
        "$VENV_DIR/bin/pip" install -q --upgrade pip
        "$VENV_DIR/bin/pip" install -q -r "$REPO/requirements-dev.txt"
        echo "$want" > "$VENV_DIR/.requirements.sha256"
        ok "Upgraded pip and installed requirements-dev.txt (the app's packages plus the test and lint tools)."
    else
        info "Packages up to date."
    fi
    if [ "$BROWSER" -eq 1 ]; then
        if "$VENV_DIR/bin/python" -c 'from playwright.sync_api import sync_playwright as s
p = s().start(); p.chromium.launch().close(); p.stop()' >/dev/null 2>&1; then
            info "Chromium launches."
        else
            "$VENV_DIR/bin/playwright" install chromium
            ok "Installed Playwright's Chromium."
        fi
    fi
    if [ "$TESTS" -eq 1 ]; then
        "$VENV_DIR/bin/python" -m pytest -q "$REPO/tests"
    fi
}

deploy_container() {
    local compose="$SMART_STACK_DIR/docker-compose.yml" cid health i
    "$DOCKER" info >/dev/null 2>&1 || error "Docker is not reachable (is it running, and are you in the docker group?)."
    [ -f "$compose" ] || error "No $compose: set SMART_STACK_DIR to the folder with your docker-compose.yml."

    # 2. the image
    if [ "$BUILD" -eq 1 ]; then
        "$DOCKER" build -t "$LOCAL_IMAGE" "$REPO"
        export SMART_IMAGE="$LOCAL_IMAGE"
        ok "Built $LOCAL_IMAGE from this checkout (the next plain deploy goes back to the pinned image)."
    else
        local image
        image="$("$DOCKER" compose -f "$compose" config --images | head -1)"
        if [[ "$image" == */* ]]; then
            "$DOCKER" compose -f "$compose" pull
        else
            info "The stack runs a local image ($image): nothing to pull (rebuild with --build)."
        fi
    fi

    # 3. folders for the container's uid
    "$SUDO" install -d -m 700 -o "$SMART_APP_UID" -g "$SMART_APP_UID" "$SMART_HOST_DATA_DIR"
    "$SUDO" install -d -m 700 -o "$SMART_APP_UID" -g "$SMART_APP_UID" "$SMART_HOST_STATE_DIR"

    # 4. secrets (group-readable by the container only, so checked through sudo)
    "$SUDO" test -s "$SMART_HOST_SECRETS_DIR/portal.env" || error "$SMART_HOST_SECRETS_DIR/portal.env is missing or empty: it needs SMART_PORTAL_USERNAME and SMART_PORTAL_PASSWORD, readable by uid $SMART_APP_UID (README, Running the connector)."
    # A caller is let in by its public key; the shared token is the old way, still accepted while it exists.
    if ! "$SUDO" find "$SMART_HOST_SECRETS_DIR/claims-keys" -name '*.pub' -size +0 2>/dev/null | grep -q . \
            && ! "$SUDO" test -s "$SMART_HOST_SECRETS_DIR/connector-token"; then
        error "No caller's public key in $SMART_HOST_SECRETS_DIR/claims-keys/ (and no connector-token): put the caller's <name>.pub there (README, Signed-token authorisation)."
    fi

    # 5. start, then wait for healthy
    "$DOCKER" compose -f "$compose" up -d
    cid="$("$DOCKER" compose -f "$compose" ps -q smartsalary)"
    for ((i = 0; i < HEALTH_TRIES; i++)); do
        health="$("$DOCKER" inspect -f '{{.State.Health.Status}}' "$cid" 2>/dev/null || echo unknown)"
        [ "$health" = healthy ] && break
        [ "$health" = unhealthy ] && break
        sleep "$HEALTH_SLEEP"
    done
    [ "$health" = healthy ] || error "The container is $health: see docker compose -f $compose logs smartsalary"
    ok "smartsalary is healthy."
    # which build is running: the digest (pin or channel) and the commit it came from
    image_id="$("$DOCKER" inspect -f '{{.Image}}' "$cid")"
    info "Image: $("$DOCKER" inspect -f '{{index .RepoDigests 0}}' "$image_id" 2>/dev/null || echo "$image_id (local, no digest)")"
    info "Revision: $("$DOCKER" inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$cid" | sed -n 's/^SMART_REVISION=//p')"

    # 6. the command
    mkdir -p "$SMART_BIN_DIR"
    cat > "$SMART_BIN_DIR/smartsalary.tmp" <<CMD
#!/bin/bash
# smartsalary — runs smart.py inside the container (installed by $REPO/deploy.sh).
# Files for --receipt/--notice must be inside the container: put them in $SMART_HOST_DATA_DIR/inbox
# and give /data/inbox/<name>.
if [ -t 0 ] && [ -t 1 ]; then tty=(); else tty=(-T); fi
exec docker compose -f $compose exec "\${tty[@]}" smartsalary python /app/smart.py "\$@"
CMD
    chmod 755 "$SMART_BIN_DIR/smartsalary.tmp"
    mv -f "$SMART_BIN_DIR/smartsalary.tmp" "$SMART_BIN_DIR/smartsalary"
    ok "Installed $SMART_BIN_DIR/smartsalary (e.g. smartsalary check, smartsalary signin)."
}

if [ "$MODE" = dev ]; then
    deploy_dev
else
    deploy_container
fi
