"""Echo-VC server: a voice clone at home. Make a voice from a few recordings, then type text and get it read in
that voice, or change a recording into that voice. The audio lands in a MyDrive folder.

Runs all the time (Docker on the main server); a GPU worker PC does the voice work and saves the files into its
synced MyDrive folder. The server keeps the voices (owner data) and history records, never the made audio (only a
short "Try this voice" sample, for an hour).

Voices: voices/<id>/voice.json + the uploaded originals + clip-<n>.wav (24 kHz mono) + ref.wav (the 6-15 s
reference the model copies). State `preparing` (the worker writes down what is said in ref.wav) -> `ready`.
Deleting moves the voice to the bin (trash/<id>) for BIN_DAYS; "Delete now" removes it for good.

Jobs (jobs/<id>/job.json), kinds:
  speak      text -> chunks.json (pieces of a few sentences); the worker reads them in order and keeps each finished
             piece, so a restart carries on where it stopped
  try        one short sentence; the worker sends the sample back (preview.mp3, kept PREVIEW_MINUTES)
  convert    an uploaded recording (input.wav) changed into the voice
  transcribe the worker writes down what is said in a voice's ref.wav (needed by the voice model)
States: ready -> working (lease + attempt number, renewed every 20 s) -> done / failed. A lease that runs out
puts the job back to ready; it fails only after MAX_ATTEMPTS claims in a row that finished no new piece.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import unquote

from fastapi import FastAPI, Form, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    import chunker
except ImportError:   # tests import this file from the repository root
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import chunker

# --- Settings: read from the environment here and nowhere else ---
VERSION = "0.3.2"
APP_DIR = Path(__file__).resolve().parent
DATA = Path(os.environ.get("ECHO_VC_DATA", "/data"))
JOBS, VOICES, TRASH, TMP = DATA / "jobs", DATA / "voices", DATA / "trash", DATA / "tmp"
# read once, then removed from the environment: ffmpeg runs with a minimal environment anyway
WORKER_TOKEN = os.environ.pop("ECHO_VC_WORKER_TOKEN", "")
if WORKER_TOKEN and len(WORKER_TOKEN) < 32:
    sys.exit("ECHO_VC_WORKER_TOKEN must be at least 32 characters (make one with: openssl rand -hex 32).")
# 0.3.0 app-to-app API (/api/app/*): off unless this token is set; another app on the home network sends it as
# "Authorization: Bearer <token>". Its jobs are kept apart from the owner's own (see the app API section).
APP_TOKEN = os.environ.pop("ECHO_VC_APP_TOKEN", "")
if APP_TOKEN and len(APP_TOKEN) < 32:
    sys.exit("ECHO_VC_APP_TOKEN must be at least 32 characters (make one with: openssl rand -hex 32).")
APP_VOICES = {x.strip() for x in os.environ.get("ECHO_VC_APP_VOICES", "").split(",") if x.strip()}   # empty = all
MAX_APP_ACTIVE = int(os.environ.get("ECHO_VC_APP_MAX_ACTIVE", "2"))
MAX_APP_HELD = 10             # finished app jobs kept at once (the app downloads, then deletes them)
APP_MAX_TEXT = int(os.environ.get("ECHO_VC_APP_MAX_TEXT", "60000"))
APP_KEEP_HOURS = int(os.environ.get("ECHO_VC_APP_KEEP_HOURS", "24"))
MAX_APP_AUDIO_MB = 500
WORKER_NAME = os.environ.get("ECHO_VC_WORKER_NAME", "the GPU PC")
LEASE_SECONDS = int(os.environ.get("ECHO_VC_LEASE_SECONDS", "900"))   # the worker renews it every 20 seconds
MAX_ATTEMPTS = int(os.environ.get("ECHO_VC_MAX_ATTEMPTS", "3"))       # claims in a row without a new finished piece
KEEP_DAYS = int(os.environ.get("ECHO_VC_KEEP_DAYS", "365"))           # history records (and the text, for Run again)
BIN_DAYS = int(os.environ.get("ECHO_VC_BIN_DAYS", "30"))
PREVIEW_MINUTES = 60
MAX_ACTIVE = int(os.environ.get("ECHO_VC_MAX_ACTIVE", "25"))
MAX_TEXT = int(os.environ.get("ECHO_VC_MAX_TEXT", "300000"))          # characters in one Speak job
MAX_UPLOAD_MB = int(os.environ.get("ECHO_VC_MAX_UPLOAD_MB", "200"))
MAX_CLIP_MINUTES = 30
MAX_CONVERT_MINUTES = int(os.environ.get("ECHO_VC_MAX_CONVERT_MINUTES", "120"))
MIN_FREE_MB = 2048            # free space that must remain on /data after an upload
FFMPEG = os.environ.get("ECHO_VC_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("ECHO_VC_FFPROBE", "ffprobe")
FFMPEG_TIMEOUT = int(os.environ.get("ECHO_VC_FFMPEG_TIMEOUT", "900"))
# Input formats ffmpeg may open (demuxer names). Playlist-like formats (hls, concat, ffconcat, image2...) would read
# other files on this server, so they are never in the list.
FORMATS = "mp3,wav,flac,ogg,mov,mp4,m4a,matroska,webm,aac"
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("ECHO_VC_ALLOWED_HOSTS", "").split(",") if h.strip()}
TRUSTED_PROXIES_RAW = os.environ.get("ECHO_VC_TRUSTED_PROXIES", "")
ID = re.compile(r"^[a-f0-9]{32}\Z")        # voices and jobs: uuid4 hex, made here, checked before any path join
SHA = re.compile(r"^[a-f0-9]{64}\Z")
FORMAT_OUT = ("mp3", "wav")
KINDS = ("speak", "try", "convert", "transcribe")
ACTIVE = ("ready", "working")
CONSENT = "This is my own voice, or the speaker has given me permission to clone it."
TRY_TEXT = "Hello! This is a short sample, so you can hear how this voice sounds before making something longer."

# All state in memory: jobs and voices mirror the JSON files under /data and are only changed under `lock`.
for d in (JOBS, VOICES, TRASH, TMP):
    d.mkdir(parents=True, exist_ok=True)
jobs: dict[str, dict] = {}
voices: dict[str, dict] = {}
lock = threading.Lock()
convert_slot = threading.Semaphore(1)   # one ffmpeg conversion at a time
worker_seen = {"at": 0.0, "device": None}


# ---------- small helpers ----------
def one_line(s, limit: int = 300) -> str | None:
    """Untrusted text (names, file names, worker messages) as one plain line: no control or direction characters."""
    if s is None or s == "":
        return None
    s = re.sub("[‎‏‪-‮⁦-⁩]", "", str(s))
    return re.sub("[\x00-\x1f\x7f  ]+", " ", s).strip()[:limit] or None


def new_id() -> str:
    return uuid.uuid4().hex


# Temp name, then rename: a crash leaves the old file or the new one, never half a file.
def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def first_words(text: str, n: int = 6) -> str:
    return " ".join(text.split()[:n])[:80] or "text"


def own_name(name: str | None) -> str | None:
    """The file name the owner typed (optional): one plain line, no .mp3/.wav ending, at most 80 characters.
    The worker makes it safe for Windows; empty = name from the first words / the upload."""
    s = re.sub(r"\s+", " ", str(name or ""))   # tabs/new lines become spaces first
    s = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", s).strip()
    s = re.sub(r"\.(mp3|wav)$", "", s, flags=re.I).strip()
    if len(s) > 80:
        raise HTTPException(400, "Keep the file name to 80 characters.")
    return s if any(ch.isalnum() for ch in s) else None   # only symbols: use the usual name instead


# Uploads are untrusted. Every ffmpeg/ffprobe call goes through run_ff and names the formats and protocols it may open.
# ---------- audio (ffprobe / ffmpeg) ----------
def run_ff(args: list[str], timeout: int = FFMPEG_TIMEOUT) -> subprocess.CompletedProcess:
    """ffmpeg/ffprobe with a minimal environment, no stdin, a time limit; never via a shell."""
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    except subprocess.TimeoutExpired:
        raise ValueError(f"Reading that audio took longer than {timeout // 60} minutes.") from None


# Stops a playlist that points at another file on this server (such as login.json).
# Proven: tests/test_server.py "HLS playlist pointing at login.json refused", "ffconcat list refused".
def probe(path: Path) -> tuple[str, float]:
    """(format name, seconds) of an uploaded file. Only FORMATS, only local file access, must contain audio."""
    p = run_ff([FFPROBE, "-v", "error", "-format_whitelist", FORMATS, "-protocol_whitelist", "file",
                "-show_entries", "format=format_name,duration:stream=codec_type", "-of", "json", str(path)], 120)
    try:
        info = json.loads(p.stdout or "{}")
        fmt = info["format"]["format_name"]
        seconds = float(info["format"].get("duration") or 0)
    except (ValueError, KeyError, TypeError):
        raise ValueError("That file is not audio Echo-VC can read (MP3, WAV, M4A, FLAC, OGG or WebM).") from None
    if p.returncode != 0 or not any(s.get("codec_type") == "audio" for s in info.get("streams", [])):
        raise ValueError("That file has no sound Echo-VC can read (MP3, WAV, M4A, FLAC, OGG or WebM).")
    return fmt, seconds


def to_wav(src: Path, dest: Path, rate: int, max_seconds: float) -> float:
    """Decode to 16-bit mono WAV, at most max_seconds (a file that lies about its length is cut, not trusted).
    Returns the real length in seconds."""
    p = run_ff([FFMPEG, "-nostdin", "-y", "-v", "error", "-format_whitelist", FORMATS, "-protocol_whitelist", "file",
                "-i", str(src), "-t", f"{max_seconds:.0f}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(rate),
                "-c:a", "pcm_s16le", "-f", "wav", str(dest)])
    if p.returncode != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise ValueError("Could not read that audio: " + ((p.stderr or "").strip().splitlines() or ["unknown error"])[-1][:200])
    seconds = (dest.stat().st_size - 44) / (rate * 2)
    if seconds < 1:
        dest.unlink(missing_ok=True)
        raise ValueError("That recording has (almost) no sound in it.")
    return seconds


def loudness(path: Path) -> float:
    """Mean volume in dB (about -20 for normal speech, below -55 is silence)."""
    p = run_ff([FFMPEG, "-nostdin", "-v", "info", "-format_whitelist", "wav", "-protocol_whitelist", "file",
                "-i", str(path), "-af", "volumedetect", "-f", "null", "-"], 300)
    m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", p.stderr or "")
    return float(m.group(1)) if m else -99.0


# Pauses in the first `upto` seconds, as (start, end). A pause still open at the end is closed at `upto`.
def silences(path: Path, upto: float) -> list[tuple[float, float]]:
    p = run_ff([FFMPEG, "-nostdin", "-v", "info", "-format_whitelist", "wav", "-protocol_whitelist", "file",
                "-t", f"{upto:.1f}", "-i", str(path), "-af", "silencedetect=noise=-35dB:d=0.25", "-f", "null", "-"], 120)
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", p.stderr or "")]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", p.stderr or "")]
    return list(zip(starts, ends + [upto] * (len(starts) - len(ends))))


def pick_reference(clip: Path, clip_seconds: float, start: float | None = None) -> tuple[float, float]:
    """The part of a clip the model copies: 6-15 s of speech, starting after any silence at the start and ending in a
    pause (so no word is cut). `start` = the owner's own choice (Advanced)."""
    gaps = silences(clip, min(clip_seconds, (start or 0) + 25))
    if start is None:
        start = 0.0
        if gaps and gaps[0][0] <= 0.05:   # silence at the very beginning
            start = max(0.0, gaps[0][1] - 0.1)
    start = max(0.0, min(start, clip_seconds - 3))
    ends = [s for s, _ in gaps if start + 6 <= s <= start + 15]
    end = min(ends, key=lambda s: abs(s - (start + 11))) if ends else min(start + 12, clip_seconds)
    return round(start, 2), round(end + 0.15, 2) if end + 0.15 <= clip_seconds else round(end, 2)


