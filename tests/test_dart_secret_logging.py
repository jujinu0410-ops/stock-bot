import logging
import unittest
from unittest.mock import MagicMock, patch

import requests

from src.api.dart_api import (
    REDACTED_DART_KEY,
    DartAPIClient,
    format_dart_exception,
    sanitize_dart_secret,
)
from src.utils.logger import logger as stock_logger

DUMMY_DART_KEY = "DUMMY_DART_SECRET_KEY_20261202"


class _ListLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(self.format(record))


class TestDartSecretLogging(unittest.TestCase):
    def _capture_stock_logs(self):
        handler = _ListLogHandler()
        handler.setLevel(logging.DEBUG)
        stock_logger.addHandler(handler)
        self.addCleanup(lambda: stock_logger.removeHandler(handler))
        return handler

    def test_sanitize_and_format_mask_all_crtfc_key_forms(self):
        cases = [
            f"HTTPSConnectionPool: Max retries exceeded with url: /api/list.json?crtfc_key={DUMMY_DART_KEY}&corp_code=00123456",
            f"https://opendart.fss.or.kr/api/corpCode.xml?crtfc_key%3D{DUMMY_DART_KEY}%26foo=1",
            f"{{'crtfc_key': '{DUMMY_DART_KEY}', 'corp_code': '00123456'}}",
            f"Unexpected upstream token {DUMMY_DART_KEY} without param label",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                masked = sanitize_dart_secret(raw, api_key=DUMMY_DART_KEY)
                self.assertNotIn(DUMMY_DART_KEY, masked)
                self.assertIn(REDACTED_DART_KEY, masked)

        exc = requests.exceptions.ConnectionError(
            f"GET https://opendart.fss.or.kr/api/list.json?crtfc_key={DUMMY_DART_KEY}&bgn_de=20261202 failed"
        )
        formatted = format_dart_exception(exc, api_key=DUMMY_DART_KEY)
        self.assertTrue(formatted.startswith("ConnectionError:"))
        self.assertNotIn(DUMMY_DART_KEY, formatted)
        self.assertIn(REDACTED_DART_KEY, formatted)

    def test_get_corp_code_exception_masks_crtfc_key(self):
        handler = self._capture_stock_logs()
        client = DartAPIClient(api_key=DUMMY_DART_KEY)
        err = requests.exceptions.ConnectionError(
            f"Failed to resolve host for https://opendart.fss.or.kr/api/corpCode.xml?crtfc_key={DUMMY_DART_KEY}"
        )
        with patch("src.api.dart_api.requests.get", side_effect=err):
            corp_code = client.get_corp_code("999998")

        self.assertEqual(corp_code, "")
        joined = "\n".join(handler.records)
        self.assertNotIn(DUMMY_DART_KEY, joined)
        self.assertIn("ConnectionError", joined)
        self.assertIn(REDACTED_DART_KEY, joined)

    def test_fetch_financial_target_exception_masks_crtfc_key(self):
        handler = self._capture_stock_logs()
        client = DartAPIClient(api_key=DUMMY_DART_KEY)
        err = requests.exceptions.Timeout(
            f"Read timed out: https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json?crtfc_key={DUMMY_DART_KEY}&corp_code=00123456"
        )
        with patch("src.api.dart_api.requests.get", side_effect=err):
            result = client._fetch_financial_target("000250", "00123456", 2026, "11012", True)

        self.assertIsNone(result)
        joined = "\n".join(handler.records)
        self.assertNotIn(DUMMY_DART_KEY, joined)
        self.assertIn("Timeout", joined)
        self.assertIn(REDACTED_DART_KEY, joined)

    def test_fallback_single_account_exception_masks_encoded_crtfc_key(self):
        handler = self._capture_stock_logs()
        client = DartAPIClient(api_key=DUMMY_DART_KEY)
        err = requests.exceptions.RequestException(
            f"Upstream failure for https://opendart.fss.or.kr/api/fnlttSinglAcnt.json?crtfc_key%3D{DUMMY_DART_KEY}%26corp_code=00123456"
        )
        with patch("src.api.dart_api.requests.get", side_effect=err):
            result = client._get_fallback_single_account("000250", "00123456", 2026, "11012")

        self.assertFalse(result["f_score_confirmed"])
        self.assertEqual(result["sanity_reason"], "SINGLE_ACCOUNT_FALLBACK_FAILED")
        joined = "\n".join(handler.records)
        self.assertNotIn(DUMMY_DART_KEY, joined)
        self.assertIn("RequestException", joined)
        self.assertIn(REDACTED_DART_KEY, joined)

    def test_recent_disclosures_briefing_masks_key_on_error_and_preserves_normal_flow(self):
        handler = self._capture_stock_logs()
        client = DartAPIClient(api_key=DUMMY_DART_KEY)
        stocks = [
            {"stock_code": "000490", "stock_name": "대동", "trade_mode": "NORMAL"},
            {"stock_code": "011700", "stock_name": "한신기계", "trade_mode": "NORMAL"},
        ]
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {
            "status": "000",
            "list": [
                {
                    "report_nm": "단일판매ㆍ공급계약체결",
                    "rcept_no": "20261202000123",
                    "rcept_dt": "20261202",
                }
            ],
        }
        err = requests.exceptions.ConnectionError(
            f"Max retries exceeded with url: https://opendart.fss.or.kr/api/list.json?crtfc_key={DUMMY_DART_KEY}&corp_code=00109286"
        )

        with patch("src.api.dart_api.requests.get", side_effect=[err, ok_resp]):
            disclosures = client.get_recent_disclosures_briefing(
                stocks,
                target_date="20261202",
                allow_latest_financial_fallback=False,
                include_financial_summary=False,
            )

        self.assertEqual(len(disclosures), 1)
        self.assertEqual(disclosures[0]["stock_code"], "011700")
        self.assertEqual(disclosures[0]["rcept_no"], "20261202000123")
        self.assertEqual(disclosures[0]["link"], "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261202000123")

        joined = "\n".join(handler.records)
        self.assertNotIn(DUMMY_DART_KEY, joined)
        self.assertIn("ConnectionError", joined)
        self.assertIn(REDACTED_DART_KEY, joined)

    def test_cloud_runner_market_briefing_masks_dart_exception_in_logs(self):
        from datetime import datetime
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from cloud_runner import CloudRunner
        from src.api.dart_api import KST

        handler = self._capture_stock_logs()
        runner = CloudRunner.__new__(CloudRunner)
        runner.report_mode = "POSTMARKET"
        runner.session_code = "1550"
        runner.kst_now = datetime(2026, 12, 2, 15, 50, tzinfo=KST)
        runner.dispatch_id = "TEST_DART_SECRET_MASK"

        err = requests.exceptions.ConnectionError(
            f"Request failed for https://opendart.fss.or.kr/api/list.json?crtfc_key={DUMMY_DART_KEY}&corp_code=00123456"
        )

        with TemporaryDirectory() as tmp_dir:
            runner.state_dir = Path(tmp_dir)
            mock_notifier = MagicMock()
            mock_notifier.render_version = "V2"
            mock_notifier.fallback_occurred = False
            mock_notifier.generate_html_report.return_value = (
                '<html><div data-render-version="V2" data-report-kind="MARKET_BRIEFING" '
                'data-held-stock-codes="000490">시장 대시보드 시장 해석 보유종목 한눈에 보기</div></html>'
            )

            with patch("src.api.dart_api.DartAPIClient.get_recent_disclosures_briefing", side_effect=err), \
                 patch("src.notifications.gmail_notifier.GmailNotifier", return_value=mock_notifier), \
                 patch("src.notifications.market_briefing_data.load_morning_snapshot", return_value=None), \
                 patch("src.notifications.market_briefing_data.save_morning_snapshot"), \
                 patch("src.notifications.market_briefing_data.assert_dispatchable"), \
                 patch("src.notifications.market_briefing_data.account_holdings", return_value=[]):
                # Invoke only the briefing_build_fn by capturing it via _run_market_briefing_decoupled dependencies
                # Use run_decoupled_briefing_pipeline stub so we execute briefing_build_fn directly
                def fake_pipeline(**kwargs):
                    return kwargs["briefing_build_fn"](
                        [{"stock_code": "000490", "stock_name": "대동", "qty": 1}],
                        {"request_date": "2026-12-02", "session": "1550"},
                    )

                with patch.object(runner, "run_decoupled_briefing_pipeline", side_effect=fake_pipeline), \
                     patch("src.api.kiwoom_api.KiwoomAPIClient"):
                    runner._run_market_briefing_decoupled(None, None, MagicMock())

        joined = "\n".join(handler.records)
        self.assertNotIn(DUMMY_DART_KEY, joined)
        self.assertIn("ConnectionError", joined)
        self.assertIn(REDACTED_DART_KEY, joined)


if __name__ == "__main__":
    unittest.main()
