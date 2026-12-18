// The browser displays signals. Only the server schedules scans and simulated fills.
(() => {
  const el = id => document.getElementById("day-" + id);
  const account = document.getElementById("paper-account-select");
  const selected = () => Number(account.value);
  const modes = {advice:"只给建议", confirm:"确认后模拟交易", auto:"全自动模拟交易"};
  const pools = {ashare_core:"A 股",mixed_all:"股票 + ETF",etf_core:"ETF"};
  const phases = {pre:"盘前", auction:"竞价观察", live:"盘中", lunch:"午休", closed:"非运行时段"};
  const jobs = {forecast:"持仓预测", risk:"持仓风控", radar:"市场雷达", model:"量化方案", morning:"盘前快讯", auction:"竞价观察"};
  const labels = {running:"分析中", observed:"已评估", pending:"待确认", executing:"正在模拟成交",
    filled:"模拟已成交", expired:"已过期", interrupted:"任务超时", error:"数据异常", blocked:"有委托被拦截"};
  const esc = s => escapeHtml(String(s));
  const line = o => (o.side === "sell" ? "卖出 " : "买入 ") + o.name + " " + o.qty + " 股 @ " + (o.fill_price ?? o.ref_price);
  const clock = stamp => stamp.slice(11,19);
  let data, busy = false, stopping = false, sequence = 0, timer, toastTimer, lastFill;
  const seen = new Set();
  function message(s) {
    el("message").textContent = s;
    el("message").hidden = !s;
  }
  function toast(s) {
    el("toast").textContent = s;
    el("toast").hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el("toast").hidden = true; }, 8000);
  }
  async function api(path = "", body) {
    const response = await fetch("/api/paper/intraday" + path, body ? {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)
    } : {cache:"no-store"});
    const res = await response.json();
    if (!response.ok) throw Error(typeof res.detail === "string" ? res.detail : "请求失败，请核对参数和服务版本");
    return res;
  }
  function put(id, html) {
    const node = el(id);
    if (node._html === html) return;
    node.innerHTML = html;
    node._html = html;
  }
  function controls() {
    const c = data?.config;
    el("start").disabled = busy || stopping || !c || !selected();
    el("start").textContent = c?.enabled ? "更新运行设置" : "启动盘中助手";
    el("stop").disabled = el("abort").disabled = stopping || (c?.enabled === false && !busy);
    if (!c) return;
    const mismatch = c.enabled && selected() && selected() !== c.account_id;
    el("info").textContent = (mismatch ? "正在监控其他账户，更新设置才会切换。 " : "") +
      (c.account_id ? "账户 #" + c.account_id + " · 今日盘中成交 " + data.fills.length + "/" + c.limit + " 笔 · 冷却 " + c.cooldown + " 分钟。 " : "") +
      "仅在工作台打开时运行。连续交易时每 5 分钟检查持仓预测，满足条件可提前减仓。";
    el("info").classList.toggle("day-warn", Boolean(mismatch));
  }
  const money = n => Number(n).toLocaleString("zh-CN",{maximumFractionDigits:2});
  const units = etf => etf ? "份" : "股";
  let ageTimer;
  function renderGuide(next) {
    clearTimeout(ageTimer);
    const cfg = next.config;
    el("guide").hidden = !cfg.enabled || !("next_model" in next);
    if (el("guide").hidden) return;
    const find = job => next.updates.find(x => x.job === job);
    const model = find("model"), radar = find("radar"), risk = find("risk");
    const ideas = model?.ideas || {};
    const live = next.active && next.phase === "live";
    const recent = run => live && run?.remaining > 0 && (run.state === "pending" ||
      (run.state === "observed" && cfg.mode === "advice"));
    const actionable = run => cfg.mode !== "auto" && recent(run) ? run.orders : [];
    const buys = actionable(model).filter(o => o.side === "buy");
    const sales = [...actionable(risk),...actionable(model)].filter(o => o.side === "sell");
    const nextCheck = next.next_model ? "下轮 " + next.next_model : "等待下个交易时段";
    el("review").textContent = "#" + cfg.account_id + " · " + pools[cfg.pool_id] +
      (model ? " · " + clock(model.stamp) : "") + " · " + nextCheck + "（北京）";
    const alert = model?.errors?.[0] || ideas.reasons?.[0];
    let status = "等待量化评估";
    if (!live) status = "暂停交易 · 仅展示最近快照";
    else if (model?.state === "running") status = "正在评估组合";
    else if (model?.state === "error") status = "本轮暂停 · " + model.summary;
    else if (model?.state === "executing" || (model?.state === "pending" && cfg.mode === "auto")) status = "正在复核模拟委托";
    else if (model?.state === "filled") status = "本轮已模拟成交，勿重复下单";
    else if (buys.length) status = "本轮可核对 " + buys.length + " 笔模拟买入";
    else if (model) status = "当前不新增仓位 · " + (alert || (model.orders.length ? "无有效买入方案" : "未选出可买标的"));
    if (sales.length) status += " · 有持仓触发卖出，请看持仓与卖点";
    put("decision", "<b>" + esc(status) + "</b>" +
      (ideas.grade ? "<span>组合 " + esc(ideas.grade) + " 级 · 买入需 A/B 级且通过账户风控</span>" : ""));
    const cards = ideas.cards || [];
    const watches = radar?.ideas?.cards || [];
    const label = item => "<b>" + esc(item.name) + "</b> <small>" + esc(item.symbol.split(":").pop()) + "</small>";
    function candidate(item) {
      const key = item.symbol, unit = units(item.etf);
      const order = buys.find(o => o.symbol === key);
      const fill = next.fills.find(f => f.symbol === key && f.side === "buy");
      const radarOnly = item.rank == null;
      const role = radarOnly ? "成交额观察" : "模型 #" + item.rank;
      const qty = order ? "建议模拟买入 " + order.qty + unit :
        fill ? "今日已买 " + fill.qty + unit : "观察 · 买入 0" + unit;
      let body = "<div>" + label(item) + "<em>" + esc(qty) + "</em></div>";
      if (fill) body += "<p>" + clock(fill.created) + " 模拟成交 ¥" + fill.fill_price + " · 金额 ¥" + money(fill.fill_price * fill.qty) + "</p>";
      body += "<p>" + esc(role) + " · 参考 ¥" + esc(item.price);
      if (radarOnly) {
        body += " · 日内 " + esc(item.pct) + "% · 成交 " + esc(item.turnover) + " 亿</p><p>仅看活跃度，未进入本轮量化候选</p>";
      } else {
        body += esc(item.drivers?.length ? " · " + item.drivers.join("、") : "") + "</p>";
        if (order) {
          const precision = item.etf ? 1000 : 100;
          const low = Math.ceil(order.ref_price * (1-next.drift) * precision - 1e-8) / precision;
          const high = Math.floor(order.ref_price * (1+next.drift) * precision + 1e-8) / precision;
          const size = ideas.equity > 0 ? " · 占净值 " + (100 * order.est_amount / ideas.equity).toFixed(1) + "%" : "";
          body += "<p>本轮复核 ¥" + low + "–" + high + " · 预计含费 ¥" + money(order.cash_required) + size + "</p>";
        } else if (item.reason) body += "<p>" + esc(item.reason) + "</p>";
        body += "<p>按参考价测算 · 止损 ≤ " + esc(item.stop) + " · 止盈 ≥ " + esc(item.target) + "</p>";
      }
      body += '<small class="day-calc" data-price="' + Number(item.price) + '" data-unit="' + unit + '"></small>';
      return '<article class="' + (order ? "day-ready" : "") + '">' + body + "</article>";
    }
    const groups = [false,true].map(etf => {
      const list = cards.filter(x => x.etf === etf);
      const items = list.length ? list : watches.filter(x => x.etf === etf);
      const time = list.length ? model?.stamp : radar?.stamp;
      return "<section><h4>" + (etf ? "ETF" : "个股") + " <small>" + (time ? clock(time) : "") +
        "</small></h4>" + (items.map(candidate).join("") || "<p>等待有效行情和排名</p>") + "</section>";
    });
    put("entry", groups.join(""));
    updateBudget();
    const holds = risk?.holdings || [];
    const sellText = sales.map(o => "<p><b>" + esc(line(o)) + "</b> · " + esc(o.reason) + "</p>").join("");
    const held = holds.map(h => {
      const sold = next.fills.find(f => f.symbol === h.symbol && f.side === "sell" && f.created >= risk.stamp);
      const triggered = h.price != null && ((h.stop && h.price <= h.stop) || (h.target && h.price >= h.target));
      const action = sales.find(o => o.symbol === h.symbol);
      const state = sold ? "已模拟卖出 " + sold.qty : !live || risk.age > 45 ? "历史快照" : risk.state === "running" ? "复核中" :
        h.price == null ? "报价缺失" : !h.available ? "T+1 冻结" : action ? "建议模拟卖出 " + action.qty :
        triggered ? (risk.errors[0] || "已触线，等待复核") : "继续持有 · 卖出 0";
      return "<article><div>" + label(h) + "<em>" + esc(state) + "</em></div><p>现价 " +
        esc(h.price ?? "—") + " · 持有 " + h.qty + " · 可卖 " + h.available +
        "</p><p>止损 ≤ " + esc(h.stop ?? "未设") + " · 止盈 ≥ " + esc(h.target ?? "未设") + "</p>" +
        (h.pair ? "<p>1 日 " + esc(h.pair[0]) + "%　2 日 " + esc(h.pair[1]) + "%</p><p>" +
          esc(h.forecast_note || "") + "</p>" : "") + "</article>";
    }).join("");
    put("exit", sellText + '<div class="day-pair">' + (held || "<p>暂无持仓快照</p>") + "</div>");
    el("foot").textContent = "仅限模拟 · 自动模式只执行通过风控的方案。入场需最新价、卖一价均在方案参考价 ±0.5% 内，最长 90 秒有效。持仓触及止损或止盈时复核全部可卖数量，受 T+1、冷却和每日笔数限制。";
    const expires = [risk,model].filter(recent).filter(r => r.orders.length).map(r => r.remaining);
    if (expires.length) ageTimer = setTimeout(() => {
      if (data !== next) return;
      for (const r of [risk,model]) if (r) r.remaining = 0;
      renderGuide(next);
      refresh();
    }, 1000 * Math.min(...expires));
  }
  function updateBudget() {
    const budget = el("budget").valueAsNumber;
    const ideas = data?.updates.find(x => x.job === "model")?.ideas;
    const fees = ideas?.fees;
    for (const box of el("entry").querySelectorAll(".day-calc")) {
      const price = Number(box.dataset.price);
      let text = "每 100 " + box.dataset.unit + " 约 ¥" + money(price * 100) + "（未含费）";
      if (fees && budget > 0 && price > 0) {
        const cap = Math.min(ideas.cash, budget);
        const fill = Math.round(price * (1 + fees.slippage_bps / 10000) * 1e4) / 1e4;
        const gross = Math.min(cap - fees.min_commission, cap / (1 + fees.commission_rate));
        const qty = Math.max(0, Math.floor(gross / (fill * 100)) * 100);
        text = "按预算和可用现金估算 " + qty + box.dataset.unit + " · 仅试算";
      }
      if (box.textContent !== text) box.textContent = text;
    }
  }
  el("budget").addEventListener("input", updateBudget);
  for (const button of el("guide").querySelectorAll("[data-guide]")) {
    button.onclick = () => {
      for (const tab of el("guide").querySelectorAll("[data-guide]")) {
        el(tab.dataset.guide).hidden = button !== tab;
        tab.setAttribute("aria-pressed", String(button === tab));
      }
      el("budget").parentElement.hidden = button.dataset.guide === "exit";
    };
  }
  function render(next) {
    const c = next.config;
    if (data?.config.revision !== c.revision) {
      for (const key of ["mode","limit","cooldown","pool_id"]) el(key).value = c[key] ?? "ashare_core";
      seen.clear();
    }
    data = next;
    renderGuide(next);
    controls();
    const status = !c.enabled ? "未启动" : (next.active ? "已启动" : "等待工作台连接") + " · #" + c.account_id + " " + modes[c.mode];
    el("status").textContent = status + " · " + (next.calendar_ready === false ? "当年交易日历未更新，暂停运行" : phases[next.phase]) + "（北京）";
    el("dock").hidden = !c.enabled;
    el("open").textContent = "#" + c.account_id + " · " + modes[c.mode] + (next.active ? "" : " · 暂停");
    for (const job of Object.keys(jobs)) {
      const run = next.updates.find(x => x.job === job);
      const prefix = ["morning","auction"].includes(job) ? "<strong>" + jobs[job] + "</strong> " : "";
      if (!run) {
        put(job, prefix + (c.enabled ? "等待对应时段的首次扫描" : "启动后显示结果"));
        continue;
      }
      const pending = run.state === "pending" && c.mode === "confirm";
      const label = run.state === "pending" && !pending ? "等待执行" : labels[run.state];
      let html = prefix + "<time>" + clock(run.stamp) + " · " + label + "</time><strong>" + esc(run.summary) + "</strong>";
      if (pending) html += '<button class="btn btn-amber" data-plan="' + run.id + '">核对并模拟执行 ' + run.orders.length + ' 笔</button>';
      for (const o of run.orders) html += "<p><b>" + esc(line(o)) + "</b><br>" + esc(o.symbol + " · " + o.reason) + "</p>";
      for (const s of [...run.errors,...run.fills,...run.notes]) html += "<p>" + esc(s) + "</p>";
      put(job, html);
      if (run.notify && !seen.has(run.id)) {
        toast(jobs[job] + " · " + (run.errors[0] || (run.orders.length ? "新方案 " + run.orders.length + " 笔" : run.summary)));
        seen.add(run.id);
      }
    }
    put("fills", next.fills.map(f => "<p>" + clock(f.created) + " · #" + f.order_id + " " + esc(line(f)) + "</p>").join("") || "今日暂无盘中模拟成交");
    const latest = next.fills[0];
    if (latest && lastFill?.account === c.account_id && latest.order_id > lastFill.id) {
      toast("账户 #" + c.account_id + " 模拟成交 · " + line(latest));
      if (selected() === c.account_id && document.getElementById("tab-paper").classList.contains("active")) loadPaperSnapshot(c.account_id);
    }
    lastFill = {account:c.account_id, id:latest?.order_id || 0};
  }
  async function refresh() {
    clearTimeout(timer);
    if (busy || stopping) return;
    const request = ++sequence;
    try {
      const result = await api();
      if (request === sequence) render(result);
    } catch {
      if (request === sequence) {
        el("status").textContent = "状态未知，请核对服务连接";
        el("guide").hidden = true;
      }
    } finally {
      if (request === sequence) timer = setTimeout(refresh, data?.config.enabled ? 8000 : 25000);
    }
  }
  async function act(action, emergency = false) {
    if (stopping || (busy && !emergency)) return;
    if (emergency) stopping = true;
    else busy = true;
    const request = ++sequence;
    controls();
    message("");
    try {
      const result = await action(() => sequence === request);
      if (result && request === sequence) render(result);
    } catch (err) {
      if (request === sequence) {
        const msg = emergency ? "停止未确认，请立即检查连接并重试。 " + err.message : err.message;
        message(msg);
        toast(msg);
      }
    } finally {
      if (emergency) stopping = false;
      else busy = false;
      controls();
      refresh();
    }
  }
  el("start").onclick = () => act(async valid => {
    const c = data.config;
    const body = {account_id:selected(), pool_id:el("pool_id").value, mode:el("mode").value, limit:el("limit").valueAsNumber,
      cooldown:el("cooldown").valueAsNumber, revision:c.revision, acknowledge_auto:false};
    for (const key of ["limit","cooldown"]) {
      if (!Number.isInteger(body[key]) || !el(key).reportValidity()) throw Error("请填写范围内的整数");
    }
    if (body.mode === "auto" || (c.enabled && c.account_id !== body.account_id)) {
      const prompt = account.selectedOptions[0].textContent + " · " + modes[body.mode] + " · " + pools[body.pool_id] +
        "。每日最多 " + body.limit + " 笔，单票冷却 " + body.cooldown + " 分钟。" +
        (body.mode === "auto" ? "将自动买卖模拟持仓，无需逐笔确认，不连接券商。" : "") +
        "设置跨日有效，重开工作台自动恢复。更新后旧计划失效。";
      if (!await showConfirmModal(prompt, {title:"确认运行设置",okText:"确认启动"}) || !valid()) return;
      body.acknowledge_auto = body.mode === "auto";
    }
    return api("/start", body);
  });
  el("stop").onclick = el("abort").onclick = () => act(() => api("/stop", {}), true);
  el("panel").addEventListener("click", event => {
    const id = event.target.closest("[data-plan]")?.dataset.plan;
    if (!id) return;
    act(async valid => {
      const run = data.updates.find(x => String(x.id) === id);
      const acct = data.config.account_id;
      if (selected() !== acct) throw Error("请先切回模拟账户 #" + acct);
      if (!run || !await showConfirmModal(run.orders.map(line).join("，") + "。按最新对手价复核，可能部分成交。",
        {title:"模拟账户 #" + acct + " · 确认方案",okText:"确认模拟执行"}) || !valid() || selected() !== acct) return;
      const result = await api("/confirm/" + id, {});
      if (valid()) message([...result.fills,...result.errors].join(" · "));
    });
  });
  el("open").onclick = () => {
    switchTab("paper");
    el("panel").scrollIntoView({block:"center"});
    refresh();
  };
  new MutationObserver(controls).observe(account,{childList:true});
  account.addEventListener("change", controls);
  document.querySelector('[data-tab="paper"]').addEventListener("click", refresh);
  refresh();
})();
