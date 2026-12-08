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

-- 领退料与追批：工单台粉账（原粉批次 + 退回混粉批次）
CREATE TABLE IF NOT EXISTS powder_lots (
    lot_id TEXT PRIMARY KEY,
    lot_type TEXT NOT NULL,              -- raw=原粉批次, mixed=退回混粉
    initial_weight INTEGER NOT NULL,
    available_weight INTEGER NOT NULL,
    status TEXT NOT NULL,                -- active / deactivated
    sources_json TEXT NOT NULL,          -- 原粉为 []；混粉为成分批号->毫克
    origin_return_id TEXT,
    deactivated_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS powder_orders (
    order_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    status TEXT NOT NULL,                -- in_transit / received
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS powder_order_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    lot_id TEXT NOT NULL,
    lot_type TEXT NOT NULL,
    dispatch_weight INTEGER NOT NULL,
    received_weight INTEGER NOT NULL DEFAULT 0,
    sources_json TEXT NOT NULL,          -- 本行实物的成分批号->毫克
    status TEXT NOT NULL,                -- in_transit / received
    dispatched_at TEXT NOT NULL,
    received_at TEXT,
    UNIQUE(order_id, lot_id)
);

CREATE TABLE IF NOT EXISTS powder_returns (
    return_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    lot_id TEXT,                         -- 原粉退回时的来源批号
    lot_type TEXT NOT NULL,              -- raw / mixed
    weight INTEGER NOT NULL,
    sources_json TEXT NOT NULL,
    status TEXT NOT NULL,                -- in_transit / received
    device_created_at TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    received_at TEXT,
    new_lot_id TEXT
);

CREATE TABLE IF NOT EXISTS powder_deactivations (
    batch_id TEXT PRIMARY KEY,
    reason TEXT,
    deactivated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS powder_device_acks (
    batch_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    acked_at TEXT NOT NULL,
    pre_notice_press_ids_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (batch_id, device_id)
);

CREATE TABLE IF NOT EXISTS powder_usage_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_press_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    press_id TEXT NOT NULL,
    cloth_id TEXT NOT NULL,
    batch_id TEXT,
    occurred_at TEXT NOT NULL,
    usage_weight INTEGER NOT NULL,
    composition_json TEXT NOT NULL,
    cells_json TEXT NOT NULL,
    received_at TEXT NOT NULL,
    UNIQUE(device_id, press_id)
);

CREATE TABLE IF NOT EXISTS powder_request_log (
    request_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, request_id)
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

-- 领退料与追批：设备本机粉账
CREATE TABLE IF NOT EXISTS powder_inventory (
    lot_id TEXT NOT NULL,                -- 来源批号（原粉批号或混粉批号）
    lot_type TEXT NOT NULL,              -- raw / mixed
    remaining_weight INTEGER NOT NULL,
    sources_json TEXT NOT NULL,          -- 成分批号->毫克（原粉为仅自身）
    order_id TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (lot_id, order_id)
);

CREATE TABLE IF NOT EXISTS powder_orders_local (
    order_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,                -- in_transit / received
    lines_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    received_at TEXT
);

CREATE TABLE IF NOT EXISTS mixing_tank_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE,
    kind TEXT NOT NULL,                  -- load / use / return / clear
    weight INTEGER NOT NULL,
    sources_before_json TEXT NOT NULL,
    sources_after_json TEXT NOT NULL,
    ref_id TEXT,                         -- press_id / return_id
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS powder_returns_local (
    return_id TEXT PRIMARY KEY,
    lot_id TEXT,
    lot_type TEXT NOT NULL,              -- raw / mixed / tank
    weight INTEGER NOT NULL,
    sources_json TEXT NOT NULL,
    status TEXT NOT NULL,                -- in_transit / received / rejected
    created_at TEXT NOT NULL,
    received_at TEXT
);

CREATE TABLE IF NOT EXISTS powder_notices (
    batch_id TEXT PRIMARY KEY,
    reason TEXT,
    noticed_at TEXT NOT NULL,            -- 本机实际收到（确认）通知的时间
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS powder_usage (
    press_id TEXT PRIMARY KEY,
    cloth_id TEXT NOT NULL,
    batch_id TEXT,
    usage_weight INTEGER NOT NULL,
    composition_json TEXT NOT NULL,
    cells_json TEXT NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS powder_request_log (
    request_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, request_id)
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
        if role == "device":
            # 旧版设备库的压痕表没有内容哈希列；幂等追加上线领退料能力所需列。
            existing = {r["name"] for r in conn.execute("PRAGMA table_info(press_events)")}
            if "content_hash" not in existing:
                conn.execute("ALTER TABLE press_events ADD COLUMN content_hash TEXT")
        conn.commit()
    finally:
        conn.close()


def begin_immediate(conn: sqlite3.Connection) -> None:
    """Open a write transaction immediately so concurrent mutations serialize.

    SQLite's default deferred locking would only take the write lock at the
    first DML statement; ``BEGIN IMMEDIATE`` takes it up front, which makes the
    press-vs-deactivation/load/return interleaving equivalent to one complete
    total ordering.  Callers must still commit/roll back via the connection's
    context manager.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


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
