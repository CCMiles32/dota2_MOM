"""Build around something: pick abilities and souvenirs, get the items that go best with them.

The state-value model can score any imagined situation, so a plan is made by imagining the hero already
holding what was chosen (the souvenir and its augments, the ability's augments) and asking which items
raise the win chance most from there. Items are picked one at a time, each given the ones before it, so
the list works as a set rather than six separate favourites.

A goal is ("ability", key) or ("souv", internal souvenir name).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from state_value import Holding, StateModel

AFFIX = "item_dark_carnival_affix_"
RELIC = "item_dark_carnival_relic_"
PLAN_ROUND, PLAN_ACT = 12, 3  # the plan is judged late in the run, when a build is complete
ABILITY_LEVEL = 2.0  # an ability you build around is imagined with each of its augments at this level
TARGET_ITEMS = 6
SYNERGY_WEIGHT = 1.5  # how much extra an item counts for going better with the plan than without it
PLAN_BONUS = 1.5  # shop offers that are part of the plan count this much more
DAMAGE_WEIGHT = 0.05  # win-chance points an item is credited per 1% more damage from an ability you build around
DAMAGE_CAP = 60.0  # percent; damage changes beyond this are not believed
PICK_BONUS = 2.5  # offers that are an item you picked by hand, or a part of one, count this much more
PICK_FLOOR = 1.0  # and are never worth less than this many win-chance points before the bonus
DELAY_PENALTY = 0.3  # an offer that would stop you affording a plan item next shop keeps this share of its value


def hero_short(hero: str) -> str:
    return hero.replace("npc_dota_hero_", "")


def abilities(model: StateModel, hero: str) -> dict[str, list[str]]:
    """The hero's abilities that have augments, each with its augment names (internal)."""
    prefix = AFFIX + hero_short(hero) + "_"
    rests = {f[4:][len(prefix):]: f[4:] for f in model.spec["features"] if f.startswith("aug:" + prefix)}
    if not rests:
        return {}
    known = {r.split("_dc_")[0] for r in rests if "_dc_" in r} | {r[: -len("_level")] for r in rests if r.endswith("_level")}
    out: dict[str, list[str]] = {}
    for rest, full in rests.items():
        base = rest.split("_dc_")[0] if "_dc_" in rest else None
        if base is None:
            fits = [k for k in known if rest == k or rest.startswith(k + "_")]
            if fits:
                base = max(fits, key=len)
            else:
                parts = rest.split("_")
                base = "_".join(parts[:2]) if len(parts) >= 3 else parts[0]
        out.setdefault(base.removesuffix("_dc"), []).append(full)
    return dict(sorted(out.items()))


def souvenir_augments(model: StateModel, souv: str) -> list[str]:
    """Augments that belong to a souvenir (named after it)."""
    stem = AFFIX + "relic_" + souv.replace(RELIC, "") + "_"
    return [f[4:] for f in model.spec["features"] if f.startswith("aug:" + stem)]


def label(key: str) -> str:
    return key.replace("_", " ").title()


@dataclass
class Plan:
    hero: str = ""
    goals: list[tuple[str, str]] = field(default_factory=list)
    # (item key, win-chance points it adds with the plan held, how much of that is because of the plan,
    #  percent change in damage: of the chosen abilities when there are any, else of the hero in total)
    targets: list[tuple[str, float, float, float]] = field(default_factory=list)
    chosen: set[str] = field(default_factory=set)  # target items the player picked by hand
    damage_of: str = ""  # what the damage number is about, e.g. "Shrapnel damage"
    aug_names: set[str] = field(default_factory=set)  # augments that are part of the plan (lower case)
    souvs: set[str] = field(default_factory=set)
    evidence: list[str] = field(default_factory=list)

    def imagine(self, model: StateModel, h: Holding) -> Holding:
        """`h` with the chosen souvenirs and ability augments added, where they are not held already."""
        out = h.copy()
        ab = abilities(model, self.hero)
        for kind, key in self.goals:
            if kind == "souv":
                out.souvs.add(key)
                for a in souvenir_augments(model, key):
                    out.augs.setdefault(a, 1.0)
            else:
                for a in ab.get(key, []):
                    out.augs[a] = max(out.augs.get(a, 0.0), ABILITY_LEVEL)
        return out


