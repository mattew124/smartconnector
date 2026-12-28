"""P-384 (ES384) and Ed25519 (EdDSA) signed JWT authorisation of the claims connector (RFC 7519, 8037, 7638, 8725)."""
import base64
import hashlib
import hmac
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import connector  # noqa: E402

LEGACY = "L" * 40


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def pub_pem(key):
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def alg_of(key):
    return "ES384" if isinstance(key, ec.EllipticCurvePrivateKey) else "EdDSA"


def make_token(key, kid=None, **over):
    now = int(time.time())
    claims = {"iss": "garagebooks", "aud": "claims-connector", "iat": now, "exp": now + 60, "jti": f"j{time.time_ns()}"}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    kid = kid or connector.key_id(key.public_key())
    return jwt.encode(claims, key, algorithm=alg_of(key), headers={"kid": kid})


def new_key(kind):
    return ec.generate_private_key(ec.SECP384R1()) if kind == "p384" else Ed25519PrivateKey.generate()


@pytest.fixture(params=["p384", "ed25519"])
def key(request):
    return new_key(request.param)


class Backend:
    def health(self):
        return {"ok": True}


def start(keys=None, tokens=()):
    httpd = connector.make_server(("127.0.0.1", 0), list(tokens), Backend(), keys=keys)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


@pytest.fixture
def srv(key):
    keys = {connector.key_id(key.public_key()): key.public_key()}
    httpd, url = start(keys)
    yield url
    httpd.shutdown()


def get(url, path="/v1/health", bearer=None):
    headers = {} if bearer is None else {"Authorization": f"Bearer {bearer}"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url + path, headers=headers), timeout=5) as r:
            return r.status, json.loads(r.read()), r.headers
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}"), err.headers


def assert_rejected(resp):
    status, body, headers = resp
    assert status == 401 and body == {"ok": False, "error": "unauthorised"}
    assert headers["WWW-Authenticate"].startswith("Bearer")


# --- thumbprint ----------------------------------------------------------------------------

def test_kid_matches_rfc8037_appendix_a3_example():
    raw = base64.urlsafe_b64decode("11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo=")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    pub = Ed25519PublicKey.from_public_bytes(raw)
    assert connector.key_id(pub) == "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"


def test_a_p384_kid_is_the_sha384_rfc7638_thumbprint():
    key = new_key("p384")
    numbers = key.public_key().public_numbers()
    x, y = (b64u(n.to_bytes(48, "big")) for n in (numbers.x, numbers.y))
    canon = f'{{"crv":"P-384","kty":"EC","x":"{x}","y":"{y}"}}'.encode()
    assert connector.key_id(key.public_key()) == b64u(hashlib.sha384(canon).digest())


def test_a_token_whose_alg_does_not_fit_its_key_is_rejected():
    """EdDSA claimed for a P-384 key and ES384 claimed for an Ed25519 key: the alg follows the key, not the token."""
    p384, ed = new_key("p384"), new_key("ed25519")
    keys = {connector.key_id(p384.public_key()): p384.public_key(), connector.key_id(ed.public_key()): ed.public_key()}
    httpd, url = start(keys)
    try:
        now = int(time.time())
        for signer, kid_of, alg in ((ed, p384, "EdDSA"), (p384, ed, "ES384")):
            claims = {"iss": "garagebooks", "aud": "claims-connector", "iat": now, "exp": now + 60, "jti": "x" + alg}
            token = jwt.encode(claims, signer, algorithm=alg, headers={"kid": connector.key_id(kid_of.public_key())})
            assert_rejected(get(url, bearer=token))
    finally:
        httpd.shutdown()


def test_kid_is_the_rfc7638_computation_for_ed25519():
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    canon = b'{"crv":"Ed25519","kty":"OKP","x":"' + b64u(raw).encode() + b'"}'
    assert connector.key_id(key.public_key()) == b64u(hashlib.sha256(canon).digest())


# --- accepted / rejected tokens --------------------------------------------------------------

def test_valid_token_accepted(srv, key):
    assert get(srv, bearer=make_token(key))[0] == 200


def test_no_header_gets_bare_bearer_challenge(srv):
    status, body, headers = get(srv)
    assert status == 401 and headers["WWW-Authenticate"] == "Bearer"


