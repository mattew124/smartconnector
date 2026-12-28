#!/usr/bin/env python3
# =============================================================================
# smart.py — Smart Salary member portal (portal.smart.com.au)
# -----------------------------------------------------------------------------
# Signs in to the portal with a headless browser (the only step that needs one),
# then calls Smart's own API over plain HTTP with the session it saved: payment
# history, balances, claims and rego renewals.
#
#   smart.py signin   sign in and save the session (run it in your own terminal:
#                     it may ask for the code Smart sends you)
#   smart.py check    is the saved session still signed in? (plain HTTP)
#   smart.py recon    (browser) visit the portal's pages read-only and write recon.json:
#                     each API call's method, path (ids taken out), status and
#                     the SHAPE of its JSON (keys and types, never values), and
#                     each form's fields (names, labels, types, options)
#
# The password comes from a login file or Bitwarden/Vaultwarden. It is sent to Smart's
# sign-in only, and never printed, logged or put on a command line. The session
# (cookies) is saved in SMART_STATE_DIR, owner only; keep that on tmpfs if a reboot
# should sign you out.
#
# Not affiliated with, endorsed by or supported by Smart (Smartsalary / Smartleasing).
#
# recon never follows a link that signs out, submits, cancels or deletes, and
# leaves the portal's own site alone otherwise. Its output holds no personal
# values, so it is safe to read in a Claude Code session.
# =============================================================================

import argparse
import contextlib
import json
import os
import re
import subprocess  # nosec B404 - runs the bw CLI with a fixed argv
import sys
import time
import urllib.request
from datetime import UTC
from pathlib import Path
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, unquote

def parse_env_file(path):
    """KEY=VALUE lines of a file as a dict (comments, blank lines, 'export ' and quotes allowed)."""
    out = {}
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def load_config(path):
    """Settings from a KEY=VALUE file. A variable already in the environment wins. Returns the
    names it set."""
    path = Path(path)
    if not path.is_file():
        return []
    done = []
    for key, value in parse_env_file(path).items():
        if key not in os.environ:
            os.environ[key] = value
            done.append(key)
    return done


CONFIG_FILE = Path(os.environ.get("SMART_CONFIG", Path.home() / ".config/smartsalary/smartsalary.env"))
load_config(CONFIG_FILE)

PORTAL = "https://portal.smart.com.au"
LOGIN_URL = PORTAL + "/auth/login"
# After sign-in the portal hands over to Smart's older member site; recon maps both.
SITE_HOSTS = ("portal.smart.com.au", "account.smartsalary.com.au")
LOGIN_HOSTS = ("portal.smart.com.au", "smartsalarysmartleasing.b2clogin.com", "smartsalary.com.au",
               "smart.com.au")

def _default_state_dir():
    """The user's runtime folder (tmpfs: a reboot signs out) when there is one."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "smartsalary" if runtime else Path.home() / ".local/state/smartsalary"


STATE_DIR = Path(os.environ.get("SMART_STATE_DIR") or _default_state_dir())
RECON_DIR = Path(os.environ.get("SMART_RECON_DIR", Path.home() / ".local/share/smartsalary"))
# The "bw" login source: your own unlocked Bitwarden CLI session, read from a file.
BW_TOKEN_FILE = Path(os.environ.get("SMART_BW_SESSION_TOKEN_FILE", Path.home() / ".config/smartsalary/bw-session"))
BW_APPDATA = Path(os.environ.get("SMART_BW_SESSION_APPDATA", Path.home() / ".config/Bitwarden CLI"))
# The "vault" login source: a Bitwarden/Vaultwarden account unlocked with the master password kept in
# HashiCorp Vault. Its bw data folder, and the KV path (mount "secret") holding a master_password field.
VAULT_BW_APPDATA = Path(os.environ.get("SMART_BW_APPDATA", Path.home() / ".config/smartsalary/bw"))
BW_VAULT_PATH = os.environ.get("SMART_BW_VAULT_PATH", "")
# The container's source: a file with SMART_PORTAL_USERNAME and SMART_PORTAL_PASSWORD. When it
# exists, sign-in uses it and needs neither bw nor vault.
CREDENTIALS_FILE = Path(os.environ.get("SMART_CREDENTIALS_FILE", "/secrets/portal.env"))
# The token the vault CLI uses, when VAULT_TOKEN isn't set.
VAULT_TOKEN_FILE = Path(os.environ.get("SMART_VAULT_TOKEN_FILE", Path.home() / ".vault-token"))
if os.environ.get("SMART_VAULT_ADDR"):
    os.environ.setdefault("VAULT_ADDR", os.environ["SMART_VAULT_ADDR"])


def vault_env():
    """The environment for the vault CLI: VAULT_TOKEN as given, else from VAULT_TOKEN_FILE."""
    env = dict(os.environ)
    if not env.get("VAULT_TOKEN") and VAULT_TOKEN_FILE.is_file():
        env["VAULT_TOKEN"] = VAULT_TOKEN_FILE.read_text().strip()
    return env

UNSAFE_LINK = re.compile(r"log-?out|sign-?out|logoff|delete|remove|cancel|submit|withdraw|cease|"
                         r"bank|payroll|personal|contact-?detail|address|password|unsubscribe|"
                         r"\.(pdf|csv|xlsx?|zip)$", re.I)
# Pages of the member site the portal hands over to that recon may open (goto=…)
HANDOFF_GOTO = ("my-txn", "track-eclaim", "my-vehicles", "forms", "faq")
HANDOFF = re.compile(r"https://account\.smartsalary\.com\.au/ad_bc_login/\?[^\"'\s<>]+")
ID_SEGMENT = re.compile(r"^(\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|"
                        r"[0-9a-f]{24,})$", re.I)
DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
DATE = re.compile(r"^(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2} \w{3,9} \d{4})$")
MONEY = re.compile(r"^-?\$-?[\d,]+(\.\d+)?$")

# scrub(): page text kept as words, personal values replaced by a placeholder.
SCRUB = (
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "{email}"),
    (re.compile(r"-?\$\s?-?[\d,]*\d(\.\d+)?"), "{money}"),
    (re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|"
                r"\d{1,2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{4})\b", re.I), "{date}"),
    (re.compile(r"\b(Welcome(?: back)?|Hi|Hello|Hey|G'day),?\s+[A-Z][\w'-]*(\s+[A-Z][\w'-]*)*"),
     r"\1 {name}"),
    # any word of 4 or more letters, digits and hyphens with a digit in it: a member number,
    # package id, rego, BSB or account number
    (re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9-]*\d)[A-Za-z0-9][A-Za-z0-9-]{3,}(?![A-Za-z0-9])"), "{n}"),
)


class SmartError(Exception):
    """A problem to report to the user as one line, without a traceback."""


class SignInNeeded(SmartError):
    """No saved session, or it has expired: sign in again (an SMS code is needed)."""


# --- logging: one logfmt line to stderr per event (docker compose logs -> Loki) -----------------
# Off until the connector turns it on (set_log_level), so the CLI's terminal stays quiet. Calls to
# Smart are logged exactly, personal details included (treat the logs as sensitive); only login
# credentials (password, tokens, cookies, SMS and sign-in codes) are taken out.

LOG_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40, "off": 99}
_log_level = LOG_LEVELS["off"]


def set_log_level(name):
    global _log_level
    if name not in LOG_LEVELS:
        raise ValueError(f"Log level must be one of {', '.join(LOG_LEVELS)}.")
    _log_level = LOG_LEVELS[name]


def _logfmt(value):
    text = "true" if value is True else "false" if value is False else str(value)
    # quoted as a JSON string, which logfmt readers undo: one line, and the value comes back exactly
    return json.dumps(text, ensure_ascii=False) if not text or re.search(r"[\s=\"\\]", text) else text


def log(level, event, **fields):
    if LOG_LEVELS[level] < _log_level:
        return
    parts = [f"level={level}", f"event={event}"]
    parts += [f"{key}={_logfmt(value)}" for key, value in fields.items() if value is not None]
    sys.stderr.write(" ".join(parts) + "\n")


# Names whose values sign someone in. In a URL or a sign-in form, OAuth's code and state do too (in an
# API body "Code" is a claim form's code, and "State" an address).
SECRET_KEY = re.compile(r"passw|^pass$|token(?!_type)|secret|authorization|cookie|csrf|verification_?code|^otp$", re.I)
SECRET_PARAM = re.compile(SECRET_KEY.pattern + r"|^(code|state|nonce|tx|sig)$", re.I)
JWT_LIKE = re.compile(r"eyJ[\w-]{5,}\.[\w-]+\.[\w-]*")


def _redact(value, key=""):
    if SECRET_KEY.search(key):
        return "<redacted>"
    if isinstance(value, dict):
        return {k: _redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, key) for v in value]
    return JWT_LIKE.sub("<redacted>", value) if isinstance(value, str) else value


def _redact_params(text):
    """name=value&... with credentials taken out and everything else left byte for byte."""
    out = []
    for pair in text.split("&"):
        name, equals, _value = pair.partition("=")
        out.append(f"{name}=<redacted>" if equals and SECRET_PARAM.search(unquote(name)) else pair)
    return "&".join(out)


SAID_MAX = 400


def _parsed(raw, ctype):
    """The body as JSON, or None. Smart labels some JSON errors text/plain, so the label isn't trusted."""
    if not raw or "html" in (ctype or ""):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _said_in(answer):
    """The message in a JSON answer, or None."""
    if isinstance(answer, str):
        return answer.strip() or None
    if isinstance(answer, dict):
        for key in ("DisplayMessage", "ExceptionMessage", "Message", "message"):
            if isinstance(answer.get(key), str) and answer[key].strip():
                return answer[key].strip()
    return None


def said_by(raw, ctype):
    """What a failed answer says, as one line fit to show the owner: the JSON's message, or the plain
    text itself. Never a page's HTML. Tokens are taken out and it is cut at SAID_MAX."""
    parsed = _parsed(raw, ctype)
    if parsed is not None:
        said = _said_in(parsed)
    elif not raw:
        said = None
    elif "html" in (ctype or "") or raw.lstrip().startswith(b"<"):
        said = "an HTML error page"
    elif (ctype or "").startswith("text/plain"):
        said = raw.decode("utf-8", "replace")
    else:
        said = None
    said = " ".join(JWT_LIKE.sub("<redacted>", said or "").split())
    if len(said) > SAID_MAX:
        said = said[:SAID_MAX] + "..."
    return said or "no message"


def _multipart_text(raw, ctype):
    """A multipart body as sent, with each file's bytes replaced by their count."""
    boundary = b"--" + ctype.split("boundary=", 1)[-1].strip().strip('"').encode()
    parts = raw.split(boundary)
    for i, part in enumerate(parts):
        head, gap, data = part.partition(b"\r\n\r\n")
        if gap and b'filename="' in head:
            size = len(data[:-2] if data.endswith(b"\r\n") else data)
            parts[i] = head + gap + f"<{size} bytes of file>\r\n".encode()
    return boundary.join(parts).decode("utf-8", "replace")


def body_text(raw, ctype):
    """A request or response body for the log, exactly and in full. Only login credentials are taken
    out, and a file's bytes (or any other binary) are given as a size. None when empty."""
    if not raw:
        return None
    kind = (ctype or "").split(";")[0].strip().lower() or "unknown"
    if kind.startswith("multipart/") and "boundary=" in ctype:
        return JWT_LIKE.sub("<redacted>", _multipart_text(raw, ctype))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None or "\x00" in text:
        return f"<{kind} {len(raw)} bytes>"
    if kind == "application/x-www-form-urlencoded":
        return JWT_LIKE.sub("<redacted>", _redact_params(text))
    try:
        parsed = json.loads(text)
    except ValueError:
        return JWT_LIKE.sub("<redacted>", text)
    redacted = _redact(parsed)
    return text if redacted == parsed else json.dumps(redacted, separators=(",", ":"), ensure_ascii=False)


