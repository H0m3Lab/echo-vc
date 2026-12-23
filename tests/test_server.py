"""Server security + flow tests. Needs fastapi, httpx2 and ffmpeg/ffprobe on PATH (run inside the Docker image:
see CLAUDE.md). Run: python tests/test_server.py"""
import json, os, subprocess, sys, tempfile, time
os.environ["ECHO_VC_DATA"] = DATA = tempfile.mkdtemp()
os.environ["ECHO_VC_ALLOWED_HOSTS"] = "voice.example.org"
os.environ["ECHO_VC_WORKER_TOKEN"] = TOKEN = "test-token-0123456789abcdef0123456789"   # fake, guard:allow gitleaks:allow
os.environ["ECHO_VC_MAX_UPLOAD_MB"] = "3"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
from fastapi.testclient import TestClient
import echo_vc as s
import chunker

ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

T = tempfile.mkdtemp()
def ff(*args, out):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args, out], check=True)
    return open(out, "rb").read()
# "speech-like" test audio: tone bursts with pauses (silencedetect finds the pauses)
SPEECH = ff("-f", "lavfi", "-i", "sine=frequency=220:duration=20", "-af",
            "volume='if(lt(mod(t,4),3),0.5,0)':eval=frame", "-ar", "44100", "-c:a", "libmp3lame", out=f"{T}/speech.mp3")
