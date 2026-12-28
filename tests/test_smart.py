"""Unit tests for smartsalary/smart.py: the parts that need no Smart account.
Stdlib only (Playwright is imported lazily): python3 -m pytest tests/test_smartsalary.py"""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import smart  # noqa: E402


# --- normalise_path: API paths with ids and query values taken out -----------------

def test_normalise_path_replaces_numeric_and_guid_ids():
    assert smart.normalise_path("https://portal.smart.com.au/api/claims/12345") == "/api/claims/{id}"
    assert (smart.normalise_path(
        "https://portal.smart.com.au/api/package/3f2504e0-4f89-11d3-9a0c-0305e82c3301/payments")
        == "/api/package/{id}/payments")


def test_normalise_path_keeps_query_keys_only():
    assert (smart.normalise_path("https://portal.smart.com.au/api/tx?from=2025-04-01&page=2")
            == "/api/tx?from={}&page={}")


def test_normalise_path_keeps_other_hosts():
    assert smart.normalise_path("https://api.example.com/v1/x/99") == "api.example.com/v1/x/{id}"


# --- shape: JSON reduced to keys and types, never values ------------------------------

def test_shape_hides_every_value():
    body = {"name": "A Person", "amount": 123.45, "ok": True, "when": "2025-07-01T00:00:00",
            "items": [{"ref": "INV12345", "n": 1}, {"ref": "INV2", "n": 2}], "none": None}
    s = smart.shape(body)
    text = json.dumps(s)
    for value in ("A Person", "123.45", "INV12345", "2025-07-01"):
        assert value not in text
    assert s["name"] == "str"
    assert s["amount"] == "num"
    assert s["ok"] == "bool"
    assert s["when"] == "str:datetime"
    assert s["none"] == "null"
    assert s["items"] == {"list": 2, "of": {"ref": "str", "n": "num"}}


def test_shape_marks_dates_and_money_strings():
    assert smart.shape("2025-07-01") == "str:date"
    assert smart.shape("$1,234.50") == "str:money"


def test_shape_stops_at_depth():
    deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": 1}}}}}}}
    assert "..." in json.dumps(smart.shape(deep, depth=3))


# --- pick_login: the Vaultwarden item for the portal ----------------------------------

def _item(name, uri, user="me@example.com", pw="pw", kind=1):
    return {"type": kind, "name": name,
            "login": {"username": user, "password": pw, "uris": [{"uri": uri}]}}


def test_pick_login_finds_the_portal_item():
    items = [_item("Bank", "https://bank.example.com"), _item("Smart", "https://portal.smart.com.au/")]
    assert smart.pick_login(items) == ("me@example.com", "pw")


def test_pick_login_accepts_the_b2c_and_old_hosts():
    assert smart.pick_login([_item("S", "https://smartsalarysmartleasing.b2clogin.com/x")])
    assert smart.pick_login([_item("S", "https://www.smartsalary.com.au")])


def test_pick_login_none_names_what_to_add():
    with pytest.raises(smart.SmartError, match="No Vaultwarden login"):
        smart.pick_login([_item("Bank", "https://bank.example.com")])


def test_pick_login_several_asks_for_a_name_without_showing_secrets():
    items = [_item("Smart one", "https://portal.smart.com.au", pw="secret1"),
             _item("Smart two", "https://portal.smart.com.au", pw="secret2")]
    with pytest.raises(smart.SmartError) as err:
        smart.pick_login(items)
    assert "Smart one" in str(err.value) and "Smart two" in str(err.value)
    assert "secret" not in str(err.value)
    assert smart.pick_login(items, name="Smart two") == ("me@example.com", "secret2")


def test_pick_login_ignores_items_that_are_not_logins():
    with pytest.raises(smart.SmartError):
        smart.pick_login([_item("Smart note", "https://portal.smart.com.au", kind=2)])


# --- bw_credentials: session from the personal token file, password never in argv -----

def test_bw_credentials_uses_personal_session(tmp_path):
    token = tmp_path / "token"
    token.write_text("SESSIONTOKEN\n")
    calls = []

    def run(argv, env):
        calls.append((argv, env))
        return json.dumps([_item("Smart", "https://portal.smart.com.au", pw="hunter2")])

    user, pw = smart.bw_credentials(token_file=token, appdata=tmp_path / "bw", run=run)
    assert (user, pw) == ("me@example.com", "hunter2")
    argv, env = calls[0]
    assert argv[:3] == ["bw", "list", "items"]
    assert env["BW_SESSION"] == "SESSIONTOKEN"
    assert env["BITWARDENCLI_APPDATA_DIR"] == str(tmp_path / "bw")
    assert "SESSIONTOKEN" not in argv and "hunter2" not in " ".join(argv)


