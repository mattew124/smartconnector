"""Keep the tests away from a real install: no user config file, no real state or data folders."""
import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="smartsalary-test-")
os.environ["SMART_CONFIG"] = os.path.join(_tmp, "no-config.env")
os.environ.setdefault("SMART_STATE_DIR", os.path.join(_tmp, "state"))
os.environ.setdefault("SMART_RECON_DIR", os.path.join(_tmp, "data"))
