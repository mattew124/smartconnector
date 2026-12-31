"""Plain HTTP to Smart, without a browser: against a fake Smart (tests/fake_smart.py) on a local
port. Covers the token from the member site's page, the session cookies, the hand-off from the
portal, paging, uploads, posting a claim, and the commands and connector end to end."""

import base64
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import connector  # noqa: E402
import fake_smart  # noqa: E402
import smart  # noqa: E402
from datetime import UTC


@pytest.fixture
def fake(tmp_path, monkeypatch):
    srv = fake_smart.FakeSmart().start()
    monkeypatch.setattr(smart, "PORTAL", srv.base + "/portal")
    monkeypatch.setattr(smart, "MEMBER_SITE", srv.base + "/member")
    monkeypatch.setattr(smart, "PRODWS", srv.base + "/v2/api")
    monkeypatch.setattr(smart, "B2C", srv.base + "/b2c")
    monkeypatch.setattr(smart, "STATE_FILE", tmp_path / "state" / "state.json")
    monkeypatch.setattr(smart, "HISTORY_FILE", tmp_path / "data" / "history.json")
    monkeypatch.setattr(smart, "BALANCE_FILE", tmp_path / "data" / "balance.json")
    monkeypatch.setattr(smart, "SUBMITTED_FILE", tmp_path / "data" / "submitted.json")
    monkeypatch.setattr(connector, "CARS_FILE", tmp_path / "data" / "cars.json")
    yield srv
    srv.stop()


def write_state(fake, **kw):
    smart.private_dir(smart.STATE_FILE.parent)
    smart.STATE_FILE.write_text(json.dumps(fake.state(**kw)))


def cookies_saved():
    return {c["name"]: c for c in json.loads(smart.STATE_FILE.read_text())["cookies"]}


# --- the token in the member site's page -----------------------------------------------------

def test_page_token_reads_the_member_token_not_the_common_one():
    srv = fake_smart.FakeSmart()
    tok = smart.page_token(srv.token_page())
    assert tok["token"] == srv.token
    assert abs(tok["expires"].timestamp() - srv.token_expires) < 2


@pytest.mark.parametrize("html", ["<html>no token</html>", 'var access_token={"success":0} \n',
                                  "var access_token=not json\n", ""])
def test_page_token_none_when_absent_or_failed(html):
    assert smart.page_token(html) is None


def test_token_fresh_needs_a_margin():
    from datetime import datetime, timedelta
    now = datetime(2026, 11, 18, 6, 0, tzinfo=UTC)
    assert smart.token_fresh({"token": "t", "expires": now + timedelta(hours=1)}, now)
    assert not smart.token_fresh({"token": "t", "expires": now + timedelta(minutes=2)}, now)
    assert not smart.token_fresh(None, now)
    assert smart.token_fresh({"token": "t", "expires": None}, now)  # no expiry given: try it


# --- connecting ------------------------------------------------------------------------------

def test_connect_uses_the_member_session_and_never_the_portal(fake):
    write_state(fake)
    with smart.api_session() as api:
        assert api.package == fake_smart.PACKAGE
        assert api.get(f"/packages/{api.package}/vehicles", {})[0]["Rego_No"] == "ABC12D"
    assert fake.paths("/portal") == [] and ("GET", "/member/integrated_app/") in fake.paths()


def test_connect_hands_off_from_the_portal_without_a_member_session(fake):
    write_state(fake, member=False, pid=False)
    with smart.api_session() as api:
        assert api.package == fake_smart.PACKAGE
        api.get(f"/packages/{api.package}/dashboard", {})
    # no member session: the member site sends it through B2C, whose single sign-on answers at once
    assert ("POST", "/member/ad_bc_login") in fake.paths() and ("GET", "/member/api/processloginlogic/") in fake.paths()
    saved = cookies_saved()
    assert fake_smart.MEMBER_COOKIE in saved and saved["pid"]["value"] == fake_smart.PACKAGE
    assert saved[fake_smart.MEMBER_COOKIE]["httpOnly"] is True
    assert stat.S_IMODE(os.stat(smart.STATE_FILE).st_mode) == 0o600


def test_connect_renews_an_expired_token_through_the_hand_off(fake):
    write_state(fake)
    fake.issue_token(life=-10)
    with smart.api_session() as api:
        api.get(f"/packages/{api.package}/vehicles", {})
    assert ("GET", "/member/ad_bc_login/") in fake.paths()


def test_expired_token_the_hand_off_does_not_renew_goes_through_single_sign_on(fake):
    write_state(fake)
    fake.issue_token(life=-10)
    fake.handoff_issues_token = False  # the member session keeps handing back its old token
    with smart.api_session() as api:
        api.get(f"/packages/{api.package}/vehicles", {})
    assert ("POST", "/member/ad_bc_login") in fake.paths()  # a new member session, through B2C
    assert cookies_saved()[fake_smart.MEMBER_COOKIE]["value"] != "s0"


