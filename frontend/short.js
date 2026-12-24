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
  const precisionNames={base:"动量对照",strength:"强度确认",volume:"同刻放量",retest:"突破回踩",combined:"放量与回踩",early:"确认后提前退出"};
  function precisionPanel(run) {
    if (!run?.history?.pools) return "<p>等待盘后冻结 P27 方案。P22 至 P26 继续独立验证。</p>";
    const ret=x=>Number.isFinite(x)?`<b class="${x>0?"up":x<0?"down":"flat"}">${x>0?"+":""}${x.toFixed(4)}%</b>`:"—";
    const score=x=>Number.isFinite(x)?(100*x).toFixed(1)+"%":"样本不足";
    const amount=x=>Number.isFinite(x)?"¥"+x.toFixed(2):"—";
    const counts=x=>Object.entries(x||{}).map(([key,n])=>esc(key)+" "+esc(n)).join(" · ");
    const pools=Object.entries(run.history.pools).map(([pool,h])=>{
      const lane=run.lanes[pool], label=pool==="stock"?"股票":"ETF";
      const table=Object.entries(precisionNames).map(([id,name])=>{
        const a=h.arms[id],f=lane.arms[id];
        if (!a) return "";
        const m=a.attribution.totals;
        const starts=a.stats.starts.map((x,i)=>`起点 ${i+1}　非零 ${esc(x.active)}/${esc(x.n)}　DSR ${score(x.dsr)}`).join("<br>");
        return `<tr><td>${name}</td><td>${ret(a.oos.net)}</td><td>${ret(a.hold.net)}</td>
          <td>${ret(a.hold.stress)}</td><td>${esc(a.hold.fills)} 笔 / ${esc(a.hold.active)} 日</td>
          <td>${score(a.stats.worst)}</td><td>${esc(a.status)}</td>
          <td><details><summary>查看依据</summary>
          ${esc(a.reasons.join(" · ")||"历史对照")}<br>
          区块检验 p ${Number(a.stats.p).toFixed(3)} · 正超额起点 ${esc(a.stats.positive)}/6<br>${starts}
          <br>待结算 ${esc(a.pending)} · 末段回撤 ${ret(a.hold.dd)} · 去最佳 ${ret(a.hold.ex_best)}
          <br>末段同日等额配对 ${esc(a.paired[1].pairs)} 笔 · 平均差 ${ret(a.paired[1].edge)}
          <br>末段可归因 ${esc(m.matched||0)} 笔 · 价格待核 ${esc(m.unverified||0)} · 缺可卖价 ${esc(m.unavailable||0)}
          <br>当日 ${amount(m.intraday)} · 隔夜至首次可卖 ${amount(m.overnight)} · 此后 ${amount(m.after)}
          <br>${counts(a.attribution.exits)}
          ${f?`<br>冻结后已结算 ${esc(f.fills)} 笔 · ${ret(f.net)} · ${esc(f.reasons.join(" · ")||"仅供研究")}`:""}
          </details></td></tr>`;
      }).join("");
      const missing=(h.coverage||[]).filter(x=>!x.verified).map(x=>esc(x.code)+" "+esc(x.label));
      return `<details class="replay-pool"><summary><b>${label}</b><span>历史 ${esc(h.count)}/${esc(h.target)} 只</span>
        <span>冻结后结算 ${esc(lane.days)} 日 · 独立前瞻 ${esc(lane.rounds)} 期 · 缺口 ${esc(lane.gaps)} 期${lane.delayed?" · 退出待核":""}</span></summary>
        <p>历史筛选记录　${counts(h.audit)||"等待数据"}</p>
        ${Object.keys(h.audit_delta||{}).length?`<p>日线核验快照与 P26 有差异，成交及原始净收益一致。待核笔数（P26 → P27） ${Object.entries(h.audit_delta).map(([part,x])=>(part==="hold"?"末段":"样本外")+" "+esc(x.previous)+" → "+esc(x.current)).join(" · ")}</p>`:""}
        ${missing.length?`<details><summary>缺少 ${missing.length} 只 ETF 的历史分钟数据</summary>${missing.join(" · ")}</details>`:""}
        ${table?`<div class="rs-scroll"><table><thead><tr><th>假设</th><th>样本外</th><th>末段</th><th>双倍成本</th><th>末段成交 / 有仓</th><th>最低 DSR</th><th>初筛</th><th>归因和前瞻</th></tr></thead>
        <tbody>${table}</tbody></table></div>`:"<p>历史数据不足</p>"}</details>`;
    }).join("");
    return `<div class="minute-results"><div class="short-strip"><b>${esc(run.action)}</b>
      <span>${esc(run.version)} · ${esc(run.trials)} 次试验校正 · 核验快照 ${esc(run.history.audit_id)}</span>
      <span>冻结于 ${esc(run.frozen_at.slice(0,16).replace("T"," "))} 北京</span>
      <span>待结算 ${esc(run.pending)} 组</span></div>
      ${run.today?.observed?`<p>盘后核验 · 归档 ${esc(run.today.observed)} 帧 · 至少一只分时有效 ${esc(run.today.quality?.verified||0)} 帧 · 开盘积累 ${esc(run.today.quality?.warming||0)} 帧 · 没有核验对象 ${esc(run.today.quality?.empty||0)} 帧 · 全部缺失 ${esc(run.today.quality?.missing||0)} 帧</p>`:""}${pools}
      <small>历史以同池广度近似板块，按下一分钟均价估算。末段已用于诊断，归因金额为分组损益之和。正式前瞻仅用冻结后的盘口，股票按当时板块、ETF 按同池强度核验。历史结果不授予交易资格。</small></div>`;
  }
  let precisionSnapshot="";
  function renderPrecision(next) {
    const report=el("precision-report");
    if (!report || !("precision" in next)) return;
    const sig=next.config.revision+"/"+next.precision?.version+"/"+next.precision?.day;
    if (precisionSnapshot===sig) return;
    report.innerHTML=precisionPanel(next.precision);
    precisionSnapshot=sig;
  }
  const replayNames={base:"动量对照",early:"原提前退出",breakout:"放量突破",confirm:"持续走弱退出",combined:"突破与退出"};
  function replayPanel(run) {
    if (!run?.history) return "<p>等待工作台在盘外时段冻结研究方案。已有验证继续独立运行。</p>";
    const h=run.history;
    const returns=x=>Number.isFinite(x)?`<b class="${x>0?"up":x<0?"down":"flat"}">${x>0?"+":""}${x.toFixed(4)}%</b>`:"—";
    const blocks=[["stock","股票"],["etf","ETF"]].map(([kind,title])=>{
      const p=h.pools[kind], lane=run.lanes[kind];
      const rows=Object.entries(replayNames).map(([id,label])=>{
        const m=p.arms[id], live=lane.arms[id];
        if(!m) return "";
        return `<tr><td>${label}</td><td>${esc(m.total.fills)}</td><td>${returns(m.total.net)}</td>
          <td>${returns(m.oos.net)}</td><td>${returns(m.hold.net)}</td><td>${returns(m.hold.stress)}</td>
          <td>${esc(m.total.locked)} / ${esc(m.total.fills)}</td><td><details><summary>${esc(m.status)}</summary>
          ${esc(m.reasons.join(" · ")||"历史对照，仅用于比较")}<br>留出有仓 ${esc(m.hold.active)} 日 · 剔除最佳 ${returns(m.hold.ex_best)}
          <br>末段单位买入金额收益 ${returns(m.hold.per_cash)} · 价格差异排除后 ${returns(m.hold.clean)}
          <br>样本外 DSR ${esc((100*m.dsr).toFixed(1))}% · 留出回撤 ${returns(m.hold.dd)}
          <br>前瞻近 12 期有仓 ${esc(live.invested)} 期 · 跑赢动量 ${esc(live.wins)} 期
          <br>前瞻净收益 ${returns(live.net)} · 双倍成本 ${returns(live.stress)}</details></td></tr>`;
      }).join("");
      return `<details class="replay-pool"><summary><b>${title}</b><span>历史 ${esc(p.days)} 日 · 覆盖 ${esc(p.count)} / ${esc(p.target)} 只</span>
        <span>独立前瞻 ${esc(lane.count)} 期 · 缺口 ${esc(lane.gaps)} 期</span>
        <span>${p.count<p.target?"覆盖不全 · ":""}${esc(p.pending)} 笔待结算</span></summary>
        ${rows?`<div class="rs-scroll"><table><thead><tr><th>方案</th><th>估算成交</th><th>全段</th><th>样本外</th><th>末段复核</th><th>末段双倍成本</th><th>当日触发退出</th><th>初筛</th></tr></thead>
        <tbody>${rows}</tbody></table></div>`:"<p>分钟样本不足，暂无历史收益。</p>"}</details>`;
    }).join("");
    return `<div class="minute-results"><div class="short-strip"><b>${esc(run.action)}</b>
      <span>历史入场 ${esc(h.start)} 至 ${esc(h.last)}</span><span>冻结 ${esc(run.frozen_at.slice(0,16).replace("T"," "))} 北京</span>
      <span>${esc(run.trials)} 次试验校正 · ${esc(run.version)}</span></div>${blocks}
      <small>固定核心池 · 下一分钟均价估算 · 含交易成本。末段数据已用于研究，历史结果不计入正式前瞻，也不授予交易资格。</small></div>`;
  }
  let replaySnapshot="";
  function renderReplay(next) {
    const report=el("replay-report");
    if (!report) return;
    const sig=next.config.revision+"/"+next.replay?.version+"/"+next.replay?.day;
    if (sig===replaySnapshot) return;
    report.innerHTML=replayPanel(next.replay);
    replaySnapshot=sig;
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
      if (el("precision-live")) el("precision-live").textContent="";
      live.textContent=next.config.enabled?"连续交易时段每分钟复核，早盘 10 点前记录入场，全天跟踪退出。":"盘中助手未启动。";
    }
    const scan=next.updates.find(x=>x.job==="minute");
    if (!scan || scan.state==="running") return;
    const m=scan.minute||{}, review=m.review;
    const key=scan.id+"/"+(review?.added??"pending");
    if (key===minuteScan) return;
    minuteScan=key;
    const after=review ? `<span>盘后补核 +${review.added} · 合计 ${review.live+review.added}/${review.checked} · 仅研究，不回填信号</span>` : "";
    const gaps=review?.missing || m.missing || [];
    const missing=gaps.length ? `<details><summary>待核 ${gaps.length} 只</summary>${gaps.map(esc).join(" · ")}</details>` : "";
    const clock=scan.stamp?.slice(11,16)||"";
    const warming=(clock>="09:30" && clock<"09:34") || (clock>="13:00" && clock<"13:04");
    const quality=m.checked>0 && m.verified===0 ? (warming?"等待连续 4 根已结束的分钟线":"分时行情缺失或未通过核验，本轮暂停生成分时信号"):"";
    const watch=el("precision-live");
    if (watch) watch.innerHTML=m.precision?.length?`<small>${esc(scan.stamp?.slice(11,19))} 北京 · 观察候选 · 未确认成交</small>
      <div class="short-cards">${m.precision.map(x=>`<article><strong>${esc(x.name)}</strong>
      <small>${esc(x.symbol)} · ${esc(x.tag)} · 广度 ${pct(100*x.breadth)}</small>
      <span>${esc(x.reason)}</span></article>`).join("")}</div>`:"";
    live.innerHTML=`<div class="short-strip"><b>${esc(scan.stamp?.slice(11,19))} 北京 · ${esc(scan.summary)}</b>${after}${missing}
      <span>${esc(m.source)}</span>${m.confirmation?`<span>分时核验 · ${esc(m.confirmation)}</span>`:""}${quality?`<span>${quality}</span>`:""}</div><div class="short-cards">${(m.cards||[]).map(x=>
      `<article><strong>${esc(x.name)} ${value(x.pct)}</strong><small>${esc(x.symbol)} · ${esc(x.bar)}</small>
      <span>${esc(x.sector)} · ${esc(x.reason)}</span></article>`).join("")}</div>`;
  }
  let latest="", identity="";
  function render(next) {
    renderMinute(next);
    renderReplay(next);
    renderPrecision(next);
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
  window.shortDesk={panel,render,cards,compare,minutePanel,replayPanel,precisionPanel};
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
