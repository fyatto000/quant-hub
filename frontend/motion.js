(() => {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const easing = 'cubic-bezier(.18,.78,.2,1)';
  const tabs = document.querySelector('.tabs');
  let current = tabs.querySelector('.active');
  function align() {
    const pad = Math.max(0, Math.min(11, parseFloat(getComputedStyle(tabs).columnGap) / 2 - 1));
    tabs.style.setProperty('--tab-x', (current.offsetLeft - pad) + 'px');
    tabs.style.setProperty('--tab-width', (current.offsetWidth + 2 * pad) + 'px');
  }
  new ResizeObserver(align).observe(tabs);
  document.fonts.ready.then(align);
  new MutationObserver(() => {
    const next = tabs.querySelector('.active');
    if (!next || next === current) return;
    const sign = next.offsetLeft > current.offsetLeft ? 1 : -1;
    current = next;
    align();
    if (tabs.scrollWidth > tabs.clientWidth) {
      tabs.scrollTo({left:current.offsetLeft + (current.offsetWidth-tabs.clientWidth)/2,
        behavior:reduced.matches ? 'instant' : 'smooth'});
    }
    if (reduced.matches) return;
    const panel = document.getElementById('tab-' + current.dataset.tab);
    panel?.animate([
      {opacity:.08,translate:(sign*33)+'px 0',filter:'blur(4px)'},
      {opacity:1,translate:'0 0',filter:'blur(0)'}
    ], {duration:480,easing});
    if (panel) cascade(panel.querySelectorAll('.bento-card,.kpi,.nebula-hub-node'));
  }).observe(tabs,{subtree:true,attributes:true,attributeFilter:['class']});

  function cascade(nodes) {
    Array.from(nodes).slice(0,12).forEach((node,i) => {
      node.animate([
        {opacity:0,translate:'0 14px'},
        {opacity:1,translate:'0 0'}
      ],{duration:390,delay:i*29,fill:'backwards',easing});
    });
  }

  // Animate columns, never the chart's own transform or a dragged node.
  document.addEventListener('click',e => {
    if (reduced.matches || e.target.closest('.range,.row-tools,.btn')) return;
    const hub = e.target.closest('.nebula-hub-node');
    const row = e.target.closest('.nebula-node-card[data-act]');
    const layout = e.target.closest('#btn-nebula-orient');
    if (!hub && !row && !layout) return;
    requestAnimationFrame(() => {
      if (layout) cascade(document.querySelectorAll('.nebula-hub-node'));
      if (hub || layout) cascade(document.querySelectorAll('#nebula-col-2 > *'));
      document.querySelector('#nebula-col-3')?.animate([
        {opacity:.1,translate:'22px 0',filter:'blur(4px)'},
        {opacity:1,translate:'0 0',filter:'blur(0)'}
      ],{duration:510,easing}).finished.then(() => window.nebulaUI?.scheduleDraw());
    });
  },true);

  const surface = '.nebula-hub-node,.nebula-node-card,.nebula-detail-card,.card,.bento-card,.kpi,.detail-kpi,.bento-kpi-box,.panel,.glass-modal,.qh-dialog';
  let frame = 0, pointer;
  document.addEventListener('pointermove',e => {
    if (reduced.matches || e.pointerType === 'touch' || e.buttons) return;
    pointer=e;
    if (frame) return;
    frame=requestAnimationFrame(() => {
      frame=0;
      const target=pointer.target.closest(surface);
      if (!target?.isConnected) return;
      const rect=target.getBoundingClientRect();
      target.style.setProperty('--mx', (pointer.clientX-rect.left)*100/rect.width+'%');
      target.style.setProperty('--my', (pointer.clientY-rect.top)*100/rect.height+'%');
    });
  },{passive:true});
  document.addEventListener('pointerdown',e => {
    if (reduced.matches || e.button || !e.target.closest('button:enabled,.nebula-node-card[data-act],.chip-item,.kpi-clickable')) return;
    const ring=document.createElement('span');
    ring.className='press-ring';
    ring.style.left=e.clientX+'px';
    ring.style.top=e.clientY+'px';
    document.body.append(ring);
    ring.animate([{scale:.16,opacity:.9},{scale:1.55,opacity:0}],{duration:420,easing}).onfinish=()=>ring.remove();
  },{passive:true});
  document.querySelector('.nebula-stage')?.addEventListener('transitionend',e => {
    if (e.target === e.currentTarget) window.nebulaUI?.scheduleDraw();
  });
})();
