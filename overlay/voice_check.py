"""Finds voice-pack clips that do not say their words, by transcribing them with a local speech recognizer.

    python voice_check.py            list clips whose transcript differs from the text
    python voice_check.py --fix      re-read those clips (clone_voice.py), up to --rounds times

Item names are unusual words, so a clip counts as right when the recognizer, told the list of item names,
hears the text; short everyday phrases ("Buy") are checked with no hint at all.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VOICE = HERE / "voice"


def norm(s: str) -> str:
    s = s.lower().replace("lvl", "level").replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", s)


def find_bad(model, rows, fixed: set[str]) -> list[tuple[str, str, str]]:
    import librosa

    bad = []
    for fname, text in rows:
        audio, _ = librosa.load(str(VOICE / fname), sr=16000)
        hint = None if text in fixed else f"Dota 2 item: {text}."
        segs, _ = model.transcribe(audio, beam_size=5, initial_prompt=hint, language="en")
        got = " ".join(s.text for s in segs).strip()
        if norm(got) != norm(text):
            bad.append((fname, text, got))
    return bad


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fix", action="store_true")
    ap.add_argument("--rounds", type=int, default=4)
    ap.add_argument("--only-fixed", action="store_true", help="Check only the short fixed phrases")
    args = ap.parse_args()
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise SystemExit("Needs faster-whisper in the voice environment: ..\\.venv-voice\\Scripts\\python -m pip install faster-whisper")
    from speak import CHEERS
    from voice_pack import FIXED

    fixed = set(FIXED) | set(CHEERS)
    rows = [ln.split("\t") for ln in (VOICE / "phrases.tsv").read_text(encoding="utf-8").splitlines() if "\t" in ln]
    rows = [r for r in rows if (VOICE / r[0]).exists()]
    if args.only_fixed:
        rows = [r for r in rows if r[1] in fixed]
    model = WhisperModel("small.en", device="cpu", compute_type="int8")
    bad = find_bad(model, rows, fixed)
    for rnd in range(args.rounds if args.fix else 0):
        if not bad:
            break
        print(f"Round {rnd + 1}: re-reading {len(bad)} clips", flush=True)
        subprocess.run([sys.executable, str(HERE / "clone_voice.py"), "--only", *[t for _, t, _ in bad]], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        bad = find_bad(model, [(f, t) for f, t, _ in bad], fixed)
    print(f"{len(rows) - len(bad)} of {len(rows)} clips read correctly" if not args.fix else f"{len(bad)} clips still differ")
    for _, text, got in bad:
        print(f"  {text!r} heard as {got!r}")


if __name__ == "__main__":
    main()
