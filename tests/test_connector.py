"""Unit tests for smartsalary/connector.py: the claims-connector service GarageBooks calls.
Stdlib only, no Smart account: the Smart side is a fake backend.
python3 -m pytest tests/test_smartsalary_connector.py"""

import base64
import contextlib
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import connector  # noqa: E402
import smart  # noqa: E402

TOKEN = "t" * 40
EXPENSE = {"id": 41, "car": {"id": 1001, "name": "Family car", "make": "Tesla", "model": "Model Y"},
           "pool": "fuel_charging", "category": "Fuel", "date": "2026-11-10", "amount": 85.40,
           "vendor": "Example Fuel", "notes": "", "fields": {}}
INVOICE = {"name": "receipt.pdf", "content_type": "application/pdf",
           "data_base64": base64.b64encode(b"%PDF-1.4 dummy").decode()}


# --- mapping a GarageBooks expense to a Smart claim ------------------------------------------

@pytest.mark.parametrize("pool, kind", [("fuel_charging", "fuel"), ("tyres", "tyres"), ("insurance", "insurance"),
                                         ("registration", "rego"), ("maintenance", "maintenance"),
                                         ("other", "other")])
def test_pool_to_kind(pool, kind):
    assert connector.claim_kind(pool) == kind


@pytest.mark.parametrize("pool", ["lease", None, "nonsense"])
def test_unclaimable_pools(pool):
    with pytest.raises(connector.RequestError, match="pool"):
        connector.claim_kind(pool)


def test_parse_expense_validates_and_builds_a_line():
    exp = connector.parse_expense(EXPENSE)
    assert exp["line"] == {"date": "2026-11-10", "amount": 85.40, "gst": 7.76}
    assert exp["kind"] == "fuel" and exp["gst_given"] is False


def test_parse_expense_takes_a_given_gst_and_fields():
    exp = connector.parse_expense(dict(EXPENSE, pool="maintenance",
                                       fields={"gst": "30.00", "description": "Service", "bogus": "x"}))
    assert exp["line"]["gst"] == 30.0 and exp["gst_given"] is True
    assert exp["opts"] == {"description": "Service", "provider": "Example Fuel"}  # provider from the vendor


@pytest.mark.parametrize("change, message", [
    ({"amount": -5}, "amount"), ({"amount": "abc"}, "amount"), ({"date": "10/11/2026"}, "date"),
    ({"car": None}, "car"), ({"id": None}, "id"),
])
def test_parse_expense_rejects_bad_input(change, message):
    with pytest.raises(connector.RequestError, match=message):
        connector.parse_expense(dict(EXPENSE, **change))


def test_parse_expense_defaults_description_and_provider_from_vendor_and_notes():
    exp = connector.parse_expense(dict(EXPENSE, pool="maintenance", vendor="Example Garage", notes="Annual service"))
    assert exp["opts"] == {"provider": "Example Garage", "description": "Annual service"}


VEHICLES = [{"PropVehicleId": 3, "Rego_No": "ABC12D", "Make": "Tesla", "Model": "Model Y", "VehicleStatus": "Active"},
            {"PropVehicleId": 4, "Rego_No": "XYZ98A", "Make": "Skoda", "Model": "Octavia", "VehicleStatus": "Active"}]


def test_match_car_by_make_and_model_or_the_map():
    assert connector.match_car(VEHICLES, EXPENSE["car"], {})["PropVehicleId"] == 3
    assert connector.match_car(VEHICLES, {"id": 1002, "name": "Other", "make": None, "model": None},
                               {"1002": "XYZ98A"})["PropVehicleId"] == 4
    with pytest.raises(connector.RequestError, match="cars.json"):
        connector.match_car(VEHICLES, {"id": 7, "name": "Ute", "make": "Ford", "model": "Ranger"}, {})


def test_missing_fields_lists_what_the_form_still_needs():
    form = {"Fields": [{"Name": "Provider", "DBKey": "ExpenseProvider"}, {"Name": "Policy number", "DBKey": "ExpenseNumber"},
                       {"Name": "Policy start date", "DBKey": "PolicyStartDate"},
                       {"Name": "Date of Payment", "DBKey": "ExpenseDate"}, {"Name": "GST", "DBKey": "GST"}]}
    assert connector.missing_fields(form, {"provider": "Insurer"}) == [
        {"key": "policy_number", "label": "Policy number", "type": "text"},
        {"key": "start", "label": "Policy start date", "type": "date"}]


