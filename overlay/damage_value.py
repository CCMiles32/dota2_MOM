"""How much more damage a purchase gives, from the models trained by analysis/damage_model.py.

Two models, both reading the same situation as the state-value model: one predicts the hero's total damage
per second in the next fight, the other the damage per second of one ability. The answer is given as a
percentage change against not buying, because that is how a player thinks about it.

Damage is not winning, so this is shown next to the win-chance number and used to rank things for an
ability you chose to build around; it never replaces the win-chance model.

Files in overlay/model: damage_total.txt.gz, damage_ability.txt.gz, damage_model.json. Without them
`DamageModel.ok` is False and nothing about damage is shown.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import numpy as np

from state_value import Holding, StateModel

HERE = Path(__file__).resolve().parent
MIN_DPS = 5.0  # below this an ability's own damage is too small for a percentage to mean anything


class DamageModel:
    def __init__(self, state: StateModel, folder: Path | None = None):
        folder = folder or HERE / "model"
        self.ok, self.state = False, state
        if not state.ok:
            return
        try:
            import lightgbm as lgb  # type: ignore[import-not-found]

            self.spec = json.loads((folder / "damage_model.json").read_text(encoding="utf-8"))
            self.total = lgb.Booster(model_str=gzip.decompress((folder / "damage_total.txt.gz").read_bytes()).decode("utf-8"))
            self.ability = lgb.Booster(model_str=gzip.decompress((folder / "damage_ability.txt.gz").read_bytes()).decode("utf-8"))
        except (ImportError, OSError, ValueError, KeyError):
            return
        self.codes: dict[str, int] = self.spec["ability_codes"]
        win = self.spec.get("results", {}).get("win_points_per_10pct_damage", {})
        self.win_per_10pct = float(win.get("value", 0.0))  # win-chance points that go with 10% more damage
        self._measurable: dict[str, bool] = {}
        self.ok = True

    def has_ability(self, hero: str, ability: str) -> bool:
        """Whether the ability deals damage of its own that the model can speak about.

        Some abilities only strengthen attacks (Sniper's Headshot): their damage is recorded as attack
        damage, the ability's own number stays near zero, and a percentage of it would mean nothing.
        """
        key = f"{hero}|{ability}"
        if not self.ok or key not in self.codes:
            return False
        if key not in self._measurable:
            x = self.state._row(hero, 5, 8, 2, 6000.0, Holding(gold=0.0, value=6000.0)).reshape(1, -1)
            code = np.array([[self.codes[key] + 1.0]], dtype=np.float32)
            self._measurable[key] = float(np.expm1(self.ability.predict(np.hstack([x, code]))[0])) >= MIN_DPS
        return self._measurable[key]

    def _rows(self, hero: str, difficulty: int, rnd: int, act: int, base: Holding, after: list[Holding]) -> np.ndarray:
        nw = base.gold + base.value
        return np.vstack([self.state._row(hero, difficulty, rnd, act, nw, h) for h in [base, *after]])

    @staticmethod
    def _percent(p: np.ndarray) -> list[float]:
        # the models predict log(1 + damage per second)
        d = np.expm1(np.clip(p, 0.0, None))
        return [float((v - d[0]) / max(d[0], MIN_DPS) * 100.0) for v in d[1:]]

    def total_change(self, hero: str, difficulty: int, rnd: int, act: int, base: Holding, after: list[Holding]) -> list[float]:
        """Percent change in the hero's total damage per second for each situation in `after`."""
        if not self.ok or not after:
            return [0.0] * len(after)
        return self._percent(self.total.predict(self._rows(hero, difficulty, rnd, act, base, after)))

    def ability_change(self, hero: str, ability: str, difficulty: int, rnd: int, act: int, base: Holding,
                       after: list[Holding]) -> list[float]:
        """Percent change in one ability's damage per second for each situation in `after`."""
        if not self.has_ability(hero, ability) or not after:
            return [0.0] * len(after)
        X = self._rows(hero, difficulty, rnd, act, base, after)
        code = np.full((len(X), 1), self.codes[f"{hero}|{ability}"] + 1.0, dtype=np.float32)
        return self._percent(self.ability.predict(np.hstack([X, code])))
