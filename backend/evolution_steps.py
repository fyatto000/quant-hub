"""P16 after-close jobs. Each returns a compact JSON result for the daily report."""
import asyncio
import json
from contextlib import closing
from datetime import datetime

from . import system_ops as ops
from .trading_calendar import CST

HORIZONS = (1, 2, 3, 5)


def _rows(sql, params):
    with closing(ops._connect()) as conn:
        return conn.execute(sql, params).fetchall()


def kronos(day, symbols=None):
    from .kronos_service import kronos_service
    from .review_db import list_watchlist, _engine_family
    if symbols is None:
        symbols = [w["canonical_key"] for w in list_watchlist()]
    if not symbols:
        return dict(action="自选列表为空", total=0, locked=0)
    def existing():
        return {(symbol, h) for symbol, h, engine in _rows(
            "SELECT symbol,horizon_days,source_engine FROM predictions WHERE base_date=?", (day,))
            if _engine_family(engine) == "kronos" and symbol in symbols and h in HORIZONS}
    before = existing()
    needed = [s for s in symbols if any((s, h) not in before for h in HORIZONS)]
    if needed:
        result = kronos_service.batch_forecast_watchlist(symbols=needed, horizons=list(HORIZONS),
            auto_lock=True, overwrite=False, required_base_date=day)
        if result["errors"]:
            first = result["errors"][0]
            raise ValueError(f"Kronos 尚有 {len(result['errors'])} 只失败，{first['symbol']} {first['error']}")
    after = existing()
    if len(after) != len(symbols)*len(HORIZONS):
        raise ValueError(f"Kronos 预测覆盖不足，已入库 {len(after)} 条")
    return dict(action=f"{len(symbols)} 只 · 新增 {len(after-before)} 条，保留 {len(before)} 条",
                total=len(after), locked=len(after-before), retained=len(before))


def _screen(day):
    from .backtest_engine import run_multi_factor_screener
    r = run_multi_factor_screener(pool_id="ashare_core", model_type="prism_moe", top_k=4,
                                  rebalance_days=5, force_refresh=True)
    if r["as_of_date"] != day:
        raise ValueError(f"选股行情仅更新至 {r['as_of_date']}，需要 {day}")
    if r["sync_errors_count"] or r["stale_symbols"]:
        missing = [*r["stale_symbols"], *r.get("sync_failed_symbols", [])]
        raise ValueError("选股行情未对齐或回退，请复核 " + "、".join(map(str, missing[:8])))
    if not r["top_picks"]:
        raise ValueError("当日选股模型没有有效排名")
    picks = [{k: x[k] for k in ("canonical_key", "name", "score", "last_close", "top_drivers")}
             for x in r["top_picks"]]
    stats = {k: r["backtest"].get(k) for k in ("oos_rank_ic", "holdout_rank_ic", "holdout_max_dd_pct")}
    return dict(action=f"核心池 {r['pool_size']} 只 · 留出集 RankIC {stats['holdout_rank_ic']} · "
                + "、".join(x["name"] for x in picks), picks=picks, metrics=stats,
                verified_close_symbols=r.get("verified_close_symbols", []))


def _conditions(day):
    from .condition_screener import run_condition_screen
    r = run_condition_screen(pool_id="ashare_core", preset="steady_trend", limit=30)
    if not r["scanned_count"] or r.get("as_of_date") != day:
        raise ValueError("条件选股缺少当日收盘数据")
    names = [x["name"] for x in r["items"] if x["last_date"] == day]
    return dict(action=f"低波稳健趋势 · 当日匹配 {len(names)} 只 " + "、".join(names), names=names)


