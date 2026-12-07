"""SQLite persistence for the work-order table and each processing device."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

SCHEMA_WORKORDER = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    template_json TEXT NOT NULL,
    layer_thickness INTEGER NOT NULL,
    orientations_json TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS patterns (
    pattern_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    cells_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cloths (
    cloth_id TEXT PRIMARY KEY,
    pattern_id TEXT,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    status TEXT NOT NULL,
    target_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    delivered_at TEXT,
    delivered_snapshot_json TEXT
);

CREATE TABLE IF NOT EXISTS cloth_target_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cloth_id TEXT NOT NULL,
    pattern_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    target_json TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(cloth_id, version)
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    pattern_id TEXT NOT NULL,
    group_name TEXT,
    assigned_device_id TEXT,
    status TEXT NOT NULL,
    cloth_ids_json TEXT NOT NULL,
    remaining_layers INTEGER NOT NULL DEFAULT 2,
    created_at TEXT NOT NULL,
    claimed_at TEXT,
    claim_snapshot_json TEXT,
    reschedule_of TEXT
);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    batch_id TEXT,
    from_device_id TEXT NOT NULL,
    to_device_id TEXT NOT NULL,
    status TEXT NOT NULL,
    manifest_hash TEXT,
    manifest_json TEXT,
    sealed_at TEXT,
    handed_at TEXT,
    received_at TEXT,
    verified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoff_receipts (
    receipt_id TEXT PRIMARY KEY,
    handoff_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT,
    late INTEGER NOT NULL DEFAULT 0,
    arrived_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qc_corrections (
    correction_id TEXT NOT NULL,
    cloth_id TEXT NOT NULL,
    x INTEGER NOT NULL,
    y INTEGER NOT NULL,
    delta INTEGER NOT NULL,
    old_value INTEGER,
    new_value INTEGER,
    press_id TEXT,
    reason TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'workorder-qc',
    created_at TEXT NOT NULL,
    PRIMARY KEY (correction_id, x, y)
);

CREATE TABLE IF NOT EXISTS waste_reports (
    waste_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    batch_id TEXT,
    device_id TEXT NOT NULL,
    locations_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    related_press_id TEXT,
    severity TEXT NOT NULL DEFAULT 'waste',
    created_at TEXT NOT NULL,
    reported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    target_version INTEGER NOT NULL,
    target_snapshot_json TEXT NOT NULL,
    actual_snapshot_json TEXT NOT NULL,
    deviation_json TEXT NOT NULL,
    press_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    role TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    action TEXT NOT NULL,
    detail_json TEXT
);
"""

SCHEMA_DEVICE = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS templates (
    template_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    cells_json TEXT NOT NULL,
    layer_thickness INTEGER NOT NULL,
    orientations_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claimed_batches (
    batch_id TEXT PRIMARY KEY,
    workorder_base_url TEXT,
    pattern_json TEXT NOT NULL,
    batch_json TEXT NOT NULL,
    cloth_ids_json TEXT NOT NULL,
    status TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cloth_tasks (
    cloth_id TEXT PRIMARY KEY,
    batch_id TEXT,
    pattern_id TEXT,
    pattern_name TEXT,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    target_cells_json TEXT NOT NULL,
    target_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS seals (
    seal_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    batch_id TEXT,
    manifest_hash TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    note TEXT,
    sealed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS press_events (
    press_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    batch_id TEXT,
    template_id TEXT NOT NULL,
    orientation INTEGER NOT NULL,
    face TEXT NOT NULL,
    mirror INTEGER NOT NULL DEFAULT 0,
    origin_x INTEGER NOT NULL,
    origin_y INTEGER NOT NULL,
    layer_thickness INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS press_layers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    press_id TEXT NOT NULL,
    cloth_id TEXT NOT NULL,
    x INTEGER NOT NULL,
    y INTEGER NOT NULL,
    raw_x INTEGER NOT NULL,
    raw_y INTEGER NOT NULL,
    thickness INTEGER NOT NULL,
    FOREIGN KEY(press_id) REFERENCES press_events(press_id)
);

CREATE TABLE IF NOT EXISTS inbound_handoffs (
    handoff_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    from_device_id TEXT NOT NULL,
    to_device_id TEXT NOT NULL,
    manifest_hash TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    status TEXT NOT NULL,
    received_at TEXT,
    verified_at TEXT
);

CREATE TABLE IF NOT EXISTS inbound_layers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id TEXT NOT NULL,
    cloth_id TEXT NOT NULL,
    source_press_id TEXT,
    x INTEGER NOT NULL,
    y INTEGER NOT NULL,
    thickness INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS waste_pieces (
    waste_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    batch_id TEXT,
    locations_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    related_press_id TEXT,
    severity TEXT NOT NULL DEFAULT 'waste',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qc_corrections (
    correction_id TEXT NOT NULL,
    cloth_id TEXT NOT NULL,
    x INTEGER NOT NULL,
    y INTEGER NOT NULL,
    delta INTEGER NOT NULL,
    old_value INTEGER,
    new_value INTEGER,
    press_id TEXT,
    reason TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'device-qc',
    created_at TEXT NOT NULL,
    PRIMARY KEY (correction_id, x, y)
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    target_version INTEGER NOT NULL,
    target_snapshot_json TEXT NOT NULL,
    actual_snapshot_json TEXT NOT NULL,
    deviation_json TEXT NOT NULL,
    press_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    synced_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    role TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    action TEXT NOT NULL,
    detail_json TEXT
);
"""


class ManagedConnection(sqlite3.Connection):
    """Connection whose ``with`` block closes the handle and commits/rolls back."""

    def __enter__(self) -> "ManagedConnection":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: Any) -> None:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()


def connect(db_path: str | Path) -> ManagedConnection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path), timeout=15, check_same_thread=False, factory=ManagedConnection
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_db(db_path: str | Path, role: str) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_WORKORDER if role == "workorder" else SCHEMA_DEVICE)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES('schema_role',?)",
            (role,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES('created_at',datetime('now'))"
        )
        conn.commit()
    finally:
        conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def audit(
    conn: sqlite3.Connection,
    role: str,
    entity_type: str,
    entity_id: str | None,
    action: str,
    detail: dict[str, Any] | None = None,
    at: str | None = None,
) -> None:
    from .timeutil import now_iso
    import json

    conn.execute(
        "INSERT INTO audit_events(at,role,entity_type,entity_id,action,detail_json) "
        "VALUES(?,?,?,?,?,?)",
        (at or now_iso(), role, entity_type, entity_id, action,
         json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
    )
