"""Fills the voice pack with clips in your own voice, made on this computer.

    python clone_voice.py                     every phrase, from voice_sample/me.wav
    python clone_voice.py --only "Buy" "Power Treads"     redo particular phrases
    python clone_voice.py --sample other.wav --limit 10   try a few first

Uses Chatterbox (an open voice-cloning model, MIT licence) on the graphics card. It listens to the sample
recorded by record_voice.py and reads each line of voice/phrases.tsv in that voice, saving one WAV per
line into voice/, which is where the overlay looks. Nothing is sent anywhere; the model's files are
downloaded once on first use. Existing clips are kept in voice_previous/ so you can go back.

Only use a sample of your own voice, or one you have permission to copy.
"""

from __future__ import annotations

import argparse
import shutil
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VOICE, SAMPLE = HERE / "voice", HERE / "voice_sample" / "me.wav"


def trim_and_check(wav, rate: int) -> tuple[object, float]:
    """Cut silence off both ends; return the clip and its length in seconds."""
    import numpy as np

    a = np.asarray(wav, dtype="float32").reshape(-1)
    loud = np.flatnonzero(np.abs(a) > 0.02 * max(1e-6, float(np.abs(a).max())))
    if loud.size:
        pad = int(rate * 0.04)
        a = a[max(0, loud[0] - pad): loud[-1] + pad]
    return a, len(a) / rate


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sample", type=Path, default=SAMPLE)
    ap.add_argument("--only", nargs="*", help="Only these phrases (the text, as in phrases.tsv)")
    ap.add_argument("--limit", type=int, default=0, help="Stop after this many clips")
    ap.add_argument("--out", type=Path, default=VOICE)
    ap.add_argument("--tries", type=int, default=3, help="Re-read a line this many times if it comes out the wrong length")
    args = ap.parse_args()
    if not args.sample.exists():
        raise SystemExit(f"No voice sample at {args.sample}. Record one first: python record_voice.py")
    rows = [ln.split("\t") for ln in (VOICE / "phrases.tsv").read_text(encoding="utf-8").splitlines() if "\t" in ln]
    if args.only:
        want = {t.lower() for t in args.only}
        rows = [r for r in rows if r[1].lower() in want]
    if args.limit:
        rows = rows[: args.limit]
    try:
        import soundfile as sf
        import torch
        from chatterbox.tts import ChatterboxTTS
    except ImportError:
        raise SystemExit("Run this with the voice environment: ..\\.venv-voice\\Scripts\\python clone_voice.py")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"Loading the voice model on {device} ...", flush=True)
    model = ChatterboxTTS.from_pretrained(device=device)
    model.prepare_conditionals(str(args.sample))  # listen to the sample once, reuse it for every line
    args.out.mkdir(exist_ok=True)
    backup = args.out.parent / "voice_previous"
    t0, odd = time.time(), []
    for i, (fname, text) in enumerate(rows, 1):
        # A model reading two words can rush or ramble; a believable length is the check.
        words = len(text.split())
        lo, hi = 0.18 + 0.12 * words, 1.2 + 0.75 * words
        best = None
        for _ in range(max(1, args.tries)):
            wav = model.generate(text if text.endswith((".", "!", "?")) else text + ".")
            clip, secs = trim_and_check(wav.squeeze(0).cpu().numpy(), model.sr)
            if best is None or abs(secs - (lo + hi) / 2) < abs(best[1] - (lo + hi) / 2):
                best = (clip, secs)
            if lo <= secs <= hi:
                break
        if not lo <= best[1] <= hi:
            odd.append(f"{text} ({best[1]:.1f}s)")
        dest = args.out / fname
        if dest.exists() and args.out == VOICE:
            backup.mkdir(exist_ok=True)
            shutil.copy2(dest, backup / fname)
        sf.write(str(dest), best[0], model.sr, subtype="PCM_16")
        if i % 20 == 0 or i == len(rows):
            print(f"  {i}/{len(rows)} clips ({time.time() - t0:.0f}s)", flush=True)
    print(f"Done: {len(rows)} clips in {args.out}.")
    if odd:
        print("These came out an unusual length; listen and redo with --only if they sound wrong:\n  " + "\n  ".join(odd))


if __name__ == "__main__":
    main()
