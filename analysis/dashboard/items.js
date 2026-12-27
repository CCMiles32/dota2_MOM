  // ==================== PAGE 5: ITEMS, COSTS & ANTIQUE CRAFTING GUIDE ====================

  let IC_ITEMS = {};
  let IC_RULES = {};
  let IC_LIST = [];
  let IC_ANTIQUES = [];
  let IC_SIDX_TO_KEY = {};
  let IC_HERO_CACHE = {};

  function __momInitItemsData() {
    const ic = DATA.IC || {};
    IC_ITEMS = ic.items || {};
    IC_RULES = ic.rules || {};
    IC_LIST = Object.values(IC_ITEMS);
    IC_ANTIQUES = IC_LIST.filter(x => x.ant);
    IC_SIDX_TO_KEY = {};
    IC_HERO_CACHE = {};

    for (const it of IC_LIST) {
      for (const sIdx of (it.rs || [])) {
        if (IC_SIDX_TO_KEY[sIdx] == null || it.ant) IC_SIDX_TO_KEY[sIdx] = it.k;
      }
    }
    // Fallback string-table match by lowercase pretty name
    const nameToKey = {};
    for (const it of IC_LIST) nameToKey[it.n.toLowerCase()] = it.k;
    for (let i = 0; i < S.length; i++) {
      if (IC_SIDX_TO_KEY[i] == null) {
        const k = nameToKey[String(S[i] || '').toLowerCase()];
        if (k) IC_SIDX_TO_KEY[i] = k;
      }
    }

    if (!IC_ITEMS[state.items.selected]) {
      state.items.selected = IC_ANTIQUES[0]?.k || IC_LIST[0]?.k || '';
    }
    const hdrIcon = document.getElementById('items-header-icon');
    if (hdrIcon) {
      hdrIcon.className = 'w-10 h-10 rounded-lg bg-[#1e293b] border border-[var(--warning)]/60 flex items-center justify-center shrink-0 shadow-sm';
      hdrIcon.innerHTML = uiIcon('antique', 'w-6 h-6 object-contain', 'Antiques') || '<span class="font-mono text-xs font-bold text-[var(--warning)]">ANT</span>';
    }
  }

  function icIcon(it, cls = 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0') {
    if (!it) return '';
    return iconImg(it.img, cls, it.n, it.n);
  }

  function icHeroName(hk) {
    const h = (DATA.slices.all?.heroes || []).find(x => x.key === hk);
    if (h) return h.name;
    return String(hk || '').replace(/^npc_dota_hero_/, '').replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
  }

  function icHeroReachable(heroKey) {
    if (!heroKey) return null;
    if (IC_HERO_CACHE[heroKey]) return IC_HERO_CACHE[heroKey];
    const antSet = new Set();
    const coreSet = new Set();
    const ltoSet = new Set();
    for (const it of IC_LIST) {
      if (it.ant && (it.h || []).includes(heroKey)) antSet.add(it.k);
      if (it.core && (it.h || []).includes(heroKey)) coreSet.add(it.k);
      if (it.lto || it.tool) ltoSet.add(it.k);
      if ((it.lu || []).some(u => (u.heroes || []).includes(heroKey))) ltoSet.add(it.k);
    }
    const allSet = new Set([...antSet, ...coreSet, ...ltoSet]);
    const queue = Array.from(allSet);
    while (queue.length) {
      const cur = queue.pop();
      const it = IC_ITEMS[cur];
      if (!it || !it.rec) continue;
      for (const variant of it.rec) {
        for (const ck of variant) {
          if (!allSet.has(ck) && IC_ITEMS[ck]) {
            allSet.add(ck);
            queue.push(ck);
          }
        }
      }
    }
    const res = { antSet, coreSet, ltoSet, allSet };
    IC_HERO_CACHE[heroKey] = res;
    return res;
  }

  function icLookupWpa(it, heroKey) {
    if (!it || !it.rs || !it.rs.length) return null;
    const sl = curSlice();
    const rsSet = new Set(it.rs);

    if (heroKey && sl.hd && sl.hd[heroKey] && sl.hd[heroKey].sc && sl.hd[heroKey].sc.all) {
      const bucket = sl.hd[heroKey].sc.all;
      // Search cards (0), ltos (2), components (3)
      for (const bIdx of [0, 2, 3]) {
        const rows = bucket[bIdx] || [];
        for (const r of rows) {
          if (rsSet.has(r[0])) {
            return { wpa: r[3], o: r[1], br: r[2], wd: r[7], wr: r[6], src: icHeroName(heroKey) };
          }
        }
      }
      // Fallback to hero sw table
      const sw = sl.hd[heroKey].sw || {};
      for (const sIdx of it.rs) {
        if (sw[sIdx] && sw[sIdx][0] != null) {
          return { wpa: sw[sIdx][0], o: null, br: null, wd: null, wr: null, src: icHeroName(heroKey) };
        }
      }
    }

    const swg = sl.sw_g || {};
    for (const kind of ['cards', 'ltos', 'comps']) {
      const mp = swg[kind];
      if (!mp) continue;
      for (const sIdx of it.rs) {
        if (mp[sIdx] != null) {
          return { wpa: mp[sIdx], o: null, br: null, wd: null, wr: null, src: 'Global' };
        }
      }
    }
    return null;
  }

  function icGetVariant(itemKey) {
    const it = IC_ITEMS[itemKey];
    if (!it || !it.rec || !it.rec.length) return [];
    const idx = Math.min(state.items.variants[itemKey] || 0, it.rec.length - 1);
    return it.rec[idx] || [];
  }

  function icVariantLabel(variantKeys) {
    // Summarize a variant nicely, collapsing duplicates like ["item_bracer","item_bracer"] -> "2× Bracer"
    const counts = [];
    const map = {};
    for (const ck of variantKeys) {
      if (map[ck] == null) {
        map[ck] = counts.length;
        counts.push({ k: ck, n: 1 });
      } else {
        counts[map[ck]].n += 1;
      }
    }
    return counts.map(x => `${x.n > 1 ? x.n + '× ' : ''}${IC_ITEMS[x.k]?.n || x.k}`).join(' + ');
  }

  function icCalcRemaining(itemKey, pathId, ownedMap, depth = 0) {
    if (ownedMap[pathId]) {
      return { rem: 0, missing: [], hasOwnedAny: true };
    }
    const it = IC_ITEMS[itemKey];
    if (!it) return { rem: 0, missing: [], hasOwnedAny: false };
    if (!it.rec || !it.rec.length || depth > 7) {
      return {
        rem: it.c || 0,
        missing: [{ k: itemKey, name: it.n, cost: it.c || 0, isRec: false }],
        hasOwnedAny: false,
      };
    }
    const comps = icGetVariant(itemKey);
    let rem = it.rc || 0;
    const missing = [];
    let hasOwnedAny = false;
    comps.forEach((ck, ci) => {
      const sub = icCalcRemaining(ck, `${pathId}.${ci}`, ownedMap, depth + 1);
      rem += sub.rem;
      if (sub.hasOwnedAny) hasOwnedAny = true;
      missing.push(...sub.missing);
    });
    if (it.rc > 0) {
      missing.push({ k: itemKey, name: `Recipe: ${it.n}`, cost: it.rc, isRec: true });
    }
    return { rem, missing, hasOwnedAny };
  }

  function icCollectLtoComponents(itemKey, depth = 0, acc = null) {
    const found = acc || new Set();
    if (depth > 6) return found;
    const it = IC_ITEMS[itemKey];
    if (!it || !it.rec) return found;
    for (const variant of it.rec) {
      for (const ck of variant) {
        const child = IC_ITEMS[ck];
        if (!child) continue;
        if (child.lto) found.add(ck);
        icCollectLtoComponents(ck, depth + 1, found);
      }
    }
    return found;
  }

  function icMatchesSearch(it, q) {
    if (!q) return true;
    const hayParts = [it.n, it.k, it.al || ''];
    for (const sIdx of (it.rs || [])) hayParts.push(S[sIdx] || '');
    // Match direct & transitive component names (so searching "Vambrace" or "Reaver" finds Apex!)
    const seen = new Set([it.k]);
    const stack = [];
    for (const v of (it.rec || [])) stack.push(...v);
    while (stack.length) {
      const ck = stack.pop();
      if (seen.has(ck)) continue;
      seen.add(ck);
      const c = IC_ITEMS[ck];
      if (!c) continue;
      hayParts.push(c.n, c.al || '');
      for (const v of (c.rec || [])) stack.push(...v);
    }
    // Also match reachable Antiques & direct parents (so searching "Trident" also finds Kaya/Sange/Yasha!)
    for (const pk of (it.in || [])) {
      if (IC_ITEMS[pk]) hayParts.push(IC_ITEMS[pk].n);
    }
    for (const ak of (it.ants || [])) {
      if (IC_ITEMS[ak]) hayParts.push(IC_ITEMS[ak].n);
    }
    return hayParts.join(' ').toLowerCase().includes(q);
  }

  // ---- Interactive State Setters ----

  function itemsSetTab(tab) {
    state.items.tab = tab === 'all' ? 'all' : 'antiques';
    renderItemsPage();
  }

  function itemsSetCat(cat) {
    state.items.cat = cat || 'all';
    renderItemsPage();
  }

  function itemsSetHero(hkey) {
    state.items.hero = hkey || '';
    renderItemsPage();
  }

  function itemsSetSearch(val) {
    state.items.search = val || '';
    const inp = document.getElementById('items-search');
    if (inp && inp.value !== state.items.search) inp.value = state.items.search;
    const clr = document.getElementById('items-search-clear');
    if (clr) clr.classList.toggle('hidden', !state.items.search);
    renderItemsList();
  }

  function itemsSetSort(val) {
    state.items.sort = val || 'cost_desc';
    renderItemsList();
  }

  function itemsToggleFixedPrices() {
    state.items.showFixedPrices = !state.items.showFixedPrices;
    renderItemsFixedPrices();
  }

  function itemsSelect(itemKey, scrollOnMobile = false) {
    if (!IC_ITEMS[itemKey]) return;
    if (state.items.selected !== itemKey) {
      state.items.selected = itemKey;
      state.items.ownedPaths = {};
    }
    renderItemsList();
    renderItemsInspector();
    if (scrollOnMobile && window.innerWidth < 1024) {
      const wrap = document.getElementById('items-inspector-wrap');
      if (wrap) wrap.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  function itemsSetVariant(itemKey, varIdx) {
    state.items.variants[itemKey] = Number(varIdx) || 0;
    state.items.ownedPaths = {};
    renderItemsInspector();
  }

  function itemsToggleOwnedPath(pathId) {
    const owned = state.items.ownedPaths;
    if (owned[pathId]) {
      delete owned[pathId];
    } else {
      owned[pathId] = true;
      // Clear any descendants now covered by this parent
      const pfx = pathId + '.';
      for (const k of Object.keys(owned)) {
        if (k.startsWith(pfx)) delete owned[k];
      }
    }
    renderItemsInspector();
  }

  function itemsClearOwned() {
    state.items.ownedPaths = {};
    renderItemsInspector();
  }

  function itemsToggleDiscCalc() {
    state.items.applyDiscCalc = !state.items.applyDiscCalc;
    renderItemsInspector();
  }

  // ---- Page Renderers ----

  function renderItemsFixedPrices() {
    const box = document.getElementById('items-fixed-prices');
    const btn = document.getElementById('items-prices-toggle');
    if (!box) return;
    box.classList.toggle('hidden', !state.items.showFixedPrices);
    if (btn) setBtnActive(btn, state.items.showFixedPrices);
    if (!state.items.showFixedPrices) return;

    const R = IC_RULES;
    const sc = R.scroll_costs || { '1': 500, '2': 1000, '3': 1600, '4': 2400 };
    const af = R.affix_costs || [250, 500, 800, 1200];
    const tools = IC_LIST.filter(x => x.tool).sort((a, b) => a.c - b.c);

    box.innerHTML = `
      <div class="grid grid-cols-1 lg:grid-cols-3 gap-3">
        <div class="bg-[var(--card)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-1.5">
          <div class="font-semibold text-[var(--chart-5)]">Enchantment Scrolls &amp; Item Affix Add-On</div>
          <div class="grid grid-cols-4 gap-1 font-mono text-center">
            ${[1, 2, 3, 4].map((lvl, idx) => {
              const tierNames = ['Common', 'Uncom', 'Rare', 'Legend'];
              const cols = ['var(--muted-foreground)', 'var(--success)', 'var(--chart-1)', 'var(--warning)'];
              return `
                <div class="bg-[var(--background)] border border-[var(--card-border)] rounded p-1.5">
                  <div class="text-[10px]" style="color:${cols[idx]}">L${lvl} ${tierNames[idx]}</div>
                  <div class="font-bold text-[var(--foreground)]">${fmtInt(sc[String(lvl)])}g</div>
                  <div class="text-[10px] text-[var(--muted-foreground)]">+${fmtInt(af[idx])}g on item</div>
                </div>
              `;
            }).join('')}
          </div>
          <div class="text-[11px] text-[var(--muted-foreground)]">Scrolls cost 2× the affix's item add-on price.</div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-1.5">
          <div class="font-semibold text-[var(--chart-1)]">Socket Tools (Shop LTO / Event NPCs)</div>
          <div class="space-y-1">
            ${tools.map(t => `
              <button onclick="itemsSelect('${esc(t.k)}', true)" class="w-full flex items-center justify-between gap-2 px-1.5 py-0.5 rounded hover:bg-[var(--background)] cursor-pointer text-left">
                <span class="inline-flex items-center gap-1.5 min-w-0">
                  ${icIcon(t, 'w-6 h-4 rounded-sm object-cover border border-[var(--border)] shrink-0')}
                  <span class="truncate font-medium">${esc(t.n)}</span>
                </span>
                <span class="font-mono tabular-nums whitespace-nowrap shrink-0 text-[11px]">${fmtInt(t.c)}g <span class="text-[var(--muted-foreground)]">(${fmtInt(t.dc)}g)</span></span>
              </button>
            `).join('')}
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-1.5">
          <div class="font-semibold text-[var(--warning)]">Shop Utility Prices &amp; Scaling</div>
          <div class="space-y-1 text-[11px]">
            <div class="flex justify-between gap-2">
              <span class="text-[var(--muted-foreground)]">Extra Life</span>
              <span class="font-mono">${fmtInt(R.life_price || 500)}g + ${fmtInt(R.life_inc || 100)}g/Asc (max ${fmtInt(R.life_max || 800)}g)</span>
            </div>
            <div class="flex justify-between gap-2">
              <span class="text-[var(--muted-foreground)]">Attribute Tome</span>
              <span class="font-mono">${fmtInt(R.tome_start || 500)}g (+${fmtInt(R.tome_inc || 500)}g per buy)</span>
            </div>
            <div class="flex justify-between gap-2">
              <span class="text-[var(--muted-foreground)]">Discounted Card / LTO</span>
              <span class="font-mono text-[var(--warning)]">-${R.disc_pct || 20}% off base gold</span>
            </div>
            <div class="flex justify-between gap-2">
              <span class="text-[var(--muted-foreground)]">Component Credit</span>
              <span class="font-mono text-[var(--success)]">100% deducted from upgrade</span>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  function renderItemsPage() {
    if (!IC_LIST.length) {
      const card = document.getElementById('items-inspector-card');
      if (card) card.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-6 text-center">No VPK item catalog bundled.</div>';
      return;
    }

    const isAnt = state.items.tab === 'antiques';
    setBtnActive(document.getElementById('items-tab-antiques'), isAnt);
    setBtnActive(document.getElementById('items-tab-all'), !isAnt);

    const antBtn = document.getElementById('items-tab-antiques');
    const allBtn = document.getElementById('items-tab-all');
    const heroReach = icHeroReachable(state.items.hero);
    if (antBtn) antBtn.textContent = `Antique Build Guide (${heroReach ? heroReach.antSet.size : IC_ANTIQUES.length})`;
    if (allBtn) allBtn.textContent = `All Items & Costs (${heroReach ? heroReach.allSet.size : IC_LIST.length})`;

    const allHeroes = (DATA.slices.all?.heroes || []).slice().sort((a, b) => a.name.localeCompare(b.name));
    const hSel = document.getElementById('items-hero-select');
    if (hSel) {
      hSel.innerHTML = `<option value="">All Heroes (${IC_LIST.length} items · ${IC_ANTIQUES.length} Antiques)</option>` +
        allHeroes.map(h => `<option value="${esc(h.key)}" ${h.key === state.items.hero ? 'selected' : ''}>${esc(h.name)}</option>`).join('');
    }

    const sSel = document.getElementById('items-sort-select');
    if (sSel) sSel.value = state.items.sort;
    const inp = document.getElementById('items-search');
    if (inp && inp.value !== state.items.search) inp.value = state.items.search;
    const clr = document.getElementById('items-search-clear');
    if (clr) clr.classList.toggle('hidden', !state.items.search);

    const hLabel = state.items.hero ? icHeroName(state.items.hero) : 'All Heroes';
    const subEl = document.getElementById('items-sub');
    if (subEl) {
      const cntTxt = heroReach
        ? `${heroReach.allSet.size} pool items (${heroReach.antSet.size} Antiques)`
        : `${IC_LIST.length} total items (${IC_ANTIQUES.length} Antiques)`;
      subEl.textContent = `${hLabel} · ${curDiffLabel()} WPA · ${cntTxt} · Exact Source 2 recipe costs & interactive component calculator.`;
    }

    const rulesBanner = document.getElementById('items-antique-rules');
    if (rulesBanner) {
      rulesBanner.classList.toggle('hidden', !isAnt);
      const R = IC_RULES;
      rulesBanner.innerHTML = `
        <div class="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span class="font-semibold text-[var(--warning)] inline-flex items-center gap-1.5"><span class="w-4 h-4 rounded bg-[#1e293b] inline-flex items-center justify-center shrink-0">${uiIcon('antique', 'w-3 h-3 object-contain')}</span>How to Build Antiques:</span>
          <span><strong class="text-[var(--foreground)]">${R.ant_mult || 0.1}×</strong> base roll chance (10× rarer)</span>
          <span><strong class="text-[var(--success)]">${R.ant_upg_mult || 9}×</strong> roll boost once you own any component</span>
          <span><strong class="text-[var(--chart-1)]">${R.comp_rec_mult || 8}×</strong> completable recipe weight when holding parts</span>
          <span class="text-[var(--muted-foreground)]">Tip: Search a component (e.g. <em>Vambrace</em>, <em>Sange</em>, <em>Pipe</em>) to see every Antique it builds into.</span>
        </div>
      `;
    }

    document.getElementById('items-cat-row')?.classList.toggle('hidden', isAnt);
    document.getElementById('items-antiques-wrap')?.classList.toggle('hidden', !isAnt);
    document.getElementById('items-all-wrap')?.classList.toggle('hidden', isAnt);

    renderItemsFixedPrices();
    renderItemsList();
    renderItemsInspector();
  }

  function renderItemsList() {
    const isAnt = state.items.tab === 'antiques';
    const q = (state.items.search || '').trim().toLowerCase();
    const heroReach = icHeroReachable(state.items.hero);
    const sortBy = state.items.sort;

    // Helper to sort items consistently
    const sortItems = (arr) => arr.slice().sort((a, b) => {
      if (sortBy === 'cost_asc') return (a.c - b.c) || a.n.localeCompare(b.n);
      if (sortBy === 'name') return a.n.localeCompare(b.n);
      if (sortBy === 'heroes') return ((b.h?.length || 0) - (a.h?.length || 0)) || (b.c - a.c);
      if (sortBy === 'ants') return ((b.ants?.length || 0) - (a.ants?.length || 0)) || (b.c - a.c);
      if (sortBy === 'wpa') {
        const wa = icLookupWpa(a, state.items.hero)?.wpa ?? -999;
        const wb = icLookupWpa(b, state.items.hero)?.wpa ?? -999;
        return (wb - wa) || (b.c - a.c);
      }
      return (b.c - a.c) || a.n.localeCompare(b.n);
    });

    if (isAnt) {
      let rows = IC_ANTIQUES.filter(it => {
        if (heroReach && !heroReach.antSet.has(it.k)) return false;
        return icMatchesSearch(it, q);
      });
      rows = sortItems(rows);

      const wrap = document.getElementById('items-antiques-wrap');
      if (!rows.length) {
        wrap.innerHTML = `<div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-6 text-center text-xs text-[var(--muted-foreground)]">No Antiques match "${esc(state.items.search)}"${state.items.hero ? ` for ${esc(icHeroName(state.items.hero))}` : ''}.</div>`;
        return;
      }

      wrap.innerHTML = rows.map(it => {
        const sel = it.k === state.items.selected;
        const wpaObj = icLookupWpa(it, state.items.hero);
        const ltoComps = Array.from(icCollectLtoComponents(it.k));
        const hasLtoUpg = (it.lu || []).length > 0;
        const firstVar = (it.rec && it.rec[0]) || [];
        const extraVars = (it.rec ? it.rec.length : 1) - 1;

        // Build compact inline visual recipe formula right on the card
        const formulaChips = firstVar.map(ck => {
          const c = IC_ITEMS[ck];
          if (!c) return '';
          const subTag = (c.rec && c.rec.length) ? ' ▾' : '';
          return `
            <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[var(--background)] border ${c.lto ? 'border-[var(--chart-1)]/60' : 'border-[var(--card-border)]'} text-[11px]" title="${esc(c.n)} (${fmtInt(c.c)}g)${c.lto ? ' · Available in -20% LTO' : ''}">
              ${icIcon(c, 'w-5 h-3.5 rounded-sm object-cover shrink-0')}
              <span class="truncate max-w-[118px]">${esc(c.n)}${subTag}</span>
              <span class="font-mono text-[10px] text-[var(--muted-foreground)]">${fmtInt(c.c)}g</span>
            </span>
          `;
        }).join('<span class="text-[var(--muted-foreground)] font-bold text-xs">+</span>');

        const recipeChip = it.rc > 0
          ? `<span class="text-[var(--muted-foreground)] font-bold text-xs">+</span>
             <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[var(--background)] border border-[var(--warning)]/40 text-[11px] text-[var(--warning)] font-mono">
               ${uiIcon('recipe', 'w-4 h-3 object-contain')}
               <span>Recipe ${fmtInt(it.rc)}g</span>
             </span>`
          : '';

        return `
          <div onclick="itemsSelect('${esc(it.k)}', true)" class="bg-[var(--card)] rounded-xl p-3 border transition cursor-pointer space-y-2 ${sel ? 'border-[var(--warning)] ring-1 ring-[var(--warning)]/40 bg-[var(--secondary)]/40' : 'border-[var(--border)] hover:border-[var(--primary)]'}">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2.5 min-w-0">
                ${icIcon(it, 'w-11 h-8 rounded-md object-cover border border-[var(--warning)]/60 shrink-0')}
                <div class="min-w-0">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="text-sm font-bold truncate">${esc(it.n)}</span>
                    <span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[var(--background)] border border-[var(--warning)]/50 text-[var(--warning)]">ANTIQUE</span>
                    ${extraVars > 0 ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--background)] border border-[var(--border)] text-[var(--chart-1)]">${it.rec.length} paths</span>` : ''}
                    ${hasLtoUpg ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[var(--background)] border border-[var(--chart-2)]/60 text-[var(--chart-2)]" title="Can upgrade directly from a Hero LTO">LTO UPG</span>` : ''}
                    ${ltoComps.length ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--background)] border border-[var(--card-border)] text-[var(--muted-foreground)]" title="Components in shared -20% LTO pool: ${esc(ltoComps.map(k => IC_ITEMS[k]?.n).join(', '))}">${ltoComps.length} LTO part${ltoComps.length > 1 ? 's' : ''}</span>` : ''}
                  </div>
                  <div class="text-[11px] text-[var(--muted-foreground)] truncate mt-0.5">
                    ${(it.st || []).slice(0, 4).join(' · ') || 'Click for full build tree &amp; details'}
                  </div>
                </div>
              </div>

              <div class="flex items-center gap-3 font-mono tabular-nums shrink-0 text-right">
                <div>
                  <div class="text-sm font-bold text-[var(--warning)]">${fmtInt(it.c)}g</div>
                  <div class="text-[10px] text-[var(--muted-foreground)]">-20%: ${fmtInt(it.dc)}g</div>
                </div>
                <div class="w-16">
                  ${wpaObj != null
                    ? `<div class="text-xs font-bold" style="color:${wpaObj.wpa >= 0 ? 'var(--success)' : 'var(--error)'}">${fmtWpa(wpaObj.wpa)}</div>
                       <div class="text-[10px] text-[var(--muted-foreground)]">${wpaObj.o != null ? fmtInt(wpaObj.o) + ' off' : (it.h.length + 'h')}</div>`
                    : `<div class="text-xs text-[var(--muted-foreground)]">—</div>
                       <div class="text-[10px] text-[var(--muted-foreground)]">${it.h.length} heroes</div>`}
                </div>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-1.5 pt-2 border-t border-[var(--card-border)]">
              ${formulaChips}
              ${recipeChip}
              ${extraVars > 0 ? `<span class="text-[11px] text-[var(--muted-foreground)] ml-1">+ ${extraVars} alt path${extraVars > 1 ? 's' : ''} →</span>` : ''}
            </div>
          </div>
        `;
      }).join('');
      return;
    }

    // ---- ALL ITEMS & COSTS TAB ----
    const basePool = IC_LIST.filter(it => !heroReach || heroReach.allSet.has(it.k));
    const catCounts = {
      all: basePool.length,
      antique: basePool.filter(x => x.ant).length,
      core: basePool.filter(x => x.core).length,
      lto: basePool.filter(x => x.lto || x.tool).length,
      intermediate: basePool.filter(x => x.r === 'intermediate').length,
      base: basePool.filter(x => x.r === 'base').length,
    };

    const catDefs = [
      ['all', `All (${catCounts.all})`],
      ['antique', `Antiques (${catCounts.antique})`],
      ['core', `Core Pool (${catCounts.core})`],
      ['lto', `LTO & Tools (${catCounts.lto})`],
      ['intermediate', `Intermediate (${catCounts.intermediate})`],
      ['base', `Base Components (${catCounts.base})`],
    ];
    document.getElementById('items-cat-pills').innerHTML = catDefs.map(([k, lbl]) => {
      const act = state.items.cat === k;
      return `<button onclick="itemsSetCat('${k}')" class="px-2.5 py-1 rounded-lg border whitespace-nowrap cursor-pointer transition ${act ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)] font-semibold' : 'bg-[var(--background)] text-[var(--muted-foreground)] border-[var(--border)] hover:text-[var(--foreground)]'}">${lbl}</button>`;
    }).join('');

    let rows = basePool.filter(it => {
      if (state.items.cat === 'antique' && !it.ant) return false;
      if (state.items.cat === 'core' && !it.core) return false;
      if (state.items.cat === 'lto' && !(it.lto || it.tool)) return false;
      if (state.items.cat === 'intermediate' && it.r !== 'intermediate') return false;
      if (state.items.cat === 'base' && it.r !== 'base') return false;
      return icMatchesSearch(it, q);
    });
    rows = sortItems(rows);

    const cntEl = document.getElementById('items-match-count');
    if (cntEl) cntEl.textContent = `Showing ${rows.length} of ${basePool.length} items`;

    const tbody = document.getElementById('items-table-body');
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="py-8 text-center text-[var(--muted-foreground)]">No items match the current filters.</td></tr>`;
      return;
    }

    tbody.innerHTML = rows.map(it => {
      const sel = it.k === state.items.selected;
      const wpaObj = icLookupWpa(it, state.items.hero);

      // Role tags
      const tags = [];
      if (it.ant) tags.push('<span class="px-1 py-0.2 rounded text-[9px] font-bold bg-[var(--background)] border border-[var(--warning)]/60 text-[var(--warning)]">ANT</span>');
      if (it.core) tags.push('<span class="px-1 py-0.2 rounded text-[9px] font-semibold bg-[var(--background)] border border-[var(--chart-1)]/50 text-[var(--chart-1)]">CORE</span>');
      if (it.lto) tags.push('<span class="px-1 py-0.2 rounded text-[9px] font-semibold bg-[var(--background)] border border-[var(--chart-2)]/50 text-[var(--chart-2)]">LTO</span>');
      if (it.tool) tags.push('<span class="px-1 py-0.2 rounded text-[9px] font-semibold bg-[var(--background)] border border-[var(--chart-5)]/50 text-[var(--chart-5)]">TOOL</span>');
      if (!tags.length && it.r === 'intermediate') tags.push('<span class="px-1 py-0.2 rounded text-[9px] bg-[var(--background)] border border-[var(--card-border)] text-[var(--muted-foreground)]">CRAFT</span>');

      // Direct recipe summary
      let recHtml = '<span class="text-[var(--muted-foreground)]">Base component</span>';
      if (it.tool) {
        recHtml = '<span class="text-[var(--muted-foreground)]">Consumable socket tool</span>';
      } else if (it.rec && it.rec.length) {
        const v0 = it.rec[0];
        const icons = v0.map(ck => {
          const c = IC_ITEMS[ck];
          return c ? `<span title="${esc(c.n)} (${fmtInt(c.c)}g)">${icIcon(c, 'w-5 h-3.5 rounded-sm object-cover border border-[var(--card-border)] inline-block')}</span>` : '';
        }).join('');
        const recTxt = it.rc > 0 ? `<span class="font-mono text-[10px] text-[var(--warning)]">+${fmtInt(it.rc)}g</span>` : '';
        const altTxt = it.rec.length > 1 ? `<span class="text-[10px] text-[var(--chart-1)]">(${it.rec.length} paths)</span>` : '';
        recHtml = `<div class="flex flex-wrap items-center gap-1">${icons}${recTxt}${altTxt}</div>`;
      }

      // Builds into summary (highlight Antiques first!)
      const parents = (it.in || []).slice().sort((a, b) => (IC_ITEMS[b]?.ant || 0) - (IC_ITEMS[a]?.ant || 0));
      let intoHtml = '<span class="text-[var(--muted-foreground)]">—</span>';
      if (parents.length) {
        const shown = parents.slice(0, 4).map(pk => {
          const p = IC_ITEMS[pk];
          if (!p) return '';
          return `<span onclick="event.stopPropagation(); itemsSelect('${esc(pk)}', true)" title="Inspect ${esc(p.n)} (${fmtInt(p.c)}g)" class="inline-flex items-center gap-1 px-1 py-0.5 rounded bg-[var(--background)] border ${p.ant ? 'border-[var(--warning)]/60 text-[var(--warning)]' : 'border-[var(--card-border)]'} hover:border-[var(--primary)] cursor-pointer">${icIcon(p, 'w-4 h-3 rounded-sm object-cover shrink-0')}<span class="truncate max-w-[78px] text-[10px]">${esc(p.n)}</span></span>`;
        }).join('');
        const more = parents.length > 4 ? `<span class="text-[10px] text-[var(--muted-foreground)] font-mono">+${parents.length - 4}</span>` : '';
        intoHtml = `<div class="flex flex-wrap items-center gap-1">${shown}${more}</div>`;
      }

      return `
        <tr onclick="itemsSelect('${esc(it.k)}', true)" class="cursor-pointer transition ${sel ? 'bg-[var(--secondary)]' : 'hover:bg-[var(--background)]'}">
          <td class="py-1.5 pr-2">
            <div class="flex items-center gap-2 min-w-0">
              ${icIcon(it, `w-7 h-5 rounded object-cover border ${it.ant ? 'border-[var(--warning)]' : 'border-[var(--border)]'} shrink-0`)}
              <div class="min-w-0">
                <div class="flex items-center gap-1 flex-wrap">
                  <span class="font-medium truncate max-w-[160px] ${it.ant ? 'text-[var(--warning)] font-semibold' : ''}" title="${esc(it.n)}">${esc(it.n)}</span>
                  ${tags.join('')}
                </div>
                ${it.ants && it.ants.length && !it.ant ? `<div class="text-[10px] text-[var(--muted-foreground)] truncate max-w-[190px]">→ ${it.ants.length} Antique${it.ants.length > 1 ? 's' : ''}: ${esc(it.ants.slice(0, 2).map(k => IC_ITEMS[k]?.n).join(', '))}${it.ants.length > 2 ? '…' : ''}</div>` : ''}
              </div>
            </div>
          </td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums whitespace-nowrap">
            <div class="font-semibold">${fmtInt(it.c)}g</div>
            <div class="text-[10px] text-[var(--muted-foreground)]">-20%: ${fmtInt(it.dc)}g</div>
          </td>
          <td class="py-1.5 px-2">${recHtml}</td>
          <td class="py-1.5 px-2">${intoHtml}</td>
          <td class="py-1.5 pl-2 text-right font-mono tabular-nums whitespace-nowrap">
            ${wpaObj != null
              ? `<span class="font-semibold" style="color:${wpaObj.wpa >= 0 ? 'var(--success)' : 'var(--error)'}">${fmtWpa(wpaObj.wpa)}</span>`
              : '<span class="text-[var(--muted-foreground)]">—</span>'}
          </td>
        </tr>
      `;
    }).join('');
  }

  function renderItemsInspector() {
    const card = document.getElementById('items-inspector-card');
    if (!card) return;
    const it = IC_ITEMS[state.items.selected];
    if (!it) {
      card.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-8 text-center">Select any Antique or item on the left to view its cost breakdown, build tree, stats, and eligible heroes.</div>';
      return;
    }

    const wpaObj = icLookupWpa(it, state.items.hero);
    const ownedMap = state.items.ownedPaths || {};
    const hasRecipe = it.rec && it.rec.length > 0;

    // Role badges
    const badges = [];
    if (it.ant) badges.push('<span class="px-1.5 py-0.5 rounded text-[10px] font-bold bg-[var(--background)] border border-[var(--warning)] text-[var(--warning)]">ANTIQUE</span>');
    if (it.core) badges.push('<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[var(--background)] border border-[var(--chart-1)] text-[var(--chart-1)]">CORE POOL</span>');
    if (it.lto) badges.push(`<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[var(--background)] border border-[var(--chart-2)] text-[var(--chart-2)]">LTO -20% (${fmtInt(it.dc)}g)</span>`);
    if (it.tool) badges.push('<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[var(--background)] border border-[var(--chart-5)] text-[var(--chart-5)]">SOCKET TOOL</span>');
    if (it.r === 'intermediate') badges.push('<span class="px-1.5 py-0.5 rounded text-[10px] bg-[var(--background)] border border-[var(--border)] text-[var(--muted-foreground)]">INTERMEDIATE CRAFT</span>');
    if (it.r === 'base') badges.push('<span class="px-1.5 py-0.5 rounded text-[10px] bg-[var(--background)] border border-[var(--border)] text-[var(--muted-foreground)]">BASE COMPONENT</span>');
    if (it.cd) badges.push(`<span class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--background)] border border-[var(--card-border)] text-[var(--muted-foreground)]">CD ${esc(it.cd)}s</span>`);
    if (it.mc) badges.push(`<span class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--background)] border border-[var(--card-border)] text-[var(--chart-1)]">MP ${esc(it.mc)}</span>`);

    // ---- 1. Interactive Crafting Tree & Owned-Component Calculator ----
    let treeHtml = '';
    if (hasRecipe) {
      const topComps = icGetVariant(it.k);
      const calc = icCalcRemaining(it.k, '0', ownedMap, 0);
      const ownedDirectCount = topComps.filter((_, ci) => !!ownedMap[`0.${ci}`]).length;
      const allDirectOwned = topComps.length > 0 && ownedDirectCount === topComps.length;
      const discMult = state.items.applyDiscCalc ? 0.8 : 1.0;
      const effRem = Math.round(calc.rem * discMult);
      const savedGold = Math.max(0, it.c - calc.rem);

      // Variant selector for top-level item (e.g. Apex 3 paths, Trident 4 paths, Vambrace 3 paths, Power Treads 3 paths)
      const curVarIdx = Math.min(state.items.variants[it.k] || 0, it.rec.length - 1);
      const varSwitcher = it.rec.length > 1 ? `
        <div class="space-y-1">
          <div class="text-[11px] font-medium text-[var(--muted-foreground)]">Alternative Crafting Paths (${it.rec.length}):</div>
          <div class="flex flex-wrap gap-1">
            ${it.rec.map((v, vi) => `
              <button onclick="itemsSetVariant('${esc(it.k)}', ${vi})" class="px-2 py-1 rounded-md text-[11px] border cursor-pointer transition ${vi === curVarIdx ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)] font-semibold' : 'bg-[var(--background)] text-[var(--muted-foreground)] border-[var(--border)] hover:text-[var(--foreground)]'}">
                ${esc(icVariantLabel(v))}
              </button>
            `).join('')}
          </div>
        </div>
      ` : '';

      // Boost / Completable Recipe Status Pill
      let boostHtml = '';
      if (it.ant) {
        if (allDirectOwned) {
          boostHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-[var(--success)]/15 border border-[var(--success)] text-[var(--success)]">${it.rc > 0 ? 'COMPLETABLE RECIPE READY (' + fmtInt(it.rc) + 'g)' : 'ALL COMPONENTS OWNED — READY!'}</span>`;
        } else if (ownedDirectCount > 0) {
          boostHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-[var(--warning)]/15 border border-[var(--warning)] text-[var(--warning)]">${IC_RULES.ant_upg_mult || 9}× ANTIQUE ROLL BOOST ACTIVE</span>`;
        } else if (calc.hasOwnedAny) {
          boostHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[var(--chart-1)]/15 border border-[var(--chart-1)] text-[var(--chart-1)]">${IC_RULES.upg_mult || 12}× INTERMEDIATE ROLL BOOST ACTIVE</span>`;
        }
      } else if (allDirectOwned && it.rc > 0) {
        boostHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-[var(--success)]/15 border border-[var(--success)] text-[var(--success)]">COMPLETABLE RECIPE READY (${fmtInt(it.rc)}g)</span>`;
      } else if (ownedDirectCount > 0) {
        boostHtml = `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-[var(--chart-1)]/15 border border-[var(--chart-1)] text-[var(--chart-1)]">${IC_RULES.upg_mult || 12}× UPGRADE ROLL BOOST ACTIVE</span>`;
      }

      // Recursive tree renderer
      const renderTreeBranch = (nodeKey, pathId, depth, ancestorOwned) => {
        const node = IC_ITEMS[nodeKey];
        if (!node) return '';
        const isSelfOwned = !!ownedMap[pathId];
        const isCovered = ancestorOwned || isSelfOwned;
        const padPx = Math.min(depth - 1, 4) * 16;
        const hasKids = node.rec && node.rec.length > 0 && depth < 6;
        const kids = hasKids ? icGetVariant(nodeKey) : [];

        const subVarHtml = (hasKids && node.rec.length > 1) ? `
          <div class="flex flex-wrap items-center gap-1 mt-1" style="margin-left:${padPx + 24}px">
            <span class="text-[10px] text-[var(--muted-foreground)]">Path:</span>
            ${node.rec.map((vv, vi) => {
              const actV = vi === Math.min(state.items.variants[nodeKey] || 0, node.rec.length - 1);
              return `<button onclick="event.stopPropagation(); itemsSetVariant('${esc(nodeKey)}', ${vi})" class="px-1.5 py-0.2 rounded text-[10px] border cursor-pointer ${actV ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)] font-semibold' : 'bg-[var(--card)] text-[var(--muted-foreground)] border-[var(--card-border)] hover:text-[var(--foreground)]'}">${esc(icVariantLabel(vv))}</button>`;
            }).join('')}
          </div>
        ` : '';

        const rowHtml = `
          <div>
            <div class="flex items-center justify-between gap-2 py-1 px-2 rounded-lg border transition ${isSelfOwned ? 'bg-[var(--success)]/12 border-[var(--success)]/50' : (ancestorOwned ? 'bg-[var(--success)]/6 border-transparent opacity-65' : 'bg-[var(--background)] border-[var(--card-border)] hover:border-[var(--border)]')}" style="margin-left:${padPx}px">
              <div class="flex items-center gap-1.5 min-w-0 flex-1">
                <button onclick="itemsToggleOwnedPath('${esc(pathId)}')" ${ancestorOwned ? 'disabled' : ''} title="${isSelfOwned ? 'Click to unmark Owned' : 'Click to mark Owned'}" class="w-4 h-4 rounded border flex items-center justify-center text-[10px] font-bold shrink-0 ${ancestorOwned ? 'border-[var(--success)]/40 text-[var(--success)] cursor-default' : (isSelfOwned ? 'bg-[var(--success)] border-[var(--success)] text-[var(--background)] cursor-pointer' : 'border-[var(--border)] hover:border-[var(--primary)] cursor-pointer')}">
                  ${isCovered ? '✓' : ''}
                </button>
                ${icIcon(node, 'w-6 h-4 rounded-sm object-cover border border-[var(--border)] shrink-0')}
                <span class="text-xs font-medium truncate ${isCovered ? 'line-through text-[var(--muted-foreground)]' : ''}" title="${esc(node.n)}">${esc(node.n)}</span>
                ${node.lto ? '<span class="px-1 py-0.2 rounded text-[9px] font-semibold bg-[var(--card)] border border-[var(--chart-2)]/50 text-[var(--chart-2)] shrink-0" title="Available as -20% LTO">LTO</span>' : ''}
                <button onclick="itemsSelect('${esc(nodeKey)}')" title="Inspect ${esc(node.n)}" class="text-[10px] text-[var(--muted-foreground)] hover:text-[var(--primary)] cursor-pointer shrink-0 ml-0.5">↗</button>
              </div>
              <span class="font-mono text-xs tabular-nums shrink-0 ${isCovered ? 'line-through text-[var(--muted-foreground)]' : 'font-semibold'}">${fmtInt(node.c)}g</span>
            </div>
            ${subVarHtml}
            ${hasKids ? `
              <div class="mt-1 space-y-1">
                ${kids.map((ck, ci) => renderTreeBranch(ck, `${pathId}.${ci}`, depth + 1, isCovered)).join('')}
                ${node.rc > 0 ? `
                  <div class="flex items-center justify-between gap-2 py-0.5 px-2 rounded border border-dashed ${isCovered ? 'border-[var(--success)]/30 opacity-55 line-through' : 'border-[var(--warning)]/35 bg-[var(--background)]/60'} text-[11px]" style="margin-left:${Math.min(depth, 4) * 16}px">
                    <span class="inline-flex items-center gap-1.5 text-[var(--warning)]">
                      ${uiIcon('recipe', 'w-4 h-3 object-contain')}
                      <span>Recipe: ${esc(node.n)}</span>
                    </span>
                    <span class="font-mono tabular-nums text-[var(--warning)]">+${fmtInt(node.rc)}g</span>
                  </div>
                ` : ''}
              </div>
            ` : ''}
          </div>
        `;
        return rowHtml;
      };

      // Aggregate missing base components + recipes for shopping summary
      const aggMap = {};
      const aggList = [];
      for (const m of calc.missing) {
        const mk = (m.isRec ? 'REC:' : 'ITEM:') + m.k;
        if (!aggMap[mk]) {
          aggMap[mk] = { ...m, qty: 1, tot: m.cost };
          aggList.push(aggMap[mk]);
        } else {
          aggMap[mk].qty += 1;
          aggMap[mk].tot += m.cost;
        }
      }

      treeHtml = `
        <div class="space-y-2.5 pt-3 border-t border-[var(--card-border)]">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 class="text-xs font-semibold uppercase tracking-wide text-[var(--muted-foreground)]">How to Build (Click Parts You Own)</h3>
            </div>
            <div class="flex items-center gap-1.5 text-[11px]">
              <button onclick="itemsToggleDiscCalc()" class="px-2 py-0.5 rounded border cursor-pointer font-mono transition ${state.items.applyDiscCalc ? 'bg-[var(--warning)] text-[var(--background)] border-[var(--warning)] font-semibold' : 'bg-[var(--background)] border-[var(--border)] text-[var(--muted-foreground)]'}">-20% Card</button>
              ${savedGold > 0 ? '<button onclick="itemsClearOwned()" class="px-2 py-0.5 rounded border border-[var(--border)] text-[var(--muted-foreground)] hover:text-[var(--foreground)] cursor-pointer">Reset</button>' : ''}
            </div>
          </div>

          ${varSwitcher}

          <!-- Live Gold Remaining Bar -->
          <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-1.5">
            <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
              <span class="text-[var(--muted-foreground)]">${savedGold > 0 ? `Owned credit: <strong class="text-[var(--success)] font-mono">-${fmtInt(savedGold)}g</strong>` : 'Full build cost (0 components owned)'}</span>
              <span class="font-mono tabular-nums">
                <span class="text-[var(--muted-foreground)]">Remaining:</span>
                <strong class="text-sm text-[var(--warning)] ml-1">${fmtInt(effRem)}g</strong>
                ${state.items.applyDiscCalc && calc.rem > 0 ? `<span class="text-[11px] text-[var(--muted-foreground)] line-through ml-1">${fmtInt(calc.rem)}g</span>` : ''}
              </span>
            </div>
            ${boostHtml ? `<div>${boostHtml}</div>` : ''}
          </div>

          <!-- Full Recursive Tree -->
          <div class="space-y-1.5 max-h-[340px] overflow-y-auto item-scroll pr-1">
            ${topComps.map((ck, ci) => renderTreeBranch(ck, `0.${ci}`, 1, false)).join('')}
            ${it.rc > 0 ? `
              <div class="flex items-center justify-between gap-2 py-1 px-2 rounded-lg border border-dashed border-[var(--warning)]/50 bg-[var(--background)] text-xs">
                <span class="inline-flex items-center gap-1.5 font-medium text-[var(--warning)]">
                  ${uiIcon('recipe', 'w-5 h-3.5 object-contain')}
                  <span>Recipe: ${esc(it.n)}</span>
                </span>
                <span class="font-mono font-bold tabular-nums text-[var(--warning)]">+${fmtInt(it.rc)}g</span>
              </div>
            ` : ''}
          </div>

          <!-- Raw Shopping List Summary -->
          <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-1 text-[11px]">
            <div class="font-semibold text-[var(--muted-foreground)]">${savedGold > 0 ? 'Remaining Base Parts &amp; Recipes' : 'Total Raw Base Parts &amp; Recipes'} (${aggList.reduce((s, x) => s + x.qty, 0)})</div>
            <div class="flex flex-wrap gap-1">
              ${aggList.map(m => `
                <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[var(--card)] border ${m.isRec ? 'border-[var(--warning)]/40 text-[var(--warning)]' : 'border-[var(--card-border)]'} font-mono">
                  ${m.qty > 1 ? `<strong>${m.qty}×</strong>` : ''}
                  <span>${esc(m.name)}</span>
                  <span class="text-[var(--muted-foreground)]">${fmtInt(m.tot)}g</span>
                </span>
              `).join('')}
            </div>
          </div>
        </div>
      `;
    }

    // ---- 2. LTO Shortcuts & Acquisition Tips ----
    const ltoTips = [];
    if (it.lu && it.lu.length) {
      for (const u of it.lu) {
        const baseIt = IC_ITEMS[u.base];
        ltoTips.push(`<strong>Direct Hero LTO Upgrade:</strong> When <strong>${esc(baseIt ? baseIt.n : u.base)}</strong> rolls as an LTO on ${u.heroes.length} heroes (${esc(u.heroes.slice(0, 5).map(icHeroName).join(', '))}${u.heroes.length > 5 ? '…' : ''}), it upgrades directly to <strong>${esc(it.n)}</strong> at -20% off!`);
      }
    }
    const ltoComps = Array.from(icCollectLtoComponents(it.k));
    if (ltoComps.length) {
      const compLabels = ltoComps.map(ck => {
        const c = IC_ITEMS[ck];
        return c ? `<strong>${esc(c.n)}</strong> (${fmtInt(c.dc)}g LTO)` : ck;
      }).join(', ');
      ltoTips.push(`<strong>LTO Component Shortcuts (-20%):</strong> ${compLabels} appear in the shared LTO pool — grab them cheap to trigger roll boosts &amp; discount this build.`);
    }
    const ltoBoxHtml = ltoTips.length ? `
      <div class="bg-[var(--background)] border border-[var(--chart-2)]/40 rounded-lg p-2.5 space-y-1 text-[11px]">
        ${ltoTips.map(t => `<div class="leading-snug">${t}</div>`).join('')}
      </div>
    ` : '';

    // ---- 3. Builds Into & Reachable Antiques ----
    const directParents = (it.in || []).slice().sort((a, b) => (IC_ITEMS[b]?.ant || 0) - (IC_ITEMS[a]?.ant || 0) || (IC_ITEMS[b]?.c || 0) - (IC_ITEMS[a]?.c || 0));
    const directSet = new Set(directParents);
    const indirectAnts = (it.ants || []).filter(ak => !directSet.has(ak));
    let intoHtml = '';
    if (directParents.length || indirectAnts.length) {
      intoHtml = `
        <div class="space-y-2 pt-3 border-t border-[var(--card-border)]">
          ${directParents.length ? `
            <div class="space-y-1.5">
              <div class="text-xs font-semibold uppercase tracking-wide text-[var(--muted-foreground)]">Builds Directly Into (${directParents.length})</div>
              <div class="flex flex-wrap gap-1.5">
                ${directParents.map(pk => {
                  const p = IC_ITEMS[pk];
                  if (!p) return '';
                  return `
                    <button onclick="itemsSelect('${esc(pk)}')" class="inline-flex items-center gap-1.5 px-2 py-1 rounded-lg bg-[var(--background)] border ${p.ant ? 'border-[var(--warning)] text-[var(--warning)]' : 'border-[var(--card-border)]'} hover:border-[var(--primary)] cursor-pointer text-xs transition">
                      ${icIcon(p, 'w-5 h-4 rounded-sm object-cover shrink-0')}
                      <span class="font-medium">${esc(p.n)}</span>
                      <span class="font-mono text-[10px] text-[var(--muted-foreground)]">${fmtInt(p.c)}g</span>
                    </button>
                  `;
                }).join('')}
              </div>
            </div>
          ` : ''}
          ${indirectAnts.length ? `
            <div class="space-y-1.5">
              <div class="text-xs font-semibold uppercase tracking-wide text-[var(--warning)]">Transitively Builds Into Antiques (${indirectAnts.length})</div>
              <div class="flex flex-wrap gap-1.5">
                ${indirectAnts.map(ak => {
                  const a = IC_ITEMS[ak];
                  if (!a) return '';
                  return `
                    <button onclick="itemsSelect('${esc(ak)}')" class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-lg bg-[var(--background)] border border-[var(--warning)]/50 text-[var(--warning)] hover:border-[var(--warning)] cursor-pointer text-[11px] transition">
                      ${icIcon(a, 'w-5 h-3.5 rounded-sm object-cover shrink-0')}
                      <span class="font-medium">${esc(a.n)}</span>
                      <span class="font-mono text-[10px] opacity-80">${fmtInt(a.c)}g</span>
                    </button>
                  `;
                }).join('')}
              </div>
            </div>
          ` : ''}
        </div>
      `;
    }

    // ---- 4. Stats & Ability Descriptions ----
    const statsHtml = (it.st && it.st.length) ? `
      <div class="flex flex-wrap gap-1">
        ${it.st.map(s => `<span class="px-2 py-0.5 rounded bg-[var(--background)] border border-[var(--card-border)] text-[11px] font-mono text-[var(--foreground)]">${esc(s)}</span>`).join('')}
      </div>
    ` : '';

    const descHtml = (it.d && it.d.length) ? `
      <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-2.5 space-y-2 text-[11px] leading-relaxed">
        ${it.d.map(sec => `
          <div>
            ${sec.title ? `<div class="font-semibold text-[var(--chart-1)]">${esc(sec.title)}</div>` : ''}
            <div class="text-[var(--muted-foreground)] whitespace-pre-line">${esc(sec.text)}</div>
          </div>
        `).join('')}
      </div>
    ` : '';

    // ---- 5. Eligible Heroes Grid (with Live Per-Hero WPA!) ----
    let heroesHtml = '';
    if (it.h && it.h.length) {
      const heroEntries = it.h.map(hk => {
        const w = icLookupWpa(it, hk);
        return { hk, name: icHeroName(hk), wpa: w ? w.wpa : null, o: w ? w.o : null };
      }).sort((a, b) => ((b.wpa ?? -999) - (a.wpa ?? -999)) || a.name.localeCompare(b.name));

      heroesHtml = `
        <div class="space-y-1.5 pt-3 border-t border-[var(--card-border)]">
          <div class="flex items-center justify-between gap-2 text-xs">
            <span class="font-semibold uppercase tracking-wide text-[var(--muted-foreground)]">Eligible Heroes (${heroEntries.length} / ${(DATA.slices.all?.heroes || []).length || 31})</span>
            <span class="text-[10px] text-[var(--muted-foreground)]">Click hero to filter (${esc(curDiffLabel())} WPA)</span>
          </div>
          <div class="grid grid-cols-2 sm:grid-cols-3 gap-1.5 max-h-[190px] overflow-y-auto item-scroll pr-1">
            ${heroEntries.map(he => {
              const actH = state.items.hero === he.hk;
              return `
                <button onclick="itemsSetHero('${actH ? '' : esc(he.hk)}')" class="flex items-center justify-between gap-1.5 px-1.5 py-1 rounded-lg border text-left text-[11px] cursor-pointer transition ${actH ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)]' : 'bg-[var(--background)] border-[var(--card-border)] hover:border-[var(--primary)]'}">
                  <span class="inline-flex items-center gap-1.5 min-w-0">
                    ${heroIcon(he.hk, 'w-6 h-3.5 rounded-sm object-cover shrink-0', he.name)}
                    <span class="truncate font-medium">${esc(he.name)}</span>
                  </span>
                  ${he.wpa != null ? `<span class="font-mono font-semibold shrink-0" style="color:${actH ? 'inherit' : (he.wpa >= 0 ? 'var(--success)' : 'var(--error)')}">${he.wpa > 0 ? '+' : ''}${he.wpa.toFixed(1)}%</span>` : ''}
                </button>
              `;
            }).join('')}
          </div>
        </div>
      `;
    }

    card.innerHTML = `
      <!-- Header -->
      <div class="flex items-start justify-between gap-3">
        <div class="flex items-center gap-3 min-w-0">
          ${icIcon(it, `w-14 h-10 rounded-lg object-cover border ${it.ant ? 'border-[var(--warning)]' : 'border-[var(--border)]'} shrink-0`)}
          <div class="min-w-0">
            <h3 class="text-base font-bold leading-tight truncate">${esc(it.n)}</h3>
            <div class="flex flex-wrap items-center gap-1 mt-1">${badges.join('')}</div>
          </div>
        </div>
        <div class="text-right font-mono tabular-nums shrink-0">
          <div class="text-lg font-bold text-[var(--warning)]">${fmtInt(it.c)}g</div>
          <div class="text-[11px] text-[var(--muted-foreground)]">-20%: ${fmtInt(it.dc)}g</div>
          ${wpaObj != null ? `<div class="text-xs font-bold mt-0.5" style="color:${wpaObj.wpa >= 0 ? 'var(--success)' : 'var(--error)'}">${fmtWpa(wpaObj.wpa)} <span class="font-normal text-[10px] text-[var(--muted-foreground)]">${esc(wpaObj.src)}</span></div>` : ''}
        </div>
      </div>

      ${statsHtml}
      ${descHtml}
      ${ltoBoxHtml}
      ${treeHtml}
      ${intoHtml}
      ${heroesHtml}
    `;
  }
