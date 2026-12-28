"""The CBOM (cryptography the code can use) is generated and gated by cbom-kit, pinned in cbom/kit.ref.
`make cbom-check` runs it in full; these keep its files honest without the network."""
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / ".dev" / "cbom-kit"


def test_the_kit_is_pinned_to_one_commit_and_a_release():
    assert re.fullmatch(r"[0-9a-f]{40}  # v\d+\.\d+\.\d+\n", (ROOT / "cbom" / "kit.ref").read_text())


def test_every_accepted_finding_has_a_reason():
    for entry in json.loads((ROOT / "cbom" / "baseline.json").read_text())["accepted"]:
        assert len(entry["justification"]) > 40 and "TODO" not in entry["justification"], entry


@pytest.mark.skipif(not (KIT / "cbom.py").exists(), reason="`make cbom-kit` fetches the tool")
def test_every_declaration_still_points_at_code_that_says_what_it_claims():
    spec = importlib.util.spec_from_file_location("cbom_tool", KIT / "cbom.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    assert tool.check_problems(tool.load_config(ROOT / "cbom" / "config.json")) == []
