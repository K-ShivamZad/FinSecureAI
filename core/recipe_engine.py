from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def apply_recipe_steps(
    df: pd.DataFrame, steps: list[dict[str, Any]]
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Execute deterministic transformation steps and return (cleaned_df, audit_log)."""
    work = df.copy()
    applied_log: list[dict[str, Any]] = []

    for step in steps:
        op = step.get("op", "").strip()

        if op == "drop_duplicates":
            before = len(work)
            work = work.drop_duplicates().reset_index(drop=True)
            removed = before - len(work)
            applied_log.append(
                {
                    "op": op,
                    "params": {},
                    "summary": f"Removed {removed} duplicate rows ({before} -> {len(work)} rows).",
                }
            )

        elif op == "impute_numeric":
            strategy = step.get("strategy", "median")
            num_cols = list(work.select_dtypes(include=[np.number]).columns)
            filled_total = 0
            for col in num_cols:
                nulls = int(work[col].isna().sum())
                if nulls > 0:
                    fill_val = (
                        float(work[col].mean())
                        if strategy == "mean"
                        else float(work[col].median())
                    )
                    if not np.isnan(fill_val):
                        work[col] = work[col].fillna(round(fill_val, 4))
                        filled_total += nulls
            applied_log.append(
                {
                    "op": op,
                    "params": {"strategy": strategy},
                    "summary": f"Imputed {filled_total} numeric nulls across {len(num_cols)} columns using {strategy}.",
                }
            )

        elif op == "impute_categorical":
            fill_value = str(step.get("fill_value", "Unknown"))
            cat_cols = [
                c for c in work.columns if c not in work.select_dtypes(include=[np.number]).columns
            ]
            filled_total = 0
            for col in cat_cols:
                nulls = int(work[col].isna().sum())
                if nulls > 0:
                    work[col] = work[col].fillna(fill_value)
                    filled_total += nulls
            applied_log.append(
                {
                    "op": op,
                    "params": {"fill_value": fill_value},
                    "summary": f"Filled {filled_total} categorical nulls with '{fill_value}'.",
                }
            )

        elif op == "clip_iqr_outliers":
            mult = float(step.get("multiplier", 1.5))
            num_cols = list(work.select_dtypes(include=[np.number]).columns)
            clipped_total = 0
            for col in num_cols:
                s = work[col].dropna()
                if s.empty:
                    continue
                q1, q3 = float(s.quantile(0.25)), float(s.quantile(0.75))
                iqr = q3 - q1
                if iqr <= 0:
                    continue
                low, high = q1 - mult * iqr, q3 + mult * iqr
                outside = int(((work[col] < low) | (work[col] > high)).sum())
                if outside > 0:
                    work[col] = work[col].clip(lower=round(low, 4), upper=round(high, 4))
                    clipped_total += outside
            applied_log.append(
                {
                    "op": op,
                    "params": {"multiplier": mult},
                    "summary": f"Winsorized {clipped_total} extreme values to [{mult}x IQR] bounds.",
                }
            )

        elif op == "trim_strings":
            str_cols = list(work.select_dtypes(include=["object", "string"]).columns)
            for col in str_cols:
                mask = work[col].notna()
                work.loc[mask, col] = work.loc[mask, col].astype(str).str.strip()
            applied_log.append(
                {
                    "op": op,
                    "params": {},
                    "summary": f"Trimmed leading/trailing whitespace across {len(str_cols)} text columns.",
                }
            )

        else:
            raise ValueError(f"Unsupported recipe operation: '{op}'")

    return work, applied_log