def logged_url(url):
    """The address exactly as called, for the log, but for credentials in its query or fragment."""
    address, hash_, fragment = url.partition("#")
    address, mark, query = address.partition("?")
    return JWT_LIKE.sub("<redacted>", address + mark + (_redact_params(query) if mark else "")
                        + hash_ + (_redact_params(fragment) if hash_ else ""))


# --- pure helpers (unit-tested) ---------------------------------------------------------

def _is_id(text):
    """A path segment or JSON key that names a record or a person rather than a kind of thing."""
    return bool(ID_SEGMENT.match(text) or "@" in text or re.search(r"\d{3,}", text))


def scrub(text):
    """Page text with emails, money, dates, greeted names and id-like words replaced."""
    text = str(text or "")
    for pattern, repl in SCRUB:
        text = pattern.sub(repl, text)
    return text


def normalise_path(url):
    """An API URL with ids and query values taken out: '/api/claims/{id}?page={}'."""
    parts = urlsplit(url)
    path = "/".join("{id}" if seg and _is_id(seg) else seg for seg in parts.path.split("/"))
    if parts.query:
        path += "?" + "&".join(f"{key}={{}}" for key, _ in parse_qsl(parts.query, keep_blank_values=True))
    if parts.hostname and parts.hostname != urlsplit(PORTAL).hostname:  # keep which site it was
        path = parts.hostname + path
    return path


def shape(value, depth=6):
    """The keys and types of a JSON value, never the values themselves."""
    if depth <= 0:
        return "..."
    if isinstance(value, dict):
        return {("{id}" if _is_id(str(key)) else key): shape(val, depth - 1) for key, val in value.items()}
    if isinstance(value, list):
        out = {"list": len(value)}
        if value:
            first = next((v for v in value if isinstance(v, dict)), value[0])
            out["of"] = shape(first, depth - 1)
        return out
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "num"
    if value is None:
        return "null"
    text = str(value).strip()
    if DATETIME.match(text):
        return "str:datetime"
    if DATE.match(text):
        return "str:date"
    if MONEY.match(text):
        return "str:money"
    return "str"


def _is_portal_login(item):
    if item.get("type") != 1:
        return False
    uris = (item.get("login") or {}).get("uris") or []
    for entry in uris:
        host = urlsplit(entry.get("uri") or "").hostname or ""
        if any(host == h or host.endswith("." + h) for h in LOGIN_HOSTS):
            return True
    return False


def pick_login(items, name=None):
    """(username, password) from the one Vaultwarden login for the portal."""
    found = [i for i in items if _is_portal_login(i)]
    if name:
        found = [i for i in found if i.get("name") == name]
    if not found:
        raise SmartError("No Vaultwarden login for portal.smart.com.au"
                         + (f" named {name!r}" if name else "")
                         + ": add one with that site as its URI.")
    if len(found) > 1:
        names = ", ".join(repr(i.get("name")) for i in found)
        raise SmartError(f"Several Vaultwarden logins match ({names}): pick one with --item NAME.")
    login = found[0]["login"]
    return login.get("username"), login.get("password")


def _run_bw(argv, env):
    result = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)  # nosec B603 - fixed argv
    if result.returncode != 0:
        raise SmartError("bw failed: " + (result.stderr.strip().splitlines() or ["no message"])[-1])
    return result.stdout


def bw_credentials(token_file=BW_TOKEN_FILE, appdata=BW_APPDATA, name=None, session=None, run=_run_bw):
    """The portal login from a Bitwarden session: the one given, or the session token
    file. The session goes in the environment, not argv, so it never shows in a process list."""
    if session is None:
        token_file = Path(token_file)
        if not token_file.is_file() or not token_file.read_text().strip():
            raise SmartError(f"Bitwarden is locked: put the output of `bw unlock --raw` in {token_file} "
                             "(0600), or point SMART_BW_SESSION_TOKEN_FILE at it.")
        session = token_file.read_text().strip()
    env = dict(os.environ, BW_SESSION=session, BITWARDENCLI_APPDATA_DIR=str(appdata))
    out = run(["bw", "list", "items", "--search", "smart", "--nointeraction"], env)
    return pick_login(json.loads(out), name=name)


def file_credentials(path=None):
    """(username, password) from the rendered login file."""
    path = Path(path or CREDENTIALS_FILE)
    if not path.is_file():
        raise SmartError(f"No login file at {path} (portal.env): is it rendered and mounted?")
    values = parse_env_file(path)
    for key in ("SMART_PORTAL_USERNAME", "SMART_PORTAL_PASSWORD"):
        if not values.get(key):
            raise SmartError(f"{path} has no {key}.")
    return values["SMART_PORTAL_USERNAME"], values["SMART_PORTAL_PASSWORD"]


def login_source(choice):
    """'auto' means the login file when there is one, else Vault if a path is set, else bw."""
    if choice != "auto":
        return choice
    if CREDENTIALS_FILE.is_file():
        return "file"
    return "vault" if BW_VAULT_PATH else "bw"


def portal_login(choice="auto", item=None):
    source = login_source(choice)
    if source == "file":
        return file_credentials()
    if source == "vault":
        return bw_credentials(appdata=VAULT_BW_APPDATA, name=item, session=vault_session())
    return bw_credentials(name=item)


def vault_session(appdata=VAULT_BW_APPDATA, run=_run_bw):
    """Unlock the Bitwarden account in `appdata` with its master password from Vault. The password goes to bw through the environment (--passwordenv), never argv."""
    env = dict(os.environ, BITWARDENCLI_APPDATA_DIR=str(appdata))
    status = json.loads(run(["bw", "status", "--nointeraction"], env) or "{}").get("status")
    if status not in ("locked", "unlocked"):
        raise SmartError(f"The Vaultwarden account in {appdata} is not logged in: log it in "
                         "(bw login --apikey), or use --vault bw.")
    if not BW_VAULT_PATH:
        raise SmartError("Set SMART_BW_VAULT_PATH to the Vault path holding the master password.")
    password = run(["vault", "kv", "get", "-mount=secret", "-field=master_password", BW_VAULT_PATH],
                   vault_env()).strip()
    session = run(["bw", "unlock", "--passwordenv", "SMART_BW_PASSWORD", "--raw", "--nointeraction"],
                  dict(env, SMART_BW_PASSWORD=password)).strip()
    if not session:
        raise SmartError("bw unlock gave no session.")
    return session


def code_channel(value):
    """Where Smart sends the sign-in code: 'sms' (the default, and when unset) or 'email'. The caller
    chooses per sign-in (the connector's sign-in request, or --channel); there is no setting for it."""
    value = (value or "sms").strip().lower() if isinstance(value, (str, type(None))) else None
    if value not in ("sms", "email"):
        raise SmartError("channel must be sms or email.")
    return value


def code_prompt(channel="sms"):
    return f"Code from Smart ({'email' if channel == 'email' else 'SMS'}): "


CODE_IN_TEXT = re.compile(r"(?<!\d)\d{6}(?!\d)")
SMS_PACKAGES = ("messaging", "mms", "sms")  # Google Messages and the like
HA_URL = os.environ.get("SMART_HA_URL", "http://localhost:8123")
HA_ENTITY = os.environ.get("SMART_HA_ENTITY", "")  # empty: off
HA_TOKEN_FILE = Path(os.environ.get("SMART_HA_TOKEN_FILE", STATE_DIR / "ha-token"))
HA_TOKEN_VAULT_PATH = os.environ.get("SMART_HA_TOKEN_VAULT_PATH", "")


def code_in_notification(note, since):
    """The six-digit code in a phone notification that arrived after `since` from an SMS app,
    or None."""
    from datetime import datetime
    if not note or not note.get("last_changed"):
        return None
    if datetime.fromisoformat(note["last_changed"]) <= datetime.fromisoformat(since):
        return None
    package = (note.get("attributes") or {}).get("package")
    if package and not any(word in package.lower() for word in SMS_PACKAGES):
        return None
    codes = CODE_IN_TEXT.findall(str(note.get("state") or ""))
    return codes[0] if len(codes) == 1 else None


def ha_note_fetcher(entity=HA_ENTITY, token_file=HA_TOKEN_FILE, url=HA_URL, run=_run_bw):
    """A function returning the phone's last-notification sensor from Home Assistant. The token
    is the one in the token file, fetched from Vault (and cached there) if missing."""
    import urllib.request
    token_file = Path(token_file)
    if not token_file.is_file() or not token_file.read_text().strip():
        if not HA_TOKEN_VAULT_PATH:
            raise SmartError(f"put a Home Assistant token in {token_file}")
        private_dir(token_file.parent)
        token = run(["vault", "kv", "get", "-mount=secret", "-field=credential", HA_TOKEN_VAULT_PATH],
                    vault_env()).strip()
        old = os.umask(0o077)
        try:
            token_file.write_text(token)
        finally:
            os.umask(old)
    token = token_file.read_text().strip()

    def fetch():
        req = urllib.request.Request(f"{url}/api/states/{entity}",
                                     headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310 - fixed local URL
            return json.loads(resp.read())

    return fetch


def _utc_now():
    from datetime import datetime
    return datetime.now(UTC).isoformat()


def code_waiter(path, fetch_note=None, timeout_s=1800, now=_utc_now, sleep=None, say=print):
    """An ask_code for when nobody is at the terminal: wait for the code from the phone (Home
    Assistant's last-notification sensor) or in a file, whichever comes first. The code is
    never printed; the file is read once and removed."""
    import time
    sleep = sleep or time.sleep
    path = Path(path)

    def ask(_prompt):
        since = now()
        where = (f"from the phone ({HA_ENTITY}) or in {path}" if fetch_note
                 else f"in {path} ('smart.py code DIGITS' puts it there)")
        say(f"Smart wants a code: waiting for it {where}, up to {timeout_s // 60} min.")
        sys.stdout.flush()
        for _ in range(timeout_s):
            if path.is_file() and path.read_text().strip():
                code = path.read_text().strip()
                path.unlink()
                return code
            if fetch_note:
                try:
                    code = code_in_notification(fetch_note(), since)
                except Exception:  # noqa: BLE001 - HA down or slow: keep waiting for the file
                    code = None
                if code:
                    say("Code read from the phone.")
                    return code
            sleep(1)
        raise SmartError("No code arrived in time.")

    return ask


def code_from_file(path, timeout_s=1800, sleep=None, say=print):
    """code_waiter without the phone."""
    return code_waiter(path, timeout_s=timeout_s, sleep=sleep, say=say)


def private_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def save_state(context, path):
    path = Path(path)
    private_dir(path.parent)
    old = os.umask(0o077)
    try:
        context.storage_state(path=str(path))
    finally:
        os.umask(old)
    os.chmod(path, 0o600)


def handoff_links(html, site=None):
    """The portal's hand-off links to the member site, for the allowed pages only, once each."""
    import html as htmllib
    pattern = re.compile(re.escape(site) + r"/ad_bc_login/\?[^\"'\s<>]+") if site else HANDOFF
    out, gotos = [], set()
    for match in pattern.findall(html):
        url = htmllib.unescape(match)
        goto = dict(parse_qsl(urlsplit(url).query)).get("goto")
        if goto in HANDOFF_GOTO and goto not in gotos:
            gotos.add(goto)
            out.append(url)
    return out


def page_key(url):
    """recon.json's key for a page: its normalised path, and for a hand-off link its goto."""
    goto = dict(parse_qsl(urlsplit(url).query)).get("goto")
    return normalise_path(url) + (f" goto={goto}" if goto else "")


def signed_in_url(url):
    """True on a member page of either site, false on a sign-in page or anywhere else."""
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.hostname in SITE_HOSTS
            and "/auth/" not in parts.path.lower() and "login" not in parts.path.lower())


def safe_links(hrefs, base=PORTAL + "/"):
    """Pages recon may visit: on the portal's sites, once each, nothing that acts. Relative
    links resolve against the page they were found on."""
    out = []
    for href in hrefs:
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(base, href).split("#")[0]
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in SITE_HOSTS:
            continue
        if UNSAFE_LINK.search(parts.path) or UNSAFE_LINK.search(parts.query):
            continue
        if url not in out:
            out.append(url)
    return out


