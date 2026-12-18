"""0.3.0 app-to-app API: bearer token only, only app jobs visible to it, segments never merged, text forgotten when
the job ends, results only from the worker that holds the job. Needs fastapi + httpx2 (and ffmpeg for the WAV
fixture). Run: python tests/test_app_api.py"""
import json, os, sys, tempfile, time
os.environ["ECHO_VC_DATA"] = DATA = tempfile.mkdtemp()
os.environ["ECHO_VC_WORKER_TOKEN"] = TOKEN = "test-token-0123456789abcdef0123456789"   # fake, guard:allow gitleaks:allow
os.environ["ECHO_VC_APP_TOKEN"] = APP = "app-token-0123456789abcdef0123456789xx"     # fake, guard:allow gitleaks:allow
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
from fastapi.testclient import TestClient
import echo_vc as s

ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

c = TestClient(s.app)
H = {"X-Echo-VC": "1", "host": "localhost"}
A = {"Authorization": f"Bearer {APP}", "host": "echo-vc"}     # a docker-network name, not in ALLOWED_HOSTS
W = {"X-Worker-Token": TOKEN}
PW = "correct horse battery"
c.post("/api/setup", json={"user": "admin", "password": PW, "password2": PW}, headers=H)

# a ready voice (made directly: the clip/transcribe flow is covered by test_server.py)
def voice(name):
    v = c.post("/api/voices", json={"name": name, "consent": True}, headers=H).json()
    sv = s.voices[v["id"]]
    sv.update(state="ready", ref={"sha256": "a" * 64, "text": "Hello there.", "clip": "x", "start": 0, "end": 8})
    s.save_voice(sv)
    return v["id"]
VID, V2 = voice("Narrator"), voice("Other")

# ---------- guard ----------
check("no token -> 401", c.get("/api/app/voices", headers={"host": "echo-vc"}).status_code == 401)
check("wrong token -> 401", c.get("/api/app/voices", headers={"Authorization": "Bearer nope", "host": "echo-vc"}).status_code == 401)
check("signed-in owner without the token can't use it", c.get("/api/app/voices", headers=H).status_code == 401)
check("token works from a docker-network host name", c.get("/api/app/voices", headers=A).status_code == 200)
check("token does not open the owner's API", c.get("/api/jobs", headers={**A, "host": "localhost"}).status_code in (401, 403)
      if not c.cookies else TestClient(s.app).get("/api/jobs", headers={**A, "host": "localhost"}).status_code == 401)
check("lookalike prefix is not the app API", TestClient(s.app).get("/api/appx/voices", headers={**A, "host": "localhost"}).status_code == 401)
check("path tricks refused (normalised to the owner API, which refuses the token)", c.get("/api/app/../jobs", headers=A).status_code in (400, 401, 404, 421))
old = s.APP_TOKEN; s.APP_TOKEN = ""
check("API off when no token is set -> 404", c.get("/api/app/voices", headers=A).status_code == 404)
s.APP_TOKEN = old

# ---------- voices ----------
vs = c.get("/api/app/voices", headers=A).json()
check("ready voices listed with moods", {v["id"] for v in vs} == {VID, V2} and all(v["moods"] == ["calm"] for v in vs))
s.APP_VOICES.add(VID)
check("ECHO_VC_APP_VOICES limits the voices", [v["id"] for v in c.get("/api/app/voices", headers=A).json()] == [VID]
      and c.post("/api/app/speak", json={"voice": V2, "segments": [{"id": "a", "text": "Hi."}]}, headers=A).status_code == 404)
s.APP_VOICES.clear()

# ---------- speak ----------
segs = [{"id": "p1", "text": "In the beginning was the Word. And the Word was with God."},
        {"id": "q1", "text": "Jesus said, it is written.", "pause": "s"},
        {"id": "p2", "text": "That settles it. [pause 2s]"}]
r = c.post("/api/app/speak", json={"voice": VID, "name": "Lesson 1", "segments": segs}, headers=A)
J = r.json()["id"]
ch = json.load(open(f"{DATA}/jobs/{J}/chunks.json"))["chunks"]
check("speak -> app job, flac, ready", r.status_code == 200 and s.jobs[J]["app"] and s.jobs[J]["format"] == "flac" and r.json()["status"] == "ready")
check("a piece never crosses a segment", [c_["segment"] for c_ in ch] == ["p1", "q1", "p2"] and ch[1]["text"] == "Jesus said, it is written.")
check("segment pause honoured; tags become mood/gap", ch[1]["pause"] == "s" and ch[2]["mood"] == "calm" and ch[2]["gap"] == 2.0)
check("a mood the voice has no recording for -> 400", c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "[excited] Wow."}]}, headers=A).status_code == 400)
check("no text.txt kept for app jobs", not os.path.exists(f"{DATA}/jobs/{J}/text.txt"))
check("bad segment id -> 400", c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a b/..", "text": "Hi."}]}, headers=A).status_code == 400)
check("text over the cap -> 400", c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "word " * 13000}]}, headers=A).status_code == 400)
check("empty -> 400", c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "  "}]}, headers=A).status_code == 400)
J2 = c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "Two."}]}, headers=A).json()["id"]
check("third waiting app job -> 429", c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "Three."}]}, headers=A).status_code == 429)

# the owner's own job is invisible to the app
U = c.post("/api/jobs/speak", json={"voice": VID, "text": "My own private note."}, headers=H).json()["id"]
check("owner's job: 404 on every app route", all(x == 404 for x in (
    c.get(f"/api/app/jobs/{U}", headers=A).status_code, c.get(f"/api/app/jobs/{U}/audio", headers=A).status_code,
    c.get(f"/api/app/jobs/{U}/timings", headers=A).status_code, c.delete(f"/api/app/jobs/{U}", headers=A).status_code)))
