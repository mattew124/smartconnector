"""A fake Smart Salary for the tests: the portal, the member site and the prodws API on one local
HTTP server, behaving as the real ones did when mapped (November 2026). All data is invented.

  {base}/portal/                     the dashboard: a hand-off link carrying pid, if the portal
                                     sign-in cookie is good; else 302 to /portal/auth/login, which
                                     goes to B2C and back to /portal/signin-oidc-smart-signin
  {base}/b2c/oauth2/v2.0/authorize   B2C: with its single sign-on cookie, the page that posts
                                     state, code and id_token to redirect_uri (form_post); without,
                                     the interactive sign-in page
  {base}/member/ad_bc_login/?...     with a member session: issues a new token, 302 to
                                     /member/integrated_app; without: 302 to B2C, whose form_post
                                     comes back as POST /member/ad_bc_login, then b2clogin,
                                     login-loader and its api/processloginlogic (as captured)
  {base}/member/integrated_app/      with the member session: the page with `var access_token={…}`
  {base}/v2/api/…                    the JSON API: Bearer token, paged lists, claims
  {base}/v2/api/file?employeeId=…    the one upload the claim and renewal forms use (PDFs and photos)
"""

import email.utils
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, urlsplit

PACKAGE = "777001"
PORTAL_COOKIE = ".AspNetCore.smart_signin_cookie"
SSO_COOKIE = "x-ms-cpim-sso:fake.onmicrosoft.com_0"  # B2C's single sign-on, from the real sign-in
CODE = "fake-auth-code"
TENANT = "/fake.onmicrosoft.com/B2C_1A_Smart_SignIn"   # B2C's SETTINGS.hosts.tenant, as on the real page
USER, PASSWORD, PHONE, SMS = "member@example.com", "example-password", "+61400000000", "123456"
EMAIL_ON_FILE = "member.mail@example.com"   # the address Smart has on file: not the login
EMAIL_CODE = "654321"   # what the email option sends (the SMS option sends SMS)
MEMBER_COOKIE = "SSESSfake0123"
VIEW = {"ClaimTypes": [{"Id": 3, "Name": "Vehicle", "Forms": [
    {"Id": 12, "Code": "LEASEFUEL", "BenefitId": 25000, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [{"Name": "Date of Payment", "DBKey": "ExpenseDate"}, {"Name": "Amount", "DBKey": "Amount"},
                {"Name": "GST", "DBKey": "GST"}, {"Name": "Subtotal", "DBKey": "Subtotal"}]},
    {"Id": 8, "Code": "LEASEREGO", "BenefitId": 26875, "MaxExpenseItems": 15, "AllowAttachment": True,
     "Fields": [{"Name": "Registration start date", "DBKey": "PolicyStartDate"},
                {"Name": "Registration end date", "DBKey": "PolicyEndDate"}, {"Name": "Amount", "DBKey": "Amount"},
                {"Name": "GST", "DBKey": "GST"}, {"Name": "Subtotal", "DBKey": "Subtotal"}]}]}],
    "Vehicles": [{"PropVehicleId": 3, "Rego_No": "ABC12D", "Make": "Tesla", "Model": "Model Y"},
                 {"PropVehicleId": 4, "Rego_No": "XYZ98A", "Make": "Skoda", "Model": "Octavia"}]}
VEHICLES = [dict(v, VehicleStatus="Active", VehicleFBTDetails={"FBTStartDate": "2026-04-01T00:00:00",
                                                                "FBTEndDate": "2027-03-31T00:00:00"},
                 VehicleExpenses_CurrentFBTyear=[{"Name": "Fuel and EV Charging", "AnnualBudget": 1000.0, "ActualSpending": 250.0}])
            for v in VIEW["Vehicles"]]
DASHBOARD = {"Dashboard": {"WidgetDTOList": [{"Data": {"AvailableReimbursementBalance": 500.0,
                                                        "SpendableBalance": 400.0, "AccountBalance": 600.0,
                                                        "NextPayCycleDeduction": 100.0,
                                                        "NextPayCycleDeductionDate": "2026-11-26T00:00:00"}}]}}


