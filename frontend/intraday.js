// The browser displays signals. Only the server schedules scans and simulated fills.
(() => {
  const el = id => document.getElementById("day-" + id);
  const account = document.getElementById("paper-account-select");
  const selected = () => Number(account.value);
  const modes = {advice:"只给建议", confirm:"确认后模拟交易", auto:"全自动模拟交易"};
  const phases = {pre:"盘前", auction:"竞价观察", live:"盘中", lunch:"午休", closed:"非运行时段"};
  const jobs = {risk:"持仓风控", radar:"市场雷达", model:"量化方案", morning:"盘前快讯", auction:"竞价观察"};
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
      "仅在工作台打开时运行，设置跨日保留。";
    el("info").classList.toggle("day-warn", Boolean(mismatch));
  }
  function render(next) {
    const c = next.config;
    if (data?.config.revision !== c.revision) {
      for (const key of ["mode","limit","cooldown"]) el(key).value = c[key];
      seen.clear();
    }
    data = next;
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
      if (request === sequence) el("status").textContent = "状态未知，请核对服务连接";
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
    const body = {account_id:selected(), mode:el("mode").value, limit:el("limit").valueAsNumber,
      cooldown:el("cooldown").valueAsNumber, revision:c.revision, acknowledge_auto:false};
    for (const key of ["limit","cooldown"]) {
      if (!Number.isInteger(body[key]) || !el(key).reportValidity()) throw Error("请填写范围内的整数");
    }
    if (body.mode === "auto" || (c.enabled && c.account_id !== body.account_id)) {
      const prompt = account.selectedOptions[0].textContent + " · " + modes[body.mode] +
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