REF_LEVEL = -20.0   # dB: every reference part is set to this speech loudness, so moods don't jump in volume


def cut(src: Path, dest: Path, start: float, end: float) -> None:
    """The reference part: cut, rumble/offset removed (50 Hz high-pass), then set to REF_LEVEL with one fixed gain
    (a peak limiter stops clipping; no compressor, so the delivery itself is untouched)."""
    raw = dest.with_name(dest.stem + ".raw.wav")
    try:
        p = run_ff([FFMPEG, "-nostdin", "-y", "-v", "error", "-format_whitelist", "wav", "-protocol_whitelist", "file",
                    "-ss", f"{start:.2f}", "-i", str(src), "-t", f"{end - start:.2f}", "-af", "highpass=f=50",
                    "-c:a", "pcm_s16le", str(raw)], 120)
        if p.returncode != 0 or not raw.exists():
            raise ValueError("Could not cut the reference part out of the recording.")
        level = loudness(raw)
        gain = 0.0 if level < -55 else max(-15.0, min(15.0, REF_LEVEL - level))
        p = run_ff([FFMPEG, "-nostdin", "-y", "-v", "error", "-format_whitelist", "wav", "-protocol_whitelist", "file",
                    "-i", str(raw), "-af", f"volume={gain:.2f}dB,alimiter=limit=0.89:level=disabled",
                    "-c:a", "pcm_s16le", str(dest)], 120)
        if p.returncode != 0 or not dest.exists():
            raise ValueError("Could not level the reference part.")
    finally:
        raw.unlink(missing_ok=True)


# ---------- voices ----------
# The id is checked again here, so no caller can build a path outside voices/ (untested on its own; routes check first).
def voice_dir(vid: str) -> Path:
    if not ID.match(vid):
        raise ValueError("bad voice id")
    return VOICES / vid


def save_voice(v: dict) -> None:
    write_json((TRASH if v.get("deleted") else VOICES) / v["id"] / "voice.json", v)


# Words in a recording's file name that point to a mood (name_mood).
MOODS = chunker.MOODS
MOOD_WORDS = {"calm": "calm", "teaching": "teaching", "teach": "teaching", "excited": "excited", "excitement": "excited",
              "question": "question", "questions": "question", "serious": "serious", "heartfelt": "serious",
              "story": "story", "storytelling": "story", "preaching": "preaching", "preach": "preaching",
              "emphasis": "preaching"}


def ref_of(v: dict, mood: str = "calm") -> dict | None:
    """A voice's reference for one mood (calm = the main one), or None if not set / still being cut."""
    r = v.get("ref") if mood == "calm" else (v.get("moods") or {}).get(mood)
    return r if r and r.get("sha256") else None


def ref_name(mood: str) -> str:
    if mood not in MOODS:
        raise ValueError("bad mood")
    return "ref.wav" if mood == "calm" else f"ref-{mood}.wav"


def name_mood(name: str) -> str | None:
    """The mood a recording's file name points to: whole words only, and only if exactly one mood matches."""
    found = {MOOD_WORDS[w] for w in re.split(r"[^a-z]+", (name or "").lower()) if w in MOOD_WORDS}
    return found.pop() if len(found) == 1 else None


# What the browser gets: no file names, no checksums.
def public_voice(v: dict) -> dict:
    ref = v.get("ref") or {}
    moods = {}
    for m, r in (v.get("moods") or {}).items():
        state = "failed" if r.get("error") else "ready" if r.get("text") else "preparing"
        moods[m] = {"clip": r.get("clip"), "text": r.get("text"), "auto_text": r.get("auto_text"), "state": state,
                    "error": r.get("error"), "audio": bool(r.get("sha256"))}
    return {"id": v["id"], "name": v["name"], "state": v["state"], "error": v.get("error"), "created": v["created"],
            "deleted": v.get("deleted"), "clips": [{k: c[k] for k in ("id", "name", "seconds")} for c in v["clips"]],
            "ref": {k: ref.get(k) for k in ("clip", "start", "end", "text", "auto_text")} if ref else None,
            "consent": v.get("consent"), "moods": moods}


# Start-up: read every voice and job from disk and repair what a crash left half done. A damaged record is skipped
# and logged, never deleted. A job that was running goes back to waiting.
# Proven: tests/test_server.py "records survive a restart", "after a crash a half-added mood shows an error".
def load_all() -> None:
    for base, deleted in ((VOICES, False), (TRASH, True)):
        for d in sorted(base.iterdir()):
            f = d / "voice.json"
            if not (d.is_dir() and ID.match(d.name) and f.exists()):
                continue
            try:
                v = json.loads(f.read_text(encoding="utf-8"))
                if v["id"] != d.name or bool(v.get("deleted")) != deleted:
                    raise ValueError("record does not match its folder")
            except (OSError, ValueError, KeyError, TypeError) as e:
                print(f"skipped damaged voice {d.name}: {e}", flush=True)
                continue
            if v.pop("ref_pending", None) and not v.get("ref"):   # crashed while making the first reference
                v.update(state="failed", error="Getting the voice ready was interrupted. Add the recording again.")
                save_voice(v)
            for m, r in (v.get("moods") or {}).items():
                if not r.get("sha256") and not r.get("error"):   # crashed while it was being cut
                    r.pop("pending", None)
                    r["error"] = "Adding this mood was interrupted. Pick its recording again."
                    save_voice(v)
            voices[v["id"]] = v
            level_old_reference(v, d)
    for d in sorted(JOBS.iterdir()):
        f = d / "job.json"
        if not (d.is_dir() and ID.match(d.name)):
            continue
        if not f.exists():   # an upload that never became a job
            shutil.rmtree(d, ignore_errors=True)
            continue
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
            if job["id"] != d.name or job["kind"] not in KINDS:
                raise ValueError("record does not match its folder")
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"skipped damaged job {d.name}: {e}", flush=True)
            continue
        jobs[job["id"]] = job
        if job["status"] == "working":
            job.update(status="ready", stage=f"Waiting for {WORKER_NAME}", lease=None)
            save_job(job)
    for f in TMP.iterdir():   # half-received uploads from before a restart
        f.unlink(missing_ok=True) if f.is_file() else None


def level_old_reference(v: dict, d: Path) -> None:
    """References made before 0.2.0 were not levelled; cut them again once from the same part of the same recording
    (the words stay right). Jobs already waiting with the old one fail at claim ("reference changed")."""
    ref = v.get("ref")
    if not ref or ref.get("levelled"):
        return
    clip = next((c for c in v.get("clips", []) if c["id"] == ref.get("clip")), None)
    try:
        if not clip or not (d / clip["file"]).exists():
            raise ValueError("its recording is missing")
        tmp = d / f"ref-{secrets.token_hex(4)}.wav"
        try:
            cut(d / clip["file"], tmp, ref["start"], ref["end"])
            tmp.replace(d / "ref.wav")
        finally:
            tmp.unlink(missing_ok=True)
        ref.update(sha256=sha256_file(d / "ref.wav"), levelled=True)
        save_voice(v)
        print(f"voice {v['id']}: reference levelled", flush=True)
    except (OSError, ValueError, KeyError) as e:
        print(f"voice {v['id']}: reference not levelled ({e}); kept as it was", flush=True)


# The voice, or 404 (unknown or badly shaped id). ready=True also refuses a voice that is unfinished or in the bin.
def get_voice(vid: str, ready: bool = False) -> dict:
    v = voices.get(vid) if isinstance(vid, str) and ID.match(vid) else None
    if not v:
        raise HTTPException(404, "No such voice.")
    if ready and (v.get("deleted") or v["state"] != "ready"):
        raise HTTPException(409, "That voice is not ready yet." if not v.get("deleted") else "That voice is in the bin.")
    return v


editing: dict[str, int] = {}   # voice id -> uploads / reference changes in progress (not jobs, but same rule)


def busy_with(vid: str) -> bool:
    """A waiting/running job uses the voice, or a recording is being added / the reference changed right now.
    Caller holds the lock."""
    return editing.get(vid, 0) > 0 or any(j.get("voice_id") == vid and j["status"] in ACTIVE and j["kind"] != "transcribe"
                                          for j in jobs.values())


def end_transcribe_locked(vid: str, why: str, mood: str | None = None) -> None:
    """A voice's pending 'write down the reference' step is no longer needed (voice deleted, reference replaced).
    Caller holds the lock. A worker still on it gets 409 at its next call and stops."""
    for j in jobs.values():
        if j.get("voice_id") == vid and j["kind"] == "transcribe" and j["status"] in ACTIVE and \
                (mood is None or j.get("mood", "calm") == mood):
            j.update(status="failed", stage="Failed", error=why, finished=time.time(), lease=None, waiting=False)
            save_job(j)
            v = voices.get(vid)
            r = ref_of(v, j.get("mood", "calm")) if v else None
            if r and r["sha256"] == j.get("voice_hash") and not r.get("text"):   # its words will never come now
                if j.get("mood", "calm") == "calm":
                    v.update(state="failed", error="Writing down the reference part was stopped. Type its words below, or pick the part again.")
                else:
                    r["error"] = "Writing down its words was stopped. Type them below, or pick the recording again."
                save_voice(v)