def make_plan(model: StateModel, data, hero: str, difficulty: int, goals: list[tuple[str, str]],
              owned_items: set[str] | None = None, damage=None, wanted: list[str] | None = None) -> Plan:
    """The build to aim for. Items in `wanted` are always in it; the model fills the remaining places."""
    plan = Plan(hero=hero, goals=list(goals))
    if not model.ok:
        return plan  # with no goals this is simply the model's best build for the hero
    ab = abilities(model, hero)
    support = (model.spec.get("support") or {}).get(hero, {})
    runs = (model.spec.get("hero_runs") or {}).get(hero, 0)
    for kind, key in goals:
        if kind == "souv":
            plan.souvs.add(key)
            plan.aug_names |= {a.lower() for a in souvenir_augments(model, key)}
            n = support.get("souv:" + key, 0)
            plan.evidence.append(f"{data_name(data, key)}: held in {n:,} of {runs:,} recorded runs on this hero")
        else:
            plan.aug_names |= {a.lower() for a in ab.get(key, [])}
            n = max((support.get("aug:" + a, 0) for a in ab.get(key, [])), default=0)
            plan.evidence.append(f"{label(key)}: its augments were held in up to {n:,} of {runs:,} recorded runs")
    # Finished items the model knows; plain parts are left out, they are steps toward something.
    cands = [k for k, rec in data.items.items() if rec.get("r") != "base" and model.knows("item", k)]
    state = plan.imagine(model, Holding(gold=0.0))
    for k in owned_items or ():
        if k in data.items and data.items[k].get("r") != "base":
            state.add_item(k, float(data.items[k].get("c") or 0))
    plain = Holding(gold=0.0)  # the same items without the plan, to see what the plan changes
    for k, n in state.items.items():
        plain.add_item(k, float(data.items[k].get("c") or 0) * n)

    def with_each(base: Holding, pool: list[str]) -> list[Holding]:
        out = []
        for k in pool:
            h = base.copy()
            h.add_item(k, float(data.items[k].get("c") or 0))
            out.append(h)
        return out

    built = goal_abilities(plan, damage)
    if damage is not None and damage.ok:
        plan.damage_of = (" and ".join(label(k) for k in built) + " damage") if built else "damage"
    wanted = [k for k in dict.fromkeys(wanted or []) if k in data.items and k not in state.items]
    plan.chosen = set(wanted)
    for _ in range(max(TARGET_ITEMS, len(wanted))):
        forced = [k for k in wanted if k not in state.items]  # your own picks come first
        pool = forced or [k for k in cands if k not in state.items]
        after, after_plain = with_each(state, pool), with_each(plain, pool)
        gains = model.gains(hero, difficulty, PLAN_ROUND, PLAN_ACT, state, after)
        without = model.gains(hero, difficulty, PLAN_ROUND, PLAN_ACT, plain, after_plain)
        dmg = damage_change(plan, damage, difficulty, PLAN_ROUND, PLAN_ACT, state, after)
        credit = [DAMAGE_WEIGHT * max(-DAMAGE_CAP, min(DAMAGE_CAP, d)) if built else 0.0 for d in dmg]
        best = max(range(len(pool)), key=lambda i: gains[i] + SYNERGY_WEIGHT * (gains[i] - without[i]) + credit[i])
        if not forced and gains[best] + credit[best] <= 0:
            break
        plan.targets.append((pool[best], round(gains[best], 2), round(gains[best] - without[best], 2), round(dmg[best], 1)))
        state, plain = after[best], after_plain[best]
    # The damage shown for each item is what the finished build loses without it. Measured against an
    # empty inventory instead, the first item would seem to multiply damage several times over.
    if plan.targets and damage is not None and damage.ok:
        lacking = []
        for k, *_ in plan.targets:
            h = state.copy()
            h.remove_item(k)
            h.value -= float(data.items[k].get("c") or 0)
            lacking.append(h)
        # change from "without it" to "with it": compare each lacking build against the full one
        for i, h in enumerate(lacking):
            pct = damage_change(plan, damage, difficulty, PLAN_ROUND, PLAN_ACT, h, [state])[0]
            plan.targets[i] = (*plan.targets[i][:3], round(pct, 1))
    return plan