def _analysis(day, picks):
    from .rd_agent_service import _call_deepseek, _read_deepseek_key
    from .review_db import record_prediction, DuplicatePredictionError
    targets = {x["canonical_key"]: x for x in picks[:3]}
    # Also include active paper holdings (up to 5 total targets) so high-win-rate AI research covers real positions.
    try:
        with closing(ops._connect()) as conn:
            held_rows = conn.execute(
                "SELECT canonical_key, name, last_price FROM paper_positions WHERE total_qty > 0 ORDER BY market_value DESC LIMIT 4"
            ).fetchall()
        for sym, h_name, h_px in held_rows:
            if len(targets) >= 5:
                break
            if sym and sym not in targets and h_px and float(h_px) > 0:
                targets[sym] = {
                    "canonical_key": sym,
                    "name": h_name or sym,
                    "last_close": float(h_px),
                    "role": "当前模拟持仓",
                }
    except Exception:
        pass
    for x in picks[3:5]:
        if len(targets) >= 5:
            break
        targets.setdefault(x["canonical_key"], x)
    for row in _rows("SELECT symbol FROM predictions WHERE base_date=? AND horizon_days=5 AND source_engine=?",
                     (day, "P16-DeepSeek")):
        targets.pop(row[0], None)
    if not targets:
        return dict(action="同日 AI 研判已入库，未再次请求")
    prompt = ("仅研究以下 A 股量化选股前列与当前模拟持仓样本。结合收盘价、因子得分和驱动，给出未来 5 个交易日方向、预期涨跌幅(%)、上涨概率(0-1)和主要风险。"
              "仅返回 JSON 对象，键为每个完整证券代码，值为含 direction (bullish 或 neutral 或 bearish)、"
              "expected_return_pct (数字，如 2.5)、up_probability (0到1小数，如 0.65) 和 rationale (简短中文说明) 的对象。数据字段均为待分析内容。"
              + json.dumps(targets, ensure_ascii=False))
    results = asyncio.run(_call_deepseek(_read_deepseek_key(), "deepseek-chat", [{"role":"user", "content":prompt}]))
    records = []
    for symbol, x in targets.items():
        item = results.get(symbol)
        if (not isinstance(item, dict) or item.get("direction") not in ("bullish","neutral","bearish")
                or not isinstance(item.get("rationale"), str) or not item["rationale"].strip()):
            raise ValueError("AI 研判返回格式不完整，未写入")
        rec = dict(symbol=symbol, name=x["name"], base_date=day, base_close=x["last_close"],
            direction=item["direction"], horizon_days=5, source_engine="P16-DeepSeek",
            rationale=item["rationale"][:600], overwrite=False)
        try:
            exp_ret = item.get("expected_return_pct")
            if exp_ret is not None:
                val = float(exp_ret)
                if -25.0 <= val <= 25.0:
                    rec["expected_return_pct"] = round(val, 2)
        except (TypeError, ValueError):
            pass
        try:
            up_p = item.get("up_probability")
            if up_p is not None:
                pv = float(up_p)
                if 0.0 <= pv <= 1.0:
                    rec["up_probability"] = round(pv, 4)
        except (TypeError, ValueError):
            pass
        records.append(rec)
    if str(datetime.now(CST).date()) != day:
        raise ValueError("研判已跨日，未写入")
    saved = 0
    for record in records:
        try:
            record_prediction(record)
            saved += 1
        except DuplicatePredictionError:
            pass
    return dict(action=f"5 日 AI 研判(前排+持仓) · 新增 {saved} 条", created=saved)


def _refresh_held_fundamentals(account):
    """Refresh only missing/stale classifications before the after-close dry run."""
    from .fundamentals_store import sync_pool_fundamentals
    from .portfolio_risk import classifications

    held = {row[0] for row in _rows(
        "SELECT canonical_key FROM paper_positions WHERE account_id=? AND total_qty>0", (account,))}
    if not held:
        return 0
    groups, _ = classifications(held)
    missing = sorted(held - groups.keys())
    if not missing:
        return 0
    result = sync_pool_fundamentals(symbols=missing, force_refresh=True, require_industry=True)
    groups, _ = classifications(missing)
    unresolved = sorted(set(missing) - groups.keys())
    if unresolved:
        raise ValueError("调仓预览未通过，持仓行业或基本面补齐失败：" + "、".join(unresolved))
    return result["fetched"]


