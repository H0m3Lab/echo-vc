"""Worker tests (no GPU needed): file names, saving, voice cache, piece keys. Run: python tests/test_worker.py"""
import os, sys, tempfile, time
from pathlib import Path
ROOT = tempfile.mkdtemp()
os.environ["ECHO_VC_ROOT"] = ROOT
os.environ["ECHO_VC_SAVE_DIR"] = SAVE = os.path.join(ROOT, "MyDrive", "Echo-VC")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))
import worker as w
import tts_engine as t

ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)

# Windows-safe names from untrusted text
for raw, bad in [("CON", None), ("nul.txt", None), ("a:b", ":"), ("..\\x", "\\"), ("../../etc", "/"), ("x‮evil", "‮"),
                 ("trailing dots...", None), ("tab\there", "\t"), ("", None), ("COM1 report", None)]:
    s = w.safe_name(raw)
    check(f"safe_name {raw!r} -> {s!r}", s and (bad is None or bad not in s) and not s.endswith((".", " "))
          and s.split(".")[0].strip().upper() not in w.RESERVED and ":" not in s and "/" not in s and "\\" not in s)
check("safe_name length capped", len(w.safe_name("x" * 500, 60)) <= 60)
name = w.file_name({"voice_name": "My voice", "title": "Hello there: a test?"}, "mp3")
check(f"file name {name!r}", name.startswith("My voice - Hello there a test ") and name.endswith(".mp3") and len(name) < 140)

# saving: never overwrites, never leaves a partial file, stays in the folder
src = Path(ROOT) / "a.mp3"
src.write_bytes(b"ID3" + b"x" * 1000)
d1 = w.place("Same.mp3", src)
d2 = w.place("Same.mp3", src)
if os.name != "nt":
    check("the sync app (somebody else) can read a saved file", d1.stat().st_mode & 0o044 == 0o044)
    save, here = w.SAVE_DIR, os.getcwd(); gone = Path(tempfile.mkdtemp()) / "gone"; gone.mkdir(); os.chdir(gone); gone.rmdir(); gone.mkdir()
    w.SAVE_DIR = Path("."); check("a deleted save folder is noticed", w.save_folder_gone())
    w.SAVE_DIR = gone; check("a save folder that is there is fine", not w.save_folder_gone())
    os.chdir(here); w.SAVE_DIR = save
import struct
fl = Path(tempfile.mkdtemp()) / "f.wav"; body = b"\0" * 4 * 22050 * 3
fl.write_bytes(b"RIFF" + struct.pack("<I", 50 + len(body)) + b"WAVEfmt " + struct.pack("<IHHIIHHH", 18, 3, 1, 22050, 88200, 4, 32, 0) + b"fact" + struct.pack("<II", 4, 66150) + b"data" + struct.pack("<I", len(body)) + body)
check("length of a floating-point WAV", w.wav_seconds(fl) == 3.0)
fl.write_bytes(b"RIFF"); check("length of a broken WAV is 0", w.wav_seconds(fl) == 0.0)
check("second save gets (2)", d1.name == "Same.mp3" and d2.name == "Same (2).mp3" and d1.read_bytes() == src.read_bytes())
check("no partial files left", not list(Path(SAVE).glob(".*partial")))
try:
    w.place("..\\..\\escape.mp3", src)
    escaped = any(Path(ROOT).glob("escape*"))
except RuntimeError:
    escaped = False
check("a name with path parts can't leave the save folder", not escaped)

# voice cache: only hashes the server still lists stay
w.VOICE_CACHE.mkdir(parents=True, exist_ok=True)
keep, gone = "a" * 64, "b" * 64
(w.VOICE_CACHE / f"{keep}.wav").write_bytes(b"RIFF")
(w.VOICE_CACHE / f"{gone}.wav").write_bytes(b"RIFF")
(w.VOICE_CACHE / "junk.txt").write_bytes(b"x")
w.prune_voices([keep, "../../evil"])
check("prune keeps listed voice, removes others", sorted(p.name for p in w.VOICE_CACHE.iterdir()) == [f"{keep}.wav"])
w.prune_voices("not a list")
check("bad keep list changes nothing", (w.VOICE_CACHE / f"{keep}.wav").exists())

# piece keys: a resume reuses a piece only with the same model, seed, voice and text
k = t.piece_key("qwen3-tts-1.7b", 1, "v", "Hello.")
check("same inputs -> same key", k == t.piece_key("qwen3-tts-1.7b", 1, "v", "Hello."))
check("other model / seed / voice / text -> other key", len({k, t.piece_key("qwen3-tts-0.6b", 1, "v", "Hello."),
      t.piece_key("qwen3-tts-1.7b", 2, "v", "Hello."), t.piece_key("qwen3-tts-1.7b", 1, "w", "Hello."),
      t.piece_key("qwen3-tts-1.7b", 1, "v", "Hello!")}) == 5)
