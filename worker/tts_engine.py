"""Echo-VC worker: read text pieces in a cloned voice (Qwen3-TTS Base, Apache-2.0) and join them into one WAV.

Runs in its own process (venv-tts) with a spec file from worker.py:
  {"chunks": [{"text", "pause": "s"|"p", "mood", "gap": extra seconds of silence after it}], "refs": {mood: {"wav", "text", "hash"}}, "model_dir", "model",
   "device", "seed", "pieces": folder for finished pieces, "out": joined wav}
Each piece is read with its mood's reference recording. A finished piece is saved as
pieces/<sha256(model, seed, that reference's hash, text)>.wav (temp name, then rename), so a run that stops (crash,
restart, lost lease, Run again) reuses every piece already made with the same model, seed and reference.
When joining, every piece is set to the same speech loudness (one fixed gain per piece, no compressor), so a switch
between moods (references) does not jump in volume.
stdout: "done N" after each piece, "oom" when the graphics card ran out of memory (exit 3), then one JSON line
{"seconds": ...} or {"error": ...}.

Quality check per piece: its length must fit its text (about 15 characters a second) and it must not be silent; a
piece that cut off, looped or went quiet is made again with another seed (up to 2 more times, keeping the best).
"""
import hashlib
import json
import os
import sys
from pathlib import Path

PAUSE = {"s": 0.15, "p": 0.6}   # seconds of silence after a piece: sentence group / paragraph end
PIECE_LEVEL = 0.1                # speech RMS every piece is set to when joining (about -20 dBFS)


# --- Small rules, tested without a GPU ---
# Proven: tests/test_worker.py "pieces levelled toward the same loudness", "gain never clips and stays within 12 dB".
def level_gain(w, rate: int) -> float:
    """One gain for a piece: its speech (20 ms frames above -40 dBFS) to PIECE_LEVEL, at most 12 dB up or down, and
    never so much that a peak clips."""
    import numpy as np
    fr = max(1, int(rate * 0.02))
    n = len(w) // fr
    if n == 0:
        return 1.0
    e = np.sqrt(np.mean(w[: n * fr].reshape(n, fr) ** 2, axis=1))
    speech = e[e > 0.01]
    if len(speech) == 0:
        return 1.0
    g = PIECE_LEVEL / float(np.sqrt(np.mean(speech ** 2)))
    g = min(max(g, 10 ** (-12 / 20)), 10 ** (12 / 20))
    peak = float(np.max(np.abs(w))) or 1.0
    return min(g, 0.97 / peak)


# The name of a finished piece. A change in any part gives another name, so an old piece is never used by mistake.
# Proven: tests/test_worker.py "other model / seed / voice / text -> other key".
def piece_key(model: str, seed: int, voice: str, text: str) -> str:
    return hashlib.sha256(json.dumps([model, seed, voice, text], ensure_ascii=False).encode("utf-8")).hexdigest()


def max_tokens(chars: int) -> int:
    """Longest a piece may run: 12 sound tokens a second (12 Hz model) at a very slow 5 characters a second + 4 s.
    A runaway (the model keeps talking or humming) stops here, fails plausible() and is retried with a new seed
    instead of running for many minutes."""
    return max(96, min(2048, int(12 * (chars / 5 + 4))))


# Proven: tests/test_worker.py "cut-off piece flagged", "looping piece flagged", "silent piece flagged".
def plausible(seconds: float, chars: int, rms: float) -> float:
    """0 = good; bigger = worse (how far the speaking rate is outside 7-25 characters a second, or silent)."""
    if rms < 0.003 or seconds <= 0.2:
        return 99.0
    rate = chars / seconds
    return 0.0 if 7 <= rate <= 25 else (7 / rate if rate < 7 else rate / 25)


