"""P17 integration tests using an isolated WAL database, fixed time and offline inputs."""
import asyncio
import threading
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd
from fastapi.testclient import TestClient

from backend import intraday as agent, intraday_market as market, paper_trading as paper
from backend import board_service, evolution_steps, research_session

KEY = "XSHG:600519"
OTHER = "XSHE:000001"
DAY = "2026-12-17"


class IntradayTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paper, "DATA_DIR", folder))
        self.enterContext(patch.object(paper, "DB_PATH", folder/"test.db"))
        connections = []
        connect = paper._connect

        def tracked():
            connections.append(connect())
            return connections[-1]
        self.enterContext(patch.object(paper, "_connect", tracked))
        self.addCleanup(lambda: [c.close() for c in connections])
        self.at = datetime.fromisoformat(DAY+"T10:00:00+08:00")
        self.enterContext(patch.object(paper, "_today_cst", lambda: (DAY, self.at.isoformat())))
        self.enterContext(patch.object(agent, "now", lambda: self.at))
        self.lease = self.enterContext(patch.object(research_session, "present", return_value=True))
        self.enterContext(patch.object(research_session, "available_mb", return_value=4096))
        self.enterContext(patch("backend.market_quality.require_uncontested"))
        self.quote = dict(name="测试", price=8.8, bid=8.8, ask=8.81, pct=-2., amount=1e4,
                          volume=50, quoted_at=self.at.isoformat(), previous=9, opening=8.9)
        self.feed = self.enterContext(patch.object(market, "quotes", side_effect=lambda keys: {
            key:dict(self.quote) for key in keys}))
        paper.init_paper_db()
        agent.init()

    def hold(self, key=KEY, locked=False):
        paper.place_paper_order(1, key, "buy", 1000, price=10, name="测试", stop_loss_price=9)
        if not locked:
            with agent.db(True) as c:
                c.execute("UPDATE paper_positions SET last_buy_date='2026-12-16' WHERE canonical_key=?", (key,))

    def scan(self, mode="auto", job="risk", limit=6):
        cfg = agent.configure(1, mode, limit, 30, agent.overview()["config"]["revision"])
        agent.tick(cfg, job, agent.schedule(self.at)[job])
        return agent.overview()["updates"][0]

    def rolling(self, locked=False, **overrides):
        from backend.trading_calendar import future_sessions
        self.hold(locked=locked)
        self.quote.update(price=11., bid=11., ask=11.01, previous=11.)
        data = dict(canonical_key=KEY, base_date=DAY, base_close=11., fallback_bar=False,
                    horizons=[dict(horizon_days=h, target_date=t.date().isoformat(), up_probability=.2,
                                   expected_return_pct=-3., direction="bearish")
                              for h,t in enumerate(future_sessions(DAY,2),1)])
        data.update(overrides)
        self.infer = self.enterContext(patch("backend.kronos_service.kronos_service.forecast_multi_horizon",
                                             return_value=data))
        return agent.configure(1,"auto",6,30,agent.overview()["config"]["revision"])

    def run_job(self, cfg, job, minutes=0):
        self.at += timedelta(minutes=minutes)
        self.quote.update(quoted_at=self.at.isoformat())
        agent.tick(cfg,job,agent.schedule(self.at)[job])
        return agent.overview()

    def test_missing_pairs_precede_stale_pairs_when_only_one_can_fit(self):
        cfg = self.rolling()
        self.run_job(cfg, "forecast")
        self.hold(OTHER)
        sample = self.infer.return_value
        self.infer.side_effect = lambda key, **_: dict(sample, canonical_key=key)
        with patch.object(research_session, "available_mb", side_effect=[2000, 400]):
            report = self.run_job(cfg, "forecast", 15)
        self.assertIn("1/2", report["updates"][0]["summary"])
        self.assertEqual(self.infer.call_args.args[0], OTHER)
        with agent.db() as c:
            self.assertEqual(c.execute("SELECT count(DISTINCT symbol) FROM holding_forecasts").fetchone()[0], 2)
        self.assertFalse(report["fills"])

    def test_low_memory_retry_before_model_only_once_and_never_after_stop(self):
        cfg = agent.configure(1, "auto", 6, 30, "")
        with patch.object(agent.time, "sleep") as sleep, patch.object(agent, "model", return_value={"summary":"ok"}) as screen, \
             patch.object(research_session, "available_mb", side_effect=[300, 1800, 1700]):
            result = self.run_job(cfg, "model")
            self.assertEqual(result["updates"][0]["state"], "observed")
            screen.assert_called_once()
            sleep.assert_called_once_with(5)
        with patch.object(agent.time, "sleep", side_effect=lambda _:agent.stop()), \
             patch.object(agent, "model") as screen, patch.object(research_session, "available_mb", return_value=300):
            self.run_job(cfg, "model", 15)
            screen.assert_not_called()

    def test_low_memory_exhaustion_does_not_block_stop(self):
        self.hold()
        cfg = agent.configure(1, "auto", 6, 30, "")
        with patch.object(agent.time, "sleep") as sleep, patch.object(agent, "model") as screen, \
             patch.object(research_session, "available_mb", return_value=300):
            result = self.run_job(cfg, "model")
            self.assertEqual(result["updates"][0]["state"], "error")
            self.assertEqual(sleep.call_count, 2)
            screen.assert_not_called()
            self.assertEqual(len(self.run_job(cfg, "risk")["fills"]), 1)

    def test_fundamental_repair_only_requests_missing_positions(self):
        self.hold(KEY)
        self.hold(OTHER)
        with patch("backend.portfolio_risk.classifications", return_value=({KEY:"已核验"}, set())), \
             patch("backend.fundamentals_store.sync_pool_fundamentals") as sync:
            agent._refresh_held_data(1)
            sync.assert_called_once_with(symbols=[OTHER], force_refresh=True, require_industry=True)

    def test_rolling_profit_exit_and_reuse(self):
        cfg = self.rolling()
        self.run_job(cfg,"forecast")
        self.run_job(cfg,"forecast",5)
        self.assertEqual(self.infer.call_count,1)
        report = self.run_job(cfg,"risk")
        self.assertEqual([f["qty"] for f in report["fills"]],[500],report)
        self.run_job(cfg,"forecast",31)
        self.assertEqual(len(self.run_job(cfg,"risk")["fills"]),1)

    def test_rolling_locked_position(self):
        cfg = self.rolling(locked=True)
        self.run_job(cfg,"forecast")
        self.assertFalse(self.run_job(cfg,"risk")["fills"])

    def test_rolling_invalid_forecast_and_expiry(self):
        cfg = self.rolling(fallback_bar=True)
        self.run_job(cfg,"forecast")
        self.assertFalse(self.run_job(cfg,"risk")["fills"])
        self.infer.return_value.update(fallback_bar=False)
        self.run_job(cfg,"forecast",5)
        self.assertFalse(self.run_job(cfg,"risk",31)["fills"])
        self.quote.update(price=8.8,bid=8.8,ask=8.81)
        self.assertEqual(self.run_job(cfg,"risk",1)["fills"][0]["qty"],1000)

    def test_rolling_recheck_at_bid_before_confirmed_sale(self):
        cfg = self.rolling()
        cfg = agent.configure(1,"confirm",6,30,cfg["revision"])
        for h in self.infer.return_value["horizons"]:
            h["expected_return_pct"] = -2.1
        self.run_job(cfg,"forecast")
        plan = self.run_job(cfg,"risk")["updates"][0]
        self.assertEqual(plan["state"],"pending")
        self.quote.update(bid=10.96)  # within price tolerance, but loses the 2% signal
        result = agent.execute(plan["id"])
        self.assertFalse(result["fills"])
        self.assertIn("取消模拟减仓",str(result["errors"]))

    def test_rolling_abort_during_inference(self):
        cfg = self.rolling()
        def abort(*args,**kwargs):
            self.lease.return_value=False
            return self.infer.return_value
        self.infer.side_effect=abort
        self.run_job(cfg,"forecast")
        self.infer.assert_called_once()
        with agent.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM holding_forecasts").fetchone()[0],0)

    def test_phases_unknown_calendar_and_late_review(self):
        for hour, minute, expected in [(9,14,"closed"),(9,15,"pre"),(9,25,"auction"),(9,30,"live"),
                                       (11,30,"lunch"),(13,0,"live"),(14,57,"closed")]:
            self.assertEqual(market.phase(self.at.replace(hour=hour, minute=minute)), expected)
        self.assertEqual(agent.schedule(self.at.replace(day=19)), {})
        self.assertEqual(agent.schedule(self.at.replace(month=10, day=1)), {})
        self.assertEqual(agent.schedule(self.at.replace(year=2098)), {})
        self.assertNotEqual(agent.schedule(self.at.replace(hour=14,minute=49))["model"],
                            agent.schedule(self.at.replace(hour=14,minute=50))["model"])

    def test_chart_calendar_is_independent_of_order_phase_and_account(self):
        self.at = self.at.replace(hour=14, minute=58)
        snapshot = agent.overview()
        self.assertEqual(snapshot["phase"], "closed")
        self.assertTrue(snapshot["session_day"])
        self.at = self.at.replace(month=10, day=1)
        self.assertFalse(agent.overview()["session_day"])
        self.at = self.at.replace(year=2098)
        self.assertFalse(agent.overview()["calendar_ready"])
        self.assertFalse(agent.overview()["session_day"])

    def test_observation_cannot_place_an_order(self):
        self.hold()
        before = len(agent._positions(1))
        bogus = {"summary":"test","orders":[{"symbol":KEY,"side":"sell","qty":1000}]}
        with patch("backend.short_scan.scan",return_value=bogus):
            status = self.scan(job="short")
        self.assertEqual(status["state"],"error")
        with patch("backend.minute_archive.collect",return_value=bogus):
            status = self.scan(job="minute")
        self.assertEqual(status["state"],"error")
        self.assertFalse(agent.overview()["fills"])
        self.assertEqual(len(agent._positions(1)),before)

    def test_default_advice_does_not_order(self):
        self.assertFalse(agent.overview()["config"]["enabled"])
        self.hold()
        row = self.scan("advice")
        self.assertEqual(row["orders"][0]["reason"], "止损")
        with self.assertRaises(ValueError):
            agent.execute(row["id"])
        self.assertFalse(agent.overview()["fills"])
        self.assertEqual(agent._positions(1)[0]["total_qty"], 1000)

    def test_one_confirmation_one_sale(self):
        self.hold()
        row = self.scan("confirm")
        self.assertEqual(row["state"], "pending")
        self.assertFalse(agent.overview()["fills"])
        self.assertEqual(len(agent.execute(row["id"])["fills"]), 1)
        with self.assertRaises(ValueError):
            agent.execute(row["id"])
        self.assertFalse(agent._positions(1))

    def test_t1_and_daily_limit(self):
        self.hold(locked=True)
        result = self.scan()
        self.assertIn("T+1", result["notes"][0])
        self.assertEqual(result["holdings"][0]["available"], 0)
        self.assertEqual(result["holdings"][0]["stop"], 9)
        self.hold(OTHER)
        with agent.db(True) as c:
            c.execute("UPDATE paper_positions SET last_buy_date='2026-12-16'")
        row = self.scan(limit=1)
        self.assertIn("上限", str(row["errors"]))
        self.assertEqual(len(agent.overview()["fills"]), 1)

    def test_auto_and_no_replay_or_p16_repeat(self):
        self.hold()
        row = self.scan()
        self.assertEqual(row["state"], "filled", row)
        cfg = agent.overview()["config"]
        agent.tick(cfg, "risk", agent.schedule(self.at)["risk"])
        self.assertEqual(self.feed.call_count, 2)
        with patch.object(evolution_steps.ops, "_connect", paper._connect), \
             patch.object(evolution_steps.ops, "list_paper_accounts", return_value=[{"id":1}]):
            self.assertIn("未重复", evolution_steps._paper(DAY, {"account_id":1}, True)["action"])
        paper.reset_paper_account(1)
        self.assertFalse(agent.overview()["config"]["enabled"])
        self.assertFalse(agent.overview()["fills"])

    def test_expiry_lunch_and_lease(self):
        self.hold()
        run = self.scan("confirm")
        self.lease.return_value = False
        with self.assertRaises(ValueError):
            agent.execute(run["id"])
        self.lease.return_value = True
        self.at += timedelta(seconds=91)
        with self.assertRaisesRegex(ValueError, "过期"):
            agent.execute(run["id"])
        self.at = self.at.replace(hour=12)
        with self.assertRaisesRegex(ValueError, "时段"):
            agent.execute(run["id"])

    def test_stop_while_fetching_price(self):
        self.hold()
        row = self.scan("confirm")
        old = agent.overview()["config"]
        self.feed.side_effect = lambda keys: agent.stop() and {KEY:self.quote}
        result = agent.execute(row["id"])
        self.assertTrue(result["errors"])
        self.assertFalse(agent.overview()["fills"])
        self.assertEqual(len(agent._positions(1)), 1)
        with self.assertRaises(ValueError):
            agent.configure(1, "auto", 6, 30, old["revision"])

    def test_recheck_in_transaction(self):
        self.hold()
        row = self.scan("confirm")
        with agent.db(True) as c:
            c.execute("UPDATE paper_positions SET stop_loss_price=7")
        self.assertIn("风控线", str(agent.execute(row["id"])["errors"]))
        self.assertFalse(agent.overview()["fills"])

    def test_invalid_execution_quotes(self):
        self.hold()
        for changes in [dict(volume=0), dict(bid=None), dict(bid=8.6), dict(price=9.1),
                        dict(quoted_at=(self.at-timedelta(seconds=46)).isoformat()),
                        dict(quoted_at=(self.at+timedelta(seconds=5)).isoformat())]:
            row = self.scan("confirm")
            with patch.object(market, "quotes", return_value={KEY:{**self.quote, **changes}}):
                self.assertTrue(agent.execute(row["id"])["errors"])
        self.assertFalse(agent.overview()["fills"])

    def test_new_scan_replaces_previous_confirmation(self):
        self.hold()
        run = self.scan("confirm")
        cfg = agent.overview()["config"]
        self.at += timedelta(seconds=30)
        agent.tick(cfg, "risk", agent.schedule(self.at)["risk"])
        latest = agent.overview()["updates"][0]
        self.assertFalse(latest["notify"])
        with self.assertRaises(ValueError):
            agent.execute(run["id"])
        self.assertEqual(len(agent.execute(latest["id"])["fills"]), 1)

    def test_lease_missing_and_configuration_race(self):
        self.hold()
        cfg = agent.configure(1, "auto", 6, 30, "")
        self.lease.return_value = False
        agent.tick(cfg, "risk", agent.schedule(self.at)["risk"])
        self.feed.assert_not_called()
        self.lease.return_value = True
        agent.configure(1, "advice", 6, 30, cfg["revision"])
        agent.tick(cfg, "risk", agent.schedule(self.at)["risk"])
        self.assertFalse(agent.overview()["updates"])

    def test_cooldown_and_daily_direction(self):
        self.hold()
        self.hold(OTHER)
        with agent.db(True) as c:
            c.execute("""INSERT INTO intraday_fills(account_id,day,symbol,side,order_id,run_id,created)
                         SELECT account_id,trade_date,canonical_key,side,id,0,created_at FROM paper_orders
                         WHERE canonical_key=?""", (KEY,))
        first = self.scan()
        self.assertIn("冷却", str(first["errors"]))
        self.assertEqual(len(agent._positions(1)), 1)
        self.at += timedelta(minutes=30)
        self.quote.update(quoted_at=self.at.isoformat())
        self.assertEqual(self.scan()["state"], "filled")
        self.hold()
        self.assertIn("重复", str(self.scan()["errors"]))
        self.assertEqual(len(agent._positions(1)), 1)

    def test_rechecks_quota_during_confirmation(self):
        self.hold()
        run = self.scan("confirm", limit=1)
        with agent.db(True) as c:
            c.execute("""INSERT INTO intraday_fills VALUES(1,?,?,'sell',123,0,?)""",
                      (DAY, OTHER, self.at.isoformat()))
        self.assertIn("上限", str(agent.execute(run["id"])["errors"]))
        self.assertEqual(len(agent._positions(1)), 1)

    def test_supervisor_independent_lanes(self):
        self.hold()
        with agent.db(True) as c:
            c.execute("CREATE TABLE watchlist(canonical_key TEXT)")
        agent.configure(1, "auto", 6, 30, "")

        minute = self.enterContext(patch("backend.minute_archive.collect",return_value={"summary":"观察","orders":[]}))
        short = self.enterContext(patch("backend.short_scan.scan",return_value={"summary":"观察","orders":[]}))
        started, release = threading.Event(), threading.Event()

        def screen(*args):
            started.set()
            release.wait(10)
            return {"summary": "test"}

        async def test_loop():
            sleep = asyncio.sleep

            async def fast_poll(_):
                await sleep(.02)

            with patch.object(agent, "_refresh_held_data"), \
                 patch.object(agent.asyncio, "sleep", fast_poll), \
                 patch.object(agent.holding_forecasts, "refresh", return_value={"summary":"ready"}) as refresh, \
                 patch.object(agent, "model", side_effect=screen) as model, \
                 patch.object(market, "radar", return_value={"summary":"test"}) as radar:
                task = asyncio.create_task(agent.loop())
                try:
                    for _ in range(100):
                        await sleep(.03)
                        if started.is_set() and agent.overview()["fills"]:
                            break
                    self.assertTrue(started.is_set())
                    self.assertTrue(agent.overview()["fills"])
                    refresh.assert_not_called()
                    release.set()
                    for _ in range(100):
                        await sleep(.05)
                        status = agent.overview()
                        if status["fills"] and len(status["updates"]) == 6:
                            break
                    await sleep(.1)
                    self.assertEqual(len(status["fills"]), 1)
                    self.assertEqual({u["job"] for u in status["updates"]},{"forecast","risk","radar","short","model","minute"})
                    short.assert_called_once()
                    minute.assert_called_once()
                    refresh.assert_called_once()
                    model.assert_called_once()
                    radar.assert_called_once()
                finally:
                    release.set()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(test_loop())

    def test_non_finite_model_result_is_not_executed(self):
        with patch.object(agent,"model",return_value=dict(
                summary="invalid",guard={"peak":float("nan")},orders=[])), self.assertLogs(agent.LOG, level="ERROR"):
            self.assertEqual(self.scan(job="model")["state"], "error")
        self.assertFalse(agent.overview()["fills"])

    def test_account_and_api_consent(self):
        from backend.app import app
        client = TestClient(app)  # no lifespan or production scheduler
        self.addCleanup(client.close)
        url = "/api/paper/intraday"
        self.assertEqual(client.get(url).status_code, 200)
        body = dict(account_id=1, revision="", mode="auto")
        self.assertEqual(client.post(url+"/start", json=body).status_code, 400)
        body["acknowledge_auto"] = True
        self.assertEqual(client.post(url+"/start", json=body, headers={"Origin":"https://other.test"}).status_code, 403)
        self.assertEqual(client.post(url+"/start", json={**body,"account_id":999}).status_code, 409)
        self.assertEqual(client.post(url+"/start", json={**body, "pool_id":"untrusted"}).status_code, 422)
        status = client.post(url+"/start", json={**body, "pool_id":"mixed_all"}).json()
        self.assertTrue(status["active"])
        self.assertEqual(status["config"]["pool_id"], "mixed_all")
        self.assertFalse(client.post(url+"/stop").json()["active"])

    def test_radar_and_auction(self):
        with patch("backend.quant_universe.get_pool_symbols",return_value=[]), \
             patch.object(board_service, "_catalog", return_value={"boards":{
                 "x":{"members":["sh600519","sz000001"],"kind":"行业","name":"测试行业"}}}):
            data = market.radar([KEY,OTHER], agent.now)
            self.assertIn("测试行业", data["notes"][0])
            self.quote.update(price=9.1,amount=2e4)
            result = market.radar([KEY,OTHER], agent.now, data)
            self.assertEqual(result["alerts"], 2)
            self.at = self.at.replace(hour=9,minute=26)
            self.quote.update(quoted_at=self.at.isoformat())
            self.assertIn("跳空", market.radar([KEY], agent.now, auction=True)["notes"][0])

    def test_mixed_pool_and_reference_levels(self):
        cfg = agent.configure(1, "advice", 6, 30, "", "mixed_all")
        with patch.object(agent, "model", return_value=dict(summary="ok")) as model:
            agent.tick(cfg, "model", agent.schedule(self.at)["model"])
            model.assert_called_once_with(1, self.at, "mixed_all")
        self.assertEqual(agent.overview()["next_model"], "10:15")
        self.assertEqual(agent.next_model(self.at.replace(hour=12)), "13:00")
        self.assertIsNone(agent.next_model(self.at.replace(hour=14, minute=51)))

    def test_turnover_watch_is_not_an_order(self):
        etf = "XSHG:510300"
        with patch("backend.quant_universe.get_pool_symbols",return_value=[KEY,etf]), \
             patch.object(board_service, "_catalog", return_value={"boards":{"a":{"kind":"概念"}}}):
            result = market.radar([], agent.now)
        self.assertNotIn("orders", result)
        self.assertEqual([x["etf"] for x in result["ideas"]["cards"]], [False, True])

    def test_short_fill_checks_cash_again_at_new_ask(self):
        import json
        self.at = self.at.replace(hour=9,minute=45)
        self.quote.update(price=10., ask=10.04, bid=10., previous=10.,
                          ask_qty=6000, quoted_at=self.at.isoformat())
        cfg = agent.configure(1,"auto",6,30,agent.overview()["config"]["revision"])
        guard = dict(date=DAY,last_order=None,groups={KEY:"行业"},peak=1000000.,
                     settings={},drawdown_pct=0.,target_pct=70.)
        self.enterContext(patch("backend.short_route.verified_record",
                          return_value=dict(version="v",summary=dict(ready=["测试"]))))
        for qty,cap in [(1000,10030.),(5000,60000.),(1000,None)]:
            order = dict(symbol=KEY,side="buy",qty=qty,ref_price=10.,short_version="v",
                         short_strategy="p24:测试",short_cash_limit=cap)
            ticket = dict(quote=self.quote,config=cfg,run_id=1,order=order)
            row = dict(job="model",result=json.dumps(dict(orders=[order])))
            with patch.object(agent,"_check_run",return_value=row), self.assertRaisesRegex(ValueError,"短线含费"):
                paper.place_paper_order(1,KEY,"buy",qty,price=10.04,name="测试",source="auto_quant",
                                        portfolio_guard=guard,intraday_ticket=ticket)
        self.assertFalse(agent._positions(1))
        self.assertFalse(agent.overview()["fills"])

    def test_quant_buy_and_gate(self):
        import time
        self.enterContext(patch("backend.sentiment_service._recent_trade_date_str",return_value=DAY))
        self.enterContext(patch("backend.sentiment_service.sentiment_is_fresh",return_value=True))
        self.enterContext(patch("backend.sentiment_service.ensure_fresh_sentiment", return_value=(
            dict(trade_date=DAY, cycle_stage="修复启动", sentiment_score=50), False, "cache")))
        self.enterContext(patch("backend.evolution_hub.get_meta_alpha_trade_gate",
                                return_value={"active":False, "symbol_signals":{}}))
        self.enterContext(patch("backend.fundamentals_store.load_fundamentals_df", return_value=pd.DataFrame([
            dict(symbol=KEY, updated_ts=time.time(), source="test", industry="同行业", has_risk_flag=False)])))
        validation = dict(grade="C", passed=False, reasons=["留出验证未通过"])
        pick = dict(canonical_key=KEY, name="测试", last_close=10, last_date=DAY, rank=1,
                    score=0.8, ret_5d_pct=1, ann_vol_20d_pct=15.)
        screen = dict(as_of_date=DAY, model_type="prism_moe", pool_id="ashare_core",
                      market_risk=dict(regime="choppy_neutral", ann_vol_pct=15., above_ma20_pct=50.),
                      top_picks=[pick], all_ranks={KEY:dict(rank=1, score=.8)}, sync_errors_count=0,
                      stale_symbols=[], backtest={"validation_gate":validation})
        self.enterContext(patch("backend.backtest_engine.run_multi_factor_screener",return_value=screen))
        self.quote.update(price=10,ask=10,bid=9.99)
        blocked = self.scan(job="model")
        self.assertFalse(blocked["orders"])
        self.assertEqual(blocked["state"], "observed", blocked)
        ideas = blocked["ideas"]
        self.assertEqual(ideas["cards"][0]["symbol"], KEY)
        self.assertTrue(ideas["reasons"])
        self.assertNotIn("qty", ideas["cards"][0])
        self.assertFalse(agent.overview()["fills"])
        self.assertFalse(agent.overview(guide=True)["desk"]["signals"])
        self.assertIn("留出验证未通过", blocked["notes"])
        validation.update(grade="B", passed=False, reasons=["拦截"])
        self.assertFalse(self.scan(job="model")["orders"])
        validation.update(passed=True,reasons=[])
        row = self.scan(job="model")
        self.assertEqual(row["state"], "filled", row)
        self.assertEqual(agent.overview()["fills"][0]["side"], "buy")
        report = agent.overview(guide=True)
        signal, = report["desk"]["signals"]
        self.assertEqual(signal["side"], "buy")
        self.assertEqual(signal["amount"], -report["fills"][0]["net_amount"])
        self.assertEqual(signal["stop"], row["orders"][0]["stop_loss_price"])
        self.assertFalse(report["desk"]["positions"][0]["available"])
        self.assertEqual(row["ideas"]["cards"][0]["stop"], row["orders"][0]["stop_loss_price"])
        self.assertEqual(row["ideas"]["cards"][0]["target"], row["orders"][0]["take_profit_price"])
        self.assertGreater(agent._positions(1)[0]["locked_today_qty"], 0)
        snapshot = paper.get_account_snapshot(1)
        self.assertIn("prism_moe", str(snapshot["performance"]["sources"]))
        self.assertNotIn("unlinked", str(snapshot["performance"]["sources"]))
        self.assertEqual(snapshot["recent_rebalances"][0]["executed"], 1)
        self.assertTrue(snapshot["recent_rebalances"][1]["dry_run"])

    def test_reference_only_after_gate_and_recheck(self):
        self.hold()
        row = self.scan("confirm")
        report = agent.overview(guide=True)
        signal, = report["desk"]["signals"]
        self.assertEqual((signal["qty"],signal["price"],signal["side"]),(1000,8.8,"sell"))
        self.assertLess(signal["amount"],8800)
        self.assertEqual(signal["seconds"],45)
        self.assertFalse(report["fills"])
        self.assertIsNone(signal["filled"])
        self.quote.update(bid=8.2)
        self.assertIn("偏离",agent.overview(guide=True)["desk"]["wait"][0])
        self.quote.update(bid=8.8, bid_qty=100)
        self.assertIn("可见数量",agent.overview(guide=True)["desk"]["wait"][0])
        self.quote.update(bid_qty=2000)
        self.at += timedelta(seconds=46)
        self.assertFalse(agent.overview(guide=True)["desk"]["signals"])
        self.at += timedelta(seconds=45)
        self.quote.update(quoted_at=self.at.isoformat())
        self.assertFalse(agent.overview(guide=True)["desk"]["signals"])
        self.assertFalse(agent.overview()["fills"])

    def test_reference_etf_filled_and_closed(self):
        self.hold("XSHG:510300")
        self.scan()
        report = agent.overview(guide=True)
        signal, = report["desk"]["signals"]
        self.assertTrue(signal["etf"])
        self.assertEqual(signal["filled"],report["fills"][0]["order_id"])
        self.assertEqual(signal["amount"],report["fills"][0]["net_amount"])
        self.assertFalse(report["desk"]["positions"])
        self.at = self.at.replace(hour=15)
        self.feed.reset_mock()
        desk = agent.overview(guide=True)["desk"]
        self.assertFalse(desk["signals"])
        self.assertEqual(desk["next_scan"],"12-18 09:30")
        self.feed.assert_not_called()

    def test_reference_switch_or_pause_invalidates_quote(self):
        self.hold()
        self.scan("advice")
        self.assertTrue(agent.overview(guide=True)["desk"]["signals"])
        self.feed.side_effect = lambda keys: agent.stop() and {KEY:self.quote}
        self.assertNotIn("desk",agent.overview(guide=True))
        self.assertFalse(agent.overview()["fills"])

    def test_mixed_etf_cards_only_use_current_picks(self):
        plan = dict(execution_gate={"allow_buy":False, "reasons":["组合未通过"]},
                    portfolio_risk={"skipped":[]}, intraday_guard={"settings":{"default_stop_loss_pct":8}},
                    buy_plan=[], snapshot=paper.get_account_snapshot(1), anti_chase_skipped=[], meta_gate_skipped=[],
                    intraday_picks=[dict(canonical_key="XSHG:510300", last_date=DAY, last_close=4, rank=1),
                                    dict(canonical_key=KEY, last_date=DAY, last_close=10, rank=2),
                                    dict(canonical_key=OTHER, last_date="2026-12-16", last_close=10, rank=3)])
        cards = market.model_ideas(plan, self.at)["cards"]
        self.assertEqual(len(cards), 2)
        self.assertEqual((cards[0]["stop"],cards[0]["target"]), (3.8,4.4))
        self.assertEqual((cards[1]["stop"],cards[1]["target"]), (9.2,11.5))