def test_expired_token_and_single_sign_on_expired_means_sign_in(fake):
    write_state(fake)
    fake.issue_token(life=-10)
    fake.handoff_issues_token = False
    fake.sso_ok = False
    with pytest.raises(smart.SignInNeeded, match="sign in again"):
        smart.api_session().__enter__()
    assert ("POST", "/b2c/SelfAsserted") not in fake.paths()  # B2C's sign-in form is never filled


def test_portal_expired_signs_in_again_through_single_sign_on(fake):
    write_state(fake, member=False, portal=False)
    fake.portal_signed_in = False
    with smart.api_session() as api:
        assert api.package == fake_smart.PACKAGE
        api.get(f"/packages/{api.package}/vehicles", {})
    assert ("POST", "/portal/signin-oidc-smart-signin") in fake.paths()
    assert cookies_saved()[fake_smart.PORTAL_COOKIE]["value"] == "ok"


def test_portal_signed_out_means_sign_in(fake):
    write_state(fake, member=False, portal=False)
    fake.portal_signed_in = False
    fake.sso_ok = False
    with pytest.raises(smart.SignInNeeded):
        smart.api_session().__enter__()


def test_codes_from_b2c_go_to_smarts_sites_only(fake):
    write_state(fake, member=False)
    fake.form_post_host = "localhost"  # B2C's page posts somewhere else
    with pytest.raises(smart.SignInNeeded):
        smart.api_session().__enter__()
    assert [p for m, p in fake.paths() if m == "POST"] == []


def test_a_self_submitting_form_on_smarts_own_pages_is_never_posted(fake):
    """Only B2C's answer is posted by itself: a portal page with, say, a sign-out form is not."""
    write_state(fake, member=False)
    fake.portal_page_extra = fake_smart.FORM_POST.format(action="/portal/auth/logout", state="s", code="c")
    with smart.api_session() as api:
        api.get(f"/packages/{api.package}/vehicles", {})
    assert ("POST", "/portal/auth/logout") not in fake.paths()


def test_b2c_pages_are_known_whatever_the_case_of_the_host():
    assert smart.on_b2c("https://SmartsalarySmartleasing.b2clogin.com/SmartsalarySmartleasing.onmicrosoft.com/oauth2")
    assert not smart.on_b2c("https://smartsalarysmartleasing.b2clogin.com.example/x")
    assert not smart.on_b2c("http://smartsalarysmartleasing.b2clogin.com/x")


def test_auto_form_takes_only_a_hidden_form_that_posts_itself_to_an_allowed_host():
    page = fake_smart.FORM_POST.format(action="https://account.example.au/ad_bc_login", state="s", code="c")
    assert smart.auto_form(page, "https://b2c.example/x", {"account.example.au"}) == (
        "https://account.example.au/ad_bc_login", [("state", "s"), ("code", "c"), ("id_token", "fake.id.token")])
    assert smart.auto_form(page, "https://b2c.example/x", {"portal.example.au"}) is None
    assert smart.auto_form(page.replace("document.forms[0].submit();", ""), "https://b2c.example/x",
                           {"account.example.au"}) is None
    assert smart.auto_form(fake_smart.SIGNIN_PAGE, "https://account.example.au/x", {"account.example.au"}) is None


def test_no_saved_session_means_sign_in(fake):
    with pytest.raises(smart.SignInNeeded, match="sign in"):
        smart.api_session().__enter__()


def test_saving_keeps_the_browsers_local_storage(fake):
    write_state(fake, origins=[{"origin": "https://example.invalid", "localStorage": [{"name": "a", "value": "b"}]}])
    with smart.api_session():
        pass
    assert json.loads(smart.STATE_FILE.read_text())["origins"][0]["origin"] == "https://example.invalid"


def test_a_rejected_token_means_sign_in(fake):
    write_state(fake)
    with smart.api_session() as api:
        fake.issue_token()  # Smart revoked the one the page gave
        with pytest.raises(smart.SignInNeeded):
            api.get(f"/packages/{api.package}/vehicles", {})


def test_api_errors_name_the_path_not_the_ids(fake):
    write_state(fake)
    with smart.api_session() as api:
        with pytest.raises(smart.SmartError, match=r"404 for .*/packages/\{id\}/nothing") as err:
            api.get(f"/packages/{api.package}/nothing", {})
    assert fake_smart.PACKAGE not in str(err.value)


# --- calls ----------------------------------------------------------------------------------

def test_the_token_never_follows_a_redirect_to_another_host(fake):
    write_state(fake)
    with smart.api_session() as api:
        assert api.get("/elsewhere", {}) == {"authorization": None}