# Single-page portal tiles recon may click: links with no address whose text names a place to go.
CLICK_NAV = re.compile(r"^(view|claim history|submit claim|my |transactions|statements?|history|"
                       r"payments?|deductions|e-?claims|benefits|vehicle|car|account|profile|"
                       r"activity|budget|package)", re.I)
CLICK_NEVER = re.compile(r"log ?out|sign ?out|delete|remove|cancel|withdraw|download|chat|help|"
                         r"calculat|email|call|close|ok$|continue$", re.I)


def clickable_texts(elements):
    """Texts of the address-less links recon may click, in page order, once each. Only link-like
    tiles naming a place (View…, Claim History, Submit claim — which opens a form, nothing is
    filled or pressed on it); never sign-out, cancel, download, chat or a bare Continue."""
    out = []
    for el in elements:
        text = (el.get("text") or "").strip()
        if el.get("tag") != "A" or el.get("href") or not text or "\n" in text or len(text) > 40:
            continue
        if CLICK_NEVER.search(text) or not CLICK_NAV.search(text):
            continue
        if text not in out:
            out.append(text)
    return out


# --- phase 2a: history (pure parts) -------------------------------------------------------

PRODWS = "https://prodws.smartsalary.com.au/v2/api"
B2C = "https://smartsalarysmartleasing.b2clogin.com"  # Smart's Azure AD B2C (sign-in)
HISTORY_FILE = RECON_DIR / "history.json"


def fetch_pages(get, path, list_key, total_key, params, page_size=100, max_pages=500, also=None):
    """Every row of a paged list from Smart's API. Pages start at 1 (0 is read as 1). `also` is {key: list}:
    each page's list under that key is added to it (the transactions' BalancesList comes with every page)."""
    rows = []
    for index in range(1, max_pages + 1):
        body = get(path, dict(params, pageIndex=index, pageSize=page_size))
        page = body.get(list_key) or []
        rows += page
        for key, side in (also or {}).items():
            side += body.get(key) or []
        if not page or len(rows) >= (body.get(total_key) or 0):
            break
    return rows


def transaction_records(rows):
    """Smart's transactions, trimmed to what a connector caller needs. Smart gives them no id, so the key
    is their content plus a count, which tells apart two identical rows on the same day."""
    import hashlib
    out, counts = [], {}
    for t in rows:
        rec = {"date": (t.get("TrxDate") or "")[:10], "amount": t.get("Amount"), "gst": t.get("GST"),
               "fbt": t.get("FBT"), "type": t.get("TrxType"), "status": t.get("TrxStatus"),
               "benefit_code": t.get("BenefitCode"), "benefit": t.get("BenefitDescription"),
               "payee": t.get("PaymentCreditor"), "rego": t.get("VehicleRego"),
               "vehicle_id": t.get("PropVehicleId"), "benefit_id": t.get("PropBenId")}
        digest = hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()[:16]
        counts[digest] = counts.get(digest, 0) + 1
        rec["key"] = f"{digest}#{counts[digest]}"
        rec["tax_type"] = t.get("TaxType")   # after the digest: history saved without it keeps its keys
        out.append(rec)
    return out


def daily_deductions(rows):
    """Smart's daily balance rows (BalancesList) as the pre-tax and post-tax salary taken on each pay date:
    [{date, pre_tax, post_tax}], oldest first, days with neither left out. Every transactions page carries
    the list, so a date seen twice counts once."""
    days = {}
    for r in rows or []:
        day = (r.get("Date") or "")[:10]
        pre, post = r.get("DailyPreTaxDeduction") or 0.0, r.get("DailyPostTaxDeduction") or 0.0
        if day and (pre or post):
            days[day] = {"date": day, "pre_tax": pre, "post_tax": post}
    return [days[d] for d in sorted(days)]


def claim_records(rows):
    """Smart's claims with their expense lines, keyed by Smart's own claim id."""
    out = []
    for c in rows:
        out.append({"key": str(c.get("Id")), "reference": c.get("ReferenceNumber"), "code": c.get("ClaimCode"),
                    "status": c.get("ClaimStatus"), "created": c.get("DateCreate"),
                    "expenses": [{"id": e.get("ExpenseId"), "type": e.get("ExpenseType"),
                                  "status": e.get("ExpenseStatus"), "benefit": e.get("BenefitName"),
                                  "date": (e.get("ExpenseDate") or "")[:10], "amount": e.get("Amount"),
                                  "gst": e.get("GST"), "to_be_paid": e.get("AmountToBePaid"),
                                  "paid": e.get("DatePaid"), "vehicle_id": e.get("VehicleId")}
                                 for e in c.get("Expenses") or []]})
    return out


def merge_history(path, new):
    """Merge new transactions and claims into the history file by key: nothing is added twice,
    a claim's later status replaces its earlier one. Returns how many keys were new."""
    path = Path(path)
    old = json.loads(path.read_text()) if path.is_file() else {}
    added = {}
    merged = {}
    for kind in ("transactions", "claims"):
        rows = {r["key"]: r for r in old.get(kind, [])}
        added[kind] = sum(1 for r in new.get(kind, []) if r["key"] not in rows)
        rows.update({r["key"]: r for r in new.get(kind, [])})
        merged[kind] = sorted(rows.values(), key=lambda r: (r.get("date") or r.get("created") or "", r["key"]))
    private_dir(path.parent)
    tmp = path.with_suffix(".tmp")
    old_mask = os.umask(0o077)
    try:
        tmp.write_text(json.dumps(merged, indent=1))
    finally:
        os.umask(old_mask)
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return added


BALANCE_FILE = RECON_DIR / "balance.json"


def dashboard_balances(body):
    """Available spend now and the pay deductions, from Smart's dashboard."""
    data = {}
    for widget in (body.get("Dashboard") or {}).get("WidgetDTOList") or []:
        if isinstance(widget.get("Data"), dict) and "SpendableBalance" in widget["Data"]:
            data = widget["Data"]
            break
    return {"available_reimbursement": data.get("AvailableReimbursementBalance"),
            "spendable": data.get("SpendableBalance"), "account_balance": data.get("AccountBalance"),
            "last_deduction": data.get("LastPayCycleDeduction"),
            "last_deduction_date": (data.get("LastPayCycleDeductionDate") or "")[:10] or None,
            "next_deduction": data.get("NextPayCycleDeduction"),
            "next_deduction_date": (data.get("NextPayCycleDeductionDate") or "")[:10] or None}


def _pools(rows):
    out = []
    for r in rows or []:
        budget, spent = r.get("AnnualBudget"), r.get("ActualSpending")
        out.append({"pool": r.get("Name"), "budget": budget, "spent": spent,
                    "prorated_budget": r.get("ProratedBudget"), "projected": r.get("ProjectedSpend"),
                    "overspend": r.get("OverSpendAmount"), "status": r.get("BudgetStatus"),
                    "left": round(budget - spent, 2) if budget is not None and spent is not None else None})
    return out


def vehicle_budgets(vehicles):
    """Each car's running-cost pools: budget, spent and what is left. VIN, engine and policy
    numbers are left behind."""
    out = []
    for v in vehicles or []:
        fbt = v.get("VehicleFBTDetails") or {}
        out.append({"rego": v.get("Rego_No"), "make": v.get("Make"), "model": v.get("Model"),
                    "status": v.get("VehicleStatus"),
                    "fbt_year": [(fbt.get("FBTStartDate") or "")[:10], (fbt.get("FBTEndDate") or "")[:10]],
                    "odometer": fbt.get("LastOdoReading"),
                    "odometer_date": (fbt.get("LastOdoReadingDate") or "")[:10] or None,
                    "fbt_year_pools": _pools(v.get("VehicleExpenses_CurrentFBTyear")),
                    "last_12_months_pools": _pools(v.get("VehicleExpenses_Last12Months")),
                    "life_pools": _pools(v.get("VehicleExpenses_LifeToDate"))})
    return out


# --- phase 2b: claims (pure parts) ----------------------------------------------------------

CLAIM_FORMS = {"fuel": "LEASEFUEL", "tyres": "LEASETYRE", "maintenance": "LEASEMAINT",
               "insurance": "LEASEINS", "other": "LEASEOTHER", "rego": "LEASEREGO"}
GST_CALCULATED = ("LEASEREGO", "LEASEINS")  # the form asks Smart for the GST on these
OPTION = {"description": "--description", "provider": "--provider", "policy_number": "--policy-number",
          "start": "--start", "end": "--end", "invoice_date": "--invoice-date"}
SUBMITTED_FILE = RECON_DIR / "submitted.json"
MEMBER_SITE = "https://account.smartsalary.com.au"
LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}):(\d+(?:\.\d{1,2})?)(?::(\d+(?:\.\d{1,2})?))?$")


def parse_line(text, today=None):
    """'DATE:AMOUNT[:GST]' (amount including GST). GST defaults to an eleventh of the amount."""
    from datetime import date
    match = LINE.match(text.strip())
    if not match:
        raise SmartError(f"Line {text!r}: write it as YYYY-MM-DD:AMOUNT or YYYY-MM-DD:AMOUNT:GST.")
    day, amount = match.group(1), float(match.group(2))
    try:
        date.fromisoformat(day)
    except ValueError:
        raise SmartError(f"Line {text!r}: {day} is not a date.") from None
    if day > (today or date.today().isoformat()):
        raise SmartError(f"Line {text!r}: {day} is in the future.")
    gst = float(match.group(3)) if match.group(3) else round(amount / 11, 2)
    if amount <= 0 or gst < 0 or gst >= amount:
        raise SmartError(f"Line {text!r}: the amount must be above nil and the GST below the amount.")
    return {"date": day, "amount": amount, "gst": gst}


def pick_vehicle(vehicles, query):
    """The car whose rego, make or model contains the query (case ignored), if only one does."""
    q = (query or "").lower()
    found = [v for v in vehicles if q and any(q in str(v.get(k) or "").lower() for k in ("Rego_No", "Make", "Model"))]
    if len(found) != 1:
        names = ", ".join(f"{v.get('Make')} {v.get('Model')} ({v.get('Rego_No')})" for v in vehicles)
        raise SmartError(f"--car {query!r} matches {len(found)} cars; the cars are: {names}.")
    return found[0]


def find_form(view, code):
    for ctype in view.get("ClaimTypes") or []:
        for form in ctype.get("Forms") or []:
            if form.get("Code") == code:
                return ctype, form
    raise SmartError(f"Smart offers no {code} claim form on this account.")


def _field_value(field, line, opts):
    """The value for one form field, from the line (date, amounts) or the claim's options."""
    key, name = field.get("DBKey"), (field.get("Name") or "").lower()
    if key == "ExpenseDate":
        return line["date"]
    if key == "Amount":
        return line["amount"]
    if key == "GST":
        return line["gst"]
    if key == "Subtotal":
        return round(line["amount"] - line["gst"], 2)
    if key == "InvoiceDate":
        return opts.get("invoice_date") or line["date"]
    option = {"ExpenseName": "description", "ExpenseNumber": "policy_number", "PolicyStartDate": "start",
              "PolicyEndDate": "end"}.get(key)
    if key == "ExpenseProvider":
        option = "description" if "description" in name else "provider"
    if not option:
        raise SmartError(f"The form has a field this tool does not know: {field.get('Name')} ({key}).")
    value = opts.get(option)
    if not value and not field.get("AllowNulls"):
        raise SmartError(f"This claim needs {field.get('Name')}: give it with {OPTION[option]}.")
    return value