def test_bw_credentials_without_token_says_how_to_sign_in(tmp_path):
    with pytest.raises(smart.SmartError, match="SMART_BW_SESSION_TOKEN_FILE"):
        smart.bw_credentials(token_file=tmp_path / "missing", appdata=tmp_path, run=None)


# --- private files: state and recon output are owner-only -----------------------------

def test_private_dir_is_owner_only(tmp_path):
    d = smart.private_dir(tmp_path / "state")
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700


def test_save_state_is_owner_only(tmp_path):
    class Context:
        def storage_state(self, path):
            Path(path).write_text("{}")

    path = tmp_path / "s" / "state.json"
    smart.save_state(Context(), path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


# --- recon link filter: never follow sign-out or anything that acts ----------------------

@pytest.mark.parametrize("href", [
    "/auth/logout", "/Account/SignOut", "/sign-out", "/claims/123/delete", "/claims/new/submit",
    "/package/cancel", "https://elsewhere.example.com/page", "mailto:x@example.com", "javascript:void(0)",
    "/files/statement.pdf",
])
def test_safe_links_drops_actions_and_other_sites(href):
    assert smart.safe_links([href]) == []


def test_safe_links_keeps_portal_pages_once():
    links = ["/dashboard", "/claims", "/claims#top", "https://portal.smart.com.au/transactions", "/claims"]
    assert smart.safe_links(links) == [
        "https://portal.smart.com.au/dashboard",
        "https://portal.smart.com.au/claims",
        "https://portal.smart.com.au/transactions",
    ]


# --- scrub: page text in recon.json keeps its words, not personal values ----------------

@pytest.mark.parametrize("text, hidden", [
    ("Welcome, Alex Example", "Alex Example"),
    ("Hi Alex", "Alex"),
    ("G'day Alex Example!", "Alex Example"),
    ("Contact alex.example@example.com", "alex.example@example.com"),
    ("Balance $1,234.56", "1,234.56"),
    ("Package 4471234", "4471234"),
    ("Paid 01/07/2025", "01/07/2025"),
    ("Tesla Model Y ABC12D", "ABC12D"),
    ("BSB 062-000 account 1234 5678", "062-000"),
])
def test_scrub_hides_personal_values(text, hidden):
    out = smart.scrub(text)
    assert hidden not in out
    for part in hidden.replace(",", " ").split():
        if any(c.isdigit() for c in part) or "@" in part:
            assert part not in out


def test_scrub_keeps_ordinary_words_and_small_numbers():
    assert smart.scrub("Step 2 of 3: Claim details") == "Step 2 of 3: Claim details"
    assert smart.scrub("Make a claim") == "Make a claim"


def test_shape_hides_keys_that_are_ids_or_emails():
    s = smart.shape({"4471234": {"a": 1}, "3f2504e0-4f89-11d3-9a0c-0305e82c3301": {"a": 2},
                     "me@example.com": 1, "items": []})
    text = json.dumps(s)
    assert "4471234" not in text and "3f2504e0" not in text and "me@example.com" not in text
    assert "items" in s and "{id}" in s


def test_normalise_path_hides_member_numbers_and_emails():
    assert (smart.normalise_path("https://portal.smart.com.au/api/members/SS447123/claims")
            == "/api/members/{id}/claims")
    assert (smart.normalise_path("https://portal.smart.com.au/api/user/me@example.com")
            == "/api/user/{id}")
    assert smart.normalise_path("https://portal.smart.com.au/api/v2/claims") == "/api/v2/claims"


def test_scrub_forms_scrubs_labels_options_and_names():
    forms = [{"form": "/claims/4471234/edit", "fields": [
        {"tag": "select", "name": "vehicle", "id": "veh_998877", "label": "Vehicle for alex@example.com",
         "options": ["Tesla Model Y ABC12D", "Select one"], "button": None, "required": True}]}]
    out = json.dumps(smart.scrub_forms(forms))
    for value in ("4471234", "998877", "alex@example.com", "ABC12D"):
        assert value not in out
    assert "Select one" in out and "vehicle" in out


# --- Vault: a Bitwarden account unlocked with the master password kept in HashiCorp Vault --

def test_vault_session_unlocks_without_password_in_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(smart, "BW_VAULT_PATH", "apps/bitwarden")
    calls = []

    def run(argv, env):
        calls.append((argv, env))
        if argv[:2] == ["vault", "kv"]:
            return "masterpw\n"
        if argv[:2] == ["bw", "status"]:
            return json.dumps({"status": "locked"})
        if argv[:2] == ["bw", "unlock"]:
            assert env["SMART_BW_PASSWORD"] == "masterpw"
            return "SESS\n"
        raise AssertionError(argv)

    assert smart.vault_session(appdata=tmp_path, run=run) == "SESS"
    for argv, _env in calls:
        assert "masterpw" not in " ".join(argv)
    unlock_env = [env for argv, env in calls if argv[:2] == ["bw", "unlock"]][0]
    assert unlock_env["BITWARDENCLI_APPDATA_DIR"] == str(tmp_path)


def test_vault_session_not_logged_in_says_so(tmp_path):
    def run(argv, env):
        return json.dumps({"status": "unauthenticated"})

    with pytest.raises(smart.SmartError, match="not logged in"):
        smart.vault_session(appdata=tmp_path, run=run)


def test_bw_credentials_with_session_needs_no_token_file(tmp_path):
    def run(argv, env):
        assert env["BW_SESSION"] == "SESS"
        return json.dumps([_item("Smartsalary", "https://portal.smart.com.au/auth/login", pw="pw2")])

    assert smart.bw_credentials(token_file=tmp_path / "missing", appdata=tmp_path, session="SESS",
                                run=run) == ("me@example.com", "pw2")


# --- the code Smart sends: typed in, or dropped in a file when nobody is at the terminal --

def test_code_from_file_waits_reads_and_removes(tmp_path):
    code = tmp_path / "code"
    waits = []

    def sleep(_s):
        waits.append(1)
        if len(waits) == 2:
            code.write_text(" 123456\n")

    assert smart.code_from_file(code, timeout_s=60, sleep=sleep, say=lambda m: None)("prompt") == "123456"
    assert not code.exists()


def test_code_from_file_gives_up(tmp_path):
    with pytest.raises(smart.SmartError, match="No code"):
        smart.code_from_file(tmp_path / "code", timeout_s=3, sleep=lambda s: None, say=lambda m: None)("p")


# --- the portal is two sites: portal.smart.com.au hands over to account.smartsalary.com.au --

@pytest.mark.parametrize("url, ok", [
    ("https://portal.smart.com.au/dashboard", True),
    ("https://account.smartsalary.com.au/Home.aspx", True),
    ("https://portal.smart.com.au/auth/login", False),
    ("https://smartsalarysmartleasing.b2clogin.com/x/authorize", False),
    ("https://elsewhere.example.com/", False),
])
def test_signed_in_url(url, ok):
    assert smart.signed_in_url(url) is ok


def test_safe_links_follows_the_account_site_relative_to_the_page():
    base = "https://account.smartsalary.com.au/members/Home.aspx"
    assert smart.safe_links(["Claims.aspx", "/Logout.aspx", "javascript:__doPostBack('x','')"], base) == [
        "https://account.smartsalary.com.au/members/Claims.aspx"]


# --- the code from the phone: Home Assistant's last-notification sensor ------------------

def _note(text, changed, package="com.google.android.apps.messaging"):
    return {"state": text, "last_changed": changed, "attributes": {"package": package}}


def test_code_in_notification_takes_a_new_six_digit_code():
    since = "2026-11-17T06:50:00+00:00"
    note = _note("123456 is your Smart verification code", "2026-11-17T06:51:00+00:00")
    assert smart.code_in_notification(note, since) == "123456"


@pytest.mark.parametrize("note", [
    _note("123456 is your Smart verification code", "2026-11-17T06:49:00+00:00"),  # older than the ask
    _note("Your parcel 1234567 has shipped", "2026-11-17T06:51:00+00:00"),         # no 6-digit code
    _note("123456 is your code", "2026-11-17T06:51:00+00:00", package="com.other.app"),
    {"state": "unknown", "last_changed": "2026-11-17T06:51:00+00:00", "attributes": {}},
])
def test_code_in_notification_ignores_others(note):
    assert smart.code_in_notification(note, "2026-11-17T06:50:00+00:00") is None


def test_code_waiter_takes_the_phone_or_the_file_whichever_comes_first(tmp_path):
    notes = iter([None, _note("Smart code 654321", "2026-11-17T06:51:00+00:00")])
    ask = smart.code_waiter(tmp_path / "code", fetch_note=lambda: next(notes),
                            now=lambda: "2026-11-17T06:50:00+00:00", sleep=lambda s: None,
                            say=lambda m: None, timeout_s=10)
    assert ask("p") == "654321"


def test_code_waiter_survives_home_assistant_errors(tmp_path):
    code = tmp_path / "code"

    def fetch():
        code.write_text("111222")
        raise OSError("HA down")

    ask = smart.code_waiter(code, fetch_note=fetch, now=lambda: "2026-11-17T06:50:00+00:00",
                            sleep=lambda s: None, say=lambda m: None, timeout_s=5)
    assert ask("p") == "111222"


# --- recon on the single-page portal: click navigation tiles, never actions ---------------

def test_clickable_texts_keeps_navigation_once():
    els = [{"tag": "A", "href": None, "text": "View car details"},
           {"tag": "A", "href": None, "text": "View car details"},
           {"tag": "A", "href": None, "text": "Claim History"},
           {"tag": "A", "href": None, "text": "Submit claim"},
           {"tag": "BUTTON", "href": None, "text": "Continue"},
           {"tag": "A", "href": None, "text": "Driver information kit\nDownload the kit"},
           {"tag": "A", "href": None, "text": "Need help?Our friendly chat team"},
           {"tag": "A", "href": None, "text": "Log out"},
           {"tag": "A", "href": None, "text": "Cancel my lease"},
           {"tag": "A", "href": "tel:1300", "text": "1300"},
           {"tag": "A", "href": "/claims", "text": "Claims"},
           {"tag": "BUTTON", "href": None, "text": ""}]
    assert smart.clickable_texts(els) == ["View car details", "Claim History", "Submit claim"]


# --- hand-off links from the portal to the member site ----------------------------------

def test_handoff_links_keeps_allowed_pages_only():
    base = "https://account.smartsalary.com.au/ad_bc_login/?load=account&amp;goto={}&amp;policy=p&amp;pid=12"
    html = " ".join(base.format(g) for g in
                    ("my-txn", "track-eclaim", "my-vehicles", "forms", "bankdetail", "cease-benefits",
                     "personaldetails", "my-txn"))
    out = smart.handoff_links(html)
    assert [urlsplit_goto(u) for u in out] == ["my-txn", "track-eclaim", "my-vehicles", "forms"]
    assert all("&amp;" not in u for u in out)


def urlsplit_goto(url):
    from urllib.parse import parse_qs, urlsplit
    return parse_qs(urlsplit(url).query)["goto"][0]


@pytest.mark.parametrize("href", ["/members/BankDetails.aspx", "/members/CeaseBenefits.aspx",
                                  "/PersonalDetails.aspx", "/members/ChangePassword.aspx"])
def test_safe_links_skips_personal_and_bank_pages(href):
    assert smart.safe_links([href], "https://account.smartsalary.com.au/") == []


def test_page_key_tells_handoff_pages_apart():
    a = smart.page_key("https://account.smartsalary.com.au/ad_bc_login/?load=account&goto=my-txn&pid=1")
    b = smart.page_key("https://account.smartsalary.com.au/ad_bc_login/?load=account&goto=forms&pid=1")
    assert a != b and a.endswith("goto=my-txn")


# --- phase 2a: history (transactions and claims from Smart's API) ------------------------

def test_fetch_pages_is_one_based_and_stops_at_total():
    calls = []
    data = [{"n": i} for i in range(5)]

    def get(path, params):
        calls.append(params["pageIndex"])
        i = params["pageIndex"] - 1
        size = params["pageSize"]
        return {"TotalRecords": 5, "TransactionsList": data[i * size:(i + 1) * size]}

    out = smart.fetch_pages(get, "/x", "TransactionsList", "TotalRecords", {}, page_size=2)
    assert out == data and calls == [1, 2, 3]


def test_fetch_pages_stops_on_an_empty_page():
    out = smart.fetch_pages(lambda p, q: {"totalRecord": 99, "claimsList": []}, "/x",
                            "claimsList", "totalRecord", {})
    assert out == []


TRX = {"TrxDate": "2026-11-04", "Amount": -123.45, "GST": 0, "TrxType": "Deduction", "PropBenId": 7,
       "VehicleRego": "ABC12D", "PropVehicleId": 3, "BenefitCode": "NL", "BenefitDescription": "Lease",
       "BenefitWebGroupId": 1, "PaymentCreditor": "Financier", "TrxStatus": "Processed",
       "EmployeePaidGST": None, "FBT": None, "TaxType": None}


def test_transaction_records_number_identical_rows():
    recs = smart.transaction_records([TRX, dict(TRX), dict(TRX, Amount=-1)])
    keys = [r["key"] for r in recs]
    assert len(set(keys)) == 3 and keys[0].endswith("#1") and keys[1].endswith("#2")
    assert recs[0]["date"] == "2026-11-04" and recs[0]["amount"] == -123.45
    assert recs[0]["benefit"] == "Lease" and recs[0]["payee"] == "Financier"


def test_transaction_records_keep_the_tax_type_without_changing_the_key():
    """History written before the tax type was kept must still merge: the key is the same, the row gains the field."""
    (plain,) = smart.transaction_records([TRX])
    (typed,) = smart.transaction_records([dict(TRX, TaxType="Pre-Tax")])
    assert plain["key"] == typed["key"]
    assert plain["tax_type"] is None and typed["tax_type"] == "Pre-Tax"


def test_fetch_pages_collects_a_side_list_from_every_page():
    pages = {1: {"rows": [1, 2], "side": [{"d": "a"}], "n": 3}, 2: {"rows": [3], "side": [{"d": "a"}, {"d": "b"}], "n": 3}}
    also = {"side": []}
    out = smart.fetch_pages(lambda p, q: pages[q["pageIndex"]], "/x", "rows", "n", {}, page_size=2, also=also)
    assert out == [1, 2, 3]
    assert also["side"] == [{"d": "a"}, {"d": "a"}, {"d": "b"}]


@pytest.mark.parametrize("rows, expected", [
    ([{"Date": "2026-12-02T00:00:00", "DailyPreTaxDeduction": 512.18, "DailyPostTaxDeduction": 170.68}],
     [{"date": "2026-12-02", "pre_tax": 512.18, "post_tax": 170.68}]),
    ([{"Date": "2026-12-03T00:00:00", "DailyPreTaxDeduction": 0, "DailyPostTaxDeduction": 0}], []),
    ([{"Date": "2026-12-04T00:00:00", "DailyPreTaxDeduction": 10.0, "DailyPostTaxDeduction": None},
      {"Date": "2026-12-04T00:00:00", "DailyPreTaxDeduction": 10.0, "DailyPostTaxDeduction": None}],
     [{"date": "2026-12-04", "pre_tax": 10.0, "post_tax": 0.0}]),
    ([{"Date": None, "DailyPreTaxDeduction": 5.0, "DailyPostTaxDeduction": 5.0}], []),
], ids=["both", "no-deduction-day", "repeated-day-counted-once", "no-date"])
def test_daily_deductions(rows, expected):
    assert smart.daily_deductions(rows) == expected


def test_claim_records_keep_reference_status_and_expenses():
    claim = {"Id": 9, "ReferenceNumber": "R1", "ClaimCode": "C", "ClaimStatus": "Paid",
             "DateCreate": "2026-10-01T10:00:00", "Expenses": [
                 {"ExpenseId": 4, "ExpenseType": "Tyres", "ExpenseStatus": "Approved", "BenefitName": "Car",
                  "ExpenseDate": "2026-09-30T00:00:00", "Amount": 500.0, "GST": 45.45, "AmountToBePaid": 500.0,
                  "DatePaid": None, "VehicleId": 3}]}
    (rec,) = smart.claim_records([claim])
    assert rec["key"] == "9" and rec["reference"] == "R1" and rec["status"] == "Paid"
    assert rec["expenses"][0]["type"] == "Tyres" and rec["expenses"][0]["amount"] == 500.0


def test_merge_history_adds_nothing_twice_and_updates_status(tmp_path):
    path = tmp_path / "history.json"
    first = {"transactions": smart.transaction_records([TRX]),
             "claims": [{"key": "9", "status": "Submitted"}]}
    assert smart.merge_history(path, first) == {"transactions": 1, "claims": 1}
    again = {"transactions": smart.transaction_records([TRX]), "claims": [{"key": "9", "status": "Paid"}]}
    assert smart.merge_history(path, again) == {"transactions": 0, "claims": 0}
    saved = json.loads(path.read_text())
    assert len(saved["transactions"]) == 1 and saved["claims"][0]["status"] == "Paid"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


# --- balance: available spend now, and each budget pool's spend against budget -------------

DASH = {"Dashboard": {"HasSuper": False, "WidgetDTOList": [
    {"Id": 1, "Title": "Activity", "Data": {"AccountBalance": 10.0, "LastPayCycleDeduction": 1481.04,
     "LastPayCycleDeductionDate": "2026-11-04T00:00:00", "NextPayCycleDeduction": 682.86,
     "NextPayCycleDeductionDate": "2026-12-02T00:00:00", "PackagedSalaryPerPay": "x",
     "AvailableReimbursementBalance": 0.0, "SpendableBalance": 5.0}},
    {"Id": 2, "Title": "Other", "Data": None}]}}

POOL = {"PropBenefitId": 1, "BenefitId": 2, "ExpenseTypeId": 3, "Name": "Tyres", "AnnualBudget": 400.0,
        "ActualSpending": 100.0, "ProratedBudget": 200.0, "ProjectedSpend": 150.0, "OverSpendAmount": 0.0,
        "BudgetStatus": "On track"}
VEH = {"PropVehicleId": 3, "Rego_No": "ABC12D", "Make": "Tesla", "Model": "Model Y", "VehicleStatus": "Active",
       "VIN": "SECRETVIN", "EngineNo": "SECRETENG", "InsurancePolicyNumber": "SECRETPOL",
       "VehicleExpenses_CurrentFBTyear": [POOL], "VehicleExpenses_Last12Months": [POOL],
       "VehicleExpenses_LifeToDate": [], "VehicleLeasePayments": [{"Total": 1.0}],
       "VehicleFBTDetails": {"FBTStartDate": "2026-04-01T00:00:00", "FBTEndDate": "2027-03-31T00:00:00",
                             "LastOdoReading": 57008, "LastOdoReadingDate": "2026-10-01T00:00:00"}}


def test_dashboard_balances():
    b = smart.dashboard_balances(DASH)
    assert b == {"available_reimbursement": 0.0, "spendable": 5.0, "account_balance": 10.0,
                 "last_deduction": 1481.04, "last_deduction_date": "2026-11-04",
                 "next_deduction": 682.86, "next_deduction_date": "2026-12-02"}


def test_vehicle_budgets_keep_pools_and_drop_identifiers():
    (v,) = smart.vehicle_budgets([VEH])
    text = json.dumps(v)
    assert "SECRET" not in text
    assert v["rego"] == "ABC12D" and v["fbt_year"] == ["2026-04-01", "2027-03-31"]
    pool = v["fbt_year_pools"][0]
    assert pool == {"pool": "Tyres", "budget": 400.0, "spent": 100.0, "prorated_budget": 200.0,
                    "projected": 150.0, "overspend": 0.0, "status": "On track", "left": 300.0}
    assert v["last_12_months_pools"][0]["pool"] == "Tyres" and v["life_pools"] == []


# --- phase 2b: fuel claims -----------------------------------------------------------------

MONEY_FIELDS = [{"Name": "Amount (including GST)", "DBKey": "Amount"}, {"Name": "GST", "DBKey": "GST"},
                {"Name": "Amount (excluding GST)", "DBKey": "Subtotal"}]
PAID = {"Name": "Date of Payment", "DBKey": "ExpenseDate"}
VIEW = {"ClaimTypes": [{"Id": 3, "Name": "Vehicle", "Forms": [
    {"Id": 8, "Code": "LEASEREGO", "BenefitId": 26875, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [{"Name": "Registration start date", "DBKey": "PolicyStartDate"},
                {"Name": "Registration end date", "DBKey": "PolicyEndDate"}] + MONEY_FIELDS},
    {"Id": 9, "Code": "LEASEINS", "BenefitId": 25375, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [{"Name": "Provider", "DBKey": "ExpenseProvider"}, {"Name": "Policy number", "DBKey": "ExpenseNumber"},
                {"Name": "Policy start date", "DBKey": "PolicyStartDate"},
                {"Name": "Policy end date", "DBKey": "PolicyEndDate"}, PAID] + MONEY_FIELDS},
    {"Id": 10, "Code": "LEASEOTHER", "BenefitId": 26500, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [{"Name": "Expense description", "DBKey": "ExpenseProvider"},
                {"Name": "Invoice date", "DBKey": "InvoiceDate"}, PAID] + MONEY_FIELDS},
    {"Id": 11, "Code": "LEASEMAINT", "BenefitId": 26125, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [{"Name": "Expense description", "DBKey": "ExpenseName"},
                {"Name": "Maintenance/service provider", "DBKey": "ExpenseProvider"}, PAID] + MONEY_FIELDS},
    {"Id": 12, "Code": "LEASEFUEL", "BenefitId": 25000, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [PAID] + MONEY_FIELDS},
    {"Id": 13, "Code": "LEASETYRE", "BenefitId": 27250, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [{"Name": "Invoice date", "DBKey": "InvoiceDate"}, PAID] + MONEY_FIELDS}]}],
    "Vehicles": [{"PropVehicleId": 3, "Rego_No": "ABC12D", "Make": "Tesla", "Model": "Model Y",
                  "VehicleStatus": "Active"},
                 {"PropVehicleId": 4, "Rego_No": "XYZ98A", "Make": "Skoda", "Model": "Octavia",
                  "VehicleStatus": "Active"}],
    "GSTRate": 0.1}


def test_parse_line_defaults_gst_to_an_eleventh():
    assert smart.parse_line("2026-11-10:85.40") == {"date": "2026-11-10", "amount": 85.40, "gst": 7.76}
    assert smart.parse_line("2026-11-10:85.40:7.70") == {"date": "2026-11-10", "amount": 85.40, "gst": 7.70}


@pytest.mark.parametrize("bad", ["10/11/2026:85", "2026-11-10", "2026-11-10:-5", "2026-11-10:85:85",
                                 "2026-11-10:abc", "2999-01-01:10"])
def test_parse_line_rejects_bad_lines(bad):
    with pytest.raises(smart.SmartError):
        smart.parse_line(bad, today="2026-11-17")


def test_pick_vehicle_by_rego_make_or_model():
    assert smart.pick_vehicle(VIEW["Vehicles"], "abc12d")["PropVehicleId"] == 3
    assert smart.pick_vehicle(VIEW["Vehicles"], "octavia")["PropVehicleId"] == 4
    with pytest.raises(smart.SmartError, match="Tesla Model Y"):
        smart.pick_vehicle(VIEW["Vehicles"], "ford")


def test_build_fuel_claim_matches_the_member_sites_payload():
    lines = [smart.parse_line("2026-11-10:85.40"), smart.parse_line("2026-11-14:62.10:5.65")]
    body = smart.build_claim(VIEW, "LEASEFUEL", 3, lines, ["doc1"])
    assert body["Claim"] == {"Id": 0, "ClaimCodeId": 3, "ClaimStatusId": 2, "PaymentPeriods": 0}
    assert body["BankAccount"] == "" and body["UploadedFileName"] == ["doc1"]
    first, second = body["ClaimExpense"]
    # claimindex is the form's place in the claim type's list (fuel is fifth here), the same on every line
    assert first == {"claimindex": 4, "VehicleId": 3, "ExpenseTypeId": 12, "BenefitId": 25000,
                     "SubstantiationMethodId": 2, "ExpenseStatusId": 2, "ExpenseDate": "2026-11-10",
                     "Amount": 85.40, "GST": 7.76, "Subtotal": 77.64}
    assert second["claimindex"] == 4 and second["Subtotal"] == 56.45


def test_build_claim_needs_a_receipt_and_respects_the_line_limit():
    line = smart.parse_line("2026-11-10:10")
    with pytest.raises(smart.SmartError, match="receipt"):
        smart.build_claim(VIEW, "LEASEFUEL", 3, [line], [])
    with pytest.raises(smart.SmartError, match="15"):
        smart.build_claim(VIEW, "LEASEFUEL", 3, [line] * 16, ["d"])


def test_already_claimed_finds_matching_fuel_lines():
    history = {"claims": [{"key": "9", "reference": "R9", "status": "Fully Approved", "expenses": [
        {"type": "Fuel", "date": "2026-11-10", "amount": 85.4, "vehicle_id": 3}]}]}
    lines = [smart.parse_line("2026-11-10:85.40"), smart.parse_line("2026-11-11:85.40")]
    assert smart.already_claimed(history, 3, lines) == [("2026-11-10", 85.4, "R9")]
    assert smart.already_claimed(history, 4, lines) == []


def test_receipt_kind():
    assert smart.receipt_kind("a.PDF") == "pdf"
    assert smart.receipt_kind("a.jpg") == "image"
    with pytest.raises(smart.SmartError):
        smart.receipt_kind("a.docx")


# --- the other running-cost forms: each field filled from the form's own definition ---------

def _line(text="2026-11-10:220.00"):
    return smart.parse_line(text, today="2026-11-17")


def test_tyres_invoice_date_defaults_to_the_payment_date():
    (e,) = smart.build_claim(VIEW, "LEASETYRE", 3, [_line()], ["d"])["ClaimExpense"]
    assert e["InvoiceDate"] == "2026-11-10" and e["ExpenseDate"] == "2026-11-10" and e["ExpenseTypeId"] == 13
    (e,) = smart.build_claim(VIEW, "LEASETYRE", 3, [_line()], ["d"],
                             {"invoice_date": "2026-11-08"})["ClaimExpense"]
    assert e["InvoiceDate"] == "2026-11-08"


def test_maintenance_takes_description_and_provider():
    (e,) = smart.build_claim(VIEW, "LEASEMAINT", 3, [_line()], ["d"],
                             {"description": "Service", "provider": "Garage"})["ClaimExpense"]
    assert e["ExpenseName"] == "Service" and e["ExpenseProvider"] == "Garage" and e["BenefitId"] == 26125


def test_other_puts_the_description_where_the_form_wants_it():
    (e,) = smart.build_claim(VIEW, "LEASEOTHER", 3, [_line()], ["d"], {"description": "Car wash"})["ClaimExpense"]
    assert e["ExpenseProvider"] == "Car wash" and e["InvoiceDate"] == "2026-11-10"


def test_insurance_takes_policy_details():
    opts = {"provider": "Insurer", "policy_number": "P1", "start": "2026-11-01", "end": "2027-11-01"}
    (e,) = smart.build_claim(VIEW, "LEASEINS", 3, [_line()], ["d"], opts)["ClaimExpense"]
    assert (e["ExpenseProvider"], e["ExpenseNumber"], e["PolicyStartDate"], e["PolicyEndDate"]) == \
        ("Insurer", "P1", "2026-11-01", "2027-11-01")


def test_rego_has_no_payment_date_field():
    opts = {"start": "2026-11-20", "end": "2027-11-20"}
    (e,) = smart.build_claim(VIEW, "LEASEREGO", 3, [_line()], ["d"], opts)["ClaimExpense"]
    assert "ExpenseDate" not in e and e["PolicyStartDate"] == "2026-11-20" and e["ExpenseTypeId"] == 8


@pytest.mark.parametrize("code, opts, missing", [
    ("LEASEMAINT", {"provider": "G"}, "--description"),
    ("LEASEINS", {"provider": "I", "start": "2026-11-01", "end": "2027-11-01"}, "--policy-number"),
    ("LEASEREGO", {"start": "2026-11-20"}, "--end"),
])
def test_missing_form_fields_name_the_option(code, opts, missing):
    with pytest.raises(smart.SmartError, match=missing):
        smart.build_claim(VIEW, code, 3, [_line()], ["d"], opts)


def test_policy_end_must_follow_start():
    with pytest.raises(smart.SmartError, match="end"):
        smart.build_claim(VIEW, "LEASEREGO", 3, [_line()], ["d"], {"start": "2027-11-20", "end": "2026-11-20"})


def test_gst_from_calculator_replaces_the_default_but_not_a_given_gst():
    lines = [_line("2026-11-10:900"), _line("2026-11-10:500:40")]
    calc = {900.0: {"GstAmount": 61.5, "GstExcludedAmount": 838.5}}
    out = smart.apply_gst_calculator(lines, ["2026-11-10:900", "2026-11-10:500:40"],
                                     lambda amount: calc[amount])
    assert out[0]["gst"] == 61.5 and out[1]["gst"] == 40.0


# --- registration renewal program ---------------------------------------------------------

QLD_FIELDS = [
    {"FieldId": "QLD_PaymentReferenceNumber", "FieldKey": "RegoReferenceNumber", "FieldLabel": "Credit Card Payment Reference number",
     "FieldType": "Text", "IsFieldRequired": True, "MinFieldLength": None, "MaxFieldLength": 20,
     "FieldValidationDescription": "NoSpecialCharacters"},
    {"FieldId": "QLD_BpayBillerCode", "FieldKey": "BillerCode", "FieldLabel": "Bpay Biller Code", "FieldType": "Number",
     "IsFieldRequired": True, "MinFieldLength": 4, "MaxFieldLength": 50, "FieldValidationDescription": "IntegerOnly"},
    {"FieldId": "QLD_BpayReference", "FieldKey": "ReferenceNumber", "FieldLabel": "Bpay Reference", "FieldType": "Text",
     "IsFieldRequired": True, "MinFieldLength": None, "MaxFieldLength": 50, "FieldValidationDescription": "NoSpecialCharacters"},
    {"FieldId": "QLD_CTPInsuranceAmount", "FieldKey": "CTPRegoAmountGST", "FieldLabel": "GST on CTP insurance amount",
     "FieldType": "Money", "IsFieldRequired": True, "MinFieldLength": None, "MaxFieldLength": None,
     "FieldValidationDescription": "Currency,Check50"}]
QLD_CAR = {"PropVehicleId": 3, "Rego_No": "ABC12D", "RegoState": "QLD", "RegoExpiryDate": "2027-11-20T00:00:00",
           "VIN": "7SAYGDEE0PF000001", "RegoStateFields": QLD_FIELDS}
RENEW = {"RegoReferenceNumber": "AB12", "BillerCode": "123456", "ReferenceNumber": "9876543210",
         "CTPRegoAmountGST": "33.50", "LicenseNumber": "L1234"}


def test_rego_renewal_body_matches_the_member_site():
    body = smart.build_rego_renewal(QLD_CAR, RENEW, "cert-id", None)
    assert body == {"RegoState": "QLD", "RegoNo": "ABC12D", "RegoExpiryDate": "2027-11-20T00:00:00",
                    "RegoReferenceNumber": "AB12", "RegoCustomerNumber": "", "BillerCode": 123456,
                    "ReferenceNumber": "9876543210", "CTPRegoAmountGST": 33.5,
                    "RegoCertificateFileName": "cert-id", "SafetyCheckFileName": "",
                    "VINNumber": "7SAYGDEE0PF000001", "LicenseNumber": "L1234"}


@pytest.mark.parametrize("change, message", [
    ({"RegoReferenceNumber": "AB-12"}, "Credit Card Payment Reference"),
    ({"BillerCode": "12a4"}, "Bpay Biller Code"),
    ({"BillerCode": "123"}, "Bpay Biller Code"),
    ({"CTPRegoAmountGST": "120"}, "100"),
    ({"ReferenceNumber": None}, "Bpay Reference"),
    ({"LicenseNumber": ""}, "licence"),
])
def test_rego_renewal_checks_smarts_own_rules(change, message):
    with pytest.raises(smart.SmartError, match=message):
        smart.build_rego_renewal(QLD_CAR, dict(RENEW, **change), "cert-id", None)


def test_rego_renewal_needs_the_certificate_and_a_17_character_vin():
    with pytest.raises(smart.SmartError, match="renewal notice"):
        smart.build_rego_renewal(QLD_CAR, RENEW, None, None)
    with pytest.raises(smart.SmartError, match="VIN"):
        smart.build_rego_renewal(dict(QLD_CAR, VIN="SHORT"), RENEW, "c", None)


def test_email_option_selectors_are_valid_and_find_the_word_in_any_case():
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception:  # noqa: BLE001 - no browser installed here
            pytest.skip("no Chromium")
        page = browser.new_page()
        page.set_content("<a href='#'>Send the code to my EMAIL instead</a><button>Other</button>")
        assert "EMAIL" in smart._first_visible(page, smart.EMAIL_OPTION).inner_text()
        page.set_content("<button>Text me</button>")
        assert smart._first_visible(page, smart.EMAIL_OPTION) is None
        browser.close()
