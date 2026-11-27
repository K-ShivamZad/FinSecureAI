from __future__ import annotations

import re
from typing import Any

import numpy as np
import pandas as pd


def _match_column(prompt_lower: str, columns: list[str]) -> str | None:
    scored: list[tuple[int, str]] = []
    for col in columns:
        col_str = str(col)
        col_lower = col_str.lower()
        normalized = re.sub(r"[_\-]+", " ", col_lower)
        tokens = [t for t in normalized.split() if len(t) > 1]

        score = 0
        if col_lower in prompt_lower or normalized in prompt_lower:
            score += 10
        for tok in tokens:
            if re.search(rf"\b{re.escape(tok)}s?\b", prompt_lower):
                score += 3
        if score > 0:
            scored.append((score, col_str))

    if not scored:
        return None
    scored.sort(key=lambda x: (-x[0], len(x[1])))
    return scored[0][1]


def _detect_agg_op(prompt_lower: str) -> str:
    if any(k in prompt_lower for k in ("average", "avg", "mean")):
        return "mean"
    if "median" in prompt_lower:
        return "median"
    if any(k in prompt_lower for k in ("std", "deviation", "variance")):
        return "std"
    if any(k in prompt_lower for k in ("max", "highest", "maximum", "largest")):
        return "max"
    if any(k in prompt_lower for k in ("min", "lowest", "minimum", "smallest")):
        return "min"
    if any(k in prompt_lower for k in ("count", "how many", "number of", "rows")):
        return "count"
    return "sum"


def _detect_limit(prompt_lower: str) -> tuple[int | None, bool]:
    """Return (limit_n, ascending_sort)."""
    bottom_match = re.search(r"\b(?:bottom|lowest|smallest)\s+(\d+)\b", prompt_lower)
    if bottom_match:
        return max(1, min(50, int(bottom_match.group(1)))), True

    top_match = re.search(r"\b(?:top|first|highest)\s+(\d+)\b", prompt_lower)
    if top_match:
        return max(1, min(50, int(top_match.group(1)))), False

    if any(k in prompt_lower for k in ("bottom", "lowest", "smallest")):
        return 5, True
    if any(k in prompt_lower for k in ("top", "highest", "best", "leading")):
        return 5, False
    return None, False


