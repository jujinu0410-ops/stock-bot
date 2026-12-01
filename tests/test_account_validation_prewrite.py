# -*- coding: utf-8 -*-
import gc
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.api.kiwoom_api import KiwoomAPIClient
from src.database.db_manager import DatabaseManager
from src.engine.portfolio_manager import PortfolioManager


class TestAccountValidationBeforeWrites(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="stockbot-account-guard-")
        root = Path(self.temp_dir.name)
        self.db = DatabaseManager(str(root / "test.db"))
        self.backup_path = root / "config" / "portfolio_holdings.json"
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
        self.pm.add_holding("005930", "????", 10, 70000.0)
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

    def test_invalid_payload_is_rejected_before_db_sheets_or_json_writes(self):
        self.assertTrue(self.client.is_valid_key())
        valid = {
            "stock_code": "000490",
            "stock_name": "??",
            "quantity": 100,
            "avg_buy_price": 8000.0,
            "current_price": 8050,
        }
        invalid_payloads = [
            ("zero_avg_buy_price", [{**valid, "avg_buy_price": 0}]),
            ("zero_current_price", [{**valid, "current_price": 0}]),
            ("invalid_stock_code", [{**valid, "stock_code": "BAD"}]),
            ("duplicate_stock_code", [valid.copy(), valid.copy()]),
        ]

        for case_name, payload in invalid_payloads:
            with self.subTest(case=case_name):
                with patch.object(self.client, "get_account_positions", return_value=payload):
                    with patch("src.engine.portfolio_reconciler.PortfolioReconciler") as reconciler_cls:
                        with self.assertRaises(ValueError):
                            self.pm.sync_portfolio_from_kiwoom()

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
                reconciler_cls.assert_not_called()
                self.assertFalse(self.backup_path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
