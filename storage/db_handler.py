from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd


class VeriLedgerDB:
    """SQLite WAL storage layer for immutable dataset snapshots and audit logs."""

    def __init__(self, db_path: str | Path = "storage/veriledger.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    dataset_group TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    parent_snapshot_id TEXT,
                    source_filename TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    col_count INTEGER NOT NULL,
                    trust_score REAL,
                    recipe_json TEXT NOT NULL,
                    schema_json TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (parent_snapshot_id) REFERENCES snapshots(snapshot_id)
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id TEXT PRIMARY KEY,
                    snapshot_id TEXT,
                    event_type TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    duration_ms REAL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (snapshot_id) REFERENCES snapshots(snapshot_id)
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_group
                    ON snapshots(dataset_group, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_audit_snapshot
                    ON audit_events(snapshot_id, created_at DESC);
                """
            )

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def create_snapshot(
        self,
        df: pd.DataFrame,
        dataset_group: str,
        version_label: str,
        source_filename: str,
        parent_snapshot_id: str | None = None,
        trust_score: float | None = None,
        recipe_steps: list[dict[str, Any]] | None = None,
    ) -> str:
        """Persist an immutable dataset snapshot and log its creation."""
        snapshot_id = f"snap_{uuid.uuid4().hex[:10]}"
        created_at = self._now_iso()
        schema_info = {col: str(dtype) for col, dtype in df.dtypes.items()}
        recipe_payload = recipe_steps if recipe_steps is not None else []
        data_payload = df.to_json(orient="records", date_format="iso")

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    snapshot_id, dataset_group, version_label, parent_snapshot_id,
                    source_filename, row_count, col_count, trust_score,
                    recipe_json, schema_json, data_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    dataset_group,
                    version_label,
                    parent_snapshot_id,
                    source_filename,
                    int(len(df)),
                    int(len(df.columns)),
                    trust_score,
                    json.dumps(recipe_payload),
                    json.dumps(schema_info),
                    data_payload,
                    created_at,
                ),
            )

        self.log_event(
            event_type="SNAPSHOT_CREATED",
            snapshot_id=snapshot_id,
            details={
                "dataset_group": dataset_group,
                "version_label": version_label,
                "parent_snapshot_id": parent_snapshot_id,
                "rows": int(len(df)),
                "cols": int(len(df.columns)),
                "trust_score": trust_score,
            },
        )
        return snapshot_id

    def load_snapshot_df(self, snapshot_id: str) -> pd.DataFrame:
        """Reconstruct a DataFrame from a stored immutable snapshot."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Snapshot not found: {snapshot_id}")
        return pd.read_json(row["data_json"], orient="records")

    def get_snapshot_meta(self, snapshot_id: str) -> dict[str, Any]:
        """Return snapshot metadata without loading the full row payload."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT snapshot_id, dataset_group, version_label, parent_snapshot_id,
                       source_filename, row_count, col_count, trust_score,
                       recipe_json, schema_json, created_at
                FROM snapshots
                WHERE snapshot_id = ?
                """,
                (snapshot_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Snapshot not found: {snapshot_id}")
        item = dict(row)
        item["recipe"] = json.loads(item.pop("recipe_json"))
        item["schema"] = json.loads(item.pop("schema_json"))
        return item

    def list_snapshots(self, dataset_group: str | None = None) -> list[dict[str, Any]]:
        """List snapshots ordered newest first, optionally filtered by dataset group."""
        query = """
            SELECT snapshot_id, dataset_group, version_label, parent_snapshot_id,
                   source_filename, row_count, col_count, trust_score, created_at
            FROM snapshots
        """
        params: list[Any] = []
        if dataset_group:
            query += " WHERE dataset_group = ?"
            params.append(dataset_group)
        query += " ORDER BY created_at DESC"

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def log_event(
        self,
        event_type: str,
        details: dict[str, Any],
        snapshot_id: str | None = None,
        duration_ms: float | None = None,
    ) -> str:
        """Append an auditable event to the SQLite ledger."""
        event_id = f"evt_{uuid.uuid4().hex[:10]}"
        created_at = self._now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_events (
                    event_id, snapshot_id, event_type, details_json, duration_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    snapshot_id,
                    event_type,
                    json.dumps(details),
                    duration_ms,
                    created_at,
                ),
            )
        return event_id

    def list_audit_events(
        self, snapshot_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Retrieve recent audit events for panel inspection or report export."""
        query = """
            SELECT event_id, snapshot_id, event_type, details_json, duration_ms, created_at
            FROM audit_events
        """
        params: list[Any] = []
        if snapshot_id:
            query += " WHERE snapshot_id = ?"
            params.append(snapshot_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            entry = dict(r)
            entry["details"] = json.loads(entry.pop("details_json"))
            results.append(entry)
        return results