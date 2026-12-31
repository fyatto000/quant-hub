(() => {
  const by = id => document.getElementById(id);
  const dialog = by("evo-dialog"), date = by("evo-date"), run = by("evo-run");
  const optIds = {lean:"evo-lean",ai_research:"evo-ai-research",ai_events:"evo-ai-events", reflection:"evo-reflection", analysis:"evo-analysis", paper_execute:"evo-execute"};
  const label = key => researchTasks[key] || key;
  const esc = value => escapeHtml(String(value ?? ""));
  let timer, version=0, busy=false, saved, message="", loading=0;

  function toggle() {
    const full = by("evo-full").checked;
    by("evo-custom").hidden=full;
    for (const key of ["sched-interface","sched-weekdays"]) {
      const box=by(key);
      box.disabled=full;
      if (full) box.checked=true;
    }
    by("evo-description").hidden=!full;
  }

  async function configure(cfg) {
    const seq=++loading;
    saved=cfg;
    const options=cfg.evolution_options || {};
    by("evo-full").checked=!!cfg.full_evolution;
    for (const [k,id] of Object.entries(optIds)) by(id).checked=!!options[k];
    by("evo-ai-limit").value=options.ai_limit ?? 4;
    by("evo-ai-units").value=options.ai_units ?? 60000;
    toggle();
    const select=by("evo-account");
    select.replaceChildren(new Option("首个账户 · 仅预览",""));
    if (options.account_id) select.add(new Option("模拟账户 #"+options.account_id, options.account_id));
    select.value=options.account_id || "";
    try {
      const {accounts}=await request("/api/paper/accounts");
      if (seq!==loading || !accounts) return;
      const was=select.value;
      select.replaceChildren(new Option("首个账户 · 仅预览",""));
      for (const a of accounts) select.add(new Option(a.name+" #"+a.id,a.id));
      select.value=was;
    } catch { /* Keep the saved account ID if the list is unavailable. */ }
  }

  function settings() {
    if (!saved) { alert("定时设置尚未加载，请重新打开设置。"); return null; }
    const o={account_id:Number(by("evo-account").value)||null};
    for (const [k,id] of Object.entries(optIds)) o[k]=by(id).checked;
    for (const [field,id,max] of [["ai_limit","evo-ai-limit",20],["ai_units","evo-ai-units",500000]]) {
      const raw=by(id).value;
      o[field]=Number(raw);
      if (raw==="" || !Number.isInteger(o[field]) || o[field]<0 || o[field]>max) {
        alert("请填写 0 至 "+max+" 的整数上限。"); by(id).focus(); return null;
      }
    }
    if (o.paper_execute && !o.account_id) { alert("请先选择模拟账户。"); return null; }
    const notice=optional(o);
    if (notice && !confirm("保存后，手动和定时全系统进化均会启用"+notice+"。确认保存？")) return null;
    return {full_evolution:by("evo-full").checked,evolution_options:o};
  }

  function optional(o) {
    return [o.ai_research && !o.lean && "付费因子筛选",o.ai_events && "付费资讯筛选",o.reflection && "付费反思",o.analysis && "付费研判",
      o.paper_execute && "模拟账户 #"+o.account_id+" 自动买卖"].filter(Boolean).join("、");
  }

  async function request(url, opts) {
    const resp=await fetch(url,opts);
    const data=await resp.json();
    if (!resp.ok) throw new Error(typeof data.detail==="string"?data.detail:"请求失败，请检查服务");
    return data;
  }

  const pct = n => Number.isFinite(n) ? n.toFixed(2)+"%" : "—";
  function diagnostics(r) {
    if (!r.p20 || !r.finished_at) return "";
    const weekly=r.steps.weekly_validation?.summary, live=r.steps.adaptive_forward?.summary;
    let html="";
    if (weekly?.candidate) {
      const c=weekly.candidate, g=c.gate, risk=weekly.risk?.holdout, sensitivity=weekly.sensitivity;
      const rows=[
        ["样本外 RankIC", c.ic, "≥ 0.015", c.ic>=.015],
        ["样本外 ICIR", c.icir, "≥ 0.18", c.icir>=.18],
        ["样本外年化超额", pct(c.excess), "> 0%", c.excess>0],
        ["留出 RankIC", c.holdout_ic, "> 0", c.holdout_ic>0],
        ["留出年化超额", pct(c.holdout_excess), "> −5%", c.holdout_excess>-5],
        ["重叠校正 p", c.p,"≤ 0.10",g?.perm_passed],
        ["DSR",pct(100*c.dsr),"≥ 50%",g?.dsr_passed]
      ];
      const cells=g ? rows.map(([label,value,target,pass]) =>
        '<div><span>'+label+'</span><strong class="'+(pass?"met":"miss")+'">'+esc(value)+'</strong><small>'+esc(target)+'</small></div>').join("") : "";
      const misses=(weekly.checks||[]).filter(x=>!x.ok).map(x=>esc(x.label));
      html+='<details class="evo-research"><summary>周验证 · 融合 '+esc(c.grade)+' 级 · 留出'+esc(weekly.hold)+
        ' · '+esc(weekly.day)+'</summary><div><p>滚动对照 · '+esc(weekly.selection)+'。预选要求前四轮至少赢三轮，累计领先基准。</p>'+
        '<p>'+(weekly.folds||[]).filter(f=>f.model!=="seed").map(f=>esc(f.label)+" "+esc(f.wins)+"/4").join("　")+'</p>'+
        '<div class="evo-metrics">'+cells+'</div><p>表内为 B 级要求。'+(c.reasons||[]).map(esc).join(" · ")+'</p>'+
        (risk ? '<h4>留出期仓位回放 · 累计收益 / 最大回撤</h4>'+[["full","原融合"],["half","固定半仓"],["guard","动态控仓"],["stress","控仓双倍成本"]].map(([k,n])=>
          '<p>'+n+'　'+pct(risk[k]?.net)+' / '+pct(risk[k]?.drawdown)+'</p>').join("")+
          '<p>起始日偏移实验中盈利 '+esc(sensitivity?.positive)+' / '+esc(sensitivity?.n)+' 组 · 控仓未达标项 '+(misses.join("、")||"无")+'</p>' : "")+
        '<p>以上为历史诊断，不计入前瞻样本。</p></div></details>';
    }
    if (live?.pools) {
      const cards=Object.entries(live.pools).map(([id,p])=>{
        const coverage=p.coverage||{};
        const table=[1,5,10].map(h=>{
          const item=p.experts[String(h)];
          return '<tr><th>'+h+' 日</th>'+["icir","prism_moe","lgbm"].map(k=>
            '<td>'+pct(item.weights[k])+'<br><small>'+esc(item.status[k])+'</small></td>').join("")+'</tr>';
        }).join("");
        return '<section><h4>'+(id==="etf_core"?"ETF":"股票")+' · '+esc(p.regime)+' · 信号 '+esc(p.signal)+'</h4>'+
          '<p>本组目标仓位　基准 '+pct(p.reference)+'　候选 '+pct(p.candidate)+'</p><p>'+esc(p.reason)+'</p>'+
          '<table><thead><tr><th>周期</th><th>ICIR</th><th>PRISM</th><th>LightGBM</th></tr></thead><tbody>'+table+'</tbody></table>'+
          (id==="ashare_core" ? '<p>信号日行业映射 '+esc(coverage.mapped)+'/30 · 同业组可用 '+esc(coverage.eligible)+' 只 · 有记录 '+esc(coverage.industry_days)+'/'+esc(p.bars)+' 日</p>' : "")+'</section>';
      }).join("");
      html+='<details class="evo-research"><summary>影子对照 · '+esc(live.selected)+' · 已结算 '+esc(live.samples)+' 期</summary><div>'+
        '<p>自 '+esc(live.start)+' 起 · 跟随组合 '+pct(live.managed)+' · 基准 '+pct(live.returns.reference)+' · 候选 '+pct(live.returns.candidate)+' · 候选最大回撤 '+pct(live.drawdown)+'</p>'+
        '<p>扩展池行业映射 '+esc(live.industry?.mapped)+'/'+esc(live.industry?.total)+' · 前瞻至少 12 期再评估切换，仅限影子组合。'+esc(live.latest?.reason||"")+'</p>'+cards+'</div></details>';
    }
    const profit=r.steps.profit_research?.summary;
    if (profit?.lanes) html+='<details class="evo-research"><summary>分池研究 · '+esc(profit.action)+'</summary>'+
      profitPanel({paired:profit,precision:r.steps.precision_research?.summary,replay:r.steps.replay_research?.summary,minute:r.steps.minute_research?.summary,short:r.steps.short_research?.summary,experts:r.steps.expert_research?.summary,daily:r.steps.daily_evolution?.summary})+'</details>';
    const d=r.steps.daily_diagnostics?.summary;
    if (d?.versions) {
      const versions=d.versions.map(v=>'<p>'+esc(v.id)+' · '+(v.paused ? esc(v.paused) :
        esc(v.selected)+' · '+esc(v.samples)+' 期 · 跟随收益 '+pct(v.managed)+
        ' · 回撤 60 日 '+pct(v.dd60)+' / 120 日 '+pct(v.dd120)+' / 全期 '+pct(v.lifetime))+'</p>').join("");
      const rows=d.scores.map(s=>'<tr><td>'+esc(s.model)+' · '+esc(s.horizon)+' 日</td><td>'+esc(s.n)+
        '</td><td>'+pct(s.accuracy)+'</td><td>'+esc(s.brier)+'</td><td>'+pct(s.gap)+'</td></tr>').join("");
      html+='<details class="evo-research"><summary>每日诊断 · '+esc(d.versions.length)+' 个前瞻版本 · 模拟成交 '+esc(d.count)+' 笔</summary><div>'+
        versions+(d.pending?'<p>待评估新版本 '+esc(d.pending)+'</p>':'')+
        '<h4>近 90 日预测 · 仅按期结算样本</h4><table><thead><tr><th>模型</th><th>样本</th><th>方向命中</th><th>Brier</th><th>校准误差</th></tr></thead><tbody>'+
        rows+'</tbody></table><p>Brier 越低越好。校准误差按预测上涨概率分五组计算，样本少时仅供观察。</p>'+
        '<h4>成交与离场复盘</h4><p>当日费税 ¥'+esc(d.costs)+' · 滑点成本 ¥'+esc(d.slip)+'</p>'+
        '<p>最近 '+esc(d.exits.sample)+' 笔模拟卖出中可核对 '+esc(d.exits.checked)+' 笔，其中 '+esc(d.exits.higher)+
        ' 笔在五个交易日后收盘价更高。按缓存收盘价比较，未模拟再次成交。</p>'+
        d.exits.examples.map(x=>'<p>'+esc(x.symbol)+' · '+esc(x.day)+' → '+esc(x.end)+'　'+pct(x.change)+'</p>').join("")+
        '</div></details>';
    }
    return html;
  }

  function daily(r) {
    if (!r.p19 || !r.finished_at) return "";
    const money = n => "¥" + Number(n).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});
    const lines = (r.accounts || []).map(a => {
      const change = a.change==null ? "首条净值记录" :
        "较 "+a.previous+" "+(a.change>0?"+":"")+money(a.change);
      return "<div>模拟账户 #"+esc(a.account_id)+" · 权益 "+money(a.total_equity)+" · "+esc(change)+
        " · 最大回撤 "+esc(a.max_drawdown_pct)+"%</div>";
    });
    const ai=r.ai_usage || {};
    return '<section class="evo-daily"><b>盘后摘要</b>预测目标 '+(r.targets || []).length+
      ' 只 · AI 请求 '+esc(ai.calls ?? 0)+' 次 · 预扣用量 '+esc(ai.units ?? 0)+lines.join("")+'</section>';
  }

  function render(data) {
    const r=data.report || {}, plan=r.selected || data.plan || [], steps=r.steps || {};
    const today=date.value===(data.target||data.today), active=today && data.active;
    const catchup=r.weekend || (today && data.weekend);
    const count=plan.filter(k=>steps[k]?.ok).length;
    const complete=!!r.finished_at && !r.fail_count;
    const waiting=plan.filter(k=>steps[k]?.blocked_by).length;
    const failed=plan.filter(k=>steps[k] && !steps[k].ok && !steps[k].blocked_by).length;
    const title=active||busy ? (r.current?"正在执行 · "+label(r.current):"执行中") :
      r.running ? "已暂停 · 可接续" : complete ? "进化完成" : failed ? "需检查 "+failed+" 项" :
      today?"今日尚未执行":"当日没有全系统进化记录";
    by("evo-state").textContent=r.weekend ? ("周末补跑 · "+(complete?"可补项目已完成":title)) : title;
    by("evo-number").textContent= count+" / "+plan.length+" 成功";
    by("evo-bar").max=plan.length || 1;
    by("evo-bar").value=count;
    const info=[r.finished_at && r.finished_at.slice(11,19)+(complete?" 完成":" 本轮结束"),
      r.elapsed_ms!=null && (r.elapsed_ms/1000).toFixed(1)+" 秒",r.reused_count && "沿用 "+r.reused_count+" 项",
      waiting && "等待 "+waiting+" 项",r.retry_at && today && "下次补跑 "+r.retry_at.slice(11,16)].filter(Boolean);
    by("evo-note").textContent=message || info.join(" · ") || (r.weekend ? "仅复核已锁定预测与历史收盘数据" : today?
      (data.scheduled?"定时 "+data.time+" · ":"")+"交易日 15:10 后可执行，请保持工作台打开":"请选择其他日期");
    const box=by("evo-list");
    const items=(!today && !r.selected ? [] : plan).map((key,i)=>{
      const s=steps[key], running=active && r.current===key;
      const status=running?"执行中":s?.reused && s.ok?"沿用":s?.ok?"完成":s?.blocked_by?"等待":s?.exhausted?"需核对":s?"失败":"待执行";
      const detail=key==="weekly_validation" && s?.ok && !r.p20 && s.summary?.winner==="无胜出策略" ?
        "滚动预选无候选，未进入留出 · 融合评级 "+s.summary.grade : s?.blocked_by?"等待"+s.blocked_by.map(label).join("、"):s?.error||s?.summary?.action||"";
      const q = key === "market_quality" || key === "settle_review" ? s?.summary : null;
      const issues = (q?.issues || []).map(row => {
        const sources = Object.entries(row.attempts || {}).map(([src,why]) => src + " · " + why);
        return '<div class="evo-issue"><b>' + esc((row.name||"")+" "+row.symbol) + '</b> ' +
          esc(row.reason || (row.errors || []).join("、")) + "<br>" +
          esc(sources.join(" ｜ ") || (row.enabled || []).join("、")) + "</div>";
      }).join("");
      const fixes = (q?.recovered || []).slice(0,3).map(row =>
        "<p>" + esc(row.name+" "+row.symbol+" · 已通过"+row.via+"补齐") + "</p>").join("");
      const time=s?.elapsed_ms!=null&&!s.blocked_by?(s.elapsed_ms/1000).toFixed(1)+" 秒":"";
      return `<div class="evo-step" data-kind="${running?"active":s?.ok?"ok":s&&!s.blocked_by?"error":"idle"}">
        <small>${String(i+1).padStart(2,"0")}</small>
        <div><b>${esc(label(key))}</b>${detail?`<p>${esc(detail)}</p>`:""}${issues}${fixes}</div>
        <small>${time}</small><strong>${status}</strong></div>`;
    });
    const problems=items.filter((_,i)=>steps[plan[i]] && !steps[plan[i]].ok && !steps[plan[i]].blocked_by);
    const summary=r.weekend ? "按 "+esc(r.day)+" 收盘核验，不回填预测、成交或前瞻样本。" : complete ? "已完成当日流程，可在下方查看每一步结果。" :
      active || busy ? "可以关闭报告并继续使用工作台，后台会按顺序执行。" : "";
    const html=problems.join("")+(summary?`<p class="focus-hint">${summary}</p>`:"")+
      (items.length?`<details class="evo-research"><summary>全部步骤 · ${items.length} 项</summary>${items.join("")}</details>`:"")+
      (r.excluded?.length ? '<details class="evo-research"><summary>未回填 · '+r.excluded.length+' 项</summary><p>'+r.excluded.map(k=>esc(label(k))).join("、")+'</p></details>' : "")+
      (data.original?.selected ? '<details class="evo-research"><summary>原交易日记录</summary>'+data.original.selected.map(k=>'<p>'+esc(label(k))+' · '+esc(data.original.steps?.[k]?.summary?.action || data.original.steps?.[k]?.error || "未完成")+'</p>').join("")+daily(data.original)+diagnostics(data.original)+'</details>' : "")+
      (r.finished_at && !r.weekend?`<details class="evo-research"><summary>研究结果与验证明细</summary>${daily(r)}${diagnostics(r)}</details>`:"");
    if (box.dataset.lastReport!==html) {
      const expanded=Array.from(box.children,x=>x.tagName==="DETAILS" && x.open);
      const scroll=box.scrollTop;
      box.innerHTML=html;
      box.dataset.lastReport=html;
      Array.from(box.children).forEach((x,i)=>{if(expanded[i] && x.tagName==="DETAILS") x.open=true;});
      box.scrollTop=scroll;
    }
    by("evo-mode").textContent=((data.options||{}).lean ? "精简模式 · " : "") + (catchup ? "仅本地研究 · 不交易" : optional(data.options||{}) || "本地研究 · 盘后调仓仅预览");
    run.disabled=busy || active || !today || (catchup && complete);
    run.textContent=active||busy?"执行中":catchup?(complete?"无需重复补跑":"补跑 "+data.target):complete?"检查缺口":r.selected?"接续未完成项":"执行今日进化";
    date.disabled=busy;
  }

  async function update() {
    const seq=++version;
    clearTimeout(timer);
    try {
      const data=await request("/api/system/evolution-report"+(date.value?"?day="+date.value:""));
      if (!dialog.open || seq!==version) return;
      date.max=data.today;
      if (!date.value) date.value=data.target||data.today;
      render(data);
      if (busy || data.active || (data.report?.retry_at && date.value===data.today)) {
        timer=setTimeout(update,busy||data.active?1250:15000);
      }
      return data;
    } catch(err) {
      if(seq!==version)return;
      by("evo-state").textContent="读取失败";
      by("evo-note").textContent=err.message;
      run.disabled=true;
      if(busy && dialog.open) timer=setTimeout(update,3000);
    }
  }

  async function start(background=false) {
    if (busy) return;
    busy=true;
    run.disabled=true;
    message="";
    date.value="";
    const main=by("alpha-run"), feedback=by("alpha-feedback");
    main.disabled=true;
    main.textContent="正在核对…";
    feedback.textContent="";
    if (!background && !dialog.open) dialog.showModal();
    try {
      const data=background ? await request("/api/system/evolution-report") : await update();
      if (!data || (!background && !dialog.open)) return;
      if (data.active) {
        feedback.textContent="后台已在执行，可打开报告查看进度。";
        return;
      }
      if (data.weekend && data.report?.finished_at && data.report.fail_count===0) {
        feedback.textContent=data.target+" 已完成，无需重复补跑。";
        return;
      }
      const notice=!data.weekend && optional(data.options);
      if (notice && !confirm("本次使用已保存的"+notice+"。确认继续？")) return;
      main.textContent="执行中…";
      feedback.textContent=data.weekend?"正在补跑 "+data.target+"，请保持工作台打开。":"正在后台执行，请保持工作台打开。";
      const response=await request("/api/system/scheduler/run-now",{
        method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({full:true,weekend_day:data.weekend?data.target:undefined})});
      if (response.result?.paused) message="工作台连接中断，重新打开后可接续。";
      const result=response.result;
      feedback.textContent=message || (result?.fail_count ? `有 ${result.fail_count} 项需核对，请查看报告。` :
        result?.weekend && result.finished_at ? result.day+" 可补项目已完成，未回填交易或预测。" : result?.finished_at ? "本轮已完成，结果已保存。" : "请查看报告确认执行进度。");
      renderSchedulerSummary(response.scheduler);
      loadResearchStatus();
      refreshDashboardAll();
    } catch(err) {
      message=err.message;
      feedback.textContent=message;
    } finally {
      busy=false;
      main.disabled=false;
      main.textContent="一键进化";
      date.disabled=false;
      if (dialog.open) await update();
    }
  }

  function show() {
    message="";
    date.value="";
    dialog.showModal();
    update();
  }
  by("evo-full").onchange=toggle;
  by("alpha-run").onclick=()=>start(true);
  by("alpha-report").onclick=show;
  by("evo-start").onclick=()=>busy?show():start();
  by("evo-history").onclick=show;
  by("evo-close").onclick=()=>dialog.close();
  by("evo-settings").onclick=()=>{
    dialog.close();
    by("btn-open-settings").click();
    by("settings-auto").open=true;
    by("evo-options").scrollIntoView({block:"center"});
  };
  date.onchange=()=>{message=""; update();};
  run.onclick=()=>start();
  dialog.addEventListener("close",()=>{version++;clearTimeout(timer);});
  const ops=by("ops-dialog");
  let checking=false, retryOps;
  const stamp=t=>t ? esc(t.slice(0,16).replace("T"," ")) : "待检查";
  const md=n=>Math.floor(n/100)+" 月 "+n%100+" 日";
  function showStatus(data) {
    const c=data.calendar;
    const cards=data.checks.map(x=>'<article class="'+(x.ok?"healthy":"attention")+'"><b>'+
      esc(x.name)+'</b><p>'+esc(x.detail)+'</p></article>').join("");
    const years=c.years.map(y=>'<section class="ops-year"><h3>'+esc(y.year)+' 年　'+
      (y.sessions?esc(y.sessions)+' 个交易日 · 双源核实':'内置日历')+'</h3>'+
      y.spans.map(([a,b,n])=>'<div><span>'+esc(n)+'</span><strong>'+md(a)+(a===b?'':' 至 '+md(b))+'</strong></div>').join("")+'</section>').join("");
    by("ops-content").innerHTML='<div class="ops-cards">'+cards+'</div><div class="evo-daily"><b>'+
      (c.ready?"当年日历可用":"当年日历未核实，自动交易暂停")+'</b>'+
      (c.future_ready?"次年已核实":"次年待核实 · 暂停跨年预测")+
      '<div>上次双源核验 '+stamp(c.verified)+'　下次检查 '+stamp(c.retry)+'</div>'+
      '<a href="https://www.sse.com.cn/disclosure/dealinstruc/closed/list/" target="_blank" rel="noopener">上交所休市公告 ↗</a>　'+
      '<a href="https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month='+encodeURIComponent(c.today.slice(0,7))+
      '" target="_blank" rel="noopener">深交所当月日历 ↗</a></div>'+years;
    by("ops-note").textContent=c.busy?"正在逐日核验…":"上次检查 "+stamp(c.checked);
    if (c.busy && ops.open) retryOps=setTimeout(()=>inspect(false),3500);
  }
  async function inspect(sync) {
    if (checking) return;
    checking=by("ops-check").disabled=by("ops-sync").disabled=true;
    clearTimeout(retryOps);
    by("ops-note").textContent=sync?"正在核对沪深两所日历…":"正在自检…";
    try {
      if (sync) await request("/api/system/calendar/refresh",{method:"POST"});
      showStatus(await request("/api/system/operations"));
    } catch (err) {
      by("ops-note").textContent=err.message;
    } finally {
      checking=by("ops-check").disabled=by("ops-sync").disabled=false;
    }
  }
  by("ops-open").onclick=()=>{ops.showModal();inspect(false);};
  by("ops-close").onclick=()=>ops.close();
  ops.addEventListener("close",()=>clearTimeout(retryOps));
  by("ops-check").onclick=()=>inspect(false);
  by("ops-sync").onclick=()=>inspect(true);
  window.evolutionView={start, configure, settings, usesFull:()=>!!saved?.full_evolution};
})();
