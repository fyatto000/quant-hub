// Run with node --test tests/refresh.test.cjs. No browser, network or live database.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function loadPage() {
  const elements = new Map();
  const context = vm.createContext({
    window: { addEventListener() {} },
    matchMedia: () => ({matches:false,addEventListener(){}}),
    document: {
      addEventListener() {},
      body: {classList: {add(){}, remove(){}, toggle(){}}},
      querySelectorAll: () => [],
      getElementById(id) {
      if (!elements.has(id)) elements.set(id, {
        addEventListener() {},
        classList: { contains: () => false },
        children: [],
        style: { setProperty() {} }, dataset: {},
        querySelector: () => null, querySelectorAll: () => [],
      });
      return elements.get(id);
    }},
    requestAnimationFrame() {},
    localStorage: { getItem: () => null },
  });
  const run = code => vm.runInContext(code, context);
  const load = name => run(readFileSync(path.join(__dirname, "../frontend", name), "utf8"));
  load("app.js");
  return { context, run, load, state: context.window.quantHub.state };
}

test("the live poll preserves a stationary workbench and renders changed bars", () => {
  const {run, state, context} = loadPage();
  let renders = 0;
  context.renderChart = ({preserveZoom}) => { assert.ok(preserveZoom); renders++; };
  context.updateCloseKpi = () => {};
  state.canonicalKey = "XSHG:600519";
  state.displayIndex = null;
  state.histBars = [{date:"2026-12-14", close:10}];
  const update = close => run(`applyLoadedSymbolData({
    canonical_key:state.canonicalKey, bars:[{date:"2026-12-14",close:${close}}]
  }, {silentLive:true})`);
  update(10);
  update(10);
  assert.equal(renders,0);
  update(11);
  assert.equal(renders,1);
  assert.equal(state.histBars[0].close,11);
});

test("dashboard reuses a chart and updates only when its inputs change", () => {
  const {run,context} = loadPage();
  let mounts=0;
  context.window.echarts = {init() {
    mounts++;
    return {getWidth:()=>320, getHeight:()=>180};
  }};
  const plot = value => run(`dashboardChart("focus",{clientWidth:320,clientHeight:180}, [${value}])`);
  const chart = plot(10);
  assert.ok(chart);
  assert.equal(plot(10),null);
  assert.equal(plot(11),chart);
  assert.equal(mounts,1);
});

test("independent hub replies do not remount the current nebula chart", () => {
  const {run,context,state,load} = loadPage();
  let mounts=0;
  context.Atlas = {stars(){},paintCore(){},icon:()=>"", closeChart(){}, resizeChart(){}, mountChart(){mounts++;}};
  state.canonicalKey = "XSHG:600519";
  state.histBars = [{date:"2026-12-14",close:10}];
  run('document.getElementById("tab-nebula").classList.contains = () => true');
  load("nebula_ui.js");
  context.document.getElementById("nebula-hub-col").children = Array.from({length:9}, () => ({
    classList: {toggle(){}}, setAttribute(){}, querySelector: () => ({}),
  }));
  context.window.innerWidth=1536;
  const vp=context.document.getElementById("nebula-viewport");
  vp.clientWidth=1200;
  vp.clientHeight=800;
  context.window.nebulaUI.init();
  assert.equal(context.document.getElementById("nebula-zoom-label").textContent, "85%");
  assert.equal(context.document.getElementById("nebula-stage").style.transform,"translate3d(90px, 60px, 0) scale(0.85)");
  for(let i=0; i<8; i++){
    state.sentimentData = {latest:{sentiment_score:i}};
    context.window.nebulaUI.refresh();
  }
  assert.equal(mounts,1);
  state.histBars = [{date:"2026-12-14",close:11}];
  context.window.nebulaUI.refresh();
  assert.equal(mounts,2);
});