def test_invalid_token_challenge_names_the_error(srv):
    status, _, headers = get(srv, bearer="garbage")
    assert status == 401 and headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'


def test_hs256_with_public_key_as_secret_rejected(srv, key):
    kid = connector.key_id(key.public_key())
    head = b64u(json.dumps({"alg": "HS256", "typ": "JWT", "kid": kid}).encode())
    now = int(time.time())
    claims = {"iss": "garagebooks", "aud": "claims-connector", "iat": now, "exp": now + 60, "jti": "x1"}
    body = b64u(json.dumps(claims).encode())
    sig = b64u(hmac.new(pub_pem(key), f"{head}.{body}".encode(), hashlib.sha256).digest())
    assert_rejected(get(srv, bearer=f"{head}.{body}.{sig}"))


def test_alg_none_rejected(srv, key):
    now = int(time.time())
    claims = {"iss": "garagebooks", "aud": "claims-connector", "iat": now, "exp": now + 60, "jti": "x2"}
    tok = jwt.encode(claims, None, algorithm="none", headers={"kid": connector.key_id(key.public_key())})
    assert_rejected(get(srv, bearer=tok))


def test_unknown_kid_rejected(srv, key):
    assert_rejected(get(srv, bearer=make_token(key, kid="nope")))


def test_bad_signature_rejected(srv, key):
    other = new_key("p384" if isinstance(key, ec.EllipticCurvePrivateKey) else "ed25519")
    assert_rejected(get(srv, bearer=make_token(other, kid=connector.key_id(key.public_key()))))


@pytest.mark.parametrize("over", [
    {"aud": "someone-else"},
    {"iss": "mallory"},
    {"exp": int(time.time()) - 120, "iat": int(time.time()) - 180},
    {"jti": None},
    {"exp": None},
    {"iat": None},
    {"exp": int(time.time()) + 400, "iat": int(time.time())},
    {"iat": int(time.time()) + 120, "exp": int(time.time()) + 180},
])
def test_bad_claims_rejected(srv, key, over):
    assert_rejected(get(srv, bearer=make_token(key, **over)))


def test_replayed_jti_rejected(srv, key):
    tok = make_token(key)
    assert get(srv, bearer=tok)[0] == 200
    assert_rejected(get(srv, bearer=tok))


def test_healthz_stays_open(srv):
    assert get(srv, "/healthz")[0] == 200


# --- loading keys --------------------------------------------------------------------------------

def test_load_keys_reads_pub_files_and_skips_bad_ones(tmp_path, key, capsys):
    (tmp_path / "live.pub").write_bytes(pub_pem(key))
    (tmp_path / "empty.pub").write_text("")
    (tmp_path / "junk.pub").write_text("-----BEGIN PUBLIC KEY-----\nSECRETISH\n-----END PUBLIC KEY-----\n")
    from cryptography.hazmat.primitives.asymmetric import rsa
    rsa_pub = rsa.generate_private_key(65537, 2048).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    (tmp_path / "rsa.pub").write_bytes(rsa_pub)
    p256 = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    (tmp_path / "p256.pub").write_bytes(p256)
    (tmp_path / "notes.txt").write_text("ignored")
    keys = connector.load_keys(tmp_path)
    assert list(keys) == [connector.key_id(key.public_key())]
    err = capsys.readouterr().err
    for name in ("empty.pub", "junk.pub", "rsa.pub", "p256.pub"):
        assert name in err
    assert "SECRETISH" not in err and "notes.txt" not in err


def test_load_keys_missing_dir_is_empty(tmp_path):
    assert connector.load_keys(tmp_path / "none") == {}


# --- legacy static token (transition) ---------------------------------------------------------------

def test_legacy_token_accepted_with_a_warning(capsys):
    httpd, url = start(keys={}, tokens=[LEGACY])
    connector.smart.set_log_level("info")
    try:
        assert get(url, bearer=LEGACY)[0] == 200
        err = capsys.readouterr().err
        assert "level=warn event=legacy_token_used" in err
        assert LEGACY not in err
        assert_rejected(get(url, bearer="X" * 40))
    finally:
        connector.smart.set_log_level("off")
        httpd.shutdown()


