"""Login tests (from Splitarr's login, audited 2026-12-09). Run: python tests/test_login.py (needs fastapi + httpx2)."""
import os, sys, json, stat, subprocess, tempfile
os.environ["ECHO_VC_DATA"] = tempfile.mkdtemp()
os.environ["ECHO_VC_WORKER_TOKEN"] = "test-token-0123456789abcdef0123456789"   # fake, guard:allow gitleaks:allow
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)
from fastapi.testclient import TestClient
import echo_vc as s

ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)
H = {"X-Echo-VC": "1", "host": "localhost"}
PW = "correct horse battery"
def client():
    return TestClient(s.app, follow_redirects=False)
anon = client()

# Lead A (audit 2026-12-09): a client with only the CSRF header (no login) must not read or change jobs
jid = "ab" * 16   # any id: the sign-in check comes before the job lookup
check("anonymous GET /api/jobs -> 401", anon.get("/api/jobs", headers=H).status_code == 401)
check("anonymous POST /api/jobs -> 401", anon.post("/api/jobs/speak", json={"voice": "0"*32, "text": "hi"}, headers=H).status_code == 401)
check("anonymous rerun -> 401", anon.post(f"/api/jobs/{jid}/rerun", headers=H).status_code == 401)
check("anonymous DELETE -> 401", anon.delete(f"/api/jobs/{jid}", headers=H).status_code == 401)

# first start: every page leads to "create admin login"
r = anon.get("/", headers=H)
check("no login yet: / -> /setup", r.status_code == 303 and r.headers["location"] == "/setup")
check("no login yet: history page -> /setup", anon.get("/history.html", headers=H).headers.get("location") == "/setup")
check("no login yet: /login -> /setup", anon.get("/login", headers=H).headers.get("location") == "/setup")
check("/setup page shown", anon.get("/setup", headers=H).status_code == 200)
check("style + fonts public", anon.get("/style.css", headers=H).status_code == 200
      and anon.get("/fonts/montserrat-latin.woff2", headers=H).status_code == 200)
st = anon.get("/api/status", headers=H)
check("anonymous status: version only", st.status_code == 200 and set(st.json()) == {"version"})
cred = {"user": "admin", "password": PW, "password2": PW}
check("setup under unknown host -> 421", anon.post("/api/setup", json=cred, headers={**H, "host": "evil.example"}).status_code == 421)
check("setup without X-Echo-VC -> 403", anon.post("/api/setup", json=cred, headers={"host": "localhost"}).status_code == 403)
check("setup short password -> 400", anon.post("/api/setup", json={**cred, "password": "short", "password2": "short"}, headers=H).status_code == 400)
check("setup passwords differ -> 400", anon.post("/api/setup", json={**cred, "password2": PW + "x"}, headers=H).status_code == 400)
check("setup bad user name -> 400", anon.post("/api/setup", json={**cred, "user": "a b<"}, headers=H).status_code == 400)
check("oversized setup form -> 413", anon.post("/api/setup", content=b"x" * (70 * 1024), headers={**H, "content-type": "application/json"}).status_code == 413)
check("still no login file", not s.LOGIN_FILE.exists())

# the first visitor creates the login
admin = client()
r = admin.post("/api/setup", json=cred, headers=H)
sc = r.headers.get("set-cookie", "").lower()
check("setup -> 200 + session cookie", r.status_code == 200 and s.COOKIE in sc)
check("cookie HttpOnly + SameSite=strict", "httponly" in sc and "samesite=strict" in sc)
check("cookie not Secure over plain http", "secure" not in sc.replace("samesite", ""))
data = json.loads(s.LOGIN_FILE.read_text())
check("password stored only as PBKDF2 hash", PW not in s.LOGIN_FILE.read_text() and data["pw_hash"].startswith("pbkdf2_sha256$"))
check("login file is 0600", os.name != "posix" or stat.S_IMODE(os.stat(s.LOGIN_FILE).st_mode) == 0o600)
check("second setup refused (first wins) -> 409", anon.post("/api/setup", json={**cred, "user": "evil"}, headers=H).status_code == 409
      and json.loads(s.LOGIN_FILE.read_text())["user"] == "admin")
check("create_login a second time -> None", s.create_login("evil", PW) is None)
check("no temp files left", not list(s.DATA.glob(".login-*")))
check("signed in: GET /api/jobs -> 200", admin.get("/api/jobs", headers=H).status_code == 200)
check("signed in: status shows worker", "worker" in admin.get("/api/status", headers=H).json())
check("signed in: / -> 200", admin.get("/", headers=H).status_code == 200)
check("login exists: / -> /login", anon.get("/", headers=H).headers.get("location") == "/login")
check("login exists: /setup -> /login", anon.get("/setup", headers=H).headers.get("location") == "/login")
check("anonymous still 401 after setup", anon.get("/api/jobs", headers=H).status_code == 401)

