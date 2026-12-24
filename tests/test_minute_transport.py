import json
from datetime import datetime
import unittest
from unittest.mock import patch

import httpx

from backend import minute_archive as archive, minute_transport as transport
from backend.minute_compat import strategy_sources

AT = datetime.fromisoformat("2026-12-23T09:34:03+08:00")
POINTS = [(str(i).zfill(4), 10, 1000, 10, 100) for i in range(930, 934)]
STOCK = "XSHE:000858"
ETF = "XSHG:510880"


def response(request, payload):
    if isinstance(payload, str):
        return httpx.Response(200, text=payload, request=request)
    return httpx.Response(200, json=payload, request=request)


class MinuteTransportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(transport.research_session, "present", return_value=True))
        self.enterContext(patch.object(transport, "_pause_until", 0.))
        self.enterContext(patch.object(transport, "_pause_reason", ""))

    def test_transport_release_continues_frozen_strategy_only_for_exact_sources(self):
        sources = archive.sources()
        original = strategy_sources(sources)
        self.assertEqual(original["minute_archive.py"],
                         "4fe8fbc4b1c828b6999db3ef64cacebabd6b7a921cc14b801a79167a36b5fd8c")
        for name in ("minute_archive.py", "minute_transport.py", "minute_feed.py", "minute_book.py"):
            self.assertNotEqual(strategy_sources({**sources, name: "modified"}), original)

    def test_closed_contiguous_same_session_with_amount_and_exact_shares(self):
        valid = POINTS[:-1] + [("0933", 10, 1440, 10, 144), ("0934", 100, 1, 1, 1)]
        bar = transport.normalize(valid, AT)
        self.assertEqual((bar["end"], bar["close"], bar["volume"], bar["vwap"]), ("09:33", 10, 144, 10))
        for bad in (POINTS[:-1], POINTS[1:], POINTS[:2]+POINTS[1:], POINTS[:1]+POINTS[2:],
                    POINTS[:-1]+[("0933", 10, 0, 10, 0)], POINTS[:-1]+[("0933", 10, 1, 10, 100)],
                    POINTS[:-1]+[("0933", 10, 1000, float("nan"), 100)]):
            self.assertIsNone(transport.normalize(bad, AT))

    def test_afternoon_keeps_lunch_out_of_continuity_window(self):
        points = [(f"{m//60:02}{m%60:02}", 10, 1000, 10, 100)
                  for m in [*range(570,691), *range(781,785)]]
        self.assertIsNone(transport.normalize(points, AT.replace(hour=13, minute=4)))
        self.assertEqual(transport.normalize(points, AT.replace(hour=13, minute=5))["end"], "13:04")

    def test_refusal_falls_back_per_symbol_and_limits_retries(self):
        calls = []
        def mock(request):
            calls.append(request.url.host)
            if request.url.host.startswith("web."):
                return httpx.Response(501, text="<html>", request=request)
            if request.url.host.startswith("x-"):
                self.assertEqual(request.url.params["secu_code"], "sz000858")
                rows = [dict(date=20261223, minute=int(t), last_px=p, business_balance=a,
                             av_px=w, business_amount=v) for t,p,a,w,v in POINTS]
                return response(request, dict(code=200, data=dict(line=rows)))
            data = ";".join(",".join(map(str, row)) for row in POINTS)
            payload = json.dumps(dict(hs_510880=dict(date="20261223", data=data)))
            return response(request, "quotebridge_v6_time_hs_510880_last("+payload+")")
        with patch.object(httpx.Client, "get", lambda _, url, **kw: mock(httpx.Request("GET", url, **kw))):
            a, ma = transport.confirmations([STOCK], AT)
            b, mb = transport.confirmations([ETF], AT)
        self.assertEqual(a[STOCK], b[ETF])
        self.assertEqual(ma["providers"][STOCK], "财联社")
        self.assertEqual(mb["providers"][ETF], "同花顺")
        self.assertIn("501", mb["detail"])
        self.assertEqual(calls.count("web.ifzq.gtimg.cn"), 1)

    def test_stale_day_foreign_symbol_or_web_page_does_not_pass(self):
        for body in ("<html>", 'quotebridge_v6_time_hs_510881_last({})',
                     'quotebridge_v6_time_hs_510880_last({"hs_510880":{"date":"20261222"}})'):
            with patch.object(httpx.Client, "get", return_value=response(httpx.Request("GET","https://test"), body)):
                bars, info = transport.confirmations([ETF], AT)
                self.assertFalse(bars)
                self.assertFalse(info["providers"])

    def test_primary_wins_and_no_requests_during_warmup_or_disconnection(self):
        with patch.object(transport, "_primary", return_value=({"close": 10, "volume":100}, "")) as primary:
            self.assertFalse(transport.confirmations([STOCK], AT.replace(minute=33))[0])
            with patch.object(transport.research_session, "present", return_value=False):
                self.assertFalse(transport.confirmations([STOCK], AT)[0])
            primary.assert_not_called()
            self.assertEqual(transport.confirmations([STOCK], AT)[1]["providers"], {STOCK:"腾讯"})
            primary.assert_called_once()