def test_signed_token_works_beside_legacy(key, capsys):
    httpd, url = start({connector.key_id(key.public_key()): key.public_key()}, [LEGACY])
    try:
        assert get(url, bearer=make_token(key))[0] == 200
        assert "legacy" not in capsys.readouterr().err
    finally:
        httpd.shutdown()


def test_server_refuses_neither_keys_nor_tokens():
    with pytest.raises(ValueError):
        connector.make_server(("127.0.0.1", 0), [], Backend(), keys={})


def test_legacy_file_optional_when_keys_exist(tmp_path):
    assert connector.read_token(tmp_path / "absent", "", required=False) is None
    f = tmp_path / "t"
    f.write_text(LEGACY + "\n")
    assert connector.read_token(f, "", required=False) == LEGACY


def test_main_refuses_to_start_with_no_keys_and_no_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(connector, "TOKEN_FILE", tmp_path / "absent")
    monkeypatch.setenv("SMART_CONNECTOR_KEYS_DIR", str(tmp_path / "nokeys"))
    monkeypatch.setenv("SMART_CONNECTOR_EXTRA_TOKEN_FILE", str(tmp_path / "absent2"))
    with pytest.raises(SystemExit) as exc:
        connector.main(["serve", "--bind", "127.0.0.1", "--port", "0"])
    assert "key" in str(exc.value).lower()


def test_main_starts_with_keys_only(tmp_path, monkeypatch, key):
    (tmp_path / "live.pub").write_bytes(pub_pem(key))
    monkeypatch.setattr(connector, "TOKEN_FILE", tmp_path / "absent")
    monkeypatch.setenv("SMART_CONNECTOR_KEYS_DIR", str(tmp_path))
    monkeypatch.setenv("SMART_CONNECTOR_EXTRA_TOKEN_FILE", str(tmp_path / "absent2"))
    started = []

    class Stop(Exception):
        pass

    def fake_make(address, tokens, backend, keys=None, reload_keys=None):
        started.append((tokens, keys))
        raise Stop

    monkeypatch.setattr(connector, "make_server", fake_make)
    with pytest.raises(Stop):
        connector.main(["serve", "--bind", "127.0.0.1", "--port", "0"])
    tokens, keys = started[0]
    assert tokens == [] and list(keys) == [connector.key_id(key.public_key())]


def test_loading_an_ed25519_key_warns_to_replace_it(tmp_path, capsys):
    (tmp_path / "old.pub").write_bytes(pub_pem(new_key("ed25519")))
    (tmp_path / "new.pub").write_bytes(pub_pem(new_key("p384")))
    assert len(connector.load_keys(tmp_path)) == 2
    err = capsys.readouterr().err
    assert "old.pub" in err and "Ed25519" in err and "P-384" in err and "new.pub" not in err


# --- keys added while the connector runs ---------------------------------------------------------------------------

def test_a_key_added_to_the_folder_is_picked_up_without_a_restart(tmp_path):
    old, new = new_key("ed25519"), new_key("p384")
    (tmp_path / "old.pub").write_bytes(pub_pem(old))
    clock = [1000.0]
    verifier = connector.TokenVerifier(connector.load_keys(tmp_path), now=lambda: clock[0],
                                       reload=lambda: connector.load_keys(tmp_path))
    now = int(time.time())
    clock[0] = now
    stranger = make_token(new, iat=now, exp=now + 60)
    assert verifier.verify(stranger) is False                      # not in the folder yet
    (tmp_path / "new.pub").write_bytes(pub_pem(new))
    assert verifier.verify(make_token(new, iat=now, exp=now + 60)) is False   # looked again too soon: rate limited
    clock[0] = now + 11
    assert verifier.verify(make_token(new, iat=now + 11, exp=now + 71)) is True


def test_an_unreadable_folder_never_empties_the_keys(tmp_path):
    key = new_key("p384")
    (tmp_path / "a.pub").write_bytes(pub_pem(key))
    now = int(time.time())
    clock = [now]
    verifier = connector.TokenVerifier(connector.load_keys(tmp_path), now=lambda: clock[0], reload=lambda: {})
    clock[0] = now + 11
    assert verifier.verify(make_token(new_key("ed25519"), iat=now + 11, exp=now + 71)) is False   # triggers a reload that finds nothing
    assert verifier.verify(make_token(key, iat=now + 11, exp=now + 71)) is True
