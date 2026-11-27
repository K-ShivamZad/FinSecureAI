from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def evaluate_quality(df: pd.DataFrame) -> dict[str, Any]:
    """Compute vectorized Data Trust Score (0-100), diagnostics, and expectation rules."""
    row_count, col_count = df.shape
    total_cells = max(1, row_count * max(1, col_count))

    if row_count == 0 or col_count == 0:
        return {
            "row_count": row_count,
            "col_count": col_count,
            "trust_score": 0.0,
            "grade": "Blocked",
            "missing_cells": 0,
            "missing_pct": 0.0,
            "duplicate_rows": 0,
            "duplicate_pct": 0.0,
            "outlier_cells": 0,
            "outlier_pct": 0.0,
            "warnings": ["Dataset is empty (0 rows or 0 columns)."],
            "expectations": [
                {"rule": "expect_table_row_count_to_be_between(min=1)", "passed": False}
            ],
            "column_profile": [],
        }

    # 1. Missing values
    null_per_col = df.isna().sum()
    missing_cells = int(null_per_col.sum())
    missing_pct = round((missing_cells / total_cells) * 100.0, 2)

    # 2. Exact duplicate rows
    duplicate_rows = int(df.duplicated().sum())
    duplicate_pct = round((duplicate_rows / row_count) * 100.0, 2)

    # 3. Vectorized IQR outliers across numeric columns
    num_df = df.select_dtypes(include=[np.number])
    outlier_cells = 0
    if not num_df.empty:
        q1 = num_df.quantile(0.25)
        q3 = num_df.quantile(0.75)
        iqr = q3 - q1
        valid_spread = iqr > 0
        if valid_spread.any():
            sub = num_df.loc[:, valid_spread]
            lower = q1[valid_spread] - 1.5 * iqr[valid_spread]
            upper = q3[valid_spread] + 1.5 * iqr[valid_spread]
            outlier_mask = (sub < lower) | (sub > upper)
            outlier_cells = int(outlier_mask.sum().sum())

    outlier_pct = round((outlier_cells / total_cells) * 100.0, 2)

    # Weighted Trust Score (0 - 100)
    penalty = (missing_pct * 1.35) + (duplicate_pct * 1.15) + (outlier_pct * 0.85)
    trust_score = round(max(0.0, min(100.0, 100.0 - penalty)), 1)

    if trust_score >= 90:
        grade = "Verified (A)"
    elif trust_score >= 75:
        grade = "Acceptable (B)"
    elif trust_score >= 55:
        grade = "Needs Cleaning (C)"
    else:
        grade = "High Risk (D)"

    warnings: list[str] = []
    if missing_cells > 0:
        worst_col = str(null_per_col.idxmax())
        warnings.append(
            f"{missing_cells} missing cells ({missing_pct}%), highest in '{worst_col}' ({int(null_per_col.max())} nulls)."
        )
    if duplicate_rows > 0:
        warnings.append(f"{duplicate_rows} exact duplicate rows detected ({duplicate_pct}%).")
    if outlier_cells > 0:
        warnings.append(f"{outlier_cells} numeric values fall outside 1.5x IQR bounds ({outlier_pct}%).")

    full_null_cols = [str(c) for c in null_per_col[null_per_col == row_count].index]
    expectations = [
        {
            "rule": "expect_table_row_count_to_be_between(min=1)",
            "passed": row_count >= 1,
        },
        {
            "rule": "expect_no_100pct_null_columns",
            "passed": len(full_null_cols) == 0,
        },
        {
            "rule": "expect_duplicate_row_rate_below(5%)",
            "passed": duplicate_pct < 5.0,
        },
        {
            "rule": "expect_trust_score_at_least(75.0)",
            "passed": trust_score >= 75.0,
        },
    ]

    column_profile = [
        {
            "column": str(col),
            "dtype": str(df[col].dtype),
            "nulls": int(null_per_col[col]),
            "null_pct": round(float(null_per_col[col] / row_count * 100.0), 1),
            "unique": int(df[col].nunique(dropna=True)),
        }
        for col in df.columns
    ]

    return {
        "row_count": row_count,
        "col_count": col_count,
        "trust_score": trust_score,
        "grade": grade,
        "missing_cells": missing_cells,
        "missing_pct": missing_pct,
        "duplicate_rows": duplicate_rows,
        "duplicate_pct": duplicate_pct,
        "outlier_cells": outlier_cells,
        "outlier_pct": outlier_pct,
        "warnings": warnings,
        "expectations": expectations,
        "column_profile": column_profile,
    }