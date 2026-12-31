#!/usr/bin/env python3
# =============================================================================
# connector.py — an HTTP claims connector backed by smart.py
# -----------------------------------------------------------------------------
# Any app that records car expenses can use this small JSON protocol to turn an
# expense and its invoice into a Smart claim with smart.py (GarageBooks does; see
# README). Not affiliated with, endorsed by or supported by Smart.
#
#   GET  /v1/health        {ok, provider, session_saved, signin}
#   GET  /v1/profile       {ok, provider, values: [{key, label, value}]}: the owner's details for a claim form
#   POST /v1/form  {url}   {ok, name, data_base64, sha256, fetched_at, cached}: a blank form, a copy kept on disk
#   POST /v1/preview       {expense, invoice}            -> what would be sent
#   POST /v1/submit        {expense, invoice, confirm}   -> {provider_id, reference, status}
#   POST /v1/status        {provider_ids: [...]}         -> {claims: [{provider_id, reference, status, ...}]}
#   POST /v1/renewal/preview {expense, invoice}          -> the renewal request, and Smart's declaration
#   POST /v1/renewal/submit  {expense, invoice, confirm, accept_declaration} -> {provider_id, status}
#   POST /v1/transactions  {since?, to?, cars?}          -> {transactions: [...]}, read live, nothing saved
#   POST /v1/deductions    {since?, to?, cars?}          -> {deductions: [...], daily: [...]}, the salary taken each pay, read live
#   POST /v1/budgets       {cars}                      -> {budgets: [...]}, each car's yearly budget pools, read live
#   GET  /v1/balance       {ok, provider, available_reimbursement, next_deduction_date}
#   POST /v1/signin        {channel?: "sms"|"email"}    -> start signing in; where the provider sends the code
#   POST /v1/signin/code   {code}                        -> the code the provider sent (SMS; the caller may read it from email)
#
# Every request carries "Authorization: Bearer <jwt>": a short-lived token signed with the
# caller's P-384 private key (ES384; or Ed25519, EdDSA, RFC 8037; kid = RFC 7638 thumbprint of the public key;
# iss "garagebooks", aud "claims-connector", exp/iat/jti, lifetime at most 300 s, each jti
# usable once). The connector holds public keys only: every *.pub file (PEM) in
# SMART_CONNECTOR_KEYS_DIR (default /secrets/claims-keys), read at start and again when a token names a key it doesn't know (at most every 10 s).
# To add a caller, drop its .pub file there; to revoke it, delete the file and restart.
# Transition: the old shared bearer token files (SMART_CONNECTOR_TOKEN_FILE and
# SMART_CONNECTOR_EXTRA_TOKEN_FILE) are still accepted only while they exist, each use
# logging a warning. 401s carry a WWW-Authenticate header. Errors come back as
# {ok: false, error, needs?}: needs "signin" (409) when the provider session has
# expired, needs_fields (422) when the claim form wants a value the expense
# doesn't have (policy dates, say), which the caller asks you for and resends.
#
#   GET  /healthz          {ok: true}, no token: for the container health check
#
#   connector.py serve [--bind 0.0.0.0] [--port 8765]   (in the container)
#
# Smart is called over plain HTTP, sign-in included (password and SMS code), so
# the connector needs no browser. One job runs at a time; a preview or submit
# takes a second or two.
# =============================================================================

import argparse
import base64
import hashlib
import time
import shlex
import subprocess  # nosec B404 - runs the owner's configured token command, no shell
import hmac
import json
import os
import re
import sys
import tempfile
import threading
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

sys.path.insert(0, str(Path(__file__).resolve().parent))
import smart  # noqa: E402  (loads the config file first)

TOKEN_FILE = Path(os.environ.get("SMART_CONNECTOR_TOKEN_FILE", "/secrets/connector-token"))
KEYS_DIR_DEFAULT = "/secrets/claims-keys"
JWT_ISSUER = "garagebooks"
JWT_AUDIENCE = "claims-connector"
JWT_MAX_LIFETIME = 300  # seconds, exp - iat
JWT_LEEWAY = 30  # seconds of clock skew
CARS_FILE = smart.RECON_DIR / "cars.json"  # {"<caller's car id>": "<rego>"} when make/model don't match
PROFILE_FILE = smart.RECON_DIR / "profile.json"   # the details last read, to answer while signed out
FORMS_DIR = smart.RECON_DIR / "forms"             # the last good copy of each form address
MAX_FORM_BYTES = 2 * 1048576
MAX_BODY = 16 * 1048576
MAX_SESSION_BYTES = 262144        # the largest saved session PUT /v1/session takes
MAX_SESSION_COOKIES, MAX_SESSION_ORIGINS = 200, 20
SESSION_CHECK_FIRST_SECONDS = 300  # a first session check this long after start, when none is on record
POOL_KIND = {"fuel_charging": "fuel", "tyres": "tyres", "maintenance": "maintenance", "insurance": "insurance",
             "registration": "rego", "other": "other"}
FIELD_OPTION = {"ExpenseName": "description", "ExpenseNumber": "policy_number", "PolicyStartDate": "start",
                "PolicyEndDate": "end"}
EXTRA_FIELDS = ("description", "provider", "policy_number", "start", "end", "invoice_date")


class RequestError(Exception):
    """The request itself is wrong (400)."""


# --- pure parts (unit-tested) -------------------------------------------------------------

def claim_kind(pool):
    if pool not in POOL_KIND:
        raise RequestError(f"Expenses from the {pool!r} pool can't be claimed (claimable pools: "
                           + ", ".join(POOL_KIND) + ").")
    return POOL_KIND[pool]


