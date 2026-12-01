"""Shared fail-closed validation for Kiwoom account position payloads."""
from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List


_STOCK_CODE_PATTERN = re.compile(r"(?:\d{6}|Q\d{6})\Z")
_INTEGER_FIELDS = {"quantity", "current_price"}


def _positive_decimal(raw: Any, *, field: str, code: str) -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"INVALID_LIVE_ACCOUNT_POSITIONS: invalid {field} for {code}")
    try:
        value = Decimal(str(raw).strip().replace(",", ""))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(
            f"INVALID_LIVE_ACCOUNT_POSITIONS: non-numeric {field} for {code}"
        ) from exc

    if not value.is_finite() or value <= 0:
        raise ValueError(
            f"INVALID_LIVE_ACCOUNT_POSITIONS: non-positive {field} for {code}"
        )
    try:
        if not math.isfinite(float(value)):
            raise ValueError(
                f"INVALID_LIVE_ACCOUNT_POSITIONS: out-of-range {field} for {code}"
            )
    except (OverflowError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("INVALID_LIVE_ACCOUNT_POSITIONS"):
            raise
        raise ValueError(
            f"INVALID_LIVE_ACCOUNT_POSITIONS: out-of-range {field} for {code}"
        ) from exc

    if field in _INTEGER_FIELDS and value != value.to_integral_value():
        raise ValueError(
            f"INVALID_LIVE_ACCOUNT_POSITIONS: non-integer {field} for {code}"
        )
    return value


def validate_live_account_positions(
    positions: Any,
    *,
    require_avg_buy_price: bool = False,
    require_current_price: bool = True,
) -> List[Dict[str, Any]]:
    """Validate a complete, non-empty account payload before any portfolio writes."""
    if not isinstance(positions, list) or not positions:
        raise ValueError("INVALID_LIVE_ACCOUNT_POSITIONS: empty or non-list positions")

    seen: set[str] = set()
    validated: List[Dict[str, Any]] = []
    for item in positions:
        if not isinstance(item, dict):
            raise ValueError("INVALID_LIVE_ACCOUNT_POSITIONS: position item must be dict")

        code = str(item.get("stock_code") or "").strip().upper()
        if not _STOCK_CODE_PATTERN.fullmatch(code):
            raise ValueError(f"INVALID_LIVE_ACCOUNT_POSITIONS: invalid stock_code {code!r}")
        if code in seen:
            raise ValueError(f"INVALID_LIVE_ACCOUNT_POSITIONS: duplicate stock_code {code!r}")
        seen.add(code)

        fields = ["quantity"]
        if require_current_price or "current_price" in item:
            fields.append("current_price")
        if require_avg_buy_price or "avg_buy_price" in item:
            fields.append("avg_buy_price")

        for field in fields:
            _positive_decimal(item.get(field), field=field, code=code)

        normalized = dict(item)
        normalized["stock_code"] = code
        validated.append(normalized)

    return validated
