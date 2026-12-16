import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from backend import agent_service as ag


SAMPLE_REPORT_159050 = (
    "一、核心结论\n" + ("详细分析正文内容。" * 950) + "\n\n"
    "## 标准预测复盘卡\n"
    "| 项目 | 内容 |\n"
    "| --- | --- |\n"
    "| 标的 | 机器人ETF广发 (XSHE:159050) |\n"
    "| 基准日期/现价 | 2026-12-16 收盘 0.877 (+3.30%) |\n"
    "| 预测周期 | T+5 (至 2026-12-23) |\n"
    "| 方向判断 | 震荡偏空 (bearish, 预期 -2%, 上涨概率 0.32) |\n"
    "| 关键区间 | 支撑 0.839/0.830/0.800; 阻力 0.884/0.895; 失效止损 0.900 |\n"
)


class TaExtractTests(unittest.TestCase):
    def test_clip_report_preserves_bottom_review_card(self):
        clipped = ag._clip_report_for_extract(SAMPLE_REPORT_159050, max_chars=4000)
        self.assertIn("标准预测复盘卡", clipped)
        self.assertIn("0.839", clipped)
        self.assertIn("0.900", clipped)

    def test_report_card_fallback_parses_159050_card(self):
        fb = ag._extract_report_card_fallback(SAMPLE_REPORT_159050, last_close=0.877, decimals=3)
        self.assertEqual(fb["direction"], "bearish")
        self.assertEqual(fb["expected_return_pct"], -2.0)
        self.assertEqual(fb["support_price"], 0.839)
        self.assertEqual(fb["resistance_price"], 0.884)
        self.assertEqual(fb["stop_loss_price"], 0.9)

    def test_extract_recovers_from_empty_bars_and_null_levels(self):
        fake_resp = MagicMock()
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "direction": "bearish",
                                "next_day_bias": "冲高后大概率回踩整理，上方0.884压力大",
                                "plain_summary": ["短线超买，谨慎追高"],
                                "expected_return_pct": None,
                                "support_price": None,
                                "resistance_price": None,
                                "stop_loss_price": None,
                                "predicted_bars": [],
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=False)
        fake_client.post = AsyncMock(return_value=fake_resp)

        with patch.object(ag, "_read_deepseek_key", return_value="sk-test"), \
             patch.object(ag, "_lookup_locked_ta_prediction", return_value={}), \
             patch.object(ag.httpx, "AsyncClient", return_value=fake_client):
            res = asyncio.run(
                ag.extract_ta_forecast(
                    symbol="XSHE:159050",
                    name="机器人ETF广发",
                    last_date="2026-12-16",
                    last_close=0.877,
                    report_text=SAMPLE_REPORT_159050,
                    pred_len=5,
                )
            )

        self.assertEqual(res["direction"], "bearish")
        self.assertEqual(res["expected_return_pct"], -2.0)
        self.assertEqual(res["support_price"], 0.839)
        self.assertEqual(res["resistance_price"], 0.884)
        self.assertEqual(res["stop_loss_price"], 0.9)
        self.assertEqual(len(res["predicted_bars"]), 5)
        end_close = res["predicted_bars"][-1]["close"]
        self.assertLess(end_close, 0.877)
        self.assertAlmostEqual(end_close, round(0.877 * 0.98, 3), places=3)

    def test_loose_string_numbers_parsed_cleanly(self):
        self.assertEqual(ag._parse_float_loose("-2.5%"), -2.5)
        self.assertEqual(ag._parse_float_loose("0.839 / 0.830"), 0.839)
        self.assertIsNone(ag._parse_float_loose(None))


if __name__ == "__main__":
    unittest.main()
