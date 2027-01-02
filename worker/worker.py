r"""Echo-VC GPU worker: asks the Echo-VC server for jobs, makes the audio, saves it into a MyDrive folder.

Runs at boot on the GPU PC (C:\Echo-VC). The voice work runs in child processes, one per job, so the graphics card
memory is freed after each job:
  tts_engine.py  (venv-tts)  Qwen3-TTS: reads the text pieces in the cloned voice, keeps each finished piece
  stt_engine.py  (venv-tts)  Whisper: writes down what is said in a voice's reference part
  vc_engine.py   (venv-vc)   runs Seed-VC's inference.py: changes a recording into the voice
Children are put in a Windows job object that kills them when this worker ends, so a crash or restart never
leaves one holding the graphics card.

Settings (environment, from C:\Echo-VC\worker.env via serve-worker.cmd):
  ECHO_VC_URL, ECHO_VC_WORKER_TOKEN, ECHO_VC_SAVE_DIR (e.g. C:\MyDrive\Echo-VC), ECHO_VC_GPU_WAIT_SECONDS,
  ECHO_VC_KEEP_FAILED_DAYS, ECHO_VC_GPU_SHARE, ECHO_VC_CPU_FALLBACK
Only outgoing connections; nothing listens on this PC. Jobs, texts, names and audio from the server are checked before
use: a server that was taken over must not be able to run or overwrite anything here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

# --- Settings and folders (everything lives under C:\Echo-VC) ---
HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("ECHO_VC_ROOT", HERE.parent))
WORK, MODELS, VOICE_CACHE = ROOT / "work", ROOT / "models", ROOT / "voices"
PY = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
TTS_PY = ROOT.joinpath("venv-tts", *PY)
VC_PY = ROOT.joinpath("venv-vc", *PY)
SEED_VC = ROOT / "engines" / "seed-vc"
FFMPEG = str(ROOT / "tools" / "ffmpeg.exe") if (ROOT / "tools" / "ffmpeg.exe").exists() else "ffmpeg"
URL = os.environ.get("ECHO_VC_URL", "").rstrip("/")
TOKEN = os.environ.get("ECHO_VC_WORKER_TOKEN", "")
SAVE_DIR = Path(os.environ.get("ECHO_VC_SAVE_DIR", r"C:\MyDrive\Echo-VC" if os.name == "nt" else str(ROOT / "save" / "Echo-VC")))
GPU_WAIT_SECONDS = int(os.environ.get("ECHO_VC_GPU_WAIT_SECONDS", "900"))
KEEP_FAILED_DAYS = int(os.environ.get("ECHO_VC_KEEP_FAILED_DAYS", "7"))
# For a PC someone is using: the percent of the time an engine may work (10-100), and 0 = never use the processor instead
# of the graphics card, wait for the card.
GPU_SHARE = min(100, max(10, int(os.environ.get("ECHO_VC_GPU_SHARE", "100"))))
CPU_FALLBACK = os.environ.get("ECHO_VC_CPU_FALLBACK", "1") != "0"
# Models (folder names under models\, downloaded by setup-env.ps1 at a fixed Hugging Face revision) and the free
# graphics memory each needs. A job keeps the model it started with (a switch would change the voice mid-way).
TTS_MODELS = [("qwen3-tts-1.7b", 7000), ("qwen3-tts-0.6b", 4500)]
STT_MODEL, STT_MIN_FREE_MB = "whisper-large-v3-turbo", 3500
VC_MIN_FREE_MB = 5000
CPU_MAX_CHARS = 2000          # longer texts wait for the graphics card instead of days on the processor
HEARTBEAT_SECONDS = 20
PIECE_TIMEOUT = {"gpu": 240, "cpu": 2400}   # no new finished piece for this long = stuck (a piece takes ~40 s on the card; model load ~30 s)
CHILD_TRIES = 3               # engine starts per job (a stuck or crashed engine is started again, keeping finished pieces)
ID = re.compile(r"^[a-f0-9]{32}\Z")
SHA = re.compile(r"^[a-f0-9]{64}\Z")
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
MAX_INPUT_BYTES = 800 << 20
H = {"X-Worker-Token": TOKEN, "X-Worker-Device": socket.gethostname(), "X-Worker-Caps": "moods"}
MOODS = ("calm", "teaching", "excited", "question", "serious", "story", "preaching")


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class Lost(Exception):
    """The server gave this job to someone else (or it was removed): stop quietly."""


# Every call to the server goes through here. Redirects are refused, so the token is never sent to another address
# (untested).
def api(method: str, path: str, **kw) -> requests.Response:
    kw.setdefault("timeout", 60)
    hdrs = kw.pop("headers", None) or H     # callers that send a body add Content-Type/Length to H
    r = requests.request(method, f"{URL}{path}", headers=hdrs, allow_redirects=False, **kw)
    if 300 <= r.status_code < 400:
        r.close()
        raise requests.HTTPError(f"unexpected redirect {r.status_code} from the server", response=r)
    return r


# --- What the engines get to see ---
CHILD_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
                  "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "ALLUSERSPROFILE", "PROGRAMFILES",
                  "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMW6432", "NUMBER_OF_PROCESSORS",
                  "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL", "OS", "USERNAME", "COMPUTERNAME", "TZ")


# The engines run other people's code. Proven: tests/test_worker.py "token not in child env".
def child_env() -> dict:
    """Allow-list only (never the worker token). Model downloads are off: everything was fetched by setup."""
    env = {k: v for k, v in os.environ.items() if k.upper() in CHILD_ENV_KEYS}
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HOME=str(MODELS / "hf-home"), PYTHONIOENCODING="utf-8",
               TOKENIZERS_PARALLELISM="false")
    env["NUMBA_CACHE_DIR"] = str(WORK / ".numba-cache")   # the app folder is read-only for the worker: without this Convert hangs
    return env


# ---------- child processes in a kill-on-close job object (Windows) ----------
_job_handle = None


def job_object():
    """One job object for all children: when this worker ends (crash, restart, power button), Windows ends them too."""
    global _job_handle
    if os.name != "nt" or _job_handle is not None:
        return _job_handle
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class EXT(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    h = k32.CreateJobObjectW(None, None)
    info = EXT()
    info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not h or not k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise RuntimeError("could not create the Windows job object that ends engines with the worker")
    _job_handle = (k32, h)
    return _job_handle


class Brake(threading.Thread):
    """Keeps a program and everything it started to a share of the time: it is paused and let go a few times a second. share()
    gives the percent right now: 100 = free, 0 = stands still. What it holds in memory stays. A paused program still ends with the
    worker, because Windows can end it all the same."""
    PERIOD = 0.4

    def __init__(self, p, share):
        super().__init__(daemon=True)
        self.p, self.share, self.held, self.ran = p, share, [], 0.0
        self.start()

    def hold(self) -> None:
        import psutil
        try:
            root = psutil.Process(self.p.pid)
            todo = [root, *root.children(recursive=True)]
        except psutil.Error:
            return
        for x in todo:
            try:
                if x not in self.held:
                    x.suspend()
                    self.held.append(x)
            except (psutil.Error, OSError):
                pass        # it just ended

    def free(self) -> None:
        import psutil
        for x in self.held:
            try:
                x.resume()
            except (psutil.Error, OSError):
                pass
        self.held = []

    def run(self) -> None:
        last = time.monotonic()
        try:
            while self.p.poll() is None:
                share = min(100, max(0, self.share()))
                if share:
                    self.free()
                    time.sleep(self.PERIOD * share / 100)
                    now = time.monotonic()
                    self.ran, last = self.ran + min(now - last, 2), now      # only time it could work; a sleeping PC doesn't count
                if share < 100:
                    self.hold()
                    time.sleep(self.PERIOD * (100 - share) / 100)
                    last = time.monotonic()
        except Exception as e:      # without a brake it would take the whole PC: stop the program instead
            log(f"the brake failed, so the program is stopped: {type(e).__name__}: {e}")
            self.p.kill()
            for x in self.held:
                try:
                    x.kill()
                except Exception:
                    pass
        finally:
            self.free()


# Start an engine at low priority and tie it to the job object, or do not start it at all (untested: needs Windows
# processes and an engine).
def start_child(args: list[str], out, err, cwd: Path) -> subprocess.Popen:
    flags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)   # the PC stays responsive for its user
    p = subprocess.Popen(args, stdout=out, stderr=err, env=child_env(), cwd=str(cwd), creationflags=flags)
    jo = job_object()
    if jo:
        k32, h = jo
        handle = k32.OpenProcess(0x0001 | 0x0100, False, p.pid)   # PROCESS_TERMINATE | PROCESS_SET_QUOTA
        assigned = bool(handle) and bool(k32.AssignProcessToJobObject(h, handle))
        if handle:
            k32.CloseHandle(handle)
        if not assigned:   # an engine outside the job object could outlive the worker and hold the graphics card
            kill_tree(p)
            raise RuntimeError("could not tie the voice engine to the worker (job object); not started")
    if GPU_SHARE < 100:
        Brake(p, lambda: GPU_SHARE)
    return p


# Ends the engine and everything it started. Does nothing if it already ended.
def kill_tree(p: subprocess.Popen) -> None:
    if p.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, env=child_env())
    else:
        p.kill()
    try:
        p.wait(30)
    except subprocess.TimeoutExpired:
        pass


# Free graphics memory in MB; 0 when nvidia-smi fails, which reads as "busy" and makes jobs wait.
def gpu_free_mb() -> int:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15, env=child_env()).stdout
        return int(out.strip().splitlines()[0])
    except Exception as e:   # say so in the log: the page would only show "busy", for ever without the processor
        log(f"could not read the graphics card's free memory (nvidia-smi): {e!r}")
        return 0


# ---------- server calls ----------
# Reports a stage and renews the lease. A network error is only logged (the lease has time to spare); "not yours
# any more" raises Lost.
def progress(job: dict, stage: str, *, device: str = "", done: int | None = None, model: str = "", waiting: bool = False) -> None:
    try:
        r = api("POST", f"/api/worker/jobs/{job['id']}/progress", timeout=30,
                data={"stage": stage, "device": device, "attempt": job["attempt"], "done": -1 if done is None else done,
                      "model": model, "waiting": int(waiting)})
        if r.status_code in (404, 409):
            raise Lost()
        r.raise_for_status()
    except requests.RequestException as e:
        log(f"progress {job['id']}: {e}")


# Streamed to a .part file with a size cap, renamed only when complete (cap untested).
def download(path: str, job: dict, dest: Path, limit: int = MAX_INPUT_BYTES, params: dict | None = None) -> None:
    tmp = dest.with_name(dest.name + ".part")
    with api("GET", path, params={"attempt": job["attempt"], **(params or {})}, stream=True, timeout=120) as r:
        if r.status_code in (404, 409):
            raise Lost()
        r.raise_for_status()
        got = 0
        with tmp.open("wb") as fh:
            for block in r.iter_content(1 << 20):
                got += len(block)
                if got > limit:
                    raise RuntimeError("the file from the server is too large")
                fh.write(block)
    tmp.replace(dest)


# --- Nothing from the server is trusted blindly: audio, voices, extra silence ---
REF_MAX_SECONDS = 60            # a voice reference is 6-15 s
INPUT_MAX_SECONDS = 3 * 3600    # a recording to convert


# Proven: tests/test_worker.py "server audio: playlist, renamed FLAC, broken RIFF, stereo, 8-bit, odd rate, too long
# all refused".
def checked_wav(path: Path, max_seconds: float) -> float:
    """Audio from the server must be the plain WAV the server makes (PCM 16-bit, mono, 8-48 kHz) and not too long,
    before any engine opens it: anything else (a playlist, another format renamed .wav, a huge length) never reaches
    soundfile / librosa / ffmpeg. Returns the length in seconds."""
    import wave
    with path.open("rb") as fh:
        head = fh.read(12)
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise RuntimeError("the audio from the server is not a WAV file")
    try:
        with wave.open(str(path)) as w:
            ch, width, rate, frames = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
    except (wave.Error, EOFError) as e:
        raise RuntimeError(f"the audio from the server is not a plain WAV file ({e})") from None
    if ch != 1 or width != 2 or not 8000 <= rate <= 48000:
        raise RuntimeError("the audio from the server is not 16-bit mono WAV")
    if frames / rate > max_seconds:
        raise RuntimeError("the audio from the server is longer than allowed")
    return frames / rate


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# Proven: tests/test_worker.py "gap from the server: 0-10 s, junk ignored".
def gap_of(chunk: dict) -> float:
    """Extra silence after a piece ([pause 2s] / [breath] in the text), 0-10 seconds; anything else counts as none."""
    g = chunk.get("gap", 0)
    return float(min(10.0, max(0.0, g))) if isinstance(g, (int, float)) and not isinstance(g, bool) and g == g else 0.0


# The mood names and hashes become file names, so their shape is checked here.
# Proven: tests/test_worker.py "bad ref refused" (three cases).
def job_refs(job: dict) -> dict:
    """mood -> {"hash", "text"} the job needs (a server before 0.2.0 sends only the main reference)."""
    refs = job.get("refs") or {"calm": {"hash": job.get("voice_hash"), "text": job.get("ref_text")}}
    if not isinstance(refs, dict) or not refs:
        raise RuntimeError("the server sent no voice references")
    for m, r in refs.items():
        if m not in MOODS or not isinstance(r, dict) or not SHA.match(str(r.get("hash") or "")) or not isinstance(r.get("text"), str):
            raise RuntimeError("the server sent a bad voice reference")
    return refs


# Proven: tests/test_worker.py "voice_file refuses a non-WAV reference even when its hash matches".
def voice_file(job: dict, mood: str = "calm", want: str | None = None) -> Path:
    """One reference audio from the cache (named by its sha256), else fetched for this job. The hash only proves the
    file arrived/cached intact (the server sends both); checked_wav() is what guards against a bad file."""
    want = str(want or job.get("voice_hash") or "")
    if not SHA.match(want):
        raise RuntimeError("the server sent a job without a valid voice")
    VOICE_CACHE.mkdir(parents=True, exist_ok=True)
    f = VOICE_CACHE / f"{want}.wav"
    if f.exists() and sha256_file(f) == want:
        checked_wav(f, REF_MAX_SECONDS)
        return f
    tmp = VOICE_CACHE / f".{secrets.token_hex(6)}.wav"
    try:
        download(f"/api/worker/jobs/{job['id']}/voice", job, tmp, 50 << 20, params={"mood": mood} if mood != "calm" else None)
        if sha256_file(tmp) != want:
            raise RuntimeError("the voice audio from the server does not match its checksum")
        checked_wav(tmp, REF_MAX_SECONDS)
        tmp.replace(f)
    finally:
        tmp.unlink(missing_ok=True)
    return f


# This is how a voice deleted on the server also leaves this PC.
# Proven: tests/test_worker.py "prune keeps listed voice, removes others", "bad keep list changes nothing".
def prune_voices(keep: list) -> None:
    """Remove cached voices the server no longer lists (deleted, in the bin, or replaced)."""
    if not VOICE_CACHE.is_dir() or not isinstance(keep, list):
        return
    keep = {k for k in keep if isinstance(k, str) and SHA.match(k)}
    for f in VOICE_CACHE.iterdir():
        stem = f.name[:-4] if f.name.endswith(".wav") else ""
        if f.is_file() and (stem not in keep):
            try:
                f.unlink()
                log(f"removed a cached voice that is no longer used ({f.name[:12]}...)")
            except OSError as e:
                log(f"could not remove {f.name}: {e}")


# ---------- file names + saving (never overwrite, never half-written) ----------
# Proven: tests/test_worker.py "safe_name ..." (hostile names).
def safe_name(text: str, limit: int = 90) -> str:
    """A valid Windows file name part: letters, digits, spaces and -_.,()' only; no reserved device name; no trailing
    dots/spaces; at most `limit` characters (room for a date, ' (n)' and the hidden partial name)."""
    s = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", str(text or ""))
    s = "".join(c if (c.isalnum() or c in " -_.,()'") else " " for c in s)
    s = re.sub(r"\s+", " ", s).strip()[:limit].rstrip(" .")
    s = re.sub(r"^\.+", "", s).strip()
    if s.split(".")[0].strip().upper() in RESERVED:
        s = "_" + s
    return s or "audio"


def file_name(job: dict, ext: str) -> str:
    """The owner's own name when they typed one (a clash gets " (2)" from place()), else voice - first words - time."""
    if job.get("named"):
        return f"{safe_name(job.get('title'), 90)}.{ext}"
    when = time.strftime("%Y-%m-%d %H%M")
    return f"{safe_name(job.get('voice_name'), 40)} - {safe_name(job.get('title'), 60)} {when}.{ext}"