def item_values(model: StateModel, data, hero: str, difficulty: int, goals: list[tuple[str, str]],
                owned_items: set[str] | None = None) -> list[tuple[str, float]]:
    """Every finished item with the win-chance points it adds to what you hold and build around, best first.

    Each is judged on its own, late in the run, so the numbers compare items with each other; they do not
    add up across items.
    """
    if not model.ok:
        return []
    plan = Plan(hero=hero, goals=list(goals))
    state = plan.imagine(model, Holding(gold=0.0))
    for k in owned_items or ():
        if k in data.items and data.items[k].get("r") != "base":
            state.add_item(k, float(data.items[k].get("c") or 0))
    pool = [k for k, rec in data.items.items() if rec.get("r") != "base" and model.knows("item", k) and k not in state.items]
    after = []
    for k in pool:
        h = state.copy()
        h.add_item(k, float(data.items[k].get("c") or 0))
        after.append(h)
    gains = model.gains(hero, difficulty, PLAN_ROUND, PLAN_ACT, state, after)
    return sorted(zip(pool, (round(g, 1) for g in gains)), key=lambda t: -t[1])


def goal_abilities(plan: Plan, damage) -> list[str]:
    """The chosen abilities the damage model can speak about."""
    if damage is None or not damage.ok:
        return []
    return [key for kind, key in plan.goals if kind == "ability" and damage.has_ability(plan.hero, key)]


def damage_change(plan: Plan, damage, difficulty: int, rnd: int, act: int, base: Holding, after: list[Holding]) -> list[float]:
    """Percent change in damage for each situation: of the chosen abilities if any, else of the hero in total."""
    if damage is None or not damage.ok or not after:
        return [0.0] * len(after)
    built = goal_abilities(plan, damage)
    if not built:
        return damage.total_change(plan.hero, difficulty, rnd, act, base, after)
    per = [damage.ability_change(plan.hero, k, difficulty, rnd, act, base, after) for k in built]
    return [sum(col) / len(col) for col in zip(*per)]



def data_name(data, souv_internal: str) -> str:
    for display, internal in data.internal.items():
        if internal == souv_internal:
            return display
    return label(souv_internal.replace(RELIC, ""))


def goal_choices(model: StateModel, data, hero: str) -> dict[str, tuple[str, str]]:
    """What can be picked for this hero, as label -> goal."""
    out: dict[str, tuple[str, str]] = {}
    if not model.ok:
        return out
    for key in abilities(model, hero):
        out["Ability: " + label(key)] = ("ability", key)
    support = (model.spec.get("support") or {}).get(hero, {})
    souvs = sorted((f[5:] for f in model.spec["features"] if f.startswith("souv:" + RELIC)), key=lambda s: data_name(data, s))
    for s in souvs:
        if support.get("souv:" + s, 0) >= 5:
            out["Souvenir: " + data_name(data, s)] = ("souv", s)
    return out


def parts_of(data, target: str, depth: int = 3) -> set[str]:
    """Every item that is a step toward `target` (its parts, and their parts)."""
    out: set[str] = set()
    if depth <= 0 or target not in data.items:
        return out
    for option in data.items[target].get("rec") or []:
        for part in option:
            if part not in out:
                out.add(part)
                out |= parts_of(data, part, depth - 1)
    return out
