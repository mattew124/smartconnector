# SmartConnector (`smartsalary`)

Unofficial tool for the Smart Salary member portal, not affiliated with Smart: `smart.py` (CLI),
`connector.py` (claims connector), packaged as a container (`Dockerfile`, built by CI); `make deploy`
runs it (`make dev`: a local venv). README.md is the reference; read its "How the portal fits
together" before changing anything that talks to Smart. A machine's own settings go in `deploy.env`,
`CLAUDE.local.md` and `~/.config/smartsalary/`, never in the repository.

## Merging

`make ship PR=<number>`, from a clean checkout of the branch: the only way to merge. It merges when every
check passed, and runs them here when GitHub didn't start them. Where `ship-queue` is installed it queues behind other merges and brings a
branch that is behind `main` up to date first, so just run it and let it wait. `main` is protected (admins too): never push to
it, and a branch must be up to date with it before it merges. `.claude/settings.json` denies `gh pr merge`,
`git push --no-verify`, `git reset --hard`, `git clean` and dropping stashes.

## Rules

- Public repository: never commit real data (no `history.json`/`balance.json`/`submitted.json`/
  `recon.json`, screenshots, regos, VINs, account, member or claim numbers, names or amounts) or
  anything about a particular person's or network's setup (hostnames, secret paths, addresses). This
  covers commit messages, PR text and logs too. Test data is invented (ABC12D, Example Fuel, round
  amounts).
- Never submit a claim or rego renewal, or call anything that changes state at Smart, without the
  owner's explicit go for that one submission. Dry runs and `recon` are read-only and fine.
- Never print or log a password, session token, bearer token or SMS code; secrets go through the
  environment or tmpfs files, never argv or stdout.
- Before pushing, also run `.venv/bin/ruff check .`, `.venv/bin/bandit -q -c pyproject.toml -r .` and
  `scripts/codeql-local.sh`. When a change adds or alters cryptography, also `make cbom-check` (it needs a
  reviewed entry in `cbom/declared.json`).
- Write the failing test first, then the code: `make test` (pytest and
  `bats tests/deploy.bats tests/ship.bats`). Both run in CI. `make help` lists the targets: use them, not `deploy.sh`.
- A new setting gets an `ENV` default in the Dockerfile when the container needs it, a line in
  `config/smartsalary.env.example` for host use, and a row in README's Settings table.
- Bumping `playwright` in requirements.txt changes the container's Chromium too: rebuild and
  smoke-test (`make deploy BUILD=1`).
- The SMS code: when no one is at a terminal, sign-in waits for it in `$SMART_STATE_DIR/code`
  (`smartsalary code DIGITS` puts it there).
