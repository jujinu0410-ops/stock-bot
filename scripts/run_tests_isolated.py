"""
scripts/run_tests_isolated.py

전체 테스트를 STOCKBOT_TEST_MODE=1 환경에서 실행하면서
운영 DB·JSON의 사전/사후 SHA-256을 검증하는 래퍼 스크립트.

사용법:
  python scripts/run_tests_isolated.py
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
OP_DB = BASE_DIR / "data" / "stock_system.db"
OP_JSON = BASE_DIR / "config" / "portfolio_holdings.json"
OP_LOG = BASE_DIR / "logs" / "stock_system.log"
TEST_SHIM_DIR = BASE_DIR / "tests" / "test_runtime_shims"

# NOTE: tests/test_source_aware_dispatch_policy_20261201.cjs is already executed
# by tests/test_source_aware_dispatch_policy.py during the Python unittest phase,
# so it is intentionally not duplicated here.
NODE_REGRESSION_TESTS = (
    "tests/test_m30_apps_script_retry_and_diagnostics.js",
    "tests/test_daily_dual_vwap_m30.cjs",
    "tests/test_live_rebound_down_guard_20261110.cjs",
    "tests/test_signal_direction_2a.cjs",
    "tests/test_six_signal_visual_20261120.cjs",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def file_snapshot(path: Path) -> dict:
    """운영 파일의 존재 여부, 크기, SHA-256을 한 번에 기록합니다."""
    if not path.exists():
        return {"exists": False, "size": None, "sha256": None}
    return {
        "exists": True,
        "size": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def snapshot_unchanged(before: dict, after: dict) -> bool:
    """존재 여부와 내용 해시가 모두 같은 경우에만 불변으로 판정합니다."""
    return before["exists"] == after["exists"] and before["sha256"] == after["sha256"]


def print_snapshot(label: str, snapshot: dict) -> None:
    print(
        f"{label}: exists={snapshot['exists']}, "
        f"size={snapshot['size']}, sha256={snapshot['sha256']}"
    )


def _safe_console_text(text: str) -> str:
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, errors="replace").decode(encoding, errors="replace")


def run_node_regression_tests(
    env: dict,
    node_exe: Optional[str] = None,
    base_dir: Path = BASE_DIR,
) -> Tuple[int, List[Dict[str, object]]]:
    """지정된 JavaScript/CJS 회귀시험을 비운영 환경에서 개별 실행한다."""
    print("[RUN] Node.js JavaScript regression tests")
    print("-" * 60)

    node_bin = node_exe if node_exe is not None else shutil.which("node")
    if not node_bin:
        print("[FAIL] Node.js (node)를 찾을 수 없습니다. JavaScript 회귀시험을 건너뛸 수 없습니다.")
        results: List[Dict[str, object]] = [
            {"script": rel_path, "passed": False, "returncode": None, "reason": "node_not_found"}
            for rel_path in NODE_REGRESSION_TESTS
        ]
        for rel_path in NODE_REGRESSION_TESTS:
            print(f"[FAIL] {rel_path} (reason=node_not_found)")
        print(f"[JS] Passed 0/{len(NODE_REGRESSION_TESTS)} JavaScript regression tests")
        print("-" * 60)
        return 1, results

    node_env = env.copy()
    node_env["TZ"] = "Asia/Seoul"
    node_env["STOCKBOT_TEST_MODE"] = "1"
    node_env["KIWOOM_USE_MOCK"] = "True"

    results = []
    overall_rc = 0
    for rel_path in NODE_REGRESSION_TESTS:
        script_path = base_dir / rel_path
        if not script_path.is_file():
            print(f"[FAIL] {rel_path} (file not found)")
            results.append({"script": rel_path, "passed": False, "returncode": None, "reason": "file_not_found"})
            overall_rc = 1
            continue

        try:
            proc = subprocess.run(
                [node_bin, str(script_path)],
                cwd=str(base_dir),
                env=node_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except Exception as exc:
            print(f"[FAIL] {rel_path} (exception={exc})")
            results.append({"script": rel_path, "passed": False, "returncode": None, "reason": str(exc)})
            overall_rc = 1
            continue

        if proc.returncode == 0:
            print(f"[PASS] {rel_path} (rc=0)")
            results.append({"script": rel_path, "passed": True, "returncode": 0})
        else:
            print(f"[FAIL] {rel_path} (rc={proc.returncode})")
            combined_output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            if combined_output:
                print(_safe_console_text(combined_output[-2000:]))
            results.append({"script": rel_path, "passed": False, "returncode": proc.returncode})
            overall_rc = 1

    passed_count = sum(1 for item in results if item["passed"])
    print(f"[JS] Passed {passed_count}/{len(NODE_REGRESSION_TESTS)} JavaScript regression tests")
    print("-" * 60)
    return overall_rc, results


def main():
    print("=" * 60)
    print("[run_tests_isolated] 전체 테스트 격리 실행 래퍼")
    print("=" * 60)

    # 1. 사전 SHA-256 기록
    pre_db = file_snapshot(OP_DB)
    pre_json = file_snapshot(OP_JSON)
    pre_log = file_snapshot(OP_LOG)

    print_snapshot("[PRE]  DB", pre_db)
    print_snapshot("[PRE]  JSON", pre_json)
    print_snapshot("[PRE]  LOG", pre_log)
    print()

    # 2. 테스트 실행 (STOCKBOT_TEST_MODE=1)
    env = os.environ.copy()
    env["STOCKBOT_TEST_MODE"] = "1"
    env["STOCKBOT_ALLOW_LEGACY_V4_TESTS"] = "1"
    env.pop("STOCKBOT_REPORT_PROFILE", None)
    env["KIWOOM_USE_MOCK"] = "True"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # The bundled document/test runtime intentionally excludes optional live
    # API SDKs.  In test mode only, sitecustomize supplies inert import shims
    # so imports cannot create network/API side effects.
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TEST_SHIM_DIR), env.get("PYTHONPATH", "")]))
    python_exe = sys.executable

    print("[RUN] python -m unittest discover -s tests -p 'test_*.py'")
    print("-" * 60)

    with tempfile.NamedTemporaryFile(prefix="stockbot_full_regression_", suffix=".log", delete=False, mode="w", encoding="utf-8") as log_file:
        log_path = Path(log_file.name)
        result = subprocess.run(
            [python_exe, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
            env=env,
            cwd=str(BASE_DIR),
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    exit_code = result.returncode
    print(f"[LOG] stdout/stderr: {log_path}")
    print(_safe_console_text(log_path.read_text(encoding="utf-8", errors="replace")[-6000:]))

    print("-" * 60)
    print(f"[TEST] Exit code: {exit_code}")
    print()

    # 2b. JavaScript / CJS 회귀시험 실행
    js_exit_code, _ = run_node_regression_tests(env)
    print(f"[JS] Exit code: {js_exit_code}")
    print()

    # 3. 사후 SHA-256 계산
    post_db = file_snapshot(OP_DB)
    post_json = file_snapshot(OP_JSON)
    post_log = file_snapshot(OP_LOG)

    print("=" * 60)
    print("[POST] 운영파일 불변성 검증")
    print("=" * 60)

    db_ok = snapshot_unchanged(pre_db, post_db)
    json_ok = snapshot_unchanged(pre_json, post_json)
    log_ok = snapshot_unchanged(pre_log, post_log)

    print(f"DB   : {'OK (UNCHANGED)' if db_ok else 'CHANGED!'}")
    print_snapshot("  PRE", pre_db)
    print_snapshot("  POST", post_db)
    print(f"JSON : {'OK (UNCHANGED)' if json_ok else 'CHANGED!'}")
    print_snapshot("  PRE", pre_json)
    print_snapshot("  POST", post_json)
    print(f"LOG  : {'OK (UNCHANGED)' if log_ok else 'CHANGED!'}")
    print_snapshot("  PRE", pre_log)
    print_snapshot("  POST", post_log)
    print()

    if not db_ok:
        print("[FAIL] 운영 DB가 전체 테스트 중 변경되었습니다!")
        sys.exit(1)
    if not json_ok:
        print("[FAIL] 운영 JSON이 전체 테스트 중 변경되었습니다!")
        sys.exit(1)
    if not log_ok:
        print("[FAIL] 운영 로그가 전체 테스트 중 변경되었습니다!")
        sys.exit(1)

    if exit_code != 0:
        print("[FAIL] Python 테스트 실패 (운영 파일은 보존됨)")
        sys.exit(exit_code)
    if js_exit_code != 0:
        print("[FAIL] JavaScript 테스트 실패 (운영 파일은 보존됨)")
        sys.exit(js_exit_code)

    print("[SUCCESS] 전체 Python/JavaScript 테스트 통과 및 운영 DB/JSON/로그 불변성 확인 완료")
    sys.exit(0)


if __name__ == "__main__":
    main()
