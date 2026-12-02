"""Isolated unit and integration tests for M30 API resilience and decoupled postmarket stages.

Covers all 12 scenarios without network, GCS, Gmail, or live broker side effects.
"""
from __future__ import annotations

import errno
import io
import json
import logging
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
            "errors": [
                "KOSPI: 키움(ka20001) 지수 조회/검증 실패 (ValueError)",
                "KOSDAQ: 키움(ka20001) 지수 조회/검증 실패 (ValueError)",
            ],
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
        bad_snap = {"quotes": {}, "flows": {}, "errors": ["KOSPI: 키움(ka20001) 지수 조회/검증 실패 (RequestException)"]}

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
        self.assertEqual(status_b["provider_errors"], ["KOSPI: 키움(ka20001) 지수 조회/검증 실패 (RequestException)"])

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

    def test_14_scenario_7_kiwoom_only_without_kis_credentials_succeeds(self):
        """14. Scenario 7: With zero KIS credentials in env, Kiwoom-only MarketBriefingCollector & rendering succeed."""
        from src.notifications.market_briefing_data import (
            MarketBriefingCollector,
            account_holdings,
            assert_dispatchable,
        )
        from src.notifications.market_briefing_renderer import render_market_briefing

        kiwoom = MagicMock()
        kiwoom.access_token = "LIVE_MOCK_KW"
        http = MagicMock()

        index_bodies = {
            ("0", "001"): {"return_code": "0", "cur_prc": "2500.00", "pred_pre": "12.50", "pred_pre_sig": "2", "flu_rt": "0.50", "inds_cur_prc_tm": [{"tm_n": "153000", "cur_prc_n": "2500.00"}]},
            ("1", "101"): {"return_code": "0", "cur_prc": "720.00", "pred_pre": "3.20", "pred_pre_sig": "2", "flu_rt": "0.45", "inds_cur_prc_tm": [{"tm_n": "153000", "cur_prc_n": "720.00"}]},
            ("2", "201"): {"return_code": "0", "cur_prc": "330.00", "pred_pre": "1.50", "pred_pre_sig": "2", "flu_rt": "0.46", "inds_cur_prc_tm": [{"tm_n": "153000", "cur_prc_n": "330.00"}]},
        }
        flow_bodies = {
            "0": {"return_code": "0", "inds_netprps": [{"inds_cd": "001", "frgnr_netprps": "1200", "orgn_netprps": "800", "ind_netprps": "-1900"}]},
            "1": {"return_code": "0", "inds_netprps": [{"inds_cd": "101", "frgnr_netprps": "300", "orgn_netprps": "150", "ind_netprps": "-420"}]},
        }

        def post_router(url, **kwargs):
            api_id = (kwargs.get("headers") or {}).get("api-id")
            body = kwargs.get("json") or {}
            resp = MagicMock()
            resp.status_code = 200
            resp.headers = {"cont-yn": "N"}
            if api_id == "ka20001":
                resp.json.return_value = index_bodies[(body["mrkt_tp"], body["inds_cd"])]
            elif api_id == "ka10051":
                resp.json.return_value = flow_bodies[body["mrkt_tp"]]
            else:
                raise AssertionError(f"Unexpected Kiwoom API: {api_id}")
            return resp

        http.post.side_effect = post_router
        collector = MarketBriefingCollector(kiwoom, session=http, clock=lambda: datetime.fromisoformat("2026-11-30T15:50:15+09:00"))
        clean_env = {k: v for k, v in os.environ.items() if "KIS" not in k.upper()}
        with patch.dict(os.environ, clean_env, clear=True), patch("time.sleep", return_value=None):
            snap = collector.collect("2026-11-30T15:50:10+09:00", "1550")
            assert_dispatchable(snap)
            html = render_market_briefing(snap, account_holdings(self._valid_positions()))

        self.assertEqual(snap["errors"], [])
        self.assertEqual(snap["provider_mode"], "KIWOOM_ONLY")
        self.assertTrue(all("api.kiwoom.com" in c.args[0] for c in http.post.call_args_list))
        self.assertFalse(http.get.called)
        self.assertIn('data-report-kind="MARKET_BRIEFING"', html)
        self.assertNotIn("KIS", html)
        self.assertNotIn("선물", html)

        # Also run end-to-end CloudRunner.run() with zero KIS env vars present
        with patch.dict(os.environ, clean_env, clear=True):
            with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
                runner0 = self._new_briefing_runner()
                self._seed_intraday_1335_bundle(runner0)
            runner, res = self._run_live_wired_runner(positions=self._valid_positions(), snapshot=snap)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertTrue(runner.state_adapter.has_dispatch_receipt(runner.run_id))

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
        """16. Scenario 2: Kiwoom market quote failure leaves validated Stage A account bundle committed in GCS."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)
        bad_snap = {"quotes": {}, "flows": {}, "errors": ["KOSPI: 키움(ka20001) 지수 조회/검증 실패 (RequestException)"]}
        runner, res = self._run_live_wired_runner(positions=self._valid_positions(), snapshot=bad_snap)
        self.assertEqual(res["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertFalse(runner.state_adapter.has_dispatch_receipt(runner.run_id))
        cur_meta = json.loads(self.client.bucket("test-bucket").blob("stockbot-state/current.json")._data.decode("utf-8"))
        self.assertEqual(cur_meta["run_id"], "20261130_POSTMARKET_1550_ACCOUNT_SYNC")
        self.assertTrue(cur_meta["manifest"]["metadata"]["postmarket_1550_synced"])
        self.assertEqual(runner._detect_state(), _SM_FRESH)

    def test_17_stage_abc_scenario_3_account_fail_market_ok_aborts_before_gcs(self):
        """17. Scenario 3: Corrupt/empty/missing-avg account fails closed, never commits GCS, and records Stage B OK."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            init_gen = self._seed_intraday_1335_bundle(runner0)
        bad_avg_pos = self._valid_positions()
        bad_avg_pos[0]["avg_buy_price"] = 0
        with self.assertRaises(ValueError):
            self._run_live_wired_runner(positions=bad_avg_pos, snapshot=self._valid_snapshot())
        blob = self.client.bucket("test-bucket").blob("stockbot-state/current.json")
        self.assertEqual(blob.generation, init_gen)
        cur_meta = json.loads(blob._data.decode("utf-8"))
        self.assertEqual(cur_meta["run_id"], "20261130_INTRADAY_1335")
        status_path = self.state_dir / "logs" / "stage_status_20261130_POSTMARKET_1550.json"
        status_doc = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(status_doc["stages"], {"account_sync": "FAILED", "market_quotes": "SUCCESS", "briefing": "SKIPPED"})
        self.assertEqual(status_doc["failure_stage"], "ACCOUNT_SYNC")
        self.assertFalse(status_doc["postmarket_1550_synced"])
        self.assertFalse(runner0.state_adapter.has_dispatch_receipt("20261130_POSTMARKET_1550"))

    def test_18_stage_abc_scenario_4_account_fail_market_fail(self):
        """18. Scenario 4: Both Kiwoom account & Kiwoom market broken records BOTH stage failures independently."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            init_gen = self._seed_intraday_1335_bundle(runner0)
        bad_snap = {"quotes": {}, "flows": {}, "errors": ["KOSPI: 키움(ka20001) 지수 조회/검증 실패 (Timeout)"]}
        with self.assertRaises(ValueError):
            self._run_live_wired_runner(
                positions=[{"stock_code": "BAD", "quantity": 0, "current_price": -5}],
                snapshot=bad_snap,
            )
        self.assertEqual(self.client.bucket("test-bucket").blob("stockbot-state/current.json").generation, init_gen)
        status_path = self.state_dir / "logs" / "stage_status_20261130_POSTMARKET_1550.json"
        status_doc = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(status_doc["stages"], {"account_sync": "FAILED", "market_quotes": "FAILED", "briefing": "SKIPPED"})
        self.assertEqual(status_doc["failure_stage"], "ACCOUNT_SYNC_AND_MARKET_QUOTES")
        self.assertIn("QUOTE:KOSPI", status_doc["missing_markets"])
        self.assertFalse(status_doc["postmarket_1550_synced"])

    def test_19_stage_abc_scenario_5_gcs_commit_failure_leaves_no_receipt_or_email(self):
        """19. Scenario 5b: GCS commit failure in Stage A aborts cleanly without sending email or creating receipt."""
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

    def test_19b_stage_abc_scenario_5_partial_index_missing_holds_briefing_keeps_account(self):
        """19b. Scenario 5: Partial index omission (KOSDAQ missing) preserves Stage A account bundle and holds briefing."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)
        partial_snap = self._valid_snapshot()
        partial_snap["quotes"].pop("KOSDAQ")
        partial_snap["errors"].append("KOSDAQ: 키움(ka20001) 지수 조회/검증 실패 (ValueError)")
        runner, res = self._run_live_wired_runner(positions=self._valid_positions(), snapshot=partial_snap)
        self.assertEqual(res["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertIn("QUOTE:KOSDAQ", res["missing_markets"])
        self.assertNotIn("QUOTE:KOSPI", res["missing_markets"])
        self.assertFalse(runner.state_adapter.has_dispatch_receipt(runner.run_id))
        cur_meta = json.loads(self.client.bucket("test-bucket").blob("stockbot-state/current.json")._data.decode("utf-8"))
        self.assertEqual(cur_meta["run_id"], "20261130_POSTMARKET_1550_ACCOUNT_SYNC")

    def test_20_stage_abc_scenario_6_dedup_stage_a_and_resume_recovery(self):
        """20. Scenario 6: Stage A is not duplicated on retry after Stage B failure; Stage C resume/completion prevents duplicate email."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)

        sync_calls = {"count": 0}
        email_calls = {"count": 0}
        bad_snap = {"quotes": {}, "flows": {}, "errors": ["KOSPI: 키움(ka20001) 지수 조회/검증 실패 (Timeout)"]}
        good_snap = self._valid_snapshot()

        def count_sync():
            sync_calls["count"] += 1
            return self._valid_positions()

        def run_attempt(snapshot, send_ok=True):
            with ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False))
                runner = self._new_briefing_runner()
                stack.enter_context(patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=MagicMock()))
                pm_cls = stack.enter_context(patch("src.engine.portfolio_manager.PortfolioManager"))
                pm_cls.return_value.sync_portfolio_from_kiwoom.side_effect = count_sync
                col_cls = stack.enter_context(patch("src.notifications.market_briefing_data.MarketBriefingCollector"))
                col_cls.return_value.collect.return_value = snapshot
                dart_cls = stack.enter_context(patch("src.api.dart_api.DartAPIClient"))
                dart_cls.return_value.get_recent_disclosures_briefing.return_value = []

                def send_side_effect(*_args, **_kwargs):
                    if not send_ok:
                        raise RuntimeError("SMTP_DOWN")
                    email_calls["count"] += 1
                    return True

                stack.enter_context(patch("src.notifications.gmail_notifier.GmailNotifier.send_email", side_effect=send_side_effect))
                return runner, runner.run()

        # Attempt 1: Stage A OK, Stage B FAIL -> commits Stage A once
        r1, res1 = run_attempt(bad_snap)
        self.assertEqual(res1["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertEqual(sync_calls["count"], 1)
        gen_after_a = self.client.bucket("test-bucket").blob("stockbot-state/current.json").generation

        # Attempt 2: Retry while Stage B still fails -> reuses Stage A bundle (no duplicate sync or GCS Stage A write)
        r2, res2 = run_attempt(bad_snap)
        self.assertEqual(res2["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertTrue(res2["account_sync_reused"])
        self.assertEqual(sync_calls["count"], 1)
        self.assertEqual(self.client.bucket("test-bucket").blob("stockbot-state/current.json").generation, gen_after_a)
        self.assertEqual(email_calls["count"], 0)

        # Attempt 3: Stage B recovers, Stage C SMTP fails after Stage C commit -> sync still 1
        with self.assertRaises(RuntimeError):
            run_attempt(good_snap, send_ok=False)
        self.assertEqual(sync_calls["count"], 1)
        self.assertEqual(email_calls["count"], 0)

        # Attempt 4: Resume email-only (_SM_RESUME) -> sends email once & creates receipt
        r4, res4 = run_attempt(good_snap, send_ok=True)
        self.assertEqual(res4["status"], "RESUME_PENDING_EMAIL")
        self.assertEqual(sync_calls["count"], 1)
        self.assertEqual(email_calls["count"], 1)
        self.assertTrue(r4.state_adapter.has_dispatch_receipt(r4.run_id))

        # Attempt 5: Re-run after completion -> ALREADY_COMPLETED (zero duplicate sync, zero duplicate email)
        r5, res5 = run_attempt(good_snap, send_ok=True)
        self.assertEqual(res5["status"], _SM_ALREADY_COMPLETED)
        self.assertEqual(sync_calls["count"], 1)
        self.assertEqual(email_calls["count"], 1)

    def test_22_scenario_8_no_kis_creds_market_fail_logs_kiwoom_error_only(self):
        """22. Scenario 8: Without KIS credentials, Kiwoom market failure saves Stage A and records only Kiwoom errors (zero KIS mentions)."""
        from src.notifications.market_briefing_data import MarketBriefingCollector

        clean_env = {k: v for k, v in os.environ.items() if "KIS" not in k.upper()}
        clean_env["STOCKBOT_REPORT_PROFILE"] = "MARKET_BRIEFING"
        with patch.dict(os.environ, clean_env, clear=True):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)

            kiwoom_mock = MagicMock()
            kiwoom_mock.access_token = "LIVE_MOCK_KW"
            http = MagicMock()
            kw_err = MagicMock()
            kw_err.status_code = 200
            kw_err.headers = {"cont-yn": "N"}
            kw_err.json.return_value = {"return_code": "1"}
            http.post.return_value = kw_err

            with ExitStack() as stack:
                stack.enter_context(patch("time.sleep", return_value=None))
                stack.enter_context(patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=kiwoom_mock))
                pm_cls = stack.enter_context(patch("src.engine.portfolio_manager.PortfolioManager"))
                pm_cls.return_value.sync_portfolio_from_kiwoom.return_value = self._valid_positions()
                col = MarketBriefingCollector(kiwoom_mock, session=http, clock=lambda: datetime.fromisoformat("2026-11-30T15:50:15+09:00"))
                stack.enter_context(patch("src.notifications.market_briefing_data.MarketBriefingCollector", return_value=col))
                runner = self._new_briefing_runner()
                with self.assertLogs("stock_system", level="WARNING") as cm_logs:
                    res = runner.run()

        self.assertEqual(res["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertIn("QUOTE:KOSPI", res["missing_markets"])
        self.assertTrue(any("ka20001" in err or "키움" in err for err in res["provider_errors"]))
        status_text = (self.state_dir / "logs" / "stage_status_20261130_POSTMARKET_1550.json").read_text(encoding="utf-8")
        combined = status_text + "\n" + "\n".join(cm_logs.output)
        for forbidden in ("KIS", "koreainvestment", "KIS_CREDENTIALS", "KIS_AUTH"):
            self.assertNotIn(forbidden, combined)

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

    def test_23_main_exit_code_and_warning_on_partial_account_synced_briefing_failed(self):
        """23. main() exits 1 and logs Stage A SUCCESS + Stage B FAILED on PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED; exits 0 on SUCCESS."""
        import cloud_runner

        partial_res = {
            "status": "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED",
            "account_sync_bundle_path": "stockbot-state/bundles/a.zip",
            "postmarket_1550_synced": True,
            "error_code": "BRIEFING_CORE_QUOTES_MISSING",
            "missing_markets": ["QUOTE:KOSDAQ"],
        }
        mock_runner = MagicMock()
        mock_runner.run.return_value = partial_res
        with patch.object(sys, "argv", ["cloud_runner.py", "--mode", "POSTMARKET", "--bucket", "test-bucket"]):
            with patch.object(cloud_runner, "CloudRunner", return_value=mock_runner):
                with self.assertLogs("stock_system", level="ERROR") as cm:
                    with self.assertRaises(SystemExit) as cm_exit:
                        cloud_runner.main()
        self.assertEqual(cm_exit.exception.code, 1)
        joined = "\n".join(cm.output)
        self.assertIn("PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED", joined)
        self.assertIn("account_sync=SUCCESS", joined)
        self.assertIn("market_briefing=FAILED", joined)

        mock_runner.run.return_value = {"status": "SUCCESS"}
        with patch.object(sys, "argv", ["cloud_runner.py", "--mode", "POSTMARKET", "--bucket", "test-bucket"]):
            with patch.object(cloud_runner, "CloudRunner", return_value=mock_runner):
                with self.assertRaises(SystemExit) as cm_ok:
                    cloud_runner.main()
        self.assertEqual(cm_ok.exception.code, 0)

    def test_24_stage_status_persists_to_gcs_and_cloud_logging_without_masking_errors(self):
        """24. stage_status emits prefix-free single-line JSON to stdout and persists to GCS/local without masking primary errors."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner0 = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner0)

        stage_blob = self.client.bucket("test-bucket").blob("stockbot-state/stage_status/20261130_POSTMARKET_1550.json")
        local_stage = self.state_dir / "logs" / "stage_status_20261130_POSTMARKET_1550.json"

        # 1) Stage A fails AND GCS stage_status upload also fails -> primary error preserved, secrets redacted, pure stdout JSON logged
        orig_upload = _MockBlob.upload_from_string

        def failing_stage_upload(blob_self, data, *args, **kwargs):
            if "stage_status/" in blob_self.name:
                raise RuntimeError("STAGE_STATUS_GCS_DOWN")
            return orig_upload(blob_self, data, *args, **kwargs)

        stdout_a = io.StringIO()
        with patch.object(_MockBlob, "upload_from_string", side_effect=failing_stage_upload, autospec=True):
            with patch("sys.stdout", stdout_a):
                with self.assertRaises(ValueError) as err_a:
                    self._run_live_wired_runner(
                        positions=ValueError("bad account token=SECRET123 Authorization: Bearer SECRET_TOK_999"),
                        snapshot=self._valid_snapshot(),
                    )
        self.assertIn("bad account", str(err_a.exception))
        lines_a = [ln for ln in stdout_a.getvalue().splitlines() if ln.strip().startswith("{")]
        self.assertEqual(len(lines_a), 1)
        self.assertTrue(lines_a[0].startswith("{") and lines_a[0].endswith("}"))
        doc_a = json.loads(lines_a[0])
        self.assertEqual(doc_a["severity"], "ERROR")
        self.assertEqual(doc_a["event"], "STOCKBOT_STAGE_STATUS")
        self.assertNotIn("SECRET123", lines_a[0])
        self.assertNotIn("SECRET_TOK_999", lines_a[0])

        # 2) Stage B fails -> pure stdout JSON (severity=ERROR), local JSON, and GCS durable object match identically
        bad_snap = {"quotes": {}, "flows": {}, "errors": ["KOSPI: 키움(ka20001) 실패 token=MY_SEC"]}
        stdout_b = io.StringIO()
        with patch("sys.stdout", stdout_b):
            _, res_b = self._run_live_wired_runner(positions=self._valid_positions(), snapshot=bad_snap)
        self.assertEqual(res_b["status"], "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED")
        self.assertTrue(stage_blob.exists())
        lines_b = [ln for ln in stdout_b.getvalue().splitlines() if ln.strip().startswith("{")]
        self.assertEqual(len(lines_b), 1)
        doc_b_stdout = json.loads(lines_b[0])
        doc_b_gcs = json.loads(stage_blob.download_as_bytes().decode("utf-8"))
        doc_b_local = json.loads(local_stage.read_text(encoding="utf-8"))
        self.assertEqual(doc_b_stdout, doc_b_gcs)
        self.assertEqual(doc_b_stdout, doc_b_local)
        self.assertEqual(doc_b_stdout["severity"], "ERROR")
        self.assertEqual(doc_b_stdout["stages"], {"account_sync": "SUCCESS", "market_quotes": "FAILED", "briefing": "SKIPPED"})
        self.assertNotIn("MY_SEC", lines_b[0])

        # 3) Stage C fails (SMTP_DOWN) -> severity=ERROR, failure_stage=BRIEFING_DISPATCH
        stdout_c = io.StringIO()
        with patch("sys.stdout", stdout_c):
            with self.assertRaises(RuntimeError):
                self._run_live_wired_runner(positions=self._valid_positions(), snapshot=self._valid_snapshot(), send_ok=False)
        lines_c = [ln for ln in stdout_c.getvalue().splitlines() if ln.strip().startswith("{")]
        self.assertEqual(len(lines_c), 1)
        doc_c = json.loads(lines_c[0])
        self.assertEqual(doc_c["severity"], "ERROR")
        self.assertEqual(doc_c["stages"], {"account_sync": "SUCCESS", "market_quotes": "SUCCESS", "briefing": "FAILED"})
        self.assertEqual(doc_c["failure_stage"], "BRIEFING_DISPATCH")

        # 4) Full success -> severity=INFO pure stdout JSON, existing file logging remains intact
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner_ok = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(runner_ok)
        stdout_ok = io.StringIO()
        with patch("sys.stdout", stdout_ok):
            with self.assertLogs("stock_system", level="INFO") as cm_info:
                _, res_ok = self._run_live_wired_runner(positions=self._valid_positions(), snapshot=self._valid_snapshot())
        self.assertEqual(res_ok["status"], "SUCCESS")
        lines_ok = [ln for ln in stdout_ok.getvalue().splitlines() if ln.strip().startswith("{")]
        self.assertEqual(len(lines_ok), 1)
        doc_ok = json.loads(lines_ok[0])
        self.assertEqual(doc_ok["severity"], "INFO")
        self.assertIsNone(doc_ok["failure_stage"])
        self.assertEqual(doc_ok["stages"], {"account_sync": "SUCCESS", "market_quotes": "SUCCESS", "briefing": "SUCCESS"})
        stock_logger = logging.getLogger("stock_system")
        self.assertTrue(any(isinstance(h, logging.FileHandler) for h in stock_logger.handlers))
        self.assertTrue(any("[CloudRunner]" in ln or "StockSystem" in ln or "CloudRunner" in ln for ln in cm_info.output))

    def test_25_kiwoom_briefing_pacing_enforces_034s_across_ka20001_ka10051_and_pagination(self):
        """25. MarketBriefingCollector paces every ka20001, ka10051, and paginated call at >= 0.34s (<= 3 req/s)."""
        from src.notifications.market_briefing_data import KIWOOM_MIN_INTERVAL_SEC, MarketBriefingCollector

        self.assertGreaterEqual(KIWOOM_MIN_INTERVAL_SEC, 0.34)
        src_text = (BASE_DIR / "src" / "notifications" / "market_briefing_data.py").read_text(encoding="utf-8")
        self.assertNotIn("time.sleep(.25)", src_text)

        clock_now = [100.0]
        sleeps = []
        call_times = []

        def fake_monotonic():
            return clock_now[0]

        def fake_sleep(sec):
            sleeps.append(sec)
            clock_now[0] += sec

        index_bodies = {
            ("0", "001"): {"return_code": "0", "cur_prc": "2500.00", "pred_pre": "12.50", "pred_pre_sig": "2", "flu_rt": "0.50", "inds_cur_prc_tm": [{"tm_n": "153000", "cur_prc_n": "2500.00"}]},
            ("1", "101"): {"return_code": "0", "cur_prc": "720.00", "pred_pre": "3.20", "pred_pre_sig": "2", "flu_rt": "0.45", "inds_cur_prc_tm": [{"tm_n": "153000", "cur_prc_n": "720.00"}]},
            ("2", "201"): {"return_code": "0", "cur_prc": "330.00", "pred_pre": "1.50", "pred_pre_sig": "2", "flu_rt": "0.46", "inds_cur_prc_tm": [{"tm_n": "153000", "cur_prc_n": "330.00"}]},
        }

        def fake_post(url, **kwargs):
            call_times.append(clock_now[0])
            clock_now[0] += 0.05  # Simulate fast HTTP round-trip < 0.34s
            headers = kwargs.get("headers") or {}
            body = kwargs.get("json") or {}
            api_id = headers.get("api-id")
            resp = MagicMock()
            resp.status_code = 200
            if api_id == "ka20001":
                resp.headers = {"cont-yn": "N"}
                resp.json.return_value = index_bodies[(body["mrkt_tp"], body["inds_cd"])]
            elif api_id == "ka10051" and body["mrkt_tp"] == "0" and headers.get("cont-yn") == "N":
                resp.headers = {"cont-yn": "Y", "next-key": "PAGE_2"}
                resp.json.return_value = {"return_code": "0", "inds_netprps": [{"inds_cd": "999", "frgnr_netprps": "0", "orgn_netprps": "0"}]}
            elif api_id == "ka10051" and body["mrkt_tp"] == "0":
                resp.headers = {"cont-yn": "N"}
                resp.json.return_value = {"return_code": "0", "inds_netprps": [{"inds_cd": "001", "frgnr_netprps": "100", "orgn_netprps": "50", "ind_netprps": "-150"}]}
            else:
                resp.headers = {"cont-yn": "N"}
                resp.json.return_value = {"return_code": "0", "inds_netprps": [{"inds_cd": "101", "frgnr_netprps": "20", "orgn_netprps": "10", "ind_netprps": "-30"}]}
            return resp

        kiwoom = MagicMock()
        kiwoom.access_token = "LIVE_MOCK_KW"
        http = MagicMock()
        http.post.side_effect = fake_post

        collector = MarketBriefingCollector(
            kiwoom,
            session=http,
            clock=lambda: datetime.fromisoformat("2026-11-30T15:50:15+09:00"),
            monotonic=fake_monotonic,
        )
        with patch("src.notifications.market_briefing_data.time.sleep", side_effect=fake_sleep):
            snap = collector.collect("2026-11-30T15:50:10+09:00", "1550")

        self.assertEqual(snap["errors"], [])
        self.assertEqual(len(call_times), 6)  # 3 indices + 2 KOSPI flow pages + 1 KOSDAQ flow page
        self.assertEqual(len(sleeps), 5)
        deltas = [call_times[i + 1] - call_times[i] for i in range(len(call_times) - 1)]
        for delta in deltas:
            self.assertGreaterEqual(delta, 0.34 - 1e-9)

    def test_26_stage_status_masks_all_secret_types_formats_and_nested_structures(self):
        """26. _write_stage_status recursively masks all secret patterns across stdout, local JSON, and GCS JSON."""
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            runner = self._new_briefing_runner()

        secrets = [
            "VAL_ACCESS_TOK_101",
            "VAL_REFRESH_TOK_102",
            "VAL_ID_TOK_103",
            "VAL_API_KEY_104",
            "VAL_API_DASH_KEY_105",
            "VAL_APIKEY_106",
            "VAL_APP_KEY_107",
            "VAL_APPKEY_108",
            "VAL_APP_SECRET_109",
            "VAL_APPSECRET_110",
            "VAL_CLIENT_SECRET_111",
            "VAL_SECRET_112",
            "VAL_PASSWORD_113",
            "VAL_PASSWD_114",
            "VAL_BEARER_JWT_115",
            "VAL_JSON_SPACE_116",
            "VAL_KV_SPACE_117",
        ]
        payload = {
            "stages": {"account_sync": "SUCCESS", "market_quotes": "FAILED", "briefing": "SKIPPED"},
            "failure_stage": "MARKET_QUOTES",
            "error_code": f"api_key={secrets[3]} reason=timeout_ka20001",
            "error_detail": (
                f'{{"Access_Token": "{secrets[15]}", "refresh_token": "{secrets[1]}"}} '
                f'id_token={secrets[2]} API-KEY="{secrets[16]}" apikey={secrets[5]} Authorization: Bearer {secrets[14]}'
            ),
            "provider_errors": [
                f"app_key={secrets[6]} app_secret={secrets[8]} endpoint=ka20001",
                f"appkey={secrets[7]} appsecret={secrets[9]} client_secret={secrets[10]}",
                f"secret={secrets[11]} password={secrets[12]} passwd='{secrets[13]}' status=503",
            ],
            "nested_context": {
                "access_token": secrets[0],
                "auth_header": {"Authorization": f"Bearer {secrets[14]}"},
                "items": [
                    {"api-key": secrets[4], "note": "keep_diagnostic_context"},
                    f'{{"passwd": "{secrets[13]}"}}',
                ],
            },
        }
        stdout_cap = io.StringIO()
        with patch("sys.stdout", stdout_cap):
            local_path = runner._write_stage_status(payload)

        raw_stdout = stdout_cap.getvalue().strip()
        stdout_doc = json.loads(raw_stdout)
        local_doc = json.loads(local_path.read_text(encoding="utf-8"))
        gcs_blob = self.client.bucket("test-bucket").blob(f"stockbot-state/stage_status/{runner.run_id}.json")
        gcs_doc = json.loads(gcs_blob.download_as_bytes().decode("utf-8"))

        self.assertEqual(stdout_doc, local_doc)
        self.assertEqual(stdout_doc, gcs_doc)
        self.assertEqual(stdout_doc["severity"], "ERROR")
        self.assertIn("reason=timeout_ka20001", stdout_doc["error_code"])
        self.assertIn("endpoint=ka20001", stdout_doc["provider_errors"][0])
        self.assertEqual(stdout_doc["nested_context"]["access_token"], "[REDACTED]")
        self.assertEqual(stdout_doc["nested_context"]["auth_header"]["Authorization"], "Bearer [REDACTED]")
        self.assertEqual(stdout_doc["nested_context"]["items"][0]["api-key"], "[REDACTED]")
        self.assertEqual(stdout_doc["nested_context"]["items"][0]["note"], "keep_diagnostic_context")

        for blob_text in (raw_stdout, local_path.read_text(encoding="utf-8"), gcs_blob.download_as_bytes().decode("utf-8")):
            for sec in secrets:
                self.assertNotIn(sec, blob_text)



    def test_27_market_briefing_skips_legacy_full_analysis_and_artifacts(self):
        """27. MARKET_BRIEFING은 V4 전체 분석, 종목별 정밀조회, SHADOW 유지보수, Excel/CSV 생성을 실행하지 않는다."""
        import types
        from src.api.dart_api import DartAPIClient
        from src.api.real_market_api import RealMarketAPIClient
        from src.engine.trading_engine import TradingEngine
        from src.runtime.runtime_scheduler import RuntimeScheduler

        positions = self._valid_positions()
        snapshot = self._valid_snapshot()

        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False):
            seed_runner = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(seed_runner)

        dart_client = MagicMock(spec=DartAPIClient)
        dart_client.get_recent_disclosures_briefing.return_value = []
        legacy_main = types.ModuleType("main")
        legacy_main.run_post_market_analysis = Mock(name="run_post_market_analysis")

        with ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, {"main": legacy_main}))
            per_stock_candles = stack.enter_context(
                patch.object(RealMarketAPIClient, "get_real_daily_candles")
            )
            trading_analysis = stack.enter_context(
                patch.object(TradingEngine, "analyze_stock")
            )
            shadow_maintenance = stack.enter_context(
                patch.object(RuntimeScheduler, "_execute_outcome_maintenance")
            )
            excel_export = stack.enter_context(patch.object(pd.DataFrame, "to_excel"))
            csv_export = stack.enter_context(patch.object(pd.DataFrame, "to_csv"))
            stack.enter_context(
                patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING"}, clear=False)
            )
            stack.enter_context(
                patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=MagicMock())
            )
            portfolio_cls = stack.enter_context(
                patch("src.engine.portfolio_manager.PortfolioManager")
            )
            portfolio_cls.return_value.sync_portfolio_from_kiwoom.return_value = positions
            collector_cls = stack.enter_context(
                patch("src.notifications.market_briefing_data.MarketBriefingCollector")
            )
            collector_cls.return_value.collect.return_value = snapshot
            stack.enter_context(
                patch("src.api.dart_api.DartAPIClient", return_value=dart_client)
            )
            send_email = stack.enter_context(
                patch("src.notifications.gmail_notifier.GmailNotifier.send_email", return_value=True)
            )

            runner = self._new_briefing_runner()
            result = runner.run()

        self.assertEqual(result["status"], "SUCCESS")
        self.assertTrue(runner.state_adapter.has_dispatch_receipt(runner.run_id))
        portfolio_cls.return_value.sync_portfolio_from_kiwoom.assert_called_once()
        collector_cls.return_value.collect.assert_called_once()
        dart_client.get_recent_disclosures_briefing.assert_called_once_with(
            positions,
            target_date="20261130",
            allow_latest_financial_fallback=False,
            include_financial_summary=False,
        )
        send_email.assert_called_once()

        legacy_main.run_post_market_analysis.assert_not_called()
        per_stock_candles.assert_not_called()
        trading_analysis.assert_not_called()
        dart_client.get_financial_statement.assert_not_called()
        shadow_maintenance.assert_not_called()
        excel_export.assert_not_called()
        csv_export.assert_not_called()

    def test_28_stage_a_real_portfolio_manager_and_reconciler_boundary(self):
        """28. Stage A real PortfolioManager+PortfolioReconciler allows held-only 5-bar ATR date lookup, blocks 60-bar/TradingEngine, and preserves prewrite validation order."""
        import importlib
        from src.api.real_market_api import RealMarketAPIClient
        from src.engine.portfolio_manager import PortfolioManager
        from src.engine.portfolio_reconciler import PortfolioReconciler
        from src.engine.trading_engine import TradingEngine

        pm_mod = importlib.import_module("src.engine.portfolio_manager")

        positions = [
            {
                "stock_code": "000490",
                "stock_name": "대동",
                "quantity": 10,
                "avg_buy_price": 9000.0,
                "current_price": 10000,
                "raw_balance_price": 10000,
                "raw_cur_prc_str": "10000",
                "raw_pred_close_str": "9800",
                "fallback_used": False,
                "current_price_source": "KIWOOM_CUR_PRC",
                "total_invested": 90000.0,
                "eval_pnl_pct": 10.0,
                "account_eval_pnl_amount": "9000",
                "account_eval_pnl_pct": "10.0",
                "account_eval_amount": "100000",
                "account_purchase_amount": "90000",
                "account_fees": "500",
                "account_tax": "500",
                "account_queried_at": "2026-11-30T15:50:10+09:00",
            },
            {
                "stock_code": "005930",
                "stock_name": "삼성전자",
                "quantity": 5,
                "avg_buy_price": 60000.0,
                "current_price": 62000,
                "raw_balance_price": 62000,
                "raw_cur_prc_str": "62000",
                "raw_pred_close_str": "61000",
                "fallback_used": False,
                "current_price_source": "KIWOOM_CUR_PRC",
                "total_invested": 300000.0,
                "eval_pnl_pct": 3.0,
                "account_eval_pnl_amount": "9000",
                "account_eval_pnl_pct": "3.0",
                "account_eval_amount": "310000",
                "account_purchase_amount": "300000",
                "account_fees": "500",
                "account_tax": "500",
                "account_queried_at": "2026-11-30T15:50:10+09:00",
            },
        ]
        snapshot = self._valid_snapshot()

        header_21 = [
            "TICKER", "EXCHANGE", "NAME", "QTY", "AVG_PRICE", "REF_CLOSE",
            "STOP_PRICE", "STATUS", "BASE_DATE", "ENABLED", "TARGET1", "TARGET2",
            "TARGET_SOURCE", "TARGET_BASE_DATE", "STRATEGY_STATUS", "STRATEGY_WARNING",
            "ATR14", "BUY_TRAILING_DIST", "SELL_TRAILING_DIST", "ATR_BASE_DATE", "HOLDING_EPISODE",
        ]
        sheet_rows = [
            header_21,
            ["'000490", "KRX", "대동", "10", "9000", "9800", "8500", "ACTIVE", "2026-11-27", "TRUE", "11000", "12000", "MANUAL", "2026-11-27", "NORMAL", "", "300", "180", "120", "", ""],
            ["'005930", "KRX", "삼성전자", "5", "60000", "61000", "55000", "ACTIVE", "2026-11-27", "TRUE", "70000", "75000", "MANUAL", "2026-11-27", "NORMAL", "", "1500", "900", "600", "2026-11-27", ""],
        ]

        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING", "STOCKBOT_STATE_DIR": str(self.state_dir)}, clear=False):
            seed_runner = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(seed_runner)

        kiwoom_client = MagicMock()
        kiwoom_client.is_valid_key.return_value = True
        kiwoom_client.get_account_positions.return_value = positions

        call_order: list[str] = []
        candle_calls: list[tuple[str, int]] = []
        orig_validate = pm_mod.validate_live_account_positions
        orig_db_tx = PortfolioManager._update_portfolio_in_single_transaction
        orig_reconcile = PortfolioReconciler.reconcile

        def spy_validate(raw_positions, **kwargs):
            call_order.append("validate")
            return orig_validate(raw_positions, **kwargs)

        def spy_db_tx(pm_self, pos_list):
            call_order.append("db_tx")
            return orig_db_tx(pm_self, pos_list)

        def spy_reconcile(rec_self, live_pos, **kwargs):
            call_order.append("reconcile")
            return orig_reconcile(rec_self, live_pos, **kwargs)

        def fake_get_candles(_self, stock_code, count=60):
            candle_calls.append((stock_code, count))
            return [
                {"stk_date": "20261126", "close_price": 9700},
                {"stk_date": "20261127", "close_price": 9800},
            ]

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING", "STOCKBOT_STATE_DIR": str(self.state_dir)}, clear=False))
            stack.enter_context(patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=kiwoom_client))
            stack.enter_context(patch.object(pm_mod, "validate_live_account_positions", side_effect=spy_validate))
            stack.enter_context(patch.object(PortfolioManager, "_update_portfolio_in_single_transaction", autospec=True, side_effect=spy_db_tx))
            stack.enter_context(patch.object(PortfolioReconciler, "reconcile", autospec=True, side_effect=spy_reconcile))
            stack.enter_context(patch("src.engine.portfolio_reconciler.get_google_access_token", return_value="MOCK_TOKEN"))
            stack.enter_context(patch.object(PortfolioReconciler, "read_remote_config", return_value=sheet_rows))
            stack.enter_context(patch.object(PortfolioReconciler, "update_header_if_needed", return_value=None))
            stack.enter_context(patch.object(PortfolioReconciler, "write_remote_config", return_value=21))
            stack.enter_context(patch.object(RealMarketAPIClient, "get_real_daily_candles", autospec=True, side_effect=fake_get_candles))
            trading_analysis = stack.enter_context(patch.object(TradingEngine, "analyze_stock"))
            held_status = stack.enter_context(patch.object(PortfolioManager, "get_held_portfolio_status"))
            col_cls = stack.enter_context(patch("src.notifications.market_briefing_data.MarketBriefingCollector"))
            col_cls.return_value.collect.return_value = snapshot
            dart_cls = stack.enter_context(patch("src.api.dart_api.DartAPIClient"))
            dart_cls.return_value.get_recent_disclosures_briefing.return_value = []
            stack.enter_context(patch("src.notifications.gmail_notifier.GmailNotifier.send_email", return_value=True))

            runner = self._new_briefing_runner()
            result = runner.run()

        self.assertEqual(result["status"], "SUCCESS")
        self.assertTrue(runner.state_adapter.has_dispatch_receipt(runner.run_id))

        # Held-only conditional 5-bar lookup allowed; 60-bar and full TradingEngine forbidden.
        self.assertEqual(candle_calls, [("000490", 5)])
        self.assertTrue(all(code in {"000490", "005930"} and cnt == 5 for code, cnt in candle_calls))
        trading_analysis.assert_not_called()
        held_status.assert_not_called()

        # Pre-write validation -> single DB transaction -> PortfolioReconciler order preserved.
        self.assertEqual(call_order, ["validate", "db_tx", "reconcile"])
        db_rows = self.db.execute_query("SELECT stock_code, quantity FROM portfolio_positions ORDER BY stock_code")
        self.assertEqual([(r["stock_code"], r["quantity"]) for r in db_rows], [("000490", 10), ("005930", 5)])
        live_snap_path = self.state_dir / "data" / "PORTFOLIO_LIVE.json"
        self.assertTrue(live_snap_path.exists())
        live_snap = json.loads(live_snap_path.read_text(encoding="utf-8"))
        self.assertEqual(live_snap["sync_status"], "SUCCESS")
        self.assertEqual(live_snap["holdings_count"], 2)

        # Fail-closed check: duplicate account row aborts BEFORE DB write, reconciler, or GCS commit.
        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING", "STOCKBOT_STATE_DIR": str(self.state_dir)}, clear=False):
            runner_dup = CloudRunner(
                report_mode="POSTMARKET",
                bucket_name="test-bucket",
                storage_client=self.client,
                state_dir=self.state_dir,
                asof_dt=datetime.fromisoformat("2026-12-01T15:50:10+09:00"),
                report_session="1550",
            )
            gen_before = self.client.bucket("test-bucket").blob("stockbot-state/current.json").generation
            kiwoom_dup = MagicMock()
            kiwoom_dup.is_valid_key.return_value = True
            kiwoom_dup.get_account_positions.return_value = [dict(positions[0]), dict(positions[0])]
            with ExitStack() as stack:
                stack.enter_context(patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=kiwoom_dup))
                db_tx_spy = stack.enter_context(patch.object(PortfolioManager, "_update_portfolio_in_single_transaction", wraps=orig_db_tx, autospec=True))
                rec_spy = stack.enter_context(patch.object(PortfolioReconciler, "reconcile", wraps=orig_reconcile, autospec=True))
                col_dup = stack.enter_context(patch("src.notifications.market_briefing_data.MarketBriefingCollector"))
                col_dup.return_value.collect.return_value = snapshot
                with self.assertRaises(ValueError) as dup_exc:
                    runner_dup.run()
            self.assertIn("INVALID_LIVE_ACCOUNT_POSITIONS", str(dup_exc.exception))
            db_tx_spy.assert_not_called()
            rec_spy.assert_not_called()
            self.assertEqual(self.client.bucket("test-bucket").blob("stockbot-state/current.json").generation, gen_before)

    def test_29_stage_c_real_dart_client_disclosure_boundary(self):
        """29. Stage C real DartAPIClient queries held-stock disclosures, preserves title/rcept_no/link, blocks get_financial_statement(), Excel/CSV, and SHADOW maintenance."""
        from src.api.dart_api import DartAPIClient
        from src.runtime.runtime_scheduler import RuntimeScheduler

        positions = [
            *self._valid_positions(),
            {
                "stock_code": "161510",
                "stock_name": "PLUS 고배당주",
                "quantity": 5,
                "avg_buy_price": 14000,
                "current_price": 14500,
                "raw_balance_price": 14500,
                "raw_cur_prc_str": "14500",
                "raw_pred_close_str": "14400",
                "fallback_used": False,
                "current_price_source": "KIWOOM_CUR_PRC",
                "total_invested": 70000.0,
                "eval_pnl_pct": 3.29,
                "account_eval_pnl_amount": "2300",
                "account_eval_pnl_pct": "3.29",
                "account_eval_amount": "72500",
                "account_purchase_amount": "70000",
                "account_fees": "100",
                "account_tax": "100",
                "account_queried_at": "2026-11-30T15:50:10+09:00",
            },
        ]
        snapshot = self._valid_snapshot()

        with patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING", "STOCKBOT_STATE_DIR": str(self.state_dir)}, clear=False):
            seed_runner = self._new_briefing_runner()
            self._seed_intraday_1335_bundle(seed_runner)

        real_dart = DartAPIClient(api_key="TEST_DART_KEY")
        dart_http_calls: list[tuple[str, dict]] = []
        captured_html: list[str] = []

        def fake_dart_get(url, params=None, **_kwargs):
            params = dict(params or {})
            dart_http_calls.append((url, params))
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith("/list.json"):
                if params.get("corp_code") == "00109286":
                    resp.json.return_value = {
                        "status": "000",
                        "list": [
                            {"report_nm": "2026년 반기보고서", "rcept_no": "20261130000101", "rcept_dt": "20261130"},
                            {"report_nm": "단일판매ㆍ공급계약체결", "rcept_no": "20261130000102", "rcept_dt": "20261130"},
                        ],
                    }
                else:
                    resp.json.return_value = {"status": "013", "list": []}
            elif url.endswith("/fnlttSinglAcntAll.json"):
                resp.json.return_value = {"status": "013", "message": "조회된 데이타가 없습니다."}
            else:
                raise AssertionError(f"Unexpected DART endpoint: {url}")
            return resp

        def capture_send_email(**kwargs):
            captured_html.append(kwargs["html_content"])
            return True

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"STOCKBOT_REPORT_PROFILE": "MARKET_BRIEFING", "STOCKBOT_STATE_DIR": str(self.state_dir)}, clear=False))
            stack.enter_context(patch("src.api.kiwoom_api.KiwoomAPIClient", return_value=MagicMock()))
            pm_cls = stack.enter_context(patch("src.engine.portfolio_manager.PortfolioManager"))
            pm_cls.return_value.sync_portfolio_from_kiwoom.return_value = positions
            col_cls = stack.enter_context(patch("src.notifications.market_briefing_data.MarketBriefingCollector"))
            col_cls.return_value.collect.return_value = snapshot
            stack.enter_context(patch("src.api.dart_api.DartAPIClient", return_value=real_dart))
            stack.enter_context(patch("src.api.dart_api.requests.get", side_effect=fake_dart_get))
            broad_fin_spy = stack.enter_context(patch.object(real_dart, "get_financial_statement", wraps=real_dart.get_financial_statement))
            target_fin_spy = stack.enter_context(patch.object(real_dart, "_fetch_financial_target", wraps=real_dart._fetch_financial_target))
            shadow_maintenance = stack.enter_context(patch.object(RuntimeScheduler, "_execute_outcome_maintenance"))
            excel_export = stack.enter_context(patch.object(pd.DataFrame, "to_excel"))
            csv_export = stack.enter_context(patch.object(pd.DataFrame, "to_csv"))
            stack.enter_context(patch("src.notifications.gmail_notifier.GmailNotifier.send_email", side_effect=capture_send_email))

            runner = self._new_briefing_runner()
            result = runner.run()

        self.assertEqual(result["status"], "SUCCESS")
        self.assertTrue(runner.state_adapter.has_dispatch_receipt(runner.run_id))

        list_calls = [(u, p) for u, p in dart_http_calls if u.endswith("/list.json")]
        self.assertEqual(len(list_calls), 1)
        self.assertEqual(list_calls[0][1]["corp_code"], "00109286")
        self.assertEqual(list_calls[0][1]["bgn_de"], "20261130")

        # Broad get_financial_statement and targeted CFS/OFS queries are both 0 when include_financial_summary=False.
        broad_fin_spy.assert_not_called()
        target_fin_spy.assert_not_called()
        fin_calls = [p for u, p in dart_http_calls if u.endswith("/fnlttSinglAcntAll.json")]
        self.assertEqual(fin_calls, [])

        excel_export.assert_not_called()
        csv_export.assert_not_called()
        shadow_maintenance.assert_not_called()

        self.assertEqual(len(captured_html), 1)
        html_out = captured_html[0]
        self.assertIn("2026년 반기보고서", html_out)
        self.assertIn("단일판매ㆍ공급계약체결", html_out)
        self.assertIn('data-disclosure-id="20261130000101"', html_out)
        self.assertIn('data-disclosure-id="20261130000102"', html_out)
        self.assertIn("https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261130000101", html_out)
        self.assertIn("https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261130000102", html_out)
        # Market briefing renderer displays title/receipt/link only (no summary/impact/guide prose).
        for unrendered in ("정기보고서 접수", "수주 모멘텀", "트레일링 손절선"):
            self.assertNotIn(unrendered, html_out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
