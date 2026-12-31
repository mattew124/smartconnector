# SmartConnector

Self-hosted access to your own [Smart](https://www.smart.com.au) salary packaging account (the Smart
Salary / Smartleasing member portal), in the spirit of TeslaMate: it reads your payment history,
balances and budget pools, submits running-cost claims and registration renewal requests from the
command line, and serves a small **claims connector** so other apps can do the same.

> **Not affiliated with Smart.** This is an independent, unofficial project. It is not made, endorsed,
> supported or approved by Smart (Smartsalary, Smartleasing) or any related company; their names and
> trade marks belong to them and are used only to say what this works with.
>
> **Use at your own risk.** Smart publishes no API for this, so the tool drives the member portal the
> way a browser does. Smart's terms may not allow that, so check them before using it. The portal can
> change without notice. Use it only with your own account, check every claim before you send it, and
> never post logs or data files (they can hold personal details).

The command, container image and settings keep the working name `smartsalary` (`SMART_*`).

## Contents

1. [Requirements](#requirements)
2. [Quick start (command line)](#quick-start-command-line)
3. [Running the connector](#running-the-connector)
4. [Settings](#settings)
5. [Commands](#commands)
6. [Claims](#claims)
7. [Registration renewal](#registration-renewal)
8. [Claims connector](#claims-connector)
9. [Supported connectors](#supported-connectors)
10. [Code by email](#code-by-email)
11. [Logs](#logs)
12. [Updating](#updating)
13. [Security](#security)
14. [How the portal fits together](#how-the-portal-fits-together)
15. [Tests](#tests)
16. [Troubleshooting](#troubleshooting)

## Requirements

- A Smart member portal account, and the phone or mailbox that receives its sign-in codes.
- Python 3.11+ for the command line, or Docker for the container.

## Quick start (command line)

1. Clone this repository and make a venv (`NO_BROWSER=1` skips Chromium, needed only for `recon` and
   `signin --browser`):

   ```bash
   make dev
   ```

2. Tell it where your login is: a file, Bitwarden/Vaultwarden, or Bitwarden unlocked from HashiCorp
   Vault ([example settings](config/smartsalary.env.example)). The simplest is a file, `0600`, with
   `SMART_PORTAL_USERNAME=…` and `SMART_PORTAL_PASSWORD=…`, named by `SMART_CREDENTIALS_FILE`.

3. Sign in. Smart sends a code; type it at the prompt:

   ```bash
   .venv/bin/python smart.py signin
   ```

4. Try it:

   ```bash
   .venv/bin/python smart.py balance
   ```

Without a terminal (from a script), sign-in waits up to 30 minutes for `smart.py code 123456`.

## Running the connector

The container runs the [claims connector](#claims-connector); the `smartsalary` command runs
`smart.py` inside it. By default its folders are under `~/.local/share/smartsalary-container/`.

1. Make the secrets folder, readable by the container's uid (22201), holding `portal.env` (the two
   `SMART_PORTAL_*` lines) and `claims-keys/<name>.pub` (each caller's
   [public key](#signed-token-authorisation)).

2. Deploy. This builds or pulls the image, makes the data and state folders, checks the secrets are
   there, starts [`docker-compose.yml`](docker-compose.yml), waits for healthy and installs the
   `smartsalary` command in `~/.local/bin`:

   ```bash
   make deploy BUILD=1
   ```

3. Sign in:

   ```bash
   smartsalary signin
   ```

The deploy's own settings come from the environment or from a `deploy.env` beside `deploy.sh` (not
committed; it can be a link to a file you keep elsewhere):

| Setting | Default | What |
|---|---|---|
| `SMART_STACK_DIR` | the checkout | folder of the `docker-compose.yml` to run |
| `SMART_BASE_DIR` | `~/.local/share/smartsalary-container` | parent of the three folders below |
| `SMART_HOST_DATA_DIR` | `…/data` | history, balances and receipts |
| `SMART_HOST_STATE_DIR` | `…/state` | signed-in session |
| `SMART_HOST_SECRETS_DIR` | `…/secrets` | `portal.env` and `claims-keys/` |
| `SMART_APP_UID` | `22201` | uid and gid the container runs as |
| `SMART_BIN_DIR` | `~/.local/bin` | where the `smartsalary` command is installed |
| `SMART_IMAGE` | `smartsalary:local` | image the compose file runs |

## Settings

In the container everything is set by environment variables (the image and the compose file). The
image's defaults:

| Setting | In the container | What |
|---|---|---|
| `SMART_CREDENTIALS_FILE` | `/secrets/portal.env` | the portal login (`SMART_PORTAL_USERNAME`, `SMART_PORTAL_PASSWORD`); when present, sign-in uses it and needs no `bw` or `vault` |
| `SMART_CONNECTOR_KEYS_DIR` | `/secrets/claims-keys` | folder of callers' public keys (`*.pub`, PEM, P-384 or Ed25519), read at start; see [Signed-token authorisation](#signed-token-authorisation) |
| `SMART_CONNECTOR_TOKEN_FILE` | `/secrets/connector-token` | legacy shared bearer token; accepted only while the file exists (each use logs a warning) |
| `SMART_CONNECTOR_EXTRA_TOKEN_FILE` | `/secrets/connector-token-dev` | legacy: optional second bearer token (for a caller's dev stack); delete the file to revoke it |
| `SMART_STATE_DIR` | `/state` | signed-in session and the code file |
| `SMART_RECON_DIR` | `/data` | `recon.json`, `history.json`, `balance.json`, `submitted.json`, `cars.json` |
| `SMART_CONNECTOR_BIND`, `SMART_CONNECTOR_PORT` | `0.0.0.0`, `8765` | inside the container only; nothing is published on the host |
| `SMART_SESSION_CHECK_HOURS` | `24` | how often the connector opens the member site with the saved session to see that Smart still accepts it (`0` turns it off); `/v1/health` reports the result as `session_valid` and `session_checked_at` |
| `SMART_LOG_LEVEL` | `info` | what the connector logs to stderr: `debug`, `info`, `warn`, `error` or `off` (see [Logs](#logs)) |
| `SMART_HA_ENTITY` | empty (off) | read the SMS code from a Home Assistant sensor instead (see [Troubleshooting](#troubleshooting)) |

Outside the container (`make dev`), `smart.py` reads the same names from
`~/.config/smartsalary/smartsalary.env` ([example](config/smartsalary.env.example)), which can also
point it at a Bitwarden or Vaultwarden account (`--vault vault` or `--vault bw`). The
container has neither `bw` nor `vault`: it signs in from the login file only.

## Commands

Run `smartsalary <command>` (installed by `make deploy`; on the host use `.venv/bin/python smart.py <command>`).

| Command | What it does |
|---|---|
| `signin [--browser]` | Signs in over plain HTTP (password, then the SMS code Smart sends) and saves the session. `--browser` does it in a headless browser instead, for when Smart changes its sign-in page (it says so). |
| `check` | Says whether the saved session is still signed in, and refreshes it. |
| `recon [--max-pages N]` | Visits the portal read-only in a browser and writes `recon.json`: pages, forms and API calls, with personal values taken out. For when Smart changes the portal; a developer tool, run on the host (`make dev`). |
| `history [--since D] [--to D]` | Downloads transactions and claims (default: three years) into `history.json`, merged so a re-run adds nothing twice. |
| `balance` | Available spend now (claimable and spendable balance, next deduction) and each car's budget pools this FBT year: budget, spent, left. Prints it and writes `balance.json`. |
| `claim KIND …` | Builds a running-cost claim; sends it only with `--submit`. See [Claims](#claims). |
| `rego-renewal …` | Asks Smart to pay a car's rego. See [Registration renewal](#registration-renewal). |

`smartsalary code DIGITS` hands Smart's SMS code to a sign-in that is waiting for it. Files given
to `claim` or `rego-renewal` must be inside the container: put them in
the data folder's `inbox/` (readable by uid 22201) and name them
`/data/inbox/<file>`.

## Claims

```bash
smartsalary claim fuel --car model --line 2026-11-14:62.10 --receipt /data/inbox/charge.pdf
```

- `--car`: any part of the rego, make or model.
- `--line DATE:AMOUNT[:GST]`: date paid, amount including GST; repeat for up to 15 lines. GST
  defaults to an eleventh, except rego and insurance, where Smart's own GST calculator gives it
  (CTP and stamp duty carry none).
- `--receipt FILE`: a PDF or photo, at most 10 MB; at least one.
- Without `--submit` it is a **dry run**: it shows exactly what would be sent. With `--submit` it
  asks first (`--yes` skips the question). It refuses a line already claimed for that car (same
  date and amount, from `history.json`, so run `history` first) unless `--force`.
- What was sent is logged in `submitted.json`; `history` shows its status afterwards.

| Kind | Needs, besides `--line` and `--receipt` |
|---|---|
| `fuel` | nothing |
| `tyres` | `--invoice-date` if not the payment date |
| `maintenance` | `--description`, `--provider` |
| `other` | `--description`; `--invoice-date` if not the payment date |
| `insurance` | `--provider`, `--policy-number`, `--start`, `--end` |
| `rego` | `--start`, `--end` (the form has no payment date; the line's date only spots repeats) |

## Registration renewal

Smart's Registration Renewal Program pays the rego for you. It is a separate page from claims.

```bash
smartsalary rego-renewal --car model --payment-ref … --biller-code … --bpay-ref … --ctp-gst … --licence … --notice /data/inbox/renewal.pdf
```

The values come from the renewal notice (QLD: credit-card payment reference, BPAY biller code and
reference, GST on the CTP, at most $100), plus your licence number. The VIN comes from Smart's own
record of the car. It checks that no renewal is already in progress, applies Smart's own rules for
the car's state, prints Smart's declaration, and sends only with `--submit --accept-declaration`
and a yes. `--safety FILE` attaches a safety certificate if the car needs one.

## Claims connector

`connector.py` is a small JSON API over HTTP, so an app that records car expenses can turn one and its
invoice into a Smart claim. It is optional: everything it does for claims can also be done from the
[command line](#commands).

| Endpoint | Does |
|---|---|
| `GET /v1/health` | provider name, whether a session is saved, whether Smart still accepted it at the last daily check (`session_valid`: true, false, or null before the first check; `session_checked_at`), when the member-login cookie (`SSESS...`) expires (`session_expires`, ISO-8601 UTC, or null: none, no expiry, or unreadable), sign-in state |
| `GET /v1/profile` | `{ok, provider, values: [{key, label, value}]}`: `employer_name`, `given_name`, `surname`, `mobile`, `payroll_number`, `account_number` (Smart's `PersonId`, the Smartleasing account number on the forms; not the package id). Read from `api/account`; kept in `profile.json` (0600) so it answers signed out |
| `POST /v1/form` | body `{url}`, an address on Smart's own sites: `{ok, name, data_base64, sha256, fetched_at, cached}`. The blank form (PDF, at most 2 MB), a copy kept in `forms/` in the data folder; `cached: true` when Smart can't give it now |
| `GET /v1/session` | the saved session as `{"ok": true, "session": "<opaque string>"}` (409 `needs: signin` when none is saved). Does not touch Smart. The session is as sensitive as the password: callers must keep it encrypted and out of logs |
| `PUT /v1/session` | body `{"session": "<string from GET>"}` installs it as the saved session (400 when it is not a saved browser session, over 256 KiB, or a sign-in is in progress); it is marked unchecked until the next daily check. The connector installs one only when asked |
| `POST /v1/preview` | what would be claimed (car, amounts, Smart's GST, warnings such as "already claimed"); 422 with `needs_fields` when the form wants details the expense lacks; 409 `needs: signin` when the session has expired |
| `POST /v1/submit` | needs `"confirm": true`; uploads the invoice, posts the claim, returns Smart's claim id and reference; refuses a line already claimed |
| `POST /v1/status` | current status, approved amount and paid date of given claims |
| `POST /v1/renewal/preview` | a [registration renewal request](#registration-renewal) from a `registration` expense and its notice: reads only; 422 asks for what the car's state needs (`card_payment_ref`, `bpay_biller_code`, `bpay_ref`, `ctp_gst`, `customer_number`, `licence_number`); warns when one is in progress; returns Smart's declaration |
| `POST /v1/renewal/submit` | needs `"confirm": true` and `"accept_declaration": true`; uploads the notice and sends the request. Smart returns no id, so `provider_id` is `renewal-<vehicle>-<due date>` (`/v1/status` reports nothing for it). Smart takes the amount and term from the notice. No safety certificate. The licence number and VIN are never kept; a failed call (or `debug`) [logs](#logs) them |
| `POST /v1/transactions` | body `{since?, to?, cars?}` (dates `YYYY-MM-DD`; default the last 3 years; `cars` is the caller's `[{id, name, make, model}]`); reads Smart's transactions and claims live (nothing saved) and returns `{ok, provider: "Smartsalary", transactions: [{provider_id, date, amount, gst, type, status, description, payee, kind, car_id, claim_provider_id, reference}], claims: [{provider_id, reference, line_id, date, amount, approved_amount, status, paid_date, description, car_id}]}`. `claims` has one row per claim expense line. `kind` is `per_km_charging` (benefit text names EV/home charging or per kilometre, other than the pool "Fuel and EV Charging" itself: `is_per_km_charging`; a payment linked to a claim is `claim_payment` first), `claim_payment` (a 'payment' linked to a claim), `direct_payment` (a 'payment' whose benefit starts "Registration Renewal Program" and links to no claim: the provider paid it with no claim made; `is_direct_payment`) or `other` (including every 'deduction'). `car_id` comes from the same car matching as claims (null if unmatched or no `cars`). `link_claim` links only TrxType 'payment' rows: a claim's window runs from its earliest expense date to its latest DatePaid (no DatePaid, no window), and a payment links when it is on the claim's car, its benefit description equals one of the claim lines' benefit name (case-insensitive) and its date is inside the window, ends included. Smart pays a claim in parts over several pay cycles. More than one qualifying claim gives null. 400 for bad dates, 409 `needs: signin` |
| `POST /v1/deductions` | body `{since?, to?, cars?}` (as `/v1/transactions`); reads, live and read-only, the salary Smart took for the package, and returns `{ok, provider: "Smartsalary", deductions: [{provider_id, date, amount, gst, status, description, benefit_code, tax_type, car_id}], daily: [{date, pre_tax, post_tax}]}`. `deductions` has one row per benefit per car per pay date (Smart's transactions of type 'deduction': Car Lease, Fuel and EV Charging, Insurance, Rego and CTP, Contribution GST, Admin Fee, …), `description` the benefit and `car_id` as for `/v1/transactions` (null for the admin fee, which belongs to no car). `tax_type` is Smart's own `TaxType` text, or null when Smart gives none for that row. `daily` is Smart's daily pre-tax and post-tax deduction totals (its `BalancesList`), only the dates that had either, oldest first. The post-tax contribution is set by the car's value (the confirmation report's "Estimated Contribution Required"), not by the deductions: these rows record what was taken. 400 for bad dates, 409 `needs: signin` |
| `POST /v1/budgets` | body `{cars}`; reads, live and read-only, each leased car's yearly budget pools for the current FBT year, and returns `{ok, provider: "Smartsalary", budgets: [{car_id, pool, yearly_amount, fbt_year_start, fbt_year_end}]}`. `pool` is `fuel_charging`, `insurance`, `registration`, `maintenance`, `tyres` or `other` (Smart's "Fuel and EV Charging", "Insurance", "Rego and CTP", "Maintenance", "Tyres", "Other Running"; others are left out). A car that can't be matched, or a vehicle two cars match, has no rows. 400 for a bad `cars`, 409 `needs: signin` |
| `GET /v1/balance` | what Smart says can be reimbursed now: `{ok, provider: "Smartsalary", available_reimbursement, next_deduction_date}`, read live and read-only. 409 `needs: signin` when the saved session no longer works, so a caller can also use it to check the session |
| `POST /v1/signin`, `/v1/signin/code` | sign in from the caller. `/v1/signin` (body `{channel?: "sms"|"email"}`) starts it; `/v1/health` then shows `signin.state: code_needed` with `since` (UTC time the code was asked for). The caller sends the digits to `/v1/signin/code`: typed by a person, or read by the caller from the mailbox the code lands in ([code by email](#code-by-email)) |

- Budget pools map to claim kinds: `fuel_charging` fuel, `tyres`, `maintenance`, `insurance`,
  `registration` rego, `other`. `lease` is not claimable.
- Cars are matched by make and model, or by `cars.json` in the data folder:
  `{"<caller's car id>": "<rego>"}`.
- Maintenance takes the provider from the expense's vendor and the description from its notes;
  insurance the insurer from the vendor; anything else the form needs comes back as `needs_fields`.
- One job at a time, over plain HTTP, sign-in included; a preview or submit takes a second or two.

### Signed-token authorisation

Callers do not share a secret with the connector. Each caller (a live app, a dev stack) has
a P-384 key pair (the ISM-approved ECDSA curve; Ed25519 still works while keys are replaced) and sends a fresh signed JWT with every request
(`Authorization: Bearer <jwt>`); the connector holds public keys only and verifies.

- Header `{"alg": "ES384", "typ": "JWT", "kid": <RFC 7638 thumbprint of the public key>}` (`EdDSA` for an Ed25519 key; SHA-384 thumbprint for P-384, SHA-256 for Ed25519); claims
  `iss` `garagebooks` (the protocol's fixed issuer value, whatever the caller), `aud` `claims-connector`, `iat`, `exp` (at most 300 s after `iat`, normally
  60) and `jti`. Only the algorithm of the key the `kid` names is accepted (`ES384` for P-384, `EdDSA` for Ed25519; never `none`, HMAC or what the token asks for); a `jti` works once; clocks may
  differ by 30 s.
- Anything else gets `401 {"ok": false, "error": "unauthorised"}` with a `WWW-Authenticate: Bearer`
  header; `/healthz` stays open.
- **Add a caller**: put its public key (PEM, `openssl pkey -pubout`) in the keys folder as
  `<name>.pub`. The folder is read at start
  and again whenever a token names a key the connector doesn't hold (at most every 10 seconds), so a
  new caller works without a restart. The `kid` is worked out from the key, so nothing else is
  configured. **Revoke**: delete the file and restart (a running connector keeps a key it has loaded
  until it restarts). A file that is not a P-384 or Ed25519 public key (P-256 and RSA are refused) is skipped with a warning naming it. **Retire Ed25519**: once every caller sends P-384 tokens, delete the Ed25519 `.pub` files and restart.
- The connector refuses to start with no public keys and no legacy token.
- **Transition**: the shared-token files are still honoured while they exist, logging
  `legacy shared token used` on each use. Remove them once the callers send signed tokens.

### Legacy shared token

Callers that can't sign tokens yet may send a shared bearer token of 32 characters or more, read from
`/secrets/connector-token` (and optionally a second, separately revocable one from
`/secrets/connector-token-dev`). Either can submit real claims. Prefer signed tokens.

## Supported connectors

Apps known to speak this protocol:

### GarageBooks

[GarageBooks](https://github.com/mattew124/garagebooks) keeps a car's expenses. Given a connector URL,
an expense in a claimable budget pool gets a **Claim** action, and its Claim page can also sign in to
Smart. The protocol from its side is in its `docs/claims-connector.md`.

1. Put GarageBooks' public key in the connector's `claims-keys/` folder as `garagebooks.pub`.
2. Put both containers on one Docker network and set `CLAIMS_CONNECTOR_URL=http://smartsalary:8765`
   in GarageBooks. An empty URL hides the Claim feature.

## Code by email

The connector never reads a mailbox. It already takes the code from whoever calls it, so email is the caller's
job: it starts `POST /v1/signin` with `{"channel": "email"}`, polls `/v1/health` until `signin.state` is
`code_needed`, reads the mailbox the code lands in for a message received after `signin.since` that mentions
"smartsalary" in the sender or subject, takes the single six-digit number in it and sends it to
`POST /v1/signin/code`. This keeps the mailbox out of the container that holds Smart's login, and the connector free
of any mail provider.

Smart's sign-in page offers the code by email ("Request code via email"). It is chosen per sign-in, not in a
setting: the caller sends `{"channel": "email"}` to `POST /v1/signin` (`sms` is the default), and from a terminal
it is `smartsalary signin --channel email`. Over plain HTTP, after the password the first page's own address is
fetched again to the letter (the same `csrf_token` and `diags`; a newer token is refused with B2C's
`AADB2C90255`), as the browser does for "Request code via email". That page carries the email control with the
address Smart has on file, and the steps are `readOnlyEmailControl/SendCode`, `VerifyCode` and the final
`SelfAsserted` (mapped from one real sign-in and a probe, December 2026). No SMS is asked for. Smart's page itself
sends an SMS as soon as it loads in a browser, whichever option is clicked, so don't open it just to look: each
load sends a text. `signin --browser --channel email` clicks the page's email option, after the SMS the page sent.

`smartsalary signin` from a terminal or script still takes the code by prompt, file or phone.

## Logs

The connector writes one logfmt line per event to stderr, so `docker compose logs smartsalary` shows
them.

**Treat the logs as sensitive.** A failed call to Smart (status 400 or over, or no answer), and every
call at `debug`, is logged exactly: the full address (`url=`), the request headers and body
(`request_headers=`, `request=`) and the answer (`response=`), never cut, with personal details such as
the licence number, VIN, phone number, ids and amounts. Only login credentials are taken out
(`<redacted>`): the password, tokens, cookies, CSRF values, and SMS and OAuth codes (`code`, `state`
and the like in addresses and forms). In an upload the file's bytes are shown as their count; the rest
of the body is as sent. A quoted value is a JSON string, so Loki's `| logfmt` gives it back exactly.
Calls that worked have no bodies at `info`. At `debug`, every request to any Smart host, sign-in
included, is logged with its address (no body). The error returned to the caller carries Smart's own
message (its JSON message or plain text, up to 400 characters).

| `event=` | Level | What |
|---|---|---|
| `request` | info | each call to the connector: `method`, `path`, `status`, `ms` (`/healthz` at debug) |
| `auth_failed` | warn | a call with a missing or wrong bearer token: `path`, `client` |
| `signin_started`, `signin_password_accepted`, `signin_code_sent`, `signin_waiting_for_code`, `signin_code_received`, `signin_code_accepted`, `signin_ok` | info | sign-in, step by step |
| `signin_code_wrong` (`attempt`), `signin_failed` (`reason`, `ms`), `signin_aborted` | warn / error | sign-in problems |
| `api_call` | info (warn from 400, error with no answer) | each call to Smart's API: `method`, `url`, `status`, `ms`; plus `request_headers`, `request` and `response` on a failure, or at debug |
| `session_imported` | info | `PUT /v1/session` installed a session the caller kept (never any of its content) |
| `session_check` | info | the daily check found the saved session still accepted (`valid=true`, with `expires=` the time the member-login cookie ends, or `none`); warn with `valid=false` when Smart no longer accepts it: sign in again. `session_check_failed` (warn) when Smart could not be reached: it says nothing about the session and is tried again in the hour |
| `session_connected` | info | the session's token was found (`via` the member page, the portal hand-off or a new member session); `session_expired` (warn) when it was not |
| `claim_submitted` | info | a claim Smart accepted: its `reference` |
| `signin_needed`, `bad_request`, `job_failed`, `job_refused` | warn | a preview, submit or status that did not complete, with the `job` and the `reason` |
| `job_error` | error | an unexpected exception: its type and message |
| `http`, `http_failed` | debug / error | every request to any Smart host (sign-in pages included) |

In Loki, for example: `{container="smartsalary"} | logfmt | level="warn"`.

## Updating

`git pull`, then `make deploy BUILD=1`. CI also publishes images from `main`
(`ghcr.io/<owner>/<repository>:slim` and `:latest`); to run one, set `SMART_IMAGE` and run
`make deploy`, and set it to a `@sha256:` digest to roll back.

The one `Dockerfile` builds two images: the default (`full`, with Chromium, about 1.3 GB) and `slim`
(`--target slim`, about 180 MB: Python and the two scripts). Everything but `signin --browser` and
`recon` runs in the slim one.

## Security

- The password goes to the browser only: never printed, logged or put on a command line. The
  Vaultwarden session goes to `bw` in the environment, never in argv; the master password through
  `bw unlock --passwordenv`.
- The session (cookies) is saved 0600 in the state folder; put that on tmpfs if a reboot should sign you out. A failed sign-in leaves a
  screenshot beside it, owner-only.
- `history.json`, `balance.json` and `submitted.json` hold real amounts, payees and regos: 0600,
  never committed (`.gitignore` refuses every `.json`), not for pasting into chat.
- `recon.json` holds no personal values: API paths with ids taken out, and the **shape** of each
  response (keys and types). Page text keeps its words, with emails, money, dates, greeted names and
  id-like words replaced. A name without a greeting is not caught: glance over it before sharing.
- `recon` never follows a link that signs out, submits, cancels or deletes, or leaves the portal's
  sites. Personal-detail, bank, payroll and cease-benefit pages are skipped.
- Smart's `api/account` returns the TFN, bank account and address: only `GET /v1/profile` calls it, takes
  the six fields above, and logs and keeps nothing else of the answer. Vehicle
  records are trimmed to rego, make, model and budgets; VIN, engine and policy numbers are dropped
  (the VIN is used, unprinted except its last four characters, only for a QLD rego renewal).
- The container runs as uid 22201 with a read-only root filesystem, no capabilities and
  `no-new-privileges`; it needs only read access to the login and keys. The connector
  needs a signed token from a caller whose public key it holds (or, during the transition, a legacy bearer token of 32 characters or more, compared in constant time), and is reachable only
  from containers on its Docker network (no published port; don't expose it to the internet). Submitting needs `"confirm": true`: a
  caller should ask you first.
- Nothing submits on its own: every claim and renewal needs an explicit `--submit` (and a yes, or
  a caller's `"confirm": true`).

## How the portal fits together

From recon, November 2026. If the portal changes, run `recon` and compare.

- `portal.smart.com.au/auth/login` redirects to Azure AD B2C (`smartsalarysmartleasing.b2clogin.com`),
  which asks for the password and then an SMS code. Its URL carries a one-time `nonce`/`state`, so
  sign-in always starts from `/auth/login`.
- After sign-in some accounts land on the new dashboard (`portal.smart.com.au/`, server-rendered,
  `OptimizelyDashboardEnabled`), others on the older member site (`account.smartsalary.com.au`).
  The dashboard reaches the member site through hand-off links,
  `account.smartsalary.com.au/ad_bc_login/?load=account&goto=<page>…` (`my-txn`, `track-eclaim`,
  `my-vehicles`, `forms`, …).
- The member site (`/integrated_app/`, an Ext JS app) calls a JSON API,
  `prodws.smartsalary.com.au/v2/api`, with a `Bearer` JWT. The member site writes that token into
  its own page, `var access_token={success, access_token, token_type, expires_in, expires, issued,
  state_param}`, served to anyone with its session cookie (`SSESS…`, about three weeks). The token
  lasts 24 hours from the hand-off that issued it, every page load gives the same one, and there is
  no refresh token. The package id is the hand-off link's `pid` (the member site keeps it in a
  `pid` cookie too); the member site's own code reads it from `api/account`, which also carries the
  TFN and bank details, so the tool takes the package id from the link instead.
- So after sign-in everything is plain HTTP (`SmartHTTP` in `smart.py`): the member site's page for
  the token while its session lasts; once the token is within 5 minutes of expiry, or the member
  session is gone, the portal's page for a fresh hand-off link (a plain 302 to the member site while
  its session lasts); if that hands back the same old token, a new member session through B2C's
  single sign-on; if none of these gives a fresh token, sign in again.
- Without a member session, the hand-off goes `ad_bc_login` -> B2C `authorize` (single sign-on,
  `x-ms-cpim-sso:…` cookie) -> B2C's self-posting form (`state`, `code`, `id_token`) -> `POST
  ad_bc_login` -> `b2clogin` -> `login-loader`, whose script calls `api/processloginlogic/` (JSON
  `{oldLogic, isfullUrl, fullUrl}`) and goes to `fullUrl`. The portal's own sign-in comes back the
  same way, to `signin-oidc-smart-signin`. The tool posts such a form only when B2C served it and
  it goes to the portal or the member site. B2C's single sign-on lasts between 15 and 30 minutes
  after a sign-in (measured November 2026: it worked at +15 min, even after being used at +0, and
  not at +30), so it carries the sign-in itself through to the member site, but renewing a token
  the next day depends on the member site's and the portal's own sessions. Cookies Smart changes are saved
  back to the session file; the token is kept in memory only. The tool calls
  `packages/{id}/transactions` (paged from 1, ISO `startDate`/`endDate`), `packages/{id}/claims`,
  `dashboard`, `vehicles` and `claims/view` (the claim form definitions).
- Uploads, for claims and renewal requests alike: each PDF or photo goes to
  `POST file?employeeId={id}` (Bearer, one `file` part) and returns an `Id`. The member site has other
  upload addresses (`document`, `api/submit_document/{pkg}`) that **other** pages use; the renewal
  request answers 500 to an id from `document`.
- Claims (from the member site's own code, a fuel claim captured from its form without sending it,
  and the ids on past claims): receipts go first, then `POST packages/{id}/claims` with
  `{Claim: {Id: 0, ClaimCodeId: 3, ClaimStatusId: 2, PaymentPeriods: 0}, ClaimExpense: [...],
  BankAccount: "", UploadedFileName: [ids]}`. Each line carries `VehicleId`, the form's
  `ExpenseTypeId` and `BenefitId`, `claimindex` (the form's place in its claim type's list),
  `SubstantiationMethodId` 2, `ExpenseStatusId` 2, and the form's
  own fields by `DBKey` (`ExpenseDate`, `Amount`, `GST`, `Subtotal`, …). Success returns the claim's
  `Id`; failure a `DisplayMessage`. Rego and insurance ask `POST packages/{id}/claims/GSTCalculation`
  `{TotalAmount, PolicyStartDate, VehicleId}` for the GST, as the form does while you type.
- Registration Renewal Program: `GET`/`POST packages/{id}/vehicles/{vehicleId}/regoRenewalRequest`
  (`GET` says whether one is in progress). The body is the car's rego (state, number, expiry), the
  state's fields from the vehicle record's `RegoStateFields`, the renewal notice and optional safety
  certificate (uploaded as above), and for QLD the VIN and licence number. The member site offers the
  form only 10 to 60
  days before the rego expiry on Smart's record (`GET .../vehicles`), so check that date and the plate
  against the notice; the tool does not check this itself.

## Checking whether the Android app's sign-in lasts longer

Not done. From reading the Android app's settings only (package `au.com.smartsalary`, not run), on
20 Dec 2026: the app signs in through MSAL (Microsoft's sign-in library for Android), with its own
client (`fbe939cf-da10-41ad-a5f0-1d1a139be697`, separate from the portal's `a1c25bc8-…`) and its own
policy (`B2C_1A_SmartSalary_Flow_RP_Phone`, the portal uses `B2C_1A_smart_signin`). MSAL normally
caches a refresh token and renews sign-in silently, which fits the app staying signed in for longer
than the portal's cookie-only session (about 23 days, see above) without another code. This isn't
confirmed: the client's settings name no `offline_access` scope, so whether Smart's policy actually
hands out a refresh token, and for how long, is unknown.

Confirming this means watching the real app's sign-in, not replaying its login from a script against
Smart's service: that would be acting as the app, with its client, against an account that isn't set
up for it, which this tooling doesn't do, even against your own account. If you want it checked
yourself, from your own phone, two ways:

- **Just watch the app.** Sign out of the Smart app, sign in again, note the date, then use it every
  few days without signing out. The install is `au.com.smartsalary` from Google Play (don't take it
  from a third-party mirror: it's a login to a financial account). When it eventually asks you to
  sign in again, that gap is the app's real session lifetime, and compares directly against the
  portal's ~23 days above.
- **Record the sign-in's traffic**, to see whether it asks for a refresh token and what it gets back:
  1. Run a recording proxy (e.g. mitmproxy) on a computer on your network, and install its root
     certificate on the phone, so HTTPS can be read.
  2. Point the phone's Wi-Fi at that proxy, sign out of the Smart app, then sign back in while the
     proxy records.
  3. Look at the POST to the token endpoint (`https://smartsalarysmartleasing.b2clogin.com/…/oauth2/v2.0/token`,
     and any later ones to the same host): `scope` should show whether `offline_access` was granted, and a
     later request with `grant_type=refresh_token` would confirm the app renews this way. `expires_in` on
     the token response gives the access token's lifetime, which is a different number again.
  4. This can fail outright: the app may pin its TLS certificate, in which case the proxy sees only a
     failed connection and nothing readable. If so, this route is closed and only the first way is left.
  5. Clear the proxy's recording of your password, tokens and cookies once you're done; don't keep it.

## Tests

```bash
make dev                          # a venv with the latest pip, the packages, test and lint tools, and Chromium; runs the tests
.venv/bin/python -m pytest -q tests   # the Python code, no Smart account needed
bats tests/deploy.bats                 # deploy.sh, with stand-ins for every outside command
```

The calls to Smart, sign-in included, are tested against a fake Smart (`tests/fake_smart.py`): the
portal, B2C, the member site and the API on one local port, with the token page, session cookies,
hand-off, single sign-on, paging and uploads. Recon and the live calls need a real account,
so they are checked by hand with dry runs. CI runs both suites on every push, plus Ruff, Bandit,
Hadolint and ShellCheck, builds both images, and runs a weekly Trivy scan of the dependencies and
the image (`.github/workflows/`). Dependabot proposes updates weekly.

CodeQL runs locally:

```bash
scripts/codeql-local.sh                # python + Actions workflows, about 30 s; exits 1 on findings
```

The cryptography the code can use is listed in `cbom/cbom.cdx.json` (a CycloneDX 1.7 CBOM), made by
[cbom-kit](https://github.com/mattew124/cbom-kit), pinned in `cbom/kit.ref`. Like CodeQL it runs locally
(`make cbom-check`). `cbom/declared.json` holds the reviewed entries for what
a scanner cannot see (token signing, TLS, transports), each pointing at the code that shows it; `cbom/baseline.json`
lists the findings accepted, with reasons. A new weak algorithm or plaintext transport fails `make cbom-check` until it
is fixed or accepted there. `make cbom` rewrites the file; commit it with the code change.

Two developer tools for when Smart changes, host only (they need Playwright and a terminal):

```bash
.venv/bin/python tools/capture_signin.py   # sign in once and record the sequence, names only
```

```bash
.venv/bin/python tools/compare_http.py     # the old browser way and plain HTTP: same answers?
```

## Troubleshooting

- **"The session with Smart has expired"**: run `smart.py signin` (or the Claim page's sign-in).
- **Sign-in fails**: look at `$SMART_STATE_DIR/signin-failed.png` (owner-only). Smart may have
  changed its sign-in page; the selectors are in `signin()` in `smart.py`.
- **"This install has no browser"**: the slim image cannot sign in. Sign in with the full image or
  on the host; the session file it writes in the state folder is what the slim one uses.
- **"Smart's token has expired and the portal gave no new one"**: the member site's 24-hour token
  ran out and the hand-off did not issue another: sign in again.
- **"No login file at /secrets/portal.env"**: the file isn't in the secrets folder, or the container's
  uid can't read it.
- **SMS code from Home Assistant**: Android 15 hides one-time codes from apps that read
  notifications. Grant the HA app the permission once over USB debugging:
  `adb shell appops set io.homeassistant.companion.android RECEIVE_SENSITIVE_NOTIFICATIONS allow`.
  Until then the code comes by file or prompt.
- **Container unhealthy or restarting**: `docker compose logs smartsalary`.
  "No caller public keys": see [Signed-token authorisation](#signed-token-authorisation).
- **Smart changed the portal**: run `recon` and compare `recon.json` with
  [How the portal fits together](#how-the-portal-fits-together).

## Licence

[MIT](LICENSE).
