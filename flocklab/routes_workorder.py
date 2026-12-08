"""Routes for the independent work-order table process."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .coords import analyze_feasibility, manifest_hash, target_map
from .db import audit, connect
from .quality import actual_map_from_cells, build_deviation, snapshot_actual_rows
from .routes_cutting import route_cutting_workorder
from .routes_frame import route_frame_workorder
from .routes_powder_workorder import route_powder_workorder
from .timeutil import now_iso, short_id
from .web import ApiError


def loads(value: Any, default: Any = None) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def bad(status: int, code: str, message: str, details: Any = None) -> ApiError:
    return ApiError(status, code, message, details)


def pattern_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "pattern_id": row["pattern_id"],
        "name": row["name"],
        "width": row["width"],
        "height": row["height"],
        "cells": loads(row["cells_json"], []),
        "version": row["version"],
        "created_at": row["created_at"],
    }


def cloth_target(conn: sqlite3.Connection, cloth: sqlite3.Row) -> dict[str, Any]:
    pattern = conn.execute(
        "SELECT * FROM patterns WHERE pattern_id=?", (cloth["pattern_id"],)
    ).fetchone()
    if pattern is None:
        raise bad(409, "PATTERN_MISSING", f"cloth {cloth['cloth_id']} has no pattern")
    return pattern_dict(pattern)


def batch_detail(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    batch = dict(row)
    batch["cloth_ids"] = loads(row["cloth_ids_json"], [])
    pattern = conn.execute("SELECT * FROM patterns WHERE pattern_id=?", (row["pattern_id"],)).fetchone()
    batch["pattern"] = pattern_dict(pattern) if pattern else None
    cloths = []
    for cid in batch["cloth_ids"]:
        cloth = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
        if cloth:
            item = dict(cloth)
            item["target"] = cloth_target(conn, cloth)
            cloths.append(item)
    batch["cloths"] = cloths
    return batch


def route_workorder(h: Any, method: str, path: str, query: dict[str, list[str]], body: Any) -> Any:
    db_path = h.server.db_path
    parts = [p for p in path.split("/") if p]
    now = now_iso()

    if path == "/api/state" and method == "GET":
        with connect(db_path) as conn:
            counts = {
                table: conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
                for table in ("devices", "patterns", "cloths", "batches", "handoffs",
                              "handoff_receipts", "qc_corrections", "waste_reports", "deliveries",
                              "powder_lots", "powder_orders", "powder_order_lines",
                              "powder_returns", "powder_deactivations", "powder_device_acks",
                              "powder_usage_reports",
                              "cut_cloths", "cut_retests", "cut_cell_thickness", "cut_plans",
                              "cut_confirm_log", "cut_events", "cut_taken_cells",
                              "cut_boards", "cut_board_cells", "cut_shipments",
                              "fb_shift", "fb_frames", "fb_downtime",
                              "fb_downtime_changes", "fb_bookings", "fb_plans",
                              "fb_ops", "fb_request_log", "fb_events")
            }
        return {"role": "workorder", "db": str(db_path), "counts": counts, "time": now}

    powder_result = route_powder_workorder(h, method, path, query, body)
    if powder_result is not None:
        return powder_result

    cutting_result = route_cutting_workorder(h, method, path, query, body)
    if cutting_result is not None:
        return cutting_result

    frame_result = route_frame_workorder(h, method, path, query, body)
    if frame_result is not None:
        return frame_result

    if path == "/api/devices/register" and method == "POST":
        required = ["device_id", "name", "base_url", "template", "layer_thickness", "orientations"]
        missing = [k for k in required if k not in body]
        if missing:
            raise bad(400, "MISSING_FIELDS", f"missing {missing}")
        with connect(db_path) as conn:
            conn.execute(
                """INSERT INTO devices(device_id,name,base_url,template_json,layer_thickness,
                   orientations_json,registered_at,last_seen_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(device_id) DO UPDATE SET name=excluded.name,
                     base_url=excluded.base_url,template_json=excluded.template_json,
                     layer_thickness=excluded.layer_thickness,
                     orientations_json=excluded.orientations_json,last_seen_at=excluded.last_seen_at""",
                (body["device_id"], body["name"], body["base_url"],
                 json.dumps(body["template"], ensure_ascii=False),
                 int(body["layer_thickness"]),
                 json.dumps(body["orientations"]), now, now),
            )
            audit(conn, "workorder", "device", body["device_id"], "register", body, now)
            conn.commit()
        return {"ok": True, "device_id": body["device_id"], "registered_at": now}

    if path == "/api/devices" and method == "GET":
        with connect(db_path) as conn:
            rows = conn.execute("SELECT * FROM devices ORDER BY device_id").fetchall()
            return [
                {
                    "device_id": r["device_id"], "name": r["name"], "base_url": r["base_url"],
                    "template": loads(r["template_json"], {}),
                    "layer_thickness": r["layer_thickness"],
                    "orientations": loads(r["orientations_json"], []),
                    "registered_at": r["registered_at"],
                    "last_seen_at": r["last_seen_at"],
                } for r in rows
            ]

    if path == "/api/patterns" and method == "POST":
        pid = body.get("pattern_id") or short_id("PAT")
        name = body.get("name", pid)
        width, height = int(body["width"]), int(body["height"])
        cells = body.get("cells") or []
        target_map(cells, width, height)  # validates bounds and grid
        with connect(db_path) as conn:
            conn.execute(
                """INSERT INTO patterns(pattern_id,name,width,height,cells_json,version,created_at)
                   VALUES(?,?,?,?,?,1,?)
                   ON CONFLICT(pattern_id) DO UPDATE SET name=excluded.name,width=excluded.width,
                     height=excluded.height,cells_json=excluded.cells_json""",
                (pid, name, width, height, json.dumps(cells, ensure_ascii=False), now),
            )
            audit(conn, "workorder", "pattern", pid, "create", {"cells": len(cells)}, now)
            conn.commit()
            row = conn.execute("SELECT * FROM patterns WHERE pattern_id=?", (pid,)).fetchone()
        return pattern_dict(row)

    if path == "/api/patterns" and method == "GET":
        with connect(db_path) as conn:
            return [pattern_dict(r) for r in conn.execute("SELECT * FROM patterns ORDER BY created_at")]

    if len(parts) == 3 and parts[0] == "api" and parts[1] == "patterns" and method == "GET":
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM patterns WHERE pattern_id=?", (parts[2],)).fetchone()
            if not row:
                raise bad(404, "PATTERN_NOT_FOUND", parts[2])
            return pattern_dict(row)

    if path == "/api/cloths" and method == "POST":
        cid = body.get("cloth_id") or short_id("CL")
        pid = body.get("pattern_id")
        with connect(db_path) as conn:
            pattern = conn.execute("SELECT * FROM patterns WHERE pattern_id=?", (pid,)).fetchone()
            if not pattern:
                raise bad(404, "PATTERN_NOT_FOUND", pid)
            existing = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
            if existing:
                return dict(existing)
            conn.execute(
                """INSERT INTO cloths(cloth_id,pattern_id,width,height,status,target_version,created_at,updated_at)
                   VALUES(?,?,?,?, 'created',1,?,?)""",
                (cid, pid, pattern["width"], pattern["height"], now, now),
            )
            conn.execute(
                """INSERT OR IGNORE INTO cloth_target_versions(cloth_id,pattern_id,version,target_json,reason,created_at)
                   VALUES(?,?,1,?,'initial',?)""",
                (cid, pid, pattern["cells_json"], now),
            )
            audit(conn, "workorder", "cloth", cid, "create", {"pattern_id": pid}, now)
            conn.commit()
            row = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
            result = dict(row)
            result["target"] = cloth_target(conn, row)
        return result

    if path == "/api/cloths" and method == "GET":
        with connect(db_path) as conn:
            rows = conn.execute("SELECT * FROM cloths ORDER BY created_at").fetchall()
            result = []
            for r in rows:
                item = dict(r)
                item["target"] = cloth_target(conn, r)
                result.append(item)
            return result

    if len(parts) == 3 and parts[0] == "api" and parts[1] == "cloths" and method == "GET":
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (parts[2],)).fetchone()
            if not row:
                raise bad(404, "CLOTH_NOT_FOUND", parts[2])
            result = dict(row)
            result["target"] = cloth_target(conn, row)
            return result

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "cloths" and parts[3] == "retarget" and method == "POST":
        cid = parts[2]
        new_pid = body.get("pattern_id")
        reason = body.get("reason", "WIP remainder retarget")
        with connect(db_path) as conn:
            cloth = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
            if not cloth:
                raise bad(404, "CLOTH_NOT_FOUND", cid)
            if cloth["status"] == "delivered":
                raise bad(409, "DELIVERED_VERSION_LOCKED",
                          f"已确认交付的 {cid} 保持原交付版本，不能改作新目标，也不能借用其余料")
            if cloth["status"] == "waste":
                raise bad(409, "WASTE_CLOTH_LOCKED", f"{cid} 已判废，不能重定目标")
            pattern = conn.execute("SELECT * FROM patterns WHERE pattern_id=?", (new_pid,)).fetchone()
            if not pattern:
                raise bad(404, "PATTERN_NOT_FOUND", new_pid)
            version = int(cloth["target_version"]) + 1
            conn.execute(
                """INSERT INTO cloth_target_versions(cloth_id,pattern_id,version,target_json,reason,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (cid, new_pid, version, pattern["cells_json"], reason, now),
            )
            conn.execute(
                "UPDATE cloths SET pattern_id=?,target_version=?,status='in_production',updated_at=? WHERE cloth_id=?",
                (new_pid, version, now, cid),
            )
            audit(conn, "workorder", "cloth", cid, "retarget",
                  {"from_pattern": cloth["pattern_id"], "to_pattern": new_pid, "version": version, "reason": reason}, now)
            conn.commit()
            return {"ok": True, "cloth_id": cid, "target_version": version,
                    "target": pattern_dict(pattern), "reason": reason}

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "cloths" and parts[3] == "deviation" and method == "GET":
        cid = parts[2]
        with connect(db_path) as conn:
            cloth = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
            if not cloth:
                raise bad(404, "CLOTH_NOT_FOUND", cid)
            if not cloth["delivered_snapshot_json"]:
                raise bad(409, "NOT_DELIVERED", f"{cid} 尚未确认交付，没有原交付版本")
            delivered = loads(cloth["delivered_snapshot_json"], {})
            corrections = conn.execute(
                "SELECT * FROM qc_corrections WHERE cloth_id=? ORDER BY created_at, correction_id, x, y",
                (cid,),
            ).fetchall()
            latest_actual = actual_map_from_cells(delivered.get("actual_cells", []))
            correction_rows = []
            for r in corrections:
                latest_actual[(r["x"], r["y"])] = latest_actual.get((r["x"], r["y"]), 0) + int(r["delta"])
                correction_rows.append(dict(r))
            target_snapshot = delivered.get("target_snapshot", {})
            latest_deviation = build_deviation(
                int(target_snapshot.get("width", cloth["width"])),
                int(target_snapshot.get("height", cloth["height"])),
                target_snapshot.get("cells", []),
                latest_actual,
            )
            return {
                "cloth_id": cid,
                "status": cloth["status"],
                "delivered_version": cloth["target_version"],
                "delivered_at": cloth["delivered_at"],
                "delivered": {
                    "delivery_id": delivered.get("delivery_id"),
                    "device_id": delivered.get("device_id"),
                    "target_snapshot": target_snapshot,
                    "actual_cells": delivered.get("actual_cells", []),
                    "deviation": delivered.get("deviation"),
                },
                "latest": {
                    "actual_cells": snapshot_actual_rows(latest_actual),
                    "deviation": latest_deviation,
                },
                "qc_corrections": correction_rows,
                "rule": "交付版本不可变；后到 QC 订正只进入 latest 偏差，不新增压层",
            }

    if path == "/api/batches" and method == "POST":
        bid = body.get("batch_id") or short_id("B")
        pid = body["pattern_id"]
        cloth_ids = body.get("cloth_ids") or []
        with connect(db_path) as conn:
            if not conn.execute("SELECT 1 FROM patterns WHERE pattern_id=?", (pid,)).fetchone():
                raise bad(404, "PATTERN_NOT_FOUND", pid)
            for cid in cloth_ids:
                if not conn.execute("SELECT 1 FROM cloths WHERE cloth_id=?", (cid,)).fetchone():
                    raise bad(404, "CLOTH_NOT_FOUND", cid)
            conn.execute(
                """INSERT INTO batches(batch_id,pattern_id,group_name,assigned_device_id,status,
                   cloth_ids_json,remaining_layers,created_at)
                   VALUES(?,?,?,?,'assigned',?,?,?)""",
                (bid, pid, body.get("group_name", ""), body.get("assigned_device_id"),
                 json.dumps(cloth_ids), int(body.get("remaining_layers", 2)), now),
            )
            conn.executemany(
                "UPDATE cloths SET status='assigned',updated_at=? WHERE cloth_id=? AND status='created'",
                [(now, cid) for cid in cloth_ids],
            )
            audit(conn, "workorder", "batch", bid, "create",
                  {"assigned_device_id": body.get("assigned_device_id"), "cloth_ids": cloth_ids}, now)
            conn.commit()
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (bid,)).fetchone()
            return batch_detail(conn, row)

    if path == "/api/batches" and method == "GET":
        with connect(db_path) as conn:
            return [batch_detail(conn, r) for r in conn.execute("SELECT * FROM batches ORDER BY created_at")]

    if len(parts) == 3 and parts[0] == "api" and parts[1] == "batches" and method == "GET":
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (parts[2],)).fetchone()
            if not row:
                raise bad(404, "BATCH_NOT_FOUND", parts[2])
            return batch_detail(conn, row)

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "batches" and parts[3] == "mark-claimed" and method == "POST":
        bid = parts[2]
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (bid,)).fetchone()
            if not row:
                raise bad(404, "BATCH_NOT_FOUND", bid)
            if row["status"] not in ("claimed", "executing"):
                conn.execute(
                    "UPDATE batches SET status='claimed',claimed_at=COALESCE(claimed_at,?) WHERE batch_id=?",
                    (now, bid),
                )
            audit(conn, "workorder", "batch", bid, "device_claimed", body, now)
            conn.commit()
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (bid,)).fetchone()
            return batch_detail(conn, row)

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "batches" and parts[3] == "reschedule" and method == "POST":
        bid = parts[2]
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (bid,)).fetchone()
            if not row:
                raise bad(404, "BATCH_NOT_FOUND", bid)
            if row["status"] in ("claimed", "executing", "sealed", "handoff", "delivered", "completed"):
                raise bad(
                    409, "CLAIMED_BATCH_IMMUTABLE",
                    f"批次 {bid} 已被设备领取并产生实际压痕/废片/交接；重排不能覆盖这些记录",
                    {"status": row["status"], "batch_id": bid},
                )
            conn.execute(
                "UPDATE batches SET assigned_device_id=?,status='assigned',reschedule_of=? WHERE batch_id=?",
                (body.get("assigned_device_id"), row["batch_id"], bid),
            )
            audit(conn, "workorder", "batch", bid, "reschedule", body, now)
            conn.commit()
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (bid,)).fetchone()
            return batch_detail(conn, row)

    if path == "/api/handoffs" and method == "POST":
        hid = body.get("handoff_id") or short_id("HO")
        manifest = body.get("manifest") or {}
        with connect(db_path) as conn:
            existing = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (hid,)).fetchone()
            if existing:
                return loads(existing["manifest_json"], {})
            cloth_id = body["cloth_id"]
            cloth = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cloth_id,)).fetchone()
            if not cloth:
                raise bad(404, "CLOTH_NOT_FOUND", cloth_id)
            if cloth["status"] == "delivered":
                raise bad(409, "DELIVERED_LOCKED", "已交付样布不能再交接")
            manifest_hash_value = body.get("manifest_hash") or manifest.get("manifest_hash") or manifest_hash(manifest)
            status = body.get("status", "handed_over")
            conn.execute(
                """INSERT INTO handoffs(handoff_id,cloth_id,batch_id,from_device_id,to_device_id,status,
                   manifest_hash,manifest_json,sealed_at,handed_at,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (hid, cloth_id, body.get("batch_id"), body["from_device_id"], body["to_device_id"],
                 status, manifest_hash_value, json.dumps(manifest, ensure_ascii=False),
                 manifest.get("sealed_at", now), now if status == "handed_over" else None, now, now),
            )
            conn.execute("UPDATE cloths SET status='sealed',updated_at=? WHERE cloth_id=?", (now, cloth_id))
            audit(conn, "workorder", "handoff", hid, "create",
                  {"cloth_id": cloth_id, "from": body["from_device_id"], "to": body["to_device_id"],
                   "hash": manifest_hash_value}, now)
            conn.commit()
            row = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (hid,)).fetchone()
            return handoff_dict(row)

    if len(parts) == 3 and parts[0] == "api" and parts[1] == "handoffs" and method == "GET":
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (parts[2],)).fetchone()
            if not row:
                raise bad(404, "HANDOFF_NOT_FOUND", parts[2])
            result = handoff_dict(row)
            result["receipts"] = [dict(r) for r in conn.execute(
                "SELECT * FROM handoff_receipts WHERE handoff_id=? ORDER BY created_at", (parts[2],))]
            return result

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "handoffs" and parts[3] == "receipts" and method == "POST":
        hid = parts[2]
        rid = body.get("receipt_id") or short_id("RCPT")
        with connect(db_path) as conn:
            if not conn.execute("SELECT 1 FROM handoffs WHERE handoff_id=?", (hid,)).fetchone():
                raise bad(404, "HANDOFF_NOT_FOUND", hid)
            conn.execute(
                """INSERT INTO handoff_receipts(receipt_id,handoff_id,kind,payload_json,late,arrived_at,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (rid, hid, body.get("kind", "takeover_receipt"),
                 json.dumps(body.get("payload", {}), ensure_ascii=False),
                 1 if body.get("late") else 0, body.get("arrived_at", now), now),
            )
            audit(conn, "workorder", "handoff_receipt", rid, "record_receipt",
                  {"handoff_id": hid, "late": bool(body.get("late"))}, now)
            conn.commit()
        return {"ok": True, "receipt_id": rid, "handoff_id": hid,
                "note": "回执只记录交接事实；目标机接收并核对原实压前不会解锁压层"}

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "handoffs" and parts[3] == "progress" and method == "POST":
        hid = parts[2]
        status = body.get("status")
        allowed = {"received_unverified", "verified", "rejected"}
        if status not in allowed:
            raise bad(400, "BAD_STATUS", f"status must be one of {allowed}")
        timestamp_column = {"received_unverified": "received_at", "verified": "verified_at"}.get(status)
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (hid,)).fetchone()
            if not row:
                raise bad(404, "HANDOFF_NOT_FOUND", hid)
            if timestamp_column:
                conn.execute(
                    f"UPDATE handoffs SET status=?,{timestamp_column}=COALESCE({timestamp_column},?),updated_at=? WHERE handoff_id=?",
                    (status, now, now, hid),
                )
            else:
                conn.execute("UPDATE handoffs SET status=?,updated_at=? WHERE handoff_id=?", (status, now, hid))
            audit(conn, "workorder", "handoff", hid, "progress", {"status": status}, now)
            conn.commit()
            row = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (hid,)).fetchone()
            return handoff_dict(row)

    if path == "/api/waste-reports" and method == "POST":
        wid = body.get("waste_id") or short_id("WASTE")
        cid = body.get("cloth_id")
        locations = body.get("locations") or []
        reason = body.get("reason")
        if not cid or not reason or not locations:
            raise bad(400, "MISSING_FIELDS", "waste_id, cloth_id, locations and reason are required")
        with connect(db_path) as conn:
            cloth = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
            if not cloth:
                raise bad(404, "CLOTH_NOT_FOUND", cid)
            if cloth["status"] == "delivered":
                raise bad(409, "DELIVERED_LOCKED", "已交付样布不能再登记为废片")
            existing = conn.execute("SELECT waste_id FROM waste_reports WHERE waste_id=?", (wid,)).fetchone()
            if not existing:
                conn.execute(
                    """INSERT INTO waste_reports(waste_id,cloth_id,batch_id,device_id,locations_json,
                       reason,related_press_id,severity,created_at,reported_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (wid, cid, body.get("batch_id"), body.get("device_id", "unknown"),
                     json.dumps(locations, ensure_ascii=False), reason,
                     body.get("related_press_id"), body.get("severity", "waste"),
                     body.get("created_at", now), now),
                )
                conn.execute("UPDATE cloths SET status='waste',updated_at=? WHERE cloth_id=?", (now, cid))
                audit(conn, "workorder", "waste_report", wid, "receive_immutable_waste",
                      {"cloth_id": cid, "locations": locations, "device_id": body.get("device_id")}, now)
                conn.commit()
            return {"ok": True, "waste_id": wid, "cloth_id": cid, "status": "waste",
                    "idempotent": bool(existing)}

    if path == "/api/qc-corrections" and method == "POST":
        cid = body.get("cloth_id")
        correction_id = body.get("correction_id") or short_id("QC")
        items = body.get("items") or body.get("corrections") or []
        reason = body.get("reason", "QC thickness correction")
        if not cid or not items:
            raise bad(400, "MISSING_FIELDS", "cloth_id and items are required")
        inserted = []
        with connect(db_path) as conn:
            if not conn.execute("SELECT 1 FROM cloths WHERE cloth_id=?", (cid,)).fetchone():
                raise bad(404, "CLOTH_NOT_FOUND", cid)
            for item in items:
                x, y = int(item["x"]), int(item["y"])
                delta = int(item["delta"]) if item.get("delta") is not None else int(item["new_value"]) - int(item["old_value"])
                try:
                    conn.execute(
                        """INSERT INTO qc_corrections(correction_id,cloth_id,x,y,delta,old_value,new_value,
                           press_id,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (correction_id, cid, x, y, delta, item.get("old_value"), item.get("new_value"),
                         item.get("press_id"), reason, body.get("source", "workorder-qc"), now),
                    )
                except sqlite3.IntegrityError as exc:
                    raise bad(409, "CORRECTION_DUPLICATE", f"correction {correction_id} at ({x},{y}) already exists") from exc
                inserted.append({"x": x, "y": y, "delta": delta})
            audit(conn, "workorder", "qc_correction", correction_id, "correct_actual_thickness",
                  {"cloth_id": cid, "items": inserted, "reason": reason}, now)
            conn.commit()
        return {"ok": True, "correction_id": correction_id, "cloth_id": cid,
                "items": inserted, "press_events_created": 0,
                "rule": "QC correction changes effective measured thickness only; it is not a new press layer"}

    if path == "/api/deliveries" and method == "POST":
        did = body.get("delivery_id") or short_id("DEL")
        cid = body["cloth_id"]
        with connect(db_path) as conn:
            cloth = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
            if not cloth:
                raise bad(404, "CLOTH_NOT_FOUND", cid)
            existing = conn.execute("SELECT * FROM deliveries WHERE delivery_id=?", (did,)).fetchone()
            if existing:
                return {"ok": True, "idempotent": True, "delivery_id": did}
            prior = conn.execute("SELECT * FROM deliveries WHERE cloth_id=? ORDER BY created_at LIMIT 1", (cid,)).fetchone()
            if prior and cloth["status"] == "delivered":
                raise bad(409, "DELIVERY_VERSION_LOCKED",
                          f"{cid} 已有确认交付版本 {prior['delivery_id']}；不能覆盖，只能追加 QC 最新偏差")
            target_snapshot = body.get("target_snapshot", {})
            actual_cells = body.get("actual_cells", [])
            deviation = body.get("deviation") or build_deviation(
                int(target_snapshot.get("width", cloth["width"])),
                int(target_snapshot.get("height", cloth["height"])),
                target_snapshot.get("cells", []),
                actual_map_from_cells(actual_cells),
            )
            snapshot = {
                "delivery_id": did,
                "device_id": body.get("device_id"),
                "target_snapshot": target_snapshot,
                "actual_cells": actual_cells,
                "deviation": deviation,
                "press_count": int(body.get("press_count", 0)),
                "delivered_at": now,
            }
            conn.execute(
                """INSERT INTO deliveries(delivery_id,cloth_id,device_id,target_version,target_snapshot_json,
                   actual_snapshot_json,deviation_json,press_count,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (did, cid, body.get("device_id"), int(body.get("target_version", cloth["target_version"])),
                 json.dumps(target_snapshot, ensure_ascii=False),
                 json.dumps(actual_cells, ensure_ascii=False),
                 json.dumps(deviation, ensure_ascii=False),
                 int(body.get("press_count", 0)), now),
            )
            conn.execute(
                "UPDATE cloths SET status='delivered',delivered_at=?,delivered_snapshot_json=?,updated_at=? WHERE cloth_id=?",
                (now, json.dumps(snapshot, ensure_ascii=False), now, cid),
            )
            audit(conn, "workorder", "delivery", did, "confirm_delivery",
                  {"cloth_id": cid, "compliant": deviation.get("compliant")}, now)
            conn.commit()
        return {"ok": True, "delivery_id": did, "cloth_id": cid, "status": "delivered",
                "deviation": deviation}

    if path == "/api/feasibility/analyze" and method == "POST":
        return workorder_feasibility(conn=None, body=body, db_path=db_path)

    if len(parts) == 3 and parts[0] == "api" and parts[1] == "cloths" and parts[2] == "feasibility" and method == "GET":
        cid = parts[2]
        body = {"cloth_id": cid, "remaining_layers": h.qint(query, "remaining_layers", 2),
                "allow_mirror": h.q(query, "allow_mirror", "false") in ("1", "true", "True"),
                "device_ids": (query.get("device_ids") or [None])[0].split(",") if query.get("device_ids") else None}
        return workorder_feasibility(conn=None, body=body, db_path=db_path)

    raise ApiError(404, "ROUTE_NOT_FOUND", f"workorder route not found: {method} {path}")


def handoff_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "handoff_id": row["handoff_id"],
        "cloth_id": row["cloth_id"],
        "batch_id": row["batch_id"],
        "from_device_id": row["from_device_id"],
        "to_device_id": row["to_device_id"],
        "status": row["status"],
        "manifest_hash": row["manifest_hash"],
        "manifest": loads(row["manifest_json"], {}),
        "sealed_at": row["sealed_at"],
        "handed_at": row["handed_at"],
        "received_at": row["received_at"],
        "verified_at": row["verified_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def workorder_feasibility(conn: Any, body: dict[str, Any], db_path: str) -> dict[str, Any]:
    cid = body.get("cloth_id")
    with connect(db_path) as db:
        cloth = db.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
        if not cloth:
            raise bad(404, "CLOTH_NOT_FOUND", cid)
        target = cloth_target(db, cloth)
        target_map_full = target_map(target["cells"], target["width"], target["height"])
        if body.get("actual") is not None:
            actual = actual_map_from_cells(body["actual"])
        elif cloth["delivered_snapshot_json"]:
            snap = loads(cloth["delivered_snapshot_json"], {})
            actual = actual_map_from_cells(snap.get("actual_cells", []))
        else:
            actual = {}
        device_ids = body.get("device_ids")
        sql = "SELECT * FROM devices"
        params: list[Any] = []
        if device_ids:
            sql += " WHERE device_id IN ({})".format(",".join("?" for _ in device_ids))
            params = list(device_ids)
        caps = []
        for r in db.execute(sql, params).fetchall():
            caps.append({
                "device_id": r["device_id"],
                "template": loads(r["template_json"], {}),
                "thickness": r["layer_thickness"],
                "orientations": loads(r["orientations_json"], []),
            })
        if not caps:
            raise bad(409, "NO_CAPABILITIES", "no registered device capabilities for feasibility")
        result = analyze_feasibility(
            width=target["width"], height=target["height"], target=target_map_full,
            actual=actual, capabilities=caps,
            remaining_layers=int(body.get("remaining_layers", 2)),
            allow_mirror=bool(body.get("allow_mirror", False)),
        )
        result["cloth_id"] = cid
        result["target"] = target
        return result
