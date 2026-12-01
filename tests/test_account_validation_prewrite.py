# -*- coding: utf-8 -*-
import gc
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.api.kiwoom_api import KiwoomAPIClient
from src.database.db_manager import DatabaseManager
from src.engine.account_validation import validate_live_account_positions
from src.engine.portfolio_manager import PortfolioManager


class TestAccountValidationBeforeWrites(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="stockbot-account-guard-")
        root = Path(self.temp_dir.name)
        self.db = DatabaseManager(str(root / "test.db"))
        self.backup_path = root / "config" / "portfolio_holdings.json"
        self.backup_path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_before = b'[{"stock_code":"005930","quantity":10,"avg_buy_price":70000}]\n'
        self.backup_path.write_bytes(self.backup_before)

        self.client = KiwoomAPIClient(
            app_key="TEST_APP_KEY",
            app_secret="TEST_APP_SECRET",
            account_no="12345678-01",
            use_mock=False,
        )
        self.client.access_token = "TEST_ACCESS_TOKEN"
        self.pm = PortfolioManager(
            self.db,
            self.client,
            holdings_backup_path=str(self.backup_path),
        )
        self.pm.add_holding("005930", "삼성전자", 10, 70000.0)
        self.before_positions = [
            dict(row) for row in self.db.execute_query(
                "SELECT * FROM portfolio_positions ORDER BY stock_code"
            )
        ]
        self.before_stock_info = [
            dict(row) for row in self.db.execute_query(
                "SELECT * FROM stock_info ORDER BY stock_code"
            )
        ]

    def tearDown(self):
        gc.collect()
        self.temp_dir.cleanup()

    def _assert_all_portfolio_outputs_unchanged(self):
        self.assertEqual(
            [dict(row) for row in self.db.execute_query(
                "SELECT * FROM portfolio_positions ORDER BY stock_code"
            )],
            self.before_positions,
        )
        self.assertEqual(
            [dict(row) for row in self.db.execute_query(
                "SELECT * FROM stock_info ORDER BY stock_code"
            )],
            self.before_stock_info,
        )
        self.assertEqual(self.backup_path.read_bytes(), self.backup_before)

    def test_invalid_payload_is_rejected_before_db_sheets_or_json_writes(self):
        self.assertTrue(self.client.is_valid_key())
        valid = {
            "stock_code": "000490",
            "stock_name": "대동",
            "quantity": 100,
            "avg_buy_price": 8000.0,
            "current_price": 8050,
        }
        invalid_payloads = [
            ("empty", []),
            ("zero_quantity", [{**valid, "quantity": 0}]),
            ("negative_quantity", [{**valid, "quantity": -100}]),
            ("fractional_quantity", [{**valid, "quantity": 10.5}]),
            ("out_of_range_quantity", [{**valid, "quantity": 10**30}]),
            ("zero_avg_buy_price", [{**valid, "avg_buy_price": 0}]),
            ("non_finite_avg_buy_price", [{**valid, "avg_buy_price": float("nan")}]),
            ("zero_current_price", [{**valid, "current_price": 0}]),
            ("invalid_stock_code", [{**valid, "stock_code": "BAD"}]),
            ("short_stock_code", [{**valid, "stock_code": "12345"}]),
            ("duplicate_stock_code", [valid.copy(), valid.copy()]),
            ("non_object_item", [None]),
        ]

        for case_name, payload in invalid_payloads:
            with self.subTest(case=case_name):
                with patch.object(self.client, "get_account_positions", return_value=payload):
                    with patch("src.engine.portfolio_reconciler.PortfolioReconciler") as reconciler_cls:
                        with self.assertRaises((ValueError, RuntimeError)):
                            self.pm.sync_portfolio_from_kiwoom()

                self._assert_all_portfolio_outputs_unchanged()
                reconciler_cls.assert_not_called()

    def test_empty_mock_fallback_cannot_trigger_sell_all_database_update(self):
        mock_client = KiwoomAPIClient(
            app_key="",
            app_secret="",
            account_no="",
            use_mock=True,
        )
        mock_pm = PortfolioManager(
            self.db,
            mock_client,
            holdings_backup_path=str(self.backup_path),
        )
        with patch.object(mock_client, "get_account_positions", return_value=[]):
            with patch.object(mock_client, "_get_mock_account_positions", return_value=[]):
                with self.assertRaises(ValueError):
                    mock_pm.sync_portfolio_from_kiwoom()

        self._assert_all_portfolio_outputs_unchanged()

    def test_validator_accepts_fractional_average_price_but_normalizes_code(self):
        positions = [{
            "stock_code": " 005930 ",
            "stock_name": "삼성전자",
            "quantity": "10",
            "avg_buy_price": "70000.5",
            "current_price": "71000",
        }]
        validated = validate_live_account_positions(
            positions,
            require_avg_buy_price=True,
        )
        self.assertEqual(validated[0]["stock_code"], "005930")
        self.assertEqual(validated[0]["avg_buy_price"], "70000.5")


if __name__ == "__main__":
    unittest.main(verbosity=2)
