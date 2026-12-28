"""Optional game link: hero, gold and items straight from Dota, through Valve's Game State Integration.

Game State Integration (GSI) is a feature Valve built into Dota. A small config file in the game's
cfg/gamestate_integration folder tells Dota to send what the player can already see, as JSON, to a
program on this machine. Nothing here reads the game's memory or files, and nothing is sent to the game.

It is off unless turned on in the overlay's settings. Dota must be started with the launch option
-gamestateintegration, and restarted after the config file is added. The shop itself is not part of GSI,
so the shop is still read from the screen.

    python gsi.py --where     show where the config file would go
    python gsi.py --remove    delete the config file
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 47634
CFG_NAME = "gamestate_integration_mom_overlay.cfg"
FRESH_SECONDS = 20.0  # older than this, the game is taken to be closed or between matches
HERE = Path(__file__).resolve().parent


def _steam_roots() -> list[Path]:
    roots: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                roots.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
        except OSError:
            pass
        roots += [Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")]
    else:
        home = Path.home()
        roots += [home / ".steam/steam", home / ".local/share/Steam", home / ".steam/root",
                  home / ".var/app/com.valvesoftware.Steam/.local/share/Steam", home / "Library/Application Support/Steam"]
    return [r for r in dict.fromkeys(roots) if r.exists()]


def find_cfg_dir() -> Path | None:
    """Dota's cfg folder, looked up through Steam's list of game libraries."""
    libraries: list[Path] = []
    for root in _steam_roots():
        libraries.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.exists():
            for m in re.finditer(r'"path"\s+"([^"]+)"', vdf.read_text(encoding="utf-8", errors="ignore")):
                libraries.append(Path(m.group(1).replace("\\\\", "\\")))
    for lib in dict.fromkeys(libraries):
        cfg = lib / "steamapps" / "common" / "dota 2 beta" / "game" / "dota" / "cfg"
        if cfg.exists():
            return cfg
    return None


def install(token: str, port: int = PORT) -> Path:
    """Write the config file that tells Dota to send its state to this machine. Returns where it went."""
    cfg = find_cfg_dir()
    if cfg is None:
        raise FileNotFoundError("Dota 2 was not found in any Steam library")
    folder = cfg / "gamestate_integration"
    folder.mkdir(exist_ok=True)
    path = folder / CFG_NAME
    text = f'''"Midway of Madness shop overlay"
{{
    "uri"           "http://127.0.0.1:{port}/"
    "timeout"       "5.0"
    "buffer"        "0.5"
    "throttle"      "1.0"
    "heartbeat"     "10.0"
    "auth"
    {{
        "token"     "{token}"
    }}
    "data"
    {{
        "provider"  "1"
        "map"       "1"
        "player"    "1"
        "hero"      "1"
        "abilities" "1"
        "items"     "1"
    }}
}}
'''
    # Dota reads this file only when it starts, so leave it alone when nothing changed: its date then
    # shows whether it was there before the game was last started.
    if not path.exists() or path.read_text(encoding="utf-8", errors="ignore") != text:
        path.write_text(text, encoding="utf-8")
    return path


def remove() -> bool:
    cfg = find_cfg_dir()
    path = cfg / "gamestate_integration" / CFG_NAME if cfg else None
    if path is not None and path.exists():
        path.unlink()
        return True
    return False


@dataclass
class State:
    """What the last message from the game said."""

    at: float = 0.0  # when it arrived
    hero: str = ""  # e.g. npc_dota_hero_sniper
    gold: int | None = None
    items: list[str] = field(default_factory=list)  # internal names, inventory and backpack
    in_game: bool = False

    @property
    def fresh(self) -> bool:
        return self.in_game and time.time() - self.at < FRESH_SECONDS


def parse(payload: dict) -> State:
    """Pick the hero, gold and items out of a GSI message. Anything missing is left empty."""
    st = State(at=time.time())
    hero = payload.get("hero") or {}
    player = payload.get("player") or {}
    if isinstance(hero, dict) and isinstance(hero.get("name"), str):
        st.hero = hero["name"]
    if isinstance(player, dict) and isinstance(player.get("gold"), (int, float)):
        st.gold = int(player["gold"])
    items = payload.get("items") or {}
    if isinstance(items, dict):
        for slot, it in items.items():
            # carried items only: the stash, the teleport slot and the neutral slot are not part of a build
            if re.fullmatch(r"slot\d+", slot) and isinstance(it, dict):
                name = it.get("name")
                if isinstance(name, str) and name and name != "empty":
                    st.items.append(name)
    state = (payload.get("map") or {}).get("game_state", "") if isinstance(payload.get("map"), dict) else ""
    st.in_game = bool(st.hero) and "POST_GAME" not in state and "DISCONNECT" not in state
    return st


class Listener:
    """Receives the game's messages on 127.0.0.1 only and keeps the latest."""

    def __init__(self, token: str, port: int = PORT, keep: Path | None = None):
        self.token, self.port, self.keep = token, port, keep
        self.state = State()
        self.error = ""
        self.server: ThreadingHTTPServer | None = None

    def start(self) -> bool:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802  (the name http.server calls)
                try:
                    size = min(int(self.headers.get("Content-Length") or 0), 2_000_000)
                    payload = json.loads(self.rfile.read(size).decode("utf-8", errors="replace"))
                    if isinstance(payload, dict) and (payload.get("auth") or {}).get("token") == owner.token:
                        owner.state = parse(payload)
                        if owner.keep is not None:  # the last message, so the fields a mode sends can be looked at
                            payload.pop("auth", None)
                            owner.keep.parent.mkdir(exist_ok=True)
                            owner.keep.write_text(json.dumps(payload), encoding="utf-8")
                except (ValueError, OSError):
                    pass
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):  # stay quiet
                pass

        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        except OSError as exc:
            self.error = str(exc)
            return False
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return True

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


if __name__ == "__main__":
    if "--remove" in sys.argv:
        print("Removed." if remove() else "No config file was there.")
    else:
        where = find_cfg_dir()
        print(where / "gamestate_integration" / CFG_NAME if where else "Dota 2 was not found in any Steam library.")
