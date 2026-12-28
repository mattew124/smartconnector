#!/usr/bin/env python3
"""Developer tool, host only: sign in once with the browser, as `smart.py signin` does, and
record the sequence of requests: method, address (ids and query values taken out), status,
redirect target, header NAMES, form and JSON field NAMES, cookie NAMES, and which outside
scripts the sign-in pages load (bot checks show up there). Never a value: no password, code,
token, cookie or tx. Saves the session too, so the plain-HTTP commands work afterwards.

To find out whether sign-in can be done without a browser (B2C SelfAsserted, the CSRF header,
tx, the SMS-code step, the form post back to signin-oidc-smart-signin).

    .venv/bin/python tools/capture_signin.py      # at a terminal: it asks for Smart's SMS code
    .venv/bin/python tools/capture_signin.py --channel email   # the same, choosing Smart's email option

Writes $SMART_RECON_DIR/signin-capture.json (0600).
"""

import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import smart  # noqa: E402

HOSTS = ("smart.com.au", "smartsalary.com.au", "b2clogin.com")
SKIP = ("image", "stylesheet", "font", "media")


def field_names(post):
    if not post:
        return None
    text = post.strip()
    if text.startswith(("{", "[")):
        try:
            data = json.loads(text)
            return {"json": sorted(data) if isinstance(data, dict) else f"list of {len(data)}"}
        except ValueError:
            return {"json": "unreadable"}
    if "=" in text:
        return {"form": [k for k, _ in parse_qsl(text, keep_blank_values=True)]}
    return {"body": f"{len(text)} chars"}


def repeats(seen, n, pairs):
    """Which query values an earlier request already had, without keeping any value. `seen` maps a parameter
    name to {value: number of the first request that had it} (kept in memory only, never written);
    `pairs` is this request's (name, value) list. -> {name: that earlier request's number, or None if new}.
    Shows, say, that the page was asked for again with the same csrf_token and tx, or with fresh ones."""
    out = {}
    for name, value in pairs:
        first = seen.setdefault(name, {})
        out[name] = first.get(value)
        first.setdefault(value, n)
    return out


def main():
    channel = smart.code_channel(sys.argv[sys.argv.index("--channel") + 1] if "--channel" in sys.argv[1:-1] else "sms")
    sync_playwright = smart._playwright()
    username, password = smart.portal_login("auto")
    log, scripts = [], set()
    seen, count = {}, [0]

    def ours(url):
        host = urlsplit(url).hostname or ""
        return any(host == h or host.endswith("." + h) for h in HOSTS)

    def on_request(req):
        if req.resource_type == "script":
            scripts.add(urlsplit(req.url).hostname)
        if req.resource_type in SKIP or not ours(req.url):
            return
        count[0] += 1
        pairs = parse_qsl(urlsplit(req.url).query, keep_blank_values=True)
        log.append({"dir": "request", "n": count[0], "type": req.resource_type, "method": req.method,
                    "url": smart.normalise_path(req.url),
                    "query": [k for k, _ in pairs],
                    "query_same_as": repeats(seen, count[0], pairs),
                    "headers": sorted(req.headers), "fields": field_names(req.post_data)})

    def on_response(resp):
        if resp.request.resource_type in SKIP or not ours(resp.url):
            return
        headers = resp.headers
        log.append({"dir": "response", "status": resp.status, "url": smart.normalise_path(resp.url),
                    "location": smart.normalise_path(headers["location"]) if "location" in headers else None,
                    "content_type": (headers.get("content-type") or "").split(";")[0],
                    "set_cookie": [c.split("=")[0] for c in (headers.get("set-cookie") or "").split("\n") if c]})

    pages = []
    with sync_playwright() as p:
        browser, context = smart._browser(p)
        page = context.new_page()
        page.on("request", on_request)
        page.on("response", on_response)
        page.on("framenavigated", lambda frame: frame == page.main_frame and pages.append(
            {"page": smart.normalise_path(frame.url), "at": len(log)}))
        try:
            smart.signin(page, username, password, ask_code=lambda _p: input(smart.code_prompt(channel)), channel=channel)
            smart.save_state(context, smart.STATE_FILE)
            print(f"Signed in; session saved to {smart.STATE_FILE}.")
        finally:
            browser.close()
    out = smart.private_dir(smart.RECON_DIR) / "signin-capture.json"
    old = os.umask(0o077)
    try:
        out.write_text(json.dumps({"requests": log, "pages": pages, "script_hosts": sorted(h for h in scripts if h)},
                                  indent=1))
    finally:
        os.umask(old)
    os.chmod(out, 0o600)
    print(f"{len(log)} requests and responses recorded, names only: {out}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except smart.SmartError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