# --- One run: make the missing pieces, then join all of them ---
# The spec comes from worker.py, which has already checked it.
def main() -> int:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
    import numpy as np
    import soundfile as sf
    import torch
    from qwen_tts import Qwen3TTSModel

    device = spec["device"]
    pieces = Path(spec["pieces"])
    pieces.mkdir(parents=True, exist_ok=True)
    refs = spec.get("refs") or {"calm": {"wav": spec["ref_wav"], "text": spec["ref_text"], "hash": spec["voice_hash"]}}
    moods = [c.get("mood", "calm") for c in spec["chunks"]]
    keys = [piece_key(spec["model"], int(spec["seed"]), refs[m]["hash"], c["text"]) for m, c in zip(moods, spec["chunks"])]
    # Resume: only pieces that are not on disk yet are made.
    todo = [i for i, k in enumerate(keys) if not (pieces / f"{k}.wav").exists()]
    done = len(keys) - len(todo)
    main_hash = (refs.get("calm") or next(iter(refs.values())))["hash"]
    # Pieces that never passed the quality check. Kept on disk so a resumed run still reports them to the owner.
    uncertain_file = pieces / f".uncertain-{main_hash[:16]}-{spec['seed']}.json"   # entries are piece keys
    try:
        uncertain = set(json.loads(uncertain_file.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        uncertain = set()
    print(f"done {done}", flush=True)
    if todo:
        try:
            if device == "cuda":
                model = Qwen3TTSModel.from_pretrained(spec["model_dir"], device_map="cuda:0", dtype=torch.bfloat16,
                                                      attn_implementation="sdpa")
            else:
                torch.set_num_threads(max(1, (os.cpu_count() or 4) - 2))   # leave the PC usable
                model = Qwen3TTSModel.from_pretrained(spec["model_dir"], device_map="cpu", dtype=torch.float32)
            prompts = {}   # one per mood, made when first needed
            for i in todo:
                text = spec["chunks"][i]["text"]
                if moods[i] not in prompts:
                    r = refs[moods[i]]
                    prompts[moods[i]] = model.create_voice_clone_prompt(ref_audio=r["wav"], ref_text=r["text"])
                prompt = prompts[moods[i]]
                # Up to three tries, each with another seed; the best one is kept.
                best = None
                for t in range(3):
                    torch.manual_seed(int(spec["seed"]) + 7919 * t)
                    with torch.inference_mode():
                        wavs, rate = model.generate_voice_clone(text=text, voice_clone_prompt=prompt,
                                                                max_new_tokens=max_tokens(len(text)))
                    w = np.asarray(wavs[0], dtype=np.float32).reshape(-1)
                    score = plausible(len(w) / rate, len(text), float(np.sqrt(np.mean(w * w))) if len(w) else 0.0)
                    if best is None or score < best[0]:
                        best = (score, w, rate)
                    if score == 0.0:
                        break
                    print(f"piece {i}: retry (check {score:.2f})", file=sys.stderr, flush=True)
                score, w, rate = best
                if score >= 99.0:   # silent after three tries: never join a gap into the audio
                    raise RuntimeError(f"part {i + 1} of the text came out silent three times; check that part of the text")
                if score > 0:
                    uncertain.add(keys[i])
                    uncertain_file.write_text(json.dumps(sorted(uncertain)), encoding="utf-8")
                # Temp name, then rename: a crash never leaves half a piece that a later run would trust.
                tmp = pieces / f".{keys[i]}.{os.getpid()}.tmp.wav"
                sf.write(str(tmp), w, rate, subtype="PCM_16")
                os.replace(tmp, pieces / f"{keys[i]}.wav")
                done += 1
                print(f"done {done}", flush=True)
            del model
        except torch.cuda.OutOfMemoryError:
            print("oom", flush=True)
            return 3
        # Some graphics-memory errors arrive as a plain RuntimeError; exit 3 tells the worker to wait and try again.
        except RuntimeError as e:
            if "out of memory" in str(e).lower() or "cublas_status_alloc_failed" in str(e).lower():
                print("oom", flush=True)
                return 3
            raise
    # join: each piece, then its pause; written as it goes (a 2-hour narration never sits in memory at once)
    out, tmp_out = Path(spec["out"]), Path(spec["out"] + ".tmp.wav")
    rate = sf.info(str(pieces / f"{keys[0]}.wav")).samplerate
    total = 0.0
    timings = []                     # where each piece's speech starts and ends in the joined file (0.3.0)
    with sf.SoundFile(str(tmp_out), "w", samplerate=rate, channels=1, subtype="PCM_16") as fh:
        for n, (k, c) in enumerate(zip(keys, spec["chunks"])):
            data, r = sf.read(str(pieces / f"{k}.wav"), dtype="float32")
            if r != rate:
                raise RuntimeError("pieces have different sample rates")
            data = (data.reshape(-1) * level_gain(data.reshape(-1), rate)).astype(np.float32)
            fh.write(data)
            timings.append({"i": n, "start": round(total, 3), "end": round(total + len(data) / rate, 3)})
            gap = np.zeros(int(rate * (PAUSE.get(c.get("pause"), 0.15) + float(c.get("gap") or 0))), dtype=np.float32)
            fh.write(gap)
            total += len(data) / rate + len(gap) / rate
    os.replace(tmp_out, out)
    Path(spec["out"] + ".timings.json").write_text(json.dumps(timings), encoding="utf-8")
    print(json.dumps({"seconds": round(total, 1), "uncertain": sum(1 for k in keys if k in uncertain)}), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(json.dumps({"error": f"{e.__class__.__name__}: {e}"[:400]}), flush=True)
        raise
