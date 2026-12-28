# smartsalary: everything runs through make. `make help` lists the targets.
# `make deploy` is the way to deploy; deploy.sh is its implementation (it has its own bats tests), not something to call by hand.

.DEFAULT_GOAL := help
VENV ?= .venv

.PHONY: help deploy dev test lint check ship cbom cbom-check cbom-kit

help:  ## list the targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  make %-8s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo
	@echo "  BUILD=1       deploy: build this checkout's image and run that, instead of the pinned one"
	@echo "  NO_BROWSER=1  dev: don't install Playwright's Chromium"
	@echo "  NO_TESTS=1    dev: don't run the tests afterwards"

deploy:  ## pull the stack's image and (re)start the container, wait until healthy (BUILD=1: from this checkout)
	./deploy.sh $(if $(BUILD),--build)

dev:  ## set up a local venv to work on the code (NO_BROWSER=1, NO_TESTS=1)
	./deploy.sh --dev $(if $(NO_BROWSER),--no-browser) $(if $(NO_TESTS),--no-tests)

test:  ## the Python tests and deploy.sh's bats tests
	$(VENV)/bin/python -m pytest -q tests
	bats tests/deploy.bats tests/ship.bats

lint:  ## ruff, bandit and shellcheck
	$(VENV)/bin/ruff check .
	$(VENV)/bin/bandit -q -c pyproject.toml -r .
	shellcheck deploy.sh scripts/*.sh

ship:  ## merge a pull request once its checks pass: PR=<number>, from its branch
	scripts/ship.sh $(PR)

check: lint test  ## everything CI runs, plus CodeQL (local only)
	scripts/codeql-local.sh

# The CBOM tool is cbom-kit, at the commit pinned in cbom/kit.ref. It is fetched into .dev/. It runs locally,
# not in GitHub Actions: run cbom-check when a change adds or alters cryptography.
cbom-kit:
	@sha=$$(sed -n 's/^\([0-9a-f]\{40\}\).*/\1/p' cbom/kit.ref); \
	[ -d .dev/cbom-kit/.git ] || git clone -q https://github.com/mattew124/cbom-kit .dev/cbom-kit; \
	[ "$$(git -C .dev/cbom-kit rev-parse HEAD)" = "$$sha" ] || { git -C .dev/cbom-kit fetch -q origin && git -C .dev/cbom-kit checkout -q --detach "$$sha"; }

cbom: cbom-kit  ## rewrite cbom/cbom.cdx.json (the cryptography the code can use) and gate on new weak crypto
	.dev/cbom-kit/run.sh

cbom-check: cbom-kit  ## fail if the committed CBOM is out of date or the gate finds new weak crypto
	.dev/cbom-kit/run.sh --check
