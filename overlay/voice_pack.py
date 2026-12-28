"""Makes and checks the voice pack: one short WAV per thing the overlay can say, in overlay/voice/.

    python voice_pack.py --list       write voice/phrases.tsv (file name <tab> text) for every phrase
    python voice_pack.py --check      say how many clips are present and which are missing
    python voice_pack.py --system     fill in missing clips with the Windows system voice (a stand-in)

To hear your own voice, put a WAV for each line of phrases.tsv into voice/ under the listed file name:
record them, or have a voice model trained on your voice read the "text" column. Clips made by different
tools are fine as long as they are plain PCM WAV; the overlay plays whatever is there and falls back to
the system voice for anything missing.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

from mom_data import MomData
from speak import VOICE_DIR, slug

FIXED = ["Buy", "Take", "Buy the augment", "Take the augment", "Save your gold", "None look good", "or save for your plan"]


def phrases(data: MomData) -> list[tuple[str, str]]:
    """(file name without .wav, text to say) for the fixed phrases and every item and souvenir name."""
    names = sorted({data.item_name(k) for k in data.items} | {data.S[s] for s in set(data.souvenirs.values())})
    out: dict[str, str] = {}
    for text in FIXED + names:
        out.setdefault(slug(text), text)
    return sorted(out.items(), key=lambda kv: (kv[1] not in FIXED, kv[1]))


def render_system(todo: list[tuple[str, str]], folder: Path) -> None:
    """Render clips with the Windows system voice, straight to files (nothing is played)."""
    if sys.platform != "win32":
        raise SystemExit("--system uses the Windows speech engine; on Linux make the clips with your own tool.")
    lines = "\n".join(f"{name}\t{text}" for name, text in todo)
    with tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False, encoding="utf-8") as f:
        f.write(lines)
    script = (
        "Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"Get-Content -Encoding UTF8 '{f.name}' | ForEach-Object {{ $p = $_ -split \"`t\"; "
        f"$s.SetOutputToWaveFile((Join-Path '{folder}' ($p[0] + '.wav'))); $s.Speak($p[1]) }}; $s.SetOutputToNull(); $s.Dispose()"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True)
    Path(f.name).unlink(missing_ok=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--system", action="store_true")
    args = ap.parse_args()
    VOICE_DIR.mkdir(exist_ok=True)
    all_phrases = phrases(MomData())
    if args.list or not (args.check or args.system):
        (VOICE_DIR / "phrases.tsv").write_text("\n".join(f"{n}.wav\t{t}" for n, t in all_phrases) + "\n", encoding="utf-8")
        print(f"Wrote {VOICE_DIR / 'phrases.tsv'}: {len(all_phrases)} phrases")
    missing = [(n, t) for n, t in all_phrases if not (VOICE_DIR / f"{n}.wav").exists()]
    if args.system and missing:
        render_system(missing, VOICE_DIR)
        print(f"Rendered {len(missing)} clips with the system voice")
        missing = [(n, t) for n, t in all_phrases if not (VOICE_DIR / f"{n}.wav").exists()]
    if args.check or args.system:
        print(f"{len(all_phrases) - len(missing)} of {len(all_phrases)} clips present" +
              (": missing " + ", ".join(t for _, t in missing[:12]) + (" ..." if len(missing) > 12 else "") if missing else ""))


if __name__ == "__main__":
    main()
