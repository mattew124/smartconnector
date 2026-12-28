"""What the connector writes to stderr (docker compose logs -> Loki): sign-in, Smart API calls and
each request, one logfmt line each. Calls are logged exactly; only login credentials are taken out."""

import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import connector  # noqa: E402
import fake_smart  # noqa: E402
import smart  # noqa: E402
from test_connector import EXPENSE, INVOICE, TOKEN  # noqa: E402
import test_http  # noqa: E402
from test_http import codes, write_state  # noqa: E402

fake = test_http.fake  # the fake Smart fixture, shared with test_http


@pytest.fixture(autouse=True)
def info_logging():
    smart.set_log_level("info")
    yield
    smart.set_log_level("off")


def lines(capsys):
    return capsys.readouterr().err.splitlines()


def test_a_line_is_logfmt_and_quoting_keeps_the_value_exactly(capsys):
    value = 'a\nb\r\n  "c" \\d'
    smart.log("info", "thing_happened", count=3, note="two words", multi=value, ok=True, none=None)
    (line,) = lines(capsys)
    assert line.startswith('level=info event=thing_happened count=3 note="two words" multi="') and line.endswith(" ok=true")
    assert json.loads(line[line.index("multi=") + 6:-len(" ok=true")]) == value


def test_levels_filter_and_off_is_silent(capsys):
    smart.log("debug", "noisy")
    assert lines(capsys) == []
    smart.set_log_level("debug")
    smart.log("debug", "noisy")
    assert len(lines(capsys)) == 1
    smart.set_log_level("off")
    smart.log("error", "anything")
    assert lines(capsys) == []


def test_unknown_level_name_is_refused():
    with pytest.raises(ValueError):
        smart.set_log_level("loud")


def test_api_calls_are_logged_with_the_real_path_and_query_but_not_the_token(fake, capsys):
    write_state(fake)
    with smart.api_session() as api:
        api.get(f"/packages/{api.package}/claims", {"startDate": "2026-01-01", "endDate": "2026-12-31"})
        token = api.token
    out = "\n".join(lines(capsys))
    assert "event=api_call method=GET" in out and "status=200" in out and "ms=" in out
    assert f"/packages/{fake_smart.PACKAGE}/claims?startDate=2026-01-01&endDate=2026-12-31" in out
    assert token not in out and "Bearer" not in out


def test_a_failed_call_logs_what_was_sent_and_what_came_back(fake, capsys):
    write_state(fake)
    with smart.api_session() as api:
        capsys.readouterr()
        resp, _ = api.post(f"/packages/{api.package}/nothing",
                           {"TotalAmount": 100.0, "VehicleId": 3, "password": "hunter2", "Nested": {"api_token": "abc"}})
        assert resp.status == 404
    (line,) = [x for x in lines(capsys) if "event=api_call" in x]
    assert line.startswith("level=warn ") and "status=404" in line and "method=POST" in line
    assert "TotalAmount" in line and "VehicleId" in line and "request=" in line and "response=" in line
    assert "hunter2" not in line and "abc" not in line and "<redacted>" in line


def test_a_successful_call_has_no_bodies_at_info_but_does_at_debug(fake, capsys):
    write_state(fake)
    body = {"TotalAmount": 100.0, "PolicyStartDate": "2026-11-01", "VehicleId": 3}
    with smart.api_session() as api:
        capsys.readouterr()
        api.post(f"/packages/{api.package}/claims/GSTCalculation", body)
        quiet = "\n".join(lines(capsys))
        smart.set_log_level("debug")
        api.post(f"/packages/{api.package}/claims/GSTCalculation", body)
        loud = "\n".join(x for x in lines(capsys) if "event=api_call" in x)
    assert "event=api_call" in quiet and "TotalAmount" not in quiet and "request=" not in quiet
    assert "TotalAmount" in loud and "GstAmount" in loud


JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig-nature_1"


