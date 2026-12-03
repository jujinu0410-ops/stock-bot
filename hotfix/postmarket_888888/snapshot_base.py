"""Capture baseline /app SHA-256 manifest and unmodified 09:35 / 13:35 outputs."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo


def sha256_tree(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def run_intraday_session(session_code: str, tm_n: str, ts_iso: str, previous=None):
    from src.notifications import market_briefing_data as mbd
    from src.notifications import market_briefing_renderer as mbr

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
    os.environ.pop("KIS_APP_KEY", None)
    os.environ.pop("KIS_APP_SECRET", None)
    files = sha256_tree(Path("/app"))
    os.chdir("/app/m30")
    sys.path.insert(0, "/app/m30")
    res_0935 = run_intraday_session("0935", "093501", "2026-12-03T09:35:15+09:00")
    res_1335 = run_intraday_session("1335", "133501", "2026-12-03T13:35:15+09:00", previous=res_0935["snapshot"])
    print(json.dumps({
        "files": files,
        "intraday_0935": res_0935,
        "intraday_1335": res_1335,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
