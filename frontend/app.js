const state = {
  symbol: "600519",
  canonicalKey: "XSHG:600519",
  name: "贵州茅台",
  histBars: [],
  forecast: null,
  chart: null,
  taChart: null,
  quantChart: null,
  paperChart: null,
  agentAbort: null,
  rdAbort: null,
  rdBusy: false,
  toolBadges: new Map(),
  activeTpl: "comprehensive",
  promptEdited: false,
  lastAgentReport: "",
  taExtract: null,
  taSnapshot: null,
  taCache: new Map(),
  chatHistory: [],
  displayIndex: null,
  showIndexScale: true,
  quantLoaded: false,
  condLoaded: false,
  activeCondPreset: null,
  watchlist: [],
  boardWatchlist: [],
  boardLoadError: null,
  factors: [],
  topPicks: [],
  reviewData: null,
  healthData: null,
  paperAccountId: null,
  paperSnapshot: null,
  monitorData: null,
  radarLoaded: false,
  sentimentData: null,
  metaOverview: null,
  sentimentChart: null,
  metaWeightsChart: null,
  metaAccuracyChart: null,
  reviewTrendChart: null,
  reviewPieChart: null,
  reviewBarChart: null,
  dashCharts: {},
  dashFocusSymbol: null,
  dashFocusData: null,
  historyCache: new Map(),
  loadSeq: 0,
  symbolLoading: false,
  subIndicator: "vol",
  showBoll: false,
  isIndex: false,
  watchlistPreloaded: false,
  watchlistLoaded: false,
  liveRefreshEnabled: localStorage.getItem("qh_live_refresh") !== "0",
  liveRefreshInFlight: false,
  liveRefreshTicks: 0,
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function openHubDialog({
  title = "系统提示",
  message = "",
  type = "info",
  mode = "alert",
  defaultValue = "",
  okText = "确定",
  cancelText = "取消",
} = {}) {
  const backdrop = $("qh-dialog-backdrop");
  const iconEl = $("qh-dialog-icon");
  const titleEl = $("qh-dialog-title");
  const bodyEl = $("qh-dialog-body");
  const inputEl = $("qh-dialog-input");
  const okBtn = $("qh-dialog-ok");
  const cancelBtn = $("qh-dialog-cancel");
  const closeBtn = $("qh-dialog-close");
  if (!backdrop || !titleEl || !bodyEl || !okBtn) {
    if (mode === "confirm") return Promise.resolve(window.confirm(message));
    if (mode === "prompt") return Promise.resolve(window.prompt(message, defaultValue));
    window.alert(message);
    return Promise.resolve(true);
  }

  const icons = { ok: "✓", warn: "!", err: "✕", info: "✦" };
  if (iconEl) {
    iconEl.textContent = icons[type] || icons.info;
    iconEl.className = `qh-dialog-icon ${type || "info"}`;
  }
  titleEl.textContent = title;
  bodyEl.textContent = message;
  okBtn.textContent = okText;
  if (cancelBtn) cancelBtn.textContent = cancelText;

  if (mode === "prompt" && inputEl) {
    inputEl.value = defaultValue || "";
    inputEl.classList.remove("hidden");
  } else if (inputEl) {
    inputEl.classList.add("hidden");
  }
  if (cancelBtn) {
    cancelBtn.classList.toggle("hidden", mode === "alert");
  }
  backdrop.classList.remove("hidden");

  return new Promise((resolve) => {
    const finish = (result) => {
      backdrop.classList.add("hidden");
      okBtn.removeEventListener("click", onOk);
      cancelBtn?.removeEventListener("click", onCancel);
      closeBtn?.removeEventListener("click", onCancel);
      backdrop.removeEventListener("click", onBackdrop);
      document.removeEventListener("keydown", onKey);
      resolve(result);
    };
    const onOk = () => {
      if (mode === "prompt") finish(inputEl ? inputEl.value : "");
      else finish(true);
    };
    const onCancel = () => {
      if (mode === "prompt") finish(null);
      else finish(false);
    };
    const onBackdrop = (e) => {
      if (e.target === backdrop) onCancel();
    };
    const onKey = (e) => {
      if (e.key === "Escape") onCancel();
      else if (e.key === "Enter") {
        e.preventDefault();
        onOk();
      }
    };
    okBtn.addEventListener("click", onOk);
    cancelBtn?.addEventListener("click", onCancel);
    closeBtn?.addEventListener("click", onCancel);
    backdrop.addEventListener("click", onBackdrop);
    document.addEventListener("keydown", onKey);
    requestAnimationFrame(() => {
      if (mode === "prompt" && inputEl) inputEl.focus();
      else okBtn.focus();
    });
  });
}

function showNoticeModal(message, opts = {}) {
  return openHubDialog({ ...opts, message, mode: "alert" });
}

function showConfirmModal(message, opts = {}) {
  return openHubDialog({ title: "确认操作", type: "warn", ...opts, message, mode: "confirm" });
}

function showPromptModal(message, defaultValue = "", opts = {}) {
  return openHubDialog({ title: "请输入", type: "info", ...opts, message, defaultValue, mode: "prompt" });
}

function fmtPct(val, digits = 2) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const n = Number(val);
  return `${n >= 0 ? "+" : ""}${n.toFixed(digits)}%`;
}

function calcMA(bars, period) {
  return bars.map((_, idx) => {
    if (idx < period - 1) return null;
    let sum = 0;
    for (let i = idx - period + 1; i <= idx; i++) sum += bars[i].close;
    return Number((sum / period).toFixed(3));
  });
}

function calcEMA(values, period) {
  const k = 2 / (period + 1);
  const out = [];
  let prev = null;
  for (let i = 0; i < values.length; i++) {
    const v = Number(values[i]);
    if (!Number.isFinite(v)) {
      out.push(prev);
      continue;
    }
    prev = prev === null ? v : v * k + prev * (1 - k);
    out.push(prev);
  }
  return out;
}

function calcMACD(bars) {
  const closes = bars.map((b) => b.close);
  const ema12 = calcEMA(closes, 12);
  const ema26 = calcEMA(closes, 26);
  const dif = closes.map((_, i) => Number((ema12[i] - ema26[i]).toFixed(4)));
  const dea = calcEMA(dif, 9).map((v) => Number(v.toFixed(4)));
  const hist = dif.map((v, i) => Number(((v - dea[i]) * 2).toFixed(4)));
  return { dif, dea, hist };
}

function calcRSI(bars, period) {
  const out = new Array(bars.length).fill(null);
  if (bars.length <= period) return out;
  let avgGain = 0;
  let avgLoss = 0;
  for (let i = 1; i <= period; i++) {
    const diff = bars[i].close - bars[i - 1].close;
    if (diff >= 0) avgGain += diff;
    else avgLoss -= diff;
  }
  avgGain /= period;
  avgLoss /= period;
  out[period] = avgLoss === 0 ? 100 : Number((100 - 100 / (1 + avgGain / avgLoss)).toFixed(2));
  for (let i = period + 1; i < bars.length; i++) {
    const diff = bars[i].close - bars[i - 1].close;
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? -diff : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
    out[i] = avgLoss === 0 ? 100 : Number((100 - 100 / (1 + avgGain / avgLoss)).toFixed(2));
  }
  return out;
}

function calcKDJ(bars, n = 9) {
  const kArr = [];
  const dArr = [];
  const jArr = [];
  let k = 50;
  let d = 50;
  for (let i = 0; i < bars.length; i++) {
    const start = Math.max(0, i - n + 1);
    let hi = -Infinity;
    let lo = Infinity;
    for (let j = start; j <= i; j++) {
      if (bars[j].high > hi) hi = bars[j].high;
      if (bars[j].low < lo) lo = bars[j].low;
    }
    const rsv = hi === lo ? 50 : ((bars[i].close - lo) / (hi - lo)) * 100;
    k = (2 / 3) * k + (1 / 3) * rsv;
    d = (2 / 3) * d + (1 / 3) * k;
    const jVal = 3 * k - 2 * d;
    kArr.push(Number(k.toFixed(2)));
    dArr.push(Number(d.toFixed(2)));
    jArr.push(Number(jVal.toFixed(2)));
  }
  return { k: kArr, d: dArr, j: jArr };
}

function calcBOLL(bars, period = 20, mult = 2) {
  const mid = [];
  const upper = [];
  const lower = [];
  for (let i = 0; i < bars.length; i++) {
    if (i < period - 1) {
      mid.push(null);
      upper.push(null);
      lower.push(null);
      continue;
    }
    let sum = 0;
    for (let j = i - period + 1; j <= i; j++) sum += bars[j].close;
    const mean = sum / period;
    let sq = 0;
    for (let j = i - period + 1; j <= i; j++) sq += (bars[j].close - mean) ** 2;
    const std = Math.sqrt(sq / period);
    mid.push(mean);
    upper.push(mean + mult * std);
    lower.push(mean - mult * std);
  }
  return { mid, upper, lower };
}

function numberCitations(text, sources) {
  if (!sources || !sources.length) return text;
  const map = new Map(sources.map((s) => [s.id, s.n]));
  return String(text).replace(/\[([^\]]+)\]/g, (whole, inner) => {
    const parts = inner.split(/[,;]/).map((s) => s.trim());
    if (!parts.every((p) => /^e[1-9]\d*(?:\s*[-–—]\s*e[1-9]\d*)?$/.test(p))) return whole;
    const nums = [];
    for (const p of parts) {
      const [a, b] = p.split(/[-–—]/).map((x) => x.trim());
      if (!b) {
        if (map.has(a)) nums.push(map.get(a));
      } else {
        const start = Number(a.slice(1));
        const end = Number(b.slice(1));
        const step = start <= end ? 1 : -1;
        for (let k = start; k !== end + step; k += step) {
          const id = `e${k}`;
          if (map.has(id)) nums.push(map.get(id));
        }
      }
    }
    const unique = [...new Set(nums)];
    return unique.length ? `[${unique.join(", ")}]` : "";
  });
}

function renderMarkdown(md) {
  if (window.marked && typeof window.marked.parse === "function") {
    return window.marked.parse(md);
  }
  return `<pre>${escapeHtml(md)}</pre>`;
}

/* ---------- Init & Health ---------- */

async function loadHealth() {
  const pill = $("health-pill");
  const sysPre = $("sys-health-json");
  const llmPill = $("topbar-llm-pill");
  const dotsEl = $("status-dots");
  try {
    const res = await fetch("/health");
    const data = await res.json();
    state.healthData = data;
    if (data.cuda_available) {
      pill.textContent = "GPU 在线";
      pill.title = data.gpu_name;
      pill.classList.remove("offline");
    } else {
      pill.textContent = "CPU 模式运行";
      pill.classList.remove("offline");
    }
    if (llmPill && data.default_llm) {
      const label = data.default_llm.split("/").pop();
      llmPill.innerHTML = `<span class="pulse-dot"></span><span>${escapeHtml(label)}</span>`;
    }
    if (dotsEl) {
      dotsEl.innerHTML = `
        <span class="status-dot ${data.cuda_available ? "gold" : "on"}" title="GPU/CUDA"></span>
        <span class="status-dot ${data.kronos_loaded ? "green" : "gold"}" title="Kronos"></span>
        <span class="status-dot ${(data.configured_llm_providers || []).length ? "green" : ""}" title="LLM"></span>
        <span class="status-dot on" title="SQLite"></span>
      `;
    }
    sysPre.textContent = JSON.stringify(data, null, 2);
    const modelSel = $("agent-model");
    if (
      modelSel &&
      data.default_llm &&
      [...modelSel.options].some((o) => o.value === data.default_llm)
    ) {
      modelSel.value = data.default_llm;
      syncAgentSummary();
    }
    window.nebulaUI?.refresh();
  } catch (err) {
    pill.textContent = "后端离线";
    pill.classList.add("offline");
    sysPre.textContent = String(err);
  }
}

async function loadGlobalMarkets(manual = false) {
  const box = $("global-tickers");
  const btn = $("btn-refresh-global");
  if (btn) {
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
  }
  try {
    const res = await fetch("/api/market/global");
    const data = await res.json();
    const rows = data.markets || [];
    if (!rows.length) {
      box.textContent = "外围市场暂无数据";
      return;
    }
    box.innerHTML = rows
      .map((m) => {
        const cls = m.change_pct >= 0 ? "up" : "down";
        return `<span class="strip-item"><b>${escapeHtml(m.name)}</b><span>${m.price}</span> <span class="${cls}">${fmtPct(m.change_pct)}</span></span>`;
      })
      .join("");
    if (btn && manual) {
      btn.title = `已于 ${new Date().toLocaleTimeString("zh-CN")} 刷新最新外围市场数据`;
    }
  } catch {
    box.textContent = "外围市场拉取失败";
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
    }
  }
}

/* ---------- Charting ---------- */

// Window restoration can send a burst of resize events, including 0 × 0 and
// unchanged boxes. Resizing a hidden ECharts canvas discards its drawing.
function fitChart(chart) {
  if (!chart || document.hidden || chart.isDisposed?.()) return;
  const box = chart.getDom();
  if (!box?.clientWidth || !box.clientHeight) return;
  if (chart.getWidth() !== box.clientWidth || chart.getHeight() !== box.clientHeight) {
    chart.resize({silent:true, animation:{duration:0}});
  }
}

let layoutTimer;
function syncAgentSummary() {
  const model = $("agent-model").selectedOptions?.[0]?.textContent || "";
  const deep = document.querySelector('input[name="agent-mode"]:checked')?.value === "deep";
  $("agent-options-summary").textContent = [model, deep ? "深度" : "快速", state.promptEdited ? "自定义问题" : ""].filter(Boolean).join(" · ");
}

// Keep the fetched result set intact, including the records used for drilldowns.
function syncCompactRows(key, count, expanded) {
  const button = $(key + "-more");
  const body = $(key === "review" ? "review-table-body" : "quant-picks-body");
  const limit = 5;
  const open = count > limit && expanded;
  body.dataset.compact = open ? "no" : "yes";
  button.hidden = count <= limit;
  button.dataset.total = count;
  button.setAttribute("aria-expanded", String(open));
  button.textContent = open ? "收起至前 " + limit + " 条" : "查看其余 " + Math.max(0, count-limit) + " 条";
  if (key === "review") {
    $("review-table-title").textContent = "预测台账 · " + (open ? count : Math.min(limit, count))
      + " / " + (state.reviewData?.total_records ?? count) + " 条";
  }
}

function showOrderForm() {
  requestAnimationFrame(() => $("p-ord-symbol").scrollIntoView({block:"center"}));
}

function queueChartLayout() {
  clearTimeout(layoutTimer);
  if (document.hidden) return;
  layoutTimer = setTimeout(() => {
    if (document.hidden) return;
    for (const key of ["chart", "taChart", "reviewTrendChart", "reviewPieChart", "reviewBarChart",
                       "quantChart", "paperChart", "sentimentChart", "metaWeightsChart", "metaAccuracyChart"]) {
      fitChart(state[key]);
    }
    Object.values(state.dashCharts || {}).forEach(fitChart);
  }, 140);
}

function ensureChart() {
  if (!state.chart) {
    state.chart = window.echarts.init($("kline-chart"));
  }
  return state.chart;
}

function getPriceDecimals() {
  const code = (state.canonicalKey || "").split(":").pop() || "";
  return /^(50|51|52|56|58|15|16|18)/.test(code) ? 3 : 2;
}

function getActiveScale() {
  return state.displayIndex && state.showIndexScale && state.displayIndex.scale_ratio > 0
    ? Number(state.displayIndex.scale_ratio)
    : 1.0;
}

function getDisplayDecimals() {
  return state.displayIndex && state.showIndexScale ? 2 : getPriceDecimals();
}

function fmtScaled(val, scale = getActiveScale(), decimals = getDisplayDecimals()) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return "--";
  return (Number(val) * scale).toFixed(decimals);
}

function updateCloseKpi() {
  const hist = state.histBars || [];
  const last = hist[hist.length - 1];
  const prev = hist[hist.length - 2] || last;
  const toggleBtn = $("btn-toggle-scale");

  if (!last) {
    $("kpi-close").textContent = "--";
    toggleBtn?.classList.add("hidden");
    return;
  }

  const scale = getActiveScale();
  const decimals = getDisplayDecimals();
  const chgPct = prev?.close ? ((last.close / prev.close - 1) * 100) : 0;
  const chgCls = chgPct >= 0 ? "up" : "down";
  const sign = chgPct >= 0 ? "+" : "";
  const mainPrice = fmtScaled(last.close, scale, decimals);

  if (state.displayIndex) {
    toggleBtn.classList.remove("hidden");
    toggleBtn.textContent = state.showIndexScale
      ? `点位: ${state.displayIndex.index_name} (切ETF净值)`
      : `当前: ETF净值 (切${state.displayIndex.index_name})`;
    const sub = state.showIndexScale
      ? `ETF每股 ${last.close.toFixed(getPriceDecimals())} · ${last.date}`
      : `${state.displayIndex.index_name} ${state.displayIndex.index_close} · ${last.date}`;
    $("kpi-close").innerHTML =
      `${mainPrice} <span class="${chgCls}" style="font-size:13px;">${sign}${chgPct.toFixed(2)}%</span>` +
      `<div class="muted" style="font-size:11px;font-weight:400;margin-top:2px;">${escapeHtml(sub)}</div>`;
  } else {
    toggleBtn.classList.add("hidden");
    $("kpi-close").innerHTML =
      `${mainPrice} <span class="${chgCls}" style="font-size:13px;">${sign}${chgPct.toFixed(2)}%</span>` +
      `<div class="muted" style="font-size:11px;font-weight:400;margin-top:2px;">${escapeHtml(last.date)}</div>`;
  }
}

function formatVol(v, suffix = "") {
  if (v === null || v === undefined || !Number.isFinite(Number(v)) || Number(v) <= 0) return "--";
  const n = Number(v);
  if (n >= 1e8) return `${(n / 1e8).toFixed(2)} 亿${suffix}`;
  if (n >= 1e4) return `${(n / 1e4).toFixed(1)} 万${suffix}`;
  return `${Math.round(n)}${suffix}`;
}

function formatAmountYi(amt) {
  if (amt === null || amt === undefined || !Number.isFinite(Number(amt)) || Number(amt) <= 0) return null;
  const n = Number(amt);
  if (n >= 1e12) return `${(n / 1e12).toFixed(2)} 万亿元`;
  if (n >= 1e8) return `${(n / 1e8).toFixed(2)} 亿元`;
  if (n >= 1e4) return `${(n / 1e4).toFixed(1)} 万元`;
  return `${n.toFixed(0)} 元`;
}

function buildKlineTooltip(params, hist, pred, decimals, predLabel, scale = 1.0, rawDecimals = decimals) {
  if (!Array.isArray(params) || !params.length) return "";
  const idx = params[0].dataIndex;
  const isPred = idx >= hist.length;
  const bar = isPred ? pred[idx - hist.length] : hist[idx];
  if (!bar) return "";

  let prevClose = bar.open;
  if (!isPred && idx > 0) prevClose = hist[idx - 1].close;
  else if (isPred && idx === hist.length && hist.length) prevClose = hist[hist.length - 1].close;
  else if (isPred && idx > hist.length) prevClose = pred[idx - hist.length - 1].close;

  const chgAmt = prevClose ? (bar.close - prevClose) * scale : 0;
  const chgPct = prevClose ? ((bar.close - prevClose) / prevClose) * 100 : 0;
  const ampPct = prevClose ? (((bar.high - bar.low) / prevClose) * 100) : 0;
  const chgColor = chgPct >= 0 ? "#f23645" : "#089981";
  const sign = chgAmt >= 0 ? "+" : "";

  const tagColor = isPred ? "#fbbf24" : "#93c5fd";
  const tagText = isPred ? predLabel : "实盘日线";
  let patternRow = "";
  if (!isPred) {
    if (bar.close < bar.open && chgPct > 0.01) {
      patternRow = `<div style="display:flex;justify-content:space-between;color:#fbbf24;font-size:11px;"><span>K线形态</span><span>假阴真阳（高开低走仍收涨）</span></div>`;
    } else if (bar.close > bar.open && chgPct < -0.01) {
      patternRow = `<div style="display:flex;justify-content:space-between;color:#38bdf8;font-size:11px;"><span>K线形态</span><span>假阳真阴（低开高走仍收跌）</span></div>`;
    }
  }
  let html = `<div style="min-width:210px;line-height:1.55;">
    <div style="display:flex;justify-content:space-between;gap:10px;border-bottom:1px solid #2b3b55;padding-bottom:4px;margin-bottom:4px;">
      <b>${escapeHtml(bar.date)}</b>
      <span style="color:${tagColor};font-size:11px;">${escapeHtml(tagText)}</span>
    </div>
    <div style="display:flex;justify-content:space-between;"><span>当日涨跌幅</span><b style="color:${chgColor};">${sign}${chgPct.toFixed(2)}% (${sign}${chgAmt.toFixed(decimals)})</b></div>
    ${patternRow}
    <div style="display:flex;justify-content:space-between;"><span>日内振幅</span><span>${ampPct.toFixed(2)}%</span></div>
    <div style="display:flex;justify-content:space-between;"><span>开 / 收</span><span>${(bar.open * scale).toFixed(decimals)} / <b style="color:${chgColor}">${(bar.close * scale).toFixed(decimals)}</b></span></div>
    <div style="display:flex;justify-content:space-between;"><span>高 / 低</span><span>${(bar.high * scale).toFixed(decimals)} / ${(bar.low * scale).toFixed(decimals)}</span></div>`;

  if (Math.abs(scale - 1.0) > 1e-6) {
    html += `<div style="display:flex;justify-content:space-between;color:#94a3b8;"><span>ETF 每股价</span><span>${Number(bar.open).toFixed(rawDecimals)} / ${Number(bar.close).toFixed(rawDecimals)}</span></div>`;
  }

  if (isPred && hist.length) {
    const baseClose = hist[hist.length - 1].close;
    const cumPct = baseClose ? (bar.close / baseClose - 1) * 100 : 0;
    const cumSign = cumPct >= 0 ? "+" : "";
    const cumColor = cumPct >= 0 ? "#f23645" : "#089981";
    html += `<div style="display:flex;justify-content:space-between;"><span>较基准日累计</span><b style="color:${cumColor};">${cumSign}${cumPct.toFixed(2)}%</b></div>`;
    if (bar.p10_close !== undefined && bar.p90_close !== undefined) {
      html += `<div style="display:flex;justify-content:space-between;"><span>P10 ~ P90</span><span>${(bar.p10_close * scale).toFixed(decimals)} ~ ${(bar.p90_close * scale).toFixed(decimals)}</span></div>`;
    }
  }
  const isEtfMapped = Boolean(Math.abs(scale - 1.0) > 1e-6);
  if (bar.volume) {
    const volLabel = state.isIndex ? "指数成交量(股)" : isEtfMapped ? "ETF 成交量" : "成交量";
    const volUnit = state.isIndex ? "" : " 份/股";
    html += `<div style="display:flex;justify-content:space-between;"><span>${volLabel}</span><span>${formatVol(bar.volume, volUnit)}</span></div>`;
  }
  if (state.isIndex && !isPred) {
    if (Number(bar.market_total_amount) > 0) {
      const totLabel = bar.turnover_estimated ? "两市总成交额(估算)" : "两市总成交额";
      html += `<div style="display:flex;justify-content:space-between;color:#f2d594;"><span>${totLabel}</span><b>${formatAmountYi(bar.market_total_amount)}</b></div>`;
      if (Number(bar.sh_amount) > 0 && Number(bar.sz_amount) > 0) {
        html += `<div style="display:flex;justify-content:space-between;color:#94a3b8;font-size:11px;"><span>沪市 / 深市</span><span>${(Number(bar.sh_amount) / 1e8).toFixed(0)} 亿 / ${(Number(bar.sz_amount) / 1e8).toFixed(0)} 亿</span></div>`;
      }
    } else {
      const amtTxt = formatAmountYi(bar.amount);
      if (amtTxt) {
        html += `<div style="display:flex;justify-content:space-between;color:#94a3b8;"><span>成交额</span><span>${amtTxt}</span></div>`;
      } else if (bar.volume) {
        html += `<div style="display:flex;justify-content:space-between;color:#94a3b8;font-size:11px;"><span>两市全市场成交额</span><span>见情绪看板/大盘总览</span></div>`;
      }
    }
  } else if (bar.volume) {
    const amtTxt = formatAmountYi(bar.amount);
    if (amtTxt) {
      const amtLabel = isEtfMapped ? "ETF 成交额" : "成交额";
      html += `<div style="display:flex;justify-content:space-between;color:#94a3b8;"><span>${amtLabel}</span><span>${amtTxt}</span></div>`;
    }
  }
  for (const p of params) {
    if (p.seriesName === "MA5" || p.seriesName === "MA20") {
      if (p.data !== null && p.data !== undefined) {
        html += `<div style="display:flex;justify-content:space-between;"><span style="color:#8b9bb4;">${escapeHtml(p.seriesName)}</span><span>${Number(p.data).toFixed(decimals)}</span></div>`;
      }
    }
  }
  html += "</div>";
  return html;
}

function updateMaStrip(hist, ma5, ma10, ma20, ma60, scale, decimals) {
  const el = $("kline-ma-bar");
  if (!el || !hist.length) return;
  const idx = hist.length - 1;
  const bar = hist[idx];
  const prev = idx > 0 ? hist[idx - 1] : bar;
  const chgPct = prev.close ? ((bar.close - prev.close) / prev.close) * 100 : 0;
  const cls = chgPct >= 0 ? "up" : "down";
  const fmtM = (arr) => (arr[idx] === null || arr[idx] === undefined ? "--" : Number(arr[idx]).toFixed(decimals));
  const mktTurnoverChip =
    state.isIndex && Number(bar.market_total_amount) > 0
      ? `<span style="color:#f2d594;">两市成交 <b>${formatAmountYi(bar.market_total_amount)}</b>${bar.turnover_estimated ? "(估)" : ""}</span>`
      : "";
  el.innerHTML =
    `<span>${escapeHtml(bar.date)}</span>` +
    `<span>开 <b>${(bar.open * scale).toFixed(decimals)}</b></span>` +
    `<span>高 <b>${(bar.high * scale).toFixed(decimals)}</b></span>` +
    `<span>低 <b>${(bar.low * scale).toFixed(decimals)}</b></span>` +
    `<span>收 <b class="${cls}">${(bar.close * scale).toFixed(decimals)} (${fmtPct(chgPct)})</b></span>` +
    mktTurnoverChip +
    `<span style="color:#60a5fa;">MA5 ${fmtM(ma5)}</span>` +
    `<span style="color:#d8b36a;">MA10 ${fmtM(ma10)}</span>` +
    `<span style="color:#c084fc;">MA20 ${fmtM(ma20)}</span>` +
    `<span style="color:#34d399;">MA60 ${fmtM(ma60)}</span>`;
}

function inactivePanel(tab) {
  const panel = $("tab-" + tab);
  return panel?.classList.contains("tab-panel") && !panel.classList.contains("active");
}

// Other views still consume each response. Only build charts/tables on the
// destination tab, keeping at most the latest pending draw for each section.
const deferredPanels = new Map();
function deferPanel(tab, draw, data) {
  if (!inactivePanel(tab)) return false;
  deferredPanels.set(draw,{tab,data});
  window.nebulaUI?.refresh();
  maybeRenderDashboard();
  return true;
}

function flushPanel(tab) {
  for (const [draw,item] of deferredPanels) {
    if (item.tab !== tab) continue;
    deferredPanels.delete(draw);
    draw(item.data);
  }
}

function renderChart({ preserveZoom = false } = {}) {
  if (inactivePanel("workbench")) return;
  const chart = ensureChart();
  // Freeze the exact chart basis. A partial live bar may overlap forecast day one.
  const hist = state.forecast?.boardHistory || state.histBars || [];
  if (!hist.length) return;

  const pred = state.forecast?.predicted_bars || [];
  const scale = getActiveScale();
  const decimals = getDisplayDecimals();
  const rawDecimals = getPriceDecimals();
  const sVal = (v) => Number((Number(v) * scale).toFixed(decimals));
  const allDates = [...hist.map((b) => b.date), ...pred.map((b) => b.date)];

  // Use a single unified candlestick series so candles stay full-width and share one Y-axis scale.
  const allCandles = [
    ...hist.map((b) => [sVal(b.open), sVal(b.close), sVal(b.low), sVal(b.high)]),
    ...pred.map((b) => ({
      value: [sVal(b.open), sVal(b.close), sVal(b.low), sVal(b.high)],
      itemStyle: {
        color: "rgba(216, 179, 106, 0.88)",
        color0: "rgba(56, 189, 248, 0.85)",
        borderColor: "#f2d594",
        borderColor0: "#38bdf8",
        borderWidth: 1.5,
        borderType: "dashed",
      },
    })),
  ];

  const ma5 = [...calcMA(hist, 5).map((v) => (v === null ? null : sVal(v))), ...pred.map(() => null)];
  const ma10 = [...calcMA(hist, 10).map((v) => (v === null ? null : sVal(v))), ...pred.map(() => null)];
  const ma20 = [...calcMA(hist, 20).map((v) => (v === null ? null : sVal(v))), ...pred.map(() => null)];
  const ma60 = [...calcMA(hist, 60).map((v) => (v === null ? null : sVal(v))), ...pred.map(() => null)];
  updateMaStrip(hist, ma5, ma10, ma20, ma60, scale, decimals);

  const useIndexTurnoverBar = state.isIndex && hist.some((b) => Number(b.market_total_amount) > 0);
  const volPillBtn = document.querySelector('#kline-ind-bar .ind-pill[data-ind="vol"]');
  if (volPillBtn) volPillBtn.textContent = useIndexTurnoverBar ? "两市成交额" : "成交量";

  const volumes = [
    ...hist.map((b) => ({
      value: useIndexTurnoverBar ? Number((Number(b.market_total_amount || 0) / 1e8).toFixed(1)) : b.volume,
      itemStyle: { color: b.close >= b.open ? "rgba(242,54,69,0.58)" : "rgba(16,185,129,0.58)" },
    })),
    ...pred.map((b) => ({
      value: useIndexTurnoverBar ? 0 : (b.volume || 0),
      itemStyle: { color: "rgba(216,179,106,0.42)" },
    })),
  ];

  const lastHist = hist[hist.length - 1];
  const prevHist = hist.length >= 2 ? hist[hist.length - 2] : lastHist;
  const todayChgPct = prevHist.close ? ((lastHist.close / prevHist.close - 1) * 100) : 0;
  const todayTag = `今 ${todayChgPct >= 0 ? "+" : ""}${todayChgPct.toFixed(2)}%`;

  const mpData = [
    {
      coord: [lastHist.date, sVal(lastHist.high)],
      value: todayTag,
      itemStyle: { color: todayChgPct >= 0 ? "#f23645" : "#10b981" },
    },
  ];
  if (pred.length) {
    const lastPred = pred[pred.length - 1];
    const cumPct = lastHist.close ? ((lastPred.close / lastHist.close - 1) * 100) : 0;
    mpData.push({
      coord: [lastPred.date, sVal(lastPred.high)],
      value: `预 ${cumPct >= 0 ? "+" : ""}${cumPct.toFixed(2)}%`,
      itemStyle: { color: "#b88b3d" },
    });
  }

  const series = [
    {
      name: "K线",
      type: "candlestick",
      data: allCandles,
      itemStyle: {
        color: "#f23645",
        color0: "#10b981",
        borderColor: "#f23645",
        borderColor0: "#10b981",
      },
      markPoint: {
        symbol: "roundRect",
        symbolSize: [74, 22],
        symbolOffset: [0, -18],
        label: { color: "#ffffff", fontSize: 11, fontWeight: 700 },
        data: mpData,
      },
      markLine: pred.length
        ? {
            symbol: "none",
            silent: true,
            lineStyle: { color: "#d8b36a", type: "dashed", width: 1.5 },
            label: { formatter: "Kronos 预测起点", color: "#f2d594", fontSize: 11 },
            data: [{ xAxis: lastHist.date }],
          }
        : undefined,
      markArea: pred.length
        ? {
            silent: true,
            itemStyle: { color: "rgba(216, 179, 106, 0.06)" },
            data: [[{ xAxis: pred[0].date }, { xAxis: pred[pred.length - 1].date }]],
          }
        : undefined,
    },
    {
      name: "MA5",
      type: "line",
      data: ma5,
      smooth: true,
      showSymbol: false,
      lineStyle: { width: 1.15, color: "#60a5fa" },
    },
    {
      name: "MA10",
      type: "line",
      data: ma10,
      smooth: true,
      showSymbol: false,
      lineStyle: { width: 1.15, color: "#d8b36a" },
    },
    {
      name: "MA20",
      type: "line",
      data: ma20,
      smooth: true,
      showSymbol: false,
      lineStyle: { width: 1.15, color: "#c084fc" },
    },
    {
      name: "MA60",
      type: "line",
      data: ma60,
      smooth: true,
      showSymbol: false,
      lineStyle: { width: 1.15, color: "#34d399" },
    },
  ];

  const legendNames = ["K线", "MA5", "MA10", "MA20", "MA60"];
  if (state.showBoll) {
    const boll = calcBOLL(hist);
    const pad = pred.map(() => null);
    series.push(
      {
        name: "BOLL上轨",
        type: "line",
        data: [...boll.upper.map((v) => (v === null ? null : sVal(v))), ...pad],
        showSymbol: false,
        lineStyle: { width: 1, type: "dotted", color: "#f59e0b" },
      },
      {
        name: "BOLL下轨",
        type: "line",
        data: [...boll.lower.map((v) => (v === null ? null : sVal(v))), ...pad],
        showSymbol: false,
        lineStyle: { width: 1, type: "dotted", color: "#38bdf8" },
      },
    );
    legendNames.push("BOLL上轨", "BOLL下轨");
  }

  const subPad = pred.map(() => null);
  if (state.subIndicator === "macd") {
    const { dif, dea, hist: macdHist } = calcMACD(hist);
    series.push(
      {
        name: "MACD柱",
        type: "bar",
        xAxisIndex: 1,
        yAxisIndex: 1,
        data: [
          ...macdHist.map((v) => ({
            value: v,
            itemStyle: { color: v >= 0 ? "rgba(242,54,69,0.72)" : "rgba(16,185,129,0.72)" },
          })),
          ...subPad,
        ],
      },
      { name: "DIF", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...dif, ...subPad], lineStyle: { width: 1.2, color: "#f2d594" } },
      { name: "DEA", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...dea, ...subPad], lineStyle: { width: 1.2, color: "#60a5fa" } },
    );
  } else if (state.subIndicator === "rsi") {
    series.push(
      { name: "RSI6", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...calcRSI(hist, 6), ...subPad], lineStyle: { width: 1.2, color: "#f2d594" } },
      { name: "RSI12", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...calcRSI(hist, 12), ...subPad], lineStyle: { width: 1.2, color: "#60a5fa" } },
      { name: "RSI24", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...calcRSI(hist, 24), ...subPad], lineStyle: { width: 1.2, color: "#c084fc" } },
    );
  } else if (state.subIndicator === "kdj") {
    const kdj = calcKDJ(hist);
    series.push(
      { name: "K", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...kdj.k, ...subPad], lineStyle: { width: 1.2, color: "#f2d594" } },
      { name: "D", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...kdj.d, ...subPad], lineStyle: { width: 1.2, color: "#60a5fa" } },
      { name: "J", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, data: [...kdj.j, ...subPad], lineStyle: { width: 1.2, color: "#f472b6" } },
    );
  } else {
    series.push({
      name: useIndexTurnoverBar ? "两市成交额(亿)" : "成交量",
      type: "bar",
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: volumes,
    });
  }

  if (pred.length) {
    const anchorPad = [...hist.slice(0, -1).map(() => null), sVal(lastHist.close)];
    const medLine = [...anchorPad, ...pred.map((b) => sVal(b.close))];
    const p10 = [...anchorPad, ...pred.map((b) => sVal(b.p10_close))];
    const p90 = [...anchorPad, ...pred.map((b) => sVal(b.p90_close))];

    const upperCoords = [[hist.length - 1, sVal(lastHist.close)], ...pred.map((b, i) => [hist.length + i, sVal(b.p90_close)])];
    const lowerCoords = [[hist.length - 1, sVal(lastHist.close)], ...pred.map((b, i) => [hist.length + i, sVal(b.p10_close)])];

    legendNames.push("Kronos 预测中位线", "P90 上沿", "P10 下沿");
    series.push(
      {
        name: "Kronos 预测中位线",
        type: "line",
        data: medLine,
        showSymbol: true,
        symbolSize: 5,
        lineStyle: { width: 2.2, color: "#f2d594" },
        itemStyle: { color: "#f2d594" },
      },
      {
        name: "P10 下沿",
        type: "line",
        data: p10,
        showSymbol: false,
        lineStyle: { width: 1.1, type: "dashed", color: "rgba(216,179,106,0.75)" },
      },
      {
        name: "P90 上沿",
        type: "line",
        data: p90,
        showSymbol: false,
        lineStyle: { width: 1.1, type: "dashed", color: "rgba(216,179,106,0.75)" },
      },
      {
        name: "P10-P90 置信带",
        type: "custom",
        silent: true,
        tooltip: { show: false },
        z: 1,
        renderItem(params, api) {
          const topPts = upperCoords.map(([idx, val]) => api.coord([idx, val]));
          const botPts = lowerCoords.map(([idx, val]) => api.coord([idx, val]));
          const rawPoly = [...topPts, ...botPts.reverse()];
          const points = echarts.graphic?.clipPointsByRect
            ? echarts.graphic.clipPointsByRect(rawPoly, params.coordSys)
            : rawPoly;
          return {
            type: "polygon",
            shape: { points },
            style: { fill: "rgba(216, 179, 106, 0.16)" },
          };
        },
        data: [0],
      },
    );
  }

  const totalLen = allDates.length;
  const focusBars = pred.length ? 45 + pred.length : 70;
  let startPct = totalLen > focusBars ? Math.round(((totalLen - focusBars) / totalLen) * 100) : 0;
  let endPct = 100;
  if (preserveZoom && state.chart) {
    try {
      const prevDz = state.chart.getOption()?.dataZoom?.[0];
      if (prevDz && Number.isFinite(prevDz.start) && Number.isFinite(prevDz.end)) {
        startPct = prevDz.start;
        endPct = prevDz.end;
      }
    } catch {
      // keep default zoom
    }
  }

  chart.setOption(
    {
      backgroundColor: "transparent",
      animation: !preserveZoom,
      animationDuration: preserveZoom ? 0 : 260,
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross" },
        backgroundColor: "rgba(15, 14, 13, 0.94)",
        borderColor: "rgba(216, 179, 106, 0.45)",
        textStyle: { color: "#edf0f5", fontSize: 12 },
        formatter: (params) => buildKlineTooltip(params, hist, pred, decimals, "Kronos 预测", scale, rawDecimals),
      },
      legend: {
        top: 2,
        textStyle: { color: "#8a92a0", fontSize: 11 },
        data: legendNames,
      },
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      grid: [
        { left: 56, right: 20, top: 34, height: "58%" },
        { left: 56, right: 20, top: "73%", height: "16%" },
      ],
      xAxis: [
        {
          type: "category",
          data: allDates,
          boundaryGap: true,
          axisLine: { lineStyle: { color: "rgba(255,255,255,0.12)" } },
          axisLabel: { color: "#8a92a0", fontSize: 11 },
        },
        {
          type: "category",
          gridIndex: 1,
          data: allDates,
          boundaryGap: true,
          axisLabel: { show: false },
          axisLine: { lineStyle: { color: "rgba(255,255,255,0.12)" } },
        },
      ],
      yAxis: [
        {
          scale: true,
          splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
          axisLabel: { color: "#8a92a0", fontSize: 11 },
        },
        {
          scale: true,
          gridIndex: 1,
          splitNumber: 2,
          axisLabel: { color: "#8a92a0", fontSize: 10, show: state.subIndicator !== "vol" },
          splitLine: { show: false },
        },
      ],
      dataZoom: [
        { type: "inside", xAxisIndex: [0, 1], start: startPct, end: endPct },
        {
          show: true,
          xAxisIndex: [0, 1],
          type: "slider",
          bottom: 4,
          height: 18,
          start: startPct,
          end: endPct,
          borderColor: "rgba(255,255,255,0.1)",
          fillerColor: "rgba(216,179,106,0.14)",
          textStyle: { color: "#8a92a0" },
        },
      ],
      series,
    },
    preserveZoom ? { replaceMerge: ["series"], lazyUpdate: true } : true,
  );
}

/* ---------- Persistent Watchlist ---------- */

function isInWatchlist(keyOrCode) {
  const target = String(keyOrCode || "").trim().toUpperCase();
  if (!target) return false;
  if (target.startsWith("TDX:")) return state.boardWatchlist.some(w=>w.canonical_key===target);
  if (target.includes(":")) {
    return state.watchlist.some((w) => w.canonical_key === target);
  }
  return state.watchlist.some((w) => w.canonical_key === target || w.code === target);
}

function renderBoardWatchlist() {
  const bar = $("board-watchlist");
  if (!bar) return;
  bar.hidden = !state.boardWatchlist.length;
  if (bar.hidden) { bar.innerHTML = ""; return; }
  const key = state.loadingKey || state.canonicalKey;
  bar.innerHTML = '<span class="board-watch-label">自选板块</span>' + state.boardWatchlist.map(w=>{
    const sym = escapeHtml(w.canonical_key), name = escapeHtml(w.name);
    return `<span class="chip-item ${key===w.canonical_key?"active":""}">
      <button class="chip-main" type="button" data-key="${sym}" title="查看${name}成分和行情">${name} <small>${escapeHtml(w.code)}</small></button>
      <button class="chip-del" type="button" data-key="${sym}" aria-label="移除${name}" title="移出自选板块">×</button></span>`;
  }).join("");
}

function renderWatchlist() {
  renderBoardWatchlist();
  const bar = $("watchlist-bar");
  if (!bar) return;
  if (!state.watchlist.length) {
    bar.innerHTML = `<span class="muted" style="font-size:12px;">自选为空，点击下方「☆ 加入自选」固定常用标的</span>`;
    return;
  }
  const activeKey = (
    state.symbolLoading && state.loadingKey ? state.loadingKey : state.canonicalKey || ""
  ).trim().toUpperCase();
  bar.innerHTML = state.watchlist
    .map((w) => {
      const wKey = (w.canonical_key || "").toUpperCase();
      const wCode = (w.code || "").toUpperCase();
      const isActive = activeKey
        ? (activeKey.includes(":") ? wKey === activeKey : wCode === activeKey)
        : w.code === state.symbol;
      return `<span class="chip-item ${isActive ? "active" : ""}">
        <button class="chip-main" data-key="${escapeHtml(w.canonical_key)}" data-code="${escapeHtml(w.code)}" type="button">${escapeHtml(w.code)} ${escapeHtml(w.name)}</button>
        <button class="chip-del" data-key="${escapeHtml(w.canonical_key)}" title="移出自选" type="button">×</button>
      </span>`;
    })
    .join("");
  revealCurrentChip();
}

function revealCurrentChip() {
  const bar = $("watchlist-bar");
  const active = bar?.querySelector(".chip-item.active");
  if (active && bar.clientWidth) bar.scrollLeft = active.offsetLeft - (bar.clientWidth-active.offsetWidth)/2;
}

function syncLinkedSymbolInputs() {
  if (!state.canonicalKey || state.canonicalKey.startsWith("TDX:")) return;
  if ($("meta-symbol")) $("meta-symbol").value = state.canonicalKey;
  if ($("p-ord-symbol")) $("p-ord-symbol").value = state.canonicalKey;
  if ($("m-symbol")) $("m-symbol").value = state.canonicalKey;
  if ($("rec-symbol")) $("rec-symbol").value = state.canonicalKey;
  if ($("meta-symbol-badge")) {
    $("meta-symbol-badge").textContent = `当前联动：${state.name || state.canonicalKey} (${state.canonicalKey})`;
  }
}

function updateWatchButton() {
  const btn = $("btn-toggle-watch");
  const board = Boolean(state.canonicalKey?.startsWith("TDX:"));
  const detail = $("btn-board-detail");
  if (detail) detail.hidden = !board;
  window.boardView?.syncWatch?.();
  const kronos = $("btn-kronos");
  if (kronos) kronos.hidden = false;
  if ($("board-notice")) $("board-notice").hidden = !board;
  for (const id of ["btn-quick-paper-buy", "btn-run-agent"]) {
    const control = $(id);
    if (control) control.hidden = board;
  }
  if (btn) {
    btn.disabled = Boolean(state.symbolLoading);
    const active = isInWatchlist(state.canonicalKey);
    btn.textContent = active ? "★ 已在自选" : "☆ 加入自选";
    btn.classList.toggle("btn-watch-active", active);
  }
  document.querySelectorAll("#quant-picks-body .btn-add-watch").forEach((b) => {
    const active = isInWatchlist(b.dataset.symbol);
    b.textContent = active ? "★ 已自选" : "☆ 自选";
    b.classList.toggle("btn-watch-active", active);
  });
}

function trimHistoryCache() {
  const cache = state.historyCache;
  if (cache.size <= 96) return;
  const keep = new Set([state.canonicalKey, state.dashFocusSymbol,
    ...state.watchlist.map(item => item.canonical_key || item.code)]);
  for (const [key, entry] of cache) {
    if (cache.size <= 96) break;
    if (!keep.has(key) && !keep.has(entry.data?.canonical_key)) cache.delete(key);
  }
}

function cacheSymbolBars(key, data, requestedAt) {
  if (!data?.bars?.length || data.fallback_bar) return;
  const canonical = (data.canonical_key || "").toUpperCase();
  const code = (data.symbol || "").toUpperCase();
  const keys = new Set([key.toUpperCase(), canonical]);
  if (code && !code.startsWith("000") && !canonical.startsWith("TDX:")) keys.add(code);
  const entry = { ts: Date.now(), requestedAt, data };
  for (const alias of keys) {
    if (!alias) continue;
    const previous = state.historyCache.get(alias);
    if (previous && ((previous.requestedAt ?? previous.ts) > requestedAt ||
        previous.data?.bars?.at(-1)?.date > data.bars.at(-1)?.date)) continue;
    state.historyCache.delete(alias);
    state.historyCache.set(alias, entry);
  }
  trimHistoryCache();
}

// Mainland quotes use UTC+8 throughout the year, even when the desktop
// follows daylight saving time. The chart has wider windows than order entry.
let exchangeCalendar = null;
function shanghaiClock(timestamp = Date.now()) {
  const clock = new Date(timestamp + 8 * 3600000);
  const day = clock.toISOString().slice(0, 10);
  const weekday = clock.getUTCDay();
  const calendar = exchangeCalendar?.day === day ? exchangeCalendar : null;
  return {
    day, minutes: clock.getUTCHours() * 60 + clock.getUTCMinutes(),
    tradingDay: weekday >= 1 && weekday <= 5 && calendar?.open !== false,
    unverified: calendar?.ready === false,
  };
}

function syncExchangeCalendar({day, calendar_ready, session_day, phase}) {
  const clock = shanghaiClock();
  if (day !== clock.day) return;
  // Older servers report "closed" from 14:57 onward, including the
  // closing auction. Only infer a holiday within unambiguous hours.
  const legacyClosed = phase === "closed" && clock.minutes >= 565 && clock.minutes < 897;
  const open = calendar_ready !== false && (session_day ?? !legacyClosed);
  if (exchangeCalendar?.day === day && exchangeCalendar.open === open && exchangeCalendar.ready === calendar_ready) return;
  exchangeCalendar = {day, ready:calendar_ready, open};
  updateLiveToggleUI();
}

function historyCacheTtlMs() {
  const {tradingDay, minutes} = shanghaiClock();
  return tradingDay && minutes >= 565 && minutes <= 910 ? 180_000 : 1_800_000;
}

async function preloadWatchlistHistory() {
  const items = state.watchlist || [];
  if (!items.length) return;
  const badge = $("watchlist-preload-badge");
  const ttl = historyCacheTtlMs();
  const pending = items.filter((w) => {
    const key = (w.canonical_key || w.code || "").toUpperCase();
    const hit = state.historyCache.get(key);
    return !hit || Date.now() - hit.ts >= ttl;
  });
  if (!pending.length) {
    if (badge) badge.textContent = `已加载 ${items.length}/${items.length} 支自选`;
    return;
  }

  let okCount = items.length - pending.length;
  let doneCount = items.length - pending.length;
  const updateBadge = () => {
    if (!badge) return;
    if (doneCount >= items.length) {
      badge.textContent =
        okCount >= items.length
          ? `已加载 ${okCount} 只`
          : `已加载 ${okCount}/${items.length} 只`;
    } else {
      badge.textContent = `加载中 ${okCount}/${items.length}`;
    }
  };
  updateBadge();

  let cursor = 0;
  const workers = Array.from({ length: Math.min(3, pending.length) }, async () => {
    while (cursor < pending.length) {
      const idx = cursor++;
      const w = pending[idx];
      const sym = w.canonical_key || w.code;
      let loaded = false;
      for (let attempt = 0; attempt < 2 && !loaded; attempt++) {
        try {
          if (attempt > 0) await new Promise((r) => setTimeout(r, 350));
          const requestedAt = Date.now();
          const res = await fetch(`/api/market/history?symbol=${encodeURIComponent(sym)}&days=180`);
          if (res.ok) {
            const data = await res.json();
            if (Array.isArray(data.bars) && data.bars.length && !data.fallback_bar) {
              cacheSymbolBars(sym, data, requestedAt);
              window.nebulaUI?.updateQuote(w.canonical_key);
              loaded = true;
            }
          }
        } catch {
          // retry once on transient preload timeout
        }
      }
      if (loaded) okCount++;
      doneCount++;
      updateBadge();
    }
  });
  await Promise.allSettled(workers);
}

let watchRevision = 0;
function applyWatchlist(data) {
  state.watchlist = data.items || [];
  state.boardWatchlist = data.boards || [];
  state.watchlistLoaded = true;
  renderWatchlist();
  updateWatchButton();
  window.nebulaUI?.refresh();
  maybeRenderDashboard();
}

async function loadWatchlist() {
  const revision = watchRevision;
  try {
    const res = await fetch("/api/watchlist");
    if (!res.ok) return;
    const data = await res.json();
    if (revision !== watchRevision) return;
    applyWatchlist(data);
    if (!state.watchlistPreloaded) {
      state.watchlistPreloaded = true;
      preloadWatchlistHistory();
    }
  } catch {
    // Show the empty state if no watchlist was available.
  } finally {
    if (!state.watchlistLoaded) {
      state.watchlistLoaded = true;
      window.nebulaUI?.refresh();
    }
  }
}

async function addToWatchlist(symbol, name) {
  const res = await fetch("/api/watchlist", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ symbol, name: name || null }),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "加入自选失败");
  watchRevision++;
  applyWatchlist(data);
}

async function removeFromWatchlist(canonicalKey) {
  const res = await fetch(`/api/watchlist/${encodeURIComponent(canonicalKey)}`, {
    method: "DELETE",
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "移出自选失败");
  watchRevision++;
  applyWatchlist(data);
}

async function toggleCurrentWatchlist() {
  const key = state.canonicalKey || state.symbol;
  if (!key) return;
  try {
    if (isInWatchlist(key)) {
      await removeFromWatchlist(key);
    } else {
      await addToWatchlist(key, state.name);
    }
  } catch (err) {
    $("active-meta").textContent = `自选操作失败: ${err.message}`;
  }
}

/* ---------- Symbol Loading & Kronos ---------- */

function isAshareTradingSession(clock = shanghaiClock()) {
  const {tradingDay, minutes} = clock;
  return tradingDay && ((minutes >= 565 && minutes <= 695) || (minutes >= 775 && minutes <= 905));
}

function updateLiveToggleUI() {
  const btn = $("btn-live-toggle");
  if (!btn) return;
  if (!state.liveRefreshEnabled) {
    btn.textContent = "行情自动刷新 · 关";
    btn.style.borderColor = "";
    btn.style.color = "";
    return;
  }
  const clock = shanghaiClock();
  const activeSession = isAshareTradingSession(clock);
  const lunch = clock.tradingDay && clock.minutes >= 690 && clock.minutes < 780;
  const label = clock.unverified ? "日历待核验" :
    !activeSession ? (lunch ? "午休待机" : "休市待机") :
    clock.minutes < 570 ? "开盘前" : clock.minutes >= 900 ? "收盘后" :
    lunch ? "午间" : "盘中";
  const text = activeSession ? "🟢 行情自动刷新 · " + label : "🕒 行情刷新 · " + label;
  if (btn.textContent !== text) btn.textContent = text;
  btn.style.borderColor = activeSession ? "rgba(16,185,129,0.55)" : "";
  btn.style.color = activeSession ? "#6ee7b7" : "";
}

function applyLoadedSymbolData(data, { fromCache = false, silentLive = false } = {}) {
  const sameChart = silentLive && state.canonicalKey === data.canonical_key
    && JSON.stringify(state.histBars) === JSON.stringify(data.bars)
    && JSON.stringify(state.displayIndex) === JSON.stringify(data.display_index || null);
  if (sameChart && !state.symbolLoading && state.name === data.name
      && Boolean(state.isIndex) === Boolean(data.is_index)) {
    if (data.is_board) window.nebulaUI?.refresh();
    return;
  }
  state.symbol = data.symbol;
  state.canonicalKey = data.canonical_key;
  state.name = data.name;
  state.isIndex = Boolean(data.is_index);
  state.histBars = data.bars || [];
  state.boardBasis = data.board_basis;
  if (data.is_board && !state.forecast?.is_board && $("board-notice")) {
    $("board-notice").textContent = "仅用已收盘日线预测 · 板块独立复盘，不参与交易";
  }
  state.displayIndex = data.display_index || null;
  if (!silentLive) {
    state.showIndexScale = Boolean(state.displayIndex);
  }
  state.symbolLoading = false;

  if (!silentLive) {
    renderWatchlist();
    updateWatchButton();
    syncLinkedSymbolInputs();
    if (!state.promptEdited) {
      $("agent-prompt").value = buildTemplate(state.activeTpl);
    }
  }

  $("active-title").textContent = state.displayIndex
    ? `${data.canonical_key} ${data.name}（映射 ${state.displayIndex.index_name} ${state.displayIndex.index_close}）`
    : `${data.canonical_key} ${data.name}`;
  const drawerHint = $("drawer-symbol-hint");
  if (drawerHint) drawerHint.textContent = `当前标的：${data.canonical_key} ${data.name}`;
  const last = state.histBars[state.histBars.length - 1];
  updateCloseKpi();
  const srcLabel = data.data_source ? ` · 数据源 ${data.data_source}` : "";
  const cacheHint = fromCache ? " · 缓存" : "";
  const nowStr = new Date().toLocaleTimeString("zh-CN", {timeZone:"Asia/Shanghai", hourCycle:"h23"});
  const liveHint = silentLive ? ` · ${nowStr} 实时更新` : "";
  const basis = data.is_board ? "板块日线" : "前复权日线";
  $("active-meta").textContent = `${basis} · ${state.histBars.length} 个交易日 (截至 ${last?.date || "--"})${srcLabel}${cacheHint}${liveHint}`;
  if (!sameChart) renderChart({ preserveZoom: silentLive });
  if (!state.dashFocusSymbol || state.dashFocusSymbol === data.canonical_key) {
    state.dashFocusSymbol = data.canonical_key;
    state.dashFocusData = {
      canonical_key: data.canonical_key,
      name: data.name,
      bars: state.histBars,
      display_index: state.displayIndex,
    };
  }
  if ($("tab-nebula")?.classList.contains("active")) {
    window.nebulaUI?.refresh();
  }
  if ($("tab-dashboard")?.classList.contains("active")) {
    maybeRenderDashboard();
  }
}

async function refreshActiveSymbolLive({ manual = false } = {}) {
  updateLiveToggleUI();
  if (!state.canonicalKey || state.liveRefreshInFlight) return;
  if (!manual) {
    if (document.hidden || !state.liveRefreshEnabled || !isAshareTradingSession()) return;
    if (!$("tab-workbench")?.classList.contains("active")) return;
  }

  const activeKey = state.canonicalKey;
  const requestedAt = Date.now();
  const seq = state.loadSeq;
  const btn = $("btn-live-refresh");
  state.liveRefreshInFlight = true;
  if (manual && btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 刷新中...";
  }
  try {
    const res = await fetch(`/api/market/history?symbol=${encodeURIComponent(activeKey)}&days=180&force=true`);
    if (!res.ok) return;
    const data = await res.json();
    const curLast = state.histBars?.length ? String(state.histBars[state.histBars.length - 1]?.date || "") : "";
    const newLast = data.bars?.length ? String(data.bars[data.bars.length - 1]?.date || "") : "";
    if (curLast && newLast && newLast < curLast) {
      return;
    }
    if (data.fallback_bar || seq !== state.loadSeq) return;
    if (data.is_board) await attachBoardReference(data);
    if (seq !== state.loadSeq) return;
    cacheSymbolBars(activeKey, data, requestedAt);
    if (seq === state.loadSeq && state.canonicalKey === activeKey && !state.symbolLoading
        && (manual || (!document.hidden && state.liveRefreshEnabled && $("tab-workbench")?.classList.contains("active")))) {
      applyLoadedSymbolData(data, { fromCache: false, silentLive: true });
    }
    if (manual || (++state.liveRefreshTicks % 2 === 0)) {
      loadGlobalMarkets();
    }
  } catch {
    // ignore transient live refresh failure
  } finally {
    state.liveRefreshInFlight = false;
    if (manual && btn) {
      btn.disabled = false;
      btn.textContent = "刷新";
    }
  }
}

// A sampled daily series can even move in the opposite direction to the
// index. Keep the mapped intraday quote separate from those OHLC bars.
async function boardIndexReference(key, lastDate) {
  const code = key.slice(4);
  try {
    const res = await fetch(`/api/market/boards/${encodeURIComponent(code)}?trend_only=true`);
    if (!res.ok) return null;
    const {code: returned, trend, expected} = await res.json();
    const points = trend?.points;
    if (returned !== code || !/^BK\d+$/.test(trend?.code) || !Number.isFinite(trend.previous) ||
        trend.previous <= 0 || !Array.isArray(points) || points.length < 2 || !expected || expected < lastDate ||
        !points.every(([stamp,price],i)=>stamp.slice(0,10) === expected && Number.isFinite(price) &&
          price > 0 && (!i || stamp > points[i-1][0]))) return null;
    const [stamp,close] = points.at(-1);
    const samples = Math.min(24,points.length);
    const spark = Array.from({length:samples},(_,i)=>({
      close:points[Math.round(i*(points.length-1)/(samples-1))][1],
    }));
    return {stamp,close,previous:trend.previous,code:trend.code,spark};
  } catch {
    return null;
  }
}

async function attachBoardReference(data) {
  if (data.is_board && data.data_source?.includes("估算") && data.bars?.length) {
    data.indexReference = await boardIndexReference(data.canonical_key, data.bars.at(-1).date);
  }
}

// An explicit selection and the visible watch row share one request. A
// preview can populate the cache, but must never change the focused symbol.
const boardRequests = new Map();
function requestBoardHistory(key, { preview = false } = {}) {
  if (boardRequests.has(key)) return boardRequests.get(key);
  const requestedAt = Date.now();
  const seq = state.loadSeq;
  const pending = (async () => {
    const res = await fetch(`/api/market/history?symbol=${encodeURIComponent(key)}&days=180`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "板块日线读取失败");
    if (!data.is_board || data.canonical_key !== key || data.fallback_bar ||
        !Array.isArray(data.bars) || data.bars.length < 2 ||
        !data.bars.every(b=>[b.open,b.close,b.high,b.low].every(v=>Number.isFinite(v) && v>0))) {
      throw new Error("板块日线不完整");
    }
    await attachBoardReference(data);
    cacheSymbolBars(key, data, requestedAt);
    window.nebulaUI?.updateQuote(key);
    const latest = state.historyCache.get(key)?.data || data;
    if (preview && seq === state.loadSeq && state.canonicalKey === key && !state.symbolLoading && !state.boardLoadError) {
      applyLoadedSymbolData(latest, { silentLive: true });
    }
    return latest;
  })().finally(()=>boardRequests.delete(key));
  boardRequests.set(key,pending);
  return pending;
}

async function loadSymbol(symbol, opts = {}) {
  const sym = symbol.trim();
  if (!sym) return;
  state.boardLoadError = null;
  const force = Boolean(opts && opts.force);
  const seq = ++state.loadSeq;
  const requestedAt = Date.now();
  state.forecast = null;
  state.chatHistory = [];
  $("pred-table-wrap").classList.add("hidden");
  $("btn-lock-kronos").classList.add("hidden");
  $("chat-messages").innerHTML =
    `<div class="muted" style="font-size: 12px;">研判完成后，可点击上方快捷问题或直接在下方追问任意专业术语、次日涨跌概率或具体价位。</div>`;
  $("kronos-kpis").dataset.forecast = "off";
  $("kpi-up-prob").textContent = "--";
  if ($("kpi-up-prob-cal")) $("kpi-up-prob-cal").textContent = "";
  $("kpi-exp-ret").textContent = "--";
  if ($("kpi-exp-ret-cal")) $("kpi-exp-ret-cal").textContent = "";
  $("kpi-band").textContent = "--";

  const cacheKey = sym.toUpperCase();
  const cached = !force ? state.historyCache.get(cacheKey) : null;
  const ttl = historyCacheTtlMs();
  const isFresh = Boolean(cached && Date.now() - cached.ts < ttl);
  let usedCache = false;

  if (cached && cached.data) {
    // True 0ms instant SWR render from memory cache
    usedCache = true;
    state.loadingKey = "";
    applyLoadedSymbolData(cached.data, { fromCache: true });
    if (isFresh) return;
  } else {
    state.symbolLoading = true;
    state.loadingKey = sym;
    window.nebulaUI?.refresh();
    $("active-meta").textContent = force ? "正在强制拉取最新日线..." : "正在加载前复权历史日线...";
    renderWatchlist();
    updateWatchButton();
  }

  try {
    const shared = !force && cacheKey.startsWith("TDX:");
    let data;
    if (shared) {
      data = await requestBoardHistory(cacheKey);
    } else {
      const qs = force ? "&force=true" : "";
      const res = await fetch(`/api/market/history?symbol=${encodeURIComponent(sym)}&days=180${qs}`);
      data = await res.json();
      if (!res.ok) throw new Error(data.detail || "加载失败");
      if (data.is_board) await attachBoardReference(data);
    }
    if (seq !== state.loadSeq) return;
    if (usedCache && (data.fallback_bar || data.bars?.at(-1)?.date < cached.data.bars?.at(-1)?.date)) return;
    if (!shared) cacheSymbolBars(cacheKey, data, requestedAt);
    state.loadingKey = "";
    applyLoadedSymbolData(data, { fromCache: false, silentLive: usedCache });
  } catch (err) {
    if (seq === state.loadSeq && !cached) {
      if (cacheKey.startsWith("TDX:")) state.boardLoadError = {key:cacheKey, message:err.message};
      state.symbolLoading = false;
      state.loadingKey = "";
      renderWatchlist();
      updateWatchButton();
      $("active-meta").textContent = `加载失败: ${err.message}`;
      if ($("tab-nebula")?.classList.contains("active")) {
        window.nebulaUI?.refresh();
      }
    }
  }
}

async function runKronosForecast() {
  if (state.symbolLoading || state.boardLoadError) return;
  const key = state.canonicalKey, seq = state.loadSeq;
  const btn = $("btn-kronos");
  if (btn.disabled) return;
  if (key?.startsWith("TDX:")) {
    $("btn-lock-kronos").classList.add("hidden");
    $("pred-table-wrap").classList.add("hidden");
    state.forecast = null;
    $("kronos-kpis").dataset.forecast = "off";
    $("kpi-up-prob").textContent = $("kpi-exp-ret").textContent = $("kpi-band").textContent = "--";
    renderChart();
  }
  const predLen = Number($("pred-len").value);
  const sampleCount = Number($("sample-count").value);
  btn.disabled = true;
  btn.textContent = `${state.healthData?.cuda_available ? "GPU" : "CPU"} 推理中…`;
  $("active-meta").textContent = `正在使用 Kronos-base 对 ${state.canonicalKey} 做 ${sampleCount} 条蒙特卡洛采样...`;

  try {
    const res = await fetch("/api/kronos/forecast", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        symbol: state.canonicalKey,
        pred_len: predLen,
        lookback: 120,
        sample_count: sampleCount,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Kronos 预测失败");

    if (seq !== state.loadSeq || key !== state.canonicalKey) return;
    if (key?.startsWith("TDX:")) {
      if (!data.is_board || data.canonical_key !== key || !data.board_ticket) throw Error("板块预测标识异常");
      data.boardHistory = state.histBars.filter(b => b.date <= data.last_date);
      const base = data.boardHistory.at(-1);
      if (base?.date !== data.last_date || base.close !== data.last_close ||
          JSON.stringify(state.boardBasis) !== JSON.stringify(data.board_basis)) {
        throw Error("板块基准已更新，请刷新行情后重新预测");
      }
      $("board-notice").textContent = `${data.data_source} · 以 ${data.last_date} 收盘为基准 · 仅供研究，30 分钟内可独立入库`;
    }
    state.forecast = data;
    updateCloseKpi();
    $("kronos-kpis").dataset.forecast = "on";
    const upEl = $("kpi-up-prob");
    const upPct = (data.up_probability * 100).toFixed(1);
    upEl.textContent = `${upPct}%`;
    upEl.className = `kpi-val ${data.up_probability >= 0.5 ? "up" : "down"}`;

    const retEl = $("kpi-exp-ret");
    retEl.textContent = fmtPct(data.expected_return_pct);
    retEl.className = `kpi-val ${data.expected_return_pct >= 0 ? "up" : "down"}`;

    const cal = data.calibration;
    if ($("kpi-up-prob-cal")) {
      $("kpi-up-prob-cal").textContent =
        cal && cal.active
          ? `校准上涨概率 ${(Number(cal.calibrated_up_probability || 0) * 100).toFixed(1)}% (${cal.samples}笔)`
          : "";
    }
    if ($("kpi-exp-ret-cal")) {
      $("kpi-exp-ret-cal").textContent =
        cal && cal.active
          ? `残差校准后 ${fmtPct(cal.calibrated_expected_return_pct)} (MAE -${cal.mae_reduction_pct ?? 0}%)`
          : "";
    }

    $("kpi-band").textContent = `${fmtPct(data.p10_return_pct)} ~ ${fmtPct(data.p90_return_pct)}`;
    $("active-meta").textContent = `${data.model} @ ${data.gpu_name} · ${data.sample_count} 路径采样完成`;

    const tbody = $("pred-table-body");
    const scale = getActiveScale();
    const decimals = getDisplayDecimals();
    tbody.innerHTML = data.predicted_bars
      .map(
        (b) => `<tr>
          <td>${b.date}</td>
          <td>${fmtScaled(b.open, scale, decimals)}</td>
          <td>${fmtScaled(b.high, scale, decimals)}</td>
          <td>${fmtScaled(b.low, scale, decimals)}</td>
          <td><b>${fmtScaled(b.close, scale, decimals)}</b></td>
          <td>${fmtScaled(b.p10_close, scale, decimals)}</td>
          <td>${fmtScaled(b.p90_close, scale, decimals)}</td>
        </tr>`,
      )
      .join("");
    const lockBtn = $("btn-lock-kronos");
    lockBtn.classList.remove("hidden");
    lockBtn.disabled = false;
    lockBtn.textContent = data.is_board ? "锁定到板块复盘库" : "锁定到复盘库";
    $("pred-table-wrap").classList.remove("hidden");
    renderChart();
    window.nebulaUI?.refresh();
  } catch (err) {
    if (seq !== state.loadSeq || key !== state.canonicalKey) return;
    $("active-meta").textContent = `Kronos 预测失败: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Kronos GPU 预测";
  }
}

async function postPredictionWithOverwritePrompt(body) {
  let res = await fetch("/api/predictions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  let payload = await res.json().catch(() => ({}));
  if (res.status === 409) {
    const confirmOverwrite = await showConfirmModal(
      `${payload.detail || "同标的同周期已有待结算预测"}\n\n是否用本次新预测覆盖更新原待结算记录？（选「保留原预测」则不修改）`,
      {
        title: "发现同周期预测冲突",
        type: "warn",
        okText: "覆盖更新原预测",
        cancelText: "保留原预测",
      },
    );
    if (!confirmOverwrite) {
      return { cancelled: true, payload };
    }
    res = await fetch("/api/predictions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, overwrite: true }),
    });
    payload = await res.json().catch(() => ({}));
  }
  if (!res.ok) throw new Error(payload.detail || `HTTP ${res.status}`);
  return { cancelled: false, payload };
}

async function lockCurrentKronosForecast() {
  const f = state.forecast;
  if (!f || !f.predicted_bars?.length) return;
  const lockBtn = $("btn-lock-kronos");
  lockBtn.disabled = true;
  lockBtn.textContent = "正在锁定...";

  try {
    if (f.is_board) {
      const res = await fetch("/api/boards/predictions", {
        method: "POST", headers: {"Content-Type":"application/json"},
        body: JSON.stringify({ticket:f.board_ticket}),
      });
      const saved = await res.json();
      if (!res.ok) throw Error(saved.detail || "板块入库失败");
      if (state.forecast === f) {
        lockBtn.textContent = saved.reused ? `已保留原板块预测 #${saved.id}` : `✓ 板块已入库 #${saved.id}`;
      }
      await loadBoardReviews();
      return;
    }
    let direction = "neutral";
    if (f.up_probability >= 0.55 && f.expected_return_pct >= 0) direction = "bullish";
    else if (f.up_probability <= 0.45 && f.expected_return_pct <= 0) direction = "bearish";

    const confidence =
      f.up_probability >= 0.7 || f.up_probability <= 0.3
        ? "high"
        : f.up_probability >= 0.58 || f.up_probability <= 0.42
          ? "medium"
          : "low";

    const decimals = f.is_etf ? 3 : 2;
    const minP10 = Math.min(...f.predicted_bars.map((b) => b.p10_close));
    const maxP90 = Math.max(...f.predicted_bars.map((b) => b.p90_close));

    const { cancelled, payload } = await postPredictionWithOverwritePrompt({
      symbol: f.canonical_key,
      direction,
      horizon_days: f.pred_len,
      base_date: f.last_date, base_close: f.last_close, name: f.name,
      confidence,
      support_price: Number(minP10.toFixed(decimals)),
      resistance_price: Number(maxP90.toFixed(decimals)),
      rationale: `Kronos-base GPU 预测 (${f.sample_count}条采样): 上涨概率 ${(f.up_probability * 100).toFixed(1)}%, 中位预期 ${fmtPct(f.expected_return_pct)}, P10~P90 ${fmtPct(f.p10_return_pct)}~${fmtPct(f.p90_return_pct)}。`,
      expected_return_pct: f.expected_return_pct,
      up_probability: f.up_probability,
      source_engine: "Kronos-GPU",
      global_context: {schema:"kronos-lock-v1", model:f.model, samples:f.sample_count,
        p10:f.p10_return_pct, p90:f.p90_return_pct, calibration:f.calibration},
    });
    if (cancelled) {
      lockBtn.disabled = false;
      lockBtn.textContent = "锁定到复盘库";
      return;
    }

    lockBtn.textContent = payload.overwritten ? `✓ 已覆盖 #${payload.id}` : `✓ 已入库 #${payload.id}`;
    await loadReviewDashboard();
  } catch (err) {
    if (state.forecast !== f) return;
    lockBtn.disabled = false;
    lockBtn.textContent = f.is_board ? "锁定到板块复盘库" : "锁定到复盘库";
    await showNoticeModal(err.message, { title: "锁定未通过", type: "warn" });
  }
}

async function saveTaReport(snap, manual = false) {
  if (!snap?.forecast || !snap.reportText) {
    if (manual) await showNoticeModal("请先使用「全面预测 · 1/3/5 日入库」生成完整研判。", {type:"warn"});
    return;
  }
  if (snap.saving) return;
  snap.saving = true;
  const label = snap.name || snap.canonicalKey;
  const status = $("agent-lock-status");
  const update = text => {
    if (state.taSnapshot === snap && status) status.textContent = label + " · " + text;
  };
  const send = overwrite => fetch("/api/agent/lock", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({symbol:snap.canonicalKey, name:snap.name || snap.canonicalKey,
      ...snap.forecast, report_text:snap.reportText, overwrite}),
  });
  update("正在锁定 1/3/5 日预测…");
  try {
    let res = await send(false);
    if (res.status === 409) {
      update("已有同周期 AI 预测，保留原记录。可在研判图手动确认覆盖。");
      if (!manual || !await showConfirmModal(
        `是否用本次 ${label} 研判同时更新 1、3、5 日预测？已有待结算记录会被覆盖。`,
        {title:"确认更新 AI 预测", type:"warn", okText:"更新三个周期", cancelText:"保留原预测"})) return;
      res = await send(true);
    }
    const data = await res.json();
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请检查原报告及基准行情");
    if (data.records?.map(r=>r.horizon_days).join(",") !== "1,3,5") throw new Error("未收到完整入库回执");
    update((data.reused ? "已在库" : "已锁定") + "　" + data.records.map(r=>
      `${r.horizon_days} 日 ${fmtPct(r.expected_return_pct)} → ${r.target_date} #${r.id}`).join("　"));
    loadReviewDashboard();
  } catch (err) {
    update("入库未确认 · " + err.message);
  } finally {
    snap.saving = false;
  }
}

function lockTaChartPrediction() {
  return saveTaReport(state.taSnapshot, true);
}

async function batchForecastWatchlist() {
  const count = (state.watchlist || []).length;
  if (!count) {
    await showNoticeModal("当前自选列表为空，请先添加自选股票/ETF。", { title: "提示", type: "warn" });
    return;
  }
  const overwrite = Boolean($("opt-batch-overwrite")?.checked);
  const modeHint = overwrite
    ? "已勾选「覆盖今日旧Kronos」：将强制拉取当前最新价格重新计算，并覆盖更新今日已入库的同周期 Kronos 记录（不影响 AI 研判记录）。"
    : "未勾选覆盖：已有同标的同周期 Kronos 记录将自动跳过不重复（如需用尾盘价重算覆盖，请先勾选旁边的「覆盖今日旧Kronos」）。";
  const ok = await showConfirmModal(
    `将为全部 ${count} 支自选标的依次执行 Kronos GPU 多周期预测（1 天 / 2 天 / 3 天 / 5 天），并自动锁定入复盘库。\n\n${modeHint}\n\n预计耗时约 15~35 秒，是否立即启动？`,
    {
      title: overwrite ? "⚡ 全自选 1/2/3/5 天重新预测并覆盖入库" : "⚡ 一键全自选 1/2/3/5 天批量预测入库",
      type: "info",
      okText: overwrite ? "强制刷新并覆盖入库" : "立即批量预测入库",
      cancelText: "取消",
    },
  );
  if (!ok) return;

  const btn = $("btn-batch-kronos-watch");
  const statusEl = $("active-meta");
  if (btn) {
    btn.disabled = true;
    btn.textContent = overwrite ? `⏳ 覆盖重算 ${count} 标...` : `⏳ 正在预测 ${count} 标(1/2/3/5天)...`;
  }
  if (statusEl) {
    statusEl.textContent = overwrite
      ? `正在拉取全部 ${count} 支自选最新行情并覆盖重算 Kronos GPU (1/2/3/5天)...`
      : `正在对全部 ${count} 支自选批量执行 Kronos GPU (1/2/3/5天) 并自动锁定入库...`;
  }

  try {
    const res = await fetch("/api/kronos/batch-watchlist", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ horizons: [1, 2, 3, 5], auto_lock: true, overwrite, sample_count: 12 }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "批量预测入库失败");
    await loadReviewDashboard();
    const summaryMsg =
      `共扫描 ${data.total_symbols} 支自选（耗时 ${data.elapsed_s} 秒）：\n` +
      `• 新锁定入库：${data.locked_count} 条（1/2/3/5 天周期）\n` +
      `• 覆盖更新：${data.overwritten_count} 条\n` +
      `• 已有同周期跳过：${data.skipped_duplicate_count} 条` +
      (data.error_count ? `\n• 失败标的：${data.error_count} 只` : "");
    if (statusEl) {
      statusEl.textContent = `全自选批量预测完成：新入库 ${data.locked_count} 条，覆盖更新 ${data.overwritten_count} 条，跳过重复 ${data.skipped_duplicate_count} 条（${data.elapsed_s}s）`;
    }
    await showNoticeModal(summaryMsg, { title: "全自选 1/2/3/5 天入库完成", type: "ok" });
  } catch (err) {
    if (statusEl) statusEl.textContent = `批量预测失败: ${err.message}`;
    await showNoticeModal(err.message, { title: "批量预测异常", type: "err" });
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "全自选1/2/3/5天入库";
    }
  }
}

function ensureTaChart() {
  if (!state.taChart) {
    state.taChart = window.echarts.init($("ta-chart"));
  }
  return state.taChart;
}

function getHelperLlmModel() {
  const v = $("agent-model")?.value || "";
  return v === "deepseek/deepseek-v4-pro" ? "deepseek-v4-pro" : "deepseek-flash";
}

function renderTaChart(extracted, snapshot = state.taSnapshot) {
  const wrap = $("ta-chart-wrap");
  const snap = snapshot || {};
  const histFull = (snap.histBars && snap.histBars.length ? snap.histBars : state.histBars) || [];
  const pred = extracted?.predicted_bars || [];
  if (!histFull.length || !pred.length) return;

  wrap.classList.remove("hidden");
  const recentHist = histFull.slice(-30);
  const snapKey = snap.canonicalKey || state.canonicalKey || "";
  const snapName = snap.name || state.name || snapKey;
  const snapCode = snapKey.split(":").pop() || "";
  const rawDecimals = /^(50|51|52|56|58|15|16|18)/.test(snapCode) ? 3 : 2;
  const snapDisplayIdx = snap.displayIndex !== undefined ? snap.displayIndex : state.displayIndex;
  const snapShowIdx = snap.showIndexScale !== undefined ? snap.showIndexScale : state.showIndexScale;
  const scale =
    snapDisplayIdx && snapShowIdx && snapDisplayIdx.scale_ratio > 0
      ? Number(snapDisplayIdx.scale_ratio)
      : 1.0;
  const decimals = snapDisplayIdx && snapShowIdx ? 2 : rawDecimals;
  const sVal = (v) => Number((Number(v) * scale).toFixed(decimals));
  const titleEl = $("ta-chart-title");
  if (titleEl && snapKey) {
    titleEl.textContent = `TradingAgents AI 研判推演与关键位图 · ${snapName} (${snapKey})`;
  }
  const chart = ensureTaChart();
  requestAnimationFrame(() => chart.resize());
  setTimeout(() => chart.resize(), 80);

  const allDates = [...recentHist.map((b) => b.date), ...pred.map((b) => b.date)];
  const allCandles = [
    ...recentHist.map((b) => [sVal(b.open), sVal(b.close), sVal(b.low), sVal(b.high)]),
    ...pred.map((b) => ({
      value: [sVal(b.open), sVal(b.close), sVal(b.low), sVal(b.high)],
      itemStyle: {
        color: "rgba(167, 139, 250, 0.88)",
        color0: "rgba(56, 189, 248, 0.85)",
        borderColor: "#c084fc",
        borderColor0: "#38bdf8",
        borderWidth: 1.5,
        borderType: "dashed",
      },
    })),
  ];

  const lastHist = recentHist[recentHist.length - 1];
  const prevHist = recentHist.length >= 2 ? recentHist[recentHist.length - 2] : lastHist;
  const todayChgPct = prevHist.close ? ((lastHist.close / prevHist.close - 1) * 100) : 0;
  const lastPred = pred[pred.length - 1];
  const cumPct = lastHist.close ? ((lastPred.close / lastHist.close - 1) * 100) : 0;

  const anchorPad = [...recentHist.slice(0, -1).map(() => null), sVal(lastHist.close)];
  const pathLine = [...anchorPad, ...pred.map((b) => sVal(b.close))];

  const levelLines = [{ xAxis: lastHist.date, lineStyle: { color: "#a78bfa", type: "dashed", width: 1.5 }, label: { formatter: "AI 推演起点", color: "#c4b5fd", fontSize: 11 } }];
  if (extracted.resistance_price) {
    const resDisp = sVal(extracted.resistance_price);
    levelLines.push({ yAxis: resDisp, lineStyle: { color: "#f23645", type: "dashed", width: 1.2 }, label: { formatter: `压力 ${resDisp}`, color: "#fca5a5", fontSize: 11 } });
  }
  if (extracted.support_price) {
    const supDisp = sVal(extracted.support_price);
    levelLines.push({ yAxis: supDisp, lineStyle: { color: "#089981", type: "dashed", width: 1.2 }, label: { formatter: `支撑 ${supDisp}`, color: "#6ee7b7", fontSize: 11 } });
  }
  if (extracted.stop_loss_price) {
    const stopDisp = sVal(extracted.stop_loss_price);
    levelLines.push({ yAxis: stopDisp, lineStyle: { color: "#f59e0b", type: "dotted", width: 1.3 }, label: { formatter: `止损 ${stopDisp}`, color: "#fde68a", fontSize: 11 } });
  }

  chart.setOption(
    {
      backgroundColor: "transparent",
      animation: false,
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross" },
        backgroundColor: "#172030",
        borderColor: "#2b3b55",
        textStyle: { color: "#e6edf7", fontSize: 12 },
        formatter: (params) => buildKlineTooltip(params, recentHist, pred, decimals, "AI 研判推演", scale, rawDecimals),
      },
      legend: {
        top: 2,
        textStyle: { color: "#8b9bb4", fontSize: 11 },
        data: ["历史+AI推演K线", "AI 研判中轴线"],
      },
      grid: { left: 56, right: 64, top: 34, bottom: 26 },
      xAxis: {
        type: "category",
        data: allDates,
        boundaryGap: true,
        axisLine: { lineStyle: { color: "#2b3b55" } },
        axisLabel: { color: "#8b9bb4", fontSize: 11 },
      },
      yAxis: {
        scale: true,
        splitLine: { lineStyle: { color: "rgba(255,255,255,0.06)" } },
        axisLabel: { color: "#8b9bb4", fontSize: 11 },
      },
      series: [
        {
          name: "历史+AI推演K线",
          type: "candlestick",
          data: allCandles,
          itemStyle: {
            color: "#f23645",
            color0: "#089981",
            borderColor: "#f23645",
            borderColor0: "#089981",
          },
          markPoint: {
            symbol: "roundRect",
            symbolSize: [74, 22],
            symbolOffset: [0, -18],
            label: { color: "#ffffff", fontSize: 11, fontWeight: 700 },
            data: [
              {
                coord: [lastHist.date, sVal(lastHist.high)],
                value: `今 ${todayChgPct >= 0 ? "+" : ""}${todayChgPct.toFixed(2)}%`,
                itemStyle: { color: todayChgPct >= 0 ? "#f23645" : "#089981" },
              },
              {
                coord: [lastPred.date, sVal(lastPred.high)],
                value: `AI ${cumPct >= 0 ? "+" : ""}${cumPct.toFixed(2)}%`,
                itemStyle: { color: "#7c3aed" },
              },
            ],
          },
          markLine: { symbol: "none", silent: true, data: levelLines },
          markArea: {
            silent: true,
            itemStyle: { color: "rgba(246, 203, 133, 0.08)" },
            data: [[{ xAxis: pred[0].date }, { xAxis: pred[pred.length - 1].date }]],
          },
        },
        {
          name: "AI 研判中轴线",
          type: "line",
          data: pathLine,
          showSymbol: true,
          symbolSize: 5,
          lineStyle: { width: 2.2, color: "#a78bfa" },
          itemStyle: { color: "#c4b5fd" },
        },
      ],
    },
    true,
  );

  const dirLabel = extracted.direction === "bullish" ? "偏多" : extracted.direction === "bearish" ? "偏空" : "震荡";
  $("ta-chart-meta").textContent =
    `${snapshot?.forecast ? "第 5 日方向" : "方向"}：${dirLabel} (${fmtPct(extracted.expected_return_pct)}) · 支撑 ${fmtScaled(extracted.support_price, scale, decimals)} · 压力 ${fmtScaled(extracted.resistance_price, scale, decimals)} · 止损 ${fmtScaled(extracted.stop_loss_price, scale, decimals)}`;

  const banner = $("ta-next-day-banner");
  if (extracted.next_day_bias) {
    banner.innerHTML = `<strong>次日研判倾向：</strong>${escapeHtml(extracted.next_day_bias)}`;
    banner.classList.remove("hidden");
  }
}

function renderPlainSummary(extracted) {
  const box = $("agent-plain-box");
  const pts = extracted?.plain_summary || [];
  if (!pts.length && !extracted?.next_day_bias) return;
  const items = pts.map((p) => `<li>${escapeHtml(p)}</li>`).join("");
  box.innerHTML =
    `<strong>一分钟看懂 AI 研判（大白话提炼）：</strong>` +
    (extracted.next_day_bias ? `<div style="margin-top:4px;"><b>明日焦点：</b>${escapeHtml(extracted.next_day_bias)}</div>` : "") +
    (items ? `<ul>${items}</ul>` : "");
  box.classList.remove("hidden");
}

async function extractTaVisualization(reportText, snapshot = null) {
  const snap = snapshot || {
    canonicalKey: state.canonicalKey,
    name: state.name,
    histBars: [...(state.histBars || [])],
    displayIndex: state.displayIndex ? { ...state.displayIndex } : null,
    showIndexScale: state.showIndexScale,
    reportText,
    extracted: null,
  };
  const histBars = snap.histBars || [];
  const lastHist = histBars[histBars.length - 1];
  if (!reportText || !lastHist) return;

  snap.reportText = reportText;
  $("ta-chart-wrap").classList.remove("hidden");
  if ($("ta-chart-title") && snap.canonicalKey) {
    $("ta-chart-title").textContent = `TradingAgents AI 研判推演与关键位图 · ${snap.name || snap.canonicalKey} (${snap.canonicalKey})`;
  }
  const chartDays = snap.predLen || Number($("pred-len")?.value || 5);
  $("ta-chart-meta").textContent = `正在提炼 TradingAgents 研判关键位与 ${chartDays} 日推演路径...`;

  try {
    const res = await fetch("/api/agent/extract", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        symbol: snap.canonicalKey,
        name: snap.name,
        last_date: lastHist.date,
        last_close: lastHist.close,
        report_text: reportText,
        pred_len: chartDays,
        llm_model: getHelperLlmModel(),
      }),
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch {
      // non-JSON response
    }
    if (!res.ok) throw new Error(data.detail || rawText.slice(0, 200) || `HTTP ${res.status}`);
    snap.extracted = data;
    state.taExtract = data;
    state.taSnapshot = snap;
    if (snap.canonicalKey) {
      state.taCache.set(snap.canonicalKey, snap);
    }
    renderTaChart(data, snap);
    renderPlainSummary(data);
  } catch (err) {
    $("ta-chart-meta").textContent = `AI 图表提炼失败: ${err.message}`;
  }
}

function showTaChart() {
  const wrap = $("ta-chart-wrap");
  if (!wrap) return;
  wrap.classList.remove("hidden");

  const snap = state.taSnapshot || state.taCache.get(state.canonicalKey) || null;
  if (snap?.extracted) {
    state.taSnapshot = snap;
    state.taExtract = snap.extracted;
    renderTaChart(snap.extracted, snap);
  } else if (snap?.reportText) {
    extractTaVisualization(snap.reportText, snap);
  } else if (state.lastAgentReport) {
    extractTaVisualization(state.lastAgentReport);
  } else {
    if ($("ta-chart-title")) {
      $("ta-chart-title").textContent = "TradingAgents AI 研判推演与关键位图";
    }
    $("ta-chart-meta").textContent = "请先点击右侧「▶ 开始 AI 研判」生成研判报告，完成后点击「📊 显示 AI 研判K线图」即可随时在左下方显示。";
  }

  wrap.scrollIntoView({ behavior: "smooth", block: "nearest" });
  requestAnimationFrame(() => state.taChart?.resize());
}

async function sendAgentChat(customQuestion) {
  const inputEl = $("chat-input");
  const question = (customQuestion || inputEl.value || "").trim();
  if (!question) return;
  if (!customQuestion) inputEl.value = "";

  const box = $("chat-messages");
  if (!state.chatHistory.length) box.innerHTML = "";

  box.insertAdjacentHTML("beforeend", `<div class="chat-bubble user">${escapeHtml(question)}</div>`);
  const loadingId = `chat-wait-${Date.now()}`;
  box.insertAdjacentHTML(
    "beforeend",
    `<div id="${loadingId}" class="chat-bubble assistant muted">正在结合研判报告与 K 线数据解答...</div>`,
  );
  box.scrollTop = box.scrollHeight;

  const btnSend = $("btn-chat-send");
  btnSend.disabled = true;

  const lastHist = (state.histBars || [])[(state.histBars || []).length - 1];
  const f = state.forecast;
  const kronosSummary = f
    ? `${f.pred_len}日上涨概率 ${(f.up_probability * 100).toFixed(1)}%, 中位预期 ${fmtPct(f.expected_return_pct)}, P10~P90 ${fmtPct(f.p10_return_pct)}~${fmtPct(f.p90_return_pct)}`
    : "";

  try {
    const res = await fetch("/api/agent/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        symbol: state.canonicalKey,
        name: state.name,
        last_date: lastHist?.date || "",
        last_close: lastHist?.close ?? null,
        report_text: state.lastAgentReport || "",
        kronos_summary: kronosSummary,
        history: state.chatHistory,
        question,
        llm_model: getHelperLlmModel(),
      }),
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch {
      // non-JSON response
    }
    if (!res.ok) throw new Error(data.detail || rawText.slice(0, 200) || `HTTP ${res.status}`);
    const waitEl = $(loadingId);
    if (waitEl) {
      waitEl.classList.remove("muted");
      waitEl.innerHTML = `<div class="markdown-body">${renderMarkdown(data.reply)}</div>`;
    }
    state.chatHistory.push({ role: "user", content: question }, { role: "assistant", content: data.reply });
  } catch (err) {
    const waitEl = $(loadingId);
    if (waitEl) {
      waitEl.classList.remove("muted");
      waitEl.innerHTML = `<span class="up">提问失败: ${escapeHtml(err.message)}</span>`;
    }
  } finally {
    btnSend.disabled = false;
    box.scrollTop = box.scrollHeight;
  }
}

function clearAgentChat() {
  state.chatHistory = [];
  $("chat-messages").innerHTML =
    `<div class="muted" style="font-size: 12px;">对话已清空，可继续点击上方快捷问题或输入新问题。</div>`;
}

/* ---------- Search Autocomplete ---------- */

let searchTimer = null;
let searchSeq = 0;
let searchAbort = null;

function extractCodeFromInput(text) {
  const m = (text || "").trim().match(/^(?:[a-z]{2,6}:)?(\d{6})(?:\.(?:sh|ss|sz|bj))?(?:\s+.*)?$/i);
  if (!m) return null;
  if (/^88[01]/.test(m[1])) return m[1];
  return text.trim().split(/\s+/)[0].toUpperCase();
}

function isSymbolCodeLike(text) {
  return extractCodeFromInput(text) !== null;
}

function renderSearchDropdown(dropdown, items, queryText) {
  const cleanQ = (queryText || "").trim();
  const rowsHtml = (items || [])
    .map(
      (m) => m.type === "board" ? `<button type="button" class="search-item board-match" data-board="${escapeHtml(m.code)}">
        <span><b>${escapeHtml(m.name)}</b> · ${escapeHtml(m.code)}</span>
        <small>通达信 · ${escapeHtml(m.kind)}板块</small>
      </button>` : `<div class="search-item" data-code="${escapeHtml(m.canonical_key)}">
        <span><b>${escapeHtml(m.name)}</b> <span class="muted">${escapeHtml(m.canonical_key)}</span>${m.reason ? `<div class="muted" style="font-size:10px;">${escapeHtml(m.reason)}</div>` : ""}</span>
        <span class="muted">${escapeHtml((m.type || "").toUpperCase())}${m.source ? ` · ${escapeHtml(m.source)}` : ""}</span>
      </div>`,
    )
    .join("");
  const hasBoard = Boolean(items?.some((m) => m.type === "board"));
  const hasAsset = Boolean(items?.some((m) => m.type !== "board"));
  const aiFooter =
    cleanQ.length >= 2 && (!hasBoard || hasAsset)
      ? `<div class="search-item search-ai-trigger" data-ai-q="${escapeHtml(cleanQ)}" style="background:rgba(216,179,106,0.1);border-top:1px solid rgba(216,179,106,0.3);">
          <span style="color:var(--gold-bright);"><b>让 DeepSeek AI 深度联想「${escapeHtml(cleanQ)}」同类股票 / ETF</b></span>
          <span class="muted">AI搜同类</span>
        </div>`
      : "";
  dropdown.innerHTML = rowsHtml + aiFooter;
  if (rowsHtml || aiFooter) dropdown.classList.remove("hidden");
  else dropdown.classList.add("hidden");
}

function showBoard(code) {
  $("symbol-search").blur();
  searchSeq++;
  clearTimeout(searchTimer);
  searchAbort?.abort();
  $("search-dropdown").classList.add("hidden");
  window.boardView.open(code);
}

async function resolveAndLoadSearchInput(rawText) {
  const seq = ++searchSeq;
  const q = rawText.trim();
  if (!q) return;
  if (q === "板块") return showBoard();
  const directCode = extractCodeFromInput(q);
  if (/^88[01]/.test(directCode || "")) return showBoard(directCode);
  if (directCode) {
    await loadSymbol(directCode);
    return;
  }
  const metaEl = $("active-meta");

  try {
    const res = await fetch(`/api/market/search?q=${encodeURIComponent(q)}&limit=8&ai=true`);
    const data = await res.json();
    if (seq !== searchSeq) return;
    const items = data.matches || [];
    if (!items.length) {
      if (metaEl) metaEl.textContent = `未找到与「${q}」匹配的股票、ETF 或板块，请换个关键词试试`;
      return;
    }
    const top = items[0];
    const hasAsset = items.some((m) => m.type !== "board");
    const explicitBoardQuery = q.endsWith("板块") || q.endsWith("概念") || q.toUpperCase().startsWith("TDX:");
    if (top.type === "board") {
      if (!hasAsset || explicitBoardQuery) return showBoard(top.code);
      renderSearchDropdown($("search-dropdown"), items, q);
      if (metaEl) metaEl.textContent = `找到「${q}」相关的板块、ETF 与个股共 ${items.length} 项，请在搜索下拉框中选择`;
      return;
    }
    $("symbol-search").value = `${top.canonical_key} ${top.name}`;
    if (items.length > 1) {
      renderSearchDropdown($("search-dropdown"), items, q);
    }
    await loadSymbol(top.canonical_key);
  } catch (err) {
    if (metaEl) metaEl.textContent = `汉字检索失败: ${err.message}`;
  }
}

function initSearch() {
  const input = $("symbol-search");
  const dropdown = $("search-dropdown");

  async function executeSearch(q, seq) {
    const ctrl = new AbortController();
    searchAbort = ctrl;
    try {
      const res = await fetch(`/api/market/search?q=${encodeURIComponent(q)}&limit=10`, {
        signal: ctrl.signal,
      });
      if (!res.ok) return;
      const data = await res.json();
      if (seq !== searchSeq) return;
      if (input.value.trim() !== q) return;
      renderSearchDropdown(dropdown, data.matches || [], q);
    } catch (err) {
      if (err?.name === "AbortError") return;
      if (seq !== searchSeq) return;
      renderSearchDropdown(dropdown, [], q);
    }
  }

  function runSearchSuggest(rawText, { immediate = false } = {}) {
    clearTimeout(searchTimer);
    searchAbort?.abort();
    const seq = ++searchSeq;
    const q = (rawText || "").trim();
    if (!q) {
      dropdown.classList.add("hidden");
      return;
    }
    if (immediate) {
      executeSearch(q, seq);
      return;
    }
    searchTimer = setTimeout(() => {
      executeSearch(q, seq);
    }, 180);
  }

  $("btn-boards").addEventListener("click", () => showBoard());
  input.addEventListener("input", () => {
    runSearchSuggest(input.value, { immediate: false });
  });

  const handleFocusOpen = () => {
    const q = input.value.trim();
    if (q && dropdown.classList.contains("hidden")) {
      runSearchSuggest(q, { immediate: true });
    }
  };
  input.addEventListener("focus", handleFocusOpen);
  input.addEventListener("click", handleFocusOpen);

  dropdown.addEventListener("click", async (e) => {
    const aiTrigger = e.target.closest(".search-ai-trigger");
    if (aiTrigger) {
      e.stopPropagation();
      clearTimeout(searchTimer);
      searchAbort?.abort();
      const seq = ++searchSeq;
      const qText = aiTrigger.dataset.aiQ || input.value.trim();
      aiTrigger.innerHTML = `<span style="color:var(--gold-bright);">⏳ DeepSeek 正在解析「${escapeHtml(qText)}」关联 A 股与 ETF 代码...</span>`;
      try {
        const res = await fetch(`/api/market/search?q=${encodeURIComponent(qText)}&limit=10&ai=true`);
        const data = await res.json();
        if (seq !== searchSeq) return;
        renderSearchDropdown(dropdown, data.matches || [], qText);
      } catch {
        aiTrigger.innerHTML = `<span style="color:#f87171;">⚠️ AI 联想超时，请再试一次</span>`;
      }
      return;
    }
    const item = e.target.closest(".search-item");
    if (!item) return;
    e.stopPropagation();
    clearTimeout(searchTimer);
    searchAbort?.abort();
    searchSeq++;
    if (item.dataset.board) return showBoard(item.dataset.board);
    const code = item.dataset.code;
    input.value = code;
    dropdown.classList.add("hidden");
    await loadSymbol(code);
  });

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".search-wrap")) dropdown.classList.add("hidden");
  });

  $("btn-load-symbol").addEventListener("click", () => {
    clearTimeout(searchTimer);
    searchAbort?.abort();
    searchSeq++;
    dropdown.classList.add("hidden");
    const raw = input.value.trim();
    const direct = extractCodeFromInput(raw);
    if (direct && !/^88[01]/.test(direct)) loadSymbol(direct, { force: true });
    else resolveAndLoadSearchInput(raw);
  });

  input.addEventListener("keydown", (e) => {
    if (e.isComposing) return;
    if (e.key === "Enter") {
      clearTimeout(searchTimer);
      searchAbort?.abort();
      searchSeq++;
      dropdown.classList.add("hidden");
      resolveAndLoadSearchInput(input.value);
    }
  });
}

/* ---------- TradingAgents SSE ---------- */

function buildTemplate(tpl) {
  const label = `${state.name}(${state.canonicalKey})`;
  if (tpl === "comprehensive") {
    return `请查询最新行情、技术指标、新闻及外围市场，结合可用的 Kronos 预测与复盘记录，全面分析 ${label}，分别给出第 1、3、5 个交易日相对基准价的累计预期涨跌幅、理由和风险。由工作台核验后统一入库。`;
  }
  if (tpl === "risk") {
    return `请按 value-moat-filter 与 trend-risk-discipline，调用 profile、news、price_history 和 technicals 检查 ${label} 的基本面排雷与最新趋势，给出支撑位、阻力位、硬止损与盈亏比。`;
  }
  return `请调用 global_markets、news(symbol='${state.canonicalKey}') 与 7x24 市场快讯，分析隔夜外围市场与最新公告消息面对 ${label} 短期情绪和板块轮动的影响。`;
}

async function runTradingAgent() {
  const prompt = $("agent-prompt").value.trim();
  if (!prompt) return;
  const mode = document.querySelector('input[name="agent-mode"]:checked')?.value || "quick";
  const modelSel = $("agent-model");
  const model = modelSel?.value || undefined;
  const modelLabel = modelSel?.selectedOptions?.[0]?.textContent || model || "AI 引擎";

  state.agentAbort?.abort();
  const controller = new AbortController();
  state.agentAbort = controller;
  const base = state.histBars?.at(-1);
  const autoLock = state.activeTpl === "comprehensive" && prompt === buildTemplate("comprehensive");
  $("agent-lock-status").textContent = autoLock ? "等待 1/3/5 日研判结果" : "自定义分析 · 不自动入库";
  if (autoLock && (!base?.date || !(Number(base.close)>0) || !state.canonicalKey)) {
    $("agent-lock-status").textContent = "缺少基准行情，请刷新后再研判";
    state.agentAbort = null;
    return;
  }
  const runSnap = {
    forecast: autoLock ? {base_date:base.date, base_close:Number(base.close)} : undefined,
    predLen: autoLock ? 5 : Number($("pred-len")?.value || 5),
    canonicalKey: state.canonicalKey,
    name: state.name,
    histBars: [...(state.histBars || [])],
    displayIndex: state.displayIndex ? { ...state.displayIndex } : null,
    showIndexScale: state.showIndexScale,
    reportText: "",
    extracted: null,
  };

  const btnRun = $("btn-run-agent");
  const btnStop = $("btn-stop-agent");
  const statusEl = $("agent-status");
  const feedEl = $("tool-feed");
  const outEl = $("agent-output");
  const srcEl = $("agent-sources");

  btnRun.disabled = true;
  btnStop.classList.remove("hidden");
  let phaseText = `正在连接 ${modelLabel} 并初始化`;
  const startedAt = Date.now();
  const updateStatusTimer = () => {
    const elapsed = ((Date.now() - startedAt) / 1000).toFixed(0);
    statusEl.textContent = `${phaseText} (${elapsed}s)`;
  };
  updateStatusTimer();
  const timerId = setInterval(updateStatusTimer, 1000);

  feedEl.innerHTML = "";
  outEl.innerHTML = `<p class="muted">AI 正在研判，请稍候…</p>`;
  srcEl.classList.add("hidden");
  srcEl.innerHTML = "";
  state.toolBadges.clear();

  let rawText = "";
  let receivedTerminal = false;

  const appendErrorBox = (msg) => {
    const html = `<div class="agent-error-box"><strong>⚠️ AI 研判中断：</strong>${escapeHtml(msg)}<div class="muted" style="margin-top:4px;">提示：若出现 connect timeout / network error，多为上游模型接口临时波动，请直接再次点击「开始 AI 研判」重试。</div></div>`;
    if (!rawText) {
      outEl.innerHTML = html;
    } else {
      outEl.insertAdjacentHTML("beforeend", html);
    }
    outEl.scrollTop = outEl.scrollHeight;
  };

  const handleEvent = (ev) => {
    if (receivedTerminal || controller.signal.aborted) return;
    if (ev.type === "thinking") {
      if (!state.toolBadges.size && !rawText) {
        phaseText = "AI 正在思考推理";
      }
    } else if (ev.type === "notice") {
      const badge = document.createElement("span");
      badge.className = "tool-badge warn";
      badge.textContent = `! ${ev.text}`;
      feedEl.appendChild(badge);
      phaseText = ev.text.slice(0, 42);
    } else if (ev.type === "tool_start") {
      const badge = document.createElement("span");
      badge.className = "tool-badge";
      badge.textContent = `⏳ ${ev.name}: ${ev.label}`;
      feedEl.appendChild(badge);
      state.toolBadges.set(ev.call, { badge, name: ev.name });
      phaseText = `正在执行 ${ev.name}`;
    } else if (ev.type === "tool_done") {
      const entry = state.toolBadges.get(ev.call);
      if (entry) {
        entry.badge.classList.add("done");
        entry.badge.textContent = `✓ ${entry.name}${ev.summary ? ` · ${ev.summary.slice(0, 36)}` : ""}`;
      }
    } else if (ev.type === "tool_error") {
      const entry = state.toolBadges.get(ev.call);
      if (entry) {
        entry.badge.classList.add("err");
        entry.badge.textContent = `✗ ${entry.name}: ${ev.message}`;
      }
    } else if (ev.type === "text_delta") {
      rawText += ev.text;
      phaseText = "正在生成研判报告";
      outEl.innerHTML = renderMarkdown(rawText);
      outEl.scrollTop = outEl.scrollHeight;
    } else if (ev.type === "done") {
      receivedTerminal = true;
      const sources = ev.sources || [];
      const bodyText = ev.answer || rawText;
      const readable = autoLock ? bodyText.replace(/^\s*QH135\s*\{.*\}\s*$/gm,"").trim() : bodyText;
      const finalMd = bodyText
        ? numberCitations(readable || bodyText, sources)
        : "本次请求在超时或步数限制内未生成完整正文（上方已显示已完成工具），建议重试或切换「深度多Agent」。";
      outEl.innerHTML = renderMarkdown(finalMd);
      if (sources.length) {
        srcEl.innerHTML =
          "<strong>数据溯源：</strong><br>" +
          sources
            .map(
              (s) =>
                `[${s.n}] ${escapeHtml(s.tool)} ${escapeHtml(s.label)} (${escapeHtml(s.source)}${s.asOf ? `, as of ${escapeHtml(s.asOf)}` : ""})`,
            )
            .join("<br>");
        srcEl.classList.remove("hidden");
      }
      const sec = ((ev.durationMs || Date.now() - startedAt) / 1000).toFixed(1);
      statusEl.textContent = `完成 (${sec}s)`;
      state.lastAgentReport = bodyText || "";
      if (bodyText) {
        runSnap.reportText = bodyText;
        state.taSnapshot = runSnap;
        state.taCache.set(runSnap.canonicalKey, runSnap);
      }
      if (autoLock && bodyText) saveTaReport(runSnap);
      else if (autoLock) $("agent-lock-status").textContent = "报告为空，未入库";
      if (bodyText) {
        extractTaVisualization(bodyText, runSnap);
      }
    } else if (ev.type === "error") {
      receivedTerminal = true;
      statusEl.textContent = `出错: ${ev.message}`;
      appendErrorBox(ev.message || "未知错误");
    }
  };

  try {
    const res = await fetch("/api/agent/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: runSnap.canonicalKey, prompt, mode, model, forecast:runSnap.forecast }),
      signal: controller.signal,
    });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);

    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    const processChunks = (chunks) => {
      for (const chunk of chunks) {
        const line = chunk.split("\n").find((l) => l.startsWith("data: "));
        if (!line) continue;
        try {
          handleEvent(JSON.parse(line.slice(6)));
        } catch {
          // ignore malformed partial frames
        }
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split("\n\n");
      buffer = chunks.pop() || "";
      processChunks(chunks);
    }

    buffer += decoder.decode();
    if (buffer.trim()) {
      processChunks(buffer.split("\n\n"));
    }

    if (!receivedTerminal) {
      statusEl.textContent = "连接提前结束（未收到完成信号）";
      appendErrorBox("流式输出意外中断，未收到完成信号。请重试或检查后台日志。");
    }
  } catch (err) {
    if (err.name === "AbortError") {
      statusEl.textContent = "已手动停止";
      if (!rawText) {
        outEl.innerHTML = `<p class="muted">已手动停止本次 AI 研判。</p>`;
      }
    } else {
      statusEl.textContent = `连接失败: ${err.message}`;
      appendErrorBox(err.message);
    }
  } finally {
    clearInterval(timerId);
    if (autoLock && !runSnap.reportText) $("agent-lock-status").textContent = "未收到完整研判，未入库";
    btnRun.disabled = false;
    btnStop.classList.add("hidden");
    state.agentAbort = null;
  }
}

/* ---------- Review Dashboard ---------- */

function engineBadgeHtml(sourceEngine, engineFamily) {
  const fam = engineFamily || (/trading/i.test(sourceEngine || "") ? "trading_agents" : /kronos/i.test(sourceEngine || "") ? "kronos" : "manual");
  const titleAttr = escapeHtml(sourceEngine || fam);
  if (fam === "p16" || sourceEngine === "P16-DeepSeek") {
    return `<span title="${titleAttr}" style="color:#ffcd91">综合研判</span>`;
  }
  if (fam === "trading_agents") {
    return `<span title="${titleAttr}" style="display:inline-block;padding:1px 6px;border-radius:999px;font-size:11px;background:rgba(216,179,106,0.18);color:#f2d594;border:1px solid rgba(216,179,106,0.45);">AI研判</span>`;
  }
  if (fam === "kronos") {
    return `<span title="${titleAttr}" style="display:inline-block;padding:1px 6px;border-radius:999px;font-size:11px;background:rgba(250, 207, 135,0.16);color:#ffe4a1;border:1px solid rgba(250, 207, 135,0.38);">Kronos</span>`;
  }
  return `<span title="${titleAttr}" style="display:inline-block;padding:1px 6px;border-radius:999px;font-size:11px;background:rgba(184, 177, 162,0.16);color:#cbd5e1;border:1px solid rgba(184, 177, 162,0.35);">手动</span>`;
}

function ensureReviewChart(key, elId) {
  const el = $(elId);
  if (!el || !window.echarts) return null;
  if (!state[key]) {
    state[key] = window.echarts.init(el);
  }
  return state[key];
}

function openReviewDrilldown(title, records) {
  const box = $("review-drilldown-box");
  const titleEl = $("review-drilldown-title");
  const bodyEl = $("review-drilldown-body");
  if (!box || !titleEl || !bodyEl) return;

  const list = Array.isArray(records) ? records : [];
  const settled = list.filter((r) => r.status === "settled");
  const hits = settled.filter((r) => Number(r.hit) === 1).length;
  const misses = settled.length - hits;
  const pend = list.length - settled.length;
  const wr = settled.length ? `${((hits / settled.length) * 100).toFixed(2)}%` : "--";

  titleEl.textContent = `${title} · 共 ${list.length} 条（已结 ${settled.length} · 命中 ${hits} · 失误 ${misses} · 胜率 ${wr} · 待结 ${pend}）`;
  if (!list.length) {
    bodyEl.innerHTML = `<div class="muted">当前分组下暂无预测明细（可尝试切换顶部「台账显示条数」为 500 条）。</div>`;
  } else {
    bodyEl.innerHTML = `<div class="table-scroll" style="max-height:220px;">
      <table class="data-table">
        <thead><tr><th>ID</th><th>标的</th><th>基准 → 目标日</th><th>方向</th><th>来源</th><th>预期</th><th>实际结果</th><th>状态</th></tr></thead>
        <tbody>${list
          .slice(0, 60)
          .map((r) => {
            const dirLabel = r.direction === "bullish" ? "看涨" : r.direction === "bearish" ? "看空" : "震荡";
            const st = r.status === "pending" ? "待结算" : r.hit === 1 ? `<span class="up">命中 ✓</span>` : `<span class="down">失误 ✗</span>`;
            const act = r.actual_return_pct === null || r.actual_return_pct === undefined ? "--" : `<span class="${r.actual_return_pct >= 0 ? "up" : "down"}">${fmtPct(r.actual_return_pct)}</span>`;
            return `<tr>
              <td>#${r.id}</td>
              <td><b>${escapeHtml(r.name || r.symbol)}</b> <span class="muted">${escapeHtml(r.symbol)}</span></td>
              <td>${r.base_date} → ${r.target_date}</td>
              <td>${dirLabel}</td>
              <td>${engineBadgeHtml(r.source_engine, r.engine_family)}</td>
              <td>${r.expected_return_pct !== null && r.expected_return_pct !== undefined ? fmtPct(r.expected_return_pct) : "--"}</td>
              <td>${act}</td>
              <td>${st}</td>
            </tr>`;
          })
          .join("")}</tbody>
      </table>
    </div>`;
  }
  box.classList.remove("hidden");
}

function emptyChart(chart, message) {
  chart.setOption({
    animation: false,
    title: {
      text: message, top: "middle", left: "center",
      textStyle: {color:"#8ba3c6", fontSize:12, fontWeight:400}
    },
    series: []
  }, true);
}

function renderReviewAnalytics(data) {
  const analytics = data?.analytics || {};
  const trend = analytics.daily_trend || [];
  const breakdown = analytics.status_breakdown || { hits: 0, misses: 0, pending: 0 };
  const hStats = analytics.horizon_stats || [];
  const eng = data?.engine_stats || {};

  // 1. Daily + cumulative win rate trend chart
  const trendCh = ensureReviewChart("reviewTrendChart", "review-trend-chart");
  if (trendCh) {
    if (trend.length) {
      trendCh.setOption(
        {
          backgroundColor: "transparent",
          animation: false,
          tooltip: {
            trigger: "axis",
            backgroundColor: "rgba(15, 14, 13,0.95)",
            borderColor: "rgba(216,179,106,0.45)",
            textStyle: { color: "#edf0f5", fontSize: 11 },
          },
          legend: {
            top: 0,
            textStyle: { color: "#9aa4b4", fontSize: 10 },
            data: ["当日正确率(%)", "累计总胜率(%)", "当日结算条数"],
          },
          grid: { left: 42, right: 38, top: 30, bottom: 24 },
          xAxis: {
            type: "category",
            data: trend.map((d) => d.date.slice(5)),
            axisLabel: { color: "#8a92a0", fontSize: 10 },
          },
          yAxis: [
            {
              type: "value",
              min: 0,
              max: 100,
              axisLabel: { color: "#8a92a0", fontSize: 10, formatter: "{value}%" },
              splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
            },
            {
              type: "value",
              minInterval: 1,
              axisLabel: { color: "#64748b", fontSize: 10 },
              splitLine: { show: false },
            },
          ],
          series: [
            {
              name: "当日结算条数",
              type: "bar",
              yAxisIndex: 1,
              barMaxWidth: 18,
              data: trend.map((d) => d.settled),
              itemStyle: { color: "rgba(250, 207, 135, 0.28)", borderRadius: [3, 3, 0, 0] },
            },
            {
              name: "当日正确率(%)",
              type: "line",
              smooth: true,
              symbol: "circle",
              symbolSize: 6,
              data: trend.map((d) => d.win_rate_pct),
              lineStyle: { width: 2, color: "#38bdf8" },
              itemStyle: { color: "#38bdf8" },
            },
            {
              name: "累计总胜率(%)",
              type: "line",
              smooth: true,
              symbol: "circle",
              symbolSize: 6,
              data: trend.map((d) => d.cumulative_win_rate_pct),
              lineStyle: { width: 2.5, color: "#f5c542" },
              itemStyle: { color: "#f5c542" },
            },
          ],
        },
        true,
      );
      trendCh.off("click");
      trendCh.on("click", (params) => {
        const entry = trend[params.dataIndex];
        if (!entry) return;
        const rows = (data.records || []).filter((r) => String(r.target_date || "").slice(0, 10) === entry.date);
        openReviewDrilldown(`目标日 ${entry.date} 预测明细（当日胜率 ${entry.win_rate_pct}% · ${entry.hits}/${entry.settled}）`, rows);
      });
    } else {
      emptyChart(trendCh, "首批预测结算后显示胜率走势");
    }
  }

  // 2. Pie / Donut breakdown chart
  const pieCh = ensureReviewChart("reviewPieChart", "review-pie-chart");
  if (pieCh) {
    const pieData = [
      { name: "命中", value: breakdown.hits || 0, itemStyle: { color: "#34d399" } },
      { name: "失误", value: breakdown.misses || 0, itemStyle: { color: "#f87171" } },
      { name: "待结算", value: breakdown.pending || 0, itemStyle: { color: "#649fff" } },
    ].filter((x) => x.value > 0);
    if (pieData.length) {
      pieCh.setOption(
        {
          backgroundColor: "transparent",
          animation: false,
          tooltip: {
            trigger: "item",
            formatter: "{b}: {c} 条 ({d}%)",
            backgroundColor: "rgba(15, 14, 13,0.95)",
            borderColor: "rgba(216,179,106,0.45)",
            textStyle: { color: "#edf0f5", fontSize: 11 },
          },
          legend: {
            bottom: 0, itemWidth: 10, itemHeight: 10, icon: "circle",
            textStyle: { color: "#b4c7e1", fontSize: 11 },
            formatter: name => name + "  " + pieData.find(d => d.name === name).value
          },
          series: [
            {
              type: "pie",
              radius: ["52%", "68%"],
              center: ["50%", "43%"],
              label: { show: false },
              emphasis: { label: { show: true, position: "center", color: "#dceaff", formatter: "{b}\n{d}%" } },
              data: pieData,
            },
          ],
        },
        true,
      );
      pieCh.off("click");
      pieCh.on("click", (params) => {
        const allRecs = data.records || [];
        if (params.name === "命中") {
          openReviewDrilldown("已命中预测明细", allRecs.filter((r) => r.status === "settled" && Number(r.hit) === 1));
        } else if (params.name === "失误") {
          openReviewDrilldown("已失误预测明细", allRecs.filter((r) => r.status === "settled" && Number(r.hit) === 0));
        } else {
          openReviewDrilldown("待到期结算预测明细", allRecs.filter((r) => r.status === "pending"));
        }
      });
    } else {
      emptyChart(pieCh, "暂无已锁定的预测");
    }
  }

  // 3. Engine + Horizon bar comparison
  const barCh = ensureReviewChart("reviewBarChart", "review-bar-chart");
  if (barCh) {
    const items = [];
    for (const [fam, lbl, col] of [
      ["trading_agents", "AI研判", "#f5c542"],
      ["p16", "综合研判", "#ffcd91"],
      ["kronos", "Kronos", "#38bdf8"],
      ["manual", "手动", "#94a3b8"],
    ]) {
      const b = eng[fam];
      if (b && b.settled > 0) {
        items.push({ label: lbl, wr: b.win_rate_pct || 0, settled: b.settled, hits: b.hits, color: col, kind: "engine", key: fam });
      }
    }
    for (const hs of hStats) {
      if (hs.settled > 0) {
        items.push({ label: hs.label, wr: hs.win_rate_pct || 0, settled: hs.settled, hits: hs.hits, color: "#34d399", kind: "horizon", key: hs.horizon_days });
      }
    }
    if (items.length) {
      barCh.setOption(
        {
          backgroundColor: "transparent",
          animation: false,
          tooltip: {
            trigger: "axis",
            backgroundColor: "rgba(15, 14, 13,0.95)",
            borderColor: "rgba(216,179,106,0.45)",
            textStyle: { color: "#edf0f5", fontSize: 11 },
            formatter: (ps) => {
              const it = items[ps[0]?.dataIndex ?? 0];
              return it ? `${it.label}<br/>胜率：<b>${it.wr}%</b> (${it.hits}/${it.settled})` : "";
            },
          },
          grid: { left: 42, right: 16, top: 22, bottom: 34 },
          xAxis: { type: "category", data: items.map((i) => i.label), axisLabel: { color: "#9aa4b4", fontSize: 10, interval: 0 } },
          yAxis: {
            type: "value",
            min: 0,
            max: 100,
            axisLabel: { color: "#8a92a0", fontSize: 10, formatter: "{value}%" },
            splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
          },
          series: [
            {
              type: "bar",
              barMaxWidth: 26,
              data: items.map((i) => ({ value: i.wr, itemStyle: { color: i.color, borderRadius: [4, 4, 0, 0] } })),
              label: { show: true, position: "top", color: "#e6edf7", fontSize: 10, formatter: "{c}%" },
            },
          ],
        },
        true,
      );
      barCh.off("click");
      barCh.on("click", (params) => {
        const it = items[params.dataIndex];
        if (!it) return;
        const recs = data.records || [];
        const matched = it.kind === "engine"
          ? recs.filter((r) => (r.engine_family || "") === it.key)
          : recs.filter((r) => (it.key === "other" ? ![1, 2, 3, 5].includes(Number(r.horizon_days || 0)) : Number(r.horizon_days || 0) === it.key));
        openReviewDrilldown(`${it.label} 正确率明细 (${it.wr}% · ${it.hits}/${it.settled})`, matched);
      });
    } else {
      emptyChart(barCh, "暂无已结算的预测可供对比");
    }
  }
}

function qualityHtml(groups) {
  const percent = n => n == null ? "—" : Number(n).toFixed(1) + "%";
  const number = (n,k) => n == null ? "—" : Number(n).toFixed(k);
  const row = (label,v) => `<tr><td>${label}</td><td>${Number(v.samples)} / ${Number(v.days)}</td>
    <td>${percent(v.direction_pct)} · ${Number(v.hits)}/${Number(v.calls)}</td><td>${percent(v.coverage_pct)}</td>
    <td>${number(v.mae,3)} (${Number(v.mae_n)})</td><td>${number(v.brier,4)} (${Number(v.brier_n)})</td></tr>`;
  return `<div class="budget-head"><strong>预测质量 · 收盘后锁定</strong><span>按来源、周期与预测日核对</span></div>
    ${groups.length ? groups.map(g => `<div class="quality-line"><b>${escapeHtml(g.engine)} · ${Number(g.horizon)} 日</b>
      <span>${g.raw.days < 20 ? "预测日不足 20 天 · 仅供观察" : "已结算"} · 排除 ${Number(g.excluded)} 条</span>
      <span>P10–P90 区间覆盖 ${percent(g.interval_pct)}（${Number(g.interval_n)} 条）</span></div>
      <div class="lab-grid"><table><thead><tr><th>口径</th><th>条数 / 预测日</th><th>方向命中</th><th>方向覆盖</th><th>MAE 百分点 (条)</th><th>Brier (条)</th></tr></thead>
      <tbody>${row("原始", g.raw)}${g.adjusted.samples ? row("配对原始",g.paired_raw)+row("配对校准",g.adjusted) : ""}</tbody></table></div>`).join("") : "暂无已结算预测"}
    <div class="muted">仅计基准日 15:10 后锁定并按目标日结算的记录。方向命中只看明确看涨或看跌的预测，方向覆盖是这类预测占比。MAE 衡量涨跌幅误差，Brier 衡量上涨概率误差，两者越低越好。配对行仅比较锁定时已保存校准结果的同一批记录。</div>`;
}

function validationHtml(data) {
  const w = data.backtest?.validation_windows;
  if (!w) return "";
  const bands = [["train","训练"],["oos","样本外"],["holdout","最终留出"]].map(([key,label])=>{
    const b = w[key];
    return `<div>${label} · ${Number(b.ic_days)} 个有效 IC<b>${escapeHtml(b.start || "—")} 至 ${escapeHtml(b.last_exit || "—")}</b>最后信号 ${escapeHtml(b.last_signal || "—")}</div>`;
  }).join("");
  const states = {weak:"持续偏弱",stable:"近期稳定",mixed:"分化",insufficient:"样本不足"};
  const rows = (data.active_factors || []).map(f => {
    const e = f.evidence || {};
    const block = i => e.means ? Number(e.means[i]).toFixed(4)+" · "+Number(e.wins[i])+"/20" : "—";
    return `<tr><td>${escapeHtml(f.title || f.name)}</td><td>${escapeHtml(f.gate_grade || "—")}</td>
      <td>${block(0)}</td><td>${block(1)}</td><td>${escapeHtml(states[e.status] || "待核验")}</td><td>${Number(f.weight_pct)}%</td></tr>`;
  }).join("");
  const problems = [...(data.backtest.validation_gate?.reasons || []), ...(data.rejected_factors || []).map(f=>f.name+" · "+f.reason)];
  return `<section class="validation-evidence"><div class="budget-stats">${bands}</div>
    <div>分界前剔除 ${Number(w.gap)} 个跨期信号 · 排列检验 ${Number(w.permutation_days)} 日 · 样本外与留出期分别起算，曲线在分界处接续展示。</div>
    ${problems.length ? `<div class="budget-warnings">${problems.map(escapeHtml).join("<br>")}</div>` : ""}
    <details><summary>因子有效性 · 最近两段各 20 个已到期截面</summary>
    <div class="lab-grid"><table><thead><tr><th>因子</th><th>评级</th><th>前段 IC · 正值数</th><th>后段 IC · 正值数</th><th>近期表现</th><th>${data.model_type === "lgbm" ? "重要性" : "权重"}</th></tr></thead>
      <tbody>${rows}</tbody></table></div>近期表现取自处理后的因子，单因子评级使用完整历史验证。近期稳定不代表通过组合验证。</details></section>`;
}

let boardReviewSeq = 0;
async function loadBoardReviews() {
  const panel = $("board-reviews");
  if (!panel) return;
  const seq = ++boardReviewSeq;
  try {
    const res = await fetch("/api/boards/predictions");
    if (!res.ok) throw Error();
    const {items} = await res.json();
    if (seq !== boardReviewSeq) return;
    const rows = items.map(r => {
      const source = r.basis.kind === "equal"
        ? `<details><summary>${escapeHtml(r.source)}</summary>${escapeHtml(r.basis.members.join(" · "))}</details>`
        : escapeHtml(r.source);
      const actual = r.actual == null ? escapeHtml(r.reason || "待到期") : fmtPct(r.actual);
      return `<tr>
        <td>#${Number(r.id)} · ${escapeHtml(r.name)}<br>${escapeHtml(r.symbol)}</td>
        <td>${escapeHtml(r.created.slice(0,19).replace("T"," "))}</td>
        <td>${escapeHtml(r.base_date)} · ${Number(r.base_close).toFixed(2)}</td>
        <td>${escapeHtml(r.target_date)} · ${Number(r.horizon)} 日</td>
        <td>${source}</td><td>${(100*r.probability).toFixed(1)}%</td>
        <td>${fmtPct(r.expected)}</td><td>${actual}</td></tr>`;
    }).join("");
    panel.innerHTML = rows || '<tr><td colspan="8">在工作台选中板块，运行 Kronos 后点击「锁定到板块复盘库」。</td></tr>';
  } catch {
    if (seq === boardReviewSeq) panel.innerHTML = '<tr><td colspan="8">板块复盘暂不可用，请刷新看板重试。</td></tr>';
  }
}

async function loadReviewDashboard() {
  void loadBoardReviews();
  try {
    const engine = $("review-engine-filter")?.value || "all";
    const status = $("review-status-filter")?.value || "all";
    const limit = Number($("review-limit-select")?.value || 100);
    const res = await fetch(`/api/predictions/review?limit=${limit}&status=${encodeURIComponent(status)}&engine=${encodeURIComponent(engine)}`);
    const data = await res.json();
    state.reviewData = data;
    if (!deferPanel("review", renderReviewPanel, data)) renderReviewPanel(data);
  } catch {
    // ignore transient load failure
  }
}

function renderReviewPanel(data) {
    $("review-quality").innerHTML = qualityHtml(data.analytics?.quality || []);

    const pStats = data.analytics?.period_stats || {};
    const dStat = pStats.latest_day || {};
    const wStat = pStats.week || {};
    const aStat = pStats.all || {};

    if ($("rev-kpi-today")) {
      $("rev-kpi-today").textContent = dStat.win_rate_pct === null || dStat.win_rate_pct === undefined ? "--" : `${dStat.win_rate_pct}%`;
      $("rev-kpi-today").className = `kpi-val ${(dStat.win_rate_pct ?? 50) >= 50 ? "up" : "down"}`;
    }
    if ($("rev-kpi-today-sub")) {
      $("rev-kpi-today-sub").textContent = dStat.settled ? `${dStat.date_label} · ${dStat.hits}/${dStat.settled}` : "暂无已结算";
    }
    if ($("rev-kpi-week")) {
      $("rev-kpi-week").textContent = wStat.win_rate_pct === null || wStat.win_rate_pct === undefined ? "--" : `${wStat.win_rate_pct}%`;
      $("rev-kpi-week").className = `kpi-val ${(wStat.win_rate_pct ?? 50) >= 50 ? "up" : "down"}`;
    }
    if ($("rev-kpi-week-sub")) {
      $("rev-kpi-week-sub").textContent = wStat.settled ? `${wStat.date_label} · ${wStat.hits}/${wStat.settled}` : "暂无已结算";
    }

    $("rev-settled").textContent = data.settled_count ?? 0;
    $("rev-winrate").textContent = data.win_rate_pct == null ? "--" : `${data.win_rate_pct}%`;
    if ($("rev-winrate-sub")) {
      $("rev-winrate-sub").textContent = aStat.settled ? `命中 ${aStat.hits} / ${aStat.settled}` : "暂无已结算";
    }
    const avgEl = $("rev-avgret");
    avgEl.textContent = fmtPct(data.avg_directional_return_pct);
    avgEl.className = `kpi-val ${(data.avg_directional_return_pct || 0) >= 0 ? "up" : "down"}`;
    $("rev-pending").textContent = data.pending_count ?? 0;

    const eBar = $("review-engine-bar");
    if (eBar && data.engine_stats) {
      const ta = data.engine_stats.trading_agents || {};
      const kr = data.engine_stats.kronos || {};
      const mn = data.engine_stats.manual || {};
      const fmtWr = (st) => (st.win_rate_pct === null || st.win_rate_pct === undefined ? "暂无已结算" : `<b>${st.win_rate_pct}%</b> (${st.hits}/${st.settled})`);
      let diffTxt = "";
      if (ta.win_rate_pct !== null && ta.win_rate_pct !== undefined && kr.win_rate_pct !== null && kr.win_rate_pct !== undefined) {
        const diff = (ta.win_rate_pct - kr.win_rate_pct).toFixed(2);
        const cls = Number(diff) >= 0 ? "up" : "down";
        diffTxt = ` · AI 相对超额：<b class="${cls}">${Number(diff) >= 0 ? "+" : ""}${diff}%</b>`;
      }
      const fullStats = data.engine_stats.p16 || {};
      const fullTxt = fullStats.total ? ` · 综合研判 ${fmtWr(fullStats)} · 待结 ${fullStats.pending || 0}` : "";
      const mnTxt = mn.total ? ` &nbsp;|&nbsp; 手动：${fmtWr(mn)} · 待结 ${mn.pending || 0}` : "";
      eBar.innerHTML =
        `<b>分引擎胜率对比（跨引擎已支持同标的同日共存入库）：</b>` +
        `<span style="color:#f2d594;">AI研判</span> 胜率 ${fmtWr(ta)} · 待结 ${ta.pending || 0}` +
        ` &nbsp;|&nbsp; <span style="color:#93c5fd;">Kronos</span> 胜率 ${fmtWr(kr)} · 待结 ${kr.pending || 0}` +
        diffTxt +
        mnTxt + fullTxt;
    }

    const mBox = $("mistakes-list");
    const mistakes = data.mistakes || [];
    const mTitle = $("mistakes-title");
    if (mTitle) {
      const mTot = data.mistakes_total ?? mistakes.length;
      mTitle.textContent = `错题本（共 ${mTot} 条，展示最新 ${mistakes.length} 条）`;
    }
    mBox.innerHTML = mistakes.length
      ? mistakes
          .map(
            (m) => `<div class="mistake-item">
              <div><b>#${m.id} ${escapeHtml(m.name || m.symbol)}</b> ${engineBadgeHtml(m.source_engine, m.engine_family)} (${m.base_date} → ${m.target_date}) · 预测 <b>${escapeHtml(m.direction)}</b> / 实际 <span class="${(m.actual_return_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(m.actual_return_pct)}</span></div>
              <div class="muted" style="margin-top:4px">${escapeHtml(m.error_note || "")}</div>
              <div style="margin-top:4px;font-size:12px">${escapeHtml(m.rationale)}</div>
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无已结算失误案例。</div>`;

    const tbody = $("review-table-body");
    const rows = data.records || [];
    syncCompactRows("review", rows.length, $("review-more").getAttribute("aria-expanded") === "true");
    tbody.innerHTML = rows.length
      ? rows
          .map((r) => {
            const dirLabel = r.direction === "bullish" ? "看涨" : r.direction === "bearish" ? "看空" : "震荡";
            const statusText =
              r.status === "pending"
                ? "待结算"
                : r.hit === 1
                  ? `<span class="up">命中 ✓</span>`
                  : `<span class="down">失误 ✗</span>`;
            const baseDec = /^(50|51|52|56|58|15|16|18)/.test(String(r.symbol).split(":").pop() || "") ? 3 : 2;
            const basePxText = r.base_close !== null && r.base_close !== undefined ? Number(r.base_close).toFixed(baseDec) : "--";
            const actualText =
              r.actual_return_pct === null
                ? "--"
                : `<span class="${r.actual_return_pct >= 0 ? "up" : "down"}">${fmtPct(r.actual_return_pct)} (${r.actual_close})</span>`;
            return `<tr>
              <td>#${r.id}</td>
              <td><b>${escapeHtml(r.name || "")}</b><br><span class="muted">${escapeHtml(r.symbol)}</span></td>
              <td>${r.base_date}<br><span class="muted">${basePxText}</span>${settlementBasisHtml(r)}</td>
              <td>${r.target_date}<br><span class="muted">${r.horizon_days || "--"}天周期</span></td>
              <td>${dirLabel}</td>
              <td>${engineBadgeHtml(r.source_engine, r.engine_family)}</td>
              <td>${r.expected_return_pct !== null ? fmtPct(r.expected_return_pct) : "--"}${r.up_probability !== null ? `<br><span class="muted">胜率 ${(r.up_probability * 100).toFixed(0)}%</span>` : ""}</td>
              <td>${actualText}</td>
              <td>${statusText}</td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="9" class="muted">暂无预测记录，可在工作台点击「全面预测 · 1/3/5 日入库」。</td></tr>`;
    renderReviewAnalytics(data);
    window.nebulaUI?.refresh();
    maybeRenderDashboard();
}

async function settlePredictions() {
  const btn = $("btn-settle");
  btn.disabled = true;
  btn.textContent = "⏳ 结算中...";
  try {
    const horizonRaw = $("settle-horizon-filter")?.value || "";
    const payload = horizonRaw ? { horizon_days: Number(horizonRaw) } : {};
    const res = await fetch("/api/predictions/settle", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    await loadReviewDashboard();
    const scopeLabel = data.horizon_filter ? `${data.horizon_filter}天周期` : "全部周期";
    let msg = `结算完成 (${scopeLabel})：新结算 ${data.settled_count} 条`;
    if (data.settled_count === 0 && (data.settled_today_count || 0) > 0) {
      msg = `今日已结算过 ${data.settled_today_count} 条预测（本次无新增到期），失误案例已写入左侧「错题本」。`;
      if (data.pending_count > 0 && data.next_due_date) {
        msg += `\n其余 ${data.pending_count} 条待结算预测尚未到达目标日，最早到期日为 ${data.next_due_date}（需在到期日 15:10 收盘后按真实收盘价核算）。`;
      }
    } else if (data.settled_count === 0 && data.pending_count > 0 && data.next_due_date) {
      msg += `。\n当前 ${data.pending_count} 条待结算预测尚未到达目标日，最早到期日为 ${data.next_due_date}（需在到期日 15:10 收盘后按真实收盘价核算）。`;
    } else if (data.skipped_count > 0) {
      msg += `，未到收盘或待补数据跳过 ${data.skipped_count} 条。`;
    }
    if (data.boards) msg += "\n" + (data.boards.error ||
      `板块独立结算 ${data.boards.settled} 条，待核验 ${data.boards.waiting} 条。`);
    await showNoticeModal(msg, {
      title: "复盘结算结果",
      type: data.settled_count > 0 ? "ok" : "info",
    });
  } catch (err) {
    await showNoticeModal(`结算失败: ${err.message}`, { title: "结算失败", type: "err" });
  } finally {
    btn.disabled = false;
    btn.textContent = "立即结算到期预测";
  }
}

async function submitManualRecord() {
  const symbol = $("rec-symbol").value.trim() || state.canonicalKey;
  const direction = $("rec-direction").value;
  const horizon_days = Number($("rec-horizon").value || 5);
  const confidence = $("rec-confidence").value;
  const rationale = $("rec-rationale").value.trim();
  if (rationale.length < 4) {
    await showNoticeModal("请填写至少 4 个字的核心预测依据。", { title: "提示", type: "warn" });
    return;
  }
  const body = { symbol, direction, horizon_days, confidence, rationale, source_engine: "Manual" };
  const sup = $("rec-support").value;
  const resPrice = $("rec-resistance").value;
  const stop = $("rec-stoploss").value;
  if (sup) body.support_price = Number(sup);
  if (resPrice) body.resistance_price = Number(resPrice);
  if (stop) body.stop_loss_price = Number(stop);

  try {
    const { cancelled } = await postPredictionWithOverwritePrompt(body);
    if (cancelled) return;
    $("rec-rationale").value = "";
    $("manual-record-card").classList.add("hidden");
    await loadReviewDashboard();
  } catch (err) {
    await showNoticeModal(err.message, { title: "锁定失败", type: "warn" });
  }
}

/* ---------- Quant Lab & RD-Agent ---------- */

function ensureQuantChart() {
  if (!state.quantChart) {
    state.quantChart = window.echarts.init($("quant-equity-chart"));
  }
  return state.quantChart;
}

function renderQuantEquityChart(backtest) {
  if (deferPanel("quant",renderQuantEquityChart,backtest)) return;
  const chart = ensureQuantChart();
  const curve = {...(backtest?.curve || {})};
  const held = backtest?.holdout_curve;
  if (curve.dates?.length && held?.dates?.length) {
    curve.dates = curve.dates.concat(held.dates);
    for (const key of ["strategy_nav", "benchmark_nav"]) {
      const base = curve[key].at(-1);
      curve[key] = curve[key].concat(held[key].map(x=>Number((base*x).toFixed(4))));
    }
  }
  if (!curve.dates?.length) return emptyChart(chart, "暂无有效回测净值");
  const holdMarker = curve.holdout_date ? curve.dates.find((d) => d >= curve.holdout_date) || null : null;

  chart.setOption(
    {
      backgroundColor: "transparent",
      animation: false,
      tooltip: {
        trigger: "axis",
        backgroundColor: "#172030",
        borderColor: "#2b3b55",
        textStyle: { color: "#e6edf7", fontSize: 12 },
      },
      legend: {
        top: 2,
        textStyle: { color: "#8b9bb4", fontSize: 11 },
        data: ["多因子策略净值(样本外)", "资产池等权基准"],
      },
      grid: { left: 52, right: 20, top: 34, bottom: 28 },
      xAxis: {
        type: "category",
        data: curve.dates,
        axisLine: { lineStyle: { color: "#2b3b55" } },
        axisLabel: { color: "#8b9bb4", fontSize: 11 },
      },
      yAxis: {
        scale: true,
        splitLine: { lineStyle: { color: "rgba(255,255,255,0.06)" } },
        axisLabel: { color: "#8b9bb4", fontSize: 11 },
      },
      series: [
        {
          name: "多因子策略净值(样本外)",
          type: "line",
          data: curve.strategy_nav,
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 2.4, color: "#f59e0b" },
          areaStyle: { color: "rgba(245, 158, 11, 0.12)" },
          markLine: holdMarker
            ? {
                symbol: "none",
                label: { formatter: "Vault 3 Holdout 留出终审", color: "#f2d594", fontSize: 10 },
                lineStyle: { color: "rgba(242, 213, 148, 0.55)", type: "dashed", width: 1.2 },
                data: [{ xAxis: holdMarker }],
              }
            : undefined,
        },
        {
          name: "资产池等权基准",
          type: "line",
          data: curve.benchmark_nav,
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 1.6, type: "dashed", color: "#60a5fa" },
        },
      ],
    },
    true,
  );
}

async function syncQuantPool() {
  const btn = $("btn-quant-sync");
  const statusEl = $("quant-status");
  const pool_id = $("quant-pool").value;
  btn.disabled = true;
  btn.textContent = "⏳ 同步中...";
  statusEl.textContent = `正在并发强制刷新 ${pool_id} 最新日线数据...`;
  try {
    const res = await fetch("/api/quant/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pool_id, lookback_days: 480, force_refresh: true }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "同步失败");
    statusEl.textContent = `同步完成：${data.pool_label} 已加载 ${data.loaded}/${data.requested} 只（缓存 ${data.cached}, 新拉取 ${data.fetched}, 最新交易日 ${data.latest_date || "--"}）`;
    await loadStorageStats();
  } catch (err) {
    statusEl.textContent = `同步失败: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "同步行情池";
  }
}

const labNames = {seed:"种子 ICIR", icir:"活跃 ICIR", prism_moe:"PRISM", lgbm:"LightGBM"};
let labRequest = 0;
let labBusy = false;

function labNumber(value) {
  return (value > 0 ? "+" : "") + Number(value).toFixed(2);
}

function labDiagnostics(h) {
  if (!h.health) return "";
  const labels = {insufficient:"样本不足", normal:"未触发预警", watch:"观察", alert:"持续落后"};
  const spread = v => v.n
    ? `均差 ${labNumber(v.mean_pp)} 点 · 胜 ${Number(v.wins)}/${Number(v.n)} · 最低 ${labNumber(v.worst_pp)} 点`
    : "等待结算";
  const monitors = Object.entries(h.health).map(([key,v]) =>
    `<div>${escapeHtml(labNames[key] || key)}<b class="monitor-${v.status === "alert" ? "alert" : v.status === "watch" ? "watch" : "idle"}">${v.paused && h.protocol === "paired-v3" && h.horizon === 5 ? "持续落后 · 同版暂停买入" : escapeHtml(labels[v.status] || "未知")}</b>${spread(v)}</div>`).join("");
  const effects = [["factors","更换因子 · 固定旧权重算法"],["weighting","动态调权 · 固定活跃因子"]].map(([key,label]) => {
    const v = h.evaluation[key];
    return `<div>${label}<b>${Number(v.n)} 期${v.sufficient ? "" : " · 样本不足"}</b>${spread(v)}</div>`;
  }).join("");
  return `<section class="lab-monitor">
    <strong>策略失效预警</strong> · 最近同版本相对种子组的净收益差（百分点）
    <div class="budget-stats">${monitors}</div>
    <strong>进化效果</strong> · 仅统计新版配对${h.protocol === "paired-v1" ? "，旧记录没有独立调权对照" : ""}
    <div class="budget-stats">${effects}</div>
    <div class="muted">近 6 期胜出不超过 2 期且平均落后至少 0.50 个百分点，进入观察。连续两个窗口触发预警。新版 5 日对照会暂停同池同版模拟自动买入和排名轮动。暂停后至少再结算 3 期，最近 3 期胜出至少 2 期且均差为正才解除。独立止损止盈保留。</div>
  </section>`;
}

function renderLabHistory(h) {
  if (unchangedResult($("lab-history"), h)) return;
  const summary = h.settled
    ? `跨版本合计结算 ${Number(h.settled)} 期 · 因子有差异 ${Number(h.changed)} 期 · 活跃 ICIR 对种子组累计净收益差 ${labNumber(h.factor_gap)} 个百分点`
    : "尚无已到期的前瞻对照";
  const returns = h.settled ? Object.entries(labNames).map(([id,name]) =>
    `<span>${name} ${labNumber(h.returns[id])}%</span>`).join("") : "";
  const baskets = h.signal ? `<details><summary>查看 ${escapeHtml(h.signal)} 冻结名单</summary>${Object.entries(labNames).map(([id,name]) =>
    `<div class="lab-basket">${name} · ${(h.last_baskets[id] || []).map(p => escapeHtml(p.symbol)).join("　")}</div>`).join("")}</details>` : "";
  $("lab-history").innerHTML = `<strong>前瞻模拟</strong><span>${summary}</span>${returns}
    ${h.due ? `<span>待结算 · ${escapeHtml(h.due)}</span>` : ""}${baskets}
    ${h.last_control?.length ? `<details><summary>活跃因子 · 旧权重对照</summary><div class="lab-basket">${h.last_control.map(p=>escapeHtml(p.symbol)).join("　")}</div></details>` : ""}
    ${labDiagnostics(h)}`;
}

function renderLab(data) {
  renderLabHistory(data.history);
  const dates = data.folds.map((f,i) => `<th class="${i===4 ? "lab-final" : ""}" title="${escapeHtml(f.start)} 至 ${escapeHtml(f.end)}">
    ${i===4 ? "留出差" : "窗口 " + (i+1)}<small>${escapeHtml(f.end.slice(5))} 止</small></th>`).join("");
  const cell = (v,final=false) => `<td class="${final?"lab-final ":""}${v>0?"lab-gain":v<0?"lab-loss":""}">${labNumber(v)}</td>`;
  const rows = data.rows.map(r => `<tr><td>${escapeHtml(r.label)}</td>
    ${r.gaps.map((v,i) => r.model === "seed" ? "<td>—</td>" : cell(v,i===4)).join("")}
    <td>${r.model==="seed" ? "—" : Number(r.wins)+"/4"}</td><td>${labNumber(r.holdout_return)}%</td><td>${escapeHtml(r.status)}</td></tr>`).join("");
  const c = data.coverage;
  const verdict = data.qualified ? labNames[data.winner]+" 通过留出，仅供观察" : "本轮无策略通过，不切换交易模型";
  $("lab-results").innerHTML = `<div class="lab-summary"><strong>${verdict}</strong>
    <span>截至 ${escapeHtml(data.asof)} · 初始训练 ${Number(data.training_days)} 日 · 相对种子组净收益差（百分点）</span></div>
    <div class="lab-grid"><table><thead><tr><th>模型</th>${dates}<th>筛选胜场</th><th>留出净收益</th><th>结论</th></tr></thead><tbody>${rows}</tbody></table></div>
    <div class="muted">最新行业分组可覆盖 ${Number(c.eligible)}/${Number(data.size)} 只 · ${Number(c.groups)} 组 · 有行业快照 ${Number(c.industry_days)} 日。${data.same_factors ? "当前活跃因子与种子因子相同，暂不能衡量因子进化的增益。" : ""}</div>`;
}

function exposureCurve(section, title="留出期累计净收益") {
  const pts = section.ledger;
  if (!pts.length) return "";
  const lines = [["full","原融合","#a5b0c6"],["half","固定半仓","#63cbb6"],["guard","择时与回撤控制","#f3ca78"]];
  const values = pts.flatMap(p=>lines.map(([k])=>Number(p.curve[k])));
  const low = Math.min(-1,...values), high = Math.max(1,...values);
  const y = v => 12 + (high-v)/(high-low)*132;
  const x = i => 64+610*i/pts.length;
  const grid = [high,0,low].map((v,i)=>`<path d="M64 ${y(v)} H674" stroke="#ffffff28" stroke-dasharray="${i===1?"5 3":"0"}"/>
    <text x="55" y="${[16,80,147][i]}" fill="#bcb4a5" text-anchor="end">${i===1?"":v.toFixed(1)+"%"}</text>`).join("");
  const paths = lines.map(([k,label,color])=>{
    const points = [0,...pts.map(p=>Number(p.curve[k]))];
    return `<polyline fill="none" stroke="${color}" stroke-width="${k==="guard"?2.6:1.6}" stroke-linejoin="round"
      points="${points.map((v,i)=>x(i)+","+y(v)).join(" ")}"/>
      ${pts.map((p,i)=>`<circle cx="${x(i+1)}" cy="${y(points[i+1])}" r="2.4" fill="${color}"><title>${escapeHtml(p.end)} · ${label} ${labNumber(points[i+1])}%</title></circle>`).join("")}`;
  }).join("");
  return `<div class="exposure-chart"><div class="lab-summary"><b>${escapeHtml(title)}</b>
    ${lines.map(([,label,color])=>`<span style="color:${color}">● ${label}</span>`).join("")}</div>
    <svg viewBox="0 0 690 174" role="img" aria-label="${escapeHtml(title)}对比">
      ${grid}${paths}<text x="64" y="166">${escapeHtml(pts[0].signal)}</text>
      <text x="674" y="166" text-anchor="end">${escapeHtml(pts.at(-1).end)}</text>
    </svg></div>`;
}

function exposureHtml(e) {
  if (!e) return "";
  if (!e.holdout || !e.oos) return '<p class="budget-warnings">控仓验证样本不足</p>';
  const pct = v => v == null ? "—" : Number(v).toFixed(2)+"%";
  const hold = e.holdout;
  const risk = hold.stats.guard;
  const shift = e.sensitivity;
  const phases = shift?.n ? `<details><summary>错开调仓日 · ${Number(shift.positive)} / ${Number(shift.n)} 组盈利 · 收益中位数 ${pct(shift.median)}</summary>
    <div class="muted">仅改变留出期第一个信号日，${Number(shift.better)} 组跑赢同期原融合。各组使用重叠行情，不能当作独立验证。未择优切换。</div>
    <div class="lab-grid"><table><thead><tr><th>推迟交易日</th><th>配对期数</th><th>共同排除</th><th>原融合</th><th>控仓收益</th><th>控仓回撤</th></tr></thead>
    <tbody>${shift.rows.map(r=>`<tr><td>${Number(r.offset)}</td><td>${Number(r.n)}</td><td>${Number(r.gaps)}</td><td>${pct(r.full)}</td><td>${pct(r.net)}</td><td>${pct(r.drawdown)}</td></tr>`).join("")}</tbody></table></div>
    </details>` : "";
  const names = {full:"原融合",half:"固定半仓",market:"仅市场择时",guard:"择时与回撤控制",stress:"控仓 · 双倍成本"};
  const rows = Object.entries(names).map(([mode,name])=>{
    const h=hold.stats[mode], o=e.oos.stats[mode];
    return `<tr class="${mode==="guard"?"ensemble-row":""}"><td>${name}</td><td>${pct(o.net)}</td><td>${pct(o.drawdown)}</td>
      <td class="lab-final">${pct(h.net)}</td><td>${pct(h.drawdown)}</td><td>${pct(h.exposure)}</td><td>${Number(h.flat)} / ${hold.n}</td>
      <td>${Number(h.triggers)}</td></tr>`;
  }).join("");
  const history = (label,section) => `<details><summary>${label}逐期记录 · ${Number(section.n)} 期</summary>
    <div class="lab-grid"><table><thead><tr><th>信号日</th><th>广度 / 波动</th><th>目标 / 成交仓位</th><th>期内均仓</th><th>本期净收益</th><th>仓位依据</th><th>触发 / 最后卖出</th></tr></thead>
      <tbody>${section.ledger.map(r=>`<tr><td>${escapeHtml(r.signal)}</td><td>${pct(r.breadth)} / ${pct(r.volatility)}</td>
        <td>${pct(r.target)} / ${pct(r.filled)}</td><td>${pct(r.exposure)}</td><td>${pct(r.net)}</td><td>${escapeHtml(r.reason)}</td>
        <td>${escapeHtml(r.stop || "—")} / ${escapeHtml(r.last_sale || "—")}</td></tr>`).join("")}</tbody></table></div></details>`;
  return `<section class="portfolio-budget exposure-report">
    <div class="budget-head"><strong>控仓与盈利验证 · 状态融合</strong>
      <span>${e.passed ? "达到研究条件" : "未通过全部研究条件"} · 仅回放</span></div>
    <div class="budget-stats">
      <div>留出控仓净收益<b>${pct(risk.net)}</b></div><div>相对原融合<b>${labNumber(hold.return_delta)} 个百分点</b></div>
      <div>最大回撤改善<b>${labNumber(hold.dd_delta)} 个百分点</b></div><div>留出平均现金<b>${pct(100-risk.exposure)}</b></div>
    </div>
    <div class="exposure-split">${exposureCurve(hold)}<div class="exposure-checks">
      ${e.checks.map(c=>`<div class="${c.ok?"passed":"pending"}">${c.ok?"✓":"×"}　${escapeHtml(c.label)}</div>`).join("")}
      <div class="muted">留出三段收益　${risk.windows.map(pct).join(" / ")}</div></div></div>
    <div class="lab-grid"><table><thead><tr><th>方案</th><th>样本外收益</th><th>样本外回撤</th><th>留出收益</th><th>留出回撤</th><th>留出均仓</th><th>留出空仓期</th><th>留出触发数</th></tr></thead><tbody>${rows}</tbody></table></div>
    <div class="muted">回撤按每日收盘和期末卖出后净值计算。达到 10% 是退出信号，跳空或无法成交可能使实际回撤更大。现金收益按零计。最新市场仓位上限 ${pct(e.latest.market_cap)}（${escapeHtml(e.latest.reason)}），未计账户风控。</div>
    <div class="muted">留出控仓路径 · 延迟退出 ${Number(risk.deferred)} 次 · 缺价沿用前值 ${Number(risk.stale)} 次</div>
    <div class="muted">本次复用 P7 已查看过的历史留出期，六项检查只用于筛选研究方案。尚无独立前瞻验证。</div>
    ${phases}${history("留出",hold)}${history("样本外",e.oos)}
    <details><summary>空仓与恢复规则</summary>高波动回落，或站上 20 日均线的比例不超过 35% 且 20 日平均收益为负时空仓。按状态和 18% 年化波动预算控制仓位。回撤达到 5% 后下期预算减半，达到 10% 后尝试次日开盘退出，空仓一期。连续两日上行且广度恢复后最多用 25% 仓位试仓，试仓再亏 3% 则重新暂停。两段独立起算，固定规则只用于历史实验。</details>
  </section>`;
}

function renderEnsemble(data) {
  const n = v => v == null ? "—" : Number(v).toFixed(3);
  const change = (v,unit="%") => v == null ? "—" :
    `<span class="${v>0?"lab-gain":v<0?"lab-loss":""}">${labNumber(v)}${unit}</span>`;
  const last = data.refits.at(-1);
  const blend = data.rows.find(r=>r.id==="ensemble");
  const title = data.gaps.length ? "有缺失期次 · 仅展示可配对样本" :
    blend?.holdout < 0 ? "融合留出期亏损 · 仅供研究" :
    blend?.passed ? "融合通过回测评级 · 仅供观察" : "融合尚未通过验证";
  const rows = data.rows.map(r=>`<tr class="${r.id==="ensemble" ? "ensemble-row" : ""}">
    <td>${escapeHtml(r.label)}</td><td>${change(r.oos)}</td><td class="lab-final">${change(r.holdout)}</td>
    <td>${change(r.drawdown)}</td><td>${Number(r.positive)} / ${Number(data.counts.holdout)}</td>
    <td>${n(r.ic)}</td><td>${n(r.holdout_ic)}</td><td>${n(r.p)}</td><td>${n(r.dsr)}</td>
    <td>${escapeHtml(r.grade)}</td></tr>`).join("");
  const weights = Object.entries(data.weight_pct).map(([id,v])=>
    `<div class="risk-sector"><span>${escapeHtml(labNames[id] || id)}</span><span class="risk-meter"><i style="width:${Math.max(0,Math.min(100,Number(v)))}%"></i></span><b>${Number(v)}%</b></div>`).join("");
  const regimes = data.by_state.map(r=>
    `<div class="ensemble-state"><span>${escapeHtml(r.label)}</span><span>${Number(r.wins)} / ${Number(r.n)} 胜</span><b>${change(r.gap," 点")}</b></div>`).join("");
  const filters = data.refits.slice().reverse().map(f=>`<tr><td>${escapeHtml(f.date)}</td>
    <td>${escapeHtml(f.first_train)} 至 ${escapeHtml(f.last_train)}</td><td>${Number(f.train_rows)}</td>
    <td>${f.kept.length} / ${Number(data.unique_count)}</td>
    <td>${f.dropped.map(d=>escapeHtml(d.name+" · "+d.reason+(d.with ? " / "+d.with+" ("+n(d.corr)+")" : ""))).join("<br>") || "全部保留"}</td></tr>`).join("");
  const reasons = data.rows.filter(r=>r.reasons?.length).map(r=>
    `<p><b>${escapeHtml(r.label)}</b> · ${r.reasons.map(escapeHtml).join(" · ")}</p>`).join("");
  $("lab-results").innerHTML = `<section class="ensemble-report">
    <div class="lab-summary"><strong>${title}</strong><span>${escapeHtml(data.from)} 至 ${escapeHtml(data.asof)} · ${Number(data.dates)} 个交易日 · ${Number(data.size)} 只 · 持有 ${Number(data.horizon)} 日</span></div>
    <div class="budget-stats"><div>最新市场状态<b>${escapeHtml(data.state)}</b></div>
      <div>样本外相对等权<b>${change(data.delta.oos," 个百分点")}</b></div>
      <div>留出期相对等权<b>${change(data.delta.holdout," 个百分点")}</b></div>
      <div>最近一次训练保留因子<b>${last.kept.length} / ${Number(data.factor_count)}</b></div></div>
    <div class="lab-grid"><table><thead><tr><th>研究组合</th><th>样本外净收益<small>${Number(data.counts.oos)} 期</small></th>
      <th class="lab-final">留出净收益<small>${Number(data.counts.holdout)} 期</small></th><th>留出回撤</th><th>留出盈利期数</th><th>样本外 IC</th><th>留出 IC</th><th>排列 p</th><th>DSR</th><th>评级</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${!data.coverage.industry_days ? '<div class="budget-warnings">本次没有信号当日可用的历史行业快照，未执行行业中性化。</div>' : ""}
    <div class="muted">各期选前五只，按同一组非重叠日期扣费复利，回撤按期末净值计算。评级另用 P6 连续调仓验证，DSR 按 ${Number(data.trials)} 次试验校正，评级不代表绝对收益为正。</div>
    ${data.gaps.length ? `<details class="budget-warnings"><summary>共同排除 ${data.gaps.length} 期 · 结果可能有偏差</summary>
      ${data.gaps.map(g=>escapeHtml(g.day+" · "+g.reason)).join("<br>")}</details>` : ""}
    ${exposureHtml(data.exposure)}
    <div class="ensemble-panels"><section><strong>最新融合权重</strong>${weights}
      <div class="muted">近 120 个成熟截面中同状态 ${Number(data.similar)} 个。少于 20 个时仅用整体表现。</div></section>
      <section><strong>各状态相对等权的平均差 · 全部配对期</strong>${regimes}</section></div>
    <details><summary>滚动训练与去重 · ${data.refits.length} 次</summary>
      <p>最近保留 ${last.kept.map(escapeHtml).join("、")}。训练最多 ${Number(data.window)} 日，每 ${Number(data.refit_step)} 日更新。相同代码合并，近 60 个截面平均绝对秩相关 ≥ 0.80 时保留历史表现较强者。</p>
      <div class="lab-grid"><table><thead><tr><th>重训日</th><th>已到期信号范围</th><th>训练样本</th><th>保留 / 去重后</th><th>排除原因</th></tr></thead><tbody>${filters}</tbody></table></div></details>
    <details><summary>验证明细和数据限制</summary>${reasons}
      <p>前复权行情 · 腾讯 ${Number(data.sources.tencent || 0)} 只 · 新浪 ${Number(data.sources.sina || 0)} 只 · 有历史行业快照 ${Number(data.coverage.industry_days)} 天。使用当前股票池及活跃因子，可能存在选择偏差。历史结果不能代表未来收益。</p></details>
  </section>`;
}

async function updateLab(mode="history") {
  if (labBusy) return;
  const run = mode !== "history";
  const pool = $("lab-pool").value;
  const horizon = Number($("lab-horizon").value);
  const request = ++labRequest;
  const status = $("lab-status");
  const extended = mode === "ensemble";
  const controls = ["lab-review","lab-track","lab-ensemble","lab-pool","lab-horizon"];
  if (run) {
    labBusy = true;
    controls.forEach(id => $(id).disabled = true);
    status.textContent = extended ? "正在核验长样本、逐窗训练模型并回放五组仓位方案，首次同步需稍候…" : "正在验证四组模型，期间不会下单或切换模型…";
    $("lab-results").innerHTML = "";
  }
  try {
    const res = run
      ? await fetch(extended ? "/api/quant/ensemble" : "/api/quant/comparison", {method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify(extended ? {pool,horizon} : {pool,horizon,track:mode==="track"})})
      : await fetch(`/api/quant/comparison/history?pool=${encodeURIComponent(pool)}&horizon=${horizon}`);
    const data = await res.json();
    if (request !== labRequest) return;
    if (!res.ok) throw new Error(data.detail || "对照请求失败");
    if (extended) {
      renderEnsemble(data);
      status.textContent = "长样本历史实验 · 独立于前瞻对照，不切换模型，不发出委托";
    } else if (run) {
      renderLab(data);
      status.textContent = data.history.action || "本次仅回放历史数据";
    } else renderLabHistory(data);
  } catch (error) {
    if (request === labRequest) status.textContent = "策略对照未完成 · " + error.message;
  } finally {
    if (run) {
      controls.forEach(id => $(id).disabled = false);
      labBusy = false;
    }
  }
}

function shadowHtml(d) {
  const esc = escapeHtml;
  const money = value => Number(value).toLocaleString("zh-CN", {minimumFractionDigits:2,maximumFractionDigits:2});
  const pct = value => value == null ? "—" : Number(value).toFixed(2)+"%";
  const name = s => (s.pool === "ashare_core" ? "核心" : "同业") + " · " + Number(s.horizon) + " 日";
  const verdict = {collecting:"样本不足",observing:"未通过全部检查",passed:"通过研究检查"}[d.status];
  const stats = [["控仓权益（元）",money(d.equity.guard)],["可用现金（元）",money(d.cash)],
    ["控仓净收益",pct(d.returns.guard)],["日终最大回撤",pct(d.drawdown)],
    ["原融合",pct(d.returns.full)],["固定半仓",pct(d.returns.half)],["控仓双倍成本",pct(d.returns.stress)]];
  const groups = d.sleeves.map(s => `<div>
    <div class="lab-summary"><strong>${name(s)}</strong><span>${esc(s.status)}</span></div>
    <b>¥ ${money(s.equity)}</b>
    <div>资金占比 ${pct(s.weight)} · 目标仓位 ${pct(s.target)}</div>
    <div>已结算 ${Number(s.settled)} 期 · 成交 ${Number(s.invested)} · 盈利 ${Number(s.positive)}</div>
    <progress max="12" value="${Math.min(12,Number(s.invested))}" aria-label="${name(s)}样本进度"></progress>
    <div>上期 ${pct(s.last_return)} · 预计退出 ${esc(s.due || "待定")}</div>
    ${s.snapshot.day ? `<details class="lab-method"><summary>${esc(s.snapshot.day)} 冻结名单与持仓</summary>
      ${esc(s.snapshot.regime)} · ${esc(s.reason)}<br>现金 ¥ ${money(s.cash)} · 累计盈亏 ¥ ${money(s.pnl)}
      ${s.snapshot.picks.map(p=>`<div class="lab-summary"><span>${esc(p.symbol)}</span><span>${s.positions[p.symbol] == null ? "未持有" : "¥ "+money(s.positions[p.symbol])}</span></div>`).join("")}
      行情摘要 ${esc(s.snapshot.input_hash.slice(0,12))}</details>` : ""}
    </div>`).join("");
  const holdings = d.holdings.map(h => `<tr><td>${esc(h.symbol)}</td><td>${Number(h.groups)} 组</td>
    <td>${money(h.value)}</td><td>${pct(h.weight)}</td></tr>`).join("");
  const checks = d.checks.map(c => `<div>${c.ok ? "✓" : "○"} ${esc(c.label)}</div>`).join("");
  const rows = d.recent.map(e => {
    const details = d.sleeves.flatMap(s => {
      const r = e.records[s.id];
      if (!r) return [];
      const parts = [];
      if (r.blocked.length) parts.push("未入场 "+r.blocked.join("、"));
      if (r.stops.includes("guard")) parts.push("触发回撤控制");
      const delayed = r.deferred.filter(([m])=>m==="guard").map(([,sym])=>sym);
      if (delayed.length) parts.push("延期 "+delayed.join("、"));
      if (r.exits.guard) parts.push("退出 "+r.exits.guard.join("、"));
      if (r.returns) parts.push("结算 "+pct(100*r.returns.guard));
      return parts.length ? [name(s)+"　"+esc(parts.join(" · "))] : [];
    });
    return `<tr><td>${esc(e.day)}${e.catchup?" · 补算":""}</td><td>${money(e.equity.guard)}</td><td>${details.join("<br>") || "日终估值"}</td></tr>`;
  }).join("");
  return `<div class="lab-summary"><strong>${verdict}</strong>
      <span>${d.asof ? "截至 "+esc(d.asof)+" · 已估值 "+Number(d.days)+" 日 · 含补算 "+Number(d.catchup)+" 日" : "尚未开始 · 首次记录仅冻结名单"}</span></div>
    <div class="budget-stats">${stats.map(([k,v])=>`<div>${k}<b>${v}</b></div>`).join("")}</div>
    <div class="budget-stats shadow-groups">${groups}</div>
    ${holdings ? `<details class="lab-method"><summary>合并持仓 · ${d.holdings.length} 只 · 跨组持有 ${d.holdings.filter(h=>h.groups>1).length} 只 · 最大单股占比 ${pct(d.holdings[0].weight)}</summary>
      <div class="lab-grid"><table><thead><tr><th>股票</th><th>持有组数</th><th>市值（元）</th><th>占组合权益</th></tr></thead><tbody>${holdings}</tbody></table></div></details>` : ""}
    ${exposureCurve({ledger:d.curve}, "前瞻累计净收益")}
    <details class="lab-method"><summary>稳定性检查 · 每组至少结算 12 个有成交的周期</summary>${checks}
      ${d.windows.length === 3 ? "三段净收益　"+d.windows.map(pct).join(" / ") : ""}
      <div>${esc(d.version)} · ${esc(d.fingerprint?.slice(0,16) || "待冻结")}</div></details>
    ${rows ? `<details class="lab-method"><summary>最近 20 个交易日 · 控仓记录</summary>
      <div class="lab-grid"><table><thead><tr><th>日期</th><th>权益（元）</th><th>执行情况</th></tr></thead><tbody>${rows}</tbody></table></div></details>` : ""}`;
}

function allocationHtml(p) {
  if (!p) return "";
  const money = x => Number(x).toLocaleString("zh-CN", {minimumFractionDigits:2, maximumFractionDigits:2});
  const names = {collecting:"采集中",normal:"常规",watch:"减半观察",paused:"暂停",probe:"半额试运行",strong:"可增配"};
  const label = k => k ? (k.startsWith("ashare_core-") ? "核心" : "同业")+" · "+Number(k.split("-").at(-1))+" 日" : "组合";
  const status = p.rollback ? "已触发回滚" : p.activated ? "动态分配中" : p.start ? "跟踪原组合" : "待首次记账";
  const stats = [["动态权益（元）",money(p.dynamic)],["同期对照（元）",money(p.reference)],
    ["收益差（百分点）",labNumber(p.excess)],["现金合计（元）",money(p.cash)],["其中未分配（元）",money(p.reserve)]];
  const rows = p.rows.map(r => {
    const m = r.metrics;
    const ic = m ? Number(m.prior).toFixed(3)+" → "+Number(m.ic).toFixed(3) : "—";
    return `<tr><td>${label(r.key)}</td><td>${names[r.stage]}</td><td>${Number(r.samples)} / 12</td>
      <td>${ic}</td><td>${m ? labNumber(100*m.net)+"% / "+labNumber(100*m.half)+"%" : "—"}</td>
      <td>${money(r.value)} · ${Number(r.weight).toFixed(1)}%</td><td>${money(r.target)}</td></tr>`;
  }).join("");
  const reasons = p.rows.map(r=>`<div>${label(r.key)}　${escapeHtml(r.reason)}
    ${r.latest ? " · 最近排名覆盖 "+Number(r.latest.n || 0)+" 只，IC "+(r.latest.ic == null ? "无效" : Number(r.latest.ic).toFixed(3)) : ""}</div>`).join("");
  const log = p.log.map(e=>`<div>${escapeHtml(e.day)}　${label(e.key)}　${escapeHtml(e.detail)}
    ${e.amount == null ? "" : (e.amount > 0 ? "+" : "")+money(e.amount)+" 元"}</div>`).join("");
  const pending = p.rows.some(r=>Math.abs(r.target-r.value)>.01);
  return `<section class="shadow-policy">
    <div class="lab-summary"><strong>动态预算对照 · ${status}</strong>
      <span>${escapeHtml(p.start || "尚未开始")} · 独立核算，不叠加到上方权益</span></div>
    ${p.rollback ? `<p class="budget-warnings">${escapeHtml(p.rollback.day)} · ${escapeHtml(p.rollback.reason)}。
      动态分配已停止，${pending ? "等待已锁定资金结算后逐步恢复对照权重" : "已恢复同期对照权重"}。评级仅供观察。</p>` : ""}
    <div class="budget-stats">${stats.map(([k,v])=>`<div>${k}<b>${v}</b></div>`).join("")}</div>
    <div class="lab-grid"><table><thead><tr><th>组合</th><th>评级</th><th>有效期数</th><th>排名 IC<small>前六期 → 近六期</small></th>
      <th>近六期净收益<small>控仓 / 固定半仓</small></th><th>当前预算（元）</th><th>目标预算（元）</th></tr></thead><tbody>${rows}</tbody></table></div>
    <details class="lab-method"><summary>评级依据与最近调整（${p.log.length}）</summary>
      ${reasons}<hr>${log || "尚无调整记录"}</details>
    <details class="lab-method"><summary>分配、恢复与回滚规则</summary>
      排名 IC 衡量冻结分数与随后收益的排序相关性。每组至少 12 期有成交且排名有效才评级。
      暂停时保留原组合跟踪，恢复需先通过三期观察，再半额试运行三期。增配仅使用其他组释放的预算。
      首次调配后，相对对照的权益比从高点回落 3%，或动态权益从高点回落 8%，即停止动态分配。
      只在结算后调整未锁定资金，补算日不调仓，回滚保留历史盈亏。
    </details>
  </section>`;
}

function riskOverlayHtml(r) {
  if (!r) return '<div class="lab-method">组合风险与行业轮动 · 下次收盘记账后开始独立对照</div>';
  const esc = escapeHtml;
  const m = r.market;
  const money = x => Number(x).toLocaleString("zh-CN", {minimumFractionDigits:2,maximumFractionDigits:2});
  const pct = x => x == null ? "—" : (100*x).toFixed(2)+"%";
  const group = k => (k.startsWith("ashare_core-") ? "核心" : "同业")+" · "+Number(k.split("-").at(-1))+" 日";
  const stats = [["市场状态",esc(m.regime)],["站上 20 日均线",pct(m.breadth)],["20 日平均涨跌",pct(m.trend)],
    ["年化波动估算",pct(m.vol)],["风险组合（元）",money(r.guarded)],["同期对照（元）",money(r.base)],
    ["收益差（百分点）",labNumber(r.excess)]];
  const links = r.pairs.map(p=>`<tr><td>${group(p.a)} / ${group(p.b)}</td><td>${Number(p.samples)}</td>
    <td>${p.corr == null ? "样本或波动不足" : Number(p.corr).toFixed(3)}</td><td>${pct(p.overlap)}</td>
    <td>${p.flag ? "相关或重叠偏高" : "未触发"}</td></tr>`).join("");
  const rotation = m.rotation.map(s=>`<tr><td>${esc(s.name)}</td><td>${Number(s.count)}</td>
    <td>${labNumber(s.delta*100)}</td><td>${labNumber(s.excess*100)}</td><td>${esc(s.direction)}</td></tr>`).join("");
  const budgets = r.rows.map(b=>`<tr><td>${group(b.key)}</td><td>${esc(b.day || "待冻结")}</td>
    <td>${money(b.base)}</td><td>${money(b.guarded)}</td><td>${esc(b.reason)}</td></tr>`).join("");
  const pressure = r.projected.map((p,i)=>`<div><span>${esc(p.scenario)}</span>
      <b>${pct(r.current[i].ratio)} → ${pct(p.ratio)}</b>
      <meter min="0" max="${Math.max(Number(r.limit),p.ratio)}" value="${Number(p.ratio)}" aria-label="预计损失率"></meter>
      <span>${esc(p.name)}　预计损失 ¥ ${money(p.loss)}</span></div>`).join("");
  const breached = r.current.some(s=>s.ratio > r.limit+1e-9);
  return `<section class="shadow-policy">
    <div class="lab-summary"><strong>组合风险与行业轮动</strong><span>${esc(m.day)} · 同业池 ${Number(m.size)} 只 · 行业覆盖 ${Number(m.mapped)} 只</span></div>
    <div class="budget-stats">${stats.map(([k,v])=>`<div>${k}<b>${v}</b></div>`).join("")}</div>
    <div class="lab-summary"><strong>压力损失 · 当前 → 预计入场后</strong><span>仓位 ${pct(r.active)} → ${pct(r.planned)} · 假设损失上限 ${pct(r.limit)}</span></div>
    <div class="budget-stats shadow-pressure">${pressure}</div>
    ${breached ? '<p class="budget-warnings">已有持仓压力超限，新开仓预算暂停，存量按原计划退出。</p>' : ""}
    <div class="lab-summary">未分配现金 ¥ ${money(r.reserve)} · ${r.last ? "最近冻结 "+esc(r.last.day)+"，压力检查后保留新增仓位的 "+pct(r.last.scale) : "等待下次冻结"}</div>
    <details class="lab-method"><summary>行业活跃度 · ${m.rotation.filter(s=>s.direction==="升温").length} 个升温，${m.rotation.filter(s=>s.direction==="降温").length} 个降温</summary>
      收盘价乘成交量估算活跃度，比较近 5 日与此前 20 日的成交占比。相对涨跌以同业池为基准，不能据此推断资金净流入。
      ${rotation ? `<div class="lab-grid"><table><thead><tr><th>行业</th><th>样本数</th><th>占比变化（百分点）</th><th>5 日相对涨跌（百分点）</th><th>方向</th></tr></thead><tbody>${rotation}</tbody></table></div>` : "当前有效行情或行业覆盖不足，不执行轮动减配。"}</details>
    <details class="lab-method"><summary>策略相关性与重叠 · ${r.pairs.filter(p=>p.flag).length} 对触发</summary>
      最近 60 个估值日，至少 20 个共同持仓日计算收益相关性。冻结日包含待入场的等权候选名单。
      ${links ? `<div class="lab-grid"><table><thead><tr><th>策略组合</th><th>配对日</th><th>相关系数</th><th>重叠权重</th><th>提示</th></tr></thead><tbody>${links}</tbody></table></div>` : "可比较的组合不足两组。"}</details>
    <details class="lab-method"><summary>四组预算与限制原因 · 独立记账</summary>
      自 ${esc(r.start)} 起跟随动态预算权重，仅在新冻结时调整。压力测试按计划全额成交估算，未分类股票归入同一行业。情景损失不代表实际损失上限。
      <div class="lab-grid"><table><thead><tr><th>组合</th><th>冻结日</th><th>同期对照（元）</th><th>风险组合（元）</th><th>冻结依据</th></tr></thead><tbody>${budgets}</tbody></table></div></details>
  </section>`;
}

function marketQualityHtml(data) {
  const source = s => ({sina:"新浪",tencent:"腾讯",akshare_em:"东方财富",tdx:"通达信",yfinance:"Yahoo Finance"})[s] || "—";
  const stats = [["研究股票池",data.size],["双源价格通过",data.confirmed],["单源待核",data.single],
    ["需拦截或补齐",data.blocked],["有提示",data.warnings],["旧缓存单位已修正",data.corrected]];
  const rows = data.rows.map(row=>{
    const c = row.check;
    const result = row.errors.length ? "拦截" : c ? "通过" : "单源";
    const notes = [...row.errors,...row.notes];
    for (const [name, msg] of Object.entries(row.attempts || {})) notes.push(name + " · " + msg);
    if (row.route) notes.push("本次采用 " + row.route);
    if (row.corrected_volume) notes.push("已换算为股");
    return `<tr><td>${escapeHtml(row.symbol)}</td><td>${source(row.source)}</td>
      <td>${row.close == null ? "—" : Number(row.close).toFixed(2)}</td>
      <td>${c ? escapeHtml(c.peer_route || source(c.secondary))+" · "+Number(c.peer_close).toFixed(2) : "—"}</td>
      <td>${c ? Number(c.gap_pct).toFixed(3)+"%" : "—"}</td>
      <td>${c ? escapeHtml(c.checked_at.slice(11,19)) : "—"}</td>
      <td class="${row.errors.length ? "lab-gain" : ""}">${result}</td>
      <td>${escapeHtml(notes.join(" · ") || "—")}</td></tr>`;
  }).join("");
  return `<div class="budget-stats">${stats.map(([k,v])=>`<div>${k}<b>${Number(v)}</b></div>`).join("")}</div>
    <details class="lab-method" ${data.blocked ? "open" : ""}><summary>逐股核对 · ${escapeHtml(data.day)} · 异常优先</summary>
    <div class="lab-grid"><table><thead><tr><th>股票</th><th>主源</th><th>收盘价</th><th>对照源</th>
    <th>价差</th><th>核对时间</th><th>结果</th><th>说明</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
}

async function updateMarketQuality(online=false) {
  const local = $("quality-local"), cross = $("quality-cross"), status = $("quality-status");
  if (local.disabled || cross.disabled) return;
  local.disabled = cross.disabled = true;
  status.textContent = online ? "正在按启用的日线来源补齐并核验…" : "正在检查本地日线…";
  try {
    const res = await fetch("/api/quant/market-quality",{method:online ? "POST" : "GET"});
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "日线检查失败");
    $("quality-results").innerHTML = marketQualityHtml(data);
    status.textContent = data.day+" · "+(online ? "联网核对完成" : "本地检查完成，包含同日已保存的核验结果");
  } catch (err) {
    status.textContent = "本次质检未完成 · "+err.message;
  } finally {
    local.disabled = cross.disabled = false;
  }
}

function settlementBasisHtml(row) {
  if (row.settlement_base == null || row.base_close == null ||
      Math.abs(Number(row.settlement_base)-Number(row.base_close)) < .00001) return "";
  return `<br><span class="muted">复权结算基准 ${Number(row.settlement_base).toFixed(4)}</span>`;
}

function executionHtml(e) {
  if (!e) return '<div class="lab-method">按股成交模拟 · 下次收盘记账时开始独立核算</div>';
  const esc = escapeHtml;
  const money = x => x == null ? "—" : Number(x).toLocaleString("zh-CN", {minimumFractionDigits:2, maximumFractionDigits:2});
  const group = k => (k.startsWith("ashare_core-") ? "核心" : "同业")+" · "+Number(k.split("-").at(-1))+" 日";
  const t = e.totals, r = e.rules;
  const stats = [["按股权益（元）",money(e.equity)],["同期比例对照（元）",money(e.reference)],
    ["收益差（百分点）",labNumber(e.excess)],["现金（元）",money(e.cash)],
    ["买入预算使用率",e.utilization == null ? "待入场" : Number(e.utilization).toFixed(2)+"%"],
    ["有成交 / 尝试",Number(t.fills)+" / "+Number(t.orders)]];
  const open = e.positions.map(h=>`<tr><td>${esc(h.symbol)}</td><td>${group(h.key)}</td><td>${esc(h.entry)}</td>
    <td>${Number(h.qty)}</td><td>${money(h.value)}</td><td>${h.left<=0 ? "延期退出" : h.stop ? "待止损退出" : "距计划退出 "+Number(h.left)+" 日"}</td></tr>`).join("");
  const log = e.recent.map(o=>`<tr><td>${esc(o.day)}</td><td>${group(o.key)}</td><td>${esc(o.symbol)}</td><td>${esc(o.side)}</td>
    <td>${money(o.budget)}</td><td>${o.capacity == null ? "—" : Number(o.capacity)}</td><td>${Number(o.qty)}</td>
    <td>${money(o.price)}</td><td>${money(o.gross)}</td><td>${money(o.commission+o.tax)}</td>
    <td>${money(o.slip+o.impact)}</td><td>${esc(o.reason)}</td></tr>`).join("");
  return `<section class="shadow-policy"><div class="lab-summary">
    <strong>按股成交模拟 · T+1</strong><span>${esc(e.start)} 起 · 待入场 ${Number(e.pending)} 笔 · 独立记账</span></div>
    <div class="budget-stats">${stats.map(([k,v])=>`<div>${k}<b>${v}</b></div>`).join("")}</div>
    <div class="lab-summary"><span>佣金 ¥ ${money(t.commission)}　卖出税费 ¥ ${money(t.tax)}</span>
      <span>已计入成交价的滑点 ¥ ${money(t.slip)}　冲击 ¥ ${money(t.impact)}</span></div>
    <div class="lab-summary">部分成交 ${Number(t.partial)} 笔 · 卖出延期 ${Number(t.delayed)} 次 · 因旧仓未清跳过 ${Number(t.skipped)} 组新信号</div>
    <details class="lab-method"><summary>按股持仓 · ${e.positions.length} 笔</summary>
      ${open ? `<div class="lab-grid"><table><thead><tr><th>股票</th><th>组合</th><th>买入日</th><th>股数</th><th>市值（元）</th><th>状态</th></tr></thead><tbody>${open}</tbody></table></div>` : "暂无持仓"}</details>
    <details class="lab-method"><summary>最近 60 笔成交与未成交原因</summary>
      ${log ? `<div class="lab-grid"><table><thead><tr><th>日期</th><th>组合</th><th>股票</th><th>方向</th><th>预算</th><th>可用量</th><th>成交股数</th>
        <th>成交价</th><th>金额</th><th>佣金与税</th><th>滑点与冲击</th><th>结果</th></tr></thead><tbody>${log}</tbody></table></div>` : "尚无执行记录"}</details>
    <details class="lab-method"><summary>成交假设与局限</summary>
      跟随风险组合冻结的预算，按下一交易日开盘价模拟。普通股票按 100 股整手，科创板买入至少 200 股。
      每只股票共享此前 ${Number(r.window)} 日成交量中位数的 ${Number(r.participation*100).toFixed(2)}%，优先模拟卖出。
      基础滑点 ${Number(r.slip_bps)} 个基点，冲击另计，佣金每笔至少 ${money(r.minimum)} 元。
      日线与前复权价格无法还原真实盘口、排队顺序及全部公司行动。对照已含原模型成本，收益差还包含未成交和持仓变化。</details>
  </section>`;
}

async function updateShadow(record=false) {
  const button = $("shadow-run");
  if (button.disabled) return;
  const status = $("shadow-status");
  button.disabled = true;
  if (record) status.textContent = "正在核对行情和持仓，首次训练需要一些时间…";
  try {
    const res = await fetch("/api/quant/shadow", {method:record ? "POST" : "GET"});
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "无法读取账本");
    if (unchangedResult($("shadow-results"), data)) {
      status.textContent = data.action || "";
      return;
    }
    const allocation = allocationHtml(data.allocation);
    const risk = riskOverlayHtml(data.risk_overlay);
    const execution = executionHtml(data.execution);
    $("shadow-results").innerHTML = shadowHtml(data);
    $("shadow-allocation").innerHTML = allocation;
    $("shadow-risk").innerHTML = risk;
    $("shadow-execution").innerHTML = execution;
    status.textContent = data.action || "";
  } catch (error) {
    status.textContent = "影子账户未更新 · "+error.message;
  } finally {
    button.disabled = false;
  }
}

// Only these two read-only screeners may retry. Never replay a trading action.
const screenJobs = {
  quant: {url:"/api/quant/screen", button:"btn-quant-screen", status:"quant-status",
    label:"量化选股与回测", read:quantCriteria, draw:drawQuantScreen, timeout:120000},
  cond: {url:"/api/quant/condition-screen", button:"btn-cond-run", status:"cond-speed-badge",
    label:"极速筛选", read:conditionCriteria, draw:drawConditionScreen, timeout:20000},
};

function resumeScreens() {
  if (document.hidden || inactivePanel("quant")) return;
  for (const [kind,job] of Object.entries(screenJobs)) {
    if (job.retry && !job.running && (kind==="quant" || $("quant-custom").open)) {
      runScreen(kind, true);
    }
  }
}

function enterScreen(kind) {
  const job=screenJobs[kind];
  if (!job.running && !$(job.button).disabled && (job.retry || !state[kind+"Loaded"])) {
    runScreen(kind, Boolean(job.retry));
  }
}

async function runScreen(kind, retry=false) {
  const job=screenJobs[kind], status=$(job.status), button=$(job.button);
  const body=JSON.stringify(job.read());
  if (job.running && job.body===body) return;
  if (job.timer) clearTimeout(job.timer);
  job.timer=null;
  const hadResults=state[kind+"Loaded"];
  const previous=hadResults ? " · 显示上次成功结果" : "";
  const changed=()=>{
    job.retry=false;
    status.dataset.retry="changed";
    status.textContent="条件已修改，请重新筛选"+previous;
  };
  if (retry && body!==job.body) return changed();
  if (!retry) job.attempt=0;
  const request=Symbol();
  job.running=request;
  job.body=body;
  job.retry=false;
  button.disabled=true;
  button.textContent=kind==="quant" ? "计算中…" : "扫描中…";
  if (!retry) {
    delete status.dataset.retry;
    status.textContent=(kind==="quant"?"正在执行量化选股与回测":"正在筛选")+previous;
  }
  let transient=true;
  try {
    const response=await fetch(job.url, {
      method:"POST",headers:{"Content-Type":"application/json"},body,
      signal:window.AbortSignal?.timeout?.(job.timeout)
    });
    if (!response.ok) {
      transient=[408,429,500,502,503,504].includes(response.status);
      const error=await response.json().catch(()=>({}));
      throw new Error(error.detail || "服务响应异常 "+response.status);
    }
    const result=await response.json();
    if (job.running!==request) return;
    if (body!==JSON.stringify(job.read())) return changed();
    transient=false;
    if (!Array.isArray(kind==="quant"?result.top_picks:result.items)) throw new Error("筛选结果格式异常");
    job.draw(result);
    state[kind+"Loaded"]=true;
    job.attempt=0;
    delete status.dataset.retry;
  } catch (err) {
    if (job.running!==request) return;
    if (body!==JSON.stringify(job.read())) return changed();
    status.dataset.retry="error";
    if (!transient) {
      status.textContent="筛选失败 · "+err.message+previous;
      if (!hadResults) {
        const table=$(kind==="quant"?"quant-picks-body":"cond-picks-body");
        table.innerHTML='<tr><td class="muted" colspan="'+(kind==="quant"?8:10)+'">请检查筛选条件后重试。</td></tr>';
      }
      return;
    }
    job.retry=true;
    const delay=[3,8,20,45][Math.min(job.attempt++,3)];
    status.textContent="筛选暂不可用 · 将自动重试"+previous;
    if (!hadResults) {
      const table=$(kind==="quant"?"quant-picks-body":"cond-picks-body");
      table.innerHTML='<tr><td class="muted" colspan="'+(kind==="quant"?8:10)+'">等待连接恢复，随后自动筛选。</td></tr>';
    }
    job.timer=setTimeout(()=>{
      job.timer=null;
      if (job.retry && !document.hidden && !inactivePanel("quant") &&
          (kind==="quant" || $("quant-custom").open)) runScreen(kind,true);
    },delay*1000);
  } finally {
    if (job.running===request) {
      job.running=null;
      button.disabled=false;
      button.textContent=job.label;
    }
  }
}

function runQuantScreen() { return runScreen("quant"); }
function runConditionScreen() { return runScreen("cond"); }

function quantCriteria() {
  return {
    pool_id:$("quant-pool").value, model_type:$("quant-model").value,
    rebalance_days:Number($("quant-horizon").value || 5), top_k:8,
    rebalance_mode:$("quant-rotation")?.value || "balanced",
    industry_neutralize:$("quant-ind-neutral")?.checked ?? true,
    use_factor_momentum:$("quant-factor-mom")?.checked ?? true,
  };
}

function drawQuantScreen(data) {
    const statusEl=$("quant-status"), model_type=$("quant-model").value;
    const bt = data.backtest || {};
    const annEl = $("q-ann-ret");
    annEl.textContent = fmtPct(bt.oos_ann_return_pct);
    annEl.className = `kpi-val ${(bt.oos_ann_return_pct || 0) >= 0 ? "up" : "down"}`;

    const exEl = $("q-excess-ret");
    exEl.textContent = fmtPct(bt.oos_excess_ann_return_pct);
    exEl.className = `kpi-val ${(bt.oos_excess_ann_return_pct || 0) >= 0 ? "up" : "down"}`;

    $("q-rank-ic").textContent = `${bt.oos_rank_ic ?? "--"} / ${bt.oos_icir ?? "--"}`;
    $("q-sharpe-dd").textContent = `${bt.oos_sharpe ?? "--"} / ${bt.oos_max_dd_pct ?? "--"}%`;

    const gateEl = $("quant-gate-banner");
    if (gateEl) {
      const g = bt.validation_gate;
      $("quant-validation").innerHTML = "";
      gateEl.textContent = "暂无验证结论 · 仅供研究";
      if (g) {
        const reasonTxt = (g.reasons || []).length ? ` · 提示：${escapeHtml(g.reasons[0])}` : "";
        const moe = data.regime_moe;
        const parity = bt.policy_parity;
        const fusionBits = [];
        if (["adaptive-icir-v2","adaptive-icir-v3"].includes(data.weight_method) && data.active_factors?.length) {
          const weights = [...data.active_factors].sort((a,b)=>b.weight_pct-a.weight_pct).map(f =>
            `<div>${escapeHtml(f.name)} · ${f.legacy_weight_pct == null ? "" : Number(f.legacy_weight_pct)+"% → "}<b>${Number(f.weight_pct)}%</b> · 近期 IC ${f.recent_ic == null ? "—" : Number(f.recent_ic).toFixed(4)}（${Number(f.recent_n)} 期）</div>`).join("");
          fusionBits.push(`<details><summary>动态因子权重 · ${data.model_type === "icir" ? "旧算法 → 当前" : "当前路由"}</summary>${weights}</details>`);
        }
        if (moe && moe.active_regime_label) {
          const topF = (moe.active_top_factors || [])
            .slice(0, 2)
            .map((x) => `${x.name} ${x.weight_pct}%`)
            .join(" · ");
          fusionBits.push(`PRISM-VQ 路由：<b>${escapeHtml(moe.active_regime_label)}</b>${topF ? ` (${escapeHtml(topF)})` : ""}`);
        }
        if (data.industry_neutralize) {
          fusionBits.push(`MAD 缩尾 · 行业已映射 ${data.industry_mapped_count} 只 · 最新截面各因子至少中性化 ${data.industry_neutralized_count || 0}/${data.pool_size} 只（${data.industry_group_count || 0} 组，每组 ≥3 只）`);
        }
        if (parity) {
          fusionBits.push(`5层退出(${escapeHtml(parity.rebalance_mode)}) 硬止损${parity.stop_loss_triggers ?? 0} · 移动止盈${parity.trailing_stop_triggers ?? 0} · 深缓冲换仓${parity.buffer_rotations ?? 0} · 滞涨清理${parity.dead_money_exits ?? 0} · 基本面覆盖 ${parity.fundamental_known ?? 0}/${parity.fundamental_checks ?? 0} · 换手 ${bt.avg_turnover_pct ?? "--"}%`);
        }
        const fusionHtml = fusionBits.length
          ? `<div class="muted" style="margin-top:2px;">${fusionBits.join(" · ")}</div>`
          : "";
        gateEl.innerHTML = `<div><span class="gate-badge grade-${escapeHtml(g.grade)}">质检 ${escapeHtml(g.grade)} 级 · ${g.passed ? "通过防过拟合验证 ✓" : "未通过验证"}</span> 留出超额 <b>${fmtPct(bt.holdout_excess_ann_return_pct)}</b>${reasonTxt}</div>`;
        $("quant-validation").innerHTML = `<div><span>样本内 IC <b>${bt.is_rank_ic ?? "--"}</b> → 样本外 IC <b>${bt.oos_rank_ic ?? "--"}</b> → 留出终审 IC <b>${bt.holdout_rank_ic ?? "--"}</b> (超额 <b>${fmtPct(bt.holdout_excess_ann_return_pct)}</b>)</span></div>
        <div class="muted">排列检验 p=<b>${bt.perm_p_value ?? "--"}</b> · 缩水夏普 DSR=<b>${bt.dsr_prob !== undefined ? `${(bt.dsr_prob * 100).toFixed(1)}%` : "--"}</b> (已按 ${bt.n_trials ?? 1} 次试错校正)</div>${fusionHtml}${validationHtml(data)}`;
      }
    }

    state.quantBacktest = bt;
    renderQuantEquityChart(bt);
    syncCompactRows("quant", (data.top_picks || []).length, false);

    const tbody = $("quant-picks-body");
    tbody.innerHTML = (data.top_picks || []).length
      ? data.top_picks
          .map(
            (p) => `<tr>
              <td>#${p.rank}</td>
              <td><b>${escapeHtml(p.name)}</b><br><span class="muted">${escapeHtml(p.canonical_key)} · ${escapeHtml(p.type)}${p.industry ? ` · ${escapeHtml(p.industry)}` : ""}</span></td>
              <td>${p.last_close}</td>
              <td><span class="${(p.ret_5d_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(p.ret_5d_pct)}</span><br><span class="muted">${fmtPct(p.ret_20d_pct)}</span></td>
              <td>${p.ann_vol_20d_pct ?? "--"}%</td>
              <td><b>${p.score ?? "--"}</b></td>
              <td><span class="muted">${escapeHtml((p.top_drivers || []).join(" + "))}</span></td>
              <td style="white-space:nowrap;">
                <button class="btn btn-secondary btn-xs btn-add-watch ${isInWatchlist(p.canonical_key) ? "btn-watch-active" : ""}" data-symbol="${escapeHtml(p.canonical_key)}" data-name="${escapeHtml(p.name)}" type="button">${isInWatchlist(p.canonical_key) ? "★ 已自选" : "☆ 自选"}</button>
                <button class="btn btn-secondary btn-xs btn-send-workbench" data-symbol="${escapeHtml(p.canonical_key)}" type="button">送入工作台 →</button>
              </td>
            </tr>`,
          )
          .join("")
      : `<tr><td colspan="8" class="muted">暂无符合条件的标的。</td></tr>`;

    statusEl.textContent = `完成：${data.pool_label}（有效 ${data.pool_size} 只，截至 ${data.as_of_date}，${model_type.toUpperCase()}）`;
    state.topPicks = data.top_picks || [];
    loadFactorLibrary();
    window.nebulaUI?.refresh();
    maybeRenderDashboard();
}

// Preserve expanded details, selection and chart interaction on identical replies.
const displayedResults = new WeakMap();
function unchangedResult(element, data) {
  if (!element) return false;
  const signature = JSON.stringify(data);
  if (displayedResults.get(element) === signature) return true;
  displayedResults.set(element, signature);
  return false;
}

async function loadFactorLibrary() {
  try {
    const res = await fetch("/api/quant/factors");
    const data = await res.json();
    if (!res.ok) return;
    const factors = data.factors || [];
    if (unchangedResult($("factor-list"), factors)) return;
    state.factors = factors;
    $("factor-count").textContent = String(factors.length);
    const listEl = $("factor-list");
    listEl.innerHTML = factors.length
      ? factors
          .map((f) => {
            const m = f.metrics || {};
            const badgeCls =
              f.status === "active"
                ? "badge-active"
                : f.status === "candidate"
                  ? "badge-candidate"
                  : "badge-rejected";
            const gateGrade = m.validation_gate?.grade;
            const gateTxt = gateGrade ? ` · Holdout=${m.holdout_rank_ic ?? "--"} · p=${m.perm_p_value ?? "--"} · 质检${gateGrade}级` : "";
            const metricText = m.oos_rank_ic !== undefined
              ? `RankIC=${m.oos_rank_ic} · ICIR=${m.oos_icir} · 超额=${fmtPct(m.oos_excess_ann_return_pct)}${gateTxt}`
              : f.feedback || "尚未评估";
            return `<div class="factor-item">
              <div class="factor-head">
                <div>
                  <span class="badge-pill ${badgeCls}">${escapeHtml(f.status)}</span>
                  <strong>${escapeHtml(f.title)}</strong>
                  <span class="muted">(${escapeHtml(f.name)} · ${escapeHtml(f.category)})</span>
                </div>
                <button class="btn btn-secondary btn-xs btn-toggle-factor" data-id="${f.id}" type="button"
                    data-status="${escapeHtml(f.status)}" ${f.status === "rejected" ? "disabled" : ""}>
                  ${f.status === "active" ? "停用" : f.status === "rejected" ? "已淘汰" : "手动启用"}
                </button>
              </div>
              <div class="factor-meta">${escapeHtml(metricText)}</div>
              <details style="margin-top:6px;">
                <summary class="muted" style="cursor:pointer;font-size:11px;">查看假设与 Python 源码</summary>
                <div class="muted" style="font-size:11px;margin-top:4px;">${escapeHtml(f.hypothesis)}</div>
                <pre class="factor-code-pre">${escapeHtml(f.code)}</pre>
              </details>
            </div>`;
          })
          .join("")
      : `<div class="muted">暂无因子。</div>`;
    window.nebulaUI?.refresh();
  } catch {
    // ignore transient load failure
  }
}

async function toggleFactor(factorId, status) {
  if (status === "candidate" && !await showConfirmModal("该因子尚未通过自动晋升或已因衰减休眠。确认手动启用并让它参与选股？", {title:"手动启用候选因子"})) return;
  const res = await fetch(`/api/quant/factors/${factorId}/toggle`, { method: "POST" });
  if (!res.ok) await showNoticeModal((await res.json()).detail || "切换失败", {type:"error"});
  await Promise.allSettled([loadFactorLibrary(), loadEvolutionHub()]);
}

const COND_PRESET_MAP = {
  breakout_bull: {
    maBull: true,
    breakout: false,
    macd: false,
    asset: "all",
    minVol: "1.2",
    maxRet5: "15",
    minRsi: "",
    maxRsi: "78",
    maxVol: "",
    minAmt: "",
    sortBy: "signal_score",
    sortAsc: false,
  },
  steady_trend: {
    maBull: true,
    breakout: false,
    macd: false,
    asset: "all",
    minVol: "",
    maxRet5: "",
    minRsi: "45",
    maxRsi: "72",
    maxVol: "38",
    minAmt: "",
    sortBy: "signal_score",
    sortAsc: false,
  },
  oversold_rebound: {
    maBull: false,
    breakout: false,
    macd: false,
    asset: "all",
    minVol: "",
    maxRet5: "",
    minRsi: "",
    maxRsi: "45",
    maxVol: "",
    minAmt: "",
    sortBy: "rsi_14",
    sortAsc: true,
  },
  active_etf: {
    maBull: false,
    breakout: false,
    macd: false,
    excludeRisk: false,
    asset: "etf",
    minVol: "",
    maxRet5: "",
    minRsi: "",
    maxRsi: "",
    maxVol: "",
    minAmt: "0.5",
    maxPe: "",
    maxPb: "",
    minRoe: "",
    minProfit: "",
    minCap: "",
    sortBy: "ret_20d_pct",
    sortAsc: false,
  },
  value_quality: {
    maBull: false,
    breakout: false,
    macd: false,
    excludeRisk: true,
    asset: "stock",
    minVol: "",
    maxRet5: "",
    minRsi: "",
    maxRsi: "",
    maxVol: "",
    minAmt: "",
    maxPe: "30",
    maxPb: "",
    minRoe: "12",
    minProfit: "",
    minCap: "",
    sortBy: "quality_score",
    sortAsc: false,
  },
  gar_growth: {
    maBull: true,
    breakout: false,
    macd: false,
    excludeRisk: true,
    asset: "stock",
    minVol: "",
    maxRet5: "",
    minRsi: "",
    maxRsi: "",
    maxVol: "",
    minAmt: "",
    maxPe: "55",
    maxPb: "",
    minRoe: "",
    minProfit: "10",
    minCap: "",
    sortBy: "signal_score",
    sortAsc: false,
  },
};

function _readNumOrNull(elId) {
  const raw = ($(elId)?.value ?? "").trim();
  if (!raw) return null;
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

async function loadStorageStats() {
  const pill = $("quant-storage-pill");
  if (!pill) return;
  try {
    const [res, fRes] = await Promise.all([
      fetch("/api/quant/storage-stats"),
      fetch("/api/quant/fundamentals/stats"),
    ]);
    const s = await res.json();
    if (!res.ok) return;
    let fundText = "";
    if (fRes.ok) {
      const f = await fRes.json();
      if (f.parquet_exists) {
        fundText = ` · 基本面 ${f.total_symbols} 标`;
      }
    }
    if (s.parquet_exists) {
      pill.textContent = `${s.engine} · ${s.symbol_count} 标 · ${s.parquet_kb} KB (压缩 ${s.compression_ratio}x)${fundText}`;
    } else {
      pill.textContent = `📁 ${s.engine} · ${s.csv_count} CSV${fundText}`;
    }
  } catch {
    // ignore transient status error
  }
}

async function loadProviders() {
  const ohlcvBox = $("provider-ohlcv-list");
  const fundBox = $("provider-fund-list");
  if (!ohlcvBox || !fundBox) return;
  try {
    const res = await fetch("/api/data/providers");
    const data = await res.json();
    if (!res.ok) return;
    const renderRows = (rows) =>
      (rows || []).length
        ? rows
            .map(
              (p) => `<div class="provider-row ${p.enabled ? "" : "disabled"}">
                <div>
                  <b>${escapeHtml(p.label)}</b> <span class="muted">(P${p.priority})</span>
                  <div class="muted" style="font-size:10px;">
                    成功 ${p.success_count} / 失败 ${p.error_count}${p.avg_latency_ms !== null ? ` · 均耗时 ${p.avg_latency_ms}ms` : ""}${p.in_cooldown ? ` · 冷却 ${p.cooldown_remaining_s}s` : ""}${p.last_error ? ` · ${escapeHtml(p.last_error.slice(0, 40))}` : ""}
                  </div>
                </div>
                <button class="btn btn-secondary btn-xs btn-toggle-provider" data-kind="${escapeHtml(p.kind)}" data-id="${escapeHtml(p.id)}" data-enabled="${p.enabled ? "1" : "0"}" type="button">
                  ${p.enabled ? "已启用 ✓" : "已停用"}
                </button>
              </div>`,
            )
            .join("")
        : `<div class="muted">暂无已注册数据源。</div>`;
    ohlcvBox.innerHTML = renderRows(data.ohlcv);
    const enabled = data.ohlcv.filter(p => p.enabled);
    const overseas = enabled.some(p => p.id === "yfinance");
    const mode = enabled.length === data.ohlcv.length ? "mixed" : overseas && enabled.length === 1 ?
      "overseas" : !overseas && enabled.length === data.ohlcv.length - 1 ? "domestic" : "custom";
    for (const b of document.querySelectorAll("[data-source-mode]"))
      b.setAttribute("aria-pressed", String(mode === b.dataset.sourceMode));
    if ($("quote-mode-state")) $("quote-mode-state").textContent =
      (mode === "custom" ? "自定义 · " : "") + "已启用 " + enabled.length + " 个日线源";
    fundBox.innerHTML = renderRows(data.fundamental);
  } catch {
    // ignore transient failure
  }
}

async function toggleDataProvider(kind, id, enabled) {
  const statusEl = $("quant-status");
  try {
    const res = await fetch(`/api/data/providers/${encodeURIComponent(kind)}/${encodeURIComponent(id)}/toggle`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "数据源切换失败");
    await loadProviders();
    if (statusEl) {
      statusEl.textContent = `数据源「${data.provider?.label || id}」已${enabled ? "启用" : "停用"}`;
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `数据源切换失败: ${err.message}`;
  }
}

async function syncFundamentals() {
  const btn = $("btn-fund-sync");
  const statusEl = $("quant-status");
  const pool_id = $("quant-pool")?.value || "all_local";
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = "⏳ 拉取基本面...";
  try {
    const res = await fetch("/api/quant/fundamentals/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pool_id, force_refresh: true }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "同步基本面失败");
    if (statusEl) {
      statusEl.textContent = `基本面同步完成：${data.pool_label} 共 ${data.requested} 标（新同步 ${data.fetched}，耗时 ${data.elapsed_ms} ms，库内共 ${data.stats?.total_symbols ?? "--"} 标）`;
    }
    await Promise.all([loadStorageStats(), loadProviders(), runConditionScreen()]);
  } catch (err) {
    if (statusEl) statusEl.textContent = `基本面同步失败: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "同步基本面";
  }
}

async function rebuildParquetStore() {
  const btn = $("btn-parquet-rebuild");
  const statusEl = $("quant-status");
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = "⏳ 压缩中...";
  try {
    const res = await fetch("/api/quant/parquet/rebuild", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Parquet 重建失败");
    const r = data.rebuild || {};
    if (statusEl) {
      statusEl.textContent = `Parquet 列式库已更新：${r.symbols ?? "--"} 只标的 / ${r.rows ?? "--"} 行，体积 ${r.parquet_kb ?? "--"} KB (原 CSV ${r.csv_kb ?? "--"} KB，压缩比 ${r.compression_ratio ?? "--"}x，耗时 ${r.elapsed_ms ?? "--"} ms)`;
    }
    await loadStorageStats();
  } catch (err) {
    if (statusEl) statusEl.textContent = `Parquet 更新失败: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "🗜️ 刷新 Parquet";
  }
}

function resetConditionFilters() {
  state.activeCondPreset = null;
  document.querySelectorAll(".cond-preset-btn").forEach((b) => b.classList.remove("active"));
  if ($("cond-asset")) $("cond-asset").value = "all";
  if ($("cond-sort")) $("cond-sort").value = "signal_score";
  if ($("cond-min-vol")) $("cond-min-vol").value = "";
  if ($("cond-max-ret5")) $("cond-max-ret5").value = "";
  if ($("cond-min-rsi")) $("cond-min-rsi").value = "";
  if ($("cond-max-rsi")) $("cond-max-rsi").value = "";
  if ($("cond-max-vol")) $("cond-max-vol").value = "";
  if ($("cond-min-amt")) $("cond-min-amt").value = "";
  if ($("cond-max-pe")) $("cond-max-pe").value = "";
  if ($("cond-max-pb")) $("cond-max-pb").value = "";
  if ($("cond-min-roe")) $("cond-min-roe").value = "";
  if ($("cond-min-profit")) $("cond-min-profit").value = "";
  if ($("cond-min-cap")) $("cond-min-cap").value = "";
  if ($("cond-ma-bull")) $("cond-ma-bull").checked = false;
  if ($("cond-breakout")) $("cond-breakout").checked = false;
  if ($("cond-macd")) $("cond-macd").checked = false;
  if ($("cond-exclude-risk")) $("cond-exclude-risk").checked = false;
  if ($("cond-exclude-watch")) $("cond-exclude-watch").checked = false;
}

function applyConditionPreset(presetKey) {
  const cfg = COND_PRESET_MAP[presetKey];
  if (!cfg) return;
  resetConditionFilters();
  state.activeCondPreset = presetKey;
  document.querySelectorAll(".cond-preset-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.preset === presetKey);
  });
  if ($("cond-asset")) $("cond-asset").value = cfg.asset;
  if ($("cond-sort")) $("cond-sort").value = cfg.sortBy;
  if ($("cond-min-vol")) $("cond-min-vol").value = cfg.minVol;
  if ($("cond-max-ret5")) $("cond-max-ret5").value = cfg.maxRet5;
  if ($("cond-min-rsi")) $("cond-min-rsi").value = cfg.minRsi;
  if ($("cond-max-rsi")) $("cond-max-rsi").value = cfg.maxRsi;
  if ($("cond-max-vol")) $("cond-max-vol").value = cfg.maxVol;
  if ($("cond-min-amt")) $("cond-min-amt").value = cfg.minAmt;
  if ($("cond-max-pe")) $("cond-max-pe").value = cfg.maxPe ?? "";
  if ($("cond-max-pb")) $("cond-max-pb").value = cfg.maxPb ?? "";
  if ($("cond-min-roe")) $("cond-min-roe").value = cfg.minRoe ?? "";
  if ($("cond-min-profit")) $("cond-min-profit").value = cfg.minProfit ?? "";
  if ($("cond-min-cap")) $("cond-min-cap").value = cfg.minCap ?? "";
  if ($("cond-ma-bull")) $("cond-ma-bull").checked = Boolean(cfg.maBull);
  if ($("cond-breakout")) $("cond-breakout").checked = Boolean(cfg.breakout);
  if ($("cond-macd")) $("cond-macd").checked = Boolean(cfg.macd);
  if ($("cond-exclude-risk")) $("cond-exclude-risk").checked = Boolean(cfg.excludeRisk);
  runConditionScreen();
}

function conditionCriteria() {
  const sortBy = $("cond-sort")?.value || "signal_score";
  const presetCfg = state.activeCondPreset ? COND_PRESET_MAP[state.activeCondPreset] : null;
  const sortAsc = presetCfg && presetCfg.sortBy === sortBy ? Boolean(presetCfg.sortAsc) : false;
  return {
    pool_id: $("cond-pool")?.value || "all_local",
    preset: state.activeCondPreset,
    asset_type: $("cond-asset")?.value || "all",
    ma_bull: Boolean($("cond-ma-bull")?.checked),
    breakout_20d: Boolean($("cond-breakout")?.checked),
    macd_golden: Boolean($("cond-macd")?.checked),
    min_vol_ratio: _readNumOrNull("cond-min-vol"),
    max_ret_5d: _readNumOrNull("cond-max-ret5"),
    min_rsi: _readNumOrNull("cond-min-rsi"),
    max_rsi: _readNumOrNull("cond-max-rsi"),
    max_ann_vol: _readNumOrNull("cond-max-vol"),
    min_amount_yi: _readNumOrNull("cond-min-amt"),
    max_pe: _readNumOrNull("cond-max-pe"),
    max_pb: _readNumOrNull("cond-max-pb"),
    min_roe: _readNumOrNull("cond-min-roe"),
    min_profit_yoy: _readNumOrNull("cond-min-profit"),
    min_mkt_cap_yi: _readNumOrNull("cond-min-cap"),
    exclude_risk_flags: Boolean($("cond-exclude-risk")?.checked),
    exclude_watchlist: Boolean($("cond-exclude-watch")?.checked),
    sort_by: sortBy,
    sort_asc: sortAsc,
    limit: 30,
  };
}

function drawConditionScreen(data) {
    const badge=$("cond-speed-badge"), tbody=$("cond-picks-body");
    if (badge) {
      badge.textContent = `${data.engine} · ${data.elapsed_ms} ms · 扫描 ${data.scanned_count} 标命中 ${data.matched_count} 标`;
    }
    const items = data.items || [];
    tbody.innerHTML = items.length
      ? items
          .map((p) => {
            const tags = [
              p.ma_bull_align ? `<span class="cond-tag bull">均线多头</span>` : "",
              p.breakout_20d ? `<span class="cond-tag breakout">20日新高</span>` : "",
              p.macd_golden ? `<span class="cond-tag macd">MACD多头</span>` : "",
            ]
              .filter(Boolean)
              .join("") || `<span class="muted">震荡/整固</span>`;

            let fundHtml = `<span class="muted">${escapeHtml(p.industry || (p.is_etf ? "ETF指数基金" : "未同步基本面"))}</span>`;
            if (!p.is_etf && (p.pe_ttm !== null || p.pb !== null || p.roe_pct !== null)) {
              const peTxt = p.pe_ttm !== null ? `PE ${p.pe_ttm}` : "PE --";
              const pbTxt = p.pb !== null ? `PB ${p.pb}` : "PB --";
              const roeTxt = p.roe_pct !== null ? `ROE ${p.roe_pct}%` : "";
              const capTxt = p.mkt_cap_yi !== null ? `${p.mkt_cap_yi}亿` : "";
              const riskPills = (p.risk_flags || [])
                .map((f) => `<span class="fund-tag risk">⚠ ${escapeHtml(f)}</span>`)
                .join("");
              const goodPills = (p.positive_tags || [])
                .slice(0, 2)
                .map((f) => `<span class="fund-tag good">${escapeHtml(f)}</span>`)
                .join("");
              fundHtml = `<div class="fund-meta-line">${escapeHtml([peTxt, pbTxt, roeTxt, capTxt].filter(Boolean).join(" · "))}</div><div>${riskPills}${goodPills}</div>`;
            }

            const scoreSub = p.quality_score !== null ? `<div class="muted" style="font-size:10px;">质 ${p.quality_score}</div>` : "";
            return `<tr>
              <td>#${p.rank}</td>
              <td><b>${escapeHtml(p.name)}</b><br><span class="muted">${escapeHtml(p.canonical_key)} · ${escapeHtml(p.type)}</span></td>
              <td>${p.last_close}<br><span class="${(p.pct_1d_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(p.pct_1d_pct)}</span></td>
              <td><span class="${(p.ret_5d_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(p.ret_5d_pct)}</span><br><span class="muted">${fmtPct(p.ret_20d_pct)}</span></td>
              <td>${fundHtml}</td>
              <td>${tags}</td>
              <td><b>${p.vol_ratio_5d ?? "--"}x</b><br><span class="muted">RSI ${p.rsi_14 ?? "--"}</span></td>
              <td>${p.avg_amount_5d_yi ?? "--"}亿<br><span class="muted">${p.ann_vol_20d_pct ?? "--"}%</span></td>
              <td><b>${p.signal_score}</b>${scoreSub}</td>
              <td style="white-space:nowrap;">
                <button class="btn btn-secondary btn-xs btn-add-watch ${isInWatchlist(p.canonical_key) ? "btn-watch-active" : ""}" data-symbol="${escapeHtml(p.canonical_key)}" data-name="${escapeHtml(p.name)}" type="button">${isInWatchlist(p.canonical_key) ? "★ 已自选" : "☆ 自选"}</button>
                <button class="btn btn-secondary btn-xs btn-send-workbench" data-symbol="${escapeHtml(p.canonical_key)}" type="button">送入工作台 →</button>
              </td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="10" class="muted">当前条件组合暂无命中标的，可点上方「📊 同步基本面」或放宽筛选阈值后重试。</td></tr>`;
}

function setRdBusyUi(isBusy, activeMode = "rd") {
  state.rdBusy = isBusy;
  const rdBtn = $("btn-rd-run");
  const dailyBtn = $("btn-daily-evolve");
  const stopBtn = $("btn-rd-stop");
  if (rdBtn) {
    rdBtn.disabled = isBusy;
    rdBtn.textContent = isBusy && activeMode === "rd" ? "⏳ RD-Agent 进化中..." : "🧬 启动 RD-Agent 自动进化";
  }
  if (dailyBtn) {
    dailyBtn.disabled = isBusy;
    dailyBtn.textContent = isBusy && activeMode === "daily" ? "⏳ 每日复盘进化中..." : "🌙 每日一键复盘与进化";
  }
  if (stopBtn) {
    stopBtn.classList.toggle("hidden", !isBusy);
  }
}

async function consumeRdSseStream(res, handler) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  const flushChunks = (chunks) => {
    for (const chunk of chunks) {
      const line = chunk.split("\n").find((l) => l.startsWith("data: "));
      if (!line) continue;
      try {
        handler(JSON.parse(line.slice(6)));
      } catch {
        // ignore partial frames
      }
    }
  };
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const chunks = buffer.split("\n\n");
    buffer = chunks.pop() || "";
    flushChunks(chunks);
  }
  buffer += decoder.decode();
  if (buffer.trim()) flushChunks(buffer.split("\n\n"));
}

async function runRdEvolution() {
  if (state.rdBusy) {
    await showNoticeModal("当前已有进化任务正在运行，请先点击「⏹ 停止进化」或等待完成。", {
      title: "进化任务进行中",
      type: "warn",
    });
    return;
  }
  const statusEl = $("quant-status");
  const logEl = $("rd-log");
  const pool_id = $("quant-pool").value;
  const rounds = Number($("rd-rounds").value || 2);
  const llm_model = $("rd-model").value;
  const rebalance_days = Number($("quant-horizon").value || 5);
  const focus_note = $("rd-focus").value.trim();

  const controller = new AbortController();
  state.rdAbort = controller;
  setRdBusyUi(true, "rd");
  statusEl.textContent = `正在启动 ${llm_model} 进行 ${rounds} 轮因子自动研发...`;
  logEl.innerHTML = "";

  const appendLog = (html, cls = "") => {
    logEl.insertAdjacentHTML("beforeend", `<div class="rd-step ${cls}">${html}</div>`);
    logEl.scrollTop = logEl.scrollHeight;
  };

  try {
    const res = await fetch("/api/quant/rd/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pool_id, rounds, llm_model, rebalance_days, focus_note }),
      signal: controller.signal,
    });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);

    await consumeRdSseStream(res, (ev) => {
      if (ev.type === "rd_started") {
        appendLog(`🚀 启动 RD-Agent：资产池 <b>${escapeHtml(ev.pool_label)}</b> · 模型 <code>${escapeHtml(ev.llm_model)}</code> · 计划 ${ev.rounds} 轮`);
      } else if (ev.type === "rd_status") {
        appendLog(`⏳ ${escapeHtml(ev.message)}`);
        statusEl.textContent = ev.message;
      } else if (ev.type === "rd_round_start") {
        appendLog(`🔄 开始第 <b>${ev.round}/${ev.total_rounds}</b> 轮因子研发...`);
        statusEl.textContent = `RD-Agent 第 ${ev.round}/${ev.total_rounds} 轮研发中...`;
      } else if (ev.type === "rd_hypothesis") {
        appendLog(`💡 <b>[${escapeHtml(ev.name)}] ${escapeHtml(ev.title)}</b><br><span class="muted">${escapeHtml(ev.hypothesis)}</span>`);
      } else if (ev.type === "rd_code") {
        appendLog(`<details><summary>生成 Python 因子代码（点击展开）</summary><pre class="factor-code-pre">${escapeHtml(ev.code)}</pre></details>`);
      } else if (ev.type === "rd_repair") {
        appendLog(`🛠️ 第 ${ev.attempt} 次自动修复中：${escapeHtml(ev.error)}`, "warn");
      } else if (ev.type === "rd_decision") {
        const cls = ev.decision === "active" ? "ok" : ev.decision === "candidate" ? "warn" : "err";
        appendLog(`⚖️ 评估结果 <b>${escapeHtml(ev.decision.toUpperCase())}</b>：${escapeHtml(ev.feedback)}`, cls);
        loadFactorLibrary();
      } else if (ev.type === "rd_done") {
        appendLog(`✅ 进化结束：共测试 ${ev.rounds} 轮，新晋升活跃因子 <b>${ev.promoted_count}</b> 个。正在刷新多因子选股榜...`, "ok");
        statusEl.textContent = `RD-Agent 进化完成（新晋升 ${ev.promoted_count} 个活跃因子）`;
        loadFactorLibrary();
        runQuantScreen();
      } else if (ev.type === "rd_error") {
        appendLog(`❌ ${escapeHtml(ev.message)}`, "err");
        statusEl.textContent = `RD-Agent 出错: ${ev.message}`;
      }
    });
  } catch (err) {
    if (err?.name === "AbortError") {
      appendLog("⏹ 已手动停止当前 RD-Agent 进化任务。", "warn");
      statusEl.textContent = "已手动停止 RD-Agent 进化";
    } else {
      appendLog(`❌ 连接异常: ${escapeHtml(err.message)}`, "err");
      statusEl.textContent = `RD-Agent 失败: ${err.message}`;
    }
  } finally {
    if (state.rdAbort === controller) {
      state.rdAbort = null;
    }
    setRdBusyUi(false);
  }
}

async function runDailyEvolve() {
  if (state.rdBusy) {
    await showNoticeModal("当前已有进化任务正在运行，请先点击「⏹ 停止进化」或等待完成。", {
      title: "进化任务进行中",
      type: "warn",
    });
    return;
  }
  const statusEl = $("quant-status");
  const logEl = $("rd-log");
  const pool_id = $("quant-pool").value;
  const llm_model = $("rd-model").value;
  const rebalance_days = Number($("quant-horizon").value || 5);

  const controller = new AbortController();
  state.rdAbort = controller;
  setRdBusyUi(true, "daily");
  statusEl.textContent = "正在执行每日闭环：到期结算 → 锁定五维预测 → 收盘审计与因子验证...";
  logEl.innerHTML = "";

  const appendLog = (html, cls = "") => {
    logEl.insertAdjacentHTML("beforeend", `<div class="rd-step ${cls}">${html}</div>`);
    logEl.scrollTop = logEl.scrollHeight;
  };

  try {
    const res = await fetch("/api/quant/daily/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pool_id, llm_model, rebalance_days, use_ai: Boolean($("daily-ai")?.checked) }),
      signal: controller.signal,
    });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);

    await consumeRdSseStream(res, (ev) => {
      if (ev.type === "daily_started") {
        appendLog(`🌙 启动每日一键闭环：<b>${escapeHtml(ev.pool_label)}</b>`);
      } else if (ev.type === "rd_status") {
        appendLog(`⏳ ${escapeHtml(ev.message)}`);
        statusEl.textContent = ev.message;
      } else if (ev.type === "daily_settle") {
        const wr = ev.win_rate_pct === null || ev.win_rate_pct === undefined ? "暂无" : `${ev.win_rate_pct}%`;
        appendLog(`🎯 到期预测结算：新结算 <b>${ev.settled_count}</b> 条，暂未结算 ${ev.skipped_count} 条，累计胜率 <b>${wr}</b>，错题 ${ev.mistakes_count} 条`, "ok");
      } else if (ev.type === "daily_sync") {
        appendLog(`📥 收盘行情强制同步：加载 <b>${ev.loaded}/${ev.requested}</b> 只，最新日期 <b>${ev.latest_date || "--"}</b>`, "ok");
      } else if (ev.type === "rd_round_start") {
        appendLog(`🔄 启动今日因子验证...`);
      } else if (ev.type === "rd_hypothesis") {
        appendLog(`💡 <b>[${escapeHtml(ev.name)}] ${escapeHtml(ev.title)}</b><br><span class="muted">${escapeHtml(ev.hypothesis)}</span>`);
      } else if (ev.type === "rd_code") {
        appendLog(`<details><summary>生成 Python 因子代码（点击展开）</summary><pre class="factor-code-pre">${escapeHtml(ev.code)}</pre></details>`);
      } else if (ev.type === "rd_repair") {
        appendLog(`🛠️ 第 ${ev.attempt} 次自动修复中：${escapeHtml(ev.error)}`, "warn");
      } else if (ev.type === "rd_decision") {
        const cls = ev.decision === "active" ? "ok" : ev.decision === "candidate" ? "warn" : "err";
        appendLog(`⚖️ 今日因子评估 <b>${escapeHtml(ev.decision.toUpperCase())}</b>：${escapeHtml(ev.feedback)}`, cls);
      } else if (ev.type === "daily_done") {
        appendLog(`✅ 每日复盘与进化闭环完成！正在刷新选股榜与复盘看板...`, "ok");
        statusEl.textContent = "每日复盘与进化完成";
        loadReviewDashboard();
        loadFactorLibrary();
        loadEvolutionHub();
        loadMetaOverview();
        runQuantScreen();
      } else if (ev.type === "rd_error") {
        appendLog(`❌ ${escapeHtml(ev.message)}`, "err");
        statusEl.textContent = `每日进化出错: ${ev.message}`;
      }
    });
  } catch (err) {
    if (err?.name === "AbortError") {
      appendLog("⏹ 已手动停止当前每日复盘进化任务。", "warn");
      statusEl.textContent = "已手动停止每日复盘进化";
    } else {
      appendLog(`❌ 连接异常: ${escapeHtml(err.message)}`, "err");
      statusEl.textContent = `每日进化失败: ${err.message}`;
    }
  } finally {
    if (state.rdAbort === controller) {
      state.rdAbort = null;
    }
    setRdBusyUi(false);
  }
}

/* ---------- Phase 5: Paper Trading, Hard Risk Gateway & Monitor Center ---------- */

function ensurePaperChart() {
  const el = $("paper-nav-chart");
  if (!el) return null;
  if (!state.paperChart) {
    state.paperChart = window.echarts.init(el);
  }
  return state.paperChart;
}

function renderPaperNavChart(navRows) {
  if (inactivePanel("paper")) return;
  const chart = ensurePaperChart();
  if (!chart || !navRows?.length) return;
  chart.setOption(
    {
      backgroundColor: "transparent",
      animation: false,
      tooltip: {
        trigger: "axis",
        backgroundColor: "rgba(15, 14, 13,0.95)",
        borderColor: "rgba(216,179,106,0.45)",
        textStyle: { color: "#edf0f5", fontSize: 12 },
      },
      grid: { left: 64, right: 20, top: 24, bottom: 26 },
      xAxis: {
        type: "category",
        data: navRows.map((r) => r.nav_date),
        axisLine: { lineStyle: { color: "rgba(255,255,255,0.12)" } },
        axisLabel: { color: "#8a92a0", fontSize: 11 },
      },
      yAxis: {
        scale: true,
        splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
        axisLabel: { color: "#8a92a0", fontSize: 11 },
      },
      series: [
        {
          name: "账户总权益(元)",
          type: "line",
          smooth: true,
          showSymbol: true,
          symbolSize: 6,
          data: navRows.map((r) => r.total_equity),
          lineStyle: { width: 2.2, color: "#d8b36a" },
          itemStyle: { color: "#f2d594" },
          areaStyle: { color: "rgba(216,179,106,0.14)" },
        },
      ],
    },
    true,
  );
}

function renderPaperAudit(rows = []) {
  const box = $("paper-audit");
  if (!box) return;
  box.hidden = !rows.length;
  $("paper-audit-rows").innerHTML = rows.map((row) => {
    const outcome = row.dry_run ? "预览" : row.executed == null ? "执行结果待核实"
      : `成交 ${row.executed} 笔 · 拒绝 ${row.blocked} 笔`;
    const reason = row.allow_buy ? "通过买入校验" : row.reasons.join(" · ");
    const factors = Object.entries(row.factor_weights_pct || {}).sort((a,b) => b[1]-a[1])
      .map(([key, value]) => escapeHtml(key) + " " + (value == null ? "—" : Number(value) + "%")).join(" · ");
    const method = row.weight_method === "lgbm-importance" ? "模型特征重要性"
      : ["adaptive-icir-v2","adaptive-icir-v3"].includes(row.weight_method) ? "动态因子权重" : "因子权重";
    const label = `#${row.id} · ${row.created_at.slice(0, 19).replace("T", " ")} · ${row.model_type} · ${row.pool_id} · ${row.grade || "未评级"} · ${outcome}`;
    return `<div style="margin-top:8px"><b>${escapeHtml(label)}</b><div class="muted">${escapeHtml(reason)} · ${escapeHtml(row.version)}</div>
      ${row.portfolio_risk ? `<details><summary>查看当时的组合风控</summary>${portfolioRiskHtml(row.portfolio_risk)}</details>` : ""}
      ${factors ? `<details><summary>${method}</summary><div class="muted">${factors}</div></details>` : ""}</div>`;
  }).join("");
}

function performanceHtml(report) {
  if (!report) return "";
  const t = report.total;
  const money = n => "¥" + Number(n).toLocaleString("zh-CN", {minimumFractionDigits:2, maximumFractionDigits:2});
  const labels = {...labNames, manual:"手动买入", unlinked:"自动买入 · 未关联"};
  const rows = (items, source) => items.map(r =>
    `<tr><td>${escapeHtml(source && Object.hasOwn(labels,r.key) ? labels[r.key] : r.key)}</td>
      <td>${money(r.realized)}</td><td>${money(r.unrealized)}</td><td>${money(r.cost)}</td>
      <td>${money(r.net)}</td><td>${Number(r.contribution_pp).toFixed(4)}</td></tr>`).join("");
  const table = (items, source) => `<div class="lab-grid"><table>
    <thead><tr><th>${source ? "买入来源" : "标的"}</th><th>已实现</th><th>浮动</th><th>已含成本</th><th>净盈亏</th><th>贡献（百分点）</th></tr></thead>
    <tbody>${rows(items,source)}</tbody></table></div>`;
  return `<div class="budget-head"><strong>组合收益归因 · 自账户起始</strong>
    ${report.reconciled ? "<span>与账户净值一致</span>" : `<span class="budget-warnings">待核对 · 差额 ${money(report.difference)} ${escapeHtml((report.unmatched || []).join("、"))}</span>`}</div>
    <div class="budget-stats"><div>价格盈亏<b>${money(t.price_pnl)}</b></div><div>佣金<b>${money(t.commission)}</b></div>
      <div>印花税<b>${money(t.tax)}</b></div><div>滑点<b>${money(t.slippage)}</b></div><div>净盈亏<b>${money(t.net)}</b></div></div>
    ${report.sources.length ? table(report.sources, true) + `<details><summary>逐股贡献 · ${report.symbols.length} 只</summary>${table(report.symbols,false)}</details>
    <div class="muted">卖出按各买入来源的剩余股数比例分摊。净盈亏已扣交易成本，贡献以初始资金为分母。</div>` : "暂无已成交委托"}`;
}

function renderPaperSnapshot(snap) {
  if (!snap) return;
  if (state.paperSnapshot && state.paperSnapshot.account?.id !== snap.account?.id) {
    $("p-trim-excess").checked = false;
    $("paper-auto-plan").textContent = "已切换账户，请重新预览调仓方案。";
    $("paper-status").textContent = "";
  }
  state.paperSnapshot = snap;
  renderPaperAudit(snap.recent_rebalances);
  const acc = snap.account || {};
  const sum = snap.summary || {};

  $("p-equity").textContent = `¥${Number(sum.total_equity || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  $("p-cash-mv").textContent = `¥${Number(sum.cash || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 })} / ¥${Number(sum.market_value || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}`;

  const pnlEl = $("p-pnl");
  pnlEl.textContent = `${fmtPct(sum.total_return_pct)} / ¥${Number(sum.unrealized_pnl || 0).toFixed(0)}`;
  pnlEl.className = `kpi-val ${(sum.total_return_pct || 0) >= 0 ? "up" : "down"}`;

  $("p-dd-risk").textContent = `${sum.position_pct ?? 0}% / ${sum.max_drawdown_pct ?? 0}%`;

  if ($("p-max-single")) $("p-max-single").value = acc.max_single_pct ?? 30;
  if ($("p-max-total")) $("p-max-total").value = acc.max_total_pct ?? 85;
  if ($("p-def-stop")) $("p-def-stop").value = acc.default_stop_loss_pct ?? 8;
  $("p-max-industry").value = acc.max_industry_pct ?? 30;
  $("p-dd-pause").value = acc.drawdown_pause_pct ?? 10;
  $("p-vol-target").value = acc.target_vol_pct ?? 18;
  $("p-cost-cap").value = acc.max_roundtrip_bps ?? 35;
  const perf = $("paper-performance");
  const content = performanceHtml(snap.performance);
  if (perf.dataset.account !== String(acc.id) || perf.renderedContent !== content) {
    const expanded = perf.dataset.account === String(acc.id) && perf.querySelector("details")?.open;
    perf.innerHTML = content;
    if (expanded && perf.querySelector("details")) perf.querySelector("details").open = true;
    perf.dataset.account = String(acc.id);
    perf.renderedContent = content;
  }

  renderPaperNavChart(snap.nav_history || []);

  const posSumBar = $("paper-pos-summary-bar");
  const posHead = $("paper-positions-head");
  const posBody = $("paper-positions-body");
  const rawPositions = snap.positions || [];
  const rawClosed = snap.closed_positions || [];
  const rawLedger = snap.symbol_pnl_ledger || [];
  const viewMode = state.paperPosView || "holding";

  if ($("p-cnt-holding")) $("p-cnt-holding").textContent = String(rawPositions.length);
  if ($("p-cnt-closed")) $("p-cnt-closed").textContent = String(rawClosed.length);
  if ($("p-cnt-all")) $("p-cnt-all").textContent = String(rawLedger.length);
  document.querySelectorAll("#paper-pos-tabs .paper-view-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === viewMode);
    if (b.dataset.view === viewMode) {
      b.style.borderColor = "rgba(216,179,106,0.75)";
      b.style.color = "#f2d594";
      b.style.background = "rgba(216,179,106,0.16)";
    } else {
      b.style.borderColor = "";
      b.style.color = "";
      b.style.background = "";
    }
  });

  if (posSumBar) {
    const costTot = Number(sum.total_cost_value || 0);
    const mvTot = Number(sum.market_value || 0);
    const winAmt = Number(sum.total_profit_amount || 0);
    const lossAmt = Number(sum.total_loss_amount || 0);
    const netAmt = Number(sum.unrealized_pnl || 0);
    const realizedTot = Number(sum.realized_pnl || 0);
    const closedCnt = Number(sum.closed_positions_count || rawClosed.length || 0);
    const closedWin = Number(sum.closed_win_count || 0);
    const closedLoss = Number(sum.closed_loss_count || 0);
    const holdRetPct = Number(sum.holding_return_pct || 0);
    const winCnt = Number(sum.win_positions_count || 0);
    const lossCnt = Number(sum.loss_positions_count || 0);
    const rrTxt =
      sum.profit_loss_pct_ratio !== null && sum.profit_loss_pct_ratio !== undefined
        ? `${sum.profit_loss_pct_ratio} : 1`
        : lossAmt === 0 && winAmt > 0
          ? "全胜 (暂无亏损)"
          : "--";
    const rrAmtSub =
      sum.profit_loss_ratio !== null && sum.profit_loss_ratio !== undefined
        ? `金额盈亏比 ${sum.profit_loss_ratio}:1`
        : "盈亏均幅比";
    const planRrTxt =
      sum.avg_planned_rr !== null && sum.avg_planned_rr !== undefined ? `计划均盈亏比 ${sum.avg_planned_rr}:1` : "";
    const netCls = netAmt >= 0 ? "up" : "down";
    const realCls = realizedTot >= 0 ? "up" : "down";
    posSumBar.innerHTML =
      `<div class="paper-pos-stat"><div class="muted">投入总成本 → 当前市值</div><b>¥${costTot.toLocaleString("zh-CN", { maximumFractionDigits: 0 })} → ¥${mvTot.toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</b></div>` +
      `<div class="paper-pos-stat"><div class="muted">当前持仓浮盈亏 (盈${winCnt}/亏${lossCnt})</div><b class="${netCls}">${netAmt >= 0 ? "+" : ""}¥${netAmt.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${fmtPct(holdRetPct)})</b></div>` +
      `<div class="paper-pos-stat"><div class="muted">已落袋实盈亏 (清仓${closedCnt}只 · 胜${closedWin}/负${closedLoss})</div><b class="${realCls}">${realizedTot >= 0 ? "+" : ""}¥${realizedTot.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</b></div>` +
      `<div class="paper-pos-stat"><div class="muted">持仓盈额 / 亏额</div><b><span class="up">+¥${winAmt.toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</span> / <span class="down">-¥${lossAmt.toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</span></b></div>` +
      `<div class="paper-pos-stat"><div class="muted">${rrAmtSub}${planRrTxt ? ` · ${planRrTxt}` : ""}</div><b style="color:var(--gold-bright);">${rrTxt}</b></div>`;
  }

  const sortMode = $("paper-pos-sort")?.value || "pnl_desc";
  if (posBody && viewMode !== "holding") {
    if (posHead) {
      posHead.innerHTML = `<tr>
        <th>标的 / 状态</th>
        <th>买均价 → 卖均价</th>
        <th>累计买入 → 卖出回收</th>
        <th>已落袋实盈亏</th>
        <th>${viewMode === "all" ? "当前浮盈亏 / 历史总盈亏" : "收益率与交易税费"}</th>
        <th>交易笔数 / 起止日期</th>
        <th>操作</th>
      </tr>`;
    }
    const srcList = viewMode === "closed" ? rawClosed : rawLedger;
    const sortedList = [...srcList].sort((a, b) => {
      const pa = viewMode === "closed" ? Number(a.realized_pnl || 0) : Number(a.total_pnl || 0);
      const pb = viewMode === "closed" ? Number(b.realized_pnl || 0) : Number(b.total_pnl || 0);
      if (sortMode === "pnl_asc") return pa - pb;
      if (sortMode === "pct_desc") return Number(b.return_pct || 0) - Number(a.return_pct || 0);
      if (sortMode === "mv_desc") return Number(b.total_buy_amount || 0) - Number(a.total_buy_amount || 0);
      return pb - pa;
    });
    const maxAbsL = Math.max(
      1,
      ...sortedList.map((x) => Math.abs(Number(viewMode === "closed" ? x.realized_pnl : x.total_pnl) || 0)),
    );
    posBody.innerHTML = sortedList.length
      ? sortedList
          .map((item) => {
            const dec = Number(item.price_decimals ?? 2);
            const rPnl = Number(item.realized_pnl || 0);
            const uPnl = Number(item.unrealized_pnl || 0);
            const tPnl = Number(item.total_pnl || 0);
            const mainPnl = viewMode === "closed" ? rPnl : tPnl;
            const rCls = rPnl >= 0 ? "up" : "down";
            const tCls = tPnl >= 0 ? "up" : "down";
            const uCls = uPnl >= 0 ? "up" : "down";
            const barPct = Math.max(4, Math.min(100, Math.round((Math.abs(mainPnl) / maxAbsL) * 100)));
            const barColor = mainPnl >= 0 ? "#f23645" : "#10b981";
            const fmtMoney = (v) =>
              `${v >= 0 ? "+" : "-"}¥${Math.abs(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
            const statusPill =
              item.status === "holding"
                ? `<span class="badge-pill badge-active" style="font-size:10px;">持仓 ${item.holding_qty}股</span>`
                : `<span class="badge-pill badge-rejected" style="font-size:10px;">已清仓 (0股)</span>`;
            const buyAmtStr = Number(item.total_buy_amount || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 });
            const sellAmtStr = Number(item.total_sell_amount || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 });
            const sellPxTxt = item.avg_sell_price != null ? `¥${Number(item.avg_sell_price).toFixed(dec)}` : "未卖出";
            const col5Html =
              viewMode === "all"
                ? `<div>浮盈 <span class="${uCls}">${fmtMoney(uPnl)}</span></div>
                   <div class="${tCls}" style="font-weight:700;">总计 ${fmtMoney(tPnl)} (${fmtPct(item.return_pct)})</div>
                   <div class="pnl-mini-bar"><div class="pnl-mini-fill" style="width:${barPct}%;background:${barColor};"></div></div>`
                : `<div class="${rCls}" style="font-weight:700;">${fmtPct(item.return_pct)}</div>
                   <div class="muted" style="font-size:11px;">含佣金/印花税 ¥${Number(item.total_fees || 0).toFixed(2)}</div>`;
            return `<tr>
              <td>
                <button class="btn-link btn-paper-open" data-symbol="${escapeHtml(item.canonical_key)}" type="button" style="font-weight:700;padding:0;text-align:left;">${escapeHtml(item.name)}</button>
                <div class="muted">${escapeHtml(item.canonical_key)} ${statusPill}</div>
              </td>
              <td>
                <div>买均 <b>¥${Number(item.avg_buy_price || 0).toFixed(dec)}</b></div>
                <div class="muted">卖均 <b>${sellPxTxt}</b></div>
              </td>
              <td>
                <div>买花 <b>¥${buyAmtStr}</b> (${item.total_buy_qty}股)</div>
                <div class="muted">卖回 <b>¥${sellAmtStr}</b> (${item.total_sell_qty}股)</div>
              </td>
              <td>
                <div class="${rCls}" style="font-size:13px;font-weight:700;">${fmtMoney(rPnl)}</div>
                ${viewMode === "closed" ? `<div class="pnl-mini-bar"><div class="pnl-mini-fill" style="width:${barPct}%;background:${barColor};"></div></div>` : `<div class="muted" style="font-size:11px;">税费 ¥${Number(item.total_fees || 0).toFixed(2)}</div>`}
              </td>
              <td>${col5Html}</td>
              <td>
                <div>买 ${item.buy_count} 笔 / 卖 ${item.sell_count} 笔</div>
                <div class="muted" style="font-size:11px;">${escapeHtml(item.first_trade_date || "--")} → ${escapeHtml(item.last_trade_date || "--")}</div>
              </td>
              <td style="white-space:nowrap;">
                <button class="btn btn-secondary btn-xs btn-paper-open" data-symbol="${escapeHtml(item.canonical_key)}" type="button">复盘K线</button>
              </td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="7" class="muted">${viewMode === "closed" ? "当前尚无已全部卖完清仓的股票记录。" : "暂无历史交易盈亏台账。"}</td></tr>`;
  } else {
    if (posHead) {
      posHead.innerHTML = `<tr>
        <th>标的 / 仓位</th>
        <th>买入均价 → 现价</th>
        <th>投入成本 → 现市值</th>
        <th>赚 / 亏金额与比例</th>
        <th>计划盈亏比 / 止损止盈</th>
        <th>股数 / T+1可卖</th>
        <th>操作</th>
      </tr>`;
    }
  const positions = [...rawPositions].sort((a, b) => {
    if (sortMode === "pnl_asc") return Number(a.unrealized_pnl || 0) - Number(b.unrealized_pnl || 0);
    if (sortMode === "pct_desc") return Number(b.unrealized_pnl_pct || 0) - Number(a.unrealized_pnl_pct || 0);
    if (sortMode === "mv_desc") return Number(b.market_value || 0) - Number(a.market_value || 0);
    return Number(b.unrealized_pnl || 0) - Number(a.unrealized_pnl || 0);
  });

  if (posBody) {
    const maxAbsPnl = Math.max(1, ...positions.map((x) => Math.abs(Number(x.unrealized_pnl || 0))));
    posBody.innerHTML = positions.length
      ? positions
          .map((p) => {
            const dec = Number(p.price_decimals ?? 2);
            const pnlVal = Number(p.unrealized_pnl || 0);
            const pnlPct = Number(p.unrealized_pnl_pct || 0);
            const cls = pnlVal >= 0 ? "up" : "down";
            const sign = pnlVal >= 0 ? "+" : "-";
            const absPnlStr = Math.abs(pnlVal).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
            const diffPx = Number(p.price_diff ?? (Number(p.last_price) - Number(p.avg_cost)));
            const diffSign = diffPx >= 0 ? "+" : "";
            const costStr = Number(p.cost_value || (Number(p.total_qty) * Number(p.avg_cost))).toLocaleString("zh-CN", { maximumFractionDigits: 0 });
            const mvStr = Number(p.market_value || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 });
            const barPct = Math.max(4, Math.min(100, Math.round((Math.abs(pnlVal) / maxAbsPnl) * 100)));
            const barColor = pnlVal >= 0 ? "#f23645" : "#10b981";
            const rrBadge = p.planned_rr !== null && p.planned_rr !== undefined ? `<b style="color:var(--gold-bright);">${p.planned_rr} : 1</b>` : `<span class="muted">--</span>`;
            const slDist = p.risk_to_stop_pct !== null && p.risk_to_stop_pct !== undefined ? ` (${p.risk_to_stop_pct}%)` : "";
            const tpDist = p.reward_to_tp_pct !== null && p.reward_to_tp_pct !== undefined ? ` (+${p.reward_to_tp_pct}%)` : "";
            return `<tr>
              <td>
                <button class="btn-link btn-paper-open" data-symbol="${escapeHtml(p.canonical_key)}" type="button" style="font-weight:700;padding:0;text-align:left;">${escapeHtml(p.name)}</button>
                <div class="muted">${escapeHtml(p.canonical_key)} · 仓位 ${p.weight_pct}%</div>
                <div class="muted" style="font-size:11px;">建仓/加仓 ${escapeHtml(p.last_buy_date || "--")}</div>
              </td>
              <td>
                <div>买 <b>¥${Number(p.avg_cost).toFixed(dec)}</b> → 现 <b class="${cls}">¥${Number(p.last_price).toFixed(dec)}</b></div>
                <div class="${cls}" style="font-size:11px;">每股 ${diffSign}${diffPx.toFixed(dec)}</div>
              </td>
              <td>
                <div>花 <b>¥${costStr}</b></div>
                <div class="muted">现 <b>¥${mvStr}</b></div>
              </td>
              <td>
                <div class="${cls}" style="font-size:13px;font-weight:700;">${sign}¥${absPnlStr} (${fmtPct(pnlPct)})</div>
                <div class="pnl-mini-bar"><div class="pnl-mini-fill" style="width:${barPct}%;background:${barColor};"></div></div>
              </td>
              <td>
                <div>计划盈亏比 ${rrBadge}</div>
                <div style="font-size:11px;"><span class="down">损 ${p.stop_loss_price ?? "--"}${slDist}</span> / <span class="up">盈 ${p.take_profit_price ?? "--"}${tpDist}</span></div>
              </td>
              <td>
                <b>${p.total_qty} 股</b>
                <div class="muted" style="font-size:11px;">可卖 ${p.available_qty} / 今锁 ${p.locked_today_qty}</div>
              </td>
              <td style="white-space:nowrap;">
                <button class="btn btn-secondary btn-xs btn-paper-open" data-symbol="${escapeHtml(p.canonical_key)}" type="button">K线</button>
                <button class="btn btn-secondary btn-xs btn-paper-sell" data-symbol="${escapeHtml(p.canonical_key)}" data-qty="${p.available_qty}" type="button" ${p.available_qty > 0 ? "" : "disabled"}>${p.available_qty > 0 ? "卖出" : "T+1锁定"}</button>
              </td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="7" class="muted">当前暂无持仓，可在下方买入或从工作台点击「💼 模拟买入」。</td></tr>`;
  }
  }

  const ordBody = $("paper-orders-body");
  const orders = snap.orders || [];
  if (ordBody) {
    ordBody.innerHTML = orders.length
      ? orders
          .map((o) => {
            const sideLbl = o.side === "buy" ? `<span class="up">买入</span>` : `<span class="down">卖出</span>`;
            const riskCls = o.risk_status === "passed" ? "down" : "up";
            return `<tr>
              <td>${escapeHtml(String(o.created_at || "").slice(5, 16))}<br><b>${escapeHtml(o.name)}</b></td>
              <td>${sideLbl} ${o.qty}</td>
              <td>${Number(o.fill_price).toFixed(3)}<br><span class="muted">费 ¥${o.fee} / 税 ¥${o.tax}</span></td>
              <td><b class="${riskCls}">${o.risk_status === "passed" ? "通过 ✓" : "拦截 ✗"}</b><br><span class="muted">${escapeHtml(o.risk_note || "")}</span></td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="4" class="muted">暂无模拟成交记录。</td></tr>`;
  }
  window.nebulaUI?.refresh();
  maybeRenderDashboard();
}

async function loadPaperAccounts(selectId) {
  try {
    const res = await fetch("/api/paper/accounts");
    const data = await res.json();
    const accounts = data.accounts || [];
    const sel = $("paper-account-select");
    if (sel) {
      sel.innerHTML = accounts
        .map((a) => `<option value="${a.id}">${escapeHtml(a.name)} (#${a.id})</option>`)
        .join("");
      const targetId = selectId || state.paperAccountId || accounts[0]?.id;
      if (targetId) {
        state.paperAccountId = Number(targetId);
        sel.value = String(state.paperAccountId);
      }
    }
    if (state.paperAccountId && (selectId || data.active_snapshot?.account?.id !== state.paperAccountId)) {
      await loadPaperSnapshot(state.paperAccountId);
    } else if (data.active_snapshot) {
      renderPaperSnapshot(data.active_snapshot);
    }
  } catch {
    // ignore transient load error
  }
}

async function loadPaperSnapshot(accountId = state.paperAccountId) {
  if (!accountId) return;
  const res = await fetch(`/api/paper/accounts/${accountId}`);
  const data = await res.json();
  if (res.ok && accountId === state.paperAccountId) renderPaperSnapshot(data);
}

async function createNewPaperAccount() {
  const name = await showPromptModal(
    "请输入新模拟盘账户名称（初始模拟资金 ¥1,000,000）：",
    `策略验证账户 ${new Date().toLocaleDateString("zh-CN")}`,
    { title: "新建模拟盘账户" },
  );
  if (!name || !name.trim()) return;
  const res = await fetch("/api/paper/accounts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name: name.trim(), initial_cash: 1000000 }),
  });
  const data = await res.json();
  if (!res.ok) {
    await showNoticeModal(data.detail || "创建账户失败", { title: "创建失败", type: "err" });
    return;
  }
  await loadPaperAccounts(data.account?.id);
}

function portfolioRiskHtml(risk) {
  if (!risk) return "";
  const pct = n => n == null ? "—" : Number(n).toFixed(1) + "%";
  const before = risk.before_groups || {};
  const after = risk.projected_groups || {};
  const sectors = [...new Set([...Object.keys(before), ...Object.keys(after)])]
    .sort((a, b) => (after[b] || 0) - (after[a] || 0));
  const bars = sectors.map(name => {
    const value = Number(after[name] || 0);
    const size = Math.min(100, Math.max(0, value / risk.industry_limit_pct * 100));
    return `<div class="risk-sector${value > risk.industry_limit_pct ? " excess" : ""}">
      <span>${escapeHtml(name)}</span><span class="risk-meter"><i style="width:${size}%"></i></span>
      <span>${pct(before[name] || 0)} → ${pct(value)}</span></div>`;
  }).join("");
  const mode = risk.effective_mode === "active_rotation" ? "积极轮动" : "稳健缓冲";
  const warnings = [...(risk.unresolved || []), ...(risk.notes || []), ...(risk.skipped || [])];
  return `<section class="portfolio-budget">
    <div class="budget-head"><strong>${escapeHtml(risk.label)} · ${mode}</strong>
      <span>${risk.paused ? "回撤暂停买入" : risk.trim_requested ? "主动降险已选" : "主动降险关闭"}</span></div>
    <div class="budget-stats">
      <div>计划仓位<b>${pct(risk.before_pct)} → ${pct(risk.projected_pct)}</b></div>
      <div>动态上限<b>${risk.valid ? pct(risk.target_pct) : "待核验"}</b></div>
      <div>回撤 / 暂停线<b>${pct(risk.drawdown_pct)} / ${pct(risk.pause_pct)}</b></div>
      <div>池波动 / 预算<b>${pct(risk.ann_vol_pct)} / ${pct(risk.target_vol_pct)}</b></div>
    </div>
    <div class="muted">行情池 · ${escapeHtml(risk.pool_regime)} · 高于 20 日均线 ${pct(risk.above_ma20_pct)} · 单行业上限 ${pct(risk.industry_limit_pct)}</div>
    ${risk.max_roundtrip_bps != null ? `<div class="muted">自动买入往返上限 ${Number(risk.max_roundtrip_bps)} bp · 跳过 ${risk.cost_rejections?.length || 0} 笔 · 新买同价往返估费 ¥${Number(risk.estimated_roundtrip).toFixed(2)} · 计划卖出单边估费 ¥${Number(risk.estimated_sell_cost).toFixed(2)}</div>` : ""}
    ${bars}${warnings.length ? `<div class="budget-warnings">${warnings.map(escapeHtml).join(" · ")}</div>` : ""}
  </section>`;
}

function renderPaperAutoPlan(plan) {
  const box = $("paper-auto-plan");
  if (!box || !plan) return;
  const sells = plan.sell_plan || [];
  const buys = plan.buy_plan || [];
  const skipped = plan.skipped_t1 || [];
  const antiChase = plan.anti_chase_skipped || [];
  const vetoes = plan.meta_gate_skipped || [];

  const gate = plan.execution_gate;
  const locked = gate?.allow_buy !== true;
  const status = locked ? "保留止损和止盈 · 暂停开仓和加仓" : "允许按风控预算买入";
  const reasons = gate?.reasons || [plan.freshness_warning || "未获取执行校验结果"];
  const validation = gate?.validation_reasons || [];
  const warnHtml = `<div class="prereq-strip${locked ? " warn" : ""}" role="status">
    <b>${status}</b> · 组合评级 ${escapeHtml(gate?.grade || "未知")} · ${escapeHtml(gate?.expected_trade_date || "交易日未知")}
    · ${plan.dry_run ? "预览" : "执行"} #${escapeHtml(String(plan.audit_id ?? "—"))}
    <div>${escapeHtml([...(plan.prereq_steps || []), ...reasons].join(" · "))}</div>
    ${gate?.entry_monitor ? `<div>5 日前瞻监测 · ${escapeHtml(({unmatched:"暂无匹配版本", insufficient:"样本不足", normal:"未触发预警", watch:"观察", alert:"持续落后", unavailable:"读取失败"})[gate.entry_monitor.status] || "未知")}${gate.entry_monitor.paused ? " · 暂停自动买入" : ""} · 窗口已结算 ${Number(gate.entry_monitor.n || 0)} / 6 期</div>` : ""}
    ${validation.length ? `<details><summary>查看组合验证明细</summary>${validation.map(escapeHtml).join("<br>")}</details>` : ""}
  </div>`;

  const moeTag = plan.regime_moe?.active_regime_label
    ? ` <span class="badge-pill badge-active" style="font-size:10px;">${escapeHtml((plan.model_type || "prism_moe").toUpperCase())} · ${escapeHtml(plan.regime_moe.active_regime_label)}</span>`
    : plan.model_type
      ? ` <span class="badge-pill badge-active" style="font-size:10px;">${escapeHtml(plan.model_type.toUpperCase())}</span>`
      : "";

  const headerHtml = `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px;">
    <div><span class="badge-pill badge-candidate">${escapeHtml(plan.pool_label || plan.pool_id)}</span>${moeTag}</div>
    <span style="color:var(--gold-bright);">${escapeHtml(plan.regime_note || "")}</span>
  </div>`;

  const sellHtml = sells.length
    ? sells
        .map(
          (s) => `<div class="auto-plan-item sell">
            <div><b class="down">卖出 ${escapeHtml(s.name)}</b> <span class="muted">(${escapeHtml(s.symbol)}) · ${s.qty}股 @ ¥${s.ref_price}</span><div class="muted" style="font-size:11px;">${escapeHtml(s.reason)}</div></div>
            <span class="down">≈¥${Number(s.est_amount).toLocaleString()}</span>
          </div>`,
        )
        .join("")
    : "";

  const buyHtml = buys.length
    ? buys
        .map(
          (b) => `<div class="auto-plan-item buy">
            <div><b class="up">买入 ${escapeHtml(b.name)}</b> <span class="muted">(${escapeHtml(b.symbol)}) · ${b.qty}股 @ ¥${b.ref_price}</span><div class="muted" style="font-size:11px;">${escapeHtml(b.reason)}${b.roundtrip_bps == null ? "" : ` · 往返 ¥${Number(b.roundtrip_cost).toFixed(2)}（${Number(b.roundtrip_bps).toFixed(2)} bp）`} · 自动止损 ¥${b.stop_loss_price} / 止盈 ¥${b.take_profit_price}</div></div>
            <span class="up">≈¥${Number(b.est_amount).toLocaleString()}</span>
          </div>`,
        )
        .join("")
    : "";

  const noTradeReasons = (plan.no_trade_reasons || []).filter((r) => !reasons.includes(r));
  const holdDiags = plan.hold_diagnostics || [];
  const reasonHtml = noTradeReasons.length
    ? `<div class="muted" style="margin-top:6px;line-height:1.5;color:#cbd5e1;">ℹ️ ${noTradeReasons.map((r) => escapeHtml(r)).join("<br/>ℹ️ ")}</div>`
    : "";
  const holdHtml = holdDiags.length
    ? `<details style="margin-top:6px;font-size:11px;color:#9aa4b4;"><summary style="cursor:pointer;color:var(--gold-bright);">查看 ${holdDiags.length} 只持仓逐只保留诊断</summary><div style="margin-top:4px;display:flex;flex-direction:column;gap:3px;">${holdDiags
        .map(
          (h) =>
            `<div>• <b>${escapeHtml(h.name)}</b> (${escapeHtml(h.symbol)})：${escapeHtml(h.reason)}</div>`,
        )
        .join("")}</div></details>`
    : "";

  const t1Html = skipped.length
    ? `<div class="muted" style="margin-top:6px;color:#fbbf24;">🔒 T+1 冻结，解锁后重新评估：${skipped.map((x) => `${escapeHtml(x.name)}(${x.total_qty}股)`).join("、")}</div>`
    : "";
  const chaseHtml = antiChase.length
    ? `<div class="muted" style="margin-top:4px;">情绪高潮防追高已过滤：${escapeHtml(antiChase.join("、"))}</div>`
    : "";

  const vetoHtml = vetoes.length
    ? `<div class="muted">Meta-Alpha 已拒绝买入 ${escapeHtml(vetoes.join("、"))}</div>` : "";
  const signals = plan.forecast_exits || [];
  const signalsHtml = signals.length
    ? `<details style="margin:8px 0" ${signals.some(s => s.triggered) ? "open" : ""}>
        <summary style="color:var(--gold-bright);cursor:pointer">预测止盈 · ${signals.filter(s => s.triggered).length} 只满足条件</summary>
        ${signals.map(s => `<div class="muted">${escapeHtml(s.name)} · ${s.mode === "alert" ? "仅提示 · " : ""}${escapeHtml(s.note)}</div>`).join("")}
      </details>` : "";
  box.innerHTML = warnHtml + headerHtml + portfolioRiskHtml(plan.portfolio_risk) + signalsHtml + sellHtml + buyHtml + reasonHtml + holdHtml + t1Html + chaseHtml + vetoHtml;
}

async function runPaperAutoTrade(dryRun = true) {
  const accId = state.paperAccountId || 1;
  const pool_id = $("p-auto-pool")?.value || "mixed_all";
  const top_n = Number($("p-auto-topn")?.value || 4);
  const rebalance_mode = $("p-auto-mode")?.value || "balanced";
  const model_type = $("p-auto-model")?.value || "prism_moe";
  const btnPrev = $("btn-paper-auto-preview");
  const btnExec = $("btn-paper-auto-exec");
  if (btnPrev) btnPrev.disabled = true;
  if (btnExec) btnExec.disabled = true;
  if ($("paper-status")) {
    $("paper-status").textContent = dryRun
      ? "正在自动刷新持仓最新价，并结合市场情绪与多因子评分生成调仓方案..."
      : "正在自动刷新持仓最新价并执行量化自动调仓（含 T+1 与硬风控校验）...";
  }
  try {
    const res = await fetch(`/api/paper/accounts/${accId}/auto-trade`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        pool_id,
        top_n,
        dry_run: dryRun,
        allow_odd_lots: true,
        forecast_exit_mode: $("p-forecast-exit")?.value || "adaptive",
        trim_excess: Boolean($("p-trim-excess")?.checked),
        rebalance_mode,
        model_type,
        industry_neutralize: true,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "量化调仓失败");
    if ((state.paperAccountId || 1) !== accId) return;
    if (data.snapshot) renderPaperSnapshot(data.snapshot);
    renderPaperAutoPlan(data);
    const gateText = data.execution_gate?.allow_buy ? "通过买入校验" : "暂停开仓和加仓";
    if (dryRun) {
      if ($("paper-status")) {
        $("paper-status").textContent = `方案已生成 · ${gateText} · 计划卖出 ${(data.sell_plan || []).length} 笔，买入 ${(data.buy_plan || []).length} 笔（仅预览）。`;
      }
      return;
    }

    const execCount = (data.executed_orders || []).length;
    const blockCount = (data.blocked || []).length;
    const noTradeTxt = (data.no_trade_reasons || []).length
      ? data.no_trade_reasons.join("\n")
      : "当前持仓已符合目标仓位，无需新委托。";
    const summaryMsg =
      `模拟调仓 · ${gateText} · 记录 #${data.audit_id}\n` +
      (execCount && data.execution_gate?.reasons?.length ? data.execution_gate.reasons.join("；") + "\n" : "") +
      `情绪控仓策略：${data.regime_note}\n` +
      `实际成交：${execCount} 笔${blockCount ? `（风控拦截 ${blockCount} 笔）` : ""}\n` +
      (execCount
        ? (data.executed_orders || [])
            .map((o) => `• ${o.side === "buy" ? "买入" : "卖出"} ${o.name}(${o.canonical_key}) ${o.qty}股 @ ¥${o.fill_price}`)
            .join("\n")
        : noTradeTxt);
    if ($("paper-status")) {
      $("paper-status").textContent = `模拟调仓 · ${gateText} · 成交 ${execCount} 笔。`;
    }
    await showNoticeModal(summaryMsg, {
      title: "量化自动模拟交易结果",
      type: execCount > 0 ? "ok" : "info",
    });
  } catch (err) {
    await showNoticeModal(err.message, { title: "量化自动调仓异常", type: "err" });
  } finally {
    if (btnPrev) btnPrev.disabled = false;
    if (btnExec) btnExec.disabled = false;
  }
}

async function submitPaperOrder() {
  const banner = $("paper-risk-banner");
  const accId = state.paperAccountId || 1;
  const symbol = ($("p-ord-symbol")?.value || state.canonicalKey || "").trim();
  const side = $("p-ord-side")?.value || "buy";
  const qty = Number($("p-ord-qty")?.value || 100);
  const sl = $("p-ord-stop")?.value ? Number($("p-ord-stop").value) : null;
  const tp = $("p-ord-tp")?.value ? Number($("p-ord-tp").value) : null;
  const rationale = ($("p-ord-rationale")?.value || "").trim();

  const btn = $("btn-paper-submit");
  btn.disabled = true;
  try {
    const res = await fetch(`/api/paper/accounts/${accId}/order`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        symbol,
        side,
        qty,
        stop_loss_price: sl,
        take_profit_price: tp,
        source: "workbench",
        rationale,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      banner.className = "risk-banner err";
      banner.textContent = data.detail || "风控拦截";
      await loadPaperSnapshot(accId);
      return;
    }
    banner.className = "risk-banner";
    banner.textContent = `委托成交：${data.order?.risk_note || "已执行"}`;
    renderPaperSnapshot(data.snapshot);
  } catch (err) {
    banner.className = "risk-banner err";
    banner.textContent = `下单异常: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function runPaperMtm() {
  const accId = state.paperAccountId || 1;
  const statusEl = $("paper-status");
  statusEl.textContent = "正在按最新行情估值并扫描止损/止盈线...";
  try {
    const res = await fetch(`/api/paper/accounts/${accId}/mtm`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_stop_loss: false }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "估值失败");
    renderPaperSnapshot(data.snapshot);
    const alerts = data.risk_alerts || [];
    statusEl.textContent = alerts.length
      ? `估值完成 · 发现 ${alerts.length} 条持仓止损/止盈预警：${alerts.map((a) => a.message).join("；")}`
      : "净值刷新完成：当前持仓均在安全风控区间内。";
  } catch (err) {
    statusEl.textContent = `刷新净值失败: ${err.message}`;
  }
}

async function savePaperRisk() {
  const accId = state.paperAccountId || 1;
  const fields = ["p-max-single", "p-max-total", "p-def-stop", "p-max-industry", "p-dd-pause", "p-vol-target", "p-cost-cap"];
  for (const field of fields) {
    const el = $(field);
    if (!el.value || !el.reportValidity()) {
      $("paper-status").textContent = "请填写范围内的风控参数。";
      return;
    }
  }
  const res = await fetch(`/api/paper/accounts/${accId}/risk`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      max_single_pct: Number($("p-max-single")?.value || 30),
      max_total_pct: Number($("p-max-total")?.value || 85),
      default_stop_loss_pct: Number($("p-def-stop")?.value || 8),
      max_industry_pct: Number($("p-max-industry").value),
      drawdown_pause_pct: Number($("p-dd-pause").value),
      target_vol_pct: Number($("p-vol-target").value),
      max_roundtrip_bps: Number($("p-cost-cap").value),
    }),
  });
  const data = await res.json();
  if ((state.paperAccountId || 1) !== accId) return;
  if (res.ok) {
    renderPaperSnapshot(data.snapshot);
    $("paper-status").textContent = "风控参数已保存，请重新预览调仓。";
    $("paper-auto-plan").textContent = "参数已变化，请重新预览调仓方案。";
  } else {
    $("paper-status").textContent = typeof data.detail === "string" ? data.detail : "保存失败，请核对风控参数范围。";
  }
}

async function resetPaperAccount() {
  const ok = await showConfirmModal("确定要重置当前模拟盘账户资金并清空所有持仓、历史成交和调仓校验记录吗？", {
    title: "确认重置模拟盘",
    type: "warn",
    okText: "确认重置",
  });
  if (!ok) return;
  const accId = state.paperAccountId || 1;
  const res = await fetch(`/api/paper/accounts/${accId}/reset`, { method: "POST" });
  const data = await res.json();
  if (res.ok) {
    renderPaperSnapshot(data);
    $("paper-auto-plan").textContent = "账户已重置，请重新预览调仓方案。";
    $("paper-status").textContent = "";
    await showNoticeModal("模拟盘账户资金已恢复初始状态。", { title: "重置成功", type: "ok" });
  }
}

const MONITOR_RULE_LABELS = {
  price_above: "上破",
  price_below: "跌破",
  pct_up: "日涨≥%",
  pct_down: "日跌≥%",
  vol_surge: "放量量比≥",
  ma_golden_cross: "均线金叉",
  breakout_20d: "突破20日高点",
  macd_golden: "MACD金叉",
  rsi_overbought: "RSI超买≥",
  rsi_oversold: "RSI超卖≤",
};

const MONITOR_RULE_DEFAULTS = {
  price_below: 10.0,
  price_above: 10.0,
  pct_up: 5.0,
  pct_down: 5.0,
  vol_surge: 1.8,
  ma_golden_cross: 0,
  breakout_20d: 0.5,
  macd_golden: 0,
  rsi_overbought: 75.0,
  rsi_oversold: 30.0,
};

const MONITOR_ZERO_OK_TYPES = new Set(["ma_golden_cross", "breakout_20d", "macd_golden"]);

function renderMonitorData(data) {
  if (!data) return;
  state.monitorData = data;
  const rulesEl = $("m-rules-list");
  const rules = data.rules || [];
  if (rulesEl) {
    rulesEl.innerHTML = rules.length
      ? rules
          .map(
            (r) => `<div class="rule-item">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
                <div><b>${escapeHtml(r.name)}</b> (${escapeHtml(r.canonical_key)}) · ${MONITOR_RULE_LABELS[r.rule_type] || r.rule_type}${MONITOR_ZERO_OK_TYPES.has(r.rule_type) && Number(r.threshold) === 0 ? "" : ` <b>${r.threshold}</b>`}</div>
                <div style="display:flex;gap:4px;">
                  <button class="btn btn-secondary btn-xs btn-m-toggle" data-id="${r.id}" type="button">${r.enabled ? "已启用" : "已停用"}</button>
                  <button class="btn btn-secondary btn-xs btn-m-del" data-id="${r.id}" type="button">删除</button>
                </div>
              </div>
              ${r.note ? `<div class="muted">${escapeHtml(r.note)}</div>` : ""}
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无监控规则，可在上方添加价格或技术形态预警。</div>`;
  }

  const alertsEl = $("m-alerts-list");
  const alerts = data.alerts || [];
  if (alertsEl) {
    alertsEl.innerHTML = alerts.length
      ? alerts
          .map(
            (a) => `<div class="alert-item hot">
              <div><b>${escapeHtml(a.message)}</b></div>
              <div class="muted">${escapeHtml(String(a.triggered_at || "").slice(5, 19))} · ${escapeHtml(a.webhook_detail || "")}</div>
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无触发记录。</div>`;
  }

  const wh = data.webhooks || {};
  if ($("wh-feishu")) $("wh-feishu").value = wh.feishu_url || "";
  if ($("wh-wecom")) $("wh-wecom").value = wh.wecom_url || "";
  if ($("wh-dingtalk")) $("wh-dingtalk").value = wh.dingtalk_url || "";
  if ($("wh-enabled")) $("wh-enabled").checked = Boolean(wh.enabled);
  window.nebulaUI?.refresh();
  maybeRenderDashboard();
}

async function loadMonitorOverview() {
  try {
    const res = await fetch("/api/monitor/overview");
    if (res.ok) renderMonitorData(await res.json());
  } catch {
    // ignore
  }
}

async function addMonitorRule() {
  const symbol = ($("m-symbol")?.value || state.canonicalKey || "").trim();
  const rule_type = $("m-type")?.value || "price_below";
  const rawTh = ($("m-threshold")?.value ?? "").trim();
  const zeroOk = MONITOR_ZERO_OK_TYPES.has(rule_type);
  const threshold = rawTh === "" ? (MONITOR_RULE_DEFAULTS[rule_type] ?? 0) : Number(rawTh);
  const note = ($("m-note")?.value || "").trim();
  if (!symbol || !Number.isFinite(threshold) || (!zeroOk && !threshold)) {
    await showNoticeModal("请输入监控代码与有效触发阈值", { title: "缺少参数", type: "warn" });
    return;
  }
  const res = await fetch("/api/monitor/rules", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ symbol, rule_type, threshold, note }),
  });
  const data = await res.json();
  if (!res.ok) {
    await showNoticeModal(data.detail || "添加失败", { title: "添加监控规则失败", type: "err" });
    return;
  }
  $("m-note").value = "";
  await loadMonitorOverview();
}

async function scanMonitorRules() {
  const btn = $("btn-m-scan");
  btn.disabled = true;
  try {
    const res = await fetch("/api/monitor/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const data = await res.json();
    await loadMonitorOverview();
    $("wh-status").textContent = `扫描 ${data.scanned} 条规则，新触发 ${data.triggered_count} 条`;
  } finally {
    btn.disabled = false;
  }
}

async function runTechnicalRadar() {
  const btn = $("btn-radar-scan");
  const badge = $("radar-speed-badge");
  const listEl = $("radar-list");
  if (!listEl) return;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 扫描中...";
  }
  const scope = $("radar-scope")?.value || "watchlist";
  const minVol = Number($("radar-min-vol")?.value || 1.8);
  const pushWh = Boolean($("radar-push-wh")?.checked);
  try {
    const res = await fetch("/api/monitor/radar/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        scope,
        min_vol_ratio: Number.isFinite(minVol) ? minVol : 1.8,
        push_webhook: pushWh,
        record_alerts: pushWh,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "技术雷达扫描失败");
    state.radarLoaded = true;
    if (badge) {
      badge.textContent = `${data.engine} · ${data.elapsed_ms} ms · 扫描 ${data.scanned_count} 标 · 异动 ${data.anomaly_count} (高危 ${data.high_count})`;
    }
    const items = data.items || [];
    listEl.innerHTML = items.length
      ? items
          .map((item) => {
            const chips = (item.anomalies || [])
              .map((a) => `<span class="radar-chip ${escapeHtml(a.direction)}">${escapeHtml(a.label)}</span>`)
              .join("");
            const riskChip = (item.risk_flags || []).length
              ? `<span class="fund-tag risk">⚠ ${escapeHtml(item.risk_flags[0])}</span>`
              : "";
            return `<div class="radar-item ${item.max_severity === "high" ? "high" : ""}">
              <div class="radar-meta">
                <div>
                  <b>${escapeHtml(item.name)}</b> <span class="muted">${escapeHtml(item.canonical_key)}</span>
                  · ${item.last_close} (<span class="${(item.pct_1d_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(item.pct_1d_pct)}</span>)
                  · 量比 <b>${item.vol_ratio_5d}x</b> · RSI <b>${item.rsi_14}</b>
                </div>
                <div style="display:flex;gap:4px;">
                  <button class="btn btn-secondary btn-xs btn-radar-rule" data-symbol="${escapeHtml(item.canonical_key)}" type="button">+ 设预警</button>
                  <button class="btn btn-secondary btn-xs btn-radar-open" data-symbol="${escapeHtml(item.canonical_key)}" type="button">工作台 →</button>
                </div>
              </div>
              <div>${chips}${riskChip}</div>
            </div>`;
          })
          .join("")
      : `<div class="muted" style="font-size:12px;">当前范围（${escapeHtml(data.scope_label || scope)}）暂无极端技术异动信号，行情较平稳。</div>`;
    if (pushWh && data.alerts) {
      await loadMonitorOverview();
      if ($("wh-status") && data.webhook_detail) {
        $("wh-status").textContent = data.webhook_detail;
      }
    }
  } catch (err) {
    if (badge) badge.textContent = `扫描异常: ${err.message}`;
    listEl.innerHTML = `<div class="muted">技术雷达异常: ${escapeHtml(err.message)}</div>`;
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "扫描技术异动";
    }
  }
}

async function saveWebhooks() {
  const res = await fetch("/api/monitor/webhooks", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      feishu_url: $("wh-feishu")?.value || "",
      wecom_url: $("wh-wecom")?.value || "",
      dingtalk_url: $("wh-dingtalk")?.value || "",
      enabled: Boolean($("wh-enabled")?.checked),
    }),
  });
  if (res.ok) $("wh-status").textContent = "Webhook 配置已保存。";
}

async function testWebhooks() {
  await saveWebhooks();
  const res = await fetch("/api/monitor/webhooks/test", { method: "POST" });
  const data = await res.json();
  $("wh-status").textContent = data.detail || (data.ok ? "测试推送成功" : "推送失败");
}

/* ---------- Phase 6: Sentiment Cycle & Meta-Alpha Self-Evolving Engine ---------- */

function ensureSentimentChart() {
  const el = $("sentiment-trend-chart");
  if (!el) return null;
  if (!state.sentimentChart) {
    state.sentimentChart = window.echarts.init(el);
  }
  return state.sentimentChart;
}

function ensureMetaWeightsChart() {
  const el = $("meta-weights-chart");
  if (!el) return null;
  if (!state.metaWeightsChart) {
    state.metaWeightsChart = window.echarts.init(el);
  }
  return state.metaWeightsChart;
}

function ensureMetaAccuracyChart() {
  const el = $("meta-accuracy-chart");
  if (!el) return null;
  if (!state.metaAccuracyChart) {
    state.metaAccuracyChart = window.echarts.init(el);
  }
  return state.metaAccuracyChart;
}

function renderSentimentDashboard(data) {
  if (!data) return;
  state.sentimentData = data;
  if (deferPanel("alpha", renderSentimentDashboard, data)) return;
  if (unchangedResult($("sent-cycle-badge"), data)) return;
  const lat = data.latest || {};
  const hist = data.history || [];

  if ($("sent-cycle-badge")) $("sent-cycle-badge").textContent = lat.cycle_stage || "--";
  if ($("sent-source")) {
    $("sent-source").textContent = `${lat.trade_date || "--"} · 数据源：${lat.data_source || "--"}${lat.note ? ` · ${lat.note}` : ""}`;
  }
  if ($("s-zt-dt")) {
    const lu = lat.limit_up_count ?? "--";
    const ld = lat.limit_down_count ?? "--";
    const luSt = lat.limit_up_st ?? 0;
    const ldSt = lat.limit_down_st ?? 0;
    const nsLu = lat.limit_up_nonst ?? Math.max(0, lu - luSt);
    const nsLd = lat.limit_down_nonst ?? Math.max(0, ld - ldSt);
    const stSub = (luSt > 0 || ldSt > 0)
      ? `<div class="muted" style="font-size:11px;font-weight:400;margin-top:2px;">非ST ${nsLu}/${nsLd} · ST ${luSt}/${ldSt}</div>`
      : "";
    $("s-zt-dt").innerHTML = `<span class="up">${lu}</span> / <span class="down">${ld}</span>${stSub}`;
  }
  if ($("s-lbc-zb")) {
    $("s-lbc-zb").textContent = `${lat.max_lbc ?? 0} 板 / ${lat.broken_rate_pct ?? 0}%`;
  }
  if ($("s-adv-ratio")) {
    const r = Number(lat.advance_ratio_pct ?? 50);
    $("s-adv-ratio").textContent = `${r}%`;
    $("s-adv-ratio").className = `kpi-val ${r >= 50 ? "up" : "down"}`;
  }
  if ($("s-turnover")) {
    const ratio = Number(lat.turnover_ma5_ratio ?? 1);
    $("s-turnover").textContent = `${lat.total_turnover_yi ? `${lat.total_turnover_yi}亿` : "--"} / ${ratio}x`;
  }
  if ($("s-temp")) {
    const t = Number(lat.sentiment_score ?? 50);
    $("s-temp").textContent = `${t}° (${lat.cycle_stage || "--"})`;
    $("s-temp").className = `kpi-val ${t >= 50 ? "up" : "down"}`;
  }

  const ladderEl = $("sent-ladder");
  const ladder = lat.lbc_ladder || [];
  if (ladderEl) {
    ladderEl.innerHTML = ladder.length
      ? ladder
          .map(
            (l) => `<div class="ladder-row">
              <span><b style="color:var(--gold-bright);">${l.boards} 连板</b> (${l.count} 只)</span>
              <span class="muted">${escapeHtml((l.leaders || []).join(" · "))}</span>
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无明细连板梯队（可点击右上角「采集今日盘后情绪」尝试直连东财池）。</div>`;
  }

  const secEl = $("sent-sectors");
  const tops = lat.top_sectors || [];
  const bots = lat.bottom_sectors || [];
  if (secEl) {
    secEl.innerHTML = [...tops, ...bots]
      .map((s) => {
        const cls = s.change_pct >= 0 ? "up" : "down";
        return `<span class="sector-pill"><b>${escapeHtml(s.name)}</b> <span class="${cls}">${fmtPct(s.change_pct)}</span>${s.leader ? ` <span class="muted">${escapeHtml(s.leader)}</span>` : ""}</span>`;
      })
      .join("");
  }

  const chart = ensureSentimentChart();
  if (chart && hist.length) {
    chart.setOption(
      {
        backgroundColor: "transparent",
        animation: false,
        tooltip: { trigger: "axis", backgroundColor: "rgba(15, 14, 13,0.95)", borderColor: "rgba(216,179,106,0.45)", textStyle: { color: "#edf0f5", fontSize: 12 } },
        legend: { top: 0, textStyle: { color: "#8a92a0", fontSize: 11 }, data: ["情绪温度", "量能5日比(x100)"] },
        grid: { left: 42, right: 20, top: 28, bottom: 24 },
        xAxis: { type: "category", data: hist.map((h) => h.trade_date), axisLabel: { color: "#8a92a0", fontSize: 10 } },
        yAxis: { scale: true, splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } }, axisLabel: { color: "#8a92a0", fontSize: 10 } },
        series: [
          { name: "情绪温度", type: "line", smooth: true, data: hist.map((h) => h.sentiment_score), lineStyle: { width: 2.2, color: "#d8b36a" }, itemStyle: { color: "#f2d594" } },
          { name: "量能5日比(x100)", type: "bar", barMaxWidth: 26, data: hist.map((h) => Math.round((h.turnover_ma5_ratio || 1) * 100)), itemStyle: { color: "rgba(250, 207, 135,0.45)" } },
        ],
      },
      true,
    );
  }
  window.nebulaUI?.refresh();
  maybeRenderDashboard();
}

async function loadSentimentLatest() {
  try {
    const res = await fetch("/api/sentiment/latest?limit=14");
    if (res.ok) renderSentimentDashboard(await res.json());
  } catch {
    // ignore
  }
}

let sentimentNoticeTimer;
async function refreshSentiment() {
  if (document.body.classList.contains("collecting")) return;
  const notice = $("sentiment-notice");
  clearTimeout(sentimentNoticeTimer);
  document.body.classList.add("collecting");
  notice.hidden = false;
  notice.textContent = "正在采集情绪，核对涨跌停明细…";
  try {
    const res = await fetch("/api/sentiment/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force_refresh: true }),
    });
    if (!res.ok) throw new Error(res.status === 503 ? "涨跌停明细暂不可用，请稍后重新采集。" : "HTTP " + res.status);
    const data = await res.json();
    renderSentimentDashboard(data);
    const lat = data.latest;
    const result = lat.used_cache ? "已保留收盘记录" : lat.limits_reconciled ? "双源已核对" : "数据源不完整，待核对";
    notice.textContent = `${lat.trade_date} · 涨停 ${lat.limit_up_count} / 跌停 ${lat.limit_down_count} · ${result}`;
  } catch (err) {
    notice.hidden = true;
    showNoticeModal("采集失败，已保留当前展示数据。" + err.message);
  } finally {
    document.body.classList.remove("collecting");
    sentimentNoticeTimer = setTimeout(() => { notice.hidden = true; }, 4500);
  }
}

function renderMetaOverview(data) {
  if (!data) return;
  state.metaOverview = data;
  if (deferPanel("alpha", renderMetaOverview, data)) return;
  if (unchangedResult($("meta-dim-bars"), data)) return;
  const w = data.latest_weights || {};
  const latestFc = (data.forecasts || [])[0] || null;

  const dims = [
    { key: "price_kronos", label: "① 量价 / Kronos", color: "#f2d594", w: w.w_price_kronos ?? 0.3, x: latestFc?.x_price_kronos },
    { key: "capital_flow", label: "② 资金增量", color: "#60a5fa", w: w.w_capital_flow ?? 0.2, x: latestFc?.x_capital_flow },
    { key: "sentiment_cycle", label: "③ 情绪周期", color: "#f87171", w: w.w_sentiment_cycle ?? 0.18, x: latestFc?.x_sentiment_cycle },
    { key: "global_macro", label: "④ 外围宏观", color: "#34d399", w: w.w_global_macro ?? 0.12, x: latestFc?.x_global_macro },
    { key: "policy_rumor", label: "⑤ 政策 / 小作文", color: "#c084fc", w: w.w_policy_rumor ?? 0.2, x: latestFc?.x_policy_rumor },
  ];

  const barsEl = $("meta-dim-bars");
  if (barsEl) {
    barsEl.innerHTML = dims
      .map((d) => {
        const wPct = Math.round(Number(d.w || 0) * 100);
        const xTxt = d.x !== undefined && d.x !== null ? `信号 ${(Number(d.x) >= 0 ? "+" : "")}${Number(d.x).toFixed(2)}` : "待预测";
        return `<div class="dim-bar-row">
          <span>${d.label}</span>
          <div class="dim-bar-track"><div class="dim-bar-fill" style="width:${Math.min(100, wPct * 2)}%;background:${d.color};"></div></div>
          <span class="muted" style="text-align:right;">权重 <b>${wPct}%</b> · ${xTxt}</span>
        </div>`;
      })
      .join("");
  }

  if ($("meta-latest-result") && latestFc) {
    const dirTxt = latestFc.direction === "bullish" ? "看涨" : latestFc.direction === "bearish" ? "看空" : "震荡";
    $("meta-latest-result").textContent =
      `最新预测 #${latestFc.id} ${latestFc.name}(${latestFc.symbol}) [${latestFc.regime}]：${dirTxt} ${fmtPct(latestFc.predicted_return_pct)} · 胜率 ${(Number(latestFc.up_probability) * 100).toFixed(1)}% · 偏差校准 ${Number(w.bias_correction || 0) >= 0 ? "+" : ""}${Number(w.bias_correction || 0).toFixed(2)}% · 传闻信用 ${w.rumor_reliability ?? 0.85}`;
  }

  const wHist = data.weights_history || [];
  const wChart = ensureMetaWeightsChart();
  if (wChart && wHist.length) {
    const dimColors = ["#f5c542", "#38bdf8", "#f87171", "#34d399", "#c084fc"];
    const dimDefs = [
      { name: "量价", key: "w_price_kronos", color: dimColors[0] },
      { name: "资金", key: "w_capital_flow", color: dimColors[1] },
      { name: "情绪", key: "w_sentiment_cycle", color: dimColors[2] },
      { name: "外围", key: "w_global_macro", color: dimColors[3] },
      { name: "政策小作文", key: "w_policy_rumor", color: dimColors[4] },
    ];
    wChart.setOption(
      {
        color: dimColors,
        backgroundColor: "transparent",
        animation: false,
        tooltip: {
          trigger: "axis",
          backgroundColor: "rgba(15, 14, 13,0.95)",
          borderColor: "rgba(216,179,106,0.45)",
          textStyle: { color: "#edf0f5", fontSize: 11 },
        },
        legend: { top: 0, textStyle: { color: "#cbd5e1", fontSize: 10 }, data: dimDefs.map((d) => d.name) },
        grid: { left: 42, right: 16, top: 28, bottom: 24 },
        xAxis: { type: "category", data: wHist.map((r, i) => `${r.trade_date}#${i}`), axisLabel: { color: "#8a92a0", fontSize: 10 } },
        yAxis: { min: 0, max: 0.6, splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } }, axisLabel: { color: "#8a92a0", fontSize: 10 } },
        series: dimDefs.map((d) => ({
          name: d.name,
          type: "line",
          smooth: true,
          symbol: "circle",
          symbolSize: 6,
          data: wHist.map((r) => r[d.key]),
          lineStyle: { color: d.color, width: 2.4 },
          itemStyle: { color: d.color, borderColor: d.color },
          emphasis: { focus: "series" },
        })),
      },
      true,
    );
  }

  const evo = data.evolution_metrics || {};
  const accSummaryEl = $("meta-acc-summary");
  if (accSummaryEl) {
    const ld = evo.latest_day;
    const wk = evo.week;
    const allM = evo.all;
    const imp = evo.improvement_pct;
    if (allM && allM.settled > 0) {
      const impTxt =
        imp === null || imp === undefined
          ? ""
          : ` · 累计进步 <b class="${imp >= 0 ? "up" : "down"}">${imp >= 0 ? "+" : ""}${imp}%</b>`;
      accSummaryEl.innerHTML =
        `最新日(${ld?.date || "--"}) <b>${ld?.daily_hit_rate_pct ?? "--"}%</b> (${ld?.hits ?? 0}/${ld?.settled ?? 0})` +
        ` · 近7日 <b>${wk?.win_rate_pct ?? "--"}%</b>` +
        ` · 累计 <b>${allM.win_rate_pct}%</b> (${allM.hits}/${allM.settled})` +
        impTxt;
    } else {
      accSummaryEl.textContent = "等待已结算进化样本...";
    }
  }
  const accSeries = evo.daily_accuracy_series || [];
  const accChart = ensureMetaAccuracyChart();
  if (accChart) {
    if (accSeries.length) {
      accChart.setOption(
        {
          backgroundColor: "transparent",
          animation: false,
          tooltip: {
            trigger: "axis",
            backgroundColor: "rgba(15, 14, 13,0.95)",
            borderColor: "rgba(216,179,106,0.45)",
            textStyle: { color: "#edf0f5", fontSize: 11 },
          },
          legend: {
            top: 0,
            textStyle: { color: "#cbd5e1", fontSize: 10 },
            data: ["累计正确率(%)", "当日正确率(%)", "平均误差MAE(%)", "结算样本数"],
          },
          grid: { left: 42, right: 42, top: 30, bottom: 24 },
          xAxis: { type: "category", data: accSeries.map((d) => d.date.slice(5)), axisLabel: { color: "#8a92a0", fontSize: 10 } },
          yAxis: [
            {
              type: "value",
              min: 0,
              max: 100,
              axisLabel: { color: "#8a92a0", fontSize: 10, formatter: "{value}%" },
              splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
            },
            {
              type: "value",
              min: 0,
              axisLabel: { color: "#94a3b8", fontSize: 10 },
              splitLine: { show: false },
            },
          ],
          series: [
            {
              name: "结算样本数",
              type: "bar",
              yAxisIndex: 1,
              barMaxWidth: 18,
              data: accSeries.map((d) => d.settled),
              itemStyle: { color: "rgba(250, 207, 135, 0.25)", borderRadius: [3, 3, 0, 0] },
            },
            {
              name: "累计正确率(%)",
              type: "line",
              smooth: true,
              symbol: "circle",
              symbolSize: 6,
              data: accSeries.map((d) => d.cumulative_hit_rate_pct),
              lineStyle: { color: "#f5c542", width: 2.5 },
              itemStyle: { color: "#f5c542" },
            },
            {
              name: "当日正确率(%)",
              type: "line",
              smooth: true,
              symbol: "circle",
              symbolSize: 6,
              data: accSeries.map((d) => d.daily_hit_rate_pct),
              lineStyle: { color: "#38bdf8", width: 2, type: "dashed" },
              itemStyle: { color: "#38bdf8" },
            },
            {
              name: "平均误差MAE(%)",
              type: "line",
              yAxisIndex: 1,
              smooth: true,
              symbol: "circle",
              symbolSize: 5,
              data: accSeries.map((d) => d.avg_abs_residual_pct),
              lineStyle: { color: "#f87171", width: 1.8, type: "dotted" },
              itemStyle: { color: "#f87171" },
            },
          ],
        },
        true,
      );
    } else if (accChart.getOption()?.series?.length) {
      accChart.clear();
    }
  }

  const evEl = $("meta-events-list");
  const events = data.events || [];
  if (evEl) {
    const typeLbl = { macro_policy: "宏观政策", industry_catalyst: "行业催化", rumor_xiaozuowen: "小作文" };
    evEl.innerHTML = events.length
      ? events
          .map(
            (ev) => `<div class="rule-item">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
                <div><span class="badge-pill badge-candidate">${typeLbl[ev.event_type] || ev.event_type}</span> <b>${escapeHtml(ev.title)}</b> <span class="muted">(${escapeHtml(ev.symbol_scope)} · 分 ${ev.score} · 半衰${ev.half_life_days}d)</span></div>
                <button class="btn btn-secondary btn-xs btn-ev-del" data-id="${ev.id}" type="button">×</button>
              </div>
              <div class="muted">${escapeHtml(ev.ai_reasoning || "")}</div>
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无投喂的会议/政策/小作文信号，可在上方随时录入并由 DeepSeek 量化打分。</div>`;
  }

  const fcBody = $("meta-forecasts-body");
  const fcs = data.forecasts || [];
  if (fcBody) {
    fcBody.innerHTML = fcs.length
      ? fcs
          .map((r) => {
            const grade = r.hit_grade || (r.status === "pending" ? "待进化" : r.hit === 1 ? "命中" : "失误");
            const st =
              r.status === "pending"
                ? "待进化"
                : r.hit === 1
                  ? `<span class="up">${escapeHtml(grade)} ✓</span>`
                  : `<span class="down">${escapeHtml(grade)} (已纠偏)</span>`;
            const act =
              r.actual_return_pct === null || r.actual_return_pct === undefined
                ? "--"
                : `${fmtPct(r.actual_return_pct)} (残差 ${fmtPct(r.residual_pct)})`;
            return `<tr>
              <td>#${r.id} <b>${escapeHtml(r.name)}</b><br><span class="muted">${escapeHtml(r.symbol)}</span></td>
              <td>${r.base_date} → ${r.target_date}<br><span class="muted">基准 ${r.base_close}</span>${settlementBasisHtml(r)}</td>
              <td>${escapeHtml(r.regime)}<br><b class="${r.predicted_return_pct >= 0 ? "up" : "down"}">${fmtPct(r.predicted_return_pct)}</b> (${(Number(r.up_probability) * 100).toFixed(0)}%)</td>
              <td>${act}</td>
              <td>${st}</td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="5" class="muted">暂无 5 维预测记录，点击上方「生成 5 维自进化预测」或「一键全自选预测入库」即可开始积累每日闭环样本。</td></tr>`;
  }

  const lessonsBox = $("meta-lessons-box");
  if (lessonsBox) {
    const lessons = data.recent_lessons || [];
    lessonsBox.innerHTML = lessons.length
      ? `<div style="font-weight:700;color:var(--gold-bright);margin-bottom:4px;">最近结算与失误归因总结（自动修正对应维度权重）</div>` +
        lessons
          .slice(0, 5)
          .map(
            (l) => `<div class="auto-plan-item ${l.hit === 1 ? "buy" : "sell"}">
              <div><b>#${l.id} ${escapeHtml(l.name)}</b> <span class="muted">(${l.base_date} → ${l.target_date} · ${escapeHtml(l.hit_grade || "")})</span><div class="muted" style="font-size:11px;">${escapeHtml(l.lesson_note)}</div></div>
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无已结算归因经验：预测到期点击「⚡ 结算残差并每日进化」后，系统会自动拆解 5 个维度的误差责任并总结入库。</div>`;
  }
  window.nebulaUI?.refresh();
  maybeRenderDashboard();
}

async function loadMetaOverview() {
  try {
    const res = await fetch("/api/meta/overview");
    if (res.ok) renderMetaOverview(await res.json());
  } catch {
    // ignore
  }
  loadEvolutionHub(false);
}

function renderEvolutionHub(hub) {
  if (!hub || unchangedResult($("ev-hub-card"), hub)) return;
  const cal = hub.kronos_calibrator || {};
  const attr = hub.paper_attribution || {};
  const gate = hub.meta_trade_gate || {};
  const fac = hub.factor_rolling_audit || {};
  const rules = hub.rules || [];

  if ($("ev-cal-kpi")) {
    $("ev-cal-kpi").textContent = cal.active
      ? `MAE ${cal.oos_mae_before}% → ${cal.oos_mae_after}%`
      : `收集 ${cal.samples || 0} 笔`;
    $("ev-cal-kpi").className = `kpi-val ${cal.active ? "up" : ""}`;
  }
  if ($("ev-cal-sub")) {
    $("ev-cal-sub").textContent = `${cal.note || "样本积累中"} · 缺情绪 ${cal.sentiment_missing || 0} 笔`;
  }
  if ($("btn-calibration-mode")) {
    const btn = $("btn-calibration-mode");
    btn.disabled = false;
    btn.dataset.paused = String(cal.status === "paused");
    btn.textContent = cal.status === "paused" ? "恢复按周期验证" : "回退原始预测";
  }

  if ($("ev-paper-kpi")) {
    const rp = Number(attr.realized_pnl_total || 0);
    $("ev-paper-kpi").textContent = attr.available
      ? `${rp >= 0 ? "+" : "-"}¥${Math.abs(rp).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}`
      : "--";
    $("ev-paper-kpi").className = `kpi-val ${rp >= 0 ? "up" : "down"}`;
  }
  if ($("ev-paper-sub")) {
    const dr = attr.dodge_crash_rate_pct != null ? `躲跌率 ${attr.dodge_crash_rate_pct}%` : "刚卖出待观察";
    const er = attr.sold_early_rate_pct != null ? ` · 卖飞率 ${attr.sold_early_rate_pct}%` : "";
    $("ev-paper-sub").textContent = `清仓 ${attr.closed_count || 0} 只 · ${dr}${er} · 已接入 RD-Agent`;
  }

  if ($("ev-gate-kpi")) {
    $("ev-gate-kpi").textContent = gate.active
      ? `已联动 (${gate.cumulative_hit_rate}%)`
      : "待激活";
    $("ev-gate-kpi").className = `kpi-val ${gate.active ? "up" : ""}`;
  }
  if ($("ev-gate-sub")) {
    $("ev-gate-sub").textContent = gate.active
      ? `${gate.settled_dates} 个结算日 · ${gate.settled_samples} 笔 · 当前有效 ${gate.pending_count} 笔`
      : (gate.note || "等待结算样本");
  }

  if ($("ev-fac-kpi")) {
    $("ev-fac-kpi").textContent = fac.audited
      ? `健康 ${fac.healthy_count} / 衰减 ${fac.decaying_count}`
      : "待同步";
    $("ev-fac-kpi").className = `kpi-val ${(fac.decaying_count || 0) === 0 ? "up" : ""}`;
  }
  if ($("ev-fac-sub")) {
    $("ev-fac-sub").textContent = fac.audited
      ? `共审计 ${fac.audited} 个活跃因子 · 观察 ${fac.watch_count || 0} 个`
      : "请先在选股因子同步行情池";
  }

  const attrEl = $("ev-paper-attr-list");
  if (attrEl) {
    const losses = attr.worst_losses || [];
    const sugs = attr.suggestions || [];
    const lossHtml = losses.length
      ? losses
          .slice(0, 4)
          .map(
            (w) =>
              `<div style="display:flex;justify-content:space-between;gap:8px;padding:4px 6px;border-radius:6px;background:rgba(255,255,255,0.02);">
                <span><b>${escapeHtml(w.name)}</b> <span class="muted">${escapeHtml(w.exit_layer)}</span></span>
                <span><b class="down">${Number(w.realized_pnl || 0).toFixed(0)}元 (${Number(w.realized_pnl_pct || 0).toFixed(1)}%)</b> <span class="muted">${w.post_exit_5d_pct != null ? `卖后5日 ${fmtPct(w.post_exit_5d_pct)}·${escapeHtml(w.verdict)}` : escapeHtml(w.verdict || "")}</span></span>
              </div>`,
          )
          .join("")
      : `<div class="muted">暂无模拟盘清仓亏损记录。</div>`;
    const sugHtml = sugs.length
      ? `<div class="muted" style="margin-top:4px;line-height:1.5;">💡 ${sugs.map((s) => escapeHtml(s)).join(" ")}</div>`
      : "";
    const exits = (attr.exit_layer_stats || []).find(row => row.exit_layer === "预测止盈");
    const exitsHtml = exits
      ? `<div class="muted">预测止盈 ${exits.count} 笔 · 已实现 ¥${Number(exits.total_realized_pnl).toFixed(2)} · 满 5 日 ${exits.verified_count} 笔 · 躲跌 ${exits.dodge_crash_count} / 卖早 ${exits.sold_early_count}</div>`
      : "";
    attrEl.innerHTML = exitsHtml + lossHtml + sugHtml;
  }

  const facEl = $("ev-fac-health-list");
  if (facEl) {
    const fItems = fac.items || [];
    facEl.innerHTML = fItems.length
      ? fItems
          .map((it) => {
            const cls =
              it.health === "healthy"
                ? "badge-active"
                : it.health === "decaying"
                  ? "badge-rejected"
                  : "";
            const icTxt = it.recent_40d_ic != null ? `${it.recent_40d_ic >= 0 ? "+" : ""}${Number(it.recent_40d_ic).toFixed(3)}` : "--";
            return `<span class="badge-pill ${cls}" style="font-size:11px;" title="${escapeHtml(it.name)} 近40日正IC占比 ${it.recent_pos_rate_pct ?? "--"}%">${escapeHtml(it.title)} IC ${icTxt} · ${it.samples || 0}/40${it.is_seed ? " · 种子免休眠" : ""}${it.evidence?.status === "weak" ? " · 两段持续偏弱" : ""}${it.error ? " · " + escapeHtml(it.error) : ""}</span>`;
          })
          .join("")
      : `<span class="muted">暂无因子近40日审计数据</span>`;
  }

  const versions = $("ev-versions");
  if (versions) {
    const label = { active: "活跃", disabled: "停用", candidate: "候选", rejected: "淘汰" };
    const format = (value) => escapeHtml(label[value] || String(value));
    versions.innerHTML = (hub.versions || []).map(v => {
      const action = v.reverted_at ? "已回退" : v.can_revert
        ? `<button type="button" class="btn btn-secondary btn-xs" data-revert="${Number(v.id)}">回退</button>`
        : "已有新版";
      return `<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid #ffffff12">
        <div style="min-width:0;overflow-wrap:anywhere"><b>${escapeHtml(v.label)}</b> · ${format(v.prior)} → ${format(v.current)}
          <div class="muted">${escapeHtml(v.created_at.slice(0,16).replace("T"," "))} · ${escapeHtml(v.reason)}</div>
        </div><span style="flex:none">${action}</span></div>`;
    }).join("") || "暂无变更。晋升、休眠或权重更新后将显示在此处。";
  }

  const activeCnt = rules.filter((r) => r.active).length;
  if ($("ev-rules-badge")) $("ev-rules-badge").textContent = `${activeCnt} 条启用`;
  const rulesEl = $("ev-rules-list");
  if (rulesEl) {
    rulesEl.innerHTML = rules.length
      ? rules
          .map(
            (r) => `<div style="padding:8px 10px;border-radius:8px;border:1px solid rgba(255,255,255,${r.active ? "0.12" : "0.05"});opacity:${r.active ? "1" : "0.55"};background:rgba(255,255,255,0.02);">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:4px;">
                <span style="font-weight:600;color:#f2d594;">${r.source === "llm_reflexion" ? "🧠 AI提炼" : "📊 统计自进化"} · ${escapeHtml(r.condition_text)}</span>
                <button class="btn btn-secondary btn-xs btn-ev-rule-toggle" data-rule-id="${r.id}" data-active="${r.active ? "1" : "0"}" type="button">${r.active ? "已启用" : "已停用"}</button>
              </div>
              <div style="line-height:1.5;">${escapeHtml(r.rule_text)}</div>
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无研判建议，点击上方「刷新全闭环诊断」或「AI 提炼研判建议」生成。</div>`;
  }
}

// A tab lease never starts work directly. Only the scheduler may claim a run.
function connectResearchSession() {
  if (!window.crypto?.getRandomValues) return;
  const tab = Array.from(window.crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
  const url = "/api/system/research-session?tab=" + tab;
  let open = true;
  const pulse = () => {
    if (!open) return;
    fetch(url, {method:"POST", mode:"same-origin"}).then(res => {
      if (res.ok && open && !document.hidden && $("research-status")?.getClientRects().length) loadResearchStatus();
    }).catch(() => {});
  };
  pulse();
  setInterval(pulse, 45000);
  window.addEventListener("pagehide", () => {
    open = false;
    navigator.sendBeacon(url + "&close=true");
  });
  window.addEventListener("pageshow", () => {
    if (!open) { open = true; pulse(); }
  });
}

const researchTasks = {precision_research:"P27 分时筛选与盈亏归因",replay_research:"P26 历史初筛与独立前瞻",minute_research:"P25 分钟验证",short_research:"P24 短线独立验证",expert_research:"P23 专家组合验证",profit_research:"分池盈利验证",daily_diagnostics:"前瞻版本与每日诊断",adaptive_forward:"股票与 ETF 前瞻对照",weekly_validation:"每周滚动与融合验证",events:"政策与传闻",global:"全球市场",attribution:"归因与校准",reflection:"AI 错题反思",
  screen:"量化选股与回测",conditions:"多条件选股",kronos:"Kronos 多周期入库",meta_predict:"五维预测入库",
  analysis:"AI 综合研判",preview:"调仓预览",paper_execute:"模拟买卖",market_quality:"行情核验",sentiment:"收盘情绪",settle_review:"复盘结算",meta_evolve:"五维进化",
  daily_evolution:"每日研究",strategy_comparison:"策略对照",shadow_forward:"影子记账",
  paper_mtm:"持仓估值",monitor_scan:"监控扫描",auto_backup:"数据备份"};

function expertPanel(run) {
  if (!run?.lanes) return "";
  const esc = v => escapeHtml(String(v ?? "—"));
  const pct = x => Number.isFinite(x) ? x.toFixed(2)+"%" : "—";
  const titles = {PRISM:"同池基准", A:"A · 自适应", B:"B · 低换手", C:"C · 动态降险"};
  const pools = Object.entries(run.lanes).map(([key,lane])=>{
    const queue=run.discovery?.[key];
    const models=Object.entries(lane.models).sort(([a],[b])=>Number(b==="PRISM")-Number(a==="PRISM"));
    const rows=models.map(([m,x])=>`<tr><td>${esc(titles[m])}</td><td>${esc(x.rating.grade)}</td>
      <td>${pct(x.oos.net)}</td><td>${x.hold.trades?pct(x.hold.net):"无成交"}</td>
      <td>${x.hold.trades?pct(x.hold.stress):"—"}</td><td>${pct(x.net)}</td>
      <td>${m==="PRISM"?"对照":esc(x.samples)+" / 12"}</td></tr>`).join("");
    const reasons=models.filter(([m])=>m!=="PRISM").map(([m,x])=>
      `<p><b>${esc(m)} · ${x.selected==="candidate"?"影子达标":"观察中"}</b>　留出回撤 ${pct(x.hold.dd)} · 剔除最佳交易 ${pct(x.hold.ex_best)} · 休眠或零仓位 ${esc(x.hold.idle)} / ${esc(x.hold.cycles)} 期 · 成交 ${esc(x.hold.trades)} 笔 · 拦截 ${esc(x.hold.blocked)} 次<br>${esc(x.reasons.join(" · ") || "仅跟踪影子表现")}</p>`).join("");
    const experts=Object.entries(lane.experts).sort((a,b)=>b[1].weight-a[1].weight);
    const active=experts.filter(([,e])=>e.weight>0).map(([n,e])=>esc(n)+" "+pct(e.weight)).join("　");
    return `<article><header><b>${key==="ashare_core"?"股票":"ETF"}</b><small>${lane.due?"下次结算 "+esc(lane.due):"等待已核实的日历"}</small></header>
      <p>${active || "专家休眠 · 暂留现金"}</p>
      <div class="rs-scroll"><table><thead><tr><th>组合</th><th>评级</th><th>样本外</th><th>留出</th><th>双倍成本</th><th>前瞻</th><th>结算期</th></tr></thead><tbody>${rows}</tbody></table></div>
      <details class="expert-${esc(key)}"><summary>专家权重与未通过原因</summary>
      ${reasons}<div class="rs-scroll"><table><thead><tr><th>独立专家</th><th>有效日</th><th>评级</th><th>样本外</th><th>留出</th><th>双倍成本</th></tr></thead>
      <tbody>${experts.map(([name,e])=>`<tr><td>${esc(name)}</td><td>${esc(e.days)}</td><td>${esc(e.grade || "待积累")}</td><td>${pct(e.execution?.oos.net)}</td><td>${pct(e.execution?.hold.net)}</td><td>${pct(e.execution?.hold.stress)}</td></tr>`).join("")}</tbody></table></div>
      ${queue?`<p>扩展初筛 ${esc(queue.screened)} / ${esc(queue.size)} · ${esc(queue.symbol)} ${esc(queue.status)}</p>`:""}</details></article>`;
  }).join("");
  return `<header><b>P23 · 专家组合对照</b><small>${esc(run.day)} · ${esc(run.version)} · 仅研究</small></header>
    <div class="profit-grid expert-pools">${pools}</div>
    <small>字母 A / B / C 为方案代号，评级单列。样本外和留出均为模拟扣费累计收益，双倍成本取留出期。前瞻从 ${esc(run.start)} 独立计期，不改 P22 或模拟盘买卖权限。</small>`;
}

function profitPanel(d) {
  if (!d) return "";
  const esc = value => escapeHtml(String(value ?? "—"));
  const pct = v => Number.isFinite(v) ? esc(v.toFixed(2))+"%" : "—";
  const money = v => Number.isFinite(v) ? esc(v.toLocaleString("zh-CN",{minimumFractionDigits:2, maximumFractionDigits:2})) : "—";
  const pool = k => ({mixed_all:"股票＋ETF",ashare_core:"核心股票",etf_core:"ETF",ashare_broad:"百股池"})[k] || k;
  const a=d.account || {}, run=d.paired, week=d.weekly, scan=d.scan;
  const card = (label, g) => `<article><header>${esc(label)}<b>${esc(g.grade || "待评")}</b></header>
    <small>${esc(g.day)}</small><p>${esc(g.reasons?.join(" · ") || (g.allowed ? "本次买入许可通过，仍需逐笔复核" : "暂无拦截明细"))}</p></article>`;
  const actual=(d.gates || []).map(g=>card(pool(g.pool)+" · PRISM",g)).join("");
  const lanes=Object.entries(run?.lanes || {}).map(([key,l])=>{
    const r=l.ratings.candidate, b=l.ratings.reference, x=run.expansion[key];
    const fields=[["样本外 ICIR",r.icir,b.icir],["样本外年化超额",pct(r.excess),pct(b.excess)],
      ["留出年化超额",pct(r.hold),pct(b.hold)],["DSR",pct(r.dsr*100),pct(b.dsr*100)],
      ["留出跑赢起点",r.starts.positive+"/5",b.starts.positive+"/5"],
      ["前瞻净收益",pct(l.returns.candidate),pct(l.returns.reference)]];
    const exits=Object.entries(l.pending || {}).map(([s,e])=>s+" "+e.reason+" · 等待可成交开盘");
    const last=(l.exits || []).map(e=>e.executed+" "+e.symbol+" "+e.reason);
    return `<article><header>${esc(pool(key))} · ${esc(l.regime)}<b>${esc(l.selected==="candidate"?"影子候选":"影子基准")}</b></header>
      <p>已结算 ${esc(l.samples)} 期 · 近 12 期跑赢 ${esc(l.wins)} 期 / 有仓 ${esc(l.invested)} 期</p>
      <table><thead><tr><th>同池排序验证</th><th>候选 ${esc(r.grade)}</th><th>PRISM ${esc(b.grade)}</th></tr></thead>
      <tbody>${fields.map(row=>"<tr>"+row.map(v=>"<td>"+esc(v)+"</td>").join("")+"</tr>").join("")}</tbody></table>
      <p>${esc(r.reasons.join(" · ") || (l.review?"历史条件通过，仍需独立前瞻检验":"留出收益、起点稳定性或样本量未通过复核"))}</p>
      <small>影子跟随收益 ${pct(l.managed)} · 候选双倍成本 ${pct(l.stress)} · 60 / 120 日回撤 ${pct(l.dd60)} / ${pct(l.dd120)}</small>
      <p>${esc(l.paused || ("冻结 "+l.frozen+" → "+l.due+" · 组内预算 "+pct(l.allocation)))} · ${esc(l.reason)}</p>
      ${l.targets.map(t=>"<small>"+esc(t.symbol)+"　"+pct(t.weight)+"　"+esc(t.reasons.join(" · "))+"</small>").join("")}
      <p>${esc([...exits,...last].join(" · ") || "尚无提前退出记录")}</p>
      <small>${key==="ashare_core"?"有行业记录 "+esc(l.coverage.industry_days)+"/"+esc(l.bars)+" 日 · 基本面待核 "+esc(l.unverified)+" 只<br>":""}
      扩展目录 ${esc(x.size)}/${esc(x.target)} · 初筛 ${esc(x.screened)} 只 · ${esc(x.source)}</small></article>`;
  }).join("");
  const loss=(a.items || []).slice(0,5).map(t=>`<tr><td>${esc(t.name)}</td><td>${t.held?"持有":"已平仓"}</td>
    <td>¥${money(t.pnl)}</td><td>${t.held ? esc(t.price)+" / "+esc(t.stop) : "—"}</td></tr>`).join("");
  return `<section class="profit-panel"><header><b>盈利能力诊断</b><small>P22　仅影子研究 · 不下单</small></header>
    ${d.issue ? "<p>"+esc(d.issue)+"</p>" : ""}
    <p>${esc(d.daily?.day || "最近进化")} · ${esc(d.daily?.action || "等待当日研究")} · 正式晋升 ${esc(d.daily?.promoted)}</p>
    <div class="profit-grid">${actual}${week?.day?card("周度融合 · 仅研究",week):""}</div>
    ${scan?.stamp ? "<p>上次盘中评估 "+esc(scan.stamp)+" · "+esc(scan.summary || scan.state)+"</p><small>"+esc(scan.notes.join(" · "))+"</small>" : ""}
    ${a.issue?"<p>"+esc(a.issue)+"</p>":loss?`<div class="rs-scroll"><table><caption>模拟账户 #${esc(a.account)} · 合计 ¥${money(a.total)} · 最大单项占亏损合计 ${pct(a.concentration)}</caption>
    <thead><tr><th>按盈亏升序 · 前五</th><th>状态</th><th>含费损益</th><th>账面价 / 止损线</th></tr></thead><tbody>${loss}</tbody></table></div>`:""}
    <header><b>P27 · 分时筛选与盈亏归因</b><small>仅研究 · 不下单</small></header>
    ${window.shortDesk?.precisionPanel?.(d.precision)||""}
    <header><b>P26 · 历史初筛与独立前瞻</b><small>仅研究 · 不下单</small></header>
    ${window.shortDesk?.replayPanel?.(d.replay)||""}
    <header><b>P25 · 分钟验证</b><small>仅研究 · 不下单</small></header>
    ${window.shortDesk?.minutePanel?.(d.minute)||""}
    ${window.shortDesk?.panel(d.short)||""}
    ${expertPanel(d.experts)}
    <header><b>分池前瞻对照</b><small>${run?esc(run.day)+" · 版本 "+esc(run.version):"等待首次盘后验证"}</small></header>
    ${run?.reset?"<p>协议或因子发生变化，已归档旧版，独立重新计期。</p>":""}
    <div class="profit-grid paired">${lanes}</div>
    <small>历史评级仅衡量同池排序。切换影子候选还需 A/B、DSR ≥ 50%、留出超额为正且 5 个起点至少 3 个跑赢、至少 12 期前瞻及回撤与成本检验。扩展目录只作筛查，不参与本期评级。</small></section>`;
}

function researchStatusHtml(d) {
  const esc = v => escapeHtml(String(v ?? "—"));
  const label = k => esc(researchTasks[k] || k);
  const states = {disabled:"未启用", offline:"等待页面连接", holiday:"休市", done:"今日完成",
    running:"正在执行", resuming:"等待接续", retry:"等待补跑", failed:"需检查", due:"即将执行", waiting:"等待收盘"};
  const next = d.state === "offline" ? "页面未连接" : d.retry_at ? "补跑 " + d.retry_at.slice(11,16) :
    d.current ? (researchTasks[d.current] || d.current) : d.next_day ? d.next_day + " " + d.time : "请在设置中开启";
  const rows = d.pairs.map(p => {
    const line = (title,m) => m ? `<tr><td>${title}</td><td>${esc(m.n)}</td><td>${esc(m.net)}%</td><td>${esc(m.drawdown)}%</td><td>${esc(m.win)}%</td></tr>` : "";
    const route = p.route === "seed" ? "已回退至种子" : p.route === "icir" ? "跟踪进化组" : "未冻结保护组";
    return `<section class="rs-pair">
      <header><b>${Number(p.horizon)} 日对照</b><span>${esc(p.n)} 期 · ${p.n < 6 ? "样本不足" : "同版本跟踪"}</span></header>
      <strong>${p.gap == null ? "等待结算" : (p.gap>0?"+":"")+esc(p.gap)+" 个百分点"}</strong>
      <small>${p.n ? "进化组累计收益差 · 跑赢 "+esc(p.wins)+" 期" : "进化组与种子组暂无配对收益"}</small>
      <small>${p.due ? "到期 "+esc(p.due) : "等待新信号"} · ${route}</small>
      ${p.n ? `<div class="rs-scroll"><table><thead><tr><th>组合</th><th>期数</th><th>净收益</th><th>回撤</th><th>胜率</th></tr></thead>
        <tbody>${line("种子",p.seed)}${line("进化",p.icir)}${line("保护",p.guard)}</tbody></table></div>` : ""}
    </section>`;
  }).join("");
  const shadow = d.shadow;
  const logs = d.recent.map(r => {
    const error = r.failed.map(k => label(k)+" · "+esc(r.reasons[k])).join(" / ");
    const note = r.decision ? " · "+esc(({active:"晋升",candidate:"候选",rejected:"淘汰",skipped:"复用",exhausted:"模板用完"})[r.decision] || r.decision)
      +" · 新增预测 "+esc(r.created)+" · 休眠 "+esc(r.hibernated) : "";
    return `<li><b>${esc(r.day)} · 第 ${esc(r.attempt)} 次${r.resumed?" · 接续":""}</b> · ${(r.elapsed_ms/1000).toFixed(1)} 秒${note}
      <div>${error || "成功"}${r.blocked.length ? " · 受阻 "+r.blocked.map(label).join("、") : ""}</div></li>`;
  }).join("");
  return `<div class="rs-head"><b>自动研究 · ${esc(states[d.state])}</b><span>${esc(next)}（北京时间）</span></div>
    <div class="rs-caption">${d.interface_only?"仅工作台打开时":"后端运行时"} · 最近完整执行 ${esc(d.last_success || "暂无")} · 影子账本 ${esc(shadow.day || "待建立")}
    ${shadow.rollback ? " · 已回滚 "+esc(shadow.rollback.reason) : shadow.day ? " · 暂停 "+Number(shadow.paused)+" 组" : ""}</div>
    <details class="focus-pairs"><summary>查看各周期对照</summary><div class="rs-pairs">${rows}</div></details>
    ${d.issues.length ? `<div class="rs-warn">${d.issues.map(esc).join("　·　")}</div>` : ""}
    <details class="lab-method"><summary>运行记录与统计口径 · ${d.recent.length} 次</summary>
      <ol>${logs || "<li>尚无定时执行记录</li>"}</ol>
      同业池最新连续版本，使用已结算的扣费收益。胜率按正收益期数计算，回撤按结算点计算。保护组只统计事先冻结选择的期数。对照不足 6 期时仅展示样本。仅作研究，不下单。
    </details>`;
}

function updateResearchSection(el, html) {
  if (!el || el.dataset.rendered === html) return;
  const open = new Set([...el.querySelectorAll("details")].flatMap((x,i)=>x.open?[i+"/"+x.className]:[]));
  const scroll = el.querySelector("ol")?.scrollTop;
  el.innerHTML = html;
  el.dataset.rendered = html;
  el.querySelectorAll("details").forEach((x,i)=>{x.open=open.has(i+"/"+x.className);});
  if (scroll && el.querySelector("ol")) el.querySelector("ol").scrollTop = scroll;
}

let researchRequest = 0;
async function loadResearchStatus() {
  const el = $("research-status");
  if (!el) return;
  const seq = ++researchRequest;
  try {
    const res = await fetch("/api/system/research-status");
    if (!res.ok) throw new Error();
    const data = await res.json();
    if (seq !== researchRequest) return;
    const summary = researchStatusHtml(data);
    const report = profitPanel(data.profit);
    updateResearchSection(el, summary);
    updateResearchSection($("research-profit"), report);
    $("research-error").textContent = "";
  } catch {
    if (seq === researchRequest) $("research-error").textContent = "状态读取失败，保留上次结果，请刷新诊断。";
  }
}

async function loadEvolutionHub(refresh = false) {
  loadResearchStatus();
  const btn = $("btn-ev-hub-refresh");
  if (refresh && btn) {
    btn.disabled = true;
    btn.textContent = "诊断中...";
  }
  try {
    const res = await fetch(`/api/evolution/hub?refresh=${refresh ? "true" : "false"}`);
    if (res.ok) renderEvolutionHub(await res.json());
  } catch {
    // ignore
  } finally {
    if (refresh && btn) {
      btn.disabled = false;
      btn.textContent = "🔄 刷新全闭环诊断";
    }
  }
}

async function runEvolutionReflexion() {
  const btn = $("btn-ev-hub-reflexion");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "🧠 DeepSeek 反思提炼中...";
  }
  try {
    const res = await fetch("/api/evolution/reflexion", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ llm_model: "deepseek-flash" }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "AI 反思提炼失败");
    await loadEvolutionHub(false);
    await showNoticeModal(
      `已从近期预测错题与模拟盘亏损中提炼 ${data.distilled_count || 0} 条研判建议，并自动同步至 TradingAgents AI 研判记忆！`,
      { title: "AI 研判建议提炼完成", type: "success" },
    );
  } catch (err) {
    await showNoticeModal(`AI 研判建议提炼失败：${err.message}`, { title: "提炼失败", type: "error" });
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🧠 AI 提炼研判建议";
    }
  }
}

async function addMetaEvent() {
  const title = ($("ev-title")?.value || "").trim();
  const raw_text = ($("ev-text")?.value || "").trim();
  const event_type = $("ev-type")?.value || "industry_catalyst";
  const symbol_scope = ($("ev-scope")?.value || "MARKET").trim();
  const use_ai = Boolean($("ev-use-ai")?.checked);
  if (title.length < 2 && raw_text.length < 2) {
    if (use_ai) {
      if ($("meta-status")) {
        $("meta-status").textContent = "输入留空，已自动转入 AI 全网搜集政策/小作文并量化打分...";
      }
      return autoFetchEvents();
    }
    await showNoticeModal(
      "请填写事件标题或粘贴正文；若希望让系统自动搜集筛选最新新闻，请勾选「DeepSeek 自动量化打分」后再点投喂。",
      { title: "投喂提示", type: "warn" },
    );
    return;
  }
  const btn = $("btn-ev-add");
  btn.disabled = true;
  if ($("meta-status")) {
    $("meta-status").textContent = title ? "正在量化打分并入库..." : "正在由 AI 自动总结标题并量化打分...";
  }
  try {
    const res = await fetch("/api/meta/events", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, raw_text, event_type, symbol_scope, use_ai }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "录入失败");
    $("ev-title").value = "";
    $("ev-text").value = "";
    renderMetaOverview(data.overview);
    const savedTitle = data.event?.title || title;
    if ($("meta-status")) {
      $("meta-status").textContent = `✓ 已入库「${savedTitle}」`;
    }
    await showNoticeModal(
      `事件标题：${savedTitle}\n量化分：${data.event?.score ?? "--"} · 半衰期：${data.event?.half_life_days ?? "--"} 天\n逻辑：${data.event?.ai_reasoning || "已完成量化评估"}`,
      { title: "事件已量化入库", type: "ok" },
    );
  } catch (err) {
    await showNoticeModal(`录入失败: ${err.message}`, { title: "录入失败", type: "err" });
  } finally {
    btn.disabled = false;
  }
}

async function runMetaPredict() {
  const sym = ($("meta-symbol")?.value || state.canonicalKey || "600519").trim();
  const horizon_days = Number($("meta-horizon")?.value || 1);
  const use_kronos = Boolean($("meta-use-kronos")?.checked);
  const btn = $("btn-meta-predict");
  btn.disabled = true;
  $("meta-status").textContent = `正在采集 5 维信号并计算 ${sym} 融合预测...`;
  try {
    const res = await fetch("/api/meta/predict", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: sym, horizon_days, use_kronos }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "预测失败");
    renderMetaOverview(data.overview);
    const stepsTxt = (data.prereq_steps || []).length ? `（已自动前置：${data.prereq_steps.join(" · ")}）` : "";
    $("meta-status").textContent = `${data.forecast?.already_frozen ? "保留已冻结的收盘快照" : "已冻结 5 维快照入库"}：#${data.forecast?.id}，到期日 ${data.forecast?.target_date}${stepsTxt}`;
  } catch (err) {
    $("meta-status").textContent = `5 维预测失败: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function runMetaPredictWatchlist() {
  const horizon_days = Number($("meta-horizon")?.value || 1);
  const use_kronos = Boolean($("meta-use-kronos")?.checked);
  const btn = $("btn-meta-predict-all");
  if (btn) btn.disabled = true;
  $("meta-status").textContent = "正在为全部自选股/ETF 批量采集 5 维信号并锁定预测快照（请稍候）...";
  try {
    const res = await fetch("/api/meta/predict-watchlist", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ horizon_days, use_kronos }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "批量预测失败");
    if (data.overview) renderMetaOverview(data.overview);
    const stepsPrefix = (data.prereq_steps || []).length ? `[自动前置：${data.prereq_steps.join(" → ")}] ` : "";
    const skipHint = data.skipped_count > 0 ? "（若跳过的是此前已到期未结算的旧预测，请先点一次「⚡ 结算残差并每日进化」即可释放名额）" : "";
    const msg = `${stepsPrefix}批量入库完成：新增 ${data.created_count} 只自选 ${horizon_days} 天预测，跳过已有待进化 ${data.skipped_count} 只${skipHint}${data.failed_count ? `，加载失败 ${data.failed_count} 只` : ""}。`;
    $("meta-status").textContent = msg;
    await showNoticeModal(
      `${msg}\n\n到期（15:10 收盘后）点击一次「⚡ 结算残差并每日进化」，全部样本将同时驱动 Meta-Alpha 5 维权重进化！`,
      { title: "全自选 5 维批量预测完成", type: data.created_count > 0 ? "ok" : "info" },
    );
  } catch (err) {
    $("meta-status").textContent = `全自选批量预测失败: ${err.message}`;
    await showNoticeModal(`全自选批量预测失败: ${err.message}`, { title: "批量预测异常", type: "err" });
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function runMetaEvolve() {
  const btn = $("btn-meta-evolve");
  btn.disabled = true;
  $("meta-status").textContent = "正在结算到期预测残差并执行 Hedge 权重自进化...";
  try {
    const res = await fetch("/api/meta/evolve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const data = await res.json();
    renderMetaOverview(data.overview);
    loadEvolutionHub(false);
    const stepsTxt = (data.prereq_steps || []).length ? `（${data.prereq_steps.join(" · ")}）` : "";
    let msg = `进化完成：新结算 ${data.evolved_count} 条，跳过未到期 ${data.skipped_count} 条${stepsTxt}`;
    if (data.evolved_count === 0 && data.overview?.next_due_date) {
      msg += `（最早到期日 ${data.overview.next_due_date} 15:10 后自动学习）`;
    }
    $("meta-status").textContent = msg;
  } finally {
    btn.disabled = false;
  }
}

async function exportA800Dataset() {
  const res = await fetch("/api/meta/export-a800", { method: "POST" });
  const data = await res.json();
  $("meta-status").textContent = `导出 ${data.row_count} 条特征样本：${data.parquet_path || data.csv_path}（${data.parquet_note}）`;
}

async function autoFetchEvents() {
  const btn = $("btn-ev-auto");
  const sym = ($("meta-symbol")?.value || state.canonicalKey || "").trim();
  const customQuery = ($("ev-title")?.value || "").trim();
  btn.disabled = true;
  btn.textContent = "⏳ AI 搜集中...";
  $("meta-status").textContent = "正在全网搜集最新宏观会议、政策与传闻并由 DeepSeek 提炼量化打分...";
  try {
    const res = await fetch("/api/meta/events/auto-fetch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: sym || null, custom_query: customQuery }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "自动搜集失败");
    if (data.overview) renderMetaOverview(data.overview);
    const msg = data.message || `已自动入库 ${data.added_count} 条事件`;
    $("meta-status").textContent = msg;
    const titlesPreview = (data.events || []).map((e) => `• ${e.title} (分 ${e.score})`).join("\n");
    await showNoticeModal(
      titlesPreview ? `${msg}\n\n本次入库事件：\n${titlesPreview}` : msg,
      { title: "AI 全网搜集与量化筛选完成", type: data.added_count > 0 ? "ok" : "info" },
    );
  } catch (err) {
    $("meta-status").textContent = `AI 自动搜集失败: ${err.message}`;
    await showNoticeModal(`AI 自动搜集失败: ${err.message}`, { title: "搜集异常", type: "err" });
  } finally {
    btn.disabled = false;
    btn.textContent = "AI 自动全网搜集政策/小作文";
  }
}

/* ---------- Events & Tab Switching ---------- */

function switchTab(tabId) {
  if ($("tab-" + tabId)?.classList.contains("active")) return;
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tabId));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabId}`));
  window.Atlas?.syncClock?.();
  if (tabId !== "nebula") window.nebulaUI?.stopFlows?.();
  flushPanel(tabId);
  if (tabId === "nebula") {
    window.nebulaUI?.refresh();
    window.nebulaUI?.scheduleDraw();
  }
  if (tabId === "dashboard") {
    renderDashboard();
  }
  if (tabId === "workbench") {
    revealCurrentChip();
    requestAnimationFrame(() => {
      fitChart(state.chart);
      if (state.histBars.length) renderChart();
      fitChart(state.taChart);
    });
  }
  if (tabId === "quant") {
    updateLab();
    updateShadow();
    requestAnimationFrame(() => fitChart(state.quantChart));
    loadFactorLibrary();
    loadStorageStats();
    enterScreen("quant");
    if ($("quant-custom").open) enterScreen("cond");
  }
  if (tabId === "review") {
    requestAnimationFrame(() => {
      fitChart(state.reviewTrendChart);
      fitChart(state.reviewPieChart);
      fitChart(state.reviewBarChart);
    });
    loadReviewDashboard();
  }
  if (tabId === "paper") {
    if ($("p-ord-symbol") && state.canonicalKey) {
      $("p-ord-symbol").value = state.canonicalKey;
    }
    if ($("m-symbol") && state.canonicalKey) {
      $("m-symbol").value = state.canonicalKey;
    }
    requestAnimationFrame(() => {
      fitChart(state.paperChart);
      if (state.paperSnapshot?.nav_history) renderPaperNavChart(state.paperSnapshot.nav_history);
    });
    loadPaperAccounts();
    loadMonitorOverview();
    if ($("paper-radar").open && !state.radarLoaded) {
      runTechnicalRadar();
    }
  }
  if (tabId === "alpha") {
    if ($("meta-symbol") && state.canonicalKey) {
      $("meta-symbol").value = state.canonicalKey;
    }
    if ($("meta-symbol-badge") && state.canonicalKey) {
      $("meta-symbol-badge").textContent = `当前联动：${state.name || state.canonicalKey} (${state.canonicalKey})`;
    }
    requestAnimationFrame(() => {
      fitChart(state.sentimentChart);
      fitChart(state.metaWeightsChart);
      fitChart(state.metaAccuracyChart);
    });
    loadSentimentLatest();
    loadMetaOverview();
  }
}

async function sendDrawerChat(customQuestion) {
  const inputEl = $("drawer-chat-input");
  const question = (customQuestion || inputEl?.value || "").trim();
  if (!question) return;
  if (!customQuestion && inputEl) inputEl.value = "";

  const box = $("drawer-chat-messages");
  if (!box) return;
  box.insertAdjacentHTML("beforeend", `<div class="chat-bubble user">${escapeHtml(question)}</div>`);
  const waitId = `drawer-wait-${Date.now()}`;
  box.insertAdjacentHTML(
    "beforeend",
    `<div id="${waitId}" class="chat-bubble assistant muted">正在结合 ${escapeHtml(state.name || state.canonicalKey)} 行情与 Kronos 数据解答...</div>`,
  );
  box.scrollTop = box.scrollHeight;

  const btnSend = $("btn-drawer-send");
  if (btnSend) btnSend.disabled = true;

  const lastHist = (state.histBars || [])[(state.histBars || []).length - 1];
  const f = state.forecast;
  const kronosSummary = f
    ? `${f.pred_len}日上涨概率 ${(f.up_probability * 100).toFixed(1)}%, 中位预期 ${fmtPct(f.expected_return_pct)}, P10~P90 ${fmtPct(f.p10_return_pct)}~${fmtPct(f.p90_return_pct)}`
    : "";

  try {
    const res = await fetch("/api/agent/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        symbol: state.canonicalKey,
        name: state.name,
        last_date: lastHist?.date || "",
        last_close: lastHist?.close ?? null,
        report_text: state.lastAgentReport || "",
        kronos_summary: kronosSummary,
        history: state.chatHistory,
        question,
        llm_model: getHelperLlmModel(),
      }),
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch {
      // non-JSON
    }
    if (!res.ok) throw new Error(data.detail || rawText.slice(0, 200) || `HTTP ${res.status}`);
    const waitEl = $(waitId);
    if (waitEl) {
      waitEl.classList.remove("muted");
      waitEl.innerHTML = `<div class="markdown-body">${renderMarkdown(data.reply)}</div>`;
    }
    state.chatHistory.push({ role: "user", content: question }, { role: "assistant", content: data.reply });
  } catch (err) {
    const waitEl = $(waitId);
    if (waitEl) {
      waitEl.classList.remove("muted");
      waitEl.innerHTML = `<span class="up">提问失败: ${escapeHtml(err.message)}</span>`;
    }
  } finally {
    if (btnSend) btnSend.disabled = false;
    box.scrollTop = box.scrollHeight;
  }
}

function initEvents() {
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => switchTab(tab.dataset.tab));
  });

  $("kline-ind-bar")?.addEventListener("click", (e) => {
    const indBtn = e.target.closest(".ind-pill[data-ind]");
    if (indBtn) {
      state.subIndicator = indBtn.dataset.ind;
      document.querySelectorAll("#kline-ind-bar .ind-pill[data-ind]").forEach((b) => {
        b.classList.toggle("active", b === indBtn);
      });
      renderChart();
      return;
    }
  });
  $("btn-toggle-boll")?.addEventListener("click", () => {
    state.showBoll = !state.showBoll;
    $("btn-toggle-boll")?.classList.toggle("gold-active", state.showBoll);
    renderChart();
  });
  $("btn-expand-kline")?.addEventListener("click", () => {
    const pane = $("chart-pane-card");
    if (!pane) return;
    const expanded = pane.classList.toggle("chart-expanded");
    $("btn-expand-kline").textContent = expanded ? "✕ 还原图表" : "⛶ 放大图表";
    requestAnimationFrame(() => state.chart?.resize());
  });

  $("watchlist-bar").addEventListener("click", (e) => {
    const delBtn = e.target.closest(".chip-del");
    if (delBtn) {
      e.stopPropagation();
      removeFromWatchlist(delBtn.dataset.key).catch((err) => {
        $("active-meta").textContent = `移出自选失败: ${err.message}`;
      });
      return;
    }
    const mainBtn = e.target.closest(".chip-main");
    if (!mainBtn) return;
    $("symbol-search").value = mainBtn.dataset.key || mainBtn.dataset.code;
    loadSymbol(mainBtn.dataset.key);
  });
  $("board-watchlist").addEventListener("click", e => {
    const btn = e.target.closest("button[data-key]");
    if (!btn) return;
    if (btn.classList.contains("chip-del")) {
      removeFromWatchlist(btn.dataset.key).catch(err=>{ $("active-meta").textContent = err.message; });
    } else showBoard(btn.dataset.key.slice(4));
  });
  $("btn-board-detail").addEventListener("click",()=>showBoard(state.canonicalKey.slice(4)));
  $("btn-toggle-watch").addEventListener("click", toggleCurrentWatchlist);
  $("btn-live-refresh")?.addEventListener("click", () => refreshActiveSymbolLive({ manual: true }));
  $("btn-live-toggle")?.addEventListener("click", () => {
    state.liveRefreshEnabled = !state.liveRefreshEnabled;
    localStorage.setItem("qh_live_refresh", state.liveRefreshEnabled ? "1" : "0");
    updateLiveToggleUI();
    if (state.liveRefreshEnabled && isAshareTradingSession()) {
      refreshActiveSymbolLive({ manual: true });
    }
  });
  for (const key of ["quant","review"]) {
    const button = $(key + "-more");
    button.addEventListener("click", () => {
      const expand = button.getAttribute("aria-expanded") !== "true";
      syncCompactRows(key, Number(button.dataset.total), expand);
      if (!expand) button.scrollIntoView({block:"nearest"});
    });
  }
  $("paper-radar").addEventListener("toggle", event => {
    if (event.target.open && !state.radarLoaded && !$("btn-radar-scan").disabled) runTechnicalRadar();
  });
  $("quant-custom").addEventListener("toggle", event => {
    if (event.target.open) enterScreen("cond");
  });
  document.querySelectorAll(".focus-fold, .focus-row").forEach(detail => {
    detail.addEventListener("toggle", () => {
      if (detail.open) queueChartLayout();
    });
  });
  $("btn-quick-paper-buy")?.addEventListener("click", () => {
    const target = state.canonicalKey || state.symbol;
    if ($("p-ord-symbol")) $("p-ord-symbol").value = target;
    if ($("p-ord-side")) $("p-ord-side").value = "buy";
    if ($("p-ord-rationale")) $("p-ord-rationale").value = "工作台快捷建仓";
    switchTab("paper");
    showOrderForm();
  });

  $("paper-account-select")?.addEventListener("change", (e) => {
    state.paperAccountId = Number(e.target.value);
    loadPaperSnapshot(state.paperAccountId);
  });
  $("btn-paper-new")?.addEventListener("click", createNewPaperAccount);
  $("btn-paper-submit")?.addEventListener("click", submitPaperOrder);
  document.querySelectorAll(".paper-qty-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      if ($("p-ord-qty")) $("p-ord-qty").value = pill.dataset.qty || "100";
    });
  });
  $("btn-paper-forecast")?.addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    const snap = state.paperSnapshot;
    const symbols = (snap?.positions || []).map(p => p.canonical_key);
    if (!symbols.length || snap.account.id !== state.paperAccountId) {
      return showNoticeModal("请先确认当前账户有持仓。", {title:"更新持仓预测", type:"info"});
    }
    const ok = await showConfirmModal(
      `对 ${symbols.length} 只持仓重新运行 Kronos，写入并覆盖同基准日的 1 日和 2 日待结算预测。复盘库由所有模拟账户共享。本操作不会下单。`,
      { title:"更新持仓预测", okText:"重新预测并覆盖", type:"warn" });
    if (!ok) return;
    btn.disabled = true;
    try {
      const res = await fetch("/api/kronos/batch-watchlist", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({symbols, horizons:[1,2], auto_lock:true, overwrite:true, sample_count:20})
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "预测失败");
      const errors = (data.errors || []).map(e => e.symbol).join("、");
      if (snap.account.id === state.paperAccountId) $("paper-auto-plan").textContent = "预测已更新，请重新预览方案。";
      await showNoticeModal(`完成 ${data.forecasted_count}/${symbols.length} 只持仓的预测。${errors ? "失败标的 " + errors : ""} 请预览调仓方案查看触发情况。`,
        {title:"持仓预测结果", type:errors ? "warn" : "ok"});
    } catch (err) {
      await showNoticeModal(err.message, {title:"持仓预测失败", type:"err"});
    } finally { btn.disabled = false; }
  });
  $("btn-paper-auto-preview")?.addEventListener("click", () => runPaperAutoTrade(true));
  $("btn-paper-auto-exec")?.addEventListener("click", async () => {
    const ok = await showConfirmModal(
      `本次选择「${$("p-forecast-exit").selectedOptions[0].textContent}」。${$("p-trim-excess").checked ? "已开启主动降险，超限时即使评级不通过也可能额外减仓。" : "主动降险关闭。"}执行时会重新校验，结果可能与预览不同。未通过组合验证时暂停买入和排名轮动，仍可能模拟止损、止盈。预测止盈与已有退出规则不叠加，按较大卖出数量执行。确认执行？`,
      { title: "确认运行量化自动模拟交易", type: "info", okText: "立即自动买卖" },
    );
    if (ok) runPaperAutoTrade(false);
  });
  $("btn-paper-mtm")?.addEventListener("click", runPaperMtm);
  $("btn-paper-pos-refresh")?.addEventListener("click", runPaperMtm);
  $("paper-pos-sort")?.addEventListener("change", () => renderPaperSnapshot(state.paperSnapshot));
  $("paper-pos-tabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".paper-view-tab");
    if (!btn) return;
    state.paperPosView = btn.dataset.view || "holding";
    renderPaperSnapshot(state.paperSnapshot);
  });
  $("btn-paper-save-risk")?.addEventListener("click", savePaperRisk);
  $("btn-paper-reset")?.addEventListener("click", resetPaperAccount);
  $("paper-positions-body")?.addEventListener("click", (e) => {
    const openBtn = e.target.closest(".btn-paper-open");
    if (openBtn) {
      const sym = openBtn.dataset.symbol;
      if (sym) {
        switchTab("workbench");
        if ($("symbol-search")) $("symbol-search").value = sym;
        loadSymbol(sym);
      }
      return;
    }
    const sellBtn = e.target.closest(".btn-paper-sell");
    if (!sellBtn) return;
    $("p-ord-symbol").value = sellBtn.dataset.symbol;
    $("p-ord-side").value = "sell";
    $("p-ord-qty").value = sellBtn.dataset.qty || "100";
    $("p-ord-rationale").value = "持仓平仓";
    showOrderForm();
  });
  $("btn-m-add")?.addEventListener("click", addMonitorRule);
  $("btn-m-scan")?.addEventListener("click", scanMonitorRules);
  $("m-type")?.addEventListener("change", (e) => {
    const defVal = MONITOR_RULE_DEFAULTS[e.target.value];
    if ($("m-threshold") && defVal !== undefined) {
      $("m-threshold").value = String(defVal);
    }
  });
  $("btn-radar-scan")?.addEventListener("click", runTechnicalRadar);
  $("radar-list")?.addEventListener("click", (e) => {
    const ruleBtn = e.target.closest(".btn-radar-rule");
    if (ruleBtn) {
      if ($("m-symbol")) $("m-symbol").value = ruleBtn.dataset.symbol;
      if ($("m-type")) {
        $("m-type").value = "vol_surge";
        if ($("m-threshold")) $("m-threshold").value = String(MONITOR_RULE_DEFAULTS.vol_surge);
      }
      $("paper-notify").open = true;
      $("m-symbol")?.focus();
      return;
    }
    const openBtn = e.target.closest(".btn-radar-open");
    if (openBtn) {
      const sym = openBtn.dataset.symbol;
      document.querySelector('.tab[data-tab="workbench"]')?.click();
      $("symbol-search").value = sym;
      loadSymbol(sym);
    }
  });
  $("m-rules-list")?.addEventListener("click", async (e) => {
    const tog = e.target.closest(".btn-m-toggle");
    if (tog) {
      await fetch(`/api/monitor/rules/${tog.dataset.id}/toggle`, { method: "POST" });
      await loadMonitorOverview();
      return;
    }
    const del = e.target.closest(".btn-m-del");
    if (del) {
      await fetch(`/api/monitor/rules/${del.dataset.id}`, { method: "DELETE" });
      await loadMonitorOverview();
    }
  });
  $("btn-wh-save")?.addEventListener("click", saveWebhooks);
  $("btn-wh-test")?.addEventListener("click", testWebhooks);

  $("btn-sent-refresh")?.addEventListener("click", refreshSentiment);
  $("btn-ev-add")?.addEventListener("click", addMetaEvent);
  $("btn-ev-auto")?.addEventListener("click", autoFetchEvents);
  $("meta-events-list")?.addEventListener("click", async (e) => {
    const del = e.target.closest(".btn-ev-del");
    if (!del) return;
    const res = await fetch(`/api/meta/events/${del.dataset.id}`, { method: "DELETE" });
    if (res.ok) {
      const data = await res.json();
      renderMetaOverview(data.overview);
    }
  });
  $("btn-meta-predict")?.addEventListener("click", runMetaPredict);
  $("btn-meta-predict-all")?.addEventListener("click", runMetaPredictWatchlist);
  $("btn-meta-evolve")?.addEventListener("click", runMetaEvolve);
  $("btn-meta-export")?.addEventListener("click", exportA800Dataset);
  $("btn-calibration-mode")?.addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    const active = btn.dataset.paused === "true";
    btn.disabled = true;
    try {
      const res = await fetch("/api/evolution/calibration", {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({active})
      });
      if (!res.ok) throw new Error("更新校准模式失败");
      await loadEvolutionHub(false);
    } catch (err) {
      await showNoticeModal(err.message, {title:"校准模式", type:"err"});
    } finally { btn.disabled = false; }
  });
  $("ev-versions")?.addEventListener("click", async (event) => {
    const btn = event.target.closest("button[data-revert]");
    if (!btn || !await showConfirmModal("恢复这次变更之前的因子状态或五维权重？预测、结算和模拟成交记录会保留。", {title:"确认回退"})) return;
    btn.disabled = true;
    try {
      const response = await fetch(`/api/evolution/versions/${Number(btn.dataset.revert)}/revert`, {method:"POST"});
      if (!response.ok) throw new Error((await response.json()).detail || "回退失败");
      await Promise.allSettled([loadEvolutionHub(), loadFactorLibrary(), loadMetaOverview()]);
    } catch (err) {
      await showNoticeModal(err.message, {title:"回退失败", type:"error"});
      await loadEvolutionHub();
    } finally {
      btn.disabled = false;
    }
  });
  $("btn-ev-hub-refresh")?.addEventListener("click", () => loadEvolutionHub(true));
  $("btn-ev-hub-reflexion")?.addEventListener("click", runEvolutionReflexion);
  $("ev-rules-list")?.addEventListener("click", async (e) => {
    const btn = e.target.closest(".btn-ev-rule-toggle");
    if (!btn) return;
    const rid = Number(btn.dataset.ruleId);
    const nextActive = btn.dataset.active !== "1";
    btn.disabled = true;
    try {
      const res = await fetch(`/api/evolution/rules/${rid}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ active: nextActive }),
      });
      if (res.ok) await loadEvolutionHub(false);
    } finally {
      btn.disabled = false;
    }
  });
  $("btn-refresh-global")?.addEventListener("click", () => loadGlobalMarkets(true));

  $("pred-len").addEventListener("change", () => {
    if (!state.promptEdited) {
      $("agent-prompt").value = buildTemplate(state.activeTpl);
    }
  });
  $("btn-kronos").addEventListener("click", runKronosForecast);
  $("btn-lock-kronos").addEventListener("click", lockCurrentKronosForecast);
  $("btn-lock-ta-chart")?.addEventListener("click", lockTaChartPrediction);
  $("btn-batch-kronos-watch")?.addEventListener("click", batchForecastWatchlist);
  $("btn-toggle-scale").addEventListener("click", () => {
    if (!state.displayIndex) return;
    state.showIndexScale = !state.showIndexScale;
    updateCloseKpi();
    renderChart();
    if (state.taSnapshot && state.taSnapshot.canonicalKey === state.canonicalKey) {
      state.taSnapshot.showIndexScale = state.showIndexScale;
    }
    if (state.taExtract) renderTaChart(state.taExtract, state.taSnapshot);
  });
  $("btn-show-ta-chart")?.addEventListener("click", showTaChart);
  $("btn-hide-ta-chart")?.addEventListener("click", () => {
    $("ta-chart-wrap")?.classList.add("hidden");
  });
  $("btn-refresh-ta-chart").addEventListener("click", () => {
    const snap = state.taSnapshot;
    if (snap?.reportText) {
      extractTaVisualization(snap.reportText, snap);
    } else if (state.lastAgentReport) {
      extractTaVisualization(state.lastAgentReport);
    } else {
      $("ta-chart-meta").textContent = "请先点击右侧「开始 AI 研判」生成分析报告。";
    }
  });

  document.querySelectorAll(".quick-prompts .chip-sm").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".quick-prompts .chip-sm").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.activeTpl = btn.dataset.tpl;
      state.promptEdited = false;
      syncAgentSummary();
      $("agent-prompt").value = buildTemplate(btn.dataset.tpl);
      if ($("agent-status")) {
        $("agent-status").textContent = `已切换模板「${btn.textContent.trim()}」，点击「▶ 开始 AI 研判」执行`;
      }
    });
  });

  syncAgentSummary();
  $("agent-options").addEventListener("change", syncAgentSummary);
  $("agent-prompt").addEventListener("input", () => {
    state.promptEdited = true;
    syncAgentSummary();
  });

  $("btn-run-agent").addEventListener("click", runTradingAgent);
  $("btn-stop-agent").addEventListener("click", () => state.agentAbort?.abort());
  $("btn-chat-send").addEventListener("click", () => sendAgentChat());
  $("btn-chat-clear").addEventListener("click", clearAgentChat);
  $("chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendAgentChat();
    }
  });
  document.querySelectorAll(".chat-quick-btn").forEach((btn) => {
    btn.addEventListener("click", () => sendAgentChat(btn.dataset.q));
  });
  $("btn-settle").addEventListener("click", settlePredictions);
  $("btn-refresh-review").addEventListener("click", loadReviewDashboard);
  $("review-engine-filter")?.addEventListener("change", loadReviewDashboard);
  $("review-status-filter")?.addEventListener("change", loadReviewDashboard);
  $("review-limit-select")?.addEventListener("change", loadReviewDashboard);
  $("btn-close-drilldown")?.addEventListener("click", () => {
    $("review-drilldown-box")?.classList.add("hidden");
  });
  document.querySelectorAll(".kpi-clickable[data-drill]").forEach((card) => {
    card.addEventListener("click", () => {
      const d = state.reviewData;
      if (!d) return;
      const mode = card.dataset.drill;
      const recs = d.records || [];
      const pStats = d.analytics?.period_stats || {};
      if (mode === "latest") {
        const dt = pStats.latest_day?.date_label;
        openReviewDrilldown(`最近一日 (${dt || "--"}) 预测明细`, dt && dt !== "--" ? recs.filter((r) => String(r.target_date || "").slice(0, 10) === dt) : []);
      } else if (mode === "week") {
        const dt = pStats.latest_day?.date_label;
        if (dt && dt !== "--") {
          const cutoff = new Date(Date.parse(dt) - 6 * 86400 * 1000).toISOString().slice(0, 10);
          openReviewDrilldown(`本周近 7 天 (${pStats.week?.date_label || "--"}) 预测明细`, recs.filter((r) => String(r.target_date || "").slice(0, 10) >= cutoff && r.status === "settled"));
        } else {
          openReviewDrilldown("本周近 7 天预测明细", []);
        }
      } else if (mode === "pending") {
        openReviewDrilldown("待到期结算预测明细", recs.filter((r) => r.status === "pending"));
      } else {
        openReviewDrilldown("全部已结算预测明细", recs.filter((r) => r.status === "settled"));
      }
    });
  });
  $("btn-toggle-manual").addEventListener("click", () => {
    $("rec-symbol").value = state.canonicalKey;
    $("manual-record-card").classList.toggle("hidden");
  });
  $("btn-submit-record").addEventListener("click", submitManualRecord);

  $("btn-quant-sync").addEventListener("click", syncQuantPool);
  $("btn-quant-screen").addEventListener("click", runQuantScreen);
  $("quality-local").addEventListener("click", () => updateMarketQuality());
  $("quality-cross").addEventListener("click", () => updateMarketQuality(true));
  $("shadow-run").addEventListener("click", () => updateShadow(true));
  $("lab-review").addEventListener("click", () => updateLab("review"));
  $("lab-ensemble").addEventListener("click", () => updateLab("ensemble"));
  $("lab-track").addEventListener("click", () => updateLab("track"));
  for (const id of ["lab-pool", "lab-horizon"]) {
    $(id).addEventListener("change", () => {
      displayedResults.delete($("lab-history"));
      $("lab-history").innerHTML = $("lab-results").innerHTML = $("lab-status").textContent = "";
      updateLab();
    });
  }
  $("btn-parquet-rebuild")?.addEventListener("click", rebuildParquetStore);
  $("btn-fund-sync")?.addEventListener("click", syncFundamentals);
  $("quote-modes")?.addEventListener("click", async event => {
    const mode = event.target.closest("[data-source-mode]")?.dataset.sourceMode;
    if (!mode) return;
    const buttons = document.querySelectorAll("[data-source-mode],.btn-toggle-provider");
    buttons.forEach(b => b.disabled = true);
    try {
      const res = await fetch("/api/data/providers/ohlcv/mode/" + mode, {method:"POST"});
      if (!res.ok) throw Error("切换未成功，请重新打开数据源管理核对");
      await loadProviders();
    } catch(err) {
      $("quote-mode-state").textContent = err.message;
    } finally {
      buttons.forEach(b => b.disabled = false);
    }
  });
  $("btn-toggle-providers")?.addEventListener("click", () => {
    const panel = $("provider-registry-panel");
    if (!panel) return;
    panel.classList.toggle("hidden");
    if (!panel.classList.contains("hidden")) {
      loadProviders();
    }
  });
  $("provider-registry-panel")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".btn-toggle-provider");
    if (!btn) return;
    const nextEnabled = btn.dataset.enabled !== "1";
    toggleDataProvider(btn.dataset.kind, btn.dataset.id, nextEnabled);
  });
  $("btn-cond-run")?.addEventListener("click", () => {
    state.activeCondPreset = null;
    document.querySelectorAll(".cond-preset-btn").forEach((b) => b.classList.remove("active"));
    runConditionScreen();
  });
  $("btn-cond-reset")?.addEventListener("click", () => {
    resetConditionFilters();
    runConditionScreen();
  });
  document.querySelectorAll(".cond-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => applyConditionPreset(btn.dataset.preset));
  });
  $("btn-rd-run").addEventListener("click", runRdEvolution);
  $("btn-daily-evolve").addEventListener("click", runDailyEvolve);
  $("btn-rd-stop")?.addEventListener("click", () => {
    state.rdAbort?.abort();
  });
  const bindPickTableActions = (tbodyId) => {
    $(tbodyId)?.addEventListener("click", (e) => {
      const watchBtn = e.target.closest(".btn-add-watch");
      if (watchBtn) {
        const sym = watchBtn.dataset.symbol;
        const name = watchBtn.dataset.name;
        const wasIn = isInWatchlist(sym);
        const op = wasIn ? removeFromWatchlist(sym) : addToWatchlist(sym, name);
        op
          .then(() => {
            const nowIn = !wasIn;
            watchBtn.classList.toggle("btn-watch-active", nowIn);
            watchBtn.textContent = nowIn ? "★ 已自选" : "☆ 自选";
          })
          .catch((err) => {
            $("quant-status").textContent = `自选操作失败: ${err.message}`;
          });
        return;
      }
      const btn = e.target.closest(".btn-send-workbench");
      if (!btn) return;
      const sym = btn.dataset.symbol;
      document.querySelector('.tab[data-tab="workbench"]')?.click();
      $("symbol-search").value = sym;
      loadSymbol(sym);
    });
  };
  bindPickTableActions("quant-picks-body");
  bindPickTableActions("cond-picks-body");
  $("factor-list").addEventListener("click", (e) => {
    const btn = e.target.closest(".btn-toggle-factor");
    if (!btn) return;
    toggleFactor(Number(btn.dataset.id), btn.dataset.status);
  });

  initDashboardEvents();
  initSystemSettingsEvents();
}

/* ---------- Customizable Obsidian-Gold Bento Dashboard ---------- */

const BENTO_STORAGE_KEY = "quant_hub_bento_v2";
const BENTO_DEFAULT_ORDER = [
  "w-chart-focus",
  "w-chart-sentiment",
  "w-chart-nav",
  "w-chart-meta",
  "w-watchlist",
  "w-sentiment",
  "w-meta",
  "w-paper",
  "w-picks",
  "w-review",
];

function disposeDashboardCharts() {
  if (!state.dashCharts) return;
  for (const ch of Object.values(state.dashCharts)) {
    try {
      ch?.dispose?.();
    } catch {
      // ignore dispose errors
    }
  }
  state.dashCharts = {};
}

function loadBentoPrefs() {
  const fallback = { order: [...BENTO_DEFAULT_ORDER], hidden: [] };
  try {
    const raw = localStorage.getItem(BENTO_STORAGE_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    const validOrder = Array.isArray(parsed.order)
      ? parsed.order.filter((id) => BENTO_DEFAULT_ORDER.includes(id))
      : [];
    for (const id of BENTO_DEFAULT_ORDER) {
      if (!validOrder.includes(id)) validOrder.push(id);
    }
    const hidden = Array.isArray(parsed.hidden)
      ? parsed.hidden.filter((id) => BENTO_DEFAULT_ORDER.includes(id))
      : [];
    return { order: validOrder, hidden };
  } catch {
    return fallback;
  }
}

function saveBentoPrefs(prefs) {
  try {
    localStorage.setItem(BENTO_STORAGE_KEY, JSON.stringify(prefs));
  } catch {
    // ignore storage quota errors
  }
}

function syncBentoCustomizerUI() {
  const prefs = loadBentoPrefs();
  const hiddenSet = new Set(prefs.hidden);
  document.querySelectorAll(".dash-toggle-cb").forEach((cb) => {
    cb.checked = !hiddenSet.has(cb.dataset.wid);
  });
}

let refreshingDashboard = false;
function maybeRenderDashboard() {
  if (!refreshingDashboard && $("tab-dashboard")?.classList.contains("active")) {
    renderDashboard();
  }
}

function getDashFocusResolved() {
  const sym = state.dashFocusSymbol || state.canonicalKey || (state.watchlist[0]?.canonical_key ?? "");
  if (state.dashFocusData && state.dashFocusData.canonical_key === sym && (state.dashFocusData.bars || []).length) {
    return state.dashFocusData;
  }
  if (state.canonicalKey === sym && (state.histBars || []).length) {
    return {
      canonical_key: state.canonicalKey,
      name: state.name,
      bars: state.histBars,
      display_index: state.displayIndex,
    };
  }
  const cached = sym ? state.historyCache.get(sym.toUpperCase()) : null;
  if (cached?.data) {
    return {
      canonical_key: cached.data.canonical_key,
      name: cached.data.name,
      bars: cached.data.bars || [],
      display_index: cached.data.display_index || null,
    };
  }
  const wl = (state.watchlist || []).find((w) => w.canonical_key === sym);
  return {
    canonical_key: sym,
    name: wl?.name || state.name || sym,
    bars: [],
    display_index: null,
  };
}

async function loadDashboardFocusSymbol(sym) {
  if (!sym) return;
  state.dashFocusSymbol = sym;
  if (sym === state.canonicalKey && (state.histBars || []).length) {
    state.dashFocusData = {
      canonical_key: state.canonicalKey,
      name: state.name,
      bars: state.histBars,
      display_index: state.displayIndex,
    };
    renderDashboard();
    return;
  }
  const cacheKey = sym.toUpperCase();
  const cached = state.historyCache.get(cacheKey);
  if (cached && Date.now() - cached.ts < 60_000) {
    state.dashFocusData = {
      canonical_key: cached.data.canonical_key,
      name: cached.data.name,
      bars: cached.data.bars || [],
      display_index: cached.data.display_index || null,
    };
    renderDashboard();
    return;
  }
  try {
    const res = await fetch(`/api/market/history?symbol=${encodeURIComponent(sym)}&days=60`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "加载失败");
    const entry = { ts:Date.now(), data };
    state.historyCache.set(cacheKey,entry);
    if (data.canonical_key) state.historyCache.set(data.canonical_key.toUpperCase(),entry);
    trimHistoryCache();
    state.dashFocusData = {
      canonical_key: data.canonical_key,
      name: data.name,
      bars: data.bars || [],
      display_index: data.display_index || null,
    };
    renderDashboard();
  } catch (err) {
    if ($("dash-status")) $("dash-status").textContent = `切换 30 日趋势标的失败: ${err.message}`;
  }
}

function renderBentoWidgetHtml(wid) {
  if (wid === "w-chart-focus") {
    const focus = getDashFocusResolved();
    const activeSym = focus.canonical_key || "";
    const hist = focus.bars || [];
    const last = hist[hist.length - 1];
    const prev = hist[hist.length - 2] || last;
    const chgPct = prev?.close && last?.close ? (last.close / prev.close - 1) * 100 : 0;
    const scale =
      focus.display_index && state.showIndexScale && focus.display_index.scale_ratio > 0
        ? Number(focus.display_index.scale_ratio)
        : 1.0;
    const code = activeSym.split(":").pop() || "";
    const rawDec = /^(50|51|52|56|58|15|16|18)/.test(code) ? 3 : 2;
    const dec = focus.display_index && state.showIndexScale ? 2 : rawDec;

    const wl = [...(state.watchlist || [])];
    if (activeSym && !wl.some((w) => w.canonical_key === activeSym)) {
      wl.unshift({ canonical_key: activeSym, code: code || activeSym, name: focus.name || activeSym });
    }
    const optsHtml = wl.length
      ? wl
          .map(
            (w) =>
              `<option value="${escapeHtml(w.canonical_key)}" ${w.canonical_key === activeSym ? "selected" : ""}>${escapeHtml(w.code)} ${escapeHtml(w.name)}</option>`,
          )
          .join("")
      : `<option value="${escapeHtml(activeSym)}">${escapeHtml(focus.name || activeSym)}</option>`;

    return {
      title: `自选 30 日趋势 · ${escapeHtml(focus.name || activeSym)}`,
      body: `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;">
          <label style="display:inline-flex;align-items:center;gap:5px;color:var(--muted);">选择自选
            <select id="dash-focus-select" class="bento-select">${optsHtml}</select>
          </label>
          <span>最新 <b class="${chgPct >= 0 ? "up" : "down"}">${last ? fmtScaled(last.close, scale, dec) : "--"} (${fmtPct(chgPct)})</b></span>
        </div>
        <div id="dash-chart-focus" class="bento-chart-box"></div>`,
      foot: `<span class="muted">截至 ${escapeHtml(last?.date || "--")} · 含 MA5 / MA20</span>
        <button class="btn btn-primary btn-xs" data-dash-act="jump-symbol" data-symbol="${escapeHtml(activeSym)}" type="button">载入工作台看 K线 →</button>`,
    };
  }

  if (wid === "w-chart-sentiment") {
    const lat = state.sentimentData?.latest || {};
    return {
      title: `情绪温度与量能趋势 (${escapeHtml(lat.trade_date || "--")})`,
      body: `<div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;">
          <span class="badge-pill badge-candidate">${escapeHtml(lat.cycle_stage || "待采集")}</span>
          <span>温度 <b style="color:var(--gold-bright);">${lat.sentiment_score ?? "--"}°</b> · 5日量比 <b>${lat.turnover_ma5_ratio ?? 1.0}x</b></span>
        </div>
        <div id="dash-chart-sentiment" class="bento-chart-box"></div>`,
      foot: `<button class="btn btn-amber btn-xs" data-dash-act="refresh-sent" type="button">刷新今日情绪</button>
        <button class="btn btn-secondary btn-xs" data-dash-act="go-tab" data-tab="alpha" type="button">情绪梯队明细 →</button>`,
    };
  }

  if (wid === "w-chart-nav") {
    const snap = state.paperSnapshot || {};
    const sum = snap.summary || {};
    const eq = Number(sum.total_equity || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 });
    return {
      title: "模拟盘资产净值趋势",
      body: `<div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;">
          <span>总净值 <b>¥${eq}</b></span>
          <span>累计收益 <b class="${(sum.total_return_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(sum.total_return_pct)}</b></span>
        </div>
        <div id="dash-chart-nav" class="bento-chart-box"></div>`,
      foot: `<span class="muted">仓位 ${sum.position_pct ?? 0}% · 回撤 ${sum.max_drawdown_pct ?? 0}%</span>
        <button class="btn btn-primary btn-xs" data-dash-act="go-tab" data-tab="paper" type="button">交易与风控详情 →</button>`,
    };
  }

  if (wid === "w-chart-meta") {
    const w = state.metaOverview?.latest_weights || {};
    return {
      title: "5 维权重在线演变曲线",
      body: `<div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;">
          <span class="muted">已演化样本 ${w.settled_samples ?? 0} 笔</span>
          <span>胜率 <b style="color:var(--gold-bright);">${w.cumulative_hit_rate ?? "--"}%</b></span>
        </div>
        <div id="dash-chart-meta" class="bento-chart-box"></div>`,
      foot: `<span class="muted">联动当前：${escapeHtml(state.name || state.canonicalKey)}</span>
        <button class="btn btn-primary btn-xs" data-dash-act="go-tab" data-tab="alpha" type="button">自进化台账 →</button>`,
    };
  }

  if (wid === "w-watchlist") {
    const list = [...state.boardWatchlist, ...state.watchlist];
    const rowsHtml = list.length
      ? list
          .slice(0, 8)
          .map(
            (w) => `<div class="bento-list-row clickable" data-dash-act="jump-symbol" data-symbol="${escapeHtml(w.canonical_key)}">
              <span><b>${escapeHtml(w.name)}</b> <span class="muted">${escapeHtml(w.canonical_key)}</span></span>
              <span style="color:var(--gold-bright);">${w.type==="board"?"板块行情":"载入 K线"} →</span>
            </div>`,
          )
          .join("")
      : `<div class="muted">暂无自选标的，可在右上角搜索并加入自选。</div>`;
    return {
      title: `我的自选速览 (${list.length})`,
      body: `<div class="bento-list">${rowsHtml}</div>`,
      foot: `<span class="muted">当前聚焦：${escapeHtml(state.name || state.canonicalKey)}</span>
        <button class="btn btn-primary btn-xs" data-dash-act="go-tab" data-tab="workbench" type="button">进入工作台 →</button>`,
    };
  }

  if (wid === "w-sentiment") {
    const lat = state.sentimentData?.latest || {};
    const secs = [...(lat.top_sectors || []).slice(0, 3), ...(lat.bottom_sectors || []).slice(0, 2)];
    const secHtml = secs.length
      ? secs
          .map(
            (sec) => `<span class="sector-pill">${escapeHtml(sec.name)} <b class="${(sec.change_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(sec.change_pct)}</b></span>`,
          )
          .join("")
      : `<span class="muted">点击右侧采集当日盘后情绪梯队</span>`;
    return {
      title: `今日情绪周期与资金 (${escapeHtml(lat.trade_date || "--")})`,
      body: `<div class="bento-kpi-row">
          <div class="bento-kpi-box"><div class="k">周期阶段 / 温度</div><div class="v" style="color:var(--gold-bright);">${escapeHtml(lat.cycle_stage || "待采集")} · ${lat.sentiment_score ?? "--"}°</div></div>
          <div class="bento-kpi-box"><div class="k">涨跌停 / 连板高标</div><div class="v">${lat.limit_up_count ?? "--"}/${lat.limit_down_count ?? "--"} · ${lat.max_lbc ?? 0}板</div></div>
          <div class="bento-kpi-box"><div class="k">炸板率 / 5日量比</div><div class="v">${lat.broken_rate_pct ?? 0}% · ${lat.turnover_ma5_ratio ?? 1.0}x</div></div>
        </div>
        <div class="sector-wrap">${secHtml}</div>`,
      foot: `<button class="btn btn-amber btn-xs" data-dash-act="refresh-sent" type="button">采集今日情绪</button>
        <button class="btn btn-secondary btn-xs" data-dash-act="go-tab" data-tab="alpha" type="button">完整梯队 →</button>`,
    };
  }

  if (wid === "w-meta") {
    const ov = state.metaOverview || {};
    const w = ov.latest_weights || {};
    const rows = [
      ["① 量价/Kronos", w.w_price_kronos ?? 0.3],
      ["② 资金增量", w.w_capital_flow ?? 0.2],
      ["③ 情绪周期", w.w_sentiment_cycle ?? 0.18],
      ["④ 外围宏观", w.w_global_macro ?? 0.12],
      ["⑤ 政策/小作文", w.w_policy_rumor ?? 0.2],
    ];
    const barsHtml = rows
      .map(([lbl, val]) => {
        const pct = Math.round(Number(val) * 100);
        return `<div class="dim-bar-row" style="margin-bottom:4px;">
          <span>${lbl}</span>
          <div class="dim-bar-track"><div class="dim-bar-fill" style="width:${Math.min(100, pct * 2)}%;background:linear-gradient(90deg,#d8b36a,#f2d594);"></div></div>
          <span style="text-align:right;"><b>${pct}%</b></span>
        </div>`;
      })
      .join("");
    return {
      title: "专属 5 维自进化权重",
      body: `${barsHtml}
        <div class="muted">累计演化 ${w.settled_samples ?? 0} 笔 · 胜率 ${w.cumulative_hit_rate ?? "--"}% · 偏差校准 ${w.bias_correction ?? 0}% · 传闻可信 ${w.rumor_reliability ?? 0.85}</div>`,
      foot: `<span class="muted">政策事件 ${(ov.events || []).length} 条 · 预测 ${(ov.forecasts || []).length} 笔</span>
        <button class="btn btn-primary btn-xs" data-dash-act="go-tab" data-tab="alpha" type="button">进入自进化控制台 →</button>`,
    };
  }

  if (wid === "w-paper") {
    const snap = state.paperSnapshot || {};
    const acc = snap.account || {};
    const sum = snap.summary || {};
    const positions = snap.positions || [];
    const posHtml = positions.length
      ? positions
          .slice(0, 4)
          .map(
            (p) => `<div class="bento-list-row clickable" data-dash-act="jump-symbol" data-symbol="${escapeHtml(p.canonical_key)}">
              <span><b>${escapeHtml(p.name)}</b> <span class="muted">${p.qty}股</span></span>
              <span class="${(p.unrealized_pnl || 0) >= 0 ? "up" : "down"}">${fmtPct(p.unrealized_pnl_pct)}</span>
            </div>`,
          )
          .join("")
      : `<div class="muted">当前模拟盘空仓，可在工作台或模拟盘页下单。</div>`;
    return {
      title: `A 股 T+1 模拟盘总览 (${escapeHtml(acc.name || "主账户")})`,
      body: `<div class="bento-kpi-row">
          <div class="bento-kpi-box"><div class="k">总资产</div><div class="v">¥${Number(sum.total_equity || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</div></div>
          <div class="bento-kpi-box"><div class="k">累计收益</div><div class="v ${(sum.total_return_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(sum.total_return_pct)}</div></div>
          <div class="bento-kpi-box"><div class="k">仓位 / 持仓数</div><div class="v">${sum.position_pct ?? 0}% · ${positions.length}只</div></div>
        </div>
        <div class="bento-list">${posHtml}</div>`,
      foot: `<span class="muted">可用现金 ¥${Number(sum.cash || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</span>
        <button class="btn btn-primary btn-xs" data-dash-act="go-tab" data-tab="paper" type="button">模拟盘下单与风控 →</button>`,
    };
  }

  if (wid === "w-picks") {
    const picks = state.topPicks || [];
    const rowsHtml = picks.length
      ? picks
          .slice(0, 5)
          .map(
            (p) => `<div class="bento-list-row clickable" data-dash-act="jump-symbol" data-symbol="${escapeHtml(p.canonical_key)}">
              <span>#${p.rank} <b>${escapeHtml(p.name)}</b> <span class="muted">${escapeHtml(p.canonical_key)}</span></span>
              <span>评分 <b style="color:var(--gold-bright);">${p.score}</b> · <b class="${(p.ret_5d_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(p.ret_5d_pct)}</b></span>
            </div>`,
          )
          .join("")
      : `<div class="muted">尚未执行今日多因子选股打分，点击下方按钮立刻生成 Top 10。</div>`;
    return {
      title: `多因子精选 Top 榜 (${picks.length})`,
      body: `<div class="bento-list">${rowsHtml}</div>`,
      foot: `<button class="btn btn-amber btn-xs" data-dash-act="run-quant" type="button">立即跑多因子精选</button>
        <button class="btn btn-secondary btn-xs" data-dash-act="go-tab" data-tab="quant" type="button">选股与 RD-Agent →</button>`,
    };
  }

  // w-review
  const rev = state.reviewData || {};
  const alerts = state.monitorData?.alerts || [];
  const rules = state.monitorData?.rules || [];
  const alertHtml = alerts.length
    ? alerts
        .slice(0, 3)
        .map(
          (a) => `<div class="bento-list-row">
            <span><b>${escapeHtml(a.name)}</b> · ${escapeHtml(a.message)}</span>
            <span class="muted">${escapeHtml(String(a.triggered_at || "").slice(5, 16))}</span>
          </div>`,
        )
        .join("")
    : `<div class="muted">暂无监控预警触发（当前启用规则 ${rules.filter((r) => r.enabled).length}/${rules.length} 条）。</div>`;
  return {
    title: "预测复盘与监控预警",
    body: `<div class="bento-kpi-row">
        <div class="bento-kpi-box"><div class="k">已结 / 待结</div><div class="v">${rev.settled_count ?? 0} / ${rev.pending_count ?? 0}</div></div>
        <div class="bento-kpi-box"><div class="k">复盘胜率</div><div class="v" style="color:var(--gold-bright);">${rev.win_rate_pct ?? "--"}%</div></div>
        <div class="bento-kpi-box"><div class="k">监控规则</div><div class="v">${rules.length} 条</div></div>
      </div>
      <div class="bento-list">${alertHtml}</div>`,
    foot: `<div style="display:flex;gap:6px;">
        <button class="btn btn-amber btn-xs" data-dash-act="settle-review" type="button">⚖️ 结算到期预测</button>
        <button class="btn btn-secondary btn-xs" data-dash-act="scan-monitor" type="button">扫描预警</button>
      </div>
      <button class="btn btn-secondary btn-xs" data-dash-act="go-tab" data-tab="review" type="button">错题本与台账 →</button>`,
  };
}

const dashboardInputs = new WeakMap();
function dashboardChart(key, element, inputs) {
  const chart = state.dashCharts[key] ??= window.echarts.init(element);
  const signature = JSON.stringify(inputs);
  if (chart.getWidth() !== element.clientWidth || chart.getHeight() !== element.clientHeight) chart.resize();
  if (dashboardInputs.get(chart) === signature) return null;
  dashboardInputs.set(chart, signature);
  return chart;
}

function renderDashboardCharts() {
  if (!$("tab-dashboard")?.classList.contains("active")) return;
  if (!window.echarts) return;

  // 1. Focus symbol 30d close + MA5/MA20
  const focusEl = $("dash-chart-focus");
  if (focusEl) {
    const focus = getDashFocusResolved();
    const bars = (focus.bars || []).slice(-30);
    const scale =
      focus.display_index && state.showIndexScale && focus.display_index.scale_ratio > 0
        ? Number(focus.display_index.scale_ratio)
        : 1.0;
    const code = (focus.canonical_key || "").split(":").pop() || "";
    const rawDec = /^(50|51|52|56|58|15|16|18)/.test(code) ? 3 : 2;
    const dec = focus.display_index && state.showIndexScale ? 2 : rawDec;
    const ch = dashboardChart("focus", focusEl, [focus.canonical_key, bars, scale, dec]);
    if (ch && bars.length < 1) emptyChart(ch, "尚无可用行情");
    else if (ch) {
      const ma5 = calcMA(bars, 5);
      const ma20 = calcMA(bars, 20);
      const closes = bars.map((b) => Number((b.close * scale).toFixed(dec)));
      const up = closes[closes.length - 1] >= closes[0];
      const lineCol = up ? "#f23645" : "#10b981";
      ch.setOption({
        backgroundColor: "transparent",
        animation: false,
        tooltip: { trigger: "axis", backgroundColor: "rgba(15, 14, 13,0.94)", borderColor: "rgba(216,179,106,0.45)", textStyle: { color: "#edf0f5", fontSize: 11 } },
        grid: { left: 46, right: 12, top: 14, bottom: 22 },
        xAxis: { type: "category", data: bars.map((b) => b.date.slice(5)), axisLabel: { color: "#8a92a0", fontSize: 10 } },
        yAxis: { scale: true, splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } }, axisLabel: { color: "#8a92a0", fontSize: 10 } },
        series: [
          {
            name: "收盘",
            type: "line",
            smooth: true,
            showSymbol: false,
            data: closes,
            lineStyle: { width: 2.2, color: lineCol },
            areaStyle: {
              color: new window.echarts.graphic.LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: up ? "rgba(242,54,69,0.28)" : "rgba(16,185,129,0.28)" },
                { offset: 1, color: "rgba(0,0,0,0)" },
              ]),
            },
          },
          { name: "MA5", type: "line", smooth: true, showSymbol: false, data: ma5.map((v) => (v === null ? null : Number((v * scale).toFixed(dec)))), lineStyle: { width: 1.2, color: "#60a5fa" } },
          { name: "MA20", type: "line", smooth: true, showSymbol: false, data: ma20.map((v) => (v === null ? null : Number((v * scale).toFixed(dec)))), lineStyle: { width: 1.2, color: "#f2d594" } },
        ],
      }, true);
    }
  }

  // 2. Sentiment temperature & volume ratio trend
  const sentEl = $("dash-chart-sentiment");
  if (sentEl) {
    const hist = state.sentimentData?.history || [];
    const ch = dashboardChart("sentiment", sentEl, hist);
    if (ch && hist.length < 1) emptyChart(ch, "采集市场情绪后显示趋势");
    else if (ch) {
      ch.setOption({
        backgroundColor: "transparent",
        animation: false,
        tooltip: { trigger: "axis", backgroundColor: "rgba(15, 14, 13,0.94)", borderColor: "rgba(251,113,133,0.45)", textStyle: { color: "#edf0f5", fontSize: 11 } },
        grid: { left: 36, right: 12, top: 14, bottom: 22 },
        xAxis: { type: "category", data: hist.map((h) => String(h.trade_date || "").slice(5)), axisLabel: { color: "#8a92a0", fontSize: 10 } },
        yAxis: { scale: true, splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } }, axisLabel: { color: "#8a92a0", fontSize: 10 } },
        series: [
          { name: "情绪温度", type: "line", smooth: true, data: hist.map((h) => h.sentiment_score), lineStyle: { width: 2.2, color: "#fb7185" }, itemStyle: { color: "#fda4af" } },
          { name: "量能5日比(x100)", type: "bar", barMaxWidth: 26, data: hist.map((h) => Math.round((h.turnover_ma5_ratio || 1) * 100)), itemStyle: { color: "rgba(250, 207, 135,0.42)" } },
        ],
      }, true);
    }
  }

  // 3. Paper account NAV trend
  const navEl = $("dash-chart-nav");
  if (navEl) {
    const navHist = state.paperSnapshot?.nav_history || [];
    const ch = dashboardChart("nav", navEl, navHist);
    if (ch && navHist.length < 2) emptyChart(ch, "积累两日净值后显示趋势");
    else if (ch) {
      ch.setOption({
        backgroundColor: "transparent",
        animation: false,
        tooltip: { trigger: "axis", backgroundColor: "rgba(15, 14, 13,0.94)", borderColor: "rgba(250, 207, 135,0.45)", textStyle: { color: "#edf0f5", fontSize: 11 } },
        grid: { left: 54, right: 12, top: 14, bottom: 22 },
        xAxis: { type: "category", data: navHist.map((r) => String(r.nav_date || "").slice(5)), axisLabel: { color: "#8a92a0", fontSize: 10 } },
        yAxis: { scale: true, splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } }, axisLabel: { color: "#8a92a0", fontSize: 10 } },
        series: [
          {
            name: "净值",
            type: "line",
            smooth: true,
            data: navHist.map((r) => r.total_equity),
            lineStyle: { width: 2.2, color: "#e2b966" },
            itemStyle: { color: "#fff1bc" },
            areaStyle: {
              color: new window.echarts.graphic.LinearGradient(0, 0, 0, 1, [
                { offset: 0, color: "rgba(250, 207, 135,0.28)" },
                { offset: 1, color: "rgba(0,0,0,0)" },
              ]),
            },
          },
        ],
      }, true);
    }
  }

  // 4. Meta-Alpha 5-D weights history
  const metaEl = $("dash-chart-meta");
  if (metaEl) {
    const wHist = state.metaOverview?.weight_history || [];
    const ch = dashboardChart("meta", metaEl, wHist);
    if (ch && wHist.length < 2) emptyChart(ch, "记录两次权重后显示演变曲线");
    else if (ch) {
      ch.setOption({
        backgroundColor: "transparent",
        animation: false,
        tooltip: { trigger: "axis", backgroundColor: "rgba(15, 14, 13,0.94)", borderColor: "rgba(250, 207, 135,0.45)", textStyle: { color: "#edf0f5", fontSize: 11 } },
        legend: { top: 0, textStyle: { color: "#8a92a0", fontSize: 9 }, data: ["量价", "资金", "情绪", "外围", "政策"] },
        grid: { left: 36, right: 12, top: 24, bottom: 22 },
        xAxis: { type: "category", data: wHist.map((r, i) => `${String(r.trade_date || "").slice(5)}#${i}`), axisLabel: { color: "#8a92a0", fontSize: 9 } },
        yAxis: { min: 0, max: 0.6, splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } }, axisLabel: { color: "#8a92a0", fontSize: 10 } },
        series: [
          { name: "量价", type: "line", showSymbol: false, data: wHist.map((r) => r.w_price_kronos), lineStyle: { width: 1.8, color: "#f2d594" } },
          { name: "资金", type: "line", showSymbol: false, data: wHist.map((r) => r.w_capital_flow), lineStyle: { width: 1.8, color: "#60a5fa" } },
          { name: "情绪", type: "line", showSymbol: false, data: wHist.map((r) => r.w_sentiment_cycle), lineStyle: { width: 1.8, color: "#fb7185" } },
          { name: "外围", type: "line", showSymbol: false, data: wHist.map((r) => r.w_global_macro), lineStyle: { width: 1.8, color: "#34d399" } },
          { name: "政策", type: "line", showSymbol: false, data: wHist.map((r) => r.w_policy_rumor), lineStyle: { width: 1.8, color: "#a78bfa" } },
        ],
      }, true);
    }
  }
}

const DASH_ICONS = {
  "w-chart-focus": "line", "w-chart-sentiment": "sentiment", "w-chart-nav": "paper",
  "w-chart-meta": "alpha", "w-watchlist": "watchlist", "w-sentiment": "sentiment",
  "w-meta": "factors", "w-paper": "paper", "w-picks": "quant", "w-review": "review"
};

let dashExpanded = false;
function dashboardCards(enabled, expanded) {
  if (expanded || enabled.length <= 4) return enabled;
  const primary = new Set(["w-chart-focus","w-watchlist","w-sentiment","w-paper"]);
  const chosen = new Set(enabled.filter(id => primary.has(id)));
  for (const id of enabled) {
    if (chosen.size >= 4) break;
    chosen.add(id);
  }
  return enabled.filter(id => chosen.has(id));
}

let dashFrame = 0;
const renderedWidgets = new WeakMap();
function renderDashboard() {
  const grid = $("bento-grid");
  if (!grid) return;
  cancelAnimationFrame(dashFrame);
  syncBentoCustomizerUI();
  const prefs = loadBentoPrefs();
  const hiddenSet = new Set(prefs.hidden);
  const enabled = prefs.order.filter(id => !hiddenSet.has(id));
  const visibleIds = dashboardCards(enabled, dashExpanded);
  const button = $("dash-more");
  const extra = enabled.length - dashboardCards(enabled, false).length;
  const alerts = state.monitorData?.alerts?.length || 0;
  $("dash-alerts").hidden = !alerts || !enabled.includes("w-review") || visibleIds.includes("w-review");
  $("dash-alerts").textContent = "预警记录 · " + alerts;
  button.hidden = extra === 0;
  button.textContent = dashExpanded ? "收起卡片" : "更多卡片 · " + extra;
  button.setAttribute("aria-expanded", String(dashExpanded));
  grid.classList.toggle("compact-grid", !dashExpanded && visibleIds.length <= 4);

  if (!visibleIds.length) {
    disposeDashboardCharts();
    grid.innerHTML = `<div class="panel" style="grid-column:1/-1;text-align:center;padding:28px;">
      <div class="node-title">所有看板模块已隐藏</div>
      <div class="muted" style="margin:6px 0 12px;">请点击上方「定制看板」重新勾选想要展示的模块，或恢复默认布局。</div>
      <button id="btn-dash-empty-reset" class="btn btn-amber btn-xs" data-dash-act="reset-layout" type="button">↺ 恢复默认布局</button>
    </div>`;
    return;
  }

  // Keep independent cards mounted while unrelated data sources are loading.
  const nodes = new Map(Array.from(grid.children, node => [node.dataset.wid, node]));
  for (const [id, node] of nodes) {
    if (!visibleIds.includes(id)) node.remove();
  }
  visibleIds.forEach((wid, index) => {
    const card = renderBentoWidgetHtml(wid);
    const html = `<div class="bento-head">
        <div class="bento-title">${Atlas.icon(DASH_ICONS[wid] || "line")}${card.title}</div>
        <span class="bento-drag-handle" title="按住拖拽调整卡片顺序">⠿</span>
      </div>
      <div class="bento-body">${card.body}</div>
      <div class="bento-foot">${card.foot}</div>`;
    const node = nodes.get(wid) || document.createElement("article");
    if (!nodes.has(wid)) {
      node.className = "bento-card";
      node.dataset.wid = wid;
      node.draggable = true;
    }
    if (renderedWidgets.get(node) !== html) {
      node.innerHTML = html;
      renderedWidgets.set(node, html);
    }
    if (grid.children[index] !== node) grid.insertBefore(node, grid.children[index] || null);
  });
  for (const [key, chart] of Object.entries(state.dashCharts)) {
    if (!chart.getDom().isConnected) {
      chart.dispose();
      delete state.dashCharts[key];
    }
  }
  dashFrame = requestAnimationFrame(renderDashboardCharts);
}

async function refreshDashboardAll() {
  if (refreshingDashboard) return;
  refreshingDashboard = true;
  const btn = $("btn-dash-refresh");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 刷新中...";
  }
  try {
    await Promise.allSettled([
      loadWatchlist(),
      loadSentimentLatest(),
      loadMetaOverview(),
      loadPaperAccounts(),
      loadReviewDashboard(),
      loadMonitorOverview(),
    ]);
    renderDashboard();
    if ($("dash-status")) {
      $("dash-status").textContent = `全部看板卡片已同步 · ${new Date().toLocaleTimeString("zh-CN")}`;
    }
  } finally {
    refreshingDashboard = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "刷新";
    }
  }
}

function initDashboardEvents() {
  $("meta-symbol")?.addEventListener("input", () => {
    const val = ($("meta-symbol")?.value || "").trim().toUpperCase();
    if ($("meta-symbol-badge")) {
      $("meta-symbol-badge").textContent = val ? `自定义分析：${val}` : "--";
    }
  });
  $("dash-alerts").addEventListener("click", () => {
    dashExpanded = true;
    renderDashboard();
    $("bento-grid").querySelector('[data-wid="w-review"]')?.scrollIntoView({block:"nearest"});
  });
  $("dash-more").addEventListener("click", () => {
    dashExpanded = !dashExpanded;
    renderDashboard();
  });
  $("btn-dash-customize")?.addEventListener("click", () => {
    const closed = $("dash-customizer").classList.toggle("hidden");
    $("btn-dash-customize").setAttribute("aria-expanded", String(!closed));
  });
  $("btn-dash-refresh")?.addEventListener("click", refreshDashboardAll);
  $("btn-dash-reset")?.addEventListener("click", () => {
    dashExpanded = false;
    saveBentoPrefs({ order: [...BENTO_DEFAULT_ORDER], hidden: [] });
    renderDashboard();
  });
  document.querySelectorAll(".dash-toggle-cb").forEach((cb) => {
    cb.addEventListener("change", () => {
      const prefs = loadBentoPrefs();
      const wid = cb.dataset.wid;
      const hidden = new Set(prefs.hidden);
      if (cb.checked) { hidden.delete(wid); dashExpanded = true; }
      else hidden.add(wid);
      prefs.hidden = [...hidden];
      saveBentoPrefs(prefs);
      renderDashboard();
    });
  });

  const grid = $("bento-grid");
  if (!grid) return;

  grid.addEventListener("change", (e) => {
    const sel = e.target.closest("#dash-focus-select");
    if (sel && sel.value) {
      loadDashboardFocusSymbol(sel.value);
    }
  });

  let draggingWid = null;
  grid.addEventListener("dragstart", (e) => {
    const card = e.target.closest(".bento-card");
    if (!card) return;
    draggingWid = card.dataset.wid;
    card.classList.add("dragging");
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", draggingWid);
    }
  });
  grid.addEventListener("dragover", (e) => {
    if (!draggingWid) return;
    e.preventDefault();
    const targetCard = e.target.closest(".bento-card");
    grid.querySelectorAll(".bento-card.drag-over").forEach((el) => {
      if (el !== targetCard) el.classList.remove("drag-over");
    });
    if (targetCard && targetCard.dataset.wid !== draggingWid) {
      targetCard.classList.add("drag-over");
    }
  });
  grid.addEventListener("dragleave", (e) => {
    const targetCard = e.target.closest(".bento-card");
    targetCard?.classList.remove("drag-over");
  });
  grid.addEventListener("drop", (e) => {
    e.preventDefault();
    const targetCard = e.target.closest(".bento-card");
    grid.querySelectorAll(".bento-card").forEach((c) => c.classList.remove("drag-over", "dragging"));
    if (!draggingWid || !targetCard) {
      draggingWid = null;
      return;
    }
    const targetWid = targetCard.dataset.wid;
    if (targetWid && targetWid !== draggingWid) {
      const prefs = loadBentoPrefs();
      const order = prefs.order.filter((id) => id !== draggingWid);
      const idx = order.indexOf(targetWid);
      order.splice(idx >= 0 ? idx : order.length, 0, draggingWid);
      prefs.order = order;
      saveBentoPrefs(prefs);
      renderDashboard();
    }
    draggingWid = null;
  });
  grid.addEventListener("dragend", () => {
    draggingWid = null;
    grid.querySelectorAll(".bento-card").forEach((c) => c.classList.remove("drag-over", "dragging"));
  });

  grid.addEventListener("click", async (e) => {
    const actEl = e.target.closest("[data-dash-act]");
    if (!actEl) return;
    const act = actEl.dataset.dashAct;
    if (act === "jump-symbol") {
      if (actEl.dataset.symbol.startsWith("TDX:")) return showBoard(actEl.dataset.symbol.slice(4));
      $("symbol-search").value = actEl.dataset.symbol;
      switchTab("workbench");
      loadSymbol(actEl.dataset.symbol);
    } else if (act === "go-tab") {
      switchTab(actEl.dataset.tab);
    } else if (act === "run-quant") {
      await runQuantScreen();
      renderDashboard();
    } else if (act === "refresh-sent") {
      await refreshSentiment();
      renderDashboard();
    } else if (act === "settle-review") {
      await settlePredictions();
      renderDashboard();
    } else if (act === "scan-monitor") {
      await scanMonitorRules();
      renderDashboard();
    } else if (act === "reset-layout") {
      dashExpanded = false;
      saveBentoPrefs({ order: [...BENTO_DEFAULT_ORDER], hidden: [] });
      renderDashboard();
    }
  });
}

/* ---------- Settings: Scheduler, SQLite Hot Backup & Masked LLM Config ---------- */

function renderBackupList(backups, backupDir) {
  if ($("backup-dir-hint") && backupDir) {
    $("backup-dir-hint").textContent = `备份目录：${backupDir}`;
  }
  const box = $("backup-list");
  if (!box) return;
  if (!backups || !backups.length) {
    box.innerHTML = `<div class="muted">暂无历史备份快照，点击上方「立即热备份并生成快照」即可创建。</div>`;
    return;
  }
  box.innerHTML = backups
    .map(
      (b) => `<div class="backup-row">
        <div>
          <b>${escapeHtml(b.filename)}</b>
          <span class="muted" style="margin-left:8px;">${b.size_kb} KB · ${escapeHtml(String(b.created_at || "").slice(0, 19).replace("T", " "))}</span>
        </div>
        <div style="display:flex;gap:6px;align-items:center;">
          <a class="btn btn-secondary btn-xs" href="/api/system/backups/download/${encodeURIComponent(b.filename)}" download>⬇ 下载</a>
          <button class="btn btn-secondary btn-xs btn-bak-del" data-file="${escapeHtml(b.filename)}" type="button">删除</button>
        </div>
      </div>`,
    )
    .join("");
}

function pipelineAuditHtml(result) {
  if (!result?.steps || result.elapsed_ms == null) return "";
  const labels = researchTasks;
  const name = key => escapeHtml(labels[key] || key);
  const seconds = ms => (Number(ms || 0)/1000).toFixed(2)+" 秒";
  const rows = Object.entries(result.steps).map(([key,s])=>{
    const status = s.blocked_by ? "受阻" : s.ok ? "成功" : "失败";
    const detail = s.blocked_by ? "等待 "+s.blocked_by.map(name).join("、")
      : escapeHtml(s.error || s.summary?.action || (key==="market_quality" ? "双源通过 "+Number(s.summary?.confirmed || 0)+"，单源 "+Number(s.summary?.single || 0) : "已完成"));
    return `<tr><td>${name(key)}</td><td>${status}${s.reused ? " · 沿用" : ""}</td>
      <td>${s.reused || s.blocked_by ? "—" : seconds(s.elapsed_ms)}</td><td>${detail}</td></tr>`;
  }).join("");
  const timing = result.retry_at ? "下次补跑 "+escapeHtml(result.retry_at.slice(11,19))+"（北京时间）"
    : result.fail_count ? "本次没有后续自动补跑" : "本轮完成";
  return `<details class="lab-method" ${result.fail_count ? "open" : ""}>
    <summary>闭环执行明细 · 第 ${Number(result.attempt || 1)} 次 · ${seconds(result.elapsed_ms)} · ${timing}</summary>
    ${result.included?.length ? "每日研究已包含 "+result.included.map(name).join("、")+"，不重复执行。" : ""}
    <div class="lab-grid"><table><thead><tr><th>任务</th><th>状态</th><th>本次耗时</th><th>结果</th></tr></thead>
      <tbody>${rows}</tbody></table></div>
    ${result.full ? "按交易日保存进度，已完成步骤不重复运行。付费任务和模拟委托如有异常请核对报告。" : "自定义流程定时失败最多补跑两次。手动执行会重新运行已保存的任务。"}
  </details>`;
}

function renderSchedulerSummary(sched) {
  const el = $("sched-last-summary");
  if (!el || !sched) return;
  if ($("pipeline-audit")) $("pipeline-audit").innerHTML = pipelineAuditHtml(sched.last_result);
  if (!sched.last_run_at) {
    el.textContent = sched.enabled ? `已启用：每日 ${sched.run_time} 自动运行（尚无历史记录）` : "当前未启用自动定时调度（可随时手动一键执行）";
    return;
  }
  const r = sched.last_result || {};
  el.textContent = `最近执行：${String(sched.last_run_at).slice(0, 19).replace("T", " ")} (${sched.last_trigger === "scheduled" ? "定时" : "手动"}) · 成功 ${r.ok_count ?? 0} / 失败 ${(r.fail_count ?? 0) - (r.blocked_count ?? 0)} / 受阻 ${r.blocked_count ?? 0}`;
  const step = r.steps?.daily_evolution;
  if (step?.ok) {
    const d = r.full ? {...step.summary, evolved:r.steps?.meta_evolve?.summary?.evolved_count ?? "—",
      created:r.steps?.meta_predict?.summary?.created ?? "—", frozen:r.steps?.meta_predict?.summary?.frozen ?? "—"} : step.summary;
    const status = { skipped: "已有研究", exhausted: "模板用完", active: "晋升", candidate: "候选", rejected: "淘汰" };
    el.textContent += ` · 五维结算 ${d.evolved}，新增 ${d.created}，保留 ${d.frozen} · 休眠 ${d.hibernated} · ${status[d.decision] || "已验证"}`;
  }
  if (step?.error) el.textContent += " · " + step.error;
  const quality = r.steps?.market_quality;
  if (quality) el.textContent += " · 行情核验 " + (quality.error || `双源通过 ${quality.summary.confirmed}，单源 ${quality.summary.single}，拦截 ${quality.summary.blocked}`);
  const shadow = r.steps?.shadow_forward;
  if (shadow) el.textContent += " · 影子记账 " + (shadow.error || shadow.summary?.action || "已完成");
  const comparison = r.steps?.strategy_comparison;
  if (comparison) el.textContent += " · 策略对照 " + (comparison.error || comparison.summary?.action || "已完成");
}

async function loadSystemOverview() {
  try {
    const res = await fetch("/api/system/overview");
    if (!res.ok) return;
    const data = await res.json();

    const sched = data.scheduler || {};
    if ($("sched-interface")) $("sched-interface").checked = Boolean(sched.interface_only);
    if ($("sched-enabled")) $("sched-enabled").checked = Boolean(sched.enabled);
    if ($("sched-time") && sched.run_time) $("sched-time").value = sched.run_time;
    if ($("sched-weekdays")) $("sched-weekdays").checked = sched.weekdays_only !== false;
    const tasks = sched.tasks || {};
    if ($("st-sentiment")) $("st-sentiment").checked = tasks.sentiment !== false;
    if ($("st-settle")) $("st-settle").checked = tasks.settle_review !== false;
    if ($("st-meta")) $("st-meta").checked = tasks.meta_evolve !== false;
    if ($("st-daily")) $("st-daily").checked = Boolean(tasks.daily_evolution);
    if ($("st-quality")) $("st-quality").checked = Boolean(tasks.market_quality);
    if ($("st-shadow")) $("st-shadow").checked = Boolean(tasks.shadow_forward);
    if ($("st-comparison")) $("st-comparison").checked = Boolean(tasks.strategy_comparison);
    if ($("st-mtm")) $("st-mtm").checked = tasks.paper_mtm !== false;
    if ($("st-monitor")) $("st-monitor").checked = tasks.monitor_scan !== false;
    if ($("st-backup")) $("st-backup").checked = tasks.auto_backup !== false;
    window.evolutionView?.configure(sched);
    renderSchedulerSummary(sched);

    renderBackupList(data.backups || [], data.backup_dir || "");

    const llm = data.llm_config || {};
    const sel = $("llm-default-model");
    if (sel && llm.default_model) {
      if (![...sel.options].some((o) => o.value === llm.default_model)) {
        const opt = document.createElement("option");
        opt.value = llm.default_model;
        opt.textContent = llm.default_model;
        sel.appendChild(opt);
      }
      sel.value = llm.default_model;
    }
    const provs = llm.providers || {};
    const mapField = [
      ["llm-deepseek-key", provs.deepseek],
      ["llm-openai-key", provs.openai],
      ["llm-anthropic-key", provs.anthropic],
      ["llm-google-key", provs.google],
      ["llm-openrouter-key", provs.openrouter],
    ];
    for (const [id, info] of mapField) {
      const inp = $(id);
      if (!inp) continue;
      inp.placeholder = info?.configured
        ? `已配置 (${info.masked})，留空保持不变`
        : "未配置，可输入新 API Key";
    }
    const compat = llm.openai_compatible || {};
    if ($("llm-compat-url")) $("llm-compat-url").value = compat.baseURL || "";
    if ($("llm-compat-key")) {
      $("llm-compat-key").placeholder = compat.configured
        ? `已配置 (${compat.masked})，留空保持不变`
        : "未配置，可输入兼容接口 Key";
    }
  } catch {
    // ignore transient overview error
  }
}

async function saveSchedulerSettings() {
  const extra = window.evolutionView?.settings();
  if (!extra) return;
  const btn = $("btn-sched-save");
  btn.disabled = true;
  try {
    const res = await fetch("/api/system/scheduler", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ...extra,
        enabled: Boolean($("sched-enabled")?.checked),
        interface_only: Boolean($("sched-interface")?.checked),
        run_time: $("sched-time")?.value || "15:15",
        weekdays_only: Boolean($("sched-weekdays")?.checked),
        tasks: {
          sentiment: Boolean($("st-sentiment")?.checked),
          settle_review: Boolean($("st-settle")?.checked),
          meta_evolve: Boolean($("st-meta")?.checked),
          daily_evolution: Boolean($("st-daily")?.checked),
          market_quality: Boolean($("st-quality")?.checked),
          shadow_forward: Boolean($("st-shadow")?.checked),
          strategy_comparison: Boolean($("st-comparison")?.checked),
          paper_mtm: Boolean($("st-mtm")?.checked),
          monitor_scan: Boolean($("st-monitor")?.checked),
          auto_backup: Boolean($("st-backup")?.checked),
        },
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "保存失败");
    window.evolutionView?.configure(data.scheduler);
    renderSchedulerSummary(data.scheduler);
    loadResearchStatus();
  } catch (err) {
    if ($("sched-last-summary")) $("sched-last-summary").textContent = `保存失败: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

async function runSchedulerNow() {
  if (window.evolutionView?.usesFull()) return window.evolutionView.start();
  const btn = $("btn-sched-run");
  btn.disabled = true;
  btn.textContent = "⏳ 闭环执行中...";
  try {
    const res = await fetch("/api/system/scheduler/run-now", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "执行失败");
    renderSchedulerSummary(data.scheduler);
    loadResearchStatus();
    await Promise.allSettled([loadSystemOverview(), refreshDashboardAll()]);
  } catch (err) {
    if ($("sched-last-summary")) $("sched-last-summary").textContent = `执行失败: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "▶ 立即执行一次盘后闭环";
  }
}

async function createBackupNow() {
  const btn = $("btn-backup-now");
  const statusEl = $("backup-status");
  btn.disabled = true;
  btn.textContent = "⏳ 正在热备份...";
  try {
    const res = await fetch("/api/system/backups", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tag: "manual" }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "备份失败");
    renderBackupList(data.backups || []);
    if (statusEl) statusEl.textContent = `✓ 已生成 ${data.backup?.filename} (${data.backup?.size_kb} KB)`;
  } catch (err) {
    if (statusEl) statusEl.textContent = `备份失败: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "💾 立即热备份并生成快照";
  }
}

async function deleteBackupFile(filename) {
  const statusEl = $("backup-status");
  try {
    const res = await fetch(`/api/system/backups/${encodeURIComponent(filename)}`, { method: "DELETE" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "删除失败");
    renderBackupList(data.backups || []);
    if (statusEl) statusEl.textContent = `已删除 ${filename}`;
  } catch (err) {
    if (statusEl) statusEl.textContent = `删除失败: ${err.message}`;
  }
}

async function saveLlmSettings() {
  const btn = $("btn-llm-save");
  const statusEl = $("llm-save-status");
  btn.disabled = true;
  if (statusEl) statusEl.textContent = "正在保存...";
  try {
    const providers = {};
    const fieldMap = [
      ["deepseek", "llm-deepseek-key"],
      ["openai", "llm-openai-key"],
      ["anthropic", "llm-anthropic-key"],
      ["google", "llm-google-key"],
      ["openrouter", "llm-openrouter-key"],
    ];
    for (const [k, id] of fieldMap) {
      const val = ($(id)?.value || "").trim();
      if (val) providers[k] = val;
    }
    const compatUrl = ($("llm-compat-url")?.value || "").trim();
    const compatKey = ($("llm-compat-key")?.value || "").trim();
    const openai_compatible = {};
    if (compatUrl) openai_compatible.baseURL = compatUrl;
    if (compatKey) openai_compatible.api_key = compatKey;

    const res = await fetch("/api/system/llm-config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        default_model: $("llm-default-model")?.value || null,
        providers,
        openai_compatible,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "保存失败");

    for (const [, id] of fieldMap) {
      if ($(id)) $(id).value = "";
    }
    if ($("llm-compat-key")) $("llm-compat-key").value = "";
    if (statusEl) statusEl.textContent = `✓ 配置已保存（默认模型：${data.llm_config?.default_model || ""}）`;
    await Promise.allSettled([loadSystemOverview(), loadHealth()]);
  } catch (err) {
    if (statusEl) statusEl.textContent = `保存失败: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

function initSystemSettingsEvents() {
  $("btn-sched-save")?.addEventListener("click", saveSchedulerSettings);
  $("btn-sched-run")?.addEventListener("click", runSchedulerNow);
  $("btn-backup-now")?.addEventListener("click", createBackupNow);
  $("backup-list")?.addEventListener("click", (e) => {
    const del = e.target.closest(".btn-bak-del");
    if (del && del.dataset.file) {
      deleteBackupFile(del.dataset.file);
    }
  });
  $("btn-llm-save")?.addEventListener("click", saveLlmSettings);
}

window.quantHub = {
  state,
  loadSymbol,
  requestBoardHistory,
  historyCacheTtlMs,
  syncExchangeCalendar,
  resumeScreens,
  runKronosForecast,
  runQuantScreen,
  syncQuantPool,
  runDailyEvolve,
  loadFactorLibrary,
  toggleFactor,
  settlePredictions,
  isInWatchlist,
  addToWatchlist,
  removeFromWatchlist,
  switchTab,
  sendDrawerChat,
  renderDashboard,
  loadSystemOverview,
  showNoticeModal,
  showConfirmModal,
  showPromptModal,
  fmtPct,
  fmtScaled,
  getActiveScale,
  getDisplayDecimals,
  escapeHtml,
};

window.addEventListener("DOMContentLoaded", () => {
  window.addEventListener("resize", queueChartLayout);
  document.addEventListener("visibilitychange", queueChartLayout);
  document.addEventListener("visibilitychange", resumeScreens);
  window.addEventListener("online", resumeScreens);
  connectResearchSession();
  initSearch();
  initEvents();
  updateLiveToggleUI();
  setInterval(() => refreshActiveSymbolLive({ manual: false }), 30_000);
  $("agent-prompt").value = buildTemplate("comprehensive");
  loadHealth();
  loadWatchlist();
  loadGlobalMarkets();
  loadFactorLibrary();
  loadSymbol("600519");
  loadReviewDashboard();
  loadPaperAccounts();
  loadMonitorOverview();
  loadSentimentLatest();
  loadMetaOverview();
  window.nebulaUI?.init();
});
