<p align="center"><img src="app/static/logo.svg" alt="Echo-VC logo" width="120"></p>

# Echo-VC

A voice clone at home. Make a voice from a few recordings, then:

- **type or paste text** and get it read in that voice (a sentence, a letter, a whole book), or
- **change a recording** into that voice (your words, timing and expression; the voice changes).

The audio lands as MP3 or WAV in a folder your sync app (MyDrive, OneDrive, Nextcloud...) already watches, so it
shows up on every PC. Nothing leaves your network.

> **Only clone voices you own or have permission to use.** Echo-VC stores a consent tick with each voice and labels
> every file "AI-generated voice" in its comment tag. That tag is honest labelling, not protection: anyone can
> remove it. You are responsible for how you use cloned audio.

## How it works

Two programs:

- **Server** (Docker, always on): the web page, your voices, the job list. It checks and converts uploads with
  ffmpeg and keeps no made audio (only the short "Try this voice" sample, for an hour).
- **Worker** (a Windows PC with an NVIDIA GPU, about 8 GB of graphics memory or more): picks up jobs, runs the voice
  models, saves the files into the synced folder. It only makes outgoing connections.

| Job | Model | Speed (RTX 3080) |
|---|---|---|
| Text in the voice | [Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS) 12Hz Base 1.7B (0.6B when the card is short on memory) | about 2-3 minutes of work per minute of audio (more for short texts: the model loads first) |
| Writing down a voice's reference | [Whisper large-v3-turbo](https://huggingface.co/openai/whisper-large-v3-turbo) | seconds |
| Changing a recording | [Seed-VC](https://github.com/Plachtaa/seed-vc) (installed separately) | a 20-second recording took 23 s, model loading included (about 3 GB of graphics memory) |

Long texts are split into groups of whole sentences, read one by one and joined with natural pauses. Each finished
piece is kept, so a restart or lost connection carries on instead of starting over. (Changing a recording starts
that recording again.) Each piece is checked (length
fits the text, not silent) and made again if it cut off or looped.

## Making a good voice

1. On **Voices**, create a voice (name + consent tick) and add a recording: clear speech, one person, no music.
   [docs/reading-script.md](docs/reading-script.md) has text to read and tips.
2. Echo-VC picks 6-15 seconds as the **reference part** and writes down what is said in it. Listen to it and fix any
   wrong word: the model copies the voice better when the words are exact. Under *Advanced* you can pick another part.
3. On **Create**, press **Try this voice** for a short sample before making something long.

### Moods

The model copies the *delivery* of the reference part as well as the voice: a calm recording gives calm reading
everywhere. For more life, add one recording per mood ([docs/reading-script-moods.md](docs/reading-script-moods.md)
has a script): Teaching, Excited, Question, Serious, Story and Preaching (the main reference part is Calm). A
recording whose file name is a mood word ("Excited.wav", "Serious and heartfelt.mp3") becomes that mood when you add
it; otherwise pick it under **Moods** on the voice. You can add several recordings at once.

In the text, a tag switches the mood: `[excited] We got it!` reads from the tag to the end of the paragraph in the
Excited recording's delivery (or until `[calm]` / `[/excited]`). The mood buttons above the text box put a tag at the
cursor; tags are never read aloud. A one-word `[bracket]` that is not a mood is read as text (the page warns you).
`[pause 2s]` adds that many seconds of silence (`[pause]` = 1 s) and `[breath]` half a second, anywhere in the text.
Every reference part is levelled to the same loudness, and every finished piece is set to the same speech level
before joining, so a switch between moods does not jump in volume.

## Install

### Server

```bash
git clone https://github.com/H0m3Lab/echo-vc && cd echo-vc
cp docker-compose.example.yml docker-compose.yml   # set ECHO_VC_ALLOWED_HOSTS
cp .env.example .env                               # ECHO_VC_WORKER_TOKEN=$(openssl rand -hex 32)
mkdir -p data && sudo chown 99:100 data            # or your data path; the app runs as user 99, group 100
docker network create apps 2>/dev/null; docker compose up -d --build
```

Open the page right away: **the first visitor creates the admin login**. Put it behind your https reverse proxy
(container port 8797; the worker requires https) and keep it on your home network.

### Worker (Windows 10/11, NVIDIA GPU, Python 3.12 for all users)

Run as administrator from `deploy\`:

```powershell
.\setup-env.ps1                    # C:\Echo-VC: two Python environments, models (~10 GB), ffmpeg, Seed-VC
notepad C:\Echo-VC\worker.env      # from worker.env.example: ECHO_VC_URL + ECHO_VC_WORKER_TOKEN
.\install-task.ps1 -User <account> # boot task; the account only writes work\, models\, voices\ and the log
.\restart.ps1                      # after updates (stops only Echo-VC's own processes)
```

### GPU worker (Linux with systemd)

`sudo bash deploy/setup-linux.sh --url https://voice.example.org --save-dir /home/me/MyDrive/Echo-VC` (`--dir` picks the program
folder, default `/opt/echo-vc`; it must belong to root). It asks for the worker token, brings its own Python 3.12 with the same package
versions and voice models, checks the graphics card and starts the service `echo-vc-worker` (log: `journalctl -u echo-vc-worker`). The service runs
under its own low-rights account: it can add files to the save folder, can't change or delete the files of others there, and can't see
anything else next to it. Settings from `worker.env.example` go into `extra.env` in the program folder. Update: run it again from
the new version.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `ECHO_VC_WORKER_TOKEN` | (required) | shared secret with the worker, 32+ characters |
| `ECHO_VC_ALLOWED_HOSTS` | | names the page is opened under (IPs and localhost always work) |
| `ECHO_VC_TRUSTED_PROXIES` | | reverse proxy addresses whose X-Forwarded-Proto is believed |
| `ECHO_VC_WORKER_NAME` | the GPU PC | name shown on the page |
| `ECHO_VC_MAX_TEXT` | 300000 | characters in one text job |
| `ECHO_VC_MAX_UPLOAD_MB` | 200 | largest recording upload |
| `ECHO_VC_MAX_CONVERT_MINUTES` | 120 | longest recording to change |
| `ECHO_VC_BIN_DAYS` | 30 | days a deleted voice stays in the bin |
| `ECHO_VC_KEEP_DAYS` | 365 | days history (and the text, for Run again) is kept |
| `ECHO_VC_APP_TOKEN` | (empty = off) | turns on the app-to-app API (`/api/app/*`, `Authorization: Bearer`), 32+ characters |
| `ECHO_VC_APP_VOICES` | (all) | comma-separated voice ids the app API may use |
| `ECHO_VC_APP_MAX_ACTIVE` | 2 | app jobs waiting or running at once |
| `ECHO_VC_APP_MAX_TEXT` | 60000 | characters in one app narration |
| `ECHO_VC_APP_KEEP_HOURS` | 24 | hours a finished app job's audio and timings are kept if the app never deletes them |
| `ECHO_VC_MAX_ATTEMPTS` | 3 | worker claims in a row without progress before a job fails |
| `ECHO_VC_LEASE_SECONDS` | 900 | how long a silent worker keeps a job |
| Worker: `ECHO_VC_URL`, `ECHO_VC_WORKER_TOKEN`, `ECHO_VC_SAVE_DIR`, `ECHO_VC_GPU_WAIT_SECONDS`, `ECHO_VC_KEEP_FAILED_DAYS`, `ECHO_VC_GPU_SHARE`, `ECHO_VC_CPU_FALLBACK` | | see `deploy/worker.env.example` |