def test_a_body_is_logged_exactly_as_sent_however_long_or_personal():
    raw = json.dumps({"LicenseNumber": "L1234", "VINNumber": "7SAYGDEE0PF000001", "Mobile": "0400000000",
                      "Code": "LEASEFUEL", "PolicyNumber": "P 1", "k": "v" * 5000}).encode()
    assert smart.body_text(raw, "application/json") == raw.decode()
    plain = "Claim 12345 for  $85.40 failed on 2026-11-10 for a@example.com\n" + "x" * 5000
    assert smart.body_text(plain.encode(), "text/plain") == plain
    assert smart.body_text(b"<html><p>Oops 12345</p></html>", "text/html") == "<html><p>Oops 12345</p></html>"
    assert smart.body_text(b"", "application/json") is None
    assert smart.body_text(b"\x00\xff" * 25, "application/octet-stream") == "<application/octet-stream 50 bytes>"


def test_an_upload_is_logged_whole_but_for_the_files_bytes():
    data, ctype = smart.multipart({"max": "10"}, "file", "notice 1.pdf", "application/pdf", b"%PDF\x00secret-content")
    shown = smart.body_text(data, ctype)
    assert 'name="max"' in shown and "10" in shown and 'filename="notice 1.pdf"' in shown
    assert "Content-Type: application/pdf" in shown and "<19 bytes of file>" in shown and "secret-content" not in shown


def test_login_credentials_are_still_taken_out():
    shown = smart.body_text(json.dumps({"a": [{"Password": "p4ss", "verificationCode": "246810", "ok": "fine"}],
                                        "access_token": "opaque-abc", "jwt": JWT}).encode(), "application/json")
    assert "fine" in shown and not any(x in shown for x in ("p4ss", "246810", "opaque-abc", "eyJ"))
    form = smart.body_text(b"signInName=a&password=p4ss&verificationCode=246810&code=zz9",
                           "application/x-www-form-urlencoded")
    assert "signInName=a" in form and not any(x in form for x in ("p4ss", "246810", "zz9"))
    assert smart.body_text(f"Failed for {JWT}".encode(), "text/plain") == "Failed for <redacted>"
    url = "https://x.example/a/12345?page=2&_dc=99&code=zz9&state=s7&id_token=t0&q=a%20b#access_token=f1"
    assert smart.logged_url(url) == ("https://x.example/a/12345?page=2&_dc=99&code=<redacted>&state=<redacted>"
                                     "&id_token=<redacted>&q=a%20b#access_token=<redacted>")
    assert smart.logged_url("https://x.example/o?id_token_hint=h1&token_type=Bearer") == \
        "https://x.example/o?id_token_hint=<redacted>&token_type=Bearer"


def test_a_failed_call_logs_its_exact_address_and_headers_but_no_token(fake, capsys):
    write_state(fake)
    with smart.api_session() as api:
        capsys.readouterr()
        api.post(f"/packages/{api.package}/nothing?employeeId=440000", {"a": 1})
        token = api.token
    (line,) = [x for x in lines(capsys) if "event=api_call" in x]
    assert f"url={fake.base}/v2/api/packages/{fake_smart.PACKAGE}/nothing?employeeId=440000" in line.replace('"', "")
    assert "request_headers=" in line and "application/json" in line and "Bearer <redacted>" in line
    assert token not in line


def test_a_call_that_never_got_an_answer_still_logs_what_was_sent(fake, capsys, monkeypatch):
    write_state(fake)
    with smart.api_session() as api:
        capsys.readouterr()

        def down(*args, **kwargs):
            raise OSError("connection reset by peer")
        monkeypatch.setattr(api.opener, "open", down)
        with pytest.raises(OSError):
            api.post("/packages/1/claims", {"VehicleId": 31337})
    out = "\n".join(lines(capsys))
    (line,) = [x for x in out.splitlines() if "event=api_call" in x]
    assert line.startswith("level=error ") and "31337" in line and "connection reset by peer" in line
    assert "event=http_failed" in out


def test_session_connect_is_logged(fake, capsys):
    write_state(fake)
    with smart.api_session():
        pass
    assert any("event=session_connected" in line for line in lines(capsys))


