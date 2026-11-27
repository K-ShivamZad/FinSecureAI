from __future__ import annotations

import json
import os
import socket
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import plotly.express as px
from nicegui import events, ui

from core.quality_gate import evaluate_quality
from core.query_planner import run_planned_query
from core.recipe_engine import apply_recipe_steps
from storage.db_handler import VeriLedgerDB

APP_TITLE = "AuditFlow • Data Quality & Analytics"
DB_PATH = os.getenv("VERILEDGER_DB", "storage/veriledger.db")
db = VeriLedgerDB(DB_PATH)

CLEAN_CSS = """
<style>
  body {
    background-color: #f8fafc !important;
    color: #0f172a !important;
    font-family: Inter, system-ui, -apple-system, sans-serif;
  }
  .soft-card {
    background: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 14px !important;
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04) !important;
  }
  .kpi-box {
    background: #ffffff !important;
    border: 1px solid #e2e8f0 !important;
    border-radius: 12px !important;
  }
  .answer-box {
    background: #f0fdf4 !important;
    border: 1px solid #bbf7d0 !important;
    border-left: 5px solid #16a34a !important;
    border-radius: 14px !important;
  }
</style>
"""

FRIENDLY_RULES = {
    "expect_table_row_count_to_be_between(min=1)": "Dataset is not empty",
    "expect_no_100pct_null_columns": "No completely blank columns",
    "expect_duplicate_row_rate_below(5%)": "Duplicate rows under 5%",
    "expect_trust_score_at_least(75.0)": "Overall quality score is 75+",
}

FRIENDLY_OPS = {
    "drop_duplicates": "Remove Duplicate Rows",
    "trim_strings": "Clean Extra Spaces",
    "impute_numeric": "Fill Missing Numbers (Median)",
    "impute_categorical": "Fill Blank Text ('Unknown')",
    "clip_iqr_outliers": "Fix Extreme Outlier Values",
}


