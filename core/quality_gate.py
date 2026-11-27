from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def evaluate_quality(df: pd.DataFrame) -> dict[str, Any]:
    """Compute a 0-100 Data Trust Score and detailed quality diagnostics."""
    row_count = int(len(df))
    col_count = int(len(df.columns))

    if row_count == 0 or col_count == 0:
        return {
            "trust_score": 0.0,
            "grade": "Critical",
            "row_count": row_count,
            "col_count": col_count,
            "total_cells": 0,
            "missing_cells": 0,
            "missing_pct": 0.0,
            "duplicate_rows": 0,
            "duplicate_pct": 0.0,
            "outlier_cells": 0,
            "outlier_pct": 0.0,
            "column_profiles": [],
            "warnings": ["Dataset is empty or has no columns."],
        }

    total_cells = row_count * col_count
    missing_cells = int(df.isna().sum().sum())
    missing_pct = round((missing_cells / total_cells) * 100.0, 2)

    duplicate_rows = int(df.duplicated().sum())
    duplicate_pct = round((duplicate_rows / row_count) * 100.0, 2)

    numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
    outlier_cells = 0
    col_outlier_counts: dict[str, int] = {}

    for col in numeric_cols:
        series = df[col].dropna()
        if len(series) < 4:
            col_outlier_counts[col] = 0
            continue
        q1 = float(series.quantile(0.25))
        q3 = float(series.quantile(0.75))
        iqr = q3 - q1
        if iqr == 0.0:
            col_outlier_counts[col] = 0
            continue
        lower = q1 - 1.5 * iqr
        upper = q3 + 1.5 * iqr
        count = int(((series < lower) | (series > upper)).sum())
        col_outlier_counts[col] = count
        outlier_cells += count

    outlier_pct = round((outlier_cells / total_cells) * 100.0, 2)

    # Weighted penalties (capped so score stays bounded in [0, 100])
    missing_penalty = min(40.0, missing_pct * 1.2)
    duplicate_penalty = min(30.0, duplicate_pct * 1.5)
    outlier_penalty = min(20.0, outlier_pct * 1.0)

    column_profiles: list[dict[str, Any]] = []
    warnings: list[str] = []
    constant_cols: list[str] = []

    for col in df.columns:
        s = df[col]
        c_missing = int(s.isna().sum())
        c_missing_pct = round((c_missing / row_count) * 100.0, 2)
        non_null_unique = int(s.nunique(dropna=True))

        if non_null_unique <= 1 and row_count > 1:
            constant_cols.append(str(col))

        profile: dict[str, Any] = {
            "column": str(col),
            "dtype": str(s.dtype),
            "missing_count": c_missing,
            "missing_pct": c_missing_pct,
            "unique_count": non_null_unique,
            "outlier_count": col_outlier_counts.get(col, 0),
        }

        if str(col) in numeric_cols:
            clean_num = pd.to_numeric(s, errors="coerce").dropna()
            if not clean_num.empty:
                profile["min"] = round(float(clean_num.min()), 4)
                profile["median"] = round(float(clean_num.median()), 4)
                profile["max"] = round(float(clean_num.max()), 4)

        column_profiles.append(profile)

        if c_missing_pct >= 25.0:
            warnings.append(f"Column '{col}' has {c_missing_pct}% missing values.")

    if duplicate_rows > 0:
        warnings.append(f"Found {duplicate_rows} exact duplicate rows ({duplicate_pct}%).")
    if outlier_cells > 0:
        warnings.append(f"Detected {outlier_cells} IQR outlier values across numeric columns.")
    if constant_cols:
        warnings.append(f"Constant / single-value columns detected: {', '.join(constant_cols)}.")

    trust_score = round(
        max(0.0, min(100.0, 100.0 - (missing_penalty + duplicate_penalty + outlier_penalty))),
        1,
    )

    if trust_score >= 85.0:
        grade = "High Trust"
    elif trust_score >= 65.0:
        grade = "Moderate Trust"
    else:
        grade = "Low Trust — Needs Cleaning"

    return {
        "trust_score": trust_score,
        "grade": grade,
        "row_count": row_count,
        "col_count": col_count,
        "total_cells": total_cells,
        "missing_cells": missing_cells,
        "missing_pct": missing_pct,
        "duplicate_rows": duplicate_rows,
        "duplicate_pct": duplicate_pct,
        "outlier_cells": outlier_cells,
        "outlier_pct": outlier_pct,
        "column_profiles": column_profiles,
        "warnings": warnings,
    }