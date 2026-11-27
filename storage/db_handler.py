from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any

import pandas as pd


class VeriLedgerDB:
    """Immutable snapshot store and audit event ledger backed by SQLite WAL."""

    def __init__(self, db_path: str = "storage/veriledger.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    dataset_group TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    source_filename TEXT NOT NULL,
                    parent_snapshot_id TEXT,
                    row_count INTEGER NOT NULL,
                    col_count INTEGER NOT NULL,
                    trust_score REAL NOT NULL,
                    recipe_json TEXT NOT NULL,
                    schema_json TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_created
                    ON snapshots(created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_snapshots_group
                    ON snapshots(dataset_group, created_at DESC);

                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    snapshot_id TEXT,
                    details_json TEXT NOT NULL,
                    duration_ms REAL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_audit_created
                    ON audit_events(created_at DESC);
                """
            )

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def create_snapshot(
        self,
        df: pd.DataFrame,
        dataset_group: str,
        version_label: str,
        source_filename: str,
        parent_snapshot_id: str | None,
        trust_score: float,
        recipe_steps: list[dict[str, Any]],
    ) -> str:
        snapshot_id = f"snap_{uuid.uuid4().hex[:10]}"
        schema_map = {str(col): str(dtype) for col, dtype in df.dtypes.items()}
        data_json = df.to_json(orient="records", date_format="iso")

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    snapshot_id, dataset_group, version_label, source_filename,
                    parent_snapshot_id, row_count, col_count, trust_score,
                    recipe_json, schema_json, data_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    dataset_group,
                    version_label,
                    source_filename,
                    parent_snapshot_id,
                    int(len(df)),
                    int(len(df.columns)),
                    float(trust_score),
                    json.dumps(recipe_steps),
                    json.dumps(schema_map),
                    data_json,
                    self._utc_now(),
                ),
            )
        return snapshot_id

    def list_snapshots(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT snapshot_id, dataset_group, version_label, source_filename,
                       parent_snapshot_id, row_count, col_count, trust_score, created_at
                FROM snapshots
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_snapshot_meta(self, snapshot_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT snapshot_id, dataset_group, version_label, source_filename,
                       parent_snapshot_id, row_count, col_count, trust_score,
                       recipe_json, schema_json, created_at
                FROM snapshots
                WHERE snapshot_id = ?
                """,
                (snapshot_id,),
            ).fetchone()
        if not row:
            raise KeyError(f"Snapshot '{snapshot_id}' not found.")
        meta = dict(row)
        meta["recipe"] = json.loads(meta.pop("recipe_json"))
        meta["schema"] = json.loads(meta.pop("schema_json"))
        return meta

    def load_snapshot_df(self, snapshot_id: str) -> pd.DataFrame:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data_json, schema_json FROM snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
        if not row:
            raise KeyError(f"Snapshot '{snapshot_id}' not found.")
        schema_map = json.loads(row["schema_json"])
        if not schema_map:
            return pd.DataFrame()
        df = pd.read_json(StringIO(row["data_json"]), orient="records")
        for col in schema_map:
            if col not in df.columns:
                df[col] = pd.NA
        return df[list(schema_map.keys())]

    def log_event(
        self,
        event_type: str,
        snapshot_id: str | None = None,
        details: dict[str, Any] | None = None,
        duration_ms: float | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_events (event_type, snapshot_id, details_json, duration_ms, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    snapshot_id,
                    json.dumps(details or {}),
                    round(float(duration_ms), 2) if duration_ms is not None else None,
                    self._utc_now(),
                ),
            )

    def list_audit_events(
        self, snapshot_id: str | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if snapshot_id:
                rows = conn.execute(
                    """
                    SELECT event_id, event_type, snapshot_id, details_json, duration_ms, created_at
                    FROM audit_events
                    WHERE snapshot_id = ?
                    ORDER BY event_id DESC
                    LIMIT ?
                    """,
                    (snapshot_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT event_id, event_type, snapshot_id, details_json, duration_ms, created_at
                    FROM audit_events
                    ORDER BY event_id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        results = []
        for r in rows:
            item = dict(r)
            item["details"] = json.loads(item.pop("details_json"))
            results.append(item)
        return results