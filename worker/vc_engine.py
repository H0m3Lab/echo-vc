"""Echo-VC worker: change a recording into the voice with Seed-VC (installed separately at a pinned commit, GPL-3.0;
not part of this repository). Runs Seed-VC's own inference.py in this process (venv-vc), so its models load once,
and prints one JSON line {"out": <wav path>} or {"error": ...}.

Seed-VC splits long recordings into overlapping windows and cross-fades them itself.
"""
import argparse
import json
import runpy
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed-vc", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    ap.add_argument("--steps", type=int, default=30)
    a = ap.parse_args()
    root = Path(a.seed_vc).resolve()
    # Hide the graphics card before Seed-VC imports torch: that is how it is made to use the processor.
    if a.device == "cpu":
        import os
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
    # Pretend to be Seed-VC's own command line: its script reads sys.argv and imports from its own folder.
    sys.path.insert(0, str(root))
    sys.argv = ["inference.py", "--source", a.source, "--target", a.target, "--output", a.output,
                "--diffusion-steps", str(a.steps), "--length-adjust", "1.0", "--inference-cfg-rate", "0.7",
                "--f0-condition", "False", "--auto-f0-adjust", "False", "--semi-tone-shift", "0",
                "--fp16", "True" if a.device == "cuda" else "False"]
    if sys.platform != "win32":     # torchaudio's first choice on Linux (sox) crashes while saving; Windows uses soundfile anyway
        import functools
        import torchaudio
        torchaudio.save = functools.partial(torchaudio.save, backend="soundfile")
    runpy.run_path(str(root / "inference.py"), run_name="__main__")
    # Seed-VC picks its own file name, so take the newest WAV in the output folder (the worker empties it first).
    outs = sorted(Path(a.output).glob("*.wav"), key=lambda p: p.stat().st_mtime)
    if not outs:
        raise RuntimeError("Seed-VC finished without writing a file")
    print(json.dumps({"out": str(outs[-1])}), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(json.dumps({"error": f"{e.__class__.__name__}: {e}"[:400]}), flush=True)
        raise