## Privacy

Voice recordings are personal data. The server keeps them in `/data/voices` (include it in your backups or not, as
you choose); deleted voices go to a bin for `ECHO_VC_BIN_DAYS`, **Delete now** removes them at once (backups keep
their own copies). The worker caches only the short reference part, in a folder only its account can read, and
deletes it when the voice is deleted. A "Try this voice" sample stays on the server for an hour. The text you type is kept with its history entry (for Run again) until you
remove it; the first words of a text become its file name.

## Troubleshooting

- **"Unknown host name"** (421): open the page under an IP address, `localhost`, or a name listed in
  `ECHO_VC_ALLOWED_HOSTS`.
- **Jobs wait for the worker:** the worker PC is off or its task stopped. On that PC, look at `worker.log` in the
  install folder and restart it with `deploy\restart.ps1` (it stops only Echo-VC's own processes).
- **A sentence takes minutes or sounds wrong:** check the reference's written-down words on the Voices page match
  the recording word for word. Wrong words are the usual cause of rambling output.
- **"1 part may sound off"** in History: that piece's speaking speed stayed outside the normal range after three
  tries. Listen to it; if it is wrong, make the audio again from the Create page for a fresh take (Run again in
  History repeats the same take).
- **A tag is read aloud:** only the tags in the Moods section are understood; the Create page lists any it doesn't
  understand (for example `[pause 1,5s]`, write `[pause 1.5s]`).

## Releases and contributing

Changes are listed in [CHANGELOG.md](CHANGELOG.md); releases are tagged `vX.Y.Z`. Contributing and security
reporting follow the H0m3Lab organization guidelines.

## Licences

Echo-VC itself: MIT. It downloads and runs, but does not include:

| Component | Licence |
|---|---|
| Qwen3-TTS code and 0.6B/1.7B Base weights | Apache-2.0 |
| Whisper large-v3-turbo weights | MIT |
| Seed-VC code (installed by `setup-env.ps1` at a pinned commit, run as a separate program) | GPL-3.0 |
| Seed-VC's checkpoints (downloaded by its own code at install, checked against `deploy/seed-vc-files.sha256`) | see their model cards |
| PyTorch, transformers, ffmpeg (GPL build) | their own licences |

## Updating the pinned versions

Server packages: edit `requirements.in`, then
`pip-compile --generate-hashes --strip-extras -o requirements.txt requirements.in` in the base image. Worker: change
versions in `deploy/*-constraints.txt` together and run one Speak and one Convert job before committing. Models:
change the revision in `setup-env.ps1` and in `worker.py`'s model list.