check("key is a sha256 (safe file name)", w.SHA.match(k))

# quality check: speaking rate and silence
check("normal piece passes", t.plausible(seconds=7.0, chars=100, rms=0.1) == 0.0)
check("cut-off piece flagged", t.plausible(seconds=1.0, chars=100, rms=0.1) > 0)
check("looping piece flagged", t.plausible(seconds=60.0, chars=100, rms=0.1) > 0)
check("silent piece flagged", t.plausible(seconds=7.0, chars=100, rms=0.0) == 99.0)

# child environment never carries the token
os.environ["ECHO_VC_WORKER_TOKEN"] = "secret-value"
check("token not in child env", not any("secret-value" == v for v in w.child_env().values()) and w.child_env()["HF_HUB_OFFLINE"] == "1")

# old work folders and partial files are cleaned; fresh ones stay
old = w.WORK / ("c" * 32); old.mkdir(parents=True, exist_ok=True)
os.utime(old, (time.time() - 30 * 86400,) * 2)
fresh = w.WORK / ("d" * 32); fresh.mkdir(parents=True, exist_ok=True)
part = Path(SAVE) / ".x.mp3.1234.echo-vc-partial"; part.write_bytes(b"x"); os.utime(part, (time.time() - 7200,) * 2)
w.clean_work()
check("clean_work: old failed folder removed, fresh kept, stale partial removed", not old.exists() and fresh.exists() and not part.exists())

# a saved file is remembered, so a re-claimed job reports it instead of saving a second copy
wd = Path(ROOT) / "work" / ("c" * 32); wd.mkdir(parents=True, exist_ok=True)
f = Path(SAVE) / "Me - Saved once.mp3"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"ID3")
w.mark_saved(wd, f, {"model": "m", "seconds": "1.0", "evil": "x"})
got = w.already_saved(wd)
check("saved marker found, only known fields", got and got[0].name == f.name and set(got[1]) == {"model", "seconds"})
(wd / "saved.json").write_text('{"name": "..\\..\\outside.mp3"}', encoding="utf-8")
check("saved marker can't point outside the save folder", w.already_saved(wd) is None)
import requests, shutil
class Answer:
    def __init__(self, code): self.status_code = code
    def raise_for_status(self):
        if self.status_code >= 400: raise requests.HTTPError(str(self.status_code))
shutil.rmtree(w.WORK, ignore_errors=True)
_keep, _sent, _code = (w.api, w.time.sleep), [], [502]
w.api = lambda m, p, **k: _sent.append((p, k["data"])) or Answer(_code[0])
w.time.sleep = lambda n: None
wd = w.WORK / ("e" * 32); wd.mkdir(parents=True)
w.mark_saved(wd, f, {"model": "m", "seconds": "1.0"}, 3)
w.run_job({"id": "e" * 32, "kind": "speak", "attempt": 3, "format": "mp3"})
check("lost report: tried 3 times, never as failed, marker stays", len(_sent) == 3 and all(p.endswith("/result") for p, _ in _sent) and (wd / "saved.json").exists())
_sent.clear(); w.resend_reports()
check("lost report: one try before each question for work", len(_sent) == 1 and wd.exists())
_code[0] = 200; _sent.clear(); w.resend_reports()
check("lost report arrives: same attempt and file name, folder gone", _sent[0][1]["attempt"] == 3 and _sent[0][1]["saved"].endswith(f.name) and not wd.exists())
w.api, w.time.sleep = _keep
check("own file name used as is (made Windows-safe)", w.file_name({"named": True, "title": "Sermon: summary?", "voice_name": "V"}, "mp3") == "Sermon summary.mp3")
check("no own name: voice - title - time", w.file_name({"title": "Hello", "voice_name": "V"}, "mp3").startswith("V - Hello 20"))
# stuck restarts: progress in between gives a fresh set of tries (a long narration with a few hangs never fails)
calls = {"n": 0}
limits = []
def fake_watch(job, p, out_file, total, device, model, stage, timeout=None):
    calls["n"] += 1; limits.append(timeout)
    if calls["n"] <= 4:   # hangs 4 times, but finishes one more piece before each hang
        job["_new"] = True
        raise RuntimeError("stuck")
    return {"seconds": 1.0}