def test_invoice_file_is_decoded_into_a_private_temp_file(tmp_path):
    path = connector.invoice_file(INVOICE, tmp_path)
    assert path.read_bytes() == b"%PDF-1.4 dummy" and path.suffix == ".pdf"
    with pytest.raises(connector.RequestError, match="invoice"):
        connector.invoice_file(None, tmp_path)
    with pytest.raises(connector.RequestError, match="invoice"):
        connector.invoice_file(dict(INVOICE, name="x.docx"), tmp_path)


# --- the HTTP service, against a fake backend ------------------------------------------------

class FakeBackend:
    def __init__(self):
        self.calls = []

    def health(self):
        return {"ok": True, "provider": "Example", "signed_in": True}

    def preview(self, req):
        self.calls.append(("preview", req["expense"]["id"]))
        return {"ok": True, "summary": ["line"], "warnings": []}

    def submit(self, req):
        self.calls.append(("submit", req["expense"]["id"]))
        return {"ok": True, "provider_id": "9", "reference": "R9", "status": "Submitted"}

    def status(self, req):
        return {"ok": True, "claims": [{"provider_id": i, "status": "Paid"} for i in req["provider_ids"]]}

    def transactions(self, req):
        if req.get("since") == "bad":
            raise connector.RequestError("since must be YYYY-MM-DD.")
        if req.get("expired"):
            raise smart.SignInNeeded("Sign in again.")
        return {"ok": True, "transactions": [], "seen": req}

    def deductions(self, req):
        if req.get("expired"):
            raise smart.SignInNeeded("Sign in again.")
        return {"ok": True, "deductions": [], "daily": [], "seen": req}

    def budgets(self, req):
        if req.get("expired"):
            raise smart.SignInNeeded("Sign in again.")
        return {"ok": True, "budgets": [], "seen": req}

    def balance(self, req):
        if FakeBackend.expired:
            raise smart.SignInNeeded("Sign in again.")
        return {"ok": True, "available_reimbursement": 500.0}

    expired = False

    def signin(self, req):
        return {"ok": True, "state": "code_needed"}

    def signin_code(self, req):
        return {"ok": True, "state": "checking"}

    def session_export(self, req):
        if getattr(self, "no_session", False):
            raise smart.SignInNeeded("No session is saved: sign in.")
        return {"ok": True, "session": "opaque"}

    def profile(self):
        return {"ok": True, "values": []}

    def form(self, req):
        self.calls.append(("form", req.get("url")))
        return {"ok": True, "name": "form.pdf"}

    def session_import(self, req):
        self.calls.append(("session_import", req.get("session")))
        if req.get("session") == "bad":
            raise connector.RequestError("session is not valid.")
        return {"ok": True}


@pytest.fixture
def server():
    backend = FakeBackend()
    httpd = connector.make_server(("127.0.0.1", 0), TOKEN, backend)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", backend
    httpd.shutdown()