def build_claim(view, code, vehicle_id, lines, file_ids, opts=None):
    """The JSON the member site posts to packages/{id}/claims for a vehicle running-cost claim,
    field for field (from its own code, and the ids on past claims). Each form's own field list
    decides what a line carries."""
    opts = opts or {}
    ctype, form = find_form(view, code)
    if not lines:
        raise SmartError("No lines to claim.")
    if len(lines) > (form.get("MaxExpenseItems") or 15):
        raise SmartError(f"Smart takes at most {form.get('MaxExpenseItems') or 15} lines in one claim.")
    if form.get("AllowAttachment") and not file_ids:
        raise SmartError("Attach at least one receipt (--receipt FILE).")
    for key in ("start", "end", "invoice_date"):
        if opts.get(key) and not DATE.match(opts[key]):
            raise SmartError(f"{OPTION[key]} {opts[key]!r}: write dates as YYYY-MM-DD.")
    if opts.get("start") and opts.get("end") and opts["end"] <= opts["start"]:
        raise SmartError("--end must be after --start.")
    form_index = ctype["Forms"].index(form)  # the member site's "claimindex": which of the type's forms
    expenses = []
    for line in lines:
        expense = {"claimindex": form_index, "VehicleId": vehicle_id, "ExpenseTypeId": form["Id"],
                   "BenefitId": form["BenefitId"],
                   "SubstantiationMethodId": 2 if form.get("AllowAttachment") else 4, "ExpenseStatusId": 2}
        for field in form.get("Fields") or []:
            expense[field["DBKey"]] = _field_value(field, line, opts)
        expenses.append(expense)
    return {"Claim": {"Id": 0, "ClaimCodeId": ctype["Id"], "ClaimStatusId": 2, "PaymentPeriods": 0},
            "ClaimExpense": expenses, "BankAccount": "", "UploadedFileName": list(file_ids)}


def apply_gst_calculator(lines, texts, calc):
    """For rego and insurance Smart works the GST out (CTP and stamp duty carry none): use its
    answer for each line whose GST was not given."""
    out = []
    for line, text in zip(lines, texts, strict=False):
        line = dict(line)
        if text.count(":") < 2:
            line["gst"] = round(float(calc(line["amount"])["GstAmount"]), 2)
        out.append(line)
    return out


# --- registration renewal program ---------------------------------------------------------

REGO_DECLARATION = """I acknowledge that:
- The information provided is true and correct to my knowledge.
- I have read and understood the information about the Smartsalary Registration Renewal Program.
- All the required documentation to allow my vehicle to be registered is attached to this request.
- I accept that if my vehicle is registered in a state where an owner may make a choice in their
  CTP provider, Smartsalary will make that selection.
- I have read and accepted the Smartsalary Terms and Conditions.
- I authorise Smartsalary to alter my deductions in accordance with the requirements of my salary
  package.
- I agree to contact Smartsalary to confirm my registration status on or just before the due date
  if I have not received confirmation of payment.
- I am responsible for ensuring that the vehicle is registered and insured at all times. Any
  liability incurred because of a failure to register or insure this vehicle is my sole
  responsibility.
I have verified the details entered above. Any typos or wrongly entered data will result in failure
of the renewal process. In this case, I am liable for any action or infringement posed by the Motor
registry."""


def _check_rego_field(field, value):
    label = field.get("FieldLabel") or field.get("FieldKey")
    rules = (field.get("FieldValidationDescription") or "").split(",")
    text = "" if value is None else str(value).strip()
    if not text:
        if field.get("IsFieldRequired"):
            raise SmartError(f"{label}: this value cannot be empty.")
        return None
    if "NoSpecialCharacters" in rules and not re.fullmatch(r"[A-Za-z0-9]+", text):
        raise SmartError(f"{label}: letters and digits only.")
    if "IntegerOnly" in rules and not text.isdigit():
        raise SmartError(f"{label}: digits only.")
    if field.get("MinFieldLength") and len(text) < field["MinFieldLength"]:
        raise SmartError(f"{label}: at least {field['MinFieldLength']} characters.")
    if field.get("MaxFieldLength") and len(text) > field["MaxFieldLength"]:
        raise SmartError(f"{label}: at most {field['MaxFieldLength']} characters.")
    if "Currency" in rules or field.get("FieldType") == "Money":
        try:
            money = round(float(text.lstrip("$")), 2)
        except ValueError:
            raise SmartError(f"{label}: write it as an amount, like 33.50.") from None
        if "Check50" in rules and money > 100:
            raise SmartError(f"{label}: cannot be more than $100 (Smart's rule).")
        return money
    if "IntegerOnly" in rules:
        return int(text)
    return text


def build_rego_renewal(car, values, certificate_id, safety_id):
    """The body the member site posts to vehicles/{id}/regoRenewalRequest: the car's rego, the
    state's own fields (from the vehicle record) and the uploaded documents."""
    if not certificate_id:
        raise SmartError("Attach the rego renewal notice (--notice FILE): Smart needs it.")
    body = {"RegoState": car.get("RegoState"), "RegoNo": car.get("Rego_No"),
            "RegoExpiryDate": car.get("RegoExpiryDate"), "RegoReferenceNumber": "", "RegoCustomerNumber": "",
            "BillerCode": None, "ReferenceNumber": "", "CTPRegoAmountGST": None,
            "RegoCertificateFileName": certificate_id, "SafetyCheckFileName": safety_id or "",
            "VINNumber": "", "LicenseNumber": ""}
    fields = car.get("RegoStateFields") or []
    if not fields:
        raise SmartError(f"Smart lists no renewal fields for {car.get('RegoState')}.")
    for field in fields:
        body[field["FieldKey"]] = _check_rego_field(field, values.get(field["FieldKey"]))
    if car.get("RegoState") == "QLD":
        vin = (car.get("VIN") or "").strip()
        if len(vin) != 17:
            raise SmartError("The VIN on Smart's record is not 17 characters: fix it with Smart first.")
        licence = (values.get("LicenseNumber") or "").strip()
        if not licence:
            raise SmartError("QLD needs your driver licence number (--licence).")
        body["VINNumber"], body["LicenseNumber"] = vin, licence
    return body


def already_claimed(history, vehicle_id, lines):
    """Lines that match a claimed expense line (same car, date and amount): (date, amount, ref)."""
    out = []
    for line in lines:
        for claim in history.get("claims", []):
            for e in claim.get("expenses", []):
                if (e.get("vehicle_id") == vehicle_id and e.get("date") == line["date"]
                        and abs((e.get("amount") or 0) - line["amount"]) < 0.005):
                    out.append((line["date"], line["amount"], claim.get("reference")))
    return out


def receipt_kind(path):
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix in (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".heic"):
        return "image"
    raise SmartError(f"{path}: Smart takes PDFs and photos only.")


# --- plain HTTP to Smart (no browser) ----------------------------------------------------------
# Signing in needs the browser (Azure AD B2C and the SMS code); everything after it is plain HTTP
# with the session it saved. The member site writes its API token into its own page
# (`var access_token={…}`, 24 hours, no refresh token); the package id comes from the portal's
# hand-off link (`pid`), which the member site also keeps in a `pid` cookie. api/account carries the
# TFN and bank details: only the connector's profile reads it, takes the few fields a form needs,
# and nothing of the answer is logged or kept.

STATE_FILE = STATE_DIR / "state.json"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/141.0.0.0 Safari/537.36")
PERSONAL_PATH = "/v2/api/account"   # the account record
TOKEN_VAR = re.compile(r"(?<![\w.])var\s+access_token\s*=\s*(\{[^\n]*\})")
TOKEN_MARGIN_S = 300  # renew a token this close to its expiry


def page_token(html):
    """The member site's API token from its page: {token, expires (aware datetime or None)}, or
    None if the page has none (not signed in to the member site)."""
    from email.utils import parsedate_to_datetime
    match = TOKEN_VAR.search(html or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(1).strip().rstrip(";"))
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("success") or not data.get("access_token"):
        return None
    try:
        expires = parsedate_to_datetime(data["expires"]) if data.get("expires") else None
    except (TypeError, ValueError):
        expires = None
    if expires is not None and expires.tzinfo is None:  # "-0000": UTC
        expires = expires.replace(tzinfo=UTC)
    return {"token": data["access_token"], "expires": expires}


def token_fresh(tok, now=None):
    from datetime import datetime, timedelta
    if not tok:
        return False
    if tok["expires"] is None:
        return True
    now = now or datetime.now(UTC)
    return tok["expires"] - timedelta(seconds=TOKEN_MARGIN_S) > now


def _to_cookie(c):
    """A Playwright storage_state cookie as an http.cookiejar Cookie."""
    from http.cookiejar import Cookie
    domain = c["domain"]
    expires = c.get("expires", -1)
    session = expires is None or expires < 0
    rest = {"HttpOnly": None} if c.get("httpOnly") else {}
    if c.get("sameSite"):
        rest["SameSite"] = c["sameSite"]
    return Cookie(0, c["name"], c["value"], None, False, domain, domain.startswith("."), domain.startswith("."),
                  c.get("path") or "/", True, bool(c.get("secure")), None if session else int(expires), session,
                  None, None, rest)


def _from_cookie(c):
    return {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
            "expires": -1 if c.expires is None else c.expires, "httpOnly": c.has_nonstandard_attr("HttpOnly"),
            "secure": bool(c.secure), "sameSite": c.get_nonstandard_attr("SameSite") or "Lax"}


class Response:
    def __init__(self, status, answer, said="no message"):
        self.status, self.answer, self.said = status, answer, said
        self.ok = 200 <= status < 300


class _SameHostAuth(urllib.request.HTTPRedirectHandler):
    """Follows redirects, but the Bearer token never goes to another host. Every address it is
    sent to is noted (the package id rides on some of them)."""

    def __init__(self, visited):
        self.visited = visited

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            self.visited.append(newurl)
            if urlsplit(newurl).hostname != urlsplit(req.full_url).hostname:
                new.remove_header("Authorization")
        return new


def on_b2c(url):
    """A page of Smart's B2C. Host names are not case-sensitive (B2C answers the member site's
    sign-in from SmartsalarySmartleasing.b2clogin.com)."""
    parts, b2c = urlsplit(url), urlsplit(B2C)
    return parts.scheme == b2c.scheme and parts.hostname == b2c.hostname and parts.path.startswith(b2c.path)