def parse_expense(expense):
    """A caller's expense, checked, as a claim kind, one line and the form options."""
    if not isinstance(expense, dict) or expense.get("id") in (None, ""):
        raise RequestError("expense.id is missing.")
    car = expense.get("car")
    if not isinstance(car, dict) or car.get("id") in (None, ""):
        raise RequestError("expense.car is missing.")
    kind = claim_kind(expense.get("pool"))
    day = str(expense.get("date") or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise RequestError("expense.date must be YYYY-MM-DD.")
    try:
        amount = round(float(expense.get("amount")), 2)
    except (TypeError, ValueError):
        raise RequestError("expense.amount must be a number.") from None
    if amount <= 0:
        raise RequestError("expense.amount must be above nil (refunds are not claimed).")
    fields = expense.get("fields") or {}
    gst_given = fields.get("gst") not in (None, "")
    text = f"{day}:{amount:.2f}" + (f":{float(fields['gst']):.2f}" if gst_given else "")
    try:
        line = smart.parse_line(text)
    except smart.SmartError as exc:
        raise RequestError(str(exc)) from None
    opts = {k: str(fields[k]).strip() for k in EXTRA_FIELDS if fields.get(k) not in (None, "")}
    vendor, notes = (expense.get("vendor") or "").strip(), (expense.get("notes") or "").strip()
    if kind == "maintenance":
        opts.setdefault("provider", vendor or None)
        opts.setdefault("description", notes or expense.get("category") or None)
    elif kind == "insurance":
        opts.setdefault("provider", vendor or None)
    elif kind == "other":
        opts.setdefault("description", notes or vendor or expense.get("category") or None)
    opts = {k: v for k, v in opts.items() if v}
    return {"id": expense["id"], "car": car, "kind": kind, "line": line, "gst_given": gst_given,
            "text": text, "opts": opts}


def profile_values(body):
    """The details a claim form asks for, out of Smart's account record: these and nothing else."""
    account = (body or {}).get("Account") or {}
    jobs = account.get("Employees") or []
    job = next((j for j in jobs if j.get("IsActive")), jobs[0] if jobs else {})
    mobile = str(account.get("Mobile") or "").replace(" ", "")
    if mobile.startswith("+61"):
        mobile = "0" + mobile[3:]
    found = (("employer_name", "Employer", (job.get("Employers") or {}).get("Name")),
             ("given_name", "Given name", account.get("FirstName")),
             ("surname", "Surname", account.get("Surname")),
             ("mobile", "Contact number", mobile),
             ("payroll_number", "Payroll number", job.get("Payroll_Number")),
             ("account_number", "Smartleasing account number", account.get("PersonId")))
    return [{"key": key, "label": label, "value": str(value).strip()} for key, label, value in found
            if value not in (None, "") and str(value).strip()]


def form_address(url):
    """The address of a form on Smart's own sites; anything else is refused, so the signed-in session is
    never sent elsewhere."""
    if isinstance(url, str):
        parts, member = urlsplit(url), urlsplit(smart.MEMBER_SITE)
        hosts = {member.hostname, urlsplit(smart.PORTAL).hostname}
        if parts.scheme == member.scheme and parts.hostname in hosts and not parts.username:
            return url
    raise RequestError("url must be a form's address on the provider's own site.")


def _private_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.touch(mode=0o600)
    tmp.write_bytes(content)
    tmp.chmod(0o600)
    tmp.replace(path)


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def match_car(vehicles, car, cars_map):
    """The provider's vehicle for a caller's car: by the private map (car id -> rego), else by
    make and model."""
    rego = (cars_map or {}).get(str(car.get("id")))
    if rego:
        found = [v for v in vehicles if str(v.get("Rego_No", "")).upper() == rego.upper()]
    else:
        make, model = (car.get("make") or "").lower(), (car.get("model") or "").lower()
        found = [v for v in vehicles if make and model and make in str(v.get("Make", "")).lower()
                 and model in str(v.get("Model", "")).lower()] if make and model else []
    if len(found) != 1:
        raise RequestError(f"Can't tell which leased car the car {car.get('id')} ({car.get('name')}) is: "
                           f"add it to {CARS_FILE} as {{\"{car.get('id')}\": \"REGO\"}}.")
    return found[0]


PER_KM_WORDS = ("per km", "per kilometre", "kilometre", "ev charging", "home charging")


def _norm(text):
    return " ".join(str(text or "").lower().split())


def is_per_km_charging(description):
    """True when a benefit description names the EV home-charging cents-per-kilometre reimbursement
    ("EV charging", "home charging", "per km", "per kilometre" or "kilometre", any case). Smart's
    wording was not seen on a real transaction, so this is deliberately broad: fix it here."""
    text = _norm(description)
    if text == "fuel and ev charging":      # Smart's budget pool name, which holds ordinary claims too
        return False
    return any(word in text for word in PER_KM_WORDS)


def vehicle_car_ids(vehicles, cars, cars_map):
    """{Smart PropVehicleId: caller's car id}, found by running match_car for each of the caller's cars.
    A car that can't be matched, or a vehicle two cars both match, is left out."""
    found = {}
    for car in cars or []:
        try:
            vehicle = match_car(vehicles, car, cars_map)
        except RequestError:
            continue
        found.setdefault(vehicle["PropVehicleId"], []).append(car["id"])
    return {vid: ids[0] for vid, ids in found.items() if len(ids) == 1}


# Smart's name for a budget pool -> the protocol's key. A pool not listed here is left out.
BUDGET_POOLS = {"fuel and ev charging": "fuel_charging", "insurance": "insurance", "rego and ctp": "registration",
                "maintenance": "maintenance", "tyres": "tyres", "other running": "other"}


def budget_rows(vehicles, cars, cars_map):
    """The current FBT year's budget of each pool of each car's vehicle. A car that can't be matched, or a
    vehicle two cars both match, is left out."""
    matched = {}
    for car in cars or []:
        try:
            vehicle = match_car(vehicles, car, cars_map)
        except RequestError:
            continue
        matched.setdefault(id(vehicle), (vehicle, []))[1].append(car["id"])
    out = []
    for vehicle, ids in matched.values():
        if len(ids) != 1:
            continue
        read = smart.vehicle_budgets([vehicle])[0]
        start, end = read["fbt_year"]
        for pool in read["fbt_year_pools"]:
            key = BUDGET_POOLS.get(_norm(pool["pool"]))
            if key and pool["budget"] is not None:
                out.append({"car_id": ids[0], "pool": key, "yearly_amount": round(float(pool["budget"]), 2),
                            "fbt_year_start": start or None, "fbt_year_end": end or None})
    return out


def parse_day(value, name, default):
    if value in (None, ""):
        return default
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise RequestError(f"{name} must be YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise RequestError(f"{name} must be YYYY-MM-DD.") from None


def is_payment(trx):
    """Money paid out of a pool (TrxType 'payment', any case). 'deduction' rows are salary going in."""
    return _norm(trx.get("type")) == "payment"


def is_direct_payment(description):
    """A BenefitDescription starting "Registration Renewal Program" (any case): the provider pays the
    renewal on the member's behalf, with no claim made."""
    return _norm(description).startswith("registration renewal program")


def link_claim(claims, vehicle, trx):
    """The claim a transaction pays, or None. Only a 'payment' (is_payment) can link. A claim's window
    runs from the earliest ExpenseDate to the latest DatePaid of its lines (no DatePaid: no window, so
    nothing links). A payment links when it is on `vehicle`, its BenefitDescription equals one of the
    claim lines' BenefitName on that vehicle (case and spacing ignored; empty never matches) and its
    date is inside the window, ends included. Smart pays a claim in parts over several pay cycles,
    so this is a window, not one date. Two or more qualifying claims is ambiguous: None."""
    pool = _norm(trx.get("benefit"))
    if vehicle is None or not pool or not is_payment(trx):
        return None
    day = trx["date"]
    found = []
    for claim in claims:
        lines = [e for e in claim["expenses"] if e.get("vehicle_id") == vehicle]
        paid = [str(e["paid"])[:10] for e in lines if e.get("paid")]
        starts = [e["date"] for e in lines if e.get("date")]
        if (paid and starts and min(starts) <= day <= max(paid)
                and any(_norm(e.get("benefit")) == pool for e in lines)):
            found.append(claim)
    return found[0] if len(found) == 1 else None


def claim_rows(claims, car_ids):
    """One row per Smart claim expense line, for the caller to link expenses to."""
    out = []
    for c in claims:
        for e in c["expenses"]:
            paid = str(e.get("paid") or "")[:10]
            out.append({"provider_id": c["key"], "reference": c.get("reference"), "line_id": str(e.get("id")),
                        "date": e.get("date"), "amount": e.get("amount"), "approved_amount": e.get("to_be_paid"),
                        "status": e.get("status") or c.get("status"), "paid_date": paid or None,
                        "description": e.get("benefit"), "car_id": car_ids.get(e.get("vehicle_id"))})
    return out


def transaction_rows(transactions, claims, vehicles, car_ids):
    """The connector's view of Smart's transaction records (smart.transaction_records): the car, and the
    claim it pays (link_claim)."""
    by_rego = {str(v.get("Rego_No", "")).upper(): v.get("PropVehicleId") for v in vehicles}
    out = []
    for t in transactions:
        vehicle = t.get("vehicle_id") or by_rego.get(str(t.get("rego") or "").upper())
        claim = link_claim(claims, vehicle, {"date": t["date"], "type": t.get("type"), "benefit": t.get("benefit")})
        if claim:
            kind = "claim_payment"
        elif is_per_km_charging(t.get("benefit")) or is_per_km_charging(t.get("benefit_code")):
            kind = "per_km_charging"
        elif is_payment(t) and is_direct_payment(t.get("benefit")):
            kind = "direct_payment"
        else:
            kind = "other"
        out.append({"provider_id": t["key"], "date": t["date"], "amount": t["amount"], "gst": t["gst"],
                    "type": t["type"], "status": t["status"], "description": t["benefit"], "payee": t["payee"],
                    "kind": kind, "car_id": car_ids.get(vehicle),
                    "claim_provider_id": claim["key"] if claim else None,
                    "reference": claim["reference"] if claim else None})
    return out


def is_deduction(trx):
    """Salary taken for the package (TrxType 'deduction', any case): the opposite of a payment."""
    return _norm(trx.get("type")) == "deduction"


def deduction_rows(transactions, vehicles, car_ids):
    """The pay deductions among Smart's transaction records (smart.transaction_records), for the caller: one row
    per benefit per car per pay date, with the tax type Smart gives (None when it gives none) and the car."""
    by_rego = {str(v.get("Rego_No", "")).upper(): v.get("PropVehicleId") for v in vehicles}
    out = []
    for t in transactions:
        if not is_deduction(t):
            continue
        vehicle = t.get("vehicle_id") or by_rego.get(str(t.get("rego") or "").upper())
        out.append({"provider_id": t["key"], "date": t["date"], "amount": t["amount"], "gst": t["gst"],
                    "status": t["status"], "description": t["benefit"], "benefit_code": t["benefit_code"],
                    "tax_type": t["tax_type"], "car_id": car_ids.get(vehicle)})
    return out


def missing_fields(form, opts):
    """The fields the claim form wants that the expense doesn't give, for the caller to ask for."""
    out = []
    for field in form.get("Fields") or []:
        key, name = field.get("DBKey"), field.get("Name") or ""
        option = FIELD_OPTION.get(key)
        if key == "ExpenseProvider":
            option = "description" if "description" in name.lower() else "provider"
        if option and not opts.get(option) and not field.get("AllowNulls"):
            out.append({"key": option, "label": name, "type": "date" if key.endswith("Date") else "text"})
    return out


def invoice_file(invoice, folder):
    """The invoice the caller sent, written to a private temp file for upload."""
    if not isinstance(invoice, dict) or not invoice.get("data_base64"):
        raise RequestError("The provider needs the invoice: this expense has no invoice file to send.")
    name = Path(str(invoice.get("name") or "invoice.pdf")).name
    try:
        smart.receipt_kind(name)
    except smart.SmartError:
        raise RequestError(f"The invoice {name!r} is not a PDF or photo.") from None
    try:
        data = base64.b64decode(invoice["data_base64"], validate=True)
    except ValueError:
        raise RequestError("The invoice is not valid base64.") from None
    if len(data) > 10 * 1048576:
        raise RequestError("The invoice is over the provider's 10 MB limit.")
    path = Path(folder) / ("invoice" + Path(name).suffix.lower())
    old = os.umask(0o077)
    try:
        path.write_bytes(data)
    finally:
        os.umask(old)
    return path


# The protocol's name for each field Smart's renewal form lists (RegoStateFields' FieldKey).
RENEWAL_FIELDS = {"RegoReferenceNumber": "card_payment_ref", "BillerCode": "bpay_biller_code",
                  "ReferenceNumber": "bpay_ref", "CTPRegoAmountGST": "ctp_gst",
                  "RegoCustomerNumber": "customer_number", "LicenseNumber": "licence_number"}


def renewal_values(car, fields):
    """The caller's fields as Smart's renewal form names them -> (values, needs_fields). A notice prints its
    references with spaces, which Smart refuses."""
    values = {}
    for key, ours in RENEWAL_FIELDS.items():
        value = str(fields.get(ours) or "").strip()
        values[key] = value if key == "CTPRegoAmountGST" else "".join(value.split())
    wanted = [(f["FieldKey"], f.get("FieldLabel") or f["FieldKey"]) for f in car.get("RegoStateFields") or []
              if f.get("IsFieldRequired")]
    if car.get("RegoState") == "QLD":
        wanted.append(("LicenseNumber", "Driver licence number"))
    unknown = [label for key, label in wanted if key not in RENEWAL_FIELDS]
    if unknown:
        raise smart.SmartError("The provider's renewal form asks for something this connector doesn't know: "
                               + ", ".join(unknown) + ". Use the provider's own site.")
    need = [{"key": RENEWAL_FIELDS[key], "label": label, "type": "text"} for key, label in wanted if not values[key]]
    return values, need


# --- the Smart backend (integration: needs a real account) -----------------------------------

class SmartBackend:
    def __init__(self):
        self.job = threading.Lock()      # one job with Smart at a time
        self.signin_state = {"state": "idle"}
        self.signin_lock = threading.Lock()
        self.started = time.time()
        self.session_check = self._read_session_check()   # {at, valid}: the last conclusive check, or None

    def health(self):
        check = self.session_check or {}
        return {"ok": True, "provider": "Smartsalary", "session_saved": smart.STATE_FILE.is_file(),
                # what the last check found: True or False, and None until there has been one
                "session_valid": check.get("valid"), "session_checked_at": check.get("at"),
                "session_expires": self._session_expires(),
                "signin": dict(self.signin_state)}

    def profile(self):
        """The owner's details for filling in a form: read from Smart, or as last read while signed out."""
        try:
            with smart.api_session() as api:
                values = profile_values(api.get("/account", {}))
            if not values:
                raise smart.SmartError("Smart's account record has none of the expected details.")
            _private_write(PROFILE_FILE, json.dumps(values).encode())
        except smart.SmartError:
            values = _read_json(PROFILE_FILE)
            if not values:
                raise
        return {"ok": True, "provider": "Smartsalary", "values": values}

    def form(self, req):
        """The blank form at req["url"], a copy kept on disk; the kept copy (cached: true) when Smart can't
        give it now."""
        url = form_address(req.get("url"))
        stem = FORMS_DIR / hashlib.sha256(url.encode()).hexdigest()[:16]
        pdf_file, meta_file = stem.with_suffix(".pdf"), stem.with_suffix(".json")
        try:
            with smart.api_session() as api:
                status, _type, body, final = api.request("GET", url)
            form_address(final)
            if status != 200 or not body.startswith(b"%PDF-") or len(body) > MAX_FORM_BYTES:
                raise smart.SmartError(f"Smart gave no usable form (status {status}): check the form's address.")
            meta = {"sha256": hashlib.sha256(body).hexdigest(),
                    "fetched_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
            _private_write(pdf_file, body)
            _private_write(meta_file, json.dumps(meta).encode())
            cached = False
        except (smart.SmartError, RequestError, OSError) as exc:
            meta = _read_json(meta_file)
            if not meta or not pdf_file.is_file():
                if isinstance(exc, smart.SmartError):
                    raise
                raise smart.SmartError("The form couldn't be fetched from Smart.") from None
            smart.log("warn", "form_from_cache", reason=str(exc))
            body, cached = pdf_file.read_bytes(), True
        return {"ok": True, "name": unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or "form.pdf",
                "data_base64": base64.b64encode(body).decode(), "cached": cached, **meta}

    @staticmethod
    def _session_expires():
        """When the member-site login cookie (SSESS...) expires, ISO-8601 UTC: the latest if there are several.
        None when there is none, it ends with the browser session, or the file cannot be read."""
        try:
            cookies = json.loads(smart.STATE_FILE.read_text()).get("cookies", [])
            times = [c["expires"] for c in cookies if str(c.get("name", "")).startswith("SSESS")
                     and isinstance(c.get("expires"), (int, float)) and not isinstance(c["expires"], bool)
                     and c["expires"] > 0]
            return datetime.fromtimestamp(max(times), UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if times else None
        except (OSError, ValueError, AttributeError, TypeError, OverflowError):
            return None

    # -- Keeping the session outside the connector: the caller reads it with GET /v1/session and puts it back
    # with PUT /v1/session. It is as sensitive as the password: never logged, never in an error.

    def session_export(self, req):  # noqa: ARG002 - the router passes every job its body
        """The saved session as an opaque string. Touches nothing at Smart. The job lock is held so a sign-in
        saving it (Playwright writes the file in place, not by rename) is never read half-written."""
        with self.job:
            try:
                return {"ok": True, "session": smart.STATE_FILE.read_text()}
            except FileNotFoundError:
                raise smart.SignInNeeded("No session is saved: sign in.") from None

    @staticmethod
    def _checked_session(text):
        """The session text when it looks like a Playwright storage state, else RequestError (never echoing it)."""
        if not isinstance(text, str):
            raise RequestError("session must be a string.")
        if len(text.encode()) > MAX_SESSION_BYTES:
            raise RequestError(f"session is over {MAX_SESSION_BYTES} bytes.")
        try:
            data = json.loads(text)
        except ValueError:
            raise RequestError("session is not JSON.") from None
        cookies = data.get("cookies") if isinstance(data, dict) else None
        origins = data.get("origins") if isinstance(data, dict) else None
        if not isinstance(cookies, list) or len(cookies) > MAX_SESSION_COOKIES or not isinstance(origins, list) \
                or len(origins) > MAX_SESSION_ORIGINS:
            raise RequestError("session is not a saved browser session.")
        for cookie in cookies:
            if not isinstance(cookie, dict) or not all(isinstance(cookie.get(k), str)
                                                      for k in ("name", "value", "domain")):
                raise RequestError("session has a cookie without a name, value and domain.")
        return text

    def session_import(self, req):
        """Install a session the caller kept. Blocks for a running job; refused during a sign-in."""
        text = self._checked_session(req.get("session"))
        if self.signin_state.get("state") in ("starting", "code_needed", "checking"):
            raise RequestError("A sign-in is in progress.")
        with self.job:
            if self.signin_state.get("state") in ("starting", "code_needed", "checking"):
                raise RequestError("A sign-in is in progress.")
            path = smart.STATE_FILE
            smart.private_dir(path.parent)
            tmp = path.with_name(path.name + ".tmp")
            old = os.umask(0o077)
            try:
                tmp.write_text(text)
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            finally:
                os.umask(old)
            self.session_check = None   # the new session has not been checked
            self._session_check_file().unlink(missing_ok=True)
        smart.log("info", "session_imported")
        return {"ok": True}

    # -- The session check: opening the member site with the saved session proves Smart still accepts it, and
    # saves the cookies Smart renewed (the CLI's `check`; read-only at Smart). Once a day, from session_check_loop.

    @staticmethod
    def _session_check_file():
        return smart.STATE_DIR / "session-check.json"

    def _read_session_check(self):
        try:
            data = json.loads(self._session_check_file().read_text())
            datetime.fromisoformat(data["at"])
            return {"at": data["at"], "valid": data["valid"] if isinstance(data["valid"], bool) else None}
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _record_session_check(self, valid):
        self.session_check = {"at": smart._utc_now(), "valid": valid}
        path = self._session_check_file()
        smart.private_dir(path.parent)
        old = os.umask(0o077)
        try:
            path.write_text(json.dumps(self.session_check))
        finally:
            os.umask(old)

    def check_due_in(self, hours):
        """Seconds until the next session check is due: `hours` after the last one (kept across restarts), or a
        few minutes after the start when there has not been one."""
        if not self.session_check:
            return max(0, self.started + SESSION_CHECK_FIRST_SECONDS - time.time())
        last = datetime.fromisoformat(self.session_check["at"]).timestamp()
        return max(0, last + hours * 3600 - time.time())

    def check_session(self):
        """Ask Smart whether the saved session is still signed in. -> True when that was settled and recorded;
        False when it was not tried (nothing saved, a sign-in or a job in progress) or Smart could not be
        reached, which says nothing about the session."""
        if not smart.STATE_FILE.is_file() or self.signin_state.get("state") in ("starting", "code_needed", "checking"):
            return False
        if not self.job.acquire(blocking=False):
            return False
        try:
            with smart.api_session():
                pass
            valid = True
        except smart.SignInNeeded:
            valid = False
        except Exception as exc:  # noqa: BLE001 - an outage or a changed page is not an expired session
            smart.log("warn", "session_check_failed", error=type(exc).__name__)
            return False
        finally:
            self.job.release()
        self._record_session_check(valid)
        smart.log("info" if valid else "warn", "session_check", valid=valid,
                  expires=self._session_expires() or "none")
        return True

    def _prepare(self, req, folder):
        exp = parse_expense(req.get("expense"))
        receipt = invoice_file(req.get("invoice"), folder)
        cars_map = json.loads(CARS_FILE.read_text()) if CARS_FILE.is_file() else {}
        return exp, receipt, cars_map

    def _claim(self, req, send):
        with tempfile.TemporaryDirectory(prefix="smartclaim-") as folder:
            exp, receipt, cars_map = self._prepare(req, folder)
            code = smart.CLAIM_FORMS[exp["kind"]]
            with self.job, smart.api_session() as api:
                view = api.get(f"/packages/{api.package}/claims/view", {"page": 1, "start": 0, "limit": 25})
                car = match_car(view.get("Vehicles") or [], exp["car"], cars_map)
                _ctype, form = smart.find_form(view, code)
                need = missing_fields(form, exp["opts"])
                if need:
                    return {"ok": False, "error": "The claim form needs more details.", "needs_fields": need}
                lines = [exp["line"]]
                if code in smart.GST_CALCULATED and not exp["gst_given"]:
                    def calc(amount):
                        resp, answer = api.post(f"/packages/{api.package}/claims/GSTCalculation",
                                            {"TotalAmount": amount, "PolicyStartDate": exp["opts"]["start"],
                                             "VehicleId": car["PropVehicleId"]})
                        if not resp.ok or "GstAmount" not in answer:
                            raise smart.SmartError(f"The provider's GST calculator failed ({resp.status}: {resp.said}): "
                                                   "enter the GST.")
                        return answer
                    lines = smart.apply_gst_calculator(lines, [exp["text"]], calc)
                day = date.fromisoformat(exp["line"]["date"])
                span = {"startDate": (day - timedelta(days=60)).isoformat(),
                        "endDate": min(date.today(), day + timedelta(days=120)).isoformat()}
                recent = smart.claim_records(smart.fetch_pages(api.get, f"/packages/{api.package}/claims",
                                                               "claimsList", "totalRecord", span))
                dupes = smart.already_claimed({"claims": recent}, car["PropVehicleId"], lines)
                body = smart.build_claim(view, code, car["PropVehicleId"], lines, ["<invoice>"], exp["opts"])
                (line,) = body["ClaimExpense"]
                preview = {"ok": True, "provider": "Smartsalary", "kind": exp["kind"],
                           "car": f"{car['Make']} {car['Model']} ({car['Rego_No']})",
                           "amount": line["Amount"], "gst": line["GST"], "ex_gst": line["Subtotal"],
                           "fields": exp["opts"],
                           "summary": [f"{exp['kind'].title()} claim for the {car['Make']} {car['Model']}"
                                       f" ({car['Rego_No']})",
                                       f"{line.get('ExpenseDate', exp['line']['date'])}: ${line['Amount']:,.2f}"
                                       f" including GST ${line['GST']:,.2f}"],
                           "warnings": [f"Already claimed: {d} ${a:,.2f} in claim {r}." for d, a, r in dupes]}
                if not send:
                    return preview
                if dupes:
                    return {"ok": False, "error": preview["warnings"][0] + " Not sent again."}
                file_id = api.upload(receipt)
                body = smart.build_claim(view, code, car["PropVehicleId"], lines, [file_id], exp["opts"])
                resp, answer = api.post(f"/packages/{api.package}/claims", body)
                if not resp.ok or not answer.get("Id"):
                    raise smart.SmartError(f"The provider did not take the claim ({resp.status}): {resp.said}")
                smart._log_submitted({"claim_id": answer.get("Id"), "reference": answer.get("ReferenceNumber"),
                                      "kind": exp["kind"], "car": car["Rego_No"], "lines": lines,
                                      "options": exp["opts"], "garagebooks_expense": exp["id"]})
                return {"ok": True, "provider_id": str(answer["Id"]),
                        "reference": answer.get("ReferenceNumber") or str(answer["Id"]),
                        "status": "Submitted", "amount": line["Amount"]}

    def preview(self, req):
        return self._claim(req, send=False)

    def submit(self, req):
        return self._claim(req, send=True)

    def _renewal(self, req, send):
        """Smart's Registration Renewal Program: Smart pays the renewal. Preview only reads. The request carries
        no amount and no term: Smart takes both from the notice."""
        with tempfile.TemporaryDirectory(prefix="smartclaim-") as folder:
            if not isinstance(req.get("expense"), dict) or req["expense"].get("pool") != "registration":
                raise RequestError("A renewal request is only for a registration expense.")
            exp, notice, cars_map = self._prepare(req, folder)
            fields = req["expense"].get("fields") or {}
            with self.job, smart.api_session() as api:
                car = match_car(api.get(f"/packages/{api.package}/vehicles", {}), exp["car"], cars_map)
                where = f"/packages/{api.package}/vehicles/{car['PropVehicleId']}/regoRenewalRequest"
                current = api.get(where, {})
                warnings = (["A renewal is already in progress for this car: " + str(current.get("Message") or "")]
                            if current.get("Success") else [])
                values, need = renewal_values(car, fields)
                if need:
                    return {"ok": False, "error": "The renewal request needs more details.", "needs_fields": need}
                body = smart.build_rego_renewal(car, values, "<notice>", None)
                due = str(car.get("RegoExpiryDate") or "")[:10]
                name = f"{car['Make']} {car['Model']} ({car['Rego_No']})"
                amount = exp["line"]["amount"]
                if not send:
                    return {"ok": True, "provider": "Smartsalary", "kind": "registration renewal", "car": name,
                            "summary": [f"Ask Smartsalary to renew the {car.get('RegoState')} registration of the {name}",
                                        f"Smart's record has the registration due {due}",
                                        "Smart takes the amount and the registration term from the notice: the "
                                        "request carries neither",
                                        "No safety certificate is attached: if the car needs one, use Smart's own site"],
                            "warnings": warnings, "declaration": smart.REGO_DECLARATION}
                if warnings:
                    return {"ok": False, "error": warnings[0] + " Not sent again."}
                body = smart.build_rego_renewal(car, values, api.upload(notice), None)
                resp, answer = api.post(where, body)
                answer = answer if isinstance(answer, dict) else {}
                if not resp.ok or answer.get("Success") is False:
                    raise smart.SmartError(f"The provider did not take the renewal request ({resp.status}): {resp.said}")
                message = str(answer.get("DisplayMessage") or answer.get("Message") or "")
                # Sent: nothing from here on may turn it into a failure, or it could be sent twice.
                smart._log_submitted({"rego_renewal": car["Rego_No"], "due": due, "answer": message,
                                      "garagebooks_expense": exp["id"]})
                return {"ok": True, "provider_id": f"renewal-{car['PropVehicleId']}-{due}", "reference": None,
                        "status": "Renewal requested", "amount": amount, "message": message}

    def renewal_preview(self, req):
        return self._renewal(req, send=False)

    def renewal_submit(self, req):
        return self._renewal(req, send=True)

    def status(self, req):
        ids = [str(i) for i in req.get("provider_ids") or []]
        if not ids:
            raise RequestError("provider_ids is empty.")
        with self.job, smart.api_session() as api:
            span = {"startDate": (date.today() - timedelta(days=3 * 365)).isoformat(),
                    "endDate": date.today().isoformat()}
            rows = smart.fetch_pages(api.get, f"/packages/{api.package}/claims", "claimsList", "totalRecord", span)
        found = {str(r.get("Id")): r for r in rows}
        claims = []
        for pid in ids:
            r = found.get(pid)
            if not r:
                claims.append({"provider_id": pid, "status": None, "error": "not found"})
                continue
            expenses = r.get("Expenses") or []
            paid = [e.get("DatePaid") for e in expenses if e.get("DatePaid")]
            claims.append({"provider_id": pid, "reference": r.get("ReferenceNumber"), "status": r.get("ClaimStatus"),
                           "approved_amount": round(sum(e.get("AmountToBePaid") or 0 for e in expenses), 2),
                           "paid_date": max(paid)[:10] if paid else None})
        return {"ok": True, "claims": claims}

    def transactions(self, req):
        """Smart's transactions for a span, read live (nothing is written to history.json)."""
        start = parse_day(req.get("since"), "since", date.today() - timedelta(days=365 * 3))
        end = parse_day(req.get("to"), "to", date.today())
        if start > end:
            raise RequestError("since is after to.")
        cars = req.get("cars")
        if cars is not None and (not isinstance(cars, list) or not all(isinstance(c, dict) for c in cars)):
            raise RequestError("cars must be a list of {id, name, make, model}.")
        span = {"startDate": start.isoformat(), "endDate": end.isoformat()}
        cars_map = json.loads(CARS_FILE.read_text()) if CARS_FILE.is_file() else {}
        with self.job, smart.api_session() as api:
            trx = smart.fetch_pages(api.get, f"/packages/{api.package}/transactions", "TransactionsList",
                                    "TotalRecords", span)
            claims = smart.fetch_pages(api.get, f"/packages/{api.package}/claims", "claimsList", "totalRecord", span)
            view = api.get(f"/packages/{api.package}/claims/view", {"page": 1, "start": 0, "limit": 25})
        vehicles = view.get("Vehicles") or []
        records, car_ids = smart.claim_records(claims), vehicle_car_ids(vehicles, cars, cars_map)
        return {"ok": True, "provider": "Smartsalary",
                "transactions": transaction_rows(smart.transaction_records(trx), records, vehicles, car_ids),
                "claims": claim_rows(records, car_ids)}

    def deductions(self, req):
        """The salary Smart took for the package over a span: each benefit's deduction per car and pay date, and
        the pre-tax and post-tax totals of each pay date. Read live, nothing is written."""
        start = parse_day(req.get("since"), "since", date.today() - timedelta(days=365 * 3))
        end = parse_day(req.get("to"), "to", date.today())
        if start > end:
            raise RequestError("since is after to.")
        cars = req.get("cars")
        if cars is not None and (not isinstance(cars, list) or not all(isinstance(c, dict) for c in cars)):
            raise RequestError("cars must be a list of {id, name, make, model}.")
        span = {"startDate": start.isoformat(), "endDate": end.isoformat()}
        cars_map = json.loads(CARS_FILE.read_text()) if CARS_FILE.is_file() else {}
        balances = {"BalancesList": []}
        with self.job, smart.api_session() as api:
            trx = smart.fetch_pages(api.get, f"/packages/{api.package}/transactions", "TransactionsList",
                                    "TotalRecords", span, also=balances)
            view = api.get(f"/packages/{api.package}/claims/view", {"page": 1, "start": 0, "limit": 25})
        vehicles = view.get("Vehicles") or []
        return {"ok": True, "provider": "Smartsalary",
                "deductions": deduction_rows(smart.transaction_records(trx), vehicles,
                                             vehicle_car_ids(vehicles, cars, cars_map)),
                "daily": smart.daily_deductions(balances["BalancesList"])}

    def budgets(self, req):
        """Each car's yearly budget pools as Smart holds them now (it changes them during a lease). Read live,
        nothing is written."""
        cars = req.get("cars")
        if cars is not None and (not isinstance(cars, list) or not all(isinstance(c, dict) for c in cars)):
            raise RequestError("cars must be a list of {id, name, make, model}.")
        cars_map = json.loads(CARS_FILE.read_text()) if CARS_FILE.is_file() else {}
        with self.job, smart.api_session() as api:
            vehicles = api.get(f"/packages/{api.package}/vehicles", {})
        return {"ok": True, "provider": "Smartsalary", "budgets": budget_rows(vehicles or [], cars, cars_map)}

    def balance(self, req):  # noqa: ARG002 - the router passes every job its body
        """What Smart says can be reimbursed now, read live. Also the caller's way to find out whether the saved
        session still works: a lapsed one answers `needs: signin`."""
        with self.job, smart.api_session() as api:
            dash = api.get(f"/packages/{api.package}/dashboard", {"page": 1, "start": 0, "limit": 25})
        found = smart.dashboard_balances(dash)
        return {"ok": True, "provider": "Smartsalary", "available_reimbursement": found["available_reimbursement"],
                "next_deduction_date": found["next_deduction_date"]}

    def signin(self, req):
        channel = req.get("channel", "sms")
        if channel not in ("sms", "email"):
            raise RequestError("channel must be sms or email.")
        with self.signin_lock:
            if self.signin_state["state"] in ("starting", "code_needed", "checking"):
                return {"ok": True, **self.signin_state}
            self.signin_state = {"state": "starting"}
        threading.Thread(target=self._signin_thread, args=(channel,), daemon=True).start()
        return {"ok": True, "state": "starting"}

    def _signin_thread(self, channel="sms"):
        code_path = smart.private_dir(smart.STATE_DIR) / "code"

        def ask(prompt):
            smart.log("info", "signin_waiting_for_code")
            # `since`: when the code was asked for. A caller that finds the code itself (in a mailbox,
            # say) takes only messages after it, then sends the digits to POST /v1/signin/code.
            self.signin_state = {"state": "code_needed", "since": smart._utc_now(),
                                 "message": f"Enter the code the provider sent by {'email' if channel == 'email' else 'SMS'}."}
            return smart.code_waiter(code_path, fetch_note=None, timeout_s=600, say=lambda m: None)(prompt)

        try:
            username, password = smart.portal_login("auto")
            with self.job:
                smart.http_signin(username, password, ask, say=lambda m: None, channel=channel)
            self._record_session_check(True)
            self.signin_state = {"state": "signed_in"}
        except Exception as exc:  # noqa: BLE001 - reported through health/signin state
            smart.log("error", "signin_aborted", error=type(exc).__name__)  # http_signin logged its own why
            self.signin_state = {"state": "failed", "error": str(exc) if isinstance(exc, smart.SmartError)
                                 else type(exc).__name__}

    def signin_code(self, req):
        code = str(req.get("code") or "").strip()
        if not re.fullmatch(r"\d{4,8}", code):
            raise RequestError("code must be the digits the provider sent.")
        if self.signin_state.get("state") != "code_needed":
            raise RequestError("No sign-in is waiting for a code.")
        smart.log("info", "signin_code_received")  # that one arrived, never its digits
        path = smart.private_dir(smart.STATE_DIR) / "code"
        old = os.umask(0o077)
        try:
            path.write_text(code + "\n")
        finally:
            os.umask(old)
        self.signin_state = {"state": "checking"}
        return {"ok": True, "state": "checking"}


# --- signed-token authorisation -------------------------------------------------------------

def _b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def key_id(public_key):
    """The kid: the RFC 7638 JWK thumbprint of a public key. P-384: SHA-384 of the EC form; Ed25519: SHA-256 of the
    OKP form (RFC 8037)."""
    if isinstance(public_key, ec.EllipticCurvePublicKey):
        numbers = public_key.public_numbers()
        x, y = (_b64u(n.to_bytes(48, "big")) for n in (numbers.x, numbers.y))
        return _b64u(hashlib.sha384(f'{{"crv":"P-384","kty":"EC","x":"{x}","y":"{y}"}}'.encode()).digest())
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    canonical = b'{"crv":"Ed25519","kty":"OKP","x":"' + _b64u(raw).encode() + b'"}'
    return _b64u(hashlib.sha256(canonical).digest())


def key_alg(public_key):
    """The JWS algorithm a key verifies: ES384 for a P-384 key, EdDSA for Ed25519, None for anything else."""
    if isinstance(public_key, ec.EllipticCurvePublicKey) and isinstance(public_key.curve, ec.SECP384R1):
        return "ES384"
    return "EdDSA" if isinstance(public_key, Ed25519PublicKey) else None


def load_keys(directory):
    """{kid: public key} for each *.pub (PEM, P-384 or Ed25519) in the directory. A file that is empty, not
    a key or of another kind is skipped with a warning naming the file, never its content. Retire a key by deleting
    its file."""
    keys = {}
    directory = Path(directory)
    if not directory.is_dir():
        return keys
    for path in sorted(directory.glob("*.pub")):
        try:
            key = serialization.load_pem_public_key(path.read_bytes())
        except (ValueError, TypeError, OSError):
            key = None
        if key_alg(key) is None:
            sys.stderr.write(f"[WARN] {path.name}: not a P-384 or Ed25519 public key (PEM), skipped\n")
            continue
        if key_alg(key) == "EdDSA":
            sys.stderr.write(f"[WARN] {path.name}: an Ed25519 key, which the ISM does not approve: "
                             "replace it with a P-384 key and delete this file\n")
        keys[key_id(key)] = key
    return keys


class TokenVerifier:
    """Checks a signed JWT; each accepted jti is remembered until its exp so it works once."""

    RELOAD_EVERY = 10   # seconds: the least between two looks at the keys folder

    def __init__(self, keys, now=time.time, reload=None):
        """`reload`: a function giving the folder's keys again, tried when a token names a kid not known, so a key
        added while the connector runs works without a restart (never more than once per RELOAD_EVERY, and an empty
        answer is ignored). A revoked key is dropped by the next reload; to revoke at once, restart."""
        self.keys = dict(keys)
        self.reload, self.reloaded = reload, 0.0
        self.now = now
        self.seen = {}  # jti -> exp
        self.lock = threading.Lock()

    def _reloaded_key(self, kid):
        """The key for a kid not known, after looking at the folder again (rate limited), else None."""
        if self.reload is None or not isinstance(kid, str):
            return None
        with self.lock:
            now = self.now()
            if now - self.reloaded < self.RELOAD_EVERY:
                return self.keys.get(kid)
            self.reloaded = now
            fresh = self.reload()
            if fresh:
                self.keys = dict(fresh)
            return self.keys.get(kid)

    def verify(self, token):
        """True when the token is valid and fresh; False for anything else (no reasons leak)."""
        try:
            header = jwt.get_unverified_header(token)
            key = self.keys.get(header.get("kid")) or self._reloaded_key(header.get("kid"))
            alg = key_alg(key)
            if key is None or alg is None or header.get("alg") != alg:   # the key decides the algorithm, never the token
                return False
            claims = jwt.decode(token, key, algorithms=[alg], audience=JWT_AUDIENCE, issuer=JWT_ISSUER,
                                leeway=JWT_LEEWAY, options={"require": ["exp", "iat", "jti"]})
            exp, iat, jti = claims["exp"], claims["iat"], claims["jti"]
            if (not isinstance(exp, (int, float)) or not isinstance(iat, (int, float))
                    or not isinstance(jti, str) or not jti):
                return False
            now = self.now()
            if exp - iat > JWT_MAX_LIFETIME or iat > now + JWT_LEEWAY:
                return False
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            return False
        with self.lock:
            self.seen = {j: e for j, e in self.seen.items() if e + JWT_LEEWAY > now}
            if jti in self.seen:
                return False
            self.seen[jti] = exp
        return True


# --- HTTP ----------------------------------------------------------------------------------

def make_server(address, token, backend, keys=None, reload_keys=None):
    """`keys` is {kid: public key} for signed tokens. `token` is the legacy shared bearer token(s):
    None, one string or a list (the live one plus, say, a dev stack's), accepted with a warning.
    At least one of the two is needed."""
    tokens = [] if not token else ([token] if isinstance(token, str) else list(token))
    if any(not t or len(t) < 32 for t in tokens):
        raise ValueError("The connector token must be at least 32 characters.")
    if not tokens and not keys:
        raise ValueError("The connector needs at least one public key or a legacy token.")
    expected = [f"Bearer {t}".encode() for t in tokens]
    verifier = TokenVerifier(keys or {}, reload=reload_keys)

    class Handler(BaseHTTPRequestHandler):
        server_version = "claims-connector/1"

        def log_message(self, fmt, *args):  # http.server's own line: replaced by the one in _send
            pass

        def _send(self, status, body, headers=None):
            path = self.path.split("?")[0]  # never the query, never a body or a header
            smart.log("debug" if path == "/healthz" else "info", "request", method=self.command, path=path,
                      status=status, ms=round((time.monotonic() - self._started) * 1000))
            data = json.dumps(body).encode()
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorised(self):
            """None when authorised, else the WWW-Authenticate challenge to send with the 401."""
            header = self.headers.get("Authorization") or ""
            if not header:
                return "Bearer"
            given = header.encode()
            if any([hmac.compare_digest(given, e) for e in expected]):  # no early exit
                smart.log("warn", "legacy_token_used", path=self.path.split("?")[0])
                return None
            scheme, _, jwt_part = header.partition(" ")
            if scheme == "Bearer" and verifier.verify(jwt_part.strip()):
                return None
            return 'Bearer error="invalid_token"'

        def _route(self, method):
            self._started = time.monotonic()
            if method == "GET" and self.path.split("?")[0] == "/healthz":  # container health check
                return self._send(200, {"ok": True})
            challenge = self._authorised()
            if challenge:
                smart.log("warn", "auth_failed", path=self.path.split("?")[0], client=self.client_address[0],
                          reason="no_credentials" if challenge == "Bearer" else "invalid_token")
                return self._send(401, {"ok": False, "error": "unauthorised"}, {"WWW-Authenticate": challenge})
            routes = {("GET", "/v1/health"): "health", ("GET", "/v1/profile"): "profile",
                      ("POST", "/v1/form"): "form", ("POST", "/v1/preview"): "preview",
                      ("POST", "/v1/submit"): "submit", ("POST", "/v1/status"): "status",
                      ("POST", "/v1/transactions"): "transactions", ("POST", "/v1/deductions"): "deductions",
                      ("POST", "/v1/budgets"): "budgets",
                      ("POST", "/v1/renewal/preview"): "renewal_preview",
                      ("POST", "/v1/renewal/submit"): "renewal_submit",
                      ("POST", "/v1/signin"): "signin", ("POST", "/v1/signin/code"): "signin_code",
                      ("GET", "/v1/balance"): "balance",
                      ("GET", "/v1/session"): "session_export", ("PUT", "/v1/session"): "session_import"}
            name = routes.get((method, self.path.split("?")[0]))
            if not name:
                return self._send(404, {"ok": False, "error": "no such endpoint"})
            req = {}
            if method in ("POST", "PUT"):
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    return self._send(413, {"ok": False, "error": "request too large"})
                try:
                    req = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self._send(400, {"ok": False, "error": "body is not JSON"})
                if not isinstance(req, dict):
                    return self._send(400, {"ok": False, "error": "body must be a JSON object"})
            if name == "submit" and req.get("confirm") is not True:
                return self._send(400, {"ok": False, "error": "submit needs \"confirm\": true"})
            if name == "renewal_submit" and not (req.get("confirm") is True and req.get("accept_declaration") is True):
                return self._send(400, {"ok": False, "error": "a renewal needs \"confirm\": true and "
                                                              "\"accept_declaration\": true"})
            try:
                no_body = name in ("health", "profile")
                answer = getattr(backend, name)() if no_body else getattr(backend, name)(req)
            except RequestError as exc:
                smart.log("warn", "bad_request", job=name, reason=str(exc))
                return self._send(400, {"ok": False, "error": str(exc)})
            except smart.SignInNeeded as exc:
                smart.log("warn", "signin_needed", job=name)
                return self._send(409, {"ok": False, "error": str(exc), "needs": "signin"})
            except smart.SmartError as exc:
                smart.log("warn", "job_failed", job=name, reason=str(exc))
                return self._send(502, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 - never a traceback to the caller
                smart.log("error", "job_error", job=name, error=type(exc).__name__, reason=str(exc))
                return self._send(500, {"ok": False, "error": f"connector error ({type(exc).__name__})"})
            if name in ("submit", "renewal_submit") and answer.get("ok"):
                smart.log("info", "claim_submitted", reference=answer.get("reference"))
            elif not answer.get("ok", True):
                smart.log("warn", "job_refused", job=name, needs_fields=bool(answer.get("needs_fields")),
                          reason=answer.get("error") or None)
            status = 200 if answer.get("ok", True) else (422 if answer.get("needs_fields") else 502)
            return self._send(status, answer)

        def do_GET(self):  # noqa: N802 - http.server's naming
            self._route("GET")

        def do_POST(self):  # noqa: N802 - http.server's naming
            self._route("POST")

        def do_PUT(self):  # noqa: N802 - http.server's naming
            self._route("PUT")

    return ThreadingHTTPServer(address, Handler)


def session_check_loop(backend, hours, sleep=time.sleep):
    """Check the saved session about every `hours` hours, for ever (a daemon thread). A check that could not be
    settled (Smart down, a job running) is tried again in the hour. `hours` of 0 or less turns it off."""
    while hours > 0:
        wait = backend.check_due_in(hours)
        if wait > 0:
            sleep(min(wait, 3600))          # short sleeps, so a changed clock is noticed
        elif not backend.check_session():
            sleep(3600)


def read_token(token_file, command, run=None, required=True):
    """The legacy bearer token; if its file is missing (tmpfs after a reboot) and a command is configured
    (SMART_CONNECTOR_TOKEN_CMD), run it once to recreate the file. Missing: None when not `required`."""
    token_file = Path(token_file)
    if not token_file.is_file() and command:
        run = run or (lambda argv: subprocess.run(argv, check=True, timeout=120))  # nosec B603 - owner's own command
        run(shlex.split(command))
    if not token_file.is_file() and not required:
        return None
    if not token_file.is_file():
        raise SystemExit(f"No connector token in {token_file}: create it, or set SMART_CONNECTOR_TOKEN_CMD to a "
                         "command that writes it.")
    return token_file.read_text().strip()


def read_extra_tokens(path):
    """Further accepted bearer tokens, one file (optional): lets a dev stack have its own token,
    revocable by deleting its file, without touching the live one."""
    path = Path(path)
    if not path.is_file():
        return []
    token = path.read_text().strip()
    if len(token) < 32:
        raise SystemExit(f"The token in {path} must be at least 32 characters.")
    return [token]


def start_line(bind, port):
    """The line logged at start. The image's own digest can't be known from inside it, so this
    names the commit it was built from (CI sets SMART_REVISION); deploy.sh prints the digest."""
    return f"Claims connector on http://{bind}:{port}/v1/ (revision {os.environ.get('SMART_REVISION') or 'unknown'})"


def default_bind():
    """This machine only: a container sets SMART_CONNECTOR_BIND to be reachable."""
    return os.environ.get("SMART_CONNECTOR_BIND", "127.0.0.1")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Claims connector for Smart, backed by smart.py.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--bind", default=default_bind(),
                       help="address to listen on (default: this machine only)")
    serve.add_argument("--port", type=int, default=int(os.environ.get("SMART_CONNECTOR_PORT", "8765")))
    args = parser.parse_args(argv)
    keys_dir = os.environ.get("SMART_CONNECTOR_KEYS_DIR", KEYS_DIR_DEFAULT)
    keys = load_keys(keys_dir)
    token = read_token(TOKEN_FILE, os.environ.get("SMART_CONNECTOR_TOKEN_CMD", ""), required=False)
    extra = read_extra_tokens(os.environ.get("SMART_CONNECTOR_EXTRA_TOKEN_FILE", "/secrets/connector-token-dev"))
    smart.set_log_level(os.environ.get("SMART_LOG_LEVEL", "info"))
    legacy = [t for t in [token, *extra] if t]
    if not keys and not legacy:
        raise SystemExit("No caller public keys (*.pub in SMART_CONNECTOR_KEYS_DIR) and no legacy token file: "
                         "add a key and restart.")
    if legacy:
        print("[WARN] legacy shared token enabled: switch the caller to a signed token, then remove the file",
              file=sys.stderr)
    backend = SmartBackend()
    hours = float(os.environ.get("SMART_SESSION_CHECK_HOURS", "24"))
    threading.Thread(target=session_check_loop, args=(backend, hours), daemon=True, name="session-check").start()
    httpd = make_server((args.bind, args.port), legacy, backend, keys=keys, reload_keys=lambda: load_keys(keys_dir))
    print(start_line(args.bind, args.port), file=sys.stderr)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
