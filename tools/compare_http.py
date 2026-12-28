#!/usr/bin/env python3
"""Developer check, host only (needs Playwright and a signed-in session): fetch the same
read-only API calls the old way (the member site in a browser, its token taken from its first
API call) and the new way (plain HTTP), and say whether the answers are the same. Prints counts
and key names only, never values. Sends nothing to Smart that changes anything.

    .venv/bin/python tools/compare_http.py
"""

import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import smart  # noqa: E402


def browser_get():
    """The old way: a browser on the member site, its Bearer token from its own first call."""
    sync_playwright = smart._playwright()
    p = sync_playwright().start()
    browser, context, page = smart._open_session(p)
    found = {}

    def on_request(req):
        if req.url.startswith(smart.PRODWS) and req.headers.get("authorization"):
            found.setdefault("auth", req.headers["authorization"])
            match = re.search(r"/packages/(\d+)/", req.url)
            if match:
                found.setdefault("package", match.group(1))

    page.on("request", on_request)
    links = [u for u in smart.handoff_links(page.content()) if "goto=my-txn" in u]
    smart._goto(page, links[0] if links else smart.MEMBER_SITE + "/integrated_app/")
    for _ in range(20):
        if "auth" in found and "package" in found:
            break
        page.wait_for_timeout(1000)

    def get(path, params):
        resp = context.request.get(smart.PRODWS + path, params=params, timeout=60000,
                                   headers={"authorization": found["auth"], "accept": "application/json"})
        if not resp.ok:
            raise smart.SmartError(f"{resp.status} for {smart.normalise_path(smart.PRODWS + path)}")
        return resp.json()

    def close():
        smart.save_state(context, smart.STATE_FILE)
        browser.close()
        p.stop()

    return found["package"], get, close


def calls(package, get):
    span = {"startDate": (date.today() - timedelta(days=365 * 3)).isoformat(), "endDate": date.today().isoformat()}
    return {
        "transactions": smart.fetch_pages(get, f"/packages/{package}/transactions", "TransactionsList",
                                          "TotalRecords", span),
        "claims": smart.fetch_pages(get, f"/packages/{package}/claims", "claimsList", "totalRecord", span),
        "dashboard": get(f"/packages/{package}/dashboard", {"page": 1, "start": 0, "limit": 25}),
        "vehicles": get(f"/packages/{package}/vehicles", {}),
        "claims/view": get(f"/packages/{package}/claims/view", {"page": 1, "start": 0, "limit": 25}),
    }


def canonical(value):
    """JSON text to compare; a list's order is ignored (Smart returns rows of the same date in no
    fixed order)."""
    if isinstance(value, list):
        return json.dumps(sorted(json.dumps(v, sort_keys=True) for v in value))
    if isinstance(value, tuple):
        return json.dumps([canonical(v) for v in value])
    return json.dumps(value, sort_keys=True)


def describe(value):
    if isinstance(value, list):
        return f"{len(value)} rows"
    if isinstance(value, dict):
        return f"keys {sorted(value)[:8]}"
    return type(value).__name__


def main():
    with smart.api_session() as api:
        new = calls(api.package, api.get)
        new_package = api.package
    package, get, close = browser_get()
    try:
        old = calls(package, get)
    finally:
        close()
    print("package id: same" if package == new_package else "package id: DIFFERS")
    same = package == new_package
    for name in old:
        ok = canonical(old[name]) == canonical(new[name])
        same &= ok
        print(f"{name:<13} {'same' if ok else 'DIFFERS'}: browser {describe(old[name])}, http {describe(new[name])}")
    # what the commands make of them (balance.json, history.json), compared the same way
    for name, fn in (("balances", lambda d: smart.dashboard_balances(d["dashboard"])),
                     ("pools", lambda d: smart.vehicle_budgets(d["vehicles"])),
                     ("history", lambda d: (smart.transaction_records(d["transactions"]),
                                            smart.claim_records(d["claims"])))):
        ok = canonical(fn(old)) == canonical(fn(new))
        same &= ok
        print(f"{name:<13} {'same' if ok else 'DIFFERS'}")
    return 0 if same else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except smart.SmartError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
