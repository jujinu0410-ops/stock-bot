import inspect
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from src.api.dart_account_utils import is_revenue_account
from src.api.dart_api import DartAPIClient, KST
from src.api.disclosure_collector import DisclosureCollector
from src.api.quarterly_dart_collector import QuarterlyDartCollector


class TestDartDataIntegrity(unittest.TestCase):
    def test_revenue_matcher_rejects_adjustment_account(self):
        self.assertFalse(is_revenue_account("dart_AdjustmentsForOtherRevenue", "기타수익조정"))
        self.assertTrue(is_revenue_account("ifrs-full_Revenue", "매출액"))
        self.assertTrue(is_revenue_account("company_Revenue", "매출액"))

    def test_strict_parser_uses_cumulative_interim_and_rejects_adjustment(self):
        client = DartAPIClient(api_key="TEST")
        items = [
            {
                "sj_div": "IS",
                "account_id": "dart_AdjustmentsForOtherRevenue",
                "account_nm": "기타수익조정",
                "thstrm_amount": "999999999",
                "thstrm_add_amount": "1999999999",
                "frmtrm_amount": "999999999",
                "frmtrm_add_amount": "1999999999",
            },
            {
                "sj_div": "IS",
                "account_id": "ifrs-full_Revenue",
                "account_nm": "매출액",
                "thstrm_amount": "1000",
                "thstrm_add_amount": "1900",
                "frmtrm_amount": "900",
                "frmtrm_add_amount": "1700",
            },
            {
                "sj_div": "IS",
                "account_id": "ifrs-full_OperatingIncomeLoss",
                "account_nm": "영업이익",
                "thstrm_amount": "100",
                "thstrm_add_amount": "180",
                "frmtrm_amount": "80",
                "frmtrm_add_amount": "140",
            },
            {
                "sj_div": "IS",
                "account_id": "ifrs-full_ProfitLoss",
                "account_nm": "당기순이익",
                "thstrm_amount": "80",
                "thstrm_add_amount": "140",
                "frmtrm_amount": "60",
                "frmtrm_add_amount": "110",
            },
            {
                "sj_div": "CF",
                "account_id": "ifrs-full_CashFlowsFromUsedInOperatingActivities",
                "account_nm": "영업활동현금흐름",
                "thstrm_amount": "120",
                "frmtrm_amount": "100",
            },
            {
                "sj_div": "BS",
                "account_id": "ifrs-full_Assets",
                "account_nm": "자산총계",
                "thstrm_amount": "2000",
                "frmtrm_amount": "1800",
            },
            {
                "sj_div": "BS",
                "account_id": "ifrs-full_Liabilities",
                "account_nm": "부채총계",
                "thstrm_amount": "600",
                "frmtrm_amount": "600",
            },
            {
                "sj_div": "BS",
                "account_id": "ifrs-full_Equity",
                "account_nm": "자본총계",
                "thstrm_amount": "1400",
                "frmtrm_amount": "1200",
            },
        ]
        parsed = client._parse_all_dart_statement_strict(items, "CFS", 2026, "11012", True)
        self.assertEqual(parsed["revenue"], 1900.0)
        self.assertEqual(parsed["prev_revenue"], 1700.0)
        self.assertEqual(parsed["operating_profit"], 180.0)
        self.assertEqual(parsed["prev_operating_profit"], 140.0)
        self.assertEqual(parsed["financial_period_basis"], "CUMULATIVE_INTERIM")

    def test_quarterly_parser_uses_same_strict_revenue_rule(self):
        collector = QuarterlyDartCollector.__new__(QuarterlyDartCollector)
        items = [
            {
                "sj_div": "IS",
                "account_id": "dart_AdjustmentsForOtherRevenue",
                "account_nm": "기타수익조정",
                "thstrm_amount": "999999999",
                "thstrm_add_amount": "999999999",
            },
            {
                "sj_div": "IS",
                "account_id": "ifrs-full_Revenue",
                "account_nm": "매출액",
                "thstrm_amount": "1000",
                "thstrm_add_amount": "1900",
            },
        ]
        parsed = collector._extract_raw_accounts_from_items(items)
        self.assertEqual(parsed["rev_cum"], 1900.0)
        self.assertEqual(parsed["rev_discrete"], 1000.0)

    def test_latest_query_targets_prioritize_current_q2_over_q1_in_september(self):
        targets = DartAPIClient._build_latest_query_targets(datetime(2026, 9, 13, 12, 0, tzinfo=KST))
        self.assertEqual(targets[:3], [
            (2026, "11012", True),
            (2026, "11013", True),
            (2025, "11011", True),
        ])
        self.assertNotIn((2026, "11014", True), targets)

    def test_latest_query_targets_include_q3_from_november(self):
        targets = DartAPIClient._build_latest_query_targets(datetime(2026, 11, 20, 12, 0, tzinfo=KST))
        self.assertEqual(targets[:3], [
            (2026, "11014", True),
            (2026, "11012", True),
            (2026, "11013", True),
        ])

    def test_unknown_corp_code_is_fail_closed(self):
        client = DartAPIClient(api_key="TEST")
        client.dynamic_map = {"000001": "00000001"}  # suppress network refresh path
        self.assertEqual(client.get_corp_code("999999"), "")
        fallback = client._get_fallback_data("999999", "CORP_CODE_UNRESOLVED")
        self.assertFalse(fallback["f_score_confirmed"])
        self.assertEqual(fallback["data_completeness"], 0.0)

    def test_share_pledge_release_is_not_supply_order_cancel(self):
        collector = DisclosureCollector.__new__(DisclosureCollector)
        parsed = collector._classify_event("최대주주변경을수반하는주식담보제공계약해제ㆍ취소등")
        self.assertEqual(parsed["event_type"], "MAJOR_SHAREHOLDER_CHANGE")
        self.assertNotEqual(parsed["event_type"], "ORDER_CANCEL")

    def test_real_supply_contract_cancel_remains_order_cancel(self):
        collector = DisclosureCollector.__new__(DisclosureCollector)
        parsed = collector._classify_event("단일판매ㆍ공급계약해제ㆍ해지")
        self.assertEqual(parsed["event_type"], "ORDER_CANCEL")
        self.assertTrue(parsed["is_negative"])

    def test_quarter_window_is_dynamic(self):
        quarters = QuarterlyDartCollector._build_potential_quarters(2026)
        self.assertEqual(quarters[0], (2024, "11013", "Q1", "2024-03-31"))
        self.assertEqual(quarters[-1], (2026, "11011", "Q4", "2026-12-31"))
        self.assertEqual(len(quarters), 12)

    def test_lightweight_disclosure_briefing_skips_latest_financial_fallback(self):
        client = DartAPIClient(api_key="TEST")
        stock = {"stock_code": "000250", "stock_name": "삼천당제약", "trade_mode": "NORMAL"}
        with patch.object(client, "get_corp_code", return_value="00123456"), \
             patch.object(client, "_fetch_financial_target", return_value=None) as targeted, \
             patch.object(client, "get_financial_statement") as latest_fallback:
            result = client._generate_disclosure_briefing(
                "삼천당제약", "000250", "2026년 반기보고서", "20261201000001", "20261201",
                stock_info=stock,
                allow_latest_financial_fallback=False,
            )

        targeted.assert_called_once_with("000250", "00123456", 2026, "11012", is_recent=True)
        latest_fallback.assert_not_called()
        self.assertIn("정기보고서 접수", result["impact"])
        self.assertEqual(result["stock_code"], "000250")
        self.assertEqual(result["rcept_no"], "20261201000001")
        self.assertIn("link", result)
        self.assertIn("summary", result)
        self.assertIn("guide", result)

    def test_lightweight_disclosure_briefing_keeps_targeted_financial_values(self):
        client = DartAPIClient(api_key="TEST")
        stock = {"stock_code": "000250", "stock_name": "삼천당제약", "trade_mode": "NORMAL"}
        targeted_financials = {
            "fiscal_year": 2026,
            "quarter_code": "11012",
            "revenue": 150_000_000_000,
            "revenue_yoy": 12.5,
            "operating_profit": 20_000_000_000,
            "op_profit_yoy": 18.0,
        }
        with patch.object(client, "get_corp_code", return_value="00123456"), \
             patch.object(client, "_fetch_financial_target", return_value=targeted_financials) as targeted, \
             patch.object(client, "get_financial_statement") as latest_fallback:
            result = client._generate_disclosure_briefing(
                "삼천당제약", "000250", "2026년 반기보고서", "20261201000002", "20261201",
                stock_info=stock,
                allow_latest_financial_fallback=False,
            )

        targeted.assert_called_once_with("000250", "00123456", 2026, "11012", is_recent=True)
        latest_fallback.assert_not_called()
        self.assertIn("매출 1,500억원", result["impact"])
        self.assertIn("영업이익 200억원", result["impact"])

    def test_legacy_disclosure_briefing_keeps_latest_financial_fallback_by_default(self):
        client = DartAPIClient(api_key="TEST")
        stock = {"stock_code": "000250", "stock_name": "삼천당제약", "trade_mode": "NORMAL"}
        latest_financials = {
            "fiscal_year": 2026,
            "quarter_code": "11012",
            "revenue": 150_000_000_000,
            "revenue_yoy": 12.5,
            "operating_profit": 20_000_000_000,
            "op_profit_yoy": 18.0,
        }
        with patch.object(client, "get_corp_code", return_value="00123456"), \
             patch.object(client, "_fetch_financial_target", return_value=None), \
             patch.object(client, "get_financial_statement", return_value=latest_financials) as latest_fallback:
            result = client._generate_disclosure_briefing(
                "삼천당제약", "000250", "2026년 반기보고서", "20261201000003", "20261201",
                stock_info=stock,
            )

        latest_fallback.assert_called_once_with("000250")
        self.assertIn("매출 1,500억원", result["impact"])

    def test_recent_disclosures_briefing_propagates_fallback_policy(self):
        client = DartAPIClient(api_key="TEST")
        stock = {"stock_code": "000250", "stock_name": "삼천당제약", "trade_mode": "NORMAL"}
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "status": "000",
            "list": [{
                "report_nm": "2026년 반기보고서",
                "rcept_no": "20261201000004",
                "rcept_dt": "20261201",
            }],
        }
        with patch.object(client, "get_corp_code", return_value="00123456"), \
             patch("src.api.dart_api.requests.get", return_value=response), \
             patch.object(client, "_generate_disclosure_briefing", return_value={"rcept_no": "20261201000004"}) as generate:
            result = client.get_recent_disclosures_briefing(
                [stock],
                target_date="20261201",
                allow_latest_financial_fallback=False,
            )

        self.assertEqual(result, [{"rcept_no": "20261201000004"}])
        generate.assert_called_once_with(
            "삼천당제약", "000250", "2026년 반기보고서", "20261201000004", "20261201",
            stock_info=stock,
            allow_latest_financial_fallback=False,
            include_financial_summary=True,
        )

    def test_metadata_only_disclosure_briefing_skips_all_financial_calls(self):
        client = DartAPIClient(api_key="TEST")
        stock = {"stock_code": "000250", "stock_name": "삼천당제약", "trade_mode": "NORMAL"}
        for report_nm, rcept_no in (
            ("2025년 사업보고서", "20261201000011"),
            ("2026년 반기보고서", "20261201000012"),
            ("2026년 1분기보고서", "20261201000013"),
        ):
            with self.subTest(report_nm=report_nm):
                with patch.object(client, "get_corp_code", return_value="00123456") as corp_lookup, \
                     patch.object(client, "_fetch_financial_target") as targeted, \
                     patch.object(client, "get_financial_statement") as latest_fallback:
                    result = client._generate_disclosure_briefing(
                        "삼천당제약",
                        "000250",
                        report_nm,
                        rcept_no,
                        "20261201",
                        stock_info=stock,
                        allow_latest_financial_fallback=False,
                        include_financial_summary=False,
                    )

                corp_lookup.assert_not_called()
                targeted.assert_not_called()
                latest_fallback.assert_not_called()
                self.assertEqual(result["stock_name"], "삼천당제약")
                self.assertEqual(result["stock_code"], "000250")
                self.assertEqual(result["report_nm"], report_nm)
                self.assertEqual(result["rcept_no"], rcept_no)
                self.assertEqual(result["rcept_dt"], "20261201")
                self.assertEqual(result["link"], f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}")
                self.assertIn("미확정으로 취급", result["impact"])

    def test_recent_disclosures_briefing_metadata_only_makes_zero_cfs_ofs_http_calls(self):
        client = DartAPIClient(api_key="TEST")
        stock = {"stock_code": "000490", "stock_name": "대동", "trade_mode": "NORMAL"}
        http_urls = []

        def fake_get(url, **_kwargs):
            http_urls.append(url)
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "status": "000",
                "list": [
                    {
                        "report_nm": "2026년 반기보고서",
                        "rcept_no": "20261201000021",
                        "rcept_dt": "20261201",
                    }
                ],
            }
            return resp

        with patch("src.api.dart_api.requests.get", side_effect=fake_get), \
             patch.object(client, "_fetch_financial_target", wraps=client._fetch_financial_target) as targeted, \
             patch.object(client, "get_financial_statement", wraps=client.get_financial_statement) as latest_fallback:
            result = client.get_recent_disclosures_briefing(
                [stock],
                target_date="20261201",
                allow_latest_financial_fallback=False,
                include_financial_summary=False,
            )

        self.assertEqual(len(http_urls), 1)
        self.assertTrue(http_urls[0].endswith("/list.json"))
        targeted.assert_not_called()
        latest_fallback.assert_not_called()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["stock_code"], "000490")
        self.assertEqual(result[0]["report_nm"], "2026년 반기보고서")
        self.assertEqual(result[0]["rcept_no"], "20261201000021")
        self.assertEqual(result[0]["link"], "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261201000021")

    def test_cloud_runner_disables_latest_financial_fallback_for_market_briefing(self):
        from cloud_runner import CloudRunner

        source = inspect.getsource(CloudRunner._run_market_briefing_decoupled)
        self.assertIn("allow_latest_financial_fallback=False", source)

    def test_cloud_runner_disables_financial_summary_for_market_briefing(self):
        from cloud_runner import CloudRunner

        source = inspect.getsource(CloudRunner._run_market_briefing_decoupled)
        self.assertIn("include_financial_summary=False", source)


if __name__ == "__main__":
    unittest.main()
