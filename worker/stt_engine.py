"""Echo-VC worker: write down what is said in a voice's reference part (Whisper large-v3-turbo via transformers).

The voice model copies a voice best when it knows the exact words of its reference. Runs in its own process
(venv-tts). stdout: "done 0" when finished, then one JSON line {"text": ...} or {"error": ...}.
"""
import argparse
import json
import sys


# The big libraries are imported after the arguments are read, so a wrong call fails at once.
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    a = ap.parse_args()
    import soundfile as sf
    import torch
    from transformers import pipeline

    # Not enough graphics memory: carry on with the processor (slower) instead of failing the voice.
    device = a.device
    try:
        asr = pipeline("automatic-speech-recognition", model=a.model_dir, device=0 if device == "cuda" else -1,
                       torch_dtype=torch.float16 if device == "cuda" else torch.float32)
    except torch.cuda.OutOfMemoryError:
        device = "cpu"
        asr = pipeline("automatic-speech-recognition", model=a.model_dir, device=-1, torch_dtype=torch.float32)
    # Given to the model as samples, not as a path: transformers would otherwise call ffmpeg to open it.
    audio, rate = sf.read(a.input, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    out = asr({"raw": audio, "sampling_rate": rate}, generate_kwargs={"task": "transcribe"})
    print("done 0", flush=True)
    print(json.dumps({"text": str(out.get("text") or "").strip(), "device": device}), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    # The last line of stdout is what the worker shows; the full trace goes to stderr (the log file).
    except Exception as e:
        print(json.dumps({"error": f"{e.__class__.__name__}: {e}"[:400]}), flush=True)
        raise