# forged or tampered cookies
bad = s.make_session("admin", "00" * 32)
check("cookie signed with another key -> 401", client().get("/api/jobs", headers=H, cookies={s.COOKIE: bad}).status_code == 401)
key = data["session_key"]
check("cookie for another user -> 401", client().get("/api/jobs", headers=H, cookies={s.COOKIE: s.make_session("evil", key)}).status_code == 401)
check("expired cookie -> 401", client().get("/api/jobs", headers=H, cookies={s.COOKIE: s.make_session("admin", key, days=-1)}).status_code == 401)
check("garbage cookie -> 401", client().get("/api/jobs", headers=H, cookies={s.COOKIE: "%%%"}).status_code == 401)

# sign in
u = client()
check("wrong password -> 401", u.post("/api/login", json={"user": "admin", "password": "nope"}, headers=H).status_code == 401)
check("wrong user -> 401", u.post("/api/login", json={"user": "root", "password": PW}, headers=H).status_code == 401)
r = u.post("/api/login", json={"user": "admin", "password": PW}, headers=H)
check("right password -> 200", r.status_code == 200 and u.get("/api/jobs", headers=H).status_code == 200)
# X-Forwarded-Proto is believed only from ECHO_VC_TRUSTED_PROXIES (Codex review 2026-12-09): any client can send it
import ipaddress
parse = getattr(s, "parse_networks", None)
def secure_flag(peer, proto="https"):
    r = TestClient(s.app, follow_redirects=False, client=(peer, 50000)).post(
        "/api/login", json={"user": "admin", "password": PW}, headers={**H, "x-forwarded-proto": proto})
    return r.status_code == 200 and "; secure" in r.headers.get("set-cookie", "").lower()
check("trusted proxies default none", getattr(s, "TRUSTED_PROXIES", None) == [])
check("untrusted peer + X-Forwarded-Proto: https -> no Secure", not secure_flag("203.0.113.7"))
check("parse IPs and CIDRs", parse is not None and parse("192.0.2.10, 198.51.100.0/24") ==
      [ipaddress.ip_network("192.0.2.10/32"), ipaddress.ip_network("198.51.100.0/24")])
check("parse refuses junk", parse is not None and parse("nonsense, 300.1.1.1, 10.0.0.0/33, ,example.org, 192.0.2.1") ==
      [ipaddress.ip_network("192.0.2.1/32")])
check("parse empty -> none", parse is not None and parse("") == [])
if parse:
    s.TRUSTED_PROXIES = parse("192.0.2.10, 198.51.100.0/24")
    check("trusted proxy IP -> Secure", secure_flag("192.0.2.10"))
    check("trusted proxy network -> Secure", secure_flag("198.51.100.77"))
    check("IPv4-mapped IPv6 peer counts as IPv4", secure_flag("::ffff:192.0.2.10"))
    check("peer outside the list -> no Secure", not secure_flag("192.0.2.11"))
    check("trusted proxy saying http -> no Secure", not secure_flag("192.0.2.10", "http"))
    s.TRUSTED_PROXIES = []
check("oversized login form -> 413", anon.post("/api/login", content=b"x" * (70 * 1024), headers={**H, "content-type": "application/json"}).status_code == 413)
s.fails.clear()
codes = [anon.post("/api/login", json={"user": "admin", "password": f"wrong{i}"}, headers=H).status_code for i in range(s.MAX_FAILS)]
check("10 wrong sign-ins -> 401 each", codes == [401] * s.MAX_FAILS)
check("11th attempt blocked even with the right password -> 429",
      anon.post("/api/login", json={"user": "admin", "password": PW}, headers=H).status_code == 429)
s.fails.clear()

# sign out ends every session
check("anonymous logout -> 401", anon.post("/api/logout", headers=H).status_code == 401)
old = admin.cookies.get(s.COOKIE)
check("logout -> 200", admin.post("/api/logout", headers=H).status_code == 200)
check("old cookie no longer works", client().get("/api/jobs", headers=H, cookies={s.COOKIE: old}).status_code == 401)
check("other browser signed out too", u.get("/api/jobs", headers=H).status_code == 401)

# worker API keeps its token, no login needed
check("worker route with token, no login -> 200", anon.post("/api/worker/next", headers={"X-Worker-Token": "test-token-0123456789abcdef0123456789"}).status_code == 200)   # fake, guard:allow gitleaks:allow
check("worker route without token -> 401", anon.post("/api/worker/next").status_code == 401)

# a damaged login file fails closed
s.LOGIN_FILE.write_text("{broken")
try:
    code = client().post("/api/setup", json=cred, headers=H).status_code
except Exception:
    code = 500
check("damaged login file: setup refused", code >= 500 and s.LOGIN_FILE.read_text() == "{broken")

# reset-login command
r = subprocess.run([sys.executable, os.path.join(APP, "echo_vc.py"), "reset-login"], capture_output=True, text=True, timeout=60)
check("reset-login removes the login", r.returncode == 0 and not s.LOGIN_FILE.exists())
check("after reset: / -> /setup", anon.get("/", headers=H).headers.get("location") == "/setup")
r = subprocess.run([sys.executable, os.path.join(APP, "echo_vc.py")], capture_output=True, text=True, timeout=60)
check("unknown command -> usage, exit != 0", r.returncode != 0 and "reset-login" in r.stderr)
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
