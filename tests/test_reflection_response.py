"""Offline coverage for partial and empty DeepSeek JSON responses."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from backend import evolution_hub as hub


RULE = dict(key="pullback",category="regime_risk",condition="交易量下降",rule="检查流动性",confidence=.7)


def reply(text, finish="stop"):
    response = Mock()
    response.json.return_value = {"choices":[dict(finish_reason=finish, message=dict(content=text))]}
    return response


class ReflectionResponseTests(unittest.TestCase):
    def test_retry_whitespace_once_and_reserve_both_requests(self):
        good = json.dumps(dict(rules=[RULE]))
        client = Mock(post=AsyncMock(side_effect=[reply("    "),reply("```json\n"+good+"\n```")]))
        with patch("backend.autonomy.bounded",side_effect=lambda x:x) as reserve:
            result = asyncio.run(hub._request_reflection(client,"test","deepseek-flash","dummy"))
        self.assertEqual(list(result),["pullback"])
        self.assertEqual(reserve.call_count,2)
        self.assertEqual(client.post.await_count,2)

    def test_unusable_or_mixed_replies_do_not_write_any_rules(self):
        for func in ["analyze_paper_trade_attribution","get_meta_alpha_trade_gate","get_kronos_calibrator"]:
            self.enterContext(patch.object(hub,func,return_value={}))
        self.enterContext(patch.object(hub,"list_evolution_rules",return_value=[]))
        self.enterContext(patch("backend.review_db.get_review_summary",return_value={}))
        self.enterContext(patch("backend.rd_agent_service._read_deepseek_key",return_value="dummy"))
        refresh = self.enterContext(patch.object(hub,"refresh_statistical_rules"))
        save = self.enterContext(patch.object(hub,"_upsert_rule"))
        for bad in [reply(None),reply("   "),reply("not JSON"),reply('{"rules":[]}'),
                    reply(json.dumps(dict(rules=[RULE])),"length"),
                    reply(json.dumps(dict(rules=[RULE,dict(RULE,confidence="invalid",key="second")])))]:
            with patch.object(hub.httpx.AsyncClient,"post",new=AsyncMock(return_value=bad)) as post:
                with self.assertRaisesRegex(ValueError,"已重试 1 次"):
                    asyncio.run(hub.run_llm_reflexion())
                self.assertEqual(post.await_count,2)
        refresh.assert_not_called()
        save.assert_not_called()

    def test_budget_exhaustion_stops_retry(self):
        client = Mock(post=AsyncMock(return_value=reply("")))
        with patch("backend.autonomy.bounded",side_effect=[{},ValueError("超过预算")]):
            with self.assertRaisesRegex(ValueError,"超过预算"):
                asyncio.run(hub._request_reflection(client,"test","deepseek-flash","dummy"))
        self.assertEqual(client.post.await_count,1)
