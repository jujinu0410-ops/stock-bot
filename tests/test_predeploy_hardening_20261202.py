import io
import re
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts import run_tests_isolated

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parent.parent


class TestPredeployHardening20261202(unittest.TestCase):
    def test_node_regression_list_matches_required_five_without_duplicate(self):
        expected = (
            "tests/test_m30_apps_script_retry_and_diagnostics.js",
            "tests/test_daily_dual_vwap_m30.cjs",
            "tests/test_live_rebound_down_guard_20261110.cjs",
            "tests/test_signal_direction_2a.cjs",
            "tests/test_six_signal_visual_20261120.cjs",
        )
        self.assertEqual(run_tests_isolated.NODE_REGRESSION_TESTS, expected)
        self.assertNotIn(
            "tests/test_source_aware_dispatch_policy_20261201.cjs",
            run_tests_isolated.NODE_REGRESSION_TESTS,
        )
        for rel in expected:
            self.assertTrue((ROOT / rel).is_file(), f"Missing JS test: {rel}")

    def test_node_runner_fails_closed_when_node_missing(self):
        buf = io.StringIO()
        with patch("scripts.run_tests_isolated.shutil.which", return_value=None), redirect_stdout(buf):
            rc, results = run_tests_isolated.run_node_regression_tests({}, node_exe=None)

        self.assertNotEqual(rc, 0)
        self.assertEqual(len(results), 5)
        self.assertTrue(all(not r["passed"] for r in results))
        self.assertIn("[FAIL]", buf.getvalue())

    def test_node_runner_reports_individual_results_and_fails_on_single_failure(self):
        side_effects = [
            MagicMock(returncode=0, stdout="ok", stderr=""),
            MagicMock(returncode=1, stdout="boom", stderr="err"),
            MagicMock(returncode=0, stdout="ok", stderr=""),
            MagicMock(returncode=0, stdout="ok", stderr=""),
            MagicMock(returncode=0, stdout="ok", stderr=""),
        ]
        buf = io.StringIO()
        with patch("scripts.run_tests_isolated.subprocess.run", side_effect=side_effects), redirect_stdout(buf):
            rc, results = run_tests_isolated.run_node_regression_tests(
                {"PATH": ""}, node_exe="node", base_dir=ROOT
            )

        out = buf.getvalue()
        self.assertNotEqual(rc, 0)
        self.assertEqual([r["passed"] for r in results], [True, False, True, True, True])
        self.assertIn("[PASS] tests/test_m30_apps_script_retry_and_diagnostics.js", out)
        self.assertIn("[FAIL] tests/test_daily_dual_vwap_m30.cjs", out)
        self.assertIn("Passed 4/5", out)

    def test_cloudbuild_runner_yaml_updates_branch_and_preserves_guards(self):
        text = (ROOT / "cloudbuild.runner.yaml").read_text(encoding="utf-8")
        non_comment = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn('fix/pr14-predeploy-hardening-20261202', text)
        self.assertNotIn('fix/m30-production-parity-20261130', text)
        self.assertIn('^[0-9a-f]{40}$', text)
        self.assertIn('immutableTags', text)
        self.assertNotIn(':latest', non_comment)

        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertEqual(
                parsed["substitutions"]["_GIT_SHA"],
                "REPLACE_WITH_FULL_40_CHARACTER_COMMIT_SHA",
            )
            self.assertEqual(
                parsed["images"],
                ["asia-northeast3-docker.pkg.dev/$PROJECT_ID/market-briefing-runner-images/market-briefing-runner:${_GIT_SHA}"],
            )

    def test_m30_cloudbuild_enforces_40char_git_sha_before_build(self):
        text = (ROOT / "services" / "cloudbuild.youtube-signal-m30.yaml").read_text(encoding="utf-8")
        non_comment = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("m30-sha-required", text)
        self.assertNotIn("_TAG", text)
        self.assertNotIn(":latest", non_comment)
        self.assertIn("^[0-9a-f]{40}$", text)

        if yaml is not None:
            parsed = yaml.safe_load(text)
            subs = parsed["substitutions"]
            self.assertEqual(subs["_REGION"], "asia-northeast3")
            self.assertEqual(subs["_REPOSITORY"], "stockbot-repo")
            self.assertEqual(subs["_IMAGE"], "signal-fix-service")
            self.assertRegex(subs["_GIT_SHA"], r"^REPLACE_WITH")
            self.assertNotRegex(subs["_GIT_SHA"], r"^[0-9a-f]{40}$")

            steps = parsed["steps"]
            self.assertEqual(steps[0]["id"], "validate-git-sha")
            self.assertEqual(steps[1]["id"], "build-m30-service")
            self.assertEqual(steps[2]["id"], "verify-m30-service-runtime")

            expected_image = "${_REGION}-docker.pkg.dev/$PROJECT_ID/${_REPOSITORY}/${_IMAGE}:${_GIT_SHA}"
            self.assertIn(expected_image, steps[1]["args"])
            self.assertEqual(steps[2]["name"], expected_image)
            self.assertEqual(parsed["images"], [expected_image])

        sha_re = re.compile(r"^[0-9a-f]{40}$")
        self.assertIsNotNone(sha_re.match("439be4ab9c99c964eff566a4d99fc6e762c3b8ab"))
        for bad in ("m30-sha-required", "REPLACE_WITH_FULL_40_CHARACTER_COMMIT_SHA", "latest", "439BE4AB9C99C964EFF566A4D99FC6E762C3B8AB", "abc", ""):
            self.assertIsNone(sha_re.match(bad), bad)


if __name__ == "__main__":
    unittest.main()
