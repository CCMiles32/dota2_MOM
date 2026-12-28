"""Reads a suggestion out loud.

What is said is built from short parts ("Buy", "Staff of Wizardry"). Each part is looked up as a clip in
overlay/voice/<slug>.wav; when every part has a clip they are joined and played at once, with no speech
model running during the game. That folder is the voice pack: fill it with clips in any voice (your own,
recorded or cloned; see voice_pack.py) and the overlay speaks in that voice. Parts without a clip are
spoken by the system voice instead, so nothing is ever silent.
"""

from __future__ import annotations

import io
import random
import re
import shutil
import subprocess
import sys
import threading
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
VOICE_DIR = HERE / "voice"
WINDOWS = sys.platform == "win32"


def slug(text: str) -> str:
    """'Aghanim's Scepter' -> 'aghanims_scepter': the clip's file name."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower().replace("'", "")).strip("_")


# Said before the pick's name; one is chosen at random each time.
OPENINGS = [
    "Miles, please listen to me, you need to get",
    "Hmm, I don't know, get",
    "Okay, hear me out, get",
    "Trust me on this one, get",
    "Easy choice, get",
    "No question about it, get",
    "If I were you, I would get",
    "The numbers say get",
    "Honestly, just get",
    "Do yourself a favor and get",
    "Alright, this shop, get",
    "I have a good feeling about this, get",
    "Listen, you really want",
    "The smart money is on",
    "Stop scrolling and get",
    "You know what you need? You need",
    "Big brain play, get",
    "Do not overthink it, get",
    "This one is obvious, get",
    "Miles, for the love of all that is good, get",
    "Let me think. Yeah, get",
    "Best thing in the shop, get",
    "I ran the numbers twice, get",
    "Spend the gold, get",
    "Winners buy this, get",
    "You are going to thank me later, get",
    "Go on, treat yourself, get",
    "Do not argue with me, get",
    "Okay okay okay, get",
    "Coach says get",
    "Right now, before you forget, get",
    "It is not even close, get",
]
OPENING = OPENINGS[0]

# Said now and then during play when "Say something encouraging" is ticked.
CHEERS = [
    "You are playing great, Miles, keep it going.",
    "Nice work, you have got this.",
    "Stay calm and keep farming, you are doing fine.",
    "That was a good round, keep it up.",
    "Miles, you are stronger than this boss.",
    "Deep breath, you are in control of this run.",
    "Good decisions win games, and you are making them.",
    "Do not tilt, the next round is yours.",
    "Your build is coming together nicely.",
    "Keep your head up, this run is winnable.",
    "You have beaten worse than this before.",
    "I believe in you, Miles, go finish it.",
    "Look at you go, that was clean.",
    "Remember to drink some water.",
    "Sit up straight, champion.",
    "Honestly, I am impressed.",
    "One round at a time, that is all it takes.",
    "You are the carry now, act like it.",
    "Okay, that was actually really good.",
    "Do not forget to use your abilities.",
    "Unclench your jaw and relax your shoulders.",
    "The boss is more scared of you than you are of it.",
    "Stay focused, the gold will come.",
    "You were born for this game mode.",
    "Nobody plays this hero like you do.",
    "Whatever happens, I am proud of you.",
    "Keep moving, standing still gets you killed.",
    "This is the run, I can feel it.",
    "Smile, you are having fun, remember?",
    "Check your items, you might have something to use.",
    "Calm hands, clear head, easy win.",
    "You are doing better than you think.",
    "Lock in, this is the important part.",
    "That is my guy, keep it rolling.",
]


def sentence(top_name: str | None, choice: bool = False, advice: str = "") -> list[str]:
    """The parts to say for a result: the top pick, or to keep the gold."""
    if not top_name:
        return ["None look good"] if choice else ["Save your gold"]
    name = top_name
    parts = [random.choice(OPENINGS)]
    if name.startswith("Augment: "):
        name = name[len("Augment: "):]
    parts.append(re.sub(r"\s*\(souvenir\)\s*$", "", name))
    if advice:
        parts.append("or save for your plan")
    return parts


def _trim(raw: bytes, channels: int, width: int, rate: int) -> bytes:
    """Cut the silence before and after a clip (16-bit clips only), so joined parts flow like a sentence."""
    if width != 2 or not raw:
        return raw
    import numpy as np

    a = np.frombuffer(raw, dtype="<i2").reshape(-1, channels)
    loud = np.flatnonzero(np.abs(a).max(axis=1) > 0.02 * 32768)
    if loud.size == 0:
        return raw
    pad = int(rate * 0.03)
    return a[max(0, loud[0] - pad): loud[-1] + pad].tobytes()


def _join(paths: list[Path]) -> bytes | None:
    """The clips as one WAV, or None when their formats differ."""
    frames, params = [], None
    for p in paths:
        with wave.open(str(p), "rb") as w:
            fmt = (w.getnchannels(), w.getsampwidth(), w.getframerate())
            if params is None:
                params = fmt
            elif fmt != params:
                return None
            frames.append(_trim(w.readframes(w.getnframes()), *fmt))
            frames.append(b"\x00" * (params[0] * params[1] * int(params[2] * 0.09)))  # a short gap between parts
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(params[0])
        w.setsampwidth(params[1])
        w.setframerate(params[2])
        w.writeframes(b"".join(frames))
    return out.getvalue()


class Speaker:
    def __init__(self, folder: Path | None = None):
        self.folder = folder or VOICE_DIR
        self._busy = threading.Lock()

    def clips(self, parts: list[str]) -> list[Path] | None:
        paths = [self.folder / f"{slug(p)}.wav" for p in parts]
        return paths if all(p.exists() for p in paths) else None

    def say(self, parts: list[str]) -> str:
        """Speak without blocking. Returns how: "pack", "system" or "busy" (still saying the last one)."""
        if not parts or not self._busy.acquire(blocking=False):
            return "busy"
        paths = self.clips(parts)
        how = "pack" if paths else "system"
        threading.Thread(target=self._run, args=(parts, paths), daemon=True).start()
        return how

    def _run(self, parts: list[str], paths: list[Path] | None) -> None:
        try:
            if paths:
                self._play(paths)
            else:
                self._system(", ".join(parts))
        except Exception:  # noqa: BLE001  (a sound problem must never break a suggestion)
            pass
        finally:
            self._busy.release()

    def _play(self, paths: list[Path]) -> None:
        joined = _join(paths)
        if WINDOWS:
            import winsound

            if joined is not None:
                winsound.PlaySound(joined, winsound.SND_MEMORY)
            else:
                for p in paths:
                    winsound.PlaySound(str(p), winsound.SND_FILENAME)
            return
        player = shutil.which("paplay") or shutil.which("pw-play") or shutil.which("aplay")
        if player:
            for p in paths:
                subprocess.run([player, str(p)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _system(self, text: str) -> None:
        if WINDOWS:
            safe = text.replace("'", "''")
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"Add-Type -AssemblyName System.Speech; (New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{safe}')"],
                           check=False, creationflags=0x08000000)  # no console window
            return
        tool = shutil.which("spd-say") or shutil.which("espeak-ng") or shutil.which("espeak")
        if tool:
            subprocess.run([tool, "--wait", text] if tool.endswith("spd-say") else [tool, text], check=False)
