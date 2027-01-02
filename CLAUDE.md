# CLAUDE.md: Echo-VC

Guide for AI coding agents (and humans) working on this repository. Organization rules:
https://github.com/H0m3Lab/.github/blob/main/STANDARDS.md

## Purpose

A voice clone at home. Make a voice from a few recordings of one person, then type text and get it read in that
voice (short notes up to audiobook length), or change a recording into that voice. The audio is saved into a
folder a sync app already watches. For one household on a home network. Only voices the user owns or has
permission for (consent tick stored with each voice).

## Architecture

Two programs that talk over HTTPS; the worker only makes outgoing calls. Built on the Splitarr/Scribe-YT pattern.

- **Server** `app/echo_vc.py` (FastAPI, Docker, always on): pages + JSON API, voices, job queue, ffmpeg checks and
  conversion of uploads. `app/chunker.py` splits text into pieces of whole sentences (<= 400 characters).
  Voices: `/data/voices/<id>/` (originals, 24 kHz clips, `ref.wav` = the 6-15 s reference); bin: `/data/trash/<id>/`
  for `ECHO_VC_BIN_DAYS`. Jobs: `/data/jobs/<id>/job.json` (+ `chunks.json`, `text.txt`, `input.wav`, `preview.mp3`).
  One thread: `housekeeping_loop` (lease expiry, attempts, history expiry, bin purge, try/transcribe cleanup).
- **Worker** `worker/worker.py` (Windows PC with an NVIDIA GPU, boot task, runs in `venv-tts`): polls
  `/api/worker/next`, runs one engine child per job in a kill-on-close Windows job object:
  `tts_engine.py` (venv-tts, Qwen3-TTS Base), `stt_engine.py` (venv-tts, Whisper via transformers),
  `vc_engine.py` -> Seed-VC `inference.py` (venv-vc; Seed-VC is GPL-3.0, installed by setup at a pinned commit,
  never vendored). Encodes with ffmpeg (loudnorm, "AI-generated voice" comment), saves into `ECHO_VC_SAVE_DIR`.

App API (0.3.0, `/api/app/*`, only with `ECHO_VC_APP_TOKEN`, bearer checked in `guard`, then `app_only()` in each
route): `speak` jobs with `app=1`, `format=flac`, chunks carry `segment` (never merged across segments). The worker
uploads `app-timings` (from `joined.wav.timings.json`) and `app-audio` (FLAC) instead of saving into the save folder;
`forget_text()` deletes chunks/text when the job ends (timings.json keeps the piece words until the job is deleted);
housekeeping fails unstarted app jobs and removes finished ones after `ECHO_VC_APP_KEEP_HOURS`; the worker deletes
every work folder's spec.json/chunks.json in `clean_work()` (crash leftovers).
An app token never sees a job without `app=1` (404).

