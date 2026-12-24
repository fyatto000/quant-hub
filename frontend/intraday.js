// The browser displays signals. Only the server schedules scans and simulated fills.
(() => {
  const el = id => document.getElementById("day-" + id);
  const account = document.getElementById("paper-account-select");
  const selected = () => Number(account.value);
  const modes = {advice:"只给建议", confirm:"确认后模拟交易", auto:"全自动模拟交易"};
  const pools = {ashare_core:"A 股",mixed_all:"股票 + ETF",etf_core:"ETF"};
  const phases = {pre:"盘前", auction:"竞价观察", live:"正在运行", lunch:"午休待机", closed:"休市待机"};
  const jobs = {forecast:"持仓预测", risk:"持仓风控", radar:"市场雷达", model:"量化方案", morning:"盘前快讯", auction:"竞价观察"};
  const labels = {running:"分析中", observed:"已评估", pending:"待确认", executing:"正在模拟成交",
    filled:"模拟已成交", expired:"已过期", interrupted:"任务超时", error:"数据异常", blocked:"有委托被拦截"};
  const esc = s => escapeHtml(String(s));
  const isETF = o => o.etf ?? /:(50|51|52|56|58|15|16|18)/.test(o.symbol);
  const line = o => (o.side === "sell" ? "卖出 " : "买入 ") + o.name + " " + o.qty + (isETF(o) ? " 份 @ " : " 股 @ ") + (o.fill_price ?? o.ref_price);
  const clock = stamp => stamp.slice(11,19);
  let data, connected = false, busy = false, stopping = false, sequence = 0, timer, toastTimer, lastFill;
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
    } : {cache:"no-store",signal:window.AbortSignal?.timeout?.(15000)});
    const res = await response.json();
    if (!response.ok) throw Error(typeof res.detail === "string" ? res.detail : "请求失败，请核对参数和服务版本");
    return res;
  }
  function put(id, html) {
    const node = el(id);
    if (!node || node._html === html) return;
    node.innerHTML = html;
    node._html = html;
  }
  function activity(next) {
    if (!next.config.enabled) return ["off","未启动"];
    if (!next.active) return ["wait","等待工作台连接"];
    if (next.calendar_ready===false) return ["wait","交易日历待更新，已暂停"];
    return [next.phase==="live" ? "live" : "standby", phases[next.phase] || "等待交易时段"];
  }

  function controls() {
    const c = data?.config;
    el("start").disabled = !connected || busy || stopping || !c || !selected();
    if (!c) el("advice").disabled=el("auto").disabled=true;
    el("start").textContent = c?.enabled ? "更新运行设置" : "启动盘中助手";
    el("stop").disabled = el("abort").disabled = stopping || (c?.enabled === false && !busy);
    if (!c) return;
    const mismatch = c.enabled && selected() && selected() !== c.account_id;
    for (const mode of ["advice","auto"]) {
      const button = el(mode);
      const on = Boolean(connected && c.enabled && !mismatch && c.mode === mode);
      button.disabled = !connected || on || busy || stopping || !selected();
      if (mode==="auto") {
        const [tone,phase] = activity(data);
        button.textContent = on ? "自动模拟 · "+(tone==="live"?"运行中":tone==="wait"?"等待中":"已开启") : "自动模拟买卖";
        button.title = on ? phase+" · 无需重复启动。单次调仓请用下方一键按钮" : "开启持续自动模拟交易";
      }
      button.setAttribute?.("aria-pressed",String(on));
    }
    el("empty").hidden = !connected || Boolean(c.enabled && !mismatch);
    if (!connected) {
      el("info").textContent = "连接恢复后自动核对运行设置，未确认前请勿重复操作。";
      return;
    }
    el("empty").textContent = mismatch ? "助手正使用账户 #" + c.account_id + "。请切回该账户查看建议，或确认更换运行账户。" :
      "选择「只看建议」或「自动模拟买卖」启动助手。";
    if (!c.enabled || mismatch) put("actions","");
    el("info").textContent = (mismatch ? "正在监控其他账户，更新设置才会切换。 " : "") +
      (c.account_id ? "账户 #" + c.account_id + " · 今日盘中成交 " + data.fills.length + "/" + c.limit + " 笔 · 冷却 " + c.cooldown + " 分钟。 " : "") +
      "仅工作台打开时运行。";
    el("info").classList.toggle("day-warn", Boolean(mismatch));
  }
  const money = n => Number(n).toLocaleString("zh-CN",{maximumFractionDigits:2});
  const units = etf => etf ? "份" : "股";
  let ageTimer, requestedAt = 0;
  function drawDesk() {
    clearTimeout(ageTimer);
    const node = el("desk");
    node.hidden = document.hidden || !data?.active || !data.desk || !data.config.enabled ||
      data.config.account_id !== selected();
    if (node.hidden) return;
    const field = el("budget");
    const budget = field.validity.badInput ? 0 : field.value === "" ? null : Math.max(0,field.valueAsNumber);
    const elapsed = Math.max(0, (Date.now()-requestedAt)/1000);
    const desk = data.desk;
    el("scan").textContent = "模拟账户 #" + data.config.account_id + " · 北京时间 · 下次选股 " + desk.next_scan;
    put("tickets", tradeReference.board(data,budget,elapsed));
    put("levels", tradeReference.levels(data));
    const future = desk.signals.map(x => x.seconds-elapsed).filter(t => t>0);
    if (future.length) ageTimer = setTimeout(drawDesk, Math.min(...future)*1000 + 10);
  }
  el("budget").addEventListener("input",drawDesk);
  account.addEventListener("change",()=>{
    el("guide").hidden=true;
    el("desk").hidden=true;
    put("actions","");
    refresh();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      el("desk").hidden = true;
      clearTimeout(ageTimer);
    } else {
      el("desk").hidden = true;
      refresh();
    }
  });
  function renderGuide(next) {
    drawDesk();
    const cfg = next.config;
    el("guide").hidden = !cfg.enabled || cfg.account_id !== selected() || !("next_model" in next);
    if (el("guide").hidden) return;
    const find = job => next.updates.find(x => x.job === job);
    const model = find("model"), radar = find("radar"), risk = find("risk");
    const ideas = model?.ideas || {};
    const live = next.active && next.phase === "live";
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
    else if (["observed","pending"].includes(model?.state) && model.orders.some(o => o.side === "buy") && model.remaining > 0) status = "有模拟买入方案 · 以顶部盘口复核结果为准";
    else if (model) status = "当前不新增仓位 · " + (alert || (model.orders.length ? "无有效买入方案" : "未选出可买标的"));

    const forecast = find("forecast");
    const lastFill = next.fills[0];
    const activity = lastFill ? "今日已模拟成交 " + next.fills.length + " 笔 · 最近 " +
      clock(lastFill.created) + " " + (lastFill.side === "sell" ? "卖出" : "买入") +
      lastFill.name + " " + lastFill.qty + units(lastFill.etf) : "今日暂无盘中模拟成交";
    put("decision", "<b>" + esc(status) + "</b>" +
      (ideas.grade ? "<span>组合 " + esc(ideas.grade) + " 级 · 新买需 A/B 且通过风控，止损独立检查</span>" : "") +
      "<span>" + esc(activity) + "</span>" +
      (forecast?.summary ? "<span>" + esc(forecast.summary) + "</span>" : ""));
    const cards = ideas.cards || [];
    const watches = radar?.ideas?.cards || [];
    const label = item => "<b>" + esc(item.name) + "</b> <small>" + esc(item.symbol.split(":").pop()) + "</small>";
    function candidate(item) {
      const key = item.symbol, unit = units(item.etf);
      const fill = next.fills.find(f => f.symbol === key && f.side === "buy");
      const radarOnly = item.rank == null;
      const role = radarOnly ? "成交额观察" : "模型 #" + item.rank;
      const qty = fill ? "今日模拟已买 " + fill.qty + unit : "仅观察";
      let body = "<div>" + label(item) + "<em>" + esc(qty) + "</em></div>";
      if (fill) body += "<p>" + clock(fill.created) + " 模拟成交 ¥" + fill.fill_price + " · 金额 ¥" + money(fill.fill_price * fill.qty) + "</p>";
      body += "<p>" + esc(role) + " · 参考 ¥" + esc(item.price);
      if (radarOnly) {
        body += " · 日内 " + esc(item.pct) + "% · 成交 " + esc(item.turnover) + " 亿</p><p>仅看活跃度，未进入本轮量化候选</p>";
      } else {
        body += esc(item.drivers?.length ? " · " + item.drivers.join("、") : "") + "</p>";
        if (item.reason) body += "<p>" + esc(item.reason) + "</p>";
        body += "<p>按参考价测算 · 止损 ≤ " + esc(item.stop) + " · 止盈 ≥ " + esc(item.target) + "</p>";
      }
      const lot = /^XSHG:68[89]/.test(key) ? 200 : 100;
      body += "<small>按 " + lot + unit + " 估算 ¥" + money(lot*item.price) + "（未含费，仅观察）</small>";
      return "<article>" + body + "</article>";
    }
    const groups = [false,true].map(etf => {
      const list = cards.filter(x => x.etf === etf);
      const items = list.length ? list : watches.filter(x => x.etf === etf);
      const time = list.length ? model?.stamp : radar?.stamp;
      return "<section><h4>" + (etf ? "ETF" : "个股") + " <small>" + (time ? clock(time) : "") +
        "</small></h4>" + (items.map(candidate).join("") || "<p>等待有效行情和排名</p>") + "</section>";
    });
    put("entry", groups.join(""));
    const holds = risk?.holdings || [];
    const held = holds.map(h => {
      const sold = next.fills.find(f => f.symbol === h.symbol && f.side === "sell" && f.created >= risk.stamp);
      const triggered = h.price != null && ((h.stop && h.price <= h.stop) || (h.target && h.price >= h.target));
      const signal = risk.orders.find(o => o.symbol === h.symbol);
      const unit = units(isETF(h));
      const state = sold ? "已模拟卖出 " + sold.qty + unit : !live || risk.age > 45 ? "历史快照" : risk.state === "running" ? "复核中" :
        h.price == null ? "报价缺失" : !h.available ? "T+1 冻结" : signal ? "触发风控 · 请看顶部复核状态" :
        triggered ? (risk.errors[0] || "已触线，等待复核") : "未触及止损止盈线";
      const cost = h.avg_cost > 0 && h.price > 0 ? " · 浮动 " + ((h.price/h.avg_cost-1)*100).toFixed(2) + "%" : "";
      const gap = h.price > h.stop && h.stop > 0 ? "（再跌 " + (100*(1-h.stop/h.price)).toFixed(2) + "%）" : "";
      return "<article><div>" + label(h) + "<em>" + esc(state) + "</em></div><p>现价 " +
        esc(h.price ?? "—") + " · 持有 " + h.qty + unit + " · 可卖 " + h.available + unit +
        esc(cost) + "</p><p>止损 ≤ " + esc(h.stop ?? "未设") + esc(gap) + " · 止盈 ≥ " + esc(h.target ?? "未设") + "</p>" +
        (h.pair ? "<p>1 日 " + esc(h.pair[0]) + "%　2 日 " + esc(h.pair[1]) + "%</p><p>" +
          esc(h.forecast_note || "") + "</p>" : live && risk.age <= 45 && risk.state !== "running" && !sold && !triggered && !signal && h.price != null ?
          "<p>暂无有效双周期预测，独立止损止盈仍在检查</p>" : "") + "</article>";
    }).join("");
    put("exit", '<div class="day-pair">' + (held || "<p>暂无持仓快照</p>") + "</div>");
    el("foot").textContent = "仅限模拟 · 自动模式只执行通过风控的方案。入场需最新价、卖一价均在方案参考价 ±0.5% 内，最长 90 秒有效。持仓触及止损或止盈时复核全部可卖数量，受 T+1、冷却和每日笔数限制。";
  }
  for (const button of el("guide").querySelectorAll("[data-guide]")) {
    button.onclick = () => {
      for (const tab of el("guide").querySelectorAll("[data-guide]")) {
        el(tab.dataset.guide).hidden = button !== tab;
        tab.setAttribute("aria-pressed", String(button === tab));
      }
    };
  }
  function hideAdvice(status) {
    connected=false;
    el("status").dataset.state=el("dock").dataset.state="wait";
    el("status").textContent = status;
    el("open").textContent="模拟状态待确认";
    el("pilot").hidden=true;
    controls();
    put("actions","");
    el("guide").hidden = true;
    clearTimeout(ageTimer);
    if (data) delete data.desk;
    el("desk").hidden = true;
  }
  function render(next) {
    try {
      connected=true;
      renderSnapshot(next);
    } catch (error) {
      console.error("盘中助手显示异常", error);
      hideAdvice("已收到服务数据，页面显示异常，请刷新页面");
    }
  }
  function renderPilot(next) {
    const panel=el("pilot"), b=next.pilot, c=next.config;
    if (!panel) return;
    panel.hidden=!b || c.account_id!==selected();
    if (panel.hidden) return;
    const running=b.enabled && c.enabled && next.active && next.calendar_ready!==false && c.mode==="auto";
    const mode=!b.enabled ? "未开启新仓" : !running ? "随工作台暂停" :
      b.paused ? b.note+" · 仅研究" : next.phase!=="live" ? activity(next)[1] : b.stale?.length ? "持仓报价待核" : "正在运行 · "+b.note;
    const scope=c.pool_id==="ashare_core"?"股票":c.pool_id==="etf_core"?"ETF":"股票 + ETF";
    el("pilot-state").textContent=scope+" · "+mode+(b.nav!=null ?
      " · 权益 ¥"+money(b.nav)+" · 今日 "+(b.today>0?"+":"")+money(b.today)+" 元 · "+b.trades+" 笔" : "");
    const btn=el("pilot-toggle");
    btn.disabled=!b.enabled && (!next.active || c.mode!=="auto");
    const rec=b.recovery || {}, resume=el("pilot-resume");
    btn.textContent=rec.since ? (b.enabled?"暂停影子观察":"继续影子观察") : (b.enabled?"暂停短线开仓":"开启短线模拟");
    if (resume) {
      resume.hidden=!rec.since;
      resume.disabled=!rec.token || !running || next.phase!=="live" || stopping;
    }
    const health=el("pilot-health");
    if (health) {
      const counts=["stock","etf"].filter(k=>c.pool_id==="mixed_all" || c.pool_id===(k==="stock"?"ashare_core":"etf_core"))
        .map(k=>(k==="stock"?"股票 ":"ETF ")+(b.profiles?.[k]?.days||0)+"/20");
      const tip=rec.since ? (rec.token && next.phase!=="live"?"需在交易时段复核":rec.message)+" · 复核 "+rec.days+"/"+rec.target+" 日 · 压力净额 ¥"+money(rec.after_cost) :
        b.probation ? "限一仓观察 · 剩余 "+b.probation+" 次平仓" : b.note;
      health.textContent=[b.regime?"最近市场 "+b.regime:"",counts.length?"完整周期 "+counts.join(" / "):"",tip].filter(Boolean).join(" · ");
    }
    el("pilot-risk").textContent="独立资金上限 5 万元，最多 3 仓，单笔预估风险不超过 1,000 元。回撤 3% 或连亏 3 笔暂停开仓。仅模拟，实际损失可超过预算。";
    const lines=[];
    if (b.proof) {
      lines.push("现金 ¥"+money(b.cash)+" · 回撤 "+b.drawdown.toFixed(2)+"% · 待复核 "+b.pending+
        " 笔 · 候选 "+(c.pool_id!=="etf_core"?(b.proof.stocks?.length||0)+" 只股票 ":"")+
        (c.pool_id!=="ashare_core"?b.proof.core.length+" 只 ETF":""));
      function progress(kind) {
        const p=b.profiles?.[kind];
        if(!p) return "等待新样本";
        const policy={rotation:"相对放量优先",breakout:"新高确认",base:"基础方案"}[p.active||p.policy];
        return policy+" · 对照 "+p.days+"/"+p.target+" 日";
      }
      if(c.pool_id!=="ashare_core") lines.push("ETF · "+(b.proof.arms.includes("volume")?
        "09:34–11:29、13:05–14:55 · 扩展时段须同刻放量 ≥1.2 倍":"扩展时段待验证")+" · "+progress("etf"));
      if(c.pool_id!=="etf_core") lines.push("股票回踩 · "+(b.proof.stock_arms?.includes("reclaim")?
        "09:35–10:00 试单，其他时段影子验证":"仅观察")+" · "+progress("stock"));
      lines.push("北京时间 · "+b.note+(b.last_scan?" · 最近扫描 "+b.last_scan.slice(5,16).replace("T"," "):""));
      if (b.horizons && Object.keys(b.horizons).length)
        lines.push("影子持有至同刻的对照均值 · "+[1,3,5].map(n=>{
          const m=b.horizons[n];
          return n+" 日 "+(m?.count?"¥"+money(m.net/m.count)+"（"+m.count+" 次）":"待核验");
        }).join(" / "));
      if(b.realized && Object.keys(b.realized).length) lines.push("升级后已实现 · 股票 ¥"+money(b.realized.stock||0)+" · ETF ¥"+money(b.realized.etf||0));
      for(const o of b.intents||[]) lines.push("待确认 "+o.name+" · 参考 "+o.ref+" × "+o.estimate+
        (o.arm==="reclaim"?" 股":" 份")+" · 以复核盘口为准");
      for (const [k,x] of Object.entries(b.positions)) lines.push(x.name+" "+k+" · "+x.qty+(x.kind==="stock"?" 股":" 份")+" · 估值 ¥"+
        money(x.qty*x.mark)+" · 浮盈亏 "+money(x.qty*x.mark-x.cost)+" 元"+(x.stop?" · 待卖 "+x.stop.why:""));
      for (const x of [...b.orders].reverse()) lines.push(x.stamp.slice(5,16).replace("T"," ")+" · "+
        (x.side==="buy"?"买入 ":"卖出 ")+x.name+" "+x.qty+(x.kind==="stock"?" 股":" 份")+" @ "+x.price+" · ¥"+money(x.amount)+" · "+x.reason+(x.side==="buy"?(x.volume_ratio==null?" · 同刻样本积累中":" · 同刻 "+x.volume_ratio.toFixed(2)+" 倍"):""));
    } else lines.push("请开启自动模拟模式。试验资金独立，跟随选股范围，不改变主账户准入。");
    put("pilot-log",lines.map(x=>"<p>"+esc(x)+"</p>").join(""));
    const audit=next.gap_audit;
    const text=audit ? audit.day+" · 盘后补采 "+audit.restored+"/"+audit.slots+" 个时点 · 有效 "+
      audit.bars+"/"+audit.records+" 条 · 无新增成交 "+audit.inactive+" 条 · 仅研究" : "";
    const tests=(next.pilot_tests||[]).map(x=>(x.pool==="stock"?"股票":"ETF")+" "+x.label+" "+
      x.net.toFixed(3)+"% · "+x.fills+" 笔"+(x.reasons.length?" · "+x.reasons.length+" 项待核":" · 仅观察"));
    const r=b.rolling;
    const history=r ? "<p>"+esc("P29 历史估算 · "+r.start+" 至 "+r.end+" · 5 段各 100 日独立起算，混合累计 "+
      money(r.net)+" 元"+(r.volume!=null?" · 同刻放量 "+money(r.volume)+" 元，最差回撤 "+r.volume_dd.toFixed(2)+"%，"+r.volume_pauses+" 段暂停":"")+" · 非验证成绩")+"</p>":"";
    const cmp=b.comparison;
    const trial=cmp?.mixed && cmp.etf && cmp.stock ? "<p>"+esc("P30 历史估算 · 5 段各 100 日 · 混合 ¥"+
      money(cmp.mixed.net)+"，最差回撤 "+cmp.mixed.dd.toFixed(2)+"% · 独立回放 ETF ¥"+money(cmp.etf.net)+
      " / 股票 ¥"+money(cmp.stock.net)+" · 各方案独立起算，不可相加")+"</p>" : "";
    const cont=b.continuous;
    const replay=cont ? "<p>"+esc("P30 连续 500 日 · 熔断后不干预 · 混合 ¥"+money(cont.mixed)+
      " / ETF ¥"+money(cont.etf)+" / 股票 ¥"+money(cont.stock)+" · 独立回放，未计入 P31 验证")+"</p>" : "";
    put("pilot-research",(replay||trial||history||text||tests.length)?'<details><summary>历史对照与行情核验</summary>'+replay+trial+history+esc(text)+
      (tests.length?"<p>历史留出对照 · 不参与下单</p>"+tests.map(x=>"<p>"+esc(x)+"</p>").join(""):"")+"</details>":"");
  }
  if (el("pilot-resume")) el("pilot-resume").onclick=()=>act(async valid=>{
    const c=data.config, r=data.pilot.recovery;
    if (!r?.token || selected()!==c.account_id || !data.active || data.phase!=="live") return;
    const ok=await showConfirmModal("暂停原因为"+r.reason+"。已复核 "+r.days+" 个影子入场日，加倍费用后净额 ¥"+
      money(r.after_cost)+"。恢复后前三次平仓期间最多持一仓，原净值、历史峰值和回撤限制保持不变。确认恢复独立模拟开仓？",
      {title:"人工复核独立短线账户",okText:"确认恢复模拟"});
    if (ok && valid() && selected()===c.account_id)
      return api("/pilot/resume",{account_id:c.account_id,revision:c.revision,token:r.token});
  });
  if (el("pilot-toggle")) el("pilot-toggle").onclick=()=>act(async valid=>{
    const c=data.config, enabled=!data.pilot.enabled;
    if (enabled && !await showConfirmModal(data.pilot.recovery?.since?"仅继续影子观察，保留开仓暂停状态。":"使用独立虚拟资金，按选股范围和实时盘口模拟 ETF 全天放量及股票早盘小仓交易。主账户资金和交易权限不变。", {title:"开启独立短线模拟",okText:"确认开启"})) return;
    if (!valid() || selected()!==c.account_id) return;
    return api("/pilot",{account_id:c.account_id,revision:c.revision,enabled});
  });

  function renderSnapshot(next) {
    window.quantHub?.syncExchangeCalendar?.(next);
    const c = next.config;
    if (data?.config.revision !== c.revision) {
      for (const key of ["mode","limit","cooldown","pool_id"]) el(key).value = c[key] ?? "ashare_core";
      seen.clear();
    }
    data = next;
    renderGuide(next);
    renderPilot(next);
    try { window.shortDesk?.render(next); }
    catch (error) { console.error("短线观察显示失败",error); }
    controls();
    const [tone,phase]=activity(next);
    el("status").dataset.state=el("dock").dataset.state=tone;
    const mode="#"+c.account_id+" "+modes[c.mode];
    el("status").textContent = c.enabled ? (tone==="wait"?"":"已启动 · ")+mode+" · "+phase+"（北京时间）" : phase;
    el("dock").hidden = !c.enabled;
    el("open").textContent = mode+" · "+phase;
    const alerts=[];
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
      if (pending && c.account_id===selected() && next.active && next.phase==="live" && run.remaining>0) {
        alerts.push('<button class="btn btn-amber" data-plan="' + Number(run.id) + '">核对并模拟执行 ' + run.orders.length + ' 笔</button>');
      }
      if (c.account_id===selected() && next.active && next.phase==="live" &&
          (job==="risk" || job==="model") && (run.state==="error" || run.state==="blocked" ||
            (job==="risk" && run.holdings?.some(p=>p.price==null) && run.state!=="running"))) {
        alerts.push("<span>"+jobs[job]+" · "+esc(run.errors?.[0]||run.summary)+"</span>");
      }
      for (const o of run.orders) html += "<p><b>" + esc(line(o)) + "</b><br>" + esc(o.symbol + " · " + o.reason) + "</p>";
      for (const s of [...run.errors,...run.fills,...run.notes]) html += "<p>" + esc(s) + "</p>";
      put(job, html);
      if (run.notify && !seen.has(run.id)) {
        toast(jobs[job] + " · " + (run.errors[0] || (run.orders.length ? "新方案 " + run.orders.length + " 笔" : run.summary)));
        seen.add(run.id);
      }
    }
    if (c.enabled && c.account_id===selected() && next.active && next.phase==="live") {
      const scan=next.updates.find(x=>x.job==="minute");
      if (scan?.minute?.checked>0 && scan.minute.verified===0 &&
          !/^(09:3[0-3]|13:0[0-3])$/.test(scan.stamp.slice(11,16))) {
        alerts.push("<span>分时行情待核验 · "+esc(scan.minute.confirmation || "暂无短线确认")+"</span>");
      }
    }
    put("actions",alerts.join(""));
    const net = f => Number.isFinite(f.net_amount) ?
      (f.side === "buy" ? " · 含费支出 ¥" : " · 净收 ¥") + money(Math.abs(f.net_amount)) : "";
    put("fills", next.fills.map(f => "<p>" + clock(f.created) + " · #" + f.order_id + " " + esc(line(f)) + net(f) + "</p>").join("") || "今日暂无盘中模拟成交");
    const latest = next.fills[0];
    if (latest && lastFill?.account === c.account_id && latest.order_id > lastFill.id) {
      toast("账户 #" + c.account_id + " 模拟成交 · " + line(latest) + net(latest));
      if (selected() === c.account_id && document.getElementById("tab-paper").classList.contains("active")) loadPaperSnapshot(c.account_id);
    }
    lastFill = {account:c.account_id, id:latest?.order_id || 0};
  }
  async function refresh() {
    clearTimeout(timer);
    if (busy || stopping) return;
    const request = ++sequence;
    try {
      const start = Date.now();
      const show = !document.hidden && document.getElementById("tab-paper").classList.contains("active");
      const result = await api(show ? "?guide=true" : "");
      if (request === sequence) {
        requestedAt = start;
        const recovered = !connected && Boolean(data);
        render(result);
        if (connected && recovered) window.quantHub?.resumeScreens?.();
      }
    } catch {
      if (request === sequence) {
        hideAdvice("连接异常 · 运行状态待确认，正在自动重连");
      }
    } finally {
      if (request === sequence) timer = setTimeout(refresh, !connected ? 5000 : data?.config.enabled ? 8000 : 25000);
    }
  }
  async function act(action, emergency = false) {
    if (stopping || ((!connected || busy) && !emergency)) return;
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
  function startMode(mode) {
    return act(async valid => {
      const c = data.config;
      const body = {account_id:selected(), pool_id:mode ? c.pool_id : el("pool_id").value,
        mode:mode || el("mode").value, limit:mode ? c.limit : el("limit").valueAsNumber,
        cooldown:mode ? c.cooldown : el("cooldown").valueAsNumber, revision:c.revision, acknowledge_auto:false};
      for (const key of ["limit","cooldown"]) {
        if (!Number.isInteger(body[key]) || (!mode && !el(key).reportValidity())) throw Error("请填写范围内的整数");
      }
      if (body.mode === "auto" || (c.enabled && c.account_id !== body.account_id)) {
        const prompt = account.selectedOptions[0].textContent + " · " + modes[body.mode] + " · " + pools[body.pool_id] +
          "。每日最多 " + body.limit + " 笔，单票冷却 " + body.cooldown + " 分钟。" +
          (body.mode === "auto" ? "将自动买卖模拟持仓，无需逐笔确认，不连接券商。" : "") +
          "设置跨日有效，重开工作台自动恢复。更新后旧计划失效。";
        if (!await showConfirmModal(prompt, {title:"确认运行设置",okText:"确认启动"}) || !valid()) return;
        body.acknowledge_auto = body.mode === "auto";
      }
      if (!valid() || selected()!==body.account_id || data.config.revision!==body.revision) {
        throw Error("账户或运行设置已改变，请重新核对");
      }
      return api("/start", body);
    });
  }
  el("start").onclick=()=>startMode();
  el("advice").onclick=()=>startMode("advice");
  el("auto").onclick=()=>startMode("auto");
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
  new MutationObserver(() => {controls(); drawDesk();}).observe(account,{childList:true});
  account.addEventListener("change", controls);
  document.querySelector('[data-tab="paper"]').addEventListener("click", () => setTimeout(refresh,0));
  refresh();
})();