# Hidden, so the sync app's folder does not show a file that is still being written. Failing to hide is harmless.
def hide(path: Path) -> None:
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 2)
        except Exception:
            pass


def save_folder_gone() -> bool:
    """Linux: the service holds on to the save folder. True when the sync app deleted and made it again: nothing
    can be saved into the deleted one any more. Proven: tests/test_worker.py "a deleted save folder is noticed"."""
    try:
        return os.name != "nt" and SAVE_DIR.is_dir() and SAVE_DIR.stat().st_nlink == 0
    except OSError:
        return False


# Proven: tests/test_worker.py "second save gets (2)", "no partial files left", "a name with path parts can't leave the
# save folder".
def place(name: str, src: Path) -> Path:
    """Copy src into the save folder under `name`: hidden temp name first, then the real name; (2), (3)... instead of
    overwriting; the final path must sit directly in the save folder."""
    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    root = SAVE_DIR.resolve()
    stem, suffix = name.rsplit(".", 1)
    for n in range(1, 100):
        dest = SAVE_DIR / (name if n == 1 else f"{stem} ({n}).{suffix}")
        if dest.resolve().parent != root or dest.name != (name if n == 1 else f"{stem} ({n}).{suffix}"):
            raise RuntimeError("unsafe file name")
        if dest.exists():
            continue
        tmp = SAVE_DIR / f".{dest.name}.{secrets.token_hex(4)}.echo-vc-partial"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)   # on Linux the sync app runs as somebody else and must read it
        try:
            hide(tmp)
            with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
                shutil.copyfileobj(inp, out, 1 << 20)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.link(tmp, dest)
            except FileExistsError:
                continue
            except OSError:
                os.rename(tmp, dest)
            return dest
        except FileExistsError:
            continue
        finally:
            if tmp.exists():
                os.remove(tmp)
    raise RuntimeError("Too many files with that name in the save folder.")


