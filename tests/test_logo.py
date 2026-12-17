# App logo (0.2.1): served without a login (the sign-in page shows it), as an image, with no active content.
import os, sys, tempfile, re
os.environ["ECHO_VC_DATA"] = tempfile.mkdtemp()
os.environ["ECHO_VC_WORKER_TOKEN"] = "test-token-0123456789abcdef0123456789"   # fake, guard:allow gitleaks:allow
APP = os.path.join(os.path.dirname(__file__), "..", "app"); sys.path.insert(0, APP)
from fastapi.testclient import TestClient
import echo_vc as s
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)
anon = TestClient(s.app, follow_redirects=False)
H = {"host": "localhost"}
r = anon.get("/logo.svg", headers=H)
check("logo.svg without a login: 200 image/svg+xml", r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml"))
check("logo.svg has no script, links or handlers", not re.search(r"<script|foreignObject|href=|@import|\son[a-z]+=", r.text, re.I))
r = anon.get("/apple-touch-icon.png", headers=H)
check("apple-touch-icon.png without a login: 200 PNG 180x180", r.status_code == 200 and r.content[1:4] == b"PNG"
      and int.from_bytes(r.content[16:20], "big") == 180 and int.from_bytes(r.content[20:24], "big") == 180)
for page in [p for p in os.listdir(os.path.join(APP, "static")) if p.endswith(".html")]:
    html = open(os.path.join(APP, "static", page), encoding="utf-8").read()
    check(f"{page} links the tab icon", '<link rel="icon" type="image/svg+xml" href="logo.svg">' in html)
check("other static files still need a login", anon.get("/index.html", headers=H).status_code in (302, 303, 307, 401))
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
