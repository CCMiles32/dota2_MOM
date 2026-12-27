  // ==================== PAGE 3: SHOP DECISION SIMULATOR ====================

  let SIM_PARAMS = {
    upg_mult: 12.0, ant_mult: 0.1, ant_upg_eff: 0.75, not_aff: 0.04,
    not_aff_rr: 0.2, seen_mult: 0.5, skip_aff: 0.05, disc_pct: 20.0,
    lto_souv_chance: 40.0, lto_shard_chance: 20.0, lto_max_cost_pct: 150.0,
    lto_late_r: 4, lto_late_min_cost: 1200,
    scroll_costs: { '1': 500, '2': 1000, '3': 1600, '4': 2400 },
    gold_wpa_per_100g_by_act: {
      '1': { gold_only: 0.14, gold_and_nw: 0.18 },
      '2': { gold_only: 0.10, gold_and_nw: 0.14 },
      '3': { gold_only: 0.05, gold_and_nw: 0.07 },
    },
  };
  let SIM_CAT = {};
  let SIM_LTO_SHARED = [];
  let SIM_LTO_UPG = {};
  let SIM_SHARED_SCROLLS = [];

  const SIM_BUNDLE_WEIGHTS = [1.0, 0.72, 0.52, 0.38, 0.28, 0.20];
  const SIM_BUY_GOLD_HURDLE_FRAC = 0.35;
  const SIM_MAX_INV_SLOTS = 6;

  function __momInitSimData() {
    SIM_PARAMS = Object.assign({}, SIM_PARAMS, (DATA.sim && DATA.sim.params) || {});
    SIM_CAT = (DATA.sim && DATA.sim.cat) || {};
    SIM_LTO_SHARED = (DATA.sim && DATA.sim.lto_shared) || [];
    SIM_LTO_UPG = (DATA.sim && DATA.sim.lto_upg) || {};
    SIM_SHARED_SCROLLS = (DATA.sim && DATA.sim.shared_scrolls) || [];
  }

  function simScrollCost(level, discPct) {
    const sc = SIM_PARAMS.scroll_costs || { '1': 500, '2': 1000, '3': 1600, '4': 2400 };
    const base = Number(sc[String(level || 2)] || sc['2'] || 1000);
    return Math.round(base * Math.max(0, 1 - (discPct || 0) / 100));
  }

  function simGoldRatesForAct(act) {
    const map = SIM_PARAMS.gold_wpa_per_100g_by_act || {};
    const rec = map[String(act)] || { gold_only: 0.08, gold_and_nw: 0.12 };
    const buyHurdle = SIM_BUY_GOLD_HURDLE_FRAC * Math.max(0.01, Number(rec.gold_only || 0.08));
    const rerollBurn = Math.max(0.02, Number(rec.gold_and_nw || 0.12));
    return { buyHurdle, rerollBurn };
  }

  function simScoreBundleEv(items, buyHurdle) {
    if (!items.length) return { ev: 0, cost: 0 };
    const sorted = items.slice().sort((a, b) => b.wpa - a.wpa);
    let gross = 0, cost = 0;
    for (let i = 0; i < sorted.length; i++) {
      const wMult = i < SIM_BUNDLE_WEIGHTS.length ? SIM_BUNDLE_WEIGHTS[i] : 0.15;
      gross += wMult * sorted[i].wpa;
      cost += sorted[i].cost;
    }
    return { ev: gross - (cost / 100) * buyHurdle, cost };
  }

  function simSolveBestBundle(candidates, gold, maxNewSlots, buyHurdle) {
    const aff = candidates.filter(o => o.cost <= gold && o.wpa > 0).sort((a, b) => b.wpa - a.wpa).slice(0, 10);
    if (!aff.length) return { bundle: [], ev: 0, cost: 0 };
    const limMask = 1 << aff.length;
    let bestEv = 0, bestCost = 0, bestBundle = [];
    for (let mask = 1; mask < limMask; mask++) {
      let cost = 0, slots = 0, valid = true;
      const seen = new Set();
      const chosen = [];
      for (let b = 0; b < aff.length; b++) {
        if (mask & (1 << b)) {
          const o = aff[b];
          if (seen.has(o.idx)) { valid = false; break; }
          seen.add(o.idx);
          cost += o.cost;
          if (cost > gold) { valid = false; break; }
          if (o.consumesSlot) {
            slots += 1;
            if (slots > maxNewSlots) { valid = false; break; }
          }
          chosen.push(o);
        }
      }
      if (!valid) continue;
      const scored = simScoreBundleEv(chosen, buyHurdle);
      if (scored.ev > bestEv + 1e-9) {
        bestEv = scored.ev;
        bestCost = scored.cost;
        bestBundle = chosen;
      }
    }
    return { bundle: bestBundle, ev: bestEv, cost: bestCost };
  }

  function simSequentialWorDrawIndices(probs, k) {
    const n = probs.length;
    const m = Math.min(k, n);
    const w = probs.slice();
    let total = 0;
    for (let i = 0; i < n; i++) total += w[i];
    const picked = [];
    for (let step = 0; step < m; step++) {
      if (total <= 1e-12) {
        for (let i = 0; i < n; i++) {
          if (w[i] >= 0) { picked.push(i); w[i] = -1; break; }
        }
        continue;
      }
      let r = Math.random() * total;
      let chosen = -1;
      for (let i = 0; i < n; i++) {
        if (w[i] <= 0) continue;
        r -= w[i];
        if (r <= 0) { chosen = i; break; }
      }
      if (chosen < 0) {
        for (let i = n - 1; i >= 0; i--) { if (w[i] >= 0) { chosen = i; break; } }
      }
      picked.push(chosen);
      total -= Math.max(0, w[chosen]);
      w[chosen] = -1;
    }
    return picked;
  }

  function simHeroPool(heroKey) {
    return DATA.pools[heroKey] || { pi: [], pa: [], ps: [], pf: [], psc_ab: [], psc_sv: [] };
  }

  function simHeroComponents(heroKey) {
    const pool = simHeroPool(heroKey);
    const comps = new Set();
    for (const idx of [...pool.pi, ...pool.pa]) {
      const rec = SIM_CAT[idx];
      if (rec && rec[2]) rec[2].forEach(c => comps.add(c));
    }
    return Array.from(comps).sort((a, b) => S[a].localeCompare(S[b]));
  }

  function simHeroLtoShared(heroKey) {
    const upg = SIM_LTO_UPG[heroKey] || {};
    const seen = new Set();
    const out = [];
    for (const baseIdx of SIM_LTO_SHARED) {
      const mapped = upg[baseIdx] != null ? upg[baseIdx] : baseIdx;
      if (!seen.has(mapped)) { seen.add(mapped); out.push(mapped); }
    }
    return out;
  }

  function simRoundToAct(r) { return r <= 4 ? 1 : (r <= 9 ? 2 : 3); }

  function simRemainingCost(itemIdx, ownedList, discPct) {
    const rec = SIM_CAT[itemIdx];
    const baseCost = rec ? Number(rec[0] || 0) : 0;
    const comps = rec ? (rec[2] || []) : [];
    const bag = ownedList.slice();
    let credit = 0;
    for (const c of comps) {
      const pos = bag.indexOf(c);
      if (pos >= 0) {
        bag.splice(pos, 1);
        credit += Number((SIM_CAT[c] && SIM_CAT[c][0]) || 0);
      }
    }
    const net = Math.max(0, baseCost - credit);
    return Math.round(net * (1 - (discPct || 0) / 100));
  }

  function simLookupWpa(heroKey, roundNum, kind, itemIdx) {
    const sl = curSlice();
    const allSl = DATA.slices.all;
    const act = simRoundToAct(roundNum);
    const kindIdx = kind === 'card' ? 0 : (kind === 'scroll' ? 1 : (kind === 'lto' ? 2 : 3));
    const kindKey = kind === 'card' ? 'cards' : (kind === 'scroll' ? 'scrolls' : (kind === 'lto' ? 'ltos' : 'comps'));

    const findInScope = (sliceObj, scopeKey) => {
      const hd = sliceObj && sliceObj.hd && sliceObj.hd[heroKey];
      const rows = hd && hd.sc && hd.sc[scopeKey] && hd.sc[scopeKey][kindIdx];
      if (!rows) return null;
      const hit = rows.find(r => r[0] === itemIdx);
      return hit ? hit[3] : null;
    };

    // 0. If this item is a Souvenir (e.g. in the 40% Souvenir LTO slot), evaluate via Hero Souvenir WPA!
    const isSouv = SIM_CAT[itemIdx] && SIM_CAT[itemIdx][3] === 'R';
    if (isSouv) {
      const hdS = sl.hd && sl.hd[heroKey];
      if (hdS && hdS.ssw && hdS.ssw[itemIdx] != null) return [hdS.ssw[itemIdx], 'Hero Souvenir WPA'];
      if (sl.sw_g && sl.sw_g.souvs && sl.sw_g.souvs[itemIdx] != null) return [sl.sw_g.souvs[itemIdx], `${curDiffLabel()} Souvenir WPA`];
      const allHdS = allSl.hd && allSl.hd[heroKey];
      if (allHdS && allHdS.ssw && allHdS.ssw[itemIdx] != null) return [allHdS.ssw[itemIdx], 'All-Diff Hero Souvenir'];
      if (allSl.sw_g && allSl.sw_g.souvs && allSl.sw_g.souvs[itemIdx] != null) return [allSl.sw_g.souvs[itemIdx], 'All-Diff Souvenir'];
    }

    // 1. Unified Hero×Act & Round blend (matches Python shop_simulator.py 60/40 precedence)
    const hd = sl.hd && sl.hd[heroKey];
    const vRnd = findInScope(sl, 'r' + roundNum);
    let vAct = null;
    if ((kind === 'card' || kind === 'lto') && hd && hd.sw && hd.sw[itemIdx] && hd.sw[itemIdx][act] != null) {
      vAct = hd.sw[itemIdx][act];
    } else {
      vAct = findInScope(sl, 'act' + act);
    }
    if (vAct != null && vRnd != null) return [Number((0.60 * vAct + 0.40 * vRnd).toFixed(2)), `Hero × Act ${act} + R${roundNum}`];
    if (vAct != null) return [vAct, `Hero × Act ${act}`];
    if (vRnd != null) return [vRnd, `Hero × R${roundNum}`];
    if ((kind === 'card' || kind === 'lto') && hd && hd.sw && hd.sw[itemIdx] && hd.sw[itemIdx][0] != null) {
      return [hd.sw[itemIdx][0], 'Hero × All'];
    }
    const vAll = findInScope(sl, 'all');
    if (vAll != null) return [vAll, 'Hero × All'];

    // 3. Slice global for this kind
    if (sl.sw_g && sl.sw_g[kindKey] && sl.sw_g[kindKey][itemIdx] != null) {
      return [sl.sw_g[kindKey][itemIdx], `${curDiffLabel()} Global`];
    }
    if (kind === 'lto' && sl.sw_g && sl.sw_g.cards && sl.sw_g.cards[itemIdx] != null) {
      return [sl.sw_g.cards[itemIdx], `${curDiffLabel()} Card Fallback`];
    }

    // 4. All-difficulties fallback (if user filtered to a tiny high difficulty)
    const allHd = allSl.hd && allSl.hd[heroKey];
    if ((kind === 'card' || kind === 'lto') && allHd && allHd.sw && allHd.sw[itemIdx]) {
      const sw = allHd.sw[itemIdx];
      if (sw[act] != null) return [sw[act], `All-Diff Hero × Act ${act}`];
      if (sw[0] != null) return [sw[0], 'All-Diff Hero'];
    }
    if (allSl.sw_g && allSl.sw_g[kindKey] && allSl.sw_g[kindKey][itemIdx] != null) {
      return [allSl.sw_g[kindKey][itemIdx], 'All-Diff Global'];
    }
    return [0.0, 'Unseen Prior'];
  }

  function simGetWeightedPool(heroKey, goldAfter, ownedList, seenPassed, skippedAff, isReroll) {
    const pool = DATA.pools[heroKey] || { pi: [], pa: [] };
    const ownedSet = new Set(ownedList);
    const seenSet = new Set(seenPassed);
    const skipSet = new Set(skippedAff);
    const cands = Array.from(new Set([...pool.pi, ...pool.pa])).filter(i => !ownedSet.has(i));
    if (!cands.length) return { cands: [], probs: [], hasComp: [] };

    const P = SIM_PARAMS;
    const weights = [];
    const hasCompArr = [];
    let wSum = 0;
    for (const itemIdx of cands) {
      const rec = SIM_CAT[itemIdx];
      const isAnt = rec ? !!rec[1] : false;
      const comps = rec ? (rec[2] || []) : [];
      const hasComp = comps.some(c => ownedSet.has(c));
      const effCost = simRemainingCost(itemIdx, ownedList, 0);
      let w = 1.0;
      if (isAnt) w *= P.ant_mult;
      if (hasComp) w *= isAnt ? (P.upg_mult * P.ant_upg_eff) : P.upg_mult;
      if (effCost > goldAfter) w *= (isReroll ? P.not_aff_rr : P.not_aff);
      if (skipSet.has(itemIdx)) w *= P.skip_aff;
      else if (seenSet.has(itemIdx)) w *= P.seen_mult;
      w = Math.max(1e-6, w);
      weights.push(w);
      hasCompArr.push(hasComp);
      wSum += w;
    }
    const probs = weights.map(w => w / wSum);
    return { cands, probs, hasComp: hasCompArr };
  }

  function simDrawWithoutReplacement(cands, probs, k) {
    const avail = cands.map((c, i) => ({ c, w: probs[i] }));
    const picked = [];
    const n = Math.min(k, avail.length);
    for (let step = 0; step < n; step++) {
      let tot = 0;
      for (const a of avail) tot += a.w;
      let r = Math.random() * tot;
      let chosen = avail.length - 1;
      for (let i = 0; i < avail.length; i++) {
        r -= avail[i].w;
        if (r <= 0) { chosen = i; break; }
      }
      picked.push(avail[chosen].c);
      avail.splice(chosen, 1);
    }
    return picked;
  }

  function simSetHero(hk) {
    state.sim.hero = hk;
    state.sim.owned = [];
    state.sim.seenPassed = [];
    state.sim.skippedAff = [];
    simDealRealisticShop(false);
  }

  function simSetRound(r) {
    state.sim.round = r;
    renderSimPage();
  }

  function simSetGold(g) {
    state.sim.gold = Math.max(0, Number(g) || 0);
    const inp = document.getElementById('sim-gold-input');
    if (inp) inp.value = state.sim.gold;
    renderSimBoard();
    renderSimEvaluation();
  }

  function simUpdateParams() {
    state.sim.gold = Math.max(0, Number(document.getElementById('sim-gold-input').value) || 0);
    state.sim.rerollCost = Math.max(0, Number(document.getElementById('sim-reroll-input').value) || 0);
    state.sim.freeRerolls = Number(document.getElementById('sim-free-rerolls').value) || 0;
    renderSimBoard();
    renderSimEvaluation();
  }

  function simSetCols(cols) {
    state.sim.cols = cols === 4 ? 4 : 3;
    while (state.sim.cards.length < state.sim.cols) state.sim.cards.push({ idx: -1, disc: false });
    if (state.sim.cards.length > state.sim.cols) state.sim.cards = state.sim.cards.slice(0, state.sim.cols);
    renderSimBoard();
    renderSimEvaluation();
  }

  function simAddOwned() {
    const sel = document.getElementById('sim-owned-picker');
    const idx = Number(sel.value);
    if (idx >= 0) {
      state.sim.owned.push(idx);
      renderSimOwned();
      renderSimBoard();
      renderSimEvaluation();
    }
  }

  function simRemoveOwned(pos) {
    state.sim.owned.splice(pos, 1);
    renderSimOwned();
    renderSimBoard();
    renderSimEvaluation();
  }

  function simClearOwned() {
    state.sim.owned = [];
    renderSimOwned();
    renderSimBoard();
    renderSimEvaluation();
  }

  function simDealRealisticShop(isInit) {
    const sim = state.sim;
    if (!sim.hero) sim.hero = DATA.slices.all.heroes[0]?.key || '';
    if (!isInit) {
      sim.seenPassed = [];
      sim.skippedAff = [];
    }
    const { cands, probs } = simGetWeightedPool(sim.hero, sim.gold, sim.owned, sim.seenPassed, sim.skippedAff, false);
    const drawn = simDrawWithoutReplacement(cands, probs, sim.cols);
    const discCol = drawn.length ? Math.floor(Math.random() * drawn.length) : -1;
    sim.cards = [];
    for (let i = 0; i < sim.cols; i++) {
      sim.cards.push({ idx: drawn[i] != null ? drawn[i] : -1, disc: i === discCol });
    }
    // Roll LTO using Valve's exact rules: 40% hero souvenir (ps/pf), 20% Shard, 40% hero/shared LTO item within 150% gold cap!
    const pool = simHeroPool(sim.hero);
    const ownedSet = new Set(sim.owned);
    const maxLtoCost = Math.max(1200, sim.gold * (SIM_PARAMS.lto_max_cost_pct / 100));
    const minLtoCost = sim.round >= SIM_PARAMS.lto_late_r ? SIM_PARAMS.lto_late_min_cost : 0;
    const rollU = Math.random() * 100;
    let ltoIdx = -1;
    const heroSouvs = [...(pool.ps || []), ...(pool.pf || [])].filter(i => !ownedSet.has(i));
    const shardIdx = (pool.pi || []).find(i => S[i] === "Aghanim's Shard");
    if (rollU < SIM_PARAMS.lto_souv_chance && heroSouvs.length) {
      ltoIdx = heroSouvs[Math.floor(Math.random() * heroSouvs.length)];
    } else if (rollU < (SIM_PARAMS.lto_souv_chance + SIM_PARAMS.lto_shard_chance) && shardIdx != null && !ownedSet.has(shardIdx)) {
      ltoIdx = shardIdx;
    } else {
      const ltoCands = Array.from(new Set([...simHeroLtoShared(sim.hero), ...pool.pi]))
        .filter(i => !ownedSet.has(i) && !drawn.includes(i));
      const inBudget = ltoCands.filter(i => {
        const c = simRemainingCost(i, sim.owned, SIM_PARAMS.disc_pct);
        return c >= minLtoCost && c <= maxLtoCost;
      });
      const pickFrom = inBudget.length ? inBudget : ltoCands;
      ltoIdx = pickFrom.length ? pickFrom[Math.floor(Math.random() * pickFrom.length)] : -1;
    }
    sim.lto = { idx: ltoIdx, disc: true };

    // Strictly hero-eligible Enchantment Scroll (Valve exact level-weighted scroll cost: 500/1000/1600/2400g)
    const legalScrolls = [...(pool.psc_ab || []), ...(pool.psc_sv || []), ...SIM_SHARED_SCROLLS];
    const lvlU = Math.random() * 100;
    const scrLvl = lvlU < 60 ? 1 : (lvlU < 85 ? 2 : (lvlU < 97.5 ? 3 : 4));
    sim.scroll = {
      idx: legalScrolls.length ? legalScrolls[Math.floor(Math.random() * legalScrolls.length)] : -1,
      level: scrLvl,
      cost: simScrollCost(scrLvl, 0),
    };

    // Strictly hero-eligible Standalone Component (components of hero's pi/pa items)
    const legalComps = simHeroComponents(sim.hero);
    sim.comp = { idx: legalComps.length ? legalComps[Math.floor(Math.random() * legalComps.length)] : -1 };
    sim.initialized = true;
    renderSimPage();
  }

  function simExecuteReroll() {
    const sim = state.sim;
    const cost = sim.freeRerolls > 0 ? 0 : sim.rerollCost;
    if (sim.gold < cost) return;
    // Apply Valve's already-seen (0.5x) and skipped-affordable (0.05x) penalties to passed cards!
    for (const c of sim.cards) {
      if (c.idx >= 0) {
        if (!sim.seenPassed.includes(c.idx)) sim.seenPassed.push(c.idx);
        const eff = simRemainingCost(c.idx, sim.owned, c.disc ? SIM_PARAMS.disc_pct : 0);
        if (eff <= sim.gold && !sim.skippedAff.includes(c.idx)) sim.skippedAff.push(c.idx);
      }
    }
    if (sim.freeRerolls > 0) sim.freeRerolls -= 1;
    else {
      sim.gold -= cost;
      sim.rerollCost += 50;
    }
    const { cands, probs } = simGetWeightedPool(sim.hero, sim.gold, sim.owned, sim.seenPassed, sim.skippedAff, true);
    const drawn = simDrawWithoutReplacement(cands, probs, sim.cols);
    const discCol = drawn.length ? Math.floor(Math.random() * drawn.length) : -1;
    sim.cards = [];
    for (let i = 0; i < sim.cols; i++) {
      sim.cards.push({ idx: drawn[i] != null ? drawn[i] : -1, disc: i === discCol });
    }
    renderSimPage();
  }

  function simClearShop() {
    state.sim.cards = Array.from({ length: state.sim.cols }, () => ({ idx: -1, disc: false }));
    state.sim.lto = { idx: -1, disc: true };
    state.sim.scroll = { idx: -1, level: 2, cost: simScrollCost(2, 0) };
    state.sim.comp = { idx: -1 };
    state.sim.seenPassed = [];
    state.sim.skippedAff = [];
    renderSimPage();
  }

  function simSetCard(slotIdx, itemIdx) {
    if (state.sim.cards[slotIdx]) state.sim.cards[slotIdx].idx = Number(itemIdx);
    renderSimBoard();
    renderSimEvaluation();
  }

  function simToggleDisc(slotIdx) {
    if (state.sim.cards[slotIdx]) state.sim.cards[slotIdx].disc = !state.sim.cards[slotIdx].disc;
    renderSimBoard();
    renderSimEvaluation();
  }

  function simSetBonus(kind, itemIdx) {
    const idx = Number(itemIdx);
    if (kind === 'lto') state.sim.lto.idx = idx;
    else if (kind === 'scroll') state.sim.scroll.idx = idx;
    else if (kind === 'comp') state.sim.comp.idx = idx;
    renderSimBoard();
    renderSimEvaluation();
  }

  function simBuySlot(kind, slotIdx) {
    const sim = state.sim;
    let itemIdx = -1, cost = 0;
    if (kind === 'card' && sim.cards[slotIdx] && sim.cards[slotIdx].idx >= 0) {
      itemIdx = sim.cards[slotIdx].idx;
      cost = simRemainingCost(itemIdx, sim.owned, sim.cards[slotIdx].disc ? SIM_PARAMS.disc_pct : 0);
      if (sim.gold < cost) return;
      sim.gold -= cost;
      // Consume owned components used in this craft + add finished item!
      const comps = (SIM_CAT[itemIdx] && SIM_CAT[itemIdx][2]) || [];
      for (const c of comps) {
        const pos = sim.owned.indexOf(c);
        if (pos >= 0) sim.owned.splice(pos, 1);
      }
      sim.owned.push(itemIdx);
      sim.cards[slotIdx] = { idx: -1, disc: false };
    } else if (kind === 'lto' && sim.lto.idx >= 0) {
      itemIdx = sim.lto.idx;
      cost = simRemainingCost(itemIdx, sim.owned, SIM_PARAMS.disc_pct);
      if (sim.gold < cost) return;
      sim.gold -= cost;
      sim.owned.push(itemIdx);
      sim.lto.idx = -1;
    } else if (kind === 'scroll' && sim.scroll.idx >= 0) {
      cost = sim.scroll.cost || simScrollCost(sim.scroll.level || 2, 0);
      if (sim.gold < cost) return;
      sim.gold -= cost;
      sim.scroll.idx = -1;
    } else if (kind === 'comp' && sim.comp.idx >= 0) {
      itemIdx = sim.comp.idx;
      cost = Number((SIM_CAT[itemIdx] && SIM_CAT[itemIdx][0]) || 0);
      if (sim.gold < cost) return;
      sim.gold -= cost;
      sim.owned.push(itemIdx);
      sim.comp.idx = -1;
    }
    renderSimPage();
  }

  function renderSimPage() {
    const sim = state.sim;
    const allHeroes = DATA.slices.all.heroes.slice().sort((a, b) => a.name.localeCompare(b.name));
    if (!sim.hero && allHeroes.length) sim.hero = allHeroes[0].key;
    const hObj = allHeroes.find(x => x.key === sim.hero) || allHeroes[0];

    const poolMeta = simHeroPool(sim.hero);
    const nSouvPool = (poolMeta.ps || []).length + (poolMeta.pf || []).length;
    const nScrPool = (poolMeta.psc_ab || []).length + (poolMeta.psc_sv || []).length + SIM_SHARED_SCROLLS.length;
    document.getElementById('sim-hero-portrait').innerHTML =
      heroIcon(sim.hero, 'w-16 h-9 rounded-lg object-cover border border-[var(--border)]', hObj?.name || '');
    document.getElementById('sim-sub').textContent =
      `Difficulty: ${curDiffLabel()} · ${hObj ? hObj.name : ''} · R${sim.round} (Act ${simRoundToAct(sim.round)}) · Strict Valve Pool: ${poolMeta.pi.length} Items · ${poolMeta.pa.length} Antiques · ${nSouvPool} Souvenirs · ${nScrPool} Scrolls.`;

    document.getElementById('sim-hero-select').innerHTML = allHeroes.map(h =>
      `<option value="${esc(h.key)}" ${h.key === sim.hero ? 'selected' : ''}>${esc(h.name)} (${h.wr}% WR)</option>`
    ).join('');
    document.getElementById('sim-gold-input').value = sim.gold;
    document.getElementById('sim-reroll-input').value = sim.rerollCost;
    document.getElementById('sim-free-rerolls').value = String(sim.freeRerolls);
    document.getElementById('sim-cols-select').value = String(sim.cols);

    const rounds = [2,3,4,5,6,7,8,9,10,11,12,13,14];
    const bossTag = { 5: ' · Boss', 10: ' · Boss', 14: ' · Final' };
    document.getElementById('sim-round-pills').innerHTML = rounds.map(r => {
      const act = r === sim.round;
      return `<button onclick="simSetRound(${r})" class="px-2.5 py-1 rounded-full text-xs whitespace-nowrap border cursor-pointer ${act ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)] font-semibold' : 'bg-[var(--background)] text-[var(--muted-foreground)] border-[var(--border)] hover:text-[var(--foreground)]'}">R${r}${bossTag[r] || ''}</button>`;
    }).join('');

    renderSimOwned();
    renderSimBoard();
    renderSimEvaluation();
  }

  function renderSimOwned() {
    const sim = state.sim;
    const pool = simHeroPool(sim.hero);
    const prioComps = simHeroComponents(sim.hero);
    const heroItemsAntiques = [...pool.pi, ...pool.pa];
    const heroSouvs = [...(pool.ps || []), ...(pool.pf || [])];
    document.getElementById('sim-owned-picker').innerHTML =
      `<option value="-1">Select hero component, item, or souvenir…</option>` +
      `<optgroup label="Hero Pool Components (12× Upgrade Trigger)">${prioComps.map(i => `<option value="${i}">${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>` +
      `<optgroup label="Hero Core Items &amp; Antiques">${heroItemsAntiques.map(i => `<option value="${i}">${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>` +
      `<optgroup label="Hero Souvenirs (Core &amp; Flex)">${heroSouvs.map(i => `<option value="${i}">★ ${esc(S[i])}</option>`).join('')}</optgroup>`;

    document.getElementById('sim-owned-chips').innerHTML = sim.owned.length ? sim.owned.map((idx, pos) => {
      const isSouv = SIM_CAT[idx] && SIM_CAT[idx][3] === 'R';
      return `
        <span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-[var(--background)] border ${isSouv ? 'border-[var(--warning)]' : 'border-[var(--border)]'} text-xs">
          ${isSouv ? sqIcon(idx, 'w-4 h-4 rounded-sm object-cover shrink-0') : itemIcon(idx, 'w-5 h-4 rounded-sm object-cover shrink-0')}
          <span>${esc(S[idx])}</span>
          <button onclick="simRemoveOwned(${pos})" class="text-[var(--muted-foreground)] hover:text-[var(--error)] font-bold cursor-pointer ml-0.5" title="Remove">×</button>
        </span>
      `;
    }).join('') : '<span class="text-[var(--muted-foreground)]">None yet — add components, items, or souvenirs from this hero\'s pool to credit gold &amp; activate 12× upgrade roll odds.</span>';
  }

  function renderSimBoard() {
    const sim = state.sim;
    const pool = simHeroPool(sim.hero);

    // Strictly ONLY this hero's Valve Core Pool (pi) + Antique Pool (pa)!
    const buildCardSelect = (selectedIdx) =>
      `<option value="-1">— Empty Slot —</option>` +
      `<optgroup label="Hero Core Pool (${pool.pi.length})">${pool.pi.map(i => `<option value="${i}" ${i === selectedIdx ? 'selected' : ''}>${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>` +
      `<optgroup label="Hero Antique Pool (${pool.pa.length})">${pool.pa.map(i => `<option value="${i}" ${i === selectedIdx ? 'selected' : ''}>★ ${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>`;

    // Strictly ONLY this hero's legal LTO pool: Hero Core/Flex Souvenirs (40% LTO chance) + Hero Items/Antiques + Shared LTO items (with hero upgrades)!
    const heroLtoShared = simHeroLtoShared(sim.hero).filter(i => !pool.pi.includes(i) && !pool.pa.includes(i));
    const buildLtoSelect = (selectedIdx) =>
      `<option value="-1">— None —</option>` +
      `<optgroup label="Hero Core Souvenirs (${(pool.ps || []).length})">${(pool.ps || []).map(i => `<option value="${i}" ${i === selectedIdx ? 'selected' : ''}>✦ ${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>` +
      `<optgroup label="Hero Flex Souvenirs (${(pool.pf || []).length})">${(pool.pf || []).map(i => `<option value="${i}" ${i === selectedIdx ? 'selected' : ''}>✦ ${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>` +
      `<optgroup label="Hero Core Items &amp; Antiques">${[...pool.pi, ...pool.pa].map(i => `<option value="${i}" ${i === selectedIdx ? 'selected' : ''}>${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>` +
      `<optgroup label="Shared LTO Pool &amp; Socket Tools">${heroLtoShared.map(i => `<option value="${i}" ${i === selectedIdx ? 'selected' : ''}>${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}</optgroup>`;

    document.getElementById('sim-seen-badge').textContent =
      sim.seenPassed.length ? `Passed this visit: ${sim.seenPassed.length} (0.5×/0.05× weight)` : 'Fresh shop roll';

    document.getElementById('sim-cards-grid').innerHTML = sim.cards.map((c, idx) => {
      const hasItem = c.idx >= 0;
      const effCost = hasItem ? simRemainingCost(c.idx, sim.owned, c.disc ? SIM_PARAMS.disc_pct : 0) : 0;
      const baseCost = hasItem ? Number((SIM_CAT[c.idx] && SIM_CAT[c.idx][0]) || 0) : 0;
      const isAnt = hasItem && SIM_CAT[c.idx] && SIM_CAT[c.idx][1];
      const [wpa, src] = hasItem ? simLookupWpa(sim.hero, sim.round, 'card', c.idx) : [0, ''];
      const aff = hasItem && effCost <= sim.gold;
      const w1k = (hasItem && effCost > 0) ? (wpa / (effCost / 1000)).toFixed(2) : null;
      return `
        <div class="bg-[var(--background)] border ${hasItem && aff && wpa > 0 ? 'border-[var(--success)]' : 'border-[var(--card-border)]'} rounded-lg p-3 space-y-2">
          <div class="flex items-center justify-between gap-2 text-xs">
            <span class="font-semibold text-[var(--muted-foreground)]">Column ${idx + 1}${isAnt ? ' · <span class="text-[var(--warning)]">Antique</span>' : ''}</span>
            <button onclick="simToggleDisc(${idx})" class="px-1.5 py-0.5 rounded border text-xs cursor-pointer ${c.disc ? 'bg-[var(--warning)] text-[var(--background)] border-[var(--warning)] font-semibold' : 'border-[var(--border)] text-[var(--muted-foreground)]'}">
              ${c.disc ? '-20% Off' : 'No Disc'}
            </button>
          </div>
          <div class="flex items-center gap-2">
            ${hasItem ? itemIcon(c.idx, 'w-10 h-7 rounded object-cover border border-[var(--border)] shrink-0') : '<span class="w-10 h-7 rounded border border-dashed border-[var(--border)] shrink-0"></span>'}
            <select onchange="simSetCard(${idx}, this.value)" class="flex-1 min-w-0 bg-[var(--card)] border border-[var(--border)] rounded-lg px-2 py-1 text-xs">
              ${buildCardSelect(c.idx)}
            </select>
          </div>
          ${hasItem ? `
            <div class="flex items-center justify-between gap-2 text-xs pt-1 border-t border-[var(--card-border)]">
              <div class="font-mono tabular-nums">
                <span class="font-semibold ${aff ? 'text-[var(--foreground)]' : 'text-[var(--error)]'}">${fmtInt(effCost)}g</span>
                ${effCost < baseCost ? `<span class="text-[var(--muted-foreground)] line-through ml-1">${fmtInt(baseCost)}g</span>` : ''}
                <span class="block text-xs text-[var(--muted-foreground)]">${esc(src)}</span>
              </div>
              <div class="text-right font-mono tabular-nums">
                <span class="font-bold text-sm" style="color:${wpa >= 0 ? 'var(--success)' : 'var(--error)'}">${fmtWpa(wpa)}</span>
                ${w1k != null ? `<span class="block text-xs text-[var(--muted-foreground)]">${Number(w1k)>0?'+':''}${w1k}/1k</span>` : ''}
              </div>
              <button ${aff ? '' : 'disabled'} onclick="simBuySlot('card', ${idx})" class="px-2.5 py-1 rounded-lg text-xs font-semibold ${aff ? 'bg-[var(--primary)] text-[var(--primary-foreground)] cursor-pointer hover:opacity-90' : 'bg-[var(--card)] text-[var(--muted-foreground)] border border-[var(--border)] opacity-50'}">
                Buy
              </button>
            </div>
          ` : '<div class="text-xs text-[var(--muted-foreground)] pt-1">Empty column — pick an item or Deal Realistic Shop.</div>'}
        </div>
      `;
    }).join('');

    // Bonus slots: LTO, Scroll, Component
    const ltoHas = sim.lto.idx >= 0;
    const ltoIsSouv = ltoHas && SIM_CAT[sim.lto.idx] && SIM_CAT[sim.lto.idx][3] === 'R';
    const ltoCost = ltoHas ? simRemainingCost(sim.lto.idx, sim.owned, SIM_PARAMS.disc_pct) : 0;
    const [ltoWpa] = ltoHas ? simLookupWpa(sim.hero, sim.round, 'lto', sim.lto.idx) : [0, ''];
    const ltoAff = ltoHas && ltoCost <= sim.gold;

    const scrHas = sim.scroll.idx >= 0;
    const scrCost = sim.scroll.cost || simScrollCost(sim.scroll.level || 2, 0);
    const [scrWpa] = scrHas ? simLookupWpa(sim.hero, sim.round, 'scroll', sim.scroll.idx) : [0, ''];
    const scrAff = scrHas && scrCost <= sim.gold;

    const cmpHas = sim.comp.idx >= 0;
    const cmpCost = cmpHas ? Number((SIM_CAT[sim.comp.idx] && SIM_CAT[sim.comp.idx][0]) || 0) : 0;
    const [cmpWpa] = cmpHas ? simLookupWpa(sim.hero, sim.round, 'comp', sim.comp.idx) : [0, ''];
    const cmpAff = cmpHas && cmpCost <= sim.gold;

    const legalComps = simHeroComponents(sim.hero);

    document.getElementById('sim-bonus-grid').innerHTML = `
      <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-2 text-xs">
        <div class="font-semibold text-[var(--warning)]">Limited-Time Offer (-20%)${ltoIsSouv ? ' · Souvenir' : ''}</div>
        <div class="flex items-center gap-1.5">
          ${ltoHas ? (ltoIsSouv ? sqIcon(sim.lto.idx, 'w-6 h-6 rounded object-cover border border-[var(--warning)] shrink-0') : itemIcon(sim.lto.idx, 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0')) : ''}
          <select onchange="simSetBonus('lto', this.value)" class="flex-1 min-w-0 bg-[var(--card)] border border-[var(--border)] rounded px-1.5 py-1 text-xs">
            ${buildLtoSelect(sim.lto.idx)}
          </select>
        </div>
        ${ltoHas ? `<div class="flex items-center justify-between font-mono"><span>${fmtInt(ltoCost)}g</span><span class="font-semibold" style="color:${ltoWpa>=0?'var(--success)':'var(--error)'}">${fmtWpa(ltoWpa)}</span><button ${ltoAff?'':'disabled'} onclick="simBuySlot('lto',0)" class="px-2 py-0.5 rounded ${ltoAff?'bg-[var(--primary)] text-[var(--primary-foreground)] cursor-pointer':'opacity-40 border border-[var(--border)]'}">Buy</button></div>` : ''}
      </div>

      <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-2 text-xs">
        <div class="font-semibold text-[var(--chart-5)]">Enchantment Scroll (Hero Pool)</div>
        <div class="flex items-center gap-1.5">
          ${scrHas ? sqIcon(sim.scroll.idx, 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0') : ''}
          <select onchange="simSetBonus('scroll', this.value)" class="flex-1 min-w-0 bg-[var(--card)] border border-[var(--border)] rounded px-1.5 py-1 text-xs">
            <option value="-1">— None —</option>
            <optgroup label="Hero Ability Scrolls (${(pool.psc_ab || []).length})">${(pool.psc_ab || []).map(i => `<option value="${i}" ${i === sim.scroll.idx ? 'selected' : ''}>${esc(S[i])}</option>`).join('')}</optgroup>
            <optgroup label="Hero Souvenir Scrolls (${(pool.psc_sv || []).length})">${(pool.psc_sv || []).map(i => `<option value="${i}" ${i === sim.scroll.idx ? 'selected' : ''}>✦ ${esc(S[i])}</option>`).join('')}</optgroup>
            <optgroup label="Shared Item / Support Scrolls (${SIM_SHARED_SCROLLS.length})">${SIM_SHARED_SCROLLS.map(i => `<option value="${i}" ${i === sim.scroll.idx ? 'selected' : ''}>${esc(S[i])}</option>`).join('')}</optgroup>
          </select>
        </div>
        ${scrHas ? `<div class="flex items-center justify-between font-mono"><span>~${scrCost}g</span><span class="font-semibold" style="color:${scrWpa>=0?'var(--success)':'var(--error)'}">${fmtWpa(scrWpa)}</span><button ${scrAff?'':'disabled'} onclick="simBuySlot('scroll',0)" class="px-2 py-0.5 rounded ${scrAff?'bg-[var(--primary)] text-[var(--primary-foreground)] cursor-pointer':'opacity-40 border border-[var(--border)]'}">Buy</button></div>` : ''}
      </div>

      <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-2 text-xs">
        <div class="font-semibold text-[var(--chart-1)]">Standalone Component (Hero Pool)</div>
        <div class="flex items-center gap-1.5">
          ${cmpHas ? itemIcon(sim.comp.idx, 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0') : ''}
          <select onchange="simSetBonus('comp', this.value)" class="flex-1 min-w-0 bg-[var(--card)] border border-[var(--border)] rounded px-1.5 py-1 text-xs">
            <option value="-1">— None —</option>
            ${legalComps.map(i => `<option value="${i}" ${i === sim.comp.idx ? 'selected' : ''}>${esc(S[i])} (${(SIM_CAT[i]?.[0])||0}g)</option>`).join('')}
          </select>
        </div>
        ${cmpHas ? `<div class="flex items-center justify-between font-mono"><span>${fmtInt(cmpCost)}g</span><span class="font-semibold" style="color:${cmpWpa>=0?'var(--success)':'var(--error)'}">${fmtWpa(cmpWpa)}</span><button ${cmpAff?'':'disabled'} onclick="simBuySlot('comp',0)" class="px-2 py-0.5 rounded ${cmpAff?'bg-[var(--primary)] text-[var(--primary-foreground)] cursor-pointer':'opacity-40 border border-[var(--border)]'}">Buy</button></div>` : ''}
      </div>
    `;
  }

  function renderSimEvaluation() {
    const sim = state.sim;
    const act = simRoundToAct(sim.round);
    const { buyHurdle, rerollBurn } = simGoldRatesForAct(act);
    const ownedSet = new Set(sim.owned);
    const freeInvSlots = Math.max(1, SIM_MAX_INV_SLOTS - sim.owned.length);
    const itemNeedsSlot = (itemIdx, kind) => {
      if (kind !== 'card' && kind !== 'lto') return false;
      const comps = (SIM_CAT[itemIdx] && SIM_CAT[itemIdx][2]) || [];
      return !comps.some(c => ownedSet.has(c));
    };

    // 1. Collect and score all current offers
    const offers = [];
    sim.cards.forEach((c, idx) => {
      if (c.idx >= 0) {
        const cost = simRemainingCost(c.idx, sim.owned, c.disc ? SIM_PARAMS.disc_pct : 0);
        const [wpa, src] = simLookupWpa(sim.hero, sim.round, 'card', c.idx);
        offers.push({ kind: 'card', label: `Col ${idx + 1}`, idx: c.idx, cost, wpa, src, aff: cost <= sim.gold, sq: false, consumesSlot: itemNeedsSlot(c.idx, 'card') });
      }
    });
    if (sim.lto.idx >= 0) {
      const cost = simRemainingCost(sim.lto.idx, sim.owned, SIM_PARAMS.disc_pct);
      const [wpa, src] = simLookupWpa(sim.hero, sim.round, 'lto', sim.lto.idx);
      const isSouv = SIM_CAT[sim.lto.idx] && SIM_CAT[sim.lto.idx][3] === 'R';
      offers.push({ kind: 'lto', label: isSouv ? 'LTO Souvenir -20%' : 'LTO -20%', idx: sim.lto.idx, cost, wpa, src, aff: cost <= sim.gold, sq: !!isSouv, consumesSlot: !isSouv && itemNeedsSlot(sim.lto.idx, 'lto') });
    }
    if (sim.scroll.idx >= 0) {
      const cost = sim.scroll.cost || simScrollCost(sim.scroll.level || 2, 0);
      const [wpa, src] = simLookupWpa(sim.hero, sim.round, 'scroll', sim.scroll.idx);
      offers.push({ kind: 'scroll', label: `Scroll Lv${sim.scroll.level || 2}`, idx: sim.scroll.idx, cost, wpa, src, aff: cost <= sim.gold, sq: true, consumesSlot: false });
    }
    if (sim.comp.idx >= 0) {
      const cost = Number((SIM_CAT[sim.comp.idx] && SIM_CAT[sim.comp.idx][0]) || 0);
      const [wpa, src] = simLookupWpa(sim.hero, sim.round, 'comp', sim.comp.idx);
      offers.push({ kind: 'comp', label: 'Comp', idx: sim.comp.idx, cost, wpa, src, aff: cost <= sim.gold, sq: false, consumesSlot: true });
    }

    offers.sort((a, b) => (b.aff - a.aff) || (b.wpa - a.wpa));
    const affPos = offers.filter(o => o.aff && o.wpa > 0);

    // 2. Diminishing-returns, slot-constrained optimal BUY bundle with symmetric empirical gold hurdle
    const primary = affPos.filter(o => o.kind !== 'comp');
    const candBundle = primary.length ? primary : affPos;
    const buySol = simSolveBestBundle(candBundle, sim.gold, freeInvSlots, buyHurdle);
    let bestBundle = buySol.bundle;
    let bestBundleWpa = buySol.ev;
    let bestBundleCost = buySol.cost;

    // 3. Apples-to-apples 1,500-draw Monte Carlo Reroll EV (multi-item bundles + sequential free-reroll stopping + exact WOR)
    const rrCost = sim.freeRerolls > 0 ? 0 : sim.rerollCost;
    const canReroll = sim.gold >= rrCost;
    const nextSeen = Array.from(new Set([...sim.seenPassed, ...offers.filter(o => o.kind === 'card').map(o => o.idx)]));
    const nextSkip = Array.from(new Set([...sim.skippedAff, ...offers.filter(o => o.kind === 'card' && o.aff).map(o => o.idx)]));

    let rerollEv = 0, probBeats = 0, goldPen = 0, targets = [];
    const boughtCards = bestBundle.filter(o => o.kind === 'card');
    const goldLeftAfterBuy = sim.gold - bestBundleCost;

    if (canReroll || (boughtCards.length && goldLeftAfterBuy >= 500)) {
      const goldAfter = sim.gold - rrCost;
      const { cands, probs, hasComp } = simGetWeightedPool(sim.hero, Math.max(0, goldAfter), sim.owned, nextSeen, nextSkip, true);
      if (cands.length) {
        const kCols = Math.min(sim.cols, cands.length);
        const cWpa = cands.map(idx => simLookupWpa(sim.hero, sim.round, 'card', idx)[0]);
        const cCost = cands.map(idx => simRemainingCost(idx, sim.owned, 0));
        const cSlot = cands.map(idx => itemNeedsSlot(idx, 'card'));
        const discMult = 1 - SIM_PARAMS.disc_pct / 100;

        // Replacement-card continuation value on BUY when a card slot opens with leftover gold
        if (boughtCards.length && goldLeftAfterBuy >= 500) {
          const remSlotsAfterBuy = Math.max(1, freeInvSlots - boughtCards.length);
          if (remSlotsAfterBuy > 0) {
            let repSum = 0;
            for (let i = 0; i < cands.length; i++) {
              if (cCost[i] <= goldLeftAfterBuy && cWpa[i] > 0) {
                repSum += probs[i] * Math.max(0, 0.72 * cWpa[i] - (cCost[i] / 100) * buyHurdle);
              }
            }
            bestBundleWpa += repSum * Math.min(2, boughtCards.length) * 0.5;
          }
        }

        if (canReroll) {
          const N_MC = 1500;
          const rollEvs = new Float64Array(N_MC);
          const hitCounts = new Int32Array(cands.length);
          goldPen = (rrCost / 100) * rerollBurn;
          const threshold = Math.max(bestBundleWpa, 0.01);
          let beats = 0;

          for (let s = 0; s < N_MC; s++) {
            const picked = simSequentialWorDrawIndices(probs, kCols);
            const discJ = Math.floor(Math.random() * picked.length);
            const rollOpts = [];
            for (let j = 0; j < picked.length; j++) {
              const ci = picked[j];
              hitCounts[ci] += 1;
              const cost = cCost[ci] * (j === discJ ? discMult : 1.0);
              if (cost <= goldAfter && cWpa[ci] > 0) {
                rollOpts.push({ idx: cands[ci], cost, wpa: cWpa[ci], consumesSlot: cSlot[ci] });
              }
            }
            const rollSol = simSolveBestBundle(rollOpts, goldAfter, freeInvSlots, buyHurdle);
            rollEvs[s] = rollSol.ev;
            if ((rollSol.ev - goldPen) > threshold) beats++;
          }

          // Sequential optimal stopping across chained FREE rerolls (up to 3 rolls)
          const nFreeChain = sim.freeRerolls > 0 ? Math.min(sim.freeRerolls, 3) : 1;
          let sumEv = 0;
          for (let s = 0; s < N_MC; s++) sumEv += rollEvs[s];
          let vCont = sumEv / N_MC;
          for (let step = 1; step < nFreeChain; step++) {
            let sMax = 0;
            for (let s = 0; s < N_MC; s++) sMax += Math.max(rollEvs[s], vCont);
            vCont = sMax / N_MC;
          }

          rerollEv = vCont - goldPen;
          probBeats = (100 * beats) / N_MC;

          // Exact empirical without-replacement hit probabilities from MC draws (fixes with-replacement bias!)
          targets = cands
            .map((idx, i) => ({
              idx,
              pHit: (100 * hitCounts[i]) / N_MC,
              wpa: cWpa[i],
              cost: cCost[i],
              upg: hasComp[i],
              score: (hitCounts[i] / N_MC) * Math.max(cWpa[i], 0.01),
            }))
            .filter(t => t.cost <= goldAfter && t.pHit > 0)
            .sort((a, b) => b.score - a.score)
            .slice(0, 7);
        }
      }
    }

    // 4. Pinning Check
    const unaffHigh = offers.filter(o => !o.aff && o.kind === 'card' && o.wpa > 0.5);
    const mdSlice = curSlice().md || [];
    const pinRow = mdSlice.find(r => r.decision === 'Pin Card' && r.act === act);
    const pinPen = pinRow ? pinRow.wpa_pct : -0.5;

    // 5. Verdict Banner
    let verdict = 'PASS / SAVE GOLD', vColor = 'var(--muted-foreground)', vBorder = 'var(--border)', detail = '';
    if (bestBundleWpa > Math.max(rerollEv, 0.05)) {
      verdict = 'BUY';
      vColor = 'var(--success)';
      vBorder = 'var(--success)';
      detail = `Optimal bundle adds <strong>${fmtWpa(bestBundleWpa)}</strong> WPA for <strong>${fmtInt(bestBundleCost)}g</strong> (${fmtInt(sim.gold - bestBundleCost)}g left).`;
    } else if (canReroll && rerollEv > Math.max(bestBundleWpa, 0.05)) {
      verdict = rrCost === 0 ? 'FREE REROLL' : 'REROLL';
      vColor = 'var(--warning)';
      vBorder = 'var(--warning)';
      detail = `Expected net roll EV <strong>${fmtWpa(rerollEv)}</strong> WPA (<strong>${probBeats.toFixed(0)}%</strong> chance to beat current best, cost ${rrCost}g).`;
    } else {
      detail = 'No positive-WPA affordable buys and reroll EV does not justify spending gold.';
    }

    const vCard = document.getElementById('sim-verdict-card');
    vCard.style.borderColor = vBorder;
    vCard.innerHTML = `
      <div class="flex items-center justify-between gap-2">
        <span class="text-xs font-semibold uppercase tracking-wider text-[var(--muted-foreground)]">Recommended Action</span>
        <span class="px-2.5 py-0.5 rounded-full text-xs font-bold font-mono" style="background:${vColor};color:var(--background)">${verdict}</span>
      </div>
      <div class="text-sm">${detail}</div>
      ${bestBundle.length ? `
        <div class="space-y-1.5 pt-2 border-t border-[var(--card-border)]">
          <div class="text-xs font-medium text-[var(--muted-foreground)]">Best Gold-Constrained Buy Bundle:</div>
          ${bestBundle.map(o => `
            <div class="flex items-center justify-between gap-2 text-xs bg-[var(--background)] border border-[var(--card-border)] rounded-lg px-2.5 py-1.5">
              <div class="flex items-center gap-2 min-w-0">
                ${o.sq ? sqIcon(o.idx, 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0') : itemIcon(o.idx, 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0')}
                <span class="font-semibold truncate">${esc(S[o.idx])}</span>
                <span class="text-[var(--muted-foreground)] shrink-0">(${o.label})</span>
              </div>
              <div class="font-mono tabular-nums shrink-0">
                <span class="text-[var(--muted-foreground)] mr-2">${fmtInt(o.cost)}g</span>
                <span class="font-bold" style="color:var(--success)">${fmtWpa(o.wpa)}</span>
              </div>
            </div>
          `).join('')}
        </div>
      ` : ''}
    `;

    // 6. Monte Carlo EV Card
    document.getElementById('sim-mc-box').innerHTML = canReroll ? `
      <div class="grid grid-cols-3 gap-2 text-xs">
        <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2">
          <div class="text-[var(--muted-foreground)]">Net Reroll EV</div>
          <div class="text-base font-bold font-mono tabular-nums" style="color:${rerollEv>=0?'var(--success)':'var(--error)'}">${fmtWpa(rerollEv)}</div>
        </div>
        <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2">
          <div class="text-[var(--muted-foreground)]">Beats Current</div>
          <div class="text-base font-bold font-mono tabular-nums">${probBeats.toFixed(0)}%</div>
        </div>
        <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2">
          <div class="text-[var(--muted-foreground)]">Cost / Penalty</div>
          <div class="text-base font-bold font-mono tabular-nums">${rrCost}g <span class="text-xs font-normal text-[var(--muted-foreground)]">(-${goldPen.toFixed(2)}%)</span></div>
        </div>
      </div>
      <div class="space-y-1">
        <div class="text-xs font-medium text-[var(--muted-foreground)]">Top Affordable Pool Targets on Next Roll:</div>
        ${targets.length ? targets.map(t => `
          <div class="flex items-center justify-between gap-2 text-xs py-1 border-b border-[var(--card-border)] last:border-0">
            <div class="flex items-center gap-2 min-w-0">
              ${itemIcon(t.idx, 'w-6 h-4 rounded-sm object-cover border border-[var(--border)] shrink-0')}
              <span class="font-medium truncate">${esc(S[t.idx])}</span>
              ${t.upg ? '<span class="px-1.5 py-0.5 rounded text-xs font-semibold bg-[var(--background)] border border-[var(--warning)] text-[var(--warning)] shrink-0">12× UPG</span>' : ''}
            </div>
            <div class="flex items-center gap-2 font-mono tabular-nums shrink-0">
              <span class="text-[var(--muted-foreground)]">${t.pHit.toFixed(0)}%</span>
              <span class="text-[var(--muted-foreground)]">${fmtInt(t.cost)}g</span>
              <span class="font-semibold w-14 text-right" style="color:${t.wpa>=0?'var(--success)':'var(--error)'}">${fmtWpa(t.wpa)}</span>
            </div>
          </div>
        `).join('') : '<div class="text-xs text-[var(--muted-foreground)]">No affordable pool items remaining after reroll cost.</div>'}
      </div>
    ` : '<div class="text-xs text-[var(--muted-foreground)]">Not enough gold to reroll.</div>';

    // 7. Pinning Trap Check
    const pinCard = document.getElementById('sim-pin-card');
    if (unaffHigh.length) {
      const topU = unaffHigh[0];
      const netPin = topU.wpa + Math.min(0, pinPen);
      const recPin = netPin > 1.0 && sim.cols >= 4;
      pinCard.innerHTML = `
        <div class="flex items-center justify-between gap-2">
          <h3 class="text-sm font-semibold">Pinning Trap Check</h3>
          <span class="px-2 py-0.5 rounded text-xs font-semibold border" style="color:${recPin?'var(--success)':'var(--error)'};border-color:${recPin?'var(--success)':'var(--error)'}">${recPin ? 'WORTH PINNING' : 'SLOT-LOCK TRAP'}</span>
        </div>
        <div class="flex items-center gap-2 text-xs">
          ${itemIcon(topU.idx, 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0')}
          <span><strong>${esc(S[topU.idx])}</strong> (${fmtWpa(topU.wpa)} WPA, short <strong>${fmtInt(topU.cost - sim.gold)}g</strong>). Empirical Act ${act} Pinning WPA is <strong style="color:${pinPen>=0?'var(--success)':'var(--error)'}">${fmtWpa(pinPen)}</strong>${sim.cols < 4 ? ' — with only 3 columns, locking a slot costs too much future roll EV.' : '.'}</span>
        </div>
      `;
    } else {
      pinCard.innerHTML = `
        <h3 class="text-sm font-semibold">Pinning Trap Check</h3>
        <div class="text-xs text-[var(--muted-foreground)]">No high-WPA unaffordable cards to pin. Empirical Act ${act} Pinning WPA: <strong class="font-mono" style="color:${pinPen>=0?'var(--success)':'var(--error)'}">${fmtWpa(pinPen)}</strong>.</div>
      `;
    }

    // 8. Ranked Current Shop Offers
    document.getElementById('sim-ranked-list').innerHTML = offers.length ? offers.map(o => `
      <div class="flex items-center justify-between gap-2 text-xs py-1 border-b border-[var(--card-border)] last:border-0 ${o.aff ? '' : 'opacity-65'}">
        <div class="flex items-center gap-2 min-w-0">
          ${o.sq ? sqIcon(o.idx, 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0') : itemIcon(o.idx, 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0')}
          <div class="min-w-0">
            <div class="font-medium truncate">${esc(S[o.idx])} <span class="text-[var(--muted-foreground)] font-normal">· ${o.label}</span></div>
            <div class="text-xs text-[var(--muted-foreground)]">${esc(o.src)}</div>
          </div>
        </div>
        <div class="flex items-center gap-2 font-mono tabular-nums shrink-0">
          <span class="${o.aff ? 'text-[var(--foreground)]' : 'text-[var(--error)]'}">${fmtInt(o.cost)}g</span>
          <span class="font-semibold w-16 text-right" style="color:${o.wpa>=0?'var(--success)':'var(--error)'}">${fmtWpa(o.wpa)}</span>
        </div>
      </div>
    `).join('') : '<div class="text-xs text-[var(--muted-foreground)] py-2">Add items to your shop or click Deal Realistic Shop.</div>';
  }