def _find_available_port(start_port: int = 8090, max_tries: int = 20) -> int:
    for port in range(start_port, start_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return start_port + max_tries


def generate_sample_ledger_df(rows: int = 240, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    categories = ["Cloud Infra", "Payroll", "Logistics", "Software", "Marketing"]
    regions = ["North", "West", "South", "East"]
    statuses = ["Settled", "Pending", "Audit Hold"]

    df = pd.DataFrame(
        {
            "tx_id": [f"TX-{1000 + i}" for i in range(rows)],
            "category": rng.choice(categories, size=rows, p=[0.25, 0.25, 0.2, 0.15, 0.15]),
            "region": rng.choice(regions, size=rows),
            "status": rng.choice(statuses, size=rows, p=[0.75, 0.15, 0.10]),
            "amount_inr": np.round(rng.lognormal(mean=10.2, sigma=0.55, size=rows), 2),
            "risk_score": np.round(rng.uniform(5.0, 92.0, size=rows), 1),
        }
    )

    null_idx = rng.choice(rows, size=max(5, rows // 20), replace=False)
    df.loc[null_idx[: len(null_idx) // 2], "amount_inr"] = np.nan
    df.loc[null_idx[len(null_idx) // 2 :], "category"] = np.nan

    outlier_idx = rng.choice(rows, size=4, replace=False)
    df.loc[outlier_idx, "amount_inr"] = df["amount_inr"].max() * 6.5

    return pd.concat([df, df.iloc[:6].copy()], ignore_index=True)


class StudioState:
    def __init__(self) -> None:
        self.active_snapshot_id: str | None = None
        self.active_df: pd.DataFrame = pd.DataFrame()
        self.active_meta: dict[str, Any] = {}
        self.quality: dict[str, Any] = {}
        self.pending_steps: list[dict[str, Any]] = []
        self.last_evidence: dict[str, Any] | None = None
        self.last_report_md: str = ""
        snaps = db.list_snapshots(limit=1)
        if snaps:
            try:
                self.select_snapshot(snaps[0]["snapshot_id"], log_view=False)
            except Exception:
                self.active_snapshot_id = None
                self.active_df = pd.DataFrame()

    def select_snapshot(self, snapshot_id: str, log_view: bool = True) -> None:
        t0 = time.perf_counter()
        df = db.load_snapshot_df(snapshot_id)
        meta = db.get_snapshot_meta(snapshot_id)
        q = evaluate_quality(df)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.active_snapshot_id = snapshot_id
        self.active_df = df
        self.active_meta = meta
        self.quality = q
        self.pending_steps = []
        self.last_evidence = None

        if log_view:
            db.log_event(
                "SNAPSHOT_SELECTED",
                snapshot_id=snapshot_id,
                details={"version": meta.get("version_label"), "rows": len(df)},
                duration_ms=elapsed_ms,
            )

    def ingest_dataframe(
        self, df: pd.DataFrame, source_filename: str, dataset_group: str | None = None
    ) -> str:
        t0 = time.perf_counter()
        stem = Path(source_filename).stem.lower().replace(" ", "_") or "dataset"
        group = (dataset_group or stem).strip()
        q = evaluate_quality(df)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        snap_id = db.create_snapshot(
            df=df,
            dataset_group=group,
            version_label="v0_raw",
            source_filename=source_filename,
            parent_snapshot_id=None,
            trust_score=q["trust_score"],
            recipe_steps=[],
        )
        db.log_event(
            "INGEST_COMPLETED",
            snapshot_id=snap_id,
            details={"filename": source_filename, "trust_score": q["trust_score"]},
            duration_ms=elapsed_ms,
        )
        self.select_snapshot(snap_id, log_view=False)
        return snap_id

    def commit_recipe(self, version_suffix: str = "v1_clean") -> str:
        if self.active_snapshot_id is None or self.active_df.empty:
            raise RuntimeError("Please load a dataset first.")
        if not self.pending_steps:
            raise RuntimeError("Please select at least one cleaning step.")

        t0 = time.perf_counter()
        clean_df, applied_log = apply_recipe_steps(self.active_df, self.pending_steps)
        new_q = evaluate_quality(clean_df)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        combined_recipe = list(self.active_meta.get("recipe", [])) + applied_log
        new_snap_id = db.create_snapshot(
            df=clean_df,
            dataset_group=self.active_meta["dataset_group"],
            version_label=version_suffix.strip() or "v1_clean",
            source_filename=self.active_meta["source_filename"],
            parent_snapshot_id=self.active_snapshot_id,
            trust_score=new_q["trust_score"],
            recipe_steps=combined_recipe,
        )
        db.log_event(
            "RECIPE_COMMITTED",
            snapshot_id=new_snap_id,
            details={
                "parent": self.active_snapshot_id,
                "trust_before": self.quality.get("trust_score"),
                "trust_after": new_q["trust_score"],
            },
            duration_ms=elapsed_ms,
        )
        self.select_snapshot(new_snap_id, log_view=False)
        return new_snap_id

    def execute_query(self, prompt: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        ev = run_planned_query(self.active_df, prompt)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ev["duration_ms"] = elapsed_ms
        self.last_evidence = ev
        db.log_event(
            "QUERY_EXECUTED",
            snapshot_id=self.active_snapshot_id,
            details={"prompt": prompt, "status": ev["status"], "answer": ev["answer"]},
            duration_ms=elapsed_ms,
        )
        return ev

    def build_markdown_report(self) -> str:
        meta = self.active_meta or {}
        q = self.quality or {}
        events_list = db.list_audit_events(snapshot_id=self.active_snapshot_id, limit=15)

        lines = [
            f"# {APP_TITLE} — Summary Report",
            "",
            f"- **Dataset:** `{meta.get('dataset_group', 'N/A')}` (Version: `{meta.get('version_label', 'N/A')}`)",
            f"- **Rows & Columns:** {q.get('row_count', 0)} rows × {q.get('col_count', 0)} columns",
            f"- **Quality Score:** **{q.get('trust_score', 'N/A')} / 100** ({q.get('grade', 'N/A')})",
            "",
            "## Quality Checks",
        ]
        for exp in q.get("expectations", []):
            label = FRIENDLY_RULES.get(exp["rule"], exp["rule"])
            lines.append(f"- `{'PASS' if exp['passed'] else 'NEEDS FIX'}` — {label}")

        lines.extend(["", "## Cleaning History"])
        recipe = meta.get("recipe", [])
        if recipe:
            for idx, step in enumerate(recipe, start=1):
                lines.append(f"{idx}. {step.get('summary')}")
        else:
            lines.append("- Original raw data (no cleaning applied yet).")

        if self.last_evidence:
            ev = self.last_evidence
            lines.extend(
                [
                    "",
                    "## Latest Analysis Result",
                    f"- **Question:** {ev.get('prompt')}",
                    f"- **Answer:** {ev.get('answer')}",
                ]
            )
            for c in ev.get("caveats", []):
                lines.append(f"- **Note:** {c}")

        lines.extend(["", "## Activity Log"])
        for evt in events_list:
            lines.append(f"- `{evt['created_at'][:19]}` — **{evt['event_type']}**")

        self.last_report_md = "\n".join(lines)
        db.log_event(
            "REPORT_EXPORTED",
            snapshot_id=self.active_snapshot_id,
            details={"chars": len(self.last_report_md)},
        )
        return self.last_report_md


state = StudioState()


@ui.page("/")
def index_page() -> None:
    ui.page_title(APP_TITLE)
    ui.add_head_html(CLEAN_CSS)

    # Top Navigation Header
    with ui.header().classes("bg-slate-900 text-white px-6 py-3 items-center justify-between shadow-sm"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("verified", size="26px").classes("text-emerald-400")
            with ui.column().classes("gap-0"):
                ui.label(APP_TITLE).classes("text-base font-bold tracking-tight")
                ui.label("Upload Data • Clean & Verify • Ask Questions").classes("text-xs text-slate-300")

        with ui.row().classes("items-center gap-3"):
            snap_badge = ui.label().classes("text-xs px-3 py-1.5 rounded-full bg-slate-800 text-slate-200")
            trust_badge = ui.badge().classes("px-3 py-1.5 text-xs font-semibold rounded-full")

    def refresh_header() -> None:
        if not state.active_snapshot_id:
            snap_badge.set_text("No dataset loaded")
            trust_badge.set_text("Quality: —")
            trust_badge.props("color=grey")
            return
        meta = state.active_meta
        q = state.quality
        snap_badge.set_text(
            f"{meta.get('dataset_group')} ({meta.get('version_label')}) • {q.get('row_count', 0)} rows"
        )
        score = q.get("trust_score", 0.0)
        trust_badge.set_text(f"Quality Score: {score}/100")
        trust_badge.props(
            "color=positive" if score >= 85 else ("color=warning" if score >= 65 else "color=negative")
        )

    with ui.column().classes("w-full max-w-6xl mx-auto px-5 py-6 gap-5"):
        # Clean 4-Step Tabs
        with ui.card().classes("soft-card w-full p-1.5"):
            with ui.tabs().classes("w-full text-slate-700") as tabs:
                tab_ingest = ui.tab("1. Upload & Check Data", icon="upload_file")
                tab_recipe = ui.tab("2. Clean Data", icon="cleaning_services")
                tab_decide = ui.tab("3. Ask Questions", icon="bar_chart")
                tab_audit = ui.tab("4. History & Report", icon="assignment")

        def render_all() -> None:
            render_ingest()
            render_recipe()
            render_decide()
            render_audit()

        with ui.tab_panels(tabs, value=tab_ingest).classes("w-full bg-transparent"):
            # STEP 1: UPLOAD & CHECK DATA
            with ui.tab_panel(tab_ingest).classes("p-0"):
                snaps_init = db.list_snapshots()
                initial_options = {
                    s["snapshot_id"]: f"{s['dataset_group']} — {s['version_label']} ({s['row_count']} rows)"
                    for s in snaps_init
                }
                valid_init_val = (
                    state.active_snapshot_id
                    if state.active_snapshot_id in initial_options
                    else None
                )

                with ui.card().classes("soft-card w-full p-5"):
                    ui.label("Step 1: Load Your Dataset").classes("text-base font-bold text-slate-800 mb-1")
                    ui.label("Try the built-in sample dataset or upload any CSV file to inspect its quality.").classes("text-xs text-slate-500 mb-4")

                    with ui.row().classes("w-full gap-4 items-center justify-between flex-wrap"):
                        with ui.row().classes("gap-3 items-center flex-wrap"):
                            ui.button(
                                "Try Sample Dataset (246 Rows)",
                                icon="play_circle",
                                on_click=lambda: _on_sample(),
                            ).props("color=primary unelevated").classes("rounded-lg px-4")

                            ui.upload(
                                label="Upload Your CSV File",
                                auto_upload=True,
                                on_upload=lambda e: _on_upload(e),
                            ).props("accept=.csv flat bordered").classes("w-64 rounded-lg")

                        snap_select = ui.select(
                            options=initial_options,
                            value=valid_init_val,
                            label="Switch Saved Version",
                            on_change=lambda e: _on_switch(e.value),
                        ).props("outlined dense").classes("min-w-72")

                ingest_box = ui.column().classes("w-full gap-4 mt-4")

                def render_ingest() -> None:
                    ingest_box.clear()
                    snaps = db.list_snapshots()
                    opts = {
                        s["snapshot_id"]: f"{s['dataset_group']} — {s['version_label']} ({s['row_count']} rows)"
                        for s in snaps
                    }
                    snap_select.options = opts
                    snap_select.value = (
                        state.active_snapshot_id if state.active_snapshot_id in opts else None
                    )
                    snap_select.update()
                    refresh_header()

                    with ingest_box:
                        if state.active_df.empty:
                            with ui.card().classes("soft-card w-full p-10 text-center"):
                                ui.icon("table_chart", size="40px").classes("text-slate-400 mx-auto mb-2")
                                ui.label("No data loaded yet").classes("text-base font-semibold text-slate-700")
                                ui.label("Click 'Try Sample Dataset' or upload a CSV file above to get started.").classes("text-sm text-slate-500 mt-1")
                            return

                        q = state.quality
                        with ui.grid().classes("w-full grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4"):
                            cards = [
                                ("Quality Score", f"{q['trust_score']} / 100", q["grade"], "text-emerald-600"),
                                ("Missing Values", str(q["missing_cells"]), f"{q['missing_pct']}% of total cells", "text-amber-600"),
                                ("Duplicate Rows", str(q["duplicate_rows"]), f"{q['duplicate_pct']}% of rows", "text-blue-600"),
                                ("Unusual Outliers", str(q["outlier_cells"]), f"{q['outlier_pct']}% numeric values", "text-rose-600"),
                            ]
                            for title, val, sub, color in cards:
                                with ui.card().classes("kpi-box p-4"):
                                    ui.label(title).classes("text-xs font-medium text-slate-500")
                                    ui.label(val).classes(f"text-2xl font-bold mt-1 {color}")
                                    ui.label(sub).classes("text-xs text-slate-400 mt-1")

                        with ui.card().classes("soft-card w-full p-4"):
                            ui.label("Automated Quality Checks").classes("text-sm font-bold text-slate-800 mb-3")
                            with ui.row().classes("gap-2 flex-wrap"):
                                for exp in q.get("expectations", []):
                                    passed = exp["passed"]
                                    label = FRIENDLY_RULES.get(exp["rule"], exp["rule"])
                                    ui.badge(
                                        f"{'✓' if passed else '✗'} {label}",
                                        color="positive" if passed else "negative",
                                    ).classes("px-3 py-1.5 text-xs rounded-full")

                        if q["warnings"]:
                            with ui.card().classes("soft-card w-full p-4 bg-amber-50 border-amber-200"):
                                ui.label("Issues Found in Data").classes("text-sm font-bold text-amber-900 mb-1")
                                for w in q["warnings"]:
                                    ui.label(f"• {w}").classes("text-xs text-amber-800")

                        with ui.card().classes("soft-card w-full p-4"):
                            ui.label("Data Preview (First 10 Rows)").classes("text-sm font-bold text-slate-800 mb-3")
                            ui.table(rows=state.active_df.head(10).fillna("Empty").to_dict(orient="records")).props("dense flat bordered").classes("w-full")

                def _on_sample() -> None:
                    state.ingest_dataframe(generate_sample_ledger_df(), "sample_financial_ledger.csv", "financial_ledger")
                    ui.notify("Sample dataset loaded!", type="positive")
                    render_all()

                async def _on_upload(e: events.UploadEventArguments) -> None:
                    try:
                        if hasattr(e, "file") and e.file is not None:
                            raw_bytes = await e.file.read()
                            filename = getattr(e.file, "name", None) or getattr(e, "name", "uploaded.csv")
                        elif hasattr(e, "content") and e.content is not None:
                            raw_bytes = e.content.read()
                            if hasattr(raw_bytes, "__await__"):
                                raw_bytes = await raw_bytes
                            filename = getattr(e, "name", "uploaded.csv")
                        else:
                            raise AttributeError("Unsupported upload event object.")

                        if isinstance(raw_bytes, str):
                            raw_bytes = raw_bytes.encode("utf-8")

                        df = pd.read_csv(BytesIO(raw_bytes))
                        state.ingest_dataframe(df, filename)
                        ui.notify(f"Uploaded '{filename}' ({len(df)} rows).", type="positive")
                        render_all()
                    except Exception as exc:
                        ui.notify(f"Upload error: {exc}", type="negative")

                def _on_switch(snap_id: str | None) -> None:
                    if snap_id and snap_id != state.active_snapshot_id:
                        try:
                            state.select_snapshot(snap_id)
                            ui.notify("Switched dataset version.", type="info")
                            render_all()
                        except Exception as exc:
                            ui.notify(f"Error loading version: {exc}", type="negative")

            # STEP 2: CLEAN DATA
            with ui.tab_panel(tab_recipe).classes("p-0"):
                recipe_box = ui.column().classes("w-full gap-4")

                def render_recipe() -> None:
                    recipe_box.clear()
                    with recipe_box:
                        if state.active_df.empty:
                            with ui.card().classes("soft-card w-full p-6"):
                                ui.label("Please upload or load a dataset in Step 1 first.").classes("text-slate-600")
                            return

                        with ui.card().classes("soft-card w-full p-5"):
                            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                                with ui.column().classes("gap-0"):
                                    ui.label("Step 2: Clean & Fix Data Issues").classes("text-base font-bold text-slate-800")
                                    ui.label("Every cleaning run creates a new saved version without overwriting raw data.").classes("text-xs text-slate-500")

                                ui.button(
                                    "1-Click Auto-Clean & Save (v1_clean)",
                                    icon="auto_fix_high",
                                    on_click=lambda: _auto_clean(),
                                ).props("color=positive unelevated").classes("rounded-lg")

                            ui.separator().classes("my-4")
                            ui.label("Or Choose Specific Cleaning Steps:").classes("text-xs font-semibold text-slate-600 mb-2")
                            with ui.row().classes("gap-2 flex-wrap"):
                                ui.button("+ Remove Duplicates", on_click=lambda: _queue({"op": "drop_duplicates"})).props("outline color=primary")
                                ui.button("+ Trim Extra Spaces", on_click=lambda: _queue({"op": "trim_strings"})).props("outline color=primary")
                                ui.button(
                                    "+ Fill Missing Numbers",
                                    on_click=lambda: _queue({"op": "impute_numeric", "strategy": "median"}),
                                ).props("outline color=primary")
                                ui.button(
                                    "+ Fill Blank Text",
                                    on_click=lambda: _queue({"op": "impute_categorical", "fill_value": "Unknown"}),
                                ).props("outline color=primary")
                                ui.button(
                                    "+ Fix Extreme Outliers",
                                    on_click=lambda: _queue({"op": "clip_iqr_outliers", "multiplier": 1.5}),
                                ).props("outline color=primary")

                        with ui.grid().classes("w-full grid-cols-1 lg:grid-cols-2 gap-4"):
                            with ui.card().classes("soft-card p-4"):
                                ui.label(f"Selected Cleaning Steps ({len(state.pending_steps)})").classes("text-sm font-bold text-slate-800 mb-2")
                                if not state.pending_steps:
                                    ui.label("No steps selected yet. Click buttons above or use 1-Click Auto-Clean.").classes("text-xs text-slate-500")
                                else:
                                    for i, s in enumerate(state.pending_steps, 1):
                                        friendly = FRIENDLY_OPS.get(s["op"], s["op"])
                                        ui.label(f"{i}. {friendly}").classes("text-sm text-slate-700 py-0.5")

                                with ui.row().classes("gap-3 mt-4 items-center flex-wrap"):
                                    ver_input = ui.input(label="New Version Name", value="v1_clean").props("outlined dense").classes("w-44")
                                    ui.button(
                                        "Save Cleaned Version",
                                        icon="save",
                                        on_click=lambda: _commit(ver_input.value),
                                    ).props("color=primary unelevated")
                                    ui.button("Clear", on_click=lambda: _clear()).props("flat color=grey")

                            with ui.card().classes("soft-card p-4"):
                                ui.label("Cleaning History of Active Version").classes("text-sm font-bold text-slate-800 mb-2")
                                lineage = state.active_meta.get("recipe", [])
                                if not lineage:
                                    ui.label("This is the original raw version (no cleaning applied yet).").classes("text-xs text-slate-500")
                                else:
                                    for i, item in enumerate(lineage, 1):
                                        ui.label(f"{i}. {item['summary']}").classes("text-xs text-slate-700 py-1")

                def _auto_clean() -> None:
                    state.pending_steps = [
                        {"op": "drop_duplicates"},
                        {"op": "trim_strings"},
                        {"op": "impute_numeric", "strategy": "median"},
                        {"op": "impute_categorical", "fill_value": "Unknown"},
                        {"op": "clip_iqr_outliers", "multiplier": 1.5},
                    ]
                    _commit("v1_clean")

                def _queue(step: dict[str, Any]) -> None:
                    state.pending_steps.append(step)
                    render_recipe()

                def _clear() -> None:
                    state.pending_steps = []
                    render_recipe()

                def _commit(tag: str) -> None:
                    try:
                        state.commit_recipe(tag)
                        ui.notify(f"Saved cleaned version '{tag}'!", type="positive")
                        render_all()
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

            # STEP 3: ASK QUESTIONS
            with ui.tab_panel(tab_decide).classes("p-0"):
                decide_box = ui.column().classes("w-full gap-4")

                def render_decide() -> None:
                    decide_box.clear()
                    with decide_box:
                        if state.active_df.empty:
                            with ui.card().classes("soft-card w-full p-6"):
                                ui.label("Please upload or load a dataset in Step 1 first.").classes("text-slate-600")
                            return

                        with ui.card().classes("soft-card w-full p-5"):
                            ui.label("Step 3: Ask Questions in Plain English").classes("text-base font-bold text-slate-800 mb-1")
                            ui.label("Click a sample question below or type your own to get an instant answer and chart.").classes("text-xs text-slate-500 mb-3")

                            with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                                q_input = ui.input(
                                    label="Type your question",
                                    placeholder="e.g., Top 5 amount_inr by category",
                                ).props("outlined dense").classes("flex-1 min-w-80")
                                ui.button(
                                    "Get Answer",
                                    icon="search",
                                    on_click=lambda: _run(q_input.value),
                                ).props("color=primary unelevated").classes("px-5")

                            with ui.row().classes("gap-2 flex-wrap mt-3"):
                                for chip in [
                                    "Top 5 amount_inr by category",
                                    "Average risk_score by region",
                                    "Count rows by status",
                                    "Bottom 3 amount_inr by category",
                                ]:
                                    ui.button(chip, on_click=lambda c=chip: _run(c)).props("outline dense size=sm color=primary").classes("rounded-full px-3")

                        ev = state.last_evidence
                        if ev:
                            with ui.card().classes("answer-box w-full p-5"):
                                with ui.row().classes("items-center justify-between w-full"):
                                    ui.label("ANSWER").classes("text-xs font-bold tracking-wider text-emerald-700")
                                    ui.label(f"Computed in {ev.get('duration_ms', 0)} ms").classes("text-xs text-slate-500")

                                ui.label(ev["answer"]).classes("text-lg font-bold text-slate-900 mt-1")

                                for cav in ev.get("caveats", []):
                                    ui.label(f"Note: {cav}").classes("text-xs text-amber-800 mt-2")

                                res_df: pd.DataFrame = ev.get("result_df", pd.DataFrame())
                                if not res_df.empty and ev.get("group_col") and ev.get("metric_col"):
                                    fig = px.bar(
                                        res_df,
                                        x=ev["group_col"],
                                        y=ev["metric_col"],
                                        title=f"{ev['metric_col']} by {ev['group_col']}",
                                        color_discrete_sequence=["#2563eb"],
                                    )
                                    fig.update_layout(
                                        paper_bgcolor="#ffffff",
                                        plot_bgcolor="#f8fafc",
                                        margin={"l": 40, "r": 24, "t": 48, "b": 40},
                                    )
                                    ui.plotly(fig).classes("w-full h-80 mt-4 bg-white rounded-lg p-2")
                                elif not res_df.empty:
                                    ui.table(rows=res_df.to_dict(orient="records")).props("dense flat bordered").classes("w-full mt-4 bg-white")

                                with ui.expansion("Show Technical Details (Executed Code)", icon="code").classes("w-full mt-3 bg-white rounded-lg border border-slate-200"):
                                    ui.code(ev["executed_code"], language="python").classes("w-full")

                def _run(text: str) -> None:
                    if not text or not text.strip():
                        ui.notify("Please type or click a question first.", type="warning")
                        return
                    state.execute_query(text.strip())
                    render_decide()
                    render_audit()

            # STEP 4: HISTORY & REPORT
            with ui.tab_panel(tab_audit).classes("p-0"):
                audit_box = ui.column().classes("w-full gap-4")

                def render_audit() -> None:
                    audit_box.clear()
                    with audit_box:
                        with ui.card().classes("soft-card w-full p-5"):
                            ui.label("Step 4: Activity History & Summary Report").classes("text-base font-bold text-slate-800 mb-1")
                            ui.label("Every upload, cleaning step, and question is automatically saved for verification.").classes("text-xs text-slate-500 mb-3")

                            with ui.row().classes("gap-3 items-center flex-wrap"):
                                ui.button(
                                    "Create Summary Report",
                                    icon="description",
                                    on_click=lambda: _gen(),
                                ).props("color=primary unelevated")

                                if state.last_report_md:
                                    ui.button(
                                        "Download Report (.md)",
                                        icon="download",
                                        on_click=lambda: ui.download(
                                            state.last_report_md.encode("utf-8"),
                                            filename=f"auditflow_report_{state.active_snapshot_id or 'session'}.md"
                                        ),
                                    ).props("outline color=primary")

                        if state.last_report_md:
                            with ui.card().classes("soft-card w-full p-5"):
                                ui.markdown(state.last_report_md)

                        with ui.card().classes("soft-card w-full p-4"):
                            ui.label("Saved Activity Log").classes("text-sm font-bold text-slate-800 mb-3")
                            rows = [
                                {
                                    "Time": r["created_at"][:19].replace("T", " "),
                                    "Action": r["event_type"].replace("_", " ").title(),
                                    "Version ID": r["snapshot_id"] or "-",
                                    "Speed (ms)": r["duration_ms"] or "-",
                                }
                                for r in db.list_audit_events(limit=20)
                            ]
                            ui.table(rows=rows).props("dense flat bordered").classes("w-full")

                def _gen() -> None:
                    state.build_markdown_report()
                    ui.notify("Summary report generated!", type="positive")
                    render_audit()

            render_all()


env_port = os.getenv("VERILEDGER_PORT")
chosen_port = int(env_port) if env_port else _find_available_port(start_port=8090)
ui.run(title=APP_TITLE, port=chosen_port, reload=False)