def test_paging_sends_the_token_and_reads_every_page(fake):
    write_state(fake)
    with smart.api_session() as api:
        rows = smart.fetch_pages(api.get, f"/packages/{api.package}/transactions", "TransactionsList",
                                 "TotalRecords", {"startDate": "2026-01-01", "endDate": "2026-11-18"}, page_size=7)
    assert len(rows) == 30
    pages = [(q, h) for m, p, q, h in fake.requests if p.endswith("/transactions")]
    assert [q["pageIndex"] for q, _ in pages] == ["1", "2", "3", "4", "5"]
    assert all(h["Authorization"] == f"Bearer {fake.token}" and q["startDate"] == "2026-01-01" for q, h in pages)


@pytest.mark.parametrize("name, mime", [("receipt.pdf", "application/pdf"), ("receipt.JPG", "image/jpeg"),
                                        ("receipt.png", "image/png")])
def test_every_document_goes_to_the_file_store_with_the_token(fake, tmp_path, name, mime):
    write_state(fake)
    doc = tmp_path / name
    doc.write_bytes(b"%PDF-1.4 example\r\n--not-a-boundary\r\n")
    with smart.api_session() as api:
        assert api.upload(doc) == "file-1"
    assert fake.uploads == [(name, doc.read_bytes(), {"file:type": mime})]
    ((query, headers),) = [(q, h) for m, p, q, h in fake.requests if p == "/v2/api/file"]
    assert query == {"employeeId": fake_smart.PACKAGE} and headers["Authorization"] == f"Bearer {fake.token}"


def test_upload_failure_says_nothing_was_sent(fake, tmp_path):
    write_state(fake)
    jpg = tmp_path / "receipt.jpg"
    jpg.write_bytes(b"\xff\xd8")
    with smart.api_session() as api:
        api.package = "1"  # the member site refuses an upload to another package: 403
        with pytest.raises(smart.SmartError, match="403. Nothing was sent"):
            api.upload(jpg)


def test_post_returns_status_and_answer(fake):
    write_state(fake)
    with smart.api_session() as api:
        resp, answer = api.post(f"/packages/{api.package}/claims/GSTCalculation",
                                {"TotalAmount": 100.0, "PolicyStartDate": "2026-11-01", "VehicleId": 3})
        assert resp.ok and resp.status == 200 and answer == {"GstAmount": 5.0}
        resp, answer = api.post(f"/packages/{api.package}/nothing", {})
        assert not resp.ok and resp.status == 404


# --- signing in without a browser ------------------------------------------------------------

def codes(*given):
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return given[len(asked) - 1]

    return ask, asked


def test_http_signin_end_to_end(fake):
    ask, asked = codes(fake_smart.SMS)
    smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, ask)
    assert fake.sms_sent == 1 and len(asked) == 1
    assert stat.S_IMODE(os.stat(smart.STATE_FILE).st_mode) == 0o600
    with smart.api_session() as api:  # the saved session works
        assert api.package == fake_smart.PACKAGE
    order = [p.rsplit("/", 1)[-1] for m, p in fake.paths("/b2c" + fake_smart.TENANT)]
    assert order == ["SelfAsserted", "confirmed", "SendCode", "VerifyCode", "SelfAsserted", "confirmed"]


def test_http_signin_wrong_password_sends_no_sms(fake):
    with pytest.raises(smart.SmartError, match="Smart said: Your password is incorrect"):
        smart.http_signin(fake_smart.USER, "wrong", codes()[0])
    assert fake.sms_sent == 0 and not smart.STATE_FILE.exists()


def test_http_signin_asks_again_after_a_wrong_code(fake):
    ask, asked = codes("000000", fake_smart.SMS)
    smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, ask)
    assert len(asked) == 2 and fake.sms_sent == 1 and smart.STATE_FILE.is_file()


def test_http_signin_gives_up_after_three_wrong_codes(fake):
    with pytest.raises(smart.SmartError, match="three"):
        smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, codes("1", "2", "3")[0])
    assert not smart.STATE_FILE.exists()


def test_http_signin_says_to_use_the_browser_when_b2c_changes(fake):
    fake.b2c_page_changed = True
    with pytest.raises(smart.SmartError, match="--browser"):
        smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, codes()[0])
    assert fake.sms_sent == 0


