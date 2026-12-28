"""Scores a purchase with the state-value model trained by analysis/state_model.py.

The model gives the chance of winning the run from a whole situation: hero, difficulty, round, gold and
everything held. A purchase is worth V(situation after buying) - V(situation after passing), so gold
spent has a cost and what you already hold changes the answer.

The model files live in overlay/model (state_model.txt.gz and state_model.json). Without them, or without
the lightgbm package, `StateModel.ok` is False and the overlay scores from the item records alone.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent


@dataclass
class Holding:
    """What a player holds at one moment."""

    gold: float = 0.0
    items: dict[str, int] = field(default_factory=dict)  # internal item name -> how many
    value: float = 0.0  # what the items cost
    augs: dict[str, float] = field(default_factory=dict)  # internal augment name -> total level
    souvs: set[str] = field(default_factory=set)  # internal souvenir names

    def copy(self) -> "Holding":
        return Holding(self.gold, dict(self.items), self.value, dict(self.augs), set(self.souvs))

    def add_item(self, key: str, price: float) -> None:
        self.items[key] = self.items.get(key, 0) + 1
        self.value += price

    def remove_item(self, key: str) -> None:
        if self.items.get(key, 0) > 1:
            self.items[key] -= 1
        else:
            self.items.pop(key, None)


class StateModel:
    def __init__(self, folder: Path | None = None):
        folder = folder or HERE / "model"
        self.ok, self.why_not = False, ""
        try:
            import lightgbm as lgb  # type: ignore[import-not-found]

            self.spec = json.loads((folder / "state_model.json").read_text(encoding="utf-8"))
            gz, txt = folder / "state_model.txt.gz", folder / "state_model.txt"
            text = gzip.decompress(gz.read_bytes()).decode("utf-8") if gz.exists() else txt.read_text(encoding="utf-8")
            self.booster = lgb.Booster(model_str=text)
        except ImportError:
            self.why_not = "the lightgbm package is not installed"
            return
        except (OSError, ValueError, KeyError) as exc:
            self.why_not = f"model files not found ({exc.__class__.__name__})"
            return
        self.col = {name: i for i, name in enumerate(self.spec["features"])}
        self.lower = {name.lower(): name for name in self.spec["features"]}  # augment names differ in case between sources
        res = self.spec.get("results", {})
        # Held-out matches show how much the rated gain overstates the real one; scale by it, within reason.
        slope = res.get("advantage_slope", 0.6)
        if isinstance(slope, dict):  # the slope among purchases of the same size is the one that ranks offers
            slope = slope.get("same_round_and_spend", slope.get("all", 0.6))
        self.scale = float(min(1.0, max(0.2, slope)))
        self.matches = int(res.get("matches", 0))
        self.ok = True

    def knows(self, kind: str, name: str | None) -> bool:
        return bool(name) and f"{kind}:{name}".lower() in self.lower

    def _row(self, hero: str, difficulty: int, rnd: int, act: int, nw_start: float, h: Holding) -> np.ndarray:
        s = self.spec
        x = np.zeros(len(s["features"]), dtype=np.float32)
        ctx = {"difficulty": difficulty, "round_number": rnd, "act": act, "is_boss_round": 0, "offer_nw_start": nw_start}
        typical = s["typical"].get(f"{difficulty}|{rnd}") or s["typical_all"]
        for name, v in zip(s["unseen"], typical):
            ctx[name] = -1.0 if v is None else v
        for name in s["context"]:
            x[self.col[name]] = ctx.get(name, -1.0)
        x[self.col["hero"]] = s["heroes"].get(hero, -1) + 1.0
        x[self.col["gold"]] = h.gold
        x[self.col["n_items"]] = sum(h.items.values())
        x[self.col["inv_value"]] = h.value
        x[self.col["n_augs"]] = len(h.augs)
        x[self.col["aug_levels"]] = sum(h.augs.values())
        x[self.col["n_souvs"]] = len(h.souvs)
        for kind, table in (("item", h.items), ("aug", h.augs), ("souv", dict.fromkeys(h.souvs, 1.0))):
            for name, v in table.items():
                j = self.col.get(self.lower.get(f"{kind}:{name}".lower(), ""))
                if j is not None:
                    x[j] = v
        return x

    def gains(self, hero: str, difficulty: int, rnd: int, act: int, base: Holding, after: list[Holding]) -> list[float]:
        """Win-chance change, in points, of each situation in `after` compared with `base` (passing)."""
        nw = base.gold + base.value  # net worth before the shop: the same whichever way the gold is spent
        X = np.vstack([self._row(hero, difficulty, rnd, act, nw, h) for h in [base, *after]])
        p = self.booster.predict(X)
        return [float((v - p[0]) * 100.0 * self.scale) for v in p[1:]]

    def win_chance(self, hero: str, difficulty: int, rnd: int, act: int, base: Holding) -> float:
        return float(self.booster.predict(self._row(hero, difficulty, rnd, act, base.gold + base.value, base).reshape(1, -1))[0])
