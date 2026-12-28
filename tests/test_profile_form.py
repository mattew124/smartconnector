"""GET /v1/profile and POST /v1/form: the owner's details and the provider's blank form, for a caller that fills it in."""
import base64
import json

import pytest

import connector
import smart
from test_connector import call, server  # noqa: F401
from test_http import fake, write_state  # noqa: F401


@pytest.fixture
def backend(fake, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(connector, "PROFILE_FILE", tmp_path / "data" / "profile.json")
    monkeypatch.setattr(connector, "FORMS_DIR", tmp_path / "data" / "forms")
    write_state(fake)
    return connector.SmartBackend()


def values(answer):
    return {v["key"]: v["value"] for v in answer["values"]}


def url():
    return smart.MEMBER_SITE + "/form/download/100_Example%20Form.pdf"


def test_profile_gives_only_the_listed_details_of_the_current_employment(backend):
    answer = backend.profile()
    assert values(answer) == {"employer_name": "Example Pty Ltd", "given_name": "Alex", "surname": "Example",
                              "mobile": "0400000000", "payroll_number": "7654321", "account_number": "1234567"}
    assert all(v["label"] for v in answer["values"])
    kept = connector.PROFILE_FILE.read_text()
    assert "111111111" not in kept + json.dumps(answer) and "062000" not in kept + json.dumps(answer)
    assert connector.PROFILE_FILE.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("level", ["info", "debug"])
def test_the_account_record_is_never_logged(backend, capsys, level):
    smart.set_log_level(level)
    backend.profile()
    out = capsys.readouterr().err
    assert "event=api_call" in out
    assert "111111111" not in out and "062000" not in out and "Alex" not in out


def test_profile_answers_signed_out_from_what_was_kept(backend):
    first = backend.profile()
    smart.STATE_FILE.unlink()
    assert backend.profile() == first


def test_profile_needs_a_sign_in_when_nothing_is_kept(backend):
    smart.STATE_FILE.unlink()
    with pytest.raises(smart.SignInNeeded):
        backend.profile()


def test_form_is_fetched_kept_on_disk_and_served_from_there_when_signed_out(backend, fake):  # noqa: F811
    fresh = backend.form({"url": url()})
    assert base64.b64decode(fresh["data_base64"]) == fake.form_pdf
    assert fresh["name"] == "100_Example Form.pdf" and fresh["cached"] is False and len(fresh["sha256"]) == 64
    assert [p.read_bytes() for p in connector.FORMS_DIR.glob("*.pdf")] == [fake.form_pdf]
    smart.STATE_FILE.unlink()
    kept = backend.form({"url": url()})
    assert kept["cached"] is True
    assert {k: kept[k] for k in ("data_base64", "sha256", "fetched_at")} == {
        k: fresh[k] for k in ("data_base64", "sha256", "fetched_at")}


def test_a_new_version_of_the_form_replaces_the_kept_one(backend, fake):  # noqa: F811
    old = backend.form({"url": url()})
    fake.form_pdf = b"%PDF-1.7 version two"
    assert backend.form({"url": url()})["sha256"] != old["sha256"]


@pytest.mark.parametrize("page", [None, b"<html>sign in</html>", b"%PDF-" + b"x" * (3 * 1048576)],
                         ids=["gone", "not-a-pdf", "too-large"])
def test_a_bad_answer_never_replaces_the_kept_form(backend, fake, page):  # noqa: F811
    good = backend.form({"url": url()})
    fake.form_pdf = page
    again = backend.form({"url": url()})
    assert again["cached"] is True and again["sha256"] == good["sha256"]


@pytest.mark.parametrize("address", ["", "https://example.com/form.pdf", "file:///etc/passwd",
                                     "https://account.smartsalary.com.au.example.com/f.pdf", None, 3],
                         ids=["empty", "other-host", "file", "lookalike", "none", "number"])
def test_only_the_providers_own_addresses_are_fetched(backend, address):
    with pytest.raises(connector.RequestError):
        backend.form({"url": address})


def test_both_calls_need_the_token(server):  # noqa: F811
    address, stand_in = server
    assert call(address, "/v1/profile")[0] == 200
    assert call(address, "/v1/form", {"url": "u"})[1]["name"] == "form.pdf"
    assert call(address, "/v1/profile", token="wrong")[0] == 401
    assert call(address, "/v1/form", {"url": "u"}, token="wrong")[0] == 401
    assert stand_in.calls == [("form", "u")]
