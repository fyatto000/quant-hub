(() => {
  const PREFS_KEY = "quant_hub_ui_prefs_v1";
  const DEFAULT_NEBULA_ZOOM = 0.85;
  const HUB_ACCENTS = {
    watchlist: "#ffd38a",
    sentiment: "#fb7185",
    alpha: "#facf87",
    factors: "#f8cd86",
    quant: "#fbbf24",
    review: "#34d399",
    paper: "#facf87",
    monitor: "#fb923c",
    workbench: "#f0e6d3",
  };
  const uiState = {
    activeHub: "watchlist",
    col2Sig: "",

    factorGroup: "active",
    quantGroup: "ashare_core",
    reviewGroup: "pending",
    paperSub: "positions",
    monitorSub: "rules",
    sentimentSub: "cycle",
    alphaSub: "weights",
    workbenchSub: "focus",
    orientation: "horizontal", // horizontal | vertical
    zoom: DEFAULT_NEBULA_ZOOM,
    tx: 0,
    ty: 0,
    userTransformed: false,
    panning: false,
    panStartX: 0,
    panStartY: 0,
    panOrigX: 0,
    panOrigY: 0,
    dragCard: null,
    dragStartX: 0,
    dragStartY: 0,
    dragOrigDx: 0,
    dragOrigDy: 0,
    diagramKey: null,
    floatNodes: [],
    prefs: { stardust: true, particles: true, drag: true, float: true, cardStyle: "aurora" },
    inited: false,
    refreshTimer: null,
  };

  const getQ = () => window.quantHub || null;
  const el = (id) => document.getElementById(id);

  function applyCardStyle() {
    const allowed = ["aurora", "glass", "obsidian", "neon"];
    const styleName = allowed.includes(uiState.prefs.cardStyle) ? uiState.prefs.cardStyle : "aurora";
    uiState.prefs.cardStyle = styleName;
    document.body.classList.remove("card-style-aurora", "card-style-glass", "card-style-obsidian", "card-style-neon");
    document.body.classList.add(`card-style-${styleName}`);
    if (el("opt-card-style")) el("opt-card-style").value = styleName;
    if (el("nebula-style-quick")) el("nebula-style-quick").value = styleName;
  }

  function loadPrefs() {
    try {
      const saved = JSON.parse(localStorage.getItem(PREFS_KEY) || "{}");
      uiState.prefs = {
        stardust: saved.stardust !== false,
        particles: saved.particles !== false,
        drag: saved.drag !== false,
        float: saved.float !== false,
        cardStyle: ["aurora", "glass", "obsidian", "neon"].includes(saved.cardStyle) ? saved.cardStyle : "aurora",
      };
    } catch {
      // ignore storage errors
    }
    if (el("opt-stardust")) el("opt-stardust").checked = uiState.prefs.stardust;
    if (el("opt-particles")) el("opt-particles").checked = uiState.prefs.particles;
    if (el("opt-drag")) el("opt-drag").checked = uiState.prefs.drag;
    if (el("opt-float")) el("opt-float").checked = uiState.prefs.float;
    applyFloatPref();
    applyCardStyle();
  }

  function applyFloatPref() {
    document.body.classList.toggle("nebula-float-on", Boolean(uiState.prefs.float));
  }

  function savePrefs() {
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(uiState.prefs));
    } catch {
      // ignore
    }
  }

  /* ---------- 1. Ambient Stardust Background ---------- */
  function initStardust() {
    const sky = el('bg-stardust');
    sky.hidden = !uiState.prefs.stardust;
    // Restoring a window can fire resize without a size change. Assigning
    // canvas.width even to itself clears the full-page background.
    let timer;
    function paintSky() {
      if (sky.hidden || document.hidden || !window.innerWidth || !window.innerHeight) return;
      if (sky.width !== window.innerWidth || sky.height !== window.innerHeight) Atlas.stars(sky);
    }
    function queueSky() {
      clearTimeout(timer);
      if (!document.hidden) timer = setTimeout(paintSky, 140);
    }
    paintSky();
    el("opt-stardust")?.addEventListener("change", e => {
      sky.hidden = !e.target.checked;
      if (sky.hidden) sky.width = sky.height = 0;
      else paintSky();
    });
    window.addEventListener("resize", queueSky);
    document.addEventListener("visibilitychange", queueSky);
  }

  function initNebulaCore() {
    Atlas.paintCore(el('nebula-core-canvas'));
  }

  function applyStageTransform() {
    const stage = el("nebula-stage");
    if (stage) {
      stage.style.transform =
        uiState.tx === 0 && uiState.ty === 0 && uiState.zoom === 1
          ? "none"
          : `translate3d(${uiState.tx}px, ${uiState.ty}px, 0) scale(${uiState.zoom})`;
    }
    const lbl = el("nebula-zoom-label");
    const percent = `${Math.round(uiState.zoom * 100)}%`;
    if (lbl && lbl.textContent !== percent) lbl.textContent = percent;
  }

  function getDefaultZoom() {
    return window.innerWidth <= 900 ? 1.0 : DEFAULT_NEBULA_ZOOM;
  }

  function applyDefaultViewport() {
    const vp = el("nebula-viewport");
    const z = getDefaultZoom();
    uiState.zoom = z;
    if (vp && z !== 1.0 && vp.clientWidth > 0 && vp.clientHeight > 0) {
      uiState.tx = Math.round((vp.clientWidth * (1 - z)) / 2);
      uiState.ty = Math.round((vp.clientHeight * (1 - z)) / 2);
    } else {
      uiState.tx = 0;
      uiState.ty = 0;
    }
    applyStageTransform();
  }

  function setZoomCentered(nextZoom) {
    el("nebula-viewport").classList.add("zoom-interactive");
    const vp = el("nebula-viewport");
    const oldZ = uiState.zoom || 1;
    const clamped = Math.min(1.45, Math.max(0.65, Number(nextZoom.toFixed(2))));
    if (vp && window.innerWidth > 900 && vp.clientWidth > 0 && vp.clientHeight > 0) {
      const cx = vp.clientWidth / 2;
      const cy = vp.clientHeight / 2;
      const ratio = clamped / oldZ;
      uiState.tx = Math.round(cx - (cx - uiState.tx) * ratio);
      uiState.ty = Math.round(cy - (cy - uiState.ty) * ratio);
    }
    uiState.zoom = clamped;
    uiState.userTransformed = true;
    applyStageTransform();
    scheduleDraw();
  }

  function resetViewport() {
    uiState.userTransformed = false;
    document.querySelectorAll(".nebula-hub-node, .nebula-node-card, .nebula-detail-card").forEach((n) => {
      n.dataset.dx = "0";
      n.dataset.dy = "0";
      n.style.transform = "";
      n.style.translate = "";
    });
    applyDefaultViewport();
    scheduleDraw();
  }

  /* ---------- 4. SVG Bezier Connections & Analytical Flowing Particles ---------- */
  function stagePoint(node, side, sRect, z) {
    const nRect = node.getBoundingClientRect();
    let fy = 0;
    const rawTr = getComputedStyle(node).translate;
    if (rawTr && rawTr !== "none") {
      const parts = rawTr.split(/\s+/);
      if (parts.length >= 2) fy = parseFloat(parts[1]) || 0;
    }
    const left = (nRect.left - sRect.left) / z;
    const top = (nRect.top - sRect.top) / z - fy;
    const w = nRect.width / z;
    const h = nRect.height / z;
    let cy = top + h / 2;
    const scrollCol = node.closest(".nebula-col, .nebula-hub-col");
    if (scrollCol && scrollCol.scrollHeight > scrollCol.clientHeight + 2) {
      const cRect = scrollCol.getBoundingClientRect();
      const colTop = (cRect.top - sRect.top) / z;
      const colBottom = (cRect.bottom - sRect.top) / z;
      if (colBottom - colTop > 28) {
        cy = Math.max(colTop + 14, Math.min(colBottom - 14, cy));
      }
    }
    if (side === "left") return { x: left, y: cy };
    if (side === "right") return { x: left + w, y: cy };
    if (side === "top") return { x: left + w / 2, y: top };
    if (side === "bottom") return { x: left + w / 2, y: top + h };
    return { x: left + w / 2, y: cy };
  }

  function buildBezierGeom(p1, p2, vertical) {
    if (vertical) {
      const dy = (p2.y - p1.y) * 0.52;
      const c1 = { x: p1.x, y: p1.y + dy };
      const c2 = { x: p2.x, y: p2.y - dy };
      return {
        d: `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} C ${c1.x.toFixed(1)} ${c1.y.toFixed(1)}, ${c2.x.toFixed(1)} ${c2.y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`,
        p0: p1,
        c1,
        c2,
        p3: p2,
      };
    }
    const dx = (p2.x - p1.x) * 0.52;
    const c1 = { x: p1.x + dx, y: p1.y };
    const c2 = { x: p2.x - dx, y: p2.y };
    return {
      d: `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} C ${c1.x.toFixed(1)} ${c1.y.toFixed(1)}, ${c2.x.toFixed(1)} ${c2.y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`,
      p0: p1,
      c1,
      c2,
      p3: p2,
    };
  }

  function drawConnections() {
    const svg = el("nebula-svg");
    const core = el("nebula-core-wrap");
    if (!svg || !core) return;
    const tab = el("tab-nebula");
    if (!tab || document.hidden || !tab.classList.contains("active")) return;

    if (window.matchMedia("(max-width: 900px)").matches) {
      svg.replaceChildren();
      stopFlows();
      return;
    }
    const vertical = uiState.orientation === "vertical";
    const srcSide = vertical ? "bottom" : "right";
    const dstSide = vertical ? "top" : "left";
    const stage = el("nebula-stage");
    const bounds = stage.getBoundingClientRect();
    const zoom = bounds.width / stage.offsetWidth || uiState.zoom || 1;
    const getStagePoint = (node, side) => stagePoint(node, side, bounds, zoom);
    const corePt = getStagePoint(core, vertical ? "bottom" : "center");

    // Read layout before writing to SVG, including during drag and scroll.
    const edges = [];
    const addEdge = (p1, p2, cls) => edges.push({geom:buildBezierGeom(p1,p2,vertical), cls});

    // 1. Core -> Hubs
    let activeHubEl = null;
    document.querySelectorAll(".nebula-hub-node").forEach((hub) => {
      if (hub.hidden) return;
      const isAct = hub.classList.contains("active");
      if (isAct) activeHubEl = hub;
      const pt = getStagePoint(hub, dstSide);
      addEdge(corePt, pt, isAct ? "active" : "soft");
    });

    // 2. Active Hub -> Col 2 cards
    const col2Cards = [...document.querySelectorAll("#nebula-col-2 .nebula-node-card")];
    const activeCol2El = col2Cards.find(c=>c.classList.contains("active")) ||
      (uiState.activeHub === "watchlist" ? null : col2Cards[0]);
    if (activeHubEl) {
      const hOut = getStagePoint(activeHubEl, srcSide);
      col2Cards.forEach((c) => {
        const isAct = c === activeCol2El;
        if (!vertical && !isAct) {
          if (uiState.activeHub === "watchlist") return;
          const rect = c.getBoundingClientRect(), column = c.parentElement.getBoundingClientRect();
          if (rect.bottom < column.top || rect.top > column.bottom) return;
        }
        addEdge(hOut, getStagePoint(c, dstSide), isAct ? "active" : "soft");
      });
    }

    // 3. Active Col 2 card -> Col 3 cards/detail
    const col3Cards = [...document.querySelectorAll("#nebula-col-3 .nebula-node-card, #nebula-col-3 .nebula-detail-card")];
    if (!activeCol2El && activeHubEl && col3Cards.length) {
      addEdge(getStagePoint(activeHubEl, srcSide), getStagePoint(col3Cards[0], dstSide), "soft");
    }
    if (activeCol2El && col3Cards.length) {
      const cOut = getStagePoint(activeCol2El, srcSide);
      col3Cards.forEach((c, idx) => {
        addEdge(cOut, getStagePoint(c, dstSide), idx === 0 ? "active" : "soft");
      });
    }

    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const key = [reduced, uiState.prefs.particles, uiState.prefs.float,
                 ...edges.map(e => e.cls + e.geom.d)].join("|");
    if (key === uiState.diagramKey) return;

    stopFlows();
    svg.replaceChildren();
    const appendPath = (d, cls) => {
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", d);
      path.setAttribute("class", cls);
      svg.appendChild(path);
    };
    const activeEdges = [];
    for (const edge of edges) {
      if (edge.cls === "active") {
        appendPath(edge.geom.d, "nebula-edge-glow");
        activeEdges.push(edge);
      }
      appendPath(edge.geom.d, "nebula-edge " + edge.cls);
    }
    uiState.diagramKey = key;
    const layer = el("nebula-flow");
    const motions = el("nebula-core-wrap").getAnimations({subtree:true})
      .filter(motion => motion.animationName === "spin" || motion.animationName === "breathe");
    if (reduced) return;
    if (!uiState.prefs.particles) return runAmbient(motions);
    const duration = 1 / 0.00038;
    activeEdges.forEach(({geom},idx) => {
      const dot = document.createElement("span");
      dot.className = "flow-dot";
      layer.appendChild(dot);
      const {p0,c1,c2,p3} = geom;
      const frames = Array.from({length:129}, (_, i) => {
        const t = i / 128, u = 1-t;
        const pos = axis => (u*u*u*p0[axis] + 3*u*u*t*c1[axis] +
                          3*u*t*t*c2[axis] + t*t*t*p3[axis]).toFixed(2);
        return {transform:"translate3d(" + pos("x") + "px," + pos("y") + "px,0)"};
      });
      const animation = dot.animate(frames, {duration, iterations:Infinity, delay:-duration*((idx*.31)%1)});
      motions.push(animation);
    });
    runAmbient(motions);
  }

  // Advance only the decorative orbits and dots, never the chart or pointer effects.
  // Sample the real timeline so pausing or skipping a tick does not slow the motion.
  let ambientTimer;
  function runAmbient(motions) {
    if (!motions.length) return;
    for (const motion of motions) motion.pause();
    function tick() {
      if (document.hidden || !el("tab-nebula").classList.contains("active")) return;
      const now = performance.now();
      for (const motion of motions) motion.currentTime = now;
      ambientTimer = setTimeout(tick, 1000/30);
    }
    tick();
  }

  function stopFlows() {
    uiState.diagramKey = null;
    clearTimeout(ambientTimer);
    const layer = el("nebula-flow");
    if (!layer) return;
    for (const motion of layer.getAnimations({subtree:true})) motion.cancel();
    layer.replaceChildren();
  }

  let drawQueued = false;
  function scheduleDraw() {
    if (drawQueued) return;
    drawQueued = true;
    requestAnimationFrame(() => {
      drawQueued = false;
      drawConnections();
    });
  }

  function quoteDigits(key) {
    return /^(50|51|52|56|58|15|16|18)/.test(String(key).split(':').pop()) ? 3 : 2;
  }

  // Board history may require a sample of member securities. Fetch only
  // visible rows, one at a time, and stop scheduling when the tab is hidden.
  const visibleBoards = new Set();
  const boardRetry = new Map();
  let boardObserver, warming = false;

  async function warmBoardRows() {
    const q = getQ();
    if (!q || warming) return;
    warming = true;
    try {
      while (!document.hidden && uiState.activeHub==="watchlist" && el("tab-nebula").classList.contains("active")) {
        const now = Date.now();
        const ttl = q.historyCacheTtlMs();
        const row = [...visibleBoards].find(r=>{
          const k = r.dataset.key;
          const cached = q.state.historyCache.get(k);
          return r.isConnected && (!cached || now-cached.ts>=ttl) && now >= (boardRetry.get(k)||0);
        });
        if (!row) break;
        const key = row.dataset.key;
        boardRetry.set(key,now+60000);
        try {
          await q.requestBoardHistory(key, {preview:true});
        } catch (err) {
          if (!row.isConnected || q.state.historyCache.has(key)) continue;
          const box = row.querySelector(".quote-data");
          box.textContent = "暂无日线";
          box.title = err.message + " · 点击重试";
        }
      }
    } finally {
      warming = false;
    }
  }

  function observeBoards(col) {
    boardObserver?.disconnect();
    visibleBoards.clear();
    boardRetry.clear();
    if (uiState.activeHub!=="watchlist" || !getQ().state.boardWatchlist?.length) return;
    boardObserver ??= new IntersectionObserver(entries=>{
      for (const entry of entries) {
        if (entry.isIntersecting && entry.target.isConnected) visibleBoards.add(entry.target);
        else visibleBoards.delete(entry.target);
      }
      warmBoardRows();
    });
    col.querySelectorAll('.quote-row[data-key^="TDX:"]').forEach(row=>boardObserver.observe(row));
  }

  const renderedQuotes = new WeakMap();
  function updateQuote(key) {
    const q = getQ();
    if(!q) return;
    el('nebula-col-2').querySelectorAll('.quote-row').forEach(row=>{
      if(key && row.dataset.key !== key) return;
      const data = q.state.historyCache.get(row.dataset.key)?.data;
      const bars = data?.bars;
      if (!bars || bars.length<2) return;
      // History responses replace the bars array. A WeakMap never pins a detached row.
      const quote = row.querySelector('.quote-data');
      if (renderedQuotes.get(quote)?.bars === bars) return;
      const last = bars.at(-1);
      const prev = bars.at(-2);
      const ref = data.indexReference;
      const price = ref?.close ?? last.close;
      const previous = ref?.previous ?? prev.close;
      const pct = previous ? (price/previous-1)*100 : null;
      quote.className = 'quote-data ' + (pct>0?'up':pct<0?'down':'flat');
      quote.title = data.is_board ? last.date+" · "+data.data_source : last.date;
      if (data.is_board) {
        const label = row.querySelector(".quote-name small");
        if (ref) quote.title = ref.stamp+" · 东财分时 "+ref.code;
        const kind = ref ? "东财" : data.data_source?.includes("估算") ? "估算" : "板块";
        if (label) label.textContent = kind+" · "+row.dataset.key.slice(4);
      }
      const content = Atlas.spark(ref?.spark || bars) + '<span><b>'+price.toFixed(quoteDigits(row.dataset.key))+
        '</b><small>'+(pct===null?'—':q.fmtPct(pct))+'</small></span>';
      if (renderedQuotes.get(quote)?.content !== content) quote.innerHTML = content;
      renderedQuotes.set(quote, {bars, content});
    });
  }

  const mainHubs = new Set(["watchlist", "sentiment", "quant", "paper", "alpha"]);
  let showAllHubs = false;

  function renderHubColumn() {
    const q = getQ();
    if (!q) return;
    const s = q.state;
    const factors = s.factors || [];
    const activeFactors = factors.filter((f) => f.status === "active").length;
    const picksCount = s.topPicks?.length ?? "—";
    const rev = s.reviewData || {};
    const pendingCount = rev.pending_count ?? 0;
    const posCount = s.paperSnapshot?.summary?.position_count ?? (s.paperSnapshot?.positions || []).length ?? 0;
    const ruleCount = (s.monitorData?.rules || []).length;
    const sentTemp = s.sentimentData?.latest?.sentiment_score ?? "--";
    const metaCount = (s.metaOverview?.forecasts || []).length;

    const hubs = [
      { id: "watchlist", title: "自选标的", sub: "WATCHLIST", count: ((s.watchlist || []).length + (s.boardWatchlist || []).length) },
      { id: "sentiment", title: "情绪梯队", sub: "SENTIMENT", count: sentTemp === "--" ? "--" : `${sentTemp}°` },
      { id: "alpha", title: "自进化算法", sub: "META-ALPHA", count: metaCount },
      { id: "factors", title: "量化因子", sub: "FACTORS", count: factors.length || activeFactors },
      { id: "quant", title: "选股策略", sub: "STRATEGIES", count: picksCount },
      { id: "review", title: "预测复盘", sub: "REVIEW DB", count: pendingCount + (rev.settled_count ?? 0) },
      { id: "paper", title: "模拟交易", sub: "PAPER TRADE", count: posCount },
      { id: "monitor", title: "监控推送", sub: "MONITOR", count: ruleCount },
      { id: "workbench", title: "AI工作台", sub: "WORKBENCH", count: s.healthData?.cuda_available ? "GPU" : "CPU" },
    ];

    const col = el("nebula-hub-col");
    if (!col) return;
    if (!col.children.length) col.innerHTML = hubs.map(h =>
      `<button class="nebula-hub-node" type="button" data-hub="${h.id}" style="--accent:${HUB_ACCENTS[h.id]}">
         <span class="hub-icon">${Atlas.icon(h.id)}</span>
         <span class="hub-title">${h.title}<small>${h.sub}</small></span>
         <span class="hub-count"></span>
       </button>`).join('');
    hubs.forEach((h,i)=>{
      const button=col.children[i];
      const active=h.id===uiState.activeHub;
      button.hidden = !showAllHubs && !active && !mainHubs.has(h.id);
      button.classList.toggle('active',active);
      button.setAttribute('aria-pressed',active);
      const count = button.querySelector('.hub-count');
      if (count.textContent !== String(h.count)) count.textContent = h.count;
    });
  }

  function setCol2IfChanged(col2, sig, htmlBuilder, activeMatcher) {
    if (uiState.col2Sig === sig && col2.children.length > 0) {
      if (activeMatcher) {
        col2.querySelectorAll(".nebula-node-card").forEach((card) => {
          card.classList.toggle("active", Boolean(activeMatcher(card)));
        });
      }
      return false;
    }
    uiState.col2Sig = sig;
    col2.scrollTop = 0;
    col2.innerHTML = htmlBuilder();
    observeBoards(col2);
    return true;
  }

  // Several independent startup requests refresh the hubs. Keep the current
  // detail DOM (chart, pointer position, drag and scroll state) until its inputs change.
  let previousDetail = "";
  function renderBranchColumns() {
    const q = getQ();
    const col2 = el("nebula-col-2");
    const col3 = el("nebula-col-3");
    if (!q || !col2 || !col3) return;
    let detailHTML = "";
    let chartData = null;
    const accent = HUB_ACCENTS[uiState.activeHub] || "#f2d594";
    el("nebula-stage")?.style.setProperty("--hub-accent", accent);
    el("nebula-layout")?.style.setProperty("--hub-accent", accent);
    const s = q.state;
    const oldCol = uiState.col2Sig;
    const esc = q.escapeHtml;

    if (uiState.activeHub === "watchlist") {
      const list = [...(s.boardWatchlist || []), ...(s.watchlist || [])];
      const failed = s.boardLoadError && list.some(w=>w.canonical_key===s.boardLoadError.key) ? s.boardLoadError : null;
      const key = s.symbolLoading ? s.loadingKey : failed?.key || s.canonicalKey;
      const board = Boolean(key?.startsWith("TDX:"));
      const picked = list.find(w=>w.canonical_key===key || w.code===key);
      const curSel = picked?.canonical_key || key;
      const waiting = !s.watchlistLoaded && !list.length;
      const watchSig = waiting ? 'watch:loading' : 'watch:' + JSON.stringify(list.map(w=>[w.canonical_key,w.name]));
      const built = setCol2IfChanged(col2, watchSig, () => list.length
        ? list.map(w=>`
          <div class="nebula-node-card quote-row ${w.canonical_key===curSel?'active':''}"
              data-act="select-watch" role="button" tabindex="0" title="${esc(w.name)}" data-key="${esc(w.canonical_key)}">
            <span class="quote-name"><b>${esc(w.name)}</b><small>${w.type==="board"?"板块 · ":""}${esc(w.code)}</small></span>
            <div class="quote-data"><span>${w.type==="board"?"加载中…":"—"}</span></div>
            <div class="row-tools">
              <span class="drag-grip" title="拖动卡片">⠿</span>
              <button data-act="del-watch" data-key="${esc(w.canonical_key)}" title="从自选移除" aria-label="移除${esc(w.name)}">${Atlas.icon('close')}</button>
            </div>
          </div>`).join('')
        : waiting ? '<div class="quote-placeholder" aria-label="正在读取自选"></div>'
        : '<div class="nebula-node-card">自选列表为空，请先搜索标的并加入自选。</div>',
        card => card.dataset.key === curSel);
      if (built) updateQuote();
      else updateQuote(curSel);
      const selected = col2.querySelector('.active');
      if (selected && (built || col2.dataset.selected !== curSel)) {
        if (window.innerWidth <= 680) col2.scrollLeft = selected.offsetLeft - 1;
        const top = selected.offsetTop;
        if (top < col2.scrollTop || top+selected.offsetHeight > col2.scrollTop+col2.clientHeight)
          col2.scrollTop = top - col2.clientHeight/2 + selected.offsetHeight/2;
      }
      col2.dataset.selected = curSel || '';
      const bars = s.symbolLoading || failed ? [] : (s.histBars || []);
      const last = bars.at(-1);
      const prev = bars.at(-2);
      const history = board && last ? s.historyCache.get(key)?.data : null;
      const ref = history?.indexReference;
      const price = ref?.close ?? last?.close;
      const previous = ref?.previous ?? prev?.close;
      const diff = previous ? price-previous : null;
      const ratio = previous ? diff/previous*100 : null;
      const dir = ratio===null || !diff ? '' : diff>0 ? 'up' : 'down';
      const dec = quoteDigits(key);
      const format = v => Number.isFinite(v) ? v.toFixed(dec) : '—';
      const cardName = picked?.name || (s.symbolLoading ? "正在加载" : s.name || "行情概览");
      const f = board ? null : s.forecast;
      const source = board ? (history?.data_source || "板块日线") :
        (s.isIndex ? "指数日线" : "前复权日线");
      const code = String((s.symbolLoading ? key : curSel) || '').replace(/^XSHG:/,'沪市 · ').replace(/^XSHE:/,'深市 · ').replace(/^TDX:/,'板块 · ');
      const stat = (label,value)=>`<div><small>${label}</small><b>${value}</b></div>`;
      detailHTML = `<article class="nebula-detail-card quote-detail">
        <div class="node-head">
          <div class="quote-identity"><strong>${esc(cardName)}</strong><span>${esc(code)}</span></div>
          <span class="drag-grip" title="拖动详情卡">⠿</span>
        </div>
        <div class="last-price">
          <strong>${format(price)}</strong>
          <span class="${dir}">${diff>0?'+':''}${format(diff)}　${ratio===null?'':q.fmtPct(ratio)}</span>
        </div>
        <div class="quote-stamp" title="${esc(source)}">${ref
          ? `东财 ${esc(ref.code)} · ${esc(ref.stamp)}<br><b>下方为样本估算日线</b> · ${esc(last.date)} · 收 ${format(last.close)}`
          : last ? esc(last.date) + "　·　" + esc(source) : "—"}</div>
        <div class="range">
          ${[20,60,120,180].map(d=>`<button data-days="${d}">${d}日</button>`).join('')}
          <span></span>
          <button title="走势" aria-label="走势" data-mode="line">${Atlas.icon('line')}</button>
          <button title="K 线" aria-label="K 线" data-mode="candle">${Atlas.icon('candle')}</button>
        </div>
        <div class="quote-chart${last ? "" : " pending-quote"}" aria-label="行情走势及成交量">${last ? "" : (s.symbolLoading ? "正在加载行情…" : esc(failed?.message || el("active-meta")?.textContent || "暂无行情"))}</div>
        <div class="quote-stats">
          ${stat(ref?'估算开盘':'开盘',format(last?.open))}${stat('最高',format(last?.high))}${stat('最低',format(last?.low))}
          ${stat(ref?'样本成交额':'成交额',last?.amount>0?(last.amount/1e8).toFixed(2)+'亿':'—')}
        </div>
        ${f ? `<div class="prediction">Kronos 上涨概率 ${(f.up_probability*100).toFixed(1)}% · 预期收益 ${q.fmtPct(f.expected_return_pct)}</div>`:''}
        <div class="quote-actions${board ? " board-actions" : ""}">
          ${board ? `<button class="btn btn-primary" data-act="board-detail" data-key="${esc(key)}">板块成分</button>` :
            `<button class="btn btn-primary" data-act="go-kronos" ${!last?'disabled':''}>${Atlas.icon('spark')}Kronos 预测</button>`}
          ${failed ? `<button class="btn btn-secondary" data-act="select-watch" data-key="${esc(key)}">重试日线</button>` :
            `<button class="btn btn-secondary" data-act="go-workbench" ${s.symbolLoading?"disabled":""}>${Atlas.icon('candle')}专业图表</button>`}
          ${board ? "" : '<button class="btn btn-secondary" data-act="open-ai-drawer" aria-label="AI 研判" title="AI 研判">AI</button>'}
        </div>
      </article>`;
      if (last) chartData = {bars, dec, board};
    } else if (uiState.activeHub === "factors") {
      const factors = s.factors || [];
      const groups = [
        { id: "active", title: "活跃入库因子", sub: "参与每日选股打分与回测", items: factors.filter((f) => f.status === "active") },
        { id: "candidate", title: "候选观察池", sub: "RD-Agent 新生成待人工启用", items: factors.filter((f) => f.status === "candidate") },
        { id: "rejected", title: "未晋升 / 停用因子", sub: "未达到 ICIR 门槛或已停用", items: factors.filter((f) => f.status !== "active" && f.status !== "candidate") },
      ];
      const factorSig = `factors:${groups.map((g) => g.items.length).join(":")}`;
      setCol2IfChanged(
        col2,
        factorSig,
        () =>
          groups
            .map(
              (g, i) => `<div class="nebula-node-card ${uiState.factorGroup === g.id ? "active" : ""}" data-act="select-factor-group" data-group="${g.id}" style="animation-delay:${Math.min(i * 14, 140)}ms">
            <div class="node-head">
              <div class="node-title">${g.title} (${g.items.length})</div>
              <span class="drag-grip">⠿</span>
            </div>
            <div class="node-sub">${g.sub}</div>
          </div>`,
            )
            .join(""),
        (card) => card.dataset.group === uiState.factorGroup,
      );

      const activeGrp = groups.find((g) => g.id === uiState.factorGroup) || groups[0];
      detailHTML = activeGrp.items.length
        ? activeGrp.items
            .slice(0, 10)
            .map((f, i) => {
              const m = f.metrics || {};
              return `<div class="nebula-node-card" style="animation-delay:${i * 25}ms">
                <div class="node-head">
                  <div class="node-title">${esc(f.title)}</div>
                  <div style="display:flex;gap:4px;align-items:center;">
                    <span class="drag-grip">⠿</span>
                    <button class="btn btn-secondary btn-xs" data-act="toggle-factor" data-id="${f.id}" type="button">${f.status === "active" ? "停用" : "启用"}</button>
                  </div>
                </div>
                <div class="node-sub">${esc(f.name)} · ${esc(f.category)}</div>
                <div class="node-metrics">
                  <span class="muted">RankIC ${m.oos_rank_ic ?? "--"} · ICIR ${m.oos_icir ?? "--"}</span>
                  <span class="${(m.oos_excess_ann_return_pct || 0) >= 0 ? "up" : "down"}">${m.oos_excess_ann_return_pct !== undefined ? q.fmtPct(m.oos_excess_ann_return_pct) : "--"}</span>
                </div>
              </div>`;
            })
            .join("")
        : `<div class="nebula-node-card"><div class="node-title">该分组暂无因子</div><button class="btn btn-amber btn-xs" style="margin-top:8px;" data-act="go-quant" type="button">前往 RD-Agent 进化因子</button></div>`;
    } else if (uiState.activeHub === "quant") {
      const pools = [
        { id: "ashare_core", title: "A股核心龙头池 (30只)", sub: "ICIR 多因子 / LightGBM 样本外验证" },
        { id: "etf_core", title: "核心 ETF 轮动池 (20只)", sub: "宽基 + 行业风格低波轮动" },
        { id: "mixed_all", title: "A股 + ETF 全池 (50只)", sub: "全市场跨资产多因子选股" },
      ];
      const quantSig = `quant:${pools.map((p) => p.id).join(",")}`;
      setCol2IfChanged(
        col2,
        quantSig,
        () =>
          pools
            .map(
              (p, i) => `<div class="nebula-node-card ${uiState.quantGroup === p.id ? "active" : ""}" data-act="select-quant-pool" data-pool="${p.id}" style="animation-delay:${Math.min(i * 14, 140)}ms">
            <div class="node-head">
              <div class="node-title">${p.title}</div>
              <span class="drag-grip">⠿</span>
            </div>
            <div class="node-sub">${p.sub}</div>
          </div>`,
            )
            .join(""),
        (card) => card.dataset.pool === uiState.quantGroup,
      );

      const picks = s.topPicks || [];
      detailHTML = picks.length
        ? picks
            .slice(0, 8)
            .map((p, i) => {
              const watched = q.isInWatchlist ? q.isInWatchlist(p.canonical_key) : false;
              return `<div class="nebula-node-card" data-act="jump-symbol" data-symbol="${esc(p.canonical_key)}" style="animation-delay:${i * 25}ms">
                <div class="node-head">
                  <div class="node-title">#${p.rank} ${esc(p.name)} <span class="muted">${esc(p.canonical_key)}</span></div>
                  <span style="color:var(--gold-bright);font-weight:700;">评分 ${p.score}</span>
                </div>
                <div class="node-metrics">
                  <span>现价 <b>${p.last_close}</b> · 5日 <b class="${(p.ret_5d_pct || 0) >= 0 ? "up" : "down"}">${q.fmtPct(p.ret_5d_pct)}</b></span>
                  <button class="btn btn-secondary btn-xs ${watched ? "btn-watch-active" : ""}" data-act="watch-pick" data-symbol="${esc(p.canonical_key)}" data-name="${esc(p.name)}" type="button">${watched ? "★ 已自选" : "☆ 自选"}</button>
                </div>
              </div>`;
            })
            .join("")
        : `<div class="nebula-detail-card">
            <div class="node-title">尚未运行今日选股回测</div>
            <div class="node-sub" style="margin-top:6px;">点击下方按钮直接执行无未来函数 Walk-Forward 回测并生成 Top 10 推荐节点：</div>
            <div class="detail-actions">
              <button class="btn btn-primary btn-xs" data-act="run-quant-now" type="button">立即生成多因子 Top 10</button>
              <button class="btn btn-secondary btn-xs" data-act="go-quant" type="button">进入选股回测页 →</button>
            </div>
          </div>`;
    } else if (uiState.activeHub === "review") {
      const rev = s.reviewData || {};
      const recs = rev.records || [];
      const pending = recs.filter((r) => r.status === "pending");
      const settled = recs.filter((r) => r.status === "settled" && r.hit === 1);
      const mistakes = rev.mistakes || [];
      const groups = [
        { id: "pending", title: `待到期结算 (${rev.pending_count ?? pending.length})`, sub: "到期收盘后点击自动核对涨跌", items: pending },
        { id: "hits", title: `已命中记录 (${rev.hits ?? settled.length})`, sub: `历史总胜率 ${rev.win_rate_pct ?? "--"}%`, items: settled },
        { id: "mistakes", title: `错题本复盘 (${mistakes.length})`, sub: "AI 自动读取避坑约束下次判断", items: mistakes },
      ];
      const reviewSig = `review:${groups.map((g) => `${g.id}:${g.title}`).join("|")}`;
      setCol2IfChanged(
        col2,
        reviewSig,
        () =>
          groups
            .map(
              (g, i) => `<div class="nebula-node-card ${uiState.reviewGroup === g.id ? "active" : ""}" data-act="select-review-group" data-group="${g.id}" style="animation-delay:${Math.min(i * 14, 140)}ms">
            <div class="node-head">
              <div class="node-title">${g.title}</div>
              <span class="drag-grip">⠿</span>
            </div>
            <div class="node-sub">${g.sub}</div>
          </div>`,
            )
            .join(""),
        (card) => card.dataset.group === uiState.reviewGroup,
      );

      const activeGrp = groups.find((g) => g.id === uiState.reviewGroup) || groups[0];
      detailHTML = activeGrp.items.length
        ? activeGrp.items
            .slice(0, 8)
            .map(
              (r, i) => `<div class="nebula-node-card" data-act="jump-symbol" data-symbol="${esc(r.symbol)}" style="animation-delay:${i * 25}ms">
                <div class="node-head">
                  <div class="node-title">#${r.id} ${esc(r.name || r.symbol)}</div>
                  <span class="badge-pill ${r.status === "pending" ? "badge-candidate" : r.hit === 1 ? "badge-active" : "badge-rejected"}">${esc(r.direction)}</span>
                </div>
                <div class="node-sub">${esc(r.base_date)} → ${esc(r.target_date)}</div>
              </div>`,
            )
            .join("")
        : `<div class="nebula-node-card"><div class="node-title">该状态暂无预测记录</div><div class="node-sub" style="margin-top:4px;">可在工作台锁定 Kronos 或 AI 研判记录</div></div>`;
    } else if (uiState.activeHub === "paper") {
      const snap = s.paperSnapshot || {};
      const sum = snap.summary || {};
      const posList = snap.positions || [];
      const orderList = snap.orders || [];
      const acc = snap.account || {};
      const paperSig = `paper:${acc.name || ""}:${posList.length}:${sum.total_equity || 0}:${acc.max_single_pct ?? 30}:${orderList.length}`;
      setCol2IfChanged(
        col2,
        paperSig,
        () => `
        <div class="nebula-node-card ${uiState.paperSub === "positions" ? "active" : ""}" data-act="select-sub" data-field="paperSub" data-val="positions">
          <div class="node-head"><div class="node-title">${esc(acc.name || "A股 T+1 模拟主账户")}</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">持仓 ${posList.length} 只 · 总权益 ¥${Number(sum.total_equity || 1000000).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</div>
        </div>
        <div class="nebula-node-card ${uiState.paperSub === "risk" ? "active" : ""}" data-act="select-sub" data-field="paperSub" data-val="risk">
          <div class="node-head"><div class="node-title">持仓风控</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">单票 ≤ ${acc.max_single_pct ?? 30}% · 总仓位 ≤ ${acc.max_total_pct ?? 85}% · T+1 锁定</div>
        </div>
        <div class="nebula-node-card ${uiState.paperSub === "orders" ? "active" : ""}" data-act="select-sub" data-field="paperSub" data-val="orders">
          <div class="node-head"><div class="node-title">🧾 成交与风控拦截日志</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">最近 ${orderList.length} 笔委托与风控拦截记录</div>
        </div>`,
        (card) => card.dataset.val === uiState.paperSub,
      );
      if (uiState.paperSub === "risk") {
        detailHTML = `<div class="nebula-detail-card">
          <div class="node-title" style="font-size:15px;color:#fff6e0;">硬风控网关与资金概览</div>
          <div class="detail-kpi-grid">
            <div class="detail-kpi"><div class="k">单标 / 总仓位上限</div><div class="v">${acc.max_single_pct ?? 30}% / ${acc.max_total_pct ?? 85}%</div></div>
            <div class="detail-kpi"><div class="k">默认止损 / 最大回撤</div><div class="v">${acc.default_stop_loss_pct ?? 8}% / ${sum.max_drawdown_pct ?? 0}%</div></div>
            <div class="detail-kpi"><div class="k">可用现金</div><div class="v">¥${Number(sum.cash || 1000000).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</div></div>
            <div class="detail-kpi"><div class="k">持仓市值 / 仓位</div><div class="v">¥${Number(sum.market_value || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 })} (${sum.position_pct ?? 0}%)</div></div>
          </div>
          <div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-paper" type="button">打开完整模拟盘 →</button></div>
        </div>`;
      } else if (uiState.paperSub === "orders") {
        detailHTML = orderList.length
          ? orderList.slice(0, 6).map((o) => `<div class="nebula-node-card" data-act="go-paper">
              <div class="node-head"><div class="node-title">${esc(o.name)} (${o.side === "buy" ? "买入" : "卖出"} ${o.qty})</div><span class="${o.risk_status === "passed" ? "down" : "up"}">${o.risk_status === "passed" ? "通过" : "拦截"}</span></div>
              <div class="node-sub">${esc(o.risk_note || "")}</div>
            </div>`).join("")
          : `<div class="nebula-detail-card"><div class="node-title">暂无模拟委托记录</div><div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-paper" type="button">前往模拟下单 →</button></div></div>`;
      } else {
        detailHTML = posList.length
          ? posList.slice(0, 8).map((p) => `<div class="nebula-node-card" data-act="go-paper">
              <div class="node-head"><div class="node-title">${esc(p.name)} (${esc(p.canonical_key)})</div><span class="${(p.unrealized_pnl_pct || 0) >= 0 ? "up" : "down"}">${q.fmtPct(p.unrealized_pnl_pct)}</span></div>
              <div class="node-sub">持仓 ${p.total_qty} 股 · 可卖 ${p.available_qty} · 今锁 ${p.locked_today_qty}</div>
            </div>`).join("")
          : `<div class="nebula-detail-card">
              <div class="node-title">当前模拟盘空仓待命</div>
              <div class="node-sub" style="margin-top:6px;">支持 A股 T+1 买入冻结、100股整手、佣金/印花税/滑点以及单票与总仓位硬代码拦截。</div>
              <div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-paper" type="button">打开模拟盘 →</button></div>
            </div>`;
      }
    } else if (uiState.activeHub === "monitor") {
      const m = s.monitorData || {};
      const rules = m.rules || [];
      const alerts = m.alerts || [];
      const monSig = `monitor:${rules.length}:${alerts.length}:${m.webhooks?.enabled ? 1 : 0}`;
      setCol2IfChanged(
        col2,
        monSig,
        () => `
        <div class="nebula-node-card ${uiState.monitorSub === "rules" ? "active" : ""}" data-act="select-sub" data-field="monitorSub" data-val="rules">
          <div class="node-head"><div class="node-title">监控规则列表 (${rules.length} 条)</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">价格突破/跌破、日涨跌幅预警与防重去重</div>
        </div>
        <div class="nebula-node-card ${uiState.monitorSub === "alerts" ? "active" : ""}" data-act="select-sub" data-field="monitorSub" data-val="alerts">
          <div class="node-head"><div class="node-title">历史触发预警 (${alerts.length} 条)</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">查看最近触发时间、现价与推送回执</div>
        </div>
        <div class="nebula-node-card ${uiState.monitorSub === "webhooks" ? "active" : ""}" data-act="select-sub" data-field="monitorSub" data-val="webhooks">
          <div class="node-head"><div class="node-title">推送通道：${m.webhooks?.enabled ? "已开启" : "待配置"}</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">飞书机器人 / 企业微信群机器人 / 钉钉 Webhook</div>
        </div>`,
        (card) => card.dataset.val === uiState.monitorSub,
      );
      if (uiState.monitorSub === "webhooks") {
        detailHTML = `<div class="nebula-detail-card">
          <div class="node-title" style="font-size:15px;color:#fff6e0;">飞书 / 企微 Webhook 状态</div>
          <div class="detail-kpi-grid">
            <div class="detail-kpi"><div class="k">总开关</div><div class="v">${m.webhooks?.enabled ? "已启用 ✓" : "未开启"}</div></div>
            <div class="detail-kpi"><div class="k">已绑定通道</div><div class="v">${(m.webhooks?.feishu_url ? 1 : 0) + (m.webhooks?.wecom_url ? 1 : 0)} 个</div></div>
          </div>
          <div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-paper" type="button">前往配置 / 测试推送 →</button></div>
        </div>`;
      } else if (uiState.monitorSub === "alerts") {
        detailHTML = alerts.length
          ? alerts.slice(0, 6).map((a) => `<div class="nebula-node-card" data-act="go-paper">
              <div class="node-head"><div class="node-title">${esc(a.name)}</div><span class="muted">${esc(String(a.triggered_at || "").slice(5, 16))}</span></div>
              <div class="node-sub">${esc(a.message)}</div>
            </div>`).join("")
          : `<div class="nebula-detail-card"><div class="node-title">暂无历史触发预警</div><div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-paper" type="button">前往监控中心扫描 →</button></div></div>`;
      } else {
        detailHTML = rules.length
          ? rules.slice(0, 6).map((r) => `<div class="nebula-node-card" data-act="go-paper">
              <div class="node-head"><div class="node-title">${esc(r.name)} (${esc(r.canonical_key)})</div><span class="muted">${esc(r.rule_type)} ${r.threshold}</span></div>
              <div class="node-sub">${r.enabled ? "已启用监控" : "已停用"}${r.note ? ` · ${esc(r.note)}` : ""}</div>
            </div>`).join("")
          : `<div class="nebula-detail-card"><div class="node-title">暂无监控规则</div><div class="node-sub" style="margin-top:6px;">可在「模拟盘」页右侧新增价格跌破/突破或涨跌幅预警并联动飞书/企微推送。</div><div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-paper" type="button">新增监控规则 →</button></div></div>`;
      }
    } else if (uiState.activeHub === "sentiment") {
      const lat = s.sentimentData?.latest || {};
      const ladder = lat.lbc_ladder || [];
      const secs = [...(lat.top_sectors || []).slice(0, 5), ...(lat.bottom_sectors || []).slice(0, 3)];
      const sentSig = `sent:${lat.sentiment_score ?? ""}:${lat.limit_up_count ?? "--"}:${lat.limit_down_count ?? "--"}:${lat.fetched_at}:${secs.length}:${lat.advance_ratio_pct ?? ""}`;
      setCol2IfChanged(
        col2,
        sentSig,
        () => `
        <div class="nebula-node-card ${uiState.sentimentSub === "cycle" ? "active" : ""}" data-act="select-sub" data-field="sentimentSub" data-val="cycle">
          <div class="node-head"><div class="node-title">情绪周期：${esc(lat.cycle_stage || "待采集")} (${lat.sentiment_score ?? "--"}°)</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">涨停 ${lat.limit_up_count ?? "--"} / 跌停 ${lat.limit_down_count ?? "--"} · 最高 ${lat.max_lbc ?? 0}板 · 炸板率 ${lat.broken_rate_pct ?? 0}%</div>
        </div>
        <div class="nebula-node-card ${uiState.sentimentSub === "breadth" ? "active" : ""}" data-act="select-sub" data-field="sentimentSub" data-val="breadth">
          <div class="node-head"><div class="node-title">全市场量能与宽度</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">上涨比例 ${lat.advance_ratio_pct ?? "--"}% · 量能较5日比 ${lat.turnover_ma5_ratio ?? 1.0}x</div>
        </div>
        <div class="nebula-node-card ${uiState.sentimentSub === "sectors" ? "active" : ""}" data-act="select-sub" data-field="sentimentSub" data-val="sectors">
          <div class="node-head"><div class="node-title">领涨 / 领跌概念板块 (${secs.length})</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">查看当日板块轮动方向与领涨龙头</div>
        </div>`,
        (card) => card.dataset.val === uiState.sentimentSub,
      );
      if (uiState.sentimentSub === "breadth") {
        detailHTML = `<div class="nebula-detail-card">
          <div class="node-title" style="font-size:15px;color:#fff6e0;">全市场量能增量与市场宽度 (${esc(lat.trade_date || "--")})</div>
          <div class="detail-kpi-grid">
            <div class="detail-kpi"><div class="k">上涨比例 / 涨跌家数</div><div class="v ${(lat.advance_ratio_pct ?? 50) >= 50 ? "up" : "down"}">${lat.advance_ratio_pct ?? "--"}% <span style="font-size:11px;">(${lat.advance_count ?? 0}/${lat.decline_count ?? 0})</span></div></div>
            <div class="detail-kpi"><div class="k">两市成交额</div><div class="v">${lat.total_turnover_yi ? `${lat.total_turnover_yi} 亿` : "--"}</div></div>
            <div class="detail-kpi"><div class="k">成交额较 5 日均量比</div><div class="v" style="color:var(--gold-bright);">${lat.turnover_ma5_ratio ?? 1.0}x</div></div>
            <div class="detail-kpi"><div class="k">资金增量得分</div><div class="v">${lat.capital_flow_score ?? 0}</div></div>
          </div>
          <div class="node-sub">${esc(lat.data_source || "")}${lat.note ? ` · ${esc(lat.note)}` : ""}</div>
          <div class="detail-actions">
            <button class="btn btn-amber btn-xs" data-act="refresh-sentiment-now" type="button">采集今日最新情绪</button>
            <button class="btn btn-primary btn-xs" data-act="go-alpha" type="button">打开完整情绪与自进化看板 →</button>
          </div>
        </div>`;
      } else if (uiState.sentimentSub === "sectors") {
        detailHTML = secs.length
          ? secs.map((sec) => `<div class="nebula-node-card" data-act="go-alpha">
              <div class="node-head"><div class="node-title">${esc(sec.name)}</div><span class="${sec.change_pct >= 0 ? "up" : "down"}">${q.fmtPct(sec.change_pct)}</span></div>
              <div class="node-sub">${sec.leader ? `领涨：${esc(sec.leader)}` : "行业/概念板块"}</div>
            </div>`).join("")
          : `<div class="nebula-detail-card"><div class="node-title">暂无板块明细</div><div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-alpha" type="button">前往情绪看板 →</button></div></div>`;
      } else {
        const ladderHtml = ladder.length
          ? ladder.slice(0, 5).map((l) => `<div class="ladder-row"><span><b>${l.boards}连板</b> (${l.count}只)</span><span class="muted">${esc((l.leaders || []).slice(0, 3).join(" · "))}</span></div>`).join("")
          : `<div class="muted" style="margin-top:6px;">暂无连板个股明细（点击下方按钮进入看板采集）</div>`;
        const up = lat.limit_up_count, down = lat.limit_down_count;
        const total = up + down;
        const share = total ? up * 100 / total : 50;
        const status = lat.used_cache ? "保留收盘记录" : lat.limits_reconciled ? "双源已核对" : "待核对";
        detailHTML = `<div class="nebula-detail-card sentiment-detail">
          <div class="sent-head">
            <strong>${esc(lat.cycle_stage || "待采集")} · ${lat.sentiment_score ?? "--"}°</strong>
            <span title="${esc(lat.note || "")}">${esc(lat.trade_date || "")} · ${status}</span>
          </div>
          <div class="limit-pair">
            <span>涨停 <b class="up">${up ?? "--"}</b></span>
            <span><b class="down">${down ?? "--"}</b> 跌停</span>
          </div>
          ${total ? `<div class="limit-share" aria-hidden="true" style="--share:${share}%"></div>` : ""}
          <div class="limit-split">
            <span>非 ST ${lat.limit_up_nonst ?? "--"}　ST ${lat.limit_up_st ?? "--"}</span>
            <span>非 ST ${lat.limit_down_nonst ?? "--"}　ST ${lat.limit_down_st ?? "--"}</span>
          </div>
          <div class="sent-head"><b>连板梯队</b><span>最高 ${lat.max_lbc ?? "--"} 板　炸板率 ${lat.broken_rate_pct ?? "--"}%</span></div>
          ${ladderHtml}
          <div class="detail-actions">
            <button class="btn btn-amber btn-xs" data-act="refresh-sentiment-now" type="button">采集今日情绪</button>
            <button class="btn btn-secondary btn-xs" data-act="go-alpha" type="button">进入自进化看板 →</button>
          </div>
        </div>`;
      }
    } else if (uiState.activeHub === "alpha") {
      const ov = s.metaOverview || {};
      const w = ov.latest_weights || {};
      const fcs = ov.forecasts || [];
      const evs = ov.events || [];
      const alphaSig = `alpha:${fcs.length}:${evs.length}:${w.settled_samples ?? 0}:${w.w_price_kronos ?? 0.3}`;
      setCol2IfChanged(
        col2,
        alphaSig,
        () => `
        <div class="nebula-node-card ${uiState.alphaSub === "weights" ? "active" : ""}" data-act="select-sub" data-field="alphaSub" data-val="weights">
          <div class="node-head"><div class="node-title">Quant-Hub Meta-Alpha 5维权重</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">量价${Math.round((w.w_price_kronos ?? 0.3) * 100)}% · 资金${Math.round((w.w_capital_flow ?? 0.2) * 100)}% · 情绪${Math.round((w.w_sentiment_cycle ?? 0.18) * 100)}% · 外围${Math.round((w.w_global_macro ?? 0.12) * 100)}% · 政策${Math.round((w.w_policy_rumor ?? 0.2) * 100)}%</div>
        </div>
        <div class="nebula-node-card ${uiState.alphaSub === "forecasts" ? "active" : ""}" data-act="select-sub" data-field="alphaSub" data-val="forecasts">
          <div class="node-head"><div class="node-title">5维冻结预测台账 (${fcs.length} 笔)</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">已演化样本 ${w.settled_samples ?? 0} · 偏差校准 ${w.bias_correction ?? 0}%</div>
        </div>
        <div class="nebula-node-card ${uiState.alphaSub === "events" ? "active" : ""}" data-act="select-sub" data-field="alphaSub" data-val="events">
          <div class="node-head"><div class="node-title">政策 / 会议 / 小作文库 (${evs.length} 条)</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">传闻信用系数 ${w.rumor_reliability ?? 0.85} · 支持 AI 自动搜集</div>
        </div>`,
        (card) => card.dataset.val === uiState.alphaSub,
      );
      if (uiState.alphaSub === "forecasts") {
        detailHTML = fcs.length
          ? fcs.slice(0, 6).map((fc) => `<div class="nebula-node-card" data-act="go-alpha">
              <div class="node-head"><div class="node-title">#${fc.id} ${esc(fc.name)}</div><span class="${fc.predicted_return_pct >= 0 ? "up" : "down"}">${q.fmtPct(fc.predicted_return_pct)}</span></div>
              <div class="node-sub">${esc(fc.regime)} · ${esc(fc.base_date)} → ${esc(fc.target_date)} (${esc(fc.status)})</div>
            </div>`).join("")
          : `<div class="nebula-detail-card"><div class="node-title">暂无 5 维冻结预测</div><div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-alpha" type="button">前往生成 5 维预测 →</button></div></div>`;
      } else if (uiState.alphaSub === "events") {
        detailHTML = evs.length
          ? evs.slice(0, 6).map((ev) => `<div class="nebula-node-card" data-act="go-alpha">
              <div class="node-head"><div class="node-title">${esc(ev.title)}</div><span class="muted">分 ${ev.score} · ${ev.half_life_days}d</span></div>
              <div class="node-sub">${esc(ev.ai_reasoning || "")}</div>
            </div>`).join("")
          : `<div class="nebula-detail-card"><div class="node-title">暂无政策 / 小作文事件</div><div class="node-sub" style="margin-top:6px;">支持点击「AI 自动全网搜集政策/小作文」由大模型自动抓取并量化打分。</div><div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-alpha" type="button">前往自动搜集与投喂 →</button></div></div>`;
      } else {
        detailHTML = `<div class="nebula-detail-card">
          <div class="node-title" style="font-size:15px;color:#fff6e0;">5 维在线进化权重实时分布</div>
          <div class="detail-kpi-grid">
            <div class="detail-kpi"><div class="k">① 量价/Kronos · ② 资金</div><div class="v">${Math.round((w.w_price_kronos ?? 0.3) * 100)}% / ${Math.round((w.w_capital_flow ?? 0.2) * 100)}%</div></div>
            <div class="detail-kpi"><div class="k">③ 情绪 · ④ 外围 · ⑤ 政策</div><div class="v">${Math.round((w.w_sentiment_cycle ?? 0.18) * 100)}% / ${Math.round((w.w_global_macro ?? 0.12) * 100)}% / ${Math.round((w.w_policy_rumor ?? 0.2) * 100)}%</div></div>
          </div>
          <div class="node-sub">累计演化 ${w.settled_samples ?? 0} 笔 · 胜率 ${w.cumulative_hit_rate ?? "--"}% · 偏差校准 ${w.bias_correction ?? 0}%</div>
          <div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-alpha" type="button">进入自进化控制台 →</button></div>
        </div>`;
      }
    } else {
      setCol2IfChanged(
        col2,
        "workbench:static",
        () => `
        <div class="nebula-node-card ${uiState.workbenchSub === "focus" ? "active" : ""}" data-act="select-sub" data-field="workbenchSub" data-val="focus">
          <div class="node-head"><div class="node-title">K线预测与 AI 研判</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">Kronos GPU + DeepSeek 研判图表 + 追问聊天</div>
        </div>
        <div class="nebula-node-card ${uiState.workbenchSub === "quant" ? "active" : ""}" data-act="select-sub" data-field="workbenchSub" data-val="quant">
          <div class="node-head"><div class="node-title">选股回测与每日进化</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">Walk-Forward 回测 + 错题驱动 RD-Agent</div>
        </div>
        <div class="nebula-node-card ${uiState.workbenchSub === "review" ? "active" : ""}" data-act="select-sub" data-field="workbenchSub" data-val="review">
          <div class="node-head"><div class="node-title">复盘台账与错题本</div><span class="drag-grip">⠿</span></div>
          <div class="node-sub">自动结算真实收盘收益与预测胜率</div>
        </div>`,
        (card) => card.dataset.val === uiState.workbenchSub,
      );
      if (uiState.workbenchSub === "quant") {
        detailHTML = `<div class="nebula-detail-card">
          <div class="node-title" style="font-size:15px;color:#fff6e0;">多因子选股与 RD-Agent 因子进化</div>
          <div class="node-sub" style="margin-top:6px;">支持 ICIR / LightGBM 样本外 Walk-Forward 回测、AST 防未来函数审计与每日错题驱动因子迭代。</div>
          <div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-quant" type="button">打开选股因子页 →</button></div>
        </div>`;
      } else if (uiState.workbenchSub === "review") {
        detailHTML = `<div class="nebula-detail-card">
          <div class="node-title" style="font-size:15px;color:#fff6e0;">预测复盘与错题本</div>
          <div class="node-sub" style="margin-top:6px;">当前待结算 ${(s.reviewData?.pending_count ?? 0)} 笔，已结算 ${(s.reviewData?.settled_count ?? 0)} 笔，胜率 ${s.reviewData?.win_rate_pct ?? "--"}%。</div>
          <div class="detail-actions"><button class="btn btn-primary btn-xs" data-act="go-review" type="button">打开复盘看板 →</button></div>
        </div>`;
      } else {
        detailHTML = `<div class="nebula-detail-card">
          <div class="node-title" style="font-size:15px;color:#fff6e0;">当前聚焦：${esc(s.canonicalKey)} ${esc(s.name)}</div>
          <div class="node-sub" style="margin-top:6px;">右侧实时数据已就绪，点击下方按钮立刻切入对应面板，也可按右上角「🤖 AI 助手」随时呼出侧边滑出对话窗口。</div>
          <div class="detail-actions">
            <button class="btn btn-amber btn-xs" data-act="go-dashboard" type="button">打开可定制总览看板</button>
            <button class="btn btn-primary btn-xs" data-act="go-workbench" type="button">进入个股工作台 →</button>
            <button class="btn btn-secondary btn-xs" data-act="open-data-modal" type="button">打开数据总览</button>
          </div>
        </div>`;
      }
    }

    const detailKey = JSON.stringify([uiState.activeHub, detailHTML, chartData]);
    const changed = detailKey !== previousDetail;
    if (changed) {
      Atlas.closeChart();
      col3.innerHTML = detailHTML;
      if (chartData) Atlas.mountChart(col3, chartData.bars, chartData.dec, chartData.board);
      previousDetail = detailKey;
    } else if (chartData) {
      Atlas.resizeChart();
    }
    if (changed || oldCol !== uiState.col2Sig) scheduleDraw();
  }

  function refresh() {
    if (!uiState.inited || !el("tab-nebula")?.classList.contains("active")) return;
    if (!uiState.userTransformed) applyDefaultViewport();
    renderHubColumn();
    renderBranchColumns();
  }

  /* ---------- 7. Interactions: Canvas Pan, Wheel Zoom, Card Drag, Modals, Drawer ---------- */
  function revealSection(id) {
    const section = el(id);
    if (!section) return;
    for (let node = section; node; node = node.parentElement) {
      if (node.tagName === "DETAILS") node.open = true;
    }
    requestAnimationFrame(() => section.scrollIntoView({block:"nearest"}));
  }

  function bindNebulaCanvasInteractions() {
    const vp = el("nebula-viewport");
    if (!vp) return;

    vp.addEventListener("pointerdown", (e) => {
      if (window.innerWidth <= 900) return;
      const grip = e.target.closest(".drag-grip");
      if (grip && uiState.prefs.drag) {
        const card = grip.closest(".nebula-node-card, .nebula-detail-card");
        if (card) {
          e.stopPropagation();
          uiState.dragCard = card;
          card.classList.add("is-dragging");
          uiState.dragStartX = e.clientX;
          uiState.dragStartY = e.clientY;
          uiState.dragOrigDx = Number(card.dataset.dx || 0);
          uiState.dragOrigDy = Number(card.dataset.dy || 0);
          return;
        }
      }
      if (e.target.closest(".nebula-hub-node, .nebula-node-card, .nebula-detail-card, .nebula-toolbar, button, input")) {
        return;
      }
      uiState.panning = true;
      uiState.panStartX = e.clientX;
      uiState.panStartY = e.clientY;
      uiState.panOrigX = uiState.tx;
      uiState.panOrigY = uiState.ty;
      vp.classList.add("panning");
    });

    window.addEventListener("pointermove", (e) => {
      if (uiState.dragCard) {
        const z = uiState.zoom || 1;
        const dx = uiState.dragOrigDx + (e.clientX - uiState.dragStartX) / z;
        const dy = uiState.dragOrigDy + (e.clientY - uiState.dragStartY) / z;
        uiState.dragCard.dataset.dx = String(dx);
        uiState.dragCard.dataset.dy = String(dy);
        uiState.dragCard.style.transform = `translate3d(${dx}px, ${dy}px, 0)`;
        scheduleDraw();
        return;
      }
      if (uiState.panning) {
        uiState.tx = uiState.panOrigX + (e.clientX - uiState.panStartX);
        uiState.ty = uiState.panOrigY + (e.clientY - uiState.panStartY);
        uiState.userTransformed = true;
        applyStageTransform();
      }
    });

    window.addEventListener("pointerup", () => {
      if (uiState.dragCard) {
        uiState.dragCard.classList.remove("is-dragging");
        uiState.dragCard = null;
        scheduleDraw();
      }
      if (uiState.panning) {
        uiState.panning = false;
        vp.classList.remove("panning");
      }
    });

    vp.addEventListener(
      "wheel",
      (e) => {
        if (!el("tab-nebula")?.classList.contains("active")) return;
        if (window.innerWidth <= 900 || e.target.closest(".nebula-col, .nebula-hub-col") || uiState.orientation === "vertical") return; // allow scrolling inside tall lists
        e.preventDefault();
        const delta = e.deltaY < 0 ? 0.08 : -0.08;
        setZoomCentered(uiState.zoom + delta);
      },
      { passive: false },
    );

    el("btn-zoom-in")?.addEventListener("click", () => {
      setZoomCentered(uiState.zoom + 0.1);
    });
    el("btn-zoom-out")?.addEventListener("click", () => {
      setZoomCentered(uiState.zoom - 0.1);
    });
    el("btn-nebula-reset")?.addEventListener("click", resetViewport);
    el("nebula-style-quick")?.addEventListener("change", (e) => {
      uiState.prefs.cardStyle = e.target.value;
      savePrefs();
      applyCardStyle();
      scheduleDraw();
    });
    el("btn-nebula-orient")?.addEventListener("click", () => {
      const layout = el("nebula-layout");
      uiState.orientation = uiState.orientation === "horizontal" ? "vertical" : "horizontal";
      layout?.classList.toggle("layout-vertical", uiState.orientation === "vertical");
      layout?.classList.toggle("layout-horizontal", uiState.orientation === "horizontal");
      el("btn-nebula-orient").innerHTML = Atlas.icon("tree") +
        (uiState.orientation === "vertical" ? "横向布局" : "纵向布局");
      resetViewport();
    });

    // Delegated clicks inside Nebula stage
    el("nebula-layout")?.addEventListener("click", (e) => {
      const q = getQ();
      if (!q) return;

      if(e.target.closest(".range")) return;
      const hubEl = e.target.closest(".nebula-hub-node");
      if (hubEl) {
        if (uiState.activeHub !== hubEl.dataset.hub) el("nebula-col-3").scrollTop = 0;
        uiState.activeHub = hubEl.dataset.hub;
        refresh();
        return;
      }

      const actEl = e.target.closest("[data-act]");
      if (!actEl) return;
      const act = actEl.dataset.act;

      if (act === "del-watch") {
        e.stopPropagation();
        const key=actEl.dataset.key;
        q.showConfirmModal(`将 ${key} 从自选列表移除？`).then(ok=>{
          if(ok) return q.removeFromWatchlist(key);
        }).catch(err=>q.showNoticeModal(String(err)));
      } else if (act === "board-detail") {
        window.boardView.open(actEl.dataset.key.slice(4));
      } else if (act === "select-watch") {
        const selectedKey = actEl.dataset.key;
        if (el("symbol-search")) el("symbol-search").value = actEl.dataset.key;
        // Highlight clicked card in-place without rebuilding col2 DOM (zero flicker/lag)
        document.querySelectorAll("#nebula-col-2 .nebula-node-card").forEach((c) => {
          c.classList.toggle("active", c.dataset.key === selectedKey);
        });
        q.loadSymbol(actEl.dataset.key);
        scheduleDraw();
      } else if (act === "select-sub") {
        const field = actEl.dataset.field;
        const val = actEl.dataset.val;
        if (field && val) {
          uiState[field] = val;
          renderBranchColumns();
        }
      } else if (act === "refresh-sentiment-now") {
        el("btn-sent-refresh")?.click();
      } else if (act === "go-dashboard") {
        q.switchTab("dashboard");
      } else if (act === "go-workbench") {
        q.switchTab("workbench");
      } else if (act === "go-paper") {
        q.switchTab("paper");
        if (uiState.activeHub === "monitor") revealSection("paper-notify");
        if (uiState.activeHub === "paper") {
          const section = {orders:"paper-trades", risk:"paper-limits", positions:"paper-positions"};
          revealSection(section[uiState.paperSub]);
        }
      } else if (act === "go-alpha") {
        q.switchTab("alpha");
        if (uiState.activeHub === "alpha" && uiState.alphaSub === "events") revealSection("alpha-events");
        if (uiState.activeHub === "alpha" && uiState.alphaSub === "forecasts") revealSection("alpha-records");
      } else if (act === "go-kronos") {
        q.switchTab("workbench");
        q.runKronosForecast();
      } else if (act === "go-quant") {
        q.switchTab("quant");
        if (uiState.activeHub === "factors") revealSection("quant-rd");
      } else if (act === "go-review") {
        q.switchTab("review");
        if (uiState.activeHub === "review" && uiState.reviewGroup === "mistakes") revealSection("review-errors");
      } else if (act === "open-ai-drawer") {
        el("ai-drawer")?.classList.add("open");
      } else if (act === "open-data-modal") {
        openDataModal();
      } else if (act === "select-factor-group") {
        uiState.factorGroup = actEl.dataset.group;
        refresh();
      } else if (act === "toggle-factor") {
        e.stopPropagation();
        q.toggleFactor(Number(actEl.dataset.id));
      } else if (act === "select-quant-pool") {
        uiState.quantGroup = actEl.dataset.pool;
        if (el("quant-pool")) el("quant-pool").value = uiState.quantGroup;
        refresh();
        q.runQuantScreen();
      } else if (act === "run-quant-now") {
        q.switchTab("quant");
        q.runQuantScreen();
      } else if (act === "watch-pick") {
        e.stopPropagation();
        const sym = actEl.dataset.symbol;
        const name = actEl.dataset.name;
        if (q.isInWatchlist && q.isInWatchlist(sym)) {
          q.removeFromWatchlist(sym);
        } else {
          q.addToWatchlist(sym, name);
        }
      } else if (act === "jump-symbol") {
        if (el("symbol-search")) el("symbol-search").value = actEl.dataset.symbol;
        q.switchTab("workbench");
        q.loadSymbol(actEl.dataset.symbol);
      } else if (act === "select-review-group") {
        uiState.reviewGroup = actEl.dataset.group;
        refresh();
      }
    });

    ["nebula-hub-col", "nebula-col-2", "nebula-col-3"].forEach((colId) => {
      el(colId)?.addEventListener("scroll", scheduleDraw, { passive: true });
    });
    let narrow = window.innerWidth <= 900;
    let width = window.innerWidth, height = window.innerHeight;
    function fitViewport() {
      if (!window.innerWidth || !window.innerHeight || document.hidden) return;
      if (width === window.innerWidth && height === window.innerHeight) return;
      width = window.innerWidth;
      height = window.innerHeight;
      vp.classList.remove("zoom-interactive");
      if (narrow !== (width <= 900)) {
        narrow = width <= 900;
        resetViewport();
      } else if (!uiState.userTransformed) applyDefaultViewport();
      scheduleDraw();
    }
    window.addEventListener("resize", fitViewport);
    document.addEventListener("visibilitychange", fitViewport);
  }

  function openDataModal() {
    const q = getQ();
    const grid = el("data-modal-cards");
    if (q && grid) {
      const s = q.state;
      const h = s.healthData || {};
      const rev = s.reviewData || {};
      const actFac = (s.factors || []).filter((f) => f.status === "active").length;
      grid.innerHTML = `
        <div class="modal-stat-card">
          <div class="title">行情与预测算力</div>
          <div class="val">${h.cuda_available ? "GPU 加速就绪" : "CPU 模式"}</div>
          <div class="muted">${q.escapeHtml(h.gpu_name || "未知设备")} · 通达信 / 东财 / Yahoo 容灾</div>
        </div>
        <div class="modal-stat-card">
          <div class="title">Kronos 时序模型</div>
          <div class="val">${h.kronos_loaded ? "已驻留显存" : "按需加载"}</div>
          <div class="muted">${q.escapeHtml(h.kronos_model || "NeoQuasar/Kronos-base")}</div>
        </div>
        <div class="modal-stat-card">
          <div class="title">持久化自选与因子库</div>
          <div class="val">${((s.watchlist || []).length + (s.boardWatchlist || []).length)} 自选 · ${actFac} 活跃因子</div>
          <div class="muted">共 ${(s.factors || []).length} 个版本化因子 · SQLite WAL 存储</div>
        </div>
        <div class="modal-stat-card">
          <div class="title">预测复盘台账</div>
          <div class="val">${rev.settled_count ?? 0} 已结 / ${rev.pending_count ?? 0} 待结</div>
          <div class="muted">样本外胜率：${rev.win_rate_pct === null || rev.win_rate_pct === undefined ? "待累积" : `${rev.win_rate_pct}%`}</div>
        </div>`;
    }
    el("modal-data")?.classList.remove("hidden");
  }

  function bindOverlays() {
    el("btn-open-data")?.addEventListener("click", openDataModal);
    el("btn-close-data")?.addEventListener("click", () => el("modal-data")?.classList.add("hidden"));
    el("modal-data")?.addEventListener("click", (e) => {
      if (e.target === el("modal-data")) el("modal-data").classList.add("hidden");
    });
    el("btn-modal-sync")?.addEventListener("click", () => {
      el("modal-data")?.classList.add("hidden");
      getQ()?.switchTab("quant");
      getQ()?.syncQuantPool();
    });
    el("btn-modal-daily")?.addEventListener("click", () => {
      el("modal-data")?.classList.add("hidden");
      getQ()?.switchTab("quant");
      el("quant-research").open = el("quant-rd").open = true;
      getQ()?.runDailyEvolve();
    });

    el("btn-open-settings")?.addEventListener("click", () => {
      el("modal-settings")?.classList.remove("hidden");
      getQ()?.loadSystemOverview?.();
    });
    el("btn-close-settings")?.addEventListener("click", () => el("modal-settings")?.classList.add("hidden"));
    el("modal-settings")?.addEventListener("click", (e) => {
      if (e.target === el("modal-settings")) el("modal-settings").classList.add("hidden");
    });

    el("opt-stardust")?.addEventListener("change", (e) => {
      uiState.prefs.stardust = e.target.checked;
      savePrefs();
    });
    el("opt-particles")?.addEventListener("change", (e) => {
      uiState.prefs.particles = e.target.checked;
      savePrefs();
      scheduleDraw();
    });
    el("opt-drag")?.addEventListener("change", (e) => {
      uiState.prefs.drag = e.target.checked;
      savePrefs();
    });
    el("opt-float")?.addEventListener("change", (e) => {
      uiState.prefs.float = e.target.checked;
      savePrefs();
      applyFloatPref();
      scheduleDraw();
    });
    el("opt-card-style")?.addEventListener("change", (e) => {
      uiState.prefs.cardStyle = e.target.value;
      savePrefs();
      applyCardStyle();
      scheduleDraw();
    });

    el("btn-open-ai")?.addEventListener("click", () => el("ai-drawer")?.classList.toggle("open"));
    el("btn-close-ai")?.addEventListener("click", () => el("ai-drawer")?.classList.remove("open"));
    el("btn-drawer-send")?.addEventListener("click", () => getQ()?.sendDrawerChat());
    el("drawer-chat-input")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        getQ()?.sendDrawerChat();
      }
    });
    document.querySelectorAll(".drawer-quick-btn").forEach((b) => {
      b.addEventListener("click", () => getQ()?.sendDrawerChat(b.dataset.q));
    });

    window.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      el("modal-data")?.classList.add("hidden");
      el("modal-settings")?.classList.add("hidden");
      el("ai-drawer")?.classList.remove("open");
      const pane = el("chart-pane-card");
      if (pane?.classList.contains("chart-expanded")) {
        pane.classList.remove("chart-expanded");
        if (el("btn-expand-kline")) el("btn-expand-kline").textContent = "⛶ 放大图表";
        requestAnimationFrame(() => getQ()?.state?.chart?.resize());
      }
    });
  }

  function init() {
    if (uiState.inited) return;
    uiState.inited = true;
    loadPrefs();
    initStardust();
    initNebulaCore();
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) stopFlows();
      else if (el("tab-nebula").classList.contains("active")) {
        scheduleDraw();
        warmBoardRows();
      }
    });
    matchMedia("(prefers-reduced-motion: reduce)").addEventListener("change",scheduleDraw);
    el("nebula-col-2").addEventListener("keydown",e=>{
      if(e.target.matches(".quote-row") && ["Enter"," "].includes(e.key)){
        e.preventDefault();
        e.target.click();
      }
    });
    el("nebula-more").addEventListener("click", event => {
      showAllHubs = !showAllHubs;
      event.currentTarget.setAttribute("aria-expanded", String(showAllHubs));
      event.currentTarget.textContent = showAllHubs ? "收起入口" : "更多入口";
      renderHubColumn();
      scheduleDraw();
    });
    bindNebulaCanvasInteractions();
    bindOverlays();
    refresh();
  }

  window.nebulaUI = { init, refresh, scheduleDraw, updateQuote, stopFlows };
})();
