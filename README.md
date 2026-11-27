# AuditFlow

**Versioned Data Cleaning & Auditable Analytics**

A local-first, modular data quality, non-destructive ETL, and reproducible analytics prototype built with **Python**, **NiceGUI**, **Pandas**, **Plotly**, and **SQLite (WAL mode)**.

> **Project Stage:** Phase 1 (End-Semester Minor Project Prototype). Architected modularly for Phase 2 expansion in the final-semester Capstone project.

---

## Problem Statement

Raw tabular CSV datasets routinely contain missing values, duplicate records, whitespace inconsistencies, and extreme outliers. Ad-hoc cleaning scripts often overwrite original files without version history, and analytical outputs rarely preserve the exact execution logic or audit trail. **AuditFlow** resolves this by combining automated quality checks, versioned cleaning snapshots, plain-English analytics, and a persistent SQLite audit log in one lightweight local workspace.

---

## Core 4-Step Workflow (Phase 1 — Implemented)

1. **Upload & Check Data (Quality Gate)**
   - Load the built-in sample dataset (`246 rows`) or upload any `.csv` file.
   - Computes a **Quality Score (0–100)** along with missing cells, duplicate rows, IQR outliers, and plain-English pass/fail quality checks.
   - Supports switching across any saved dataset versions.

2. **Clean Data (Versioned ETL)**
   - Run **1-Click Auto-Clean** or select specific steps: remove duplicates, trim extra spaces, fill missing numeric values (median), fill blank text (`Unknown`), and clip extreme outliers (`1.5x IQR`).
   - Saves every cleaning run as a **new immutable version** (`v0_raw` → `v1_clean`) without overwriting raw data, keeping complete cleaning lineage.

3. **Ask Questions (Auditable NL Analytics)**
   - Run plain-English queries (e.g., *"Top 5 amount_inr by category"*, *"Average risk_score by region"*, *"Count rows by status"*).
   - Displays the computed answer, data caveats, interactive Plotly chart, and a collapsible **Executed Pandas Code** panel for verification.

4. **History & Report (SQLite WAL Audit Trail)**
   - Automatically logs every upload, version switch, cleaning commit, query, and report export with execution duration (`ms`) in SQLite WAL mode.
   - Generates and downloads a structured **Markdown (`.md`) Summary Report** in one click.

---

## Tech Stack

| Layer | Technology |
| :--- | :--- |
| Frontend UI | NiceGUI (Quasar + Tailwind CSS) |
| Data & Visualization | Pandas, NumPy, Plotly Express |
| Storage & Audit Log | SQLite 3 (Write-Ahead Logging / WAL mode) |
| Runtime | Python 3.10+ |

---

## Project Structure

```text
├── app.py                  # Main NiceGUI web interface & workflow orchestration
├── clean_db.py             # Utility to reset SQLite DB between demo runs
├── core/
│   ├── quality_gate.py     # Quality score, null/duplicate/outlier checks & rules
│   ├── recipe_engine.py    # Deterministic transformation pipeline
│   └── query_planner.py    # Plain-English to Pandas query execution engine
├── storage/
│   └── db_handler.py       # SQLite WAL snapshot store & audit event ledger
├── requirements.txt
└── README.md