"""Shared fail-closed validation for Kiwoom account position payloads."""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List


def validate_live_account_positions(
    positions: Any,
    *,
    require_avg_buy_price: bool = False,
) -> List[Dict[str, Any]]:
    """Validate a non-empty account payload before DB, Sheets, file, or GCS writes."""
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