class Editing:
    """Marks a voice as being changed (under the lock, refused if it is in the bin or gone) for the whole upload or
    reference change, so it can't be deleted or moved meanwhile. check_jobs also refuses while a job uses the voice.
    Proven: tests/test_server.py "no delete / bin while a recording is being added", "mood can't change while a job uses
    the voice"."""
    def __init__(self, v: dict, check_jobs: bool = False):
        self.v, self.check_jobs = v, check_jobs

    def __enter__(self):
        with lock:
            vid = self.v["id"]
            if voices.get(vid) is not self.v or self.v.get("deleted"):
                raise HTTPException(409, "That voice is in the bin or was deleted.")
            if self.check_jobs and busy_with(vid):
                raise HTTPException(409, "This voice is in use right now. Change it when the job (or upload) is done.")
            editing[vid] = editing.get(vid, 0) + 1
        return self

    def __exit__(self, *exc):
        with lock:
            vid = self.v["id"]
            editing[vid] = editing.get(vid, 1) - 1
            if editing[vid] <= 0:
                editing.pop(vid, None)
        return False


# ---------- jobs ----------
# Same id check as voice_dir: a job id never becomes a path outside jobs/.
def job_dir(jid: str) -> Path:
    if not ID.match(jid):
        raise ValueError("bad job id")
    return JOBS / jid


def save_job(job: dict) -> None:
    write_json(job_dir(job["id"]) / "job.json", job)


# Leaves out the lease, the reference words and the per-mood checksums: the page does not need them.
def public_job(job: dict) -> dict:
    return {k: v for k, v in job.items() if k not in ("lease", "ref_text", "voices", "refs")}


def job_voices(job: dict) -> dict:
    """mood -> reference checksum this job was made with (jobs from 0.1.x: just the main one)."""
    return job.get("voices") or {job.get("mood", "calm"): job.get("voice_hash")}


def mood_hashes(v: dict, chunks: list) -> dict:
    """The references a text needs; a tag for a mood the voice has no recording for is refused here."""
    out = {}
    for m in chunker.moods_used(chunks):
        r = ref_of(v, m)
        if not r and (v.get("moods") or {}).get(m, {}).get("pending"):
            raise HTTPException(409, f"The {m.capitalize()} recording of {v['name']} is still being added.")
        if not r:
            raise HTTPException(400, f"{v['name']} has no {m.capitalize()} recording yet. Add one under Moods on the "
                                     f"Voices page, or remove the [{m}] tag.")
        if not r.get("text"):
            raise HTTPException(409, f"The {m.capitalize()} recording of {v['name']} is not ready yet (its words are still "
                                     "being written down, or that failed: see the Voices page).")
        out[m] = r["sha256"]
    return out


# Write the job's files, then add it to the queue. capped=True refuses it (429) when MAX_ACTIVE jobs wait already.
# The seed is fixed here, so a resumed job makes the same pieces again.
def new_job(kind: str, voice: dict, *, jid: str | None = None, title: str, fmt: str = "mp3", chunks: list | None = None,
            text: str | None = None, capped: bool = True, extra: dict | None = None) -> dict:
    jid = jid or new_id()
    d = job_dir(jid)
    d.mkdir(parents=True, exist_ok=True)
    if chunks is not None:
        write_json(d / "chunks.json", {"chunks": chunks})
    if text is not None:
        (d / "text.txt").write_text(text, encoding="utf-8")
    ref = ref_of(voice, (extra or {}).get("mood", "calm")) or {}
    job = {"id": jid, "kind": kind, "voice_id": voice["id"], "voice_name": voice["name"], "voice_hash": ref.get("sha256"),
           "ref_text": ref.get("text"), "title": title, "format": fmt, "total": len(chunks) if chunks else None,
           "chars": len(text) if text else None, "seed": secrets.randbelow(2**31), "model": None, "status": "ready",
           "stage": f"Waiting for {WORKER_NAME}", "done": 0, "best_done": 0, "strikes": 0, "waiting": False,
           "percent": None, "error": None, "saved": None, "seconds": None, "device": None, "lease": None, "attempt": 0,
           "created": time.time(), "started": None, "finished": None, **(extra or {})}
    with lock:
        active = sum(1 for j in jobs.values() if j["status"] in ACTIVE)
        if capped and active >= MAX_ACTIVE:   # counted and added in one step
            shutil.rmtree(d, ignore_errors=True)
            raise HTTPException(429, f"{active} jobs are already waiting. Try again when some are done.")
        jobs[jid] = job
        save_job(job)
    return job


def fail_locked(job: dict, msg: str) -> None:
    """Failed. Caller holds the lock. Inputs stay (a failed Convert can be run again); only an app job's text is deleted.
    A failed transcribe job also puts its message on the voice or mood that was waiting for the words."""
    job.update(status="failed", stage="Failed", error=msg[:500], finished=time.time(), lease=None, waiting=False)
    save_job(job)
    if job.get("app"):
        forget_text(job)
    if job["kind"] == "transcribe":
        v = voices.get(job["voice_id"])
        r = ref_of(v, job.get("mood", "calm")) if v else None
        if r is not None and job.get("mood", "calm") != "calm" and r.get("sha256") == job.get("voice_hash"):
            r["error"] = "Could not write down what is said in this recording: " + msg[:300]
            save_voice(v)
        elif v and v["state"] == "preparing" and v.get("prep_job") == job["id"]:
            v.update(state="failed", error="Could not write down what is said in the reference part: " + msg[:300])
            save_voice(v)


def forget_text(job: dict) -> None:
    """App jobs: the text is not kept once the job is done or failed (the calling app keeps its own copy). Only the
    timings file still holds each piece's words, for the app's captions; it goes with the job (the app deletes the
    job after downloading, at most ECHO_VC_APP_KEEP_HOURS)."""
    for name in ("chunks.json", "text.txt"):
        (job_dir(job["id"]) / name).unlink(missing_ok=True)


# ---------- housekeeping ----------
# Once a minute, under the lock: expired leases, app jobs nobody started, old history, voices past their time in the
# bin.
# Proven: tests/test_server.py "lost leases without progress: fails after MAX_ATTEMPTS", "bin purge after BIN_DAYS".
def housekeeping() -> None:
    now = time.time()
    with lock:
        for j in list(jobs.values()):
            if j.get("app") and j["status"] == "ready" and now - j["created"] > APP_KEEP_HOURS * 3600:
                fail_locked(j, f"{WORKER_NAME} did not start this narration within {APP_KEEP_HOURS} hours.")
            if j["status"] == "working" and j.get("lease") and j["lease"] < now:
                if int(j.get("strikes") or 0) >= MAX_ATTEMPTS:
                    fail_locked(j, f"{WORKER_NAME} stopped answering {MAX_ATTEMPTS} times without finishing more of this job. "
                                   "Use Run again in History to try once more (finished parts are reused).")
                else:
                    j.update(status="ready", stage=f"Waiting for {WORKER_NAME} (it stopped answering)", lease=None)
                    save_job(j)
            if j["status"] not in ("done", "failed") or not j.get("finished"):
                continue
            age = now - j["finished"]
            short = j["kind"] in ("try", "transcribe")   # not history: gone after an hour
            if (short and age > PREVIEW_MINUTES * 60) or age > KEEP_DAYS * 86400 or (j.get("app") and age > APP_KEEP_HOURS * 3600):
                jobs.pop(j["id"], None)
                shutil.rmtree(job_dir(j["id"]), ignore_errors=True)
        for v in list(voices.values()):
            if v.get("deleted") and now - v["deleted"] > BIN_DAYS * 86400 and ID.match(v["id"]):
                voices.pop(v["id"], None)
                shutil.rmtree(TRASH / v["id"], ignore_errors=True)
                print(f"voice {v['id']} removed from the bin after {BIN_DAYS} days", flush=True)


# One bad record must not end the thread, so every error is only logged.
def housekeeping_loop() -> None:
    while True:
        time.sleep(60)
        try:
            housekeeping()
        except Exception as e:
            print(f"housekeeping: {e}", flush=True)


# ---------- web login (as in the other H0m3Lab tools) ----------
# The first person to open the page creates the admin login; everyone after that gets a sign-in page. PBKDF2 hash
# in /data/login.json, signed session cookie. `python echo_vc.py reset-login` removes it.
LOGIN_FILE = DATA / "login.json"
PBKDF2_ITER = 600_000
SESSION_DAYS = 30
COOKIE = "echo_vc_session"
USER_RE = re.compile(r"[A-Za-z0-9._@-]{1,64}")
MIN_PW = 12
MAX_FAILS, FAIL_WINDOW = 10, 900
fails: dict[str, tuple[int, float]] = {}
fails_lock = threading.Lock()


# Only this salted hash is stored, never the password.
# Proven: tests/test_login.py "password stored only as PBKDF2 hash".
def hash_pw(pw: str, salt: bytes | None = None, iterations: int = PBKDF2_ITER) -> str:
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        algo, iterations, salt, _ = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        return hmac.compare_digest(hash_pw(pw, bytes.fromhex(salt), int(iterations)), stored)
    except ValueError:
        return False