def encode(src: Path, dest: Path, fmt: str, label: str, normalize: bool = True, bitrate: str = "192k") -> None:
    """Final file: loudness evened out (speech level), MP3 or WAV, labelled as AI-generated in its comment tag."""
    af = ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"] if normalize else []
    codec = (["-c:a", "libmp3lame", "-b:a", bitrate, "-id3v2_version", "3"] if fmt == "mp3"
             else ["-c:a", "flac"] if fmt == "flac" else ["-c:a", "pcm_s16le"])
    p = subprocess.run([FFMPEG, "-nostdin", "-y", "-v", "error", "-protocol_whitelist", "file", "-f", "wav", "-i", str(src), *af, "-ar", "44100" if fmt == "mp3" else "24000",
                        *codec, "-metadata", f"comment={label}", "-metadata", "title=" + dest.stem[:100], str(dest)],
                       capture_output=True, text=True, timeout=3600, env=child_env())
    if p.returncode != 0 or not dest.exists():
        raise RuntimeError("making the final audio file failed: " + ((p.stderr or "").strip().splitlines() or ["?"])[-1][:200])


# Reads the header itself: Python's wave module refuses the floating-point WAV that Seed-VC writes.
# Proven: tests/test_worker.py "length of a floating-point WAV".
def wav_seconds(path: Path) -> float:
    try:
        with path.open("rb") as fh:
            fh.seek(12)
            rate = 0
            while len(head := fh.read(8)) == 8:
                size = int.from_bytes(head[4:], "little")
                if head[:4] == b"fmt ":
                    rate = int.from_bytes(fh.read(size + size % 2)[8:12], "little")      # bytes per second
                elif head[:4] == b"data":
                    return min(size, path.stat().st_size - fh.tell()) / rate
                else:
                    fh.seek(size + size % 2, 1)
    except (OSError, ZeroDivisionError):
        pass
    return 0.0


