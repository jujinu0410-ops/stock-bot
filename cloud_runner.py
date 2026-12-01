"""
cloud_runner.py

StockBot Google Cloud Run Jobs Orchestrator (Phase 1)

State Machine
-------------
A. GCS Dispatch Receipt exists
   -> ALREADY_COMPLETED: skip all computation and email.

B. Receipt missing
   AND current state manifest committed_run_id == current run_id
   AND prepared dispatch validates OK
   -> RESUME_PENDING_EMAIL: V4/Policy/state mutation forbidden;
      resume from Gmail using persisted prepared dispatch only.

   AND prepared dispatch validation FAILS
   -> PREPARED_DISPATCH_INVALID: Fail-Closed immediately.
      Never fall through to FRESH.

C. Receipt missing
   AND committed_run_id != current run_id (or no current.json)
   -> FRESH execution:
      1. Download GCS state bundle
      2. V4 analysis (skip_email=True)
      3. Validate report_payload (Fail-Closed: None -> RuntimeError)
      4. Persist prepared dispatch (subject, HTML, XLSX) to state_dir
      5. GCS bundle CAS commit (includes prepared_dispatch/)
      6. Gmail dispatch (best-effort idempotent, duplicate risk minimized,
         NOT exactly-once guaranteed)
      7. Create immutable GCS dispatch receipt (if_generation_match=0)
      8. Record SQLite secondary audit

Gmail SMTP caveat
-----------------
There is a narrow crash window between Gmail server reception and
receipt creation (Crash Point E). A re-run may send a duplicate email.
The implementation is best-effort idempotent / duplicate risk minimized.
The phrases "exactly once" and "100%% duplicate-free" must NOT be used.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from src.utils.logger import logger
from src.utils.gcs_state_adapter import (
    GCSStateAdapter,
    StateAdapterError,
    StateConflictError,
    CorruptStateError,
    StateIntegrityError,
    PREPARED_DISPATCH_XLSX,
)
from src.database.db_manager import DatabaseManager

_SM_ALREADY_COMPLETED = "ALREADY_COMPLETED"
_SM_RESUME = "RESUME_PENDING_EMAIL"
_SM_FRESH = "FRESH"


def get_current_kst_time() -> datetime:
    """Returns current datetime in Asia/Seoul timezone (KST / UTC+9)."""
    try:
        return datetime.now(ZoneInfo("Asia/Seoul"))
    except Exception:
        # Fallback for environments lacking tzdata package (e.g. Windows offline)
        from datetime import timezone, timedelta
        return datetime.now(timezone(timedelta(hours=9)))


def resolve_session_code(
    kst_dt: datetime,
    report_mode: str,
    report_session: Optional[str] = None,
) -> str:
    """Returns the scheduled report session represented by a KST run time."""
    mode = (report_mode or "").strip().upper()
    from src.notifications.market_briefing_data import enabled as briefing_enabled, SESSIONS, kst
    if report_session is not None:
        if not briefing_enabled() or report_session not in SESSIONS or SESSIONS[report_session][0] != mode:
            raise ValueError(f"INVALID_BRIEFING_SESSION: session={report_session!r} mode={mode!r}")
        return report_session
    if briefing_enabled() and mode in ("INTRADAY", "POSTMARKET"):
        kst_dt = kst(kst_dt)
        return "1550" if mode == "POSTMARKET" else ("1335" if kst_dt.hour >= 13 else "0935")
    if mode == "INTRADAY":
        # Both intraday schedulers pass only --mode INTRADAY.  Their KST
        # trigger windows must therefore have distinct idempotency keys.
        return "1335" if kst_dt.hour >= 13 else "1120"
    elif mode == "POSTMARKET":
        return "1535"
    elif mode == "SHADOW_SCAN":
        from src.runtime.krx_calendar import KRXCalendar
        bar_info = KRXCalendar.get_completed_30m_bar(kst_dt)
        if bar_info:
            return bar_info[2].replace(":", "")
        return kst_dt.strftime("%H%M")
    else:
        raise ValueError(
            f"INVALID_REPORT_MODE: {mode!r}. "
            "Allowed modes are INTRADAY, POSTMARKET, or SHADOW_SCAN."
        )


def build_run_id(
    kst_dt: datetime,
    report_mode: str,
    report_session: Optional[str] = None,
) -> str:
    """Builds deterministic run ID, e.g. 20260901_INTRADAY_1120."""
    mode = (report_mode or "").strip().upper()
    session_code = resolve_session_code(kst_dt, mode, report_session=report_session)
    date_str = kst_dt.strftime("%Y%m%d")
    return f"{date_str}_{mode}_{session_code}"


def _validate_report_payload(payload: Any, run_id: str) -> None:
    """
    FIX-2: Fail-Closed validation of report_payload.
    Raises RuntimeError if payload is None or missing required fields.
    State commit, Gmail, and receipt creation MUST NOT happen if this raises.
    """
    if payload is None:
        raise RuntimeError(
            f"REPORT_PAYLOAD_MISSING: run_id={run_id} - "
            "run_post_market_analysis returned None payload. "
            "State commit, Gmail, and receipt creation are forbidden."
        )
    required = ("subject", "html_report", "notifier", "dispatch_id", "dispatch_tag")
    missing = [f for f in required if not payload.get(f)]
    if missing:
        raise RuntimeError(
            f"REPORT_PAYLOAD_MISSING_FIELDS: run_id={run_id} missing={missing}. "
            "State commit, Gmail, and receipt creation are forbidden."
        )


def validate_live_account_positions(
    positions: Any,
    *,
    require_avg_buy_price: bool = False,
) -> List[Dict[str, Any]]:
    """Fail-Closed validation of live account positions before GCS state commit."""
    if not isinstance(positions, list) or not positions:
        raise ValueError("INVALID_LIVE_ACCOUNT_POSITIONS: empty or non-list positions")
    seen: set[str] = set()
    validated: List[Dict[str, Any]] = []
    for item in positions:
        if not isinstance(item, dict):
            raise ValueError("INVALID_LIVE_ACCOUNT_POSITIONS: position item must be dict")
        code = str(item.get("stock_code") or "").strip()
        if not re.fullmatch(r"\d{6}|Q\d{6}", code):
            raise ValueError(f"INVALID_LIVE_ACCOUNT_POSITIONS: invalid stock_code {code!r}")
        if code in seen:
            raise ValueError(f"INVALID_LIVE_ACCOUNT_POSITIONS: duplicate stock_code {code!r}")
        seen.add(code)
        required_fields = ("quantity", "current_price", "avg_buy_price") if (
            require_avg_buy_price or "avg_buy_price" in item
        ) else ("quantity", "current_price")
        for field in required_fields:
            raw = item.get(field)
            if isinstance(raw, bool):
                raise ValueError(f"INVALID_LIVE_ACCOUNT_POSITIONS: invalid {field} for {code}")
            try:
                num = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"INVALID_LIVE_ACCOUNT_POSITIONS: non-numeric {field} for {code}"
                ) from exc
            if not math.isfinite(num) or num <= 0:
                raise ValueError(
                    f"INVALID_LIVE_ACCOUNT_POSITIONS: non-positive {field} for {code}"
                )
        validated.append(item)
    return validated


_SECRET_KEY_PATTERN = (
    r"(?:access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"api[_-]?key|app[_-]?key|app[_-]?secret|client[_-]?secret|"
    r"secret|token|pass(?:word|wd))"
)
_QUOTED_BEARER_RE = re.compile(
    r"(?i)(['\"]?authorization['\"]?\s*[:=]\s*)(['\"])\s*bearer\s+(?:\\.|(?!\2).)*\2"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[^\s\"',;}\]]+")
_QUOTED_SECRET_KV_RE = re.compile(
    rf"(?i)(['\"]?{_SECRET_KEY_PATTERN}['\"]?\s*[:=]\s*)(['\"])(?:\\.|(?!\2).)*\2"
)
_UNQUOTED_SECRET_KV_RE = re.compile(
    rf"(?i)(\b{_SECRET_KEY_PATTERN}\b\s*[:=]\s*)(?!\[REDACTED\])[^\s\"',;}}\]]+"
)
_SECRET_KEY_NAME_RE = re.compile(r"^(?:accesstoken|refreshtoken|idtoken|apikey|appkey|appsecret|clientsecret|secret|token|password|passwd)$")


def _is_secret_key_name(key_name: Optional[str]) -> bool:
    if not key_name:
        return False
    normalized = re.sub(r"[^a-z0-9]", "", str(key_name).lower())
    return bool(_SECRET_KEY_NAME_RE.match(normalized))


def _sanitize_stage_text(value: Any, max_len: Optional[int] = 240) -> Optional[str]:
    """Redact credentials/tokens across JSON, key=value, and Bearer formats before any truncation."""
    if value is None:
        return None
    text = str(value)
    text = _QUOTED_BEARER_RE.sub(r"\1\2Bearer [REDACTED]\2", text)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _QUOTED_SECRET_KV_RE.sub(r"\1\2[REDACTED]\2", text)
    text = _UNQUOTED_SECRET_KV_RE.sub(r"\1[REDACTED]", text)
    if max_len is not None:
        return text[:max_len]
    return text


def _sanitize_stage_value(
    value: Any,
    *,
    key_name: Optional[str] = None,
    max_str_len: Optional[int] = None,
) -> Any:
    """Recursively sanitize dicts, lists/tuples, and string scalars for stage_status."""
    if isinstance(value, dict):
        return {
            k: _sanitize_stage_value(v, key_name=str(k), max_str_len=max_str_len)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_stage_value(item, key_name=key_name, max_str_len=max_str_len)
            for item in value
        ]
    if key_name and str(key_name).strip().lower() == "authorization" and value is not None:
        text = str(value)
        if re.search(r"(?i)\bbearer\b", text):
            return "Bearer [REDACTED]"
        return "[REDACTED]"
    if _is_secret_key_name(key_name) and value is not None:
        return "[REDACTED]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _sanitize_stage_text(value, max_len=max_str_len)


def _summarize_missing_market_data(snapshot: Any) -> tuple[List[str], List[str]]:
    """Extract secret-free missing market tags and Kiwoom errors from a briefing snapshot."""
    if not isinstance(snapshot, dict):
        return ["SNAPSHOT_MISSING"], []
    missing: List[str] = []
    quotes = snapshot.get("quotes") or {}
    for market in ("KOSPI", "KOSDAQ", "KOSPI200"):
        if (quotes.get(market) or {}).get("status") != "AVAILABLE":
            missing.append(f"QUOTE:{market}")
    flows = snapshot.get("flows") or {}
    for market in ("KOSPI", "KOSDAQ"):
        if (flows.get(market) or {}).get("status") != "AVAILABLE":
            missing.append(f"FLOW:{market}")
    errors = [_sanitize_stage_text(err, 160) or "" for err in (snapshot.get("errors") or [])]
    return missing, errors


class CloudRunner:
    """
    Orchestrates single-run Cloud Run Job execution with 3-state machine:
    ALREADY_COMPLETED / RESUME_PENDING_EMAIL / FRESH.
    """

    def __init__(
        self,
        report_mode: Optional[str] = None,
        bucket_name: Optional[str] = None,
        prefix: str = "stockbot-state",
        state_dir: Optional[Path] = None,
        storage_client: Any = None,
        force: bool = False,
        asof_dt: Optional[datetime] = None,
        report_session: Optional[str] = None,
    ):
        self.kst_now = asof_dt or get_current_kst_time()
        self.report_mode = self._resolve_report_mode(report_mode)
        self.report_session = report_session
        self.session_code = resolve_session_code(
            self.kst_now,
            self.report_mode,
            report_session=report_session,
        )
        self.run_id = build_run_id(
            self.kst_now,
            self.report_mode,
            report_session=report_session,
        )
        self.dispatch_id = f"{self.kst_now.strftime('%Y%m%d')}_{self.session_code}"

        self.state_dir = Path(
            state_dir or os.getenv("STOCKBOT_STATE_DIR") or "/tmp/stockbot"
        ).resolve()
        self.force = force

        self.state_adapter = GCSStateAdapter(
            bucket_name=bucket_name,
            prefix=prefix,
            state_dir=self.state_dir,
            storage_client=storage_client,
        )

    def _resolve_report_mode(self, explicit_mode: Optional[str]) -> str:
        mode = (explicit_mode or os.getenv("REPORT_MODE") or "").strip().upper()
        if mode in ("INTRADAY", "POSTMARKET", "SHADOW_SCAN"):
            return mode
        err = (
            f"INVALID_REPORT_MODE: {mode!r}. "
            "Allowed modes are INTRADAY, POSTMARKET, or SHADOW_SCAN. "
            "Auto-detection is forbidden."
        )
        logger.critical(f"[CloudRunner] {err}")
        raise ValueError(err)

    def _detect_state(self) -> str:
        """
        Detects state machine branch with minimal GCS I/O.
        No full bundle download at this stage.
        """
        if self.report_mode == "SHADOW_SCAN":
            return "SHADOW_SCAN"
        if not self.force and self.state_adapter.has_dispatch_receipt(self.run_id):
            return _SM_ALREADY_COMPLETED
        committed_run_id = self.state_adapter.get_committed_run_id()
        if committed_run_id == self.run_id:
            return _SM_RESUME
        return _SM_FRESH

    def _dispatch_email(
        self,
        notifier: Any,
        subject: str,
        html_content: str,
        attachments: List,
        run_id: str,
    ) -> bool:
        """
        Sends Gmail. Returns sent_success.
        SMTP is best-effort idempotent - duplicate risk minimized, NOT exactly-once.
        """
        sent_success = notifier.send_email(
            subject=subject,
            html_content=html_content,
            attachments=attachments,
        )
        # The isolated test suite suppresses delivery failures by default, but an
        # explicit legacy V4 regression run must exercise production failure semantics.
        if not sent_success and (
            os.getenv("STOCKBOT_TEST_MODE") != "1"
            or os.getenv("STOCKBOT_ALLOW_LEGACY_V4_TESTS") == "1"
        ):
            raise RuntimeError(
                f"Gmail dispatch failed for {run_id} to {notifier.recipient_email}"
            )
        logger.info(
            f"[CloudRunner] Gmail step completed "
            f"(sent_success={sent_success}, "
            "best-effort idempotent - duplicate risk minimized)."
        )
        return sent_success

    def _create_receipt(
        self,
        run_id: str,
        dispatch_id: str,
        notifier: Any,
        subject: str,
        bundle_path: str,
        held_count: int,
    ) -> str:
        receipt_data = {
            "run_id": run_id,
            "dispatch_id": dispatch_id,
            "report_mode": self.report_mode,
            "sent_at_kst": get_current_kst_time().strftime("%Y-%m-%d %H:%M:%S"),
            "recipient_email": getattr(notifier, "recipient_email", "test@test.com"),
            "subject": subject,
            "bundle_path": bundle_path,
            "held_count": held_count,
        }
        return self.state_adapter.create_dispatch_receipt(run_id, receipt_data)

    def _run_already_completed(self) -> Dict[str, Any]:
        logger.info(
            f"[ALREADY_COMPLETED] GCS Dispatch Receipt "
            f"{self.state_adapter.get_dispatch_receipt_path(self.run_id)!r} "
            "already exists. Skipping duplicate execution."
        )
        return {
            "status": _SM_ALREADY_COMPLETED,
            "run_id": self.run_id,
            "dispatch_id": self.dispatch_id,
            "message": "Duplicate execution skipped via GCS immutable dispatch receipt.",
        }

    def _run_resume(
        self,
        bundle_path: str,
        db: DatabaseManager,
    ) -> Dict[str, Any]:
        """
        RESUME_PENDING_EMAIL:
        V4 / Policy / state mutation are FORBIDDEN.
        Retries Gmail only using persisted prepared dispatch.
        """
        logger.info(
            f"[RESUME_PENDING_EMAIL] run_id={self.run_id}: "
            "State already committed. Resuming from Gmail only. "
            "V4, Policy, and state mutation are FORBIDDEN."
        )

        pd = self.state_adapter.load_prepared_dispatch()
        if not self.state_adapter.validate_prepared_dispatch(pd, self.run_id):
            raise RuntimeError(
                f"PREPARED_DISPATCH_INVALID: run_id={self.run_id} - "
                "State already committed, but prepared dispatch validation failed. "
                "Cannot resume safely - aborting."
            )

        subject = pd["subject"]
        html_content = pd["html_content"]
        report_mode = pd["report_mode"]

        attachments: List = []
        xlsx_bundle = pd.get("xlsx_bundle_path")
        if xlsx_bundle:
            xlsx_file = self.state_dir / xlsx_bundle
            if xlsx_file.exists():
                attachments.append(xlsx_file)

        from src.notifications.gmail_notifier import GmailNotifier
        notifier = GmailNotifier()

        logger.info(
            f"[CloudRunner RESUME] Dispatching Gmail (resume) "
            f"to {notifier.recipient_email} - "
            "best-effort idempotent, duplicate risk minimized."
        )
        self._dispatch_email(notifier, subject, html_content, attachments, self.run_id)

        receipt_path = self._create_receipt(
            run_id=self.run_id,
            dispatch_id=self.dispatch_id,
            notifier=notifier,
            subject=subject,
            bundle_path=bundle_path,
            held_count=0,
        )

        db.record_dispatch_success(
            self.dispatch_id,
            f"RESUMED_{report_mode}",
            getattr(notifier, "recipient_email", "test@test.com"),
            subject,
        )

        logger.info(f"[CloudRunner RESUME] Completed. Receipt={receipt_path}")
        return {
            "status": _SM_RESUME,
            "run_id": self.run_id,
            "dispatch_id": self.dispatch_id,
            "receipt_path": receipt_path,
            "message": "Resumed from prepared dispatch after prior state commit.",
        }

    def _run_postmarket_outcome_maintenance(self, db: DatabaseManager) -> Optional[Dict[str, Any]]:
        """Run SHADOW outcome attribution before the POSTMARKET state commit.

        This is intentionally fail-isolated: report generation and dispatch continue
        even when maintenance fails, but the failure is logged and returned in bundle
        metadata for observability.
        """
        from src.notifications.market_briefing_data import enabled as briefing_enabled

        if self.report_mode != "POSTMARKET" or briefing_enabled():
            return None

        try:
            from src.runtime.runtime_scheduler import RuntimeScheduler

            logger.info("[CloudRunner POSTMARKET] Running Outcome Maintenance before GCS commit...")
            scheduler = RuntimeScheduler(db_manager=db)
            result = scheduler._execute_outcome_maintenance(is_manual=self.force)
            if result.get("status") != "SUCCESS":
                logger.warning(
                    "[CloudRunner POSTMARKET] Outcome Maintenance degraded: %s",
                    result,
                )
            else:
                logger.info(
                    "[CloudRunner POSTMARKET] Outcome Maintenance completed: %s/%s journals evaluated.",
                    result.get("outcomes_evaluated", 0),
                    result.get("total_journals", 0),
                )
            return result
        except Exception as exc:
            logger.exception("[CloudRunner POSTMARKET] Outcome Maintenance failed but report will continue.")
            return {"status": "FAILED", "error": str(exc)}

    def _write_stage_status(self, status_payload: Dict[str, Any]) -> Path:
        """Persist secret-free stage status as pure stdout Cloud Logging JSON, local JSON, and GCS object."""
        gcs_object = f"{self.state_adapter.prefix}/stage_status/{self.run_id}.json"
        sanitized_payload = _sanitize_stage_value(dict(status_payload or {}))
        for key, max_len in (
            ("error_code", 120),
            ("error_detail", 240),
            ("account_error", 240),
            ("market_error", 240),
        ):
            if key in sanitized_payload and isinstance(sanitized_payload[key], str):
                sanitized_payload[key] = sanitized_payload[key][:max_len]
        if "provider_errors" in sanitized_payload and isinstance(sanitized_payload["provider_errors"], list):
            sanitized_payload["provider_errors"] = [
                (err[:160] if isinstance(err, str) else _sanitize_stage_text(err, 160) or "")
                for err in sanitized_payload["provider_errors"]
            ]

        stages_map = sanitized_payload.get("stages") if isinstance(sanitized_payload.get("stages"), dict) else {}
        is_error = bool(
            sanitized_payload.get("failure_stage")
            or any(val == "FAILED" for val in stages_map.values())
        )
        severity = "ERROR" if is_error else "INFO"

        record = {
            "severity": severity,
            "event": "STOCKBOT_STAGE_STATUS",
            "run_id": self.run_id,
            "dispatch_id": self.dispatch_id,
            "report_mode": self.report_mode,
            "session_code": self.session_code,
            "timestamp_kst": get_current_kst_time().strftime("%Y-%m-%d %H:%M:%S"),
            "stage_status_gcs_path": gcs_object,
            **sanitized_payload,
        }
        default_ser = lambda obj: _sanitize_stage_text(obj, 240)
        payload_text = json.dumps(record, ensure_ascii=False, indent=2, default=default_ser)
        structured_line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=default_ser)
        try:
            sys.stdout.write(structured_line + "\n")
            sys.stdout.flush()
        except Exception:
            pass

        path = self.state_dir / "logs" / f"stage_status_{self.run_id}.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(payload_text, encoding="utf-8")
        except Exception as exc:
            logger.warning("[CloudRunner] Local stage_status write skipped run_id=%s err=%s", self.run_id, type(exc).__name__)

        try:
            client = self.state_adapter._get_storage_client()
            if client is not None and self.state_adapter.bucket_name:
                blob = client.bucket(self.state_adapter.bucket_name).blob(gcs_object)
                blob.upload_from_string(payload_text.encode("utf-8"), content_type="application/json")
        except Exception as exc:
            logger.warning(
                "[CloudRunner] GCS stage_status upload failed without masking primary result run_id=%s err=%s",
                self.run_id,
                type(exc).__name__,
            )
        return path

    def run_decoupled_briefing_pipeline(
        self,
        *,
        db: DatabaseManager,
        current_generation: Optional[int],
        account_sync_fn: Any,
        market_collect_fn: Any,
        market_validate_fn: Any,
        briefing_build_fn: Any,
        current_manifest: Optional[Dict[str, Any]] = None,
        require_avg_buy_price: bool = False,
    ) -> Dict[str, Any]:
        """Execute decoupled A (account sync), B (market quotes), and C (briefing) stages.

        Stage A commits the validated live-account bundle to GCS before market quote
        validation so a transient quote failure never blocks closing account sync.
        Invalid or empty account positions fail closed before any GCS commit.
        """
        postmarket_synced = self.report_mode == "POSTMARKET"
        holdings_file = self.state_dir / "config" / "portfolio_holdings.json"
        stage_a_run_id = f"{self.run_id}_ACCOUNT_SYNC"
        already_synced_stage_a = (
            not self.force
            and isinstance(current_manifest, dict)
            and current_manifest.get("run_id") == stage_a_run_id
            and (current_manifest.get("metadata") or {}).get("account_sync_status") == "SUCCESS"
            and holdings_file.exists()
        )
        account_sync_reused = False

        # Stage A: Live account sync & fail-closed validation -> GCS bundle commit
        try:
            if already_synced_stage_a:
                cached_positions = json.loads(holdings_file.read_text(encoding="utf-8"))
                positions = validate_live_account_positions(
                    cached_positions,
                    require_avg_buy_price=require_avg_buy_price,
                )
                account_gen = current_generation
                account_bundle_path = str(
                    (current_manifest.get("metadata") or {}).get("account_sync_bundle_path")
                    or stage_a_run_id
                )
                account_sync_reused = True
                logger.info(
                    "[CloudRunner] Reusing already-committed Stage A account sync run_id=%s held=%s",
                    stage_a_run_id,
                    len(positions),
                )
            else:
                raw_positions = account_sync_fn(db)
                positions = validate_live_account_positions(
                    raw_positions,
                    require_avg_buy_price=require_avg_buy_price,
                )
                holdings_file.parent.mkdir(parents=True, exist_ok=True)
                holdings_file.write_text(
                    json.dumps(positions, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                self.state_adapter._validate_sqlite_integrity()
                synced_at_kst = get_current_kst_time().strftime("%Y-%m-%d %H:%M:%S")
                account_bundle_path, _ = self.state_adapter.create_and_upload_bundle(
                    run_id=stage_a_run_id,
                    expected_generation=current_generation,
                    metadata={
                        "report_mode": self.report_mode,
                        "dispatch_id": self.dispatch_id,
                        "account_sync_status": "SUCCESS",
                        "account_synced_at_kst": synced_at_kst,
                        "market_quotes_status": "PENDING",
                        "briefing_status": "PENDING",
                        "held_count": len(positions),
                        "postmarket_1550_synced": postmarket_synced,
                    },
                )
                pointer_blob = (
                    self.state_adapter._get_storage_client()
                    .bucket(self.state_adapter.bucket_name)
                    .blob(f"{self.state_adapter.prefix}/current.json")
                )
                pointer_blob.reload()
                account_gen = pointer_blob.generation
        except Exception as exc:
            # Stage A failed -> never commit account bundle to GCS; still evaluate Stage B independently for observability.
            market_status = "FAILED"
            market_err: Optional[str] = None
            missing_markets: List[str] = []
            provider_errors: List[str] = []
            probe_snapshot = None
            try:
                probe_snapshot = market_collect_fn()
                market_validate_fn(probe_snapshot)
                market_status = "SUCCESS"
            except Exception as m_exc:
                market_err = _sanitize_stage_text(m_exc, 240)
                missing_markets, provider_errors = _summarize_missing_market_data(probe_snapshot)

            self._write_stage_status({
                "stages": {
                    "account_sync": "FAILED",
                    "market_quotes": market_status,
                    "briefing": "SKIPPED",
                },
                "account_sync_bundle_path": None,
                "postmarket_1550_synced": False,
                "failure_stage": (
                    "ACCOUNT_SYNC_AND_MARKET_QUOTES"
                    if market_status == "FAILED"
                    else "ACCOUNT_SYNC"
                ),
                "error_code": type(exc).__name__,
                "error_detail": _sanitize_stage_text(exc, 240),
                "account_error": _sanitize_stage_text(exc, 240),
                "market_error": market_err,
                "missing_markets": missing_markets,
                "provider_errors": provider_errors,
            })
            raise

        # Stage B: Market quotes collection & validation (isolated from Stage A commit)
        snapshot = None
        try:
            snapshot = market_collect_fn()
            market_validate_fn(snapshot)
        except Exception as exc:
            missing_markets, provider_errors = _summarize_missing_market_data(snapshot)
            safe_exc_msg = _sanitize_stage_text(exc, 240) or ""
            logger.error(
                "[CloudRunner] Stage B market validation failed run_id=%s error=%s missing=%s provider_errors=%s",
                self.run_id,
                safe_exc_msg[:160],
                missing_markets,
                provider_errors,
            )
            self._write_stage_status({
                "stages": {
                    "account_sync": "SUCCESS",
                    "market_quotes": "FAILED",
                    "briefing": "SKIPPED",
                },
                "account_sync_reused": account_sync_reused,
                "account_sync_bundle_path": account_bundle_path,
                "postmarket_1550_synced": postmarket_synced,
                "failure_stage": "MARKET_QUOTES",
                "error_code": safe_exc_msg[:120],
                "error_detail": safe_exc_msg,
                "missing_markets": missing_markets,
                "provider_errors": provider_errors,
            })
            return {
                "status": "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED",
                "run_id": self.run_id,
                "dispatch_id": self.dispatch_id,
                "account_sync_reused": account_sync_reused,
                "account_sync_bundle_path": account_bundle_path,
                "postmarket_1550_synced": postmarket_synced,
                "failure_stage": "MARKET_QUOTES",
                "error_code": safe_exc_msg[:120],
                "missing_markets": missing_markets,
                "provider_errors": provider_errors,
            }

        # Stage C: Briefing build, prepared dispatch, final CAS commit, email & receipt
        try:
            report_payload = briefing_build_fn(positions, snapshot)
            _validate_report_payload(report_payload, self.run_id)

            notifier = report_payload["notifier"]
            subject = report_payload["subject"]
            html_report = report_payload["html_report"]
            attachments = report_payload.get("attachments", [])
            dispatch_tag = report_payload["dispatch_tag"]
            fingerprint_id = report_payload.get("fingerprint_id")
            excel_path = report_payload.get("excel_path")

            self.state_adapter.save_prepared_dispatch(
                run_id=self.run_id,
                subject=subject,
                html_content=html_report,
                report_mode=self.report_mode,
                xlsx_path=excel_path,
                extra_meta={
                    "dispatch_id": self.dispatch_id,
                    "dispatch_tag": dispatch_tag,
                    "held_count": len(positions),
                    "signals_count": 0,
                },
            )
            outcome_maintenance = self._run_postmarket_outcome_maintenance(db)
            self.state_adapter._validate_sqlite_integrity()

            bundle_path, _ = self.state_adapter.create_and_upload_bundle(
                run_id=self.run_id,
                expected_generation=account_gen,
                metadata={
                    "report_mode": self.report_mode,
                    "dispatch_id": self.dispatch_id,
                    "account_sync_status": "SUCCESS",
                    "market_quotes_status": "SUCCESS",
                    "briefing_status": "SUCCESS",
                    "postmarket_1550_synced": postmarket_synced,
                    "held_count": len(positions),
                    "signals_count": 0,
                    "outcome_maintenance_status": (
                        outcome_maintenance.get("status")
                        if outcome_maintenance
                        else "NOT_APPLICABLE"
                    ),
                    "outcomes_evaluated": (
                        outcome_maintenance.get("outcomes_evaluated", 0)
                        if outcome_maintenance
                        else 0
                    ),
                },
            )
            self._dispatch_email(notifier, subject, html_report, attachments, self.run_id)
            receipt_path = self._create_receipt(
                run_id=self.run_id,
                dispatch_id=self.dispatch_id,
                notifier=notifier,
                subject=subject,
                bundle_path=bundle_path,
                held_count=len(positions),
            )
            db.record_dispatch_success(
                self.dispatch_id,
                dispatch_tag,
                getattr(notifier, "recipient_email", "test@test.com"),
                subject,
            )
            if fingerprint_id:
                db.record_dispatch_success(
                    fingerprint_id,
                    dispatch_tag,
                    getattr(notifier, "recipient_email", "test@test.com"),
                    subject,
                )
            self._write_stage_status({
                "stages": {
                    "account_sync": "SUCCESS",
                    "market_quotes": "SUCCESS",
                    "briefing": "SUCCESS",
                },
                "account_sync_bundle_path": account_bundle_path,
                "bundle_path": bundle_path,
                "receipt_path": receipt_path,
                "postmarket_1550_synced": postmarket_synced,
                "failure_stage": None,
                "error_code": None,
                "error_detail": None,
                "missing_markets": [],
                "provider_errors": [],
            })
            return {
                "status": "SUCCESS",
                "run_id": self.run_id,
                "dispatch_id": self.dispatch_id,
                "account_sync_bundle_path": account_bundle_path,
                "bundle_path": bundle_path,
                "receipt_path": receipt_path,
                "held_count": len(positions),
                "signals_count": 0,
            }
        except Exception as exc:
            _, provider_errors = _summarize_missing_market_data(snapshot)
            self._write_stage_status({
                "stages": {
                    "account_sync": "SUCCESS",
                    "market_quotes": "SUCCESS",
                    "briefing": "FAILED",
                },
                "account_sync_bundle_path": account_bundle_path,
                "postmarket_1550_synced": postmarket_synced,
                "failure_stage": "BRIEFING_DISPATCH",
                "error_code": type(exc).__name__,
                "error_detail": _sanitize_stage_text(exc, 240),
                "missing_markets": [],
                "provider_errors": provider_errors,
            })
            raise

    def _run_market_briefing_decoupled(
        self,
        manifest: Optional[Dict[str, Any]],
        current_generation: Optional[int],
        db: DatabaseManager,
    ) -> Dict[str, Any]:
        """Wire live MARKET_BRIEFING execution through decoupled Stage A/B/C isolation."""
        from src.api.kiwoom_api import KiwoomAPIClient
        from src.engine.portfolio_manager import PortfolioManager
        from src.notifications.gmail_notifier import EMAIL_RENDER_VERSION, GmailNotifier
        from src.notifications.market_briefing_data import (
            MarketBriefingCollector,
            SESSIONS,
            account_holdings,
            assert_dispatchable,
            load_morning_snapshot,
            save_morning_snapshot,
        )

        kiwoom = KiwoomAPIClient()

        def account_sync_fn(db_mgr: DatabaseManager) -> List[Dict[str, Any]]:
            return PortfolioManager(db_mgr, kiwoom).sync_portfolio_from_kiwoom()

        def market_collect_fn() -> Dict[str, Any]:
            return MarketBriefingCollector(kiwoom).collect(self.kst_now, self.session_code)

        def briefing_build_fn(
            positions: List[Dict[str, Any]],
            snapshot: Dict[str, Any],
        ) -> Dict[str, Any]:
            summary_holdings = account_holdings(positions)
            disclosures: List[Dict[str, Any]] = []
            try:
                from src.api.dart_api import DartAPIClient

                disclosures = DartAPIClient().get_recent_disclosures_briefing(
                    positions,
                    target_date=self.kst_now.strftime("%Y%m%d"),
                )
            except Exception as exc:
                logger.warning("[CloudRunner MARKET_BRIEFING] DART disclosures skipped: %s", exc)

            prior_morning = load_morning_snapshot(self.state_dir, snapshot["request_date"])
            notifier = GmailNotifier()
            html_report = notifier.generate_html_report(
                date_str=self.kst_now.strftime("%Y-%m-%d %H:%M KST"),
                total_count=len(summary_holdings),
                caught_signals=[],
                all_results=[],
                held_portfolio=positions,
                disclosures=disclosures,
                report_session=self.session_code,
                market_briefing=snapshot,
                market_holdings=summary_holdings,
                morning_briefing=prior_morning,
            )

            render_version = getattr(notifier, "render_version", EMAIL_RENDER_VERSION)
            if render_version != "V2" or getattr(notifier, "fallback_occurred", False):
                raise RuntimeError("EMAIL_RENDER_VERSION=V2 required for MARKET_BRIEFING dispatch")

            required_html = [
                'data-render-version="V2"',
                'data-report-kind="MARKET_BRIEFING"',
                'data-held-stock-codes=',
                '시장 대시보드',
                '시장 해석',
                '보유종목 한눈에 보기',
            ]
            forbidden_html = [
                '5단계 매매 대응전략 매트릭스',
                '일봉/30분봉 수급 원자값 연동 표',
                '내 계좌 보유 종목 정밀 평가',
                '관심 종목 리포트',
                '신규 매수 신호',
                'data-render-version="V1"',
            ]
            missing_req = [s for s in required_html if s not in html_report]
            found_forbid = [s for s in forbidden_html if s in html_report]
            if missing_req or found_forbid:
                raise RuntimeError(
                    f"BRIEFING_HTML_GATE_FAILED: missing={missing_req} forbidden={found_forbid}"
                )

            save_morning_snapshot(self.state_dir, snapshot)
            session_label = SESSIONS[self.session_code][1]
            subject = f"[StockBot] {session_label} ({self.kst_now.strftime('%Y-%m-%d')})"
            return {
                "subject": subject,
                "html_report": html_report,
                "notifier": notifier,
                "dispatch_id": self.dispatch_id,
                "dispatch_tag": f"{self.report_mode}_{self.session_code}",
                "attachments": [],
            }

        return self.run_decoupled_briefing_pipeline(
            db=db,
            current_generation=current_generation,
            account_sync_fn=account_sync_fn,
            market_collect_fn=market_collect_fn,
            market_validate_fn=assert_dispatchable,
            briefing_build_fn=briefing_build_fn,
            current_manifest=manifest,
            require_avg_buy_price=True,
        )

    def _run_fresh(
        self,
        manifest: Dict[str, Any],
        current_generation: Optional[int],
        db: DatabaseManager,
    ) -> Dict[str, Any]:
        """
        Full fresh execution:
        V4 -> validate payload -> save prepared dispatch ->
        CAS commit -> Gmail -> receipt -> SQLite.
        """
        if not self.force and db.is_dispatch_already_sent(self.dispatch_id):
            logger.info(
                f"[ALREADY_COMPLETED] Dispatch ID {self.dispatch_id!r} "
                "was already recorded in SQLite. Skipping."
            )
            return {
                "status": _SM_ALREADY_COMPLETED,
                "run_id": self.run_id,
                "dispatch_id": self.dispatch_id,
                "message": "Duplicate execution skipped via secondary SQLite check.",
            }

        os.environ["STOCKBOT_STATE_DIR"] = str(self.state_dir)
        os.environ["STOCKBOT_CLOUD_MODE"] = "1"

        from src.notifications.market_briefing_data import enabled as briefing_enabled

        if self.report_mode in ("INTRADAY", "POSTMARKET"):
            if briefing_enabled():
                logger.info(
                    "[CloudRunner] MARKET_BRIEFING profile confirmed; "
                    "using Stage A/B/C only (legacy V4 scan disabled)."
                )
                return self._run_market_briefing_decoupled(manifest, current_generation, db)

            legacy_v4_test_only = (
                os.getenv("STOCKBOT_TEST_MODE") == "1"
                and os.getenv("STOCKBOT_ALLOW_LEGACY_V4_TESTS") == "1"
            )
            if not legacy_v4_test_only:
                raise RuntimeError(
                    "MARKET_BRIEFING_PROFILE_REQUIRED: "
                    f"{self.report_mode} is a briefing-only Cloud Run mode. "
                    "Set STOCKBOT_REPORT_PROFILE=MARKET_BRIEFING. "
                    "Legacy V4 intraday/postmarket execution is disabled."
                )
            logger.warning(
                "[CloudRunner TEST ONLY] Explicit legacy V4 regression path enabled; "
                "this path requires both STOCKBOT_TEST_MODE=1 and STOCKBOT_ALLOW_LEGACY_V4_TESTS=1."
            )
        else:
            raise RuntimeError(
                f"UNSUPPORTED_FRESH_REPORT_MODE: {self.report_mode!r}; "
                "SHADOW_SCAN must use its dedicated runner path."
            )

        # This legacy V4 branch is reachable only with the explicit test-only opt-in.
        from main import run_post_market_analysis

        logger.info(f"[CloudRunner FRESH] Executing V4 analysis ({self.report_mode})...")
        res_v4 = run_post_market_analysis(
            force=self.force,
            skip_email=True,
            report_asof=self.kst_now,
            report_session=self.session_code,
            report_run_id=self.run_id,
        )

        if isinstance(res_v4, tuple) and len(res_v4) == 3:
            held_status, caught_signals, report_payload = res_v4
        else:
            held_status = res_v4[0] if res_v4 else []
            caught_signals = res_v4[1] if len(res_v4) > 1 else []
            report_payload = None

        # FIX-2: Fail-Closed - state commit/Gmail/receipt FORBIDDEN if this raises
        _validate_report_payload(report_payload, self.run_id)

        notifier = report_payload["notifier"]
        subject = report_payload["subject"]
        html_report = report_payload["html_report"]
        attachments = report_payload.get("attachments", [])
        dispatch_tag = report_payload["dispatch_tag"]
        fingerprint_id = report_payload.get("fingerprint_id")
        excel_path = report_payload.get("excel_path")

        # Persist prepared dispatch BEFORE CAS commit
        logger.info("[CloudRunner FRESH] Persisting prepared dispatch to state bundle...")
        self.state_adapter.save_prepared_dispatch(
            run_id=self.run_id,
            subject=subject,
            html_content=html_report,
            report_mode=self.report_mode,
            xlsx_path=excel_path,
            extra_meta={
                "dispatch_id": self.dispatch_id,
                "dispatch_tag": dispatch_tag,
                "held_count": len(held_status),
                "signals_count": len(caught_signals),
            },
        )

        outcome_maintenance = self._run_postmarket_outcome_maintenance(db)

        self.state_adapter._validate_sqlite_integrity()

        logger.info("[CloudRunner FRESH] Committing state bundle to GCS (CAS)...")
        bundle_path, _ = self.state_adapter.create_and_upload_bundle(
            run_id=self.run_id,
            expected_generation=current_generation,
            metadata={
                "report_mode": self.report_mode,
                "dispatch_id": self.dispatch_id,
                "held_count": len(held_status),
                "signals_count": len(caught_signals),
                "outcome_maintenance_status": (
                    outcome_maintenance.get("status") if outcome_maintenance else "NOT_APPLICABLE"
                ),
                "outcomes_evaluated": (
                    outcome_maintenance.get("outcomes_evaluated", 0) if outcome_maintenance else 0
                ),
            },
        )

        logger.info(
            f"[CloudRunner FRESH] Dispatching Gmail to {notifier.recipient_email} - "
            "best-effort idempotent, duplicate risk minimized."
        )
        self._dispatch_email(notifier, subject, html_report, attachments, self.run_id)

        receipt_path = self._create_receipt(
            run_id=self.run_id,
            dispatch_id=self.dispatch_id,
            notifier=notifier,
            subject=subject,
            bundle_path=bundle_path,
            held_count=len(held_status),
        )

        db.record_dispatch_success(
            self.dispatch_id,
            dispatch_tag,
            getattr(notifier, "recipient_email", "test@test.com"),
            subject,
        )
        if fingerprint_id:
            db.record_dispatch_success(
                fingerprint_id,
                dispatch_tag,
                getattr(notifier, "recipient_email", "test@test.com"),
                subject,
            )

        logger.info("=" * 60)
        logger.info("[CloudRunner FRESH] Execution Successfully Completed!")
        logger.info(f"  Committed Bundle: {bundle_path}")
        logger.info(f"  Dispatch Receipt: {receipt_path}")
        logger.info(f"  Run ID: {self.run_id}")
        logger.info("=" * 60)

        return {
            "status": "SUCCESS",
            "run_id": self.run_id,
            "dispatch_id": self.dispatch_id,
            "bundle_path": bundle_path,
            "receipt_path": receipt_path,
            "held_count": len(held_status),
            "signals_count": len(caught_signals),
        }

    def run(self) -> Dict[str, Any]:
        """
        Executes Cloud Run Job with 3-state machine.
        SMTP: best-effort idempotent - duplicate risk minimized.
        """
        logger.info("=" * 60)
        logger.info("[CloudRunner] Starting StockBot Cloud Run Job")
        logger.info(f"  Run ID: {self.run_id}")
        logger.info(f"  Dispatch ID: {self.dispatch_id}")
        logger.info(f"  Report Mode: {self.report_mode} (Session: {self.session_code})")
        logger.info(f"  KST Time: {self.kst_now.strftime('%Y-%m-%d %H:%M:%S KST')}")
        logger.info(f"  State Dir: {self.state_dir}")
        logger.info("=" * 60)

        # Non-trading day early guard (Weekends & KRX Holidays)
        if not self.force:
            from src.runtime.krx_calendar import KRXCalendar
            if not KRXCalendar.is_krx_trading_day(self.kst_now):
                logger.info(
                    f"[CloudRunner] Today {self.kst_now.strftime('%Y-%m-%d')} is not a KRX trading day. "
                    "Skipping execution (Gmail=0, Kakao=0, Orders=0, StateBundle=0)."
                )
                return {
                    "status": "SKIPPED_NON_TRADING_DAY",
                    "run_id": self.run_id,
                    "dispatch_id": self.dispatch_id,
                    "message": f"Execution skipped on non-trading day ({self.kst_now.strftime('%Y-%m-%d')}).",
                }

        initial_state = self._detect_state()

        if initial_state == _SM_ALREADY_COMPLETED:
            return self._run_already_completed()

        manifest, current_generation = self.state_adapter.download_current_state()
        bundle_path = manifest.get("bundle_path", "")
        logger.info(
            f"[CloudRunner] Restored state bundle from generation {current_generation}"
        )

        db_path = self.state_dir / "data" / "stock_system.db"
        db = DatabaseManager(db_path=str(db_path))

        if initial_state == "SHADOW_SCAN":
            return self._run_shadow_scan(manifest, current_generation, db)

        # Phase 3: RESUME vs FRESH
        # CRITICAL: If state was committed for this run_id, invalid prepared dispatch
        # MUST fail-closed immediately. Never fall through to FRESH!
        if initial_state == _SM_RESUME:
            pd = self.state_adapter.load_prepared_dispatch()
            if self.state_adapter.validate_prepared_dispatch(pd, self.run_id):
                return self._run_resume(bundle_path, db)
            else:
                err = (
                    f"PREPARED_DISPATCH_INVALID: run_id={self.run_id} - "
                    "State bundle was already committed for this run_id, "
                    "but prepared dispatch is missing, corrupt, or invalid. "
                    "Re-running V4/Policy or falling through to FRESH is strictly forbidden."
                )
                logger.critical(f"[CloudRunner] {err}")
                raise RuntimeError(err)

        return self._run_fresh(manifest, current_generation, db)

    def _run_shadow_scan(
        self,
        manifest: Dict[str, Any],
        current_generation: Optional[int],
        db: DatabaseManager,
    ) -> Dict[str, Any]:
        """
        SHADOW_SCAN: 30m completed bar shadow recording only.
        - Advisory & shadow recording only (ZERO Gmail / ZERO Kakao / ZERO Orders).
        - NO dispatch receipt created or checked.
        - Fail-isolated: failures do not disrupt existing reports.
        - GCS state bundle committed if scan succeeds.
        """
        os.environ["STOCKBOT_STATE_DIR"] = str(self.state_dir)
        os.environ["STOCKBOT_CLOUD_MODE"] = "1"

        logger.info("[CloudRunner SHADOW_SCAN] Executing 30m Intraday Shadow Scan...")
        from src.runtime.runtime_scheduler import RuntimeScheduler
        scheduler = RuntimeScheduler(db_manager=db)

        scan_res = scheduler._execute_intraday_shadow_scan(
            is_manual=self.force,
            skip_reserved_check=True,
            asof_dt=self.kst_now,
        )
        scan_status = scan_res.get("status")
        logger.info(f"[CloudRunner SHADOW_SCAN] Scan status: {scan_status}")

        committed_bundle = None
        if scan_status == "SUCCESS":
            self.state_adapter._validate_sqlite_integrity()
            committed_bundle, _ = self.state_adapter.create_and_upload_bundle(
                run_id=self.run_id,
                expected_generation=current_generation,
                metadata={
                    "report_mode": "SHADOW_SCAN",
                    "stocks_scanned": scan_res.get("stocks_scanned", 0),
                    "journals_created": scan_res.get("journals_created", 0),
                    "last_completed_30m_bar": scan_res.get("last_completed_30m_bar"),
                },
            )
            logger.info(f"[CloudRunner SHADOW_SCAN] State bundle committed: {committed_bundle}")

        logger.info("=" * 60)
        logger.info(f"[CloudRunner SHADOW_SCAN] Finished. Status={scan_status}")
        logger.info(f"  Run ID: {self.run_id}")
        logger.info(f"  Committed Bundle: {committed_bundle}")
        logger.info("=" * 60)

        return {
            "status": scan_status,
            "run_id": self.run_id,
            "scan_result": scan_res,
            "committed_bundle": committed_bundle,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="StockBot Cloud Run Job Entrypoint")
    parser.add_argument(
        "--mode", type=str, required=True,
        choices=["INTRADAY", "POSTMARKET", "SHADOW_SCAN", "intraday", "postmarket", "shadow_scan"],
        help="Report mode",
    )
    parser.add_argument("--force", action="store_true", help="Bypass idempotency check")
    parser.add_argument(
        "--session",
        choices=["0935", "1335", "1550"],
        help="Pinned briefing session for MARKET_BRIEFING profile",
    )
    parser.add_argument("--state-dir", type=str, help="State directory")
    parser.add_argument("--bucket", type=str, help="GCS bucket name")
    parser.add_argument("--prefix", type=str, default="stockbot-state", help="GCS prefix")
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    runner = CloudRunner(
        report_mode=args.mode,
        bucket_name=args.bucket,
        prefix=args.prefix,
        state_dir=Path(args.state_dir) if args.state_dir else None,
        force=args.force,
        report_session=args.session,
    )

    try:
        res = runner.run()
        status = res.get("status")
        print(f"CloudRunner Result: {status}")
        if status in (
            "SUCCESS",
            _SM_ALREADY_COMPLETED,
            _SM_RESUME,
            "SKIPPED_NO_NEW_30M_BAR",
            "SKIPPED_NON_TRADING_DAY",
        ):
            sys.exit(0)
        elif status == "PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED":
            logger.error(
                "[CloudRunner] PARTIAL_ACCOUNT_SYNCED_BRIEFING_FAILED: "
                "account_sync=SUCCESS (bundle=%s, postmarket_1550_synced=%s) | "
                "market_briefing=FAILED (error=%s, missing=%s)",
                res.get("account_sync_bundle_path"),
                res.get("postmarket_1550_synced"),
                res.get("error_code"),
                res.get("missing_markets"),
            )
            sys.exit(1)
        else:
            sys.exit(1)
    except Exception as e:
        logger.critical(f"[CloudRunner] Fatal execution error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
