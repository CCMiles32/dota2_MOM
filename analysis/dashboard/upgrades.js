  // ==================== PAGE 4: UPGRADE PLANNER (1–80 POINTS) ====================

  let BT = { max_pts: 80, tracks: [] };

  function __momInitUpgData() {
    BT = DATA.bt || { max_pts: 80, tracks: [] };
  }

  function upgGetActiveData() {
    const sl = curSlice();
    const u = (sl && sl.upg && sl.upg.cw) ? sl.upg : (DATA.slices.all?.upg || null);
    if (!u || !u.cw || !BT.tracks.length) return null;
    const hkey = state.upg.hero || '';
    const hadj = (hkey && u.hadj && u.hadj[hkey]) ? u.hadj[hkey] : null;
    const effCw = BT.tracks.map((tr, ti) => {
      const baseRow = u.cw[ti];
      const hShift = hadj ? Number(hadj[ti] || 0) : 0;
      return tr.cc.map((c, d) => Number(baseRow[d] || 0) + hShift * c);
    });
    const effEmp = (hkey && u.hemp && u.hemp[hkey]) ? u.hemp[hkey] : u.emp;
    return { u, hkey, hadj, effCw, effEmp, base: u.base };
  }

  function solveBlessingDP(effCw, effEmp, baseCurve, minDepths) {
    const maxB = BT.max_pts || 80;
    const nT = BT.tracks.length;
    const NEG = -1e15;
    const dp = Array.from({ length: nT + 1 }, () => new Float64Array(maxB + 1).fill(NEG));
    const ch = Array.from({ length: nT + 1 }, () => new Int8Array(maxB + 1));
    dp[0][0] = 0;

    for (let ti = 0; ti < nT; ti++) {
      const cc = BT.tracks[ti].cc;
      const cw = effCw[ti];
      const lo = minDepths ? Math.max(0, Math.min(8, minDepths[ti] || 0)) : 0;
      for (let b = 0; b <= maxB; b++) {
        const cur = dp[ti][b];
        if (cur <= NEG * 0.5) continue;
        for (let d = lo; d <= 8; d++) {
          const nb = b + cc[d];
          if (nb <= maxB) {
            const cand = cur + cw[d];
            if (cand > dp[ti + 1][nb] + 1e-11) {
              dp[ti + 1][nb] = cand;
              ch[ti + 1][nb] = d;
            }
          }
        }
      }
    }

    const sols = [];
    for (let b = 0; b <= maxB; b++) {
      if (dp[nT][b] <= NEG * 0.5) {
        sols.push({ budget: b, feasible: false, depths: null, raw: null, rel: null, tot: null });
        continue;
      }
      let rem = b;
      const depths = new Array(nT).fill(0);
      for (let ti = nT - 1; ti >= 0; ti--) {
        const d = ch[ti + 1][rem];
        depths[ti] = d;
        rem -= BT.tracks[ti].cc[d];
      }
      const raw = dp[nT][b];
      const rel = raw - Number(effEmp[b] || 0);
      const tot = Number(baseCurve[b] || 0) + rel;
      sols.push({ budget: b, feasible: true, depths, raw, rel, tot });
    }
    return sols;
  }

  function upgMinPinnedPts() {
    return BT.tracks.reduce((acc, tr, ti) => acc + tr.cc[state.upg.pins[ti] || 0], 0);
  }

  function upgMyBuildPts() {
    return BT.tracks.reduce((acc, tr, ti) => acc + tr.cc[state.upg.mine[ti] || 0], 0);
  }

  function upgSetBudget(val) {
    const minP = Math.max(1, upgMinPinnedPts());
    let b = Math.round(Number(val) || 1);
    b = Math.max(minP, Math.min(80, b));
    state.upg.budget = b;
    renderUpgradesPage();
  }

  function upgStepBudget(delta) {
    upgSetBudget((state.upg.budget || 40) + delta);
  }

  function upgSetHero(hkey) {
    state.upg.hero = hkey || '';
    renderUpgradesPage();
  }

  function upgSetMode(mode) {
    state.upg.mode = mode === 'compare' ? 'compare' : 'plan';
    if (state.upg.mode === 'compare' && upgMyBuildPts() === 0) {
      // Seed Compare mode with the current budget's optimal build so users can tweak from a realistic starting point
      const ctx = upgGetActiveData();
      if (ctx) {
        const sols = solveBlessingDP(ctx.effCw, ctx.effEmp, ctx.base, null);
        const s = sols[state.upg.budget];
        if (s && s.feasible) state.upg.mine = s.depths.slice();
      }
    }
    renderUpgradesPage();
  }

  function upgResetPins() {
    state.upg.pins = [0, 0, 0, 0, 0, 0, 0, 0];
    renderUpgradesPage();
  }

  function upgCopyOptimalToMine() {
    const ctx = upgGetActiveData();
    if (!ctx) return;
    const b = Math.max(1, Math.min(80, upgMyBuildPts() || state.upg.budget));
    const sols = solveBlessingDP(ctx.effCw, ctx.effEmp, ctx.base, null);
    if (sols[b] && sols[b].feasible) {
      state.upg.mine = sols[b].depths.slice();
      renderUpgradesPage();
    }
  }

  function upgClearMine() {
    state.upg.mine = [0, 0, 0, 0, 0, 0, 0, 0];
    renderUpgradesPage();
  }

  function upgToggleTableExpand() {
    state.upg.tableExpanded = !state.upg.tableExpanded;
    renderUpgradesTable();
  }

  function upgClickNode(ti, step) {
    if (state.upg.mode === 'compare') {
      const curD = state.upg.mine[ti] || 0;
      const nextD = curD === step ? step - 1 : step;
      const curTot = upgMyBuildPts();
      const deltaC = BT.tracks[ti].cc[nextD] - BT.tracks[ti].cc[curD];
      if (curTot + deltaC > 80) return;
      state.upg.mine[ti] = nextD;
      renderUpgradesPage();
      return;
    }
    // Planner mode: pin minimum depth on track ti (click same pinned node again to unpin)
    const curPin = state.upg.pins[ti] || 0;
    const nextPin = curPin === step ? 0 : step;
    const nextPins = state.upg.pins.slice();
    nextPins[ti] = nextPin;
    const minCost = BT.tracks.reduce((acc, tr, idx) => acc + tr.cc[nextPins[idx] || 0], 0);
    if (minCost > 80) return;
    state.upg.pins = nextPins;
    if (state.upg.budget < minCost) state.upg.budget = Math.max(1, minCost);
    renderUpgradesPage();
  }

  function upgClickTrackClear(ti) {
    if (state.upg.mode === 'compare') {
      state.upg.mine[ti] = 0;
    } else {
      state.upg.pins[ti] = 0;
    }
    renderUpgradesPage();
  }

  function upgDiffSummary(prevDepths, curDepths) {
    if (!prevDepths || !curDepths) return '';
    const adds = [], drops = [];
    for (let ti = 0; ti < BT.tracks.length; ti++) {
      const p = prevDepths[ti], c = curDepths[ti];
      const tr = BT.tracks[ti];
      if (c > p) {
        const gained = tr.nodes.slice(p, c);
        const tag = gained.length === 1 ? `${tr.name} ${c} (${gained[0].n})` : `${tr.name} ${p}→${c}`;
        adds.push(`<span class="text-[var(--success)] font-medium">+${esc(tag)}</span>`);
      } else if (c < p) {
        drops.push(`<span class="text-[var(--error)]">−${esc(tr.name)} ${p}→${c}</span>`);
      }
    }
    return [...adds, ...drops].join(' · ');
  }

  function renderUpgradesPage() {
    const ctx = upgGetActiveData();
    if (!ctx) {
      document.getElementById('upg-board-grid').innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-6 text-center">No blessing upgrade data available in this bundle.</div>';
      return;
    }
    const { u, hkey, hadj, effCw, effEmp, base } = ctx;
    const isCompare = state.upg.mode === 'compare';
    const hasPins = state.upg.pins.some(x => x > 0);

    // Populate Hero Selector
    const allHeroes = (DATA.slices.all?.heroes || []).slice().sort((a, b) => a.name.localeCompare(b.name));
    const selEl = document.getElementById('upg-hero-select');
    selEl.innerHTML = `<option value="">All Heroes (Global)</option>` + allHeroes.map(h =>
      `<option value="${esc(h.key)}" ${h.key === hkey ? 'selected' : ''}>${esc(h.name)}</option>`
    ).join('');

    const hObj = allHeroes.find(h => h.key === hkey);
    document.getElementById('upg-hero-portrait').innerHTML = hObj
      ? heroIcon(hObj.key, 'w-14 h-8 rounded-lg object-cover border border-[var(--border)]', hObj.name)
      : `<div class="w-10 h-8 rounded-lg bg-[var(--background)] border border-[var(--border)] flex items-center justify-center">${uiIcon('cogs', 'w-5 h-5 object-contain') || '<span class="font-mono text-xs font-bold">80</span>'}</div>`;

    setBtnActive(document.getElementById('upg-mode-plan'), !isCompare);
    setBtnActive(document.getElementById('upg-mode-compare'), isCompare);
    document.getElementById('upg-slider-wrap').classList.toggle('hidden', isCompare);
    document.getElementById('upg-compare-banner').classList.toggle('hidden', !isCompare);
    document.getElementById('upg-reset-pins').classList.toggle('hidden', isCompare || !hasPins);
    document.getElementById('upg-copy-opt').classList.toggle('hidden', !isCompare);
    document.getElementById('upg-clear-mine').classList.toggle('hidden', !isCompare);

    const minPinPts = upgMinPinnedPts();
    if (!isCompare && state.upg.budget < Math.max(1, minPinPts)) {
      state.upg.budget = Math.max(1, minPinPts);
    }
    document.getElementById('upg-budget-slider').value = String(state.upg.budget);
    document.getElementById('upg-budget-num').value = String(state.upg.budget);

    const sols = solveBlessingDP(effCw, effEmp, base, isCompare ? null : state.upg.pins);
    const solsUnpinned = hasPins && !isCompare ? solveBlessingDP(effCw, effEmp, base, null) : sols;
    window.__upgLastSols = sols;
    window.__upgLastCtx = ctx;

    const myPts = upgMyBuildPts();
    const activeB = isCompare ? myPts : state.upg.budget;
    const optSol = sols[activeB] && sols[activeB].feasible ? sols[activeB] : null;
    const unpSol = solsUnpinned[activeB] && solsUnpinned[activeB].feasible ? solsUnpinned[activeB] : null;

    let myRaw = 0, myRel = 0, myTot = 0;
    if (isCompare) {
      for (let ti = 0; ti < BT.tracks.length; ti++) myRaw += effCw[ti][state.upg.mine[ti] || 0];
      myRel = myRaw - Number(effEmp[myPts] || 0);
      myTot = Number(base[myPts] || 0) + myRel;
    }

    const scopeTxt = `${hObj ? hObj.name : 'All Heroes (Global)'} · ${curDiffLabel()}`;
    const fbNote = u.fallback_global ? ' (small slice → global prior)' : '';
    const cvInfo = (u.cv && u.cv.full_auc) ? ` · 5-Fold CV AUC ${u.cv.base_auc} → ${u.cv.full_auc}` : '';
    document.getElementById('upg-sub').textContent =
      `${scopeTxt}${fbNote} · ${fmtInt(u.n_m)} 4-player matches (Avg ${u.avg_pts} pts spent, ${u.pct_80}% at 80 max)${cvInfo}`;

    // Compare Mode Banner
    if (isCompare) {
      const respecGain = (optSol ? optSol.rel : 0) - myRel;
      const diffHtml = optSol ? upgDiffSummary(state.upg.mine, optSol.depths) : '';
      document.getElementById('upg-compare-banner').innerHTML = `
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <strong>My Current Build (${myPts} / 80 pts):</strong>
            vs. Avg ${myPts}p Player: <strong class="font-mono" style="color:${myRel>=0?'var(--success)':'var(--error)'}">${fmtWpa(myRel)}</strong>
            ${myPts > 0 && optSol ? ` · Optimal ${myPts}p Build: <strong class="font-mono" style="color:var(--success)">${fmtWpa(optSol.rel)}</strong>` : ''}
          </div>
          ${myPts > 0 && optSol ? `<span class="px-2.5 py-0.5 rounded-full font-mono font-bold" style="background:${respecGain > 0.15 ? 'var(--warning)' : 'var(--success)'};color:var(--background)">${respecGain > 0.15 ? `Respec Gain: ${fmtWpa(respecGain)}` : 'Near-Optimal Build!'}</span>` : ''}
        </div>
        ${myPts > 0 && diffHtml ? `<div class="text-[var(--muted-foreground)]">Suggested Respec at ${myPts} pts: ${diffHtml}</div>` : '<div class="text-[var(--muted-foreground)]">Click nodes below to enter your current upgrades (up to 80 points).</div>'}
      `;
    }

    // KPI Cards
    const kpiRel = isCompare ? myRel : (optSol ? optSol.rel : 0);
    const kpiTot = isCompare ? myTot : (optSol ? optSol.tot : 0);
    const pinCostDelta = (!isCompare && hasPins && optSol && unpSol) ? (optSol.rel - unpSol.rel) : null;
    const activeDepths = isCompare ? state.upg.mine : (optSol ? optSol.depths : [0,0,0,0,0,0,0,0]);
    const keystonesHit = [];
    for (let ti = 0; ti < BT.tracks.length; ti++) {
      const d = activeDepths[ti];
      if (d >= 8) keystonesHit.push(`${BT.tracks[ti].name} K8`);
      else if (d >= 4) keystonesHit.push(`${BT.tracks[ti].name} K4`);
    }
    const kpiCards = [
      {
        label: isCompare ? 'Points Used (My Build)' : 'Selected Point Budget',
        val: `${activeB} / 80`,
        sub: hasPins && !isCompare ? `${minPinPts} pts pinned · ${activeB - minPinPts} pts free` : `${80 - activeB} pts below max cap`,
        col: 'var(--foreground)',
      },
      {
        label: `WPA vs. Avg ${activeB}p Player`,
        val: fmtWpa(kpiRel),
        sub: pinCostDelta != null ? `Pin trade-off: ${fmtWpa(pinCostDelta)} vs. free DP` : 'Same-budget allocation edge',
        col: kpiRel >= 0 ? 'var(--success)' : 'var(--error)',
      },
      {
        label: 'Est. Total WPA vs. 0 pts',
        val: fmtWpa(kpiTot),
        sub: `Baseline ${activeB}p (${fmtWpa(base[activeB] || 0)}) + Allocation`,
        col: 'var(--chart-1)',
      },
      {
        label: 'Keystones Unlocked',
        val: `${keystonesHit.length}`,
        sub: keystonesHit.length ? keystonesHit.join(' · ') : 'Early stat nodes only',
        col: 'var(--warning)',
      },
    ];
    document.getElementById('upg-kpis').innerHTML = kpiCards.map(c => `
      <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-3">
        <div class="text-xs text-[var(--muted-foreground)]">${esc(c.label)}</div>
        <div class="text-lg font-bold font-mono tabular-nums mt-0.5" style="color:${c.col}">${c.val}</div>
        <div class="text-xs text-[var(--muted-foreground)] mt-0.5 truncate" title="${esc(c.sub)}">${esc(c.sub)}</div>
      </div>
    `).join('');

    // Board Header & Legend
    document.getElementById('upg-board-title').textContent = isCompare
      ? `My Build vs. Optimal Respec at ${myPts} Points (${scopeTxt})`
      : `Optimal ${activeB}-Point Blessing Board (${scopeTxt})`;
    document.getElementById('upg-board-hint').textContent = isCompare
      ? 'Click any node to toggle your current build depth on that track. Amber dashed borders show nodes recommended by the optimal respec.'
      : 'Exact DP global optimum. Click any node to pin it as a required minimum (locked tracks stay lit while remaining points re-optimize).';
    document.getElementById('upg-board-legend').innerHTML = isCompare
      ? `<span class="inline-flex items-center gap-1"><span class="w-3 h-3 rounded bg-[var(--success)]/30 border border-[var(--success)]"></span>Kept</span>
         <span class="inline-flex items-center gap-1"><span class="w-3 h-3 rounded bg-[var(--warning)]/20 border border-dashed border-[var(--warning)]"></span>Add in Respec</span>
         <span class="inline-flex items-center gap-1"><span class="w-3 h-3 rounded bg-[var(--error)]/20 border border-[var(--error)]"></span>Drop in Respec</span>`
      : `<span class="inline-flex items-center gap-1"><span class="w-3 h-3 rounded border-2 border-[var(--primary)] bg-[var(--primary)]/20"></span>Optimal</span>
         <span class="inline-flex items-center gap-1"><span class="w-3 h-3 rounded border-2 border-[var(--warning)] bg-[var(--warning)]/20"></span>Pinned</span>
         <span class="inline-flex items-center gap-1"><span class="px-1 rounded text-[10px] font-mono border border-[var(--border)]">K4/K8</span>Keystone</span>`;

    // Render 8-Track Visual Board
    const optDepthsForBoard = optSol ? optSol.depths : [0,0,0,0,0,0,0,0];
    document.getElementById('upg-board-grid').innerHTML = BT.tracks.map((tr, ti) => {
      const curD = isCompare ? (state.upg.mine[ti] || 0) : (optDepthsForBoard[ti] || 0);
      const optD = optDepthsForBoard[ti] || 0;
      const pinD = state.upg.pins[ti] || 0;
      const ptsUsed = tr.cc[curD];
      const trackVal = effCw[ti][curD];
      const hShift10 = hadj ? Number(hadj[ti] || 0) * 10.0 : null;

      const nodesHtml = tr.nodes.map((nd, k) => {
        const s = nd.s;
        const stepDelta = effCw[ti][s] - effCw[ti][s - 1];
        const cumVal = effCw[ti][s];
        const isKs = !!nd.ks;
        const titleTxt = `${tr.name} #${s}: ${nd.n} (${nd.c} pt, cum ${nd.cc}p)\n${nd.d}\nStep rel WPA: ${fmtWpa(stepDelta)} | Cum track rel WPA: ${fmtWpa(cumVal)}`;

        let boxCls = 'bg-[var(--background)] border-[var(--card-border)] text-[var(--muted-foreground)] opacity-60 hover:opacity-100';
        let badgeTag = '';
        if (isCompare) {
          const inMine = s <= curD;
          const inOpt = s <= optD;
          if (inMine && inOpt) {
            boxCls = 'bg-[var(--success)]/15 border-[var(--success)] text-[var(--foreground)] font-medium';
          } else if (inMine && !inOpt) {
            boxCls = 'bg-[var(--error)]/15 border-[var(--error)] text-[var(--foreground)]';
            badgeTag = '<span class="text-[9px] font-mono font-bold text-[var(--error)]">DROP</span>';
          } else if (!inMine && inOpt) {
            boxCls = 'bg-[var(--warning)]/12 border-dashed border-[var(--warning)] text-[var(--foreground)]';
            badgeTag = '<span class="text-[9px] font-mono font-bold text-[var(--warning)]">ADD</span>';
          }
        } else {
          const isLit = s <= curD;
          const isPinned = s <= pinD;
          if (isPinned) {
            boxCls = 'bg-[var(--warning)]/18 border-[var(--warning)] text-[var(--foreground)] font-medium';
            if (s === pinD) badgeTag = '<span class="text-[9px] font-mono font-bold text-[var(--warning)]">PIN</span>';
          } else if (isLit) {
            boxCls = 'bg-[var(--secondary)] border-[var(--primary)] text-[var(--foreground)] font-medium';
          }
        }
        const ksRing = isKs ? 'border-2' : 'border';
        const shortName = nd.n
          .replace('Starting Augment Upgrade', 'Aug Upg')
          .replace('Starting Augment', 'Start Aug')
          .replace('Extra Limited Offer', 'Extra LTO')
          .replace('Extra Shop Slot', '+Shop Slot')
          .replace('Legendary Augments', 'Leg. Augs')
          .replace('Cooldown Reduction', 'CDR -5%')
          .replace('Spell Amplification', 'Spell Amp')
          .replace('Spell Lifesteal', 'Spell LS')
          .replace('Greater Attack Speed', 'Atk Spd %')
          .replace('Greater Swiftness', 'Move Spd %')
          .replace('Magic Resistance', 'Magic Res')
          .replace('Movement Speed', 'Move Spd')
          .replace('Extra Max Life', '+Max Life')
          .replace('Potent Potions', 'Potions')
          .replace('Bigger Discounts', 'Discounts')
          .replace('Cheaper Augments', 'Aug Cost')
          .replace('Cheaper Rerolls', 'Roll Cost')
          .replace('Cheaper Lives', 'Life Cost')
          .replace('More Discounts', '+Discounts')
          .replace('Extra Augments', '+Augments')
          .replace('Starting Gold', 'Start Gold')
          .replace('Attack Damage', 'Atk Dmg')
          .replace('Attack Speed', 'Atk Spd')
          .replace('Attack Range', 'Atk Rng')
          .replace('All Attributes', 'All Stats')
          .replace('Lucky Charm', 'Luck');

        return `
          <button onclick="upgClickNode(${ti}, ${s})" title="${esc(titleTxt)}" class="flex-1 min-w-[92px] rounded-lg px-2 py-1.5 text-left transition cursor-pointer ${ksRing} ${boxCls}">
            <div class="flex items-center justify-between gap-1 text-[10px] font-mono">
              <span class="px-1 rounded bg-[var(--card)] border border-[var(--card-border)] ${isKs ? 'font-bold text-[var(--foreground)]' : ''}">${nd.c}p${s===4?'·K4':(s===8?'·K8':'')}</span>
              ${badgeTag || `<span style="color:${stepDelta>=0?'var(--success)':'var(--error)'}">${stepDelta>=0?'+':''}${stepDelta.toFixed(1)}%</span>`}
            </div>
            <div class="text-[11px] leading-tight truncate mt-1">${esc(shortName)}</div>
          </button>
        `;
      }).join('<span class="text-[var(--border)] self-center text-[10px] select-none">›</span>');

      return `
        <div class="flex items-center gap-2 min-w-[920px] bg-[var(--background)]/50 border border-[var(--card-border)] rounded-lg p-2">
          <div class="w-36 shrink-0 pr-2 border-r border-[var(--card-border)]">
            <div class="flex items-center justify-between gap-1">
              <div class="flex items-center gap-1.5 min-w-0">
                <span class="w-2.5 h-2.5 rounded-full shrink-0" style="background:${esc(tr.color)}"></span>
                <span class="text-xs font-semibold truncate">${esc(tr.name)}</span>
              </div>
              ${(isCompare ? curD > 0 : pinD > 0) ? `<button onclick="upgClickTrackClear(${ti})" class="text-[10px] text-[var(--muted-foreground)] hover:text-[var(--error)] cursor-pointer" title="Reset track">×</button>` : ''}
            </div>
            <div class="flex items-center justify-between text-[11px] font-mono mt-1">
              <span class="text-[var(--foreground)]">${curD}/8 · ${ptsUsed}p</span>
              <span style="color:${trackVal>=0?'var(--success)':'var(--error)'}">${curD > 0 ? fmtWpa(trackVal) : '0.00%'}</span>
            </div>
            ${hShift10 != null && Math.abs(hShift10) >= 0.3 ? `<div class="text-[10px] font-mono mt-0.5" style="color:${hShift10>=0?'var(--chart-2)':'var(--error)'}">Hero ${hShift10>=0?'+':''}${hShift10.toFixed(1)}%/10p</div>` : ''}
          </div>
          <div class="flex items-stretch gap-1 flex-1">${nodesHtml}</div>
        </div>
      `;
    }).join('');

    // Render Progression Curve SVG (1..80) + Next Milestones
    renderUpgradesCurveAndMilestones(sols, effEmp, base, activeB);

    // Render Track Tier Efficiency Table
    document.getElementById('upg-tier-title').textContent = `Track Tier Relative WPA (${scopeTxt})`;
    document.getElementById('upg-tier-hero-th').classList.toggle('hidden', !hadj);
    const tierFmt = (v) => `<span class="font-mono tabular-nums" style="color:${v>=0.25?'var(--success)':(v<=-0.4?'var(--error)':'var(--muted-foreground)')}">${v>=0?'+':''}${v.toFixed(2)}%</span>`;
    document.getElementById('upg-tier-body').innerHTML = u.tracks.map((ts, ti) => {
      const tr = BT.tracks[ti];
      const hShift10 = hadj ? Number(hadj[ti] || 0) * 10.0 : null;
      return `
        <tr>
          <td class="py-1.5 pr-2 font-medium whitespace-nowrap">
            <span class="inline-flex items-center gap-1.5">
              <span class="w-2.5 h-2.5 rounded-full shrink-0" style="background:${esc(tr.color)}"></span>
              <span>${esc(tr.name)}</span>
            </span>
          </td>
          <td class="py-1.5 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${ts.avg_pts}</td>
          <td class="py-1.5 px-1.5 text-right">${tierFmt(ts.tw[0])}</td>
          <td class="py-1.5 px-1.5 text-right">${tierFmt(ts.tw[1])}</td>
          <td class="py-1.5 px-1.5 text-right">${tierFmt(ts.tw[2])}</td>
          <td class="py-1.5 px-1.5 text-right">${tierFmt(ts.tw[3])}</td>
          <td class="py-1.5 pl-1.5 text-right font-mono tabular-nums">
            <strong style="color:${ts.fw>=0?'var(--success)':'var(--error)'}">${ts.fw>=0?'+':''}${ts.fw.toFixed(2)}%</strong>
            <span class="text-[var(--muted-foreground)] text-[10px]">±${ts.fse.toFixed(1)}</span>
          </td>
          ${hadj ? `<td class="py-1.5 pl-1.5 text-right font-mono tabular-nums font-semibold" style="color:${hShift10>=0?'var(--chart-2)':'var(--error)'}">${hShift10>=0?'+':''}${hShift10.toFixed(2)}%</td>` : ''}
        </tr>
      `;
    }).join('');

    // Raw WR by Total Points Spent Context Pills
    const pwr = u.pwr || [];
    document.getElementById('upg-pts-wr-box').innerHTML = pwr.length ? `
      <div class="text-xs font-medium text-[var(--muted-foreground)]">Observed Win Rate by Upgrade Points Spent (${esc(curDiffLabel())}, unadjusted):</div>
      <div class="grid grid-cols-3 sm:grid-cols-5 gap-1.5 text-[11px] font-mono">
        ${pwr.map(r => `
          <div class="bg-[var(--background)] border border-[var(--card-border)] rounded px-2 py-1 flex items-center justify-between gap-1">
            <span class="text-[var(--muted-foreground)]">${esc(r[0])}</span>
            <strong>${r[2]}%</strong>
          </div>
        `).join('')}
      </div>
    ` : '';

    renderUpgradesTable();
  }

  function renderUpgradesCurveAndMilestones(sols, effEmp, base, activeB) {
    const W = 520, H = 205, pad = { l: 44, r: 16, t: 16, b: 28 };
    const feas = sols.filter(s => s.budget >= 1 && s.feasible);
    const wrap = document.getElementById('upg-curve-svg');
    if (!feas.length) {
      wrap.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-6 text-center">No feasible builds for current pins.</div>';
      document.getElementById('upg-milestones-list').innerHTML = '';
      return;
    }
    const maxY = Math.max(4, ...feas.map(s => Math.max(s.tot, s.rel, Number(base[s.budget] || 0))));
    const minY = Math.min(0, ...feas.map(s => Math.min(s.rel, Number(base[s.budget] || 0))));
    const spanY = Math.max(1, maxY - minY);
    const x = (b) => pad.l + ((b - 1) / 79) * (W - pad.l - pad.r);
    const y = (v) => H - pad.b - ((v - minY) / spanY) * (H - pad.t - pad.b);

    const pTot = feas.map((s, i) => `${i===0?'M':'L'}${x(s.budget).toFixed(1)},${y(s.tot).toFixed(1)}`).join(' ');
    const pRel = feas.map((s, i) => `${i===0?'M':'L'}${x(s.budget).toFixed(1)},${y(s.rel).toFixed(1)}`).join(' ');
    const pBase = feas.map((s, i) => `${i===0?'M':'L'}${x(s.budget).toFixed(1)},${y(Number(base[s.budget] || 0)).toFixed(1)}`).join(' ');

    const yTicks = [minY, minY + spanY * 0.5, maxY].map(v => {
      const yy = y(v);
      return `<line x1="${pad.l}" x2="${W-pad.r}" y1="${yy.toFixed(1)}" y2="${yy.toFixed(1)}" stroke="var(--card-border)" stroke-dasharray="3,3" />
              <text x="${pad.l - 5}" y="${(yy + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="var(--muted-foreground)">${v >= 0 ? '+' : ''}${v.toFixed(0)}%</text>`;
    }).join('');
    const xTicks = [1, 10, 20, 30, 40, 50, 60, 70, 80].map(b =>
      `<text x="${x(b).toFixed(1)}" y="${H - 6}" text-anchor="middle" font-size="11" fill="var(--muted-foreground)">${b}</text>`
    ).join('');

    const curS = sols[activeB] && sols[activeB].feasible ? sols[activeB] : null;
    const marker = curS ? `
      <line x1="${x(activeB).toFixed(1)}" x2="${x(activeB).toFixed(1)}" y1="${pad.t}" y2="${H-pad.b}" stroke="var(--warning)" stroke-width="1.5" stroke-dasharray="3,2" />
      <circle cx="${x(activeB).toFixed(1)}" cy="${y(curS.tot).toFixed(1)}" r="4" fill="var(--chart-1)" stroke="var(--background)" stroke-width="1.5" />
      <circle cx="${x(activeB).toFixed(1)}" cy="${y(curS.rel).toFixed(1)}" r="4" fill="var(--success)" stroke="var(--background)" stroke-width="1.5" />
    ` : '';

    // Clickable hit targets every 2 pts (plus 1 and 80)
    const hitRects = feas.map(s => {
      const bx = x(s.budget) - 3;
      return `<rect x="${bx.toFixed(1)}" y="${pad.t}" width="6.2" height="${H - pad.t - pad.b}" fill="transparent" class="cursor-pointer" onclick="upgSetBudget(${s.budget})"><title>${s.budget} pts: Optimal vs Avg ${fmtWpa(s.rel)} | Total vs 0p ${fmtWpa(s.tot)}</title></rect>`;
    }).join('');

    wrap.innerHTML = `
      <div class="flex flex-wrap items-center gap-3 text-[11px] text-[var(--muted-foreground)] mb-1">
        <span class="inline-flex items-center gap-1"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-1)"></span>Optimal Total (vs 0p)</span>
        <span class="inline-flex items-center gap-1"><span class="w-3 h-0.5 inline-block" style="background:var(--success)"></span>Optimal Edge (vs Avg Bp)</span>
        <span class="inline-flex items-center gap-1"><span class="w-3 h-0.5 inline-block border-b border-dashed border-[var(--muted-foreground)]"></span>Avg Player Baseline (vs 0p)</span>
      </div>
      <svg viewBox="0 0 ${W} ${H}" class="w-full h-auto min-w-[300px]">
        ${yTicks}${xTicks}
        <path d="${pBase}" fill="none" stroke="var(--muted-foreground)" stroke-width="1.5" stroke-dasharray="4,3" />
        <path d="${pRel}" fill="none" stroke="var(--success)" stroke-width="2" />
        <path d="${pTot}" fill="none" stroke="var(--chart-1)" stroke-width="2.5" />
        ${marker}
        ${hitRects}
      </svg>
    `;

    // Find upcoming keystone unlocks (K4 or K8) above activeB
    const curD = curS ? curS.depths : [0,0,0,0,0,0,0,0];
    const seenUnlock = new Set();
    const milestones = [];
    for (let b = Math.max(1, activeB + 1); b <= 80; b++) {
      const s = sols[b];
      if (!s || !s.feasible) continue;
      for (let ti = 0; ti < BT.tracks.length; ti++) {
        for (const ks of [4, 8]) {
          const key = `${ti}:${ks}`;
          if (curD[ti] < ks && s.depths[ti] >= ks && !seenUnlock.has(key)) {
            seenUnlock.add(key);
            const nd = BT.tracks[ti].nodes[ks - 1];
            milestones.push({
              b,
              deltaB: b - activeB,
              track: BT.tracks[ti],
              ks,
              nodeName: nd.n,
              rel: s.rel,
              gainVsCur: curS ? (s.tot - curS.tot) : s.tot,
            });
          }
        }
      }
      if (milestones.length >= 5) break;
    }
    const msEl = document.getElementById('upg-milestones-list');
    msEl.innerHTML = milestones.length ? milestones.map(m => `
      <button onclick="upgSetBudget(${m.b})" class="w-full flex items-center justify-between gap-2 text-xs px-2.5 py-1.5 rounded-lg bg-[var(--background)] border border-[var(--card-border)] hover:border-[var(--primary)] cursor-pointer transition text-left">
        <div class="flex items-center gap-2 min-w-0">
          <span class="px-1.5 py-0.5 rounded font-mono font-bold bg-[var(--card)] border border-[var(--border)] shrink-0">${m.b}p <span class="text-[var(--muted-foreground)] font-normal">(+${m.deltaB})</span></span>
          <span class="w-2 h-2 rounded-full shrink-0" style="background:${esc(m.track.color)}"></span>
          <span class="font-medium truncate">${esc(m.track.name)} ${m.ks}/8 — ${esc(m.nodeName)}</span>
        </div>
        <div class="font-mono tabular-nums shrink-0 text-right">
          <span class="font-semibold" style="color:var(--success)">${fmtWpa(m.gainVsCur)}</span>
        </div>
      </button>
    `).join('') : `<div class="text-xs text-[var(--muted-foreground)] py-1">${activeB >= 80 ? 'At maximum 80-point cap — all top keystones for this hero are unlocked.' : 'All major keystones for this profile are already unlocked.'}</div>`;
  }

  function renderUpgradesTable() {
    const sols = window.__upgLastSols || [];
    const ctx = window.__upgLastCtx;
    if (!sols.length || !ctx) return;
    const hObj = (DATA.slices.all?.heroes || []).find(h => h.key === state.upg.hero);
    document.getElementById('upg-table-title').textContent =
      `Complete Optimal Allocation Schedule (Budgets 1–80 · ${hObj ? hObj.name : 'Global'} · ${curDiffLabel()})`;

    const q = (document.getElementById('upg-table-filter')?.value || '').trim().toLowerCase();
    const wrapEl = document.getElementById('upg-schedule-wrap');
    const btnEl = document.getElementById('upg-table-toggle');
    if (state.upg.tableExpanded) {
      wrapEl.classList.remove('max-h-[420px]');
      btnEl.textContent = 'Collapse Scroll';
    } else {
      wrapEl.classList.add('max-h-[420px]');
      btnEl.textContent = 'Show All 80 Rows';
    }

    const activeB = state.upg.mode === 'compare' ? upgMyBuildPts() : state.upg.budget;
    const rows = [];
    let prevFeas = null;
    for (let b = 1; b <= 80; b++) {
      const s = sols[b];
      if (!s || !s.feasible) continue;
      const pills = [];
      const plainParts = [];
      for (let ti = 0; ti < BT.tracks.length; ti++) {
        const d = s.depths[ti];
        if (d > 0) {
          const tr = BT.tracks[ti];
          const c = tr.cc[d];
          plainParts.push(`${tr.name} ${d}/8 ${c}p`);
          pills.push(`<span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[var(--background)] border border-[var(--card-border)] whitespace-nowrap"><span class="w-1.5 h-1.5 rounded-full" style="background:${esc(tr.color)}"></span><strong>${esc(tr.name)}</strong> <span class="font-mono text-[var(--muted-foreground)]">${d}/8 (${c}p)</span></span>`);
        }
      }
      const changeHtml = prevFeas ? upgDiffSummary(prevFeas.depths, s.depths) : upgDiffSummary([0,0,0,0,0,0,0,0], s.depths);
      prevFeas = s;

      if (q) {
        const hay = `${b} ${plainParts.join(' ')}`.toLowerCase();
        if (!hay.includes(q)) continue;
      }

      const sel = b === activeB;
      rows.push(`
        <tr onclick="upgSetMode('plan'); upgSetBudget(${b})" class="cursor-pointer transition ${sel ? 'bg-[var(--secondary)]' : 'hover:bg-[var(--background)]'}">
          <td class="py-1.5 pr-2 font-mono font-bold tabular-nums">${b}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums font-semibold" style="color:${s.rel>=0?'var(--success)':'var(--error)'}">${fmtWpa(s.rel)}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums text-[var(--chart-1)]">${fmtWpa(s.tot)}</td>
          <td class="py-1.5 px-2"><div class="flex flex-wrap gap-1">${pills.join('')}</div></td>
          <td class="py-1.5 pl-2 text-[11px] leading-snug">${changeHtml || '<span class="text-[var(--muted-foreground)]">—</span>'}</td>
        </tr>
      `);
    }
    document.getElementById('upg-schedule-body').innerHTML = rows.length
      ? rows.join('')
      : '<tr><td colspan="5" class="py-6 text-center text-[var(--muted-foreground)]">No budgets match this filter.</td></tr>';
  }

  // Async bootstrap: supports gzip+base64 embedded payload (DecompressionStream) or raw inline JSON
  async function __momDecodePayload() {
    if (window.__MOM_RAW_DATA__) return window.__MOM_RAW_DATA__;
    const gzEl = document.getElementById('mom-data-gz');
    if (gzEl && gzEl.textContent.trim()) {
      const binStr = atob(gzEl.textContent.trim());
      const bytes = new Uint8Array(binStr.length);
      for (let i = 0; i < binStr.length; i++) bytes[i] = binStr.charCodeAt(i);
      const ds = new DecompressionStream('gzip');
      const stream = new Blob([bytes]).stream().pipeThrough(ds);
      const text = await new Response(stream).text();
      return JSON.parse(text);
    }
    throw new Error('No embedded dashboard payload found.');
  }

  (async function __momBootstrap() {
    try {
      const loaded = await __momDecodePayload();
      __momInitCoreData(loaded);
      __momInitSimData();
      __momInitUpgData();
      __momInitItemsData();
      renderDiffFilterBar();
      setStageFilter('all');
      renderAll();
      switchPage('overview');
    } catch (err) {
      const sub = document.getElementById('header-sub');
      if (sub) sub.textContent = 'Dashboard failed to initialize: ' + String(err);
      console.error(err);
    }
  })();
