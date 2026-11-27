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

APP_TITLE = "VeriLedger • DataAudit Studio"
DB_PATH = os.getenv("VERILEDGER_DB", "storage/veriledger.db")
db = VeriLedgerDB(DB_PATH)


def _find_available_port(start_port: int = 8090, max_tries: int = 20) -> int:
    """Scan sequentially until an unbound TCP port is found."""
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
                pass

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
            raise RuntimeError("No active snapshot to transform.")
        if not self.pending_steps:
            raise RuntimeError("Add at least one recipe step before committing.")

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
            f"# {APP_TITLE} — Audit & Evaluation Report",
            "",
            f"- **Active Snapshot:** `{self.active_snapshot_id or 'None'}`",
            f"- **Dataset Group:** `{meta.get('dataset_group', 'N/A')}` | **Version:** `{meta.get('version_label', 'N/A')}`",
            f"- **Parent Snapshot:** `{meta.get('parent_snapshot_id') or 'Root'}`",
            f"- **Dimensions:** {q.get('row_count', 0)} rows × {q.get('col_count', 0)} cols",
            f"- **Data Trust Score:** **{q.get('trust_score', 'N/A')} / 100** ({q.get('grade', 'N/A')})",
            "",
            "## Quality Gate Expectations",
        ]
        for exp in q.get("expectations", []):
            icon = "PASS" if exp["passed"] else "FAIL"
            lines.append(f"- `[{icon}]` {exp['rule']}")

        lines.extend(["", "## Applied Recipe Lineage"])
        recipe = meta.get("recipe", [])
        if recipe:
            for idx, step in enumerate(recipe, start=1):
                lines.append(f"{idx}. `{step.get('op')}` — {step.get('summary')}")
        else:
            lines.append("- Root snapshot (no transformations applied).")

        if self.last_evidence:
            ev = self.last_evidence
            lines.extend(
                [
                    "",
                    "## Latest Evidence Card",
                    f"- **Prompt:** {ev.get('prompt')}",
                    f"- **Answer:** {ev.get('answer')}",
                    f"- **Executed Code:** `{ev.get('executed_code')}`",
                ]
            )
            for c in ev.get("caveats", []):
                lines.append(f"- **Caveat:** {c}")

        lines.extend(["", "## Audit Ledger (SQLite WAL)"])
        for evt in events_list:
            lines.append(
                f"- `{evt['created_at']}` | **{evt['event_type']}** ({evt.get('duration_ms')} ms) — `{json.dumps(evt['details'])}`"
            )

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

    with ui.header().classes("bg-slate-900 text-white px-6 py-3 items-center justify-between"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("verified_user", size="24px").classes("text-emerald-400")
            ui.label(APP_TITLE).classes("text-lg font-bold tracking-wide")
            ui.badge("Versioned ETL • Quality Gate • NL-to-Analytics", color="emerald").props("outline")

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
            f"{q.get('row_count', 0)}×{q.get('col_count', 0)} • ID: {state.active_snapshot_id}"
        )
        score = q.get("trust_score", 0.0)
        trust_badge.set_text(f"Trust: {score}/100")
        trust_badge.props(
            "color=positive" if score >= 85 else ("color=warning" if score >= 65 else "color=negative")
        )

    with ui.column().classes("w-full max-w-7xl mx-auto p-6 gap-6"):
        with ui.tabs().classes("w-full") as tabs:
            tab_ingest = ui.tab("1. Ingest & Quality Gate", icon="shield")
            tab_recipe = ui.tab("2. Versioned ETL Recipe", icon="tune")
            tab_decide = ui.tab("3. Deterministic NL Analytics", icon="analytics")
            tab_audit = ui.tab("4. Audit Trail & Export", icon="history")

        def render_all() -> None:
            render_ingest()
            render_recipe()
            render_decide()
            render_audit()

        with ui.tab_panels(tabs, value=tab_ingest).classes("w-full"):
            # TAB 1: INGEST & QUALITY GATE
            with ui.tab_panel(tab_ingest):
                with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                    ui.button(
                        "Load Sample Ledger CSV (246 rows)",
                        icon="auto_awesome",
                        on_click=lambda: _on_sample(),
                    ).props("color=primary")

                    ui.upload(
                        label="Upload CSV",
                        auto_upload=True,
                        on_upload=lambda e: _on_upload(e),
                    ).props("accept=.csv").classes("max-w-xs")

                    snap_select = ui.select(
                        options={},
                        value=state.active_snapshot_id,
                        label="Active Snapshot Version",
                        on_change=lambda e: _on_switch(e.value),
                    ).classes("min-w-80")

                ingest_box = ui.column().classes("w-full gap-4 mt-4")

                def render_ingest() -> None:
                    ingest_box.clear()
                    snaps = db.list_snapshots()
                    snap_select.options = {
                        s["snapshot_id"]: f"{s['dataset_group']} ({s['version_label']}) — {s['row_count']} rows [{s['snapshot_id']}]"
                        for s in snaps
                    }
                    snap_select.value = state.active_snapshot_id
                    snap_select.update()
                    refresh_header()

                    with ingest_box:
                        if state.active_df.empty:
                            with ui.card().classes("w-full p-6"):
                                ui.label("Load the sample ledger or upload a CSV to run Quality Gate diagnostics.")
                            return

                        q = state.quality
                        with ui.row().classes("w-full gap-4 flex-wrap"):
                            for label, val in [
                                ("Trust Score", f"{q['trust_score']} / 100 ({q['grade']})"),
                                ("Missing Cells", f"{q['missing_cells']} ({q['missing_pct']}%)"),
                                ("Duplicate Rows", f"{q['duplicate_rows']} ({q['duplicate_pct']}%)"),
                                ("IQR Outliers", f"{q['outlier_cells']} ({q['outlier_pct']}%)"),
                            ]:
                                with ui.card().classes("p-4 min-w-44"):
                                    ui.label(label).classes("text-xs text-slate-500 uppercase")
                                    ui.label(str(val)).classes("text-lg font-semibold mt-1")

                        with ui.card().classes("w-full p-4"):
                            ui.label("Expectation Rules").classes("font-semibold mb-2")
                            with ui.row().classes("gap-3 flex-wrap"):
                                for exp in q.get("expectations", []):
                                    ui.badge(
                                        f"{'PASS' if exp['passed'] else 'FAIL'} • {exp['rule']}",
                                        color="positive" if exp["passed"] else "negative",
                                    )

                        if q["warnings"]:
                            with ui.card().classes("w-full p-4 bg-amber-50 border border-amber-300"):
                                ui.label("Quality Warnings").classes("font-semibold text-amber-900")
                                for w in q["warnings"]:
                                    ui.label(f"• {w}").classes("text-sm text-amber-800")

                        ui.label("Snapshot Data Preview (Top 10 Rows)").classes("font-semibold mt-2")
                        ui.table(rows=state.active_df.head(10).fillna("NULL").to_dict(orient="records")).classes("w-full")

                def _on_sample() -> None:
                    state.ingest_dataframe(generate_sample_ledger_df(), "sample_financial_ledger.csv", "financial_ledger")
                    ui.notify("Sample dataset ingested as v0_raw.", type="positive")
                    render_all()

                async def _on_upload(e: events.UploadEventArguments) -> None:
                    try:
                        df = pd.read_csv(BytesIO(e.content.read()))
                        state.ingest_dataframe(df, e.name)
                        ui.notify(f"Ingested '{e.name}' ({len(df)} rows).", type="positive")
                        render_all()
                    except Exception as exc:
                        ui.notify(f"CSV upload error: {exc}", type="negative")

                def _on_switch(snap_id: str | None) -> None:
                    if snap_id and snap_id != state.active_snapshot_id:
                        state.select_snapshot(snap_id)
                        ui.notify(f"Switched to {snap_id}", type="info")
                        render_all()

            # TAB 2: VERSIONED ETL RECIPE
            with ui.tab_panel(tab_recipe):
                recipe_box = ui.column().classes("w-full gap-4")

                def render_recipe() -> None:
                    recipe_box.clear()
                    with recipe_box:
                        if state.active_df.empty:
                            ui.label("Load a snapshot first.")
                            return

                        ui.label("Queue Deterministic Transformations").classes("text-base font-semibold")
                        with ui.row().classes("gap-3 flex-wrap"):
                            ui.button("+ Drop Duplicates", on_click=lambda: _queue({"op": "drop_duplicates"}))
                            ui.button("+ Trim Strings", on_click=lambda: _queue({"op": "trim_strings"}))
                            ui.button(
                                "+ Impute Numeric (Median)",
                                on_click=lambda: _queue({"op": "impute_numeric", "strategy": "median"}),
                            )
                            ui.button(
                                "+ Impute Categorical ('Unknown')",
                                on_click=lambda: _queue({"op": "impute_categorical", "fill_value": "Unknown"}),
                            )
                            ui.button(
                                "+ Clip Outliers (1.5x IQR)",
                                on_click=lambda: _queue({"op": "clip_iqr_outliers", "multiplier": 1.5}),
                            )

                        with ui.card().classes("w-full p-4"):
                            ui.label(f"Pending Steps ({len(state.pending_steps)})").classes("font-semibold")
                            if not state.pending_steps:
                                ui.label("No steps queued.").classes("text-sm text-slate-500")
                            else:
                                for i, s in enumerate(state.pending_steps, 1):
                                    ui.label(f"{i}. {json.dumps(s)}").classes("text-sm font-mono")

                            with ui.row().classes("gap-3 mt-4 items-center"):
                                ver_input = ui.input(label="New Snapshot Tag", value="v1_clean").classes("w-48")
                                ui.button(
                                    "Commit Immutable Snapshot",
                                    icon="save",
                                    on_click=lambda: _commit(ver_input.value),
                                ).props("color=positive")
                                ui.button("Clear", icon="clear", on_click=lambda: _clear()).props("flat")

                        with ui.card().classes("w-full p-4"):
                            ui.label("Snapshot Recipe Lineage").classes("font-semibold")
                            lineage = state.active_meta.get("recipe", [])
                            if not lineage:
                                ui.label("Root snapshot (v0_raw).").classes("text-sm text-slate-500")
                            else:
                                for i, item in enumerate(lineage, 1):
                                    ui.label(f"{i}. [{item['op']}] {item['summary']}").classes("text-sm")

                def _queue(step: dict[str, Any]) -> None:
                    state.pending_steps.append(step)
                    render_recipe()

                def _clear() -> None:
                    state.pending_steps = []
                    render_recipe()

                def _commit(tag: str) -> None:
                    try:
                        new_id = state.commit_recipe(tag)
                        ui.notify(f"Created snapshot {new_id}", type="positive")
                        render_all()
                    except Exception as exc:
                        ui.notify(str(exc), type="negative")

            # TAB 3: DETERMINISTIC NL-TO-ANALYTICS
            with ui.tab_panel(tab_decide):
                decide_box = ui.column().classes("w-full gap-4")

                def render_decide() -> None:
                    decide_box.clear()
                    with decide_box:
                        if state.active_df.empty:
                            ui.label("Load a snapshot first.")
                            return

                        with ui.row().classes("w-full gap-3 items-end flex-wrap"):
                            q_input = ui.input(
                                label="Natural-Language Analytical Request",
                                placeholder="e.g., Top 5 amount_inr by category or average risk_score by region",
                            ).classes("flex-1 min-w-80")
                            ui.button(
                                "Execute Plan",
                                icon="play_arrow",
                                on_click=lambda: _run(q_input.value),
                            ).props("color=primary")

                        with ui.row().classes("gap-2 flex-wrap"):
                            for chip in [
                                "Top 5 amount_inr by category",
                                "Average risk_score by region",
                                "Count rows by status",
                                "Bottom 3 amount_inr by category",
                            ]:
                                ui.button(chip, on_click=lambda c=chip: _run(c)).props("outline size=sm")

                        ev = state.last_evidence
                        if ev:
                            with ui.card().classes("w-full p-5 border-l-4 border-emerald-500"):
                                ui.label("Verified Evidence Card").classes("text-xs uppercase text-emerald-700 font-bold")
                                ui.label(ev["answer"]).classes("text-lg font-semibold mt-1")
                                ui.label(
                                    f"Plan: {json.dumps(ev['plan'])} • {ev.get('duration_ms', 0)} ms"
                                ).classes("text-xs text-slate-500 mt-1")

                                with ui.expansion("Reproducible Pandas Expression", icon="code").classes("w-full mt-2"):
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

                def _run(text: str) -> None:
                    if not text or not text.strip():
                        ui.notify("Enter a query first.", type="warning")
                        return
                    state.execute_query(text.strip())
                    render_decide()
                    render_audit()

            # TAB 4: AUDIT TRAIL & EXPORT
            with ui.tab_panel(tab_audit):
                audit_box = ui.column().classes("w-full gap-4")

                def render_audit() -> None:
                    audit_box.clear()
                    with audit_box:
                        with ui.row().classes("gap-3 items-center"):
                            ui.button(
                                "Generate Evaluation Report",
                                icon="description",
                                on_click=lambda: _gen(),
                            ).props("color=primary")

                            if state.last_report_md:
                                ui.button(
                                    "Download Markdown (.md)",
                                    icon="download",
                                    on_click=lambda: ui.download(
                                        state.last_report_md.encode("utf-8"),
                                        filename=f"dataaudit_report_{state.active_snapshot_id or 'session'}.md",
                                    ),
                                ).props("color=secondary")

                        if state.last_report_md:
                            with ui.card().classes("w-full p-4"):
                                ui.markdown(state.last_report_md)

                        ui.label("SQLite WAL Audit Events").classes("font-semibold mt-2")
                        rows = [
                            {
                                "time": r["created_at"][:19],
                                "event": r["event_type"],
                                "snapshot": r["snapshot_id"] or "-",
                                "ms": r["duration_ms"] or "-",
                                "details": json.dumps(r["details"]),
                            }
                            for r in db.list_audit_events(limit=25)
                        ]
                        ui.table(rows=rows).classes("w-full")

                def _gen() -> None:
                    state.build_markdown_report()
                    ui.notify("Audit report ready.", type="positive")
                    render_audit()

            render_all()


env_port = os.getenv("VERILEDGER_PORT")
chosen_port = int(env_port) if env_port else _find_available_port(start_port=8090)
ui.run(title=APP_TITLE, port=chosen_port, reload=False)