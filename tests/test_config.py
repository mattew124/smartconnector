"""The config file: plain KEY=VALUE lines, loaded before smart.py reads its settings."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import smart  # noqa: E402


def test_load_config_reads_lines_and_never_overrides_the_environment(tmp_path, monkeypatch):
    cfg = tmp_path / "smartsalary.env"
    cfg.write_text("# comment\n\nSMART_T_A=one\nSMART_T_B = 'two words'\nexport SMART_T_C=\"three\"\n"
                   "SMART_T_D=keep\nnot a setting\n")
    monkeypatch.setenv("SMART_T_D", "from-env")
    for key in ("SMART_T_A", "SMART_T_B", "SMART_T_C"):
        monkeypatch.delenv(key, raising=False)
    assert smart.load_config(cfg) == ["SMART_T_A", "SMART_T_B", "SMART_T_C"]
    assert (os.environ["SMART_T_A"], os.environ["SMART_T_B"], os.environ["SMART_T_C"]) == ("one", "two words", "three")
    assert os.environ["SMART_T_D"] == "from-env"
    for key in ("SMART_T_A", "SMART_T_B", "SMART_T_C"):
        monkeypatch.delenv(key, raising=False)


def test_load_config_missing_file_is_fine(tmp_path):
    assert smart.load_config(tmp_path / "none.env") == []


def test_vault_env_takes_the_token_from_its_file(tmp_path, monkeypatch):
    token = tmp_path / "vault-token"
    token.write_text("s.abc\n")
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    monkeypatch.setattr(smart, "VAULT_TOKEN_FILE", token)
    assert smart.vault_env()["VAULT_TOKEN"] == "s.abc"
    monkeypatch.setenv("VAULT_TOKEN", "s.given")
    assert smart.vault_env()["VAULT_TOKEN"] == "s.given"


def test_every_setting_is_named_smart_something():
    """Only the names other tools own (vault, bw, XDG) are read without the SMART_ prefix."""
    root = Path(__file__).resolve().parent.parent
    theirs = {"VAULT_TOKEN", "XDG_RUNTIME_DIR"}
    for source in ("smart.py", "connector.py"):
        read = set(re.findall(r'(?:environ\.get\(|environ\[|getenv\()"([A-Z0-9_]+)"', (root / source).read_text()))
        assert {n for n in read if not n.startswith("SMART_")} <= theirs, source


def test_nothing_about_anyones_own_setup_is_built_in(tmp_path):
    """A clean install names no Vault server, secret path or phone: those come from the settings file."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SMART_", "VAULT_", "XDG_", "BW_", "BITWARDENCLI_"))}
    env.update(HOME=str(tmp_path), SMART_CONFIG=str(tmp_path / "none.env"))
    code = ("import json, os, smart; print(json.dumps([os.environ.get('VAULT_ADDR'), smart.BW_VAULT_PATH, "
            "smart.HA_ENTITY, smart.HA_TOKEN_VAULT_PATH, str(smart.STATE_DIR)]))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parent.parent).stdout
    assert json.loads(out) == [None, "", "", "", str(tmp_path / ".local/state/smartsalary")]


# --- the login from a rendered file (the container's source) ---------------------------------

def test_file_credentials_reads_the_rendered_login(tmp_path):
    f = tmp_path / "portal.env"
    f.write_text("SMART_PORTAL_USERNAME=me@example.com\nSMART_PORTAL_PASSWORD='p@ss=word'\n")
    assert smart.file_credentials(f) == ("me@example.com", "p@ss=word")


def test_file_credentials_missing_or_incomplete_says_what(tmp_path):
    import pytest
    with pytest.raises(smart.SmartError, match="portal.env"):
        smart.file_credentials(tmp_path / "portal.env")
    f = tmp_path / "portal.env"
    f.write_text("SMART_PORTAL_USERNAME=me@example.com\n")
    with pytest.raises(smart.SmartError, match="SMART_PORTAL_PASSWORD"):
        smart.file_credentials(f)


def test_login_source_auto_prefers_the_file(tmp_path, monkeypatch):
    f = tmp_path / "portal.env"
    monkeypatch.setattr(smart, "CREDENTIALS_FILE", f)
    monkeypatch.setattr(smart, "BW_VAULT_PATH", "")
    assert smart.login_source("auto") == "bw"
    monkeypatch.setattr(smart, "BW_VAULT_PATH", "apps/bitwarden")
    assert smart.login_source("auto") == "vault"
    f.write_text("x=1\n")
    assert smart.login_source("auto") == "file"
    assert smart.login_source("bw") == "bw"


def test_code_command_writes_the_code_owner_only(tmp_path, monkeypatch):
    import stat as st
    monkeypatch.setattr(smart, "STATE_DIR", tmp_path / "state")
    assert smart.main(["code", "123456"]) == 0
    path = tmp_path / "state" / "code"
    assert path.read_text().strip() == "123456"
    assert st.S_IMODE(path.stat().st_mode) == 0o600
    assert smart.main(["code", "12ab"]) == 1
