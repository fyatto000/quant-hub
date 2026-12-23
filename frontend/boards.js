(() => {
  const by = id => document.getElementById(id);
  const dialog = by("board-view");
  const esc = escapeHtml;
  const primary = ["880656","880550","881321","881334"];
  let directory = [], chosen = primary[0], current, controller, generation=0, chart;
  const tone = v => v > 0 ? "up" : v < 0 ? "down" : "muted";
  const pct = v => Number.isFinite(v) ? (v>0?"+":"")+v.toFixed(2)+"%" : "—";
  const money = v => Number.isFinite(v) ? (v >= 10000 ? (v/10000).toFixed(2)+" 亿" : v.toFixed(0)+" 万") : "—";

  const normalized = text => text.normalize("NFKC").toUpperCase().replace(/\s+/g, "").replace(/^TDX:/,"").replace(/板块$/, "");

  const watch = by("bv-watch");
  let saving = false;
  function syncWatch() {
    const saved = isInWatchlist("TDX:"+chosen);
    watch.disabled = saving || (!saved && !directory.some(b=>b.code===chosen) && !primary.includes(chosen));
    watch.textContent = saved ? "★ 已在自选" : "☆ 加入自选";
    watch.setAttribute("aria-pressed", String(saved));
    watch.title = saved ? "从自选板块移除" : "可在工作台单独预测与复盘，不参与批量预测和交易";
  }
  watch.onclick = async () => {
    if (watch.disabled) return;
    const code = chosen, key = "TDX:"+code;
    saving = true;
    syncWatch();
    try {
      if (isInWatchlist(key)) await removeFromWatchlist(key);
      else await addToWatchlist(key, directory.find(b=>b.code===code)?.name);
    } catch (err) {
      if (chosen===code) by("bv-status").textContent = "板块自选操作失败："+err.message;
    } finally {
      saving = false;
      syncWatch();
    }
  };

  function categories() {
    const select = by("bv-kind");
    const was = select.value;
    const kinds = new Map();
    for (const item of directory) kinds.set(item.kind, (kinds.get(item.kind)||0)+1);
    select.replaceChildren(new Option("全部板块 · "+directory.length, ""));
    for (const [kind, count] of kinds) select.add(new Option(kind+" · "+count, kind));
    if (kinds.has(was)) select.value = was;
  }

  function list(reveal=false) {
    const q = normalized(by("bv-search").value);
    const kind = by("bv-kind").value;
    const result = directory.filter(d=>(!kind || kind===d.kind) &&
      [d.name,d.code,d.kind,...(d.aliases||[])].some(v=>normalized(v).includes(q)));
    const html = result.map(b=>`<button type="button" data-id="${esc(b.code)}" aria-pressed="${chosen===b.code}">
      <b>${esc(b.name)}</b><small>${esc(b.code)} · ${esc(b.kind)}</small></button>`).join("");
    by("bv-list").innerHTML = html || '<span class="muted">未找到板块</span>';
    const box=by("bv-list");
    if (reveal) box.querySelector('[aria-pressed="true"]')?.scrollIntoView({block:"nearest",inline:"nearest"});
    else box.scrollTo(0,0);
  }

  function rows() {
    if (!current) return;
    const q = by("bv-filter").value.trim().toUpperCase();
    const sort = by("bv-sort").value;
    const result = current.rows.filter(r=>r.code.includes(q)||(r.name||"").toUpperCase().includes(q));
    result.sort((a,b)=>{
      if (sort === "code") return a.code.localeCompare(b.code);
      if (a.current !== b.current) return b.current-a.current;
      if (sort === "amount") return (b.amount??-1)-(a.amount??-1);
      const sign = sort==="up" ? 1 : -1;
      return (sign*b.pct || 0)-(sign*a.pct || 0);
    });
    by("bv-count").textContent = current.rows.length ? "成分股 · "+result.length : "成分股";
    by("bv-rows").innerHTML = result.map(r=>`<tr>
      <td><button type="button" data-symbol="${esc(r.key)}">${esc(r.name || r.code)} <small>${esc(r.code)}</small></button></td>
      <td>${Number.isFinite(r.price) ? r.price.toFixed(2) : "—"}</td>
      <td class="${r.current ? tone(r.pct) : 'muted'}">${pct(r.pct)}</td><td>${money(r.amount)}</td>
      <td class="muted">${r.current ? esc(r.stamp.slice(11)) : esc(r.stamp || "暂无报价")}</td></tr>`).join("")
      || (current.rows.length ? '<tr><td colspan="5">没有符合条件的股票</td></tr>' : "");
    by("bv-table").scrollTop=0;
  }

  function reference(d) {
    const trend = d.trend;
    by("bv-reference").hidden = !trend?.points?.length;
    if (by("bv-reference").hidden) return;
    const last = trend.points.at(-1);
    const change = 100*(last[1]/trend.previous-1);
    by("bv-chart-title").innerHTML = `<b>东财参考 · ${esc(trend.name)} ${esc(trend.code)}</b>
      <strong class="${tone(change)}">${last[1].toFixed(2)}　${pct(change)}</strong>
      <small>${esc(last[0])} · 与通达信成分口径可能不同</small>`;
    chart ??= echarts.init(by("bv-chart"));
    fitChart(chart);
    chart.setOption({
      animation:false,grid:{top:10,left:8,right:65,bottom:22},
      tooltip:{trigger:"axis",confine:true,renderMode:"richText",backgroundColor:"#211f1b",textStyle:{color:"#fff"}},
      xAxis:{type:"category",boundaryGap:false,data:trend.points.map(x=>x[0].slice(11)),
        axisLabel:{color:"#a89d86",hideOverlap:true},axisLine:{lineStyle:{color:"#493e2a"}}},
      yAxis:{type:"value",scale:true,position:"right",splitNumber:3,axisLabel:{color:"#b7aa94"},
        splitLine:{lineStyle:{color:"#ffffff0d"}}},
      series:[{type:"line",name:trend.name,data:trend.points.map(x=>x[1]),symbol:"none",
        color:"#f4ce83",lineStyle:{width:1.7},areaStyle:{color:"#f5c56e1c"},
        markLine:{silent:true,symbol:"none",label:{show:false},lineStyle:{color:"#9d917c"},data:[{yAxis:trend.previous}]}}]
    },true);
  }

  function breadth(valid) {
    const box=by("bv-breadth");
    box.hidden=!valid.length;
    if (!valid.length) return;
    const buckets=[0,0,0,0,0,0,0];
    const labels=["≤−5%","−5 ~ −2%","−2 ~ 0%","平盘","0 ~ 2%","2 ~ 5%","≥5%"];
    for (const {pct:p} of valid) buckets[p<=-5?0:p<=-2?1:p<0?2:p===0?3:p<2?4:p<5?5:6]++;
    const max=Math.max(...buckets);
    box.innerHTML=buckets.map((n,i)=>
      `<span class="${tone(i-3)}"><b>${n}</b><i style="height:${Math.round(26*n/max)}px"></i><small>${labels[i]}</small></span>`).join("");
  }

  function render(d) {
    current=d;
    const valid=d.rows.filter(r=>r.current);
    const up=valid.filter(r=>r.pct>0).length, down=valid.filter(r=>r.pct<0).length;
    const avg=valid.length ? valid.reduce((n,r)=>n+r.pct,0)/valid.length : null;
    const warning=[d.note,d.stale && "目录同步失败，沿用旧名单",d.cached && "行情请求失败，显示上次缓存",
      !d.trend && "暂无匹配的参考分时",valid.length<d.rows.length && "非当日或缺失报价不计入统计"].filter(Boolean);
    by("bv-status").textContent=warning.join(" · ");
    by("bv-source").textContent=d.member_source+" · "+(d.quote_source || "腾讯行情")+" "+d.fetched+"（北京）";
    by("bv-summary").innerHTML=`<div><h3>${esc(d.name)} <small>${esc(d.code)} · ${esc(d.kind)}</small></h3>
      <small>${esc(d.expected)}　有效报价 ${valid.length} / ${d.rows.length}</small></div>
      <div><small>成分等权平均</small><b class="${tone(avg)}">${pct(avg)}</b></div>
      <div><small>涨 / 平 / 跌</small><b>${valid.length?`<span class="up">${up}</span> / ${valid.length-up-down} / <span class="down">${down}</span>`:"—"}</b></div>`;
    rows();
    breadth(valid);
    reference(d);
  }

  async function get(url, signal) {
    const res=await fetch(url,{signal});
    const d=await res.json();
    if (!res.ok) throw new Error(d.detail || "请求失败");
    return d;
  }

  async function open(code=chosen, refresh=false) {
    const seq=++generation;
    controller?.abort();
    controller=new AbortController();
    const {signal}=controller;
    const entering=!dialog.open;
    if (entering) {
      by("bv-search").value="";
      by("bv-kind").value="";
      dialog.showModal();
    }
    const keep=refresh && current?.code===code;
    chosen=code;
    syncWatch();
    if (!keep) {
      by("bv-table").scrollLeft=0;
      current=null;
      by("bv-summary").textContent=directory.find(item=>item.code===code)?.name || code;
      by("bv-rows").textContent="";
      by("bv-reference").hidden=true;
      by("bv-breadth").hidden=true;
      by("bv-source").textContent="通达信板块目录";
      by("bv-filter").value="";
      by("bv-count").textContent="成分股";
    }
    by("bv-status").textContent=directory.length?"正在读取板块行情…":"正在读取全部板块，首次同步可能需要十几秒…";
    by("bv-refresh").disabled=true;
    try {
      if (entering || !directory.length || refresh) {
        const catalog=await get("/api/market/boards", signal);
        if (seq!==generation) return;
        directory=catalog.items.sort((a,b)=>{
          const rank=c=>primary.includes(c)?primary.indexOf(c):primary.length;
          return rank(a.code)-rank(b.code)||a.code.localeCompare(b.code);
        });
        categories();
      }
      syncWatch();
      list(true);
      by("bv-status").textContent="正在读取板块行情…";
      const d=await get("/api/market/boards/"+encodeURIComponent(code)+(refresh?"?refresh=true":""),signal);
      if (seq===generation) render(d);
    } catch(err) {
      if (seq===generation) by("bv-status").textContent=err.message+(keep?"，保留上次结果":"");
    } finally {
      if (seq===generation) by("bv-refresh").disabled=false;
    }
  }
  by("bv-close").onclick=()=>dialog.close();
  by("bv-refresh").onclick=()=>open(chosen,true);
  const openKlineBtn = by("bv-open-kline");
  if (openKlineBtn) {
    openKlineBtn.onclick = () => {
      if (!chosen) return;
      const boardKey = "TDX:" + chosen;
      dialog.close();
      by("symbol-search").value = boardKey;
      switchTab("workbench");
      loadSymbol(boardKey);
    };
  }
  by("bv-search").oninput=()=>list();
  by("bv-kind").onchange=()=>list();
  by("bv-filter").oninput=rows;
  by("bv-sort").onchange=rows;
  by("bv-list").onclick=e=>{
    const item=e.target.closest("[data-id]");
    if (item) open(item.dataset.id);
  };
  by("bv-rows").onclick=e=>{
    const key=e.target.closest("[data-symbol]")?.dataset.symbol;
    if (!key) return;
    dialog.close();
    by("symbol-search").value=key;
    switchTab("workbench");
    loadSymbol(key);
  };
  dialog.addEventListener("close",()=>{
    generation++;
    controller?.abort();
    chart?.dispose();
    chart=null;
    by("search-dropdown").classList.add("hidden");
  });
  new ResizeObserver(()=>{ if (dialog.open) fitChart(chart); }).observe(by("bv-chart"));
  window.boardView={open,syncWatch};
})();
