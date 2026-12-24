"""Multi-horizon TradingAgents tests. Never touch a live account or an LLM."""
import asyncio
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient
import pandas as pd

from backend import review_db as review, agent_service as agent
from backend.app import app

KEY = "XSHG:600519"
DAY = "2026-12-22"


def card(**changes):
    data = dict(symbol=KEY, base_date=DAY, base_close=100, returns_pct={"1":1.2,"3":-1.0,"5":.1})
    return "全面研判\nQH135 " + json.dumps({**data, **changes})


class AgentReportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(review,"DATA_DIR",root))
        self.enterContext(patch.object(review,"DB_PATH",root/"review.db"))
        self.quality = self.enterContext(patch("backend.market_quality.require_uncontested"))
        self.clock = self.enterContext(patch.object(review,"datetime",wraps=datetime))
        self.clock.now.return_value = datetime.fromisoformat(DAY+"T16:00:00+08:00")
        self.data = dict(symbol=KEY, name="test", base_close=100.,base_date=DAY,report_text=card())
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def post(self, **fields):
        return self.client.post("/api/agent/lock",json={**self.data, **fields})

    def records(self):
        return review.get_review_summary(engine="trading_agents")["records"]

    def test_both_modes_request_one_explicit_card_without_a_write_tool(self):
        for mode in ("quick", "deep"):
            prompts = []
            async def stub(prompt, **kwargs):
                prompts.append(prompt)
                yield agent._sse(dict(type="done",answer=card()))
            with patch("backend.app.stream_trading_agent",stub):
                res = self.client.post("/api/agent/stream",json=dict(symbol=KEY,prompt="研判",mode=mode,
                                       forecast=dict(base_date=DAY,base_close=100)))
            self.assertEqual(res.status_code,200)
            self.assertIn("QH135",prompts[0])
            self.assertIn('"1":A,"3":B,"5":C',prompts[0])
            self.assertIn("禁止调用写入工具",prompts[0])
        self.assertFalse(self.records())

    def test_lock_replay_and_settle_each_horizon(self):
        review.record_prediction(dict(symbol=KEY, name="test", base_date=DAY,base_close=100,
                                      horizon_days=1,source_engine="Kronos-GPU",direction="neutral",rationale="test"))
        first = self.post()
        self.assertEqual(first.status_code,200,first.text)
        items = first.json()["records"]
        self.assertEqual([(x["horizon_days"],x["target_date"]) for x in items],
                         [(1,"2026-12-23"),(3,"2026-12-25"),(5,"2026-12-29")])
        self.assertTrue(self.post().json()["reused"])
        rows = sorted(self.records(),key=lambda x:x["horizon_days"])
        self.assertEqual([r["direction"] for r in rows],["bullish","bearish","neutral"])
        self.assertEqual(len(set(r["batch_key"] for r in rows)),1)
        self.assertEqual(self.post(report_text="new\n"+card()).status_code,409)
        self.assertEqual(self.post(report_text="new\n"+card(),overwrite=True).status_code,200)
        self.assertEqual(len(self.records()),3)
        self.assertEqual(len(review.get_review_summary(engine="kronos")["records"]),1)
        self.assertEqual([x["horizon_days"] for x in review.get_review_summary(engine="trading_agents")["analytics"]["horizon_stats"]],[1,3,5])
        df = pd.DataFrame({"date":[DAY]+[r["target_date"] for r in rows],"close":[100,102,98,100]})
        df.attrs["price_basis"] = "qfq"
        with patch.object(review,"fetch_daily_ohlcv",return_value=(None,"test",df)):
            for h,day in [(1,23),(3,25),(5,29)]:
                self.clock.now.return_value = datetime.fromisoformat(f"2026-12-{day}T16:00:00+08:00")
                review.settle_due_predictions(h,refresh_rules=False)
                self.assertEqual(sum(r["hit"]==1 for r in self.records()),[1,3,5].index(h)+1)

    def test_no_partial_writes(self):
        for report in [card(symbol="XSHE:000001"),card(base_close=101),card(base_date="2026-12-21"),
                       card(returns_pct={"1":1,"3":2,"2":2}),card(returns_pct={"1":True,"3":1,"5":1}),
                       card(returns_pct={"1":1,"3":2,"5":float("nan")}),card()+"\n"+card(),card()[:-1]]:
            self.assertEqual(self.post(report_text=report).status_code,400)
        self.quality.side_effect = [None,None,ValueError("行情冲突")]
        self.assertEqual(self.post().status_code,400)
        self.assertEqual(self.records(),[])
        self.quality.side_effect = None
        self.clock.now.return_value = datetime.fromisoformat("2026-12-30T15:15:00+08:00")
        self.assertEqual(self.post().status_code,400)
        from backend import trading_calendar as tc
        with patch.dict(tc.CLOSURES, {2026: tc.CLOSURES[2026]}, clear=True):
            self.assertEqual(self.post(base_date="2026-12-30",report_text=card(base_date="2026-12-30")).status_code,400)
        self.assertEqual(self.records(),[])

    def test_chart_uses_only_report_returns_and_exact_horizon(self):
        self.assertEqual(self.post().status_code,200)
        self.assertEqual(agent._lookup_locked_ta_prediction(KEY,DAY,4),{})
        self.assertEqual(agent._lookup_locked_ta_prediction(KEY,DAY,3)["expected_return_pct"],-1)
        response = Mock()
        response.json.return_value = {"choices":[{"message":{"content":'{"expected_return_pct":3}'}}]}
        with patch.object(agent,"_read_deepseek_key",return_value="dummy"), patch.object(
                agent.httpx.AsyncClient,"post",new=AsyncMock(return_value=response)):
            out = asyncio.run(agent.extract_ta_forecast(symbol=KEY,name="test",last_date=DAY,
                              last_close=100,report_text=card(),pred_len=5))
        self.assertEqual([out["predicted_bars"][h-1]["close"] for h in (1,3,5)],[101.2,99.,100.1])
        self.assertEqual(out["expected_return_pct"],.1)
