"""P16 lifecycle tests. All state lives in a temporary folder, all external effects stubbed."""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import patch

from backend import full_evolution as full, evolution_steps as jobs, system_ops as ops
from backend import meta_alpha, review_db, research_session
from backend.trading_calendar import CST


class EvolutionTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = root / "test.db"
        self.path = db
        self.enterContext(patch.multiple(ops, DATA_DIR=root, DB_PATH=db, init_db=lambda:None))
        with closing(sqlite3.connect(db)) as c:
            c.execute("CREATE TABLE app_meta(key TEXT PRIMARY KEY,value TEXT)")
            c.execute("CREATE TABLE paper_positions(account_id INTEGER, canonical_key TEXT, total_qty INTEGER)")
        self.now = datetime(2026, 12, 16, 15, 15, tzinfo=CST)
        self.clock = self.enterContext(patch.object(ops, "datetime"))
        self.clock.now.return_value = self.now
        self.presence = self.enterContext(patch.object(research_session, "present", return_value=True))
        self.memory = self.enterContext(patch.object(research_session, "available_mb", return_value=2000))
        self.watch = self.enterContext(patch.object(full, "_watchlist", return_value=["XSHG:600519"]))
        self.effects = []
        self.fail = set()
        self.real = jobs.perform
        self.work = self.enterContext(patch.object(jobs, "perform", side_effect=self.perform))
        self.saved = dict(interface_only=True, enabled=True, tasks=dict.fromkeys(ops.TASK_KEYS, True))
        self.saved["tasks"]["monitor_scan"] = False
        ops._write_meta_json("scheduler_config", self.saved)

    def perform(self, key, day, opts, summaries):
        self.effects.append(key)
        if key in self.fail:
            raise ValueError("test error")
        return dict(action="ok", limits_reconciled=True, day=day, decision="candidate")

    def run_at(self, minute=0, scheduled=False):
        self.clock.now.return_value = self.now + timedelta(minutes=minute)
        return ops.run_after_close_pipeline(trigger="scheduled" if scheduled else "manual",
                                            full=not scheduled)["result"]

    def test_in_app_migration_no_paid_or_orders_and_dedup(self):
        self.assertTrue(ops.get_scheduler_config()["full_evolution"])
        result = self.run_at(scheduled=True)
        self.assertEqual(result["fail_count"], 0)
        self.assertTrue({"events","global","sentiment","attribution","daily_evolution","screen",
                         "conditions","kronos","meta_predict","preview","shadow_forward","auto_backup"}
                        <= set(self.effects))
        self.assertFalse({"analysis","reflection","paper_execute","monitor_scan"} & set(self.effects))
        self.assertEqual(full.report("2026-12-16")["ok_count"], len(self.effects))
        self.effects.clear()
        self.run_at(5, True)
        again = self.run_at(10)
        self.assertEqual(self.effects, [])
        self.assertEqual(again["reused_count"], len(result["steps"]))
        self.watch.return_value.append("XSHE:000001")
        self.run_at(15)
        self.assertEqual(self.effects, ["kronos","meta_predict","preview"])

    def test_lean_mode_skips_retired_research_and_can_be_undone(self):
        cfg = ops.get_scheduler_config()
        everything = full.plan(cfg)
        self.assertFalse(cfg["evolution_options"]["lean"])
        account = [{"id": 1}]
        with patch.object(ops, "list_paper_accounts", return_value=account), self.assertRaisesRegex(ValueError, "精简模式"):
            ops.save_scheduler_config({"enabled": True, "evolution_options": {"lean": True, "paper_execute": True, "account_id": 1}})
        self.assertFalse(ops.get_scheduler_config()["evolution_options"]["lean"])
        ops.save_scheduler_config({"enabled": True, "evolution_options": {"lean": True}})
        result = self.run_at(scheduled=True)
        self.assertEqual(result["fail_count"], 0)
        self.assertEqual(set(everything) - set(self.effects), full.RETIRED)
        self.assertTrue({"settle_review", "screen", "kronos", "meta_predict", "preview", "auto_backup"} <= set(self.effects))
        self.effects.clear()
        self.run_at(5, True)
        self.assertEqual(self.effects, [])
        self.fail.add("market_quality")
        ops._write_meta_json("p16:2026-12-16", {})
        blocked = self.run_at(6)
        self.assertEqual(blocked["steps"]["settle_review"]["blocked_by"], ["market_quality"])
        self.fail.clear()
        ops.save_scheduler_config({"enabled": True, "evolution_options": {"lean": False}})
        self.effects.clear()
        self.run_at(10)
        self.assertTrue(full.RETIRED <= set(self.effects))

    def test_coverage_repair_only_missing_jobs(self):
        from backend import autonomy, pipeline_audit
        day = "2026-12-16"
        self.run_at(scheduled=True)
        self.effects.clear()
        cfg = ops.get_scheduler_config()
        self.assertFalse(pipeline_audit.due(cfg,self.now))
        self.watch.return_value.append("XSHG:512800")
        self.assertTrue(pipeline_audit.due(cfg,self.now))
        cfg["evolution_options"].update(analysis=True,paper_execute=True,account_id=1)
        result = full.run(cfg,"scheduled")["result"]
        self.assertEqual(self.effects,["kronos","meta_predict","preview"])
        self.assertIn("XSHG:512800",result["targets"])
        self.assertFalse(autonomy.needs_update(day))
        picks = [dict(canonical_key=str(n)) for n in range(6)]
        self.assertEqual(autonomy.targets(["1","9"],dict(picks=picks)),list("012349"))

    def test_p22_repair_only_adds_paired_research(self):
        from backend import autonomy
        day = str(self.now.date())
        self.run_at(scheduled=True)
        old = full.report(day)
        old.pop("p22")
        old["selected"].remove("profit_research")
        old["ledger"].pop("profit_research")
        old["steps"].pop("profit_research")
        ops._write_meta_json("p16:"+day,old)
        self.assertTrue(autonomy.needs_update(day))
        self.effects.clear()
        self.run_at(5,scheduled=True)
        self.assertEqual(self.effects,["profit_research"])
        self.assertFalse(autonomy.needs_update(day))

    def test_p27_repair_only_adds_precision_research(self):
        from backend import autonomy
        day = str(self.now.date())
        self.run_at(scheduled=True)
        old = full.report(day)
        old.pop("p27")
        old["selected"].remove("precision_research")
        old["ledger"].pop("precision_research")
        old["steps"].pop("precision_research")
        ops._write_meta_json("p16:"+day,old)
        self.assertTrue(autonomy.needs_update(day))
        self.effects.clear()
        self.run_at(5,scheduled=True)
        self.assertEqual(self.effects,["precision_research"])
        self.assertFalse(autonomy.needs_update(day))

    def test_p26_repair_only_adds_replay_research(self):
        from backend import autonomy
        day = str(self.now.date())
        self.run_at(scheduled=True)
        old = full.report(day)
        old.pop("p26")
        old["selected"].remove("replay_research")
        old["ledger"].pop("replay_research")
        old["steps"].pop("replay_research")
        ops._write_meta_json("p16:"+day,old)
        self.assertTrue(autonomy.needs_update(day))
        self.effects.clear()
        self.run_at(5,scheduled=True)
        self.assertEqual(self.effects,["replay_research"])
        self.assertFalse(autonomy.needs_update(day))

    def test_p25_repair_only_adds_minute_research(self):
        from backend import autonomy
        day = str(self.now.date())
        self.run_at(scheduled=True)
        old = full.report(day)
        old.pop("p25")
        old["selected"].remove("minute_research")
        old["ledger"].pop("minute_research")
        old["steps"].pop("minute_research")
        ops._write_meta_json("p16:"+day,old)
        self.assertTrue(autonomy.needs_update(day))
        self.effects.clear()
        self.run_at(5,scheduled=True)
        self.assertEqual(self.effects,["minute_research"])
        self.assertFalse(autonomy.needs_update(day))

    def test_p24_repair_only_adds_short_research(self):
        from backend import autonomy
        day = str(self.now.date())
        self.run_at(scheduled=True)
        old = full.report(day)
        old.pop("p24")
        old["selected"].remove("short_research")
        old["ledger"].pop("short_research")
        old["steps"].pop("short_research")
        ops._write_meta_json("p16:"+day,old)
        self.assertTrue(autonomy.needs_update(day))
        self.effects.clear()
        self.run_at(5,scheduled=True)
        self.assertEqual(self.effects,["short_research"])
        self.assertFalse(autonomy.needs_update(day))

    def test_p23_repair_only_adds_expert_research(self):
        from backend import autonomy
        day = str(self.now.date())
        self.run_at(scheduled=True)
        old = full.report(day)
        old.pop("p23")
        old["selected"].remove("expert_research")
        old["ledger"].pop("expert_research")
        old["steps"].pop("expert_research")
        ops._write_meta_json("p16:"+day,old)
        self.assertTrue(autonomy.needs_update(day))
        self.effects.clear()
        self.run_at(5,scheduled=True)
        self.assertEqual(self.effects,["expert_research"])
        self.assertFalse(autonomy.needs_update(day))

    def test_upgrade_only_rebuilds_diagnostics_and_shadow(self):
        from backend import autonomy
        day = "2026-12-16"
        self.run_at(scheduled=True)
        old = full.report(day)
        old.pop("p20")
        old.pop("p21")
        old["selected"].remove("daily_diagnostics")
        old["ledger"].pop("daily_diagnostics")
        old["steps"].pop("daily_diagnostics")
        old["selected"].remove("adaptive_forward")
        old["ledger"].pop("adaptive_forward")
        old["steps"].pop("adaptive_forward")
        ops._write_meta_json("p16:"+day,old)
        self.assertTrue(autonomy.needs_update(day))
        self.effects.clear()
        self.run_at(5,scheduled=True)
        self.assertEqual(self.effects,["weekly_validation","adaptive_forward","daily_diagnostics"])
        self.assertFalse(autonomy.needs_update(day))

    def test_ai_precharge_survives_retries_and_blocks_unselected_features(self):
        from backend import autonomy as a
        day = str(datetime.now(CST).date())
        o = dict(ai_limit=1,ai_units=4000,ai_research=True)
        with a.ai_scope(day,o,"reflection"), self.assertRaises(ValueError):
            a.bounded({})
        with a.ai_scope(day,o,"daily_evolution"):
            with self.assertRaises(ValueError):
                a.bounded({"text":"字"*1000})
            self.assertEqual(a.bounded({})["max_tokens"],3072)
        with a.ai_scope(day,o,"daily_evolution"), self.assertRaises(ValueError):
            a.bounded({})
        self.assertEqual(a.budget(day)["calls"],1)
        self.assertEqual(a.bounded({}),{})

    def test_memory_release_after_heavy_work_only(self):
        with patch.object(research_session,"_reclaim_idle_memory") as trim:
            research_session.release_after_research()
            trim.assert_not_called()
            self.memory.return_value = 800
            research_session.release_after_research()
            trim.assert_called_once()

    def test_ai_can_only_choose_existing_hypotheses(self):
        import asyncio
        from backend import rd_agent_service as rd
        with patch.object(rd,"_call_deepseek") as api:
            api.return_value = {"name":"invalid","code":"arbitrary"}
            with self.assertRaises(ValueError):
                asyncio.run(rd._daily_proposal([],"key","test",""))
            pick = next(rd._hypotheses([]))
            api.return_value = {"name":pick["name"],"code":"arbitrary"}
            self.assertEqual(asyncio.run(rd._daily_proposal([],"key","test","")),pick)

    def test_freeze_research_once_per_week(self):
        from backend import autonomy as a
        day = str(datetime.now(CST).date())
        rolling = dict(asof=day,winner=None,qualified=False)
        fusion = dict(asof=day,dates=650,size=60,delta={},rows=[dict(id="ensemble",grade="C",passed=False,gate=dict(holdout_passed=True))])
        with patch("backend.research_history.load_history",return_value={}) as load, \
                patch("backend.strategy_lab.run_comparison",return_value=rolling), \
                patch("backend.ensemble_lab.run_experiment",return_value=fusion):
            diagnosis = a.weekly(day)
            self.assertFalse(diagnosis["qualified"])
            self.assertIn("未进入留出",diagnosis["selection"])
            self.assertEqual(diagnosis["hold"],"通过")
            self.assertTrue(a.weekly(day)["research_only"])
            load.assert_called_once()

    def test_new_hypotheses_safe_and_unique(self):
        import pandas as pd
        from backend import rd_agent_service as rd, factor_engine as engine
        proposals = list(rd._hypotheses([]))
        self.assertGreater(len(proposals),365)
        self.assertEqual(len({p["code"] for p in proposals}),len(proposals))
        self.assertEqual(list(rd._hypotheses(proposals)),[])
        frame = pd.DataFrame({k:range(1,151) for k in ("open","high","low","close","volume","amount")})
        for p in proposals[:24]:
            engine.validate_factor_ast(p["code"])
            self.assertEqual(len(engine.execute_factor_safe(p["code"],frame)),len(frame))

    def test_extended_recovery_and_no_false_completion(self):
        self.fail.add("market_quality")
        for minute in (0,5,20):
            result = self.run_at(minute, True)
            self.assertEqual(result["steps"]["daily_evolution"]["blocked_by"], ["attribution"])
            self.assertTrue(result["retry_at"])
            self.assertIsNone(ops.get_scheduler_config()["last_run_date"])
        self.assertNotIn("kronos", self.effects)
        self.assertEqual(self.effects.count("sentiment"), 1)
        self.run_at(49, True)
        self.assertEqual(self.effects.count("market_quality"), 3)
        self.fail.clear()
        done = self.run_at(50, True)
        self.assertEqual(done["fail_count"], 0)
        self.assertEqual(self.effects.count("market_quality"), 4)
        self.assertEqual(self.effects.count("events"), 1)
        self.assertEqual(ops.get_scheduler_config()["last_run_date"], "2026-12-16")

    def test_pause_then_resume_after_restart(self):
        def close(*args):
            self.presence.return_value = False
            return self.perform(*args)
        self.work.side_effect = close
        self.assertTrue(self.run_at(0)["paused"])
        self.assertEqual(self.effects, ["market_quality"])
        self.work.side_effect = self.perform
        self.presence.return_value = True
        result = self.run_at(1, True)
        self.assertTrue(result["resumed"])
        self.assertEqual(self.effects.count("market_quality"), 1)
        self.assertEqual(result["fail_count"], 0)

    def test_memory_recovery_measures_again_and_skips_busy_predictor(self):
        from backend.kronos_service import KronosService
        service = KronosService()
        from unittest.mock import Mock
        predictor = service._predictor = Mock()
        with service._lock:
            self.assertFalse(service.release_idle())
            self.assertTrue(service.is_loaded)
        self.assertTrue(service.release_idle())
        self.assertFalse(service.is_loaded)
        predictor.close.assert_called_once()
        with patch.object(research_session, "_reclaim_idle_memory") as trim:
            self.memory.side_effect = [300, 1200, 300, 500, 300]
            research_session.check_memory("preview", after_close=True)
            with self.assertRaises(RuntimeError):
                research_session.check_memory("screen", after_close=True)
            with self.assertRaises(RuntimeError):
                research_session.check_memory("screen")
            self.assertEqual(trim.call_count, 2)

    def test_trading_hours_memory_and_lock(self):
        self.enterContext(patch.object(research_session, "_reclaim_idle_memory"))
        with self.assertRaises(ValueError):
            self.run_at(-7)
        self.presence.return_value = False
        with self.assertRaises(ValueError):
            self.run_at()
        self.presence.return_value = True
        with ops._exclusive_pipeline(), self.assertRaises(RuntimeError):
            self.run_at()
        self.assertFalse(self.effects)
        self.memory.return_value = 12
        self.assertIn("内存", self.run_at()["steps"]["kronos"]["error"])
        self.memory.return_value = 2048
        self.assertEqual(self.run_at(5, True)["fail_count"], 0)
        self.assertEqual(self.effects.count("kronos"), 1)

    def test_uncertain_order_survives_process_crash_and_option_toggle(self):
        with patch.object(ops, "list_paper_accounts", return_value=[{"id":7}]):
            with self.assertRaises(ValueError):
                ops.save_scheduler_config(dict(evolution_options={"paper_execute":True}))
            ops.save_scheduler_config(dict(evolution_options={"paper_execute":True,"account_id":7}))
            def crash(*args):
                result = self.perform(*args)
                if args[0] == "paper_execute":
                    raise SystemExit()
                return result
            self.work.side_effect = crash
            with self.assertRaises(SystemExit):
                self.run_at()
            self.work.side_effect = self.perform
            result = self.run_at(1, True)
            self.assertTrue(result["steps"]["paper_execute"]["exhausted"])
            for enabled in (False, True):
                ops.save_scheduler_config(dict(evolution_options={"paper_execute":enabled}))
                self.run_at(2)
            self.assertEqual(self.effects.count("paper_execute"), 1)

    def test_paid_failure_never_repeated(self):
        ops.save_scheduler_config(dict(evolution_options={"analysis": True,"reflection":True}))
        self.fail.add("analysis")
        first = self.run_at()
        self.assertTrue(first["steps"]["analysis"]["exhausted"])
        self.assertIsNone(first["retry_at"])
        self.run_at(5)
        self.assertEqual(self.effects.count("analysis"), 1)
        self.assertEqual(self.effects.count("reflection"), 1)

    def test_news_local_by_default_and_never_uses_key(self):
        with patch.object(meta_alpha,"auto_fetch_meta_events",return_value=dict(
                fetched_headlines=4,added_count=1)) as events:
            self.real("events","2026-12-16",full.OPTIONS,{})
            events.assert_called_once_with(use_ai=False)

    def test_kronos_only_missing_symbols_and_never_overwrites(self):
        stocks = [dict(canonical_key=x) for x in ("A","B")]
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE predictions(symbol,horizon_days,source_engine,base_date)")
            c.executemany("INSERT INTO predictions VALUES(?,?,'Kronos-GPU','2026-12-16')",
                          [("A",i) for i in jobs.HORIZONS] + [("B",1)])
        def predict(**kwargs):
            self.assertEqual(kwargs["symbols"], ["B"])
            self.assertFalse(kwargs["overwrite"])
            self.assertEqual(kwargs["required_base_date"], "2026-12-16")
            with closing(sqlite3.connect(self.path)) as c, c:
                c.executemany("INSERT INTO predictions VALUES('B',?,'Kronos-GPU','2026-12-16')",
                              [(h,) for h in (2,3,5)])
            return {"errors":[]}
        with patch.object(review_db,"list_watchlist",return_value=stocks), patch(
                "backend.kronos_service.kronos_service.batch_forecast_watchlist",side_effect=predict) as batch:
            self.assertEqual(jobs.kronos("2026-12-16")["locked"],3)
            self.assertEqual(jobs.kronos("2026-12-16")["locked"],0)
            batch.assert_called_once()

    def test_early_or_stale_quote_not_locked(self):
        from backend.kronos_service import kronos_service
        sample=dict(base_date="2026-12-15",name="x",symbol="600519",fallback_bar=False)
        with patch.object(kronos_service,"forecast_multi_horizon",return_value=sample), patch.object(
                review_db,"record_prediction") as record:
            r=kronos_service.batch_forecast_watchlist(symbols=["600519"],required_base_date="2026-12-16")
            self.assertIn("未对齐",r["errors"][0]["error"])
            record.assert_not_called()

    def test_no_repeat_existing_paper_audit(self):
        with patch.object(ops,"list_paper_accounts",return_value=[{"id":1}]), patch.object(
                jobs,"_rows",return_value=[(22,)]),patch("backend.paper_trading.run_auto_quant_rebalance") as run:
            self.assertIn("未重复",jobs._paper("2026-12-16",{"account_id":1},True)["action"])
            run.assert_not_called()

    def test_previous_p15_configuration_remains_custom_for_partial_schedules(self):
        self.saved["tasks"]["strategy_comparison"] = False
        ops._write_meta_json("scheduler_config", self.saved)
        self.assertFalse(ops.get_scheduler_config()["full_evolution"])
        with self.assertRaises(ValueError):
            ops.save_scheduler_config(dict(full_evolution=True, run_time="10:00"))
        cfg = ops.save_scheduler_config(dict(full_evolution=True, interface_only=False, weekdays_only=False))
        self.assertTrue(cfg["weekdays_only"] and cfg["interface_only"])

    def test_simulated_account_is_preview_only_by_default(self):
        response = dict(data_freshness_ok=True, mtm_refreshed=True, executed_orders=[], buy_plan=[],
                        sell_plan=[], no_trade_reasons=["风控"], audit_id=12)
        with patch.object(ops,"list_paper_accounts",return_value=[{"id":1}]), patch(
                "backend.paper_trading.run_auto_quant_rebalance",return_value=response) as rebalance:
            value = self.real("preview", "2026-12-16", full.OPTIONS, {})
            self.assertTrue(rebalance.call_args.kwargs["dry_run"])
            self.assertEqual(value["orders"], 0)
            self.assertIn("风控",value["action"])

    def test_guard_against_invalid_ai_answer_and_duplicate_analysis(self):
        picks=[dict(canonical_key="A", name="sample", last_close=35.12)]
        with patch.object(jobs,"_rows",return_value=[]), patch.object(
                jobs,"datetime",self.clock),patch("backend.rd_agent_service._read_deepseek_key",return_value="test"), patch(
                "backend.rd_agent_service._call_deepseek",return_value={}) as ai, patch.object(
                review_db,"record_prediction") as record:
            with self.assertRaises(ValueError):
                jobs._analysis("2026-12-16",picks)
            record.assert_not_called()
            ai.return_value={"A":{"direction":"neutral","rationale":"test"}}
            jobs._analysis("2026-12-16",picks)
            self.assertFalse(record.call_args.args[0]["overwrite"])
            self.assertEqual(record.call_args.args[0]["source_engine"],"P16-DeepSeek")
            with patch.object(jobs,"_rows",return_value=[("A",)]):
                jobs._analysis("2026-12-16",picks)
            self.assertEqual(ai.call_count,2)

    def test_http_full_run_report_and_cross_site_guard(self):
        from fastapi.testclient import TestClient
        from backend.app import app
        client = TestClient(app)
        self.addCleanup(client.close)
        url = "/api/system/scheduler/run-now"
        self.assertEqual(client.post(url, json={"full":True}, headers={"origin":"https://elsewhere.invalid"}).status_code,403)
        self.assertFalse(self.effects)
        r = client.post(url, json={"full":True})
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json()["result"]["fail_count"],0)
        value=client.get("/api/system/evolution-report?day=2026-12-16").json()
        self.assertEqual(value["report"]["ok_count"],len(value["plan"]))
        self.assertNotIn("ledger",value["report"])
        self.assertFalse(value["active"])

    def test_daily_work_in_p16_does_not_run_meta_twice(self):
        from backend import rd_agent_service as rd, evolution_hub as hub
        with patch.object(rd, "datetime", self.clock), patch.object(
                rd,"load_pool_frames",return_value=({}, {}, [])),patch.object(rd,"_check_pool"),patch.object(
                hub,"audit_active_factors_rolling_ic",return_value=dict(audited=9,items=[],hibernated=[])), patch.object(
                hub,"refresh_statistical_rules"),patch.object(rd,"list_factors",return_value=[
                    dict(daily_key="2026-12-16/ashare_core/5")]),patch.object(
                meta_alpha,"run_meta_predict_watchlist",side_effect=AssertionError) as meta:
            daily = self.real("daily_evolution","2026-12-16",full.OPTIONS,{})
            self.assertEqual(daily["decision"],"skipped")
            meta.assert_not_called()

    def test_no_cross_day_retry(self):
        self.fail.add("global")
        result = self.run_at(523)
        self.assertIsNone(result["retry_at"])
        self.assertFalse(result["steps"]["meta_predict"]["ok"])
        self.assertTrue(result["steps"]["daily_evolution"]["ok"])

    def test_all_default_adapters_and_repeat_click(self):
        # Only stub the boundary services. The actual pipeline, adapters,
        # persistence, counters and dependency graph run together.
        self.work.side_effect = self.real
        def service(target, value):
            return self.enterContext(patch("backend."+target, return_value=value))
        day="2026-12-16"
        service("market_quality.scheduled", dict(day=day,size=60,confirmed=60,single=0,blocked=0))
        events=service("meta_alpha.auto_fetch_meta_events", dict(fetched_headlines=11,added_count=2))
        service("meta_alpha._compute_global_macro_signal", (0.1,dict(missing=[])))
        service("sentiment_service.ensure_fresh_sentiment", (dict(cycle_stage="复苏"),True,""))
        service("sentiment_service.sentiment_is_fresh", True)
        service("system_ops.settle_due_predictions",dict(settled_count=5,skipped_count=0))
        service("system_ops.evolve_meta_weights",dict(evolved_count=3,unresolved_count=0))
        service("evolution_hub.refresh_statistical_rules",[])
        service("evolution_hub.analyze_paper_trade_attribution",dict(closed_count=0))
        service("evolution_hub.get_kronos_calibrator",dict(active=False))
        service("rd_agent_service.run_daily_research",dict(decision="rejected",hibernated=0))
        service("backtest_engine.run_multi_factor_screener",dict(as_of_date=day,sync_errors_count=0,
            pool_size=20,stale_symbols=[],backtest={},top_picks=[dict(canonical_key="A",name="Test",
            score=.5,last_close=5,top_drivers=["test"])]))
        service("condition_screener.run_condition_screen",dict(scanned_count=1,as_of_date=day,items=[]))
        service("evolution_steps.kronos",dict(total=4,locked=4))
        predict=service("meta_alpha.run_meta_predict_watchlist",dict(failed_count=0,created_count=1,skipped_count=0))
        service("system_ops._run_paper_mtm_all",dict(stale_count=0,accounts=1,risk_alerts=0))
        service("system_ops.list_paper_accounts",[dict(id=1)])
        preview=service("paper_trading.run_auto_quant_rebalance",dict(data_freshness_ok=True,
            mtm_refreshed=True,executed_orders=[],buy_plan=[],sell_plan=[],no_trade_reasons=[],audit_id=11))
        service("strategy_lab.scheduled_comparison",dict(action="hold"))
        service("operations.daily",dict(action="daily"))
        service("adaptive_lab.run",dict(action="frozen"))
        service("autonomy.weekly",dict(action="weekly"))
        service("shadow_lab.run_shadow",dict(action="ok"))
        backup=service("system_ops.create_db_backup",dict(filename="test.db",size_kb=12))
        report=self.run_at()
        self.assertEqual(report["ok_count"],20,report["steps"])
        self.assertEqual(self.run_at(10)["reused_count"],20)
        self.assertTrue(preview.call_args.kwargs["dry_run"])
        self.assertFalse(predict.call_args.kwargs["auto_prereq"])
        self.assertFalse(events.call_args.kwargs["use_ai"])
        backup.assert_called_once()
