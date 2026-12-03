import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


class TestSourceAwareDispatchPolicy(unittest.TestCase):
    @unittest.skipUnless(NODE, "Node.js is installed in the isolated Cloud Build test image")
    def test_m30_source_aware_notification_matrix(self):
        script = ROOT / "tests" / "test_source_aware_dispatch_policy_20261201.cjs"
        env = os.environ.copy()
        env["TZ"] = "Asia/Seoul"
        result = subprocess.run(
            [NODE, str(script)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS_COUNT 108 GROUPS 9 EVENTS 12", result.stdout)
        self.assertIn("OTHER_ETF_25_CHECKS 250", result.stdout)
        self.assertIn("EXTRA_CHECKS 10 TOTAL_CHECKS 368", result.stdout)
