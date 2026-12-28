"""Midway of Madness shop suggestion overlay.

A small always-on-top window with one button. Pressing it (or F8) takes a screenshot,
reads the shop from the picture, and shows how to split 100 "buy points" between the
items on offer for your hero. It never reads from or writes to the game: it only looks
at the screen, like you do. Dota must run in borderless-window mode for it to show on top.

    python app.py
"""

from __future__ import annotations

import ctypes
import json
import random
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk

import cv2
import mss
import numpy as np

from icons import IconLib
from mom_data import MomData
from shop import Offer, Shop, read_hud, read_shop, read_souvenir_text, score
from damage_value import DamageModel
from speak import CHEERS, Speaker, sentence
from state_value import StateModel
import gsi
import planner

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / "settings.json"
HOTKEY_VK, HOTKEY_NAME = 0x77, "F8"
ITEMS_VK, ITEMS_NAME = 0x78, "F9"
SOUV_VK, SOUV_NAME = 0x79, "F10"
MIN_VK, MIN_NAME = 0x76, "F7"
BG, FG, MUTED, GOLD, GREEN, RED = "#14161c", "#e8e6df", "#8b8f9a", "#f2c14e", "#5fd38d", "#e0645c"
PANEL, LINE, ORANGE = "#1c1f27", "#2b2f3a", "#f08a4b"
WIDTH = 330  # the overlay's content width in pixels
UI = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
LIST_SHOWN = 4  # other offers shown before "show all"
PICKER_ROWS = 10  # items listed in the picker at once; typing narrows them
MARK_SECONDS = 20

WINDOWS = sys.platform == "win32"
TRIGGER_PORT = 47633  # `python app.py --trigger` pokes a running overlay here (bind it to a key on Linux)
user32 = ctypes.windll.user32 if WINDOWS else None
GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x80000, 0x20, 0x8000000, 0x80


def _hwnd(win: tk.Misc) -> int:
    return user32.GetParent(win.winfo_id()) or win.winfo_id()


def _add_exstyle(win: tk.Misc, bits: int) -> None:
    if not WINDOWS:
        return
    h = _hwnd(win)
    user32.SetWindowLongW(h, GWL_EXSTYLE, user32.GetWindowLongW(h, GWL_EXSTYLE) | bits)