# B2C's answer when single sign-on works (response_mode=form_post), and its interactive page
FORM_POST = """<html><head><title>Working...</title></head><body>
<form method="POST" name="hiddenform" action="{action}">
<input type="hidden" name="state" value="{state}" /><input type="hidden" name="code" value="{code}" />
<input type="hidden" name="id_token" value="fake.id.token" />
<noscript><p>Script is disabled. Click Submit to continue.</p><input type="submit" value="Submit" /></noscript>
</form><script language="javascript">window.setTimeout(function() {{document.forms[0].submit();}}, 0);</script>
</body></html>"""
SIGNIN_PAGE = """<html><head><script>var SETTINGS = {settings};</script></head>
<body><form id="localAccountForm" method="POST" action="/b2c/SelfAsserted">
<input type="hidden" name="request_type" value="RESPONSE" />
<input type="email" id="signInName" name="signInName" /><input type="password" id="password" name="password" />
<button id="next">Sign in</button></form><script>/* $("#next").click(...); form.submit() */</script></body></html>"""
PHONE_PAGE = """<html><head><script>var SETTINGS = {settings};
var SA_FIELDS = {fields};
var CONTENT = {{}};</script></head><body><div id="api"></div></body></html>"""


def _http_date(ts):
    return email.utils.formatdate(ts, localtime=False)