test("paper plan explains validation failures even when a price exit remains", () => {
  const {run} = loadPage();
  const html = run(`renderPaperAutoPlan({
    dry_run:true, audit_id:17, pool_id:"ashare_core",
    execution_gate: {allow_buy:false, grade:"C", reasons:["组合验证未通过（C）"],
      validation_reasons:["样本外 <0.01"], expected_trade_date:"2026-12-15"},
    sell_plan:[{symbol:"XSHG:600519",name:"测试",qty:100,ref_price:10,est_amount:1000,reason:"止损"}]
  }); $("paper-auto-plan").innerHTML`);
  assert.match(html,/暂停开仓和加仓/);
  assert.match(html,/预览 #17/);
  assert.match(html,/组合验证未通过/);
  assert.match(html,/样本外 &lt;0.01/);
  assert.match(html,/卖出 测试/);
  assert.doesNotMatch(html,/预算不足|自动实盘/);
});

test("paper audit shows interrupted runs distinctly from zero fills and previews", () => {
  const {run} = loadPage();
  const html = run(`renderPaperAudit([null, 0, 1].map((executed,i) => ({
    id:i, dry_run:i===2, created_at:"2026-12-15T16:00:00+08:00", allow_buy:false,
    reasons:["<bad>"], executed, blocked:0, model_type:"icir", pool_id:"ashare_core", grade:"D"
  }))); $("paper-audit-rows").innerHTML`);
  assert.match(html,/执行结果待核实/);
  assert.match(html,/成交 0 笔/);
  assert.match(html,/预览/);
  assert.match(html,/&lt;bad&gt;/);
});

test("forecast exits remain visible when new buys are gated and preserve alert-only meaning", () => {
  const {run} = loadPage();
  const html = run(`renderPaperAutoPlan({pool_id:"ashare_core",dry_run:true,
    execution_gate:{allow_buy:false,grade:"D",reasons:["组合验证未通过"]},
    forecast_exits:[{name:"测试<持仓>",note:"净盈利 134.88",mode:"alert",triggered:true}]
  }); $("paper-auto-plan").innerHTML`);
  assert.match(html,/预测止盈 · 1 只满足条件/);
  assert.match(html,/测试&lt;持仓&gt; · 仅提示 · 净盈利 134.88/);
  assert.match(html,/暂停开仓和加仓/);
  assert.doesNotMatch(html,/auto-plan-item sell/);
});

test("the paper page sends the adaptive exit selection and preview flag", async () => {
  const {run,context,state} = loadPage();
  state.paperAccountId = 4;
  context.fetch = async (url, options) => {
    assert.equal(url,"/api/paper/accounts/4/auto-trade");
    const body = JSON.parse(options.body);
    assert.equal(body.forecast_exit_mode,"adaptive");
    assert.equal(body.dry_run,true);
    return {ok:true, json:async()=>({audit_id:42,dry_run:true,execution_gate:{allow_buy:true,reasons:[]}})};
  };
  await run("runPaperAutoTrade(true)");
  assert.match(run('$("paper-auto-plan").innerHTML'),/预览 #42/);
});

test("evolution history escapes descriptions, distinguishes seed protection and limits reverts", () => {
  const { run } = loadPage();
  run(`renderEvolutionHub({
    factor_rolling_audit: {items:[{name:"seed", title:"test", is_seed:true, samples:40}]},
    versions: [{id:7,prior:"candidate",current:"active",created_at:"2026-12-15",label:"<tag>",reason:"<script>",can_revert:1},
               {id:8,prior:"1",current:"2",created_at:"2026-12-15",label:"weights",reason:"",reverted_at:"today"}]
  })`);
  const html = run('$("ev-versions").innerHTML');
  assert.match(html, /data-revert="7"/);
  assert.doesNotMatch(html, /<tag>|<script>|data-revert="8"/);
  assert.match(html, /已回退/);
  assert.match(run('$("ev-fac-health-list").innerHTML'), /40\/40 · 种子免休眠/);
});

test("scheduler displays a failed research step", () => {
  const { run } = loadPage();
  run('renderSchedulerSummary({last_run_at:"today", last_result:{steps:{daily_evolution:{ok:false,error:"行情未齐"}}}})');
  assert.match(run('$("sched-last-summary").textContent'), /行情未齐/);
});

test("comparison separates holdout and forward results and escapes basket symbols", () => {
  const { run } = loadPage();
  run(`renderLab({
    rows:[{model:"prism_moe", label:"PRISM", gaps:[3,1,2,2,-1], wins:4, holdout_return:-1, status:"留出淘汰"}],
    folds:Array(5).fill({start:"2026-12-01",end:"2026-12-15"}), qualified:false, same_factors:true,
    history:{signal:"2026-12-15", settled:0, last_baskets:{seed:[{symbol:"<bad>"}]}},
    coverage:{eligible:37,groups:8,industry_days:1}, size:60, training_days:359
  })`);
  const history = run('$("lab-history").innerHTML');
  assert.match(history, /尚无已到期/);
  assert.doesNotMatch(history, /<bad>/);
  const results = run('$("lab-results").innerHTML');
  assert.match(results, /留出淘汰/);
  assert.match(results, /暂不能衡量/);
  assert.match(results, /37\/60/);
});

test("comparison preview does not record a new cohort", async () => {
  const { context, run } = loadPage();
  let posted;
  context.fetch = async (url, opts) => {
    posted = JSON.parse(opts.body);
    return {ok:false, json: async () => ({detail:"缺少行情"})};
  };
  await run('$("lab-pool").value="ashare_peer"; $("lab-horizon").value="5"; updateLab("review")');
  assert.deepEqual(posted, {pool:"ashare_peer",horizon:5,track:false});
  assert.equal(run('$("lab-track").disabled'), false);
  assert.match(run('$("lab-status").textContent'), /缺少行情/);
});

test("portfolio limits show escaped exposures and a distinct drawdown halt", () => {
  const {run} = loadPage();
  const html = run(`portfolioRiskHtml({valid:true, label:"弱势防御", paused:true, effective_mode:"balanced",
    drawdown_pct:12, pause_pct:10, target_pct:20, before_pct:38, projected_pct:22,
    industry_limit_pct:18, before_groups:{"<行业>":38}, projected_groups:{"<行业>":22},
    skipped:["<无效>"], notes:["T+1 冻结"]})`);
  assert.match(html,/回撤暂停买入/);
  assert.match(html,/38.0% → 22.0%/);
  assert.match(html,/risk-sector excess/);
  assert.match(html,/&lt;行业&gt;/);
  assert.match(html,/T\+1 冻结/);
  assert.doesNotMatch(html,/<无效>|<行业>/);
});

test("portfolio trimming is opt-in and independent from forecast exits", async () => {
  const {run,context} = loadPage();
  const calls = [];
  context.fetch = async (url, opts) => {
    calls.push(JSON.parse(opts.body));
    return {ok:true,json:async()=>({dry_run:true,execution_gate:{allow_buy:true,reasons:[]}})};
  };
  await run('$("p-auto-mode").value="adaptive";runPaperAutoTrade(true)');
  await run('$("p-trim-excess").checked=true;$("p-forecast-exit").value="off";runPaperAutoTrade(true)');
  assert.equal(calls[0].trim_excess,false);
  assert.equal(calls[1].trim_excess,true);
  assert.equal(calls[1].rebalance_mode,"adaptive");
  assert.equal(calls[1].forecast_exit_mode,"off");
});

test("paired diagnostics show warnings, separate effects and escape control names", () => {
  const {run} = loadPage();
  run(`renderLabHistory({settled:0,last_control:[{symbol:"<bad>"}],
    health:{icir:{status:"alert",n:6,mean_pp:-1.8,worst_pp:-3,wins:1}},
    evaluation:{factors:{n:0},weighting:{n:1,mean_pp:.2,worst_pp:.2,wins:1}}})`);
  const html = run('$("lab-history").innerHTML');
  assert.match(html,/持续落后/);
  assert.match(html,/动态调权/);
  assert.match(html,/样本不足/);
  assert.match(html,/均差 \+0.20/);
  assert.doesNotMatch(html,/<bad>/);
});

test("ledger reconciles costs, flags unmatched entries and escapes symbols", () => {
  const {run} = loadPage();
  const html = run(`performanceHtml({reconciled:false,difference:8,unmatched:["<x>"],
    total:{price_pnl:90,commission:5,tax:1,slippage:4,net:80},
    sources:[{key:"unlinked",realized:80,unrealized:0,cost:10,net:80,contribution_pp:.1}],
    symbols:[{key:"<x>",realized:80,unrealized:0,cost:10,net:80,contribution_pp:.1}]})`);
  assert.match(html,/待核对/);
  assert.match(html,/未关联/);
  assert.match(html,/0.1000/);
  assert.doesNotMatch(html,/<x>|NaN/);
  const costs = run(`portfolioRiskHtml({max_roundtrip_bps:35,cost_rejections:[{}],
    estimated_roundtrip:2,estimated_sell_cost:3})`);
  assert.match(costs,/35 bp · 跳过 1 笔/);
});

test("forward quality distinguishes neutral calls, coverage and locked pairs", () => {
  const {run} = loadPage();
  const html = run(`qualityHtml([{engine:"<engine>",horizon:1, excluded:0,interval_n:0,interval_pct:null,
    raw:{samples:20,days:1,calls:18,hits:7,direction_pct:38.89,coverage_pct:90,mae:1.5,mae_n:20,brier:.36,brier_n:20},
    adjusted:{samples:0}}])`);
  assert.match(html,/7\/18/);
  assert.match(html,/预测日不足/);
  assert.match(html,/90.0%/);
  assert.doesNotMatch(html,/<engine>|NaN|配对校准/);
});

test("P6 shows all failures and the scope of a forward suspension", () => {
  const {run} = loadPage();
  const html = run(`validationHtml({backtest:{validation_windows:{train:{ic_days:100},oos:{ic_days:40},
    holdout:{ic_days:30},gap:6,permutation_days:40},validation_gate:{reasons:["样本外","留出失败","<x>"]}},
    active_factors:[{name:"<factor>",weight_pct:0,evidence:{means:[-.04,-.06],wins:[7,4],status:"weak"}}]})`);
  assert.match(html,/留出失败/);
  assert.match(html,/持续偏弱/);
  assert.match(html,/剔除 6/);
  assert.doesNotMatch(html,/<factor>|<x>/);
  const monitor = run(`labDiagnostics({protocol:"paired-v3",horizon:5,
    health:{icir:{paused:true,status:"normal",n:6,mean_pp:-.5,wins:2,worst_pp:-2}},
    evaluation:{factors:{n:0},weighting:{n:0}}})`);
  assert.match(monitor,/同版暂停买入/);
});

test("long-window experiment stays independent from frozen strategies and flags incomplete samples", async () => {
  const {context,run} = loadPage();
  let request;
  context.fetch = async (url,opts) => {
    request = [url,JSON.parse(opts.body)];
    return {ok:true,json:async()=>({
      pool:"ashare_peer",horizon:10,size:60,dates:800,asof:"2026-12-15",from:"2023-08-25",state:"震荡",
      counts:{oos:17,holdout:14},delta:{oos:0,holdout:3.123},similar:44,weight_pct:{icir:34,lgbm:33,prism_moe:33},
      rows:[{id:"ensemble",label:"状态融合",oos:51.9,holdout:-10.755,grade:"B",positive:5,drawdown:-12,
          passed:true,reasons:["<bad>"]}],trials:13,coverage:{industry_days:0},window:252,refit_step:20,
      sources:{tencent:59,sina:1},factor_count:2,unique_count:2,by_state:[],
      refits:[{date:"today", first_train:"start",last_train:"end",train_rows:250,
        kept:["<x>"],dropped:[{name:"other",reason:"<why>"}]}],gaps:[{day:"day",reason:"<gap>"}]
    })};
  };
  await run('$("lab-history").innerHTML="已冻结"; $("lab-pool").value="ashare_peer"; $("lab-horizon").value="10"; updateLab("ensemble")');
  assert.deepEqual(request,["/api/quant/ensemble",{pool:"ashare_peer",horizon:10}]);
  assert.equal(run('$("lab-history").innerHTML'),"已冻结");
  assert.equal(run('$("lab-track").disabled'),false);
  const html=run('$("lab-results").innerHTML');
  assert.match(html,/共同排除 1 期/);
  assert.match(html,/状态融合/);
  assert.match(html,/3.12 个百分点/);
  assert.doesNotMatch(html,/<bad>|<x>|<why>|<gap>|NaN/);
});

test("P8 shows matched baselines, a non-passing split and escaped period details", () => {
  const {run} = loadPage();
  const html = run(`(()=>{
    const row = {net:16.05,drawdown:-9.06,flat:8,triggers:0,exposure:33.52,
      deferred:0,stale:0,windows:[23.02,-4.13,-1.6]};
    const section = {n:26,return_delta:19.64,dd_delta:15.36,
      stats:{guard:row,market:row,stress:row,half:row,full:row},
      ledger:[{signal:"2026-08-01",end:"2026-08-10",curve:{guard:16.05,full:-3.59,half:-1.27},
        reason:"<bad>",net:16,exposure:33,target:35,filled:35}]};
    return exposureHtml({holdout:section,oos:section,passed:false,
      sensitivity:{n:6,positive:3,better:4,median:.8,rows:[{offset:0,n:26,gaps:0,net:16.05,full:-3.59,drawdown:-9.06}]},
      checks:[{label:"分段收益不足",ok:false}],latest:{market_cap:35,reason:"<x>"}});
  })()`);
  assert.match(html,/固定半仓/);
  assert.match(html,/错开调仓日 · 3 \/ 6 组盈利/);
  assert.match(html,/双倍成本/);
  assert.match(html,/分段收益不足/);
  assert.match(html,/未通过全部研究条件/);
  assert.match(html,/66.48%/);
  assert.match(html,/polyline/);
  assert.doesNotMatch(html,/<bad>|<x>|NaN|undefined/);
  assert.equal(run('exposureHtml(undefined)'),"");
});

test("P9 only records on request and preserves the displayed ledger after a refused update", async () => {
  const {run,context} = loadPage();
  const calls = [];
  const data = {status:"collecting",asof:"2026-12-02",days:1,catchup:0,version:"shadow-v1",
    equity:{guard:1000},cash:800,returns:{guard:0,full:-1,half:-.5,stress:-2},drawdown:-1,
    sleeves:[{id:"core",pool:"ashare_core",horizon:5,status:"持仓中",weight:25,target:50,equity:250,
      settled:0,invested:0,positive:0,cash:50,pnl:0,reason:"<bad>",positions:{A:200},
      snapshot:{day:"2026-12-01",picks:[{symbol:"A"},{symbol:"<unsafe>"}],input_hash:"abc"}}],
    checks:[{ok:false,label:"<unsafe>"}],holdings:[{symbol:"A",groups:2,value:200,weight:20}],
    curve:[{signal:"day",end:"day2",curve:{guard:0,full:-1,half:-.5}}],windows:[],
    recent:[{day:"day2",equity:{guard:1000},records:{core:{blocked:["<bad>"],stops:[],exits:{},deferred:[]}}}]};
  context.fetch=async (url,opts)=>{
    calls.push([url,opts.method]);
    return opts.method==="GET" ? {ok:true,json:async()=>data} : {ok:false,json:async()=>({detail:"15:10 后"})};
  };
  await run("updateShadow()");
  const html=run('$("shadow-results").innerHTML');
  assert.match(html,/前瞻累计净收益/);
  assert.match(html,/跨组持有 1 只/);
  assert.match(html,/样本不足/);
  assert.doesNotMatch(html,/<unsafe>|<bad>|undefined|NaN|留出期/);
  await run("updateShadow(true)");
  assert.deepEqual(calls,[["/api/quant/shadow","GET"],["/api/quant/shadow","POST"]]);
  assert.equal(run('$("shadow-results").innerHTML'),html);
  assert.match(run('$("shadow-status").textContent'),/15:10/);
  assert.equal(run('$("shadow-run").disabled'),false);
});

test("P10 shows budget gaps, rollback, ranking changes and escaped audit messages", () => {
  const {run,context} = loadPage();
  context.policy = {start:"2026-12-01",rollback:{day:"day",reason:"<bad>"},dynamic:900,
    reference:1000,excess:-10,cash:100,reserve:40,rows:[{key:"ashare_peer-5",stage:"paused",
    samples:12,metrics:{prior:.11,ic:-.02,net:-.02,half:-.01},latest:{ic:null,n:15},
    value:200,weight:22.22,target:225,reason:"<bad>"}],log:[{day:"day",key:null,detail:"<unsafe>"}]};
  const html = run("allocationHtml(policy)");
  assert.match(html,/已触发回滚/);
  assert.match(html,/0.110 → -0.020/);
  assert.match(html,/等待已锁定资金/);
  assert.match(html,/IC 无效/);
  assert.doesNotMatch(html,/<bad>|<unsafe>|NaN|undefined/);
  assert.equal(run("allocationHtml(null)"), "");
});

test("P11 distinguishes current and projected losses and handles missing industry or return samples", () => {
  const {run, context} = loadPage();
  context.overlay = {start:"2026-12-15",guarded:1000,base:1000,excess:0,reserve:500,active:.5,
    planned:.5,limit:.06,market:{day:"today",regime:"<bad>",size:60,mapped:0,rotation:[]},
    current:[{ratio:.095}],projected:[{scenario:"单股",ratio:.095,name:"<bad>",loss:95}],
    last:{day:"today",scale:0},rows:[{key:"ashare_peer-10",guarded:0,base:500,reason:"<bad>"}],
    pairs:[{a:"ashare_core-5",b:"ashare_peer-10",overlap:.8,samples:3,corr:null,flag:true}]};
  const html = run("riskOverlayHtml(overlay)");
  assert.match(html,/9.50% → 9.50%/);
  assert.match(html,/已有持仓压力超限/);
  assert.match(html,/不执行轮动减配/);
  assert.match(html,/样本或波动不足/);
  assert.match(html,/1 对触发/);
  assert.doesNotMatch(html,/<bad>|undefined|NaN/);
  context.overlay.market.rotation=[{name:"<industry>",count:4,delta:.02,excess:.01,direction:"升温"}];
  const sector = run("riskOverlayHtml(overlay)");
  assert.match(sector,/1 个升温/);
  assert.doesNotMatch(sector,/<industry>|NaN/);
  assert.match(run("riskOverlayHtml(null)"),/下次收盘/);
});

test("P12 renders order costs, T+1 and deferred positions without injecting stock names", () => {
  const {run,context} = loadPage();
  context.fills = {start:"2026-12-15",cash:900,equity:1000,reference:1100,excess:-.01,pending:1,
    utilization:null,rules:{window:20,participation:.001,slip_bps:5,minimum:5},
    totals:{commission:5,tax:1,slip:2,impact:3,orders:2,fills:1,partial:0,delayed:1,skipped:0},
    positions:[{symbol:"<bad>",key:"ashare_core-5",entry:"day",left:0,qty:100,value:100}],
    recent:[{day:"day",key:"ashare_core-5",symbol:"<bad>",side:"卖",qty:0,price:null,gross:0,
      commission:0,tax:0,slip:0,impact:0,reason:"开盘跌停 <unsafe>"}]};
  const html = run("executionHtml(fills)");
  assert.match(html,/T\+1/);
  assert.match(html,/开盘跌停/);
  assert.match(html,/延期退出/);
  assert.match(html,/待入场/);
  assert.match(html,/0.10%/);
  assert.doesNotMatch(html,/<unsafe>|<bad>|undefined|NaN/);
  assert.match(run("executionHtml(null)"),/下次收盘/);
});

test("P13 local and remote quality checks are distinct and errors preserve the last report", async () => {
  const {run,context} = loadPage();
  const calls=[];
  context.fetch=async (url,opts)=>{
    calls.push([url,opts.method]);
    if (opts.method==="POST") return {ok:false,json:async()=>({detail:"15:10 后"})};
    return {ok:true,json:async()=>({size:2,blocked:1,confirmed:0,single:1,corrected:1,warnings:0,
      day:"2026-12-15",rows:[{symbol:"<bad>",source:"sina",errors:["<script>"],notes:[]},
        {symbol:"A",source:"tencent",close:2,corrected_volume:true,errors:[],notes:[]}]})};
  };
  await run("updateMarketQuality()");
  const html=run('$("quality-results").innerHTML');
  assert.match(html,/已换算为股/);
  assert.match(html,/单源待核/);
  assert.doesNotMatch(html,/<bad>|<script>|NaN|undefined/);
  await run("updateMarketQuality(true)");
  assert.deepEqual(calls,[["/api/quant/market-quality","GET"],["/api/quant/market-quality","POST"]]);
  assert.equal(run('$("quality-results").innerHTML'),html);
  assert.equal(run('$("quality-cross").disabled'),false);
  assert.match(run('$("quality-status").textContent'),/15:10/);
  assert.match(run('settlementBasisHtml({base_close:10,settlement_base:9})'),/9.0000/);
  assert.equal(run('settlementBasisHtml({base_close:10})'),"");
});

test("P14 audit explains dependencies, retry time, reused work and sanitized failures", () => {
  const {run,context}=loadPage();
  context.audit = {elapsed_ms:1590,attempt:2,fail_count:2,retry_at:"2026-12-15T16:20:00+08:00",
    included:["settle_review"],steps:{
      market_quality:{ok:false,error:"<bad>",elapsed_ms:1000},
      daily_evolution:{ok:false,blocked_by:["market_quality"]},
      monitor_scan:{ok:true,reused:true}}};
  const html = run("pipelineAuditHtml(audit)");
  assert.match(html,/等待 行情核验/);
  assert.match(html,/16:20:00/);
  assert.match(html,/1.59 秒/);
  assert.match(html,/成功 · 沿用/);
  assert.doesNotMatch(html,/<bad>|NaN|undefined/);
  assert.equal(run("pipelineAuditHtml({steps:{}})"),"");
});

test("P15 reports pending samples, protects logs and compares matched outcomes", () => {
  const {run,context} = loadPage();
  context.report = {state:"retry", retry_at:"2026-12-15T16:05:00+08:00", interface_only:true,
    shadow:{rollback:{reason:"<warning>"}}, issues:["<invalid>"], recent:[{day:"2026-12-15",attempt:1,
      elapsed_ms:1500,failed:["market_quality"],reasons:{market_quality:"<bad>"},blocked:["daily_evolution"]}],
    pairs:[{horizon:5,n:0},{horizon:10,n:7,seed:{n:7,win:52,drawdown:-4,net:6},
      icir:{n:7,win:41,drawdown:-5,net:2},gap:-4,route:"seed",wins:2}]};
  const html = run("researchStatusHtml(report)");
  assert.match(html,/等待结算/);
  assert.match(html,/回退至种子/);
  assert.match(html,/-4 个百分点/);
  assert.match(html,/16:05/);
  assert.match(html,/仅工作台打开时/);
  assert.doesNotMatch(html,/<warning>|<invalid>|<bad>|NaN|undefined/);
});

test("P15 tab lease closes on pagehide and reconnects after restoration", () => {
  const {run,context} = loadPage();
  const events = {}, urls = [];
  context.window.crypto = {getRandomValues: a => a.fill(1)};
  context.window.addEventListener = (key, fn) => { events[key] = fn; };
  context.fetch = url => { urls.push(url); return Promise.resolve({ok:false}); };
  context.navigator = {sendBeacon: url => urls.push(url)};
  context.setInterval = fn => { events.tick = fn; };
  run("connectResearchSession()");
  events.pagehide();
  events.tick();
  assert.equal(urls.length,2);
  assert.equal(urls[1],urls[0]+"&close=true");
  events.pageshow();
  assert.equal(urls[2],urls[0]);
});

test("restoring a window resizes only changed visible charts, once per burst", () => {
  const {run,context,state}=loadPage();
  let scheduled, calls=0;
  context.clearTimeout=()=>{scheduled=null};
  context.setTimeout=fn=>{scheduled=fn;return 1};
  const box={clientWidth:660,clientHeight:250};
  state.quantChart={getDom:()=>box,getWidth:()=>660,getHeight:()=>250,resize(){calls++}};
  state.metaAccuracyChart={getDom:()=>({clientWidth:0,clientHeight:0}),resize(){assert.fail("hidden chart")}};
  context.document.hidden=true;
  run("queueChartLayout()");
  assert.equal(scheduled,null);
  context.document.hidden=false;
  run("for(let i=0;i<6;i++) queueChartLayout()");
  scheduled();
  assert.equal(calls,0);
  box.clientWidth=790;
  run("for(let i=0;i<6;i++) queueChartLayout()");
  scheduled();
  assert.equal(calls,1);
});

test("reactivating the selected research tab does not start another fetch or redraw", () => {
  const {run,context}=loadPage();
  for(const id of ["quant","alpha"]){
    context.document.getElementById("tab-"+id).classList.contains = key=>key==="active";
    context.requestAnimationFrame=()=>assert.fail("duplicate redraw");
    run('switchTab("'+id+'")');
  }
});

test("repeated alpha responses preserve the drawings and the current controls", () => {
  const {run,context}=loadPage();
  let changes=0;
  context.window.echarts={init:()=>({setOption(){changes++},getOption(){return {}},clear(){assert.fail("already empty")}})};
  const response={latest:{sentiment_score:52},history:[{sentiment_score:52,trade_date:"2026-12-15"}]};
  context.payload=response;
  run("renderSentimentDashboard(payload)");
  run("renderSentimentDashboard(JSON.parse(JSON.stringify(payload)))");
  assert.equal(changes,1);
  response.history[0].sentiment_score=55;
  run("renderSentimentDashboard(payload)");
  assert.equal(changes,2);
  run("renderMetaOverview({});renderMetaOverview({})");
});

test("board codes and search matches open the viewer without loading a stock", async () => {
  const {context,run}=loadPage();
  const opened=[];
  context.window.boardView={open:code=>opened.push(code)};
  context.clearTimeout=()=>{};
  const dropdown=context.document.getElementById("search-dropdown");
  dropdown.classList={add(){},remove(){}};
  context.document.getElementById("symbol-search").blur=()=>{};
  const matches=[{type:"board",name:"微盘股",kind:"风格",code:"880823",canonical_key:"TDX:880823"}];
  context.fetch=async()=>({json:async()=>({matches})});
  context.renderSearchDropdown(dropdown,matches,"微盘股");
  assert.match(dropdown.innerHTML,/data-board="880823"/);
  assert.doesNotMatch(dropdown.innerHTML,/data-code=|search-ai-trigger/);
  await run('resolveAndLoadSearchInput("微盘股")');
  await run('resolveAndLoadSearchInput("TDX:881334")');
  assert.deepEqual(opened,["880823","881334"]);
});

test("P18 shows source failures safely and excludes blocked steps from completed progress", async () => {
  const {run,context,load} = loadPage();
  context.clearTimeout = () => {};
  context.setTimeout = () => {};
  context.fetch = async () => ({ok:true,json:async()=>({
    today:"2026-12-17",report:{selected:["market_quality","events","screen"],fail_count:2,
      finished_at:"2026-12-17T16:00:00+08:00",steps:{
        market_quality:{ok:false,error:"拦截 1 项",summary:{issues:[{
          name:"中芯国际",symbol:"XSHG:688981",errors:["未更新"],attempts:{"新浪":"缺少当日行情<script>"}
        }]}},events:{ok:true},screen:{ok:false,blocked_by:["market_quality"]}
      }}
  })});
  load("evolution.js");
  run('$("evo-dialog").showModal=function(){this.open=true};$("evo-history").onclick()');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(run('$("evo-bar").value'),1);
  const html=run('$("evo-list").innerHTML');
  assert.match(html,/中芯国际 XSHG:688981/);
  assert.match(html,/新浪 · 缺少当日行情/);
  assert.doesNotMatch(html,/<script>/);
  assert.match(run('$("evo-note").textContent'),/等待 1 项/);
});

test("mixed board and stock/ETF search keeps dropdown open instead of hijacking to board viewer", async () => {
  const {context,run} = loadPage();
  const opened = [];
  context.window.boardView = { open: code => opened.push(code) };
  context.clearTimeout = () => {};
  const dropdown = context.document.getElementById("search-dropdown");
  let hidden = true;
  dropdown.classList = {
    add(c) { if (c === "hidden") hidden = true; },
    remove(c) { if (c === "hidden") hidden = false; },
    contains(c) { return c === "hidden" ? hidden : false; },
  };
  const matches = [
    { type: "board", name: "黄金概念", kind: "概念", code: "880521", canonical_key: "TDX:880521" },
    { type: "etf", name: "黄金ETF", canonical_key: "XSHG:518880", source: "本地" },
    { type: "stock", name: "山东黄金", canonical_key: "XSHG:600547", source: "本地" },
  ];
  context.fetch = async () => ({ json: async () => ({ matches }) });
  await run('resolveAndLoadSearchInput("黄金")');
  assert.deepEqual(opened, []);
  assert.equal(hidden, false);
  assert.match(dropdown.innerHTML, /data-board="880521"/);
  assert.match(dropdown.innerHTML, /data-code="XSHG:518880"/);
  assert.match(dropdown.innerHTML, /data-code="XSHG:600547"/);
  assert.match(dropdown.innerHTML, /search-ai-trigger/);
});

test("renderWatchlist highlights loadingKey while switching symbols so chip never flashes back", () => {
  const {run} = loadPage();
  run(`
    state.watchlist = [
      { canonical_key: "XSHE:300502", code: "300502", name: "新易盛" },
      { canonical_key: "XSHG:588170", code: "588170", name: "科创半导体" }
    ];
    state.canonicalKey = "XSHE:300502";
    state.symbolLoading = true;
    state.loadingKey = "XSHG:588170";
    renderWatchlist();
  `);
  const html = run('$("watchlist-bar").innerHTML');
  assert.match(html, /class="chip-item active"[^>]*>[\s\S]*data-key="XSHG:588170"/);
  assert.doesNotMatch(html, /class="chip-item active"[^>]*>[\s\S]*data-key="XSHE:300502"/);
});


test("preserve exchange when submitting an index or a stock with the same code", async () => {
  const {run, context} = loadPage();
  const symbols = [];
  context.loadSymbol = key => symbols.push(key);
  await run('resolveAndLoadSearchInput("XSHG:000001 上证指数")');
  await run('resolveAndLoadSearchInput("XSHE:000001 平安银行")');
  await run('resolveAndLoadSearchInput("000001.SH")');
  assert.deepEqual(symbols, ["XSHG:000001", "XSHE:000001", "000001.SH"]);
});

test("late replies and fallback bars cannot overwrite the latest history or cross venues", () => {
  const {run, context, state} = loadPage();
  const save = (key, time, date, fallback=false) => {
    context.data = {symbol:"000001", canonical_key:key, bars:[{date}], fallback_bar:fallback};
    run("cacheSymbolBars(data.canonical_key, data, "+time+")");
  };
  save("XSHG:000001", 2, "2026-12-18");
  const entry = state.historyCache.get("XSHG:000001");
  save("XSHE:000001", 3, "2026-12-18");
  save("XSHG:000001", 1, "2026-12-18");
  save("XSHG:000001", 4, "2026-12-17");
  save("XSHG:000001", 5, "2026-12-18", true);
  assert.equal(state.historyCache.get("XSHG:000001"), entry);
  assert.equal(state.historyCache.size, 2);
  assert.equal(state.historyCache.has("000001"), false);
});

test("P19 renders account change, watch coverage, weekly validation and reserved AI use", async () => {
  const {run,context,load} = loadPage();
  context.clearTimeout = context.setTimeout = () => {};
  context.fetch = async () => ({ok:true,json:async()=>({
    today:"2026-12-18",report:{p19:true,selected:["weekly_validation"],fail_count:0,
      finished_at:"2026-12-18T16:00:00+08:00",steps:{weekly_validation:{ok:true}},
      accounts:[{account_id:1,change:125,previous:"2026-12-17",total_equity:999,max_drawdown_pct:-1}],
      ai_usage:{calls:2,units:7900},targets:["a","b"]}
  })});
  load("evolution.js");
  run('$("evo-dialog").showModal=function(){this.open=true};$("evo-history").onclick()');
  await new Promise(resolve=>setImmediate(resolve));
  const html=run('$("evo-list").innerHTML');
  assert.match(html,/预测目标 2 只 · AI 请求 2 次 · 预扣用量 7900/);
  assert.match(html,/较 2026-12-17 \+¥125.00/);
  assert.match(html,/每周滚动与融合验证/);
});

test("P20 separates candidate selection from holdout and shows shadow diagnostics safely", async () => {
  const {run,context,load}=loadPage();
  context.clearTimeout=context.setTimeout=()=>{};
  const item={weights:{icir:35,prism_moe:65,lgbm:0},status:{icir:"降权",prism_moe:"参与",lgbm:"休眠"}};
  const steps={
    weekly_validation:{ok:true,summary:{day:"2026-12-18",selection:"预选无候选，未进入留出",hold:"通过",
      candidate:{grade:"C",icir:.117,gate:{perm_passed:true,dsr_passed:false},reasons:["<script>"]}}},
    adaptive_forward:{ok:true,summary:{samples:0,selected:"影子基准",returns:{reference:0,candidate:0},
      pools:{ashare_core:{signal:"2026-12-18",regime:"震荡",experts:{1:item,5:item,10:item},
        reason:"<img src=x>",coverage:{mapped:30,eligible:8,industry_days:3},bars:800}}}}
  };
  context.fetch=async()=>({ok:true,json:async()=>({today:"2026-12-18",report:{
    p20:true,p19:true,steps,selected:Object.keys(steps),finished_at:"2026-12-18T17:00:00+08:00"}})});
  load("evolution.js");
  run('$("evo-dialog").showModal=function(){this.open=true};$("evo-history").onclick()');
  await new Promise(resolve=>setImmediate(resolve));
  const html=run('$("evo-list").innerHTML');
  assert.match(html,/预选无候选，未进入留出/);
  assert.match(html,/融合 C 级 · 留出通过/);
  assert.match(html,/有记录 3\/800 日/);
  assert.match(html,/休眠/);
  assert.doesNotMatch(html,/<script>|<img/);
});

test("P21 health calendar distinguishes offline years and keeps untrusted text inert",async()=>{
  const {run,load,context}=loadPage();
  context.clearTimeout=()=>{};
  const urls=[];
  context.fetch=async(url,opts)=>{
    urls.push([url,opts?.method]);
    return {ok:true,json:async()=>({checks:[{name:"数据库结构",ok:true,detail:"<img>"}],
      calendar:{today:"2026-12-18",ready:true,future_ready:false,
        years:[{year:2026,spans:[[215,223,"春节"]],sessions:242}]}})};
  };
  load("evolution.js");
  run('$("ops-dialog").showModal=function(){this.open=true};$("ops-open").onclick()');
  await new Promise(resolve=>setImmediate(resolve));
  const html=run('$("ops-content").innerHTML');
  assert.match(html,/次年待核实/);
  assert.match(html,/242 个交易日/);
  assert.match(html,/2 月 15 日 至 2 月 23 日/);
  assert.doesNotMatch(html,/<img>/);
  await run('$("ops-sync").onclick()');
  assert.deepEqual(urls[1],["/api/system/calendar/refresh","POST"]);
});

test("read-only desk caps single-ticket sizing, never enlarges a buy or scales a sale", () => {
  const {run,load}=loadPage();
  load("trade-reference.js");
  run(`const fees={slippage_bps:5, commission_rate:0.00025, min_commission:5};
    const buy={side:"buy",symbol:"XSHG:510300",qty:1000,price:4,amount:4007,etf:true};`);
  assert.equal(run("tradeReference.size(buy,2000,fees).qty"),400);
  assert.equal(run("tradeReference.size(buy,10000,fees).qty"),1000);
  assert.equal(run("tradeReference.size(buy,400,fees).qty"),0);
  assert.equal(run("tradeReference.size({...buy,symbol:'XSHG:688008'},700,fees).qty"),0);
  assert.equal(run("tradeReference.size({...buy,side:'sell'},0,fees).qty"),1000);
  assert.equal(run("tradeReference.size(buy,null,fees).amount"),4007);
});

test("desk distinguishes a simulated fill, expires prices and labels ETF units", () => {
  const {run,load}=loadPage();
  load("trade-reference.js");
  run(`const deskSample={drift:0.005,active:true,phase:"live",updates:[],fills:[],
    desk:{next_scan:"10:15",positions:[],cash:3000,wait:[],fees:{slippage_bps:0,min_commission:5,commission_rate:.00025},
      signals:[{symbol:"XSHG:510300",name:"<ETF>",side:"buy",etf:true,ref:4,price:4,last:4,
      qty:500,amount:2005,seconds:10,filled:13,stop:3.8,target:4.4,quote_time:"10:01:00",until:"10:01:10",reason:"回测"}]}};`);
  const html=run("tradeReference.board(deskSample,null,0)");
  assert.match(html,/500 份/);
  assert.match(html,/模拟已成交 #13/);
  assert.match(html,/3.980.*4.020/);
  assert.match(html,/2,005.00/);
  assert.doesNotMatch(html,/<ETF>/);
  assert.doesNotMatch(run("tradeReference.board(deskSample,null,10)"),/买入参考/);
  assert.doesNotMatch(run("tradeReference.board({...deskSample,phase:'lunch'},null,0)"),/买入参考/);
});

test("intraday renders every job against real page IDs, even before the first scan", async () => {
  const {context,load}=loadPage();
  const html=readFileSync(path.join(__dirname,"../frontend/index.html"),"utf8");
  const ids=new Set(Array.from(html.matchAll(/\bid="([^"]+)"/g), m=>m[1]));
  const doc=context.document, lookup=doc.getElementById.bind(doc);
  const el=doc.getElementById=id=>ids.has(id) ? lookup(id) : null;
  context.setTimeout=context.clearTimeout=()=>{};
  context.MutationObserver=class {observe(){}};
  doc.querySelector=()=>el("tab-paper");
  el("tab-paper").classList.contains=()=>true;
  el("paper-account-select").value="1";
  el("day-budget").validity={badInput:false};
  el("day-budget").value="";
  el("day-info").classList.toggle=()=>{};
  const snapshot={
    active:true,phase:"closed",next_model:null,updates:[],fills:[],
    config:{revision:"initial",enabled:true,account_id:1,mode:"auto",pool_id:"mixed_all",limit:6,cooldown:30},
    pilot:{enabled:true,rolling:{start:"2024",end:"2026",net:-450,dd:-1.02,pauses:2},nav:50000,cash:50000,drawdown:0,today:0,pending:0,orders:[],positions:{
             "XSHE:000001":{name:"股票测试",qty:200,kind:"stock",cost:2020,mark:10}},
           comparison:{mixed:{net:100,dd:-1},etf:{net:200},stock:{net:-50}},profiles:{etf:{policy:"base",days:5,target:20}},proof:{core:["XSHG:510300"],arms:["early","volume"],stocks:["XSHE:000001"],stock_arms:["reclaim"]},trades:0,note:"等待"},
    gap_audit:{day:"2026-12-23",restored:44,slots:44,records:1003,bars:963,inactive:40},
    desk:{cash:5000,next_scan:"09:30",positions:[],signals:[],wait:[]}
  };
  context.fetch=async()=>({ok:true,json:async()=>snapshot});
  load("trade-reference.js");
  load("intraday.js");
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(el("day-pilot-state").textContent,/休市待机/);
  assert.match(el("day-pilot-research").innerHTML,/963\/1003/);
  assert.equal(el("day-pilot").hidden,false);
  assert.match(el("day-pilot-state").textContent,/股票 \+ ETF/);
  assert.match(el("day-pilot-log").innerHTML,/200 股/);
  assert.match(el("day-pilot-log").innerHTML,/股票回踩/);
  assert.match(el("day-pilot-log").innerHTML,/13:05–14:55/);
  assert.match(el("day-pilot-log").innerHTML,/5\/20 日/);
  assert.match(el("day-pilot-research").innerHTML,/P29 历史估算/);
  assert.match(el("day-pilot-research").innerHTML,/P30 历史估算/);
  assert.match(el("day-status").textContent,/已启动/);
  assert.equal(el("day-desk").hidden,false);
  for (const job of ["forecast","risk","model","radar","auction","morning"]) {
    assert.match(el("day-"+job).innerHTML,/首次扫描/);
  }
  snapshot.updates.push({job:"forecast",state:"observed",stamp:"2026-12-18T10:00:00+08:00",
    summary:"持仓双周期 5/5",orders:[],notes:[],fills:[],errors:[]});
  context.switchTab=()=>{};
  el("day-panel").scrollIntoView=()=>{};
  el("day-open").onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(el("day-forecast").innerHTML,/持仓双周期 5\/5/);
  assert.match(el("day-fills").innerHTML,/暂无盘中模拟成交/);

  snapshot.phase="live";
  snapshot.fills.push({created:"2026-12-18T10:02:00+08:00",name:"测试标的",symbol:"XSHG:688256",
    qty:38,side:"sell",etf:false,fill_price:906.28,order_id:12});
  snapshot.updates.push({job:"risk",state:"observed",age:10,stamp:"2026-12-18T10:03:00+08:00",
    summary:"持仓报价 1/1",orders:[],notes:[],fills:[],errors:[],
    holdings:[{name:"测试ETF",symbol:"XSHE:159928",qty:1000,available:1000,
               avg_cost:0.7506,price:0.725,stop:0.712,target:0.825}]});
  el("day-open").onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(el("day-decision").innerHTML,/最近 10:02:00 卖出测试标的 38股/);
  assert.match(el("day-exit").innerHTML,/浮动 -3.41%/);
  assert.match(el("day-exit").innerHTML,/再跌 1.79%/);
  assert.match(el("day-exit").innerHTML,/暂无有效双周期预测/);
  assert.doesNotMatch(el("day-exit").innerHTML,/继续持有/);

  // Reproduce the settings submission path without POSTing to a real account.
  context.showConfirmModal=async()=>true;
  el("paper-account-select").selectedOptions=[{textContent:"测试账户"}];
  for (const key of ["limit","cooldown"]) {
    el("day-"+key).valueAsNumber=snapshot.config[key];
    el("day-"+key).reportValidity=()=>true;
  }
  let posted=false;
  context.fetch=async(url,opts)=>{
    if (url.endsWith("/start") && opts.method==="POST") posted=true;
    return {ok:true,json:async()=>snapshot};
  };
  await el("day-start").onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(posted,true);
  assert.equal(el("day-message").hidden,true);
  assert.match(el("day-status").textContent,/已启动/);
});

test("nebula particle frames stop off-tab and resume once on redraw", () => {
  const {context,load}=loadPage();
  const doc=context.document, frames=[],timers=new Set(),motions=[];
  context.performance={now:()=>123};
  context.setTimeout=fn=>{timers.add(fn);return fn;};
  context.clearTimeout=fn=>timers.delete(fn);
  const el=id=>doc.getElementById(id);
  const block={getBoundingClientRect:()=>({left:0,top:0,width:100,height:100}),closest:()=>null};
  let active=true;
  el("tab-nebula").classList.contains=()=>active;
  Object.assign(el("nebula-stage"),block,{offsetWidth:100});
  Object.assign(el("nebula-core-wrap"),block);
  let writes=0;
  el("nebula-svg").appendChild=()=>writes++;
  el("nebula-svg").replaceChildren=()=>{};
  el("nebula-core-wrap").getAnimations=()=>[];
  Object.assign(el("nebula-flow"),{appendChild(){},getAnimations:()=>motions,replaceChildren(){motions.length=0;}});
  doc.createElement=()=>({animate(points,options) {
    const anim={points,options,pause(){this.paused=true;},cancel(){}};
    motions.push(anim);
    return anim;
  }});
  doc.createElementNS=()=>({setAttribute(){}});
  doc.querySelectorAll=q=>q===".nebula-hub-node" ? [{...block,classList:{contains:()=>true}}] : [];
  context.requestAnimationFrame=f=>frames.push(f);
  context.getComputedStyle=()=>({translate:"none"});
  context.matchMedia=context.window.matchMedia=()=>({matches:false});
  load("nebula_ui.js");
  const draw=context.window.nebulaUI.scheduleDraw;
  draw(); draw(); frames.shift()(0);
  assert.equal(frames.length,0);
  assert.equal(timers.size,1);
  assert.equal(motions[0].currentTime,123);
  assert.equal(motions[0].points.length,129);
  assert.equal(motions[0].options.duration,1/0.00038);
  const original=motions[0], initialWrites=writes;
  draw(); frames.shift()(16);
  assert.equal(timers.size,1);
  assert.equal(motions[0],original);
  assert.equal(writes,initialWrites);
  el("nebula-core-wrap").getBoundingClientRect=()=>({left:10,top:0,width:90,height:100});
  draw(); frames.shift()(32);
  assert.notEqual(motions[0],original);
  assert.ok(writes>initialWrites);
  active=false;
  context.window.nebulaUI.stopFlows();
  assert.equal(timers.size,0);
  assert.equal(motions.length,0);
  active=true;
  draw(); frames.shift()(48);
  assert.equal(timers.size,1);
});

test("hidden tab draws coalesce without losing latest hub data",()=>{
  const {run,context,state}=loadPage();
  let active=false;
  context.document.getElementById("tab-alpha").classList.contains=name=>name==="tab-panel"||active;
  let drawn=0;
  context.window.echarts={init:()=>({setOption(){drawn++;}})};
  for (const n of [10,21]) run('renderSentimentDashboard({latest:{sentiment_score:'+n+'},history:[{}]})');
  assert.equal(state.sentimentData.latest.sentiment_score,21);
  assert.equal(drawn,0);
  active=true;
  run('flushPanel("alpha");flushPanel("alpha")');
  assert.equal(drawn,1);
});

test("long browsing sessions keep watchlist bars and bound unrelated price history",()=>{
  const {run,state}=loadPage();
  state.watchlist=[{canonical_key:"XSHG:600000"}];
  run('for(let i=600000;i<600150;i++){const key="XSHG:"+i;cacheSymbolBars(key,{canonical_key:key,bars:[{date:"2026-12-18"}]},Date.now())}');
  assert.equal(state.historyCache.size,96);
  assert.ok(state.historyCache.has("XSHG:600000"));
  assert.ok(state.historyCache.has("XSHG:600149"));
});

test("watchlist sparkline is reused only until its history changes", () => {
  const {context,state,load}=loadPage();
  let draws=0;
  const quote={}, key="XSHG:600519", row={dataset:{key},querySelector:()=>quote};
  context.document.getElementById("nebula-col-2").querySelectorAll=()=>[row];
  context.Atlas={spark(){ draws++; return "<svg></svg>"; }};
  load("nebula_ui.js");
  const data={bars:[{close:10},{close:11,date:"2026-12-18"}]};
  state.historyCache.set(key,{data});
  const update=context.window.nebulaUI.updateQuote;
  update(key); update();
  assert.equal(draws,1);
  data.bars=[{close:11},{close:10,date:"2026-12-21"}];
  update();
  assert.equal(draws,2);
  assert.match(quote.className,/down/);
  assert.equal(quote.title,"2026-12-21");
});

test("P22 separates grades and escapes notes from shadow and account records", () => {
  const {run,context} = loadPage();
  const r={grade:"C",icir:.12,excess:-1,hold:2,dsr:.2,starts:{positive:2},reasons:["<unsafe>"]};
  context.diag={weekly:{day:"2026-12-21",grade:"C"},gates:[{pool:"mixed_all",grade:"D",reasons:["<bad>"]}],
    paired:{version:"v1",day:"2026-12-21",expansion:{etf_core:{size:80,target:80,screened:71,source:"初筛"}},
    lanes:{etf_core:{ratings:{candidate:r,reference:r},returns:{candidate:1,reference:2},samples:0,wins:0,invested:0,
     frozen:"2026-12-21",due:"2026-12-29",targets:[],reason:"<danger>",regime:"防御"}}}};
  const html=run("profitPanel(diag)");
  assert.match(html,/股票＋ETF · PRISM/);
  assert.match(html,/周度融合/);
  assert.match(html,/2\/5/);
  assert.match(html,/仅影子研究/);
  assert.doesNotMatch(html,/<bad>|<unsafe>|<danger>|NaN|undefined/);
  assert.equal(run("profitPanel(null)"),"");
});

test("P23 separates strategy names, grades, idle periods and independent samples", () => {
  const {run,context}=loadPage();
  context.experiment={day:"2026-12-21",version:"test",lanes:{etf_core:{
    due:"2026-12-29",experts:{"<test>":{days:4,weight:0}},
    models:{B:{rating:{grade:"D"},oos:{net:0.5},hold:{trades:0,cycles:15,idle:15},
      net:0,samples:0,reasons:["<failed>"]}}}}};
  const html=run("expertPanel(experiment)");
  assert.match(html,/低换手/);
  assert.match(html,/无成交/);
  assert.match(html,/0 \/ 12/);
  assert.match(html,/2026-12-29/);
  assert.doesNotMatch(html,/<failed>|<test>/);
  assert.equal(run("expertPanel(undefined)"),"");
});

test("evolution keeps the long report below both cards and preserves it during status updates", async () => {
  const page=readFileSync(path.join(__dirname,"../frontend/index.html"),"utf8");
  const overview=page.slice(page.indexOf('class="alpha-overview"'),page.indexOf("<!-- Part B: Quant-Hub"));
  assert.match(overview,/id="ev-hub-card"/);
  assert.match(overview,/id="research-status"/);
  assert.doesNotMatch(overview,/id="research-profit"|class="evolution-diagnostics"/);
  assert.equal(page.split('id="research-profit"').length,2);
  const {run,context}=loadPage();
  const summary=context.document.getElementById("research-status");
  const report=context.document.getElementById("research-profit");
  const state={state:"done",shadow:{},pairs:[],recent:[],issues:[],profit:{daily:{action:"独立诊断"}}};
  context.fetch=async()=>({ok:true,json:async()=>state});
  await run("loadResearchStatus()");
  assert.match(summary.innerHTML,/今日完成/);
  assert.doesNotMatch(summary.innerHTML,/独立诊断/);
  assert.match(report.innerHTML,/独立诊断/);
  let writes=0;
  Object.defineProperty(report,"innerHTML",{set(){writes++;}});
  state.state="running";
  await run("loadResearchStatus()");
  assert.match(summary.innerHTML,/正在执行/);
  assert.equal(writes,0);
});

test("board favorites work before quotes load and stay out of securities and preload", async () => {
  const {context,run,load,state}=loadPage();
  const el=id=>context.document.getElementById(id);
  const board={canonical_key:"TDX:880656",code:"880656",name:"CPO概念",type:"board"};
  const stock={canonical_key:"XSHG:600519",code:"600519",name:"贵州茅台"};
  const calls=[];
  context.ResizeObserver=class { observe(){} };
  context.AbortController=AbortController;
  el("btn-toggle-watch").classList.toggle=()=>{};
  el("bv-watch").setAttribute=()=>{};
  el("board-view").showModal=()=>{el("board-view").open=true;};
  context.fetch=async(url,request)=>{
    if(url==="/api/market/boards") throw Error("目录离线");
    calls.push([url,request?.method]);
    const result={items:[stock],boards:request?.method==="DELETE"?[]:[board]};
    return {ok:true,json:async()=>result};
  };
  load("boards.js");
  await context.window.boardView.open("880656");
  assert.equal(el("bv-watch").disabled,false);
  await el("bv-watch").onclick();
  assert.match(el("bv-watch").textContent,/已在自选/);
  assert.match(el("board-watchlist").innerHTML,/CPO概念/);
  assert.doesNotMatch(el("watchlist-bar").innerHTML,/TDX/);
  assert.equal(state.watchlist.length,1);
  state.canonicalKey=board.canonical_key;
  run("updateWatchButton()");
  assert.equal(el("btn-quick-paper-buy").hidden,true);
  assert.equal(el("btn-kronos").hidden,false);
  assert.equal(el("btn-board-detail").hidden,false);
  assert.match(el("btn-toggle-watch").textContent,/已在自选/);
  await run("toggleCurrentWatchlist()");
  assert.equal(el("board-watchlist").hidden,true);
  assert.match(el("bv-watch").textContent,/加入自选/);
  assert.deepEqual(calls,[["/api/watchlist","POST"],["/api/watchlist/TDX%3A880656","DELETE"]]);
});

const boardSample = {
  is_board:true, is_index:true, canonical_key:"TDX:880656", symbol:"880656", name:"CPO概念",
  data_source:"成分等权估算",
  bars:[
    {date:"2026-12-17",open:99,low:98,high:101,close:100,volume:6},
    {date:"2026-12-18",open:101,low:99,high:103,close:102,volume:8},
  ]
};

test("board preview shares one request, rejects unrelated bars and permits retry",async()=>{
  const {context,state}=loadPage();
  const get=context.window.quantHub.requestBoardHistory;
  const key=boardSample.canonical_key;
  let requests=0;
  context.fetch=async url=>{
    assert.equal(url,"/api/market/history?symbol=TDX%3A880656&days=180");
    requests++;
    return {ok:true,json:async()=>requests===1?{...boardSample,canonical_key:"TDX:880550"}:{...boardSample,data_source:"东方财富板块指数"}};
  };
  await assert.rejects(get(key),/不完整/);
  assert.equal(state.historyCache.size,0);
  state.canonicalKey="XSHG:600519";
  await Promise.all([get(key),get(key)]);
  assert.equal(requests,2);
  assert.equal(state.canonicalKey,"XSHG:600519");
  assert.equal(state.historyCache.get(key).data.bars,boardSample.bars);
  assert.equal(state.historyCache.has("880656"),false);
});

test("visible board rows show a sparkline and change, open candles in place and keep members separate",async()=>{
  const {context,state,load}=loadPage();
  const el=id=>context.document.getElementById(id);
  const key=boardSample.canonical_key;
  const quote={},label={},charts=[],opened=[];
  const row={dataset:{key},isConnected:true,querySelector:sel=>sel===".quote-data"?quote:label};
  let observe,click,requests=0;
  context.IntersectionObserver=class {
    constructor(cb){observe=cb;}
    observe(r){assert.equal(r,row);}
    disconnect(){}
  };
  context.fetch=async url=>{
    if (url.includes("trend_only")) return {ok:true,json:async()=>({
      code:"880656",expected:"2026-12-18",trend:{code:"BK1128",previous:6200,points:[
        ["2026-12-18 09:30",6105],["2026-12-18 15:00",6138]]},
    })};
    requests++;
    return {ok:true,json:async()=>({...boardSample})};
  };
  context.Atlas={stars(){},paintCore(){},icon:()=>"",spark:()=>"<svg/>",closeChart(){},resizeChart(){},
    mountChart(root,bars,digits,board){charts.push({bars,board});}};
  context.window.boardView={open:code=>opened.push(code)};
  el("tab-nebula").classList.contains=()=>true;
  el("nebula-col-2").querySelectorAll=sel=>sel.startsWith(".quote-row")?[row]:[];
  el("nebula-layout").addEventListener=(name,cb)=>{if(name==="click") click=cb;};
  el("nebula-hub-col").children=Array.from({length:9},()=>({
    classList:{toggle(){}},setAttribute(){},querySelector:()=>({}),
  }));
  el("btn-toggle-watch").classList.toggle=()=>{};
  for(const id of ["pred-table-wrap","btn-lock-kronos"]) el(id).classList.add=()=>{};
  context.renderChart=()=>{};
  context.updateCloseKpi=()=>{};
  state.promptEdited=true;
  state.boardWatchlist=[{canonical_key:key,code:"880656",type:"board",name:"CPO概念"}];
  state.canonicalKey="XSHG:600519";
  state.histBars=[{date:"2026-12-17",close:12}];
  load("nebula_ui.js");
  context.window.nebulaUI.init();
  assert.equal(requests,0);
  observe([{isIntersecting:true,target:row}]);
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(quote.innerHTML,/<svg\/>.*6138\.00.*-1\.00%/);
  assert.match(quote.title,/2026-12-18.*BK1128/);
  assert.match(label.textContent,/东财/);
  assert.equal(charts.length,1);
  const action=act=>click({target:{closest:sel=>sel==="[data-act]"?{dataset:{act,key}}:null}});
  action("select-watch");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests,1);
  assert.equal(opened.length,0);
  assert.equal(charts.at(-1).board,true);
  assert.equal(charts.at(-1).bars,boardSample.bars);
  const detail=el("nebula-col-3").innerHTML;
  assert.match(detail,/CPO概念/);
  assert.match(detail,/成分等权估算/);
  assert.match(detail,/6138\.00/);
  assert.match(detail,/样本估算日线.*102\.00/);
  assert.doesNotMatch(detail,/go-kronos/);
  action("board-detail");
  assert.deepEqual(opened,["880656"]);
  state.boardLoadError={key,message:"日线缺失"};
  context.window.nebulaUI.refresh();
  assert.match(el("nebula-col-3").innerHTML,/日线缺失.*[\s\S]*重试日线/);
  assert.doesNotMatch(el("nebula-col-3").innerHTML,/102\.00/);
});

test("board candles use open-close-low-high and do not alter the stock chart preference",()=>{
  const {context,load}=loadPage();
  const series=[];
  const controls={querySelectorAll:()=>[]};
  context.ResizeObserver=class{observe(){} disconnect(){}};
  context.clearTimeout=clearTimeout;
  context.clearInterval=clearInterval;
  context.echarts={graphic:{LinearGradient:class{}},init:()=>({
    getDom:()=>({}),setOption:o=>series.push(o.series[0]),dispose(){},
  })};
  load("atlas.js");
  const atlas=context.window.Atlas;
  const mount=board=>atlas.mountChart({querySelector:()=>controls},boardSample.bars,2,board);
  const choose=dataset=>controls.onclick({target:{closest:()=>({dataset})}});
  mount(true);
  assert.equal(series.at(-1).type,"candlestick");
  assert.deepEqual(Array.from(series.at(-1).data[1]),[101,102,99,103]);
  choose({mode:"line"});
  choose({days:"120"});
  assert.equal(series.at(-1).type,"line");
  choose({mode:"candle"});
  atlas.closeChart();
  mount(false);
  assert.equal(series.at(-1).type,"line");
});


test("a stale index trend cannot replace a newer estimated board close",async()=>{
  const {context,run,state}=loadPage();
  context.fetch=async url=>({ok:true,json:async()=>url.includes("trend_only")?{
    code:"880656",expected:"2026-12-18",trend:{code:"BK1128",previous:20,points:[
      ["2026-12-17 09:30",19],["2026-12-17 15:00",21]]},
  }:{...boardSample}});
  await run('requestBoardHistory("TDX:880656")');
  const data=state.historyCache.get(boardSample.canonical_key).data;
  assert.equal(data.indexReference,null);
  assert.equal(data.bars.at(-1).close,102);
});

test("workbench refresh and chart TTL use Shanghai time, regardless of host timezone", async()=>{
  const {run,context,state}=loadPage();
  const el=id=>context.document.getElementById(id);
  el("tab-workbench").classList.contains=()=>true;
  let requests=0;
  context.fetch=async()=>{requests++;return {ok:false};};
  const poll=async stamp=>{
    context.instant=Date.parse(stamp);
    run("Date.now=()=>instant");
    await run("refreshActiveSymbolLive()");
    return el("btn-live-toggle").textContent;
  };
  assert.match(await poll("2026-12-22T01:45:00-05:00"),/盘中/);
  assert.equal(requests,1);
  assert.equal(run("historyCacheTtlMs()"),180000);
  assert.match(await poll("2026-07-05T21:30:00-04:00"),/盘中/); // New York Sunday, Shanghai Monday
  assert.equal(requests,2);
  assert.match(await poll("2026-12-22T12:00:00+08:00"),/午休/);
  assert.match(await poll("2026-12-22T09:45:00-05:00"),/休市/);
  assert.equal(run("historyCacheTtlMs()"),1800000);
  assert.match(await poll("2026-12-19T10:30:00+08:00"),/休市/);
  assert.equal(requests,2);
  state.liveRefreshEnabled=false;
  assert.match(await poll("2026-12-22T13:30:00+08:00"),/关/);
  assert.equal(requests,2);
});

test("the chart respects verified holidays, unknown calendars and the closing auction",()=>{
  const {run,context}=loadPage();
  const sync=context.window.quantHub.syncExchangeCalendar;
  const label=()=>context.document.getElementById("btn-live-toggle").textContent;
  run('Date.now=()=>Date.parse("2026-10-01T10:00:00+08:00")');
  sync({day:"2026-10-01",calendar_ready:true,phase:"closed",session_day:false});
  assert.match(label(),/休市/);
  assert.equal(run("isAshareTradingSession()"),false);
  assert.equal(run("historyCacheTtlMs()"),1800000);
  run('Date.now=()=>Date.parse("2026-12-22T14:58:00+08:00")');
  sync({day:"2026-12-22",calendar_ready:true,phase:"closed"});
  assert.match(label(),/盘中/);
  assert.equal(run("isAshareTradingSession()"),true);
  sync({day:"2026-10-01",session_day:false});
  assert.equal(run("isAshareTradingSession()"),true);
  run('Date.now=()=>Date.parse("2098-01-02T10:00:00+08:00")');
  sync({day:"2098-01-02",calendar_ready:false,phase:"closed"});
  assert.match(label(),/待核验/);
  assert.equal(run("isAshareTradingSession()"),false);
});

test("short watch escapes source text, reports sample coverage and compares local diagnostics",()=>{
  const {context,load}=loadPage();
  load("short.js");
  const {panel,cards,compare}=context.window.shortDesk;
  const html=cards({stamp:"2026-12-22T10:00:00",source:"test",covered:10,total:20,hot:1,count:1,leaders:[],
    cards:[{name:"<img>",symbol:"S",price:10,pct:6.2,tags:["MACD 多头"],reason:"延时",stamp:"09:44"}]});
  assert.match(html,/有效 10 \/ 20/);
  assert.match(html,/MACD 多头/);
  assert.doesNotMatch(html,/<img>|data-plan/);
  assert.match(panel({models:{},feedback:{observed:5,results:[]}}),/未买观察 5/);
  const a={schema:"p24-v1",day:"2026-12-22",risk:{cash:100},settings:{},scans:[],performance:{},fills:[],audits:[]};
  assert.match(compare(a,{...a,risk:{cash:80}}),/现金 100 \/ 80/);
  assert.throws(()=>compare(a,{}));
});

test("TradingAgents comprehensive locks an immutable report, independent of Kronos and the chart", async () => {
  const {context,run,state}=loadPage();
  const el=context.document.getElementById;
  context.document.querySelector=()=>null;
  Object.assign(context,{AbortController,TextDecoder,setInterval(){},clearInterval(){}});
  for(const id of ["btn-stop-agent","agent-sources"]) el(id).classList={add(){},remove(){}};
  run("loadReviewDashboard=()=>{};renderMarkdown=s=>s;numberCitations=s=>s;extractTaVisualization=()=>{}");
  Object.assign(state,{name:"测试",canonicalKey:"XSHG:600519",histBars:[{date:"2026-12-22",close:100}]});
  el("pred-len").value="1";
  el("agent-prompt").value=run('buildTemplate("comprehensive")');
  assert.match(el("agent-prompt").value,/1、3、5/);
  const calls=[];
  const report="AI研判\nQH135 {}";
  context.fetch=async(url,opts)=>{
    const body=JSON.parse(opts.body);
    calls.push({url,body});
    if(url.endsWith("/stream")){
      state.canonicalKey="XSHE:000001";
      state.histBars[0].close=70;
      let sent=false;
      return {ok:true,body:{getReader(){return {read:async()=>{
        if(sent)return {done:true};
        sent=true;
        return {value:new TextEncoder().encode("data: "+JSON.stringify({type:"done",answer:report})+"\n\n")};
      }}}}};
    }
    return {ok:true,json:async()=>({records:[1,3,5].map(id=>({id,horizon_days:id,expected_return_pct:id,target_date:"date"}))})};
  };
  await run("runTradingAgent()");
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(calls.map(x=>x.url),["/api/agent/stream","/api/agent/lock"]);
  assert.equal(calls[1].body.symbol,"XSHG:600519");
  assert.equal(calls[1].body.base_close,100);
  assert.equal(calls[1].body.report_text,report);
  assert.equal(calls[1].body.overwrite,false);
  assert.equal(state.taSnapshot.predLen,5);
  assert.match(el("agent-lock-status").textContent,/已锁定.*1 日.*3 日.*5 日/);
  el("agent-prompt").value="只做风险研判";
  await run("runTradingAgent()");
  assert.equal(calls.length,3);
  assert.equal(calls[2].body.forecast,undefined);
});

test("P25 separates unobserved data from settled cash, escapes diagnostics and exposes no orders",()=>{
  const {context,load}=loadPage();
  load("short.js");
  const {minutePanel}=context.window.shortDesk;
  const first={day:"2026-12-22",action:"等待",days:{stock:0,etf:0},today:{peak_coverage:0,attempts:0,filled:0},trials:64};
  assert.match(minutePanel(first),/120 个已结算交易日/);
  assert.doesNotMatch(minutePanel(first),/0.00%/);
  const m={metrics:{net:.1,relative:.05,p24:.07,dd:-1,turnover:12,win:55,loss:-35,attempts:2,filled:1,fill_pct:50},
    reasons:["<img>"],grade:"—",rounds:0};
  const html=minutePanel({...first,days:{stock:1,etf:0},models:{stock:{base:m,entry:m,exit:m,agent:m}}});
  assert.match(html,/板块与回踩/);
  assert.match(html,/50% · 1\/2/);
  assert.doesNotMatch(html,/<img>|data-plan|<button/);
});

test("P26 historical screen keeps ETF coverage and live counts distinct and escapes external text",()=>{
  const {context,load}=loadPage();
  load("short.js");
  const {replayPanel}=context.window.shortDesk;
  const result={total:{fills:20,net:-.2,locked:19},hold:{net:-.01,stress:-.04,active:2,dd:-.05},
    oos:{net:.5},dsr:.21,reasons:["<img>"],status:"淘汰"};
  const p={count:5,target:20,days:120,arms:{confirm:result},pending:0};
  const lane={count:1,gaps:0,arms:{confirm:{invested:1,wins:0}}};
  const html=replayPanel({history:{pools:{stock:p,etf:p}},frozen_at:"2026-12-23T00:00",lanes:{stock:lane,etf:lane}});
  assert.match(html,/独立前瞻 1 期/);
  assert.match(html,/覆盖 5 \/ 20 只/);
  assert.match(html,/淘汰/);
  assert.doesNotMatch(html,/<img>|data-plan|<button/);
});

test("board forecast freezes closed history and routes only its receipt to independent review", async () => {
  const {context,run,state} = loadPage();
  const el = id=>context.document.getElementById(id);
  context.renderChart = context.updateCloseKpi = ()=>{};
  for (const id of ["btn-lock-kronos","pred-table-wrap"]) el(id).classList = {add(){},remove(){}};
  state.canonicalKey = boardSample.canonical_key;
  state.histBars = boardSample.bars;
  state.boardBasis = {kind:"equal",members:["sh600000"]};
  el("pred-len").value = "1";
  el("sample-count").value = "3";
  const reply = {...boardSample,board_basis:state.boardBasis,board_ticket:"opaque",
    last_date:"2026-12-17", last_close:100, up_probability:.6, expected_return_pct:2,
    predicted_bars:[{...boardSample.bars[1],p10_close:99,p90_close:104}]};
  const posts = [];
  context.fetch = async (url,opts) => {
    if (opts) posts.push([url,JSON.parse(opts.body)]);
    const data = url.endsWith("forecast") ? reply : opts ? {id:5} :
      {items:[{id:5,name:"<CPO>",created:"2026-12-17",basis:state.boardBasis,expected:2,probability:.6}]};
    return {ok:true,json:async()=>data};
  };
  await run("runKronosForecast()");
  assert.equal(state.forecast.boardHistory.length,1);
  assert.match(el("btn-lock-kronos").textContent,/板块复盘库/);
  await run("lockCurrentKronosForecast()");
  assert.deepEqual(posts[1],["/api/boards/predictions",{ticket:"opaque"}]);
  assert.match(el("board-reviews").innerHTML,/&lt;CPO&gt;/);
  assert.match(el("btn-lock-kronos").textContent,/#5/);
  const pending = run("runKronosForecast()");
  state.loadSeq++;
  state.canonicalKey = "XSHE:000001";
  await pending;
  assert.equal(state.forecast,null);
});

test("P27 renders incomplete ETF coverage, missing offset statistics and isolated live observations",()=>{
  const {context,run,load} = loadPage();
  load("short.js");
  const stage={net:.08,active:2,fills:3,stress:-.1,ex_best:-.2,dd:-.3};
  const m={hold:stage,oos:stage,stats:{worst:null,p:.6,starts:[{n:9,active:0,dsr:null}]},
    pending:0,reasons:["<bad>"],paired:[{},{}],attribution:{totals:{matched:1,after:0}}};
  const h={count:5,target:20,arms:{volume:m},coverage:[{code:"513100",label:"<ETF>",verified:false}],
    audit_delta:{hold:{previous:0,current:7}}};
  const precision={history:{pools:{etf:h}},lanes:{etf:{arms:{}}},frozen_at:"2026-12-23T15:30:00+08:00",
    day:"2026-12-23",action:"<report>",version:"snapshot"};
  const updates=[{id:12,job:"minute",state:"observed",minute:{precision:[{name:"<name>",reason:"超预算"}]}}];
  const next={day:precision.day,config:{revision:"a",enabled:true},updates,precision};
  const el=id=>context.document.getElementById("short-"+id);
  context.window.shortDesk.render(next);
  const html=el("precision-report").innerHTML;
  assert.match(html,/5\/20/);
  assert.match(html,/样本不足/);
  assert.match(html,/P26 → P27/);
  assert.doesNotMatch(html,/<bad>|<report>|<ETF>|<button/);
  assert.match(el("precision-live").innerHTML,/&lt;name&gt;/);
  for (const [id,stamp,text] of [[13,"09:30:03","连续 4 根"],[14,"10:59:04","行情缺失"]]) {
    context.window.shortDesk.render({...next,updates:[{id,stamp:"2026-12-22T"+stamp,job:"minute",state:"observed",
      minute:{checked:4,verified:0}}]});
    assert.ok(el("minute-live").innerHTML.includes(text));
  }
  const scan={id:15,job:"minute",state:"observed",summary:"分时核验 13/27",minute:{checked:27,verified:13}};
  context.window.shortDesk.render({...next,updates:[scan]});
  assert.doesNotMatch(el("minute-live").innerHTML,/盘后补核/);
  scan.minute.review={added:14,live:13,checked:27,missing:[]};
  context.window.shortDesk.render({...next,updates:[scan]});
  assert.match(el("minute-live").innerHTML,/13\/27.*盘后补核.*27\/27.*仅研究/s);
  const original=el("precision-report");
  let writes=0;
  Object.defineProperty(original,"innerHTML",{set(){writes++;}});
  context.window.shortDesk.render(next);
  assert.equal(writes,0);
  context.window.shortDesk.render({...next,day:"2026-12-24",updates:[]});
  assert.equal(el("precision-live").textContent,"");
});

test("compact mode keeps essential actions visible and advanced panels closed",()=>{
  const page=readFileSync(path.join(__dirname,"../frontend/index.html"),"utf8");
  for (const id of ["day-more","day-settings","paper-tools","alpha-models","alpha-validation","alpha-tools"]) {
    assert.match(page,new RegExp('<details class="focus-(?:row|fold)" id="'+id+'">'));
  }
  assert.ok(page.indexOf('id="day-stop"')<page.indexOf('id="day-more"'));
  assert.ok(page.indexOf('id="day-actions"')<page.indexOf('id="day-more"'));
  assert.ok(page.indexOf('id="short-replay-report"')>page.indexOf('id="day-more"'));
  assert.ok(page.indexOf('id="research-profit"')>page.indexOf('id="alpha-validation"'));
});

test("one click runs the dependency pipeline in background only once and honors saved permissions",async()=>{
  const {context,load}=loadPage();
  const el=id=>context.document.getElementById(id);
  const posts=[];
  let active=false,options={};
  context.loadResearchStatus=context.refreshDashboardAll=context.renderSchedulerSummary=()=>{};
  context.fetch=async(url,req)=>{
    if (req?.method==="POST") posts.push([url,JSON.parse(req.body)]);
    return {ok:true,json:async()=> req?.method==="POST" ?
      {result:{finished_at:"2026-12-23T16:15:00",fail_count:0}} : {active,options}};
  };
  load("evolution.js");
  const go=el("alpha-run").onclick;
  await Promise.all([go(),go()]);
  assert.deepEqual(posts,[["/api/system/scheduler/run-now",{full:true}]]);
  assert.match(el("alpha-feedback").textContent,/本轮已完成/);
  active=true;
  await go();
  assert.match(el("alpha-feedback").textContent,/后台已在执行/);
  active=false;
  options={ai_events:true,paper_execute:true,account_id:7};
  context.confirm=()=>false;
  await go();
  assert.equal(posts.length,1);
  assert.equal(el("alpha-run").disabled,false);
});

test("quick trading controls honor mode confirmation, saved limits and account changes",async()=>{
  const {context,load}=loadPage();
  const el=id=>context.document.getElementById(id);
  context.setTimeout=context.clearTimeout=()=>{};
  context.MutationObserver=class {observe(){}};
  context.document.querySelector=()=>el("tab-paper");
  el("tab-paper").classList.contains=()=>true;
  const account=el("paper-account-select");
  account.value="1";
  account.selectedOptions=[{textContent:"测试账户"}];
  el("day-info").classList.toggle=()=>{};
  const snapshot={active:true,phase:"live",updates:[],fills:[],
    config:{enabled:true,mode:"advice",account_id:1,pool_id:"mixed_all",limit:4,cooldown:60,revision:"r"}};
  const calls=[];
  context.fetch=async(url,opts)=>{
    if (opts?.method==="POST") calls.push([url,JSON.parse(opts.body)]);
    return {ok:true,json:async()=>snapshot};
  };
  load("trade-reference.js");
  load("intraday.js");
  const drain=()=>new Promise(resolve=>setImmediate(resolve));
  await drain();
  assert.equal(el("day-advice").disabled,true);
  context.showConfirmModal=async()=>false;
  await el("day-auto").onclick();
  await drain();
  assert.equal(calls.length,0);
  context.showConfirmModal=async()=>{account.value="2";return true;};
  await el("day-auto").onclick();
  await drain();
  assert.equal(calls.length,0);
  account.value="1";
  context.showConfirmModal=async()=>true;
  el("day-limit").valueAsNumber=30;
  await el("day-auto").onclick();
  await drain();
  assert.deepEqual(calls,[["/api/paper/intraday/start",{mode:"auto",revision:"r",account_id:1,
    acknowledge_auto:true,limit:4,cooldown:60,pool_id:"mixed_all"}]]);
});

test("compact dashboard respects hidden widgets, ordering and the empty selection",()=>{
  const {run}=loadPage();
  const all=Array.from(run("BENTO_DEFAULT_ORDER"));
  const selected=ids=>Array.from(run("dashboardCards("+JSON.stringify(ids)+",false)"));
  assert.deepEqual(selected(all),["w-chart-focus","w-watchlist","w-sentiment","w-paper"]);
  const custom=["w-paper","w-chart-nav","w-meta","w-watchlist","w-review","w-sentiment"];
  assert.deepEqual(selected(custom),["w-paper","w-chart-nav","w-watchlist","w-sentiment"]);
  assert.deepEqual(Array.from(run("dashboardCards("+JSON.stringify(custom)+",true)")),custom);
  assert.deepEqual(selected([]),[]);
  assert.deepEqual(selected(["w-picks","w-chart-nav"]),["w-picks","w-chart-nav"]);
});

test("compact lists preserve the full records and update the count on collapse and filtering",()=>{
  const {run,context,state}=loadPage();
  const el=id=>context.document.getElementById(id);
  const records=Array.from({length:100},(_,id)=>({id}));
  state.reviewData={records,total_records:275};
  for (const key of ["quant","review"]) {
    const button=el(key+"-more");
    const body=el(key==="quant"?"quant-picks-body":"review-table-body");
    button.setAttribute=(name,val)=>{button[name]=val;};
    run('syncCompactRows("'+key+'",100,false)');
    assert.equal(body.dataset.compact,"yes");
    assert.equal(button.hidden,false);
    assert.match(button.textContent,/95/);
    run('syncCompactRows("'+key+'",100,true)');
    assert.equal(body.dataset.compact,"no");
    assert.equal(button["aria-expanded"],"true");
    run('syncCompactRows("'+key+'",3,true)');
    assert.equal(button.hidden,true);
    assert.equal(button["aria-expanded"],"false");
  }
  assert.equal(state.reviewData.records,records);
  assert.match(el("review-table-title").textContent,/3 \/ 275/);
});

test("secondary tools start closed and critical controls remain directly accessible",()=>{
  const page=readFileSync(path.join(__dirname,"../frontend/index.html"),"utf8");
  const seen=new Set(), stack=[];
  const folds=new Map();
  for(const [,tag,attrs] of page.matchAll(/<(\/?[\w-]+)\b([^>]*)>/g)) {
    const id=attrs.match(/\bid="([^"]+)"/)?.[1];
    if(id) {
      assert.ok(!seen.has(id),"duplicate "+id);
      seen.add(id);
      folds.set(id,[...stack]);
    }
    if(tag==="details") stack.push(id);
    if(tag==="/details") stack.pop();
  }
  for(const id of ["btn-quant-screen","btn-run-agent","btn-stop-agent","btn-kronos","btn-settle",
    "day-stop","day-actions","paper-status","quant-gate-banner","alpha-run","review-table-body",
    "btn-paper-auto-exec","btn-paper-auto-preview","btn-paper-mtm","btn-paper-forecast","day-pilot-toggle",
    "day-pilot-resume","btn-paper-submit","p-ord-side","p-ord-symbol","paper-positions-body","paper-nav-chart",
    "quant-equity-chart","meta-accuracy-chart","meta-weights-chart","review-trend-chart","review-pie-chart",
    "review-bar-chart","sentiment-trend-chart","btn-sent-refresh","btn-meta-predict","btn-batch-kronos-watch"]) {
    assert.deepEqual(folds.get(id),[],id);
  }
  for(const [id,folder] of Object.entries({
    "agent-model":"agent-options","agent-prompt":"agent-options",
    "review-quality":"review-analytics","board-reviews":"review-boards","mistakes-list":"review-errors",
    "btn-cond-run":"quant-custom","btn-fund-sync":"quant-data",
    "rd-log":"quant-rd","btn-radar-scan":"paper-radar","m-symbol":"paper-notify",
    "evo-options":"settings-auto","sys-health-json":"settings-health"
  })){
    assert.equal(folds.get(id)?.at(-1),folder,id);
    assert.match(page,new RegExp('<details class="[^"]+" id="'+folder+'">'));
  }
});

test("auto badge and dock agree on live, standby, unknown, paused and reconnected states",async()=>{
  const {context,load}=loadPage();
  const el=id=>context.document.getElementById(id);
  const flags={}, calls=[];
  let poll, offline=false, resumed=0;
  context.setTimeout=fn=>{poll=fn;return fn;};
  context.clearTimeout=()=>{};
  context.MutationObserver=class {observe(){}};
  context.document.querySelector=()=>el("tab-paper");
  el("tab-paper").classList.contains=()=>true;
  el("paper-account-select").value="1";
  el("day-info").classList.toggle=()=>{};
  el("day-auto").setAttribute=(k,v)=>{flags[k]=v;};
  const snapshot={active:true,phase:"live",calendar_ready:true,updates:[],fills:[],
    config:{enabled:true,mode:"auto",account_id:1,pool_id:"mixed_all",limit:6,cooldown:30,revision:"r"}};
  context.fetch=async(url,opts)=>{
    calls.push([url,opts?.method]);
    if(offline) throw new TypeError("Failed to fetch");
    return {ok:true,json:async()=>snapshot};
  };
  context.window.quantHub.resumeScreens=()=>{resumed++;};
  load("trade-reference.js");
  load("intraday.js");
  await new Promise(resolve=>setImmediate(resolve));
  function check(tone,pattern) {
    for(const id of ["day-status","day-dock"]) assert.equal(el(id).dataset.state,tone);
    for(const id of ["day-status","day-open"]) assert.match(el(id).textContent,pattern);
  }
  check("live",/正在运行/);
  assert.match(el("day-auto").textContent,/运行中/);
  assert.equal(flags["aria-pressed"],"true");
  snapshot.phase="closed";
  await poll();
  check("standby",/休市待机/);
  assert.match(el("day-auto").textContent,/已开启/);
  offline=true;
  await poll();
  check("wait",/待确认/);
  assert.equal(flags["aria-pressed"],"false");
  assert.equal(el("day-stop").disabled,false);
  assert.equal(el("day-auto").disabled,true);
  assert.equal(el("day-pilot").hidden,true);
  offline=false;
  snapshot.phase="live";
  await poll();
  check("live",/正在运行/);
  assert.equal(resumed,1);
  snapshot.calendar_ready=false;
  await poll();
  check("wait",/日历/);
  snapshot.active=false;
  await poll();
  check("wait",/等待工作台/);
  snapshot.config.enabled=false;
  await poll();
  assert.equal(el("day-dock").hidden,true);
  assert.equal(el("day-status").textContent,"未启动");
  assert.ok(calls.every(([url,method])=>url.startsWith("/api/paper/intraday") && !method));
});

function screenFixture(){
  const {context,run,state}=loadPage();
  const el=id=>context.document.getElementById(id);
  el("quant-custom").open=true;
  el("quant-more").setAttribute=()=>{};
  el("quant-model").value="prism_moe";
  el("quant-pool").value="ashare_core";
  const timers=new Map(), requests=[];
  context.setTimeout=(fn,ms)=>{timers.set(fn,ms);return fn;};
  context.clearTimeout=fn=>timers.delete(fn);
  const fire=async()=>{
    const fn=timers.keys().next().value;
    timers.delete(fn);
    fn();
    await new Promise(resolve=>setImmediate(resolve));
  };
  const chart=[];
  context.window.echarts={init:()=>({setOption:x=>chart.push(x)})};
  const reply=name=>({ok:true,json:async()=>{
    const picks=[{name,canonical_key:"XSHG:510500",is_etf:true,type:"ETF",rank:1}];
    return {items:picks,top_picks:picks,backtest:{curve:{dates:["2026-12-24"],strategy_nav:[1],benchmark_nav:[1]}}};
  }});
  context.fetch=async(url,opts)=>{
    if(url.endsWith("/factors"))return {ok:false,json:async()=>({})};
    requests.push([url,opts.body]);
    if(context.offline)throw new TypeError("Failed to fetch");
    return reply(context.name);
  };
  return {context,el,state,run,timers,fire,requests,reply,chart};
}

test("failed stock screens retain prior picks and chart, then restore both on reconnect",async()=>{
  const {context,run,el,timers,requests,chart}=screenFixture();
  const draw=()=>run("Promise.all([runConditionScreen(),runQuantScreen()])");
  context.name="上次样本";
  await draw();
  assert.equal(chart.length,1);
  context.offline=true;
  await draw();
  assert.equal(chart.length,1);
  for (const id of ["cond-picks-body","quant-picks-body"]) assert.match(el(id).innerHTML,/上次样本/);
  for (const id of ["cond-speed-badge","quant-status"]) assert.match(el(id).textContent,/上次成功/);
  assert.equal(timers.size,2);
  context.name="新样本";
  context.offline=false;
  run("resumeScreens(); resumeScreens()");
  await new Promise(resolve=>setImmediate(resolve));
  for (const id of ["cond-picks-body","quant-picks-body"]) assert.match(el(id).innerHTML,/新样本/);
  assert.equal(timers.size,0);
  assert.equal(chart.length,2);
  assert.equal(requests.length,6);
  assert.deepEqual(requests.slice(0,2).sort(),requests.slice(4,6).sort());
  assert.ok(requests.every(([url])=>["/api/quant/screen","/api/quant/condition-screen"].includes(url)));
});

test("initial screening retries respect visibility, expansion, changed inputs and non-retryable errors",async()=>{
  const {context,run,el,timers,requests,fire,reply}=screenFixture();
  context.offline=true;
  await run("runConditionScreen()");
  assert.deepEqual([...timers.values()],[3000]);
  await fire();
  assert.deepEqual([...timers.values()],[8000]);
  context.document.hidden=true;
  await fire();
  assert.equal(timers.size,0);
  context.document.hidden=false;
  el("quant-custom").open=false;
  run("resumeScreens()");
  assert.equal(requests.length,2);
  el("quant-custom").open=true;
  context.offline=false;
  context.name="已重连";
  run("enterScreen('cond')");
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(el("cond-picks-body").innerHTML,/已重连/);
  context.offline=true;
  await run("runConditionScreen()");
  el("cond-min-rsi").value="53";
  await fire();
  assert.equal(requests.length,4);
  assert.match(el("cond-speed-badge").textContent,/条件已修改/);
  context.fetch=async()=>({ok:false,status:422,json:async()=>({detail:"条件不符"})});
  await run("runConditionScreen()");
  assert.equal(timers.size,0);
  assert.match(el("cond-speed-badge").textContent,/条件不符/);
  let finish;
  context.fetch=()=>new Promise(resolve=>{finish=resolve;});
  const slow=run("runConditionScreen()");
  el("cond-min-rsi").value="61";
  context.fetch=async()=>reply("新条件");
  await run("runConditionScreen()");
  finish(reply("过时结果"));
  await slow;
  assert.match(el("cond-picks-body").innerHTML,/新条件/);
  assert.doesNotMatch(el("cond-picks-body").innerHTML,/过时结果/);
});

test("weekend catch-up pins the exchange date, skips paid options and never reposts completion",async()=>{
  const {context,load}=loadPage();
  const el=id=>context.document.getElementById(id);
  const posts=[], target="2026-12-25";
  const data={weekend:true,target,today:"2026-12-26",options:{paper_execute:true,ai_events:true}};
  context.loadResearchStatus=context.refreshDashboardAll=context.renderSchedulerSummary=()=>{};
  context.confirm=()=>{throw Error("unexpected paid option");};
  context.fetch=async(url,req)=>{
    if (req?.method==="POST"){
      posts.push(JSON.parse(req.body));
      data.report={day:target,weekend:true,finished_at:"2026-12-26T11:10:00",fail_count:0};
      return {ok:true,json:async()=>({result:data.report})};
    }
    return {ok:true,json:async()=>data};
  };
  load("evolution.js");
  await el("alpha-run").onclick();
  assert.match(el("alpha-feedback").textContent,/12-25 可补项目已完成/);
  await el("alpha-run").onclick();
  assert.deepEqual(posts,[{full:true,weekend_day:target}]);
  assert.match(el("alpha-feedback").textContent,/无需重复补跑/);
});

test("lean mode is a saved choice, shown in the report, and verdicts are listed",async()=>{
  const {context,load}=loadPage();
  const el=id=>context.document.getElementById(id);
  context.setTimeout=context.clearTimeout=()=>{};
  context.fetch=async()=>({ok:true,json:async()=>({today:"2026-12-31",plan:["market_quality"],options:{lean:true}})});
  load("evolution.js");
  el("evo-dialog").showModal=function(){this.open=true;};
  el("evo-history").onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(el("evo-mode").textContent,/^精简模式 · /);
  const page=readFileSync(path.join(__dirname,"../frontend/index.html"),"utf8");
  assert.match(page,/<input id="evo-lean" type="checkbox">/);
  assert.match(page,/<details class="focus-fold" id="alpha-verdicts">/);
});