# None = nobody has set up the login yet. A damaged file raises, so it cannot be used to create a new login.
# Proven: tests/test_login.py "damaged login file: setup refused".
def get_login() -> dict | None:
    try:
        return json.loads(LOGIN_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


# Readable by the app's own user only; refuses an existing file.
# Proven: tests/test_login.py "login file is 0600" (Linux only).
def write_private(path: Path, data: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


# Returns the session key, or None when a login exists. Two visitors at once: only the first one wins.
# Proven: tests/test_login.py "create_login a second time -> None".
def create_login(user: str, pw: str) -> str | None:
    key = secrets.token_hex(32)
    tmp = DATA / f".login-{uuid.uuid4().hex}.tmp"
    write_private(tmp, {"user": user, "pw_hash": hash_pw(pw), "session_key": key, "created": time.time()})
    try:
        os.link(tmp, LOGIN_FILE)   # fails if login.json exists: the first one wins
        return key
    except FileExistsError:
        return None
    finally:
        tmp.unlink(missing_ok=True)


# A new session key makes every cookie signed with the old one worthless.
# Proven: tests/test_login.py "old cookie no longer works", "other browser signed out too".
def end_all_sessions() -> None:
    login = get_login()
    if not login:
        return
    login["session_key"] = secrets.token_hex(32)
    tmp = DATA / f".login-{uuid.uuid4().hex}.tmp"
    try:
        write_private(tmp, login)
        tmp.replace(LOGIN_FILE)
    finally:
        tmp.unlink(missing_ok=True)


def reset_login() -> None:
    LOGIN_FILE.unlink(missing_ok=True)


# Cookie = user | expiry | HMAC. Nothing is stored on the server for it.
def make_session(user: str, key: str, days: int = SESSION_DAYS) -> str:
    msg = f"{user}|{int(time.time()) + days * 86400}"
    sig = hmac.new(bytes.fromhex(key), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{msg}|{sig}".encode()).decode()


# Stops forged, changed, expired or other-user cookies.
# Proven: tests/test_login.py "cookie signed with another key -> 401", "expired cookie -> 401", "cookie for another
# user -> 401".
def session_ok(value: str | None, login: dict | None) -> bool:
    if not value or not login:
        return False
    try:
        user, exp, sig = base64.urlsafe_b64decode(value.encode()).decode().rsplit("|", 2)
        want = hmac.new(bytes.fromhex(login["session_key"]), f"{user}|{exp}".encode(), hashlib.sha256).hexdigest()
        # as bytes: comparing text raises an error on other than plain ASCII, and the cookie is the visitor's to change
        return hmac.compare_digest(sig.encode(), want.encode()) and user == login["user"] and int(exp) > time.time()
    except (ValueError, UnicodeDecodeError, KeyError):
        return False


# Slows password guessing: MAX_FAILS tries per address in FAIL_WINDOW seconds. The try is counted before the password
# is checked, so parallel tries cannot slip past (parallel case untested). A good sign-in clears the count.
# Proven: tests/test_login.py "11th attempt blocked even with the right password -> 429".
def take_attempt(addr: str) -> bool:
    with fails_lock:
        if len(fails) > 1000:
            for k in [k for k, (_, t) in fails.items() if time.time() - t > FAIL_WINDOW]:
                fails.pop(k, None)
        n, first = fails.get(addr, (0, 0.0))
        if time.time() - first > FAIL_WINDOW:
            n, first = 0, time.time()
        if n >= MAX_FAILS:
            return False
        fails[addr] = (n + 1, first)
        return True


# Comma list of addresses and networks. A typo is left out with a log line, so it never trusts more than meant.
# Proven: tests/test_login.py "parse refuses junk".
def parse_networks(raw: str) -> list:
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            print(f"ECHO_VC_TRUSTED_PROXIES: {part!r} is not an IP address or network, ignored", flush=True)
    return out


TRUSTED_PROXIES = parse_networks(TRUSTED_PROXIES_RAW)
warned_proxies: set[str] = set()


# True when the connecting address is in ECHO_VC_TRUSTED_PROXIES (IPv4-mapped IPv6 counts as IPv4).
# Proven: tests/test_login.py "trusted proxy network -> Secure", "peer outside the list -> no Secure".
def peer_trusted(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in n for n in TRUSTED_PROXIES)


# Decides whether the session cookie gets the Secure flag. X-Forwarded-Proto counts only from a trusted proxy (any
# client
# can send it); the last value is used because the nearest proxy adds it.
# Proven: tests/test_login.py "untrusted peer + X-Forwarded-Proto: https -> no Secure".
def scheme(request: Request) -> str:
    if request.url.scheme == "https":
        return "https"
    vals = request.headers.getlist("x-forwarded-proto")
    proto = vals[-1].split(",")[-1].strip().lower() if vals else ""
    peer = request.client.host if request.client else ""
    if proto in ("http", "https") and peer_trusted(peer):
        return proto
    if proto == "https" and peer not in warned_proxies and len(warned_proxies) < 100:
        warned_proxies.add(peer)
        print(f"web: {peer} says the page is https (X-Forwarded-Proto) but is not in ECHO_VC_TRUSTED_PROXIES; ignored", flush=True)
    return "http"


# The only paths that work without a sign-in: the sign-in page, what it needs, and the health check.
def is_public(path: str) -> bool:
    return path in ("/login", "/setup", "/api/login", "/api/setup", "/api/status", "/style.css",
                    "/logo.svg", "/apple-touch-icon.png") or path.startswith("/fonts/")


# ---------- web ----------
app = FastAPI(title="Echo-VC", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)
HOST_V6 = re.compile(r"\[([0-9a-f:.]+)\](?::\d{1,5})?\Z")
HOST_NAME = re.compile(r"([a-z0-9._-]+)(?::\d{1,5})?\Z")
SMALL = 64 * 1024
# Bigger bodies only on these routes, and only after the sign-in (or worker token) check passed.
BIG_ROUTES = [(re.compile(r"^/api/voices/[a-f0-9]{32}/clips\Z"), MAX_UPLOAD_MB << 20, "ui"),
              (re.compile(r"^/api/jobs/convert\Z"), MAX_UPLOAD_MB << 20, "ui"),
              (re.compile(r"^/api/jobs/speak\Z"), 2 << 20, "ui"),
              (re.compile(r"^/api/worker/jobs/[a-f0-9]{32}/preview\Z"), 4 << 20, "worker"),
              (re.compile(r"^/api/worker/jobs/[a-f0-9]{32}/app-audio\Z"), MAX_APP_AUDIO_MB << 20, "worker"),
              (re.compile(r"^/api/worker/jobs/[a-f0-9]{32}/app-timings\Z"), 8 << 20, "worker"),
              (re.compile(r"^/api/app/speak\Z"), 2 << 20, "app")]


# Largest body allowed for this path and caller; SMALL unless the path is listed above.
def body_limit(path: str, who: str) -> int:
    for rx, limit, for_who in BIG_ROUTES:
        if for_who == who and rx.match(path):
            return limit
    return SMALL


# Stops DNS rebinding: a foreign web page that points its own name at this server gets no answer. IP addresses and
# localhost always work. Proven: tests/test_server.py "evil host -> 421".
def host_ok(host_header: str) -> bool:
    host = host_header.strip().lower()
    m = HOST_V6.match(host)
    if m:
        try:
            ipaddress.IPv6Address(m.group(1))
            return True
        except ValueError:
            return False
    m = HOST_NAME.match(host)
    if not m:
        return False
    name = m.group(1)
    if name == "localhost" or name in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.IPv4Address(name)
        return True
    except ValueError:
        return False


# Every answer, refusals too, carries the browser protections. Proven: tests/test_server.py "protection headers on every answer".
@app.middleware("http")
async def guard(request: Request, call_next):
    return headers(await checked(request, call_next))


async def checked(request: Request, call_next):
    """Before any handler, in this order: path shape; then who is asking: worker token (worker API), app token (app
    API), or browser: host name + X-Echo-VC header on every change (CSRF) + sign-in; then the body size: 64 KB
    everywhere except
    the few upload routes, which are only reached once signed in. Chunked bodies are refused (no length to check).
    Proven: tests/test_raw.py "GET ... without login -> not 200", "100 MB upload without login -> 401
    before any
    body"; tests/test_server.py "POST without X-Echo-VC -> 403", "chunked body refused", "over the upload limit -> 413";
    tests/test_app_api.py "wrong token -> 401", "API off when no token is set -> 404"."""
    path = request.scope["path"]
    request.state.signed_in = False
    if "\\" in path or any(seg in (".", "..") for seg in path.split("/")) or "//" in path:
        return JSONResponse({"detail": "Bad path."}, status_code=400)
    worker = path.startswith("/api/worker/")
    app_api = path.startswith("/api/app/")
    request.state.app = False
    if worker:
        try:
            worker_auth(request.headers.get("x-worker-token"))
        except HTTPException as e:
            await asyncio.sleep(1)
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    elif app_api:
        if not APP_TOKEN:
            return headers(JSONResponse({"detail": "Not Found"}, status_code=404))
        auth = request.headers.get("authorization", "")   # guard:allow (reads the header, holds no value)
        if not (auth[:7] == "Bearer " and secrets.compare_digest(auth[7:].strip().encode("utf-8", "replace"), APP_TOKEN.encode())):
            await asyncio.sleep(1)
            return headers(JSONResponse({"detail": "Wrong or missing app token."}, status_code=401))
        request.state.app = True
    else:
        if not host_ok(request.headers.get("host", "")):
            return JSONResponse({"detail": "Unknown host name. Add it to ECHO_VC_ALLOWED_HOSTS."}, status_code=421)
        if request.method not in ("GET", "HEAD") and request.headers.get("x-echo-vc") != "1":
            return JSONResponse({"detail": "Missing X-Echo-VC header."}, status_code=403)
        login = get_login()
        request.state.signed_in = session_ok(request.cookies.get(COOKIE), login)
        if not (request.state.signed_in or is_public(path)):
            if path.startswith("/api/"):
                return headers(JSONResponse({"detail": "Sign in first."}, status_code=401))
            return headers(RedirectResponse("/setup" if login is None else "/login", status_code=303))
    if "transfer-encoding" in request.headers:
        return JSONResponse({"detail": "Send a Content-Length (chunked bodies are not accepted)."}, status_code=411)
    who = "worker" if worker else "app" if app_api else "ui"
    limit = body_limit(path, who) if (worker or app_api or request.state.signed_in) else SMALL
    try:
        too_big = int(request.headers.get("content-length") or 0) > limit
    except ValueError:
        too_big = True
    if too_big:
        return JSONResponse({"detail": f"Too large (at most {limit >> 20 or 1} MB here)."}, status_code=413)
    request.state.body_limit = limit
    resp = await call_next(request)
    return resp


# Browser protections: no framing, no guessing of file types, no content from other sites. Inline scripts are allowed
# because the pages carry their script inside the HTML.
def headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                               "style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self'; "
                                               "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                                               "form-action 'self'")
    return resp


async def receive_file(request: Request, dest: Path) -> int:
    """Stream the request body to dest, counting bytes: stops (and removes the file) past the route's limit or when
    /data would get too full. The body is never held in memory. (Byte count and free-space check: untested.)"""
    limit = getattr(request.state, "body_limit", SMALL)
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        raise HTTPException(411, "Send the file with a Content-Length.")
    if shutil.disk_usage(DATA).free - length < MIN_FREE_MB << 20:
        raise HTTPException(507, "The server is nearly out of space; nothing was saved.")
    got = 0
    try:
        with dest.open("wb") as fh:
            async for block in request.stream():
                got += len(block)
                if got > limit or got > length:
                    raise HTTPException(413, "The file is larger than allowed (or than announced).")
                fh.write(block)
        if got != length:
            raise HTTPException(400, "The upload was cut off. Try again.")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return got


def upload_name(request: Request) -> str:
    """The browser sends the original file name (URL-encoded) for display only; it never names a file here.
    Proven: tests/test_server.py "files named by the server only"."""
    raw = request.headers.get("x-file-name") or ""
    try:
        raw = unquote(raw, errors="strict")
    except UnicodeDecodeError:
        raw = ""
    name = one_line(raw, 120) or "recording"
    return re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name) or "recording"


# FLAC is not offered here: only app jobs use it.
def check_format(fmt: str) -> str:
    fmt = (fmt or "mp3").lower()
    if fmt not in FORMAT_OUT:
        raise HTTPException(400, "Format: mp3 or wav.")
    return fmt


# Doubles as the container health check, so it is public; without a sign-in it tells only the version.
# Proven: tests/test_server.py "status public: version only".
@app.get("/api/status")
def status(request: Request):
    if not request.state.signed_in:
        return {"version": VERSION}
    online = time.time() - worker_seen["at"] < 60
    return {"version": VERSION, "worker": {"name": WORKER_NAME, "online": online, "device": worker_seen["device"]},
            "limits": {"text": MAX_TEXT, "upload_mb": MAX_UPLOAD_MB, "clip_minutes": MAX_CLIP_MINUTES,
                       "convert_minutes": MAX_CONVERT_MINUTES}, "consent": CONSENT, "bin_days": BIN_DAYS}


# ---------- sign-in routes ----------
class Credentials(BaseModel):
    user: str = ""
    password: str = ""
    password2: str = ""


# HttpOnly: page scripts cannot read it. SameSite=strict: other sites cannot make the browser send it.
# Proven: tests/test_login.py "cookie HttpOnly + SameSite=strict".
def session_cookie(response: JSONResponse, request: Request, value: str, max_age: int) -> None:
    response.set_cookie(COOKIE, value, max_age=max_age, path="/", httponly=True, samesite="strict",
                        secure=scheme(request) == "https")


# One page for both forms; the address decides which one it shows.
@app.get("/login")
@app.get("/setup")
def login_page(request: Request):
    want = "/setup" if get_login() is None else "/login"
    if request.url.path != want:
        return RedirectResponse(want, status_code=303)
    return FileResponse(APP_DIR / "static" / "login.html")


# Creates the one admin login. The first visitor gets it; after that the route answers 409.
# Proven: tests/test_login.py "second setup refused (first wins) -> 409".
@app.post("/api/setup")
def setup(body: Credentials, request: Request):
    if get_login() is not None:
        raise HTTPException(409, "A login already exists. Sign in instead.")
    user = body.user.strip()
    if not USER_RE.fullmatch(user):
        raise HTTPException(400, "User name: 1-64 letters, digits, dot, dash, underscore or @.")
    if len(body.password) < MIN_PW:
        raise HTTPException(400, f"The password needs at least {MIN_PW} characters.")
    if body.password != body.password2:
        raise HTTPException(400, "The two passwords are different.")
    key = create_login(user, body.password)
    if not key:
        raise HTTPException(409, "A login already exists. Sign in instead.")
    print(f"web login created for user {user}", flush=True)
    r = JSONResponse({"ok": True})
    session_cookie(r, request, make_session(user, key), SESSION_DAYS * 86400)
    return r


# Both compares always run (& instead of and), so the answer time does not tell whether the user name was right
# (untested).
@app.post("/api/login")
def login(body: Credentials, request: Request):
    current = get_login()
    if current is None:
        raise HTTPException(409, "No login exists yet. Open the page to create one.")
    addr = request.client.host if request.client else "?"
    if not take_attempt(addr):
        raise HTTPException(429, "Too many failed sign-ins. Wait 15 minutes.")
    if hmac.compare_digest(body.user.strip().encode(), current["user"].encode()) & check_pw(body.password, current["pw_hash"]):
        with fails_lock:
            fails.pop(addr, None)
        r = JSONResponse({"ok": True})
        session_cookie(r, request, make_session(current["user"], current["session_key"]), SESSION_DAYS * 86400)
        return r
    print(f"web sign-in failed from {addr}", flush=True)
    raise HTTPException(401, "Wrong user name or password.")


# Signs out every browser, not only this one.
@app.post("/api/logout")
def logout(request: Request):
    end_all_sessions()
    r = JSONResponse({"ok": True})
    session_cookie(r, request, "", 0)
    return r


# ---------- voices routes ----------
class NewVoice(BaseModel):
    name: str
    consent: bool = False


class VoiceEdit(BaseModel):
    name: str | None = None
    ref_text: str | None = None


class RefPick(BaseModel):
    clip: str
    start: float


def voice_name(name: str) -> str:
    n = one_line(name, 60)
    if not n:
        raise HTTPException(400, "Give the voice a name.")
    return n


@app.get("/api/voices")
def list_voices():
    with lock:
        return [public_voice(v) for v in sorted(voices.values(), key=lambda v: v["created"])]


# The consent text and time are stored with the voice. Proven: tests/test_server.py "voice needs consent".
@app.post("/api/voices")
def add_voice(body: NewVoice):
    if not body.consent:
        raise HTTPException(400, "Tick the box first: only clone your own voice, or a voice you have permission for.")
    name = voice_name(body.name)   # checked before the folder is made, so a refused name leaves nothing behind
    vid = new_id()
    voice_dir(vid).mkdir(parents=True)
    v = {"id": vid, "name": name, "state": "empty", "error": None, "created": time.time(),
         "deleted": None, "clips": [], "ref": None, "prep_job": None,
         "consent": {"text": CONSENT, "at": time.time()}}
    with lock:
        voices[vid] = v
        save_voice(v)
    return public_voice(v)


def prepare_reference(v: dict, clip: dict, start: float | None, mood: str = "calm") -> None:
    """Cut the reference part (ref.wav, or ref-<mood>.wav) out of a clip and ask the worker to write down what is
    said in it. Caller holds no lock."""
    d = voice_dir(v["id"])
    s, e = pick_reference(d / clip["file"], clip["seconds"], start)
    tmp = d / f"ref-{secrets.token_hex(4)}.wav"
    try:
        cut(d / clip["file"], tmp, s, e)
        if loudness(tmp) < -55:
            raise HTTPException(400, "That part of the recording is (almost) silent. Pick another start.")
        tmp.replace(d / ref_name(mood))
    finally:
        tmp.unlink(missing_ok=True)
    ref = {"clip": clip["id"], "start": s, "end": e, "sha256": sha256_file(d / ref_name(mood)), "text": None,
           "auto_text": None, "levelled": True}
    with lock:
        if mood == "calm":
            v.update(ref=ref, state="preparing", error=None)
        else:
            v.setdefault("moods", {})[mood] = ref
        save_voice(v)
    what = "Reference" if mood == "calm" else f"{mood.capitalize()} recording"
    job = new_job("transcribe", v, title=f"{what} of {v['name']}", capped=False, extra={"mood": mood})
    with lock:
        if mood == "calm":
            v["prep_job"] = job["id"]
            save_voice(v)


@app.post("/api/voices/{vid}/clips")
async def add_clip(vid: str, request: Request):
    """One recording of the voice (raw body, X-File-Name = original name for display). The original is kept as is;
    a 24 kHz mono copy is what the voice is made from. The first clip also gives the reference part."""
    v = get_voice(vid)
    if v.get("deleted"):
        raise HTTPException(409, "That voice is in the bin. Restore it first.")
    if len(v["clips"]) >= 20:
        raise HTTPException(400, "A voice can have at most 20 recordings.")
    with Editing(v):   # no delete / bin while this upload runs
        return await _add_clip(v, request)


# Receive, check and convert the file, then decide what it becomes: the first calm reference, a mood (from the file
# name), or just another recording. A file that fails its checks is removed again.
async def _add_clip(v: dict, request: Request):
    vid = v["id"]
    name = upload_name(request)
    cid = secrets.token_hex(8)
    d = voice_dir(vid)
    orig = d / f"orig-{cid}.upload"
    await receive_file(request, orig)

    def convert() -> dict:
        with convert_slot:
            try:
                fmt, seconds = probe(orig)
                if seconds and seconds > MAX_CLIP_MINUTES * 60 + 5:
                    raise ValueError(f"A recording can be at most {MAX_CLIP_MINUTES} minutes. Split it into parts.")
                if seconds and seconds < 3:
                    raise ValueError("That recording is shorter than 3 seconds.")
                real = to_wav(orig, d / f"clip-{cid}.wav", 24000, MAX_CLIP_MINUTES * 60)
                if loudness(d / f"clip-{cid}.wav") < -55:
                    raise ValueError("That recording is (almost) silent.")
            except ValueError as e:
                orig.unlink(missing_ok=True)
                (d / f"clip-{cid}.wav").unlink(missing_ok=True)
                raise HTTPException(400, str(e)) from None
            ext = re.sub(r"[^a-z0-9]", "", fmt.split(",")[0])[:8] or "audio"
            orig.replace(d / f"orig-{cid}.{ext}")
            return {"id": cid, "name": name, "seconds": round(real, 1), "file": f"clip-{cid}.wav", "orig": f"orig-{cid}.{ext}"}

    clip = await run_in_threadpool(convert)
    with lock:
        v["clips"].append(clip)
        # only one upload makes the reference (two first clips at once: the first to get here)
        mood = name_mood(name)
        first = v.get("ref") is None and not v.get("ref_pending") and mood in (None, "calm")
        if first:
            v.update(state="preparing", ref_pending=True)
        auto = None   # "Excited.wav" on a voice without an Excited recording: becomes that mood's reference
        if mood and mood != "calm" and mood not in (v.get("moods") or {}):
            auto = mood
            v.setdefault("moods", {})[mood] = {"clip": clip["id"], "pending": True}
        save_voice(v)
    if auto:
        try:
            await run_in_threadpool(prepare_reference, v, clip, None, auto)
        except Exception as e:
            with lock:
                v["moods"][auto] = {"clip": clip["id"], "error": getattr(e, "detail", None) or str(e)}
                save_voice(v)
    if first:
        try:
            await run_in_threadpool(prepare_reference, v, clip, None)
        except (HTTPException, ValueError) as e:
            with lock:
                v.update(state="failed", error=getattr(e, "detail", None) or str(e))
                save_voice(v)
        finally:
            with lock:
                v.pop("ref_pending", None)
                save_voice(v)
    return {**public_voice(v), "added_as": auto or ("calm" if first else None)}


# Removes one recording for good. Refused when the reference or a mood comes from it, or the reference is still being cut.
# Proven: tests/test_server.py "recording of a mood can't be removed".
@app.delete("/api/voices/{vid}/clips/{cid}")
def delete_clip(vid: str, cid: str):
    v = get_voice(vid)
    with lock:
        clip = next((c for c in v["clips"] if c["id"] == cid), None)
        if not clip:
            raise HTTPException(404, "No such recording.")
        if v.get("ref_pending"):   # Proven: tests/test_server.py "no recording removed while the reference is being cut"
            raise HTTPException(409, "The voice is being prepared from its recordings. Try again in a moment.")
        if (v.get("ref") or {}).get("clip") == cid:
            raise HTTPException(409, "The reference part comes from this recording. Pick the reference from another one first.")
        used = [m for m, r in (v.get("moods") or {}).items() if r.get("clip") == cid]
        if used:
            raise HTTPException(409, f"This recording is the {used[0].capitalize()} mood. Remove that mood first.")
        v["clips"].remove(clip)
        save_voice(v)
    d = voice_dir(vid) if not v.get("deleted") else TRASH / vid
    for f in (clip["file"], clip["orig"]):
        (d / f).unlink(missing_ok=True)
    return public_voice(v)


@app.post("/api/voices/{vid}/reference")
def set_reference(vid: str, body: RefPick):
    """Advanced: use another part (or another recording) as the reference."""
    v = get_voice(vid)
    if v.get("deleted"):
        raise HTTPException(409, "That voice is in the bin. Restore it first.")
    clip = next((c for c in v["clips"] if c["id"] == body.clip), None)
    if not clip:
        raise HTTPException(404, "No such recording.")
    if not 0 <= body.start <= max(0, clip["seconds"] - 3):
        raise HTTPException(400, "Pick a start inside the recording (at least 3 seconds before its end).")
    # checked and marked in one step: no job can be made with the old reference while ref.wav changes
    with Editing(v, check_jobs=True):
        with lock:
            v["state"] = "preparing"
            end_transcribe_locked(vid, "A different reference part was picked.", "calm")
            save_voice(v)
        try:
            prepare_reference(v, clip, float(body.start))
        except (HTTPException, ValueError) as e:
            with lock:
                v.update(state="failed", error=getattr(e, "detail", None) or str(e))
                save_voice(v)
            raise
    return public_voice(v)


# Rename, or correct the words of the calm reference.
@app.patch("/api/voices/{vid}")
def edit_voice(vid: str, body: VoiceEdit):
    v = get_voice(vid)
    with lock:
        if body.name is not None:
            v["name"] = voice_name(body.name)
        if body.ref_text is not None:
            text = (body.ref_text or "").strip()
            if not v.get("ref"):
                raise HTTPException(409, "Add a recording first.")
            if not text or len(text) > 2000:
                raise HTTPException(400, "Write what is said in the reference part (up to 2000 characters).")
            v["ref"]["text"] = text
            if v["state"] in ("preparing", "failed") and not v.get("deleted"):
                v.update(state="ready", error=None)   # the owner wrote it: no need to wait for the worker
        save_voice(v)
    return public_voice(v)


class MoodPick(BaseModel):
    clip: str


class MoodWords(BaseModel):
    text: str


def check_mood(mood: str, calm_ok: bool = False) -> str:
    if mood not in MOODS or (mood == "calm" and not calm_ok):
        raise HTTPException(404, "No such mood.")
    return mood


@app.post("/api/voices/{vid}/moods/{mood}")
def set_mood(vid: str, mood: str, body: MoodPick):
    """Use one of the voice's recordings for a mood (its reference part is picked automatically)."""
    check_mood(mood)
    v = get_voice(vid)
    clip = next((c for c in v["clips"] if c["id"] == body.clip), None)
    if not clip:
        raise HTTPException(404, "No such recording.")
    with Editing(v, check_jobs=True):   # no job may be using the old one while it changes
        with lock:
            end_transcribe_locked(vid, "A different recording was picked for this mood.", mood)
            v.setdefault("moods", {})[mood] = {"clip": clip["id"], "pending": True}
            save_voice(v)
        try:
            prepare_reference(v, clip, None, mood)
        except Exception as e:
            with lock:
                v["moods"][mood] = {"clip": clip["id"], "error": getattr(e, "detail", None) or str(e)}
                save_voice(v)
            raise
    return public_voice(v)


# Correct the written-down words of one mood; this also clears an earlier error.
@app.patch("/api/voices/{vid}/moods/{mood}")
def mood_words(vid: str, mood: str, body: MoodWords):
    check_mood(mood)
    v = get_voice(vid)
    if v.get("deleted"):
        raise HTTPException(409, "That voice is in the bin. Restore it first.")
    text = (body.text or "").strip()
    if not text or len(text) > 2000:
        raise HTTPException(400, "Write what is said in that part (up to 2000 characters).")
    with lock:
        r = ref_of(v, mood)
        if not r:
            raise HTTPException(409, "That mood has no recording yet.")
        r["text"] = text
        r.pop("error", None)
        save_voice(v)
    return public_voice(v)


@app.delete("/api/voices/{vid}/moods/{mood}")
def remove_mood(vid: str, mood: str):
    """Stop using a recording for a mood (the recording itself stays)."""
    check_mood(mood)
    v = get_voice(vid)
    with Editing(v, check_jobs=True):
        with lock:
            end_transcribe_locked(vid, "The mood was removed.", mood)
            (v.get("moods") or {}).pop(mood, None)
            save_voice(v)
            (voice_dir(vid) / ref_name(mood)).unlink(missing_ok=True)
    return public_voice(v)


@app.get("/api/voices/{vid}/reference.wav")
def reference_audio(vid: str, mood: str = "calm"):
    """A reference part, to listen to on the Voices page (signed in only; never a public file)."""
    check_mood(mood, calm_ok=True)
    v = get_voice(vid)
    f = (TRASH if v.get("deleted") else VOICES) / vid / ref_name(mood)
    if not f.exists():
        raise HTTPException(404, "No reference part yet.")
    return FileResponse(f, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.delete("/api/voices/{vid}")
def delete_voice(vid: str, now: bool = False):
    """To the bin (BIN_DAYS, can be restored), or with now=true gone for good (backups still hold copies)."""
    v = get_voice(vid)
    with lock:
        if busy_with(vid):
            raise HTTPException(409, "This voice is in use (a job, or a recording being added). Delete it when that is done.")
        end_transcribe_locked(vid, "The voice was deleted.")
        if now:
            voices.pop(vid, None)
            src = TRASH / vid if v.get("deleted") else VOICES / vid
            shutil.rmtree(src, ignore_errors=True)
            print(f"voice {vid} deleted for good", flush=True)
            return {"ok": True, "deleted": "now"}
        if v.get("deleted"):
            return public_voice(v)
        (VOICES / vid).replace(TRASH / vid)
        v["deleted"] = time.time()
        save_voice(v)
    return public_voice(v)


# Back out of the bin. The files were only moved, so nothing is lost. Proven: tests/test_server.py "restore".
@app.post("/api/voices/{vid}/restore")
def restore_voice(vid: str):
    v = get_voice(vid)
    with lock:
        if not v.get("deleted"):
            return public_voice(v)
        (TRASH / vid).replace(VOICES / vid)
        v["deleted"] = None
        save_voice(v)
    return public_voice(v)


# ---------- jobs routes ----------
class SpeakJob(BaseModel):
    voice: str
    text: str
    format: str = "mp3"
    name: str | None = None


class TryJob(BaseModel):
    voice: str
    text: str = ""


# Every job, newest first (app jobs too, so the owner sees what another app asked for).
@app.get("/api/jobs")
def list_jobs():
    with lock:
        return [public_job(j) for j in sorted(jobs.values(), key=lambda j: j["created"], reverse=True)]


# Text to read. It is split here, so a missing mood is refused now and not hours later on the GPU PC.
@app.post("/api/jobs/speak")
def add_speak(body: SpeakJob):
    v = get_voice(body.voice, ready=True)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Type or paste some text first.")
    if len(text) > MAX_TEXT:
        raise HTTPException(400, f"That text is longer than {MAX_TEXT:,} characters. Split it into parts.")
    chunks = chunker.chunk(text)
    if not chunks:
        raise HTTPException(400, "There is nothing to read in that text.")
    named = own_name(body.name)
    return public_job(new_job("speak", v, title=named or first_words(text), fmt=check_format(body.format), chunks=chunks, text=text,
                              extra={"named": bool(named), "voices": mood_hashes(v, chunks)}))


# A sample sentence: a normal job whose audio comes back to the browser.
@app.post("/api/jobs/try")
def add_try(body: TryJob):
    v = get_voice(body.voice, ready=True)
    text = (body.text or "").strip() or TRY_TEXT
    if len(text) > 300:
        raise HTTPException(400, "Keep the sample sentence under 300 characters.")
    chunks = chunker.chunk(text)
    if not chunks:
        raise HTTPException(400, "There is nothing to read in that text.")
    return public_job(new_job("try", v, title=first_words(text), chunks=chunks, text=text, extra={"voices": mood_hashes(v, chunks)}))


@app.post("/api/jobs/convert")
async def add_convert(request: Request, voice: str, format: str = "mp3", name: str | None = None):
    """A recording to change into the voice (raw body, X-File-Name = original name for display; name = the file
    name the owner typed, optional)."""
    v = get_voice(voice, ready=True)
    fmt = check_format(format)
    named = own_name(name)
    with lock:
        if sum(1 for j in jobs.values() if j["status"] in ACTIVE) >= MAX_ACTIVE:
            raise HTTPException(429, "Too many jobs are waiting. Try again when some are done.")
    upload = upload_name(request)
    jid = new_id()
    d = job_dir(jid)
    d.mkdir(parents=True)
    raw = TMP / f"{jid}.upload"
    try:
        await receive_file(request, raw)

        def convert() -> float:
            with convert_slot:
                try:
                    _, seconds = probe(raw)
                    if seconds and seconds > MAX_CONVERT_MINUTES * 60 + 5:
                        raise ValueError(f"A recording can be at most {MAX_CONVERT_MINUTES} minutes here. Split it into parts.")
                    real = to_wav(raw, d / "input.wav", 22050, MAX_CONVERT_MINUTES * 60)
                    if loudness(d / "input.wav") < -55:
                        raise ValueError("That recording is (almost) silent.")
                    return real
                except ValueError as e:
                    raise HTTPException(400, str(e)) from None
                finally:
                    raw.unlink(missing_ok=True)

        seconds = await run_in_threadpool(convert)
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return public_job(new_job("convert", v, jid=jid, title=named or upload, fmt=fmt,
                              extra={"input_seconds": round(seconds, 1), "named": bool(named)}))


def get_job(jid: str) -> dict:
    if not isinstance(jid, str) or not ID.match(jid) or jid not in jobs:
        raise HTTPException(404, "No such job.")
    return jobs[jid]


# Speak: a new job from the kept text, with the old job's seed and voice model, so the parts already made are reused and
# the rest sounds the same. A fresh take is made on the Create page. Convert: the same job again, possible only while its recording is still here.
# Proven: tests/test_server.py "Run again makes a new speak job with the same text", "Run again keeps seed and model", "Run again on failed convert".
@app.post("/api/jobs/{jid}/rerun")
def rerun(jid: str):
    job = get_job(jid)
    if job.get("app"):
        raise HTTPException(409, "This job came from another app; run it again from there.")
    if job["status"] not in ("done", "failed") or job["kind"] not in ("speak", "convert"):
        raise HTTPException(409, "This job can't be run again.")
    v = get_voice(job["voice_id"], ready=True)
    d = job_dir(jid)
    if job["kind"] == "speak":
        if not (d / "text.txt").exists():
            raise HTTPException(410, "The text of this job is no longer kept.")
        text = (d / "text.txt").read_text(encoding="utf-8")
        chunks = chunker.chunk(text)
        same = {"seed": job["seed"]} if isinstance(job.get("seed"), int) else {}
        if same and int(job.get("best_done") or 0) > 0:   # nothing made yet: the worker may pick another model that fits
            same["model"] = job.get("model")
        return public_job(new_job("speak", v, title=job["title"], fmt=job["format"], chunks=chunks, text=text,
                                  extra={"named": bool(job.get("named")), "voices": mood_hashes(v, chunks), **same}))
    if not (d / "input.wav").exists():
        raise HTTPException(410, "The recording was removed after the job finished. Upload it again.")
    with lock:   # a failed Convert: same job again (its recording is still here)
        if sum(1 for j in jobs.values() if j["status"] in ACTIVE) >= MAX_ACTIVE:
            raise HTTPException(429, "Too many jobs are waiting. Try again when some are done.")
        job.update(status="ready", stage=f"Waiting for {WORKER_NAME}", error=None, finished=None, strikes=0, attempt=0,
                   voice_id=v["id"], voice_name=v["name"], voice_hash=v["ref"]["sha256"], ref_text=v["ref"]["text"])
        save_job(job)
    return public_job(job)


@app.delete("/api/jobs/{jid}")
def delete_job(jid: str):
    """Cancel a waiting job or remove a history entry. Never touches a file saved in MyDrive."""
    get_job(jid)
    with lock:
        job = jobs.get(jid)
        if job and job["kind"] == "transcribe" and job["status"] in ACTIVE:
            raise HTTPException(409, "This step gets a voice ready; it can't be cancelled.")
        if job and job["status"] == "working":   # stop it; the record stays in History as "Cancelled"
            fail_locked(job, "Cancelled.")
            return {"ok": True, "cancelled": True}
        jobs.pop(jid, None)
    shutil.rmtree(job_dir(jid), ignore_errors=True)
    return {"ok": True}


# Proven: tests/test_server.py "sample playable when signed in only".
@app.get("/api/jobs/{jid}/preview")
def preview(jid: str):
    job = get_job(jid)
    f = job_dir(jid) / "preview.mp3"
    if job["kind"] != "try" or not f.exists():
        raise HTTPException(404, "No sample (yet).")
    return FileResponse(f, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


# ---------- worker API (GPU PC) ----------
# Compared in constant time. No token configured = the worker API refuses everybody.
# Proven: tests/test_server.py "worker API: bad token -> 401".
def worker_auth(token: str | None) -> None:
    if not WORKER_TOKEN or not token or not secrets.compare_digest(token.encode("utf-8", "replace"), WORKER_TOKEN.encode()):
        raise HTTPException(401, "Bad worker token.")


def claimed(jid: str, attempt: int, finishing: bool = False) -> dict:
    """The job, if this worker still holds this attempt (a late answer from an older claim gets 409). A result is also
    taken when the job went back to ready with the same attempt (nobody else claimed it).
    Proven: tests/test_server.py "stale attempt -> 409"."""
    job = get_job(jid)
    ok = ("working", "ready") if finishing else ("working",)
    if job["status"] not in ok or attempt != job.get("attempt"):
        raise HTTPException(409, "Job is no longer assigned.")
    return job


def keep_voices() -> list[str]:
    """Reference hashes (every mood) the worker may keep cached: voices not in the bin. Everything else it deletes."""
    return sorted({r["sha256"] for v in voices.values() if not v.get("deleted")
                   for r in [v.get("ref")] + list((v.get("moods") or {}).values()) if r and r.get("sha256")})


# Hands out one job and starts its lease. Also tells the worker which cached voices it may keep.
# Each claim raises the attempt number, which fences off answers from an older claim.
@app.post("/api/worker/next")
def worker_next(x_worker_token: str | None = Header(None), x_worker_device: str | None = Header(None),
                x_worker_caps: str | None = Header(None)):
    worker_auth(x_worker_token)
    worker_seen.update(at=time.time(), device=re.sub(r"[^A-Za-z0-9._-]", "", x_worker_device or "")[:40] or None)
    with lock:
        keep = keep_voices()
        # transcribe jobs first (a voice waits for them), then try samples, then the rest in order
        order = {"transcribe": 0, "try": 1}
        ready = sorted((j for j in jobs.values() if j["status"] == "ready"),
                       key=lambda j: (order.get(j["kind"], 2), j["created"]))
        moods_ok = "moods" in (x_worker_caps or "").split(",")
        for job in ready:
            v = voices.get(job["voice_id"])
            want = job_voices(job)
            refs = {m: ref_of(v, m) if v and not v.get("deleted") and m in MOODS else None for m in want}
            if any(not r or r["sha256"] != want[m] for m, r in refs.items()):
                fail_locked(job, "The voice was deleted or one of its recordings changed. Start a new job.")
                continue
            if job["kind"] != "transcribe":
                if any(not r.get("text") for r in refs.values()):
                    continue   # a reference is still being written down
                if set(want) != {"calm"} and not moods_ok:
                    continue   # an older worker would read every mood in the calm voice: leave it for a new one
                job["ref_text"] = (refs.get("calm") or next(iter(refs.values())))["text"]
                job["refs"] = {m: {"hash": r["sha256"], "text": r["text"]} for m, r in refs.items()}
            if job.get("app"):   # results of an earlier attempt are never mixed with this one
                for name in ("result.flac", "result.part", "timings.json"):
                    (job_dir(job["id"]) / name).unlink(missing_ok=True)
            attempt = int(job.get("attempt") or 0) + 1
            job.update(status="working", lease=time.time() + LEASE_SECONDS, attempt=attempt, strikes=int(job.get("strikes") or 0) + 1,
                       started=job.get("started") or time.time(), stage=f"Starting on {WORKER_NAME}", waiting=False)
            save_job(job)
            keys = ("id", "kind", "voice_id", "voice_name", "voice_hash", "ref_text", "refs", "mood", "title", "named", "format",
                    "total", "seed", "model", "created", "app")
            return {"job": {**{k: job.get(k) for k in keys}, "attempt": attempt}, "keep_voices": keep}
    return {"job": None, "keep_voices": keep}


# Renews the lease. The error 409 tells the worker to stop (job cancelled or given away).
# Proven: tests/test_server.py "the worker's next call on it gets 409 (it stops)".
@app.post("/api/worker/jobs/{jid}/progress")
def worker_progress(jid: str, attempt: int = Form(...), stage: str = Form(""), device: str = Form(""),
                    done: int = Form(-1), model: str = Form(""), waiting: int = Form(0),
                    x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    with lock:
        job = claimed(jid, attempt)
        total = job.get("total") or 0
        if 0 <= done <= max(total, done if not total else total):
            job["done"] = done
            if done > int(job.get("best_done") or 0):   # new pieces finished: this claim made progress
                job.update(best_done=done, strikes=0)
            if total:
                job["percent"] = min(99, int(done * 100 / total))
        if model and re.fullmatch(r"[A-Za-z0-9._-]{1,60}", model):
            job["model"] = model
        job.update(stage=one_line(stage, 140) or job["stage"], waiting=bool(waiting), lease=time.time() + LEASE_SECONDS,
                   device=device if device in ("gpu", "cpu") else job.get("device"))
        save_job(job)
    return {"ok": True}


@app.get("/api/worker/jobs/{jid}/input")
def worker_input(jid: str, attempt: int, x_worker_token: str | None = Header(None)):
    """speak/try: chunks.json; convert: input.wav; transcribe: the voice's ref.wav."""
    worker_auth(x_worker_token)
    job = claimed(jid, attempt)
    if job["kind"] in ("speak", "try"):
        f = job_dir(jid) / "chunks.json"
    elif job["kind"] == "convert":
        f = job_dir(jid) / "input.wav"
    else:
        f = voice_dir(job["voice_id"]) / ref_name(job.get("mood", "calm"))
    if not f.exists():
        raise HTTPException(410, "The prepared file is missing. Start the job again.")
    return FileResponse(f)


@app.get("/api/worker/jobs/{jid}/voice")
def worker_voice(jid: str, attempt: int, mood: str = "calm", x_worker_token: str | None = Header(None)):
    """One reference of THIS job's voice (a mood the job uses), only while the job is claimed and only if it still
    matches the hash the job was made with (the worker checks the hash again).
    Proven: tests/test_server.py "voice fetch with wrong attempt -> 409", "a mood the job doesn't use / not a mood ->
    404"."""
    worker_auth(x_worker_token)
    job = claimed(jid, attempt)
    want = job_voices(job)
    if mood not in MOODS or mood not in want:
        raise HTTPException(404, "This job does not use that mood.")
    v = voices.get(job["voice_id"])
    r = ref_of(v, mood) if v and not v.get("deleted") else None
    f = voice_dir(job["voice_id"]) / ref_name(mood)
    if not r or r["sha256"] != want[mood] or not f.exists():
        raise HTTPException(410, "The voice was deleted or changed.")
    return FileResponse(f, media_type="audio/wav")


# The sample goes to the browser, so only something that starts like an MP3 is kept.
# Proven: tests/test_server.py "non-MP3 sample refused".
@app.post("/api/worker/jobs/{jid}/preview")
async def worker_preview(jid: str, request: Request, attempt: int, x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    job = claimed(jid, attempt)
    if job["kind"] != "try":
        raise HTTPException(400, "Only samples send audio back.")
    tmp = job_dir(jid) / "preview.part"
    await receive_file(request, tmp)
    if tmp.read_bytes()[:3] not in (b"ID3",) and tmp.read_bytes()[:1] != b"\xff":
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, "The sample is not an MP3.")
    tmp.replace(job_dir(jid) / "preview.mp3")
    return {"ok": True}


@app.post("/api/worker/jobs/{jid}/result")
def worker_result(jid: str, attempt: int = Form(...), saved: str = Form(""), text: str = Form(""), device: str = Form(""),
                  model: str = Form(""), seconds: float = Form(0), uncertain: int = Form(0),
                  x_worker_token: str | None = Header(None)):
    """Done. speak/convert: the file name in MyDrive; transcribe: what is said in the reference; try: the sample was
    sent with /preview first. A Convert recording is removed only now."""
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    with lock:
        job = claimed(jid, attempt, finishing=True)
        if job["kind"] == "transcribe":
            said = (text or "").strip()[:2000]
            if not said:
                fail_locked(job, "No speech was found in the reference part.")
                return {"ok": True}
            v = voices.get(job["voice_id"])
            mood = job.get("mood", "calm")
            r = ref_of(v, mood) if v else None
            if r and r["sha256"] == job["voice_hash"]:
                r["auto_text"] = said
                if not r.get("text"):
                    r["text"] = said
                r.pop("error", None)
                if mood == "calm" and v.get("prep_job") == jid and v["state"] == "preparing":
                    v.update(state="ready", error=None)
                save_voice(v)
        elif job["kind"] == "try" and not (job_dir(jid) / "preview.mp3").exists():
            raise HTTPException(400, "Send the sample first.")
        elif job.get("app") and not ((job_dir(jid) / "result.flac").exists() and (job_dir(jid) / "timings.json").exists()):
            raise HTTPException(400, "Send the audio and timings first.")
        if job["kind"] == "convert":
            (job_dir(jid) / "input.wav").unlink(missing_ok=True)
        if job.get("app"):
            forget_text(job)
        job.update(status="done", stage="Done" if job["kind"] in ("try", "transcribe") else "Ready for the app" if job.get("app") else "Saved to MyDrive",
                   saved=one_line(saved, 300), percent=100, done=job.get("total") or job.get("done"), lease=None,
                   finished=time.time(), waiting=False, seconds=round(seconds, 1) if 0 < seconds < 1e6 else None,
                   uncertain=uncertain if 0 < uncertain < 100000 else None,
                   device=device if device in ("gpu", "cpu") else job.get("device"),
                   model=model if re.fullmatch(r"[A-Za-z0-9._-]{1,60}", model or "") else job.get("model"))
        save_job(job)
    return {"ok": True}


# The worker gave up; its message is cut to one plain line before it is shown.
@app.post("/api/worker/jobs/{jid}/fail")
def worker_fail(jid: str, error: str = Form(...), attempt: int = Form(...), x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    with lock:
        job = claimed(jid, attempt)
        fail_locked(job, f"Failed on {WORKER_NAME}: {one_line(error, 400) or 'unknown error'}")
    return {"ok": True}


# ---------- app-to-app API (0.3.0) ----------
# Another app on the home network (for example a studio app that turns scripts into videos) asks for a narration in
# one of the voices. Only with ECHO_VC_APP_TOKEN; only jobs it made (app=1) are visible to it; at most
# ECHO_VC_APP_MAX_ACTIVE waiting at once; the text is deleted when the job ends; the audio and timings are kept until
# the app deletes the job, at most ECHO_VC_APP_KEEP_HOURS. Nothing is saved into the owner's folder.
SEG_ID = re.compile(r"[A-Za-z0-9._:-]{1,40}\Z")


class AppSegment(BaseModel):
    id: str
    text: str
    pause: str = ""          # "s" short / "p" paragraph pause after this segment; "" = as the text says


class AppSpeak(BaseModel):
    voice: str
    name: str = ""
    segments: list[AppSegment]


# Second lock on every app route: the guard sets this mark only after the app token matched.
def app_only(request: Request) -> None:
    if not getattr(request.state, "app", False):
        raise HTTPException(404, "Not Found")


# Stops an app from seeing the owner's jobs. Proven: tests/test_app_api.py "owner's job: 404 on every app route".
def app_job(jid: str) -> dict:
    job = get_job(jid)
    if not job.get("app"):
        raise HTTPException(404, "No such job.")
    return job


def app_public(job: dict) -> dict:
    keys = ("id", "status", "stage", "percent", "done", "total", "error", "seconds", "model", "uncertain", "created", "finished")
    return {k: job.get(k) for k in keys}


# Ready voices the app may use, with the moods that have their words written down.
# Proven: tests/test_app_api.py "ECHO_VC_APP_VOICES limits the voices".
@app.get("/api/app/voices")
def app_voices(request: Request):
    app_only(request)
    with lock:
        return [{"id": v["id"], "name": v["name"], "moods": [m for m in MOODS if (r := ref_of(v, m)) and r.get("text")]}
                for v in voices.values()
                if v.get("state") == "ready" and not v.get("deleted") and (not APP_VOICES or v["id"] in APP_VOICES)]


@app.post("/api/app/speak")
def app_speak(body: AppSpeak, request: Request):
    """Segments are read in order as one narration. A piece never crosses a segment, so the app gets each segment's
    exact time (a quotation can have its own segment)."""
    app_only(request)
    if APP_VOICES and body.voice not in APP_VOICES:
        raise HTTPException(404, "No such voice.")
    v = get_voice(body.voice, ready=True)
    if not body.segments or len(body.segments) > 5000:
        raise HTTPException(400, "Send between 1 and 5000 segments.")
    if sum(len(x.text) for x in body.segments) > APP_MAX_TEXT:
        raise HTTPException(400, f"That text is longer than {APP_MAX_TEXT:,} characters.")
    chunks: list[dict] = []
    for seg in body.segments:
        if not SEG_ID.match(seg.id):
            raise HTTPException(400, "A segment id must be 1-40 letters, digits, dots, dashes, colons or underscores.")
        part = chunker.chunk(seg.text)
        for c in part:
            c["segment"] = seg.id
        if part and seg.pause in ("s", "p"):
            part[-1]["pause"] = seg.pause
        chunks += part
    if not chunks:
        raise HTTPException(400, "There is nothing to read in that text.")
    with lock:
        if sum(1 for j in jobs.values() if j.get("app") and j["status"] in ACTIVE) >= MAX_APP_ACTIVE:
            raise HTTPException(429, "This app already has jobs waiting. Try again when they are done.")
        if sum(1 for j in jobs.values() if j.get("app") and j["status"] == "done") >= MAX_APP_HELD:
            raise HTTPException(429, "This app has finished narrations it has not collected. Download and delete them first.")
    named = own_name(body.name)
    job = new_job("speak", v, title=named or "Narration for another app", fmt="flac", chunks=chunks,
                  extra={"app": True, "named": bool(named), "voices": mood_hashes(v, chunks)})
    return app_public(job)


@app.get("/api/app/jobs/{jid}")
def app_status(jid: str, request: Request):
    app_only(request)
    return app_public(app_job(jid))


@app.get("/api/app/jobs/{jid}/audio")
def app_audio(jid: str, request: Request):
    app_only(request)
    job = app_job(jid)
    f = job_dir(jid) / "result.flac"
    if job["status"] != "done" or not f.exists():
        raise HTTPException(409, "The narration is not ready.")
    return FileResponse(f, media_type="audio/flac")


@app.get("/api/app/jobs/{jid}/timings")
def app_timings(jid: str, request: Request):
    """[{i, segment, text, start, end}] in seconds; end is where the piece's speech stops (the pause after it is not
    included)."""
    app_only(request)
    job = app_job(jid)
    f = job_dir(jid) / "timings.json"
    if job["status"] != "done" or not f.exists():
        raise HTTPException(409, "The narration is not ready.")
    return JSONResponse(json.loads(f.read_text(encoding="utf-8")))


@app.delete("/api/app/jobs/{jid}")
def app_delete(jid: str, request: Request):
    """Removes the job and everything it made; a waiting or running job is cancelled (the worker stops at its next
    report)."""
    app_only(request)
    with lock:
        job = app_job(jid)
        if job["status"] in ACTIVE:
            fail_locked(job, "Cancelled by the app.")
        jobs.pop(jid, None)
        shutil.rmtree(job_dir(jid), ignore_errors=True)
    return {"ok": True}


# Only from the worker that holds the job, only for app jobs, and only a FLAC file.
# Proven: tests/test_app_api.py "app-audio needs the right attempt", "app-audio refuses a non-FLAC".
@app.post("/api/worker/jobs/{jid}/app-audio")
async def worker_app_audio(jid: str, request: Request, attempt: int, x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    job = claimed(jid, attempt)
    if not job.get("app"):
        raise HTTPException(400, "Only app jobs send their audio here.")
    tmp = job_dir(jid) / "result.part"
    await receive_file(request, tmp)
    with tmp.open("rb") as fh:
        magic = fh.read(4)
    if magic != b"fLaC":
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, "The narration is not a FLAC file.")
    tmp.replace(job_dir(jid) / "result.flac")
    return {"ok": True}


# Words and segments come from our own chunks file; from the worker only the times are taken.
# Proven: tests/test_app_api.py "timings must match the pieces".
@app.post("/api/worker/jobs/{jid}/app-timings")
async def worker_app_timings(jid: str, request: Request, attempt: int, x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    job = claimed(jid, attempt)
    if not job.get("app"):
        raise HTTPException(400, "Only app jobs send timings.")
    try:
        items = json.loads((await request.body()).decode("utf-8"))
        chunks = json.loads((job_dir(jid) / "chunks.json").read_text(encoding="utf-8"))["chunks"]
        if not isinstance(items, list) or len(items) != len(chunks):
            raise ValueError
        out = []
        for n, (t, c) in enumerate(zip(items, chunks)):
            start, end = float(t["start"]), float(t["end"])
            if int(t["i"]) != n or not (0 <= start <= end < 1e6):
                raise ValueError
            out.append({"i": n, "segment": c.get("segment"), "text": c["text"], "start": round(start, 3), "end": round(end, 3)})
    except (ValueError, KeyError, TypeError, OSError):
        raise HTTPException(400, "The timings don't match this job's pieces.") from None
    write_json(job_dir(jid) / "timings.json", out)   # a JSON list
    return {"ok": True}


# ---------- command line ----------
if __name__ == "__main__":
    if sys.argv[1:] == ["reset-login"]:
        reset_login()
        print("Web login removed. The next person to open the page creates a new one.")
        sys.exit(0)
    sys.exit("Usage: python echo_vc.py reset-login   (the server runs with: uvicorn echo_vc:app)")

# --- Server start ---
# Below the command line on purpose: reset-login must not load jobs or put running ones back to waiting.
# The static mount comes last, because "/" would catch every route added after it.
load_all()
threading.Thread(target=housekeeping_loop, daemon=True, name="housekeeping").start()
app.mount("/", StaticFiles(directory=APP_DIR / "static", html=True), name="static")