class Pics:
    """Item pictures at the sizes the window needs, with a tick (owned) or a gold bar (in this shop)."""

    TILES = {"aug": ((70, 110, 60), "A"), "souv": ((40, 110, 150), "S"), "none": ((58, 47, 43), "?")}

    def __init__(self):
        self.cache: dict[tuple, tk.PhotoImage] = {}

    def get(self, key: str, w: int, dim: bool = False, tick: bool = False, bar: bool = False) -> tk.PhotoImage:
        k = (key, w, dim, tick, bar)
        if k not in self.cache:
            path = HERE / "icons" / f"{key}.png"
            img = cv2.imread(str(path)) if key.startswith("item_") and path.exists() else None
            if img is None:
                colour, letter = self.TILES.get(key, self.TILES["none"])
                img = np.full((64, 88, 3), colour, np.uint8)
                cv2.putText(img, letter, (30, 46), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (235, 235, 235), 3, cv2.LINE_AA)
            h = round(w * 64 / 88)
            img = cv2.resize(img, (w, h), interpolation=cv2.INTER_AREA)
            if dim:
                img = (img * 0.4).astype(np.uint8)
            if tick:
                r = max(5, h // 4)
                c = (w - r - 1, h - r - 1)
                cv2.circle(img, c, r, (20, 60, 30), -1, cv2.LINE_AA)
                pts = np.array([[c[0] - r // 2, c[1]], [c[0] - r // 8, c[1] + r // 2], [c[0] + r // 2, c[1] - r // 2]], np.int32)
                cv2.polylines(img, [pts], False, (141, 211, 95), max(1, r // 3), cv2.LINE_AA)
            if bar:
                img[h - max(3, h // 8):, :] = (78, 193, 242)
            self.cache[k] = tk.PhotoImage(data=cv2.imencode(".png", img)[1].tobytes())
        return self.cache[k]


class Tip:
    """A small note shown while the pointer rests on something."""

    def __init__(self, root: tk.Misc):
        self.root, self.win = root, None

    def attach(self, widget: tk.Misc, text: str) -> None:
        widget.bind("<Enter>", lambda e: self.show(widget, text), add="+")
        widget.bind("<Leave>", lambda e: self.hide(), add="+")

    def show(self, widget: tk.Misc, text: str) -> None:
        self.hide()
        self.win = w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        tk.Label(w, text=text, bg="#0d0f14", fg=FG, font=(UI, 8), justify="left", padx=6, pady=4, wraplength=260,
                 highlightbackground=LINE, highlightthickness=1).pack()
        w.update_idletasks()
        w.geometry(f"+{widget.winfo_rootx()}+{widget.winfo_rooty() + widget.winfo_height() + 4}")
        _add_exstyle(w, WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)

    def hide(self) -> None:
        if self.win is not None:
            self.win.destroy()
            self.win = None


def reasons(o: Offer) -> list[str]:
    """The offer's reasons in plain words, without the numbers that are shown as chips."""
    out = [o.plan.replace("in your plan: ", "")] if o.plan else []
    for part in (o.why or "").split("; "):
        if part and part != o.plan and not part.startswith("model ") and not re.search(r"damage [+-]\d+%$", part):
            out.append(part)
    return [p[0].upper() + p[1:] for p in out]


class Overlay:
    def __init__(self, image: str | None = None, demo: bool = False):
        self.image, self.demo = image, demo
        self.data = MomData()
        self.lib = IconLib()
        self.cfg = json.loads(SETTINGS.read_text(encoding="utf-8")) if SETTINGS.exists() else {}
        self.marks: list[tk.Toplevel] = []
        self.busy = False
        self.typed_gold: int | None = None
        self.clear_job: str | None = None

        self.root = root = tk.Tk()
        root.title("MoM Shop Suggestion")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.94)
        root.configure(bg=BG, highlightbackground=GOLD, highlightthickness=1)
        root.geometry(f"+{self.cfg.get('x', 8)}+{self.cfg.get('y', 8)}")

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TCombobox", fieldbackground="#22252e", background="#22252e", foreground=FG, arrowcolor=FG)
        style.map("TCombobox", fieldbackground=[("readonly", "#22252e")], foreground=[("readonly", FG)])
        root.option_add("*TCombobox*Listbox.background", "#22252e")
        root.option_add("*TCombobox*Listbox.foreground", FG)

        self.pics, self.tip = Pics(), Tip(root)
        self.inv_names = self.data.inventory_names()
        self.model = StateModel()  # scores from item records alone when the model is not there
        self.damage = DamageModel(self.model)  # damage percentages; absent when its files are not there
        self.speaker = Speaker()
        self.last_shop: Shop | None = None
        self.show_all = False
        self.picked: str | None = None  # the build-path item whose parts are shown

        self.closed: set[str] = set(self.cfg.get("closed", []))  # sections folded away, by key
        self.fold: dict[str, object] = {}  # key -> the function that redraws that section's heading and body

        def section(text: str, key: str) -> tuple[tk.Frame, tk.Frame]:
            """A thin rule and a heading that folds the section. Returns the heading row and the body to fill."""
            tk.Frame(root, bg=LINE, height=1).pack(fill="x", padx=8, pady=(6, 3))
            head = tk.Frame(root, bg=BG)
            head.pack(fill="x", padx=8)
            body = tk.Frame(root, bg=BG)

            def draw():
                title.config(text=f"{text} " + ("▸" if key in self.closed else "▾"))
                if key in self.closed:
                    body.pack_forget()
                else:
                    body.pack(fill="x", padx=8, after=head)

            def toggle():
                self.closed.symmetric_difference_update({key})
                draw()
                self._save()

            title = tk.Button(head, text=text, command=toggle, bg=BG, fg=GOLD, bd=0, activebackground=BG, activeforeground=FG,
                              font=(UI, 8, "bold"), cursor="hand2", padx=0)
            title.pack(side="left")
            self.fold[key] = draw
            draw()
            return head, body

        def flat(parent, text, command, fg=FG, bg=LINE, size=9, bold=True, **kw) -> tk.Button:
            return tk.Button(parent, text=text, command=command, bg=bg, fg=fg, activebackground="#3a3f4d", activeforeground=FG,
                             bd=0, font=(UI, size, "bold") if bold else (UI, size), cursor="hand2", **kw)

        # ---- title bar ----
        bar = tk.Frame(root, bg=BG)
        bar.pack(fill="x", padx=8, pady=(6, 2))
        title = tk.Label(bar, text="MIDWAY SHOP", bg=BG, fg=GOLD, font=(UI, 9, "bold"))
        title.pack(side="left")
        self.small = False
        self.min_btn = tk.Button(bar, text="–", command=self.toggle_small, bg=BG, fg=FG, bd=0, activebackground=BG,
                                 activeforeground=GOLD, font=(UI, 10, "bold"), padx=6)
        self.min_btn.pack(side="left", padx=(6, 0))
        self.tip.attach(self.min_btn, f"Shrink to the title bar during a fight ({MIN_NAME})" if WINDOWS else "Shrink to the title bar")
        self.bar = bar
        tk.Button(bar, text="✕", command=self.quit, bg=BG, fg=MUTED, bd=0, activebackground=BG,
                  activeforeground=RED, font=(UI, 9)).pack(side="right")
        gear = tk.Button(bar, text="⚙", command=self._toggle_settings, bg=BG, fg=MUTED, bd=0, activebackground=BG,
                         activeforeground=GOLD, font=(UI, 10))
        gear.pack(side="right", padx=(0, 4))
        self.tip.attach(gear, "Settings: type your gold, labels over the shop, read-out")
        for w in (bar, title):
            w.bind("<Button-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", lambda e: self._save())

        # ---- who you are ----
        row = tk.Frame(root, bg=BG)
        row.pack(fill="x", padx=8, pady=2)
        self.hero_names = [n for _, n in self.data.heroes]
        self.hero_var = tk.StringVar(value=self.cfg.get("hero", self.hero_names[0]))
        self.diff_labels = [lab for _, lab in self.data.diffs]
        self.diff_var = tk.StringVar(value=self.cfg.get("diff", self.diff_labels[0]))
        hero_box = ttk.Combobox(row, textvariable=self.hero_var, values=self.hero_names, state="readonly", width=20)
        hero_box.pack(side="left")
        diff_box = ttk.Combobox(row, textvariable=self.diff_var, values=self.diff_labels, state="readonly", width=9)
        diff_box.pack(side="right")
        self.tip.attach(hero_box, "Your hero. Set from the screen each time something is read.")
        self.tip.attach(diff_box, "The difficulty you are playing. Set this yourself.")
        for b in (hero_box, diff_box):
            b.bind("<<ComboboxSelected>>", lambda e: (self._save(), self._fill_build()))

        # ---- the three reads ----
        key = (lambda name: f"   {name}") if WINDOWS else (lambda name: "")
        self.button = tk.Button(root, text="SHOP SUGGESTION" + key(HOTKEY_NAME), command=self.suggest, bg=GOLD, fg="#1b1500",
                                activebackground="#ffd873", bd=0, font=(UI, 11, "bold"), padx=10, pady=6, cursor="hand2")
        self.button.pack(fill="x", padx=8, pady=(6, 3))
        reads = tk.Frame(root, bg=BG)
        reads.pack(fill="x", padx=8, pady=(0, 2))
        reads.columnconfigure(0, weight=1, uniform="r")
        reads.columnconfigure(1, weight=1, uniform="r")
        self.items_button = flat(reads, "Read my items" + key(ITEMS_NAME), self.read_items, pady=4)
        self.items_button.grid(row=0, column=0, sticky="ew", padx=(0, 2))
        self.souv_button = flat(reads, "Read souvenir" + key(SOUV_NAME), self.read_souvenir, pady=4)
        self.souv_button.grid(row=0, column=1, sticky="ew", padx=(2, 0))
        self.tip.attach(self.button, "With the shop open: reads it and says what to buy.")
        self.tip.attach(self.items_button, "Reads the items on your HUD, and your augments if an item's augment panel is open.")
        self.tip.attach(self.souv_button, "Hover a souvenir so its tooltip shows, then press: adds that souvenir.")

        # ---- settings (hidden until the gear is pressed) ----
        self.settings_open = False
        self.settings = tk.Frame(root, bg=PANEL)
        row2 = tk.Frame(self.settings, bg=PANEL)
        row2.pack(fill="x", padx=6, pady=(4, 0))
        tk.Label(row2, text="Gold", bg=PANEL, fg=FG, font=(UI, 8)).pack(side="left")
        self.gold_var = tk.StringVar()
        gold_entry = tk.Entry(row2, textvariable=self.gold_var, width=7, bg="#22252e", fg=FG, insertbackground=FG, bd=0,
                              font=("Consolas", 10))
        gold_entry.pack(side="left", padx=(4, 6), ipady=2)
        gold_entry.bind("<Button-1>", lambda e: gold_entry.focus_force(), add="+")
        tk.Label(row2, text="leave blank to read it from the screen", bg=PANEL, fg=MUTED, font=(UI, 8)).pack(side="left")
        self.labels_var = tk.BooleanVar(value=bool(self.cfg.get("labels", True)))
        self.speak_var = tk.BooleanVar(value=bool(self.cfg.get("speak", False)))
        self.cheer_var = tk.BooleanVar(value=bool(self.cfg.get("cheer", False)))
        self.root.after(self._cheer_wait(), self._cheer)
        # The game link (Valve's Game State Integration): off unless ticked. See gsi.py.
        self.link_var = tk.BooleanVar(value=bool(self.cfg.get("link", False)))
        self.link: gsi.Listener | None = None
        self.link_seen: tuple = ()
        self.gold_source = ""
        tk.Checkbutton(self.settings, text="Game link: hero, gold and items from Dota itself", variable=self.link_var, bg=PANEL, fg=FG,
                       selectcolor="#22252e", activebackground=PANEL, activeforeground=FG, bd=0, highlightthickness=0,
                       font=(UI, 8), anchor="w", command=self._toggle_link).pack(fill="x", padx=4)
        self.link_dot = tk.Label(bar, text="", bg=BG, fg=MUTED, font=(UI, 8))
        self.link_dot.pack(side="left", padx=(8, 0))
        self.tip.attach(self.link_dot, "The game link. Green: Dota is sending your hero, gold and items. Grey: nothing received lately.")
        if self.link_var.get():
            self.root.after(200, lambda: self._start_link(announce=False))
        for text, var in (("Show what was read, over the shop", self.labels_var), ("Read the top pick out loud", self.speak_var),
                          ("Say something encouraging now and then", self.cheer_var)):
            tk.Checkbutton(self.settings, text=text, variable=var, bg=PANEL, fg=FG, selectcolor="#22252e", activebackground=PANEL,
                           activeforeground=FG, bd=0, highlightthickness=0, font=(UI, 8), anchor="w",
                           command=self._save).pack(fill="x", padx=4)

        # ---- the answer ----
        self.status = tk.Label(root, text="Open the shop, then press Shop suggestion.", bg=BG, fg=MUTED,
                               font=(UI, 8), wraplength=WIDTH, justify="left", anchor="w")
        self.status.pack(fill="x", padx=8, pady=(2, 0))
        self.result = tk.Frame(root, bg=BG)
        self.result.pack(fill="x", padx=8, pady=(2, 0))
        tk.Frame(self.result, bg=BG, width=WIDTH, height=1).pack()  # keeps the window one width

        # ---- build path ----
        head, build_box = section("YOUR BUILD", "build")
        self.goal_var = tk.StringVar(value="+ build around…")
        self.goal_box = ttk.Combobox(head, textvariable=self.goal_var, values=[], width=22, state="readonly")
        self.goal_box.pack(side="right")
        self.goal_box.bind("<<ComboboxSelected>>", lambda e: self._add_goal())
        self.tip.attach(self.goal_box, "Pick an ability or souvenir. The build and the shop suggestions then favour what goes with it.")
        saved = self.cfg.get("goals") or {}
        self.goals: list[tuple[str, str]] = [tuple(g) for g in saved.get("list", [])] if saved.get("hero") == self.hero_var.get() else []
        self.goal_choices: dict[str, tuple[str, str]] = {}
        # Items you picked for the build yourself (internal names); the model fills the other places.
        self.wanted: list[str] = [k for k in saved.get("items", []) if k in self.data.items] if saved.get("hero") == self.hero_var.get() else []
        self.picker_open = False
        self.picker_var = tk.StringVar()
        self.picker_var.trace_add("write", lambda *a: self.root.after(0, self._draw_picker))
        self.pick_btn = flat(head, "pick items ▸", self._toggle_picker, fg=FG, bg=LINE, size=8, bold=False, padx=5)
        self.pick_btn.pack(side="right", padx=(0, 4))
        self.tip.attach(self.pick_btn, "Choose the items you want in your build. Each shows how much win chance it adds for you.")
        self.plan = None
        self.plan_key = None
        self.picker = tk.Frame(build_box, bg=PANEL)
        self.path = tk.Frame(build_box, bg=BG)
        self.path.pack(fill="x", pady=(2, 0))

        # ---- what you hold ----
        self.owned: list[str] = [n for n in self.cfg.get("owned", []) if n in self.inv_names]
        # Read from the screen by the "Read my items" button; kept until it is pressed again or "New run".
        self.auto: list[str] = [n for n in self.cfg.get("seen", []) if n in self.inv_names]
        if not self.cfg.get("souv_text"):  # souvenirs saved by the old picture matching may be wrong: drop them once
            self.auto = [n for n in self.auto if self.inv_names[n][0] != "souv"]
            self.cfg["souv_text"] = True
        # Augments on your items, read whenever the item augment panel is open: internal name -> label
        self.augs: dict[str, str] = dict(self.cfg.get("augs", {}))
        head, hold_box = section("YOU HOLD", "hold")
        self.inv_open = False
        self.inv_btn = flat(head, "edit ▸", self._toggle_inv, fg=MUTED, bg=BG, size=8, bold=False)
        self.inv_btn.pack(side="right")
        new_run = flat(head, "new run", self._clear_owned, fg=MUTED, bg=BG, size=8, bold=False)
        new_run.pack(side="right", padx=(0, 6))
        self.tip.attach(new_run, "Forget the items, souvenirs and augments noted for the last run.")
        self.hold = tk.Frame(hold_box, bg=BG)
        self.hold.pack(fill="x", pady=(2, 0))
        self.inv = tk.Frame(hold_box, bg=BG)
        add = tk.Frame(self.inv, bg=BG)
        add.pack(fill="x")
        self.inv_var = tk.StringVar()
        self.inv_box = ttk.Combobox(add, textvariable=self.inv_var, values=list(self.inv_names), width=28)
        self.inv_box.pack(side="left")
        self.inv_box.bind("<KeyRelease>", self._filter_inv)
        self.inv_box.bind("<Return>", lambda e: self._add_owned())
        self.inv_box.bind("<<ComboboxSelected>>", lambda e: self._add_owned())
        self.inv_box.bind("<Button-1>", lambda e: self.inv_box.focus_force(), add="+")
        flat(add, "Add", self._add_owned, padx=6, size=8).pack(side="left", padx=4)
        self.chips = tk.Frame(self.inv, bg=BG)
        self.chips.pack(fill="x", pady=(3, 0))

        # ---- records for this hero ----
        tk.Frame(root, bg=LINE, height=1).pack(fill="x", padx=8, pady=(6, 2))
        self.build_open = False
        self.build_btn = flat(root, "Best souvenirs and augments on record ▸", self._toggle_build, fg=MUTED, bg=BG, size=8,
                              bold=False, anchor="w")
        self.build_btn.pack(fill="x", padx=8, pady=(0, 6))
        self.build = tk.Frame(root, bg=BG)

        self.hero_var.trace_add("write", lambda *a: self.root.after(0, self._hero_changed))
        self.diff_var.trace_add("write", lambda *a: self.root.after(0, self._draw_path))
        self._draw_owned()
        self._draw_path()

        root.update_idletasks()
        _add_exstyle(root, WS_EX_TOOLWINDOW)
        threading.Thread(target=self._trigger_loop, daemon=True).start()
        if WINDOWS:
            threading.Thread(target=self._hotkey_loop, daemon=True).start()
        if demo:
            root.after(1200, self.read_items if "--demo-items" in sys.argv else
                       self.read_souvenir if "--demo-souvenir" in sys.argv else self.suggest)

    # ---- window plumbing -------------------------------------------------
    def _drag_start(self, e):
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag_move(self, e):
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    @staticmethod
    def _cheer_wait() -> int:
        """Milliseconds until the next encouraging line: 3 to 7 minutes."""
        return random.randint(180, 420) * 1000

    def _cheer(self) -> None:
        if self.cheer_var.get() and not self.demo:
            self.speaker.say([random.choice(CHEERS)])
        self.root.after(self._cheer_wait(), self._cheer)

    def _save(self):
        self.cfg.update(x=self.root.winfo_x(), y=self.root.winfo_y(), hero=self.hero_var.get(), diff=self.diff_var.get(),
                        owned=list(getattr(self, "owned", self.cfg.get("owned", []))),
                        augs=dict(getattr(self, "augs", self.cfg.get("augs", {}))),
                        seen=list(getattr(self, "auto", self.cfg.get("seen", []))), souv_text=True, link=bool(self.link_var.get()) if hasattr(self, "link_var") else self.cfg.get("link", False),
                        closed=sorted(getattr(self, "closed", self.cfg.get("closed", []))),
                        goals={"hero": self.hero_var.get(), "list": [list(g) for g in getattr(self, "goals", [])],
                               "items": list(getattr(self, "wanted", []))}
                        if hasattr(self, "goals") else self.cfg.get("goals", {}),
                        labels=bool(self.labels_var.get()) if hasattr(self, "labels_var") else self.cfg.get("labels", True),
                        speak=bool(self.speak_var.get()) if hasattr(self, "speak_var") else self.cfg.get("speak", False),
                        cheer=bool(self.cheer_var.get()) if hasattr(self, "cheer_var") else self.cfg.get("cheer", False))
        SETTINGS.write_text(json.dumps(self.cfg), encoding="utf-8")

    def _trigger_loop(self):
        """Listen for `python app.py --trigger`, so any key-binding tool can press the button."""
        try:
            srv = socket.socket()
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", TRIGGER_PORT))
            srv.listen(2)
        except OSError:
            return
        while True:
            conn, _ = srv.accept()
            try:
                conn.settimeout(0.5)
                what = conn.recv(8)
            except OSError:
                what = b""
            conn.close()
            self.root.after(0, self.read_items if what.startswith(b"items") else
                            self.read_souvenir if what.startswith(b"souv") else
                            self.toggle_small if what.startswith(b"min") else self.suggest)

    def _hotkey_loop(self):
        from ctypes import wintypes

        ok = bool(user32.RegisterHotKey(None, 1, 0x4000, HOTKEY_VK))  # MOD_NOREPEAT
        ok = bool(user32.RegisterHotKey(None, 2, 0x4000, ITEMS_VK)) or ok
        ok = bool(user32.RegisterHotKey(None, 3, 0x4000, SOUV_VK)) or ok
        ok = bool(user32.RegisterHotKey(None, 4, 0x4000, MIN_VK)) or ok
        if not ok:
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                self.root.after(0, {2: self.read_items, 3: self.read_souvenir, 4: self.toggle_small}.get(msg.wParam, self.suggest))

    def quit(self):
        self._save()
        self.root.destroy()

    # ---- the button ------------------------------------------------------
    def read_items(self):
        """The second button: only note what you have (HUD items and souvenirs, open augment panel)."""
        self.suggest(mode="items")

    def toggle_small(self):
        """Shrink the overlay to its title, out of the way during a fight; again to bring it back."""
        self.small = not self.small
        if self.small:
            self.clear_marks()
            self.root.update_idletasks()
            w = self.min_btn.winfo_x() + self.min_btn.winfo_width() + 16
            self.root.geometry(f"{w}x{self.bar.winfo_y() + self.bar.winfo_height() + 4}")
            self.min_btn.config(text="+")
        else:
            self.root.geometry("")  # back to fitting its contents
            self.min_btn.config(text="–")

    def read_souvenir(self):
        """The third button: add the souvenir whose tooltip is open (hover it, then press)."""
        self.suggest(mode="souvenir")

    def suggest(self, mode: str = "shop"):
        if self.busy:
            return
        self.busy = True
        self.mode = mode
        if self.small:
            self.toggle_small()  # a result is coming: show it
        self.clear_marks()
        self.status.config(text={"items": "Reading your items…", "souvenir": "Reading the souvenir…"}.get(mode, "Reading the shop…"),
                           fg=MUTED)
        self.root.withdraw()  # keep the overlay itself out of the screenshot
        self.root.after(120, self._capture)

    def _capture(self):
        try:
            if self.image:
                frame, origin = cv2.imread(self.image), (0, 0)
            else:
                frame, origin = grab_screen(self.root.winfo_pointerxy(), self.cfg.get("screenshot_cmd"))
        except Exception as exc:  # noqa: BLE001
            frame, origin = None, (0, 0)
            self.status.config(text=f"Screenshot failed: {exc}", fg=RED)
        self.root.deiconify()
        if frame is None:
            self.busy = False
            return
        threading.Thread(target=self._work, args=(frame, origin), daemon=True).start()

    def _keep_capture(self, frame) -> None:
        """Save what was just looked at to captures/ (newest 30 kept), so a misread can be examined later."""
        try:
            import time

            folder = Path(__file__).resolve().parent / "captures"
            folder.mkdir(exist_ok=True)
            cv2.imwrite(str(folder / (time.strftime("%Y%m%d-%H%M%S") + ".png")), frame)
            for old in sorted(folder.glob("*.png"))[:-30]:
                old.unlink()
        except Exception:  # noqa: BLE001  (never let saving a picture break a suggestion)
            pass

    def _work(self, frame, origin):
        if not self.demo:
            self._keep_capture(frame)
        try:
            if self.mode == "souvenir":
                self._note_souvenir(read_souvenir_text(frame, self.data))
                return
            if self.mode == "items":
                self._note_items(read_hud(frame, self.data, self.lib))
                return
            shop = read_shop(frame, self.data, self.lib)
            game = self.link.state if self.link is not None and self.link.state.fresh else None
            if game is not None and any(k == game.hero for k, _ in self.data.heroes):
                self.hero_var.set(next(n for k, n in self.data.heroes if k == game.hero))  # the game's own word
            elif shop.inv.hero:  # the hero name printed on the HUD
                self.hero_var.set(next(n for k, n in self.data.heroes if k == shop.inv.hero))
            hero = next(k for k, n in self.data.heroes if n == self.hero_var.get())
            diff = next(k for k, lab in self.data.diffs if lab == self.diff_var.get())
            typed = "".join(ch for ch in self.gold_var.get() if ch.isdigit())
            # gold: what you typed, else what the game link says, else what was read off the screen
            self.typed_gold = int(typed) if typed else (game.gold if game is not None else None)
            self.gold_source = "typed" if typed else ("from the game" if self.typed_gold is not None else "")
            items, souvs = self._owned_sets()
            ranked = score(shop, self.data, hero, diff, gold=self.typed_gold, owned_items=items, owned_souvs=souvs,
                           owned_augs=self.augs, use_hud=False, model=self.model, plan=self.current_plan(), damage=self.damage)
            self.root.after(0, self._show, shop, ranked, origin)
        except Exception as exc:  # noqa: BLE001
            msg = f"Could not read the shop: {exc}"
            if self.demo:
                import traceback
                traceback.print_exc()
            self.root.after(0, lambda: self.status.config(text=msg, fg=RED))
        finally:
            self.busy = False

    def _note_souvenir(self, sidxs: list[int]):
        """F10: add the souvenir named in the open tooltip. Touches nothing but the souvenir list."""
        names = [self.data.S[s] for s in sidxs]
        new = [n for n in names if n not in self.auto and n not in self.owned]
        self.auto += new
        if not names:
            text, ok = "No souvenir tooltip found. Hover a souvenir, then press.", False
        elif new:
            text, ok = "Souvenir added: " + ", ".join(new), True
        else:
            text, ok = "Already noted: " + ", ".join(names), True
        if self.demo:
            print(f"demo souvenir: {text} | {self.auto}", flush=True)

        def done():
            self.status.config(text=text, fg=GREEN if ok else RED)
            self._draw_owned()
            self._fill_build()
            self._save()
            if self.demo:
                self.root.after(900, self._demo_snapshot)

        self.root.after(0, done)

    def _note_items(self, hud: Shop, only_tooltip: bool = False):
        """Store what the screen shows you have. Runs on the worker thread; the window is updated after."""
        if hud.inv.hero:
            self.hero_var.set(next(n for k, n in self.data.heroes if k == hud.inv.hero))
        hero = next(k for k, n in self.data.heroes if n == self.hero_var.get())
        parts = []
        is_souv = lambda n: self.inv_names.get(n, ("item",))[0] == "souv"  # noqa: E731
        # Souvenirs are never lost during a run, and their HUD picture is hidden while on cooldown,
        # so ones noted before are kept; items are replaced by what the HUD shows now.
        souvs = [n for n in self.auto if is_souv(n)]
        tips = [self.data.S[s] for s in hud.tip_souvs]
        if only_tooltip:
            if tips:
                parts.append("souvenir: " + ", ".join(tips))
            self.auto = [n for n in self.auto if not is_souv(n)] + list(dict.fromkeys(souvs + tips))
        elif hud.inv.seen:
            # Souvenirs are only ever taken from tooltip text; the HUD pictures are too easy to mistake.
            souvs = list(dict.fromkeys(souvs + tips))
            self.auto = [self.data.item_name(k) for k in hud.inv.items] + souvs
            parts += [f"{len(hud.inv.items)} item" + ("" if len(hud.inv.items) == 1 else "s"),
                      f"{len(souvs)} souvenir" + ("" if len(souvs) == 1 else "s")]
        new = []
        if only_tooltip:
            hud.owned_augs = []
        for title, stats in hud.owned_augs:  # augments add up across presses, one item panel at a time
            sidx, name, _ = self.data.match_scroll(hero, title, stats)
            internal = self.data.internal.get(name) if sidx is not None else None
            if internal:
                new.append(self.data.pretty(name, hero))
                self.augs[internal] = self.data.pretty(name, hero)
        if hud.owned_augs:
            parts.append("augments: " + (", ".join(new) if new else "none matched the data"))
        text = ("Read " + ", ".join(parts)) if parts else (
            "No souvenir tooltip found. Hover a souvenir, then press." if only_tooltip else "No HUD or augment panel found on screen.")
        if self.demo:
            print(f"demo items: {text} | {self.auto} | {list(self.augs.values())}", flush=True)

        def done():
            self.status.config(text=text, fg=GREEN if parts else RED)
            self._draw_owned()
            self._fill_build()
            self._save()
            if self.demo:
                self.root.after(900, self._demo_snapshot)

        self.root.after(0, done)

    # ---- the game link ---------------------------------------------------
    def _start_link(self, announce: bool = True) -> bool:
        import secrets

        token = self.cfg.get("link_token") or secrets.token_hex(16)
        self.cfg["link_token"] = token
        try:
            where = gsi.install(token)
        except OSError as exc:
            self.status.config(text=f"Game link not set up: {exc}.", fg=RED)
            return False
        self.link = gsi.Listener(token, keep=HERE / "captures" / "gsi_last.json")
        if not self.link.start():
            self.status.config(text=f"Game link could not listen: {self.link.error}", fg=RED)
            self.link = None
            return False
        if announce:
            self.status.config(text="Game link is on. Add -gamestateintegration to Dota's launch options in Steam, then restart "
                                    f"Dota. Config file: {where}", fg=GREEN)
        self.root.after(1000, self._link_tick)
        return True

    def _toggle_link(self):
        if self.link_var.get():
            if not self._start_link():
                self.link_var.set(False)
        else:
            if self.link is not None:
                self.link.stop()
                self.link = None
            removed = gsi.remove()
            self.link_dot.config(text="")
            self.status.config(text="Game link is off." + (" Its config file was removed from Dota." if removed else ""), fg=MUTED)
        self._save()

    def _link_tick(self):
        """Once a second: take the hero and items the game last sent, if they changed."""
        if self.link is None:
            return
        st = self.link.state
        self.link_dot.config(text="● game", fg=GREEN if st.fresh else MUTED)
        seen = (st.hero, tuple(st.items)) if st.fresh else ()
        if seen and seen != self.link_seen:
            self.link_seen = seen
            name = next((n for k, n in self.data.heroes if k == st.hero), None)
            if name and name != self.hero_var.get():
                self.hero_var.set(name)
            is_souv = lambda n: self.inv_names.get(n, ("item",))[0] == "souv"  # noqa: E731
            souv_of = {internal: display for display, internal in self.data.internal.items() if is_souv(display)}
            items = [self.data.item_name(k) for k in st.items if k in self.data.items]
            souvs = [n for n in self.auto if is_souv(n)] + [souv_of[k] for k in st.items if k in souv_of]
            new = [n for n in dict.fromkeys(items + souvs) if n in self.inv_names]
            if new != self.auto:
                self.auto = new
                self._draw_owned()
                self._fill_build()
                self._save()
        self.root.after(1000, self._link_tick)

    def _toggle_settings(self):
        self.settings_open = not self.settings_open
        if self.settings_open:
            self.settings.pack(fill="x", padx=8, pady=(2, 2), before=self.status)
        else:
            self.settings.pack_forget()

    def _show(self, shop: Shop, ranked: list[Offer], origin):
        self.last_shop, self.last_ranked, self.show_all = shop, ranked, False
        if self.demo:
            print(f"demo: {len(ranked)} items, gold={shop.gold}, stage={shop.stage}, notes={shop.notes}", flush=True)
            self.root.after(900, self._demo_snapshot)
        self._draw_result()
        self._draw_path()
        if not ranked:
            return
        top = ranked[0]
        if self.speak_var.get() and not self.demo:
            self.speaker.say(sentence(top.name if top.share > 0 else None, not shop.is_shop, shop.advice))
        self._mark(ranked, top, origin)

    def _offer_pic(self, o: Offer, w: int, dim: bool = False) -> tk.PhotoImage:
        key = o.key if (o.key or "").startswith("item_") else ("aug" if o.kind == "aug" or "augment" in o.name.lower() else "souv")
        return self.pics.get(key, w, dim=dim)

    def _chips_row(self, parent: tk.Misc, o: Offer, choice: bool, bg: str) -> None:
        chips = []
        if o.model:
            chips.append((f"{o.model:+.1f} win chance", GREEN if o.model > 0 else RED))
        elif choice or o.record:
            v = o.wpa if choice else o.record
            chips.append((f"{v:+.1f} on record", GREEN if v > 0 else RED))
        if abs(o.dmg) >= 1.0:
            chips.append((f"{o.dmg:+.0f}% {self.damage_word}", ORANGE))
        if o.plan:
            chips.append(("IN YOUR PLAN", GOLD))
        for start in range(0, len(chips), 2):  # two to a row, so the card never widens the window
            row = tk.Frame(parent, bg=bg)
            row.pack(anchor="w", pady=(2, 0))
            for text, colour in chips[start:start + 2]:
                tk.Label(row, text=text, bg="#0f1116", fg=colour, font=(UI, 8, "bold"), padx=4, pady=1).pack(side="left", padx=(0, 4))

    def _extra_lines(self, o: Offer, choice: bool) -> list[tuple[str, str]]:
        """Lines about what comes with the offer: its augment, a curse."""
        out = []
        rare = f" ({o.aug_rarity.lower()}, level {o.aug_level})" if o.aug_rarity else (f" (level {o.aug_level})" if o.aug_level > 1 else "")
        if o.kind != "aug" and o.aug_name:
            out.append((f"with {o.aug_name}{rare}", FG))
        elif o.kind == "aug" and rare:
            out.append((rare.strip(" ()").capitalize(), FG))
        if o.curse:
            out.append((f"{'costs' if choice else 'cursed'}: {o.curse}", RED))
        return out

    def _draw_result(self):
        shop, ranked = self.last_shop, getattr(self, "last_ranked", [])
        for w in self.result.winfo_children()[1:]:  # the first child only holds the width
            w.destroy()
        if shop is None:
            return
        if not ranked:
            self.status.config(text=(shop.notes or ["No shop items found on screen."])[0], fg=RED)
            return
        choice = not shop.is_shop
        plan = self.plan
        self.damage_word = plan.damage_of if plan is not None and plan.goals and plan.damage_of else "damage"
        # one line of facts about the read
        if choice:
            self.status.config(text=f"{self.hero_var.get()}  ·  choice screen  ·  {len(ranked)} options", fg=MUTED)
        else:
            gold = (f"{self.typed_gold:,} gold ({self.gold_source or 'typed'})" if self.typed_gold is not None else
                    f"{shop.gold:,} gold" if shop.gold is not None else "gold not read: type it under ⚙")
            stage = f"{shop.stage or '?'}" + (f"-{shop.sub}" if shop.sub else "")
            how = (f"  ·  win chance {shop.win_chance * 100:.0f}% (model)" if shop.win_chance is not None
                   else "" if self.model.ok else "  ·  item records only")
            self.status.config(text=f"{self.hero_var.get()}  ·  stage {stage}  ·  {gold}{how}",
                               fg=MUTED if (self.typed_gold is not None or shop.gold is not None) else RED)
        top = ranked[0]
        good = top.share > 0
        # ---- the answer, as cards ----
        # With a plan there are two questions: what moves your build forward, and what is simply best here.
        can = [o for o in ranked if o.affordable and o.share > 0]
        pure = lambda o: o.value if o.pure is None else o.pure  # noqa: E731
        for_build = max((o for o in can if o.plan), key=lambda o: o.value, default=None)
        best_win = max(can, key=pure, default=None)
        carded: list[Offer] = []
        cards_open = self._sub("SUGGESTION", "cards", pady=(1, 0))
        if good and not choice and for_build is not None:
            carded = [for_build] if for_build is best_win else [for_build, best_win]
        elif good:
            carded = [top]
        if not cards_open:  # folded: just the names
            names = "  ·  ".join(o.name for o in carded) or ("None look good" if choice else "Save your gold")
            tk.Label(self.result, text=names, bg=BG, fg=FG if good else RED, font=(UI, 9, "bold"), wraplength=WIDTH,
                     justify="left").pack(anchor="w")
        elif not good:
            card = tk.Frame(self.result, bg=PANEL, highlightbackground=RED, highlightthickness=2)
            card.pack(fill="x", pady=(2, 2))
            tk.Label(card, text="NONE LOOK GOOD" if choice else "SAVE YOUR GOLD", bg=PANEL, fg=RED, font=(UI, 14, "bold")).pack(
                anchor="w", padx=8, pady=(6, 0))
            tk.Label(card, text="No option here has a positive record." if choice else "Nothing in this shop beats keeping the gold.",
                     bg=PANEL, fg=MUTED, font=(UI, 9)).pack(anchor="w", padx=8, pady=(0, 6))
        elif for_build is None or choice:
            self._card(top, "TAKE THIS" if choice else "BUY NOW", GREEN, choice)
            carded = [top]
        elif for_build is best_win:
            self._card(for_build, "FOR YOUR BUILD  ·  ALSO THE BEST WIN CHANCE HERE", GOLD, choice)
            carded = [for_build]
        else:
            self._card(for_build, "FOR YOUR BUILD", GOLD, choice)
            self._card(best_win, "BEST WIN CHANCE HERE", GREEN, choice, small=True)
            carded = [for_build, best_win]
        if shop.advice:
            tk.Label(self.result, text="SAVE UP   " + shop.advice, bg="#3a2f10", fg=GOLD, font=(UI, 9, "bold"), wraplength=WIDTH - 14,
                     justify="left", padx=6, pady=4, anchor="w").pack(fill="x", pady=(0, 2))
        # ---- everything else, best first ----
        rest = [o for o in ranked if not any(o is c for c in carded)]
        worth = [o for o in rest if o.share > 0]
        shown = rest if self.show_all else worth[:LIST_SHOWN]
        if rest and not self._sub(f"ALSO GOOD ({len(worth)})" if good else "WHAT IS HERE", "also"):
            rest = shown = []
        for o in shown:
            dim = o.share <= 0 or not o.affordable
            row = tk.Frame(self.result, bg=BG)
            row.pack(fill="x", pady=1)
            compact = self.show_all  # the full list keeps to one line each so it fits on the screen
            pic = tk.Label(row, image=self._offer_pic(o, 30 if compact else 40, dim=dim), bg=BG, bd=0)
            pic.pack(side="left", anchor="n", pady=1 if compact else 2)
            score_box = tk.Frame(row, bg=BG)
            score_box.pack(side="right", anchor="n", padx=(4, 0))
            colour = MUTED if dim else FG
            tk.Label(score_box, text=f"{o.share:.0f}", bg=BG, fg=colour, font=("Consolas", 11, "bold"), width=3, anchor="e").pack(anchor="e")
            if not compact:
                meter = tk.Canvas(score_box, width=34, height=4, bg=LINE, highlightthickness=0)
                meter.create_rectangle(0, 0, 34 * min(100.0, o.share) / 100, 4, fill=GREEN if not dim else MUTED, width=0)
                meter.pack(anchor="e")
            text = tk.Frame(row, bg=BG)
            text.pack(side="left", fill="x", expand=True, padx=(6, 0))
            price = f"{o.wpa:+.1f}" if choice else f"{o.price:,}"
            line = tk.Frame(text, bg=BG)
            line.pack(fill="x")
            tk.Label(line, text=o.name, bg=BG, fg=colour, font=(UI, 9, "bold"), anchor="w", wraplength=WIDTH - 150,
                     justify="left").pack(side="left")
            tk.Label(line, text=price, bg=BG, fg=GOLD if not dim else MUTED, font=(UI, 9)).pack(side="left", padx=(6, 0))
            # one line under the name: the single most useful thing to know about this offer
            notes = [("can't afford", RED)] if not o.affordable else []
            if o.plan:
                notes.append(("in your plan: " + o.plan.replace("in your plan: ", ""), GOLD))
            notes += self._extra_lines(o, choice)
            why = [w for w in reasons(o) if not o.plan or w.lower() != o.plan.replace("in your plan: ", "").lower()]
            if abs(o.dmg) >= 1.0:
                notes.append((f"{o.dmg:+.0f}% {self.damage_word}", ORANGE))
            if why:
                notes.append((why[0], MUTED))
            for note, c in ([] if compact else notes[:1]):
                tk.Label(text, text=note, bg=BG, fg=c if not dim or c == RED else MUTED, font=(UI, 8), anchor="w", wraplength=WIDTH - 100,
                         justify="left").pack(anchor="w")
            self.tip.attach(pic, "\n".join([o.name] + [n for n, _ in self._extra_lines(o, choice)] + reasons(o)))
        hidden = len(rest) - len(shown)
        if hidden > 0 or self.show_all:
            text = "Show fewer ▴" if self.show_all else f"Show all {len(ranked)} ▾"
            tk.Button(self.result, text=text, command=self._toggle_all, bg=BG, fg=MUTED, bd=0, activebackground=BG,
                      activeforeground=FG, font=(UI, 8), cursor="hand2").pack(anchor="w")
        self._augment_rows(shop, choice)
        owned = list(dict.fromkeys(o.name for o in shop.offers if o.owned))
        if owned:
            tk.Label(self.result, text="Skipped, you own it: " + ", ".join(owned), bg=BG, fg=MUTED, font=(UI, 8),
                     wraplength=WIDTH, justify="left").pack(anchor="w", pady=(2, 0))

    def _card(self, o: Offer, title: str, colour: str, choice: bool, small: bool = False) -> None:
        """One recommended offer: picture, name, price, why, and the numbers as tags."""
        card = tk.Frame(self.result, bg=PANEL, highlightbackground=colour, highlightthickness=2)
        card.pack(fill="x", pady=(2, 2))
        tk.Label(card, text=title, bg=PANEL, fg=colour, font=(UI, 8, "bold")).pack(anchor="w", padx=8, pady=(5, 0))
        body = tk.Frame(card, bg=PANEL)
        body.pack(fill="x", padx=8, pady=(1, 7))
        w = 48 if small else 66
        tk.Label(body, image=self._offer_pic(o, w), bg=PANEL, bd=0).pack(side="left", anchor="n", pady=(3, 0))
        text = tk.Frame(body, bg=PANEL)
        text.pack(side="left", fill="x", expand=True, padx=(8, 0))
        line = tk.Frame(text, bg=PANEL)
        line.pack(fill="x")
        if not choice:
            tk.Label(line, text=f"{o.price:,}", bg=PANEL, fg=GOLD, font=(UI, 10 if small else 11, "bold")).pack(side="right", anchor="n")
        tk.Label(line, text=o.name, bg=PANEL, fg=FG, font=(UI, 10 if small else 12, "bold"), wraplength=WIDTH - 150, justify="left",
                 anchor="w").pack(side="left")
        for extra, c in self._extra_lines(o, choice):
            tk.Label(text, text=extra, bg=PANEL, fg=c, font=(UI, 9), wraplength=WIDTH - w - 30, justify="left").pack(anchor="w")
        for why in reasons(o)[:1 if small else 2]:
            tk.Label(text, text=why, bg=PANEL, fg=MUTED, font=(UI, 9), wraplength=WIDTH - w - 30, justify="left").pack(anchor="w")
        self._chips_row(text, o, choice, PANEL)

    def _augment_rows(self, shop: Shop, choice: bool) -> None:
        """Every augment in the shop, on its own line, so one that suits your build is not missed."""
        if choice:
            return
        offers = [o for o in shop.offers if o.kind != "card" and not o.curse and (o.kind == "aug" or o.aug_name)]
        if not offers:
            return
        plan = self.plan
        wanted = plan.aug_names if plan is not None else set()
        mine = self._owned_sets()[1]
        rows = []
        for o in offers:
            name = o.aug_name or o.name.replace("Augment: ", "")
            fits = ""
            if o.aug_internal and o.aug_internal.lower() in wanted:
                fits = "for what you build around"
            else:
                sidx = self.data.scroll_souvenir(name)
                if sidx is not None and sidx in mine:
                    fits = f"for your {self.data.S[sidx]}"
            rows.append((0 if fits else 1, -o.aug_level, name, o, fits))
        rows.sort(key=lambda r: r[:3])
        starred = sum(1 for r in rows if r[4])
        if not self._sub(f"AUGMENTS IN THIS SHOP ({len(rows)}" + (f", {starred} for you)" if starred else ")"), "augs", pady=(4, 0)):
            return
        for _, _, name, o, fits in rows:
            row = tk.Frame(self.result, bg="#2a2616" if fits else BG)
            row.pack(fill="x", pady=1)
            bg = row.cget("bg")
            rarity = (o.aug_rarity.lower() if o.aug_rarity else f"level {o.aug_level}")
            where = "sold alone" if o.kind == "aug" else f"on {o.name}"
            can = o.owned or o.affordable
            # the item it comes on, or the augment tile when it is sold alone
            pic = tk.Label(row, image=self._offer_pic(o, 34, dim=not can), bg=bg, bd=0)
            pic.grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, 6), pady=1)
            tk.Label(row, text=("★ " if fits else "") + name, bg=bg, fg=GOLD if fits else FG, font=(UI, 9, "bold") if fits else (UI, 9),
                     anchor="w", wraplength=WIDTH - 100, justify="left").grid(row=0, column=1, sticky="w")
            tk.Label(row, text=f"{o.price:,}" if o.price else "", bg=bg, fg=GOLD if can else RED, font=(UI, 9)).grid(
                row=0, column=2, sticky="ne")
            note = f"{rarity}  ·  {where}" + (f"  ·  {fits}" if fits else "") + ("" if can else "  ·  can't afford")
            tk.Label(row, text=note, bg=bg, fg=MUTED, font=(UI, 8), anchor="w", wraplength=WIDTH - 50, justify="left").grid(
                row=1, column=1, columnspan=2, sticky="w")
            self.tip.attach(pic, f"{name}\n{note}")
            row.columnconfigure(1, weight=1)

    def _sub(self, title: str, key: str, pady=(3, 0)) -> bool:
        """A heading inside the result that folds what is under it; returns whether that part is open."""
        closed = key in self.closed

        def toggle():
            self.closed.symmetric_difference_update({key})
            self._draw_result()
            self._save()

        tk.Button(self.result, text=f"{title} " + ("▸" if closed else "▾"), command=toggle, bg=BG, fg=GOLD, bd=0, activebackground=BG,
                  activeforeground=FG, font=(UI, 8, "bold"), cursor="hand2", padx=0).pack(anchor="w", pady=pady)
        return not closed

    def _toggle_all(self):
        self.show_all = not self.show_all
        self._draw_result()

    # ---- build path -------------------------------------------------------
    def _difficulty(self) -> int:
        key = next(k for k, lab in self.data.diffs if lab == self.diff_var.get())
        digits = "".join(ch for ch in key.split("-")[0] if ch.isdigit())
        return int(digits) if digits else 5

    def _hero_key(self) -> str:
        return next(k for k, n in self.data.heroes if n == self.hero_var.get())

    def current_plan(self):
        """The build for this hero and the goals picked; made again only when something it rests on changes."""
        if not self.model.ok:
            self.plan, self.plan_key = None, None
            return None
        items = self._owned_sets()[0]
        key = (self._hero_key(), self._difficulty(), tuple(self.goals), tuple(sorted(items)), tuple(self.wanted))
        if key != self.plan_key:
            self.plan = planner.make_plan(self.model, self.data, key[0], key[1], self.goals, items, self.damage, self.wanted)
            self.plan_key = key
        return self.plan

    def _hero_changed(self):
        if getattr(self, "_goal_hero", None) not in (None, self.hero_var.get()):
            self.goals = []  # abilities belong to a hero
            self.wanted = []
            self.picked = None
        self._draw_path()

    def _add_goal(self):
        goal = self.goal_choices.get(self.goal_var.get())
        self.goal_var.set("+ build around…")
        self.goal_box.selection_clear()
        if goal and goal not in self.goals:
            self.goals.append(goal)
        self.picked = None
        self._draw_path()
        self._save()

    def _drop_goal(self, goal):
        self.goals.remove(goal)
        self.picked = None
        self._draw_path()
        self._save()

    def _pick(self, key: str):
        self.picked = key
        self._draw_path()

    def _want(self, key: str):
        """Add an item to your own picks, or take it out again."""
        if key in self.wanted:
            self.wanted.remove(key)
        else:
            self.wanted.append(key)
            self.picked = key
        self._draw_path()
        self._save()

    def _toggle_picker(self):
        self.picker_open = not self.picker_open
        self.pick_btn.config(text="pick items ▾" if self.picker_open else "pick items ▸")
        if self.picker_open:
            self.closed.discard("build")  # opening the picker shows the section it lives in
            self.fold["build"]()
            self.picker.pack(fill="x", pady=(3, 3), before=self.path)
            self._draw_picker()
        else:
            self.picker.pack_forget()

    def _draw_picker(self):
        """Every item you could aim for, with the win chance it adds for you; click to put it in the build."""
        if not self.picker_open:
            return
        focused = self.root.focus_get() is getattr(self, "picker_entry", None)
        for w in self.picker.winfo_children():
            w.destroy()
        top = tk.Frame(self.picker, bg=PANEL)
        top.pack(fill="x", padx=6, pady=(5, 2))
        tk.Label(top, text="Find", bg=PANEL, fg=MUTED, font=(UI, 8)).pack(side="left")
        self.picker_entry = entry = tk.Entry(top, textvariable=self.picker_var, width=16, bg="#22252e", fg=FG, insertbackground=FG,
                                             bd=0, font=(UI, 9))
        entry.pack(side="left", padx=(4, 6), ipady=2)
        entry.bind("<Button-1>", lambda e: entry.focus_force(), add="+")
        if focused:
            entry.focus_force()
            entry.icursor("end")
        tk.Label(top, text="win chance it adds for you", bg=PANEL, fg=MUTED, font=(UI, 7)).pack(side="right")
        values = planner.item_values(self.model, self.data, self._hero_key(), self._difficulty(), self.goals, self._owned_sets()[0])
        typed = self.picker_var.get().strip().lower()
        rows = [(k, g) for k, g in values if typed in self.data.item_name(k).lower()]
        # your picks stay on top, then the best of the rest
        rows = [r for r in rows if r[0] in self.wanted] + [r for r in rows if r[0] not in self.wanted]
        best = max((g for _, g in values), default=1.0) or 1.0
        for k, gain in rows[:PICKER_ROWS]:
            on = k in self.wanted
            colour = GREEN if gain >= 0.5 * best else FG if gain >= 0.15 * best else MUTED if gain >= 0 else RED
            row = tk.Frame(self.picker, bg="#2a2616" if on else PANEL, cursor="hand2")
            row.pack(fill="x", padx=6, pady=1)
            bg = row.cget("bg")
            pic = tk.Label(row, image=self.pics.get(k, 30), bg=bg, bd=0)
            pic.pack(side="left")
            name = tk.Label(row, text=("★ " if on else "") + self.data.item_name(k), bg=bg, fg=GOLD if on else FG, font=(UI, 9, "bold" if on else "normal"),
                            anchor="w")
            name.pack(side="left", padx=(6, 0))
            cost = tk.Label(row, text=f"{self.data.items[k].get('c') or 0:,}", bg=bg, fg=MUTED, font=(UI, 8))
            cost.pack(side="left", padx=(6, 0))
            num = tk.Label(row, text=f"{gain:+.1f}", bg=bg, fg=colour, font=("Consolas", 10, "bold"), width=6, anchor="e")
            num.pack(side="right")
            meter = tk.Canvas(row, width=40, height=5, bg=LINE, highlightthickness=0)
            meter.create_rectangle(0, 0, 40 * max(0.0, gain) / best, 5, fill=colour, width=0)
            meter.pack(side="right", padx=(0, 2))
            for w in (row, pic, name, cost, num, meter):
                w.bind("<Button-1>", lambda e, k=k: (self._want(k), self._draw_picker()))
            self.tip.attach(pic, self._item_tip(k))
        more = len(rows) - PICKER_ROWS
        note = (f"{more} more: type to find one.  " if more > 0 else "") + "Click an item to add it or take it out."
        tk.Label(self.picker, text=note if rows else "No item by that name.", bg=PANEL, fg=MUTED, font=(UI, 7)).pack(
            anchor="w", padx=6, pady=(1, 4))

    def _item_tip(self, key: str) -> str:
        rec = self.data.items.get(key, {})
        lines = [f"{self.data.item_name(key)}  ·  {rec.get('c') or 0:,} gold"] + list(rec.get("st") or [])
        if rec.get("rec"):
            lines.append("Made from: " + " + ".join(self.data.item_name(p) for p in rec["rec"][0]))
        return "\n".join(lines)

    def _draw_path(self):
        """The build path: what you have finished, then the items to aim for, then the parts of the next one."""
        self._goal_hero = self.hero_var.get()
        for w in self.path.winfo_children():
            w.destroy()
        if not self.model.ok:
            tk.Label(self.path, text=f"Needs the model: {self.model.why_not}.", bg=BG, fg=RED, font=(UI, 8),
                     wraplength=WIDTH, justify="left").pack(anchor="w")
            return
        self.goal_choices = planner.goal_choices(self.model, self.data, self._hero_key())
        self.goal_box.config(values=list(self.goal_choices))
        self._draw_picker()  # its numbers depend on the same things as the path
        labels = {g: lab.split(": ", 1)[1] for lab, g in self.goal_choices.items()}
        plan = self.current_plan()
        if self.goals:
            chips = tk.Frame(self.path, bg=BG)
            chips.pack(fill="x", pady=(0, 2))
            tk.Label(chips, text="around", bg=BG, fg=MUTED, font=(UI, 8)).pack(side="left")
            for g in self.goals:
                tk.Button(chips, text=f"{labels.get(g, g[1])} ✕", command=lambda g=g: self._drop_goal(g), bg=LINE, fg=GOLD, bd=0,
                          font=(UI, 8, "bold"), padx=4, cursor="hand2").pack(side="left", padx=(4, 0))
        owned = self._owned_sets()[0]
        in_shop = {o.key for o in self.last_shop.offers if not o.owned and o.key} if self.last_shop is not None else set()
        if not self.wanted:
            hint = ("Suggestions lean toward what goes with it. Use pick items to star the items you want as well." if self.goals else
                    "Star the items you want with pick items, or build around an ability or souvenir. Suggestions then lean that way.")
            tk.Label(self.path, text=hint, bg=BG, fg=MUTED, font=(UI, 8), wraplength=WIDTH, justify="left").pack(anchor="w")
        targets = {t[0]: t for t in plan.targets} if plan is not None else {}
        for k in self.wanted:  # each item you starred, with the parts it still needs
            rec = self.data.items[k]
            has_it = k in owned
            box = tk.Frame(self.path, bg=PANEL)
            box.pack(fill="x", pady=(2, 0))
            line = tk.Frame(box, bg=PANEL)
            line.pack(fill="x", padx=6, pady=(4, 0))
            pic = tk.Label(line, image=self.pics.get(k, 36, tick=has_it, bar=k in in_shop), bg=PANEL, bd=0)
            pic.pack(side="left")
            self.tip.attach(pic, self._item_tip(k))
            tk.Button(line, text="✕", command=lambda k=k: self._want(k), bg=PANEL, fg=MUTED, bd=0, activebackground=PANEL,
                      activeforeground=RED, font=(UI, 8), cursor="hand2").pack(side="right")
            if k in in_shop:
                tk.Label(line, text="IN THIS SHOP", bg="#3a2f10", fg=GOLD, font=(UI, 7, "bold"), padx=3).pack(side="right", padx=(0, 4))
            words = tk.Frame(line, bg=PANEL)
            words.pack(side="left", padx=(6, 0))
            tk.Label(words, text=f"★ {self.data.item_name(k)}   {rec.get('c') or 0:,}", bg=PANEL, fg=GOLD, font=(UI, 9, "bold"),
                     anchor="w").pack(anchor="w")
            if k in targets:
                _, gain, extra, dmg = targets[k]
                facts = [f"{gain:+.1f} win chance"]
                if plan.damage_of and abs(dmg) >= 1.0:
                    facts.append(f"{dmg:+.0f}% {plan.damage_of}")
                tk.Label(words, text="  ·  ".join(facts), bg=PANEL, fg=GREEN if gain > 0 else RED, font=(UI, 8)).pack(anchor="w")
            options = rec.get("rec") or []
            if has_it:
                tk.Label(box, text="You have it.", bg=PANEL, fg=GREEN, font=(UI, 8)).pack(anchor="w", padx=6, pady=(2, 5))
            elif options:
                parts = max(options, key=lambda opt: sum(p in owned for p in opt))
                need = tk.Frame(box, bg=PANEL)
                need.pack(fill="x", padx=6, pady=(3, 5))
                missing = []
                for p in parts:
                    has = p in owned
                    part = tk.Label(need, image=self.pics.get(p, 30, tick=has, bar=(not has and p in in_shop)), bg=PANEL, bd=0)
                    part.pack(side="left", padx=(0, 3))
                    self.tip.attach(part, self._item_tip(p) + ("\nYou have it." if has else "\nOn sale in this shop." if p in in_shop else ""))
                    if not has:
                        missing.append(self.data.item_name(p) + (" (here)" if p in in_shop else ""))
                tk.Label(need, text=("Still need: " + ", ".join(missing)) if missing else "You have every part.", bg=PANEL,
                         fg=MUTED if missing else GREEN, font=(UI, 8), wraplength=WIDTH - 30 - 34 * len(parts), justify="left").pack(
                    side="left", padx=(3, 0))
            else:
                tk.Label(box, text="Sold whole, as a shop card.", bg=PANEL, fg=MUTED, font=(UI, 8)).pack(anchor="w", padx=6, pady=(2, 5))
        for text in (plan.evidence if plan is not None else []):
            tk.Label(self.path, text=text, bg=BG, fg=MUTED, font=(UI, 7), wraplength=WIDTH, justify="left").pack(anchor="w")

    def _toggle_inv(self):
        self.inv_open = not self.inv_open
        if self.inv_open:
            self.closed.discard("hold")
            self.fold["hold"]()
            self.inv.pack(fill="x", pady=(2, 4), after=self.hold)
        else:
            self.inv.pack_forget()
        self._draw_owned()

    def _filter_inv(self, event):
        if event.keysym in ("Return", "Up", "Down", "Escape"):
            return
        typed = self.inv_var.get().lower()
        self.inv_box["values"] = [n for n in self.inv_names if typed in n.lower()][:40]

    def _add_owned(self, name: str | None = None):
        typed = (name or self.inv_var.get()).strip().lower()
        if not typed:
            return
        match = next((n for n in self.inv_names if n.lower() == typed), None) or next(
            (n for n in self.inv_names if n.lower().startswith(typed)), None) or next(
            (n for n in self.inv_names if typed in n.lower()), None)
        if match and match not in self.owned:
            self.owned.append(match)
        if name is None:
            self.inv_var.set("")
            self.inv_box["values"] = list(self.inv_names)
        self._draw_owned()
        self._save()

    def _clear_owned(self):
        self.owned.clear()
        self.auto.clear()
        self.augs.clear()
        self._draw_owned()
        self._save()

    def _draw_owned(self):
        auto = list(dict.fromkeys(n for n in self.auto if n not in self.owned))
        self.inv_btn.config(text="edit ▾" if self.inv_open else "edit ▸")
        # the summary everyone sees: item pictures, then souvenirs and augments in words
        for w in self.hold.winfo_children():
            w.destroy()
        names = list(dict.fromkeys(self.owned + auto))
        items = [n for n in names if self.inv_names[n][0] == "item"]
        souvs = [n for n in names if self.inv_names[n][0] == "souv"]
        if not names and not self.augs:
            tk.Label(self.hold, text="Nothing noted yet. Press Read my items with your HUD in view.", bg=BG, fg=MUTED,
                     font=(UI, 8), wraplength=WIDTH, justify="left").pack(anchor="w")
        if items:
            strip = tk.Frame(self.hold, bg=BG)
            strip.pack(fill="x")
            for n in items[:9]:
                pic = tk.Label(strip, image=self.pics.get(self.inv_names[n][1], 32), bg=BG, bd=0)
                pic.pack(side="left", padx=(0, 3))
                self.tip.attach(pic, n)
            if len(items) > 9:
                tk.Label(strip, text=f"+{len(items) - 9}", bg=BG, fg=MUTED, font=(UI, 8)).pack(side="left")
        if souvs:
            tk.Label(self.hold, text="Souvenirs: " + ", ".join(souvs), bg=BG, fg=GOLD, font=(UI, 8), wraplength=WIDTH,
                     justify="left").pack(anchor="w", pady=(2, 0))
        if self.augs:
            tk.Label(self.hold, text=f"Augments ({len(self.augs)}): " + ", ".join(self.augs.values()), bg=BG, fg=GREEN,
                     font=(UI, 8), wraplength=WIDTH, justify="left").pack(anchor="w")
        # the editor, shown by "edit"
        for w in self.chips.winfo_children():
            w.destroy()
        for j, name in enumerate(auto):
            souv = self.inv_names.get(name, ("item",))[0] == "souv"
            tk.Button(self.chips, text=f"{name} · seen ✕", command=lambda n=name: (self.auto.remove(n), self._draw_owned(), self._save()),
                      bg=BG, fg=GOLD if souv else MUTED, bd=0, font=(UI, 8), anchor="w", activebackground=BG
                      ).grid(row=j // 2, column=j % 2, sticky="w", padx=(0, 6), pady=1)
        base = (len(auto) + 1) // 2
        for i, name in enumerate(self.owned):
            souv = self.inv_names[name][0] == "souv"
            tk.Button(self.chips, text=f"{name} ✕", command=lambda n=name: (self.owned.remove(n), self._draw_owned(), self._save()),
                      bg=LINE, fg=GOLD if souv else FG, bd=0, font=(UI, 8), padx=4, anchor="w"
                      ).grid(row=base + i // 2, column=i % 2, sticky="w", padx=(0, 4), pady=1)
        if hasattr(self, "path"):
            self._draw_path()

    def _owned_sets(self) -> tuple[set[str], set[int]]:
        kinds = [self.inv_names[n] for n in list(self.owned) + self.auto if n in self.inv_names]
        return {v for k, v in kinds if k == "item"}, {v for k, v in kinds if k == "souv"}

    # ---- best build -------------------------------------------------------
    def _toggle_build(self):
        self.build_open = not self.build_open
        self.build_btn.config(text="Best souvenirs and augments on record " + ("▾" if self.build_open else "▸"))
        if self.build_open:
            self._fill_build()
            self.build.pack(fill="x", padx=8, pady=(0, 8))
        else:
            self.build.pack_forget()

    def _fill_build(self):
        if not self.build_open:
            return
        for w in self.build.winfo_children():
            w.destroy()
        hero = next(k for k, n in self.data.heroes if n == self.hero_var.get())
        diff = next(k for k, lab in self.data.diffs if lab == self.diff_var.get())
        tk.Label(self.build, text=f"Highest win-rate gain for {self.hero_var.get()} ({self.diff_var.get()})", bg=BG,
                 fg=MUTED, font=(UI, 8), wraplength=290, justify="left").pack(anchor="w")
        for section, rows in self.data.best_build(hero, diff, owned_souvs=self._owned_sets()[1]).items():
            if not rows:
                continue
            tk.Label(self.build, text=section.upper(), bg=BG, fg=GOLD, font=(UI, 8, "bold")).pack(anchor="w", pady=(4, 0))
            for name, wpa in rows:
                line = tk.Frame(self.build, bg=BG)
                line.pack(fill="x")
                tk.Label(line, text=f"{wpa:+.1f}", bg=BG, fg=GREEN if wpa > 0 else RED, width=5, anchor="e",
                         font=("Consolas", 9)).pack(side="left")
                tk.Label(line, text=name, bg=BG, fg=FG, font=(UI, 9), anchor="w").pack(side="left", padx=4)

    # ---- marks drawn over the shop --------------------------------------
    def _label_read(self, shop: Shop, origin):
        """Write what was read under each thing in the shop, so a misread is easy to spot."""
        ox, oy = origin
        for o in shop.offers:
            price = "owned" if o.owned else (f"{o.price:,}g" if o.price else "no price")
            text = f"{o.name} · {price}"
            if o.kind == "card":
                text = f"build: {text}" + (" · pinned" if o.pinned else "")
            if o.aug_name and o.kind != "aug":
                text += f"\n+ {o.aug_name}"
            m = tk.Toplevel(self.root)
            m.overrideredirect(True)
            m.attributes("-topmost", True)
            m.attributes("-alpha", 0.9)
            tk.Label(m, text=text, bg="#06283a", fg="#8fe3ff", font=(UI, 8), padx=3, pady=0, justify="left").pack()
            m.update_idletasks()
            m.geometry(f"+{int(ox + o.x)}+{int(oy + o.y + o.h + 2)}")
            _add_exstyle(m, WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            if not WINDOWS:
                m.bind("<Button-1>", lambda e: self.clear_marks())
            self.marks.append(m)

    def _mark(self, ranked: list[Offer], top: Offer, origin):
        ox, oy = origin
        if self.labels_var.get():
            self._label_read(shop=self.last_shop, origin=origin)
        for o in ranked:
            if o.share <= 0 and o is not top:
                continue
            best = o is top and o.share > 0
            m = tk.Toplevel(self.root)
            m.overrideredirect(True)
            m.attributes("-topmost", True)
            m.attributes("-alpha", 0.92)
            tk.Label(m, text=f"{o.share:.0f}", bg=GREEN if best else "#2b2f3a", fg="#06200f" if best else FG,
                     font=(UI, 13 if best else 10, "bold"), padx=6, pady=1).pack()
            m.update_idletasks()
            m.geometry(f"+{int(ox + o.x - m.winfo_width() * 0.5)}+{int(oy + o.y - m.winfo_height() * 0.5)}")
            _add_exstyle(m, WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)  # clicks pass through
            if not WINDOWS:
                m.bind("<Button-1>", lambda e: self.clear_marks())  # no click-through on Linux: a click removes them
            self.marks.append(m)
        if top.share > 0:
            t = 3
            for x, y, w, h in ((top.x - t, top.y - t, top.w + 2 * t, t), (top.x - t, top.y + top.h, top.w + 2 * t, t),
                               (top.x - t, top.y, t, top.h), (top.x + top.w, top.y, t, top.h)):
                m = tk.Toplevel(self.root, bg=GREEN)
                m.overrideredirect(True)
                m.attributes("-topmost", True)
                m.geometry(f"{max(1, int(w))}x{max(1, int(h))}+{int(ox + x)}+{int(oy + y)}")
                m.update_idletasks()
                _add_exstyle(m, WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
                self.marks.append(m)
        self.root.lift()
        if not self.demo:
            self.clear_job = self.root.after(MARK_SECONDS * 1000, self.clear_marks)

    def clear_marks(self):
        if self.clear_job:
            self.root.after_cancel(self.clear_job)
            self.clear_job = None
        for m in self.marks:
            m.destroy()
        self.marks.clear()

    def _demo_snapshot(self):
        self.root.update()
        with mss.MSS() as sct:
            shot = np.array(sct.grab(sct.monitors[1]))[:, :, :3]
        cv2.imwrite(str(HERE / "test" / "demo_result.png"), shot)
        self.root.destroy()


def grab_screen(pointer: tuple[int, int], custom_cmd: str | None = None):
    """Screenshot as a BGR array plus the screen position of its top-left corner."""
    if not WINDOWS and (custom_cmd or os.environ.get("WAYLAND_DISPLAY")):
        # Wayland does not let one app read another's pixels directly, so ask the desktop's own screenshot tool.
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        tools = [custom_cmd.split()] if custom_cmd else []
        tools += [["grim", "{file}"], ["spectacle", "-b", "-n", "-f", "-o", "{file}"], ["gnome-screenshot", "-f", "{file}"]]
        try:
            for cmd in tools:
                if not shutil.which(cmd[0]):
                    continue
                os.remove(path) if os.path.exists(path) else None
                subprocess.run([a.replace("{file}", path) for a in cmd], timeout=15, capture_output=True)
                img = cv2.imread(path) if os.path.exists(path) and os.path.getsize(path) > 0 else None
                if img is not None:
                    return img, (0, 0)
        finally:
            os.remove(path) if os.path.exists(path) else None
        raise RuntimeError("no screenshot tool worked. Install grim (Sway/Hyprland), spectacle (KDE) or "
                           "gnome-screenshot (GNOME), or set screenshot_cmd in settings.json")
    with mss.MSS() as sct:
        px, py = pointer
        mon = next((m for m in sct.monitors[1:] if m["left"] <= px < m["left"] + m["width"]
                    and m["top"] <= py < m["top"] + m["height"]), sct.monitors[1])
        return np.ascontiguousarray(np.array(sct.grab(mon))[:, :, :3]), (mon["left"], mon["top"])


def main():
    args = sys.argv[1:]
    if "--trigger" in args or "--trigger-items" in args or "--trigger-souvenir" in args or "--trigger-minimize" in args:
        try:
            with socket.create_connection(("127.0.0.1", TRIGGER_PORT), timeout=2) as c:
                c.sendall(b"items" if "--trigger-items" in args else b"souv" if "--trigger-souvenir" in args else b"min" if "--trigger-minimize" in args else b"shop")
        except OSError:
            print("The overlay is not running.")
            return 1
        return 0
    if WINDOWS:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # so screenshot pixels and window positions agree
        except Exception:  # noqa: BLE001
            pass
    demo = "--demo" in args or "--demo-items" in args or "--demo-souvenir" in args
    image = next((a for a in args if not a.startswith("--")), None)
    app = Overlay(image=image, demo=demo)
    if demo and image:
        # Stand-in for the game: show the picture full screen, then read it back from the screen.
        bg = tk.Toplevel(app.root)
        bg.overrideredirect(True)
        pic = cv2.imread(image)
        sw, sh = app.root.winfo_screenwidth(), app.root.winfo_screenheight()
        f = min(sw / pic.shape[1], sh / pic.shape[0])
        pic = cv2.resize(pic, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
        ok, buf = cv2.imencode(".png", pic)
        photo = tk.PhotoImage(data=buf.tobytes())
        bg.geometry(f"{sw}x{sh}+0+0")
        bg.configure(bg="black")
        tk.Label(bg, image=photo, bd=0, bg="black").place(x=0, y=0)
        bg.photo = photo
        bg.attributes("-topmost", True)
        app.image = None
        app.root.after(300, app.root.lift)
    app.root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
