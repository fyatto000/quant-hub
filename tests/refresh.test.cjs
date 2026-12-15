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
    document: {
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
  context.window.nebulaUI.init();
  for(let i=0; i<8; i++){
    state.sentimentData = {latest:{sentiment_score:i}};
    context.window.nebulaUI.refresh();
  }
  assert.equal(mounts,1);
  state.histBars = [{date:"2026-12-14",close:11}];
  context.window.nebulaUI.refresh();
  assert.equal(mounts,2);
});