check("owner's job untouched", U in s.jobs)
check("audio before done -> 409", c.get(f"/api/app/jobs/{J}/audio", headers=A).status_code == 409)

# ---------- worker ----------
s.jobs[U]["created"] = time.time() + 999          # let the app jobs go first
nxt = c.post("/api/worker/next", headers=W).json()["job"]
check("worker gets the app flag and flac", nxt["id"] == J and nxt["app"] is True and nxt["format"] == "flac")
att = nxt["attempt"]
check("app-audio needs the right attempt", c.post(f"/api/worker/jobs/{J}/app-audio", params={"attempt": att + 1}, content=b"fLaC....", headers=W).status_code == 409)
check("app-audio refuses a non-FLAC", c.post(f"/api/worker/jobs/{J}/app-audio", params={"attempt": att}, content=b"RIFF....", headers=W).status_code == 400)
check("app-audio refused for a job not claimed", c.post(f"/api/worker/jobs/{J2}/app-audio", params={"attempt": 1}, content=b"fLaC", headers=W).status_code == 409)
check("timings must match the pieces", c.post(f"/api/worker/jobs/{J}/app-timings", params={"attempt": att},
      content=json.dumps([{"i": 0, "start": 0, "end": 1}]), headers=W).status_code == 400)
check("result before the uploads -> 400", c.post(f"/api/worker/jobs/{J}/result", data={"attempt": att, "saved": "x"}, headers=W).status_code == 400)
tm = [{"i": 0, "start": 0, "end": 3.2}, {"i": 1, "start": 3.35, "end": 5.0}, {"i": 2, "start": 5.6, "end": 7.1}]
check("timings accepted", c.post(f"/api/worker/jobs/{J}/app-timings", params={"attempt": att}, content=json.dumps(tm), headers=W).status_code == 200)
check("audio accepted", c.post(f"/api/worker/jobs/{J}/app-audio", params={"attempt": att}, content=b"fLaC" + b"\0" * 100, headers=W).status_code == 200)
check("result -> done", c.post(f"/api/worker/jobs/{J}/result", data={"attempt": att, "saved": "sent to the app", "seconds": 9.1}, headers=W).status_code == 200)
st = c.get(f"/api/app/jobs/{J}", headers=A).json()
check("status done, ready for the app", st["status"] == "done" and st["stage"] == "Ready for the app" and st["seconds"] == 9.1)
check("text forgotten when done", not os.path.exists(f"{DATA}/jobs/{J}/chunks.json"))
t = c.get(f"/api/app/jobs/{J}/timings", headers=A).json()
check("timings carry segment, text and times", [x["segment"] for x in t] == ["p1", "q1", "p2"] and t[1]["text"] == "Jesus said, it is written." and t[2]["end"] == 7.1)
a = c.get(f"/api/app/jobs/{J}/audio", headers=A)
check("audio served as FLAC", a.status_code == 200 and a.content[:4] == b"fLaC" and a.headers["content-type"] == "audio/flac")
check("owner can't run an app job again", c.post(f"/api/jobs/{J}/rerun", headers=H).status_code == 409)

# failed / cancelled / expired
with s.lock:
    s.fail_locked(s.jobs[J2], "test")
check("failed app job forgets its text", not os.path.exists(f"{DATA}/jobs/{J2}/chunks.json"))
J3 = c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "Cancel me."}]}, headers=A).json()["id"]
check("DELETE cancels and removes a waiting job", c.delete(f"/api/app/jobs/{J3}", headers=A).status_code == 200
      and J3 not in s.jobs and not os.path.exists(f"{DATA}/jobs/{J3}"))
check("DELETE removes a finished job and its audio", c.delete(f"/api/app/jobs/{J}", headers=A).status_code == 200 and not os.path.exists(f"{DATA}/jobs/{J}"))
s.jobs[J2]["finished"] = time.time() - (s.APP_KEEP_HOURS * 3600 + 60)
s.housekeeping()
check(f"app jobs gone after {s.APP_KEEP_HOURS} h", J2 not in s.jobs and not os.path.exists(f"{DATA}/jobs/{J2}"))
check("the owner's job is still there", U in s.jobs)


# audit fixes: unstarted app jobs fail (text forgotten); a re-claim clears an earlier attempt's uploads; held cap
J4 = c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "Never started."}]}, headers=A).json()["id"]
s.jobs[J4]["created"] = time.time() - (s.APP_KEEP_HOURS * 3600 + 60)
s.housekeeping()
check("an app job never started fails and forgets its text", s.jobs[J4]["status"] == "failed" and not os.path.exists(f"{DATA}/jobs/{J4}/chunks.json"))
J5 = c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "Claim me twice."}]}, headers=A).json()["id"]
open(f"{DATA}/jobs/{J5}/result.flac", "wb").write(b"fLaC old")
open(f"{DATA}/jobs/{J5}/timings.json", "w").write("[]")
s.jobs[U]["created"] = time.time() + 9999
nx = c.post("/api/worker/next", headers=W).json()["job"]
check("a claim clears an earlier attempt's audio and timings", nx["id"] == J5 and not os.path.exists(f"{DATA}/jobs/{J5}/result.flac")
      and not os.path.exists(f"{DATA}/jobs/{J5}/timings.json"))
with s.lock:
    s.fail_locked(s.jobs[J5], "test")
for n in range(s.MAX_APP_HELD):
    jid = s.new_id(); s.jobs[jid] = {**s.jobs[J4], "id": jid, "status": "done", "finished": time.time()}
check("too many uncollected finished app jobs -> 429", c.post("/api/app/speak", json={"voice": VID, "segments": [{"id": "a", "text": "More."}]}, headers=A).status_code == 429)
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
