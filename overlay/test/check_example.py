"""Read the example shop at several screen sizes and compare with what is really in the picture.

    python test/check_example.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shop  # noqa: E402
from icons import IconLib  # noqa: E402
from mom_data import MomData  # noqa: E402

EXPECTED = {
    "Crown": 450, "Robe of the Magi": 450, "Wizard Hat": 250, "Eul's Scepter of Divinity": 1950, "Headdress": 506,
    "Solar Crest": 1931, "Chainmail": 750, "Fluffy Hat": 500, "Voodoo Mask": 900, "Point Booster": 900,
}
CARDS = [2700, 2106, 2200]


def main() -> int:
    data, lib = MomData(), IconLib()
    img = cv2.imread(str(Path(__file__).resolve().parent / "shop_example.png"))
    failures = 0
    for f in (0.64, 0.8, 0.96, 1.0, 1.28, 1.6, 1.92):
        big = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
        t = time.time()
        s = shop.read_shop(big, data, lib)
        ranked = shop.score(s, data, "npc_dota_hero_shredder")
        got = {o.name: o.price for o in ranked}
        wrong = {k: got.get(k) for k, v in EXPECTED.items() if got.get(k) != v}
        extra = [k for k in got if k not in EXPECTED and not k.startswith("Augment: Reactive Armor")]
        if not any(k.startswith("Augment: Reactive Armor") for k in got):
            wrong["Reactive Armor augment"] = None
        cards = [o.price for o in s.offers if o.kind == "card"]
        ok = not wrong and not extra and cards == CARDS
        failures += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {big.shape[1]:5d}px {time.time() - t:4.1f}s gold={s.gold} stage={s.stage} "
              f"top={ranked[0].name if ranked else None} wrong={wrong} extra={extra} cards={cards}")
    # Second example: four columns, one part already owned, augments on parts and in the side panel.
    img2 = cv2.imread(str(Path(__file__).resolve().parent / "shop_example2.png"))
    s = shop.read_shop(img2, data, lib)
    ranked = shop.score(s, data, "npc_dota_hero_snapfire")
    names = {o.name for o in ranked}
    want = {"Energy Booster", "Void Stone", "Gloves of Haste", "Belt of Strength", "Morbid Mask", "Quarterstaff",
            "Staff of Wizardry", "Fluffy Hat", "Aghanim's Shard", "Wraith Band", "Augment: Mortimer Kisses Cooldown Mana Cost"}
    owned = [o.name for o in s.offers if o.owned]
    with_aug = sorted(o.name for o in ranked if o.kind == "comp" and o.aug_name)
    ok = names == want and owned == ["Boots of Speed"] and with_aug == ["Belt of Strength", "Fluffy Hat", "Staff of Wizardry", "Void Stone"]
    failures += not ok
    print(f"{'ok  ' if ok else 'FAIL'} example 2: missing={sorted(want - names)} extra={sorted(names - want)} owned={owned} "
          f"with_augment={with_aug}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