Job kinds: `speak` (text), `try` (one sample sentence, sent back and kept an hour), `convert` (recording),
`transcribe` (writes down what is said in a voice's reference). States: `ready` -> `working` (lease + attempt) ->
`done` / `failed`. `strikes` counts claims without a newly finished piece; the job fails after
`ECHO_VC_MAX_ATTEMPTS` of those (a long narration with lost leases but progress never fails).

Voice states: `empty` -> `preparing` (transcribe job) -> `ready`; `failed` with a message. The owner can correct the
written-down words (`PATCH`), which also makes the voice ready.

Moods: `voice["moods"][mood]` = a reference per mood (`ref-<mood>.wav`, same fields as `ref`), calm = `voice["ref"]`;
`ref_of(v, mood)` is the only way to read one. `chunker.chunk()` gives each piece a `mood` (tags last until the next
tag or the paragraph end); a job stores `voices` = mood -> hash (`job_voices()` falls back to `voice_hash` for 0.1.x
jobs); a transcribe job carries `mood`. `[pause Ns]`/`[breath]` give a piece `gap` (extra seconds of silence after it,
<= 10; the worker re-checks it with `gap_of()`). References are levelled when cut (`cut()`); pieces when joined (tts_engine).

Model choice: the worker picks once per job (1.7B if ~7 GB free, else 0.6B; waits for the GPU; the processor only
for texts <= 2000 characters) and reports it; a resumed job keeps that model. Finished pieces are named
`sha256(model, seed, voice hash, text)`, so a resume reuses only matching pieces.

## Stack

- Python 3.12; server: FastAPI + uvicorn, ffmpeg/ffprobe. Worker: requests, torch (CUDA 12.8), qwen-tts,
  transformers; Seed-VC in its own venv (torch 2.7.1).
- Storage: JSON files, no database. The server keeps voices and history, never made audio (except the try sample).

## Repository layout

```
app/echo_vc.py            server: guard middleware, login, voices, jobs, worker API, ffmpeg helpers
app/chunker.py            text -> pieces (sentence ends, abbreviations, hard split for very long sentences)
app/static/               index.html (Create), voices.html, history.html, login.html, style.css, fonts
worker/worker.py          GPU worker loop (claim, engines, encode, save, report, voice cache)
worker/tts_engine.py      child: Qwen3-TTS pieces + join; quality check per piece
worker/stt_engine.py      child: Whisper writes down a reference
worker/vc_engine.py       child: runs Seed-VC's inference.py
deploy/setup-linux.sh     worker on Linux: everything in one (packages, account, systemd service; run again to update)
deploy/                   worker PC: setup-env.ps1, install-task.ps1, lock-folder.ps1, restart.ps1, serve-worker.cmd,
                          tts-constraints.txt / vc-constraints.txt (exact versions), worker.env.example
docs/reading-script.md    what to read aloud when recording a voice
docs/reading-script-moods.md   one part per mood (for mood recordings)
docs/tagging-guide-for-chatgpt.md   tag rules to paste into a chat assistant that writes scripts
tests/                    test_login, test_server (needs ffmpeg), test_raw, test_app_api, test_worker
```

## Commands

| Task | Command |
|---|---|
| Install (server deps) | `pip install --require-hashes -r requirements.txt` |
| Test (server, needs ffmpeg) | `pip install httpx2==2.18.1 requests==2.34.2 && python tests/test_login.py && python tests/test_server.py && python tests/test_raw.py && python tests/test_logo.py && python tests/test_app_api.py` |
| Test in Docker | `docker build -t echo-vc:qa . && docker run --rm --user root -v $PWD:/src -w /src echo-vc:qa sh -c 'pip install -q httpx2==2.18.1 && python tests/test_server.py'` |
| Test (worker) | `pip install numpy==2.5.5 && python tests/test_worker.py` |
| Lint | `ruff check --select E9,F63,F7,F82,F401,F841 .` |
| Docker image | `docker build -t echo-vc:local .` |

## Configuration

Environment variables are documented in the README settings table, `.env.example` and
`deploy/worker.env.example`. When you add or change one: update them, give it a safe default, and add a
CHANGELOG line.

## Conventions

- The container runs read-only without capabilities (`docker-compose.example.yml`): write only to `/data`; `/tmp` is small
  memory. `guard()` puts the browser protections on every answer; `checked()` holds the checks.
- Plain-language user messages; every failure ends in `failed` (job) or `failed` + `error` (voice).
- Child processes get `child_env()` (allow-list, never `ECHO_VC_*`, offline Hugging Face), below-normal priority.
- Every download is pinned: server packages by hash, base image by digest, worker packages by version, models by
  Hugging Face revision, ffmpeg and Seed-VC by SHA-256. Exception: Seed-VC fetches its own checkpoints (no revision
  pin possible without patching it); setup records their SHA-256 list and checks it against
  `deploy/seed-vc-files.sha256` (committed in 0.2.4). Seed-VC loads its files in its own first run, before that
  check can run; a reinstall that differs stops at the check. The worker runs offline (`HF_HUB_OFFLINE=1`).
- No separate "kill leftover engines at start" step: the kill-on-close job object (fatal if it can't be made)
  and `restart.ps1` cover it.

## Data safety (do not break)

- Voices are the owner's data: deleting goes to the bin (`ECHO_VC_BIN_DAYS`, restore possible); "Delete now" is the
  only immediate removal. A voice used by a waiting/running job can't be deleted.
- The worker never overwrites a file in the save folder (adds `(2)`...) and never shows a half-written file.
- A Convert recording is removed only when its job is `done` or removed from History (kept while `failed`).
- While a recording is being added or the reference changed, the voice can't be deleted or binned (`editing`).
- The worker writes `work\<id>\saved.json` after saving, so a re-claimed job reports the file instead of saving a
  second copy.
- `deploy/restart.ps1` stops only processes run from `C:\Echo-VC\venv-*` and their children. Never match on
  "worker.py": other apps on the same PC run worker scripts too.

## Security

- Built-in login (first visitor creates it), `python echo_vc.py reset-login`. Guard order: path shape; worker token
  (worker API) or host + `X-Echo-VC: 1` on non-GET + sign-in; then body size: 64 KB except voice clips/convert
  (`ECHO_VC_MAX_UPLOAD_MB`), speak (2 MB) and the worker's sample (4 MB), streamed to disk with a byte count.
- Uploads: ffprobe/ffmpeg with `-format_whitelist` (`FORMATS`), `-protocol_whitelist file`, `-nostdin`, `-t` cap,
  timeout, minimal env; one conversion at a time; free-space check. Upload names are labels only.
- Ids are uuid4 hex checked by regex before any path. The worker fetches reference audio only for its claimed job,
  checks the SHA-256 (integrity only: the server sends both), caches it in an ACL-locked `voices\` and deletes what the
  server no longer lists. Every audio file from the server must pass `checked_wav()` (plain 16-bit mono WAV, length cap)
  before an engine opens it, so a hostile file never reaches soundfile/librosa/ffmpeg.
- App API: bearer token only (no cookie, no host check: it is reached over a docker network); routes 404 when the
  token is unset; only `app=1` jobs; text cap + `ECHO_VC_APP_MAX_ACTIVE`; audio/timings uploads only from the worker
  holding the job (attempt), FLAC magic checked, timings must match the job's pieces.
- Routes: public: GET `/login`, `/setup`, `/style.css`, `/fonts/*`, `/api/status` (version only), `/logo.svg`, `/apple-touch-icon.png`, POST `/api/setup`,
  `/api/login`. Signed in: everything else. `/api/worker/*`: token + attempt number. No `/docs`.
- Never hardcode private values; use `example.org` / `192.0.2.10` placeholders.

## Releases

Semantic versioning. Version lives in `VERSION` in `app/echo_vc.py`. CHANGELOG `[Unreleased]` -> version section,
bump, commit, tag `vX.Y.Z`. Before a minor release (`vX.Y.0`) a different model audits the whole repo (H0m3Lab
AUDIT.md). Before going public: licence table in the README checked (Qwen3-TTS Apache-2.0, Whisper MIT, Seed-VC
GPL-3.0 installed separately).
