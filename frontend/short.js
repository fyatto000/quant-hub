// Read-only observations. Imported diagnostics never leave this page.
(() => {
  const el = id=>document.getElementById("short-"+id);
  const esc = x=>escapeHtml(String(x??"—"));
  const pct = x=>Number.isFinite(x) ? (x>0?"+":"")+x.toFixed(2)+"%" : "—";
  const value = x=>'<b class="'+(x>0?'up':x<0?'down':'flat')+'">'+pct(x)+'</b>';
  const side = {sell:"提前卖出相对持有",buy:"买后价格",watch:"未买观察"};
  function panel(run) {
    if (!run) return '<p>P24 · 等待首次盘后短线验证</p>';
    const stats = run.feedback || {};
    return `<header><b>P24 · 短线独立验证</b><small>${esc(run.day)}　${esc(run.version)}</small></header>
      <p>${esc(run.action)}。排名评级与扣费执行分开考核，至少完成 12 期独立前瞻。</p>
      <div class="rs-scroll"><table><thead><tr><th>策略</th><th>评级</th><th>留出净收益</th><th>双倍成本</th><th>前瞻期数</th><th>复核结果</th></tr></thead>
      <tbody>${Object.entries(run.models).map(([name,v])=>`<tr><td>${esc(name)}</td><td>${esc(v.rating.grade)}</td>
        <td>${value(v.hold.net)}</td><td>${value(v.hold.stress)}</td><td>${esc(v.samples)} 期 · 近 12 期 ${esc(v.wins)} 胜</td>
        <td><details><summary>${esc(v.reasons[0]||"通过，等待盘中复核")}</summary>
        ${esc(v.reasons.slice(1).join(" · "))}　下次结算 ${esc(v.due)}　有效 ${esc(v.days)} 日</details></td></tr>`).join("")}</tbody></table></div>
      <p>今日记录　未买观察 ${esc(stats.observed)} 只 · 买入 ${esc(stats.bought)} 笔 · 卖出 ${esc(stats.sold)} 笔</p>
      <small>1 / 3 / 5 日跟踪仅比较价格，不含费用与分红。卖出后下跌记为避损，观察信号不代表能够成交。</small>
      <p>${(stats.results||[]).map(r=>`${esc(side[r.side])} · ${esc(r.days)}日 ${value(r.mean)} · 正向 ${esc(r.positive)} · 覆盖 ${esc(r.count)}/${esc(r.total)}`).join("<br>")||"等待后续交易日结算"}</p>`;
  }
  function cards(w) {
    if (!w?.cards) return "";
    return `<div class="short-strip"><b>${esc(w.stamp.slice(0,16).replace("T"," "))} 北京</b>
      <span>${esc(w.source)}</span><span>有效 ${esc(w.covered)} / ${esc(w.total)}</span>
      <span>涨幅 ≥6%　${esc(w.hot)}</span><span>候选 ${esc(w.count)}</span></div>
      <p>${w.leaders.map(g=>esc(g.name)+" "+value(g.pct)+" ("+esc(g.size)+")").join("　")}</p>
      <div class="short-cards">${w.cards.map(x=>`<article>
        <strong>${esc(x.name)} ${value(x.pct)}</strong><small>${esc(x.symbol)} · ${esc(x.stamp)} · ${esc(x.price)}</small>
        <span>${esc(x.tags.join(" · "))}</span>
        <small>${esc(x.sector)}　${esc(x.reason)}</small>
        ${x.verified?`<span>复核 ${esc(x.verified.stamp)}　${value(x.verified.pct)}</span>`:""}
        </article>`).join("") || "<p>本轮没有合格候选。缺失和过期报价不计入覆盖。</p>"}</div>
      ${w.exits?.length?"<p>持仓观察　"+w.exits.map(x=>esc(x.name)+" "+value(x.pct)+" · "+esc(x.reason)).join("　")+"</p>":""}`;
  }
  const arms = {base:"动量对照",entry:"板块与回踩",exit:"提前退出",agent:"AI 过滤"};
  function minutePanel(run) {
    if (!run) return "<p>P25 · 等待首次盘后冻结</p>";
    const t=run.today;
    const heading = `<div class="short-strip"><b>${esc(run.day)} · ${esc(run.action)}</b>
      <span>股票 ${esc(run.days.stock)} 日　ETF ${esc(run.days.etf)} 日</span>
      <span>覆盖峰值 ${esc(t.peak_coverage)} 只 · 盘口匹配 ${esc(t.filled)} / ${esc(t.attempts)}</span>
      <span>${esc(run.trials)} 次试验校正 · ${esc(run.version)}</span></div>`;
    const tables = [["stock","股票"],["etf","ETF"]].map(([kind,title])=>{
      if (!run.days[kind]) return "";
      return `<h5>${title} · 已结算 ${esc(run.days[kind])} 日</h5>
        <div class="rs-scroll"><table><thead><tr><th>方案</th><th>评级</th><th>净收益</th>
        <th>相对动量</th><th>相对 P24</th><th>最大回撤</th><th>成交率</th><th>独立前瞻</th><th>复核</th></tr></thead>
        <tbody>${Object.entries(arms).map(([key,label])=>{
          const m=run.models[kind][key], s=m.metrics;
          return `<tr><td>${label}</td><td>${esc(m.grade)}</td><td>${value(s.net)}</td>
            <td>${key==="base"?"—":value(s.relative)}</td><td>${value(s.p24)}</td><td>${value(s.dd)}</td>
            <td>${s.fill_pct==null?"—":esc(s.fill_pct)+"%"} · ${esc(s.filled)}/${esc(s.attempts)}</td>
            <td>${esc(m.rounds)} 期</td><td><details><summary>${esc(m.reasons[0]||"达标待复核")}</summary>
            ${esc(m.reasons.slice(1).join(" · "))}<p>双倍成本 ${value(s.stress)} · 剔除最佳 ${value(s.ex_best)}
            · 换手 ${esc(s.turnover.toFixed(1))}% · 平均盈 / 亏（元） ${esc(s.win.toFixed(2))} / ${esc(s.loss.toFixed(2))}
            · T+1 锁定 ${esc(s.locked)} 次 · AI 配对 ${esc(s.paired)} 次</p>
            ${m.hold?`样本外 ${value(m.oos.net)} · 留出 ${value(m.hold.net)} · DSR ${esc((100*m.dsr).toFixed(1))}% · p ${esc(m.p.toFixed(3))} · 近 12 期有仓 ${esc(m.invested)} / 胜 ${esc(m.wins)}`:""}
            </details></td></tr>`;
        }).join("")}</tbody></table></div>`;
    }).join("");
    return `<div class="minute-results">${heading}${tables||"<small>待验证 · 每池至少 120 个已结算交易日，再观察至少 12 期独立前瞻。缺失盘口不补造。</small>"}</div>`;
  }
  let minuteSnapshot="",minuteScan="";
  function renderMinute(next) {
    const report=el("minute-report"), live=el("minute-live");
    if (!report || !live) return;
    const signature=next.day+"/"+next.config.revision+"/"+next.minute?.day+"/"+next.minute?.version;
    if (signature!==minuteSnapshot) {
      report.innerHTML=minutePanel(next.minute);
      minuteSnapshot=signature;
      minuteScan="";
      live.textContent=next.config.enabled?"连续交易时段每分钟复核，早盘 10 点前记录入场，全天跟踪退出。":"盘中助手未启动。";
    }
    const scan=next.updates.find(x=>x.job==="minute");
    if (!scan || scan.state==="running" || scan.id===minuteScan) return;
    minuteScan=scan.id;
    const m=scan.minute||{};
    live.innerHTML=`<div class="short-strip"><b>${esc(scan.stamp?.slice(11,19))} 北京 · ${esc(scan.summary)}</b>
      <span>${esc(m.source)}</span></div><div class="short-cards">${(m.cards||[]).map(x=>
      `<article><strong>${esc(x.name)} ${value(x.pct)}</strong><small>${esc(x.symbol)} · ${esc(x.bar)}</small>
      <span>${esc(x.sector)} · ${esc(x.reason)}</span></article>`).join("")}</div>`;
  }
  let latest="", identity="";
  function render(next) {
    renderMinute(next);
    const id=next.day+"/"+next.config.revision;
    if (id!==identity) {
      identity=id;
      latest="";
      el("body").textContent=next.config.pool_id==="etf_core"?"当前为 ETF 池，股票自动观察已暂停。":"等待连续交易时段的首次扫描，收盘后可查看行情快照。";
    }
    const scan=next.updates.find(x=>x.job==="short");
    if (!scan || scan.state==="running" || latest===scan.id) return;
    latest=scan.id;
    el("body").innerHTML=cards(scan.watch)||esc(scan.summary);
  }
  async function read(url) {
    const res=await fetch("/api/paper/short-"+url,{cache:"no-store"});
    const data=await res.json();
    if (!res.ok||data.issue) throw Error(data.detail||data.issue||"读取失败");
    return data;
  }
  function compare(a,b) {
    if (b?.schema!=="p24-v1" || !Array.isArray(b.fills) || !Array.isArray(b.scans)) throw Error("请选择 P24 诊断 JSON");
    function describe(r){
      const risk=r.risk, cfg=r.settings;
      const first=r.scans.filter(x=>x.job==="risk").map(x=>x.first).sort()[0];
      return [r.day,cfg.pool_id,cfg.mode,risk.initial_cash,risk.cash,r.performance.total,
              first?.slice(11,19)||"未扫描",r.audits[0]?.grade||"—",r.validation?.version];
    }
    const left=describe(a),right=describe(b);
    const keys=["日期","池","模式","初始资金","现金","累计损益","首轮风控","最近评级","研究版本"];
    const changes=keys.flatMap((k,i)=>left[i]===right[i]?[]:[k+" "+left[i]+" / "+right[i]]);
    const orders=r=>r.fills.map(x=>[x.trade_date,x.canonical_key,x.side,x.qty,x.fill_price].join(" "));
    const remote=new Set(orders(b)),local=new Set(orders(a));
    const diff=(u,v)=>[...u].filter(x=>!v.has(x)).slice(0,6).join("，")||"无";
    return "本机 / 对照机　"+(changes.join(" · ")||"主要配置与损益相同")+"\n仅本机　"+diff(local,remote)+"\n仅对照机　"+diff(remote,local);
  }
  window.shortDesk={panel,render,cards,compare,minutePanel};
  if (!el("body")) return;
  el("snapshot").onclick=async()=>{
    el("snapshot").disabled=true;
    el("message").textContent="正在查找市场快照…";
    try {
      const result=await read("snapshot");
      el("body").innerHTML=cards(result.watch);
      el("message").textContent="只读快照，不计入前瞻和模拟委托。";
    } catch(e){el("message").textContent=e.message;}
    finally{el("snapshot").disabled=false;}
  };
  el("export").onclick=async()=>{
    try {
      const report=await read("report");
      const a=document.createElement("a");
      a.href=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
      a.download="QuantHub-P24-"+report.day+".json";
      a.click();
      setTimeout(()=>URL.revokeObjectURL(a.href),10000);
    } catch(e){el("message").textContent=e.message;}
  };
  el("import").onchange=async e=>{
    const file=e.target.files[0];
    if (!file) return;
    try {
      if (file.size>2000000) throw Error("文件超过 2 MB");
      el("message").textContent=compare(await read("report"),JSON.parse(await file.text()));
    } catch {el("message").textContent="无法对照，请使用另一台电脑导出的 P24 诊断 JSON。";}
    finally{e.target.value="";}
  };
})();