class FakeSmart:
    def __init__(self, transactions=30, claims=3, token_life=86400):
        self.transactions = [{"TrxDate": f"2026-10-{1 + i % 28:02d}T00:00:00", "Amount": -10.0 - i, "GST": 0,
                              "TrxType": "Deduction", "TrxStatus": "Processed", "PaymentCreditor": "Example Fuel",
                              "VehicleRego": "ABC12D", "PropVehicleId": 3} for i in range(transactions)]
        self.claims = [{"Id": 9000 + i, "ReferenceNumber": f"R{9000 + i}", "ClaimStatus": "Paid",
                        "Expenses": [{"ExpenseId": i, "ExpenseDate": f"2026-09-{10 + i}T00:00:00",
                                      "Amount": 50.0 + i, "GST": 4.55, "VehicleId": 3,
                                      "AmountToBePaid": 50.0 + i, "DatePaid": "2026-10-01T00:00:00"}]}
                       for i in range(claims)]
        self.balances = []               # BalancesList: Smart's daily balance rows, sent with every transactions page
        self.token_life = token_life
        self.token, self.token_expires = None, 0
        self.member_sessions = set()
        self.portal_signed_in = True     # the portal still takes its sign-in cookie
        self.sso_ok = True               # B2C still takes its single sign-on cookie
        self.handoff_issues_token = True  # a hand-off with a member session issues a new token
        self.form_post_host = None       # B2C's form_post goes to this host instead (a test)
        self.portal_page_extra = ""      # more HTML on the portal's dashboard (a test)
        self.b2c = {}                    # the sign-in under way: tx, csrf, stage, where it returns
        self.sms_sent = 0
        self.emails_sent = 0
        self.b2c_refuse = None           # a B2C step that answers 500 (a test)
        self.b2c_page_changed = False
        self.requests = []      # (method, path, query, headers)
        self.uploads = []       # (where, filename, content, fields)
        self.posted = []        # (path, json body)
        self.renewal_in_progress = False
        self.claim_refusal = None        # (status, content type, body) the claims POST answers instead (a test)
        self.form_pdf = b"%PDF-1.7 invented form"
        self.account = {"Account": {"PersonId": 1234567, "FirstName": "Alex", "Surname": "Example",
                                    "Mobile": "+61400000000", "TFN": "111111111", "BankAccount": "062000 99999999",
                                    "Employees": [{"IsActive": False, "Payroll_Number": "OLD1",
                                                   "Employers": {"Name": "Old Example Pty Ltd"}},
                                                  {"IsActive": True, "Payroll_Number": "7654321",
                                                   "Employers": {"Name": "Example Pty Ltd"}}]}}
        self._serial = 0
        self.issue_token()

    # --- state -------------------------------------------------------------------------
    def issue_token(self, life=None):
        self._serial += 1
        self.token = f"fake-token-{self._serial}"
        self.token_expires = time.time() + (self.token_life if life is None else life)

    def token_page(self):
        tok = {"success": 1, "access_token": self.token, "token_type": "Bearer", "expires_in": self.token_life,
               "expires": _http_date(self.token_expires), "issued": _http_date(self.token_expires - self.token_life),
               "state_param": "x"}
        return ("<html><head><script>\r\n\t\tvar common_api_access_token= JSON.parse('"
                + json.dumps({"access_token": "other-api-token"}) + "');\r\n"
                + "var access_token=" + json.dumps(tok) + " \r\n"
                + "var apiurlforsencha = 'unused';\r\n</script></head><body></body></html>")

    # --- server ------------------------------------------------------------------------
    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _cookies(self):
                out = {}
                for part in (self.headers.get("Cookie") or "").split(";"):
                    if "=" in part:
                        k, v = part.strip().split("=", 1)
                        out[k] = v
                return out

            def _send(self, status, body=b"", ctype="application/json", headers=()):
                if isinstance(body, (dict, list)):
                    body = json.dumps(body).encode()
                elif isinstance(body, str):
                    body = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in headers:
                    # values come from the request (Host, redirect_uri): never a line break in a header
                    self.send_header(k, v.replace("\r", "").replace("\n", ""))
                self.end_headers()
                self.wfile.write(body)

            def _redirect(self, where, status=302, headers=()):
                self._send(status, b"", "text/html", [("Location", where), *headers])

            def _body(self):
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def _bearer_ok(self):
                return (self.headers.get("Authorization") == f"Bearer {fake.token}"
                        and time.time() < fake.token_expires)

            def _member_ok(self):
                return self._cookies().get(MEMBER_COOKIE) in fake.member_sessions

            def handle_one(self, method):
                parts = urlsplit(self.path)
                path, query = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
                fake.requests.append((method, path, query, dict(self.headers)))
                body = self._body() if method == "POST" else b""
                if path.startswith("/v2/api/"):
                    return self.api(method, path[len("/v2/api"):], query, body)
                if path == "/portal/":
                    if not (fake.portal_signed_in and self._cookies().get(PORTAL_COOKIE) == "ok"):
                        return self._redirect("/portal/auth/login")
                    base = f"http://{self.headers['Host']}"
                    link = (f"{base}/member/ad_bc_login/?load=account&amp;goto={{}}&amp;policy=b2c_1a_smart_signin"
                            f"&amp;pid={PACKAGE}")
                    return self._send(200, "<html>" + "".join(f'<a href="{link.format(g)}">x</a>'
                                                              for g in ("track-eclaim", "my-txn"))
                                      + fake.portal_page_extra + "</html>", "text/html")
                base = f"http://{self.headers['Host']}"
                form = (dict(parse_qsl(body.decode())) if "urlencoded" in (self.headers.get("Content-Type") or "")
                        else {})
                if path == "/portal/auth/login":
                    return self._redirect(f"/b2c/oauth2/v2.0/authorize?state=p&nonce=n&response_mode=form_post"
                                          f"&redirect_uri={base}/portal/signin-oidc-smart-signin")
                if path == "/b2c/oauth2/v2.0/authorize":
                    target = query.get("redirect_uri")
                    if fake.form_post_host and target:
                        target = target.replace("127.0.0.1", fake.form_post_host)
                    if fake.sso_ok and self._cookies().get(SSO_COOKIE) == "ok" and target:
                        return self._send(200, FORM_POST.format(action=target, state=query.get("state", ""),
                                                                code=CODE), "text/html")
                    n = len(fake.requests)
                    fake.b2c = {"tx": f"StateProperties=tx{n}", "csrf": f"csrf{n}", "stage": "password",
                                "target": target, "state": query.get("state", "")}
                    return self.b2c_page(SIGNIN_PAGE, "CombinedSigninAndSignup")
                if path.startswith("/b2c" + TENANT + "/"):
                    return self.b2c_step(method, path[len("/b2c" + TENANT):], query, form)
                if path == "/portal/signin-oidc-smart-signin" and method == "POST":
                    if form.get("code") != CODE:
                        return self._send(400, "bad code", "text/html")
                    fake.portal_signed_in = True
                    return self._redirect("/portal/PoDedicatedLandingPage/DashboardRedirect?RedirectUrl=x",
                                          headers=[("Set-Cookie", f"{PORTAL_COOKIE}=ok; Path=/; HttpOnly")])
                if path == "/portal/PoDedicatedLandingPage/DashboardRedirect":
                    return self._redirect(f"{base}/member/ad_bc_login/?load=account&policy=p&pid={PACKAGE}")
                if path == "/member/ad_bc_login/" and method == "GET":
                    if not self._member_ok():
                        return self._redirect(f"/b2c/oauth2/v2.0/authorize?state=m&response_mode=form_post"
                                              f"&redirect_uri={base}/member/ad_bc_login")
                    if fake.handoff_issues_token:
                        fake.issue_token()
                    return self._redirect("/member/integrated_app")
                if path == "/member/ad_bc_login" and method == "POST":
                    if form.get("code") != CODE:
                        return self._send(400, "bad code", "text/html")
                    sess = f"s{len(fake.member_sessions) + 1}"
                    fake.member_sessions.add(sess)
                    fake.issue_token()
                    return self._redirect(f"/member/b2clogin?load=account&pid={PACKAGE}&updated_policy=1",
                                          headers=[("Set-Cookie", f"{MEMBER_COOKIE}={sess}; Path=/; HttpOnly")])
                if path == "/member/b2clogin":
                    return self._redirect(f"/member/login-loader?load=account&pid={PACKAGE}")
                if path == "/member/login-loader":
                    return self._send(200, "<html><script>setTimeout(function(){ loadAjaxLogin(); },1000);"
                                           "</script></html>", "text/html")
                if path == "/member/api/processloginlogic/":
                    if not self._member_ok():
                        return self._send(403, "no", "text/html")
                    return self._send(200, json.dumps({"oldLogic": False, "isfullUrl": False,
                                                       "fullUrl": "member/integrated_app"}), "text/html")
                if path.startswith("/member/form/download/"):
                    if not self._member_ok():
                        return self._redirect("/b2c/oauth2/v2.0/authorize?state=x")
                    if fake.form_pdf is None:
                        return self._send(404, "gone", "text/html")
                    return self._send(200, fake.form_pdf, "application/pdf")
                if path == "/member/integrated_app":
                    return self._redirect("/member/integrated_app/", 301)
                if path == "/member/integrated_app/":
                    if not self._member_ok():
                        return self._redirect("/b2c/oauth2/v2.0/authorize?state=x")
                    return self._send(200, fake.token_page(), "text/html")
                return self._send(404, {"Message": "not found"})

            def b2c_page(self, template, api, fields=None):
                settings = {"csrf": fake.b2c["csrf"], "transId": fake.b2c["tx"], "api": api, "pageViewId": "pv1",
                            "hosts": {"tenant": TENANT, "policy": "B2C_1A_Smart_SignIn", "static": "x"},
                            "config": {"enableRememberMe": "False"}}
                if fake.b2c_page_changed:
                    settings = {}
                page = template.format(settings=json.dumps(settings), fields=json.dumps(fields or {}))
                return self._send(200, page, "text/html",
                                  [("Set-Cookie", f"x-ms-cpim-csrf={fake.b2c['csrf']}; Path=/")])

            def b2c_step(self, method, path, query, form):
                tx = fake.b2c
                ok = (query.get("tx") == tx.get("tx") and query.get("p") == "B2C_1A_Smart_SignIn")
                if method == "POST":
                    ok = ok and self.headers.get("X-CSRF-TOKEN") == tx.get("csrf") == self._cookies().get("x-ms-cpim-csrf")
                    ok = ok and self.headers.get("X-Requested-With") == "XMLHttpRequest"
                if not ok:
                    return self._send(400, {"status": "400", "message": "Bad request (fake: tx, p or csrf)"})
                answer = {"status": "200"}
                if fake.b2c_refuse and path.endswith("/" + fake.b2c_refuse):
                    return self._send(500, "Internal Server Error", "text/plain")
                if path == "/SelfAsserted" and tx["stage"] == "password":
                    if (form.get("request_type"), form.get("signInName"), form.get("password")) != ("RESPONSE", USER, PASSWORD):
                        return self._send(200, {"status": "400", "message": "Your password is incorrect."})
                    tx["stage"] = "password_ok"
                elif path == "/api/CombinedSigninAndSignup/confirmed" and tx["stage"] == "password_ok":
                    tx.update(stage="phone", first_csrf=tx["csrf"], csrf=tx["csrf"] + "b")
                    fields = {"AttributeFields": [{"ID": "readOnlyPhoneControl", "PRE": "", "DISPLAY_FIELDS": [
                        {"ID": "readOnlyMobileNumber", "PRE": PHONE, "IS_TEXT": True},
                        {"ID": "verificationCode", "PRE": "", "IS_TEXT": True}]}]}
                    return self.b2c_page(PHONE_PAGE, "SelfAsserted", fields)
                elif path.endswith("/readOnlyPhoneControl/SendCode") and tx["stage"] == "phone":
                    if form.get("readOnlyMobileNumber") != PHONE:
                        return self._send(200, {"status": "400", "message": "no number"})
                    fake.sms_sent += 1
                    tx["sms_sent"] = True
                elif path == "/api/CombinedSigninAndSignup/confirmed" and tx["stage"] == "phone":
                    # the page again, as the browser reloads it for "Request code via email": the first address to
                    # the letter (the first csrf_token), no SMS needed; with the newer token B2C answers with its
                    # error form
                    if query.get("csrf_token") != tx["first_csrf"]:
                        return self._send(200, "<html><title>Logging in...</title>AADB2C90255 server_error</html>",
                                          "text/html")
                    tx.update(stage="email_page", csrf=tx["csrf"] + "c")
                    fields = {"AttributeFields": [{"ID": "readOnlyEmailControl", "PRE": "", "DISPLAY_FIELDS": [
                        {"ID": "readOnlyEmailAddress", "PRE": EMAIL_ON_FILE, "IS_TEXT": True},
                        {"ID": "verificationCode", "PRE": "", "IS_TEXT": True}]}]}
                    return self.b2c_page(PHONE_PAGE, "SelfAsserted", fields)
                elif path.endswith("/readOnlyEmailControl/SendCode") and tx["stage"] != "email_page":
                    return self._send(500, "Internal Server Error", "text/plain")     # what Smart answered to it
                elif path.endswith("/readOnlyEmailControl/SendCode") and tx["stage"] == "email_page":
                    if form.get("readOnlyEmailAddress") != EMAIL_ON_FILE:
                        return self._send(200, {"status": "400", "message": "no address"})
                    fake.emails_sent += 1
                elif path.endswith("/readOnlyEmailControl/VerifyCode") and tx["stage"] == "email_page":
                    if form.get("verificationCode") != EMAIL_CODE or form.get("readOnlyEmailAddress") != EMAIL_ON_FILE:
                        return self._send(200, {"status": "400", "message": "The verification code you have entered "
                                                                             "does not match our records."})
                    tx["stage"] = "verified_email"
                elif path == "/SelfAsserted" and tx["stage"] == "verified_email":
                    if (form.get("readOnlyEmailAddress"), form.get("verificationCode"), form.get("request_type")) != (
                            EMAIL_ON_FILE, EMAIL_CODE, "RESPONSE"):
                        return self._send(200, {"status": "400", "message": "fake: bad final post"})
                    tx["stage"] = "done"
                elif path.endswith("/readOnlyPhoneControl/VerifyCode") and tx["stage"] == "phone":
                    if form.get("verificationCode") != SMS or form.get("readOnlyMobileNumber") != PHONE:
                        return self._send(200, {"status": "400", "message": "The verification code you have entered "
                                                                             "does not match our records."})
                    tx["stage"] = "verified"
                elif path == "/SelfAsserted" and tx["stage"] == "verified":
                    if (form.get("verificationCode"), form.get("request_type")) != (SMS, "RESPONSE"):
                        return self._send(200, {"status": "400", "message": "fake: bad final post"})
                    tx["stage"] = "done"
                elif path == "/api/SelfAsserted/confirmed" and tx["stage"] == "done":
                    fake.sso_ok = True
                    return self._send(200, FORM_POST.format(action=tx["target"], state=tx["state"], code=CODE),
                                      "text/html", [("Set-Cookie", f"{SSO_COOKIE}=ok; Path=/; HttpOnly")])
                else:
                    return self._send(200, {"status": "400", "message": f"fake: {path} at stage {tx['stage']}"})
                return self._send(200, answer, "application/json")

            def upload(self, body):
                ctype = self.headers.get("Content-Type") or ""
                boundary = ctype.split("boundary=")[-1].encode()
                fields, filename, content = {}, None, None
                for chunk in body.split(b"--" + boundary):
                    if b"\r\n\r\n" not in chunk:
                        continue
                    head, data = chunk.split(b"\r\n\r\n", 1)
                    data = data[:-2] if data.endswith(b"\r\n") else data
                    name = re.search(rb'name="([^"]+)"', head).group(1).decode()
                    fn = re.search(rb'filename="([^"]+)"', head)
                    if fn:
                        filename, content = fn.group(1).decode(), data
                        fields[name + ":type"] = re.search(rb"Content-Type: (\S+)", head).group(1).decode()
                    else:
                        fields[name] = data.decode()
                fake.uploads.append((filename, content, fields))
                return self._send(200, {"Id": f"file-{len(fake.uploads)}", "IdType": "FileName"})

            def api(self, method, path, query, body):
                if path == "/elsewhere":  # a redirect to another host (localhost, not 127.0.0.1)
                    return self._redirect(f"http://localhost:{self.server.server_address[1]}/v2/api/echo")
                if path == "/echo":
                    return self._send(200, {"authorization": self.headers.get("Authorization")})
                if path == "/references":
                    return self._send(200, {"ok": True})
                if not self._bearer_ok():
                    return self._send(401, {"Message": "Authorization has been denied for this request."})
                pkg = f"/packages/{PACKAGE}"
                if method == "GET" and path == "/account":
                    return self._send(200, fake.account)
                if method == "GET" and path in (pkg + "/transactions", pkg + "/claims"):
                    rows = fake.transactions if path.endswith("transactions") else fake.claims
                    index, size = int(query.get("pageIndex", 1)), int(query.get("pageSize", 10))
                    page = rows[(index - 1) * size:index * size]
                    if path.endswith("transactions"):
                        extra = {"BalancesList": fake.balances} if fake.balances else {}
                        return self._send(200, {"TransactionsList": page, "TotalRecords": len(rows), **extra})
                    return self._send(200, {"claimsList": page, "totalRecord": len(rows)})
                if method == "GET" and path == pkg + "/claims/view":
                    return self._send(200, VIEW)
                if method == "GET" and path == pkg + "/dashboard":
                    return self._send(200, DASHBOARD)
                if method == "GET" and path == pkg + "/vehicles":
                    return self._send(200, VEHICLES)
                if method == "POST" and path == "/file":
                    if query.get("employeeId") != PACKAGE:
                        return self._send(403, {"Message": "no"})
                    return self.upload(body)
                if method == "POST" and path == pkg + "/claims/GSTCalculation":
                    req = json.loads(body)
                    fake.posted.append((path, req))
                    return self._send(200, {"GstAmount": round(req["TotalAmount"] * 0.05, 2)})
                if method == "POST" and path == pkg + "/claims":
                    req = json.loads(body)
                    fake.posted.append((path, req))
                    if fake.claim_refusal:
                        status, ctype, text = fake.claim_refusal
                        return self._send(status, text, ctype)
                    return self._send(200, {"Id": 5001, "ReferenceNumber": "R5001"})
                m = re.fullmatch(pkg + r"/vehicles/(\d+)/regoRenewalRequest", path)
                if m:
                    if method == "GET":
                        return self._send(200, {"Success": fake.renewal_in_progress, "Message": ""})
                    fake.posted.append((path, json.loads(body)))
                    fake.renewal_in_progress = True
                    return self._send(200, {"DisplayMessage": "Request received"})
                return self._send(404, {"Message": "No HTTP resource was found"})

            def do_GET(self):  # noqa: N802
                self.handle_one("GET")

            def do_POST(self):  # noqa: N802
                self.handle_one("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        return self

    def stop(self):
        self.httpd.shutdown()

    def state(self, member=True, portal=True, pid=True, sso=True, origins=None):
        """A Playwright storage_state as sign-in leaves it."""
        cookies = []
        if sso:
            cookies.append({"name": SSO_COOKIE, "value": "ok", "domain": "127.0.0.1", "path": "/",
                            "expires": -1, "httpOnly": True, "secure": False, "sameSite": "None"})
        if portal:
            cookies.append({"name": PORTAL_COOKIE, "value": "ok", "domain": "127.0.0.1", "path": "/",
                            "expires": -1, "httpOnly": True, "secure": False, "sameSite": "Lax"})
        if member:
            self.member_sessions.add("s0")
            cookies.append({"name": MEMBER_COOKIE, "value": "s0", "domain": "127.0.0.1", "path": "/",
                            "expires": time.time() + 86400 * 20, "httpOnly": True, "secure": False,
                            "sameSite": "Lax"})
        if pid:
            cookies.append({"name": "pid", "value": PACKAGE, "domain": "127.0.0.1", "path": "/",
                            "expires": time.time() + 86400, "httpOnly": False, "secure": False, "sameSite": "Lax"})
        return {"cookies": cookies, "origins": origins or []}

    def paths(self, prefix=""):
        return [(m, p) for m, p, _q, _h in self.requests if p.startswith(prefix)]
