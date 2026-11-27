from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def apply_recipe_steps(
    df: pd.DataFrame, steps: list[dict[str, Any]]
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Apply a sequence of deterministic cleaning/transformation steps to a DataFrame.

    Supported step types:
    - {"op": "drop_duplicates"}
    - {"op": "drop_missing_rows", "columns": [...] | None}
    - {"op": "impute_numeric", "strategy": "median" | "mean" | "zero", "columns": [...] | None}
    - {"op": "impute_categorical", "fill_value": "Unknown", "columns": [...] | None}
    - {"op": "clip_iqr_outliers", "multiplier": 1.5, "columns": [...] | None}
    - {"op": "drop_columns", "columns": [...]}
    """
    working = df.copy()
    applied_log: list[dict[str, Any]] = []

    for step in steps:
        op = step.get("op")
        rows_before = int(len(working))
        cols_before = int(len(working.columns))
        missing_before = int(working.isna().sum().sum())

        if op == "drop_duplicates":
            working = working.drop_duplicates().reset_index(drop=True)
            summary = f"Removed {rows_before - len(working)} duplicate rows."

        elif op == "drop_missing_rows":
            target_cols = step.get("columns")
            working = working.dropna(subset=target_cols).reset_index(drop=True)
            summary = f"Dropped {rows_before - len(working)} rows with missing values."

        elif op == "impute_numeric":
            strategy = step.get("strategy", "median")
            num_cols = step.get("columns") or working.select_dtypes(include=[np.number]).columns.tolist()
            imputed_cols: list[str] = []
            for col in num_cols:
                if col not in working.columns:
                    continue
                s = pd.to_numeric(working[col], errors="coerce")
                if s.isna().sum() == 0:
                    continue
                if strategy == "mean":
                    fill_val = float(s.mean())
                elif strategy == "zero":
                    fill_val = 0.0
                else:
                    fill_val = float(s.median())
                working[col] = s.fillna(fill_val)
                imputed_cols.append(str(col))
            summary = f"Imputed ({strategy}) numeric nulls in: {', '.join(imputed_cols) or 'none'}."

        elif op == "impute_categorical":
            fill_val = str(step.get("fill_value", "Unknown"))
            cat_cols = (
                step.get("columns")
                or working.select_dtypes(include=["object", "string", "category"]).columns.tolist()
            )
            imputed_cols = []
            for col in cat_cols:
                if col not in working.columns:
                    continue
                if working[col].isna().sum() == 0:
                    continue
                working[col] = working[col].fillna(fill_val)
                imputed_cols.append(str(col))
            summary = f"Filled categorical nulls with '{fill_val}' in: {', '.join(imputed_cols) or 'none'}."

        elif op == "clip_iqr_outliers":
            multiplier = float(step.get("multiplier", 1.5))
            num_cols = step.get("columns") or working.select_dtypes(include=[np.number]).columns.tolist()
            clipped_total = 0
            for col in num_cols:
                if col not in working.columns:
                    continue
                s = pd.to_numeric(working[col], errors="coerce")
                non_null = s.dropna()
                if len(non_null) < 4:
                    continue
                q1 = float(non_null.quantile(0.25))
                q3 = float(non_null.quantile(0.75))
                iqr = q3 - q1
                if iqr == 0.0:
                    continue
                lower = q1 - multiplier * iqr
                upper = q3 + multiplier * iqr
                clipped_total += int(((s < lower) | (s > upper)).sum())
                working[col] = s.clip(lower=lower, upper=upper)
            summary = f"Clipped {clipped_total} outlier cells using {multiplier}x IQR."

        elif op == "drop_columns":
            drop_cols = [c for c in (step.get("columns") or []) if c in working.columns]
            working = working.drop(columns=drop_cols)
            summary = f"Dropped columns: {', '.join(drop_cols) or 'none'}."

        else:
            raise ValueError(f"Unsupported recipe operation: {op}")

        applied_log.append(
            {
                "op": op,
                "params": {k: v for k, v in step.items() if k != "op"},
                "rows_before": rows_before,
                "rows_after": int(len(working)),
                "cols_before": cols_before,
                "cols_after": int(len(working.columns)),
                "missing_before": missing_before,
                "missing_after": int(working.isna().sum().sum()),
                "summary": summary,
            }
        )

    return working, applied_log