real = (w.watch, w.start_child, w.pick_tts, w.progress)
w.watch, w.start_child, w.pick_tts, w.progress = fake_watch, (lambda *a, **k: None), (lambda job: ("m", "cuda")), (lambda *a, **k: None)
jd = Path(ROOT) / "work" / ("d" * 32); jd.mkdir(parents=True, exist_ok=True)
try:
    w.run_tts({"id": "d" * 32, "chunks": [], "seed": 1}, jd, {"calm": {"wav": str(jd / "ref.wav"), "text": "x", "hash": "h"}})
    check("4 hangs with progress between them: job still finishes", calls["n"] == 5)
    check("the piece that hung gets 8 min on its retry (progress resets the count)", limits == [240, 480, 480, 480, 480])
except RuntimeError:
    check("4 hangs with progress between them: job still finishes", False)
calls["n"] = 0
limits.clear()
def stuck_watch(job, *a):
    calls["n"] += 1; limits.append(a[-1]); raise RuntimeError("stuck")
w.watch = stuck_watch
try:
    w.run_tts({"id": "e" * 32, "chunks": [], "seed": 1}, jd, {"calm": {"wav": str(jd / "ref.wav"), "text": "x", "hash": "h"}})
    check("hangs without progress fail after CHILD_TRIES", False)
except RuntimeError:
    check("hangs without progress fail after CHILD_TRIES", calls["n"] == w.CHILD_TRIES)
    check("limit grows per retry in a row (4, 8, 12 min)", limits == [240, 480, 720])
w.watch, w.start_child, w.pick_tts, w.progress = real
# moods (0.2.0)
H1, H2 = "a" * 64, "b" * 64
check("old server: refs from voice_hash + ref_text", w.job_refs({"voice_hash": H1, "ref_text": "Hi"}) == {"calm": {"hash": H1, "text": "Hi"}})
check("mood refs passed through", w.job_refs({"refs": {"calm": {"hash": H1, "text": "a"}, "excited": {"hash": H2, "text": "b"}}})["excited"]["hash"] == H2)
for badref in ({"angry": {"hash": H1, "text": "x"}}, {"calm": {"hash": "../x", "text": "x"}}, {"calm": {"hash": H1}}):
    try:
        w.job_refs({"refs": badref}); check(f"bad ref refused {badref}", False)
    except RuntimeError:
        check(f"bad ref refused {list(badref)}", True)
check("server is told this worker knows moods", w.H.get("X-Worker-Caps") == "moods")
check("piece keys differ per mood reference", t.piece_key("m", 1, H1, "Hi.") != t.piece_key("m", 1, H2, "Hi."))
import numpy as np
r = 24000
loud = (0.5 * np.sin(np.arange(r) / 5)).astype(np.float32); quiet = loud * 0.2
g1, g2 = t.level_gain(loud, r), t.level_gain(quiet, r)
lv = lambda x: float(np.sqrt(np.mean(x ** 2)))
check("pieces levelled toward the same loudness", abs(20 * np.log10(lv(loud * g1) / lv(quiet * g2))) < 3)
check("gain never clips and stays within 12 dB", np.max(np.abs(loud * g1)) <= 0.97 + 1e-6 and 10 ** (-12 / 20) - 1e-6 <= g2 <= 10 ** (12 / 20) + 1e-6)
check("gap from the server: 0-10 s, junk ignored", [w.gap_of({"gap": g}) for g in (2, 1.5, 99, -3, "5", True, float("nan"))]
      == [2.0, 1.5, 10.0, 0.0, 0.0, 0.0, 0.0] and w.gap_of({}) == 0.0)
check("silent piece left alone", t.level_gain(np.zeros(r, np.float32), r) == 1.0)
cap = {n: t.max_tokens(n) / 12 for n in (3, 120, 400)}   # seconds allowed (pieces are <= 400 characters)
check("length cap: normal speech fits, a capped runaway fails the check (so it is retried)",
      all(n / 15 < sec for n, sec in cap.items()) and all(t.plausible(sec, n, 0.1) > 0 for n, sec in cap.items())
      and t.max_tokens(5000) == 2048 and t.max_tokens(1) == 96)
import hashlib as _h, tempfile as _tf, wave as _wave
_d = Path(_tf.mkdtemp())
def _wav(name, ch=1, width=2, rate=24000, seconds=1.0):
    f = _d / name
    with _wave.open(str(f), "wb") as x:
        x.setnchannels(ch); x.setsampwidth(width); x.setframerate(rate); x.writeframes(b"\0" * int(rate * seconds) * ch * width)
    return f
def _refused(f, cap=60):
    try:
        w.checked_wav(f, cap)
        return False
    except RuntimeError:
        return True