def call(url, path, body=None, token=TOKEN, method=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def test_health_needs_the_token(server):
    url, _ = server
    assert call(url, "/v1/health")[0] == 200
    assert call(url, "/v1/health", token="wrong")[0] == 401


def test_preview_and_submit_reach_the_backend(server):
    url, backend = server
    body = {"expense": EXPENSE, "invoice": INVOICE}
    assert call(url, "/v1/preview", body) == (200, {"ok": True, "summary": ["line"], "warnings": []})
    assert call(url, "/v1/submit", dict(body, confirm=True))[1]["reference"] == "R9"
    assert backend.calls == [("preview", 41), ("submit", 41)]


def test_submit_needs_confirm(server):
    url, backend = server
    status, answer = call(url, "/v1/submit", {"expense": EXPENSE, "invoice": INVOICE})
    assert status == 400 and "confirm" in answer["error"] and backend.calls == []


def test_unknown_path_and_bad_json(server):
    url, _ = server
    assert call(url, "/v1/nothing", {})[0] == 404
    req = urllib.request.Request(url + "/v1/preview", data=b"{not json", method="POST",
                                 headers={"Authorization": f"Bearer {TOKEN}"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400


def test_status_passes_ids(server):
    url, _ = server
    assert call(url, "/v1/status", {"provider_ids": ["9"]})[1]["claims"] == [{"provider_id": "9", "status": "Paid"}]


def test_short_token_refused():
    with pytest.raises(ValueError):
        connector.make_server(("127.0.0.1", 0), "short", FakeBackend())


def test_extra_tokens_are_accepted_and_others_refused():
    extra = "d" * 40
    httpd = connector.make_server(("127.0.0.1", 0), [TOKEN, extra], FakeBackend())
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert call(url, "/v1/status", {"provider_ids": ["9"]}, token=extra)[0] == 200
        assert call(url, "/v1/status", {"provider_ids": ["9"]}, token="e" * 40)[0] == 401
    finally:
        httpd.shutdown()


def test_extra_token_file_is_optional_and_a_short_one_refused(tmp_path):
    assert connector.read_extra_tokens(tmp_path / "missing") == []
    f = tmp_path / "dev"
    f.write_text("d" * 40 + "\n")
    assert connector.read_extra_tokens(f) == ["d" * 40]
    f.write_text("short\n")
    with pytest.raises(SystemExit):
        connector.read_extra_tokens(f)


def test_start_line_names_the_revision(monkeypatch):
    monkeypatch.setenv("SMART_REVISION", "abc1234")
    assert "revision abc1234" in connector.start_line("0.0.0.0", 8765)
    monkeypatch.delenv("SMART_REVISION")
    assert "revision unknown" in connector.start_line("0.0.0.0", 8765)


def test_errors_from_the_provider_come_back_as_json(server):
    url, backend = server
    backend.preview = lambda req: (_ for _ in ()).throw(smart.SmartError("Smart said no"))
    status, answer = call(url, "/v1/preview", {"expense": EXPENSE, "invoice": INVOICE})
    assert status == 502 and answer == {"ok": False, "error": "Smart said no"}


# --- the token file: recreated by a configured command when tmpfs lost it ---------------------

def test_read_token_runs_the_command_when_the_file_is_missing(tmp_path):
    token_file = tmp_path / "token"
    calls = []

    def run(argv):
        calls.append(argv)
        token_file.write_text("x" * 64 + "\n")

    assert connector.read_token(token_file, "render-token --quiet", run=run) == "x" * 64
    assert calls == [["render-token", "--quiet"]]
    assert connector.read_token(token_file, "render-token", run=run) == "x" * 64 and len(calls) == 1


def test_read_token_without_file_or_command_says_how(tmp_path):
    with pytest.raises(SystemExit, match="SMART_CONNECTOR_TOKEN_CMD"):
        connector.read_token(tmp_path / "token", "", run=None)


def test_healthz_needs_no_token_and_says_nothing_else(server):
    url, _ = server
    with urllib.request.urlopen(url + "/healthz", timeout=5) as resp:
        assert resp.status == 200 and json.loads(resp.read()) == {"ok": True}


# --- /v1/transactions: the pure parts and the route ---------------------------------------------

def test_per_km_matcher_exact():
    assert connector.is_per_km_charging("EV Charging reimbursement")
    assert connector.is_per_km_charging("Cents per Kilometre")
    assert not connector.is_per_km_charging("Fuel and EV Charging")      # the budget pool, not the rate
    assert not connector.is_per_km_charging("Fuel") and not connector.is_per_km_charging(None)


def _claim(key, *lines):
    """A claim record; each line is (vehicle, benefit, expense date, paid date or None)."""
    return {"key": key, "reference": "R" + key, "expenses": [
        {"vehicle_id": v, "benefit": b, "date": d, "paid": f"{p}T00:00:00" if p else None} for v, b, d, p in lines]}


def _pay(day, benefit="Fuel and EV Charging", kind="payment"):
    return {"date": day, "type": kind, "benefit": benefit}


FUEL = "Fuel and EV Charging"
CLAIMS = [_claim("1", (3, FUEL, "2026-09-01", "2026-10-15"), (3, FUEL, "2026-09-10", None))]


def test_link_claim_part_payments_across_pay_cycles_inside_the_window():
    for day in ("2026-09-01", "2026-09-17", "2026-10-01", "2026-10-15"):           # window ends are inclusive
        assert connector.link_claim(CLAIMS, 3, _pay(day))["key"] == "1"
    assert connector.link_claim(CLAIMS, 3, _pay("2026-10-01", " fuel and ev charging ", " Payment "))["key"] == "1"


def test_link_claim_only_payments_link():
    assert connector.link_claim(CLAIMS, 3, _pay("2026-10-01", kind="deduction")) is None
    assert connector.link_claim(CLAIMS, 3, _pay("2026-10-01", kind="Reimbursement")) is None
    assert connector.link_claim(CLAIMS, 3, {"date": "2026-10-01", "benefit": FUEL}) is None


def test_link_claim_needs_the_same_pool_and_vehicle():
    assert connector.link_claim(CLAIMS, 3, _pay("2026-10-01", "Tyres")) is None
    assert connector.link_claim(CLAIMS, 4, _pay("2026-10-01")) is None
    assert connector.link_claim(CLAIMS, None, _pay("2026-10-01")) is None
    assert connector.link_claim(CLAIMS, 3, _pay("2026-10-01", "")) is None
    assert connector.link_claim([_claim("2", (3, "", "2026-09-01", "2026-10-15"))], 3, _pay("2026-10-01", "")) is None


def test_link_claim_outside_the_window_or_without_a_paid_date_is_none():
    assert connector.link_claim(CLAIMS, 3, _pay("2026-08-31")) is None
    assert connector.link_claim(CLAIMS, 3, _pay("2026-10-16")) is None
    unpaid = [_claim("2", (3, FUEL, "2026-09-01", None))]
    assert connector.link_claim(unpaid, 3, _pay("2026-10-01")) is None


def test_link_claim_overlapping_claims_in_one_pool_is_ambiguous():
    claims = CLAIMS + [_claim("2", (3, FUEL, "2026-09-20", "2026-10-20"))]
    assert connector.link_claim(claims, 3, _pay("2026-10-01")) is None
    assert connector.link_claim(claims, 3, _pay("2026-09-05"))["key"] == "1"      # only claim 1's window
    assert connector.link_claim(claims, 3, _pay("2026-10-18"))["key"] == "2"


@pytest.mark.parametrize("text,expected", [
    ("Registration Renewal Program - Example", True), ("  registration renewal program", True),
    ("Rego and CTP", False), ("Our Registration Renewal Program", False), ("", False), (None, False)])
def test_direct_payment_matcher(text, expected):
    assert connector.is_direct_payment(text) is expected


def test_vehicle_car_ids_inverts_match_car():
    vehicles = [{"PropVehicleId": 3, "Rego_No": "ABC12D", "Make": "Example", "Model": "Model A"},
                {"PropVehicleId": 4, "Rego_No": "XYZ98A", "Make": "Example", "Model": "Model B"}]
    cars = [{"id": 1, "name": "Family car", "make": "Example", "model": "Model A"},
            {"id": 2, "name": "Other", "make": "Nothing", "model": "Else"},
            {"id": 3, "name": "Mapped", "make": "x", "model": "y"}]
    assert connector.vehicle_car_ids(vehicles, cars, {"3": "xyz98a"}) == {3: 1, 4: 3}
    assert connector.vehicle_car_ids(vehicles, None, {}) == {}


def test_vehicle_car_ids_drops_a_vehicle_two_cars_claim():
    vehicles = [{"PropVehicleId": 3, "Rego_No": "ABC12D", "Make": "Example", "Model": "Model A"}]
    cars = [{"id": 1, "make": "Example", "model": "Model A"}, {"id": 2, "make": "Example", "model": "Model A"}]
    assert connector.vehicle_car_ids(vehicles, cars, {}) == {}


def test_transactions_route_passes_the_body(server):
    url, _ = server
    status, answer = call(url, "/v1/transactions", {"since": "2026-01-01"})
    assert status == 200 and answer["seen"] == {"since": "2026-01-01"}
    assert call(url, "/v1/transactions", {}, token="wrong")[0] == 401
    assert call(url, "/v1/transactions", {"since": "bad"})[0] == 400
    status, answer = call(url, "/v1/transactions", {"expired": True})
    assert status == 409 and answer["needs"] == "signin"


def _trec(key, kind, rego=None, vehicle_id=None, tax_type=None, amount=10.0):
    return {"key": key, "date": "2026-12-02", "amount": amount, "gst": 0.0, "type": kind, "status": "processed",
            "benefit": "Car Lease", "benefit_code": "LEASE", "rego": rego, "vehicle_id": vehicle_id,
            "tax_type": tax_type, "payee": None}


PAY_VEHICLES = [{"PropVehicleId": 3, "Rego_No": "ABC12D"}]


@pytest.mark.parametrize("record, car, tax_type", [
    (_trec("a#1", "deduction", vehicle_id=3, tax_type="Post-Tax"), 1, "Post-Tax"),
    (_trec("b#1", " Deduction ", rego="abc12d"), 1, None),                       # the car by its plate, any case
    (_trec("c#1", "DEDUCTION", rego="NOPE99"), None, None),                       # a car GarageBooks doesn't know
], ids=["by-vehicle-id", "by-plate", "unknown-car"])
def test_deduction_rows_name_the_car_and_tax_type(record, car, tax_type):
    (row,) = connector.deduction_rows([record], PAY_VEHICLES, {3: 1})
    assert row["car_id"] == car and row["tax_type"] == tax_type and row["provider_id"] == record["key"]
    assert row["description"] == "Car Lease" and row["benefit_code"] == "LEASE" and row["amount"] == 10.0


def test_deduction_rows_leave_out_everything_but_deductions():
    records = [_trec("p#1", "payment", vehicle_id=3), _trec("r#1", "Reimbursement"), _trec("n#1", None)]
    assert connector.deduction_rows(records, PAY_VEHICLES, {3: 1}) == []


def _vehicle(rego, make, model, **pools):
    return {"Rego_No": rego, "Make": make, "Model": model,
            "VehicleFBTDetails": {"FBTStartDate": "2026-04-01T00:00:00", "FBTEndDate": "2027-03-31T00:00:00"},
            "VehicleExpenses_CurrentFBTyear": [{"Name": n, "AnnualBudget": v, "ActualSpending": 1.0} for n, v in pools.items()]}


SMART_POOLS = {"Fuel and EV Charging": 630, "Insurance": 1300.0, "Rego and CTP": 880.505, "Maintenance": 200,
               "Tyres": 0.01, "Other Running": 0, "Something new": 5, "No figure": None}


def test_budget_rows_name_each_cars_pools_as_the_protocol_does():
    vehicles = [_vehicle("ABC12D", "Tesla", "Model Y", **SMART_POOLS), _vehicle("XYZ98A", "Skoda", "Octavia")]
    cars = [{"id": 7, "name": "a", "make": "Tesla", "model": "Model Y"}, {"id": 8, "name": "b", "make": "No", "model": "Such"}]
    rows = connector.budget_rows(vehicles, cars, {})
    assert {r["pool"]: r["yearly_amount"] for r in rows} == {
        "fuel_charging": 630.0, "insurance": 1300.0, "registration": 880.5, "maintenance": 200.0, "tyres": 0.01, "other": 0.0}
    assert {(r["car_id"], r["fbt_year_start"], r["fbt_year_end"]) for r in rows} == {(7, "2026-04-01", "2027-03-31")}
    assert all(set(r) == {"car_id", "pool", "yearly_amount", "fbt_year_start", "fbt_year_end"} for r in rows)


def test_budget_rows_leave_out_a_vehicle_two_cars_both_match():
    vehicles = [_vehicle("ABC12D", "Tesla", "Model Y", Insurance=10)]
    cars = [{"id": i, "name": "x", "make": "Tesla", "model": "Model Y"} for i in (1, 2)]
    assert connector.budget_rows(vehicles, cars, {}) == []


def test_budgets_route_passes_the_body(server):
    url, _ = server
    status, answer = call(url, "/v1/budgets", {"cars": []})
    assert status == 200 and answer["seen"] == {"cars": []}
    assert call(url, "/v1/budgets", {}, token="wrong")[0] == 401
    status, answer = call(url, "/v1/budgets", {"expired": True})
    assert status == 409 and answer["needs"] == "signin"


def test_deductions_route_passes_the_body(server):
    url, _ = server
    status, answer = call(url, "/v1/deductions", {"since": "2026-01-01"})
    assert status == 200 and answer["seen"] == {"since": "2026-01-01"} and answer["daily"] == []
    assert call(url, "/v1/deductions", {}, token="wrong")[0] == 401
    status, answer = call(url, "/v1/deductions", {"expired": True})
    assert status == 409 and answer["needs"] == "signin"


@pytest.mark.parametrize("body", [{}, {"confirm": True}, {"accept_declaration": True},
                                  {"confirm": True, "accept_declaration": "yes"}])
def test_renewal_submit_needs_confirm_and_the_declaration(server, body):
    url, backend = server
    status, answer = call(url, "/v1/renewal/submit", body)
    assert status == 400 and "accept_declaration" in answer["error"] and backend.calls == []


# --- signing in: the code can come from anywhere (phone, email read by the caller) -----------

def test_signin_waits_for_a_code_and_says_since_when(tmp_path, monkeypatch):
    """The code_needed state carries `since` (UTC, when the code was asked for), so whoever reads a
    mailbox for it can ignore older emails; POST /v1/signin/code then finishes the sign-in."""
    import time
    monkeypatch.setattr(smart, "STATE_DIR", tmp_path)
    monkeypatch.setattr(smart, "portal_login", lambda *a, **k: ("user", "pw"))
    got, asked_for = [], []

    def fake_signin(username, password, ask, say=print, channel="sms"):
        asked_for.append(channel)
        got.append(ask("Code: "))

    monkeypatch.setattr(smart, "http_signin", fake_signin)
    backend = connector.SmartBackend()
    backend.signin({"channel": "email"})
    for _ in range(50):
        if backend.signin_state.get("state") == "code_needed":
            break
        time.sleep(0.1)
    state = backend.signin_state
    assert state["state"] == "code_needed"
    from datetime import datetime
    assert datetime.fromisoformat(state["since"]).utcoffset().total_seconds() == 0
    backend.signin_code({"code": "123456"})
    for _ in range(100):
        if got:
            break
        time.sleep(0.1)
    assert got == ["123456"] and asked_for == ["email"]
    assert "email" in state["message"]


def test_signin_refuses_an_unknown_channel():
    with pytest.raises(connector.RequestError, match="sms or email"):
        connector.SmartBackend().signin({"channel": "fax"})


# --- the daily session check: is the saved sign-in still accepted? ---------------------------

class FakeApiSession:
    """Stands in for smart.api_session(): works, or raises what Smart's answer would make it raise."""

    def __init__(self, raises=None):
        self.raises, self.opened = raises, 0

    def __call__(self):
        self.opened += 1
        if self.raises:
            raise self.raises
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def checking(tmp_path, monkeypatch):
    """A backend with a saved session file and a fake Smart."""
    monkeypatch.setattr(smart, "STATE_DIR", tmp_path)
    monkeypatch.setattr(smart, "STATE_FILE", tmp_path / "state.json")
    (tmp_path / "state.json").write_text("{}")
    fake = FakeApiSession()
    monkeypatch.setattr(smart, "api_session", fake)
    return connector.SmartBackend(), fake, tmp_path


def test_health_says_nothing_about_the_session_until_it_has_been_checked(checking):
    backend, _, _ = checking
    health = backend.health()
    assert health["session_saved"] is True
    assert health["session_valid"] is None and health["session_checked_at"] is None


@pytest.mark.parametrize("raises, valid", [(None, True), (smart.SignInNeeded("Sign in again."), False)],
                         ids=["accepted", "expired"])
def test_a_check_records_whether_smart_still_accepts_the_session(checking, raises, valid):
    backend, fake, tmp_path = checking
    fake.raises = raises
    assert backend.check_session() is True
    health = backend.health()
    assert health["session_valid"] is valid
    from datetime import datetime
    assert datetime.fromisoformat(health["session_checked_at"]).utcoffset().total_seconds() == 0
    assert (tmp_path / "session-check.json").is_file(), "kept, so a restart does not start the day again"


def test_a_check_that_could_not_reach_smart_proves_nothing_and_is_tried_again(checking):
    backend, fake, tmp_path = checking
    backend.check_session()                                   # a good one first
    fake.raises = smart.SmartError("Smart's site is down.")
    assert backend.check_session() is False
    assert backend.health()["session_valid"] is True, "an outage is not an expired sign-in"
    assert backend.check_due_in(24) > 0, "the earlier good check still stands, so the retry timer is the loop's"


def test_a_check_waits_its_turn_and_skips_a_missing_session(checking):
    backend, fake, tmp_path = checking
    with backend.job:                                         # a sync or claim is running
        assert backend.check_session() is False
    backend.signin_state = {"state": "code_needed"}           # a sign-in is waiting for its code
    assert backend.check_session() is False
    assert fake.opened == 0
    backend.signin_state = {"state": "idle"}
    (tmp_path / "state.json").unlink()
    assert backend.check_session() is False and fake.opened == 0


def test_the_next_check_is_due_about_a_day_after_the_last_one_even_after_a_restart(checking):
    backend, _, _ = checking
    assert 0 < backend.check_due_in(24) <= 600, "never checked: soon after start, not a day later"
    backend.check_session()
    assert 23.9 * 3600 < backend.check_due_in(24) <= 24 * 3600
    restarted = connector.SmartBackend()
    assert 23.9 * 3600 < restarted.check_due_in(24) <= 24 * 3600
    assert restarted.health()["session_valid"] is True, "what the last check found survives a restart too"
    old = {"at": "2020-01-01T00:00:00+00:00", "valid": False}
    (smart.STATE_DIR / "session-check.json").write_text(json.dumps(old))
    assert connector.SmartBackend().check_due_in(24) == 0


def test_signing_in_marks_the_session_good(checking, monkeypatch):
    import time
    backend, _, _ = checking
    backend.check_session()
    backend.session_check = {"at": "2020-01-01T00:00:00+00:00", "valid": False}
    monkeypatch.setattr(smart, "portal_login", lambda *a, **k: ("user", "pw"))
    monkeypatch.setattr(smart, "http_signin", lambda *a, **k: None)
    backend.signin({"channel": "sms"})
    for _ in range(100):
        if backend.signin_state.get("state") == "signed_in":
            break
        time.sleep(0.05)
    assert backend.health()["session_valid"] is True and backend.health()["session_checked_at"] > "2021"


def test_the_check_loop_checks_when_due_waits_otherwise_and_retries_in_an_hour(checking):
    backend, fake, _ = checking
    sleeps = []

    class Stop(Exception):
        pass

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise Stop

    backend.started -= 1000                                   # past the first-check delay: due now
    fake.raises = smart.SmartError("Smart's site is down.")   # not settled: tried again in the hour
    with pytest.raises(Stop):
        connector.session_check_loop(backend, 24, sleep=sleep)
    assert sleeps == [3600, 3600, 3600] and fake.opened == 3, "each unsettled check is retried after an hour"
    fake.raises = None
    backend.check_session()                                   # settled: now a day away, slept in short steps
    assert backend.check_due_in(24) > 3600
    assert connector.session_check_loop(backend, 0, sleep=sleep) is None, "0 hours turns it off"


# --- exporting and importing the saved session -----------------------------------------------

def _state(expires=None, extra=None):
    cookies = [{"name": "SSESSabc", "value": "v1", "domain": "member.example", "expires": expires}]
    return json.dumps({"cookies": cookies + (extra or []), "origins": []})


def test_export_returns_exactly_what_is_on_disk(checking):
    backend, _, tmp_path = checking
    text = _state(1)
    (tmp_path / "state.json").write_text(text)
    assert backend.session_export({}) == {"ok": True, "session": text}


def test_export_without_a_session_says_to_sign_in(checking):
    backend, _, tmp_path = checking
    (tmp_path / "state.json").unlink()
    with pytest.raises(smart.SignInNeeded, match="sign in"):
        backend.session_export({})


def test_import_round_trips_into_a_fresh_state_dir(checking, tmp_path_factory, monkeypatch):
    backend, _, tmp_path = checking
    text = _state(1)
    (tmp_path / "state.json").write_text(text)
    exported = backend.session_export({})["session"]
    fresh = tmp_path_factory.mktemp("fresh")
    monkeypatch.setattr(smart, "STATE_DIR", fresh)
    monkeypatch.setattr(smart, "STATE_FILE", fresh / "state.json")
    other = connector.SmartBackend()
    assert other.session_import({"session": exported}) == {"ok": True}
    assert other.session_export({})["session"] == text
    assert oct((fresh / "state.json").stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("session", [
    "{not json", "[]", json.dumps({"cookies": "x", "origins": []}),
    json.dumps({"cookies": [{"value": "v", "domain": "d"}], "origins": []}),
    json.dumps({"cookies": [{"name": "n", "value": 1, "domain": "d"}], "origins": []}),
    json.dumps({"cookies": [], "origins": "x"}),
    json.dumps({"cookies": [{"name": "n", "value": "v", "domain": "d"}] * 201, "origins": []}),
    json.dumps({"cookies": [], "origins": [{}] * 21}),
    json.dumps({"cookies": [], "origins": [], "pad": "x" * 262144}),
    5, None,
], ids=["not-json", "not-object", "cookies-not-list", "cookie-no-name", "cookie-value-not-string",
        "origins-not-list", "too-many-cookies", "too-many-origins", "too-big", "not-string", "missing"])
def test_import_refuses_a_bad_session_and_keeps_the_old_one(checking, session):
    backend, _, tmp_path = checking
    with pytest.raises(connector.RequestError) as err:
        backend.session_import({"session": session})
    assert "x" * 50 not in str(err.value)
    assert (tmp_path / "state.json").read_text() == "{}"


def test_import_is_refused_while_a_sign_in_is_in_progress(checking):
    backend, _, tmp_path = checking
    backend.signin_state = {"state": "code_needed"}
    with pytest.raises(connector.RequestError, match="sign-in is in progress"):
        backend.session_import({"session": _state()})
    assert (tmp_path / "state.json").read_text() == "{}"


def test_import_forgets_the_recorded_check(checking):
    backend, _, tmp_path = checking
    backend.check_session()
    assert backend.health()["session_valid"] is True and (tmp_path / "session-check.json").exists()
    backend.session_import({"session": _state()})
    health = backend.health()
    assert health["session_valid"] is None and health["session_checked_at"] is None
    assert not (tmp_path / "session-check.json").exists()


def test_import_waits_for_a_running_job(checking):
    backend, _, tmp_path = checking
    done = threading.Event()
    backend.job.acquire()
    thread = threading.Thread(target=lambda: (backend.session_import({"session": _state()}), done.set()))
    thread.start()
    assert not done.wait(0.2) and (tmp_path / "state.json").read_text() == "{}"
    backend.job.release()
    thread.join(5)
    assert done.is_set()


@pytest.mark.parametrize("cookies, expected", [
    ([], None),
    ([{"name": "other", "value": "v", "domain": "d", "expires": 1900000000}], None),
    ([{"name": "SSESSa", "value": "v", "domain": "d", "expires": -1}], None),
    ([{"name": "SSESSa", "value": "v", "domain": "d"}], None),
    ([{"name": "SSESSa", "value": "v", "domain": "d", "expires": 1900000000}], "2030-03-17T17:46:40Z"),
    ([{"name": "SSESSa", "value": "v", "domain": "d", "expires": 1900000000},
      {"name": "SSESSb", "value": "v", "domain": "d", "expires": 1900086400}], "2030-03-18T17:46:40Z"),
], ids=["none", "no-sess", "session-cookie", "no-expiry", "one", "latest-of-two"])
def test_health_reports_when_the_member_login_cookie_expires(checking, cookies, expected):
    backend, _, tmp_path = checking
    (tmp_path / "state.json").write_text(json.dumps({"cookies": cookies, "origins": []}))
    assert backend.health()["session_expires"] == expected


def test_health_session_expires_is_none_when_the_file_is_unreadable(checking):
    backend, _, tmp_path = checking
    (tmp_path / "state.json").write_text("{nope")
    assert backend.health()["session_expires"] is None


def test_the_check_log_line_says_when_the_session_expires_never_a_cookie(checking, capsys):
    backend, _, tmp_path = checking
    smart.set_log_level("info")
    capsys.readouterr()
    (tmp_path / "state.json").write_text(_state(1900000000))
    try:
        backend.check_session()
    finally:
        smart.set_log_level("off")
    text = capsys.readouterr().err
    assert "expires=2030-03-17T17:46:40Z" in text and "v1" not in text.replace("valid", "")


def test_session_routes_need_the_token_and_reach_the_backend(server):
    url, backend = server
    assert call(url, "/v1/session", token="wrong")[0] == 401
    assert call(url, "/v1/session", {"session": "x"}, token="wrong", method="PUT")[0] == 401
    assert call(url, "/v1/session") == (200, {"ok": True, "session": "opaque"})
    assert call(url, "/v1/session", {"session": "text"}, method="PUT") == (200, {"ok": True})
    assert backend.calls == [("session_import", "text")]


def test_session_routes_map_errors(server):
    url, backend = server
    backend.no_session = True
    assert call(url, "/v1/session") == (409, {"ok": False, "error": "No session is saved: sign in.",
                                              "needs": "signin"})
    assert call(url, "/v1/session", {"session": "bad"}, method="PUT")[0] == 400
    assert call(url, "/v1/session", {"session": 1}, method="POST")[0] == 404



def test_the_connector_listens_on_this_machine_only_unless_told_otherwise(monkeypatch):
    monkeypatch.delenv("SMART_CONNECTOR_BIND", raising=False)
    assert connector.default_bind() == "127.0.0.1"
    monkeypatch.setenv("SMART_CONNECTOR_BIND", "0.0.0.0")
    assert connector.default_bind() == "0.0.0.0"



@pytest.mark.parametrize("expired, status, key", [(False, 200, "available_reimbursement"), (True, 409, "needs")],
                         ids=["signed in", "session gone"])
def test_balance_route(server, monkeypatch, expired, status, key):
    url, _ = server
    monkeypatch.setattr(FakeBackend, "expired", expired)
    code, answer = call(url, "/v1/balance")
    assert code == status and key in answer
    assert call(url, "/v1/balance", token="wrong")[0] == 401


def test_balance_reads_what_smart_says_is_available(monkeypatch):
    class Api:
        package = "P1"

        def get(self, path, query):
            assert path == "/packages/P1/dashboard"
            return {"Dashboard": {"WidgetDTOList": [{"Data": {
                "AvailableReimbursementBalance": 500.0, "SpendableBalance": 400.0,
                "NextPayCycleDeductionDate": "2026-11-26T00:00:00"}}]}}

    monkeypatch.setattr(smart, "api_session", contextlib.contextmanager(lambda: (yield Api())))
    assert connector.SmartBackend().balance({}) == {
        "ok": True, "provider": "Smartsalary", "available_reimbursement": 500.0, "next_deduction_date": "2026-11-26"}
