import unittest
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import Mock, patch

import pandas as pd

from services import unified_scan_m30 as m30
from src.analysis import jev_alert_gate


class UnifiedJevDisabledTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.now = datetime.fromisoformat("2026-11-19T13:35:00+09:00")
        self.payload = {"ticker": "000660", "sources": ["HELD"], "evaluate_jev": True}
        self.service = Mock()
        self.service._clean_ticker.side_effect = str
        self.service.RetryingKiwoomSession.return_value.retry_count = 0
        self.service._fetch_kiwoom_quote.return_value = {
            "available": True, "current_price": 110, "source": "KIWOOM_KA10001", "change_pct": .01,
        }
        self.service._fetch_kiwoom_minute_bars.return_value = {
            "available": True, "bars": [{"time": "20261119133500", "close": 110}],
        }
        self.service._analyze_30m_exit_risk_df.return_value = {}
        self.official = {"stage": "BUY_CONFIRMED", "basis": "COMPLETED_DAILY",
                         "as_of": "2026-11-18 15:30:00", "vwap9": 105,
                         "obv": 110., "obv_wma9": 100., "obv_wma9_window_valid": True}
        self.m30 = {"vwap_rel": "GOLD", "vwap9": 108., "vwap26": 102., "vwap9_dir": "RISING"}
        daily = pd.DataFrame({"High": [111]}, index=pd.to_datetime(["2026-11-18"]))

        def cache(key, ttl, loader, **kwargs):
            if isinstance(key, tuple) and key[0] == "30m-kiwoom":
                cutoff = pd.Timestamp(key[2]).tz_localize(None)
                frame = pd.DataFrame(index=pd.date_range(end=cutoff, periods=28, freq="30min"))
                return frame, "KIWOOM_15M_BAR_START", "VALID"
            return loader()

        for name, options in {
            "cached": {"side_effect": cache}, "daily_frame": {"return_value": daily},
            "daily_states": {"return_value": (self.official, {})},
            "atr_and_anchor": {"return_value": (10., 103., 108.)},
            "indicators": {"return_value": self.m30},
            "analyze_obv15_sell_warning": {"return_value": {}},
        }.items():
            stack.enter_context(patch.object(m30, name, **options))
        stack.enter_context(patch.dict("os.environ", {"JEV_API_KEY": "offline", "JEV_ALERT_GATE_UNIFIED_MODE": "ACTIVE"}))
        self.post = stack.enter_context(patch.object(jev_alert_gate.requests, "post"))

    def scan(self):
        return m30.scan(self.payload, self.service, self.now)

    def test_old_hold_and_outage_do_not_call_provider(self):
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {"answers": {}}
        for failure in (None, ConnectionError("offline")):
            with self.subTest(failure=failure):
                self.post.side_effect = failure
                result = self.scan()
                self.assertEqual(result["stage"], "BUY_CONFIRMED")
                self.assertTrue(result["send_allowed"])
                self.assertEqual(result["jev_gate"], {"status": "JEV_GATE_DISABLED", "decision": "NOT_EVALUATED"})
                self.post.assert_not_called()

    def test_technical_denial_survives(self):
        original = m30.evaluate_signal
        with patch.object(m30, "evaluate_signal", side_effect=lambda p: {**original(p), "send_allowed": False}):
            result = self.scan()
        self.assertEqual(result["stage"], "BUY_CONFIRMED")
        self.assertFalse(result["send_allowed"])
        self.post.assert_not_called()

    def test_unqualified_and_missing_daily_vwap9(self):
        for value in (110, None):
            self.official["vwap9"] = value
            result = self.scan()
            self.assertFalse(result["send_allowed"])
            self.assertEqual(result["stage"], "WATCH")
        self.post.assert_not_called()

    def test_stop_preempts_buy(self):
        self.payload["stop_price"] = 112
        result = self.scan()
        self.assertEqual(result["stage"], "RISK")
        self.assertTrue(result["send_allowed"])
        self.assertEqual([e["key"] for e in result["events"]], ["STOP_BREACH"])
        self.post.assert_not_called()

    def test_recovery_uses_timestamped_kiwoom_price_and_does_not_call_jev(self):
        self.payload["stop_notified"] = True
        minute = self.service._fetch_kiwoom_minute_bars.return_value
        minute["source"] = "KIWOOM_KA10080"
        minute["bars"] = [{"time": "20261119133400", "close": 111}]
        self.assertEqual(self.scan()["breakeven_observation"],
                         {"price": 111, "as_of": "2026-11-19T13:34:00+09:00"})
        for timestamp, price in (("20261119133100", 111), ("20261119133600", 111),
                                 ("20261118133400", 111), ("20261119133400", True),
                                 ("20261119133400", "111"), ("20261119133400", float("inf"))):
            with self.subTest(timestamp=timestamp, price=price):
                minute["bars"] = [{"time": timestamp, "close": price}]
                self.assertIsNone(self.scan()["breakeven_observation"])
        self.post.assert_not_called()

    def test_both_buy_events_are_filtered_before_generation(self):
        for stage in ("BUY_SETUP", "BUY_CONFIRMED"):
            with self.subTest(stage=stage):
                self.official.update(stage=stage, obv=90.)
                result = self.scan()
                self.assertEqual(result["stage"], "WATCH")
                self.assertEqual(result["events"], [])
                self.assertIn("DAILY_OBV9_WMA_GATE_CLOSED", result["reasons"])
        self.post.assert_not_called()

    def test_rebound_is_filtered_at_source_while_decline_and_stop_remain(self):
        self.official.update(stage="DOWN_CONFIRMED", regime="BEAR_CONFIRMED", obv=90.)
        result = self.scan()
        self.assertEqual(result["events"], [])
        self.assertIn("DAILY_OBV9_WMA_GATE_CLOSED", result["reasons"])
        self.official["obv"] = 110.
        self.assertEqual([e["key"] for e in self.scan()["events"]], ["DOWN_CONFIRMED"])
        self.official["obv"] = 90.
        self.service._fetch_kiwoom_quote.return_value["change_pct"] = -.01
        self.m30["vwap9_dir"] = "FALLING"
        self.assertEqual([e["key"] for e in self.scan()["events"]], ["DOWN_CONFIRMED"])
        self.payload["stop_price"] = 112
        self.assertIn("STOP_BREACH", [e["key"] for e in self.scan()["events"]])
        self.post.assert_not_called()

    def test_one_atr_06_threshold_preserves_two_bullish_stages(self):
        # Completed five-day low 103, ATR10 => threshold 109.
        for stage in ("BUY_SETUP", "BUY_CONFIRMED"):
            self.official["stage"] = stage
            for price in (108.8, 108.99, 109.0, 109.5, 112.0):
                with self.subTest(daily_stage=stage, price=price):
                    self.service._fetch_kiwoom_quote.return_value["current_price"] = price
                    result = self.scan()
                    expected = "WATCH" if price < 109 else stage
                    self.assertEqual(result["stage"], expected)
                    self.assertEqual([e["key"] for e in result["events"]], [] if expected == "WATCH" else [stage])
                    if price < 109:
                        self.assertIn("BELOW_0_6ATR_SETUP", result["reasons"])
                    else:
                        self.assertTrue(result["atr_directional"]["bullish_ready"])
                    self.post.assert_not_called()

    def test_atr_06_bearish_support_never_suppresses_downside(self):
        # Previous close 108, ATR10 => negative directional evidence at 102.
        for stage in ("DOWN_EARLY", "DOWN_CONFIRMED"):
            self.official["stage"] = stage
            for price in (102.0, 103.0, 107.0):
                with self.subTest(daily_stage=stage, price=price):
                    self.service._fetch_kiwoom_quote.return_value["current_price"] = price
                    result = self.scan()
                    self.assertEqual(result["stage"], stage)
                    self.assertEqual([e["key"] for e in result["events"]], [stage])
                    self.assertEqual(result["atr_directional"]["bearish_pressure"], price <= 102)
                    self.assertIn("ATR_DOWN_0_6_SUPPORT" if price <= 102 else
                                  "ATR_DOWN_0_6_NOT_YET_CONFIRMED", result["reasons"])
                    self.post.assert_not_called()

    def test_atr_or_anchor_unavailable_keeps_reason_and_invalid_directional(self):
        with patch.object(m30, "atr_and_anchor", return_value=(None, None, 108.0)):
            result = self.scan()
        self.assertEqual(result["stage"], "WATCH")
        self.assertIn("ATR_OR_ANCHOR_UNAVAILABLE", result["reasons"])
        self.assertEqual(
            result["atr_directional"],
            {"threshold": 0.6, "bullish_ready": False, "bearish_pressure": False, "valid": False},
        )

    def test_atr_06_coexists_with_stop_notified_breakeven_and_dual_vwap(self):
        self.payload["stop_price"] = 112
        self.payload["stop_notified"] = True
        self.official["vwap26"] = 104
        minute = self.service._fetch_kiwoom_minute_bars.return_value
        minute["source"] = "KIWOOM_KA10080"
        minute["bars"] = [{"time": "20261119133400", "close": 111}]
        result = self.scan()
        self.assertTrue(result["atr_directional"]["valid"])
        self.assertEqual(
            result["breakeven_observation"],
            {"price": 111, "as_of": "2026-11-19T13:34:00+09:00"},
        )
        self.assertIsNotNone(result["daily_dual_vwap"])
        self.assertNotIn("STOP_BREACH", [e["key"] for e in result["events"]])
