from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


RISK_LEVELS = {
    "high": "high", "高": "high", "高危": "high", "高风险": "high",
    "medium": "medium", "mid": "medium", "中": "medium", "中危": "medium", "中风险": "medium",
    "low": "low", "低": "low", "低危": "low", "低风险": "low",
}


def summarize_audit_results(results: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Return the compact risk state used by workspace history lists."""
    total = 0
    risk_count = 0
    review_count = 0

    levels = {"high_count": 0, "medium_count": 0, "low_count": 0}
    for result in results:
        level = RISK_LEVELS.get(str(result.get("risk_level") or "").strip().lower())
        if level:
            levels[level + "_count"] += 1
        total += 1
        decision = str(result.get("decision") or "").strip().lower()
        if decision == "reject":
            risk_count += 1

        completion = str(result.get("audit_completion_status") or "").strip().lower()
        needs_review = (
            decision == "review"
            or decision not in {"pass", "reject"}
            or result.get("manual_review_required") is True
            or bool(completion and completion != "completed")
        )
        if needs_review:
            review_count += 1

    if risk_count:
        status = "risk"
    elif review_count:
        status = "review"
    elif total:
        status = "safe"
    else:
        status = "empty"
    return {
        **levels,
        "status": status,
        "risk_count": risk_count,
        "review_count": review_count,
    }


def effective_result_value_sql(field: str, *, payload: str = "payload") -> str:
    """A present JSON null/empty value wins, just like _row_to_item.setdefault."""
    if field not in {"risk_level", "decision"}:
        raise ValueError("Unsupported result field")
    return (
        f"CASE WHEN json_type({payload}, '$.{field}') IS NOT NULL "
        f"THEN json_extract({payload}, '$.{field}') ELSE {field} END"
    )


def result_category_sql() -> str:
    """Exclusive UI buckets, matching result JSON precedence in _row_to_item."""
    payload = "(CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END)"
    level = f"LOWER(TRIM(COALESCE({effective_result_value_sql('risk_level', payload=payload)}, '')))"
    decision = f"LOWER(TRIM(COALESCE({effective_result_value_sql('decision', payload=payload)}, '')))"
    completion = f"LOWER(TRIM(COALESCE(json_extract({payload}, '$.audit_completion_status'), '')))"
    manual = f"json_extract({payload}, '$.manual_review_required')"
    gaps = f"COALESCE(json_array_length({payload}, '$.audit_gaps'), 0)"
    high = ", ".join(f"'{key}'" for key, value in RISK_LEVELS.items() if value == "high")
    medium = ", ".join(f"'{key}'" for key, value in RISK_LEVELS.items() if value == "medium")
    return (
        f"CASE WHEN {level} IN ({high}) THEN 'high' "
        f"WHEN {level} IN ({medium}) THEN 'medium' "
        f"WHEN {decision} = 'pass' AND {completion} IN ('', 'completed') "
        f"AND ({manual} IS NULL OR {manual} IN (0, '')) AND {gaps} = 0 THEN 'safe' "
        "ELSE 'review' END"
    )