def auto_form(html, page_url, hosts):
    """A page that posts itself as soon as it loads, as B2C answers when its single sign-on cookie
    is good (response_mode=form_post): (action URL, [(name, value)]) if the page's only form is a
    POST of hidden fields, its script submits it, and it goes to one of `hosts`; else None. So
    B2C's codes and tokens only ever go to Smart's own sites, and no sign-in form is ever filled."""
    from html.parser import HTMLParser

    class Forms(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.forms, self.script = [], []
            self._in_script = False

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "form":
                self.forms.append({"action": attrs.get("action") or "", "method": (attrs.get("method") or "get").lower(),
                                   "fields": [], "visible": 0})
            elif tag in ("input", "select", "textarea", "button") and self.forms:
                kind = (attrs.get("type") or ("submit" if tag == "button" else "text")).lower()
                if kind == "hidden":
                    if attrs.get("name"):
                        self.forms[-1]["fields"].append((attrs["name"], attrs.get("value") or ""))
                elif kind != "submit":
                    self.forms[-1]["visible"] += 1
            elif tag == "script":
                self._in_script = True

        def handle_endtag(self, tag):
            if tag == "script":
                self._in_script = False

        def handle_data(self, data):
            if self._in_script:
                self.script.append(data)

    parser = Forms()
    parser.feed(html or "")
    if len(parser.forms) != 1:
        return None
    form = parser.forms[0]
    action = urljoin(page_url, form["action"])
    if (form["method"] != "post" or form["visible"] or not form["fields"]
            or ".submit()" not in "".join(parser.script).replace(" ", "")
            or urlsplit(action).hostname not in hosts):
        return None
    return action, form["fields"]


class _CookieLog(urllib.request.HTTPCookieProcessor):
    """The cookie handler, also noting for each request and response on Smart's sign-in host the
    NAMES of the cookies sent and set (with domain and path), never a value: for diagnosing."""

    def __init__(self, jar, log):
        super().__init__(jar)
        self.log = log

    def http_request(self, request):
        request = super().http_request(request)
        if "b2clogin" in (urlsplit(request.full_url).hostname or ""):
            sent = [part.split("=", 1)[0] for part in (request.get_header("Cookie") or "").split("; ") if part]
            self.log.append({"request": normalise_path(request.full_url), "method": request.get_method(),
                             "cookies_sent": sent})
        return request

    def http_response(self, request, response):
        if "b2clogin" in (urlsplit(request.full_url).hostname or ""):
            set_cookies = []
            for header in response.info().get_all("Set-Cookie") or []:
                name, _, rest = header.partition("=")
                attrs = [a.strip() for a in rest.split(";")[1:]]
                keep = [a for a in attrs if a.split("=")[0].lower() in ("domain", "path", "expires", "max-age",
                                                                          "samesite", "secure", "httponly")]
                set_cookies.append({"name": name.strip(), "attrs": keep, "empty": not rest.split(";")[0].strip()})
            self.log.append({"response": normalise_path(request.full_url), "status": response.status,
                             "cookies_set": set_cookies})
        return super().http_response(request, response)

    https_request = http_request
    https_response = http_response


class SmartHTTP:
    """Smart's portal, member site and API over plain HTTP, with the cookies sign-in saved. The
    token is held in memory only; cookies Smart changes are written back to the state file."""

    def __init__(self, state_file=None, timeout=60, fresh=False):
        from http.cookiejar import CookieJar
        self.state_file = Path(state_file or STATE_FILE)
        if fresh:
            self.state = {"cookies": [], "origins": []}
        elif not self.state_file.is_file():
            raise SignInNeeded("No saved session with Smart: sign in first.")
        else:
            self.state = json.loads(self.state_file.read_text())
        self.jar = CookieJar()
        for c in self.state.get("cookies") or []:
            self.jar.set_cookie(_to_cookie(c))
        self.visited, self.cookie_log = [], []
        self.opener = urllib.request.build_opener(_CookieLog(self.jar, self.cookie_log),
                                                  _SameHostAuth(self.visited))
        self.timeout = timeout
        self.token = self.package = None

    # --- transport ---
    def request(self, method, url, data=None, headers=None, timeout=None):
        """(status, content type, body bytes, final URL). Redirects are followed; an error status
        is returned, not raised."""
        import urllib.error
        self.visited.append(url)
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"User-Agent": USER_AGENT, **(headers or {})})
        started = time.monotonic()
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as resp:  # nosec B310 - Smart's https sites
                answer = resp.status, resp.headers.get("Content-Type") or "", resp.read(), resp.url
        except urllib.error.HTTPError as err:
            answer = err.code, err.headers.get("Content-Type") or "", err.read(), err.url
        except OSError as err:
            log("error", "http_failed", method=method, url=logged_url(url), error=type(err).__name__,
                reason=str(err), ms=round((time.monotonic() - started) * 1000))
            raise
        log("debug", "http", method=method, url=logged_url(url), status=answer[0],
            ms=round((time.monotonic() - started) * 1000))
        return answer

    def save(self):
        """The cookies, with Smart's changes, back into the state file (0600, atomically); the
        browser's local storage is kept as it was."""
        state = dict(self.state, cookies=[_from_cookie(c) for c in self.jar])
        private_dir(self.state_file.parent)
        tmp = self.state_file.with_suffix(".tmp")
        old = os.umask(0o077)
        try:
            tmp.write_text(json.dumps(state))
        finally:
            os.umask(old)
        os.chmod(tmp, 0o600)
        tmp.replace(self.state_file)

    def _cookie(self, name, host):
        for c in self.jar:
            if c.name == name and (host == c.domain.lstrip(".") or host.endswith("." + c.domain.lstrip("."))):
                return c.value
        return None

    def _set_pid(self, pid):
        """Keep the package id where the member site keeps it (the `pid` cookie, one day)."""
        import time
        host = urlsplit(MEMBER_SITE).hostname
        self.jar.set_cookie(_to_cookie({"name": "pid", "value": pid, "domain": host, "path": "/",
                                        "expires": time.time() + 86400}))

    # --- getting the token ---
    def _sites(self):
        return {urlsplit(PORTAL).hostname, urlsplit(MEMBER_SITE).hostname}

    def browse(self, method, url, steps=10):
        """Load a page and do what a browser does there by itself: post B2C's self-submitting
        form back to Smart's sites (single sign-on), and run the member site's login-loader (its
        api/processloginlogic says where to go next). Returns (status, page text, final URL)."""
        status, _ctype, body, final = self.request(method, url)
        return self.follow(status, body, final, steps)

    def follow(self, status, body, final, steps=10):
        """browse() from a page already loaded."""
        from urllib.parse import urlencode
        for _ in range(steps):
            text = body.decode("utf-8", "replace")
            if status != 200:
                break
            form = auto_form(text, final, self._sites()) if on_b2c(final) else None
            if form and not UNSAFE_LINK.search(urlsplit(form[0]).path):
                action, fields = form
                status, _ctype, body, final = self.request(
                    "POST", action, urlencode(fields).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
                continue
            parts = urlsplit(final)
            if parts.hostname == urlsplit(MEMBER_SITE).hostname and parts.path.endswith("/login-loader"):
                base = parts.path[:-len("/login-loader")]
                status, _ctype, body, _url = self.request(
                    "GET", f"{parts.scheme}://{parts.netloc}{base}/api/processloginlogic/?{parts.query}",
                    headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"})
                try:
                    answer = json.loads(body) if status == 200 else {}
                except ValueError:
                    answer = {}
                target = answer.get("fullUrl") if isinstance(answer, dict) else None
                if not target:
                    break
                nxt = target if answer.get("isfullUrl") else f"{parts.scheme}://{parts.netloc}/{target.lstrip('/')}"
                if urlsplit(nxt).hostname not in self._sites():
                    break
                status, _ctype, body, final = self.request("GET", nxt)
                continue
            break
        return status, body.decode("utf-8", "replace"), final

    def _seen_pid(self):
        """The package id from the last Smart address that carried one (hand-off links do)."""
        for url in reversed(self.visited):
            pid = dict(parse_qsl(urlsplit(url).query)).get("pid")
            if urlsplit(url).hostname in self._sites() and pid and pid.isdigit():
                return pid
        return None

    def _member_page(self):
        status, _ctype, body, _url = self.request("GET", MEMBER_SITE + "/integrated_app/")
        return page_token(body.decode("utf-8", "replace")) if status == 200 else None

    def _handoff(self):
        """Portal -> member site, as the dashboard's link does: the member site then issues a token.
        If the portal's own session has gone, B2C's single sign-on may sign it in again on the way
        (that lands on the member site directly). Returns the token, or None."""
        status, text, url = self.browse("GET", PORTAL + "/")
        tok = page_token(text) if status == 200 else None
        if tok:
            return tok
        if status != 200 or not signed_in_portal_url(url):
            raise SignInNeeded("The session with Smart has expired: sign in again.")
        links = handoff_links(text, MEMBER_SITE)
        if not links:
            raise SmartError("The portal's page has no link to the member site: has the portal changed?")
        status, text, url = self.browse("GET", next((u for u in links if "goto=my-txn" in u), links[0]))
        return page_token(text) if status == 200 else None

    def _drop_member_session(self):
        """Forget the member site's session cookie, so the next hand-off makes a new session (and a
        new token) through B2C's single sign-on."""
        host = urlsplit(MEMBER_SITE).hostname
        for c in list(self.jar):
            if c.name.startswith("SSESS") and (host == c.domain.lstrip(".") or host.endswith("." + c.domain.lstrip("."))):
                self.jar.clear(c.domain, c.path, c.name)

    def connect(self):
        """Find the token and the package id: from the member site's page while its session lasts;
        else through the portal's hand-off; and if that hands back the same old token, through a
        new member session (B2C's single sign-on, no SMS code)."""
        tok, pid = self._member_page(), self._cookie("pid", urlsplit(MEMBER_SITE).hostname)
        via = "member_page"
        if not token_fresh(tok) or not (pid and pid.isdigit()):
            via = "handoff"
            tok = self._handoff()
            if tok and not token_fresh(tok):
                via = "new_member_session"
                self._drop_member_session()
                tok = self._handoff()
            if not tok:
                log("warn", "session_expired", via=via)
                raise SignInNeeded("The session with Smart has expired: sign in again.")
            if not token_fresh(tok):
                log("warn", "session_expired", via=via, reason="stale_token")
                raise SignInNeeded("Smart's token has expired and the portal gave no new one: sign in again.")
            pid = self._seen_pid() or pid
        if not (pid and pid.isdigit()):
            raise SmartError("No package id in the portal's link to the member site: has the portal changed?")
        self._set_pid(pid)
        self.token, self.package = tok["token"], pid
        log("info", "session_connected", via=via)
        return self

    # --- the API ---
    def _call(self, method, url, data=None, headers=None, auth=True, timeout=None):
        headers = {"Accept": "application/json", **(headers or {})}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        started = time.monotonic()

        def sent():
            shown = {name: "<redacted>" if SECRET_KEY.search(name) else value for name, value in headers.items()}
            if "Authorization" in headers:
                shown["Authorization"] = "Bearer <redacted>"
            return {"request_headers": json.dumps(shown), "request": body_text(data, headers.get("Content-Type"))}

        try:
            status, ctype, body, _url = self.request(method, url, data, headers, timeout)
        except OSError as err:  # no answer at all: what was sent is all there is to go on
            log("error", "api_call", method=method, url=logged_url(url), error=type(err).__name__, reason=str(err),
                ms=round((time.monotonic() - started) * 1000), **sent())
            raise
        detail = {}
        if urlsplit(url).path.endswith(PERSONAL_PATH):    # holds the TFN and bank details: never logged
            pass
        elif status >= 400 or _log_level <= LOG_LEVELS["debug"]:  # the exact call, to debug a failure
            detail = {**sent(), "response": body_text(body, ctype)}
        log("warn" if status >= 400 else "info", "api_call", method=method, url=logged_url(url), status=status,
            ms=round((time.monotonic() - started) * 1000), **detail)
        parsed = _parsed(body, ctype)
        # Only a refusal may carry JSON labelled as something else; a page that worked is not read as data.
        answer = parsed if parsed is not None and ("json" in ctype or status >= 400) else {}
        if status == 401:
            raise SignInNeeded("Smart refused the session's token: sign in again.")
        return Response(status, answer if isinstance(answer, (dict, list)) else {},
                        said_by(body, ctype) if status >= 400 else _said_in(answer) or "no message")

    def get(self, path, params):
        from urllib.parse import urlencode
        query = urlencode(params or {})
        resp = self._call("GET", PRODWS + path + ("?" + query if query else ""))
        if not resp.ok:
            raise SmartError(f"Smart's API said {resp.status} for {normalise_path(PRODWS + path)}: {resp.said}")
        return resp.answer

    def post(self, path, body):
        resp = self._call("POST", PRODWS + path, json.dumps(body).encode(),
                          {"Content-Type": "application/json"}, timeout=120)
        return resp, resp.answer

    def upload(self, path):
        """Upload one receipt or document (PDF or photo) the way the member site's claim and renewal
        forms do; returns Smart's file id. The site has other upload addresses for other pages, and
        these forms don't take their ids (a renewal request answered 500 to one)."""
        path = Path(path)
        mime = "application/pdf" if receipt_kind(path) == "pdf" else \
            "image/" + path.suffix.lower().lstrip(".").replace("jpg", "jpeg")
        data, ctype = multipart({}, "file", path.name, mime, path.read_bytes())
        resp = self._call("POST", f"{PRODWS}/file?employeeId={self.package}", data, {"Content-Type": ctype},
                          timeout=120)
        if not resp.ok:
            raise SmartError(f"Uploading {path.name} failed: {resp.status}. Nothing was sent. Smart said: {resp.said}")
        file_id = resp.answer.get("Id") if isinstance(resp.answer, dict) else None
        if not file_id:
            raise SmartError(f"Uploading {path.name} gave no id. Nothing was sent.")
        return file_id


def multipart(fields, file_field, filename, mime, content):
    """A multipart/form-data body and its Content-Type: the fields, then one file."""
    import secrets
    boundary = "----smartsalary" + secrets.token_hex(16)
    while boundary.encode() in content:
        boundary = "----smartsalary" + secrets.token_hex(16)
    out = []
    for name, value in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    safe = filename.replace('"', "").replace("\r", "").replace("\n", "")
    out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{safe}"\r\n'
               f"Content-Type: {mime}\r\n\r\n".encode() + content + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def signed_in_portal_url(url):
    """The portal's page after redirects: still the portal, and not its sign-in."""
    parts, portal = urlsplit(url), urlsplit(PORTAL)
    return (parts.hostname == portal.hostname and parts.path.startswith(portal.path)
            and "/auth/" not in parts.path.lower()
            and "login" not in parts.path.lower())


class api_session:  # noqa: N801 - used like a function: with smart.api_session() as api
    """A connected SmartHTTP whose cookies are saved when the block ends, whatever happens."""

    def __init__(self, state_file=None):
        self.state_file = state_file

    def __enter__(self):
        self.api = SmartHTTP(self.state_file)
        try:
            return self.api.connect()
        except BaseException:
            self.api.save()
            raise

    def __exit__(self, *exc):
        self.api.save()
        return False


# --- signing in over plain HTTP ------------------------------------------------------------------
# Azure AD B2C's own page script, done by hand (mapped from one real sign-in, November 2026):
# SETTINGS on each page gives csrf (also the x-ms-cpim-csrf cookie), transId (tx) and the
# tenant/policy path; each step posts to it with X-CSRF-TOKEN and answers {"status": "200"} or
# {"status": "400", "message": …}. Steps: SelfAsserted (password) -> CombinedSigninAndSignup/
# confirmed (the phone page; SA_FIELDS has the number) -> SendCode -> VerifyCode -> SelfAsserted
# -> SelfAsserted/confirmed, which answers with the self-posting form back to the portal; from
# there it is the ordinary hand-off to the member site. If B2C ever adds a captcha or changes
# its page, this stops before sending anything and says to use the browser (signin --browser).

B2C_SETTINGS = re.compile(r"var SETTINGS\s*=\s*(\{.*?\});", re.S)
B2C_FIELDS = re.compile(r"var SA_FIELDS\s*=\s*(\{.*?\});", re.S)
B2C_CHANGED = "Smart's sign-in page is not as mapped (a captcha, or a new page): sign in with --browser."


def b2c_settings(html):
    match = B2C_SETTINGS.search(html or "")
    try:
        settings = json.loads(match.group(1)) if match else None
    except ValueError:
        return None
    if not isinstance(settings, dict) or not all(settings.get(k) for k in ("csrf", "transId", "api")):
        return None
    if not (settings.get("hosts") or {}).get("tenant") or not settings["hosts"].get("policy"):
        return None
    return settings


def b2c_field(html, field_id):
    """The prefilled value (PRE) of one field in a B2C page's SA_FIELDS, or None."""
    match = B2C_FIELDS.search(html or "")
    try:
        fields = json.loads(match.group(1)) if match else {}
    except ValueError:
        return None
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("ID") == field_id:
                found.append(node.get("PRE"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(fields)
    return found[0] if found and found[0] else None


class _B2C:
    """One sign-in transaction on B2C's pages."""

    def __init__(self, api, page):
        self.api = api
        self.page(page)

    def page(self, html):
        settings = b2c_settings(html)
        if not settings:
            raise SmartError(B2C_CHANGED)
        self.settings, self.html = settings, html
        self.base = B2C + settings["hosts"]["tenant"]
        self.query = f"tx={quote(settings['transId'])}&p={quote(settings['hosts']['policy'])}"

    def post(self, step, fields):
        from urllib.parse import urlencode
        status, ctype, body, _url = self.api.request(
            "POST", f"{self.base}/{step}?{self.query}", urlencode(fields).encode(),
            {"X-CSRF-TOKEN": self.settings["csrf"], "X-Requested-With": "XMLHttpRequest",
             "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
             "Accept": "application/json, text/javascript, */*; q=0.01"})
        try:
            answer = json.loads(body)
        except ValueError:
            answer = {}
        name = step.rsplit("/", 1)[-1]
        if status != 200:
            raise SmartError(f"Smart refused {name} (HTTP {status}).")
        if not isinstance(answer, dict) or "status" not in answer:
            raise SmartError(f"Smart's sign-in answered {name} with something unexpected: " + B2C_CHANGED)
        return str(answer.get("status")) == "200", answer.get("message") or ""

    def confirmed(self):
        """The page after a step: GET api/<page>/confirmed, as B2C's script does. The first such address is
        kept, for the email option."""
        diags = json.dumps({"pageViewId": self.settings.get("pageViewId"), "pageId": self.settings["api"],
                            "trace": []})
        extra = "rememberMe=false&" if self.settings["api"] == "CombinedSigninAndSignup" else ""
        url = (f"{self.base}/api/{self.settings['api']}/confirmed?{extra}csrf_token={quote(self.settings['csrf'])}"
               f"&{self.query}&diags={quote(diags)}")
        self.first_confirmed = getattr(self, "first_confirmed", None) or url
        status, _ctype, body, final = self.api.request("GET", url)
        return status, body, final

    def confirmed_again(self):
        """The first page's address again, to the letter (the browser reloads it for "Request code via email": the
        same csrf_token and diags as the first time, not the newer ones), which gives the page with the email
        control."""
        status, _ctype, body, final = self.api.request("GET", self.first_confirmed)
        return status, body, final


def http_signin(username, password, ask_code, state_file=None, say=print, channel="sms"):
    """Sign in to Smart over plain HTTP (password, then the SMS code) and save the session.
    ask_code(prompt) returns the code; it is asked again after a wrong one, three times at most.
    Nothing is saved unless the sign-in reaches the member site's token. Logged by step, never
    with the login, the number or the code."""
    log("info", "signin_started")
    started = time.monotonic()
    try:
        api = _http_signin(username, password, ask_code, state_file, say, code_channel(channel))
    except Exception as exc:
        log("error", "signin_failed", error=type(exc).__name__,
            reason=str(exc) if isinstance(exc, SmartError) else None, ms=round((time.monotonic() - started) * 1000))
        raise
    log("info", "signin_ok", ms=round((time.monotonic() - started) * 1000))
    return api


def _http_signin(username, password, ask_code, state_file, say, channel):
    api = SmartHTTP(state_file, fresh=True)
    status, _ctype, body, final = api.request("GET", PORTAL + "/auth/login")
    if status != 200 or not on_b2c(final):
        raise SmartError(f"The portal's sign-in did not go to Smart's sign-in page ({status}): has it changed?")
    b2c = _B2C(api, body.decode("utf-8", "replace"))
    if b2c.settings["api"] != "CombinedSigninAndSignup":
        raise SmartError(B2C_CHANGED)
    ok, message = b2c.post("SelfAsserted", {"request_type": "RESPONSE", "signInName": username, "password": password})
    if not ok:
        raise SmartError("Smart said: " + (message or "the sign-in was refused."))
    log("info", "signin_password_accepted")
    status, body, final = b2c.confirmed()
    b2c.page(body.decode("utf-8", "replace") if status == 200 else "")
    phone = b2c_field(b2c.html, "readOnlyMobileNumber")
    if b2c.settings["api"] != "SelfAsserted" or not phone:
        raise SmartError(B2C_CHANGED)
    phone_control = "SelfAsserted/DisplayControlAction/vbeta/readOnlyPhoneControl"
    if channel == "email":
        # "Request code via email" reloads the first page's own address, to the letter (the same csrf_token and
        # diags as the first time; a newer token is refused), and that page carries the email control with the
        # address Smart has on file. Mapped from one real sign-in and a probe, December 2026: no SMS is asked for.
        status, body, final = b2c.confirmed_again()
        try:
            b2c.page(body.decode("utf-8", "replace") if status == 200 else "")
        except SmartError as exc:
            raise SmartError("Smart's page for the email option did not come back as a sign-in page "
                             "(it may have changed): " + B2C_CHANGED) from exc
        field, value = "readOnlyEmailAddress", b2c_field(b2c.html, "readOnlyEmailAddress")
        if not value:
            raise SmartError("Smart's email page gave no address to send the code to: " + B2C_CHANGED)
        control = "SelfAsserted/DisplayControlAction/vbeta/readOnlyEmailControl"
        sent_to = "your email address"
    else:
        field, value, control = "readOnlyMobileNumber", phone, phone_control
        sent_to = f"the number ending {phone[-3:]}"
    ok, message = b2c.post(f"{control}/SendCode", {field: value})
    if not ok:
        raise SmartError("Smart did not send the code: " + (message or "no message"))
    log("info", "signin_code_sent", channel=channel)
    say(f"Smart has sent a code by {'email' if channel == 'email' else 'SMS'} to {sent_to}.")
    for attempt in range(1, 4):
        code = str(ask_code(code_prompt(channel))).strip()
        ok, message = b2c.post(f"{control}/VerifyCode", {field: value, "verificationCode": code})
        if ok:
            log("info", "signin_code_accepted", attempt=attempt)
            break
        log("warn", "signin_code_wrong", attempt=attempt)
        say("Smart said: " + (message or "that code is wrong."))
    else:
        raise SmartError("Smart refused the code three times: giving up.")
    ok, message = b2c.post("SelfAsserted", {field: value, "verificationCode": code, "request_type": "RESPONSE"})
    if not ok:
        raise SmartError("Smart said: " + (message or "the code step was refused."))
    status, body, final = b2c.confirmed()
    api.follow(status, body, final)  # B2C's form back to the portal, then on to the member site
    try:
        api.connect()                # the token and package id
    except SignInNeeded:
        # keep what was signed in (the portal, B2C) apart from the real session, and what happened
        # (names only), so the hand-off can be looked into without another SMS code
        partial = SmartHTTP(Path(api.state_file).with_name("state-partial.json"), fresh=True)
        partial.jar = api.jar
        partial.save()
        debug_file = private_dir(RECON_DIR) / "signin-debug.json"
        old = os.umask(0o077)
        try:
            debug_file.write_text(json.dumps({"visited": [normalise_path(u) for u in api.visited],
                                       "b2c_cookies": api.cookie_log}, indent=1))
        finally:
            os.umask(old)
        stops = [normalise_path(u) for u in api.visited[-4:]]
        raise SmartError("The password and code were accepted, but the way back to the member site stopped; "
                         "last addresses: " + " > ".join(stops) + f". Kept for a look: {debug_file}, {partial.state_file}"
                         ) from None
    api.save()
    return api


# --- browser: sign-in and recon only (integration: needs a real account) --------------------------

def _playwright():
    """sync_playwright, or a clear error where there is no browser (the slim image)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SmartError("This install has no browser (Playwright): sign in where there is one, "
                         "e.g. the signin image or the host (deploy.sh --dev).") from None
    return sync_playwright
CODE_INPUTS = ("input[autocomplete='one-time-code']", "#verificationCode", "#otpCode",
               "input[name*='code' i][type='text']", "input[type='tel']", "input[id*='code' i]")
CONTINUE_BUTTONS = ("#verifyCode", "#continue", "#next", "button:has-text('Next')",
                    "button:has-text('Verify')", "button:has-text('Continue')", "button[type='submit']")


def _first_visible(page, selectors):
    for sel in selectors:
        loc = page.locator(sel)
        if loc.count() and loc.first.is_visible():
            return loc.first
    return None


def _signed_in(page):
    return signed_in_url(page.url)


def _b2c_error(page):
    err = page.locator(".error.pageLevel, .error.itemLevel.show, [role='alert']")
    for i in range(err.count()):
        if err.nth(i).is_visible() and err.nth(i).inner_text().strip():
            return err.nth(i).inner_text().strip()
    return None


EMAIL_OPTION = ("button:has-text('email')", "a:has-text('email')", "[role='button']:has-text('email')",
                "label:has-text('email')")


def _choose_email(page, address):
    """On Smart's code page, click its email option (and fill the address if it asks for one), once the
    page shows it. -> True when clicked. Selectors are by the word 'email': Smart's own are not mapped."""
    option = _first_visible(page, EMAIL_OPTION)
    if not option:
        return False
    option.click()
    page.wait_for_timeout(1500)
    box = _first_visible(page, ("input[type='email']:not(#signInName)", "input[id*='email' i]:not(#signInName)"))
    if box and not box.input_value():
        box.fill(address)
    return True


def signin(page, username, password, ask_code=input, timeout_s=120, channel="sms"):
    page.goto(LOGIN_URL, wait_until="domcontentloaded")
    page.wait_for_selector("#signInName", timeout=30000)
    page.fill("#signInName", username)
    page.fill("#password", password)
    page.click("#next")
    asked, emailed = 0, False
    for _ in range(timeout_s):
        page.wait_for_timeout(1000)
        if _signed_in(page):
            return
        error = _b2c_error(page)
        if error:
            raise SmartError("Smart said: " + error)
        if channel == "email" and not emailed:
            emailed = _choose_email(page, username)
        code_box = _first_visible(page, CODE_INPUTS)
        if code_box and not code_box.input_value():
            send = page.locator("#sendCode, button:has-text('Send code'), button:has-text('Send verification')")
            if send.count() and send.first.is_visible() and asked == 0:
                send.first.click()
                page.wait_for_timeout(2000)
            if asked >= 3:
                raise SmartError("Smart asked for a code three times: giving up.")
            asked += 1
            code = ask_code(code_prompt(channel)).strip()
            # Smart's page is six one-digit boxes that move along as you type: type it like a person
            code_box.click()
            page.keyboard.type(code, delay=80)
            page.wait_for_timeout(500)
            button = _first_visible(page, CONTINUE_BUTTONS)
            if button:
                button.click()
            else:
                page.keyboard.press("Enter")
    raise SmartError(f"Not signed in after {timeout_s} s; the page is " + urlsplit(page.url).hostname)


def _browser(p, state=None):
    browser = p.chromium.launch()
    context = browser.new_context(storage_state=str(state) if state else None, locale="en-AU",
                                  timezone_id="Australia/Brisbane")
    return browser, context


def cmd_signin(args):
    sync_playwright = _playwright() if args.browser else None
    username, password = portal_login(args.vault, args.item)
    if sys.stdin.isatty():
        ask_code = input
    else:
        fetch = None
        if HA_ENTITY:
            try:
                fetch = ha_note_fetcher()
            except SmartError as exc:
                print(f"[WARN] No Home Assistant token ({exc}); the code must come by file.", file=sys.stderr)
        ask_code = code_waiter(private_dir(STATE_DIR) / "code", fetch_note=fetch)
    if not args.browser:
        http_signin(username, password, ask_code, channel=args.channel)
        print(f"Signed in; session saved to {STATE_FILE}.")
        return
    with sync_playwright() as p:
        browser, context = _browser(p)
        page = context.new_page()
        try:
            signin(page, username, password, ask_code=ask_code, channel=args.channel)
            save_state(context, STATE_FILE)
            print(f"Signed in; session saved to {STATE_FILE}.")
        except Exception:
            shot = private_dir(STATE_DIR) / "signin-failed.png"
            page.screenshot(path=str(shot), full_page=True)
            os.chmod(shot, 0o600)
            print(f"Sign-in failed; the page is in {shot} (owner only).", file=sys.stderr)
            raise
        finally:
            browser.close()


def _goto(page, url, timeout=45000):
    """Load a page, then give its scripts a few seconds. Not 'networkidle' alone: the member site's
    chat widget and analytics never go quiet."""
    page.goto(url, wait_until="load", timeout=timeout)
    with contextlib.suppress(Exception):  # still busy is fine, the page has loaded
        page.wait_for_load_state("networkidle", timeout=8000)


def _open_session(p, on_response=None):
    if not STATE_FILE.is_file():
        raise SignInNeeded("No saved session with Smart: sign in first.")
    browser, context = _browser(p, STATE_FILE)
    page = context.new_page()
    if on_response:
        page.on("response", on_response)
    _goto(page, PORTAL + "/")
    for _ in range(15):  # the portal may hand over to the member site after load
        if _signed_in(page):
            break
        page.wait_for_timeout(1000)
    if not _signed_in(page):
        browser.close()
        raise SignInNeeded("The session with Smart has expired: sign in again.")
    return browser, context, page


def cmd_check(_args):
    with api_session():  # saves the cookies Smart refreshed
        pass
    print("Signed in.")


FORM_FIELDS_JS = """() => [...document.querySelectorAll('form, [role=form], main')].map((f, i) => ({
  form: f.getAttribute('action') || f.id || f.getAttribute('aria-label') || (f.tagName + i),
  fields: [...f.querySelectorAll('input, select, textarea, button')]
    .filter(e => e.type !== 'hidden')
    .map(e => {
      const id = e.id;
      const lab = (id && document.querySelector(`label[for="${CSS.escape(id)}"]`)) || e.closest('label');
      return {tag: e.tagName.toLowerCase(), type: e.type || null, name: e.name || null, id: id || null,
              label: (lab ? lab.innerText : e.getAttribute('aria-label') || e.placeholder || '').trim().slice(0, 80),
              required: !!e.required, accept: e.accept || null,
              options: e.tagName === 'SELECT' ? [...e.options].map(o => o.text.trim()).slice(0, 40) : null,
              button: e.tagName === 'BUTTON' ? e.innerText.trim().slice(0, 40) : null};
    })
})).filter(f => f.fields.length)"""


def scrub_forms(forms):
    """FORM_FIELDS_JS output with every text value scrubbed (labels, options, names, ids)."""
    out = []
    for form in forms:
        fields = []
        for field in form.get("fields", []):
            field = dict(field)
            for key in ("name", "id", "label", "button"):
                if field.get(key):
                    field[key] = scrub(field[key])
            if field.get("options"):
                field["options"] = [scrub(o) for o in field["options"]]
            fields.append(field)
        out.append({"form": scrub(form.get("form")), "fields": fields})
    return out


def cmd_recon(args):
    sync_playwright = _playwright()
    calls = {}

    def on_response(response):
        req = response.request
        if req.resource_type not in ("xhr", "fetch"):
            return
        key = f"{req.method} {normalise_path(response.url)}"
        entry = calls.setdefault(key, {"status": set(), "type": None, "shape": None, "request": None})
        entry["status"].add(response.status)
        ctype = (response.headers.get("content-type") or "").split(";")[0]
        entry["type"] = ctype
        if "json" in ctype and entry["shape"] is None:
            try:
                entry["shape"] = shape(response.json())
            except Exception:  # noqa: BLE001 - a body that isn't JSON just has no shape
                entry["shape"] = "unreadable"
        if req.method != "GET" and entry["request"] is None and req.post_data:
            try:
                entry["request"] = shape(json.loads(req.post_data))
            except ValueError:
                entry["request"] = "form-encoded: " + ",".join(k for k, _ in parse_qsl(req.post_data))

    pages = {}
    clickables_js = """() => [...document.querySelectorAll('a')].map(e => ({tag: e.tagName,
        href: e.getAttribute('href'), text: (e.innerText || '').trim()}))"""

    def describe(page):
        return {"landed": normalise_path(page.url),
                "title": scrub(page.title()[:80]),
                "headings": [scrub(h.strip()[:80]) for h in page.locator("h1, h2, h3").all_inner_texts()][:20],
                "forms": scrub_forms(page.evaluate(FORM_FIELDS_JS))}

    with sync_playwright() as p:
        browser, context, page = _open_session(p, on_response)
        queue = [page.url]
        seen = set()
        while queue and len(seen) < args.max_pages:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            try:
                if page.url != url:
                    _goto(page, url)
            except Exception as exc:  # noqa: BLE001 - note it and carry on
                pages[page_key(url)] = {"error": type(exc).__name__}
                continue
            if not _signed_in(page):
                pages[page_key(url)] = {"error": "signed out"}
                break
            pages[page_key(url)] = describe(page)
            hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
            queue += [u for u in safe_links(hrefs, page.url) + handoff_links(page.content()) if u not in seen]
            for text in clickable_texts(page.evaluate(clickables_js)):
                key = f"{page_key(url)} click {scrub(text)!r}"
                try:
                    _goto(page, url)
                    before = len(context.pages)
                    # each tile is there twice, one hidden for mobile: click the visible one
                    page.locator("a:not([href]):visible").filter(
                        has_text=re.compile("^\\s*" + re.escape(text) + "\\s*$")).first.click(timeout=10000)
                    page.wait_for_timeout(5000)
                    target = context.pages[-1] if len(context.pages) > before else page
                    pages[key] = describe(target)
                    if target.url not in seen and target.url != url and signed_in_url(target.url):
                        queue.append(target.url)
                    if target is not page:
                        target.close()
                except Exception as exc:  # noqa: BLE001 - note it and carry on
                    pages[key] = {"error": type(exc).__name__}
        save_state(context, STATE_FILE)
        browser.close()

    out = private_dir(RECON_DIR) / "recon.json"
    report = {"pages": pages,
              "api": {k: dict(v, status=sorted(v["status"])) for k, v in sorted(calls.items())}}
    out.write_text(json.dumps(report, indent=1))
    os.chmod(out, 0o600)
    print(f"{len(pages)} pages, {len(calls)} API calls: {out}")


def cmd_history(args):
    from datetime import date, timedelta
    end = args.to or date.today().isoformat()
    start = args.since or (date.today() - timedelta(days=365 * 3)).isoformat()
    span = {"startDate": start, "endDate": end}
    with api_session() as api:
        trx = fetch_pages(api.get, f"/packages/{api.package}/transactions", "TransactionsList", "TotalRecords", span)
        claims = fetch_pages(api.get, f"/packages/{api.package}/claims", "claimsList", "totalRecord", span)
    added = merge_history(HISTORY_FILE, {"transactions": transaction_records(trx),
                                          "claims": claim_records(claims)})
    print(f"{start} to {end}: {len(trx)} transactions ({added['transactions']} new), "
          f"{len(claims)} claims ({added['claims']} new): {HISTORY_FILE}")


def cmd_balance(args):
    from datetime import datetime
    with api_session() as api:
        dash = api.get(f"/packages/{api.package}/dashboard", {"page": 1, "start": 0, "limit": 25})
        cars = api.get(f"/packages/{api.package}/vehicles", {})
    report = {"at": datetime.now(UTC).isoformat(timespec="seconds"),
              "balances": dashboard_balances(dash), "vehicles": vehicle_budgets(cars)}
    private_dir(BALANCE_FILE.parent)
    old = os.umask(0o077)
    try:
        BALANCE_FILE.write_text(json.dumps(report, indent=1))
    finally:
        os.umask(old)
    os.chmod(BALANCE_FILE, 0o600)
    b = report["balances"]
    print(f"Available to claim ${b['available_reimbursement']:,.2f}, spendable ${b['spendable']:,.2f}; "
          f"next deduction ${b['next_deduction']:,.2f} on {b['next_deduction_date']}.")
    for car in report["vehicles"]:
        if not car["fbt_year_pools"]:
            continue
        print(f"{car['make']} {car['model']}, FBT year {car['fbt_year'][0]} to {car['fbt_year'][1]}:")
        for pool in car["fbt_year_pools"]:
            print(f"  {pool['pool']:<28} budget {pool['budget']:>10,.2f}  spent {pool['spent']:>10,.2f}"
                  f"  left {pool['left']:>10,.2f}  {pool['status'] or ''}")
    print(f"Saved to {BALANCE_FILE}.")


def _confirm(text, assume_yes):
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        raise SmartError("Not submitted: confirm at a terminal, or add --yes.")
    return input(text).strip().lower() in ("y", "yes")


def _check_files(paths):
    for r in paths:
        r = Path(r)
        receipt_kind(r)
        if not r.is_file():
            raise SmartError(f"{r}: no such file.")
        if r.stat().st_size > 10 * 1048576:
            raise SmartError(f"{r}: over Smart's 10 MB limit for one file.")


def _log_submitted(record):
    done = json.loads(SUBMITTED_FILE.read_text()) if SUBMITTED_FILE.is_file() else []
    done.append(record)
    private_dir(SUBMITTED_FILE.parent)
    old = os.umask(0o077)
    try:
        SUBMITTED_FILE.write_text(json.dumps(done, indent=1))
    finally:
        os.umask(old)
    os.chmod(SUBMITTED_FILE, 0o600)


def cmd_claim(args):
    code = CLAIM_FORMS[args.kind]
    lines = [parse_line(t) for t in args.line]
    receipts = [Path(r) for r in args.receipt]
    _check_files(receipts)
    opts = {k: getattr(args, k) for k in OPTION if getattr(args, k, None)}
    history = json.loads(HISTORY_FILE.read_text()) if HISTORY_FILE.is_file() else {}
    if not history:
        print("[WARN] No history.json to check for claims made before: run 'history' first.", file=sys.stderr)
    with api_session() as api:
        view = api.get(f"/packages/{api.package}/claims/view", {"page": 1, "start": 0, "limit": 25})
        car = pick_vehicle(view.get("Vehicles") or [], args.car)
        if code in GST_CALCULATED and any(t.count(":") < 2 for t in args.line):
            if not opts.get("start"):
                raise SmartError("Smart works out the GST from the start date: give --start.")

            def calc(amount):
                resp, answer = api.post(f"/packages/{api.package}/claims/GSTCalculation",
                                        {"TotalAmount": amount, "PolicyStartDate": opts["start"],
                                         "VehicleId": car["PropVehicleId"]})
                if not resp.ok or "GstAmount" not in answer:
                    raise SmartError(f"Smart's GST calculator said {resp.status} ({resp.said}): "
                                     "give the GST as DATE:AMOUNT:GST.")
                return answer

            lines = apply_gst_calculator(lines, args.line, calc)
        dupes = already_claimed(history, car["PropVehicleId"], lines)
        if dupes and not args.force:
            raise SmartError("Already claimed: " + "; ".join(f"{d} ${a:,.2f} in claim {r}" for d, a, r in dupes)
                             + ". Add --force if it really is a second purchase.")
        preview = build_claim(view, code, car["PropVehicleId"], lines, ["<receipt>"] * len(receipts), opts)
        total = sum(line["amount"] for line in lines)
        print(f"{args.kind.title()} claim for the {car['Make']} {car['Model']} ({car['Rego_No']}), "
              f"{len(lines)} line(s), ${total:,.2f} in total, {len(receipts)} receipt(s):")
        for e in preview["ClaimExpense"]:
            extra = {k: v for k, v in e.items() if k in ("ExpenseName", "ExpenseProvider", "ExpenseNumber",
                                                         "InvoiceDate", "PolicyStartDate", "PolicyEndDate")}
            print(f"  {e.get('ExpenseDate', '')[:10]:<10}  amount ${e['Amount']:>9,.2f}  GST ${e['GST']:>7,.2f}"
                  f"  ex GST ${e['Subtotal']:>9,.2f}" + (f"  {extra}" if extra else ""))
        for r in receipts:
            print(f"  receipt: {r.name}")
        if args.show_json:
            print(json.dumps(preview, indent=1))
        if not args.submit:
            print("Dry run: nothing sent. Add --submit to send it.")
            return
        if not _confirm("Submit this claim to Smart? [y/N] ", args.yes):
            print("Not submitted.")
            return
        file_ids = [api.upload(r) for r in receipts]
        body = build_claim(view, code, car["PropVehicleId"], lines, file_ids, opts)
        resp, answer = api.post(f"/packages/{api.package}/claims", body)
        if not resp.ok or not answer.get("Id"):
            raise SmartError(f"Smart did not take the claim ({resp.status}): {resp.said}")
        _log_submitted({"claim_id": answer.get("Id"), "reference": answer.get("ReferenceNumber"),
                        "kind": args.kind, "car": car["Rego_No"], "lines": lines, "options": opts,
                        "receipts": [r.name for r in receipts]})
        print(f"Submitted: Smart claim id {answer.get('Id')}"
              + (f", reference {answer['ReferenceNumber']}" if answer.get("ReferenceNumber") else "")
              + f". Logged in {SUBMITTED_FILE}; run 'history' to see its status.")


def cmd_rego_renewal(args):
    docs = [Path(d) for d in (args.notice, args.safety) if d]
    _check_files(docs)
    values = {"RegoReferenceNumber": args.payment_ref, "BillerCode": args.biller_code,
              "ReferenceNumber": args.bpay_ref, "CTPRegoAmountGST": args.ctp_gst,
              "RegoCustomerNumber": args.customer_number, "LicenseNumber": args.licence}
    with api_session() as api:
        car = pick_vehicle(api.get(f"/packages/{api.package}/vehicles", {}), args.car)
        where = f"/packages/{api.package}/vehicles/{car['PropVehicleId']}/regoRenewalRequest"
        status = api.get(where, {})
        if status.get("Success"):
            raise SmartError("A renewal is already in progress for this car: " + str(status.get("Message") or ""))
        body = build_rego_renewal(car, values, "<notice>" if args.notice else None,
                                  "<safety>" if args.safety else None)
        print(f"Rego renewal for the {car['Make']} {car['Model']} ({car['Rego_No']}, {car['RegoState']}), "
              f"rego due {(car.get('RegoExpiryDate') or '')[:10]}:")
        for field in car.get("RegoStateFields") or []:
            print(f"  {field['FieldLabel']}: {body[field['FieldKey']]}")
        if body.get("VINNumber"):
            print(f"  VIN (from Smart's record): …{body['VINNumber'][-4:]}   licence: {body['LicenseNumber']}")
        print(f"  renewal notice: {Path(args.notice).name}"
              + (f"   safety certificate: {Path(args.safety).name}" if args.safety else
                 "   (no safety certificate: you declare it is not needed)"))
        print("\nDeclaration:\n" + REGO_DECLARATION)
        if not args.submit:
            print("\nDry run: nothing sent. Add --submit --accept-declaration to send it.")
            return
        if not args.accept_declaration:
            raise SmartError("Not sent: read the declaration above and add --accept-declaration.")
        if not _confirm("Send this rego renewal request to Smart? [y/N] ", args.yes):
            print("Not sent.")
            return
        notice_id = api.upload(args.notice)
        safety_id = api.upload(args.safety) if args.safety else None
        resp, answer = api.post(where, build_rego_renewal(car, values, notice_id, safety_id))
        message = answer.get("DisplayMessage") or answer.get("Message") or ""
        if not resp.ok:
            raise SmartError(f"Smart did not take the request ({resp.status}): {resp.said}")
        after = api.get(where, {})
        _log_submitted({"rego_renewal": car["Rego_No"], "answer": message, "in_progress": after.get("Success"),
                        "documents": [d.name for d in docs]})
        print(f"Sent. Smart said: {message or '(nothing)'}"
              + (f"\nNow in progress: {after.get('Message')}" if after.get("Success") else ""))


def cmd_code(args):
    code = args.digits.strip()
    if not re.fullmatch(r"\d{4,8}", code):
        raise SmartError("The code is the 4 to 8 digits Smart sent.")
    path = private_dir(STATE_DIR) / "code"
    old = os.umask(0o077)
    try:
        path.write_text(code + "\n")
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    print("Code handed to the waiting sign-in.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Smart Salary member portal tool.",
                                     epilog=f"Settings: {CONFIG_FILE} (see config/smartsalary.env.example).")
    parser.add_argument("--item", help="Bitwarden item name, when several match the portal")
    parser.add_argument("--vault", choices=("auto", "file", "vault", "bw"), default="auto",
                        help="where the login is: the login file (SMART_CREDENTIALS_FILE), a Bitwarden account "
                             "unlocked from HashiCorp Vault, or your own bw session; auto: the first set up")
    sub = parser.add_subparsers(dest="cmd", required=True)
    signin_p = sub.add_parser("signin", help="sign in and save the session (Smart sends an SMS code)")
    signin_p.add_argument("--channel", choices=("sms", "email"), default="sms",
                          help="where Smart sends the code (a connector caller chooses per sign-in)")
    signin_p.add_argument("--browser", action="store_true",
                          help="sign in with a headless browser (Playwright) instead of plain HTTP")
    sub.add_parser("check", help="is the saved session still signed in?")
    code = sub.add_parser("code", help="hand the SMS code to a sign-in that is waiting for it")
    code.add_argument("digits")
    recon = sub.add_parser("recon", help="map the portal's pages and API calls, values left out")
    recon.add_argument("--max-pages", type=int, default=40)
    sub.add_parser("balance", help="available spend now, and each budget pool's spend so far")
    claim = sub.add_parser("claim", help="build a running-cost claim; dry run unless --submit")
    claim.add_argument("kind", choices=sorted(CLAIM_FORMS))
    claim.add_argument("--car", required=True, help="rego, make or model of the car")
    claim.add_argument("--line", action="append", required=True,
                       help="DATE:AMOUNT[:GST]: date paid, amount including GST; repeat for more (up to "
                            "15). GST defaults to an eleventh, or Smart's own figure for rego and insurance")
    claim.add_argument("--receipt", action="append", default=[], help="PDF or photo; repeat for more")
    claim.add_argument("--description", help="maintenance, other: what it was")
    claim.add_argument("--provider", help="maintenance: the garage; insurance: the insurer")
    claim.add_argument("--policy-number", dest="policy_number", help="insurance: the policy number")
    claim.add_argument("--start", help="insurance, rego: the period's start, YYYY-MM-DD")
    claim.add_argument("--end", help="insurance, rego: the period's end, YYYY-MM-DD")
    claim.add_argument("--invoice-date", dest="invoice_date", help="tyres, other: if not the payment date")
    claim.add_argument("--submit", action="store_true", help="send it (asks first)")
    claim.add_argument("--yes", action="store_true", help="with --submit: do not ask")
    claim.add_argument("--force", action="store_true", help="claim a line that matches one claimed before")
    claim.add_argument("--show-json", action="store_true", help="print the request body as well")
    rego = sub.add_parser("rego-renewal", help="ask Smart to pay a car's rego (dry run unless --submit)")
    rego.add_argument("--car", required=True, help="rego, make or model of the car")
    rego.add_argument("--payment-ref", help="credit card payment reference on the renewal notice")
    rego.add_argument("--biller-code", help="BPAY biller code on the renewal notice")
    rego.add_argument("--bpay-ref", help="BPAY reference on the renewal notice")
    rego.add_argument("--ctp-gst", help="GST on the CTP insurance amount (at most $100)")
    rego.add_argument("--customer-number", help="customer number, in states that ask for one")
    rego.add_argument("--licence", help="driver licence number (QLD)")
    rego.add_argument("--notice", required=True, help="the renewal notice, PDF or photo")
    rego.add_argument("--safety", help="safety certificate, if the car needs one")
    rego.add_argument("--submit", action="store_true", help="send it (asks first)")
    rego.add_argument("--accept-declaration", dest="accept_declaration", action="store_true",
                      help="you have read and accept the declaration it prints")
    rego.add_argument("--yes", action="store_true", help="with --submit: do not ask")
    hist = sub.add_parser("history", help="download transactions and claims to history.json")
    hist.add_argument("--since", help="first date, YYYY-MM-DD (default: three years ago)")
    hist.add_argument("--to", help="last date, YYYY-MM-DD (default: today)")
    args = parser.parse_args(argv)
    try:
        {"signin": cmd_signin, "check": cmd_check, "recon": cmd_recon, "history": cmd_history, "balance": cmd_balance, "claim": cmd_claim, "rego-renewal": cmd_rego_renewal, "code": cmd_code}[args.cmd](args)
    except SmartError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
