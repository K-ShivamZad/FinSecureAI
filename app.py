from __future__ import annotations

import json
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

APP_TITLE = "VeriLedger Analytics"
db = VeriLedgerDB("storage/veriledger.db")


def generate_sample_ledger_df(rows: int = 240, seed: int = 42) -> pd.DataFrame:
    """Create a realistic sample transactions dataset with intentional nulls, duplicates, and outliers."""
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

    # Inject realistic quality issues for the demo
    null_idx = rng.choice(rows, size=max(5, rows // 20), replace=False)
    df.loc[null_idx[: len(null_idx) // 2], "amount_inr"] = np.nan
    df.loc[null_idx[len(null_idx) // 2 :], "category"] = np.nan

    outlier_idx = rng.choice(rows, size=4, replace=False)
    df.loc[outlier_idx, "amount_inr"] = df["amount_inr"].max() * 6.5

    dupes = df.iloc[:6].copy()
    return pd.concat([df, dupes], ignore_index=True)


class VeriLedgerState:
    """Holds active snapshot context, quality diagnostics, recipe queue, and latest evidence."""

    def __init__(self) -> None:
        self.active_snapshot_id: str | None = None
        self.active_df: pd.DataFrame = pd.DataFrame()
        self.active_meta: dict[str, Any] = {}
        self.quality: dict[str, Any] = {}
        self.pending_steps: list[dict[str, Any]] = []
        self.last_evidence: dict[str, Any] | None = None
        self.last_report_md: str = ""
        self._bootstrap_from_db()

    def _bootstrap_from_db(self) -> None:
        snaps = db.list_snapshots()
        if snaps:
            self.select_snapshot(snaps[0]["snapshot_id"], log_view=False)

    def select_snapshot(self, snapshot_id: str, log_view: bool = True) -> None:
        t0 = time.perf_counter()
        df = db.load_snapshot_df(snapshot_id)
        meta = db.get_snapshot_meta(snapshot_id)
        q = evaluate_quality(df)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        self.active_snapshot_id = snapshot_id
        self.active_df = df
        self.active_meta = meta
        self.quality = q
        self.pending_steps = []

        if log_view:
            db.log_event(
                event_type="SNAPSHOT_SELECTED",
                snapshot_id=snapshot_id,
                details={"version_label": meta.get("version_label"), "rows": len(df)},
                duration_ms=elapsed_ms,
            )

    def ingest_dataframe(self, df: pd.DataFrame, source_filename: str, dataset_group: str | None = None) -> str:
        t0 = time.perf_counter()
        stem = Path(source_filename).stem.lower().replace(" ", "_") or "dataset"
        group = (dataset_group or stem).strip()
        q = evaluate_quality(df)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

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
            event_type="INGEST_COMPLETED",
            snapshot_id=snap_id,
            details={"filename": source_filename, "trust_score": q["trust_score"], "warnings": q["warnings"]},
            duration_ms=elapsed_ms,
        )
        self.select_snapshot(snap_id, log_view=False)
        return snap_id

    def commit_recipe(self, version_suffix: str = "v1_clean") -> str:
        if self.active_snapshot_id is None or self.active_df.empty:
            raise RuntimeError("No active snapshot to transform.")
        if not self.pending_steps:
            raise RuntimeError("Add at least one recipe step before committing.")

        t0 = time.perf_counter()
        transformed_df, applied_log = apply_recipe_steps(self.active_df, self.pending_steps)
        new_quality = evaluate_quality(transformed_df)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        existing_recipe = list(self.active_meta.get("recipe", []))
        combined_recipe = existing_recipe + applied_log

        new_snap_id = db.create_snapshot(
            df=transformed_df,
            dataset_group=self.active_meta["dataset_group"],
            version_label=version_suffix.strip() or "v1_clean",
            source_filename=self.active_meta["source_filename"],
            parent_snapshot_id=self.active_snapshot_id,
            trust_score=new_quality["trust_score"],
            recipe_steps=combined_recipe,
        )
        db.log_event(
            event_type="RECIPE_COMMITTED",
            snapshot_id=new_snap_id,
            details={
                "parent_snapshot_id": self.active_snapshot_id,
                "steps_count": len(applied_log),
                "trust_before": self.quality.get("trust_score"),
                "trust_after": new_quality["trust_score"],
            },
            duration_ms=elapsed_ms,
        )
        self.select_snapshot(new_snap_id, log_view=False)
        return new_snap_id

    def execute_query(self, prompt: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        evidence = run_planned_query(self.active_df, prompt)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        evidence["duration_ms"] = elapsed_ms
        self.last_evidence = evidence

        db.log_event(
            event_type="QUERY_EXECUTED",
            snapshot_id=self.active_snapshot_id,
            details={
                "prompt": prompt,
                "status": evidence["status"],
                "answer": evidence["answer"],
                "plan": evidence["plan"],
            },
            duration_ms=elapsed_ms,
        )
        return evidence

    def build_markdown_report(self) -> str:
        meta = self.active_meta or {}
        q = self.quality or {}
        events_list = db.list_audit_events(snapshot_id=self.active_snapshot_id, limit=15)

        lines = [
            f"# {APP_TITLE} — Audit & Evaluation Report",
            "",
            f"- **Active Snapshot:** `{self.active_snapshot_id or 'None'}`",
            f"- **Dataset Group:** `{meta.get('dataset_group', 'N/A')}` | **Version:** `{meta.get('version_label', 'N/A')}`",
            f"- **Source File:** `{meta.get('source_filename', 'N/A')}` | **Parent:** `{meta.get('parent_snapshot_id') or 'Root'}`",
            f"- **Rows × Columns:** {q.get('row_count', 0)} × {q.get('col_count', 0)}",
            f"- **Data Trust Score:** **{q.get('trust_score', 'N/A')} / 100** ({q.get('grade', 'N/A')})",
            "",
            "## Quality Gate Diagnostics",
            f"- Missing Cells: {q.get('missing_cells', 0)} ({q.get('missing_pct', 0)}%)",
            f"- Duplicate Rows: {q.get('duplicate_rows', 0)} ({q.get('duplicate_pct', 0)}%)",
            f"- IQR Outlier Cells: {q.get('outlier_cells', 0)} ({q.get('outlier_pct', 0)}%)",
        ]

        if q.get("warnings"):
            lines.append("- **Warnings:**")
            for w in q["warnings"]:
                lines.append(f"  - {w}")

        recipe = meta.get("recipe", [])
        lines.extend(["", "## Applied Recipe Lineage"])
        if recipe:
            for idx, step in enumerate(recipe, start=1):
                lines.append(f"{idx}. `{step.get('op')}` — {step.get('summary')}")
        else:
            lines.append("- No recipe transformations applied to this snapshot.")

        if self.last_evidence:
            ev = self.last_evidence
            lines.extend(
                [
                    "",
                    "## Latest Evidence Card",
                    f"- **Prompt:** {ev.get('prompt')}",
                    f"- **Answer:** {ev.get('answer')}",
                    f"- **Executed Logic:** `{ev.get('executed_code')}`",
                ]
            )
            if ev.get("caveats"):
                for c in ev["caveats"]:
                    lines.append(f"- **Caveat:** {c}")

        lines.extend(["", "## Recent Audit Events (SQLite WAL)"])
        for evt in events_list:
            lines.append(
                f"- `{evt['created_at']}` | **{evt['event_type']}** ({evt.get('duration_ms')} ms) — `{json.dumps(evt['details'])}`"
            )

        report_text = "\n".join(lines)
        self.last_report_md = report_text
        db.log_event(
            event_type="REPORT_EXPORTED",
            snapshot_id=self.active_snapshot_id,
            details={"length_chars": len(report_text)},
        )
        return report_text


state = VeriLedgerState()


@ui.page("/")
def index_page() -> None:
    ui.page_title(APP_TITLE)

    # Persistent Top Context Strip
    with ui.header().classes("bg-slate-900 text-white px-6 py-3 items-center justify-between"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("verified_user", size="24px").classes("text-emerald-400")
            ui.label(APP_TITLE).classes("text-lg font-bold tracking-wide")
            ui.badge("3-Stage Trust Pipeline", color="emerald").props("outline")

        with ui.row().classes("items-center gap-4 text-xs"):
            snap_badge = ui.label().classes("text-slate-300")
            trust_badge = ui.badge().classes("px-2 py-1")

    def refresh_header() -> None:
        if not state.active_snapshot_id:
            snap_badge.set_text("No Active Snapshot")
            trust_badge.set_text("Trust: —")
            trust_badge.props("color=grey")
            return
        meta = state.active_meta
        q = state.quality
        snap_badge.set_text(
            f"{meta.get('dataset_group')} [{meta.get('version_label')}] • "
            f"{q.get('row_count', 0)} rows × {q.get('col_count', 0)} cols • "
            f"ID: {state.active_snapshot_id}"
        )
        score = q.get("trust_score", 0.0)
        trust_badge.set_text(f"Trust Score: {score}/100")
        if score >= 85:
            trust_badge.props("color=positive")
        elif score >= 65:
            trust_badge.props("color=warning")
        else:
            trust_badge.props("color=negative")

    refresh_header()

    with ui.column().classes("w-full max-w-7xl mx-auto p-6 gap-6"):
        with ui.tabs().classes("w-full") as tabs:
            tab_ingest = ui.tab("1. Ingest & Trust Gate", icon="shield")
            tab_recipe = ui.tab("2. Transform Recipe", icon="tune")
            tab_decide = ui.tab("3. Ask, Verify & Decide", icon="analytics")
            tab_audit = ui.tab("Audit & Snapshots", icon="history")

        with ui.tab_panels(tabs, value=tab_ingest).classes("w-full"):
            # =========================================================
            # STAGE 1: INGEST & TRUST GATE
            # =========================================================
            with ui.tab_panel(tab_ingest):
                with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                    ui.button(
                        "Load Sample Ledger CSV (246 rows)",
                        icon="auto_awesome",
                        on_click=lambda: _on_load_sample(),
                    ).props("color=primary")

                    ui.upload(
                        label="Upload CSV File",
                        auto_upload=True,
                        on_upload=lambda e: _on_upload_csv(e),
                    ).props("accept=.csv").classes("max-w-xs")

                    snapshot_options = {
                        s["snapshot_id"]: f"{s['dataset_group']} ({s['version_label']}) — {s['row_count']} rows [{s['snapshot_id']}]"
                        for s in db.list_snapshots()
                    }
                    snap_select = ui.select(
                        options=snapshot_options,
                        value=state.active_snapshot_id,
                        label="Switch Snapshot",
                        on_change=lambda e: _on_switch_snapshot(e.value),
                    ).classes("min-w-80")

                ingest_container = ui.column().classes("w-full gap-4 mt-4")

                def render_ingest_panel() -> None:
                    ingest_container.clear()
                    snaps = db.list_snapshots()
                    snap_select.options = {
                        s["snapshot_id"]: f"{s['dataset_group']} ({s['version_label']}) — {s['row_count']} rows [{s['snapshot_id']}]"
                        for s in snaps
                    }
                    snap_select.value = state.active_snapshot_id
                    snap_select.update()
                    refresh_header()

                    with ingest_container:
                        if state.active_df.empty:
                            ui.card().classes("w-full p-6").mark("empty").__enter__()
                            ui.label("Load the sample dataset or upload a CSV to compute its Data Trust Score.")
                            return

                        q = state.quality
                        with ui.row().classes("w-full gap-4 flex-wrap"):
                            for title, val in [
                                ("Trust Score", f"{q['trust_score']} / 100 ({q['grade']})"),
                                ("Missing Cells", f"{q['missing_cells']} ({q['missing_pct']}%)"),
                                ("Duplicate Rows", f"{q['duplicate_rows']} ({q['duplicate_pct']}%)"),
                                ("IQR Outliers", f"{q['outlier_cells']} ({q['outlier_pct']}%)"),
                            ]:
                                with ui.card().classes("p-4 min-w-44"):
                                    ui.label(title).classes("text-xs text-slate-500 uppercase")
                                    ui.label(str(val)).classes("text-lg font-semibold mt-1")

                        if q["warnings"]:
                            with ui.card().classes("w-full p-4 bg-amber-50 border border-amber-300"):
                                ui.label("Quality Gate Warnings").classes("font-semibold text-amber-900")
                                for w in q["warnings"]:
                                    ui.label(f"• {w}").classes("text-sm text-amber-800")

                        ui.label("Snapshot Preview (Top 10 Rows)").classes("font-semibold mt-2")
                        preview_rows = state.active_df.head(10).fillna("NULL").to_dict(orient="records")
                        ui.table(rows=preview_rows).classes("w-full")

                def _on_load_sample() -> None:
                    sample_df = generate_sample_ledger_df()
                    state.ingest_dataframe(sample_df, "sample_financial_ledger.csv", "financial_ledger")
                    ui.notify("Loaded sample dataset and created v0_raw snapshot.", type="positive")
                    render_ingest_panel()
                    render_recipe_panel()
                    render_decide_panel()
                    render_audit_panel()

                async def _on_upload_csv(e: events.UploadEventArguments) -> None:
                    raw_bytes = await e.file.read()
                    df = pd.read_csv(BytesIO(raw_bytes))
                    state.ingest_dataframe(df, e.file.name)
                    ui.notify(f"Ingested '{e.file.name}' ({len(df)} rows).", type="positive")
                    render_ingest_panel()
                    render_recipe_panel()
                    render_decide_panel()
                    render_audit_panel()

                def _on_switch_snapshot(snap_id: str | None) -> None:
                    if snap_id and snap_id != state.active_snapshot_id:
                        state.select_snapshot(snap_id)
                        ui.notify(f"Switched to {snap_id}", type="info")
                        render_ingest_panel()
                        render_recipe_panel()
                        render_decide_panel()
                        render_audit_panel()

                render_ingest_panel()

            # =========================================================
            # STAGE 2: TRANSFORM RECIPE (IMMUTABLE SNAPSHOTS)
            # =========================================================
            with ui.tab_panel(tab_recipe):
                recipe_container = ui.column().classes("w-full gap-4")

                def render_recipe_panel() -> None:
                    recipe_container.clear()
                    with recipe_container:
                        if state.active_df.empty:
                            ui.label("No active dataset snapshot available.")
                            return

                        ui.label("Add Deterministic Recipe Steps").classes("text-base font-semibold")
                        with ui.row().classes("gap-3 flex-wrap"):
                            ui.button(
                                "+ Drop Duplicates",
                                on_click=lambda: _add_step({"op": "drop_duplicates"}),
                            )
                            ui.button(
                                "+ Impute Numeric (Median)",
                                on_click=lambda: _add_step({"op": "impute_numeric", "strategy": "median"}),
                            )
                            ui.button(
                                "+ Impute Categorical ('Unknown')",
                                on_click=lambda: _add_step({"op": "impute_categorical", "fill_value": "Unknown"}),
                            )
                            ui.button(
                                "+ Clip Outliers (1.5x IQR)",
                                on_click=lambda: _add_step({"op": "clip_iqr_outliers", "multiplier": 1.5}),
                            )

                        with ui.card().classes("w-full p-4"):
                            ui.label(f"Queued Steps ({len(state.pending_steps)})").classes("font-semibold")
                            if not state.pending_steps:
                                ui.label("No queued steps yet.").classes("text-sm text-slate-500")
                            else:
                                for idx, st in enumerate(state.pending_steps, start=1):
                                    ui.label(f"{idx}. {json.dumps(st)}").classes("text-sm font-mono")

                            with ui.row().classes("gap-3 mt-4 items-center"):
                                version_input = ui.input(
                                    label="New Snapshot Version Label",
                                    value="v1_clean",
                                ).classes("w-48")
                                ui.button(
                                    "Commit New Snapshot",
                                    icon="save",
                                    on_click=lambda: _commit(version_input.value),
                                ).props("color=positive")
                                ui.button(
                                    "Clear Queue",
                                    icon="clear",
                                    on_click=lambda: _clear_queue(),
                                ).props("flat")

                        history_recipe = state.active_meta.get("recipe", [])
                        with ui.card().classes("w-full p-4"):
                            ui.label("Lineage Recipe Applied to Active Snapshot").classes("font-semibold")
                            if not history_recipe:
                                ui.label("Root snapshot (no prior recipe steps).").classes("text-sm text-slate-500")
                            else:
                                for idx, item in enumerate(history_recipe, start=1):
                                    ui.label(f"{idx}. [{item.get('op')}] {item.get('summary')}").classes("text-sm")

                def _add_step(step: dict[str, Any]) -> None:
                    state.pending_steps.append(step)
                    render_recipe_panel()

                def _clear_queue() -> None:
                    state.pending_steps = []
                    render_recipe_panel()

                def _commit(ver_label: str) -> None:
                    try:
                        new_id = state.commit_recipe(ver_label)
                        ui.notify(f"Created immutable snapshot {new_id}", type="positive")
                        render_ingest_panel()
                        render_recipe_panel()
                        render_decide_panel()
                        render_audit_panel()
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

                render_recipe_panel()

            # =========================================================
            # STAGE 3: ASK, VERIFY & DECIDE (EVIDENCE CARD + STUDIO)
            # =========================================================
            with ui.tab_panel(tab_decide):
                decide_container = ui.column().classes("w-full gap-4")

                def render_decide_panel() -> None:
                    decide_container.clear()
                    with decide_container:
                        if state.active_df.empty:
                            ui.label("Load a dataset snapshot first.")
                            return

                        with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                            prompt_input = ui.input(
                                label="Ask a question about the active snapshot",
                                placeholder="e.g., Top 5 amount_inr by category or average risk_score by region",
                            ).classes("flex-1 min-w-80")
                            ui.button(
                                "Run Planned Query",
                                icon="play_arrow",
                                on_click=lambda: _run_q(prompt_input.value),
                            ).props("color=primary")

                        with ui.row().classes("gap-2 flex-wrap"):
                            for chip in [
                                "Top 5 amount_inr by category",
                                "Average risk_score by region",
                                "Count rows by status",
                            ]:
                                ui.button(chip, on_click=lambda c=chip: _run_q(c)).props("outline size=sm")

                        ev = state.last_evidence
                        if ev:
                            with ui.card().classes("w-full p-5 border-l-4 border-emerald-500"):
                                ui.label("Evidence Card").classes("text-xs uppercase text-emerald-700 font-bold")
                                ui.label(ev["answer"]).classes("text-lg font-semibold mt-1")
                                ui.label(
                                    f"Plan: {json.dumps(ev['plan'])} • Executed in {ev.get('duration_ms', 0)} ms"
                                ).classes("text-xs text-slate-500 mt-1")

                                with ui.expansion("Executed Pandas Logic", icon="code").classes("w-full mt-2"):
                                    ui.code(ev["executed_code"], language="python").classes("w-full")

                                for cav in ev.get("caveats", []):
                                    ui.label(f"Caveat: {cav}").classes("text-xs text-amber-700 mt-1")

                                res_df: pd.DataFrame = ev.get("result_df", pd.DataFrame())
                                if not res_df.empty and ev.get("group_col") and ev.get("metric_col"):
                                    fig = px.bar(
                                        res_df,
                                        x=ev["group_col"],
                                        y=ev["metric_col"],
                                        title=f"{ev['metric_col']} by {ev['group_col']}",
                                    )
                                    ui.plotly(fig).classes("w-full h-80 mt-3")
                                elif not res_df.empty:
                                    ui.table(rows=res_df.to_dict(orient="records")).classes("w-full mt-3")

                def _run_q(q_text: str) -> None:
                    if not q_text or not q_text.strip():
                        ui.notify("Enter a query first.", type="warning")
                        return
                    state.execute_query(q_text.strip())
                    render_decide_panel()
                    render_audit_panel()

                render_decide_panel()

            # =========================================================
            # AUDIT LEDGER & REPORT EXPORT
            # =========================================================
            with ui.tab_panel(tab_audit):
                audit_container = ui.column().classes("w-full gap-4")

                def render_audit_panel() -> None:
                    audit_container.clear()
                    with audit_container:
                        with ui.row().classes("gap-3 items-center"):
                            ui.button(
                                "Generate Audit Report (Markdown)",
                                icon="description",
                                on_click=lambda: _gen_report(),
                            ).props("color=primary")

                            if state.last_report_md:
                                ui.button(
                                    "Download Report (.md)",
                                    icon="download",
                                    on_click=lambda: ui.download(
                                        state.last_report_md.encode("utf-8"),
                                        filename=f"veriledger_report_{state.active_snapshot_id or 'session'}.md",
                                    ),
                                ).props("color=secondary")

                        if state.last_report_md:
                            with ui.card().classes("w-full p-4"):
                                ui.markdown(state.last_report_md)

                        ui.label("Recent Audit Events (SQLite WAL)").classes("font-semibold mt-2")
                        ev_rows = db.list_audit_events(limit=25)
                        formatted_rows = [
                            {
                                "time": r["created_at"][:19],
                                "event": r["event_type"],
                                "snapshot": r["snapshot_id"] or "-",
                                "ms": r["duration_ms"] or "-",
                                "details": json.dumps(r["details"]),
                            }
                            for r in ev_rows
                        ]
                        ui.table(rows=formatted_rows).classes("w-full")

                def _gen_report() -> None:
                    state.build_markdown_report()
                    ui.notify("Audit report generated.", type="positive")
                    render_audit_panel()

                render_audit_panel()


ui.run(title=APP_TITLE, reload=False)