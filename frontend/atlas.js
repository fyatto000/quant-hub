// Standalone drawing routines for the market map. No remote assets or chart data.
window.Atlas = (() => {
  const paths = {
    database: 'M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0 M4 6v12c0 4 16 4 16 0V6 M4 12c0 4 16 4 16 0',
    spark: 'M10 4Q11 13 19 13Q11 14 10 22Q9 14 1.5 13Q9 12 10 4Z M18 1v7m-3.5-3.5h7',
    settings:'M9 4l1-2h4l1 2 2 1 2.4-.1 2 3.5L20 11v2l1.4 2.6-2 3.5L17 19l-2 1-1 2h-4l-1-2-2-1-2.4.1-2-3.5L4 13v-2L2.6 8.4l2-3.5L7 5z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0',
    search:'M17.5 10a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0 M16 16l5 5',
    next:'m9 6 6 6-6 6', plus:'M4 12h16M12 4v16', minus:'M4 12h16',
    globe:'M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 1 1 19 0 M2.5 12h19 M12 2.5c5 5 5 14 0 19-5-5-5-14 0-19',
    fit:'M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5 M10 12h4',
    tree:'M9 3h6v5H9z M12 8v4m-7 4v-4h14v4 M2 16h6v5H2z M16 16h6v5h-6z',
    watchlist:'M12 2l3.2 6.5 7.2 1-5.2 5 1.2 7.1-6.4-3.4-6.4 3.4 1.2-7.1-5.2-5 7.2-1z',
    sentiment:'M2 12h5l3-9 4 18 3-9h5',
    alpha:'M12 3c-4-3-7 1-7 4-4 1-4 8 0 9 0 4 4 7 7 4 3 3 7 0 7-4 4-1 4-8 0-9 0-3-3-7-7-4v17 M5 7q3 0 3 3m11 6q-3 0-3-3 M8 14l-3 2m14-9-3 2',
    factors:'m2 7 10-5 10 5-10 5z M2 12l10 5 10-5 M2 17l10 5 10-5',
    quant:'M3 4h18l-7 9v6l-4 2v-8Z',
    review:'M4 9a9 9 0 1 1 .5 8 M4 4v5h5 M12 7v6l4 2',
    paper:'M3 6h18v15H3z M8 6V3h8v3 M3 11l9 2 9-2 M12 12v3',
    monitor:'M3 18q3-3 3-9a6 6 0 0 1 12 0q0 6 3 9z M10 21h4 M12 2v1',
    workbench:'M13 2 4 14h7l-1 8 10-13h-8z',
    candle:'M6 2v5m-2 0h4v9H4z M6 16v5 M17 3v8m-2 0h4v7h-4z M17 18v4',
    line:'M3 16l5-6 5 4 8-10 M3 21h18',
    expand:'M6 18 19 5M7 5h12v12',
    close:'M6 6l12 12M6 18 18 6',
    clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v5l3 2'
  };
  function icon(key) {
    return '<svg class="glyph" viewBox="0 0 24 24" aria-hidden="true"><path d="'+paths[key]+'"/></svg>';
  }

  document.querySelectorAll('[data-glyph]').forEach(node =>
    node.insertAdjacentHTML('afterbegin', icon(node.dataset.glyph)));
  const ticker = document.getElementById('global-tickers');
  document.getElementById('ticker-next').onclick = () => {
    const end = ticker.scrollLeft + ticker.clientWidth >= ticker.scrollWidth - 2;
    ticker.scrollTo({left: end ? 0 : ticker.scrollLeft + ticker.clientWidth * .72, behavior:'smooth'});
  };
  const clock = document.getElementById('market-time');
  const time = new Intl.DateTimeFormat('zh-CN', { timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
  function tick() { clock.textContent = '北京时间   ' + time.format(new Date()); }
  let clockTimer;
  function syncClock() {
    clearInterval(clockTimer);
    if (document.hidden || !document.getElementById('tab-nebula').classList.contains('active')) return;
    tick();
    clockTimer = setInterval(tick, 1000);
  }
  syncClock();
  document.addEventListener('visibilitychange', syncClock);

  function random(seed) {
    return () => ((seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 4294967296);
  }

  // Render the two halves of the disk on opposite sides of the dark limb.
  // The high-resolution texture is cached on the canvas, with orbits moving in CSS.
  function paintCore(canvas) {
    const rnd = random(431), tau = Math.PI * 2;
    canvas.width = canvas.height = 960;
    const c = canvas.getContext('2d');
    c.translate(480,480);
    c.scale(3,3);
    c.rotate(-.32);
    function glow(x,y,r,color) {
      const g = c.createRadialGradient(x,y,0,x,y,r);
      g.addColorStop(0,color);
      g.addColorStop(1,'#fb9b2100');
      c.fillStyle=g;
      c.fillRect(x-r,y-r,r*2,r*2);
    }
    function ray(x,y,k) {
      glow(x,y,17*k,'#ff9a27bd');
      glow(x,y,5*k,'#ffe3a4');
      c.fillStyle='#fff5d5';
      c.fillRect(x-k,y-k,k*2,k*2);
      c.fillRect(x-10*k,y-.2,20*k,.4);
      c.fillRect(x-.2,y-5*k,.4,10*k);
    }
    c.globalCompositeOperation='lighter';
    glow(0,0,153,'#a0500a92');
    glow(0,-23,97,'#cd781f8a');
    for(let i=0;i<2800;i++){
      const a=tau*rnd(), r=54+104*rnd()**1.7;
      const k=.15+.74*rnd()**5;
      c.fillStyle=i%5?'#ffca765a':'#fff2bfc0';
      c.fillRect(Math.cos(a)*r,Math.sin(a)*r,k,k);
    }
    function disk(front) {
      const side=front?0:Math.PI;
      for(let i=0;i<165;i++){
        const r=60+91*rnd()**1.7, a=side+Math.PI*rnd()*.6;
        c.beginPath();
        c.ellipse(0,0,r,r*(.16+.055*rnd()),0,a,Math.min(a+.2+rnd()*2.5,side+Math.PI));
        c.lineWidth=.08+.3*rnd();
        c.strokeStyle=i%5?'#f594204d':'#ffd98b92';
        c.stroke();
      }
      for(let i=0;i<8600;i++){
        const a=side+rnd()*Math.PI, r=58+rnd()**1.35*94;
        const k=.14+rnd()**5*.67;
        const spread=(rnd()-.5)*rnd()**3*31;
        c.fillStyle=i%4?'#ffad4670':'#ffe7acac';
        c.fillRect(Math.cos(a)*r,Math.sin(a)*r*.187+spread,k,k);
      }
    }
    disk(false);
    for(let i=0;i<110;i++){
      const a=rnd()*tau;
      c.beginPath();
      c.arc(0,0,53+16*rnd()**3,a,a+.12+rnd()*2.4);
      c.lineWidth=.16+rnd()*.8;
      c.strokeStyle=i%5?'#ff9a233b':'#ffe8b665';
      c.stroke();
    }
    c.globalCompositeOperation='source-over';
    const limb=c.createRadialGradient(1,1,0,0,0,54);
    for(const [t,color] of [[0,'#010102'],[.74,'#050505'],[.91,'#1a1008'],[.985,'#ac6116'],[1,'#fff6c7']]){
      limb.addColorStop(t,color);
    }
    c.beginPath();
    c.arc(0,0,54,0,tau);
    c.fillStyle=limb;
    c.fill();
    c.globalCompositeOperation='lighter';
    disk(true);
    glow(-52,-13,22,'#ffae498a');
    glow(49,17,25,'#ff982a7a');
    ray(-53,-13,1.36);
    ray(52,16,1.14);
    ray(111,-17,.76);
    ray(-77,61,.67);
    ray(23,-81,.73);

    // The glow follows the disk. Rasterize it once in the original 960px
    // texture rather than filtering an animated full-resolution layer.
    if ("filter" in c) {
      c.resetTransform();
      c.globalCompositeOperation = "copy";
      const scale = canvas.width / (canvas.clientWidth || 480);
      c.filter = "drop-shadow(0 0 " + 24*scale + "px #ffad311c)";
      c.drawImage(canvas,0,0);
      c.filter = "none";
      c.globalCompositeOperation = "source-over";
      canvas.classList.add("baked-halo");
    }
  }

  function stars(canvas) {
    const rnd = random(167);
    const w=canvas.width=window.innerWidth, h=canvas.height=window.innerHeight;
    const c=canvas.getContext('2d');
    for(let i=0;i<w*h/630;i++) {
      const x=rnd()*w,y=rnd()*h,r=.35+rnd()**5*1.35;
      c.fillStyle='rgba(255,222,167,'+(rnd()*.56)+')';
      c.fillRect(x,y,r,r);
    }
    // Fine folded strands remain visible through the frosted panels.
    c.globalCompositeOperation='lighter';
    for(let i=0;i<122;i++){
      const t=i/121;
      c.beginPath();
      c.moveTo(-20,h*(.89-.26*t));
      c.bezierCurveTo(.19*w,h*(.96-.16*t),.17*w,h*(.22+.51*t),.52*w,h*(.51+.09*t));
      c.bezierCurveTo(.72*w,h*(.63-.22*t),.8*w,h*(.05+.5*t),w+20,h*(.27-.17*t));
      c.strokeStyle=i%9?'#fdb35c0c':'#ffe1aa1c';
      c.lineWidth=.3+rnd()*.55;
      c.stroke();
    }
  }

  function spark(bars) {
    const values=bars.slice(-24).map(b=>b.close);
    const low=Math.min(...values), range=Math.max(...values)-low || 1;
    const pts=values.map((v,i)=> (i*72/(values.length-1)).toFixed(1)+','+(23-(v-low)*20/range).toFixed(1)).join(' ');
    return '<svg class="micro" viewBox="0 0 72 26" aria-hidden="true"><polyline points="'+pts+'" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>';
  }

  let chart, stockCandle=false, period=60;
  let resizeTimer;
  const observer = new ResizeObserver(() => {
    // A panel can pass through intermediate sizes when its tab or browser pane changes.
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(resizeChart, 100);
  });
  function closeChart() {
    observer.disconnect();
    clearTimeout(resizeTimer);
    chart?.dispose();
    chart=null;
  }
  function plot(bars, digits, candle) {
    const data=bars.slice(-period);
    const dates=data.map(b=>b.date);
    const gold='#ffd38a', muted='#b7b0a1', green='#2addb4', red='#ff657e';
    chart.setOption({
      animation:!matchMedia('(prefers-reduced-motion: reduce)').matches,
      animationDuration:460,animationEasing:'cubicOut',
      grid:[{left:5,right:52,top:14,bottom:65},{left:5,right:52,height:31,bottom:23}],
      axisPointer:{link:[{xAxisIndex:'all'}]},
      tooltip:{
        trigger:'axis',confine:true,backgroundColor:'#201f1d',borderColor:'#413f3b',
        textStyle:{color:'#fff5e0',fontSize:12},
        formatter:items=>{
          const b=data[items[0].dataIndex];
          return [b.date, '开盘  '+b.open.toFixed(digits)+'    收盘  '+b.close.toFixed(digits),
            '最高  '+b.high.toFixed(digits)+'    最低  '+b.low.toFixed(digits),
            '成交量  '+Number(b.volume).toLocaleString('zh-CN')].join('<br>');
        }
      },
      xAxis:[0,1].map(i=>({
        gridIndex:i,type:'category',boundaryGap:true,data:dates,axisTick:{show:false},
        axisLine:{show:false},axisLabel:{show:!!i,interval:Math.ceil(data.length/4)-1,
          color:muted,fontSize:10,align:'left',formatter:v=>v.slice(5).replace('-','/')}
      })),
      yAxis:[{scale:true,splitNumber:3,position:'right',axisLabel:{fontSize:10,color:muted,formatter:n=>n.toFixed(digits===3 ? 3 : Math.abs(n)>=1000 ? 0 : 2)},
        splitLine:{lineStyle:{color:'#302f2c',type:'dashed'}}},
        {gridIndex:1,show:false}],
      series:[candle ? {
        type:'candlestick',data:data.map(b=>[b.open,b.close,b.low,b.high]),
        itemStyle:{color:red,color0:green,borderColor:red,borderColor0:green}
      } : {
        type:'line',showSymbol:false,data:data.map(b=>b.close),smooth:.09,
        lineStyle:{width:2,color:gold,shadowColor:'#ffd38a99',shadowBlur:7},
        itemStyle:{color:gold},
        areaStyle:{color:new echarts.graphic.LinearGradient(0,0,0,1,[
          {offset:0,color:'#ffd38a85'},{offset:1,color:'#ffd38a03'}])},
        markPoint:{symbol:'circle',symbolSize:7,itemStyle:{color:'#fff5e0',borderColor:gold,borderWidth:2,shadowColor:gold,shadowBlur:10},
          data:[{coord:[data.length-1,data.at(-1).close]}]}
      },{
        type:'bar',xAxisIndex:1,yAxisIndex:1,
        data:data.map(b=>({value:b.volume,itemStyle:{color:(b.close>=b.open?red:green)+'95'}}))
      }]
    },true);
  }
  function mountChart(root,bars,digits,board=false) {
    // A fresh board selection always opens K-lines without changing the
    // preferred stock/ETF mode. Period changes retain the current mode.
    let candle = board || stockCandle;
    if(!root || !bars.length) return;
    const controls=root.querySelector('.range');
    chart=echarts.init(root.querySelector('.quote-chart'));
    observer.observe(chart.getDom());
    function draw(){
      controls.querySelectorAll('button').forEach(b=>{
        const chosen=b.dataset.days ? Number(b.dataset.days)===period : b.dataset.mode===(candle?'candle':'line');
        b.setAttribute('aria-pressed',chosen);
      });
      plot(bars,digits,candle);
    }
    controls.onclick=e=>{
      const btn=e.target.closest('button');
      if(!btn) return;
      if(btn.dataset.days) period=Number(btn.dataset.days);
      else {
        candle=btn.dataset.mode==='candle';
        if (!board) stockCandle=candle;
      }
      draw();
    };
    draw();
  }
  function resizeChart() {
    const box = chart?.getDom();
    if (!box?.clientWidth || !box.clientHeight) return;
    if (chart.getWidth() !== box.clientWidth || chart.getHeight() !== box.clientHeight) chart.resize();
  }
  return {icon,paintCore,stars,spark,mountChart,closeChart,resizeChart,syncClock};
})();
