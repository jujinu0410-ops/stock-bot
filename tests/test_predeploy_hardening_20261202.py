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

    def test_cloudbuild_runner_yaml_enforces_source_sha_network_and_immutable_tags(self):
        text = (ROOT / "cloudbuild.runner.yaml").read_text(encoding="utf-8")
        non_comment = "\\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn("SOURCE_COMMIT_SHA=$COMMIT_SHA", text)
        self.assertIn("SOURCE_REPO_NAME=$REPO_NAME", text)
        self.assertIn("SOURCE_TRIGGER_NAME=$TRIGGER_NAME", text)
        self.assertIn('^[0-9a-f]{40}$', text)
        self.assertIn('immutableTags', text)
        self.assertNotIn("_GIT_SHA", text)
        self.assertNotIn(":latest", non_comment)

        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertNotIn("_GIT_SHA", parsed.get("substitutions", {}))
            self.assertIn("$COMMIT_SHA", parsed["images"][0])
            run_steps = [step for step in parsed["steps"] if "run" in step.get("args", [])]
            self.assertEqual(len(run_steps), 3)
            for step in run_steps:
                args = step["args"]
                run_index = args.index("run")
                self.assertEqual(args[run_index + 1:run_index + 4], ["--rm", "--network", "none"])
            preflight = parsed["steps"][0]
            self.assertIn("SOURCE_COMMIT_SHA=$COMMIT_SHA", preflight["env"])
            self.assertIn("SOURCE_REPO_NAME=$REPO_NAME", preflight["env"])
            self.assertIn("SOURCE_TRIGGER_NAME=$TRIGGER_NAME", preflight["env"])
            runner_script = preflight["args"][1]
            self.assertIn(r"printf '%s\n'", runner_script)

    def test_m30_cloudbuild_requires_github_sha_and_dedicated_immutable_repository(self):
        text = (ROOT / "services" / "cloudbuild.youtube-signal-m30.yaml").read_text(encoding="utf-8")
        non_comment = "\\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("_GIT_SHA", text)
        self.assertNotIn("stockbot-repo", non_comment)
        self.assertNotIn(":latest", non_comment)
        self.assertIn("SOURCE_COMMIT_SHA=$COMMIT_SHA", text)
        self.assertIn("SOURCE_REPO_NAME=$REPO_NAME", text)
        self.assertIn("SOURCE_TRIGGER_NAME=$TRIGGER_NAME", text)
        self.assertIn("immutableTags", text)
        self.assertIn("^[0-9a-f]{40}$", text)

        if yaml is not None:
            parsed = yaml.safe_load(text)
            subs = parsed["substitutions"]
            self.assertEqual(subs["_REGION"], "asia-northeast3")
            self.assertEqual(subs["_REPOSITORY"], "youtube-signal-m30-images")
            self.assertEqual(subs["_IMAGE"], "signal-fix-service")
            self.assertNotIn("_GIT_SHA", subs)
            steps = parsed["steps"]
            self.assertEqual(steps[0]["id"], "validate-source-and-immutable-repository")
            self.assertEqual(steps[1]["id"], "build-m30-service")
            self.assertEqual(steps[2]["id"], "verify-m30-service-runtime")
            self.assertIn("$COMMIT_SHA", steps[1]["args"][-2])
            self.assertEqual(steps[2]["name"], "gcr.io/cloud-builders/docker")
            run_args = steps[2]["args"]
            run_index = run_args.index("run")
            self.assertEqual(run_args[run_index + 1:run_index + 4], ["--rm", "--network", "none"])
            self.assertIn("$COMMIT_SHA", parsed["images"][0])
            self.assertIn("youtube-signal-m30-images", parsed["images"][0])
            m30_script = steps[0]["args"][1]
            self.assertIn(r"printf '%s\n'", m30_script)
            continued_lines = [
                line for line in m30_script.splitlines()
                if line.strip().startswith(("gcloud artifacts repositories describe", "--project=", "--location="))
            ]
            self.assertEqual(len(continued_lines), 3)
            self.assertTrue(all(line.endswith("\\") for line in continued_lines))
            self.assertTrue(all(not line.endswith("\\\\") for line in continued_lines))

        sha_re = re.compile(r"^[0-9a-f]{40}$")
        self.assertIsNotNone(sha_re.match("439be4ab9c99c964eff566a4d99fc6e762c3b8ab"))
        for bad in ("REPLACE_WITH_FULL_40_CHARACTER_COMMIT_SHA", "latest", "439BE4AB9C99C964EFF566A4D99FC6E762C3B8AB", "abc", ""):
            self.assertIsNone(sha_re.match(bad), bad)

if __name__ == "__main__":
    unittest.main()