def test_signin_steps_are_logged_without_password_code_or_number(fake, capsys):
    ask, _ = codes("000000", fake_smart.SMS)
    smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, ask, say=lambda m: None)
    out = "\n".join(lines(capsys))
    for event in ("signin_started", "signin_password_accepted", "signin_code_sent", "signin_code_wrong",
                  "signin_code_accepted", "signin_ok"):
        assert f"event={event}" in out, event
    for secret in (fake_smart.PASSWORD, fake_smart.USER, fake_smart.SMS, "000000", fake_smart.PHONE,
                   fake_smart.PHONE[-3:]):
        assert secret not in out


def test_a_refused_signin_says_why_without_the_password(fake, capsys):
    with pytest.raises(smart.SmartError):
        smart.http_signin(fake_smart.USER, "wrong-password", codes()[0], say=lambda m: None)
    out = "\n".join(lines(capsys))
    assert "event=signin_failed" in out and "wrong-password" not in out and fake_smart.USER not in out


def test_giving_up_after_three_wrong_codes_is_logged(fake, capsys):
    with pytest.raises(smart.SmartError):
        smart.http_signin(fake_smart.USER, fake_smart.PASSWORD, codes("111111", "222222", "333333")[0],
                          say=lambda m: None)
    out = "\n".join(lines(capsys))
    assert out.count("event=signin_code_wrong") == 3 and "event=signin_failed" in out
    assert "111111" not in out


# --- the connector's own requests ---------------------------------------------------------------

class Backend:
    def health(self):
        return {"ok": True}

    def submit(self, req):
        return {"ok": True, "provider_id": "9", "reference": "R9", "status": "Submitted"}

    def preview(self, req):
        raise smart.SignInNeeded("The session with Smart has expired: sign in again.")

    def status(self, req):
        raise RuntimeError("boom at record 12345")


@pytest.fixture
def server():
    httpd = connector.make_server(("127.0.0.1", 0), TOKEN, Backend())
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def post(url, path, body=None, token=TOKEN):
    req = urllib.request.Request(url + path, data=json.dumps(body or {}).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        return urllib.request.urlopen(req, timeout=5).status
    except urllib.error.HTTPError as err:
        return err.code


def test_each_request_logs_method_path_status_and_time_but_not_the_token(server, capsys):
    assert post(server, "/v1/health") == 200
    assert post(server, "/v1/submit", {"confirm": True, "expense": EXPENSE, "invoice": INVOICE}) == 200
    out = "\n".join(lines(capsys))
    assert "event=request method=GET path=/v1/health status=200 ms=" in out
    assert "event=request method=POST path=/v1/submit status=200 ms=" in out
    assert TOKEN not in out and "Vendor" not in out and EXPENSE["vendor"] not in out


def test_a_bad_token_is_logged_as_a_warning_with_the_caller(server, capsys):
    assert post(server, "/v1/health", token="x" * 40) == 401
    out = "\n".join(lines(capsys))
    assert "level=warn event=auth_failed path=/v1/health client=127.0.0.1" in out and "x" * 40 not in out


def test_the_health_check_is_not_logged_at_info(server, capsys):
    urllib.request.urlopen(server + "/healthz", timeout=5)
    assert lines(capsys) == []


def test_expired_session_and_errors_are_logged_with_the_outcome(server, capsys):
    assert post(server, "/v1/preview", {"expense": EXPENSE}) == 409
    assert post(server, "/v1/status", {"provider_ids": ["1"]}) == 500
    out = "\n".join(lines(capsys))
    assert "level=warn event=signin_needed job=preview" in out
    assert 'level=error event=job_error job=status error=RuntimeError reason="boom at record 12345"' in out


def test_a_submitted_claim_is_logged_by_reference(server, capsys):
    post(server, "/v1/submit", {"confirm": True, "expense": EXPENSE, "invoice": INVOICE})
    assert any("event=claim_submitted" in line and "reference=R9" in line for line in lines(capsys))