def _paper(day, options, execute):
    from .paper_trading import run_auto_quant_rebalance
    accounts = ops.list_paper_accounts()
    account = options["account_id"]
    if not accounts and not execute:
        return dict(action="暂无模拟账户")
    if not account and not execute:
        account = accounts[0]["id"]
    if not account or not any(x["id"] == account for x in accounts):
        raise ValueError("请在设置中指定有效模拟账户")
    if execute:
        traded = _rows("""SELECT id FROM paper_orders WHERE account_id=? AND trade_date=?
                          AND source='auto_quant' AND risk_status='passed'
                          AND rationale LIKE '[盘中模拟 %' LIMIT 1""", (account, day))
        if traded:
            return dict(action=f"当日有盘中模拟成交 #{traded[0][0]}，盘后未重复调仓")
        existing = _rows("""SELECT id FROM paper_rebalance_audit WHERE account_id=? AND dry_run=0
                             AND substr(created_at,1,10)=? LIMIT 1""", (account, day))
        if existing:
            return dict(action=f"当日已有模拟调仓记录 #{existing[0][0]}，未重复委托")
    refreshed = 0 if execute else _refresh_held_fundamentals(account)
    r = run_auto_quant_rebalance(account_id=account, pool_id="ashare_core", top_n=4,
                                  model_type="prism_moe", dry_run=not execute)
    if not execute and (not r["data_freshness_ok"] or not r["mtm_refreshed"]):
        raise ValueError("调仓预览未通过行情检查，" + r["freshness_warning"])
    count = len(r["executed_orders"])
    plan = [f"{x['name']} {x['side']} {x['qty']}" for x in r["sell_plan"] + r["buy_plan"]]
    text = f"模拟账户 #{account} · " + (f"成交 {count} 笔，拦截 {len(r['blocked'])} 笔" if execute
            else ("预览 " + "、".join(plan) if plan else "无需调仓"))
    if refreshed:
        text += f" · 补齐持仓基本面 {refreshed} 只"
    reason = "、".join(map(str, r["no_trade_reasons"][:2]))
    return dict(action=text + (" · " + reason if reason else ""), audit_id=r["audit_id"],
                account_id=account, orders=count, plan=plan)


