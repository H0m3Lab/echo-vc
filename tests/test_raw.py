"""Raw requests to a real server (no client that tidies the path): "/fonts/../index.html" and friends never serve a
page or an upload route without a login. Run: python tests/test_raw.py (needs fastapi, uvicorn, ffmpeg not needed)."""
import os, socket, sys, tempfile, threading, time
os.environ["ECHO_VC_DATA"] = tempfile.mkdtemp()
os.environ["ECHO_VC_WORKER_TOKEN"] = TOKEN = "test-token-0123456789abcdef0123456789"   # fake, guard:allow gitleaks:allow
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import echo_vc as s
import uvicorn

ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

port = (lambda so: (so.bind(("127.0.0.1", 0)), so.getsockname()[1], so.close())[1])(socket.socket())
server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=port, log_level="error", proxy_headers=False))
threading.Thread(target=server.run, daemon=True).start()
for _ in range(50):
    if server.started:
        break
    time.sleep(0.1)

def raw(method, path, extra=b"", body=b""):
    so = socket.create_connection(("127.0.0.1", port))
    so.sendall(method + b" " + path + b" HTTP/1.1\r\nHost: localhost\r\n" + extra + b"Connection: close\r\n\r\n" + body)
    so.settimeout(5)
    try:
        d = so.recv(200)
    except ConnectionError:
        d = b"connection closed"
    so.close()
    return d.split(b"\r\n")[0].decode()

for p in [b"/fonts/../index.html", b"/fonts/%2e%2e/index.html", b"/fonts/..%2findex.html", b"/fonts/../voices.html",
          b"/fonts/..\\index.html", b"//index.html", b"/./index.html", b"/fonts/../api/voices"]:
    line = raw(b"GET", p)
    check(f"GET {p.decode()} without login -> not 200 ({line})", " 200 " not in line)
line = raw(b"GET", b"/api/worker/../../index.html", b"X-Worker-Token: " + TOKEN.encode() + b"\r\n")
check(f"worker token + ../ never serves a page ({line})", " 200 " not in line)
line = raw(b"POST", b"/api/voices/" + b"a" * 32 + b"/clips", b"X-Echo-VC: 1\r\nContent-Length: 104857600\r\n")
check(f"100 MB upload without login -> 401 before any body ({line})", " 401 " in line)
line = raw(b"POST", b"/api/worker/jobs/" + b"a" * 32 + b"/preview?attempt=1", b"Content-Length: 1000000\r\n")
check(f"worker upload without token -> 401 ({line})", " 401 " in line)
check("style sheet still public", " 200 " in raw(b"GET", b"/style.css"))
server.should_exit = True
time.sleep(0.5)
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
