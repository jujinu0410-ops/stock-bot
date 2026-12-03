"""Container-level offline verification for the Option A postmarket 888888/999999 hotfix.

Executed inside `docker start` (`--network none`) as `USER stockbot` (uid=1000).
Verifies all 7 criteria:
1. Runtime user uid/gid ('stockbot', 1000:1000), target file permissions (0644), targeted .pyc ownership.
2. Network isolation (`--network none`).
3. Exact /app/m30 import resolution matching m30_job_entry.py cwd=/app/m30.
4. Real runtime logger write under /tmp/stockbot/logs (with STOCKBOT_CLOUD_MODE=1, WITHOUT STOCKBOT_TEST_MODE).
5. Offline POSTMARKET ('888888', '999999', '999999'+'888888'), INTRADAY block, price mismatch block,
   invalid stamp block, and secret redaction.
6. Byte-for-byte preservation of 09:35 & 13:35 JSON snapshots and rendered HTML against unmodified 67fd7e35.
7. SHA-256 immutability of ALL non-target runtime files under /app and /app/m30 AFTER runtime imports & logging.
"""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import pwd
import socket
import sys
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo


def sha256_tree(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def run_intraday_session(mbd, mbr, session_code: str, tm_n: str, ts_iso: str, previous=None):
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
    return {"snapshot": snap, "html": html}


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: verify_container.py <base_snapshot.json>")
    os.environ.pop("KIS_APP_KEY", None)
    os.environ.pop("KIS_APP_SECRET", None)

    base_snapshot = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    base_files = base_snapshot["files"]

    # 1. Runtime user = stockbot (1000:1000) & target permissions/ownership
    uid = os.getuid()
    gid = os.getgid()
    uname = pwd.getpwuid(uid).pw_name
    assert uid == 1000 and gid == 1000 and uname == "stockbot", (uid, gid, uname)
    notif_dir = Path("/app/m30/src/notifications")
    for fname in ("market_briefing_data.py", "market_briefing_renderer.py"):
        fpath = notif_dir / fname
        st = fpath.stat()
        mode = oct(st.st_mode & 0o777)
        assert st.st_uid == 1000 and st.st_gid == 1000 and mode == "0o644", (fpath, st.st_uid, st.st_gid, mode)
    pycache_dir = notif_dir / "__pycache__"
    for prefix in ("market_briefing_data.cpython-", "market_briefing_renderer.cpython-"):
        pycs = list(pycache_dir.glob(f"{prefix}*.pyc"))
        assert len(pycs) == 1, (prefix, pycs)
        assert pycs[0].stat().st_uid == 1000, (pycs[0], pycs[0].stat().st_uid)
    print(f"[OK-1] runtime user={uname} uid={uid} gid={gid}, target .py (0644) & .pyc owned by uid=1000")

    # 2. Network isolation proof (--network none)
    try:
        sock = socket.create_connection(("1.1.1.1", 443), timeout=1)
        sock.close()
        raise AssertionError("Network should be disabled under --network none")
    except OSError as exc:
        print(f"[OK-2] network isolation verified (--network none -> {type(exc).__name__})")

    # 3. Actual /app/m30/ import path matching m30_job_entry.py
    sys.path.insert(0, "/app")
    import m30_job_entry
    assert m30_job_entry.is_active() is True
    sys.path.remove("/app")
    os.chdir("/app/m30")
    sys.path.insert(0, "/app/m30")
    from src.notifications import market_briefing_data as mbd
    from src.notifications import market_briefing_renderer as mbr
    assert Path(mbd.__file__).resolve() == Path("/app/m30/src/notifications/market_briefing_data.py")
    assert Path(mbr.__file__).resolve() == Path("/app/m30/src/notifications/market_briefing_renderer.py")
    print(f"[OK-3] /app/m30 import resolution verified: {mbd.__file__}, {mbr.__file__}")

    # 4. Real runtime logger write under /tmp/stockbot/logs (no STOCKBOT_TEST_MODE)
    assert os.environ.get("STOCKBOT_TEST_MODE") is None
    from src.utils.logger import logger
    logger.info("container_runtime_log_write_probe")
    log_file = Path("/tmp/stockbot/logs/stock_system.log")
    assert log_file.exists() and "container_runtime_log_write_probe" in log_file.read_text(encoding="utf-8")
    print(f"[OK-4] runtime logger write verified as {uname}: {log_file}")

    # 5. Sentinel POSTMARKET allow / INTRADAY block / price & change mismatch block / invalid stamp / redaction
    kst = ZoneInfo("Asia/Seoul")
    q_at = datetime(2026, 12, 3, 15, 50, 25, tzinfo=kst)
    raw_combo = {
        "return_code": 0,
        "cur_prc": "+5518.27",
        "pred_pre_sig": "2",
        "pred_pre": "+169.41",
        "flu_rt": "+3.17",
        "inds_cur_prc_tm": [
            {"tm_n": "999999", "cur_prc_n": "+5518.27", "pred_pre_sig_n": "2", "pred_pre_n": "+169.41"},
            {"tm_n": "888888", "cur_prc_n": "+5518.27", "pred_pre_sig_n": "2", "pred_pre_n": "+169.41"},
            {"tm_n": "153030", "cur_prc_n": "+5517.86", "pred_pre_sig_n": "2", "pred_pre_n": "+169.00"},
        ],
    }
    raw_888 = {**raw_combo, "inds_cur_prc_tm": [dict(raw_combo["inds_cur_prc_tm"][1])]}
    raw_999 = {**raw_combo, "inds_cur_prc_tm": [dict(raw_combo["inds_cur_prc_tm"][0])]}

    for label, body in [("combo_999_888", raw_combo), ("only_888", raw_888), ("only_999", raw_999)]:
        parsed = mbd.parse_index(body, "KOSPI", q_at, allow_closing_sentinel=True)
        assert parsed["source_time"] is None and parsed["price_date"] is None and parsed["final"] is False, label
        # Intraday must block
        try:
            mbd.parse_index(body, "KOSPI", q_at, allow_closing_sentinel=False)
            raise AssertionError(f"Intraday should block {label}")
        except ValueError:
            pass

    # End-to-end parse_index -> assert_dispatchable -> render_market_briefing on combo_999_888
    snap_post = {
        "session": "1550",
        "request_date": "2026-12-03",
        "queried_at": q_at.isoformat(),
        "quotes": {
            m: mbd.parse_index(raw_combo, m, q_at, allow_closing_sentinel=True)
            for m in ("KOSPI", "KOSDAQ", "KOSPI200")
        },
        "flows": {
            m: {
                "market": m, "foreign": "100", "institution": "50", "individual": "-150",
                "unit": "억원", "request_date": "2026-12-03", "source_date": None, "source_time": None,
                "queried_at": q_at.isoformat(), "source": "KIWOOM ka10051 · KRX · 금액",
                "final": False, "status": "AVAILABLE",
            }
            for m in ("KOSPI", "KOSDAQ")
        },
        "errors": [],
        "source_contract_verified": None,
    }
    snap_post["quotes"]["KOSDAQ"]["market"] = "KOSDAQ"
    snap_post["quotes"]["KOSPI200"]["market"] = "KOSPI200"
    mbd.assert_dispatchable(snap_post)
    html_post = mbr.render_market_briefing(snap_post, [])
    assert "기준시각 미제공" in html_post and "99:99:99" not in html_post and "88:88:88" not in html_post

    # Price mismatch & change mismatch & invalid stamp blocks
    bad_cases = [
        ("top_price_mismatch", {**raw_combo, "inds_cur_prc_tm": [{**raw_combo["inds_cur_prc_tm"][0], "cur_prc_n": "+5518.00"}]}),
        ("cross_row_price_mismatch", {**raw_combo, "inds_cur_prc_tm": [raw_combo["inds_cur_prc_tm"][0], {**raw_combo["inds_cur_prc_tm"][1], "cur_prc_n": "+5518.00"}]}),
        ("cross_row_change_mismatch", {**raw_combo, "inds_cur_prc_tm": [raw_combo["inds_cur_prc_tm"][0], {**raw_combo["inds_cur_prc_tm"][1], "pred_pre_n": "+169.00"}]}),
        ("invalid_777777", {**raw_combo, "inds_cur_prc_tm": [{**raw_combo["inds_cur_prc_tm"][0], "tm_n": "777777"}]}),
        ("invalid_259999", {**raw_combo, "inds_cur_prc_tm": [{**raw_combo["inds_cur_prc_tm"][0], "tm_n": "259999"}]}),
    ]
    for name, bad_body in bad_cases:
        try:
            mbd.parse_index(bad_body, "KOSPI", q_at, allow_closing_sentinel=True)
            raise AssertionError(f"{name} should have been rejected")
        except ValueError:
            pass
    assert mbr._format_source_time("999999") == "미제공"
    assert mbr._format_source_time("888888") == "미제공"
    assert mbr._format_source_time("093501") == "09:35:01"
    redacted = mbd._safe_error_reason(ValueError("Authorization: Bearer SECRET_VAL token=MY_TOK"))
    assert "SECRET_VAL" not in redacted and "MY_TOK" not in redacted and "[REDACTED]" in redacted
    print("[OK-5] POSTMARKET 888888/999999 allow, INTRADAY block, price/change mismatch block, redaction verified")

    # 6. Existing 09:35 & 13:35 JSON + HTML exact parity against unmodified base image
    cur_0935 = run_intraday_session(mbd, mbr, "0935", "093501", "2026-12-03T09:35:15+09:00")
    cur_1335 = run_intraday_session(mbd, mbr, "1335", "133501", "2026-12-03T13:35:15+09:00", previous=cur_0935["snapshot"])
    assert cur_0935 == base_snapshot["intraday_0935"], "09:35 JSON/HTML parity mismatch"
    assert cur_1335 == base_snapshot["intraday_1335"], "13:35 JSON/HTML parity mismatch"
    print("[OK-6] 09:35 & 13:35 JSON snapshot and rendered HTML 100% identical to unmodified 67fd7e35")

    # 7. Non-target SHA-256 immutability across entire /app tree (checked AFTER runtime imports & logging)
    cur_files = sha256_tree(Path("/app"))
    allowed_changes = {
        "m30/src/notifications/market_briefing_data.py",
        "m30/src/notifications/market_briefing_renderer.py",
        "m30/src/notifications/__pycache__/market_briefing_data.cpython-312.pyc",
        "m30/src/notifications/__pycache__/market_briefing_renderer.cpython-312.pyc",
    }
    diffs = [r for r in sorted(set(base_files) | set(cur_files)) if base_files.get(r) != cur_files.get(r)]
    unexpected = [r for r in diffs if r not in allowed_changes]
    assert not unexpected, f"Unexpected /app runtime file changes: {unexpected}"
    assert "m30/src/notifications/market_briefing_data.py" in diffs
    assert "m30/src/notifications/market_briefing_renderer.py" in diffs
    print(f"[OK-7] SHA-256 immutability verified: {len(cur_files) - len(diffs)} untouched, changed={diffs}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
