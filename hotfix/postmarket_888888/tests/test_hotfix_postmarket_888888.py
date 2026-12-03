"""Option A postmarket '888888' hotfix verification tests against extracted prod 67fd7e35 /app/m30."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import requests

os.environ.setdefault("STOCKBOT_TEST_MODE", "1")
os.environ.setdefault("STOCKBOT_STATE_DIR", str(Path(tempfile.gettempdir()) / "stockbot_hotfix_test_state"))

ROOTFS_ORIG = Path(
    r"C:\Users\jooji\.gemini\antigravity\brain\c74a0577-fec2-472f-99b5-dfe99db8837e\scratch\prod_67fd7e35_rootfs"
)
ROOTFS_PATCHED = Path(
    r"C:\Users\jooji\.gemini\antigravity\brain\c74a0577-fec2-472f-99b5-dfe99db8837e\scratch\prod_67fd7e35_rootfs_patched"
)

M30_PATCHED = ROOTFS_PATCHED / "app" / "m30"
APP_PATCHED = ROOTFS_PATCHED / "app"

for p in (str(APP_PATCHED), str(M30_PATCHED)):
    if p in sys.path:
        sys.path.remove(p)
sys.path.insert(0, str(APP_PATCHED))
sys.path.insert(0, str(M30_PATCHED))

from src.notifications import market_briefing_data as mbd  # noqa: E402
from src.notifications import market_briefing_renderer as mbr  # noqa: E402

MarketBriefingCollector = mbd.MarketBriefingCollector
_safe_error_reason = mbd._safe_error_reason
assert_dispatchable = mbd.assert_dispatchable
parse_index = mbd.parse_index
provenance = mbr.provenance
render_market_briefing = mbr.render_market_briefing

KST = ZoneInfo("Asia/Seoul")
QUERIED_AT = datetime(2026, 12, 3, 15, 50, 25, tzinfo=KST)

DIAGNOSTIC_INDEX_BODIES = {
    ("KOSPI", "0", "001"): {
        "return_code": 0,
        "return_msg": "정상적으로 처리되었습니다",
        "cur_prc": "+5348.86",
        "pred_pre_sig": "2",
        "pred_pre": "+64.28",
        "flu_rt": "+1.22",
        "inds_cur_prc_tm": [
            {"tm_n": "888888", "cur_prc_n": "+5348.86", "pred_pre_sig_n": "2", "pred_pre_n": "+64.28", "flu_rt_n": "1.22"},
            {"tm_n": "153040", "cur_prc_n": "+5348.85", "pred_pre_sig_n": "2", "pred_pre_n": "+64.27", "flu_rt_n": "1.22"},
        ],
    },
    ("KOSDAQ", "1", "101"): {
        "return_code": 0,
        "return_msg": "정상적으로 처리되었습니다",
        "cur_prc": "+732.20",
        "pred_pre_sig": "2",
        "pred_pre": "+0.48",
        "flu_rt": "+0.07",
        "inds_cur_prc_tm": [
            {"tm_n": "888888", "cur_prc_n": "+732.20", "pred_pre_sig_n": "2", "pred_pre_n": "+0.48", "flu_rt_n": "0.07"},
            {"tm_n": "153250", "cur_prc_n": "+732.21", "pred_pre_sig_n": "2", "pred_pre_n": "+0.49", "flu_rt_n": "0.07"},
        ],
    },
    ("KOSPI200", "2", "201"): {
        "return_code": 0,
        "return_msg": "정상적으로 처리되었습니다",
        "cur_prc": "+831.29",
        "pred_pre_sig": "2",
        "pred_pre": "+10.73",
        "flu_rt": "+1.31",
        "inds_cur_prc_tm": [
            {"tm_n": "888888", "cur_prc_n": "+831.29", "pred_pre_sig_n": "2", "pred_pre_n": "+10.73", "flu_rt_n": "1.31"},
            {"tm_n": "153030", "cur_prc_n": "+831.30", "pred_pre_sig_n": "2", "pred_pre_n": "+10.74", "flu_rt_n": "1.31"},
        ],
    },
}


def _make_body(market="KOSPI", tm_n="888888", cur_prc_n=None):
    for (m, _, _), template in DIAGNOSTIC_INDEX_BODIES.items():
        if m == market:
            body = {
                **template,
                "inds_cur_prc_tm": [dict(template["inds_cur_prc_tm"][0]), dict(template["inds_cur_prc_tm"][1])],
            }
            body["inds_cur_prc_tm"][0]["tm_n"] = tm_n
            if cur_prc_n is not None:
                body["inds_cur_prc_tm"][0]["cur_prc_n"] = cur_prc_n
            return body
    raise AssertionError(f"Unknown market {market}")


def _sample_snapshot(quotes, session="1550", queried_at=QUERIED_AT):
    return {
        "session": session,
        "request_date": queried_at.date().isoformat(),
        "queried_at": queried_at.isoformat(),
        "quotes": quotes,
        "flows": {
            "KOSPI": {
                "market": "KOSPI",
                "foreign": "1234",
                "institution": "-456",
                "individual": "-778",
                "unit": "억원",
                "request_date": queried_at.date().isoformat(),
                "source_date": None,
                "source_time": None,
                "queried_at": queried_at.isoformat(),
                "source": "KIWOOM ka10051 · KRX · 금액",
                "final": False,
                "status": "AVAILABLE",
            },
            "KOSDAQ": {
                "market": "KOSDAQ",
                "foreign": "-120",
                "institution": "85",
                "individual": "35",
                "unit": "억원",
                "request_date": queried_at.date().isoformat(),
                "source_date": None,
                "source_time": None,
                "queried_at": queried_at.isoformat(),
                "source": "KIWOOM ka10051 · KRX · 금액",
                "final": False,
                "status": "AVAILABLE",
            },
        },
        "errors": [],
        "source_contract_verified": None,
    }


def _sample_holdings(queried_at=QUERIED_AT):
    return [
        {
            "stock_code": "005930",
            "stock_name": "삼성전자",
            "current_price": "55000",
            "daily_change": "500",
            "daily_change_pct": "0.9174",
            "pnl_amount": "100000",
            "pnl_pct": "2.00",
            "source": "KIWOOM kt00018",
            "queried_at": queried_at.isoformat(),
            "price_date": None,
            "source_time": None,
        }
    ]


def _run_session_in_rootfs(rootfs: Path, session_code: str, tm_n: str, ts_iso: str, previous_json=None):
    code = r"""
