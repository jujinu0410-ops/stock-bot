"""Isolated unit and integration tests for M30 API resilience and decoupled postmarket stages.

Covers all 12 scenarios without network, GCS, Gmail, or live broker side effects.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import pandas as pd
import requests

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from cloud_runner import (
    CloudRunner,
    _SM_ALREADY_COMPLETED,
    _SM_FRESH,
    validate_live_account_positions,
)
from services import unified_scan_m30 as scan_m30
from services import youtube_signal_service_m30 as yss_m30
from src.database.db_manager import DatabaseManager
from src.policy.policy_shadow_store import PolicyShadowStore


class _MockBlob:
    def __init__(self, name: str, data: bytes = b"", generation: int = 0, exists: bool = False):
        self.name = name
        self._data = data
        self.generation = generation
        self._exists = exists
        self.content_type = "application/octet-stream"

    def exists(self) -> bool:
        return self._exists

    def reload(self) -> None:
        pass

    def download_as_bytes(self) -> bytes:
        if not self._exists:
            raise RuntimeError(f"Blob {self.name} does not exist")
        return self._data

    def download_to_filename(self, filename: str) -> None:
        with open(filename, "wb") as fh:
            fh.write(self._data)

    def upload_from_filename(self, filename: str) -> None:
        with open(filename, "rb") as fh:
            self._data = fh.read()
        self._exists = True
        self.generation += 1

    def upload_from_string(
        self,
        data: bytes,
        content_type: str = "text/plain",
        if_generation_match: int | None = None,
    ) -> None:
        from src.utils.gcs_state_adapter import StateConflictError

        if if_generation_match == 0 and self._exists:
            raise StateConflictError(f"Blob {self.name} already exists")
        if if_generation_match not in (None, 0) and if_generation_match != self.generation:
            raise StateConflictError(
                f"Generation mismatch: expected {if_generation_match}, got {self.generation}"
            )
        self._data = data
        self.content_type = content_type
        self._exists = True
        self.generation += 1


class _MockBucket:
    def __init__(self, name: str):
        self.name = name
        self.blobs: dict[str, _MockBlob] = {}

    def blob(self, name: str) -> _MockBlob:
        if name not in self.blobs:
            self.blobs[name] = _MockBlob(name)
        return self.blobs[name]


class _MockStorageClient:
    def __init__(self):
        self.buckets: dict[str, _MockBucket] = {}

    def bucket(self, name: str) -> _MockBucket:
        if name not in self.buckets:
            self.buckets[name] = _MockBucket(name)
        return self.buckets[name]


def _make_response(status_code: int, body: dict | str | None = None, headers: dict | None = None) -> Mock:
    resp = Mock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    if isinstance(body, str):
        resp.json.side_effect = ValueError("invalid json")
        resp.text = body
    else:
        resp.json.return_value = body if body is not None else {}
        resp.text = json.dumps(resp.json.return_value)
    return resp


def _sample_daily_df(end_date: str = "2026-11-30", rising: bool = True) -> pd.DataFrame:
    from src.runtime.krx_calendar import KRXCalendar

    dates = [d for d in pd.date_range("2026-09-01", end_date) if KRXCalendar.is_krx_trading_day(d)]
    n = len(dates)
    if rising:
        closes = [10000.0 + i * 50.0 for i in range(n)]
    else:
        closes = [15000.0 - i * 40.0 for i in range(n)]
    vols = [100000.0 + (i % 5) * 1000.0 for i in range(n)]
    return pd.DataFrame(
        {
            "Open": [c - 20.0 for c in closes],
            "High": [c + 60.0 for c in closes],
            "Low": [c - 60.0 for c in closes],
            "Close": closes,
            "Volume": vols,
        },
        index=pd.DatetimeIndex(dates),
    )


def _sample_30m_df(cutoff: datetime) -> pd.DataFrame:
    idx = pd.date_range(end=cutoff.replace(tzinfo=None), periods=32, freq="30min")
    closes = [12000.0 + i * 10.0 for i in range(len(idx))]
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 20.0 for c in closes],
            "Low": [c - 20.0 for c in closes],
            "Close": closes,
            "Volume": [5000.0] * len(idx),
        },
        index=idx,
    )


class TestM30ApiResilience(unittest.TestCase):
    def setUp(self):
        scan_m30._CACHE.clear()
        yss_m30._KIWOOM_LAST_CALL_AT = 0.0

    def tearDown(self):
        scan_m30._CACHE.clear()

    def test_01_normal_api_response_and_obv_dead_non_buy_no_nameerror(self):
        """1. Normal API response works for both OBV-gold and OBV-dead non-BUY_STAGES (no NameError)."""
        now = datetime.fromisoformat("2026-11-30T10:35:00+09:00")
        cutoff = datetime.fromisoformat("2026-11-30T10:30:00+09:00")
        df_down = _sample_daily_df("2026-11-30", rising=False)
        df_30m = _sample_30m_df(cutoff)

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.astimezone(tz)

        with ExitStack() as stack:
            stack.enter_context(patch.object(scan_m30, "datetime", _FixedDatetime))
            stack.enter_context(patch.object(yss_m30, "_secret_ok", return_value=True))
            stack.enter_context(patch.object(yss_m30, "_get_kiwoom_token", return_value="tok"))
            stack.enter_context(
                patch.object(
                    yss_m30,
                    "_fetch_kiwoom_quote",
                    return_value={
                        "available": True,
                        "current_price": 12500.0,
                        "change_pct": 0.015,
                        "source": "KIWOOM_KA10001",
                    },
                )
            )
            stack.enter_context(
                patch.object(
                    yss_m30,
                    "_fetch_kiwoom_minute_bars",
                    return_value={
                        "available": True,
                        "bars": [{"time": "20261130103400", "close": 12500.0, "high": 12520.0, "low": 12480.0, "volume": 100.0}],
                        "source": "KIWOOM_KA10080",
                    },
                )
            )
            stack.enter_context(patch.object(yss_m30, "_analyze_30m_exit_risk_df", return_value={"decision": "OK"}))
            stack.enter_context(patch.object(scan_m30, "daily_frame", return_value=df_down))
            stack.enter_context(
                patch("src.analysis.m30_kiwoom.fetch_chart", return_value=df_30m)
            )
            stack.enter_context(
                patch(
                    "src.analysis.bollinger_atr_30m.prepare_completed_30m_data",
                    return_value=(df_30m, "VALID"),
                )
            )

            resp = yss_m30.app.test_client().post(
                "/unified-scan-batch",
                json={
                    "items": [
                        {"ticker": "000490", "name": "대동", "sources": ["HELD"], "market": "KOSPI"},
                        {"ticker": "005830", "name": "DB손해보험", "sources": ["YOUTUBE"], "market": "KOSPI"},
                    ]
                },
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["results"]), 2)
        for item in body["results"]:
            self.assertEqual(item["status"], 200)
            self.assertTrue(item["result"]["ok"])
            self.assertFalse(item["result"]["daily_obv_wma9_gate"]["qualified"])
            self.assertIn("DAILY_OBV9_WMA_GATE_CLOSED", item["result"]["reasons"])

    def test_02_http_429_rate_limit_and_pacing(self):
        """2. HTTP 429 uses Retry-After, enforces 3 req/s pacing, and stops cleanly when exhausted."""
        sess = yss_m30.RetryingKiwoomSession(max_attempts=3, min_interval=0.0)
        sess._session = Mock()
        sess._session.post.return_value = _make_response(429, {"return_code": 429}, {"Retry-After": "0.2"})
        with patch.object(yss_m30.time, "sleep") as sleep_mock:
            out = sess.post("https://api.kiwoom.com/api/dostk/stkinfo", json={"stk_cd": "005930"})
        self.assertEqual(out.status_code, 429)
        self.assertEqual(sess.retry_count, 2)
        self.assertEqual(sess.last_error_kind, "HTTP_429")
        self.assertEqual(sleep_mock.call_count, 2)

        # Verify rate pacing enforces <= 3 req/s when min_interval is active
        paced = yss_m30.RetryingKiwoomSession(max_attempts=1, min_interval=0.34)
        paced._session = Mock()
        paced._session.post.return_value = _make_response(200, {"return_code": "0", "cur_prc": "1000"})
        yss_m30._KIWOOM_LAST_CALL_AT = 100.0
        with patch.object(yss_m30.time, "monotonic", side_effect=[100.1, 100.34]), \
             patch.object(yss_m30.time, "sleep") as sleep_mock:
            paced.post("https://api.kiwoom.com/api/dostk/stkinfo")
        self.assertEqual(sleep_mock.call_count, 1)
        self.assertAlmostEqual(sleep_mock.call_args[0][0], 0.24, places=2)

    def test_03_http_5xx_server_error_and_secret_free_logging(self):
        """3. HTTP 5xx retries boundedly, logs diagnostics without leaking secrets, returns clean unavailable."""
        sess = yss_m30.RetryingKiwoomSession(max_attempts=2, min_interval=0.0)
        sess._session = Mock()
        sess._session.post.return_value = _make_response(503, {"error": "unavailable"})
        with patch.object(yss_m30.time, "sleep"), self.assertLogs(yss_m30.app.logger, level="WARNING") as cm:
            q = yss_m30._fetch_kiwoom_quote(sess, "SUPER_SECRET_TOKEN_XYZ", "005930")
        self.assertFalse(q["available"])
        self.assertEqual(q["reason"], "KA10001_HTTP_503")
        self.assertEqual(sess.retry_count, 1)
        joined = "\n".join(cm.output)
        self.assertIn("api_id=ka10001", joined)
        self.assertIn("status=503", joined)
        self.assertNotIn("SUPER_SECRET_TOKEN_XYZ", joined)

    def test_04_connection_timeout_handling(self):
        """4. Connection timeout retries boundedly and classifies TIMEOUT cleanly."""
        sess = yss_m30.RetryingKiwoomSession(max_attempts=2, min_interval=0.0)
        sess._session = Mock()
        sess._session.post.side_effect = requests.exceptions.ReadTimeout("read timed out")
        with patch.object(yss_m30.time, "sleep"), self.assertLogs(yss_m30.app.logger, level="WARNING") as cm:
            q = yss_m30._fetch_kiwoom_quote(sess, "SECRET_TOK", "000660")
        self.assertFalse(q["available"])
        self.assertEqual(q["reason"], "KIWOOM_TIMEOUT")
        self.assertEqual(sess.retry_count, 1)
        self.assertEqual(sess.last_error_kind, "TIMEOUT")
        self.assertNotIn("SECRET_TOK", "\n".join(cm.output))

    def test_05_missing_and_malformed_response_data(self):
        """5. Missing cur_prc, empty minute bars, and invalid JSON fail closed safely."""
        sess = yss_m30.RetryingKiwoomSession(max_attempts=1, min_interval=0.0)
        sess._session = Mock()
        sess._session.post.return_value = _make_response(200, {"return_code": "0"})
        with self.assertLogs(yss_m30.app.logger, level="WARNING"):
            q1 = yss_m30._fetch_kiwoom_quote(sess, "tok", "005930")
        self.assertEqual(q1, {"available": False, "reason": "KA10001_CURRENT_PRICE_MISSING"})

        sess._session.post.return_value = _make_response(200, "not-json")
        with self.assertLogs(yss_m30.app.logger, level="WARNING"):
            q2 = yss_m30._fetch_kiwoom_quote(sess, "tok", "005930")
        self.assertEqual(q2, {"available": False, "reason": "KA10001_INVALID_JSON"})

        sess._session.post.return_value = _make_response(200, {"return_code": "0", "stk_min_pole_chart_qry": []})
        m = yss_m30._fetch_kiwoom_minute_bars(sess, "tok", "005930")
        self.assertFalse(m["available"])
        self.assertEqual(m["reason"], "KA10080_INSUFFICIENT_BARS_0")

    def test_06_partial_batch_failure_isolates_internal_vs_transient_errors(self):
        """6. Partial failure isolates NameError (500, non-retryable) and Timeout (503, retryable) from 200s."""
        ok_res = {
            "ok": True,
            "engine_version": scan_m30.VERSION,
            "stage": "WATCH",
            "send_allowed": False,
            "events": [],
            "jev_gate": {"status": "JEV_GATE_DISABLED", "decision": "NOT_EVALUATED"},
        }

        def fake_scan(row, _svc):
            t = row["ticker"]
            if t == "000490":
                raise NameError("name 'is_confirmed_rebound' is not defined")
            if t == "006360":
                raise requests.exceptions.Timeout("connect timed out")
            return ok_res

        with patch.object(yss_m30, "_secret_ok", return_value=True), \
             patch.object(scan_m30, "scan", side_effect=fake_scan):
            resp = yss_m30.app.test_client().post(
                "/unified-scan-batch",
                json={"items": [{"ticker": "005930"}, {"ticker": "000490"}, {"ticker": "006360"}]},
            )
        self.assertEqual(resp.status_code, 200)
        res = resp.get_json()["results"]
        self.assertEqual(res[0]["status"], 200)
        self.assertEqual(res[1]["status"], 500)
        self.assertEqual(res[1]["error"], "INTERNAL_NameError")
        self.assertFalse(res[1]["retryable"])
        self.assertEqual(res[2]["status"], 503)
        self.assertEqual(res[2]["error"], "TIMEOUT")
        self.assertTrue(res[2]["retryable"])

    def test_07_retry_recovery_after_transient_failure(self):
        """7. Transient 429/503 recovers on subsequent attempt and tracks retry_count."""
        sess = yss_m30.RetryingKiwoomSession(max_attempts=3, min_interval=0.0)
        sess._session = Mock()
        sess._session.post.side_effect = [
            _make_response(429, {"return_code": 429}, {"Retry-After": "0.2"}),
            _make_response(503, {"error": "busy"}),
            _make_response(200, {"return_code": "0", "cur_prc": "75000", "flu_rt": "1.5"}),
        ]
        with patch.object(yss_m30.time, "sleep"):
            q = yss_m30._fetch_kiwoom_quote(sess, "tok", "005930")
        self.assertTrue(q["available"])
        self.assertEqual(q["current_price"], 75000.0)
        self.assertEqual(sess.retry_count, 2)

    def test_08_duplicate_ticker_rejected_in_batch(self):
        """8. Duplicate ticker in /unified-scan-batch is rejected with HTTP 400."""
        with patch.object(yss_m30, "_secret_ok", return_value=True):
            resp = yss_m30.app.test_client().post(
                "/unified-scan-batch",
                json={"items": [{"ticker": "005930"}, {"ticker": "005930"}]},
            )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["error"], "INVALID_OR_DUPLICATE_TICKER")

    def test_09_obv_daily_data_reused_without_extra_api_calls(self):
        """9. OBV WMA9 reuses the single 600s-cached daily_frame call without extra API requests."""
        now = datetime.fromisoformat("2026-11-30T10:35:00+09:00")
        cutoff = datetime.fromisoformat("2026-11-30T10:30:00+09:00")
        df_daily = _sample_daily_df("2026-11-30", rising=True)
        df_30m = _sample_30m_df(cutoff)

        svc = Mock()
        svc._clean_ticker.side_effect = str
        svc.RetryingKiwoomSession.return_value.retry_count = 0
        svc._get_kiwoom_token.return_value = "tok"
        svc._fetch_kiwoom_quote.return_value = {
            "available": True,
            "current_price": 15000.0,
            "change_pct": 0.02,
            "source": "KIWOOM_KA10001",
        }
        svc._fetch_kiwoom_minute_bars.return_value = {
            "available": True,
            "bars": [{"time": "20261130103400", "close": 15000.0, "high": 15020.0, "low": 14980.0, "volume": 100.0}],
            "source": "KIWOOM_KA10080",
        }
        svc._analyze_30m_exit_risk_df.return_value = {"decision": "OK"}

        with patch.object(scan_m30, "daily_frame", return_value=df_daily) as spy_daily, \
             patch("src.analysis.m30_kiwoom.fetch_chart", return_value=df_30m) as spy_chart, \
             patch("src.analysis.bollinger_atr_30m.prepare_completed_30m_data", return_value=(df_30m, "VALID")):
            r1 = scan_m30.scan({"ticker": "005930", "sources": ["YOUTUBE"], "market": "KOSPI"}, svc, now)
            r2 = scan_m30.scan({"ticker": "005930", "sources": ["YOUTUBE"], "market": "KOSPI"}, svc, now)

        self.assertEqual(spy_daily.call_count, 1)
        self.assertEqual(spy_chart.call_count, 1)
        self.assertEqual(r1["daily_obv_wma9_gate"], r2["daily_obv_wma9_gate"])
        self.assertTrue(r1["daily_obv_wma9_gate"]["valid"])

    def test_10_nat_port_exhaustion_error_classification(self):
        """10. NAT ephemeral port exhaustion (EADDRNOTAVAIL) is classified cleanly without leaking secrets."""
        err = requests.exceptions.ConnectionError(
            OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")
        )
        sess = yss_m30.RetryingKiwoomSession(max_attempts=2, min_interval=0.0)
        sess._session = Mock()
        sess._session.post.side_effect = err
        with patch.object(yss_m30.time, "sleep"), self.assertLogs(yss_m30.app.logger, level="WARNING") as cm:
            q = yss_m30._fetch_kiwoom_quote(sess, "MY_SECRET_KEY", "005930")
        self.assertFalse(q["available"])
        self.assertEqual(q["reason"], "KIWOOM_NAT_PORT_EXHAUSTION")
        self.assertEqual(sess.last_error_kind, "NAT_PORT_EXHAUSTION")
        self.assertNotIn("MY_SECRET_KEY", "\n".join(cm.output))

        with patch.object(yss_m30, "_secret_ok", return_value=True), \
             patch.object(scan_m30, "scan", side_effect=err):
            resp = yss_m30.app.test_client().post(
                "/unified-scan-batch",
                json={"items": [{"ticker": "005930"}]},
            )
        item = resp.get_json()["results"][0]
        self.assertEqual(item["status"], 503)
        self.assertEqual(item["error"], "NAT_PORT_EXHAUSTION")
        self.assertTrue(item["retryable"])


class TestDecoupledPostmarketStages(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp(prefix="stockbot_decoupled_"))
        self.state_dir = self.test_dir / "state"
        (self.state_dir / "data").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "config").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "logs").mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "data" / "stock_system.db"
        self.db = DatabaseManager(db_path=str(self.db_path))
        self.policy_store = PolicyShadowStore(db_path=self.state_dir / "data" / "policy_shadow.db")
        (self.state_dir / "config" / "portfolio_holdings.json").write_text("[]", encoding="utf-8")
        self.client = _MockStorageClient()

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _new_runner(self) -> CloudRunner:
        return CloudRunner(
            report_mode="POSTMARKET",
            bucket_name="test-bucket",
            storage_client=self.client,
            state_dir=self.state_dir,
            asof_dt=datetime.fromisoformat("2026-11-30T15:50:10+09:00"),
        )

    def test_11_account_sync_succeeds_independently_when_market_quotes_missing(self):
        """11. Stage A account sync commits to GCS even when Stage B raises BRIEFING_CORE_QUOTES_MISSING; corrupt accounts fail closed."""
        runner = self._new_runner()
        runner.state_adapter.create_and_upload_bundle(run_id="20261130_INTRADAY_1335")
        cur_blob = self.client.bucket("test-bucket").blob("stockbot-state/current.json")
        bootstrap_gen = cur_blob.generation

        valid_positions = [{"stock_code": "000490", "stock_name": "대동", "quantity": 10, "current_price": 10000}]
        bad_snapshot = {
            "quotes": {},
            "flows": {},
            "errors": ["KOSPI: KIS 지수 보완 실패 (ValueError)", "KOSDAQ: KIS 지수 보완 실패 (ValueError)"],
        }

        def validate_fail(_snap):
            raise ValueError("BRIEFING_CORE_QUOTES_MISSING")

        res = runner.run_decoupled_briefing_pipeline(
            db=self.db,
            current_generation=bootstrap_gen,
            account_sync_fn=lambda _db: valid_positions,
            market_collect_fn=lambda: bad_snapshot,
            market_validate_fn=validate_fail,
            briefing_build_fn=lambda _p, _s: self.fail("briefing_build_fn must not run on Stage B failure"),
        )

        self.assertEqual(res["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertTrue(res["postmarket_1550_synced"])
        self.assertFalse(runner.state_adapter.has_dispatch_receipt(runner.run_id))

        # current.json now points to the 15:50 synced account bundle and marks postmarket_1550_synced=True
        pointer = json.loads(cur_blob.download_as_bytes().decode("utf-8"))
        self.assertEqual(pointer["run_id"], f"{runner.run_id}_ACCOUNT_SYNC")
        meta = pointer["manifest"]["metadata"]
        self.assertTrue(meta["postmarket_1550_synced"])
        self.assertEqual(meta["account_sync_status"], "SUCCESS")
        self.assertEqual(meta["held_count"], 1)

        # Retrying the same POSTMARKET run later still enters FRESH (never PREPARED_DISPATCH_INVALID)
        self.assertEqual(runner._detect_state(), _SM_FRESH)

        # Fail-Closed: empty or corrupt account positions must NOT commit to GCS
        runner2 = self._new_runner()
        prev_gen = cur_blob.generation
        with self.assertRaises(ValueError):
            runner2.run_decoupled_briefing_pipeline(
                db=self.db,
                current_generation=prev_gen,
                account_sync_fn=lambda _db: [],
                market_collect_fn=lambda: bad_snapshot,
                market_validate_fn=validate_fail,
                briefing_build_fn=lambda _p, _s: None,
            )
        self.assertEqual(cur_blob.generation, prev_gen)
        with self.assertRaises(ValueError):
            validate_live_account_positions([{"stock_code": "BAD", "quantity": 0, "current_price": -1}])

    def test_12_closing_briefing_failure_records_accurate_stage_status_and_recovers_on_success(self):
        """12. Stage B and Stage C failures persist exact stage_status JSON without secrets, and full success records receipt."""
        runner = self._new_runner()
        runner.state_adapter.create_and_upload_bundle(run_id="20261130_INTRADAY_1335")
        cur_blob = self.client.bucket("test-bucket").blob("stockbot-state/current.json")
        gen = cur_blob.generation
        positions = [{"stock_code": "000490", "stock_name": "대동", "quantity": 10, "current_price": 10000}]
        bad_snap = {"quotes": {}, "flows": {}, "errors": ["KOSPI: KIS credentials missing"]}

        def fail_b(_s):
            raise ValueError("BRIEFING_CORE_QUOTES_MISSING")

        res_b = runner.run_decoupled_briefing_pipeline(
            db=self.db,
            current_generation=gen,
            account_sync_fn=lambda _db: positions,
            market_collect_fn=lambda: bad_snap,
            market_validate_fn=fail_b,
            briefing_build_fn=lambda _p, _s: None,
        )
        self.assertEqual(res_b["failure_stage"], "MARKET_QUOTES")
        status_path = self.state_dir / "logs" / f"stage_status_{runner.run_id}.json"
        self.assertTrue(status_path.exists())
        status_b = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(status_b["stages"], {"account_sync": "SUCCESS", "market_quotes": "FAILED", "briefing": "SKIPPED"})
        self.assertEqual(status_b["error_code"], "BRIEFING_CORE_QUOTES_MISSING")
        self.assertIn("QUOTE:KOSPI", status_b["missing_markets"])
        self.assertEqual(status_b["provider_errors"], ["KOSPI: KIS credentials missing"])

        # Now run full A -> B -> C recovery with valid market data & mock notifier
        cur_blob = self.client.bucket("test-bucket").blob("stockbot-state/current.json")
        good_snap = {
            "quotes": {
                "KOSPI": {"market": "KOSPI", "status": "AVAILABLE", "source": "KIWOOM", "queried_at": "2026-11-30T15:50:15+09:00", "price": "5100", "change": "10", "pct": "0.2"},
                "KOSDAQ": {"market": "KOSDAQ", "status": "AVAILABLE", "source": "KIWOOM", "queried_at": "2026-11-30T15:50:15+09:00", "price": "730", "change": "5", "pct": "0.7"},
            },
            "flows": {
                "KOSPI": {"market": "KOSPI", "status": "AVAILABLE", "unit": "억원", "source": "KIWOOM", "queried_at": "2026-11-30T15:50:15+09:00", "foreign": "100", "institution": "50"},
                "KOSDAQ": {"market": "KOSDAQ", "status": "AVAILABLE", "unit": "억원", "source": "KIWOOM", "queried_at": "2026-11-30T15:50:15+09:00", "foreign": "20", "institution": "10"},
            },
            "errors": [],
        }
        notifier = MagicMock()
        notifier.recipient_email = "test@example.com"
        notifier.send_email.return_value = True
        payload = {
            "subject": "[장마감 브리핑 (15:50)] 테스트",
            "html_report": "<html>ok</html>",
            "notifier": notifier,
            "dispatch_id": runner.dispatch_id,
            "dispatch_tag": "장마감 브리핑 (15:50)",
            "attachments": [],
        }
        with patch.object(runner, "_run_postmarket_outcome_maintenance", return_value={"status": "SKIPPED_MARKET_BRIEFING_ONLY", "outcomes_evaluated": 0}):
            res_ok = runner.run_decoupled_briefing_pipeline(
                db=self.db,
                current_generation=cur_blob.generation,
                account_sync_fn=lambda _db: positions,
                market_collect_fn=lambda: good_snap,
                market_validate_fn=lambda _s: None,
                briefing_build_fn=lambda _p, _s: payload,
            )
        self.assertEqual(res_ok["status"], "SUCCESS")
        self.assertTrue(runner.state_adapter.has_dispatch_receipt(runner.run_id))
        self.assertEqual(runner._detect_state(), _SM_ALREADY_COMPLETED)
        status_ok = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(status_ok["stages"], {"account_sync": "SUCCESS", "market_quotes": "SUCCESS", "briefing": "SUCCESS"})
        self.assertIsNone(status_ok["failure_stage"])


class TestVerificationGatesA_B_C(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp(prefix="stockbot_abc_"))
        self.state_dir = self.test_dir / "state"
        (self.state_dir / "data").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "config").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "logs").mkdir(parents=True, exist_ok=True)
        self.db = DatabaseManager(db_path=str(self.state_dir / "data" / "stock_system.db"))
        self.policy_store = PolicyShadowStore(db_path=self.state_dir / "data" / "policy_shadow.db")
        (self.state_dir / "config" / "portfolio_holdings.json").write_text("[]", encoding="utf-8")
        self.client = _MockStorageClient()

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    @staticmethod
    def _valid_positions():
        return [{
            "stock_code": "000490",
            "stock_name": "대동",
            "quantity": 10,
            "avg_buy_price": 9000,
            "current_price": 10000,
            "raw_balance_price": 10000,
            "raw_cur_prc_str": "10000",
            "raw_pred_close_str": "9800",
            "fallback_used": False,
            "current_price_source": "KIWOOM_CUR_PRC",
            "total_invested": 90000.0,
            "eval_pnl_pct": 9.8,
            "account_eval_pnl_amount": "9000",
            "account_eval_pnl_pct": "10.0",
            "account_eval_amount": "100000",
            "account_purchase_amount": "90000",
            "account_fees": "500",
            "account_tax": "500",
            "account_queried_at": "2026-11-30T15:50:10+09:00",
        }]

    @staticmethod
    def _valid_snapshot():
        return {
            "session": "1550",
            "request_date": "2026-11-30",
            "queried_at": "2026-11-30T15:50:15+09:00",
            "quotes": {
                "KOSPI": {"market": "KOSPI", "status": "AVAILABLE", "source": "KIWOOM ka20001", "queried_at": "2026-11-30T15:50:15+09:00", "price": "2500.00", "change": "12.50", "pct": "0.50"},
                "KOSDAQ": {"market": "KOSDAQ", "status": "AVAILABLE", "source": "KIWOOM ka20001", "queried_at": "2026-11-30T15:50:15+09:00", "price": "720.00", "change": "3.20", "pct": "0.45"},
                "KOSPI200": {"market": "KOSPI200", "status": "AVAILABLE", "source": "KIWOOM ka20001", "queried_at": "2026-11-30T15:50:15+09:00", "price": "330.00", "change": "1.50", "pct": "0.46"},
            },
            "flows": {
                "KOSPI": {"market": "KOSPI", "status": "AVAILABLE", "unit": "억원", "source": "KIWOOM ka10051", "queried_at": "2026-11-30T15:50:15+09:00", "foreign": "1200", "institution": "800"},
                "KOSDAQ": {"market": "KOSDAQ", "status": "AVAILABLE", "unit": "억원", "source": "KIWOOM ka10051", "queried_at": "2026-11-30T15:50:15+09:00", "foreign": "300", "institution": "150"},
            },
            "errors": [],
            "source_contract_verified": None,
        }

    def _new_briefing_runner(self) -> CloudRunner:
        return CloudRunner(
            report_mode="POSTMARKET",
            bucket_name="test-bucket",
            storage_client=self.client,
            state_dir=self.state_dir,
            asof_dt=datetime.fromisoformat("2026-11-30T15:50:10+09:00"),
            report_session="1550",
        )

    def _seed_intraday_1335_bundle(self, runner: CloudRunner) -> int:
        runner.state_adapter.create_and_upload_bundle(run_id="20261130_INTRADAY_1335")
        blob = self.client.bucket("test-bucket").blob("stockbot-state/current.json")
        return blob.generation

    def test_13_signal_four_functions_obv_dead_non_buy_scan_and_wire(self):
        """13. All 4 signal functions exist; OBV-dead non-BUY scan causes zero NameError and exposes dual_vwap + vwap26 wire."""
        source = (BASE_DIR / "services" / "unified_scan_m30.py").read_text(encoding="utf-8")
        for symbol in ("is_confirmed_rebound", "breakeven_observation", "stop_notified", "dual_vwap_observation"):
            self.assertIn(symbol, source)

        now = datetime.fromisoformat("2026-11-30T14:30:00+09:00")
        days = scan_m30._previous_krx_sessions(now.date(), 40)
        n_days = len(days)
        # Declining closes in the recent half ensure OBV < OBV_WMA9 (OBV_DEAD) while VWAP9/26 stay finite.
        closes = [11000.0 - (i * 40.0 if i > n_days // 2 else i * 10.0) for i in range(n_days)]
        daily_df = pd.DataFrame(
            {
                "Open": [c + 20.0 for c in closes],
                "High": [c + 60.0 for c in closes],
                "Low": [c - 60.0 for c in closes],
                "Close": closes,
                "Volume": [100000.0 + i * 1000.0 for i in range(n_days)],
            },
            index=pd.to_datetime([d.isoformat() for d in days]),
        )
        m15_times = [
            t.tz_localize(None)
            for t in pd.date_range("2026-11-24T09:00:00+09:00", "2026-11-30T14:15:00+09:00", freq="15min")
            if t.weekday() < 5 and (9, 0) <= (t.hour, t.minute) <= (15, 15)
        ]
        m15_df = pd.DataFrame(
            {
                "Open": [10050.0] * len(m15_times),
                "High": [10100.0] * len(m15_times),
                "Low": [9950.0] * len(m15_times),
                "Close": [10020.0 - (i % 5) * 10.0 for i in range(len(m15_times))],
                "Volume": [5000.0] * len(m15_times),
            },
            index=pd.DatetimeIndex(m15_times, name="At"),
        )
        m15_df.attrs["source_watermark"] = m15_df.index[-1].isoformat()
        minute_payload = {
            "available": True,
            "bars": [
                {"time": "20261130142900", "open": 10050.0, "high": 10080.0, "low": 9980.0, "close": 10020.0, "volume": 5000.0}
            ],
        }
        quote_ok = {
            "available": True,
            "current_price": 10020.0,
            "price": 10020.0,
            "change_pct": -0.5,
            "source": "KIWOOM_KA10001",
            "high": 10100.0,
            "low": 9950.0,
            "volume": 120000.0,
            "received_at": "2026-11-30T14:30:00+09:00",
        }
        scan_m30._CACHE.clear()
        with ExitStack() as stack:
            stack.enter_context(patch.object(yss_m30, "_get_kiwoom_token", return_value="TOK"))
            stack.enter_context(patch.object(yss_m30, "_fetch_kiwoom_quote", return_value=quote_ok))
            stack.enter_context(patch.object(yss_m30, "_fetch_kiwoom_minute_bars", return_value=minute_payload))
            stack.enter_context(patch.object(yss_m30, "_analyze_30m_exit_risk_df", return_value={"risk_level": "NORMAL", "reasons": []}))
            stack.enter_context(patch.object(scan_m30, "daily_frame", return_value=daily_df))
            stack.enter_context(patch("src.analysis.m30_kiwoom.fetch_chart", return_value=m15_df))
            result = scan_m30.scan({"ticker": "000490", "name": "대동", "sources": ["YOUTUBE"]}, yss_m30, now=now)
        scan_m30._CACHE.clear()

        self.assertTrue(result["daily_obv_wma9_gate"]["valid"])
        self.assertFalse(result["daily_obv_wma9_gate"]["qualified"])
        self.assertNotIn(result["stage"], scan_m30.BUY_STAGES)
        self.assertIsNotNone(result["daily_dual_vwap"])
        self.assertFalse(result["daily_dual_vwap"]["eligible"])

        client = yss_m30.app.test_client()
        with patch.object(yss_m30, "_secret_ok", return_value=True), patch.object(scan_m30, "scan", return_value=result):
            resp = client.post("/unified-scan-batch", json={"items": [{"ticker": "000490", "name": "대동", "sources": ["YOUTUBE"]}]})
        self.assertEqual(resp.status_code, 200)
        wire = resp.get_json()["results"][0]["result"]
        self.assertIn("daily_dual_vwap", wire)
        self.assertIsNotNone(wire["technical"]["vwap26"])

    def test_14_kis_credentials_missing_and_expired_secret_free_diagnostics(self):
        """14. KIS missing or expired credentials record explicit error codes without leaking secrets."""
        from src.notifications.market_briefing_data import MarketBriefingCollector

        kiwoom = MagicMock()
        kiwoom.access_token = "LIVE_MOCK_KW"
        http = MagicMock()
        kw_resp = MagicMock()
        kw_resp.status_code = 200
        kw_resp.headers = {"cont-yn": "N"}
        kw_resp.json.return_value = {"return_code": "1"}  # Trigger KIS fallback for indices
        http.post.return_value = kw_resp

        collector = MarketBriefingCollector(kiwoom, session=http, clock=lambda: datetime.fromisoformat("2026-11-30T15:50:15+09:00"))
        with patch("time.sleep", return_value=None):
            with patch.dict(os.environ, {"KIS_APP_KEY": "", "KIS_APP_SECRET": ""}, clear=False):
                with self.assertLogs("stock_system", level="WARNING") as cm_missing:
                    snap_missing = collector.collect("2026-11-30T15:50:10+09:00", "1550")
        self.assertTrue(any("KIS_CREDENTIALS_MISSING" in err for err in snap_missing["errors"]))
        self.assertTrue(any("KIS_CREDENTIALS_MISSING" in line for line in cm_missing.output))

        # Test HTTP 401 OAuth rejection & verify zero credential leakage
        secret_key = "DO_NOT_LEAK_KEY_98765"
        secret_val = "DO_NOT_LEAK_SECRET_43210"
        oauth_401 = MagicMock()
        oauth_401.status_code = 401

        def post_router(url, **kwargs):
            return oauth_401 if "tokenP" in url else kw_resp

        http.post.side_effect = post_router
        collector2 = MarketBriefingCollector(kiwoom, session=http, clock=lambda: datetime.fromisoformat("2026-11-30T15:50:15+09:00"))
        with patch("time.sleep", return_value=None):
            with patch.dict(os.environ, {"KIS_APP_KEY": secret_key, "KIS_APP_SECRET": secret_val}, clear=False):
                with self.assertLogs("stock_system", level="WARNING") as cm_auth:
                    snap_auth = collector2.collect("2026-11-30T15:50:10+09:00", "1550")
        self.assertTrue(any("KIS_AUTH_EXPIRED_OR_REJECTED" in err for err in snap_auth["errors"]))
        joined_logs = "\n".join(cm_auth.output) + "\n".join(snap_auth["errors"])
        self.assertIn("KIS_AUTH_EXPIRED_OR_REJECTED", joined_logs)
        self.assertNotIn(secret_key, joined_logs)
        self.assertNotIn(secret_val, joined_logs)

    def _run_live_wired_runner(
        self,
        *,
        positions,
        snapshot,
        collect_exc=None,
        send_ok=True,
        disclosures=None,
    ):
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False))
            runner = self._new_briefing_runner()
            stack.enter_context(patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=MagicMock()))
            pm_cls = stack.enter_context(patch("src.engine.portfolio_manager.PortfolioManager"))
            if isinstance(positions, Exception):
                pm_cls.return_value.sync_portfolio_from_kiwoom.side_effect = positions
            else:
                pm_cls.return_value.sync_portfolio_from_kiwoom.return_value = positions
            col_cls = stack.enter_context(patch("src.notifications.market_briefing_data.MarketBriefingCollector"))
            if collect_exc is not None:
                col_cls.return_value.collect.side_effect = collect_exc
            else:
                col_cls.return_value.collect.return_value = snapshot
            dart_cls = stack.enter_context(patch("src.api.dart_api.DartAPIClient"))
            dart_cls.return_value.get_recent_disclosures_briefing.return_value = disclosures or []
            if send_ok:
                stack.enter_context(patch("src.notifications.gmail_notifier.GmailNotifier.send_email", return_value=True))
            else:
                stack.enter_context(patch("src.notifications.gmail_notifier.GmailNotifier.send_email", side_effect=RuntimeError("SMTP_DOWN")))
            return runner, runner.run()

    def test_15_stage_abc_scenario_1_account_ok_market_ok_via_cloud_runner(self):
        """15. Scenario 1: Account OK + Market OK runs end-to-end via CloudRunner.run()."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)
        runner, res = self._run_live_wired_runner(positions=self._valid_positions(), snapshot=self._valid_snapshot())
        self.assertEqual(res["status"], "SUCCESS")
        self.assertTrue(runner.state_adapter.has_dispatch_receipt(runner.run_id))
        cur_meta = json.loads(self.client.bucket("test-bucket").blob("stockbot-state/current.json")._data.decode("utf-8"))
        self.assertEqual(cur_meta["run_id"], "20261130_POSTMARKET_1550")
        self.assertTrue(cur_meta["manifest"]["metadata"]["postmarket_1550_synced"])

    def test_16_stage_abc_scenario_2_account_ok_market_fail_saves_account_and_allows_retry(self):
        """16. Scenario 2: Market quote missing leaves validated Stage A account bundle committed in GCS."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)
        bad_snap = {"quotes": {}, "flows": {}, "errors": ["KOSPI: KIS 지수 보완 실패 (KIS_CREDENTIALS_MISSING)"]}
        runner, res = self._run_live_wired_runner(positions=self._valid_positions(), snapshot=bad_snap)
        self.assertEqual(res["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertFalse(runner.state_adapter.has_dispatch_receipt(runner.run_id))
        cur_meta = json.loads(self.client.bucket("test-bucket").blob("stockbot-state/current.json")._data.decode("utf-8"))
        self.assertEqual(cur_meta["run_id"], "20261130_POSTMARKET_1550_ACCOUNT_SYNC")
        self.assertEqual(runner._detect_state(), _SM_FRESH)

    def test_17_stage_abc_scenario_3_account_fail_market_ok_aborts_before_gcs(self):
        """17. Scenario 3: Corrupt/empty live account positions fail closed and never overwrite prior 13:35 bundle."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            init_gen = self._seed_intraday_1335_bundle(runner0)
        with self.assertRaises(ValueError):
            self._run_live_wired_runner(positions=[], snapshot=self._valid_snapshot())
        blob = self.client.bucket("test-bucket").blob("stockbot-state/current.json")
        self.assertEqual(blob.generation, init_gen)
        cur_meta = json.loads(blob._data.decode("utf-8"))
        self.assertEqual(cur_meta["run_id"], "20261130_INTRADAY_1335")

    def test_18_stage_abc_scenario_4_account_fail_market_fail(self):
        """18. Scenario 4: Both account & market broken fails cleanly at Stage A without calling Stage B."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            init_gen = self._seed_intraday_1335_bundle(runner0)
        with patch("src.notifications.market_briefing_data.MarketBriefingCollector") as col_cls:
            with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
                with patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=MagicMock()):
                    with patch("src.engine.portfolio_manager.PortfolioManager") as pm_cls:
                        pm_cls.return_value.sync_portfolio_from_kiwoom.return_value = [{"stock_code": "BAD", "quantity": 0, "current_price": -5}]
                        runner = self._new_briefing_runner()
                        with self.assertRaises(ValueError):
                            runner.run()
        col_cls.return_value.collect.assert_not_called()
        self.assertEqual(self.client.bucket("test-bucket").blob("stockbot-state/current.json").generation, init_gen)

    def test_19_stage_abc_scenario_5_gcs_commit_failure_leaves_no_receipt_or_email(self):
        """19. Scenario 5: GCS commit failure in Stage A aborts cleanly without sending email or creating receipt."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)
            runner = self._new_briefing_runner()
            with ExitStack() as stack:
                stack.enter_context(patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=MagicMock()))
                pm_cls = stack.enter_context(patch("src.engine.portfolio_manager.PortfolioManager"))
                pm_cls.return_value.sync_portfolio_from_kiwoom.return_value = self._valid_positions()
                send_mock = stack.enter_context(patch("src.notifications.gmail_notifier.GmailNotifier.send_email", return_value=True))
                stack.enter_context(patch.object(runner.state_adapter, "create_and_upload_bundle", side_effect=RuntimeError("GCS_UPLOAD_ERROR")))
                with self.assertRaises(RuntimeError):
                    runner.run()
                send_mock.assert_not_called()
                self.assertFalse(runner.state_adapter.has_dispatch_receipt(runner.run_id))

    def test_20_stage_abc_scenario_6_briefing_send_failure_and_resume_recovery(self):
        """20. Scenario 6: Stage C email send failure keeps GCS bundle and resumes via _SM_RESUME on retry."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)
        with self.assertRaises(RuntimeError):
            self._run_live_wired_runner(positions=self._valid_positions(), snapshot=self._valid_snapshot(), send_ok=False)

        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            retry_runner = self._new_briefing_runner()
            self.assertEqual(retry_runner._detect_state(), "RESUME_PENDING_EMAIL")
            with patch("src.notifications.gmail_notifier.GmailNotifier.send_email", return_value=True) as send_mock:
                res_retry = retry_runner.run()
            self.assertEqual(res_retry["status"], "RESUME_PENDING_EMAIL")
            send_mock.assert_called_once()
            self.assertTrue(retry_runner.state_adapter.has_dispatch_receipt(retry_runner.run_id))

    def test_21_m30_job_entry_and_briefing_session_resolution(self):
        """21. m30_job_entry handles /app/m30 vs /app fallback safely, and --session maps briefing run IDs."""
        import m30_job_entry
        from cloud_runner import build_run_id, resolve_session_code

        with patch("pathlib.Path.exists", return_value=False):
            with patch("os.chdir") as chdir_mock, patch("os.execv") as execv_mock:
                m30_job_entry.run(["cloud_runner.py", "--mode", "POSTMARKET"], now=datetime.fromisoformat("2026-11-30T15:50:00+09:00"))
                chdir_mock.assert_called_once()
                execv_mock.assert_called_once()

        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            dt = datetime.fromisoformat("2026-11-30T15:50:00+09:00")
            self.assertEqual(resolve_session_code(dt, "POSTMARKET", "1550"), "1550")
            self.assertEqual(build_run_id(dt, "POSTMARKET", "1550"), "20261130_POSTMARKET_1550")
            with self.assertRaises(ValueError):
                resolve_session_code(dt, "INTRADAY", "1550")


if __name__ == "__main__":
    unittest.main(verbosity=2)