# ---------- picking a model ----------
def pick_tts(job: dict) -> tuple[str, str]:
    """(model, device). A job keeps the model it started with. Waits for the graphics card; the processor only for
    short texts (a long one would take days there)."""
    chars = sum(len(c["text"]) for c in job["chunks"])
    fixed = job.get("model") if job.get("model") in dict(TTS_MODELS) else None
    deadline = time.time() + GPU_WAIT_SECONDS
    while True:
        free = gpu_free_mb()
        for name, need in TTS_MODELS:
            if (fixed is None or name == fixed) and free >= need:
                return name, "cuda"
        if CPU_FALLBACK and time.time() >= deadline and chars <= CPU_MAX_CHARS:
            return fixed or TTS_MODELS[-1][0], "cpu"
        progress(job, "Waiting for the graphics card (it is busy with something else)", waiting=True)
        time.sleep(15)


# Waits up to GPU_WAIT_SECONDS for free memory, then settles for the processor.
def wait_gpu(job: dict, need: int) -> str:
    deadline = time.time() + GPU_WAIT_SECONDS
    while gpu_free_mb() < need:
        if CPU_FALLBACK and time.time() >= deadline:
            return "cpu"
        progress(job, "Waiting for the graphics card (it is busy with something else)", waiting=True)
        time.sleep(15)
    return "cuda"