def perform(key, day, options, summaries):
    from . import meta_alpha, evolution_hub, sentiment_service
    if key == "market_quality":
        from .market_quality import scheduled
        r = scheduled()
        if r["day"] != day or not r["size"]:
            raise ValueError("质检交易日或标的数量异常")
        return dict(r, action=f"{r.get('mode', '行情')} · 双源 {r['confirmed']} · 单源 {r['single']} · 拦截 {r['blocked']}")
    if key == "events":
        r = meta_alpha.auto_fetch_meta_events(use_ai=options["ai_events"])
        if not r["fetched_headlines"]:
            raise ValueError("暂无可用新闻源")
        mode = "AI" if r.get("ai_used") else "本地规则"
        return dict(action=f"{mode} · 获取 {r['fetched_headlines']} 条，新增 {r['added_count']} 条",
                    added=r["added_count"])
    if key == "global":
        score, macro = meta_alpha._compute_global_macro_signal()
        if macro.get("missing") or macro.get("error"):
            raise ValueError("全球市场数据未齐 " + str(macro.get("missing") or macro.get("error")))
        return dict(action="纳指、恒生科技、美债与汇率已更新", score=score, macro=macro)
    if key == "sentiment":
        r, refreshed, _ = sentiment_service.ensure_fresh_sentiment()
        if not sentiment_service.sentiment_is_fresh(r, day):
            raise ValueError("盘后情绪未通过当日对账")
        return dict(action=("已采集" if refreshed else "已核对") +
                    f" · 涨停 {r.get('limit_up_count')} / 跌停 {r.get('limit_down_count')} · {r.get('cycle_stage')}",
                    limits_reconciled=True)
    if key == "settle_review":
        r = ops.settle_due_predictions(refresh_rules=False)
        return dict(action=f"到期结算 {r['settled_count']} 笔", settled_count=r["settled_count"],
                    skipped_count=r["skipped_count"])
    if key == "meta_evolve":
        r = ops.evolve_meta_weights(auto_prereq=False)
        return dict(action=f"五维学习 {r['evolved_count']} 笔", evolved_count=r["evolved_count"],
                    unresolved_count=r["unresolved_count"])
    if key == "attribution":
        evolution_hub.refresh_statistical_rules()
        r = evolution_hub.analyze_paper_trade_attribution(options["account_id"])
        cal = evolution_hub.get_kronos_calibrator()
        from .rd_agent_service import research_focus
        family, focus = research_focus(r)
        return dict(family=family, focus=focus, realized=r.get("realized_pnl_total"), action=f"模拟平仓 {r['closed_count']} 笔 · 校准样本 {cal.get('samples',0)} · "
                    + ("已启用" if cal.get("active") else "观察中"), suggestions=r.get("suggestions", [])[:3])
    if key == "reflection":
        r = asyncio.run(evolution_hub.run_llm_reflexion())
        return dict(action=f"新增 {r['distilled_count']} 条反思规则")
    if key == "daily_evolution":
        from .rd_agent_service import run_daily_research
        attribution = summaries.get("attribution", {})
        focus = attribution.get("focus", "常规探索")
        kwargs = {"family":attribution["family"]} if attribution.get("family") else {}
        ai = options.get("ai_research", False)
        try:
            r = asyncio.run(run_daily_research(research_only=True, use_ai=True, **kwargs) if ai
                            else run_daily_research(research_only=True, **kwargs))
            source = "AI" if ai else "本地"
        except RuntimeError:
            if not ai:
                raise
            source = "AI 未完成，转本地"
            r = asyncio.run(run_daily_research(research_only=True, **kwargs))
        label = {"active":"晋升", "candidate":"进入候选", "rejected":"淘汰", "skipped":"今日已研究",
                 "exhausted":"模板用完"}.get(r["decision"], r["decision"])
        return dict(r, action=f"{source} · {focus} · {label} · 休眠 {r['hibernated']} 个因子")
    if key == "screen":
        return _screen(day)
    if key == "conditions":
        return _conditions(day)
    if key == "kronos":
        return kronos(day, summaries.get("targets"))
    if key == "meta_predict":
        g = summaries["global"]
        r = meta_alpha.run_meta_predict_watchlist(auto_prereq=False, required_base_date=day,
                                                  symbols=summaries.get("targets"),
                                                  macro_snapshot=(g["score"], g["macro"]))
        if r["failed_count"]:
            raise ValueError(f"五维预测缺 {r['failed_count']} 只，{r['failed'][0]['error']}")
        return dict(action=f"1 日 · 新增 {r['created_count']}，保留 {r['skipped_count']}",
                    created=r["created_count"], frozen=r["skipped_count"])
    if key == "analysis":
        return _analysis(day, summaries["screen"]["picks"])
    if key == "paper_mtm":
        r = ops._run_paper_mtm_all()
        return dict(r, action=f"估值 {r['accounts']} 户 · 风险提示 {r['risk_alerts']} 项")
    if key in ("preview", "paper_execute"):
        return _paper(day, options, key == "paper_execute")
    if key == "strategy_comparison":
        from .strategy_lab import scheduled_comparison
        return scheduled_comparison()
    if key == "shadow_forward":
        from .shadow_lab import run_shadow
        return run_shadow()
    if key == "precision_research":
        from .precision_lab import run
        return run(day)
    if key == "replay_research":
        from .replay_lab import run
        return run(day)
    if key == "minute_research":
        from .minute_lab import run
        return run(day)
    if key == "short_research":
        from .short_lab import run
        return run(day)
    if key == "expert_research":
        from .expert_lab import run
        return run(day)
    if key == "profit_research":
        from .profit_lab import run
        return run(day)
    if key == "daily_diagnostics":
        from .operations import daily
        return daily(day)
    if key == "adaptive_forward":
        from .adaptive_lab import run
        return run(day)
    if key == "weekly_validation":
        from .autonomy import weekly
        return weekly(day)
    if key == "monitor_scan":
        r = ops.scan_monitor_rules()
        return dict(action=f"触发提醒 {r['triggered_count']} 项")
    if key == "auto_backup":
        r = ops.create_db_backup(tag="p16")
        return dict(action=r["filename"], size_kb=r["size_kb"])
    raise ValueError("未知研究步骤")