import json, sys, unittest.mock
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

rootfs = Path(sys.argv[1])
session_code = sys.argv[2]
tm_n = sys.argv[3]
ts_iso = sys.argv[4]
previous = json.loads(sys.argv[5]) if sys.argv[5] != "NONE" else None

sys.path.insert(0, str(rootfs / "app"))
sys.path.insert(0, str(rootfs / "app" / "m30"))

from src.notifications import market_briefing_data as mbd
from src.notifications import market_briefing_renderer as mbr

KST = ZoneInfo("Asia/Seoul")
queried_at = datetime.fromisoformat(ts_iso)

bodies = {
    ("0", "001"): {
        "return_code": 0, "cur_prc": "+5348.86", "pred_pre_sig": "2", "pred_pre": "+64.28", "flu_rt": "+1.22",
        "inds_cur_prc_tm": [{"tm_n": tm_n, "cur_prc_n": "+5348.86"}],
    },
    ("1", "101"): {
        "return_code": 0, "cur_prc": "+732.20", "pred_pre_sig": "2", "pred_pre": "+0.48", "flu_rt": "+0.07",
        "inds_cur_prc_tm": [{"tm_n": tm_n, "cur_prc_n": "+732.20"}],
    },
    ("2", "201"): {
        "return_code": 0, "cur_prc": "+831.29", "pred_pre_sig": "2", "pred_pre": "+10.73", "flu_rt": "+1.31",
        "inds_cur_prc_tm": [{"tm_n": tm_n, "cur_prc_n": "+831.29"}],
    },
}

def fake_post(url, **kwargs):
    headers = kwargs.get("headers") or {}
    body = kwargs.get("json") or {}
    api_id = headers.get("api-id")
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"cont-yn": "N"}
    if api_id == "ka20001":
        resp.json.return_value = bodies[(body["mrkt_tp"], body["inds_cd"])]
        return resp
    if api_id == "ka10051":
        expected_cd = "001" if body["mrkt_tp"] == "0" else "101"
        resp.json.return_value = {
            "return_code": "0",
            "inds_netprps": [{"inds_cd": expected_cd, "frgnr_netprps": "100", "orgn_netprps": "50", "ind_netprps": "-150"}],
        }
        return resp
    raise AssertionError(f"Unexpected api_id {api_id} / url {url}")

