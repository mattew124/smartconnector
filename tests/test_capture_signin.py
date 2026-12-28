"""tools/capture_signin.py: noting which query values repeat, without keeping any value."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import capture_signin  # noqa: E402


def test_repeats_names_the_first_request_that_had_a_value_and_stores_none():
    seen = {}
    assert capture_signin.repeats(seen, 1, [("tx", "a"), ("p", "x")]) == {"tx": None, "p": None}
    assert capture_signin.repeats(seen, 2, [("tx", "a"), ("p", "y")]) == {"tx": 1, "p": None}
    assert capture_signin.repeats(seen, 3, [("tx", "b"), ("p", "x")]) == {"tx": None, "p": 1}
    assert capture_signin.repeats(seen, 4, [("tx", "a")]) == {"tx": 1}


def test_repeats_gives_nothing_for_a_request_with_no_query():
    assert capture_signin.repeats({}, 1, []) == {}
