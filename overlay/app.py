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
import os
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
from state_value import StateModel
import planner

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / "settings.json"
HOTKEY_VK, HOTKEY_NAME = 0x77, "F8"
ITEMS_VK, ITEMS_NAME = 0x78, "F9"
SOUV_VK, SOUV_NAME = 0x79, "F10"
MIN_VK, MIN_NAME = 0x76, "F7"
BG, FG, MUTED, GOLD, GREEN, RED = "#14161c", "#e8e6df", "#8b8f9a", "#f2c14e", "#5fd38d", "#e0645c"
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

        bar = tk.Frame(root, bg=BG)
        bar.pack(fill="x", padx=8, pady=(6, 2))
        title = tk.Label(bar, text="MIDWAY SHOP", bg=BG, fg=GOLD, font=("Segoe UI", 9, "bold"))
        title.pack(side="left")
        self.small = False
        self.min_btn = tk.Button(bar, text="–", command=self.toggle_small, bg=BG, fg=FG, bd=0, activebackground=BG,
                                 activeforeground=GOLD, font=("Segoe UI", 10, "bold"), padx=6)
        self.min_btn.pack(side="left", padx=(6, 0))
        self.bar = bar
        tk.Button(bar, text="✕", command=self.quit, bg=BG, fg=MUTED, bd=0, activebackground=BG,
                  activeforeground=RED, font=("Segoe UI", 9)).pack(side="right")
        for w in (bar, title):
            w.bind("<Button-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", lambda e: self._save())

        row = tk.Frame(root, bg=BG)
        row.pack(fill="x", padx=8, pady=2)
        self.hero_names = [n for _, n in self.data.heroes]
        self.hero_var = tk.StringVar(value=self.cfg.get("hero", self.hero_names[0]))
        self.diff_labels = [lab for _, lab in self.data.diffs]
        self.diff_var = tk.StringVar(value=self.cfg.get("diff", self.diff_labels[0]))
        hero_box = ttk.Combobox(row, textvariable=self.hero_var, values=self.hero_names, state="readonly", width=17)
        hero_box.pack(side="left")
        diff_box = ttk.Combobox(row, textvariable=self.diff_var, values=self.diff_labels, state="readonly", width=9)
        diff_box.pack(side="left", padx=(6, 0))
        for b in (hero_box, diff_box):
            b.bind("<<ComboboxSelected>>", lambda e: (self._save(), self._fill_build()))

        row2 = tk.Frame(root, bg=BG)
        row2.pack(fill="x", padx=8, pady=2)
        tk.Label(row2, text="Gold", bg=BG, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
        self.gold_var = tk.StringVar()
        gold_entry = tk.Entry(row2, textvariable=self.gold_var, width=7, bg="#22252e", fg=FG, insertbackground=FG, bd=0,
                              font=("Consolas", 10))
        gold_entry.pack(side="left", padx=(4, 6), ipady=2)
        gold_entry.bind("<Button-1>", lambda e: gold_entry.focus_force(), add="+")
        tk.Label(row2, text="blank = read from screen", bg=BG, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")

        self.button = tk.Button(root, text=f"Shop suggestion  ({HOTKEY_NAME})" if WINDOWS else "Shop suggestion", command=self.suggest, bg=GOLD,
                                fg="#1b1500", activebackground="#ffd873", bd=0, font=("Segoe UI", 11, "bold"),
                                padx=10, pady=6, cursor="hand2")
        self.button.pack(fill="x", padx=8, pady=(6, 3))
        self.items_button = tk.Button(root, text=f"Read my items & augments  ({ITEMS_NAME})" if WINDOWS else "Read my items & augments",
                                      command=self.read_items, bg="#2b2f3a", fg=FG, activebackground="#3a3f4d",
                                      activeforeground=FG, bd=0, font=("Segoe UI", 9, "bold"), padx=10, pady=4, cursor="hand2")
        self.items_button.pack(fill="x", padx=8, pady=(0, 3))
        self.souv_button = tk.Button(root, text=f"Read hovered souvenir  ({SOUV_NAME})" if WINDOWS else "Read hovered souvenir",
                                     command=self.read_souvenir, bg="#2b2f3a", fg=FG, activebackground="#3a3f4d",
                                     activeforeground=FG, bd=0, font=("Segoe UI", 9, "bold"), padx=10, pady=4, cursor="hand2")
        self.souv_button.pack(fill="x", padx=8, pady=(0, 3))
        self.labels_var = tk.BooleanVar(value=bool(self.cfg.get("labels", True)))
        tk.Checkbutton(root, text="Show what was read, over the shop", variable=self.labels_var, bg=BG, fg=MUTED,
                       selectcolor="#22252e", activebackground=BG, activeforeground=FG, bd=0, highlightthickness=0,
                       font=("Segoe UI", 8), anchor="w", command=self._save).pack(fill="x", padx=6, pady=(0, 4))

        self.status = tk.Label(root, text="Open the shop, then press the button.", bg=BG, fg=MUTED,
                               font=("Segoe UI", 8), wraplength=250, justify="left", anchor="w")
        self.status.pack(fill="x", padx=8)
        self.result = tk.Frame(root, bg=BG)
        self.result.pack(fill="x", padx=8, pady=(2, 4))

        # What you own: used to skip duplicates and to value parts that combine with your items.
        self.inv_names = self.data.inventory_names()
        self.model = StateModel()  # scores from item records alone when the model is not there
        self.owned: list[str] = [n for n in self.cfg.get("owned", []) if n in self.inv_names]
        # Read from the screen by the "Read my items" button; kept until it is pressed again or "New run".
        self.auto: list[str] = [n for n in self.cfg.get("seen", []) if n in self.inv_names]
        if not self.cfg.get("souv_text"):  # souvenirs saved by the old picture matching may be wrong: drop them once
            self.auto = [n for n in self.auto if self.inv_names[n][0] != "souv"]
            self.cfg["souv_text"] = True
        # Augments on your items, read whenever the item augment panel is open: internal name -> label
        self.augs: dict[str, str] = dict(self.cfg.get("augs", {}))
        self.inv_open = False
        self.inv_btn = tk.Button(root, text="", command=self._toggle_inv, bg="#22252e", fg=FG, bd=0,
                                 activebackground="#2b2f3a", activeforeground=FG, font=("Segoe UI", 9), anchor="w", padx=8)
        self.inv_btn.pack(fill="x", padx=8, pady=(0, 4))
        self.inv = tk.Frame(root, bg=BG)
        add = tk.Frame(self.inv, bg=BG)
        add.pack(fill="x")
        self.inv_var = tk.StringVar()
        self.inv_box = ttk.Combobox(add, textvariable=self.inv_var, values=list(self.inv_names), width=24)
        self.inv_box.pack(side="left")
        self.inv_box.bind("<KeyRelease>", self._filter_inv)
        self.inv_box.bind("<Return>", lambda e: self._add_owned())
        self.inv_box.bind("<<ComboboxSelected>>", lambda e: self._add_owned())
        self.inv_box.bind("<Button-1>", lambda e: self.inv_box.focus_force(), add="+")
        tk.Button(add, text="Add", command=self._add_owned, bg="#2b2f3a", fg=FG, bd=0, padx=6).pack(side="left", padx=4)
        tk.Button(add, text="New run", command=self._clear_owned, bg="#2b2f3a", fg=MUTED, bd=0, padx=6).pack(side="left")
        self.chips = tk.Frame(self.inv, bg=BG)
        self.chips.pack(fill="x", pady=(3, 0))
        self._draw_owned()

        # Build around: abilities and souvenirs you choose; the model turns them into target items.
        saved = self.cfg.get("goals") or {}
        self.goals: list[tuple[str, str]] = [tuple(g) for g in saved.get("list", [])] if saved.get("hero") == self.hero_var.get() else []
        self.plan = None
        self.plan_key = None
        self.plan_open = False
        self.plan_btn = tk.Button(root, text="", command=self._toggle_plan, bg="#22252e", fg=FG, bd=0,
                                  activebackground="#2b2f3a", activeforeground=FG, font=("Segoe UI", 9), anchor="w", padx=8)
        self.plan_btn.pack(fill="x", padx=8, pady=(0, 4))
        self.plan_frame = tk.Frame(root, bg=BG)
        pick = tk.Frame(self.plan_frame, bg=BG)
        pick.pack(fill="x")
        self.goal_var = tk.StringVar()
        self.goal_box = ttk.Combobox(pick, textvariable=self.goal_var, values=[], width=28, state="readonly")
        self.goal_box.pack(side="left")
        self.goal_box.bind("<<ComboboxSelected>>", lambda e: self._add_goal())
        self.plan_body = tk.Frame(self.plan_frame, bg=BG)
        self.plan_body.pack(fill="x", pady=(3, 0))
        self.hero_var.trace_add("write", lambda *a: self.root.after(0, self._hero_changed))
        self.diff_var.trace_add("write", lambda *a: self.root.after(0, self._draw_plan))
        self._draw_plan()

        self.build_open = False
        self.build_btn = tk.Button(root, text="Best build ▸", command=self._toggle_build, bg="#22252e", fg=FG, bd=0,
                                   activebackground="#2b2f3a", activeforeground=FG, font=("Segoe UI", 9), anchor="w", padx=8)
        self.build_btn.pack(fill="x", padx=8, pady=(0, 8))
        self.build = tk.Frame(root, bg=BG)

        root.update_idletasks()
        _add_exstyle(root, WS_EX_TOOLWINDOW)
        threading.Thread(target=self._trigger_loop, daemon=True).start()
        if WINDOWS:
            threading.Thread(target=self._hotkey_loop, daemon=True).start()
        if demo:
            root.after(300, self._toggle_build)
            root.after(1200, self.read_items if "--demo-items" in sys.argv else
                       self.read_souvenir if "--demo-souvenir" in sys.argv else self.suggest)

    # ---- window plumbing -------------------------------------------------
    def _drag_start(self, e):
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag_move(self, e):
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def _save(self):
        self.cfg.update(x=self.root.winfo_x(), y=self.root.winfo_y(), hero=self.hero_var.get(), diff=self.diff_var.get(),
                        owned=list(getattr(self, "owned", self.cfg.get("owned", []))),
                        augs=dict(getattr(self, "augs", self.cfg.get("augs", {}))),
                        seen=list(getattr(self, "auto", self.cfg.get("seen", []))), souv_text=True,
                        goals={"hero": self.hero_var.get(), "list": [list(g) for g in getattr(self, "goals", [])]}
                        if hasattr(self, "goals") else self.cfg.get("goals", {}),
                        labels=bool(self.labels_var.get()) if hasattr(self, "labels_var") else self.cfg.get("labels", True))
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
            if shop.inv.hero:  # the hero name printed on the HUD
                self.hero_var.set(next(n for k, n in self.data.heroes if k == shop.inv.hero))
            hero = next(k for k, n in self.data.heroes if n == self.hero_var.get())
            diff = next(k for k, lab in self.data.diffs if lab == self.diff_var.get())
            typed = "".join(ch for ch in self.gold_var.get() if ch.isdigit())
            self.typed_gold = int(typed) if typed else None
            items, souvs = self._owned_sets()
            ranked = score(shop, self.data, hero, diff, gold=self.typed_gold, owned_items=items, owned_souvs=souvs,
                           owned_augs=self.augs, use_hud=False, model=self.model, plan=self.current_plan())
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
            if not self.inv_open:
                self._toggle_inv()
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

    def _show(self, shop: Shop, ranked: list[Offer], origin):
        self.last_shop = shop
        for w in self.result.winfo_children():
            w.destroy()
        if self.demo:
            print(f"demo: {len(ranked)} items, gold={shop.gold}, stage={shop.stage}, notes={shop.notes}", flush=True)
            self.root.after(900, self._demo_snapshot)
        if not ranked:
            self.status.config(text=(shop.notes or ["No shop items found on screen."])[0], fg=RED)
            return
        choice = not shop.is_shop
        if choice:
            self.status.config(text=f"{self.hero_var.get()} · choice screen · {len(ranked)} options", fg=MUTED)
        if choice:
            pass
        elif self.typed_gold is not None:
            gold = f"{self.typed_gold:,} gold (typed)"
        elif shop.gold is not None:
            gold = f"{shop.gold:,} gold"
        else:
            gold = "gold not read: type it in"
        if not choice:
            stage = f"{shop.stage or '?'}" + (f"-{shop.sub}" if shop.sub else "")
            how = (f" · win chance {shop.win_chance * 100:.0f}% (model)" if shop.win_chance is not None
                   else "" if self.model.ok else " · item records only")
            self.status.config(text=f"{self.hero_var.get()} · stage {stage} · {gold} · {len(ranked)} offers{how}",
                               fg=MUTED if (self.typed_gold is not None or shop.gold is not None) else RED)
        top = ranked[0]
        if top.share <= 0:
            tk.Label(self.result, text="NONE LOOK GOOD" if choice else "SAVE YOUR GOLD", bg=BG, fg=RED,
                     font=("Segoe UI", 13, "bold")).pack(anchor="w")
            tk.Label(self.result, text="No option here has a positive record." if choice else "Nothing here beats keeping the gold.",
                     bg=BG, fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w")
        else:
            tk.Label(self.result, text=f"{'TAKE' if choice else 'BUY'}  {top.name}", bg=BG, fg=GREEN,
                     font=("Segoe UI", 13, "bold"), wraplength=300, justify="left").pack(anchor="w")
        if shop.advice:
            tk.Label(self.result, text="SAVE: " + shop.advice, bg=BG, fg=GOLD, font=("Segoe UI", 9, "bold"), wraplength=300,
                     justify="left").pack(anchor="w", pady=(0, 2))
        for o in ranked:
            line = tk.Frame(self.result, bg=BG)
            line.pack(fill="x", pady=1)
            col = GREEN if o is top and o.share > 0 else (FG if o.share > 0 else MUTED)
            tk.Label(line, text=f"{o.share:3.0f}", bg=BG, fg=col, width=4, anchor="e", font=("Consolas", 10, "bold")).pack(side="left")
            bar = tk.Canvas(line, width=50, height=8, bg="#22252e", highlightthickness=0)
            bar.create_rectangle(0, 0, 50 * o.share / 100, 8, fill=col, width=0)
            bar.pack(side="left", padx=4)
            tag = "" if o.affordable else "  (can't afford)"
            if o.kind != "aug" and o.aug_name:
                tag += f"\n   with {o.aug_name}"
            if o.curse:
                tag += f"\n   {'costs' if choice else 'cursed'}: {o.curse}"
            if o.why:
                tag += f"\n   {o.why}"
            price = f"  {o.wpa:+.1f}" if choice else f"  {o.price:,}g"
            tk.Label(line, text=f"{o.name}{price}{tag}", bg=BG, fg=col, font=("Segoe UI", 9), anchor="w",
                     justify="left", wraplength=230).pack(side="left")
        owned = list(dict.fromkeys(o.name for o in shop.offers if o.owned))
        if owned:
            tk.Label(self.result, text="Already owned: " + ", ".join(owned), bg=BG, fg=MUTED, font=("Segoe UI", 8),
                     wraplength=290, justify="left").pack(anchor="w", pady=(3, 0))
        self._mark(ranked, top, origin)

    # ---- what you own -----------------------------------------------------
    # ---- build around ----------------------------------------------------
    def _difficulty(self) -> int:
        key = next(k for k, lab in self.data.diffs if lab == self.diff_var.get())
        digits = "".join(ch for ch in key.split("-")[0] if ch.isdigit())
        return int(digits) if digits else 5

    def _hero_key(self) -> str:
        return next(k for k, n in self.data.heroes if n == self.hero_var.get())

    def current_plan(self):
        """The plan for the goals picked, made again only when the hero, difficulty, goals or items change."""
        if not self.goals or not self.model.ok:
            self.plan, self.plan_key = None, None
            return None
        items = self._owned_sets()[0]
        key = (self._hero_key(), self._difficulty(), tuple(self.goals), tuple(sorted(items)))
        if key != self.plan_key:
            self.plan = planner.make_plan(self.model, self.data, key[0], key[1], self.goals, items)
            self.plan_key = key
        return self.plan

    def _hero_changed(self):
        if getattr(self, "_goal_hero", None) not in (None, self.hero_var.get()):
            self.goals = []  # abilities belong to a hero
        self._draw_plan()

    def _toggle_plan(self):
        self.plan_open = not self.plan_open
        if self.plan_open:
            self.plan_frame.pack(fill="x", padx=8, pady=(0, 6), after=self.plan_btn)
        else:
            self.plan_frame.pack_forget()
        self._draw_plan()

    def _add_goal(self):
        goal = self.goal_choices.get(self.goal_var.get())
        self.goal_var.set("")
        if goal and goal not in self.goals:
            self.goals.append(goal)
        self._draw_plan()
        self._save()

    def _drop_goal(self, goal):
        self.goals.remove(goal)
        self._draw_plan()
        self._save()

    def _draw_plan(self):
        self._goal_hero = self.hero_var.get()
        self.plan_btn.config(text=f"Build around ({len(self.goals)}) " + ("▾" if self.plan_open else "▸"))
        if not self.plan_open:
            return
        for w in self.plan_body.winfo_children():
            w.destroy()
        if not self.model.ok:
            tk.Label(self.plan_body, text=f"Needs the model: {self.model.why_not}.", bg=BG, fg=RED, font=("Segoe UI", 8),
                     wraplength=290, justify="left").pack(anchor="w")
            return
        self.goal_choices = planner.goal_choices(self.model, self.data, self._hero_key())
        self.goal_box.config(values=list(self.goal_choices))
        labels = {g: lab for lab, g in self.goal_choices.items()}
        if not self.goals:
            tk.Label(self.plan_body, text="Pick an ability or souvenir to build around. Suggestions then favour what goes with it.",
                     bg=BG, fg=MUTED, font=("Segoe UI", 8), wraplength=290, justify="left").pack(anchor="w")
            return
        for g in self.goals:
            tk.Button(self.plan_body, text=f"{labels.get(g, g[1])} ✕", command=lambda g=g: self._drop_goal(g), bg="#2b2f3a",
                      fg=GOLD, bd=0, font=("Segoe UI", 8), padx=4, anchor="w").pack(anchor="w", pady=1)
        plan = self.current_plan()
        if plan is None:
            return
        tk.Label(self.plan_body, text="TARGET ITEMS", bg=BG, fg=GOLD, font=("Segoe UI", 8, "bold")).pack(anchor="w", pady=(4, 0))
        for key, gain, extra in plan.targets:
            line = tk.Frame(self.plan_body, bg=BG)
            line.pack(fill="x")
            tk.Label(line, text=f"{gain:+.1f}", bg=BG, fg=GREEN, width=5, anchor="e", font=("Consolas", 9)).pack(side="left")
            note = f"  ({extra:+.1f} from your plan)" if abs(extra) >= 0.3 else ""
            tk.Label(line, text=self.data.item_name(key) + note, bg=BG, fg=FG, font=("Segoe UI", 9), anchor="w").pack(side="left", padx=4)
        for text in plan.evidence:
            tk.Label(self.plan_body, text=text, bg=BG, fg=MUTED, font=("Segoe UI", 8), wraplength=290, justify="left").pack(anchor="w")

    def _toggle_inv(self):
        self.inv_open = not self.inv_open
        if self.inv_open:
            self.inv.pack(fill="x", padx=8, pady=(0, 6), after=self.inv_btn)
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
        self.inv_btn.config(text=f"My items & souvenirs ({len(self.owned) + len(auto) + len(self.augs)}) " + ("▾" if self.inv_open else "▸"))
        for w in self.chips.winfo_children():
            w.destroy()
        for k, label in enumerate(self.augs.values()):
            tk.Label(self.chips, text=f"augment: {label}", bg=BG, fg=GREEN, font=("Segoe UI", 8), anchor="w", wraplength=290,
                     justify="left").grid(row=100 + k, column=0, columnspan=2, sticky="w", pady=1)
        for j, name in enumerate(auto):
            souv = self.inv_names.get(name, ("item",))[0] == "souv"
            tk.Button(self.chips, text=f"{name} · seen ✕", command=lambda n=name: (self.auto.remove(n), self._draw_owned(), self._save()),
                      bg=BG, fg=GOLD if souv else MUTED, bd=0, font=("Segoe UI", 8), anchor="w", activebackground=BG
                      ).grid(row=j // 2, column=j % 2, sticky="w", padx=(0, 6), pady=1)
        base = (len(auto) + 1) // 2
        for i, name in enumerate(self.owned):
            souv = self.inv_names[name][0] == "souv"
            tk.Button(self.chips, text=f"{name} ✕", command=lambda n=name: (self.owned.remove(n), self._draw_owned(), self._save()),
                      bg="#2b2f3a", fg=GOLD if souv else FG, bd=0, font=("Segoe UI", 8), padx=4, anchor="w"
                      ).grid(row=base + i // 2, column=i % 2, sticky="w", padx=(0, 4), pady=1)

    def _owned_sets(self) -> tuple[set[str], set[int]]:
        kinds = [self.inv_names[n] for n in list(self.owned) + self.auto if n in self.inv_names]
        return {v for k, v in kinds if k == "item"}, {v for k, v in kinds if k == "souv"}

    # ---- best build -------------------------------------------------------
    def _toggle_build(self):
        self.build_open = not self.build_open
        self.build_btn.config(text="Best build ▾" if self.build_open else "Best build ▸")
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
                 fg=MUTED, font=("Segoe UI", 8), wraplength=290, justify="left").pack(anchor="w")
        for section, rows in self.data.best_build(hero, diff, owned_souvs=self._owned_sets()[1]).items():
            if not rows:
                continue
            tk.Label(self.build, text=section.upper(), bg=BG, fg=GOLD, font=("Segoe UI", 8, "bold")).pack(anchor="w", pady=(4, 0))
            for name, wpa in rows:
                line = tk.Frame(self.build, bg=BG)
                line.pack(fill="x")
                tk.Label(line, text=f"{wpa:+.1f}", bg=BG, fg=GREEN if wpa > 0 else RED, width=5, anchor="e",
                         font=("Consolas", 9)).pack(side="left")
                tk.Label(line, text=name, bg=BG, fg=FG, font=("Segoe UI", 9), anchor="w").pack(side="left", padx=4)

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
            tk.Label(m, text=text, bg="#06283a", fg="#8fe3ff", font=("Segoe UI", 8), padx=3, pady=0, justify="left").pack()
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
                     font=("Segoe UI", 13 if best else 10, "bold"), padx=6, pady=1).pack()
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
