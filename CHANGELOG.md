# Changelog

All notable changes to this project are documented here. Format: [Keep a Changelog](https://keepachangelog.com/),
versions: [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.3.4] - 2027-01-02

### Added
- GPU worker on Linux: `deploy/setup-linux.sh` installs it as a systemd service under its own low-rights account.

### Fixed
- Convert reported a length of 0 seconds.

## [0.3.3] - 2027-01-01

### Added
- Worker limits for a PC someone is using: `ECHO_VC_GPU_SHARE` (percent of the time the voice engine may work) and
  `ECHO_VC_CPU_FALLBACK=0` (wait for the graphics card, never use the processor).
- `setup-env.ps1 -Python <python.exe>`: use a Python 3.12 in another place.
- The worker log says why the graphics card could not be read.

### Fixed
- Convert hung for ever once the worker folder was read-only: a sound package could not write its cache.

## [0.3.2] - 2026-12-22

### Fixed
- Run again made every part anew. It now keeps the old job's seed and voice model, so a long text that failed near its end
  goes on from the parts already made. For a different take, use the Create page.
- A paragraph with only a word in brackets that is no tag, such as `[Music]` or `[Chapter 2]`, was left out without a word.
  It is read aloud, as the README says.
- When the server could not be told that a file was saved, the job was made again and a second copy ("(2)") was saved. The
  worker now remembers saved files until the server knows. **Update the worker too** (`worker\worker.py`, then
  `deploy\restart.ps1`).

## [0.3.1] - 2026-12-22

### Security
- A session cookie with a non-ASCII signature gave an error page (500). It is refused like any other wrong cookie.
- The browser protections (no framing, no foreign content) are on every answer, refusals included.

### Fixed
- A voice without a name was refused but left an empty folder.
- A recording could be removed while the voice's reference was still being cut from it.
- Run again on a failed Convert ignored the limit on waiting jobs.

### Changed
- The Compose example runs the container locked down: read-only file system, no Linux capabilities, no new privileges,
  logs capped at 30 MB. **If you copy these lines into your own compose file, copy all of them**: `read_only` needs the
  `tmpfs: [/tmp]` line. Keep the data folder writable for user 99:100.
- The Docker health check no longer goes through a proxy set for the container, and reads the whole answer.
- CI runs the logo test as well.

### Docs
- Plain-English code comments, section by section.

## [0.3.0] - 2026-12-18

### Added
- App-to-app API (`/api/app/*`), off unless `ECHO_VC_APP_TOKEN` is set: another app on the home network lists the
  voices, asks for a narration as ordered segments (a piece never crosses a segment), follows its progress, downloads
  the FLAC and the time of every piece, and deletes the job. Only jobs it made are visible to it
  (`ECHO_VC_APP_VOICES`, `ECHO_VC_APP_MAX_ACTIVE`, `ECHO_VC_APP_MAX_TEXT`, `ECHO_VC_APP_KEEP_HOURS`). Its text is
  deleted when the job ends (each piece's words stay only in the timings, until the app deletes the job or
  `ECHO_VC_APP_KEEP_HOURS` pass); its audio is not saved into the save folder. An app job not started within that time
  fails; at most 10 finished app jobs are held; the worker deletes leftover job text after a crash. History shows these jobs; Run again is
  refused for them.
- The worker records where each piece starts and ends when it joins them.

### Fixed
- The worker could not send a "Try" sample back: a request with its own headers failed with "multiple values for
  headers" (since 0.2.4).
- CI installs numpy, which the worker tests need.

## [0.2.4] - 2026-12-16

### Security
- The worker accepts audio from the server only as plain 16-bit mono WAV of a sane length (references at most 60 s,
  recordings to convert at most 3 hours) before any engine opens it, so a playlist or another format renamed `.wav`
  can never reach the audio libraries or ffmpeg (found in the pre-publish audit).
- The final ffmpeg step reads only local WAV files (`-protocol_whitelist file -f wav`).
- A mood that is not text is treated as calm instead of failing the job.
- `deploy/seed-vc-files.sha256` committed: a new install checks Seed-VC's downloaded files against it.

## [0.2.3] - 2026-12-16

### Fixed
- A piece that runs away (the model keeps talking) now stops at the length of very slow speech and is tried again
  with a new seed, instead of running for many minutes.

### Changed
- The Pause button selects the number in `[pause 1s]`, so typing a number replaces it.
- `docs/tagging-guide-for-chatgpt.md`: tag rules to paste into a chat assistant that writes scripts.

## [0.2.2] - 2026-12-16

### Added
- `[pause 2s]` in the text adds that many seconds of silence (`[pause]` = 1 s, decimals work, at most 10 s in one
  place); `[breath]` adds half a second. They don't change the mood and are never read aloud. Pause and Breath buttons
  on Create (always shown); a number on any other tag is flagged.

## [0.2.1] - 2026-12-16

### Added
- App logo: tab icon, iPhone home-screen icon, and on the Create and sign-in pages. `logo.svg` and
  `apple-touch-icon.png` are served without a login (the sign-in page shows them); both are plain images.

## [0.2.0] - 2026-12-16

### Added
- **Moods.** A voice can have one recording per mood (Teaching, Excited, Question, Serious, Story, Preaching; the main
  reference is Calm). In the text, `[excited]` etc. reads from the tag to the end of the paragraph with that mood's
  recording (`[calm]` or `[/excited]` ends it sooner); tags are never read aloud. Mood buttons on Create insert a tag
  at the cursor and only show moods the voice has; a warning names `[words]` that are not moods (they are read aloud)
  or moods the voice lacks. A tag for a missing mood is refused with its name.
- A recording whose file name is one mood word ("Excited.wav") becomes that mood when added (whole words; two moods
  in one name: none). Voices page: a Moods section per voice (recording, player, words to correct). Several
  recordings can be added at once.
- `docs/reading-script-moods.md`: a script with one part per mood.

### Changed
- Every reference part is cleaned (50 Hz high-pass: rumble and the offset some recorders add) and levelled to the same
  speech loudness when it is cut. Existing main references are cut again once at start-up from the same part (same
  words, new checksum); jobs still waiting with the old one fail with "reference changed" (Run again works).
- When joining, every piece is set to the same speech level (one fixed gain per piece, at most 12 dB, never clipping),
  so switching moods does not jump in volume.
- Worker API: `/api/worker/next` hands out mood jobs only to a worker that sends `X-Worker-Caps: moods`; claims carry
  `refs` (mood -> hash + words); `/api/worker/jobs/{id}/voice?mood=` serves one of the job's moods. Update the worker
  first; a 0.1.x worker keeps working for jobs without tags. Empty the queue before rolling the server back.

## [0.1.1] - 2026-12-16

### Added
- Optional **File name** box next to Make audio and Change it. The file is saved as exactly that name (letters,
  digits and `-_.,()'` kept, other characters become spaces, `.mp3`/`.wav` ending added for you); an existing file is
  never replaced (` (2)` is added). Empty, or only symbols: the usual "voice - first words - date" name. Run again
  keeps the name.

### Changed
- A text piece that makes no progress on the graphics card is restarted after 4 minutes (was 10), then 8 and 12
  minutes on the next tries in a row. Writing down a voice's reference keeps 10 minutes. Seen live: when
  another program fills the card, one piece can hang; the restart keeps finished pieces and carries on.
- Stuck restarts start a fresh count when pieces finished in between, so a long narration with a few separate
  hangs never fails; three restarts in a row without progress still fail the job.

## [0.1.0] - 2026-12-16

### Added
- Voices: make a voice from 1-20 recordings (consent tick stored), automatic 6-15 s reference part with a player,
  words written down by Whisper and editable, Advanced pick of another part, bin with restore, "Delete now".
- Create page: type or paste text (up to 300,000 characters, split into sentence groups and joined), or change a
  recording into the voice (Seed-VC); MP3 or WAV; "Try this voice" sample played on the page.
- Long texts resume after a restart or lost connection (finished pieces are kept); a job keeps its model.
- History with Run again and Remove; files labelled "AI-generated voice" in their comment tag.
- GPU worker for Windows with two environments, pinned models, kill-on-close engine processes, locked folders.