SILENT = ff("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "10", out=f"{T}/silent.wav")
SHORT = ff("-f", "lavfi", "-i", "sine=frequency=300:duration=2", out=f"{T}/short.wav")
BIG = os.urandom(4 << 20)
open(f"{T}/hls.m3u8", "w").write(f"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nfile://{DATA}/login.json\n#EXT-X-ENDLIST\n")
open(f"{T}/concat.txt", "w").write(f"ffconcat version 1.0\nfile '{T}/speech.mp3'\n")

c = TestClient(s.app)
H = {"X-Echo-VC": "1", "host": "localhost"}
W = {"X-Worker-Token": TOKEN}
PW = "correct horse battery"

# ---------- guard + login ----------
check("before setup: API needs sign-in", c.get("/api/voices", headers=H).status_code == 401)
check("unsigned 3 MB upload -> 401 (body never read)",
      c.post(f"/api/voices/{'a'*32}/clips", content=BIG[:3 << 20], headers=H).status_code == 401)
check("setup", c.post("/api/setup", json={"user": "admin", "password": PW, "password2": PW}, headers=H).status_code == 200)
check("second setup refused", c.post("/api/setup", json={"user": "x", "password": PW, "password2": PW}, headers=H).status_code == 409)
check("evil host -> 421", c.get("/api/voices", headers={"host": "evil.example"}).status_code == 421)
check("allowed name -> 200", c.get("/api/voices", headers={"host": "voice.example.org"}).status_code == 200)
check("POST without X-Echo-VC -> 403", c.post("/api/voices", json={"name": "a", "consent": True}, headers={"host": "localhost"}).status_code == 403)
check("login body over 64 KB -> 413", c.post("/api/logout", content=b"x" * (70 << 10), headers=H).status_code == 413)
check("speak text route allows ~1 MB", c.post("/api/jobs/speak", content=b"{" + b" " * (900 << 10) + b"}",
                                             headers={**H, "Content-Type": "application/json"}).status_code in (400, 422))
check("chunked body refused", c.post("/api/voices", content=iter([b'{"name":"a"}']), headers=H).status_code == 411)
check("no docs routes", c.get("/docs", headers=H).status_code == 404 and c.get("/openapi.json", headers=H).status_code == 404)
check("status public: version only", set(TestClient(s.app).get("/api/status", headers={"host": "localhost"}).json()) == {"version"})
check("worker API: bad token -> 401", c.post("/api/worker/next", headers={"X-Worker-Token": "nope"}).status_code == 401)

# ---------- voices ----------
check("voice needs consent", c.post("/api/voices", json={"name": "Me", "consent": False}, headers=H).status_code == 400)
check("voice needs a name", c.post("/api/voices", json={"name": "  ", "consent": True}, headers=H).status_code == 400)
v = c.post("/api/voices", json={"name": "My‮voice\x07", "consent": True}, headers=H).json()
VID = v["id"]
check("voice id is uuid4 hex, name made one plain line", s.ID.match(VID) and v["name"] == "Myvoice" and v["state"] == "empty")
check("consent stored with text + time", v["consent"]["text"] == s.CONSENT and v["consent"]["at"] > 0)
def up(vid, data, name="clip.mp3"):
    return c.post(f"/api/voices/{vid}/clips", content=data, headers={**H, "X-File-Name": name})
check("bad voice id in path -> 404", up("ZZ" * 16, SPEECH).status_code in (404, 413) and up("a" * 31, SPEECH).status_code in (404, 413))
check("non-audio refused", up(VID, b"hello this is not audio" * 100).status_code == 400)
check("silent recording refused", up(VID, SILENT, "silent.wav").status_code == 400)
check("too-short recording refused", up(VID, SHORT, "s.wav").status_code == 400)
check("HLS playlist pointing at login.json refused", up(VID, open(f"{T}/hls.m3u8", "rb").read(), "x.m3u8").status_code == 400)
check("ffconcat list refused", up(VID, open(f"{T}/concat.txt", "rb").read(), "x.txt").status_code == 400)
check("over the upload limit -> 413", up(VID, BIG).status_code == 413)
r = c.post(f"/api/voices/{VID}/clips", content=SPEECH, headers={**H, "X-File-Name": "%2E%2E%5Cevil%E2%80%AE name.mp3",
                                                               "Content-Length": str(len(SPEECH) + 10)})
check("body shorter than Content-Length refused", r.status_code in (400, 413) or r.status_code >= 400)
r = up(VID, SPEECH, "%2E%2E%5Cevil%E2%80%AE name.mp3")
v = r.json()
check("good recording accepted -> preparing", r.status_code == 200 and v["state"] == "preparing" and len(v["clips"]) == 1, )
check("upload name kept only as a label", v["clips"][0]["name"] == "..\\evil name")
files = sorted(os.listdir(f"{DATA}/voices/{VID}"))
check("files named by the server only", all(f.startswith(("orig-", "clip-", "ref.wav", "voice.json")) for f in files) and "ref.wav" in files)
ref = v["ref"]
check("reference part 3-15.5 s", ref and 3 <= ref["end"] - ref["start"] <= 15.5)
check("reference audio only when signed in", TestClient(s.app).get(f"/api/voices/{VID}/reference.wav", headers={"host": "localhost"}).status_code == 401
      and c.get(f"/api/voices/{VID}/reference.wav", headers=H).status_code == 200)
check("speak refused while voice is preparing", c.post("/api/jobs/speak", json={"voice": VID, "text": "Hi there."}, headers=H).status_code == 409)

# worker writes down the reference
r = c.post("/api/worker/next", headers=W).json()
job = r["job"]
check("transcribe job first, keep_voices lists the voice", job and job["kind"] == "transcribe" and r["keep_voices"] == [s.voices[VID]["ref"]["sha256"]])
check("worker input = ref.wav", c.get(f"/api/worker/jobs/{job['id']}/input", params={"attempt": job["attempt"]}, headers=W).content[:4] == b"RIFF")
check("stale attempt -> 409", c.post(f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"] + 1, "text": "x"}, headers=W).status_code == 409)
check("result accepted", c.post(f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"], "text": "Hello, this is me."}, headers=W).status_code == 200)
v = c.get("/api/voices", headers=H).json()[0]
check("voice ready with the written-down words", v["state"] == "ready" and v["ref"]["text"] == "Hello, this is me.")
check("owner can correct the words", c.patch(f"/api/voices/{VID}", json={"ref_text": "Hello, this is really me."}, headers=H).json()["ref"]["text"] == "Hello, this is really me.")

# ---------- speak + worker protocol ----------
text = "First sentence here. " * 40 + "\n\nA new paragraph starts. It has two sentences."
r = c.post("/api/jobs/speak", json={"voice": VID, "text": text, "format": "mp3"}, headers=H)
SJ = r.json()
check("speak job made, chunks counted", r.status_code == 200 and SJ["total"] >= 3 and "lease" not in SJ and "ref_text" not in SJ)
check("bad format refused", c.post("/api/jobs/speak", json={"voice": VID, "text": "x", "format": "exe"}, headers=H).status_code == 400)
check("too-long text refused", c.post("/api/jobs/speak", json={"voice": VID, "text": "a " * 160_001}, headers=H).status_code in (400, 413))
check("voice in use can't be deleted", c.delete(f"/api/voices/{VID}", headers=H).status_code == 409)
job = c.post("/api/worker/next", headers=W).json()["job"]
check("worker gets speak job with seed + words", job["id"] == SJ["id"] and isinstance(job["seed"], int) and job["ref_text"] == "Hello, this is really me.")
vo = c.get(f"/api/worker/jobs/{job['id']}/voice", params={"attempt": job["attempt"]}, headers=W)
import hashlib
check("worker voice fetch tied to the job, hash matches", vo.status_code == 200 and hashlib.sha256(vo.content).hexdigest() == job["voice_hash"])
check("voice fetch with wrong attempt -> 409", c.get(f"/api/worker/jobs/{job['id']}/voice", params={"attempt": 99}, headers=W).status_code == 409)
check("worker can't fetch other ids", c.get(f"/api/worker/jobs/{'f'*32}/voice", params={"attempt": 1}, headers=W).status_code == 404)
# lease lost 5 times, but each claim finished more pieces: never fails
for n in range(1, 6):
    c.post(f"/api/worker/jobs/{job['id']}/progress", data={"attempt": job["attempt"], "done": n, "model": "qwen3-tts-1.7b"}, headers=W)
    s.jobs[job["id"]]["lease"] = time.time() - 1
    s.housekeeping()
    job = c.post("/api/worker/next", headers=W).json()["job"]
check("5 lost leases with progress: still running, model kept", job and job["id"] == SJ["id"] and job["model"] == "qwen3-tts-1.7b")
for n in range(s.MAX_ATTEMPTS):   # now lost leases without progress
    s.jobs[job["id"]]["lease"] = time.time() - 1
    s.housekeeping()
    j2 = c.post("/api/worker/next", headers=W).json()["job"]
    job = j2 or job
check("lost leases without progress: fails after MAX_ATTEMPTS", s.jobs[SJ["id"]]["status"] == "failed")
r = c.post(f"/api/jobs/{SJ['id']}/rerun", headers=H)
check("Run again makes a new speak job with the same text", r.status_code == 200 and r.json()["chars"] == SJ["chars"])
s.jobs[SJ["id"]]["best_done"], _bd = 0, s.jobs[SJ["id"]]["best_done"]
_r0 = c.post(f"/api/jobs/{SJ['id']}/rerun", headers=H).json()["id"]
check("Run again with nothing made yet: the worker picks the model", _bd > 0 and s.jobs[_r0]["model"] is None and c.delete(f"/api/jobs/{_r0}", headers=H).status_code == 200)
s.jobs[SJ["id"]]["best_done"] = _bd
check("Run again keeps seed and model, so finished parts are reused", r.json()["id"] != SJ["id"] and all(
      s.jobs[r.json()["id"]][k] == s.jobs[SJ["id"]][k] for k in ("seed", "model")) and s.jobs[SJ["id"]]["model"] == "qwen3-tts-1.7b")
job = c.post("/api/worker/next", headers=W).json()["job"]
c.post(f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"], "saved": "Echo-VC/My voice - First.mp3", "seconds": "61.2", "model": "qwen3-tts-1.7b"}, headers=W)
check("done with file name + seconds", s.jobs[job["id"]]["status"] == "done" and s.jobs[job["id"]]["seconds"] == 61.2)

# ---------- try sample ----------
TJ = c.post("/api/jobs/try", json={"voice": VID}, headers=H).json()
job = c.post("/api/worker/next", headers=W).json()["job"]
check("try job handed out", job["id"] == TJ["id"])
check("result before sample refused", c.post(f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"]}, headers=W).status_code == 400)
check("non-MP3 sample refused", c.post(f"/api/worker/jobs/{job['id']}/preview", params={"attempt": job["attempt"]}, content=b"<html>", headers=W).status_code == 400)
mp3 = SPEECH[:200_000]
check("sample upload", c.post(f"/api/worker/jobs/{job['id']}/preview", params={"attempt": job["attempt"]}, content=mp3, headers=W).status_code == 200)
c.post(f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"]}, headers=W)
check("sample playable when signed in only", c.get(f"/api/jobs/{TJ['id']}/preview", headers=H).status_code == 200
      and TestClient(s.app).get(f"/api/jobs/{TJ['id']}/preview", headers={"host": "localhost"}).status_code == 401)

# ---------- convert ----------
def conv(data, fmt="mp3"):
    return c.post(f"/api/jobs/convert?voice={VID}&format={fmt}", content=data, headers={**H, "X-File-Name": "talk.mp3"})
check("convert: playlist refused", conv(open(f"{T}/hls.m3u8", "rb").read()).status_code == 400)
check("convert: unknown voice", c.post(f"/api/jobs/convert?voice={'0'*32}", content=SPEECH, headers=H).status_code == 404)
CJ = conv(SPEECH).json()
check("convert job made from upload name", CJ.get("title") == "talk" and os.path.exists(f"{DATA}/jobs/{CJ['id']}/input.wav"))
check("no leftover temp uploads", os.listdir(f"{DATA}/tmp") == [])
job = c.post("/api/worker/next", headers=W).json()["job"]
c.post(f"/api/worker/jobs/{job['id']}/fail", data={"attempt": job["attempt"], "error": "test"}, headers=W)
check("failed convert keeps its recording (Run again works)", os.path.exists(f"{DATA}/jobs/{CJ['id']}/input.wav"))
check("Run again on failed convert", c.post(f"/api/jobs/{CJ['id']}/rerun", headers=H).json()["status"] == "ready")
job = c.post("/api/worker/next", headers=W).json()["job"]
c.post(f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"], "saved": "Echo-VC/x.mp3"}, headers=W)
check("done convert removes its recording", not os.path.exists(f"{DATA}/jobs/{CJ['id']}/input.wav"))

# ---------- bin / restore / delete now ----------
r = c.delete(f"/api/voices/{VID}", headers=H)
check("delete -> bin", r.status_code == 200 and r.json()["deleted"] and os.path.isdir(f"{DATA}/trash/{VID}") and not os.path.exists(f"{DATA}/voices/{VID}"))
check("binned voice not in keep_voices", c.post("/api/worker/next", headers=W).json()["keep_voices"] == [])
check("binned voice can't speak", c.post("/api/jobs/speak", json={"voice": VID, "text": "Hi."}, headers=H).status_code == 409)
check("Run again with binned voice refused", c.post(f"/api/jobs/{SJ['id']}/rerun", headers=H).status_code == 409)
check("restore", c.post(f"/api/voices/{VID}/restore", headers=H).json()["deleted"] is None and os.path.isdir(f"{DATA}/voices/{VID}"))
s.voices[VID]["deleted"] = None
c.delete(f"/api/voices/{VID}", headers=H)
s.voices[VID]["deleted"] = time.time() - (s.BIN_DAYS + 1) * 86400
s.housekeeping()
check("bin purge after BIN_DAYS", VID not in s.voices and not os.path.exists(f"{DATA}/trash/{VID}"))
v2 = c.post("/api/voices", json={"name": "Temp", "consent": True}, headers=H).json()
check("delete now removes for good", c.delete(f"/api/voices/{v2['id']}?now=true", headers=H).json()["deleted"] == "now"
      and not os.path.exists(f"{DATA}/voices/{v2['id']}"))

# ---------- build review fixes (2026-12-16) ----------
v3 = c.post("/api/voices", json={"name": "Three", "consent": True}, headers=H).json()
V3 = v3["id"]
s.editing[V3] = 1   # a recording is being added right now
check("no delete / bin while a recording is being added", c.delete(f"/api/voices/{V3}", headers=H).status_code == 409
      and c.delete(f"/api/voices/{V3}?now=true", headers=H).status_code == 409)
s.editing.pop(V3)
check("upload refused once the voice is in the bin (no 500)",
      (s.voices[V3].update(deleted=time.time()) or up(V3, SPEECH).status_code == 409))
s.voices[V3]["deleted"] = None
check("clip upload", up(V3, SPEECH).status_code == 200 and s.voices[V3]["state"] == "preparing" and not s.voices[V3].get("ref_pending"))
tj = next(j for j in s.jobs.values() if j.get("voice_id") == V3 and j["kind"] == "transcribe")
check("the voice-prep step can't be cancelled", c.delete(f"/api/jobs/{tj['id']}", headers=H).status_code == 409)
c.patch(f"/api/voices/{V3}", json={"ref_text": "Hello there."}, headers=H)
SJ3 = c.post("/api/jobs/speak", json={"voice": V3, "text": "One. Two. Three."}, headers=H).json()
job = c.post("/api/worker/next", headers=W).json()["job"]
if job["kind"] == "transcribe":
    c.post(f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"], "text": "Hello there."}, headers=W)
    job = c.post("/api/worker/next", headers=W).json()["job"]
check("speak job running", job["id"] == SJ3["id"] and s.jobs[SJ3["id"]]["status"] == "working")
r = c.delete(f"/api/jobs/{SJ3['id']}", headers=H)
check("a running job can be stopped", r.status_code == 200 and s.jobs[SJ3["id"]]["status"] == "failed" and "Cancel" in s.jobs[SJ3["id"]]["error"])
check("the worker's next call on it gets 409 (it stops)",
      c.post(f"/api/worker/jobs/{SJ3['id']}/progress", data={"attempt": job["attempt"], "done": 1}, headers=W).status_code == 409)
c.post(f"/api/jobs/try", json={"voice": V3}, headers=H)   # unrelated waiting job of another kind
TJ3 = next(j for j in s.jobs.values() if j.get("voice_id") == V3 and j["kind"] == "try")
c.delete(f"/api/jobs/{TJ3['id']}", headers=H)
v4 = c.post("/api/voices", json={"name": "Four", "consent": True}, headers=H).json()
up(v4["id"], SPEECH)   # worker never picks up its prep step
r = c.delete(f"/api/voices/{v4['id']}", headers=H)
t4 = [j for j in s.jobs.values() if j.get("voice_id") == v4["id"] and j["kind"] == "transcribe"]
check("a waiting prep step doesn't block delete; it ends with the voice", r.status_code == 200 and t4 and t4[0]["status"] == "failed")
c.post(f"/api/worker/jobs/{SJ3['id']}/result", data={"attempt": job["attempt"], "saved": "Echo-VC/x.mp3", "uncertain": "2"}, headers=W)
check("stopped job stays stopped", s.jobs[SJ3["id"]]["status"] == "failed")

# ---------- own file name (0.1.1) ----------
c.patch(f"/api/voices/{V3}", json={"ref_text": "Hello there."}, headers=H)
r = c.post("/api/jobs/speak", json={"voice": V3, "text": "One. Two.", "name": "  Sermon\tsummary.MP3 "}, headers=H).json()
check("own file name kept, cleaned, ending dropped, marked named", r["title"] == "Sermon summary" and r["named"] is True)
r2 = c.post("/api/jobs/speak", json={"voice": V3, "text": "One. Two."}, headers=H).json()
check("no name: first words, not named", r2["title"] == "One. Two." and r2["named"] is False)
check("symbols-only name -> usual name", c.post("/api/jobs/speak", json={"voice": V3, "text": "Hey you.", "name": "???"}, headers=H).json()["named"] is False)
check("file name over 80 characters refused", c.post("/api/jobs/speak", json={"voice": V3, "text": "Hi.", "name": "x" * 81}, headers=H).status_code == 400)
job = c.post("/api/worker/next", headers=W).json()["job"]
while job and job["id"] != r["id"]:
    c.delete(f"/api/jobs/{job['id']}", headers=H); job = c.post("/api/worker/next", headers=W).json()["job"]
check("worker gets the named flag", job and job["named"] is True and job["title"] == "Sermon summary")
c.delete(f"/api/jobs/{r['id']}", headers=H); c.delete(f"/api/jobs/{r2['id']}", headers=H)
CN = c.post(f"/api/jobs/convert?voice={V3}&format=mp3&name=My%20talk", content=SPEECH, headers={**H, "X-File-Name": "x.mp3"}).json()
check("convert takes an own file name", CN.get("title") == "My talk" and CN.get("named") is True)
c.delete(f"/api/jobs/{CN['id']}", headers=H)

# ---------- moods (0.2.0) ----------
W2 = {**W, "X-Worker-Caps": "moods"}
def claim(jid, hdr=W2):
    """Next job for the worker, cancelling other waiting ones on the way (transcribe steps can't be cancelled)."""
    for _ in range(20):
        jb = c.post("/api/worker/next", headers=hdr).json()["job"]
        if not jb or jb["id"] == jid:
            return jb
        if jb["kind"] == "transcribe":
            c.post(f"/api/worker/jobs/{jb['id']}/result", data={"attempt": jb["attempt"], "text": "Words."}, headers=W)
        else:
            c.delete(f"/api/jobs/{jb['id']}", headers=H)
check("file name -> mood: whole words, one mood only",
      [s.name_mood(n) for n in ("Excited.wav", "Serious and heartfelt", "preaching and emphasis", "history.mp3",
                                "Excited questions", "Numbers name and tricky words", "storytelling", "Calm")]
      == ["excited", "serious", "preaching", None, None, None, "story", "calm"])
r = c.post("/api/jobs/speak", json={"voice": V3, "text": "Hi. [excited] Wow!"}, headers=H)
check("tag for a mood the voice lacks -> 400 naming it", r.status_code == 400 and "Excited" in r.json()["detail"])
r = up(V3, SPEECH, "Excited.mp3").json()
check("upload named Excited becomes the Excited mood", r.get("added_as") == "excited" and r["moods"]["excited"]["state"] == "preparing"
      and os.path.exists(f"{DATA}/voices/{V3}/ref-excited.wav") and r["ref"]["clip"] != r["moods"]["excited"]["clip"])
check("tag for a mood still being written down -> 409", c.post("/api/jobs/speak", json={"voice": V3, "text": "[excited] Wow!"}, headers=H).status_code == 409)
EX = s.voices[V3]["moods"]["excited"]["sha256"]
jb = c.post("/api/worker/next", headers=W).json()
check("keep_voices lists every mood", EX in jb["keep_voices"] and s.voices[V3]["ref"]["sha256"] in jb["keep_voices"])
jb = jb["job"]
check("mood transcribe job: mood + that recording's hash", jb and jb["kind"] == "transcribe" and jb["mood"] == "excited" and jb["voice_hash"] == EX)
inp = c.get(f"/api/worker/jobs/{jb['id']}/input", params={"attempt": jb["attempt"]}, headers=W).content
check("its input is the mood's reference", hashlib.sha256(inp).hexdigest() == EX)
c.post(f"/api/worker/jobs/{jb['id']}/result", data={"attempt": jb["attempt"], "text": "We got it!"}, headers=W)
mv = s.voices[V3]
check("mood words saved, main words untouched, voice stays ready", mv["moods"]["excited"]["text"] == "We got it!"
      and mv["ref"]["text"] == "Hello there." and mv["state"] == "ready")
check("mood words can be corrected", c.patch(f"/api/voices/{V3}/moods/excited", json={"text": "We got it all!"}, headers=H).json()["moods"]["excited"]["text"] == "We got it all!")
MJ = c.post("/api/jobs/speak", json={"voice": V3, "text": "Calm one. [excited] Wow, yes! [calm] Done.\n\n[Excited] Again!"}, headers=H).json()
check("mood job made; mood map not public", MJ.get("total") == 4 and "voices" not in MJ and "refs" not in MJ)
check("an older worker (no moods) never gets a mood job", claim(MJ["id"], W) is None and s.jobs[MJ["id"]]["status"] == "ready")
jb = claim(MJ["id"])
check("a mood worker gets refs per mood with their words", jb and set(jb["refs"]) == {"calm", "excited"}
      and jb["refs"]["excited"] == {"hash": EX, "text": "We got it all!"} and jb["refs"]["calm"]["text"] == "Hello there.")
vf = lambda m: c.get(f"/api/worker/jobs/{jb['id']}/voice", params={"attempt": jb["attempt"], "mood": m}, headers=W)
check("worker fetches the excited reference, hash matches", hashlib.sha256(vf("excited").content).hexdigest() == EX)
check("a mood the job doesn't use / not a mood -> 404", vf("story").status_code == 404 and vf("../ref").status_code == 404)
check("mood can't change while a job uses the voice", c.post(f"/api/voices/{V3}/moods/excited", json={"clip": mv["clips"][0]["id"]}, headers=H).status_code == 409
      and c.delete(f"/api/voices/{V3}/moods/excited", headers=H).status_code == 409)
check("recording of a mood can't be removed", c.delete(f"/api/voices/{V3}/clips/{mv['moods']['excited']['clip']}", headers=H).status_code == 409)
c.delete(f"/api/jobs/{MJ['id']}", headers=H)
MJ2 = c.post("/api/jobs/speak", json={"voice": V3, "text": "[excited] Yes!"}, headers=H).json()
r = c.post(f"/api/voices/{V3}/moods/excited", json={"clip": mv["clips"][0]["id"]}, headers=H)
check("still refused while a waiting job uses it", r.status_code == 409)
c.delete(f"/api/jobs/{MJ2['id']}", headers=H)
r = c.post(f"/api/voices/{V3}/moods/excited", json={"clip": mv["clips"][0]["id"]}, headers=H)
check("picking another recording for a mood: new reference, words again", r.status_code == 200 and r.json()["moods"]["excited"]["state"] == "preparing"
      and s.voices[V3]["moods"]["excited"]["sha256"] and s.voices[V3]["moods"]["excited"]["clip"] == mv["clips"][0]["id"])
check("unknown mood route -> 404", c.post(f"/api/voices/{V3}/moods/angry", json={"clip": mv["clips"][0]["id"]}, headers=H).status_code == 404
      and c.post(f"/api/voices/{V3}/moods/calm", json={"clip": mv["clips"][0]["id"]}, headers=H).status_code == 404)
check("mood reference playable", c.get(f"/api/voices/{V3}/reference.wav?mood=excited", headers=H).status_code == 200
      and c.get(f"/api/voices/{V3}/reference.wav?mood=x", headers=H).status_code == 404)
claim(None)   # let the new transcribe step finish
check("remove a mood: file gone, recording kept", c.delete(f"/api/voices/{V3}/moods/excited", headers=H).status_code == 200
      and "excited" not in s.voices[V3].get("moods", {}) and not os.path.exists(f"{DATA}/voices/{V3}/ref-excited.wav")
      and len(s.voices[V3]["clips"]) == len(mv["clips"]))
# a job from 0.1.1 (no mood map) still runs
OJ = c.post("/api/jobs/speak", json={"voice": V3, "text": "Old style."}, headers=H).json()
s.jobs[OJ["id"]].pop("voices")
jb = claim(OJ["id"], W)
check("a 0.1.x job (no mood map) is claimed by any worker", jb and jb["refs"] == {"calm": {"hash": s.voices[V3]["ref"]["sha256"], "text": "Hello there."}})
c.delete(f"/api/jobs/{OJ['id']}", headers=H)
# levelling
rp = f"{DATA}/voices/{V3}/ref.wav"
check("reference parts are levelled (~-20 dB)", s.voices[V3]["ref"].get("levelled") and -25 <= s.loudness(s.Path(rp)) <= -16)
old = dict(s.voices[V3]["ref"]); s.voices[V3]["ref"]["levelled"] = False
open(rp, "wb").write(b"not the old audio")
s.level_old_reference(s.voices[V3], s.Path(f"{DATA}/voices/{V3}"))
nr = s.voices[V3]["ref"]
check("an old reference is cut again once: same part + words, levelled", nr["levelled"] and nr["text"] == old["text"]
      and (nr["start"], nr["end"]) == (old["start"], old["end"]) and open(rp, "rb").read(4) == b"RIFF")

# review fixes: a stopped words step and a crash never leave a mood "preparing" for ever
r = up(V3, SPEECH, "Story.mp3").json()
check("Story upload -> mood preparing", r.get("added_as") == "story" and r["moods"]["story"]["state"] == "preparing")
c.delete(f"/api/voices/{V3}", headers=H); c.post(f"/api/voices/{V3}/restore", headers=H)
st = c.get("/api/voices", headers=H).json(); st = next(x for x in st if x["id"] == V3)["moods"]["story"]
check("binned while its words were written down: restored mood says what to do", st["state"] == "failed" and "pick the recording again" in st["error"])
check("words of a binned voice can't be edited", (c.delete(f"/api/voices/{V3}", headers=H).status_code == 200 and
      c.patch(f"/api/voices/{V3}/moods/story", json={"text": "x"}, headers=H).status_code == 409 and
      c.post(f"/api/voices/{V3}/restore", headers=H).status_code == 200))
check("typing the words fixes it", c.patch(f"/api/voices/{V3}/moods/story", json={"text": "Once upon a time."}, headers=H).json()["moods"]["story"]["state"] == "ready")
s.voices[V3]["moods"]["teaching"] = {"clip": s.voices[V3]["clips"][0]["id"], "pending": True}; s.save_voice(s.voices[V3])
check("a mood still being added -> 409", c.post("/api/jobs/speak", json={"voice": V3, "text": "[teaching] Look."}, headers=H).status_code == 409)
s.voices.clear(); s.jobs.clear(); s.load_all()
check("after a crash a half-added mood shows an error", s.voices[V3]["moods"]["teaching"].get("error") and not s.voices[V3]["moods"]["teaching"].get("pending"))

# ---------- restart keeps everything ----------
before = {k: dict(v) for k, v in s.jobs.items()}
s.jobs.clear(); s.voices.clear(); s.load_all()
check("records survive a restart", set(s.jobs) == set(before))

# ---------- chunker ----------
ch = chunker.chunk("Dr. Smith met Mr. Jones at 3 p.m. today. They talked. " * 30 + "\n\n" + "Second paragraph.")
check("chunks never empty and <= 400 chars", all(0 < len(x["text"]) <= 400 for x in ch))
check("no split after Dr./Mr.", not any(x["text"].endswith(("Dr.", "Mr.")) for x in ch))
check("paragraph end marked", ch[-1]["pause"] == "p" and sum(1 for x in ch if x["pause"] == "p") == 2)
long1 = "word " * 300
check("one huge sentence is split between words", all(len(x["text"]) <= 400 for x in chunker.chunk(long1)) and
      " ".join(x["text"] for x in chunker.chunk(long1)).split() == long1.split())
check("no spaces at all (some scripts) still split", all(len(x["text"]) <= 400 for x in chunker.chunk("字" * 1500)))
check("text kept in order, nothing lost", " ".join(x["text"] for x in ch).split() == ("Dr. Smith met Mr. Jones at 3 p.m. today. They talked. " * 30 + "Second paragraph.").split())
mc = chunker.chunk("Calm start. [excited]Big news! Yes! [/excited] Back. [Music] stays.\n\nNew [heartfelt] I mean it.\n\n[exited] typo [question]")
check("tags switch mood, are not read, never mix in a piece", [(x["mood"], x["text"]) for x in mc] == [
      ("calm", "Calm start."), ("excited", "Big news! Yes!"), ("calm", "Back. [Music] stays."), ("calm", "New"),
      ("serious", "I mean it."), ("calm", "[exited] typo")])
check("a mood ends at the paragraph end", chunker.chunk("[excited] A!\n\nB.")[1]["mood"] == "calm")
check("aliases + unknown tags", chunker.moods_used(chunker.chunk("[Questions] Why? [storytelling] Once. [emphasis] Now!")) == ["preaching", "question", "story"]
      and chunker.unknown_tags("[exited] x [calm] [sic]") == ["[exited]", "[sic]"])
check("a paragraph of only unknown brackets is read, not lost",
      [x["text"] for x in chunker.chunk("One.\n\n[Music]\n\n[Chapter 2]\n\nTwo.")] == ["One.", "[Music]", "[Chapter 2]", "Two."])
check("a paragraph of only a pause is still silence, not a piece", [(x["text"], x.get("gap")) for x in
      chunker.chunk("One.\n\n[pause 3s]\n\n[excited]\n\nTwo.")] == [("One.", 3.0), ("Two.", None)])
check("pieces with a tag only -> nothing", chunker.chunk("[excited]") == [] and all("mood" in x for x in ch))
pc = chunker.chunk("One. [pause 2s] Two. [Pause 1.5 s] Three. [pause] Four. [breath] Five. [excited] Wow! [breath] Yes.")
check("[pause Ns] / [pause] / [breath] add silence, not read, mood kept",
      [(x["text"], x.get("gap"), x["mood"]) for x in pc] == [("One.", 2.0, "calm"), ("Two.", 1.5, "calm"), ("Three.", 1.0, "calm"),
       ("Four.", 0.5, "calm"), ("Five.", None, "calm"), ("Wow!", 0.5, "excited"), ("Yes.", None, "excited")])
check("pauses add up, capped at 10 s; leading pause dropped; [/pause] removed",
      chunker.chunk("A. [pause 8s][pause 5s] B.")[0]["gap"] == 10.0 and chunker.chunk("[pause 3s] Hi.") == [{"text": "Hi.", "pause": "p", "mood": "calm"}]
      and chunker.chunk("x [/pause] y")[0]["text"] == "x")
check("a number on a mood tag is text, flagged", chunker.chunk("Hi [excited 2] there")[0]["text"] == "Hi [excited 2] there"
      and chunker.unknown_tags("[pause 2s] [breath] [excited 2]") == ["[excited 2]"])
check("breath with a number and near-miss pauses are flagged", chunker.unknown_tags("[breath 2s] [pause 1,5s] [pause 2 minutes] [pause 1.5s]")
      == ["[breath 2s]", "[pause 1,5s]", "[pause 2 minutes]"])
check("a pause on its own line adds silence after the paragraph before", chunker.chunk("One.\n\n[pause 3s]\n\nTwo.")[0]["gap"] == 3.0)
r = c.post("/api/jobs/speak", json={"voice": V3, "text": "Hello. [pause 2s] Again."}, headers=H)
check("speak with a pause: no mood needed, gap stored in the pieces", r.status_code == 200 and
      json.load(open(f"{DATA}/jobs/{r.json()['id']}/chunks.json"))["chunks"][0]["gap"] == 2.0)
c.delete(f"/api/jobs/{r.json()['id']}", headers=H)
check("only whitespace -> no chunks", chunker.chunk(" \n\n ​ ") == [])


# ---- 0.3.1: standards round
import base64 as _b64, asyncio as _aio
def raw_get(path, cookie=None):
    """Straight into the app: the test client would tidy ".." out of the path before sending it."""
    got = {}
    async def send(m):
        if m["type"] == "http.response.start":
            got.update(status=m["status"], headers={k.decode().lower(): x.decode() for k, x in m["headers"]})
    async def receive():
        first = not got.get("asked"); got["asked"] = True
        return {"type": "http.request", "body": b"", "more_body": False} if first else {"type": "http.disconnect"}
    hdrs = [(b"host", b"localhost")] + ([(b"cookie", f"{s.COOKIE}={cookie}".encode())] if cookie else [])
    _aio.run(s.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
                    "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": hdrs,
                    "client": ("203.0.113.9", 1), "server": ("localhost", 80)}, receive, send))
    return got
check("a cookie with a non-ASCII signature is refused, not an error (401)",
      raw_get("/api/jobs", _b64.urlsafe_b64encode("admin|9999999999|\u00e9\u00e9".encode()).decode())["status"] == 401)
_need = ("x-frame-options", "x-content-type-options", "referrer-policy", "content-security-policy")
check("protection headers on every answer (page, sign-in, refusals)", all(all(h in raw_get(p)["headers"] for h in _need)
      for p in ("/login", "/style.css", "/api/jobs", "/api/worker/next", "/fonts/../index.html")))
_n = len(list(s.VOICES.iterdir()))
check("a voice without a name leaves no folder", c.post("/api/voices", json={"name": " ", "consent": True}, headers=H).status_code == 400 and len(list(s.VOICES.iterdir())) == _n)
_v = next(x for x in s.voices.values() if x["clips"])
_v["ref_pending"] = True
check("no recording removed while the reference is being cut", c.delete(f"/api/voices/{_v['id']}/clips/{_v['clips'][0]['id']}", headers=H).status_code == 409 and _v["clips"])
_v.pop("ref_pending")
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
