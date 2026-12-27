  let DATA = { S: [], I: [], slices: { all: { heroes: [], npcs: [], kpis: {} } }, df: [], gm: {} };
  let S = [];
  let I = [];
  let UI = {};
  let HI = {};
  let STI = {};
  let SI = {};
  let NI = {};
  let ABI = {};
  let ATI = {};
  let NPC_META_MAP = {};
  let NPC_LABELS = {};

  const state = {
    page: 'overview',
    diffFilter: 'all',
    stageFilter: 'all',
    stageRoundFilter: 'all',
    selectedRoundOverview: 14,
    dsView: 'dpr',
    dsPaceMode: 'cum',
    selectedRoom: 'cogliacci_arena',
    selectedNpcOverview: '',
    globalCardMode: 'top',
    selectedHero: '',
    heroNpcSelected: '',
    heroNpcMode: 'by',
    heroNpcSort: 'wpa',
    selectedScope: 'all',
    shopRankBy: 'wpa',
    heroShopSearch: '',
    heroShopTab: 'all',
    heroShopFilter: 'all',
    heroShopMinOffers: false,
    souvTab: 'dp',
    heroSouvSearch: '',
    heroSouvSort: 'wpa',
    heroAugSearch: '',
    heroAugSort: 'wpa',
    curveMetric: 'nw',
    sim: {
      hero: '',
      round: 6,
      gold: 3000,
      rerollCost: 100,
      freeRerolls: 0,
      cols: 3,
      owned: [],
      seenPassed: [],
      skippedAff: [],
      cards: [],
      lto: { idx: -1, disc: true },
      scroll: { idx: -1, level: 2, cost: 1000 },
      comp: { idx: -1 },
      initialized: false,
    },
    upg: {
      budget: 40,
      hero: '',
      mode: 'plan',
      pins: [0, 0, 0, 0, 0, 0, 0, 0],
      mine: [0, 0, 0, 0, 0, 0, 0, 0],
      tableExpanded: false,
    },
    items: {
      tab: 'antiques',
      cat: 'all',
      hero: '',
      search: '',
      sort: 'cost_desc',
      selected: 'item_dc_apex',
      variants: {},
      ownedPaths: {},
      showFixedPrices: false,
      applyDiscCalc: false,
    },
  };

  function __momInitCoreData(loaded) {
    DATA = loaded;
    S = DATA.S || [];
    I = DATA.I || [];
    UI = DATA.UI || {};
    HI = DATA.HI || {};
    STI = DATA.STI || {};
    SI = DATA.SI || {};
    NI = DATA.NI || {};
    ABI = DATA.ABI || {};
    ATI = DATA.ATI || {};
    const firstHero = DATA.slices?.all?.heroes?.[0]?.key || '';
    state.selectedHero = firstHero;
    state.sim.hero = firstHero;
    NPC_META_MAP = Object.fromEntries((DATA.slices?.all?.npcs || []).map(x => [
      S[x[0]],
      {
        idx: x[0],
        label: x[7] != null ? S[x[7]] : S[x[0]],
        role: x[8] != null ? S[x[8]] : '',
        optObj: !!x[9],
        minR: x[4],
        maxR: x[5],
      }
    ]));
    NPC_LABELS = Object.fromEntries(Object.entries(NPC_META_MAP).map(([k, v]) => [k, v.label]));
    if (UI.logo != null && I[UI.logo]) {
      const logoEl = document.getElementById('header-logo');
      if (logoEl) logoEl.innerHTML = `<img src="${I[UI.logo]}" alt="Midway of Madness" class="w-full h-full object-contain p-0.5" />`;
    }
  }

  const curSlice = () => DATA.slices[state.diffFilter] || DATA.slices.all;
  const curDiffLabel = () => DATA.df.find(d => d.key === state.diffFilter)?.label || state.diffFilter;

  const fmtInt = (n) => n == null ? '-' : Number(n).toLocaleString();
  const fmtM = (n) => n >= 1e6 ? (n / 1e6).toFixed(2) + 'M' : (n >= 1e3 ? (n / 1e3).toFixed(1) + 'K' : String(n));
  const fmtWpa = (v) => v == null ? '-' : (v > 0 ? '+' : '') + Number(v).toFixed(2) + '%';
  const fmtDiff = (v) => v == null ? '—' : (v > 0 ? '+' : '') + Number(v).toFixed(1) + '%';
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));

  // Icon helpers (all inline base64 WebP/SVG data URIs; graceful monogram fallback)
  function iconImg(idx, cls, alt, fallbackText) {
    if (idx != null && I[idx]) {
      return `<img src="${I[idx]}" alt="${esc(alt || '')}" loading="lazy" decoding="async" class="${cls}" />`;
    }
    const ch = esc((fallbackText || alt || '?').trim().slice(0, 2).toUpperCase());
    return `<span class="${cls} inline-flex items-center justify-center bg-[var(--secondary)] text-[var(--muted-foreground)] font-mono font-semibold text-xs select-none" aria-hidden="true">${ch}</span>`;
  }
  const uiIcon = (k, cls = 'w-4 h-4 inline-block align-text-bottom object-contain shrink-0', alt = '') =>
    (UI[k] != null && I[UI[k]]) ? `<img src="${I[UI[k]]}" alt="${esc(alt)}" loading="lazy" decoding="async" class="${cls}" />` : '';
  const heroIcon = (hk, cls = 'w-11 h-6 rounded object-cover border border-[var(--border)] shrink-0', alt = '') =>
    iconImg(HI[hk], cls, alt, alt);
  const stageIcon = (rm, cls = 'w-8 h-5 rounded object-cover border border-[var(--border)] shrink-0', alt = '') =>
    iconImg(STI[rm], cls, alt, alt);
  const itemIcon = (sIdx, cls = 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0') =>
    iconImg(SI[sIdx], cls, S[sIdx], S[sIdx]);
  const sqIcon = (sIdx, cls = 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0') =>
    iconImg(SI[sIdx], cls, S[sIdx], S[sIdx]);
  const npcIcon = (sIdx, cls = 'w-6 h-6 rounded-full object-cover border border-[var(--border)] shrink-0') =>
    iconImg(NI[sIdx], cls, S[sIdx], S[sIdx]);
  const npcLabel = (nt) => NPC_LABELS[nt] || nt;
  const abilityOrAttackerIcon = (infIdx, atkIdx, cls = 'w-7 h-7 rounded object-cover border border-[var(--border)] shrink-0') => {
    const idx = ABI[infIdx] != null ? ABI[infIdx] : ATI[atkIdx];
    return iconImg(idx, cls, S[infIdx] || S[atkIdx], S[infIdx] || S[atkIdx]);
  };

  function setBtnActive(el, active) {
    if (!el) return;
    const cleaned = el.className
      .replace(/\bbg-transparent\b|bg-\[var\(--[^\]]+\)\]|text-\[var\(--[^\]]+\)\]/g, '')
      .replace(/\s+/g, ' ')
      .trim();
    el.className = cleaned + (active
      ? ' bg-[var(--primary)] text-[var(--primary-foreground)]'
      : ' bg-transparent text-[var(--muted-foreground)]');
  }

  function renderDiffFilterBar() {
    document.getElementById('diff-filter-pills').innerHTML = DATA.df.map((d, idx) => {
      const active = d.key === state.diffFilter;
      const isFivePlus = d.key === '5+';
      const sep = isFivePlus ? '<span class="text-[var(--border)] px-0.5 select-none">|</span>' : '';
      const shortLbl = d.key === 'all' ? 'All' : (d.key === '5+' ? '5+' : d.key);
      return `${sep}<button onclick="selectDifficulty('${esc(d.key)}')" title="${esc(d.label)}: ${d.games} games (${d.wr}% WR)" class="px-2.5 py-1 rounded-full text-xs whitespace-nowrap border transition cursor-pointer ${
        active
          ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)] font-semibold'
          : (isFivePlus
              ? 'bg-[var(--background)] text-[var(--foreground)] border-[var(--warning)] hover:bg-[var(--secondary)] font-medium'
              : 'bg-[var(--background)] text-[var(--muted-foreground)] border-[var(--border)] hover:text-[var(--foreground)]')
      }">${esc(shortLbl)} <span class="${active ? 'opacity-80' : 'text-[var(--muted-foreground)]'} font-mono">(${fmtM(d.games)})</span></button>`;
    }).join('');
  }

  async function selectDifficulty(dkey) {
    if (!DATA.slices[dkey] && DATA.slices_dir) {
      try {
        const safeKey = String(dkey).replace(/\+/g, '_plus');
        const resp = await fetch(`${DATA.slices_dir}/${encodeURIComponent(safeKey)}.json`);
        if (resp.ok) DATA.slices[dkey] = await resp.json();
      } catch (_) {
        return;
      }
    }
    if (!DATA.slices[dkey]) return;
    state.diffFilter = dkey;
    const sl = curSlice();
    if (!sl.sa[state.selectedRoom]) {
      state.selectedRoom = sl.stages[0]?.room || 'cogliacci_arena';
    }
    if (!sl.hd[state.selectedHero] && sl.heroes.length) {
      state.selectedHero = sl.heroes[0].key;
    }
    renderDiffFilterBar();
    renderAll();
  }

  function switchPage(page) {
    state.page = page;
    document.getElementById('page-overview').classList.toggle('hidden', page !== 'overview');
    document.getElementById('page-hero').classList.toggle('hidden', page !== 'hero');
    document.getElementById('page-sim').classList.toggle('hidden', page !== 'sim');
    document.getElementById('page-upgrades').classList.toggle('hidden', page !== 'upgrades');
    document.getElementById('page-items').classList.toggle('hidden', page !== 'items');
    setBtnActive(document.getElementById('nav-overview'), page === 'overview');
    setBtnActive(document.getElementById('nav-hero'), page === 'hero');
    setBtnActive(document.getElementById('nav-sim'), page === 'sim');
    setBtnActive(document.getElementById('nav-upgrades'), page === 'upgrades');
    setBtnActive(document.getElementById('nav-items'), page === 'items');
    if (page === 'hero') renderHeroPage();
    if (page === 'sim') {
      if (!state.sim.initialized) {
        state.sim.hero = state.selectedHero || DATA.slices.all.heroes[0]?.key || '';
        simDealRealisticShop(true);
      } else {
        renderSimPage();
      }
    }
    if (page === 'upgrades') renderUpgradesPage();
    if (page === 'items') renderItemsPage();
  }

  function openHeroInItems(hkey, tab) {
    state.items.hero = hkey || '';
    if (tab) state.items.tab = tab;
    switchPage('items');
  }

  function openItemInCodexBySidx(sIdx, heroKey) {
    const k = typeof IC_SIDX_TO_KEY !== 'undefined' ? IC_SIDX_TO_KEY[sIdx] : null;
    if (!k) return;
    const it = typeof IC_ITEMS !== 'undefined' ? IC_ITEMS[k] : null;
    state.items.selected = k;
    state.items.ownedPaths = {};
    state.items.hero = heroKey || '';
    state.items.tab = (it && it.ant) ? 'antiques' : 'all';
    state.items.cat = 'all';
    state.items.search = '';
    switchPage('items');
    const insp = document.getElementById('items-inspector-wrap');
    if (insp && window.innerWidth < 1024) insp.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function openHeroInUpgrades(hkey) {
    state.upg.hero = hkey || state.selectedHero || '';
    switchPage('upgrades');
  }

  function openHeroInSimulator(hkey) {
    state.sim.hero = hkey || state.selectedHero;
    state.sim.owned = [];
    state.sim.seenPassed = [];
    state.sim.skippedAff = [];
    state.sim.initialized = false;
    switchPage('sim');
  }

  function renderAll() {
    renderKpis();
    renderRoundSummary();
    renderDeathSuccess();
    renderStageTable();
    renderStageDeepDive();
    renderSpreadAndPhases();
    renderMetaAndGlobals();
    renderNpcOverview();
    if (state.page === 'hero') renderHeroPage();
    if (state.page === 'sim') renderSimPage();
    if (state.page === 'upgrades') renderUpgradesPage();
    if (state.page === 'items') renderItemsPage();
  }

  // ==================== PAGE 1 RENDERERS ====================

  function renderKpis() {
    const sl = curSlice();
    const k = sl.kpis;
    const gm = DATA.gm;
    const subEl = document.getElementById('header-sub');
    const backendTag = gm.baseline_backend ? ` · OOF ${gm.baseline_backend.replace('_oof', '').toUpperCase()} AUC ${gm.baseline_auc}` : '';
    subEl.textContent =
      `Filter: ${curDiffLabel()} · ${fmtInt(k.matches)} Matches (${k.win_rate_pct}% WR) · OpenDota /parsedMatches sample (${fmtInt(DATA.slices.all.kpis.matches)} total · ${fmtM(gm.combat_events)} Events${backendTag})`;
    if (gm.sampling_note) subEl.title = gm.sampling_note;

    const roshDeaths = sl.pc.find(x => x.phase === 'Roshan Chase')?.deaths || 0;
    const calSub = gm.max_diff_cal_err_pp != null
      ? `Avg Max R${k.avg_max_round} · OOF AUC ${gm.baseline_auc} (±${gm.max_diff_cal_err_pp}pp cal)`
      : `Avg Max R${k.avg_max_round} · AUC ${gm.baseline_auc}`;
    const cards = [
      { label: `Matches (${curDiffLabel()})`, val: fmtInt(k.matches), sub: `${k.aghanim_runs || 0} Aghanim · OpenDota /parsedMatches` },
      { label: 'Win Rate', val: `${k.win_rate_pct}%`, sub: calSub },
      { label: 'Shop Visits Analyzed', val: fmtM(k.shop_offers), sub: `${fmtM(k.npc_offers)} Event NPC options` },
      { label: 'Roshan Chase Deaths', val: fmtInt(roshDeaths), sub: 'During escape phase (STATE=4)' },
      { label: 'Active Stages', val: `${sl.stages.length}`, sub: 'With Phys/Mag/Pure profiles' },
      { label: 'Heroes Indexed', val: `${sl.heroes.length}`, sub: 'Full per-round WPA ready' },
    ];
    document.getElementById('kpi-grid').innerHTML = cards.map(c => `
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3">
        <div class="text-xs text-[var(--muted-foreground)]">${esc(c.label)}</div>
        <div class="text-xl font-bold font-mono tabular-nums mt-0.5">${c.val}</div>
        <div class="text-xs text-[var(--muted-foreground)] mt-0.5 truncate">${esc(c.sub)}</div>
      </div>
    `).join('');
  }

  function setStageFilter(f) {
    state.stageFilter = f;
    document.querySelectorAll('.sfilter-btn').forEach(btn => setBtnActive(btn, btn.dataset.sfilter === f));
    renderStageTable();
  }

  function setStageRoundFilter(val) {
    state.stageRoundFilter = val || 'all';
    renderStageTable();
  }

  function selectOverviewRound(rn) {
    state.selectedRoundOverview = Number(rn);
    renderRoundSummary();
  }

  function jumpToRoomFromRound(room, rn) {
    state.selectedRoom = room;
    state.selectedRoundOverview = Number(rn);
    renderRoundSummary();
    renderStageTable();
    renderStageDeepDive();
  }

  function formatRoundsBadge(rnds) {
    if (!rnds || !rnds.length) return '';
    if (rnds.length === 1) return `R${rnds[0]}`;
    const minR = rnds[0], maxR = rnds[rnds.length - 1];
    if (maxR - minR + 1 === rnds.length) return `R${minR}–${maxR}`;
    return rnds.map(r => `R${r}`).join(', ');
  }

  function renderRoundSummary() {
    const sl = curSlice();
    const rnds = sl.rnds || [];
    const tbody = document.getElementById('round-summary-body');
    const selEl = document.getElementById('stage-round-filter');
    if (selEl) {
      const curVal = state.stageRoundFilter;
      selEl.innerHTML = '<option value="all">All Rounds</option>' + rnds.map(r =>
        `<option value="${r.r}" ${String(r.r) === String(curVal) ? 'selected' : ''}>Round ${r.r}${r.boss ? ' (Boss)' : (r.mini ? ' (Sideshow)' : '')}</option>`
      ).join('');
    }
    if (!rnds.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="py-6 text-center text-[var(--muted-foreground)]">No round data in this difficulty.</td></tr>';
      document.getElementById('round-death-timing-svg').innerHTML = '';
      document.getElementById('round-hero-deaths-list').innerHTML = '';
      return;
    }
    if (!rnds.some(x => x.r === state.selectedRoundOverview)) {
      const deadliest = rnds.slice().sort((a, b) => (b.d_pg || 0) - (a.d_pg || 0))[0];
      state.selectedRoundOverview = deadliest ? deadliest.r : rnds[0].r;
    }
    const maxD = Math.max(0.5, ...rnds.map(r => r.d_pg || 0));
    tbody.innerHTML = rnds.map(r => {
      const sel = r.r === state.selectedRoundOverview;
      const cW = Math.min(100, ((r.dc_pg || 0) / maxD) * 100).toFixed(1);
      const rW = Math.min(100 - Number(cW), ((r.dr_pg || 0) / maxD) * 100).toFixed(1);
      const tag = r.boss
        ? '<span class="px-1.5 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--warning)]">Boss</span>'
        : (r.mini ? '<span class="px-1.5 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--chart-1)]">Sideshow</span>' : '');
      const roomChips = (r.rooms || []).slice(0, 4).map(rm => {
        const rmKey = rm[0], rmD = rm[2];
        const rmLbl = rmKey.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
        const isSelRm = rmKey === state.selectedRoom;
        return `<button onclick="event.stopPropagation(); jumpToRoomFromRound('${esc(rmKey)}', ${r.r})" title="${esc(rmLbl)} on R${r.r}: ${rm[1]} games · ${rmD} deaths/g · ${fmtM(rm[3])} dmg taken/g" class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-xs cursor-pointer transition ${isSelRm ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)]' : 'bg-[var(--background)] border-[var(--card-border)] hover:border-[var(--border)]'}">${stageIcon(rmKey, 'w-4 h-3.5 rounded-sm object-cover shrink-0', rmLbl)}<span class="truncate max-w-[96px]">${esc(rmLbl)}</span><span class="font-mono ${isSelRm ? 'opacity-90' : 'text-[var(--muted-foreground)]'}">${rmD}d</span></button>`;
      }).join('');
      const moreCnt = Math.max(0, (r.rooms || []).length - 4);
      return `
        <tr onclick="selectOverviewRound(${r.r})" class="cursor-pointer transition ${sel ? 'bg-[var(--secondary)]' : 'hover:bg-[var(--background)]'}">
          <td class="py-1.5 pr-2 font-semibold whitespace-nowrap"><span class="font-mono">R${r.r}</span> ${tag}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtInt(r.g)}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums font-medium">${fmtM(r.taken)}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtM(r.dealt)}</td>
          <td class="py-1.5 px-2">
            <div class="flex items-center justify-between text-xs font-mono tabular-nums">
              <span class="font-semibold" style="color:${r.d_pg >= 1.5 ? 'var(--error)' : (r.d_pg >= 0.7 ? 'var(--warning)' : 'var(--foreground)')}">${r.d_pg}d</span>
              <span class="text-[var(--muted-foreground)]">${r.d_sec != null ? '~' + Math.round(r.d_sec) + 's' : '-'}</span>
            </div>
            <div class="w-full h-2 rounded-full bg-[var(--background)] overflow-hidden flex mt-0.5" title="Combat: ${r.dc_pg}/g | Roshan Chase: ${r.dr_pg}/g">
              <div style="width:${cW}%;background:var(--warning)"></div>
              <div style="width:${rW}%;background:var(--error)"></div>
            </div>
          </td>
          <td class="py-1.5 pl-2">
            <div class="flex flex-wrap items-center gap-1">${roomChips}${moreCnt ? `<span class="text-xs text-[var(--muted-foreground)]">+${moreCnt}</span>` : ''}</div>
          </td>
        </tr>
      `;
    }).join('');

    // Right panel 1: When Deaths Happen on Selected Round (30s stacked bar chart)
    const curR = rnds.find(x => x.r === state.selectedRoundOverview) || rnds[0];
    document.getElementById('round-death-timing-title').textContent =
      `When Deaths Happen on R${curR.r} (Avg ${curR.d_pg}/g · ~${curR.d_sec != null ? Math.round(curR.d_sec) + 's' : '-'})`;
    const tb = curR.tb || [];
    const svgEl = document.getElementById('round-death-timing-svg');
    if (!tb.length) {
      svgEl.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-4 text-center">No hero deaths recorded on this round.</div>';
    } else {
      const W = 340, H = 135, pad = { l: 34, r: 10, t: 10, b: 24 };
      const maxD100 = Math.max(5, ...tb.map(p => p[1]));
      const bw = Math.max(10, Math.min(28, (W - pad.l - pad.r) / Math.max(1, tb.length) - 4));
      const step = (W - pad.l - pad.r) / Math.max(1, tb.length);
      const y = (v) => H - pad.b - (v / maxD100) * (H - pad.t - pad.b);
      const bars = tb.map((p, i) => {
        const bx = pad.l + i * step + (step - bw) / 2;
        const totH = (H - pad.b) - y(p[1]);
        const roshH = (H - pad.b) - y(p[2]);
        const combH = Math.max(0, totH - roshH);
        return `
          <g>
            <rect x="${bx.toFixed(1)}" y="${(H - pad.b - combH).toFixed(1)}" width="${bw.toFixed(1)}" height="${combH.toFixed(1)}" rx="2" fill="var(--warning)" fill-opacity="0.85"><title>${p[0]}–${p[0]+30}s: ${(p[1]-p[2]).toFixed(1)} combat deaths / 100g</title></rect>
            ${roshH > 0 ? `<rect x="${bx.toFixed(1)}" y="${(H - pad.b - totH).toFixed(1)}" width="${bw.toFixed(1)}" height="${roshH.toFixed(1)}" rx="2" fill="var(--error)" fill-opacity="0.9"><title>${p[0]}–${p[0]+30}s: ${p[2].toFixed(1)} Roshan deaths / 100g</title></rect>` : ''}
            ${i % Math.max(1, Math.ceil(tb.length / 6)) === 0 ? `<text x="${(bx + bw / 2).toFixed(1)}" y="${H - 6}" text-anchor="middle" font-size="12" fill="var(--muted-foreground)">${p[0]}s</text>` : ''}
          </g>
        `;
      }).join('');
      const yTicks = [0, 0.5, 1].map(f => {
        const v = Math.round(maxD100 * f);
        const yy = y(v);
        return `<line x1="${pad.l}" x2="${W - pad.r}" y1="${yy}" y2="${yy}" stroke="var(--card-border)" stroke-dasharray="3,3" />
                <text x="${pad.l - 4}" y="${yy + 4}" text-anchor="end" font-size="12" fill="var(--muted-foreground)">${v}</text>`;
      }).join('');
      svgEl.innerHTML = `<svg viewBox="0 0 ${W} ${H}" class="w-full h-auto">${yTicks}${bars}</svg>`;
    }

    // Right panel 2: Deaths per Hero on Selected Round R# (built directly from sl.hd[*].rd!)
    document.getElementById('round-hero-deaths-title').textContent = `Deaths per Hero on Round ${curR.r}`;
    const heroRows = [];
    for (const h of (sl.heroes || [])) {
      const hd = sl.hd[h.key];
      const rRow = (hd && hd.rd || []).find(x => x[0] === curR.r);
      if (rRow) {
        heroRows.push({ key: h.key, name: h.name, g: rRow[1], d: rRow[2], dc: rRow[3], dr: rRow[4], taken: rRow[6], dealt: rRow[7] });
      }
    }
    heroRows.sort((a, b) => (b.d - a.d) || (b.taken - a.taken));
    document.getElementById('round-hero-deaths-list').innerHTML = heroRows.length ? heroRows.map(h => `
      <button onclick="state.selectedHero='${esc(h.key)}'; switchPage('hero')" class="w-full flex items-center justify-between gap-2 text-xs py-1 px-1 rounded hover:bg-[var(--card)] cursor-pointer border-b border-[var(--card-border)] last:border-0">
        <div class="flex items-center gap-2 min-w-0">
          ${heroIcon(h.key, 'w-9 h-5 rounded object-cover border border-[var(--border)] shrink-0', h.name)}
          <div class="min-w-0 text-left">
            <div class="font-medium truncate">${esc(h.name)}</div>
            <div class="text-xs text-[var(--muted-foreground)] font-mono">${h.g}g · C ${h.dc} / R ${h.dr}</div>
          </div>
        </div>
        <div class="text-right font-mono tabular-nums shrink-0">
          <div class="font-semibold" style="color:${h.d >= 0.45 ? 'var(--error)' : (h.d >= 0.2 ? 'var(--warning)' : 'var(--success)')}">${h.d} d/g</div>
          <div class="text-xs text-[var(--muted-foreground)]">${fmtM(h.taken)} tkn</div>
        </div>
      </button>
    `).join('') : '<div class="text-xs text-[var(--muted-foreground)] py-3">No per-hero records on this round in this difficulty.</div>';
  }

  function setDeathSuccessView(v) {
    state.dsView = v;
    renderDeathSuccess();
  }

  function setDeathPaceMode(m) {
    state.dsPaceMode = m;
    renderDeathSuccess();
  }

  function renderDeathSuccess() {
    const sl = curSlice();
    const ds = sl.ds || {};
    const st = ds.stats || {};
    document.querySelectorAll('.dsview-btn').forEach(btn => setBtnActive(btn, btn.dataset.dsview === state.dsView));
    setBtnActive(document.getElementById('dspace-cum-btn'), state.dsPaceMode === 'cum');
    setBtnActive(document.getElementById('dspace-rnd-btn'), state.dsPaceMode === 'rnd');

    const pills = [];
    if (st.win_dpr != null && st.loss_dpr != null) {
      pills.push(`<span class="px-2 py-1 rounded-lg bg-[var(--background)] border border-[var(--border)]">Wins <strong style="color:var(--success)">${st.win_dpr}</strong> vs Losses <strong style="color:var(--error)">${st.loss_dpr}</strong> d/rnd</span>`);
    }
    if (st.corr_dpr != null) {
      pills.push(`<span class="px-2 py-1 rounded-lg bg-[var(--background)] border border-[var(--border)]">Corr <strong style="color:var(--warning)">r = ${st.corr_dpr}</strong></span>`);
    }
    if (st.slope_r4 != null) {
      pills.push(`<span class="px-2 py-1 rounded-lg bg-[var(--background)] border border-[var(--border)]">Act 1: <strong style="color:var(--error)">${st.slope_r4 > 0 ? '+' : ''}${st.slope_r4}%</strong> WR/death</span>`);
    }
    if (st.slope_r9 != null) {
      pills.push(`<span class="px-2 py-1 rounded-lg bg-[var(--background)] border border-[var(--border)]">Act 2: <strong style="color:var(--error)">${st.slope_r9 > 0 ? '+' : ''}${st.slope_r9}%</strong> WR/death</span>`);
    }
    document.getElementById('ds-stat-pills').innerHTML = pills.join('');

    const viewNotes = {
      dpr: 'Full run team deaths divided by rounds reached',
      r4: 'Matches reaching Round 4 (Act 1 boss)',
      r9: 'Matches reaching Round 9 (Act 2 boss)',
      r13: 'Matches reaching Round 13 (pre-Cogliacci)',
      rosh: 'Roshan Chase deaths through R13 (matches reaching R13)',
    };
    document.getElementById('ds-view-note').textContent = viewNotes[state.dsView] || '';

    const rows = (ds.views && ds.views[state.dsView]) || [];
    const chartEl = document.getElementById('ds-buckets-chart');
    if (!rows.length) {
      chartEl.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-4 text-center">Not enough matches in this difficulty filter.</div>';
    } else {
      chartEl.innerHTML = rows.map(b => {
        const lbl = b[0], g = b[1], wr = b[2], maxR = b[3];
        const col = wr >= 65 ? 'var(--success)' : (wr >= 45 ? 'var(--chart-1)' : (wr >= 25 ? 'var(--warning)' : 'var(--error)'));
        return `
          <div class="space-y-1">
            <div class="flex items-center justify-between gap-2 text-xs">
              <span class="font-mono font-semibold">${esc(lbl)} <span class="font-normal text-[var(--muted-foreground)]">${state.dsView === 'dpr' ? 'deaths/rnd' : 'deaths'} · ${fmtInt(g)}g</span></span>
              <span class="font-mono tabular-nums">
                <strong style="color:${col}">${wr}% WR</strong>
                <span class="text-[var(--muted-foreground)] ml-2">Avg R${maxR}</span>
              </span>
            </div>
            <div class="h-3 rounded-full bg-[var(--card)] overflow-hidden">
              <div class="h-full rounded-full bar-transition" style="width:${Math.max(2, wr)}%;background:${col}"></div>
            </div>
          </div>
        `;
      }).join('');
    }

    // Win vs Loss Death Pace SVG
    const pace = ds.pace || [];
    const svgWrap = document.getElementById('ds-pace-svg');
    if (!pace.length) {
      svgWrap.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-6 text-center">Needs both winning and losing runs in this difficulty.</div>';
    } else {
      const isCum = state.dsPaceMode === 'cum';
      const wi = isCum ? 3 : 1;
      const li = isCum ? 4 : 2;
      const W = 420, H = 195, pad = { l: 40, r: 16, t: 14, b: 26 };
      const maxR = Math.max(14, ...pace.map(p => p[0]));
      const maxV = Math.max(2, ...pace.map(p => Math.max(p[wi] || 0, p[li] || 0)));
      const x = (r) => pad.l + ((r - 1) / Math.max(1, maxR - 1)) * (W - pad.l - pad.r);
      const y = (v) => H - pad.b - (v / maxV) * (H - pad.t - pad.b);
      const wPts = pace.filter(p => p[wi] != null);
      const lPts = pace.filter(p => p[li] != null);
      const pathW = wPts.map((p, i) => `${i === 0 ? 'M' : 'L'}${x(p[0]).toFixed(1)},${y(p[wi]).toFixed(1)}`).join(' ');
      const pathL = lPts.map((p, i) => `${i === 0 ? 'M' : 'L'}${x(p[0]).toFixed(1)},${y(p[li]).toFixed(1)}`).join(' ');
      const yTicks = [0, 0.5, 1].map(f => {
        const val = isCum ? Math.round(maxV * f) : Number((maxV * f).toFixed(1));
        const yy = y(val);
        return `<line x1="${pad.l}" x2="${W - pad.r}" y1="${yy}" y2="${yy}" stroke="var(--card-border)" stroke-dasharray="3,3" />
                <text x="${pad.l - 5}" y="${yy + 4}" text-anchor="end" font-size="12" fill="var(--muted-foreground)">${val}</text>`;
      }).join('');
      const xTicks = [1, 4, 7, 10, 13, 15].filter(r => r <= maxR).map(r =>
        `<text x="${x(r)}" y="${H - 6}" text-anchor="middle" font-size="12" fill="var(--muted-foreground)">R${r}</text>`
      ).join('');
      svgWrap.innerHTML = `
        <svg viewBox="0 0 ${W} ${H}" class="w-full h-auto min-w-[280px]">
          ${yTicks}${xTicks}
          ${pathL ? `<path d="${pathL}" fill="none" stroke="var(--error)" stroke-width="2" stroke-dasharray="4,3" />` : ''}
          ${pathW ? `<path d="${pathW}" fill="none" stroke="var(--success)" stroke-width="2.5" />` : ''}
          ${wPts.map(p => `<circle cx="${x(p[0]).toFixed(1)}" cy="${y(p[wi]).toFixed(1)}" r="3" fill="var(--success)"><title>R${p[0]} (${isCum ? 'Cum' : 'Per-Rnd'}): Wins ${p[wi]} vs Losses ${p[li] ?? '-'}</title></circle>`).join('')}
          ${lPts.map(p => `<circle cx="${x(p[0]).toFixed(1)}" cy="${y(p[li]).toFixed(1)}" r="2.6" fill="var(--error)"><title>R${p[0]} (${isCum ? 'Cum' : 'Per-Rnd'}): Losses ${p[li]} vs Wins ${p[wi] ?? '-'}</title></circle>`).join('')}
        </svg>
      `;
    }
  }

  function renderStageTable() {
    const sl = curSlice();
    const sortBy = document.getElementById('stage-sort').value;
    let rows = sl.stages.slice();
    if (state.stageFilter === 'boss') rows = rows.filter(r => r.boss);
    if (state.stageFilter === 'room') rows = rows.filter(r => !r.boss);
    if (state.stageRoundFilter !== 'all') {
      const rNum = Number(state.stageRoundFilter);
      rows = rows.filter(r => (r.rnds || []).includes(rNum));
    }
    rows.sort((a, b) => (b[sortBy] || 0) - (a[sortBy] || 0));

    const tbody = document.getElementById('stage-table-body');
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="py-6 text-center text-[var(--muted-foreground)]">No rooms match this filter.</td></tr>';
      return;
    }
    tbody.innerHTML = rows.slice(0, 26).map(r => {
      const totH = Math.max(1, r.lt50 + r.m250 + r.b750 + r.nuke);
      const p1 = (100 * r.lt50 / totH).toFixed(1);
      const p2 = (100 * r.m250 / totH).toFixed(1);
      const p3 = (100 * r.b750 / totH).toFixed(1);
      const p4 = (100 * r.nuke / totH).toFixed(1);
      const selected = r.room === state.selectedRoom;
      const rndBadge = formatRoundsBadge(r.rnds);
      return `
        <tr onclick="selectRoom('${esc(r.room)}')" class="cursor-pointer transition ${selected ? 'bg-[var(--secondary)]' : 'hover:bg-[var(--background)]'}">
          <td class="py-2 pr-3 font-medium">
            <div class="flex items-center gap-2">
              ${stageIcon(r.room, 'w-9 h-5 rounded object-cover border border-[var(--border)] shrink-0', r.label)}
              <div class="min-w-0">
                <div class="flex items-center gap-1.5">
                  <span class="truncate">${esc(r.label)}</span>
                  ${r.boss ? '<span class="px-1.5 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--warning)]">Boss</span>' : ''}
                </div>
                ${rndBadge ? `<div class="text-xs text-[var(--muted-foreground)] font-mono">${esc(rndBadge)}</div>` : ''}
              </div>
            </div>
          </td>
          <td class="py-2 px-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtInt(r.games)}</td>
          <td class="py-2 px-2 text-right font-mono tabular-nums font-medium">${fmtInt(r.dmg_pg)}</td>
          <td class="py-2 px-2 text-right font-mono tabular-nums" title="Active Combat: ${r.dc_pg}/g | Roshan Chase: ${r.dr_pg}/g${r.d_sec != null ? ' | Avg death time: ' + Math.round(r.d_sec) + 's' : ''}">
            <div class="font-semibold" style="color:${(r.d_pg||0) >= 1.5 ? 'var(--error)' : ((r.d_pg||0) >= 0.7 ? 'var(--warning)' : 'var(--foreground)')}">${r.d_pg ?? 0}</div>
            <div class="text-xs text-[var(--muted-foreground)]">${r.dr_pg > 0 ? `R ${r.dr_pg}` : (r.d_sec != null ? `~${Math.round(r.d_sec)}s` : '-')}</div>
          </td>
          <td class="py-2 px-3">
            <div class="w-full h-3 rounded-full overflow-hidden flex bg-[var(--background)]" title="Phys ${r.phys}% | Mag ${r.magic}% | Pure ${r.pure}%">
              <div style="width:${r.phys}%;background:var(--chart-4)"></div>
              <div style="width:${r.magic}%;background:var(--chart-1)"></div>
              <div style="width:${r.pure}%;background:var(--chart-5)"></div>
            </div>
            <div class="flex justify-between text-xs text-[var(--muted-foreground)] font-mono tabular-nums mt-0.5">
              <span>P ${r.phys}%</span><span>M ${r.magic}%</span><span>Pu ${r.pure}%</span>
            </div>
          </td>
          <td class="py-2 px-2 text-right font-mono tabular-nums">${r.mean}</td>
          <td class="py-2 px-2 text-right font-mono tabular-nums font-semibold" style="color:${r.max >= 2000 ? 'var(--error)' : 'var(--foreground)'}">${fmtInt(r.max)}</td>
          <td class="py-2 pl-3">
            <div class="w-full h-3 rounded-full overflow-hidden flex bg-[var(--background)]" title="<50: ${p1}% | 50-250: ${p2}% | 250-750: ${p3}% | >=750: ${p4}%">
              <div style="width:${p1}%;background:var(--chart-3)"></div>
              <div style="width:${p2}%;background:var(--chart-2)"></div>
              <div style="width:${p3}%;background:var(--warning)"></div>
              <div style="width:${p4}%;background:var(--error)"></div>
            </div>
            <div class="text-xs text-[var(--muted-foreground)] font-mono tabular-nums mt-0.5">${p4}% nukes (${fmtInt(r.nuke)})</div>
          </td>
        </tr>
      `;
    }).join('');
  }

  function selectRoom(room) {
    state.selectedRoom = room;
    renderStageTable();
    renderStageDeepDive();
  }

  function renderStageDeepDive() {
    const sl = curSlice();
    const featured = ['cogliacci_arena', 'aghanim_arena', 'holdout_bridges', 'lich_arena', 'pugna_arena', 'morphling_arena', 'tidehunter_arena', 'lifestealer_arena', 'hollow'];
    const avail = featured.filter(rm => sl.sa[rm]);
    Object.keys(sl.sa).forEach(rm => { if (avail.length < 9 && !avail.includes(rm)) avail.push(rm); });
    if (!sl.sa[state.selectedRoom] && avail.length) state.selectedRoom = avail[0];
    if (!avail.includes(state.selectedRoom) && sl.sa[state.selectedRoom]) avail.unshift(state.selectedRoom);

    const stageObj = sl.stages.find(s => s.room === state.selectedRoom);
    document.getElementById('deepdive-title').textContent =
      `Stage Deep Dive (${curDiffLabel()}): ${stageObj ? stageObj.label : state.selectedRoom}` +
      (stageObj ? ` — ${stageObj.d_pg ?? 0} Deaths/g${stageObj.d_sec != null ? ' (~' + Math.round(stageObj.d_sec) + 's)' : ''} · ${stageObj.phys}% Phys · ${stageObj.magic}% Mag · ${stageObj.pure}% Pure` : '');

    document.getElementById('deepdive-pills').innerHTML = avail.map(rm => {
      const lbl = sl.stages.find(s => s.room === rm)?.label || rm.replace(/_/g, ' ');
      const active = rm === state.selectedRoom;
      return `<button onclick="selectRoom('${esc(rm)}')" class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs whitespace-nowrap border border-[var(--border)] cursor-pointer ${active ? 'bg-[var(--primary)] text-[var(--primary-foreground)]' : 'bg-[var(--background)] text-[var(--muted-foreground)]'}">${stageIcon(rm, 'w-4 h-4 rounded-full object-cover shrink-0', lbl)}<span>${esc(lbl)}</span></button>`;
    }).join('');

    const pts = sl.st[state.selectedRoom] || [];
    const wrap = document.getElementById('timing-svg-wrap');
    if (!pts.length) {
      wrap.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-8 text-center">No timing samples for this stage in this difficulty.</div>';
    } else {
      const W = 450, H = 210, pad = { l: 48, r: 38, t: 14, b: 28 };
      const maxSec = Math.max(60, ...pts.map(p => p[0]));
      const maxVal = Math.max(100, ...pts.map(p => Math.max(p[1], p[2])));
      const maxD100 = Math.max(5, ...pts.map(p => p[3] || 0));
      const x = (s) => pad.l + (s / maxSec) * (W - pad.l - pad.r);
      const y = (v) => H - pad.b - (v / maxVal) * (H - pad.t - pad.b);
      const yD = (v) => H - pad.b - (v / maxD100) * (H - pad.t - pad.b);
      const pathTaken = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join(' ');
      const pathDealt = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${x(p[0]).toFixed(1)},${y(p[2]).toFixed(1)}`).join(' ');
      const areaTaken = `${pathTaken} L${x(pts[pts.length-1][0]).toFixed(1)},${H-pad.b} L${x(pts[0][0]).toFixed(1)},${H-pad.b} Z`;

      // Stacked Death Bars (Combat + Roshan Chase Deaths per 100 games) behind damage lines!
      const barW = Math.max(10, Math.min(24, (W - pad.l - pad.r) / Math.max(2, pts.length) * 0.55));
      const deathBars = pts.map(p => {
        const dTot = p[3] || 0;
        const dRosh = p[4] || 0;
        if (dTot <= 0) return '';
        const bx = x(p[0]) - barW / 2;
        const totH = (H - pad.b) - yD(dTot);
        const roshH = (H - pad.b) - yD(dRosh);
        const combH = Math.max(0, totH - roshH);
        return `
          <rect x="${bx.toFixed(1)}" y="${(H - pad.b - combH).toFixed(1)}" width="${barW.toFixed(1)}" height="${combH.toFixed(1)}" rx="2" fill="var(--warning)" fill-opacity="0.38"><title>${p[0]}–${p[0]+30}s: ${(dTot-dRosh).toFixed(1)} combat deaths / 100g</title></rect>
          ${roshH > 0 ? `<rect x="${bx.toFixed(1)}" y="${(H - pad.b - totH).toFixed(1)}" width="${barW.toFixed(1)}" height="${roshH.toFixed(1)}" rx="2" fill="var(--error)" fill-opacity="0.45"><title>${p[0]}–${p[0]+30}s: ${dRosh.toFixed(1)} Roshan deaths / 100g</title></rect>` : ''}
        `;
      }).join('');

      const yTicks = [0, 0.5, 1].map(f => {
        const val = Math.round(maxVal * f);
        const dVal = Math.round(maxD100 * f);
        const yy = y(val);
        return `<line x1="${pad.l}" x2="${W-pad.r}" y1="${yy}" y2="${yy}" stroke="var(--card-border)" stroke-dasharray="3,3" />
                <text x="${pad.l-6}" y="${yy+4}" text-anchor="end" font-size="12" fill="var(--muted-foreground)">${fmtM(val)}</text>
                <text x="${W-pad.r+5}" y="${yy+4}" text-anchor="start" font-size="12" fill="var(--warning)">${dVal}d</text>`;
      }).join('');
      const xTicks = pts.filter((_, i) => i % Math.max(1, Math.ceil(pts.length / 6)) === 0).map(p => `
        <text x="${x(p[0])}" y="${H-6}" text-anchor="middle" font-size="12" fill="var(--muted-foreground)">${p[0]}s</text>
      `).join('');

      wrap.innerHTML = `
        <svg viewBox="0 0 ${W} ${H}" class="w-full h-auto min-w-[300px]">
          ${yTicks}${xTicks}
          ${deathBars}
          <path d="${areaTaken}" fill="var(--error)" fill-opacity="0.12" />
          <path d="${pathDealt}" fill="none" stroke="var(--chart-2)" stroke-width="2" />
          <path d="${pathTaken}" fill="none" stroke="var(--error)" stroke-width="2.5" />
          ${pts.map(p => `<circle cx="${x(p[0]).toFixed(1)}" cy="${y(p[1]).toFixed(1)}" r="3" fill="var(--error)"><title>${p[0]}–${p[0]+30}s: Taken ${fmtInt(p[1])}/g | Dealt ${fmtInt(p[2])}/g | ${(p[3]||0).toFixed(1)} deaths/100g (${(p[4]||0).toFixed(1)} Roshan)</title></circle>`).join('')}
        </svg>
      `;
    }

    const abRows = sl.sa[state.selectedRoom] || [];
    const dtypeMeta = {
      P: ['Physical', 'var(--chart-4)'],
      M: ['Magical', 'var(--chart-1)'],
      U: ['Pure', 'var(--chart-5)'],
      '-': ['Untyped', 'var(--muted-foreground)'],
    };
    document.getElementById('ability-table-body').innerHTML = abRows.length ? abRows.map(a => {
      const atk = S[a[0]].replace(/^npc_dota_/, '');
      const inf = S[a[1]].replace(/^dark_carnival_/, '');
      const [dtLabel, dtCol] = dtypeMeta[a[2]] || dtypeMeta['-'];
      const hasAbIcon = ABI[a[1]] != null;
      const atkMini = (hasAbIcon && ATI[a[0]] != null) ? iconImg(ATI[a[0]], 'w-4 h-4 rounded-sm object-cover shrink-0', atk, atk) : '';
      const kills = a[11] || 0;
      return `
        <tr>
          <td class="py-1.5 pr-2">
            <div class="flex items-center gap-2 min-w-0">
              ${abilityOrAttackerIcon(a[1], a[0], 'w-7 h-7 rounded object-cover border border-[var(--border)] shrink-0')}
              <div class="min-w-0">
                <div class="font-medium truncate max-w-[175px]" title="${esc(inf)}">${esc(inf)}</div>
                <div class="flex items-center gap-1 text-xs text-[var(--muted-foreground)] truncate max-w-[175px]">${atkMini}<span class="truncate">${esc(atk)}</span></div>
              </div>
            </div>
          </td>
          <td class="py-1.5 px-2"><span class="px-1.5 py-0.5 rounded text-xs border border-[var(--border)]" style="color:${dtCol}">${dtLabel}</span></td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums font-semibold" style="color:${kills > 0 ? 'var(--error)' : 'var(--muted-foreground)'}">${fmtInt(kills)}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums">${fmtM(a[3])}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums">${a[5]}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums font-semibold" style="color:${a[6]>=1500?'var(--error)':'var(--foreground)'}">${fmtInt(a[6])}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums">${fmtInt(a[10])}</td>
          <td class="py-1.5 pl-2 text-right font-mono tabular-nums">${fmtM(a[4])}</td>
        </tr>
      `;
    }).join('') : '<tr><td colspan="8" class="py-6 text-center text-[var(--muted-foreground)]">No ability logs for this stage in this difficulty.</td></tr>';
  }

  function renderSpreadAndPhases() {
    const sl = curSlice();
    const sp = sl.sp.slice(0, 12);
    if (!sp.length) {
      document.getElementById('spread-chart').innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-4">Needs both wins and losses in the same room to compare team spread.</div>';
    } else {
      const maxDist = Math.max(1500, ...sp.map(r => Math.max(r.win || 0, r.loss || 0)));
      document.getElementById('spread-chart').innerHTML = sp.map(r => {
        const wPct = (100 * (r.win || 0) / maxDist).toFixed(1);
        const lPct = (100 * (r.loss || 0) / maxDist).toFixed(1);
        const diff = (r.loss || 0) - (r.win || 0);
        return `
          <div class="space-y-1">
            <div class="flex items-center justify-between text-xs">
              <span class="font-medium truncate">${esc(r.label)} <span class="text-[var(--muted-foreground)] font-normal">· ${esc(r.phase)} (${r.games}g)</span></span>
              <span class="font-mono tabular-nums text-[var(--muted-foreground)] shrink-0">Win ${r.win} vs Loss ${r.loss} (<span style="color:${diff>0?'var(--error)':'var(--success)'}">${diff>0?'+':''}${diff}</span>)</span>
            </div>
            <div class="space-y-0.5">
              <div class="h-2 rounded-full bg-[var(--background)] overflow-hidden"><div class="h-full rounded-full" style="width:${wPct}%;background:var(--success)"></div></div>
              <div class="h-2 rounded-full bg-[var(--background)] overflow-hidden"><div class="h-full rounded-full" style="width:${lPct}%;background:var(--error)"></div></div>
            </div>
          </div>
        `;
      }).join('');
    }

    const totDeaths = Math.max(1, sl.pc.reduce((s, x) => s + x.deaths, 0));
    document.getElementById('phase-combat-cards').innerHTML = sl.pc.map(p => `
      <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-3 space-y-1">
        <div class="text-xs font-semibold">${esc(p.phase)}</div>
        <div class="text-lg font-bold font-mono tabular-nums" style="color:${p.phase==='Roshan Chase'?'var(--error)':'var(--foreground)'}">${fmtInt(p.deaths)} <span class="text-xs font-normal text-[var(--muted-foreground)]">deaths</span></div>
        <div class="text-xs text-[var(--muted-foreground)]">${(100*p.deaths/totDeaths).toFixed(1)}% of hero deaths</div>
        <div class="text-xs text-[var(--muted-foreground)] font-mono">${fmtM(p.creeps)} creeps · ${fmtM(p.dmg)} dmg</div>
      </div>
    `).join('');

    document.getElementById('diff-chart').innerHTML = DATA.diffs.filter(d => d.games >= 5).map(d => {
      const k = String(d.d);
      const isActive = state.diffFilter === k || (state.diffFilter === '5+' && d.d >= 5);
      return `
        <button onclick="selectDifficulty('${k}')" class="w-full flex items-center gap-2 text-xs py-0.5 px-1 rounded hover:bg-[var(--background)] cursor-pointer ${isActive ? 'bg-[var(--secondary)] font-semibold' : ''}">
          <span class="w-14 text-left font-mono shrink-0">Diff ${d.d}</span>
          <div class="flex-1 h-3 rounded-full bg-[var(--background)] overflow-hidden">
            <div class="h-full rounded-full" style="width:${d.wr}%;background:${isActive ? 'var(--primary)' : 'var(--chart-1)'}"></div>
          </div>
          <span class="w-28 text-right font-mono tabular-nums shrink-0">${d.wr}% <span class="text-[var(--muted-foreground)] font-normal">(${d.games}g)</span></span>
        </button>
      `;
    }).join('');
  }

  function renderMetaAndGlobals() {
    const sl = curSlice();
    const byDec = {};
    sl.md.forEach(r => { (byDec[r.decision] ||= []).push(r); });
    document.getElementById('meta-wpa-chart').innerHTML = Object.keys(byDec).length ? Object.entries(byDec).map(([dec, rows]) => {
      rows.sort((a, b) => a.act - b.act);
      return `
        <div class="space-y-1.5">
          <div class="text-xs font-semibold">${esc(dec)}</div>
          ${rows.map(r => {
            const pos = r.wpa_pct >= 0;
            const w = Math.min(100, Math.abs(r.wpa_pct) * 18);
            return `
              <div class="flex items-center gap-2 text-xs">
                <span class="w-12 text-[var(--muted-foreground)] shrink-0">Act ${r.act}</span>
                <div class="flex-1 h-2.5 rounded-full bg-[var(--background)] overflow-hidden">
                  <div class="h-full rounded-full" style="width:${w}%;background:${pos?'var(--success)':'var(--error)'}"></div>
                </div>
                <span class="w-16 text-right font-mono tabular-nums font-medium shrink-0" style="color:${pos?'var(--success)':'var(--error)'}">${fmtWpa(r.wpa_pct)}</span>
                <span class="w-12 text-right font-mono text-[var(--muted-foreground)] shrink-0">${r.rate_pct}%</span>
              </div>
            `;
          }).join('')}
        </div>
      `;
    }).join('') : '<div class="text-xs text-[var(--muted-foreground)]">Not enough Act samples in this difficulty.</div>';

    setGlobalCardMode(state.globalCardMode);

    document.getElementById('global-souvs-list').innerHTML = sl.gts.length ? sl.gts.map(r => {
      const sleeper = r[3] >= 5 && r[2] <= 25;
      return `
        <div class="flex items-center justify-between gap-2 text-xs py-1 border-b border-[var(--card-border)] last:border-0">
          <div class="min-w-0 flex items-center gap-2">
            ${sqIcon(r[0], 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0')}
            <span class="font-medium truncate">${esc(S[r[0]])}</span>
            ${sleeper ? '<span class="px-1.5 py-0.5 rounded text-xs font-semibold bg-[var(--background)] border border-[var(--border)] text-[var(--warning)] shrink-0">SLEEPER</span>' : ''}
          </div>
          <div class="flex items-center gap-2 font-mono tabular-nums shrink-0">
            <span class="text-[var(--muted-foreground)]">${r[2]}% (${r[1]})</span>
            <span class="font-semibold w-16 text-right" style="color:${r[3]>=0?'var(--success)':'var(--error)'}">${fmtWpa(r[3])}</span>
          </div>
        </div>
      `;
    }).join('') : '<div class="text-xs text-[var(--muted-foreground)]">No DoorPrize data in this difficulty.</div>';
  }

  function setGlobalCardMode(mode) {
    state.globalCardMode = mode;
    setBtnActive(document.getElementById('gcard-top-btn'), mode === 'top');
    setBtnActive(document.getElementById('gcard-bot-btn'), mode === 'bot');
    const sl = curSlice();
    const rows = mode === 'top' ? sl.gtc : sl.gbc;
    document.getElementById('global-cards-list').innerHTML = rows.length ? rows.map(r => `
      <div class="flex items-center justify-between gap-2 text-xs py-1 border-b border-[var(--card-border)] last:border-0">
        <div class="min-w-0 flex items-center gap-2">
          ${itemIcon(r[0], 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0')}
          <span class="font-medium truncate">${esc(S[r[0]])}</span>
        </div>
        <div class="flex items-center gap-2 font-mono tabular-nums shrink-0">
          <span class="text-[var(--muted-foreground)]">${r[4] ? r[4]+'g' : ''} · ${r[2]}%</span>
          <span class="font-semibold w-16 text-right" style="color:${r[3]>=0?'var(--success)':'var(--error)'}">${fmtWpa(r[3])}</span>
        </div>
      </div>
    `).join('') : '<div class="text-xs text-[var(--muted-foreground)]">Not enough shop samples in this difficulty.</div>';
  }

  function selectOverviewNpc(npcName) {
    state.selectedNpcOverview = npcName;
    renderNpcOverview();
  }

  function renderNpcOverview() {
    const sl = curSlice();
    const list = sl.npcs || [];
    const metaEl = document.getElementById('npc-overview-meta');
    const gridEl = document.getElementById('npc-overview-grid');
    const hdrEl = document.getElementById('npc-detail-header');
    const optsEl = document.getElementById('npc-detail-opts');
    if (!list.length) {
      metaEl.textContent = '0 NPCs';
      gridEl.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-4">No interactive NPC encounters in this difficulty filter.</div>';
      hdrEl.innerHTML = '<span>No NPC Selected</span>';
      optsEl.innerHTML = '';
      return;
    }
    const totEnc = list.reduce((s, x) => s + x[1], 0);
    metaEl.textContent = `${list.length} NPCs · ${fmtInt(totEnc)} encounters`;

    if (!state.selectedNpcOverview || !list.some(x => S[x[0]] === state.selectedNpcOverview)) {
      const defNpc = list.find(x => S[x[0]] === 'LifeBroker' || S[x[0]] === 'EggKeeper' || S[x[0]] === 'Doozy') || list[0];
      state.selectedNpcOverview = S[defNpc[0]];
    }

    gridEl.innerHTML = list.map(x => {
      const name = S[x[0]];
      const disp = x[7] != null ? S[x[7]] : name;
      const role = x[8] != null ? S[x[8]] : '';
      const isRescue = !!x[9];
      const sel = name === state.selectedNpcOverview;
      const optional = x[2] < 96;
      const useWpa = x[3];
      return `
        <button onclick="selectOverviewNpc('${esc(name)}')" title="${esc(role)}" class="text-left p-2.5 rounded-lg border transition cursor-pointer ${sel ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)]' : 'bg-[var(--background)] border-[var(--card-border)] hover:border-[var(--border)]'}">
          <div class="flex items-center gap-2">
            ${npcIcon(x[0], 'w-8 h-8 rounded-full object-cover border border-[var(--border)] shrink-0')}
            <div class="min-w-0 flex-1">
              <div class="flex items-center justify-between gap-1 text-xs font-semibold">
                <span class="truncate">${esc(disp)}</span>
                <span class="font-mono tabular-nums shrink-0">${x[2]}%</span>
              </div>
              <div class="flex items-center justify-between gap-1 text-xs mt-0.5 ${sel ? 'opacity-90' : 'text-[var(--muted-foreground)]'}">
                <span class="font-mono truncate">${fmtM(x[1])} · R${x[4]}–${x[5]}${isRescue ? ' · Rescue' : ''}</span>
                ${optional && useWpa != null ? `<span class="font-mono font-semibold shrink-0" style="color:${sel ? 'inherit' : (useWpa >= 0 ? 'var(--success)' : 'var(--error)')}">${fmtWpa(useWpa)}</span>` : '<span class="shrink-0">Pick 1</span>'}
              </div>
            </div>
          </div>
        </button>
      `;
    }).join('');

    const cur = list.find(x => S[x[0]] === state.selectedNpcOverview) || list[0];
    const curName = S[cur[0]];
    const curDisp = cur[7] != null ? S[cur[7]] : curName;
    const curRole = cur[8] != null ? S[cur[8]] : '';
    const isRescue = !!cur[9];
    const optional = cur[2] < 96;
    const useWd = cur[10];
    hdrEl.innerHTML = `
      <div class="flex items-center gap-2 min-w-0">
        ${npcIcon(cur[0], 'w-8 h-8 rounded-full object-cover border border-[var(--border)] shrink-0')}
        <div class="min-w-0">
          <div class="flex items-center gap-1.5 flex-wrap">
            <span class="truncate font-semibold">${esc(curDisp)}</span>
            <span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-[var(--card)] border border-[var(--border)] text-[var(--muted-foreground)]">${isRescue ? 'Optional Rescue' : 'Backstage'}</span>
            <span class="font-normal text-[var(--muted-foreground)] font-mono">(${fmtInt(cur[1])} enc · R${cur[4]}–${cur[5]})</span>
          </div>
          ${curRole ? `<div class="text-xs font-normal text-[var(--muted-foreground)] truncate">${esc(curRole)}</div>` : ''}
          <div class="text-xs font-normal text-[var(--muted-foreground)]">Take rate: <strong class="text-[var(--foreground)]">${cur[2]}%</strong>${optional && cur[3] != null ? ` · Use vs Skip: ${useWd != null ? `<strong style="color:${useWd>=0?'var(--success)':'var(--error)'}">${fmtDiff(useWd)} ΔWR</strong> · ` : ''}<strong style="color:${cur[3]>=0?'var(--success)':'var(--error)'}">${fmtWpa(cur[3])} WPA</strong>` : ' (forced pick-1)'}</div>
        </div>
      </div>
    `;
    const opts = cur[6] || [];
    optsEl.innerHTML = opts.length ? `
      <table class="w-full text-xs border-collapse">
        <thead>
          <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)] text-left">
            <th class="py-1 pr-2 font-medium">Option</th>
            <th class="py-1 px-1.5 font-medium text-right">Given</th>
            <th class="py-1 px-1.5 font-medium text-right">Taken</th>
            <th class="py-1 px-1.5 font-medium text-right" title="Raw Win Rate Difference: WR Taken − WR Not Taken">ΔWR</th>
            <th class="py-1 pl-1.5 font-medium text-right">WPA</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-[var(--card-border)]">
          ${opts.map(o => {
            const goldTxt = o[4]
              ? `<span class="text-[var(--muted-foreground)] font-mono ml-1">-${fmtInt(o[4])}g</span>`
              : (o[5] ? `<span class="font-mono ml-1" style="color:var(--warning)">+${fmtInt(o[5])}g</span>` : '');
            const wrTip = o[6] != null ? `WR Taken: ${o[6]}%` : '';
            const wd = o[7];
            return `
              <tr>
                <td class="py-1 pr-2">
                  <div class="min-w-0 flex items-center gap-1.5">
                    ${sqIcon(o[0], 'w-5 h-5 rounded object-cover border border-[var(--border)] shrink-0')}
                    <span class="font-medium truncate max-w-[155px]" title="${esc(S[o[0]])}">${esc(S[o[0]])}</span>
                    ${goldTxt}
                  </div>
                </td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtInt(o[1])}</td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]" title="${o[8] != null ? fmtInt(o[8]) + ' taken' : ''}">${o[2]}%</td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums" title="${wrTip}" style="color:${wd == null ? 'var(--muted-foreground)' : (wd >= 0 ? 'var(--success)' : 'var(--error)')}">${fmtDiff(wd)}</td>
                <td class="py-1 pl-1.5 text-right font-mono tabular-nums font-semibold" style="color:${o[3]>=0?'var(--success)':'var(--error)'}">${fmtWpa(o[3])}</td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    ` : '<div class="text-xs text-[var(--muted-foreground)] py-3">Not enough choice samples in this difficulty.</div>';
  }

  // ==================== PAGE 2: HERO & ROUND EXPLORER ====================

  function renderHeroSelector() {
    const sl = curSlice();
    document.getElementById('hero-selector-heading').textContent =
      `Select a Hero (${sl.heroes.length} Heroes in ${curDiffLabel()})`;
    const q = (document.getElementById('hero-search').value || '').toLowerCase();
    const sortBy = document.getElementById('hero-sort').value;
    let list = sl.heroes.filter(h => h.name.toLowerCase().includes(q));
    if (sortBy === 'games') list.sort((a, b) => b.games - a.games);
    else if (sortBy === 'wr') list.sort((a, b) => b.wr - a.wr);
    else list.sort((a, b) => a.name.localeCompare(b.name));

    document.getElementById('hero-mobile-select').innerHTML = list.map(h =>
      `<option value="${esc(h.key)}" ${h.key===state.selectedHero?'selected':''}>${esc(h.name)} (${h.wr}% · ${h.games}g)</option>`
    ).join('');

    document.getElementById('hero-grid').innerHTML = list.map(h => {
      const sel = h.key === state.selectedHero;
      const tsMini = h.ts_i != null && I[h.ts_i] ? `<img src="${I[h.ts_i]}" alt="" loading="lazy" decoding="async" class="w-4 h-4 rounded-sm object-cover shrink-0" />` : '';
      return `
        <button onclick="selectHero('${esc(h.key)}')" class="text-left p-2 rounded-lg border transition cursor-pointer ${sel ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)]' : 'bg-[var(--background)] border-[var(--card-border)] hover:border-[var(--border)]'}">
          <div class="flex items-center gap-2">
            ${heroIcon(h.key, 'w-11 h-6 rounded object-cover border border-[var(--border)] shrink-0', h.name)}
            <div class="min-w-0 flex-1">
              <div class="flex items-center justify-between gap-1 text-xs font-semibold">
                <span class="truncate">${esc(h.name)}</span>
                <span class="font-mono tabular-nums shrink-0">${h.wr}%</span>
              </div>
              <div class="flex items-center gap-1 text-xs mt-0.5 ${sel ? 'opacity-90' : 'text-[var(--muted-foreground)]'}">
                <span class="shrink-0">${h.games}g ·</span>
                ${tsMini}
                <span class="truncate">${esc(h.top_souvenir)}</span>
              </div>
            </div>
          </div>
        </button>
      `;
    }).join('');
  }

  function selectHero(hkey) {
    state.selectedHero = hkey;
    renderHeroPage();
  }

  function selectScope(sc) {
    state.selectedScope = sc;
    renderHeroRoundPanels();
  }

  function setShopRankBy(mode) {
    state.shopRankBy = mode || 'wpa';
    const sel = document.getElementById('hero-shop-sort');
    if (sel) sel.value = state.shopRankBy;
    renderHeroRoundPanels();
  }

  function setHeroShopSearch(val) {
    state.heroShopSearch = val || '';
    const inp = document.getElementById('hero-shop-search');
    if (inp && inp.value !== state.heroShopSearch) inp.value = state.heroShopSearch;
    const clr = document.getElementById('hero-shop-search-clear');
    if (clr) clr.classList.toggle('hidden', !state.heroShopSearch);
    renderHeroRoundPanels();
  }

  function setHeroShopTab(tab) {
    state.heroShopTab = tab || 'all';
    renderHeroRoundPanels();
  }

  function toggleHeroShopExpand(tab) {
    state.heroShopTab = state.heroShopTab === tab ? 'all' : tab;
    renderHeroRoundPanels();
  }

  function setHeroShopFilter(f) {
    state.heroShopFilter = f || 'all';
    renderHeroRoundPanels();
  }

  function toggleHeroShopMinOffers() {
    state.heroShopMinOffers = !state.heroShopMinOffers;
    renderHeroRoundPanels();
  }

  function setHeroSouvSearch(val) {
    state.heroSouvSearch = val || '';
    renderHeroSouvenirs();
  }

  function setHeroSouvSort(val) {
    state.heroSouvSort = val || 'wpa';
    renderHeroSouvenirs();
  }

  function setHeroAugSearch(val) {
    state.heroAugSearch = val || '';
    renderHeroAugments();
  }

  function setHeroAugSort(val) {
    state.heroAugSort = val || 'wpa';
    renderHeroAugments();
  }

  function setSouvTab(tab) {
    state.souvTab = tab;
    setBtnActive(document.getElementById('souv-dp-btn'), tab === 'dp');
    setBtnActive(document.getElementById('souv-sd-btn'), tab === 'sd');
    renderHeroSouvenirs();
  }

  function setCurveMetric(m) {
    state.curveMetric = m;
    setBtnActive(document.getElementById('curve-nw-btn'), m === 'nw');
    setBtnActive(document.getElementById('curve-hp-btn'), m === 'hp');
    setBtnActive(document.getElementById('curve-d-btn'), m === 'd');
    renderHeroCurve();
  }

  function renderHeroPage() {
    const sl = curSlice();
    if (!sl.hd[state.selectedHero] && sl.heroes.length) {
      state.selectedHero = sl.heroes[0].key;
    }
    renderHeroSelector();
    const h = sl.heroes.find(x => x.key === state.selectedHero);
    const hd = h ? sl.hd[h.key] : null;
    if (!h || !hd) return;

    const hDiffs = DATA.hdiffs[h.key] || [];
    const tsBadge = h.ts_i != null && I[h.ts_i]
      ? `<img src="${I[h.ts_i]}" alt="${esc(h.top_souvenir)}" class="w-5 h-5 rounded object-cover border border-[var(--border)] inline-block align-middle shrink-0" />`
      : '';
    document.getElementById('hero-banner').innerHTML = `
      <div class="flex flex-wrap items-center justify-between gap-4">
        <div class="flex items-center gap-3.5 min-w-0">
          ${heroIcon(h.key, 'w-20 h-11 rounded-lg object-cover border border-[var(--border)] shrink-0', h.name)}
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="text-lg font-bold">${esc(h.name)}</h2>
              <span class="px-2 py-0.5 rounded-full text-xs font-mono font-semibold bg-[var(--background)] border border-[var(--border)]">${esc(curDiffLabel())}</span>
              <span class="px-2 py-0.5 rounded-full text-xs font-mono font-semibold bg-[var(--background)] border border-[var(--border)]" style="color:${h.wr>=50?'var(--success)':'var(--warning)'}">${h.wr}% WR</span>
              <span class="text-xs text-[var(--muted-foreground)] font-mono inline-flex items-center gap-1">${h.games} runs · Avg Max R${h.max_r} · Avg Lvl ${h.lvl} · ${uiIcon('lives', 'w-3.5 h-3.5 inline-block object-contain')} ${h.d_pg ?? 0} deaths/run · ${uiIcon('cogs', 'w-3.5 h-3.5 inline-block object-contain')} ${h.cogs} Cogs</span>
            </div>
            <div class="flex items-center gap-1.5 text-xs text-[var(--muted-foreground)] mt-1">
              <span>Top R0 Souvenir (${esc(curDiffLabel())}):</span>
              ${tsBadge}
              <strong class="text-[var(--foreground)]">${esc(h.top_souvenir)}</strong>
              <span>(${h.top_souvenir_wpa != null ? fmtWpa(h.top_souvenir_wpa) : '-'})</span>
            </div>
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-1.5 text-xs">
          <button onclick="openHeroInSimulator('${esc(h.key)}')" class="px-2.5 py-1 rounded-lg bg-[var(--primary)] text-[var(--primary-foreground)] font-semibold cursor-pointer hover:opacity-90">Simulate Shop →</button>
          <button onclick="openHeroInUpgrades('${esc(h.key)}')" class="px-2.5 py-1 rounded-lg bg-[var(--background)] border border-[var(--primary)] text-[var(--primary)] font-semibold cursor-pointer hover:bg-[var(--secondary)]">Upgrades (1–80) →</button>
          <button onclick="openHeroInItems('${esc(h.key)}', 'antiques')" class="px-2.5 py-1 rounded-lg bg-[var(--background)] border border-[var(--warning)] text-[var(--warning)] font-semibold cursor-pointer hover:bg-[var(--secondary)]">Antiques &amp; Recipes →</button>
          ${hDiffs.map(d => {
            const k = String(d[0]);
            const canClick = !!DATA.slices[k];
            const active = state.diffFilter === k || (state.diffFilter === '5+' && d[0] >= 5);
            return `<button ${canClick ? `onclick="selectDifficulty('${k}')"` : 'disabled'} class="px-2 py-1 rounded-lg border font-mono ${canClick ? 'cursor-pointer' : 'opacity-60'} ${active ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)]' : 'bg-[var(--background)] border-[var(--card-border)]'}">D${d[0]}: <strong>${d[2]}%</strong> <span class="${active ? 'opacity-80' : 'text-[var(--muted-foreground)]'}">(${d[1]}g)</span></button>`;
          }).join('')}
        </div>
      </div>
    `;

    const pool = DATA.pools[h.key] || { pi: [], pa: [], ps: [], pf: [] };
    document.getElementById('hero-pool-box').innerHTML = `
      <div>
        <div class="font-medium mb-1.5">Core Shop Pool (${pool.pi.length}) <span class="text-[11px] font-normal text-[var(--muted-foreground)]">· click item for cost &amp; recipe</span></div>
        <div class="flex flex-wrap gap-1.5">${pool.pi.map(i => `<button onclick="openItemInCodexBySidx(${i}, '${esc(h.key)}')" title="Click to inspect cost &amp; build path" class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded bg-[var(--background)] border border-[var(--card-border)] hover:border-[var(--primary)] cursor-pointer transition">${itemIcon(i, 'w-5 h-4 rounded-sm object-cover shrink-0')}<span>${esc(S[i])}</span></button>`).join('')}</div>
      </div>
      <div>
        <div class="font-medium mb-1.5 inline-flex items-center gap-1.5">${uiIcon('antique', 'w-4 h-4 object-contain')}<span>Antique Pool (${pool.pa.length})</span> <span class="text-[11px] font-normal text-[var(--muted-foreground)]">· click for build tree</span></div>
        <div class="flex flex-wrap gap-1.5">${pool.pa.map(i => `<button onclick="openItemInCodexBySidx(${i}, '${esc(h.key)}')" title="Click to inspect Antique crafting tree" class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded bg-[var(--background)] border border-[var(--border)] hover:border-[var(--warning)] text-[var(--warning)] cursor-pointer transition">${itemIcon(i, 'w-5 h-4 rounded-sm object-cover shrink-0')}<span>${esc(S[i])}</span></button>`).join('')}</div>
      </div>
      <div>
        <div class="font-medium mb-1.5">Core Souvenir Pool (${(pool.ps || []).length})</div>
        <div class="flex flex-wrap gap-1.5 max-h-28 overflow-y-auto pr-1">${(pool.ps || []).map(i => `<span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded bg-[var(--background)] border border-[var(--card-border)]">${sqIcon(i, 'w-4 h-4 rounded-sm object-cover shrink-0')}<span>${esc(S[i])}</span></span>`).join('')}</div>
      </div>
      <div>
        <div class="font-medium mb-1.5 text-[var(--muted-foreground)]">Flex Souvenir Pool (${(pool.pf || []).length})</div>
        <div class="flex flex-wrap gap-1.5 max-h-24 overflow-y-auto pr-1">${(pool.pf || []).map(i => `<span class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded bg-[var(--background)] border border-[var(--card-border)] text-[var(--muted-foreground)]">${sqIcon(i, 'w-4 h-4 rounded-sm object-cover shrink-0')}<span>${esc(S[i])}</span></span>`).join('')}</div>
      </div>
    `;

    renderHeroAugments();
    renderHeroNpcPicks();
    renderHeroAbilities();
    renderHeroRoundDeaths();

    setSouvTab(state.souvTab);
    setShopRankBy(state.shopRankBy);
    setCurveMetric(state.curveMetric);
  }

  function renderHeroRoundDeaths() {
    const sl = curSlice();
    const h = sl.heroes.find(x => x.key === state.selectedHero);
    const hd = h ? sl.hd[h.key] : null;
    const rows = hd?.rd || [];
    const wlTxt = (h && h.w_d != null && h.l_d != null) ? ` · Wins ${h.w_d} vs Losses ${h.l_d}` : '';
    document.getElementById('hero-round-deaths-title').textContent =
      `Deaths & Avg Damage by Round for ${h ? h.name : ''} (${curDiffLabel()} · Avg ${h?.d_pg ?? 0} deaths/run${wlTxt})`;
    const tbody = document.getElementById('hero-round-deaths-body');
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="py-6 text-center text-[var(--muted-foreground)]">No per-round death records for this hero in this difficulty.</td></tr>';
      return;
    }
    const rndMeta = Object.fromEntries((sl.rnds || []).map(r => [r.r, r]));
    const maxD = Math.max(0.3, ...rows.map(r => r[2] || 0));
    tbody.innerHTML = rows.map(r => {
      const rn = r[0], g = r[1], d = r[2], dc = r[3], dr = r[4], dSec = r[5], tkn = r[6], dlt = r[7];
      const rm = rndMeta[rn];
      const cW = Math.min(100, (dc / maxD) * 100).toFixed(1);
      const rW = Math.min(100 - Number(cW), (dr / maxD) * 100).toFixed(1);
      const tag = rm?.boss
        ? '<span class="px-1.5 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--warning)]">Boss</span>'
        : (rm?.mini ? '<span class="px-1.5 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--chart-1)]">Sideshow</span>' : '');
      const topRooms = (rm?.rooms || []).slice(0, 2).map(x => {
        const lbl = x[0].replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
        return `<button onclick="state.selectedRoom='${esc(x[0])}'; state.selectedRoundOverview=${rn}; switchPage('overview')" class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[var(--background)] border border-[var(--card-border)] hover:border-[var(--primary)] text-xs cursor-pointer">${stageIcon(x[0], 'w-3.5 h-3.5 rounded-sm object-cover shrink-0', lbl)}<span class="truncate max-w-[90px]">${esc(lbl)}</span></button>`;
      }).join('');
      return `
        <tr>
          <td class="py-1.5 pr-3">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="font-mono font-semibold">R${rn}</span>
              ${tag}
              ${topRooms}
            </div>
          </td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtInt(g)}</td>
          <td class="py-1.5 px-3">
            <div class="flex items-center justify-between text-xs font-mono tabular-nums">
              <span class="font-semibold" style="color:${d >= 0.45 ? 'var(--error)' : (d >= 0.2 ? 'var(--warning)' : 'var(--foreground)')}">${d} /g</span>
              <span class="text-[var(--muted-foreground)]">C ${dc} · R ${dr}</span>
            </div>
            <div class="w-full h-2 rounded-full bg-[var(--background)] overflow-hidden flex mt-0.5">
              <div style="width:${cW}%;background:var(--warning)"></div>
              <div style="width:${rW}%;background:var(--error)"></div>
            </div>
          </td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${dSec != null ? '~' + Math.round(dSec) + 's' : '-'}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums font-medium">${fmtM(tkn)}</td>
          <td class="py-1.5 pl-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtM(dlt)}</td>
        </tr>
      `;
    }).join('');
  }

  function selectHeroNpc(npcName) {
    state.heroNpcSelected = npcName;
    renderHeroNpcPicks();
  }

  function setHeroNpcMode(mode) {
    state.heroNpcMode = mode === 'all' ? 'all' : 'by';
    renderHeroNpcPicks();
  }

  function setHeroNpcSort(val) {
    state.heroNpcSort = val || 'wpa';
    renderHeroNpcPicks();
  }

  function buildHeroNpcGroups(hd) {
    if (!hd) return [];
    const neMap = Object.fromEntries((hd.ne || []).map(x => [S[x[0]], x]));
    const byNpc = {};

    (hd.ev || []).forEach(e => {
      const nt = S[e[0]];
      (byNpc[nt] ||= { npcIdx: e[0], isSouv: false, opts: [] }).opts.push({
        nIdx: e[1],
        name: S[e[1]],
        o: e[2],
        pr: e[3],
        wpa: e[4],
        wr: e[5],
        wd: e[6],
        cost: e[7] || 0,
        rew: e[8] || 0,
        b: e[9] != null ? e[9] : Math.round((e[2] * e[3]) / 100),
      });
    });

    // Also include Crumpy (DoorPrize & SouvenirDealer) so all 17 NPCs can be inspected in one place
    [['DoorPrize', hd.dp], ['SouvenirDealer', hd.sd]].forEach(([nt, arr]) => {
      if (arr && arr.length) {
        const meta = NPC_META_MAP[nt];
        const ne = neMap[nt];
        const npcIdx = ne ? ne[0] : (meta ? meta.idx : -1);
        byNpc[nt] = {
          npcIdx,
          isSouv: true,
          opts: arr.map(r => ({
            nIdx: r[0],
            name: S[r[0]],
            o: r[1],
            pr: r[2],
            wpa: r[3],
            wr: r[4],
            wd: r[5],
            cost: 0,
            rew: 0,
            b: r[6] != null ? r[6] : Math.round((r[1] * r[2]) / 100),
          })),
        };
      }
    });

    const groups = Object.entries(byNpc).map(([nt, g]) => {
      const meta = NPC_META_MAP[nt] || {};
      const ne = neMap[nt];
      const maxO = Math.max(0, ...g.opts.map(x => x.o));
      const enc = ne ? ne[1] : maxO;
      const take = ne ? ne[2] : 100;
      const useWpa = ne ? ne[3] : null;
      const useWd = ne ? ne[4] : null;
      const bestOptWpa = g.opts.length ? Math.max(...g.opts.map(x => x.wpa ?? -999)) : null;
      const worstOptWpa = g.opts.length ? Math.min(...g.opts.map(x => x.wpa ?? 999)) : null;
      return {
        npc: nt,
        npcIdx: g.npcIdx >= 0 ? g.npcIdx : (meta.idx ?? -1),
        label: meta.label || nt,
        role: meta.role || '',
        optObj: !!meta.optObj,
        minR: meta.minR,
        maxR: meta.maxR,
        isSouv: g.isSouv,
        enc,
        take,
        useWpa,
        useWd,
        bestOptWpa,
        worstOptWpa,
        opts: g.opts,
      };
    });

    // Event NPCs first (sorted by encounters desc), then Crumpy Souvenir NPCs
    groups.sort((a, b) => (Number(a.isSouv) - Number(b.isSouv)) || (b.enc - a.enc) || a.label.localeCompare(b.label));
    return groups;
  }

  function renderHeroNpcOptionsTable(opts, sortBy) {
    if (!opts || !opts.length) {
      return '<div class="text-xs text-[var(--muted-foreground)] py-3">No option offers recorded for this NPC in this difficulty.</div>';
    }
    const sorted = opts.slice().sort((a, b) => {
      if (sortBy === 'wd') return ((b.wd ?? -999) - (a.wd ?? -999)) || ((b.wpa ?? -999) - (a.wpa ?? -999));
      if (sortBy === 'pr') return (b.pr - a.pr) || (b.o - a.o);
      if (sortBy === 'o') return (b.o - a.o) || ((b.wpa ?? -999) - (a.wpa ?? -999));
      return ((b.wpa ?? -999) - (a.wpa ?? -999)) || (b.o - a.o);
    });
    const maxAbsWpa = Math.max(4, ...sorted.map(o => Math.abs(o.wpa || 0)));
    return `
      <table class="w-full text-xs border-collapse min-w-[560px]">
        <thead>
          <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)] text-left">
            <th class="py-1.5 pr-2 font-medium">Option</th>
            <th class="py-1.5 px-2 font-medium text-right">Given</th>
            <th class="py-1.5 px-2 font-medium text-right">Taken %</th>
            <th class="py-1.5 px-2 font-medium text-right" title="Hero win rate when taking this option">Win Rate</th>
            <th class="py-1.5 px-2 font-medium text-right" title="Raw Win Rate Difference: WR Taken − WR Not Taken">Win Diff (ΔWR)</th>
            <th class="py-1.5 pl-2 font-medium text-right w-36" title="Confounder-adjusted Empirical-Bayes Win Probability Added">WPA</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-[var(--card-border)]">
          ${sorted.map(o => {
            const goldTag = o.cost
              ? `<span class="px-1.5 py-0.5 rounded bg-[var(--card)] border border-[var(--card-border)] text-[var(--muted-foreground)] font-mono shrink-0">-${fmtInt(o.cost)}g</span>`
              : (o.rew ? `<span class="px-1.5 py-0.5 rounded bg-[var(--card)] border border-[var(--card-border)] font-mono shrink-0" style="color:var(--warning)">+${fmtInt(o.rew)}g</span>` : '');
            const ico = SI[o.nIdx] != null
              ? sqIcon(o.nIdx, 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0')
              : '<span class="w-6 h-6 rounded bg-[var(--card)] border border-[var(--card-border)] inline-flex items-center justify-center text-[10px] font-mono text-[var(--muted-foreground)] shrink-0">★</span>';
            const wpaPos = (o.wpa || 0) >= 0;
            const barW = Math.min(100, (Math.abs(o.wpa || 0) / maxAbsWpa) * 100).toFixed(1);
            const wdCol = o.wd == null ? 'var(--muted-foreground)' : (o.wd >= 0 ? 'var(--success)' : 'var(--error)');
            return `
              <tr>
                <td class="py-1.5 pr-2">
                  <div class="flex items-center gap-2 min-w-0">
                    ${ico}
                    <span class="font-medium truncate max-w-[230px]" title="${esc(o.name)}">${esc(o.name)}</span>
                    ${goldTag}
                  </div>
                </td>
                <td class="py-1.5 px-2 text-right font-mono tabular-nums">${fmtInt(o.o)}</td>
                <td class="py-1.5 px-2 text-right font-mono tabular-nums">
                  <span>${o.pr}%</span>
                  <span class="text-[var(--muted-foreground)]"> (${fmtInt(o.b)})</span>
                </td>
                <td class="py-1.5 px-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${o.wr != null ? o.wr.toFixed(1) + '%' : '—'}</td>
                <td class="py-1.5 px-2 text-right font-mono tabular-nums font-medium" style="color:${wdCol}">${fmtDiff(o.wd)}</td>
                <td class="py-1.5 pl-2">
                  <div class="flex items-center justify-end gap-2">
                    <div class="w-14 h-2 rounded-full bg-[var(--card)] overflow-hidden hidden sm:block">
                      <div class="h-full rounded-full" style="width:${barW}%;background:${wpaPos ? 'var(--success)' : 'var(--error)'}"></div>
                    </div>
                    <span class="font-mono tabular-nums font-semibold w-16 text-right" style="color:${wpaPos ? 'var(--success)' : 'var(--error)'}">${fmtWpa(o.wpa)}</span>
                  </div>
                </td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    `;
  }

  function renderHeroNpcPicks() {
    const sl = curSlice();
    const h = sl.heroes.find(x => x.key === state.selectedHero);
    const hd = h ? sl.hd[h.key] : null;
    const groups = buildHeroNpcGroups(hd);
    const evGroups = groups.filter(g => !g.isSouv);

    const titleEl = document.getElementById('hero-npc-title');
    if (titleEl) {
      titleEl.textContent = `Interactive NPC Options for ${h ? h.name : ''} (${curDiffLabel()}) — Win Difference & WPA`;
    }
    setBtnActive(document.getElementById('hero-npc-mode-by'), state.heroNpcMode === 'by');
    setBtnActive(document.getElementById('hero-npc-mode-all'), state.heroNpcMode === 'all');
    const sortSel = document.getElementById('hero-npc-sort');
    if (sortSel) sortSel.value = state.heroNpcSort;

    const byWrap = document.getElementById('hero-npc-by-wrap');
    const allWrap = document.getElementById('hero-npc-all-wrap');
    byWrap.classList.toggle('hidden', state.heroNpcMode !== 'by');
    allWrap.classList.toggle('hidden', state.heroNpcMode !== 'all');

    if (!groups.length) {
      document.getElementById('hero-npc-grid').innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-4 col-span-2">Not enough NPC encounters for this hero in this difficulty.</div>';
      document.getElementById('hero-npc-detail-header').innerHTML = '<span class="text-[var(--muted-foreground)]">No NPC Selected</span>';
      document.getElementById('hero-npc-detail-table').innerHTML = '';
      document.getElementById('hero-npc-all-list').innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-4">Not enough NPC encounters for this hero in this difficulty.</div>';
      return;
    }

    if (!state.heroNpcSelected || !groups.some(g => g.npc === state.heroNpcSelected)) {
      const defG = groups.find(g => g.npc === 'LifeBroker' || g.npc === 'Tonko' || g.npc === 'EggKeeper') || groups[0];
      state.heroNpcSelected = defG.npc;
    }

    if (state.heroNpcMode === 'by') {
      document.getElementById('hero-npc-grid').innerHTML = groups.map(g => {
        const sel = g.npc === state.heroNpcSelected;
        const optional = g.take < 96 && !g.isSouv;
        const badgeVal = optional && g.useWpa != null ? g.useWpa : g.bestOptWpa;
        const badgeLbl = optional && g.useWpa != null
          ? fmtWpa(g.useWpa)
          : (g.bestOptWpa != null ? `Top ${fmtWpa(g.bestOptWpa)}` : 'Pick 1');
        return `
          <button onclick="selectHeroNpc('${esc(g.npc)}')" title="${esc(g.role)}" class="text-left p-2 rounded-lg border transition cursor-pointer ${sel ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)]' : 'bg-[var(--background)] border-[var(--card-border)] hover:border-[var(--border)]'}">
            <div class="flex items-center gap-2">
              ${npcIcon(g.npcIdx, 'w-8 h-8 rounded-full object-cover border border-[var(--border)] shrink-0')}
              <div class="min-w-0 flex-1">
                <div class="flex items-center justify-between gap-1 text-xs font-semibold">
                  <span class="truncate">${esc(g.label)}</span>
                  <span class="font-mono tabular-nums shrink-0">${g.take}%</span>
                </div>
                <div class="flex items-center justify-between gap-1 text-xs mt-0.5 ${sel ? 'opacity-90' : 'text-[var(--muted-foreground)]'}">
                  <span class="font-mono truncate">${fmtInt(g.enc)} enc · ${g.opts.length} opt${g.opts.length === 1 ? '' : 's'}</span>
                  <span class="font-mono font-semibold shrink-0" style="color:${sel ? 'inherit' : (badgeVal != null && badgeVal >= 0 ? 'var(--success)' : 'var(--error)')}">${badgeLbl}</span>
                </div>
              </div>
            </div>
          </button>
        `;
      }).join('');

      const cur = groups.find(g => g.npc === state.heroNpcSelected) || groups[0];
      const optional = cur.take < 96 && !cur.isSouv;
      const rndTxt = (cur.minR != null && cur.maxR != null) ? ` · R${cur.minR}–${cur.maxR}` : '';
      document.getElementById('hero-npc-detail-header').innerHTML = `
        <div class="flex items-center gap-2.5 min-w-0">
          ${npcIcon(cur.npcIdx, 'w-9 h-9 rounded-full object-cover border border-[var(--border)] shrink-0')}
          <div class="min-w-0">
            <div class="flex items-center gap-1.5 flex-wrap">
              <span class="font-semibold text-sm">${esc(cur.label)}</span>
              <span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-[var(--card)] border border-[var(--border)] text-[var(--muted-foreground)]">${cur.isSouv ? 'Souvenirs' : (cur.optObj ? 'Optional Rescue' : 'Backstage')}</span>
              <span class="font-mono text-[var(--muted-foreground)]">${fmtInt(cur.enc)} enc${rndTxt}</span>
            </div>
            ${cur.role ? `<div class="text-xs text-[var(--muted-foreground)] truncate">${esc(cur.role)}</div>` : ''}
            <div class="text-xs text-[var(--muted-foreground)] mt-0.5">
              Overall Take Rate: <strong class="text-[var(--foreground)] font-mono">${cur.take}%</strong>
              ${optional && cur.useWpa != null
                ? ` · Use vs Skip: ${cur.useWd != null ? `<strong class="font-mono" style="color:${cur.useWd>=0?'var(--success)':'var(--error)'}">${fmtDiff(cur.useWd)} ΔWR</strong> · ` : ''}<strong class="font-mono" style="color:${cur.useWpa>=0?'var(--success)':'var(--error)'}">${fmtWpa(cur.useWpa)} WPA</strong>`
                : ' · (forced pick-1)'}
            </div>
          </div>
        </div>
      `;
      document.getElementById('hero-npc-detail-table').innerHTML = renderHeroNpcOptionsTable(cur.opts, state.heroNpcSort);
    } else {
      const listToShow = evGroups.length ? evGroups : groups;
      document.getElementById('hero-npc-all-list').innerHTML = listToShow.map(g => {
        const optional = g.take < 96 && !g.isSouv;
        const rndTxt = (g.minR != null && g.maxR != null) ? ` · R${g.minR}–${g.maxR}` : '';
        return `
          <div class="bg-[var(--background)] border border-[var(--card-border)] rounded-lg p-3 space-y-2">
            <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
              <div class="flex items-center gap-2 min-w-0">
                ${npcIcon(g.npcIdx, 'w-7 h-7 rounded-full object-cover border border-[var(--border)] shrink-0')}
                <div class="min-w-0">
                  <div class="flex items-center gap-1.5 flex-wrap text-xs">
                    <span class="font-semibold">${esc(g.label)}</span>
                    <span class="text-[var(--muted-foreground)] font-mono">${fmtInt(g.enc)} enc${rndTxt}</span>
                    ${g.role ? `<span class="text-[var(--muted-foreground)] hidden sm:inline">· ${esc(g.role)}</span>` : ''}
                  </div>
                </div>
              </div>
              <div class="text-xs font-mono text-[var(--muted-foreground)] shrink-0">
                Take <strong class="text-[var(--foreground)]">${g.take}%</strong>${optional && g.useWpa != null
                  ? ` · Use vs Skip: ${g.useWd != null ? `<strong style="color:${g.useWd>=0?'var(--success)':'var(--error)'}">${fmtDiff(g.useWd)} ΔWR</strong> · ` : ''}<strong style="color:${g.useWpa>=0?'var(--success)':'var(--error)'}">${fmtWpa(g.useWpa)} WPA</strong>`
                  : ' · Pick 1'}
              </div>
            </div>
            <div class="overflow-x-auto">${renderHeroNpcOptionsTable(g.opts, state.heroNpcSort)}</div>
          </div>
        `;
      }).join('');
    }
  }

  function renderHeroAbilities() {
    const sl = curSlice();
    const h = sl.heroes.find(x => x.key === state.selectedHero);
    const hd = h ? sl.hd[h.key] : null;
    const rows = hd?.ab || [];
    const fmRows = hd?.fm || [];
    document.getElementById('hero-abilities-title').textContent =
      `Tracked Hero Abilities for ${h ? h.name : ''} (${curDiffLabel()}) — Damage, Healing, Casts & Skill Max Order`;

    // First-Max Skill Order (first core ability reaching Level 4)
    const fmBox = document.getElementById('hero-first-max-box');
    if (fmBox) {
      fmBox.innerHTML = fmRows.length ? `
        <div class="flex flex-wrap items-center gap-2 p-2.5 rounded-lg bg-[var(--background)] border border-[var(--card-border)]">
          <span class="text-xs font-semibold text-[var(--muted-foreground)] shrink-0">First-Max Skill Order (Lvl 4 WPA):</span>
          <div class="flex flex-wrap items-center gap-2 flex-1">
            ${fmRows.map(f => {
              const icoIdx = ABI[f[0]] != null ? ABI[f[0]] : SI[f[1]];
              return `
                <div class="inline-flex items-center gap-1.5 px-2 py-1 rounded-md bg-[var(--card)] border border-[var(--border)] text-xs">
                  ${iconImg(icoIdx, 'w-5 h-5 rounded object-cover shrink-0', S[f[1]], S[f[1]])}
                  <span class="font-medium">${esc(S[f[1]])}</span>
                  <span class="font-mono text-[var(--muted-foreground)]">${f[3]}% (${fmtInt(f[2])})</span>
                  <span class="font-mono font-semibold" style="color:${f[4]>=0?'var(--success)':'var(--error)'}">${fmtWpa(f[4])}</span>
                </div>
              `;
            }).join('')}
          </div>
        </div>
      ` : '';
    }

    const dtypeMeta = {
      P: ['Physical', 'var(--chart-4)'],
      M: ['Magical', 'var(--chart-1)'],
      U: ['Pure', 'var(--chart-5)'],
      S: ['Utility', 'var(--chart-2)'],
      '-': ['Mixed', 'var(--muted-foreground)'],
    };
    const maxShare = Math.max(20, ...rows.map(r => r[4] || 0));
    document.getElementById('hero-abilities-body').innerHTML = rows.length ? rows.map(a => {
      const [dtLbl, dtCol] = dtypeMeta[a[2]] || dtypeMeta['-'];
      const icoIdx = ABI[a[0]] != null ? ABI[a[0]] : SI[a[1]];
      const ico = iconImg(icoIdx, 'w-7 h-7 rounded object-cover border border-[var(--border)] shrink-0', S[a[1]], S[a[1]]);
      const badge = a[10]
        ? '<span class="px-1.5 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--chart-1)] shrink-0">Kit</span>'
        : (S[a[0]] === 'auto_attack' ? '' : '<span class="px-1.5 py-0.5 rounded text-xs bg-[var(--background)] border border-[var(--border)] text-[var(--warning)] shrink-0">Relic/Item</span>');
      const barW = Math.min(100, ((a[4] || 0) / maxShare) * 100).toFixed(1);
      const lvlTxt = a[8] != null
        ? `<span class="font-semibold">Lvl ${a[8]}</span>${a[9] != null ? ` <span class="text-[var(--muted-foreground)]">(max R${a[9]})</span>` : ''}`
        : '<span class="text-[var(--muted-foreground)]">-</span>';
      const healVal = a[11] || 0;
      return `
        <tr>
          <td class="py-1.5 pr-3">
            <div class="flex items-center gap-2 min-w-0">
              ${ico}
              <span class="font-medium truncate max-w-[190px]" title="${esc(S[a[1]])}">${esc(S[a[1]])}</span>
              ${badge}
            </div>
          </td>
          <td class="py-1.5 px-2"><span class="px-1.5 py-0.5 rounded text-xs border border-[var(--border)]" style="color:${dtCol}">${dtLbl}</span></td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums font-medium">${a[3] ? fmtM(a[3]) : '-'}</td>
          <td class="py-1.5 px-3">
            <div class="flex items-center gap-2">
              <div class="flex-1 h-2.5 rounded-full bg-[var(--background)] overflow-hidden">
                <div class="h-full rounded-full" style="width:${barW}%;background:${dtCol}"></div>
              </div>
              <span class="w-11 text-right font-mono tabular-nums">${a[4]}%</span>
            </div>
          </td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums font-medium" style="color:${healVal ? 'var(--success)' : 'var(--muted-foreground)'}">${healVal ? fmtM(healVal) : '-'}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${a[5] ? a[5] : '-'}</td>
          <td class="py-1.5 px-2 text-right font-mono tabular-nums">${a[3] ? `${fmtInt(a[6])} / ${fmtInt(a[7])}` : '-'}</td>
          <td class="py-1.5 pl-2 text-right font-mono tabular-nums">${lvlTxt}</td>
        </tr>
      `;
    }).join('') : '<tr><td colspan="8" class="py-6 text-center text-[var(--muted-foreground)]">No tracked ability telemetry for this hero in this difficulty.</td></tr>';
  }

  function renderHeroAugments() {
    const hd = curSlice().hd[state.selectedHero];
    const el = document.getElementById('hero-augments-list');
    const cntEl = document.getElementById('hero-aug-count');
    const inp = document.getElementById('hero-aug-search');
    if (inp && inp.value !== state.heroAugSearch) inp.value = state.heroAugSearch;
    const sortSel = document.getElementById('hero-aug-sort');
    if (sortSel) sortSel.value = state.heroAugSort;
    if (!hd) return;

    const allRows = hd.ag || [];
    const q = (state.heroAugSearch || '').trim().toLowerCase();
    let rows = allRows.filter(a => !q || S[a[0]].toLowerCase().includes(q));
    const sb = state.heroAugSort;
    rows = rows.slice().sort((a, b) => {
      if (sb === 'wd') return ((b[5] ?? -999) - (a[5] ?? -999)) || (b[3] - a[3]);
      if (sb === 'br') return (b[2] - a[2]) || (b[1] - a[1]);
      if (sb === 'o') return (b[1] - a[1]) || (b[3] - a[3]);
      if (sb === 'name') return S[a[0]].localeCompare(S[b[0]]);
      return (b[3] - a[3]) || (b[1] - a[1]);
    });

    if (cntEl) cntEl.textContent = q ? `${rows.length} / ${allRows.length}` : `${allRows.length} augments`;
    el.innerHTML = rows.length ? `
      <table class="w-full text-xs border-collapse">
        <thead class="sticky top-0 z-10 bg-[var(--card)]">
          <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)] text-left">
            <th class="py-1.5 pr-2 font-medium">Augment</th>
            <th class="py-1.5 px-1.5 font-medium text-right">Given</th>
            <th class="py-1.5 px-1.5 font-medium text-right">Buy %</th>
            <th class="py-1.5 px-1.5 font-medium text-right" title="Raw Win Rate Difference: WR Bought − WR Passed">ΔWR</th>
            <th class="py-1.5 pl-1.5 font-medium text-right">WPA</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-[var(--card-border)]">
          ${rows.map(a => {
            const wd = a[5];
            const wrTip = a[4] != null ? `WR Bought: ${a[4]}%` : '';
            return `
              <tr class="hover:bg-[var(--background)]">
                <td class="py-1 pr-2">
                  <div class="min-w-0 flex items-center gap-2">
                    ${sqIcon(a[0], 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0')}
                    <span class="font-medium truncate max-w-[210px]" title="${esc(S[a[0]])}">${esc(S[a[0]])}</span>
                  </div>
                </td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtInt(a[1])}</td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${a[2]}%</td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums" title="${wrTip}" style="color:${wd == null ? 'var(--muted-foreground)' : (wd >= 0 ? 'var(--success)' : 'var(--error)')}">${fmtDiff(wd)}</td>
                <td class="py-1 pl-1.5 text-right font-mono tabular-nums font-semibold" style="color:${a[3]>=0?'var(--success)':'var(--error)'}">${fmtWpa(a[3])}</td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    ` : `<div class="text-xs text-[var(--muted-foreground)] py-4 text-center">${q ? `No augments matching "${esc(state.heroAugSearch)}".` : 'Not enough augment samples in this difficulty.'}</div>`;
  }

  function renderHeroSouvenirs() {
    const hd = curSlice().hd[state.selectedHero];
    const cntEl = document.getElementById('hero-souv-count');
    const inp = document.getElementById('hero-souv-search');
    if (inp && inp.value !== state.heroSouvSearch) inp.value = state.heroSouvSearch;
    const sortSel = document.getElementById('hero-souv-sort');
    if (sortSel) sortSel.value = state.heroSouvSort;
    if (!hd) return;

    const pool = DATA.pools[state.selectedHero] || { ps: [], pf: [] };
    const coreSouvSet = new Set(pool.ps || []);
    const allRows = state.souvTab === 'dp' ? (hd.dp || []) : (hd.sd || []);
    const q = (state.heroSouvSearch || '').trim().toLowerCase();
    let rows = allRows.filter(r => !q || S[r[0]].toLowerCase().includes(q));
    const sb = state.heroSouvSort;
    rows = rows.slice().sort((a, b) => {
      if (sb === 'wd') return ((b[5] ?? -999) - (a[5] ?? -999)) || (b[3] - a[3]);
      if (sb === 'pr') return (b[2] - a[2]) || (b[1] - a[1]);
      if (sb === 'o') return (b[1] - a[1]) || (b[3] - a[3]);
      if (sb === 'name') return S[a[0]].localeCompare(S[b[0]]);
      return (b[3] - a[3]) || (b[1] - a[1]);
    });

    if (cntEl) cntEl.textContent = q ? `${rows.length} / ${allRows.length}` : `${allRows.length} souvenirs`;
    document.getElementById('hero-souvenirs-list').innerHTML = rows.length ? `
      <table class="w-full text-xs border-collapse">
        <thead class="sticky top-0 z-10 bg-[var(--card)]">
          <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)] text-left">
            <th class="py-1.5 pr-2 font-medium">Souvenir</th>
            <th class="py-1.5 px-1.5 font-medium text-right">Given</th>
            <th class="py-1.5 px-1.5 font-medium text-right">Taken</th>
            <th class="py-1.5 px-1.5 font-medium text-right" title="Raw Win Rate Difference: WR Taken − WR Not Taken">ΔWR</th>
            <th class="py-1.5 pl-1.5 font-medium text-right">WPA</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-[var(--card-border)]">
          ${rows.map(r => {
            const sleeper = r[3] >= 5 && r[2] <= 25;
            const isCore = coreSouvSet.has(r[0]);
            const wd = r[5];
            const wrTip = r[4] != null ? `WR Taken: ${r[4]}%` : '';
            return `
              <tr class="hover:bg-[var(--background)]">
                <td class="py-1 pr-2">
                  <div class="min-w-0 flex items-center gap-1.5">
                    ${sqIcon(r[0], 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0')}
                    <span class="font-medium truncate max-w-[170px]" title="${esc(S[r[0]])}">${esc(S[r[0]])}</span>
                    ${isCore ? '<span class="px-1 py-0.5 rounded text-[10px] font-medium bg-[var(--background)] border border-[var(--card-border)] text-[var(--chart-1)] shrink-0">CORE</span>' : ''}
                    ${sleeper ? '<span class="px-1 py-0.5 rounded text-[10px] font-semibold bg-[var(--background)] border border-[var(--border)] text-[var(--warning)] shrink-0">SLEEPER</span>' : ''}
                  </div>
                </td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtInt(r[1])}</td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]" title="${r[6] != null ? fmtInt(r[6]) + ' taken' : ''}">${r[2]}%</td>
                <td class="py-1 px-1.5 text-right font-mono tabular-nums" title="${wrTip}" style="color:${wd == null ? 'var(--muted-foreground)' : (wd >= 0 ? 'var(--success)' : 'var(--error)')}">${fmtDiff(wd)}</td>
                <td class="py-1 pl-1.5 text-right font-mono tabular-nums font-semibold" style="color:${r[3]>=0?'var(--success)':'var(--error)'}">${fmtWpa(r[3])}</td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    ` : `<div class="text-xs text-[var(--muted-foreground)] py-4 text-center">${q ? `No souvenirs matching "${esc(state.heroSouvSearch)}".` : 'No souvenir samples for this tab in this difficulty.'}</div>`;
  }

  function renderHeroRoundPanels() {
    const sl = curSlice();
    const h = sl.heroes.find(x => x.key === state.selectedHero);
    const hd = h ? sl.hd[h.key] : null;
    if (!h || !hd) return;

    const allScopes = [
      ['all', 'All Rounds'], ['act1', 'Act 1 (R2–4)'], ['act2', 'Act 2 (R5–9)'], ['act3', 'Act 3 (R10–14)'],
      ['r2','R2'], ['r3','R3'], ['r4','R4'], ['r6','R6'], ['r7','R7'], ['r8','R8'], ['r9','R9'],
      ['r11','R11'], ['r12','R12'], ['r13','R13'], ['r14','R14']
    ].filter(([k]) => hd.sc[k]);

    if (!hd.sc[state.selectedScope]) state.selectedScope = 'all';

    document.getElementById('hero-round-title').textContent =
      `Shop Items for ${h.name} (${curDiffLabel()}) — ${allScopes.find(x => x[0] === state.selectedScope)?.[1] || state.selectedScope}`;

    const inp = document.getElementById('hero-shop-search');
    if (inp && inp.value !== state.heroShopSearch) inp.value = state.heroShopSearch;
    const clr = document.getElementById('hero-shop-search-clear');
    if (clr) clr.classList.toggle('hidden', !state.heroShopSearch);
    const sortSel = document.getElementById('hero-shop-sort');
    if (sortSel) sortSel.value = state.shopRankBy;

    document.getElementById('round-pills').innerHTML = allScopes.map(([k, lbl]) => {
      const act = k === state.selectedScope;
      return `<button onclick="selectScope('${k}')" class="px-2.5 py-1 rounded-full text-xs whitespace-nowrap border border-[var(--border)] cursor-pointer ${act ? 'bg-[var(--primary)] text-[var(--primary-foreground)]' : 'bg-[var(--background)] text-[var(--muted-foreground)]'}">${lbl}</button>`;
    }).join('');

    document.querySelectorAll('.shfilter-btn').forEach(btn => setBtnActive(btn, btn.dataset.shfilter === state.heroShopFilter));
    const minBtn = document.getElementById('hero-shop-min-btn');
    if (minBtn) {
      minBtn.className = 'px-2 py-1 rounded-lg border cursor-pointer transition ' + (
        state.heroShopMinOffers
          ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)] font-semibold'
          : 'bg-[var(--background)] text-[var(--muted-foreground)] border-[var(--border)] hover:text-[var(--foreground)]'
      );
    }

    const pool = DATA.pools[h.key] || { pi: [], pa: [], ps: [], pf: [] };
    const antSet = new Set(pool.pa || []);
    const souvSet = new Set([...(pool.ps || []), ...(pool.pf || [])]);
    const bucket = hd.sc[state.selectedScope] || [[], [], [], []];
    const q = (state.heroShopSearch || '').trim().toLowerCase();
    const flt = state.heroShopFilter;
    const minOff = state.heroShopMinOffers ? 10 : 0;
    const hasFilter = Boolean(q || flt !== 'all' || minOff > 0);

    const filterAndSort = (rawRows) => {
      const src = rawRows || [];
      let rows = src.filter(r => {
        if (minOff && r[1] < minOff) return false;
        if (q && !S[r[0]].toLowerCase().includes(q)) return false;
        if (flt === 'pos' && !(r[3] > 0)) return false;
        if (flt === 'neg' && !(r[3] < 0)) return false;
        if (flt === 'ant' && !antSet.has(r[0])) return false;
        return true;
      });
      const sb = state.shopRankBy;
      rows = rows.slice().sort((a, b) => {
        if (sb === 'w1k') return ((b[5] ?? -999) - (a[5] ?? -999)) || (b[3] - a[3]);
        if (sb === 'wd') return ((b[7] ?? -999) - (a[7] ?? -999)) || (b[3] - a[3]);
        if (sb === 'br') return (b[2] - a[2]) || (b[1] - a[1]);
        if (sb === 'o') return (b[1] - a[1]) || (b[3] - a[3]);
        if (sb === 'cost_asc') return ((a[4] || 0) - (b[4] || 0)) || (b[3] - a[3]);
        if (sb === 'cost_desc') return ((b[4] || 0) - (a[4] || 0)) || (b[3] - a[3]);
        if (sb === 'name') return S[a[0]].localeCompare(S[b[0]]);
        return (b[3] - a[3]) || (b[1] - a[1]);
      });
      return { rows, total: src.length };
    };

    const fCards = filterAndSort(bucket[0]);
    const fScrolls = filterAndSort(bucket[1]);
    const fLtos = filterAndSort(bucket[2]);
    const fComps = filterAndSort(bucket[3]);
    const totShown = fCards.rows.length + fScrolls.rows.length + fLtos.rows.length + fComps.rows.length;

    const catTabs = [
      ['all', `All 4 Panels (${totShown})`],
      ['cards', `Item Cards (${fCards.rows.length})`],
      ['scrolls', `Scrolls (${fScrolls.rows.length})`],
      ['ltos', `LTOs (${fLtos.rows.length})`],
      ['comps', `Components (${fComps.rows.length})`],
    ];
    document.getElementById('hero-shop-cat-tabs').innerHTML = catTabs.map(([k, lbl]) => {
      const act = state.heroShopTab === k;
      return `<button onclick="setHeroShopTab('${k}')" class="px-2.5 py-1 rounded-lg border whitespace-nowrap cursor-pointer transition ${act ? 'bg-[var(--primary)] text-[var(--primary-foreground)] border-[var(--primary)] font-semibold' : 'bg-[var(--background)] text-[var(--muted-foreground)] border-[var(--border)] hover:text-[var(--foreground)]'}">${lbl}</button>`;
    }).join('');

    const isExpanded = state.heroShopTab !== 'all';
    const gridEl = document.getElementById('hero-shop-grid');
    if (gridEl) gridEl.className = isExpanded ? 'grid grid-cols-1 gap-4' : 'grid grid-cols-1 lg:grid-cols-2 gap-4';

    const renderShopTable = (res, showCost, isSquare, allowSouvIcon) => {
      const rows = res.rows;
      if (!rows.length) {
        return `<div class="text-xs text-[var(--muted-foreground)] py-6 text-center">${hasFilter ? 'No items match the current search / filters.' : 'Not enough offers in this difficulty &amp; round yet.'}</div>`;
      }
      const isW1k = state.shopRankBy === 'w1k';
      const maxAbs = Math.max(4, ...rows.map(r => Math.abs((isW1k && r[5] != null ? r[5] : r[3]) || 0)));
      return `
        <table class="w-full text-xs border-collapse">
          <thead class="sticky top-0 z-10 bg-[var(--background)]">
            <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)] text-left">
              <th class="py-1.5 pr-2 font-medium">Item</th>
              ${showCost ? '<th class="py-1.5 px-1.5 font-medium text-right">Cost</th>' : ''}
              <th class="py-1.5 px-1.5 font-medium text-right">Given</th>
              <th class="py-1.5 px-1.5 font-medium text-right">Buy %</th>
              <th class="py-1.5 px-1.5 font-medium text-right" title="Raw Win Rate Difference: WR Bought − WR Passed">ΔWR</th>
              <th class="py-1.5 pl-2 font-medium text-right ${isExpanded ? 'w-40' : 'w-28'}">${isW1k ? 'WPA / 1k' : 'WPA'}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[var(--card-border)]">
            ${rows.map(r => {
              const name = S[r[0]];
              const isAnt = antSet.has(r[0]);
              const isSouv = allowSouvIcon && souvSet.has(r[0]);
              const metricVal = isW1k && r[5] != null ? r[5] : r[3];
              const pos = (metricVal || 0) >= 0;
              const barW = Math.min(100, (Math.abs(metricVal || 0) / maxAbs) * 100).toFixed(1);
              const ico = (isSquare || isSouv)
                ? sqIcon(r[0], 'w-6 h-6 rounded object-cover border border-[var(--border)] shrink-0')
                : itemIcon(r[0], 'w-7 h-5 rounded object-cover border border-[var(--border)] shrink-0');
              const wd = r[7];
              const wrTip = r[6] != null ? `WR Bought: ${r[6]}%` : '';
              const metricTxt = isW1k && r[5] != null
                ? `${r[5] > 0 ? '+' : ''}${r[5]}/1k`
                : fmtWpa(r[3]);
              const hasCodex = typeof IC_SIDX_TO_KEY !== 'undefined' && !!IC_SIDX_TO_KEY[r[0]];
              return `
                <tr class="hover:bg-[var(--card)]">
                  <td class="py-1.5 pr-2">
                    <div class="min-w-0 flex items-center gap-1.5">
                      ${ico}
                      ${hasCodex
                        ? `<button onclick="openItemInCodexBySidx(${r[0]}, '${esc(h.key)}')" class="font-medium truncate text-left hover:text-[var(--primary)] hover:underline cursor-pointer ${isExpanded ? 'max-w-[320px]' : 'max-w-[165px]'}" title="${esc(name)} — click to view cost &amp; build tree">${esc(name)}</button>`
                        : `<span class="font-medium truncate ${isExpanded ? 'max-w-[320px]' : 'max-w-[165px]'}" title="${esc(name)}">${esc(name)}</span>`}
                      ${isAnt ? '<span class="px-1 py-0.5 rounded text-[10px] font-semibold bg-[var(--card)] border border-[var(--border)] text-[var(--warning)] shrink-0">ANT</span>' : ''}
                      ${isSouv ? '<span class="px-1 py-0.5 rounded text-[10px] font-semibold bg-[var(--card)] border border-[var(--border)] text-[var(--chart-5)] shrink-0">SOUV</span>' : ''}
                    </div>
                  </td>
                  ${showCost ? `<td class="py-1.5 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${r[4] ? fmtInt(r[4]) + 'g' : '—'}</td>` : ''}
                  <td class="py-1.5 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${fmtInt(r[1])}</td>
                  <td class="py-1.5 px-1.5 text-right font-mono tabular-nums text-[var(--muted-foreground)]">${r[2]}%</td>
                  <td class="py-1.5 px-1.5 text-right font-mono tabular-nums" title="${wrTip}" style="color:${wd == null ? 'var(--muted-foreground)' : (wd >= 0 ? 'var(--success)' : 'var(--error)')}">${fmtDiff(wd)}</td>
                  <td class="py-1.5 pl-2">
                    <div class="flex items-center justify-end gap-1.5">
                      <div class="${isExpanded ? 'w-16' : 'w-10'} h-2 rounded-full bg-[var(--card)] overflow-hidden hidden sm:block">
                        <div class="h-full rounded-full bar-transition" style="width:${barW}%;background:${pos ? 'var(--success)' : 'var(--error)'}"></div>
                      </div>
                      <span class="font-mono tabular-nums font-semibold w-16 text-right" style="color:${pos ? 'var(--success)' : 'var(--error)'}">${metricTxt}</span>
                    </div>
                  </td>
                </tr>
              `;
            }).join('')}
          </tbody>
        </table>
      `;
    };

    const panels = [
      ['cards', 'hero-panel-cards', 'hero-shop-cards', 'hero-count-cards', 'hero-exp-cards', fCards, true, false, false],
      ['scrolls', 'hero-panel-scrolls', 'hero-shop-scrolls', 'hero-count-scrolls', 'hero-exp-scrolls', fScrolls, false, true, false],
      ['ltos', 'hero-panel-ltos', 'hero-shop-ltos', 'hero-count-ltos', 'hero-exp-ltos', fLtos, true, false, true],
      ['comps', 'hero-panel-comps', 'hero-shop-comps', 'hero-count-comps', 'hero-exp-comps', fComps, true, false, false],
    ];

    panels.forEach(([key, panelId, listId, cntId, expId, res, showCost, isSq, allowSouv]) => {
      const pEl = document.getElementById(panelId);
      const lEl = document.getElementById(listId);
      const cEl = document.getElementById(cntId);
      const eEl = document.getElementById(expId);
      const visible = state.heroShopTab === 'all' || state.heroShopTab === key;
      if (pEl) pEl.classList.toggle('hidden', !visible);
      if (cEl) cEl.textContent = hasFilter ? `${res.rows.length} / ${res.total}` : `${res.total} items`;
      if (eEl) eEl.textContent = state.heroShopTab === key ? '← Show All 4' : 'Expand →';
      if (lEl) {
        lEl.className = `overflow-y-auto overflow-x-auto item-scroll ${isExpanded ? 'max-h-[520px]' : 'max-h-[380px]'} pr-1`;
        if (visible) lEl.innerHTML = renderShopTable(res, showCost, isSq, allowSouv);
      }
    });
  }

  function renderHeroCurve() {
    const hd = curSlice().hd[state.selectedHero];
    const el = document.getElementById('hero-curve-svg');
    if (!hd || !hd.cv.length) {
      el.innerHTML = '<div class="text-xs text-[var(--muted-foreground)] py-6 text-center">No round curve data in this difficulty.</div>';
      return;
    }
    const pts = hd.cv;
    const isNw = state.curveMetric === 'nw';
    const isD = state.curveMetric === 'd';
    const wi = isNw ? 1 : (isD ? 5 : 3);
    const li = isNw ? 2 : (isD ? 6 : 4);
    const W = 520, H = 210, pad = { l: 52, r: 18, t: 16, b: 28 };
    const maxR = Math.max(14, ...pts.map(p => p[0]));
    const maxV = Math.max(isD ? 0.5 : 100, ...pts.map(p => Math.max(p[wi] || 0, p[li] || 0)));
    const x = (r) => pad.l + ((r - 1) / Math.max(1, maxR - 1)) * (W - pad.l - pad.r);
    const y = (v) => H - pad.b - (v / maxV) * (H - pad.t - pad.b);

    const wPts = pts.filter(p => p[wi] != null);
    const lPts = pts.filter(p => p[li] != null);
    const pathW = wPts.map((p, i) => `${i===0?'M':'L'}${x(p[0]).toFixed(1)},${y(p[wi]).toFixed(1)}`).join(' ');
    const pathL = lPts.map((p, i) => `${i===0?'M':'L'}${x(p[0]).toFixed(1)},${y(p[li]).toFixed(1)}`).join(' ');

    const yTicks = [0, 0.5, 1].map(f => {
      const val = isD ? Number((maxV * f).toFixed(2)) : Math.round(maxV * f);
      const yy = y(val);
      return `<line x1="${pad.l}" x2="${W-pad.r}" y1="${yy}" y2="${yy}" stroke="var(--card-border)" stroke-dasharray="3,3" />
              <text x="${pad.l-6}" y="${yy+4}" text-anchor="end" font-size="12" fill="var(--muted-foreground)">${isD ? val : fmtM(val)}</text>`;
    }).join('');
    const xTicks = [1, 4, 7, 10, 14].filter(r => r <= maxR).map(r =>
      `<text x="${x(r)}" y="${H-6}" text-anchor="middle" font-size="12" fill="var(--muted-foreground)">R${r}</text>`
    ).join('');

    el.innerHTML = `
      <div class="flex items-center gap-4 text-xs text-[var(--muted-foreground)] mb-1">
        <span class="inline-flex items-center gap-1.5"><span class="w-3 h-1 rounded inline-block" style="background:var(--success)"></span>Winning Runs</span>
        <span class="inline-flex items-center gap-1.5"><span class="w-3 h-1 rounded inline-block" style="background:var(--error)"></span>Losing Runs</span>
      </div>
      <svg viewBox="0 0 ${W} ${H}" class="w-full h-auto min-w-[320px]">
        ${yTicks}${xTicks}
        ${pathL ? `<path d="${pathL}" fill="none" stroke="var(--error)" stroke-width="2" stroke-dasharray="4,3" />` : ''}
        ${pathW ? `<path d="${pathW}" fill="none" stroke="var(--success)" stroke-width="2.5" />` : ''}
        ${wPts.map(p => `<circle cx="${x(p[0]).toFixed(1)}" cy="${y(p[wi]).toFixed(1)}" r="3.2" fill="var(--success)"><title>R${p[0]} Win: ${isD ? p[wi] + ' d' : fmtInt(p[wi])} | Loss: ${p[li] != null ? (isD ? p[li] + ' d' : fmtInt(p[li])) : '-'}</title></circle>`).join('')}
      </svg>
    `;
  }

