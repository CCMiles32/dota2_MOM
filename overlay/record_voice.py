"""Records a sample of your voice for clone_voice.py to copy.

    python record_voice.py            records 40 seconds from the default microphone
    python record_voice.py --seconds 60

It shows a passage to read, counts down, records, and saves overlay/voice_sample/me.wav. The recording
stays on this computer. Read in the voice you want the overlay to use: clear, steady, close to the
microphone, in a quiet room. Run it again to replace the sample.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

SAMPLE = Path(__file__).resolve().parent / "voice_sample" / "me.wav"
RATE = 24000

PASSAGE = """Read this out loud, at a steady pace, until the recording stops:

  Buy the Staff of Wizardry. Take the Veil of Avernus. Save your gold for the next shop.
  Power Treads, Black King Bar, Aghanim's Scepter, Blade of Alacrity, Ogre Axe and Point Booster.
  This is my normal speaking voice, clear and relaxed, the way I would call something out to a friend.
  The quick brown fox jumps over the lazy dog, while seven wizards mix a potion in a quiet room.
  Buy the augment. None of these look good. Finish the build before the boss arrives.
  One, two, three, four, five, six, seven, eight, nine, ten. That is everything, thank you.
"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=int, default=40)
    args = ap.parse_args()
    try:
        import numpy as np
        import sounddevice as sd
        import soundfile as sf
    except ImportError:
        raise SystemExit("Run this with the voice environment: ..\\.venv-voice\\Scripts\\python record_voice.py")
    print(PASSAGE)
    print("Microphone:", sd.query_devices(kind="input")["name"])
    for n in (3, 2, 1):
        print(f"  starting in {n}...", flush=True)
        time.sleep(1)
    print(f"RECORDING for {args.seconds} seconds. Start reading now.", flush=True)
    audio = sd.rec(int(args.seconds * RATE), samplerate=RATE, channels=1, dtype="float32")
    for left in range(args.seconds, 0, -5):
        time.sleep(min(5, left))
        print(f"  {max(0, left - 5)} seconds left", flush=True)
    sd.wait()
    peak = float(np.abs(audio).max())
    if peak < 0.02:
        sys.exit("That was almost silent. Check the microphone is the default input and not muted, then run again.")
    SAMPLE.parent.mkdir(exist_ok=True)
    sf.write(str(SAMPLE), audio / max(peak, 1e-6) * 0.9, RATE, subtype="PCM_16")
    print(f"Saved {SAMPLE} (loudest level {peak:.2f}). Next: ..\\.venv-voice\\Scripts\\python clone_voice.py")


if __name__ == "__main__":
    main()