def run_planned_query(df: pd.DataFrame, prompt: str) -> dict[str, Any]:
    cleaned_prompt = prompt.strip()
    prompt_lower = cleaned_prompt.lower()

    if df.empty:
        return {
            "status": "error",
            "prompt": cleaned_prompt,
            "answer": "Active snapshot has 0 rows.",
            "plan": {"mode": "none"},
            "executed_code": "# Empty DataFrame",
            "caveats": ["Active snapshot is empty."],
            "result_df": pd.DataFrame(),
            "group_col": None,
            "metric_col": None,
        }

    cols = [str(c) for c in df.columns]
    numeric_cols = [str(c) for c in df.select_dtypes(include=[np.number]).columns]
    cat_cols = [c for c in cols if c not in numeric_cols]

    agg_op = _detect_agg_op(prompt_lower)
    limit_n, ascending = _detect_limit(prompt_lower)

    group_col: str | None = None
    by_match = re.search(r"\b(?:by|per|each|across)\s+([a-z0-9_\s]+)", prompt_lower)
    if by_match:
        phrase = by_match.group(1)
        group_col = _match_column(phrase, cat_cols) or _match_column(phrase, cols)

    if group_col is None:
        for c in cat_cols:
            if _match_column(prompt_lower, [c]):
                group_col = c
                break

    metric_col = _match_column(prompt_lower, numeric_cols)
    if metric_col is None and agg_op != "count" and numeric_cols:
        for hint in ("amount", "total", "price", "revenue", "sales", "value", "score", "cost"):
            for nc in numeric_cols:
                if hint in nc.lower():
                    metric_col = nc
                    break
            if metric_col:
                break
        if metric_col is None:
            metric_col = numeric_cols[0]

    caveats: list[str] = []
    if metric_col and metric_col in df.columns:
        null_rate = float(df[metric_col].isna().mean() * 100.0)
        if null_rate > 0:
            caveats.append(f"'{metric_col}' has {null_rate:.1f}% missing values (excluded from aggregation).")
    if group_col and group_col in df.columns:
        g_null_rate = float(df[group_col].isna().mean() * 100.0)
        if g_null_rate > 0:
            caveats.append(f"'{group_col}' has {g_null_rate:.1f}% missing values (dropped before grouping).")

    # Grouped Query
    if group_col and group_col in df.columns:
        work = df.dropna(subset=[group_col]).copy()
        if agg_op == "count" or metric_col is None:
            grouped = (
                work.groupby(group_col, observed=False)
                .size()
                .reset_index(name="row_count")
                .sort_values("row_count", ascending=ascending)
            )
            if limit_n:
                grouped = grouped.head(limit_n)

            executed_code = (
                f"df.dropna(subset=['{group_col}'])"
                f".groupby('{group_col}', observed=False).size().reset_index(name='row_count')"
                f".sort_values('row_count', ascending={ascending})"
                + (f".head({limit_n})" if limit_n else "")
            )
            lead = grouped.iloc[0] if not grouped.empty else None
            answer = (
                f"Leading '{group_col}' by count is '{lead[group_col]}' ({int(lead['row_count'])} rows)."
                if lead is not None
                else "No grouped rows matched."
            )
            return {
                "status": "ok",
                "prompt": cleaned_prompt,
                "answer": answer,
                "plan": {"mode": "grouped_count", "group_by": group_col, "limit": limit_n},
                "executed_code": executed_code,
                "caveats": caveats,
                "result_df": grouped,
                "group_col": group_col,
                "metric_col": "row_count",
            }

        work[metric_col] = pd.to_numeric(work[metric_col], errors="coerce")
        grouped = (
            work.dropna(subset=[metric_col])
            .groupby(group_col, observed=False)[metric_col]
            .agg(agg_op)
            .reset_index()
            .sort_values(metric_col, ascending=ascending)
        )
        if limit_n:
            grouped = grouped.head(limit_n)

        executed_code = (
            f"df.dropna(subset=['{group_col}', '{metric_col}'])"
            f".groupby('{group_col}', observed=False)['{metric_col}'].agg('{agg_op}').reset_index()"
            f".sort_values('{metric_col}', ascending={ascending})"
            + (f".head({limit_n})" if limit_n else "")
        )
        if not grouped.empty:
            lead = grouped.iloc[0]
            answer = (
                f"{'Lowest' if ascending else 'Highest'} '{agg_op}' of '{metric_col}' "
                f"by '{group_col}' is '{lead[group_col]}' ({round(float(lead[metric_col]), 2)})."
            )
        else:
            answer = "No valid numeric rows found."

        return {
            "status": "ok",
            "prompt": cleaned_prompt,
            "answer": answer,
            "plan": {
                "mode": "grouped_aggregation",
                "group_by": group_col,
                "metric": metric_col,
                "agg": agg_op,
                "limit": limit_n,
            },
            "executed_code": executed_code,
            "caveats": caveats,
            "result_df": grouped,
            "group_col": group_col,
            "metric_col": metric_col,
        }

    # Scalar Query
    if agg_op == "count" or metric_col is None:
        val = int(len(df))
        return {
            "status": "ok",
            "prompt": cleaned_prompt,
            "answer": f"Total rows in active snapshot: {val}.",
            "plan": {"mode": "scalar_count"},
            "executed_code": "len(df)",
            "caveats": caveats,
            "result_df": pd.DataFrame([{"metric": "row_count", "value": val}]),
            "group_col": None,
            "metric_col": "value",
        }

    series = pd.to_numeric(df[metric_col], errors="coerce").dropna()
    if series.empty:
        return {
            "status": "error",
            "prompt": cleaned_prompt,
            "answer": f"Column '{metric_col}' has no valid numeric values.",
            "plan": {"mode": "scalar_aggregation", "metric": metric_col, "agg": agg_op},
            "executed_code": f"pd.to_numeric(df['{metric_col}'], errors='coerce').dropna().agg('{agg_op}')",
            "caveats": caveats,
            "result_df": pd.DataFrame(),
            "group_col": None,
            "metric_col": None,
        }

    scalar_val = round(float(getattr(series, agg_op)()), 2)
    return {
        "status": "ok",
        "prompt": cleaned_prompt,
        "answer": f"{agg_op.upper()} of '{metric_col}': {scalar_val}.",
        "plan": {"mode": "scalar_aggregation", "metric": metric_col, "agg": agg_op},
        "executed_code": f"pd.to_numeric(df['{metric_col}'], errors='coerce').dropna().agg('{agg_op}')",
        "caveats": caveats,
        "result_df": pd.DataFrame([{"metric": f"{agg_op}_{metric_col}", "value": scalar_val}]),
        "group_col": None,
        "metric_col": "value",
    }