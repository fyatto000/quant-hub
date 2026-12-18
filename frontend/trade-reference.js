// A read-only view. Keep the budget in this tab, separate from paper account settings.
const tradeReference = (() => {
  const esc = value => escapeHtml(String(value));
  const money = n => "¥" + Number(n).toLocaleString("zh-CN", {minimumFractionDigits:2,maximumFractionDigits:2});
  const price = (item,n) => "¥" + Number(n).toFixed(item.etf ? 3 : 2);
  const qtyText = (item,n) => Number(n).toLocaleString("zh-CN") + (item.etf ? " 份" : " 股");
  const title = x => '<b>' + esc(x.name) + '</b> <small>' + (x.etf ? "ETF" : "股票") +
    " · " + esc(x.symbol.split(":").pop()) + '</small>';
  const centsUp = n => Math.ceil(n * 100 - 1e-7) / 100;
  function size(x, budget, fees) {
    if (x.side !== "buy") return {qty:x.qty, amount:x.amount};
    const min = /^XSHG:68[89]/.test(x.symbol) ? 200 : 100;
    // Conservative upper bound on the paper cash debit, including tick rounding and commission.
    const fill = Math.ceil(x.price * (1 + fees.slippage_bps/10000) * 1e4 - 1e-7) / 1e4;
    const cost = qty => {
      const gross = centsUp(fill * qty);
      return centsUp(gross + Math.max(fees.min_commission, gross * fees.commission_rate));
    };
    if (budget == null && x.qty >= min && x.qty % 100 === 0) return {qty:x.qty, amount:x.amount};
    const cap = budget == null ? x.amount : budget;
    const gross = Math.min(cap - fees.min_commission, cap/(1 + fees.commission_rate));
    let qty = Math.floor(Math.min(x.qty, gross/fill)/100)*100;
    if (qty >= min && cost(qty) > cap) qty -= 100;
    return qty >= min ? {qty,amount:cost(qty)} : {qty:0,amount:0,min,required:cost(min)};
  }
  function ticket(x, budget, fees, drift) {
    const buy = x.side === "buy";
    const {qty,amount,min,required} = size(x, budget, fees);
    const digits = x.etf ? 1000 : 100;
    const low = Math.ceil(x.ref * (1-drift)*digits - 1e-7)/digits;
    const high = Math.floor(x.ref * (1+drift)*digits + 1e-7)/digits;
    const ratio = !buy && x.available ? " · 可卖量的 " + (100*qty/x.available).toFixed(0) + "%" : "";
    const state = x.filled ? "模拟已成交 #" + x.filled + " · 仅对照" : "模拟方案 · 待复核";
    const action = qty ? (buy ? "买入参考" : "卖出参考") : "暂不买入";
    const total = qty ? '<div class="ref-amount"><strong>' + qtyText(x,qty) + '</strong><span>' +
      (buy ? "预计含费 " : "预计净收 ") + money(amount) + '</span></div>' :
      '<p>预算或方案数量不足 · ' + qtyText(x,min) + ' 约需 ' + money(required) + '</p>';
    const exits = buy && x.stop && x.target ? '<p>止损 ≤ ' + price(x,x.stop) + '　止盈 ≥ ' +
      price(x,x.target) + '</p>' : "";
    return '<article class="ref-card ' + (buy ? "ref-buy" : "ref-sell") + '"><div class="ref-line">' +
      '<em>' + action + '</em><small>' + esc(state) + '</small></div><h4>' + title(x) + '</h4>' + total +
      '<p>' + (buy ? "卖一 " : "买一 ") + price(x,x.price) + ' · 最新 ' + price(x,x.last) + ratio + '</p>' +
      '<p>两价均需在 ' + price(x,low) + ' – ' + price(x,high) + ' 内</p>' +
      '<p class="ref-time">报价 ' + esc(x.quote_time) + ' · ' + esc(x.until) + ' 前复核，超时或越界放弃</p>' +
      exits + '<p>' + esc(x.reason) + '</p>' +
      (!buy && qty%100 ? '<p>模拟含零股，实际申报请核对余股规则。</p>' : "") + '</article>';
  }
  function board(data, budget, elapsed) {
    const desk = data.desk;
    const live = data.active && data.phase === "live" && data.calendar_ready !== false;
    const tickets = live ? desk.signals.filter(s => s.seconds > elapsed) : [];
    const model = data.updates.find(r => r.job === "model");
    const risk = data.updates.find(r => r.job === "risk");
    const reason = desk.wait[0] || risk?.errors?.[0] || model?.errors?.[0] || model?.ideas?.reasons?.[0];
    let note = !live ? "非连续交易时段 · 等待开市" : desk.signals.length ? "报价已过期 · 等待复核" :
      reason || "暂无通过复核的买卖信号";
    if (data.calendar_ready === false) note = "交易日历未核实 · 暂停";
    let html = '<div class="ref-grid">' + tickets.map(x => ticket(x,budget,desk.fees,data.drift)).join("");
    if (!tickets.length) {
      html += '<article class="ref-card ref-wait"><div class="ref-line"><em>观望</em><b>' + esc(note) +
        '</b></div><p>下一轮选股 <b>' + esc(desk.next_scan) + '</b> · 盘中每 30 秒复核卖点</p>' +
        '<p>模拟现金 ' + money(desk.cash) + ' · 持仓 ' + desk.positions.length + ' 只 · 今日模拟成交 ' +
        data.fills.length + ' 笔</p></article>';
      const last = data.fills[0];
      if (last) html += '<article class="ref-card"><small>最近模拟成交 · 历史记录，不追单</small><h4>' +
        title(last) + '</h4><p>' + esc(last.created.slice(11,19)) + (last.side === "buy" ? " 买入 " : " 卖出 ") +
        qtyText(last,last.qty) + " × ¥" + Number(last.fill_price) +
        ' · ' + (last.side === "buy" ? "含费支出 " : "净收 ") + money(Math.abs(last.net_amount)) +
        '</p><p>' + esc(last.rationale || "") + '</p></article>';
    }
    html += '</div>';
    if (live && desk.wait.length) html += '<p class="day-warn">暂缓 · ' + esc(desk.wait.join("　")) + '</p>';
    return html;
  }
  function levels(data) {
    const desk = data.desk;
    if (!desk.positions.length) return "";
    const at = (p,px) => px ? price(p,px) + (p.available ? " ≈ " + money(px*p.available) : "") : "未设置";
    return '<div class="ref-list"><small>持仓卖点预案 · 触线再复核，按当前可卖数量估算税费前金额</small>' +
      desk.positions.map(p => '<div><span>' + title(p) + '</span><span>' +
        (p.available ? '可卖 ' + qtyText(p,p.available) : "冻结 · 暂不可卖") +
        '</span><span>止损 ≤ ' + at(p,p.stop) + '</span><span>止盈 ≥ ' + at(p,p.target) + '</span></div>').join("") +
        '</div>';
  }
  return {board,levels,size};
})();