# ---------- running an engine ----------
def watch(job: dict, p: subprocess.Popen, out_file: Path, total: int | None, device: str, model: str, stage: str,
          timeout: int | None = None) -> dict:
    """Follow a child's stdout lines ("done N", "oom", final JSON) and send heartbeats. A child that finishes no piece
    for `timeout` (default PIECE_TIMEOUT) is stopped, so a stuck one never holds the job. Sets job["_new"] when this
    child finished a piece beyond those already done when it started."""
    t_last = last_beat = time.time()
    done = first = -1
    timeout = (timeout or PIECE_TIMEOUT["gpu" if device == "cuda" else "cpu"]) * 100 / GPU_SHARE
    try:
        while p.poll() is None:
            time.sleep(3)
            lines = out_file.read_text(encoding="utf-8", errors="replace").splitlines()
            n = max([int(x.split()[1]) for x in lines if re.fullmatch(r"done \d+", x)] + [done])
            if n > done:
                if first < 0:
                    first = n   # the engine's first line = pieces already finished before it started
                elif n > first:
                    job["_new"] = True
                done, t_last = n, time.time()
            if time.time() - t_last > timeout:
                raise RuntimeError(f"the voice engine finished nothing for {timeout // 60} minutes (stuck)")
            if time.time() - last_beat > HEARTBEAT_SECONDS:
                last_beat = time.time()
                pct = f" {done}/{total}" if total and done >= 0 else ""
                progress(job, stage + pct + (" (processor: slow)" if device == "cpu" else ""),
                         device="gpu" if device == "cuda" else "cpu", done=max(done, 0) if total else None, model=model)
    finally:
        kill_tree(p)
    lines = out_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    if any(x.strip() == "oom" for x in lines):
        return {"oom": True}
    try:
        res = json.loads(lines[-1]) if lines else {}
    except ValueError:
        res = {}
    if p.returncode != 0 or "error" in res or not res:
        raise RuntimeError(res.get("error") or f"the voice engine stopped (exit code {p.returncode})")
    return res