kiwoom = MagicMock()
kiwoom.access_token = "LIVE_MOCK_TOKEN"
http = MagicMock()
http.post.side_effect = fake_post
collector = mbd.MarketBriefingCollector(kiwoom, session=http, clock=lambda: queried_at)
with patch("src.notifications.market_briefing_data.time.sleep"):
    snap = collector.collect(queried_at, session_code)
mbd.assert_dispatchable(snap)
holdings = [{
    "stock_code": "005930", "stock_name": "삼성전자",
    "current_price": "55000", "daily_change": "500", "daily_change_pct": "0.9174",
    "pnl_amount": "100000", "pnl_pct": "2.00", "source": "KIWOOM kt00018",
    "queried_at": queried_at.isoformat(), "price_date": None, "source_time": None,
}]
html = mbr.render_market_briefing(snap, holdings, previous=previous)
print(json.dumps({
    "data_file": mbd.__file__,
    "renderer_file": mbr.__file__,
    "snapshot": snap,
    "html": html,
}, ensure_ascii=False))
"""
    env = dict(os.environ)
    env.pop("KIS_APP_KEY", None)
    env.pop("KIS_APP_SECRET", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["STOCKBOT_TEST_MODE"] = "1"
    env["STOCKBOT_STATE_DIR"] = str(Path(tempfile.gettempdir()) / "stockbot_hotfix_test_state")
    res = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(rootfs),
            session_code,
            tm_n,
            ts_iso,
            json.dumps(previous_json, ensure_ascii=False) if previous_json else "NONE",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    return json.loads(res.stdout)


class HotfixOptionAVerificationTest(unittest.TestCase):
    def test_01_888888_with_matching_price_passes_in_postmarket(self):
        expected = {
            "KOSPI": ("5348.86", "64.28", "1.22"),
            "KOSDAQ": ("732.20", "0.48", "0.07"),
            "KOSPI200": ("831.29", "10.73", "1.31"),
        }
        quotes = {}
        for market, exp in expected.items():
            parsed = parse_index(
                _make_body(market=market, tm_n="888888"),
                market,
                QUERIED_AT,
                allow_closing_sentinel=True,
            )
            self.assertEqual(parsed["status"], "AVAILABLE")
            self.assertEqual((parsed["price"], parsed["change"], parsed["pct"]), exp)
            self.assertIsNone(parsed["source_time"])
            self.assertIsNone(parsed["price_date"])
            self.assertFalse(parsed["final"])
            quotes[market] = parsed

        assert_dispatchable(_sample_snapshot(quotes))

    def test_02_888888_with_mismatched_price_is_rejected(self):
        mismatched = {"KOSPI": "+5348.85", "KOSDAQ": "+732.21", "KOSPI200": "+831.30"}
        for market, bad_price in mismatched.items():
            with self.subTest(market=market):
                with self.assertRaisesRegex(ValueError, "Index top price/time-series mismatch"):
                    parse_index(
                        _make_body(market=market, tm_n="888888", cur_prc_n=bad_price),
                        market,
                        QUERIED_AT,
                        allow_closing_sentinel=True,
                    )

    def test_03_invalid_hour_259999_is_rejected(self):
        for market in ("KOSPI", "KOSDAQ", "KOSPI200"):
            with self.subTest(market=market):
                with self.assertRaises(ValueError):
                    parse_index(_make_body(market=market, tm_n="259999"), market, QUERIED_AT, allow_closing_sentinel=True)

    def test_04_invalid_minute_126500_is_rejected(self):
        for market in ("KOSPI", "KOSDAQ", "KOSPI200"):
            with self.subTest(market=market):
                with self.assertRaises(ValueError):
                    parse_index(_make_body(market=market, tm_n="126500"), market, QUERIED_AT, allow_closing_sentinel=True)

    def test_05_intraday_133500_passes_with_source_time_preserved(self):
        for market in ("KOSPI", "KOSDAQ", "KOSPI200"):
            with self.subTest(market=market):
                parsed = parse_index(_make_body(market=market, tm_n="133500"), market, QUERIED_AT)
                self.assertEqual(parsed["source_time"], "133500")
                self.assertEqual(parsed["status"], "AVAILABLE")

    def test_06_unsupported_sentinel_777777_is_strictly_rejected(self):
        for market in ("KOSPI", "KOSDAQ", "KOSPI200"):
            with self.subTest(market=market):
                with self.assertRaises(ValueError):
                    parse_index(_make_body(market=market, tm_n="777777"), market, QUERIED_AT, allow_closing_sentinel=True)

    def test_07_renderer_hides_888888_999999_and_invalid_stamps(self):
        quotes = {
            market: parse_index(_make_body(market=market, tm_n="888888"), market, QUERIED_AT, allow_closing_sentinel=True)
            for market in ("KOSPI", "KOSDAQ", "KOSPI200")
        }
        html = render_market_briefing(_sample_snapshot(quotes), _sample_holdings())
        self.assertIn("기준시각 미제공", html)
        self.assertNotIn("88:88:88", html)
        self.assertNotIn("99:99:99", html)

        for bad_stamp in (None, "", "888888", "999999", "777777", "259999", "126500", "abc123"):
            with self.subTest(bad_stamp=bad_stamp):
                prov = provenance({"queried_at": QUERIED_AT.isoformat(), "source_time": bad_stamp})
                self.assertIn("기준시각 미제공", prov)
                self.assertNotIn("88:88:88", prov)
                self.assertNotIn("99:99:99", prov)
                self.assertNotIn("25:99:99", prov)
                self.assertNotIn("12:65:00", prov)

    def test_08_renderer_displays_normal_intraday_source_time(self):
        quotes = {
            market: parse_index(_make_body(market=market, tm_n="133500"), market, QUERIED_AT)
            for market in ("KOSPI", "KOSDAQ", "KOSPI200")
        }
        html = render_market_briefing(_sample_snapshot(quotes), _sample_holdings())
        self.assertIn("기준시각 13:35:00", html)
        prov = provenance(quotes["KOSPI"])
        self.assertIn("기준시각 13:35:00", prov)

    def test_09_collect_logs_safe_reason_and_succeeds_for_postmarket_sentinels_without_kis(self):
        redacted = _safe_error_reason(
            ValueError("bad auth Authorization: Bearer SECRET123 token=MY_TOKEN app_key=MY_KEY")
        )
        self.assertIn("ValueError:", redacted)
        self.assertNotIn("SECRET123", redacted)
        self.assertNotIn("MY_TOKEN", redacted)
        self.assertNotIn("MY_KEY", redacted)

        def _run_collect(tm_n, session_code="1550"):
            def fake_post(url, **kwargs):
                self.assertTrue(url.startswith("https://api.kiwoom.com/"), f"Unexpected non-Kiwoom POST: {url}")
                headers = kwargs.get("headers") or {}
                body = kwargs.get("json") or {}
                api_id = headers.get("api-id")
                resp = MagicMock()
                resp.status_code = 200
                resp.headers = {"cont-yn": "N"}
                if api_id == "ka20001":
                    for (m, mt, cd), _ in DIAGNOSTIC_INDEX_BODIES.items():
                        if (mt, cd) == (body["mrkt_tp"], body["inds_cd"]):
                            resp.json.return_value = _make_body(market=m, tm_n=tm_n)
                            return resp
                if api_id == "ka10051":
                    expected_cd = "001" if body["mrkt_tp"] == "0" else "101"
                    resp.json.return_value = {
                        "return_code": "0",
                        "inds_netprps": [
                            {"inds_cd": expected_cd, "frgnr_netprps": "100", "orgn_netprps": "50", "ind_netprps": "-150"}
                        ],
                    }
                    return resp
                raise AssertionError(f"Unexpected api_id: {api_id}")

            kiwoom = MagicMock()
            kiwoom.access_token = "LIVE_MOCK_TOKEN"
            http = MagicMock()
            http.post.side_effect = fake_post
            collector = MarketBriefingCollector(kiwoom, session=http, clock=lambda: QUERIED_AT)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("KIS_APP_KEY", None)
                os.environ.pop("KIS_APP_SECRET", None)
                with patch("src.notifications.market_briefing_data.time.sleep"):
                    snap = collector.collect(QUERIED_AT, session_code)
            self.assertEqual(http.get.call_count, 0)
            return snap

        for sentinel in ("888888", "999999"):
            snap_ok = _run_collect(sentinel, "1550")
            assert_dispatchable(snap_ok)
            html = render_market_briefing(snap_ok, _sample_holdings())
            self.assertIn("5,348.86", html)
            self.assertIn("732.20", html)
            self.assertIn("831.29", html)
            self.assertNotIn("88:88:88", html)
            self.assertNotIn("99:99:99", html)

        # Intraday 0935/1335 must strictly reject 888888 and 999999
        for session_code in ("0935", "1335"):
            for sentinel in ("888888", "999999"):
                snap_intra_bad = _run_collect(sentinel, session_code)
                self.assertEqual(len(snap_intra_bad["quotes"]), 0)

        # Unsupported 777777 fails and logs concrete secret-free ValueError reason
        with patch("src.notifications.market_briefing_data.logger") as mock_logger:
            snap_bad = _run_collect("777777", "1550")
        self.assertEqual(len(snap_bad["quotes"]), 0)
        self.assertEqual(mock_logger.warning.call_count, 3)
        for call in mock_logger.warning.call_args_list:
            reason = call.args[2]
            self.assertIn("ValueError:", reason)
            self.assertIn("unconverted data remains: 777", reason)

    def test_10_json_credentials_masked(self):
        cases = [
            ("access_token", '{"access_token": "DUMMY_JSON_AT"}', "DUMMY_JSON_AT"),
            ("app_key", '{"app_key": "DUMMY_JSON_AK"}', "DUMMY_JSON_AK"),
            ("app_secret", '{"app_secret": "DUMMY_JSON_AS"}', "DUMMY_JSON_AS"),
            ("refresh_token", '{"refresh_token": "DUMMY_JSON_RT"}', "DUMMY_JSON_RT"),
            ("secretkey", '{"secretkey": "DUMMY_JSON_SK"}', "DUMMY_JSON_SK"),
        ]
        for label, payload, secret_val in cases:
            with self.subTest(label=label):
                out = _safe_error_reason(ValueError(payload))
                self.assertIn("[REDACTED]", out)
                self.assertNotIn(secret_val, out)

    def test_11_quoted_password_with_spaces_masked(self):
        for raw, leaked_parts in [
            ('password="DUMMY SPACE PASS"', ("DUMMY", "SPACE", "PASS")),
            ("password='DUMMY SINGLE SPACE'", ("DUMMY", "SINGLE", "SPACE")),
            ('passwd="DUMMY \\"ESCAPED\\" PASS"', ("DUMMY", "ESCAPED", "PASS")),
        ]:
            with self.subTest(raw=raw):
                out = _safe_error_reason(ValueError(raw))
                self.assertIn("[REDACTED]", out)
                for part in leaked_parts:
                    self.assertNotIn(part, out)

    def test_12_bearer_and_auth_scheme_masked(self):
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkdW1teV91c2VyIn0.DUMMY_SIG_12345"
        cases = [
            ("Authorization: Bearer DUMMY_BEARER_1", ("DUMMY_BEARER_1",)),
            ('"authorization": "Bearer DUMMY BEARER 2"', ("DUMMY", "BEARER 2")),
            ("Bearer DUMMY_BEARER_3", ("DUMMY_BEARER_3",)),
            ("Authorization: Basic DUMMY_BASIC_4", ("DUMMY_BASIC_4",)),
            (f"invalid jwt {jwt_tok}", (jwt_tok, "DUMMY_SIG_12345")),
        ]
        for raw, secrets in cases:
            with self.subTest(raw=raw):
                out = _safe_error_reason(ValueError(raw))
                self.assertIn("[REDACTED]", out)
                for s in secrets:
                    self.assertNotIn(s, out)

    def test_13_url_query_credentials_masked(self):
        out = _safe_error_reason(
            ValueError("https://api.example/x?appkey=DUMMY_Q_AK&secretkey=DUMMY_Q_SK&access_token=DUMMY_Q_AT&ok=1")
        )
        for s in ("DUMMY_Q_AK", "DUMMY_Q_SK", "DUMMY_Q_AT"):
            self.assertNotIn(s, out)
        self.assertIn("[REDACTED]", out)
        self.assertIn("ok=1", out)

    def test_14_multiple_mixed_credentials_in_single_message_masked(self):
        raw = (
            'Authorization: Bearer DUMMY_MIX_B1 '
            '{"access_token": "DUMMY_MIX_AT", "app_key": "DUMMY_MIX_AK", "app_secret": "DUMMY_MIX_AS"} '
            'password="DUMMY MIX PASS" https://api.example/cb?refresh_token=DUMMY_MIX_RT'
        )
        out = _safe_error_reason(ValueError(raw))
        for s in ("DUMMY_MIX_B1", "DUMMY_MIX_AT", "DUMMY_MIX_AK", "DUMMY_MIX_AS", "DUMMY", "MIX", "PASS", "DUMMY_MIX_RT"):
            self.assertNotIn(s, out)
        self.assertIn("[REDACTED]", out)

    def test_15_normal_value_error_diagnostics_preserved(self):
        for msg in (
            "unconverted data remains: 888",
            "Index top price/time-series mismatch",
            "Live Kiwoom token required",
        ):
            with self.subTest(msg=msg):
                out = _safe_error_reason(ValueError(msg))
                self.assertEqual(out, f"ValueError: {msg}")
                self.assertNotIn("[REDACTED]", out)

    def test_16_requests_exception_hides_url_and_response_body(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = '{"access_token": "DUMMY_BODY_TOK", "app_secret": "DUMMY_BODY_SEC"}'
        http_err = requests.exceptions.HTTPError(
            "401 Client Error for url: https://api.example/x?appkey=DUMMY_URL_AK&access_token=DUMMY_URL_AT",
            response=mock_resp,
        )
        out_http = _safe_error_reason(http_err)
        self.assertEqual(out_http, "HTTPError(HTTP 401)")
        for s in ("DUMMY_BODY_TOK", "DUMMY_BODY_SEC", "DUMMY_URL_AK", "DUMMY_URL_AT", "api.example"):
            self.assertNotIn(s, out_http)

        timeout_err = requests.exceptions.Timeout("Read timed out: https://api.example/x?secretkey=DUMMY_TO_SK")
        out_timeout = _safe_error_reason(timeout_err)
        self.assertEqual(out_timeout, "Timeout")
        self.assertNotIn("DUMMY_TO_SK", out_timeout)
        self.assertNotIn("api.example", out_timeout)

    def test_17_intraday_0935_json_and_html_identical_before_vs_after(self):
        ts_iso = "2026-12-03T09:35:15+09:00"
        orig = _run_session_in_rootfs(ROOTFS_ORIG, "0935", "093501", ts_iso)
        patched = _run_session_in_rootfs(ROOTFS_PATCHED, "0935", "093501", ts_iso)
        self.assertEqual(orig["snapshot"], patched["snapshot"])
        self.assertEqual(orig["html"], patched["html"])
        self.assertIn("기준시각 09:35:01", patched["html"])

    def test_18_intraday_1335_json_and_html_identical_before_vs_after(self):
        morning_orig = _run_session_in_rootfs(ROOTFS_ORIG, "0935", "093501", "2026-12-03T09:35:15+09:00")["snapshot"]
        ts_iso = "2026-12-03T13:35:15+09:00"
        orig = _run_session_in_rootfs(ROOTFS_ORIG, "1335", "133501", ts_iso, previous_json=morning_orig)
        patched = _run_session_in_rootfs(ROOTFS_PATCHED, "1335", "133501", ts_iso, previous_json=morning_orig)
        self.assertEqual(orig["snapshot"], patched["snapshot"])
        self.assertEqual(orig["html"], patched["html"])
        self.assertIn("기준시각 13:35:01", patched["html"])

    def test_19_m30_import_path_resolution_and_non_target_immutability(self):
        self.assertEqual(Path(mbd.__file__).resolve(), (M30_PATCHED / "src/notifications/market_briefing_data.py").resolve())
        self.assertEqual(Path(mbr.__file__).resolve(), (M30_PATCHED / "src/notifications/market_briefing_renderer.py").resolve())

        changed = []
        for p in sorted(ROOTFS_ORIG.rglob("*")):
            if p.is_file():
                rel = p.relative_to(ROOTFS_ORIG).as_posix()
                h1 = hashlib.sha256(p.read_bytes()).hexdigest()
                h2 = hashlib.sha256((ROOTFS_PATCHED / rel).read_bytes()).hexdigest()
                if h1 != h2:
                    changed.append(rel)
        self.assertEqual(
            changed,
            [
                "app/m30/src/notifications/market_briefing_data.py",
                "app/m30/src/notifications/market_briefing_renderer.py",
            ],
        )

    def test_20_999999_above_888888_live_shape_passes_postmarket_unmodified(self):
        quotes = {}
        for (market, _, _), template in DIAGNOSTIC_INDEX_BODIES.items():
            body = {
                **template,
                "inds_cur_prc_tm": [
                    {
                        "tm_n": "999999",
                        "cur_prc_n": template["cur_prc"],
                        "pred_pre_sig_n": template["pred_pre_sig"],
                        "pred_pre_n": template["pred_pre"],
                        "flu_rt_n": template["flu_rt"].lstrip("+"),
                    },
                    dict(template["inds_cur_prc_tm"][0]),
                    dict(template["inds_cur_prc_tm"][1]),
                ],
            }
            parsed = parse_index(body, market, QUERIED_AT, allow_closing_sentinel=True)
            self.assertIsNone(parsed["source_time"])
            self.assertIsNone(parsed["price_date"])
            self.assertFalse(parsed["final"])
            quotes[market] = parsed

        snap = _sample_snapshot(quotes)
        assert_dispatchable(snap)
        html = render_market_briefing(snap, _sample_holdings())
        self.assertIn("기준시각 미제공", html)
        self.assertNotIn("99:99:99", html)
        self.assertNotIn("88:88:88", html)

    def test_21_999999_standalone_requires_price_and_change_match(self):
        parsed = parse_index(_make_body(market="KOSPI", tm_n="999999"), "KOSPI", QUERIED_AT, allow_closing_sentinel=True)
        self.assertIsNone(parsed["source_time"])
        self.assertIsNone(parsed["price_date"])
        self.assertFalse(parsed["final"])

        with self.assertRaisesRegex(ValueError, "Index top price/time-series mismatch"):
            parse_index(
                _make_body(market="KOSPI", tm_n="999999", cur_prc_n="+5348.85"),
                "KOSPI",
                QUERIED_AT,
                allow_closing_sentinel=True,
            )

        bad_change_body = _make_body(market="KOSPI", tm_n="999999")
        bad_change_body["inds_cur_prc_tm"][0]["pred_pre_n"] = "+64.00"
        with self.assertRaisesRegex(ValueError, "Index closing sentinel change mismatch"):
            parse_index(bad_change_body, "KOSPI", QUERIED_AT, allow_closing_sentinel=True)

    def test_22_999999_and_888888_mismatch_between_rows_is_blocked(self):
        base = DIAGNOSTIC_INDEX_BODIES[("KOSPI", "0", "001")]
        mismatch_price_body = {
            **base,
            "inds_cur_prc_tm": [
                {"tm_n": "999999", "cur_prc_n": "+5348.86", "pred_pre_sig_n": "2", "pred_pre_n": "+64.28"},
                {"tm_n": "888888", "cur_prc_n": "+5348.80", "pred_pre_sig_n": "2", "pred_pre_n": "+64.28"},
            ],
        }
        with self.assertRaisesRegex(ValueError, "Index closing sentinel price mismatch"):
            parse_index(mismatch_price_body, "KOSPI", QUERIED_AT, allow_closing_sentinel=True)

        mismatch_change_body = {
            **base,
            "inds_cur_prc_tm": [
                {"tm_n": "999999", "cur_prc_n": "+5348.86", "pred_pre_sig_n": "2", "pred_pre_n": "+64.28"},
                {"tm_n": "888888", "cur_prc_n": "+5348.86", "pred_pre_sig_n": "2", "pred_pre_n": "+64.10"},
            ],
        }
        with self.assertRaisesRegex(ValueError, "Index closing sentinel change mismatch"):
            parse_index(mismatch_change_body, "KOSPI", QUERIED_AT, allow_closing_sentinel=True)

    def test_23_sentinels_blocked_when_intraday_or_default(self):
        for tm_n in ("888888", "999999"):
            with self.subTest(tm_n=tm_n):
                with self.assertRaisesRegex(ValueError, "Closing time sentinel not allowed outside POSTMARKET"):
                    parse_index(_make_body(market="KOSPI", tm_n=tm_n), "KOSPI", QUERIED_AT)


if __name__ == "__main__":
    unittest.main()
