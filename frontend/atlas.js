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
  tick();
  setInterval(tick, 1000);

  function random(seed) {
    return () => ((seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 4294967296);
  }

  // Bake the fine particles once. Only the outer orbits move.
  function paintCore(canvas) {
    const rnd = random(431);
    const tau = 2 * Math.PI;
    canvas.width = canvas.height = 960;
    const c = canvas.getContext('2d');
    c.translate(480,480);
    c.scale(3,3);
    c.globalCompositeOperation = 'lighter';
    function halo(x,y,r,color) {
      const g = c.createRadialGradient(x,y,0,x,y,r);
      g.addColorStop(0,color);
      g.addColorStop(1,'rgba(0,0,0,0)');
      c.fillStyle = g;
      c.fillRect(x-r,y-r,2*r,2*r);
    }
    function dot(x,y,r,fill) {
      c.fillStyle=fill;
      c.beginPath();
      c.arc(x,y,r,0,tau);
      c.fill();
    }
    function star(x,y,k) {
      halo(x,y,10*k,'#398bfa');
      halo(x,y,4*k,'#60dcff');
      dot(x,y,k,'white');
      c.fillStyle='#b4eaffae';
      c.fillRect(x-k*6,y-.2,k*12,.4);
      c.fillRect(x-.2,y-k*4,.4,k*8);
    }
    halo(0,0,149,'#13328c');
    halo(28,25,88,'#381579');
    halo(-24,-18,79,'#044577');
    for(let i=0;i<2000;i++){
      const a=rnd()*tau, r=54+Math.pow(rnd(),1.7)*96;
      dot(Math.cos(a)*r,Math.sin(a)*r,rnd()**5*.72+.09,'#569fff69');
    }
    // Inclined accretion disk with a few sharp streaks.
    c.save();
    c.rotate(-.37);
    for(let i=0;i<42;i++){
      const r=68+rnd()*77, start=rnd()*tau;
      c.beginPath();
      c.ellipse(0,0,r,r*(.24+.06*rnd()),0,start,start+(.18+rnd())*Math.PI);
      c.lineWidth=i%8 ? .26 : .62;
      c.strokeStyle=i%6 ? '#6f94ff5e' : '#98eaffaa';
      c.stroke();
    }
    for(let i=0;i<5800;i++){
      const a=rnd()*tau, r=64+rnd()**1.45*85;
      dot(Math.cos(a)*r,Math.sin(a)*r*.27+(rnd()-.5)*rnd()*18,.12+rnd()**3*.64,i%3?'#4289ff6b':'#9d88fe8f');
    }
    star(-102,-20,1.3);
    star(88,22,1.1);
    c.restore();

    // Project a rippling spherical lattice, lighting the limb more than the centre.
    c.globalCompositeOperation='source-over';
    const sphere=c.createRadialGradient(-16,-17,0,0,0,64);
    ['#09256a','#102364','#0b3275','#2547a7','#65caff'].forEach((s,i)=>sphere.addColorStop([0,.42,.78,.965,1][i],s));
    dot(0,0,63,sphere);
    c.globalCompositeOperation='lighter';
    c.save();
    c.rotate(.35);
    for (let i=0;i<114;i++) {
      const lat=(i/113-.5)*Math.PI;
      const m=Math.cos(lat);
      c.beginPath();
      for(let j=0;j<=190;j++) {
        const a=j/190*tau;
        const r=62+1.6*Math.sin(6*a+lat*9)+1.5*Math.sin(lat*17+a*4);
        const x=r*m*Math.cos(a);
        const y=r*(Math.sin(lat)*.95 + .31*m*Math.sin(a)) + 4*m*Math.sin(3*a+5*lat);
        c.lineTo(x,y);
        if (rnd()<.54) {
          c.fillStyle = y<8?'#51cbff9b':'#9484ffac';
          const b=rnd()**3*.85+.18;
          c.fillRect(x+rnd(),y+rnd(),b,b);
        }
      }
      c.strokeStyle=i%4?'#58a4ff32':'#68a1ff74';
      c.lineWidth=.32;
      c.stroke();
    }
    c.restore();
    for(let i=0;i<8;i++){
      c.beginPath(); c.arc(0,0,63+i*.56,-3.65,-.51);
      c.lineWidth=.5; c.strokeStyle='#198eff52'; c.stroke();
    }
    halo(-40,-40,23,'#029ac6');
    star(-44,-45,1.45);
    halo(46,37,28,'#673ad9');
    c.save(); c.rotate(-.37);
    for(let i=0;i<2800;i++){
      const a=rnd()*Math.PI, r=69+rnd()**2*46;
      dot(Math.cos(a)*r, Math.sin(a)*r*.27+(rnd()-.5)*6,.12+rnd()**3*.53,'#73c1ff85');
    }
    c.restore();
    star(61,0,1.5);
    star(-71,46,.85);
    star(41,-81,.75);
  }

  function stars(canvas) {
    const rnd = random(167);
    const w=canvas.width=window.innerWidth, h=canvas.height=window.innerHeight;
    const c=canvas.getContext('2d');
    for(let i=0;i<w*h/550;i++) {
      const x=rnd()*w,y=rnd()*h,r=.28+rnd()**4*1.34;
      c.fillStyle='rgba(162,202,255,'+((1-x/w*.8)*rnd()*.86)+')';
      c.fillRect(x,y,r,r);
    }
  }

  function spark(bars) {
    const values=bars.slice(-24).map(b=>b.close);
    const low=Math.min(...values), range=Math.max(...values)-low || 1;
    const pts=values.map((v,i)=> (i*72/(values.length-1)).toFixed(1)+','+(23-(v-low)*20/range).toFixed(1)).join(' ');
    return '<svg class="micro" viewBox="0 0 72 26" aria-hidden="true"><polyline points="'+pts+'" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>';
  }

  let chart, candle=false, period=60;
  function closeChart() {
    chart?.dispose();
    chart=null;
  }
  function plot(bars, digits) {
    const data=bars.slice(-period);
    const dates=data.map(b=>b.date);
    const blue='#62c6ff', muted='#8096b7', green='#2addb4', red='#ff657e';
    chart.setOption({
      animation:false,
      grid:[{left:5,right:52,top:14,bottom:65},{left:5,right:52,height:31,bottom:23}],
      axisPointer:{link:[{xAxisIndex:'all'}]},
      tooltip:{
        trigger:'axis',confine:true,backgroundColor:'#0d1930',borderColor:'#2e4563',
        textStyle:{color:'#e9f4ff',fontSize:12},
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
        splitLine:{lineStyle:{color:'#203049',type:'dashed'}}},
        {gridIndex:1,show:false}],
      series:[candle ? {
        type:'candlestick',data:data.map(b=>[b.open,b.close,b.low,b.high]),
        itemStyle:{color:red,color0:green,borderColor:red,borderColor0:green}
      } : {
        type:'line',showSymbol:false,data:data.map(b=>b.close),smooth:.09,
        lineStyle:{width:2,color:blue,shadowColor:'#168cff99',shadowBlur:7},
        itemStyle:{color:blue},
        areaStyle:{color:new echarts.graphic.LinearGradient(0,0,0,1,[
          {offset:0,color:'#2aaeff85'},{offset:1,color:'#3166ff03'}])},
        markPoint:{symbol:'circle',symbolSize:7,itemStyle:{color:'#d9fbff',borderColor:blue,borderWidth:2,shadowColor:blue,shadowBlur:10},
          data:[{coord:[data.length-1,data.at(-1).close]}]}
      },{
        type:'bar',xAxisIndex:1,yAxisIndex:1,
        data:data.map(b=>({value:b.volume,itemStyle:{color:(b.close>=b.open?red:green)+'95'}}))
      }]
    },true);
  }
  function mountChart(root,bars,digits) {
    if(!root || !bars.length) return;
    const controls=root.querySelector('.range');
    chart=echarts.init(root.querySelector('.quote-chart'));
    function draw(){
      controls.querySelectorAll('button').forEach(b=>{
        const chosen=b.dataset.days ? Number(b.dataset.days)===period : b.dataset.mode===(candle?'candle':'line');
        b.setAttribute('aria-pressed',chosen);
      });
      plot(bars,digits);
    }
    controls.onclick=e=>{
      const btn=e.target.closest('button');
      if(!btn) return;
      if(btn.dataset.days) period=Number(btn.dataset.days);
      else candle=btn.dataset.mode==='candle';
      draw();
    };
    draw();
  }
  window.addEventListener('resize',()=>chart?.resize());
  return {icon,paintCore,stars,spark,mountChart,closeChart};
})();