def test_signin_command_needs_no_browser(fake, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    monkeypatch.setattr(smart, "portal_login", lambda *a: (fake_smart.USER, fake_smart.PASSWORD))
    monkeypatch.setattr(smart, "HA_ENTITY", "")  # never this machine's Home Assistant (or its vault token)
    monkeypatch.setattr(smart, "STATE_DIR", smart.STATE_FILE.parent)
    smart.private_dir(smart.STATE_DIR)
    (smart.STATE_DIR / "code").write_text(fake_smart.SMS + "\n")  # no terminal: the code comes by file
    assert smart.main(["signin"]) == 0
    assert "Signed in" in capsys.readouterr().out and smart.STATE_FILE.is_file()


def test_connector_signs_in_without_a_browser(fake, monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setattr(smart, "portal_login", lambda *a: (fake_smart.USER, fake_smart.PASSWORD))
    monkeypatch.setattr(smart, "STATE_DIR", smart.STATE_FILE.parent)
    backend = connector.SmartBackend()
    backend.signin({})
    for _ in range(100):
        if backend.signin_state["state"] == "code_needed":
            break
        time.sleep(0.05)
    assert backend.signin_state["state"] == "code_needed" and fake.sms_sent == 1
    backend.signin_code({"code": fake_smart.SMS})
    for _ in range(100):
        if backend.signin_state["state"] in ("signed_in", "failed"):
            break
        time.sleep(0.05)
    assert backend.signin_state == {"state": "signed_in"}


# --- the commands, end to end -------------------------------------------------------------------

def test_history_command(fake):
    write_state(fake)
    assert smart.main(["history", "--since", "2026-01-01", "--to", "2026-11-18"]) == 0
    saved = json.loads(smart.HISTORY_FILE.read_text())
    assert len(saved["transactions"]) == 30 and len(saved["claims"]) == 3


def test_balance_command(fake, capsys):
    write_state(fake)
    assert smart.main(["balance"]) == 0
    assert json.loads(smart.BALANCE_FILE.read_text())["balances"]["spendable"] == 400.0
    assert "Fuel" in capsys.readouterr().out


def test_check_command(fake, capsys):
    write_state(fake)
    assert smart.main(["check"]) == 0
    assert "Signed in" in capsys.readouterr().out


def test_check_command_signed_out(fake, capsys):
    assert smart.main(["check"]) == 1


def test_claim_dry_run_sends_nothing(fake, tmp_path, capsys):
    write_state(fake)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF")
    assert smart.main(["claim", "fuel", "--car", "model y", "--line", "2026-11-10:85.40", "--receipt", str(pdf)]) == 0
    assert fake.uploads == [] and fake.posted == []
    assert "Dry run" in capsys.readouterr().out


def test_claim_submit_uploads_then_posts(fake, tmp_path):
    write_state(fake)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF")
    assert smart.main(["claim", "fuel", "--car", "model y", "--line", "2026-11-10:85.40", "--receipt", str(pdf),
                       "--submit", "--yes"]) == 0
    ((path, body),) = fake.posted
    assert path.endswith("/claims") and body["UploadedFileName"] == ["file-1"]
    assert body["ClaimExpense"][0]["Amount"] == 85.40
    assert json.loads(smart.SUBMITTED_FILE.read_text())[0]["claim_id"] == 5001


def test_rego_claim_asks_smart_for_the_gst(fake, tmp_path, capsys):
    write_state(fake)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF")
    assert smart.main(["claim", "rego", "--car", "ABC12D", "--line", "2026-11-10:900", "--receipt", str(pdf),
                       "--start", "2026-11-20", "--end", "2027-11-19"]) == 0
    assert [p for p, _ in fake.posted] == [f"/packages/{fake_smart.PACKAGE}/claims/GSTCalculation"]
    assert "GST $  45.00" in capsys.readouterr().out


def test_rego_renewal_dry_run_reads_only(fake, tmp_path, capsys):
    write_state(fake)
    notice = tmp_path / "notice.pdf"
    notice.write_bytes(b"%PDF")
    # the fake's vehicles have no renewal fields: Smart's own rules stop it before anything is sent
    assert smart.main(["rego-renewal", "--car", "ABC12D", "--notice", str(notice)]) == 1
    assert fake.posted == [] and fake.uploads == []


# --- the connector, against the fake Smart ------------------------------------------------------

EXPENSE = {"id": 41, "car": {"id": 1001, "name": "Family car", "make": "Tesla", "model": "Model Y"},
           "pool": "fuel_charging", "date": "2026-09-10", "amount": 50.0, "vendor": "Example Fuel", "fields": {}}
INVOICE = {"name": "receipt.pdf", "data_base64": base64.b64encode(b"%PDF-1.4").decode()}


def test_connector_preview_warns_of_a_line_already_claimed(fake):
    write_state(fake)
    answer = connector.SmartBackend().preview({"expense": EXPENSE, "invoice": INVOICE})
    assert answer["ok"] and answer["amount"] == 50.0 and answer["car"] == "Tesla Model Y (ABC12D)"
    assert answer["warnings"] and "R9000" in answer["warnings"][0]
    assert fake.uploads == [] and fake.posted == []


def test_connector_submit_posts_a_new_claim(fake):
    write_state(fake)
    answer = connector.SmartBackend().submit({"expense": dict(EXPENSE, date="2026-11-10"), "invoice": INVOICE,
                                              "confirm": True})
    assert answer == {"ok": True, "provider_id": "5001", "reference": "R5001", "status": "Submitted", "amount": 50.0}
    assert len(fake.uploads) == 1 and fake.posted[0][1]["UploadedFileName"] == ["file-1"]


def test_connector_status(fake):
    write_state(fake)
    answer = connector.SmartBackend().status({"provider_ids": ["9001", "1"]})
    assert answer["claims"][0] == {"provider_id": "9001", "reference": "R9001", "status": "Paid",
                                   "approved_amount": 51.0, "paid_date": "2026-10-01"}
    assert answer["claims"][1]["error"] == "not found"


CARS = [{"id": 1001, "name": "Family car", "make": "Tesla", "model": "Model Y"},
        {"id": 1002, "name": "Spare", "make": "Nothing", "model": "Else"}]


def _trx(date, amount, **kw):
    return dict({"TrxDate": f"{date}T00:00:00", "Amount": amount, "GST": 5.0, "TrxType": "Reimbursement",
                 "TrxStatus": "Processed", "BenefitDescription": "Fuel", "PaymentCreditor": None,
                 "VehicleRego": "ABC12D", "PropVehicleId": 3}, **kw)


def _paid_claims(fake, pool="Fuel and EV Charging"):
    for c in fake.claims:       # claims 9000-9002: lines dated 2026-09-10.., paid 2026-10-01, vehicle 3
        c["Expenses"][0]["BenefitName"] = pool


def test_connector_deductions(fake):
    write_state(fake)
    pre = {"TrxType": "Deduction", "BenefitCode": "LEASEFUEL", "BenefitDescription": "Fuel and EV Charging",
           "PaymentCreditor": None, "TaxType": "Pre-Tax"}
    fake.transactions = [
        _trx("2026-12-02", 76.92, GST=0.0, **pre),
        _trx("2026-12-02", 170.68, GST=0.0, **dict(pre, BenefitCode="LEASE", BenefitDescription="Car Lease",
                                                    TaxType="Post-Tax")),
        _trx("2026-12-02", 1.0, GST=0.0, **dict(pre, BenefitCode="ADMIN FEE", BenefitDescription="Admin Fee",
                                                 VehicleRego=None, PropVehicleId=None)),
        _trx("2026-12-03", 20.0, TrxType="payment", BenefitDescription="Fuel and EV Charging")]
    fake.balances = [{"Date": "2026-12-02T00:00:00", "Balance": 1.0, "DailyPaid": 0,
                      "DailyPreTaxDeduction": 78.92, "DailyPostTaxDeduction": 170.68},
                     {"Date": "2026-12-03T00:00:00", "Balance": 1.0, "DailyPaid": 20.0,
                      "DailyPreTaxDeduction": 0, "DailyPostTaxDeduction": 0}]
    answer = connector.SmartBackend().deductions({"since": "2026-12-01", "to": "2026-12-31", "cars": CARS})
    assert answer["ok"] and answer["provider"] == "Smartsalary"
    fuel, lease, admin = answer["deductions"]          # the payment on 3 December is not a deduction
    assert fuel == {"provider_id": fuel["provider_id"], "date": "2026-12-02", "amount": 76.92, "gst": 0.0,
                    "status": "Processed", "description": "Fuel and EV Charging", "benefit_code": "LEASEFUEL",
                    "tax_type": "Pre-Tax", "car_id": 1001}
    assert "#" in fuel["provider_id"]
    assert lease["tax_type"] == "Post-Tax" and lease["amount"] == 170.68 and lease["car_id"] == 1001
    assert admin["car_id"] is None and admin["description"] == "Admin Fee"
    assert answer["daily"] == [{"date": "2026-12-02", "pre_tax": 78.92, "post_tax": 170.68}]


def test_connector_budgets_reads_the_vehicles(fake):
    write_state(fake)
    answer = connector.SmartBackend().budgets({"cars": CARS})
    assert answer["ok"] and answer["provider"] == "Smartsalary"
    assert answer["budgets"] == [{"car_id": 1001, "pool": "fuel_charging", "yearly_amount": 1000.0,
                                  "fbt_year_start": answer["budgets"][0]["fbt_year_start"],
                                  "fbt_year_end": answer["budgets"][0]["fbt_year_end"]}]


@pytest.mark.parametrize("cars", [{"id": 1}, ["x"]], ids=["not a list", "not objects"])
def test_connector_budgets_rejects_bad_cars(fake, cars):
    write_state(fake)
    with pytest.raises(connector.RequestError, match="cars must be a list"):
        connector.SmartBackend().budgets({"cars": cars})


def test_connector_deductions_rejects_a_backwards_span(fake):
    write_state(fake)
    with pytest.raises(connector.RequestError, match="since is after to"):
        connector.SmartBackend().deductions({"since": "2026-12-31", "to": "2026-12-01"})


def test_connector_transactions(fake):
    write_state(fake)
    _paid_claims(fake)
    fake.claims = fake.claims[:1]
    pool = {"BenefitDescription": "Fuel and EV Charging", "TrxType": "payment"}
    fake.transactions = [
        _trx("2026-09-17", 30.0, **pool), _trx("2026-10-01", 20.0, **pool),   # two pay cycles of claim 9000
        _trx("2026-10-01", -50.0, **dict(pool, TrxType="deduction")),
        _trx("2026-10-05", 20.0, BenefitDescription="EV home charging, cents per kilometre", TrxType="payment"),
        _trx("2026-10-06", 99.0, BenefitDescription="Registration Renewal Program - Example", TrxType="payment"),
        _trx("2026-10-06", -30.0, TrxType="deduction", PaymentCreditor="Example Fuel", PropVehicleId=None,
             VehicleRego="NOPE99")]
    answer = connector.SmartBackend().transactions({"since": "2026-01-01", "to": "2026-11-01", "cars": CARS})
    assert answer["ok"] and answer["provider"] == "Smartsalary"
    part1, part2, deduction, per_km, direct, other = answer["transactions"]
    assert part1 == {"provider_id": part1["provider_id"], "date": "2026-09-17", "amount": 30.0, "gst": 5.0,
                     "type": "payment", "status": "Processed", "description": "Fuel and EV Charging", "payee": None,
                     "kind": "claim_payment", "car_id": 1001, "claim_provider_id": "9000", "reference": "R9000"}
    assert "#" in part1["provider_id"]
    assert part2["claim_provider_id"] == "9000" and part2["kind"] == "claim_payment"
    assert deduction["kind"] == "other" and deduction["claim_provider_id"] is None
    assert per_km["kind"] == "per_km_charging" and per_km["claim_provider_id"] is None and per_km["car_id"] == 1001
    assert direct["kind"] == "direct_payment" and direct["claim_provider_id"] is None and direct["reference"] is None
    assert other["kind"] == "other" and other["car_id"] is None and other["payee"] == "Example Fuel"
    assert answer["claims"][0] == {"provider_id": "9000", "reference": "R9000", "line_id": "0", "date": "2026-09-10",
                                   "amount": 50.0, "approved_amount": 50.0, "status": "Paid",
                                   "paid_date": "2026-10-01", "description": "Fuel and EV Charging", "car_id": 1001}
    assert fake.posted == [] and not smart.HISTORY_FILE.exists()


def test_connector_transactions_without_cars_or_with_overlapping_claims(fake):
    write_state(fake)
    _paid_claims(fake)       # three claims, same pool and vehicle, all windows covering 2026-09-20
    fake.transactions = [_trx("2026-09-20", 99.0, BenefitDescription="Fuel and EV Charging", TrxType="payment"),
                         _trx("2026-09-20", 99.0, BenefitDescription="Registration Renewal Program",
                              TrxType="deduction")]
    answer = connector.SmartBackend().transactions({})
    rows = answer["transactions"]
    assert [r["car_id"] for r in rows] == [None, None] and [c["car_id"] for c in answer["claims"]] == [None] * 3
    assert [r["claim_provider_id"] for r in rows] == [None, None]
    assert [r["kind"] for r in rows] == ["other", "other"]


def test_connector_transactions_bad_dates_are_400_material(fake):
    write_state(fake)
    for body in ({"since": "10/09/2026"}, {"to": "soon"}, {"since": "2026-02-01", "to": "2026-01-01"},
                 {"cars": "x"}, {"cars": ["x"]}):
        with pytest.raises(connector.RequestError):
            connector.SmartBackend().transactions(body)


def test_connector_transactions_expired_session(fake):
    with pytest.raises(smart.SignInNeeded):
        connector.SmartBackend().transactions({})


def test_connector_expired_session_is_409_material(fake):
    with pytest.raises(smart.SignInNeeded):
        connector.SmartBackend().preview({"expense": EXPENSE, "invoice": INVOICE})


def test_connector_and_commands_import_no_browser():
    """The slim image has no Playwright: nothing but sign-in and recon may need it."""
    import subprocess
    root = str(Path(__file__).resolve().parent.parent)
    code = f"import sys; sys.modules['playwright'] = None; sys.path.insert(0, {root!r}); import smart, connector; print('ok')"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=dict(os.environ, SMART_CONFIG="/nonexistent"))
    assert out.stdout.strip() == "ok", out.stderr


def test_browser_signin_without_a_browser_says_where_to_sign_in(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    assert smart.main(["signin", "--browser"]) == 1
    assert "browser" in capsys.readouterr().err


# --- what Smart said when it refused a claim --------------------------------------------------

@pytest.mark.parametrize("ctype, answer, said", [
    ("text/plain", "The policy period overlaps an earlier claim.", "The policy period overlaps an earlier claim."),
    ("text/plain; charset=utf-8", '{"DisplayMessage": "Claim not accepted."}', "Claim not accepted."),
    ("application/json", '{"Message": "An error has occurred.", "ExceptionMessage": "Bad period."}', "Bad period."),
    ("application/json", '{"Message": "An error has occurred."}', "An error has occurred."),
    ("application/json", '"A plain JSON string."', "A plain JSON string."),
    ("text/html", "<html><body>Oops</body></html>", "an HTML error page"),
    ("text/plain", "", "no message"),
])
def test_a_refused_claim_says_what_smart_said(fake, tmp_path, capsys, ctype, answer, said):
    write_state(fake)
    fake.claim_refusal = (500, ctype, answer)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF")
    assert smart.main(["claim", "fuel", "--car", "model y", "--line", "2026-11-10:85.40", "--receipt", str(pdf),
                       "--submit", "--yes"]) == 1
    err = capsys.readouterr().err
    assert f"Smart did not take the claim (500): {said}" in err and "<body>" not in err
    assert not smart.SUBMITTED_FILE.exists()


def test_a_plain_text_failure_is_logged_whole_but_for_tokens(fake, tmp_path, capsys, monkeypatch):
    write_state(fake)
    monkeypatch.setattr(smart, "_log_level", smart.LOG_LEVELS["info"])
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig-nature_1"
    fake.claim_refusal = (500, "text/plain", f"Failed for {jwt} " + "x" * 5000)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF")
    smart.main(["claim", "fuel", "--car", "model y", "--line", "2026-11-10:85.40", "--receipt", str(pdf),
                "--submit", "--yes"])
    out = capsys.readouterr()
    (line,) = [ln for ln in out.err.splitlines() if "event=api_call" in ln and "status=500" in ln]
    assert "Failed for <redacted> " + "x" * 5000 in line and "eyJ" not in out.err
    (said,) = [ln for ln in out.err.splitlines() if "did not take the claim" in ln]
    assert len(said) < 500


# --- the connector's registration renewal, against the fake Smart ----------------------------

def _qld(monkeypatch):
    from test_smart import QLD_FIELDS
    car = dict(fake_smart.VEHICLES[0], RegoState="QLD", RegoExpiryDate="2026-12-29T00:00:00",
               VIN="7SAYGDEE0PF000001", RegoStateFields=QLD_FIELDS)
    monkeypatch.setattr(fake_smart, "VEHICLES", [car, fake_smart.VEHICLES[1]])


NOTICE_FIELDS = {"card_payment_ref": "1111 2222 33", "bpay_biller_code": "123456", "bpay_ref": "9876 5432",
                 "ctp_gst": "33.50", "licence_number": "L1234"}


def _renewal(**fields):
    return {"expense": dict(EXPENSE, pool="registration", amount=880.0, fields={**NOTICE_FIELDS, **fields}),
            "invoice": INVOICE, "confirm": True, "accept_declaration": True}


def test_renewal_preview_reads_only_and_gives_the_declaration(fake, monkeypatch):
    write_state(fake)
    _qld(monkeypatch)
    answer = connector.SmartBackend().renewal_preview(_renewal())
    assert answer["ok"] and answer["kind"] == "registration renewal" and answer["car"] == "Tesla Model Y (ABC12D)"
    assert answer["declaration"] == smart.REGO_DECLARATION and answer["warnings"] == []
    shown = " ".join(answer["summary"])
    assert "2026-12-29" in shown and "safety certificate" in shown and "term" in shown
    assert "L1234" not in shown and "7SAYGDEE0PF000001" not in shown
    assert fake.uploads == [] and fake.posted == []


def test_renewal_asks_for_what_the_state_needs(fake, monkeypatch):
    write_state(fake)
    _qld(monkeypatch)
    answer = connector.SmartBackend().renewal_preview(_renewal(bpay_ref="", licence_number=""))
    assert answer["ok"] is False
    assert [f["key"] for f in answer["needs_fields"]] == ["bpay_ref", "licence_number"]
    assert fake.posted == []


def test_renewal_refuses_what_breaks_smarts_rules(fake, monkeypatch):
    write_state(fake)
    _qld(monkeypatch)
    with pytest.raises(smart.SmartError, match="100"):
        connector.SmartBackend().renewal_preview(_renewal(ctp_gst="120"))


def test_renewal_submit_uploads_the_notice_then_posts_without_spaces(fake, monkeypatch):
    write_state(fake)
    _qld(monkeypatch)
    answer = connector.SmartBackend().renewal_submit(_renewal())
    assert answer == {"ok": True, "provider_id": "renewal-3-2026-12-29", "reference": None,
                      "status": "Renewal requested", "amount": 880.0, "message": "Request received"}
    ((path, body),) = fake.posted
    assert path.endswith("/vehicles/3/regoRenewalRequest") and body["RegoCertificateFileName"] == "file-1"
    assert body["RegoReferenceNumber"] == "1111222233" and body["ReferenceNumber"] == "98765432"
    assert body["BillerCode"] == 123456 and body["CTPRegoAmountGST"] == 33.5 and body["LicenseNumber"] == "L1234"
    kept = smart.SUBMITTED_FILE.read_text()
    assert "L1234" not in kept and "7SAYGDEE0PF000001" not in kept and "1111222233" not in kept


def test_rego_renewal_command_sends_both_documents_from_the_file_store(fake, tmp_path, monkeypatch):
    write_state(fake)
    _qld(monkeypatch)
    notice, safety = tmp_path / "notice.pdf", tmp_path / "safety.pdf"
    notice.write_bytes(b"%PDF notice")
    safety.write_bytes(b"%PDF safety")
    assert smart.main(["rego-renewal", "--car", "ABC12D", "--payment-ref", "111122", "--biller-code", "123456",
                       "--bpay-ref", "98765432", "--ctp-gst", "33.50", "--licence", "L1234",
                       "--notice", str(notice), "--safety", str(safety),
                       "--submit", "--accept-declaration", "--yes"]) == 0
    ((_path, body),) = fake.posted
    assert (body["RegoCertificateFileName"], body["SafetyCheckFileName"]) == ("file-1", "file-2")


def test_a_renewal_in_progress_is_a_warning_and_never_sent_again(fake, monkeypatch):
    write_state(fake)
    _qld(monkeypatch)
    fake.renewal_in_progress = True
    assert "in progress" in connector.SmartBackend().renewal_preview(_renewal())["warnings"][0]
    answer = connector.SmartBackend().renewal_submit(_renewal())
    assert answer["ok"] is False and fake.posted == [] and fake.uploads == []


def test_renewal_is_for_registrations_and_needs_the_notice(fake, monkeypatch):
    write_state(fake)
    _qld(monkeypatch)
    other = _renewal()
    other["expense"]["pool"] = "tyres"
    with pytest.raises(connector.RequestError, match="registration"):
        connector.SmartBackend().renewal_preview(other)
    with pytest.raises(connector.RequestError, match="invoice"):
        connector.SmartBackend().renewal_preview(dict(_renewal(), invoice=None))


def test_a_refused_renewal_logs_the_exact_request(fake, monkeypatch, capsys):
    write_state(fake)
    _qld(monkeypatch)
    monkeypatch.setattr(smart, "_log_level", smart.LOG_LEVELS["info"])
    real = smart.SmartHTTP.post

    def refused(api, path, body):  # an address the fake doesn't have: it answers 404
        return real(api, path + "/refused", body)
    monkeypatch.setattr(smart.SmartHTTP, "post", refused)
    with pytest.raises(smart.SmartError, match="did not take"):
        connector.SmartBackend().renewal_submit(_renewal())
    (line,) = [x for x in capsys.readouterr().err.splitlines() if "event=api_call" in x and "status=404" in x]
    assert "L1234" in line and "7SAYGDEE0PF000001" in line and "1111222233" in line


def test_code_channel_defaults_to_sms_and_names_itself_in_the_prompt():
    assert smart.code_prompt() == "Code from Smart (SMS): "
    assert smart.code_prompt("email") == "Code from Smart (email): "


def test_code_channel_is_sms_or_email_only():
    assert smart.code_channel("EMAIL ") == "email"
    assert smart.code_channel("") == "sms" and smart.code_channel(None) == "sms"
    for bad in ("carrier-pigeon", 5, ["email"]):
        with pytest.raises(smart.SmartError, match="sms or email"):
            smart.code_channel(bad)


def test_http_signin_by_email_reloads_the_first_page_and_sends_no_sms(fake):
    """The email control is on the first page's own address fetched again to the letter (one real sign-in, and a
    probe, December 2026): no SMS is asked for, and the address is the one the page gives."""
    ask, asked = codes(fake_smart.EMAIL_CODE)
    smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, ask, channel="email")
    assert fake.sms_sent == 0 and fake.emails_sent == 1
    assert asked == ["Code from Smart (email): "]
    order = [p.rsplit("/", 1)[-1] for m, p in fake.paths("/b2c" + fake_smart.TENANT)]
    assert order == ["SelfAsserted", "confirmed", "confirmed", "SendCode", "VerifyCode", "SelfAsserted", "confirmed"]
    with smart.api_session() as api:  # the saved session works
        assert api.package == fake_smart.PACKAGE


def test_http_signin_by_email_with_the_sms_code_is_a_wrong_code(fake):
    ask, asked = codes(fake_smart.SMS, fake_smart.EMAIL_CODE)
    smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, ask, channel="email")
    assert len(asked) == 2 and fake.sms_sent == 0


def test_a_refusal_from_smart_is_reported_as_a_refusal_not_a_changed_page(fake):
    fake.b2c_refuse = "SendCode"
    ask, _asked = codes(fake_smart.SMS)
    with pytest.raises(smart.SmartError, match=r"Smart refused SendCode \(HTTP 500\)") as err:
        smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, ask)
    assert "not as mapped" not in str(err.value)