# Proven: tests/test_worker.py "4 hangs with progress between them: job still finishes", "hangs without progress fail
# after CHILD_TRIES".
def run_tts(job: dict, d: Path, refs: dict) -> tuple[Path, str, str]:
    """Read every piece in the cloned voice and join them. Finished pieces are kept in d\\pieces (named by model,
    seed, voice and text), so a restart, a lost lease or Run again carries on instead of starting over."""
    model, device = pick_tts(job)
    tries = 0
    while True:
        spec = {"chunks": job["chunks"], "refs": refs, "model_dir": str(MODELS / model),
                "model": model, "device": device, "seed": int(job["seed"]), "pieces": str(WORK / "pieces"),
                "out": str(d / "joined.wav")}
        (d / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        progress(job, "Loading the voice model", device="gpu" if device == "cuda" else "cpu", model=model)
        out_file, err_file = d / "tts.out", d / "tts.log"
        job["_new"] = False
        # the limit grows with each retry in a row (4, 8, 12 min on the card): a real hang is caught fast, a slow but
        # working piece gets more time
        limit = PIECE_TIMEOUT["gpu" if device == "cuda" else "cpu"] * (1 + tries)
        with out_file.open("w", encoding="utf-8") as out, err_file.open("a", encoding="utf-8", errors="replace") as err:
            p = start_child([str(TTS_PY), "-E", "-s", str(HERE / "tts_engine.py"), str(d / "spec.json")], out, err, d)
            try:
                res = watch(job, p, out_file, len(job["chunks"]), device, model, "Reading the text in the voice", limit)
            except Lost:
                raise
            except RuntimeError as e:
                if job.get("_new"):   # it finished new pieces before hanging: a fresh set of tries
                    tries = 0
                tries += 1
                if tries >= CHILD_TRIES:
                    raise
                log(f"{job['id']}: {e}; starting the engine again (finished pieces are kept)")
                continue
        # Out of memory counts as a try too, but gets two more: another program is often only briefly in the way.
        if res.get("oom"):
            tries += 1
            if tries >= CHILD_TRIES + 2:
                raise RuntimeError("the graphics card kept running out of memory")
            log(f"{job['id']}: graphics card out of memory; waiting, then carrying on with the same model")
            time.sleep(30)
            if device == "cuda":
                wait_gpu(job, dict(TTS_MODELS)[model])
            continue
        job["uncertain"] = int(res.get("uncertain") or 0)
        return d / "joined.wav", model, "gpu" if device == "cuda" else "cpu"


# Returns the words spoken in the reference; empty when nothing was understood (the server then fails the job).
def run_stt(job: dict, d: Path) -> str:
    device = wait_gpu(job, STT_MIN_FREE_MB)
    out_file, err_file = d / "stt.out", d / "stt.log"
    progress(job, "Writing down what is said in the reference", device="gpu" if device == "cuda" else "cpu")
    with out_file.open("w", encoding="utf-8") as out, err_file.open("w", encoding="utf-8", errors="replace") as err:
        p = start_child([str(TTS_PY), "-E", "-s", str(HERE / "stt_engine.py"), "--input", str(d / "ref.wav"),
                         "--model-dir", str(MODELS / STT_MODEL), "--device", device], out, err, d)
        res = watch(job, p, out_file, None, device, STT_MODEL, "Writing down what is said",
                    600 if device == "cuda" else PIECE_TIMEOUT["cpu"])   # no pieces to count: the whole run must fit
    return str(res.get("text") or "")


def run_vc(job: dict, d: Path, ref: Path) -> Path:
    """Seed-VC (separately installed program, GPL-3.0, pinned commit): changes input.wav into the voice. It splits
    long input itself, with overlaps."""
    device = wait_gpu(job, VC_MIN_FREE_MB)
    outdir = d / "vc-out"
    shutil.rmtree(outdir, ignore_errors=True)
    outdir.mkdir()
    seconds = wav_seconds(d / "input.wav")
    out_file, err_file = d / "vc.out", d / "vc.log"
    args = [str(VC_PY), "-E", "-s", str(HERE / "vc_engine.py"), "--seed-vc", str(SEED_VC), "--source", str(d / "input.wav"),
            "--target", str(ref), "--output", str(outdir), "--device", device]
    progress(job, "Changing the recording into the voice", device="gpu" if device == "cuda" else "cpu", model="seed-vc")
    with out_file.open("w", encoding="utf-8") as out, err_file.open("w", encoding="utf-8", errors="replace") as err:
        p = start_child(args, out, err, SEED_VC)
        # Seed-VC reports no progress, so the only guard against a hang is a limit that grows with the recording.
        limit = (1800 + seconds * (2 if device == "cuda" else 20)) * 100 / GPU_SHARE
        t0 = time.time()
        last_beat = 0.0
        try:
            while p.poll() is None:
                time.sleep(5)
                if time.time() - t0 > limit:
                    raise RuntimeError(f"changing the recording took longer than {limit // 60:.0f} minutes")
                if time.time() - last_beat > HEARTBEAT_SECONDS:
                    last_beat = time.time()
                    progress(job, "Changing the recording into the voice" + (" (processor: slow)" if device == "cpu" else ""),
                             device="gpu" if device == "cuda" else "cpu", model="seed-vc")
        finally:
            kill_tree(p)
    lines = out_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    try:
        res = json.loads(lines[-1]) if lines else {}
    except ValueError:
        res = {}
    if p.returncode != 0 or not res.get("out"):
        tail = (err_file.read_text(encoding="utf-8", errors="replace").strip().splitlines() or ["unknown error"])[-1]
        raise RuntimeError(res.get("error") or tail[:300])
    out = Path(res["out"])
    if out.resolve().parent != outdir.resolve() or not out.exists():
        raise RuntimeError("the voice changer wrote its result somewhere unexpected")
    return out


# ---------- one job ----------
# Tells the server the job is done, three tries. It never raises: the file is already saved, and saved.json stops a
# second copy when the job is handed out again.
# False = the server could not be told: the work folder must stay, resend_reports() tries again later.
def report(job: dict, tries: int = 3, **data) -> bool:
    for n in range(tries):
        try:
            r = api("POST", f"/api/worker/jobs/{job['id']}/result", data={"attempt": job["attempt"], **data})
            if r.status_code in (404, 409):
                log(f"{job['id']} finished but the server no longer holds this attempt")
                return True
            r.raise_for_status()
            return True
        except requests.RequestException as e:
            log(f"{job['id']} result report failed ({e}), try {n + 1} of {tries}")
            if n + 1 < tries:
                time.sleep(10 * (n + 1))
    log(f"{job['id']}: the server could not be told yet")
    return False


def send(job: dict, what: str, data, ctype: str, size: int | None = None) -> None:
    """An app job's result to the server (raw body). Lost when the server no longer gives us the job."""
    n = size if size is not None else len(data)
    r = api("POST", f"/api/worker/jobs/{job['id']}/{what}", params={"attempt": job["attempt"]}, data=data,
            headers={**H, "Content-Type": ctype, "Content-Length": str(n)}, timeout=600)
    if r.status_code in (404, 409):
        raise Lost()
    r.raise_for_status()


def mark_saved(d: Path, saved: Path, extra: dict, attempt: int = 0) -> None:
    """Remember in the work folder that the file is in MyDrive, so a re-claim (lost result report) only reports it."""
    try:
        (d / "saved.json").write_text(json.dumps({"name": saved.name, "extra": extra, "attempt": attempt}), encoding="utf-8")
    except OSError as e:
        log(f"could not write the saved marker: {e}")


# Proven: tests/test_worker.py "saved marker found, only known fields", "saved marker can't point outside the save
# folder".
def already_saved(d: Path) -> tuple[Path, dict] | None:
    try:
        m = json.loads((d / "saved.json").read_text(encoding="utf-8"))
        f = SAVE_DIR / str(m["name"])
        if f.resolve().parent == SAVE_DIR.resolve() and f.is_file():
            return f, {k: v for k, v in dict(m.get("extra") or {}).items() if k in ("device", "model", "seconds", "uncertain")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def resend_reports() -> None:
    """Before every question for work: files that are saved but whose report never arrived. The page shows them as done
    as soon as the server is back, and no second copy is made. Proven: tests/test_worker.py "lost report ..."."""
    for marker in WORK.glob("*/saved.json"):
        d = marker.parent
        done = already_saved(d) if ID.match(d.name) else None
        try:
            attempt = int(json.loads(marker.read_text(encoding="utf-8"))["attempt"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if done and report({"id": d.name, "attempt": attempt}, tries=1, saved=f"{SAVE_DIR.name}/{done[0].name}", **done[1]):
            shutil.rmtree(d, ignore_errors=True)


# Written into the comment tag of every file, so the audio always says it is AI-generated.
def label(model: str) -> str:
    return f"AI-generated voice (Echo-VC, {model})"


# One job from start to finish: check it, fetch its input, run the engine, encode, save or send, report.
# Lost = stop quietly. Any other error = tell the server. After the file is saved an error is never reported as a
# failure.
def run_job(job: dict) -> None:
    jid = str(job.get("id"))
    if not ID.match(jid) or job.get("kind") not in ("speak", "try", "convert", "transcribe") \
            or not isinstance(job.get("attempt"), int) or job.get("format") not in ("mp3", "wav", "flac") \
            or (job.get("format") == "flac") != bool(job.get("app")):
        log(f"server sent an invalid job: {jid}")
        return
    d = WORK / jid
    d.mkdir(parents=True, exist_ok=True)
    for f in d.glob("*.part"):
        f.unlink(missing_ok=True)
    saved, told = None, True
    try:
        kind = job["kind"]
        done_before = already_saved(d)
        if done_before and kind in ("speak", "convert"):   # saved last time, but the server never heard: just tell it
            saved, extra = done_before
            log(f"{jid}: already saved as {saved.name}; reporting it again")
            if report(job, saved=f"{SAVE_DIR.name}/{saved.name}", **extra):
                shutil.rmtree(d, ignore_errors=True)
            return
        if kind == "transcribe":
            download(f"/api/worker/jobs/{jid}/input", job, d / "ref.wav", 50 << 20)
            checked_wav(d / "ref.wav", REF_MAX_SECONDS)
            report(job, text=run_stt(job, d), device="gpu")
        elif kind in ("speak", "try"):
            download(f"/api/worker/jobs/{jid}/input", job, d / "chunks.json", 8 << 20)
            chunks = json.loads((d / "chunks.json").read_text(encoding="utf-8")).get("chunks")
            if not isinstance(chunks, list) or not chunks or not all(isinstance(c, dict) and isinstance(c.get("text"), str) for c in chunks):
                raise RuntimeError("the server sent no text pieces")
            if not isinstance(job.get("seed"), int):
                raise RuntimeError("the server sent a job without a seed")
            wanted = job_refs(job)
            job["chunks"] = [{"text": c["text"][:2000], "pause": "p" if c.get("pause") == "p" else "s",
                              "mood": c.get("mood") if isinstance(c.get("mood"), str) else "calm", "gap": gap_of(c)} for c in chunks]
            (d / "chunks.json").unlink(missing_ok=True)   # the text lives on in spec.json until this folder goes
            if any(c["mood"] not in wanted for c in job["chunks"]):
                raise RuntimeError("a part of the text needs a mood the server sent no recording for")
            refs = {m: {"wav": str(voice_file(job, m, r["hash"])), "text": r["text"], "hash": r["hash"]} for m, r in wanted.items()}
            joined, model, dev = run_tts(job, d, refs)
            progress(job, "Sending to the app" if job.get("app") else "Saving to MyDrive" if kind == "speak" else "Sending the sample",
                     device=dev, model=model)
            if job.get("app"):   # 0.3.0: another app asked; the audio and timings go back to the server, not to MyDrive
                enc = d / "final.flac"
                encode(joined, enc, "flac", label(model))
                send(job, "app-timings", (Path(str(joined) + ".timings.json")).read_bytes(), "application/json")
                with enc.open("rb") as fh:
                    send(job, "app-audio", fh, "audio/flac", enc.stat().st_size)
                report(job, saved="sent to the app", device=dev, model=model, seconds=f"{wav_seconds(joined):.1f}",
                       uncertain=job.get("uncertain", 0))
            elif kind == "try":
                enc = d / "preview.mp3"
                encode(joined, enc, "mp3", label(model), bitrate="96k")
                with enc.open("rb") as fh:
                    r = api("POST", f"/api/worker/jobs/{jid}/preview", params={"attempt": job["attempt"]}, data=fh,
                            headers={**H, "Content-Length": str(enc.stat().st_size)}, timeout=60)
                if r.status_code in (404, 409):
                    raise Lost()
                r.raise_for_status()
                report(job, device=dev, model=model, seconds=f"{wav_seconds(joined):.1f}")
            else:
                enc = d / f"final.{job['format']}"
                encode(joined, enc, job["format"], label(model))
                saved = place(file_name(job, job["format"]), enc)
                mark_saved(d, saved, dict(device=dev, model=model, seconds=f"{wav_seconds(joined):.1f}", uncertain=job.get("uncertain", 0)), job["attempt"])
                told = report(job, saved=f"{SAVE_DIR.name}/{saved.name}", device=dev, model=model, seconds=f"{wav_seconds(joined):.1f}",
                              uncertain=job.get("uncertain", 0))
        else:   # convert
            download(f"/api/worker/jobs/{jid}/input", job, d / "input.wav")
            checked_wav(d / "input.wav", INPUT_MAX_SECONDS)
            ref = voice_file(job)
            out = run_vc(job, d, ref)
            progress(job, "Saving to MyDrive", model="seed-vc")
            enc = d / f"final.{job['format']}"
            encode(out, enc, job["format"], label("seed-vc"))
            saved = place(file_name(job, job["format"]), enc)
            mark_saved(d, saved, dict(model="seed-vc", seconds=f"{wav_seconds(out):.1f}"), job["attempt"])
            told = report(job, saved=f"{SAVE_DIR.name}/{saved.name}", model="seed-vc", seconds=f"{wav_seconds(out):.1f}")
        log(f"{jid} done ({kind})" + (f": {saved}" if saved else ""))
        if told:   # else saved.json is still needed
            shutil.rmtree(d, ignore_errors=True)
    except Lost:
        log(f"{jid}: the server no longer gives us this job; stopped")
        if job.get("app"):
            shutil.rmtree(d, ignore_errors=True)   # app jobs keep no text behind (finished pieces stay, by hash)
    except Exception as e:
        log(f"{jid} failed: {e.__class__.__name__}" if job.get("app") else f"{jid} failed: {e}")
        if job.get("app"):
            shutil.rmtree(d, ignore_errors=True)
        if saved is not None:
            return
        msg = str(e)[:400]
        if job.get("app") and any(c["text"][:24] in msg for c in job.get("chunks") or [] if len(c["text"]) >= 8):
            msg = f"{e.__class__.__name__} while reading the text"   # never send the app's text back in an error
        try:
            api("POST", f"/api/worker/jobs/{jid}/fail", timeout=30, data={"error": msg, "attempt": job["attempt"]})
        except requests.RequestException:
            pass


# Proven: tests/test_worker.py "clean_work: old failed folder removed, fresh kept, stale partial removed".
def clean_work() -> None:
    """Work folders of failed jobs after KEEP_FAILED_DAYS, finished pieces not used for 14 days, and hidden partial
    files in the save folder older than an hour. Only names this app makes."""
    now = time.time()
    if WORK.is_dir():   # the text of a job cut off by a crash or power cut (runs at start and between jobs only)
        for d in WORK.iterdir():
            if ID.match(d.name) and d.is_dir() and not d.is_symlink():
                for name in ("spec.json", "chunks.json"):
                    try:
                        (d / name).unlink(missing_ok=True)
                    except OSError:
                        pass
    if KEEP_FAILED_DAYS > 0 and WORK.is_dir():
        for d in WORK.iterdir():
            try:
                if ID.match(d.name) and d.is_dir() and not d.is_symlink() and now - d.stat().st_mtime > KEEP_FAILED_DAYS * 86400:
                    shutil.rmtree(d)
            except OSError as e:
                log(f"could not remove {d}: {e}")
    pieces = WORK / "pieces"
    if pieces.is_dir():
        for f in pieces.glob("*.wav"):
            try:
                if SHA.match(f.stem) and now - f.stat().st_mtime > 14 * 86400:
                    f.unlink()
            except OSError:
                pass
    if SAVE_DIR.is_dir():
        for f in SAVE_DIR.glob(".*.echo-vc-partial"):
            try:
                if f.is_file() and now - f.stat().st_mtime > 3600:
                    f.unlink()
            except OSError:
                pass


# Ask for work every 5 seconds, one job at a time. Server unreachable: wait longer each time, at most 2 minutes.
# Plain http is refused because the token and the voices travel with every call (untested).
def main() -> None:
    if not URL.startswith("https://") or not TOKEN:
        sys.exit("ECHO_VC_URL must be an https:// address and ECHO_VC_WORKER_TOKEN must be set (worker.env).")
    for p in (WORK, MODELS, VOICE_CACHE):
        p.mkdir(parents=True, exist_ok=True)
    if GPU_SHARE < 100:
        import psutil  # noqa: F401  (the brake needs it: better no worker than one without its limit)
    job_object()
    log(f"Echo-VC worker on {socket.gethostname()} -> {URL}, GPU free {gpu_free_mb()} MB")
    backoff, next_clean = 5, 0.0
    while True:
        if save_folder_gone():
            sys.exit("The save folder was deleted and made again: starting over with the new one.")    # systemd restarts the worker
        try:
            if time.time() >= next_clean:
                next_clean = time.time() + 3600
                clean_work()
            resend_reports()
            r = api("POST", "/api/worker/next", timeout=30)
            r.raise_for_status()
            body = r.json()
            prune_voices(body.get("keep_voices"))
            job = body.get("job")
            backoff = 5
            if job:
                log(f"job {job.get('id')}: {job.get('kind')}")
                run_job(job)
                continue
        except (requests.RequestException, ValueError) as e:
            log(f"server not reachable: {e}")
            backoff = min(backoff * 2, 120)
            time.sleep(backoff)
            continue
        except Exception as e:
            log(f"unexpected error: {e}")
            time.sleep(30)
            continue
        time.sleep(5)


if __name__ == "__main__":
    main()