playlist = _d / "list.wav"; playlist.write_text("#EXTM3U\n#EXTINF:1,\nfile:///C:/Windows/win.ini\n")
renamed = _d / "flac.wav"; renamed.write_bytes(b"fLaC" + b"\0" * 100)
fake = _d / "fake.wav"; fake.write_bytes(b"RIFF\x10\0\0\0WAVEjunkjunkjunk")
check("server audio: plain 16-bit mono WAV accepted", abs(w.checked_wav(_wav("ok.wav", seconds=2), 60) - 2) < 0.01)
check("server audio: playlist, renamed FLAC, broken RIFF, stereo, 8-bit, odd rate, too long all refused",
      all(_refused(f) for f in (playlist, renamed, fake, _wav("st.wav", ch=2), _wav("b8.wav", width=1),
                                 _wav("r.wav", rate=4000), _wav("long.wav", seconds=61))))
# wiring: a cached "voice" with the right hash but not a WAV is refused before any engine sees it
w.VOICE_CACHE.mkdir(parents=True, exist_ok=True)
bad = playlist.read_bytes(); hsh = _h.sha256(bad).hexdigest(); (w.VOICE_CACHE / f"{hsh}.wav").write_bytes(bad)
try:
    w.voice_file({"id": "0" * 32, "attempt": 1, "voice_hash": hsh}); wired = False
except RuntimeError:
    wired = True
check("voice_file refuses a non-WAV reference even when its hash matches", wired)
(w.VOICE_CACHE / f"{hsh}.wav").unlink()

# 0.3.0: callers that add headers (sample and app uploads) keep the worker token; app jobs send to the server
seen = {}
class _R:
    status_code = 200
    def raise_for_status(self): pass
def _fake(method, url, headers=None, allow_redirects=None, **kw):
    seen.update(method=method, url=url, headers=headers, kw=kw); return _R()
_orig = w.requests.request
w.requests.request = _fake
w.api("POST", "/api/worker/jobs/x/preview", data=b"abc", headers={**w.H, "Content-Length": "3"})
check("api() takes caller headers (was: multiple values for headers)", seen["headers"]["Content-Length"] == "3" and seen["headers"]["X-Worker-Token"] == w.H["X-Worker-Token"])
w.api("GET", "/api/worker/next")
check("api() default headers are the worker's", seen["headers"] is w.H)
w.send({"id": "a" * 32, "attempt": 2}, "app-timings", b"[]", "application/json")
check("send() posts the body with type, length and attempt", seen["url"].endswith("/app-timings") and seen["kw"]["params"] == {"attempt": 2}
      and seen["headers"]["Content-Type"] == "application/json" and seen["headers"]["Content-Length"] == "2")
class _Gone(_R):
    status_code = 409
w.requests.request = lambda *a, **k: _Gone()
try:
    w.send({"id": "a" * 32, "attempt": 2}, "app-audio", b"x", "audio/flac"); lost = False
except w.Lost:
    lost = True
check("send(): a job the server took back -> Lost", lost)
w.requests.request = _orig
# --- a PC someone is using: the brake, and no processor fallback ---
check("the sound packages keep their cache in the work folder (the app folder is read-only)", w.child_env()["NUMBA_CACHE_DIR"].startswith(str(w.WORK)))
import subprocess as _sp, time as _t
w.GPU_SHARE, w.CPU_FALLBACK, w.GPU_WAIT_SECONDS = 50, False, 0
_prog, _sleep, _free = w.progress, w.time.sleep, w.gpu_free_mb
free = [0] * 50 + [9000]
w.progress, w.gpu_free_mb = (lambda *a, **k: None), (lambda: free.pop(0))
w.time.sleep = lambda s: None
check("no fallback: a busy card is waited for, however long", w.wait_gpu({}, 5000) == "cuda" and not free)
free = [0] * 50 + [9000]
check("no fallback: short texts wait too", w.pick_tts({"chunks": [{"text": "Hi."}]}) == ("qwen3-tts-1.7b", "cuda"))
w.CPU_FALLBACK = True; w.gpu_free_mb = lambda: 0
check("with fallback (default): the processor after the wait", w.wait_gpu({}, 5000) == "cpu")
w.progress, w.time.sleep, w.gpu_free_mb = _prog, _sleep, _free
try:
    import psutil
    spin = "import time\nt=time.time()\nwhile time.time()-t<60: pass"
    p = _sp.Popen([sys.executable, "-c", f"import subprocess,sys;subprocess.run([sys.executable,'-c',{spin!r}])"])
    _t.sleep(1.5); b = w.Brake(p, lambda: 50); q = psutil.Process(p.pid).children(recursive=True)[-1]
    c0 = sum(q.cpu_times()[:2]); _t.sleep(4); part = (sum(q.cpu_times()[:2]) - c0) / 4
    print(f"   measured share: {part:.2f}")
    check("the brake halves a program and its children", .3 < part < .7)
    q.kill(); p.kill(); p.wait(5); b.join(3)
    check("the brake ends with the program", not b.is_alive())
except ImportError:
    print("(no psutil here: the brake is not measured)")
w.GPU_SHARE = 100
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
