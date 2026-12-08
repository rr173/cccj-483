"""Work-order table routes: powder dispatch/return ledger and batch tracing."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import powder as pw
from .db import audit, begin_immediate, connect
from .timeutil import now_iso, short_id
from .web import ApiError


def bad(status: int, code: str, message: str, details: Any = None) -> ApiError:
    return ApiError(status, code, message, details)


# --------------------------------------------------------------------------- #
# serializers
# --------------------------------------------------------------------------- #

def lot_dict(row: sqlite3.Row, blocked_batches: set[str] | None = None) -> dict[str, Any]:
    sources = pw.loads(row["sources_json"])
    blocked = sorted(blocked_batches or ())
    return {
        "lot_id": row["lot_id"],
        "lot_type": row["lot_type"],
        "status": row["status"],
        "initial_weight": row["initial_weight"],
        "available_weight": row["available_weight"],
        "sources": sources,
        "origin_return_id": row["origin_return_id"],
        "deactivated_at": row["deactivated_at"],
        "contains_deactivated": pw.contains_any(sources, set(blocked)) if blocked else [],
        "allocatable": row["status"] == "active"
        and row["available_weight"] > 0
        and not (blocked and pw.contains_any(sources, blocked)),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def order_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    lines = [
        {
            "lot_id": r["lot_id"],
            "lot_type": r["lot_type"],
            "dispatch_weight": r["dispatch_weight"],
            "received_weight": r["received_weight"],
            "sources": pw.loads(r["sources_json"]),
            "status": r["status"],
            "dispatched_at": r["dispatched_at"],
            "received_at": r["received_at"],
        }
        for r in conn.execute(
            "SELECT * FROM powder_order_lines WHERE order_id=? ORDER BY id", (row["order_id"],)
        )
    ]
    return {
        "order_id": row["order_id"],
        "device_id": row["device_id"],
        "status": row["status"],
        "lines": lines,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def return_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "return_id": row["return_id"],
        "device_id": row["device_id"],
        "lot_id": row["lot_id"],
        "lot_type": row["lot_type"],
        "weight": row["weight"],
        "sources": pw.loads(row["sources_json"]),
        "status": row["status"],
        "device_created_at": row["device_created_at"],
        "requested_at": row["requested_at"],
        "received_at": row["received_at"],
        "new_lot_id": row["new_lot_id"],
    }


def deactivated_set(conn: sqlite3.Connection) -> set[str]:
    return {r["batch_id"] for r in conn.execute("SELECT batch_id FROM powder_deactivations")}


def load_id_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(v) for v in parsed] if isinstance(parsed, list) else []


# --------------------------------------------------------------------------- #
# entry point — returns None when the path is not a powder route
# --------------------------------------------------------------------------- #

def route_powder_workorder(h: Any, method: str, path: str,
                           query: dict[str, list[str]], body: Any) -> Any:
    db_path = h.server.db_path
    parts = [p for p in path.split("/") if p]
    now = now_iso()

    # ---- raw/mixed lot registration --------------------------------------
    if path == "/api/powder/lots" and method == "POST":
        return register_lot(db_path, body, now)
    if path == "/api/powder/lots" and method == "GET":
        with connect(db_path) as conn:
            blocked = deactivated_set(conn)
            rows = conn.execute("SELECT * FROM powder_lots ORDER BY created_at, lot_id").fetchall()
            return [lot_dict(r, blocked) for r in rows]
    if path == "/api/powder/lots/available" and method == "GET":
        with connect(db_path) as conn:
            blocked = deactivated_set(conn)
            rows = conn.execute(
                "SELECT * FROM powder_lots WHERE available_weight>0 ORDER BY lot_type, lot_id"
            ).fetchall()
            return [lot_dict(r, blocked) for r in rows]
    if len(parts) == 4 and parts[:3] == ["api", "powder", "lots"] and method == "GET":
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM powder_lots WHERE lot_id=?", (parts[3],)).fetchone()
            if not row:
                raise bad(404, "LOT_NOT_FOUND", parts[3])
            return lot_dict(row, deactivated_set(conn))

    # ---- deactivation -----------------------------------------------------
    if path == "/api/powder/deactivations" and method == "POST":
        return deactivate_batch(db_path, body, now)
    if path == "/api/powder/deactivations" and method == "GET":
        with connect(db_path) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM powder_deactivations ORDER BY deactivated_at")]
    if (len(parts) == 5 and parts[:3] == ["api", "powder", "deactivations"]
            and parts[4] == "acks" and method == "POST"):
        return ack_deactivation(db_path, parts[3], body, now)

    # ---- dispatch / receive ----------------------------------------------
    if path == "/api/powder/dispatch" and method == "POST":
        return dispatch(db_path, body, now)
    if path == "/api/powder/orders" and method == "GET":
        with connect(db_path) as conn:
            return [order_dict(conn, r) for r in conn.execute(
                "SELECT * FROM powder_orders ORDER BY created_at")]
    if len(parts) == 4 and parts[:3] == ["api", "powder", "orders"] and method == "GET":
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM powder_orders WHERE order_id=?", (parts[3],)).fetchone()
            if not row:
                raise bad(404, "POWDER_ORDER_NOT_FOUND", parts[3])
            return order_dict(conn, row)
    if (len(parts) == 5 and parts[:3] == ["api", "powder", "orders"]
            and parts[4] == "receive" and method == "POST"):
        return receive_order(db_path, parts[3], body, now)

    # ---- returns ----------------------------------------------------------
    if path == "/api/powder/returns" and method == "POST":
        return register_return(db_path, body, now)
    if path == "/api/powder/returns" and method == "GET":
        with connect(db_path) as conn:
            rows = conn.execute("SELECT * FROM powder_returns ORDER BY requested_at").fetchall()
            return [return_dict(r) for r in rows]
    if (len(parts) == 5 and parts[:3] == ["api", "powder", "returns"]
            and parts[4] == "receive" and method == "POST"):
        return receive_return(db_path, parts[3], body, now)

    # ---- usage reports ----------------------------------------------------
    if path == "/api/powder/usage-reports" and method == "POST":
        return receive_usage_report(db_path, body, now)
    if path == "/api/powder/usage-reports" and method == "GET":
        with connect(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM powder_usage_reports ORDER BY received_at, id").fetchall()
            return [usage_report_dict(r) for r in rows]

    # ---- trace ------------------------------------------------------------
    if path == "/api/powder/trace" and method == "GET":
        batch_id = h.q(query, "batch_id")
        if not batch_id:
            raise bad(400, "MISSING_FIELDS", "batch_id 查询参数必填")
        return trace_batch(db_path, batch_id)

    return None


def usage_report_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        cells = json.loads(row["cells_json"]) if row["cells_json"] else []
    except (TypeError, json.JSONDecodeError):
        cells = []
    return {
        "report_press_id": row["report_press_id"],
        "device_id": row["device_id"],
        "press_id": row["press_id"],
        "cloth_id": row["cloth_id"],
        "batch_id": row["batch_id"],
        "occurred_at": row["occurred_at"],
        "usage_weight": row["usage_weight"],
        "composition": pw.loads(row["composition_json"]),
        "cells": cells,
        "received_at": row["received_at"],
    }


# --------------------------------------------------------------------------- #
# handlers
# --------------------------------------------------------------------------- #

def register_lot(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    lot_id = body.get("lot_id") or short_id("RB")
    weight = pw.positive_int(body.get("weight"), "weight")
    rid = pw.request_id_of(body, ["lot_id"])
    hsh = pw.content_hash("POST /api/powder/lots",
                          {k: v for k, v in body.items() if k != "request_id"})
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-lot", rid, hsh)
        if replay is not None:
            return replay
        if conn.execute("SELECT 1 FROM powder_lots WHERE lot_id=?", (lot_id,)).fetchone():
            raise bad(409, "LOT_ALREADY_REGISTERED",
                      f"原粉批号 {lot_id} 已登记，不能重复建账", {"lot_id": lot_id})
        conn.execute(
            """INSERT INTO powder_lots(lot_id,lot_type,initial_weight,available_weight,status,
               sources_json,origin_return_id,deactivated_at,created_at,updated_at)
               VALUES(?, 'raw', ?, ?, 'active', '{}', NULL, NULL, ?, ?)""",
            (lot_id, weight, weight, now, now),
        )
        audit(conn, "workorder", "powder_lot", lot_id, "register_raw",
              {"weight": weight}, now)
        row = conn.execute("SELECT * FROM powder_lots WHERE lot_id=?", (lot_id,)).fetchone()
        result = lot_dict(row, set())
        pw.record_request(conn, "wo-lot", rid, "POST /api/powder/lots", hsh, result, now)
        conn.commit()
    return {"ok": True, **result}


def deactivate_batch(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    batch_id = body.get("batch_id")
    if not batch_id:
        raise bad(400, "MISSING_FIELDS", "batch_id 必填")
    reason = body.get("reason", "供货方通知停用")
    rid = pw.request_id_of(body, ["batch_id"])
    hsh = pw.content_hash("POST /api/powder/deactivations",
                          {k: v for k, v in body.items() if k != "request_id"})
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-deactivate", rid, hsh)
        if replay is not None:
            return replay
        lot = conn.execute("SELECT * FROM powder_lots WHERE lot_id=?", (batch_id,)).fetchone()
        if not lot:
            raise bad(404, "LOT_NOT_FOUND",
                      f"批号 {batch_id} 未在工单台登记，无法停用", {"batch_id": batch_id})
        conn.execute(
            "INSERT OR IGNORE INTO powder_deactivations(batch_id,reason,deactivated_at) VALUES(?,?,?)",
            (batch_id, reason, now),
        )
        conn.execute(
            "UPDATE powder_lots SET status='deactivated',deactivated_at=COALESCE(deactivated_at,?),"
            "updated_at=? WHERE lot_id=?",
            (now, now, batch_id),
        )
        audit(conn, "workorder", "powder_deactivation", batch_id, "deactivate",
              {"reason": reason}, now)
        result = {
            "ok": True, "batch_id": batch_id, "reason": reason, "deactivated_at": now,
            "rule": "停用后工单台禁止新拨含该批的粉；已在途/已拨出的粉按追批查询跟踪",
        }
        pw.record_request(conn, "wo-deactivate", rid,
                          "POST /api/powder/deactivations", hsh, result, now)
        conn.commit()
    return result


def ack_deactivation(db_path: str, batch_id: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    device_id = body.get("device_id")
    if not device_id:
        raise bad(400, "MISSING_FIELDS", "device_id 必填")
    press_ids = sorted(str(p) for p in (body.get("pre_notice_press_ids") or []))
    rid = pw.request_id_of(body, [f"ack:{batch_id}:{device_id}"])
    hsh = pw.content_hash(f"POST /api/powder/deactivations/{batch_id}/acks",
                          {k: v for k, v in body.items() if k != "request_id"})
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-ack", rid, hsh)
        if replay is not None:
            return replay
        if not conn.execute("SELECT 1 FROM powder_deactivations WHERE batch_id=?",
                            (batch_id,)).fetchone():
            raise bad(404, "DEACTIVATION_NOT_FOUND", f"批号 {batch_id} 尚未停用")
        existing = conn.execute(
            "SELECT * FROM powder_device_acks WHERE batch_id=? AND device_id=?",
            (batch_id, device_id),
        ).fetchone()
        if existing:
            old_ids = load_id_list(existing["pre_notice_press_ids_json"])
            if old_ids != press_ids:
                raise bad(409, "REQUEST_CONFLICT",
                          f"设备 {device_id} 对 {batch_id} 的确认已存在且内容不同")
            result = {"ok": True, "idempotent": True, "batch_id": batch_id,
                      "device_id": device_id, "acked_at": existing["acked_at"]}
            pw.record_request(conn, "wo-ack", rid,
                              f"POST /api/powder/deactivations/{batch_id}/acks", hsh, result, now)
            conn.commit()
            return result
        conn.execute(
            """INSERT INTO powder_device_acks(batch_id,device_id,acked_at,pre_notice_press_ids_json)
               VALUES(?,?,?,?)""",
            (batch_id, device_id, now, json.dumps(press_ids, ensure_ascii=False)),
        )
        audit(conn, "workorder", "powder_ack", f"{batch_id}:{device_id}",
              "device_ack_deactivation",
              {"pre_notice_press_ids": press_ids}, now)
        result = {"ok": True, "batch_id": batch_id, "device_id": device_id,
                  "acked_at": now, "pre_notice_press_ids": press_ids}
        pw.record_request(conn, "wo-ack", rid,
                          f"POST /api/powder/deactivations/{batch_id}/acks", hsh, result, now)
        conn.commit()
    return result


def dispatch(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    order_id = body.get("order_id") or short_id("PO")
    device_id = body.get("device_id")
    raw_lines = body.get("lines")
    if not device_id or not raw_lines:
        raise bad(400, "MISSING_FIELDS", "device_id 和 lines 必填")
    rid = pw.request_id_of(body, ["order_id"])
    hsh = pw.content_hash("POST /api/powder/dispatch",
                          {k: v for k, v in body.items() if k != "request_id"})
    # Aggregate per lot so one order cannot double-spend a lot across lines.
    aggregated: dict[str, int] = {}
    for line in raw_lines:
        lot_id = line.get("lot_id")
        weight = pw.positive_int(line.get("weight"), f"lines[{lot_id}].weight")
        if not lot_id:
            raise bad(400, "MISSING_FIELDS", "每行必须含 lot_id")
        aggregated[lot_id] = aggregated.get(lot_id, 0) + weight

    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-dispatch", rid, hsh)
        if replay is not None:
            return replay
        existing = conn.execute("SELECT * FROM powder_orders WHERE order_id=?",
                                (order_id,)).fetchone()
        if existing:
            raise bad(409, "POWDER_ORDER_EXISTS",
                      f"拨料单 {order_id} 已存在；请用原请求号重送，不能改内容",
                      {"order_id": order_id})
        blocked = deactivated_set(conn)
        planned: list[dict[str, Any]] = []
        for lot_id, weight in sorted(aggregated.items()):
            lot = conn.execute("SELECT * FROM powder_lots WHERE lot_id=?",
                               (lot_id,)).fetchone()
            if not lot:
                raise bad(404, "LOT_NOT_FOUND", lot_id)
            sources = pw.loads(lot["sources_json"]) if lot["lot_type"] == "mixed" else {lot_id: int(lot["available_weight"])}
            hit = pw.contains_any(sources, blocked)
            if lot["status"] == "deactivated" or hit:
                raise bad(409, "DISPATCH_BLOCKED_BATCH",
                          f"批号 {lot_id} 含已停用成分 {hit or [lot_id]}，工单台禁止新拨",
                          {"lot_id": lot_id, "blocked_batches": hit or [lot_id]})
            if int(lot["available_weight"]) < weight:
                raise bad(409, "INSUFFICIENT_POWDER",
                          f"批号 {lot_id} 可拨库存 {lot['available_weight']}mg，"
                          f"本次需拨 {weight}mg",
                          {"lot_id": lot_id, "available": lot["available_weight"],
                           "requested": weight})
            if lot["lot_type"] == "mixed":
                taken, remaining = pw.split_sources(sources, weight)
            else:
                taken, remaining = {lot_id: weight}, {lot_id: int(lot["available_weight"]) - weight}
            planned.append({"lot": lot, "weight": weight, "taken": taken,
                            "remaining": remaining, "lot_type": lot["lot_type"]})

        conn.execute(
            "INSERT INTO powder_orders(order_id,device_id,status,created_at,updated_at) "
            "VALUES(?,?,'in_transit',?,?)",
            (order_id, device_id, now, now),
        )
        for item in planned:
            lot = item["lot"]
            conn.execute(
                """INSERT INTO powder_order_lines(order_id,device_id,lot_id,lot_type,
                   dispatch_weight,received_weight,sources_json,status,dispatched_at,received_at)
                   VALUES(?,?,?,?,?,0,?,'in_transit',?,NULL)""",
                (order_id, device_id, lot["lot_id"], item["lot_type"], item["weight"],
                 pw.dumps(item["taken"]), now),
            )
            new_available = int(lot["available_weight"]) - item["weight"]
            conn.execute(
                "UPDATE powder_lots SET available_weight=?,sources_json=?,updated_at=? WHERE lot_id=?",
                (new_available, pw.dumps(item["remaining"]), now, lot["lot_id"]),
            )
        audit(conn, "workorder", "powder_order", order_id, "dispatch",
              {"device_id": device_id, "lines": [
                  {"lot_id": p["lot"]["lot_id"], "weight": p["weight"]} for p in planned]}, now)
        row = conn.execute("SELECT * FROM powder_orders WHERE order_id=?",
                           (order_id,)).fetchone()
        result = {"ok": True, **order_dict(conn, row)}
        pw.record_request(conn, "wo-dispatch", rid, "POST /api/powder/dispatch", hsh, result, now)
        conn.commit()
    return result


def receive_order(db_path: str, order_id: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    device_id = body.get("device_id")
    rid = pw.request_id_of(body, [f"receive-order:{order_id}", "order_id"])
    hsh = pw.content_hash(f"POST /api/powder/orders/{order_id}/receive",
                          {k: v for k, v in body.items() if k != "request_id"})
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-order-receive", rid, hsh)
        if replay is not None:
            return replay
        order = conn.execute("SELECT * FROM powder_orders WHERE order_id=?",
                             (order_id,)).fetchone()
        if not order:
            raise bad(404, "POWDER_ORDER_NOT_FOUND", order_id)
        if device_id and order["device_id"] != device_id:
            raise bad(409, "DEVICE_MISMATCH",
                      f"拨料单 {order_id} 属于 {order['device_id']}，{device_id} 不能接收")
        receipts = {r["lot_id"]: pw.positive_int(r["received_weight"], "received_weight")
                    for r in (body.get("lines") or [])}
        lines = conn.execute(
            "SELECT * FROM powder_order_lines WHERE order_id=? ORDER BY id", (order_id,)
        ).fetchall()
        all_received = True
        for line in lines:
            amount = receipts.get(line["lot_id"], line["dispatch_weight"])
            if amount > line["dispatch_weight"] - line["received_weight"]:
                raise bad(409, "RECEIVE_OVERWEIGHT",
                          f"{line['lot_id']} 本行拨 {line['dispatch_weight']}mg，"
                          f"已收 {line['received_weight']}mg，不能再确认 {amount}mg")
            new_received = line["received_weight"] + amount
            status = "received" if new_received >= line["dispatch_weight"] else "in_transit"
            if status != "received":
                all_received = False
            conn.execute(
                "UPDATE powder_order_lines SET received_weight=?,status=?,"
                "received_at=COALESCE(received_at,?) WHERE id=?",
                (new_received, status, now if status == "received" else None, line["id"]),
            )
        order_status = "received" if all_received else "in_transit"
        conn.execute("UPDATE powder_orders SET status=?,updated_at=? WHERE order_id=?",
                     (order_status, now, order_id))
        audit(conn, "workorder", "powder_order", order_id, "device_receive",
              {"device_id": order["device_id"], "status": order_status}, now)
        row = conn.execute("SELECT * FROM powder_orders WHERE order_id=?",
                           (order_id,)).fetchone()
        result = {"ok": True, **order_dict(conn, row)}
        pw.record_request(conn, "wo-order-receive", rid,
                          f"POST /api/powder/orders/{order_id}/receive", hsh, result, now)
        conn.commit()
    return result


def register_return(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    return_id = body.get("return_id") or short_id("PR")
    device_id = body.get("device_id")
    lot_type = body.get("lot_type")
    weight = pw.positive_int(body.get("weight"), "weight")
    if not device_id or lot_type not in ("raw", "mixed"):
        raise bad(400, "MISSING_FIELDS", "device_id 必填，lot_type 必须是 raw 或 mixed")
    sources = pw.normalize_sources(body.get("sources"))
    if pw.total_weight(sources) != weight:
        raise bad(400, "BAD_COMPOSITION",
                  f"退料成分合计 {pw.total_weight(sources)}mg 与退料重量 {weight}mg 不一致")
    if lot_type == "raw":
        lot_id = body.get("lot_id")
        if not lot_id or sources != {lot_id: weight}:
            raise bad(400, "BAD_COMPOSITION", "原粉退料的成分只能是其自身批号")
    else:
        lot_id = body.get("lot_id")
    rid = pw.request_id_of(body, ["return_id"])
    hsh = pw.content_hash("POST /api/powder/returns",
                          {k: v for k, v in body.items() if k != "request_id"})
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-return", rid, hsh)
        if replay is not None:
            return replay
        if conn.execute("SELECT 1 FROM powder_returns WHERE return_id=?",
                        (return_id,)).fetchone():
            raise bad(409, "RETURN_EXISTS", f"退料单 {return_id} 已存在")
        conn.execute(
            """INSERT INTO powder_returns(return_id,device_id,lot_id,lot_type,weight,
               sources_json,status,device_created_at,requested_at,received_at,new_lot_id)
               VALUES(?,?,?,?,?,?,'in_transit',?,?,NULL,NULL)""",
            (return_id, device_id, lot_id, lot_type, weight, pw.dumps(sources),
             body.get("device_created_at", now), now),
        )
        audit(conn, "workorder", "powder_return", return_id, "register_in_transit",
              {"device_id": device_id, "lot_type": lot_type, "weight": weight}, now)
        row = conn.execute("SELECT * FROM powder_returns WHERE return_id=?",
                           (return_id,)).fetchone()
        result = {"ok": True, **return_dict(row)}
        pw.record_request(conn, "wo-return", rid, "POST /api/powder/returns", hsh, result, now)
        conn.commit()
    return result


def receive_return(db_path: str, return_id: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    rid = pw.request_id_of(body, [f"receive-return:{return_id}", "return_id"])
    hsh = pw.content_hash(f"POST /api/powder/returns/{return_id}/receive",
                          {k: v for k, v in body.items() if k != "request_id"})
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-return-receive", rid, hsh)
        if replay is not None:
            return replay
        ret = conn.execute("SELECT * FROM powder_returns WHERE return_id=?",
                           (return_id,)).fetchone()
        if not ret:
            raise bad(404, "RETURN_NOT_FOUND", return_id)
        if ret["status"] == "received":
            result = {"ok": True, "idempotent_natural": True, **return_dict(ret)}
            pw.record_request(conn, "wo-return-receive", rid,
                              f"POST /api/powder/returns/{return_id}/receive", hsh, result, now)
            conn.commit()
            return result
        sources = pw.loads(ret["sources_json"])
        new_lot_id = None
        if ret["lot_type"] == "raw":
            lot = conn.execute("SELECT * FROM powder_lots WHERE lot_id=?",
                               (ret["lot_id"],)).fetchone()
            if not lot:
                raise bad(409, "LOT_NOT_FOUND",
                          f"原粉批号 {ret['lot_id']} 台账不存在，无法收货入账")
            conn.execute(
                "UPDATE powder_lots SET available_weight=available_weight+?,updated_at=? WHERE lot_id=?",
                (ret["weight"], now, ret["lot_id"]),
            )
            new_lot_id = ret["lot_id"]
        else:
            # 退回混粉与原粉分开登记：新立混粉批次，保留全部来源。
            new_lot_id = f"RM-{return_id}"
            if conn.execute("SELECT 1 FROM powder_lots WHERE lot_id=?",
                            (new_lot_id,)).fetchone():
                raise bad(409, "LOT_ALREADY_REGISTERED", new_lot_id)
            conn.execute(
                """INSERT INTO powder_lots(lot_id,lot_type,initial_weight,available_weight,
                   status,sources_json,origin_return_id,deactivated_at,created_at,updated_at)
                   VALUES(?, 'mixed', ?, ?, 'active', ?, ?, NULL, ?, ?)""",
                (new_lot_id, ret["weight"], ret["weight"], pw.dumps(sources),
                 return_id, now, now),
            )
        conn.execute(
            "UPDATE powder_returns SET status='received',received_at=?,new_lot_id=? WHERE return_id=?",
            (now, new_lot_id, return_id),
        )
        audit(conn, "workorder", "powder_return", return_id, "receive_into_stock",
              {"new_lot_id": new_lot_id, "weight": ret["weight"]}, now)
        row = conn.execute("SELECT * FROM powder_returns WHERE return_id=?",
                           (return_id,)).fetchone()
        result = {"ok": True, **return_dict(row)}
        pw.record_request(conn, "wo-return-receive", rid,
                          f"POST /api/powder/returns/{return_id}/receive", hsh, result, now)
        conn.commit()
    return result


def receive_usage_report(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    device_id = body.get("device_id")
    press_id = body.get("press_id")
    if not device_id or not press_id:
        raise bad(400, "MISSING_FIELDS", "device_id 和 press_id 必填")
    usage_weight = pw.positive_int(body.get("usage_weight"), "usage_weight")
    composition = pw.normalize_sources(body.get("composition"))
    if pw.total_weight(composition) != usage_weight:
        raise bad(400, "BAD_COMPOSITION", "用粉成分合计必须等于实际用量")
    cells = body.get("cells") or []
    if not isinstance(cells, list) or any(
            not isinstance(c, dict) or "x" not in c or "y" not in c for c in cells):
        raise bad(400, "BAD_CELLS", "cells 必须是 [{x,y,...}] 的统一格位列表")
    rid = pw.request_id_of(body, [f"usage:{device_id}:{press_id}"])
    hsh = pw.content_hash("POST /api/powder/usage-reports",
                          {k: v for k, v in body.items() if k != "request_id"})
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "wo-usage", rid, hsh)
        if replay is not None:
            return replay
        existing = conn.execute(
            "SELECT * FROM powder_usage_reports WHERE device_id=? AND press_id=?",
            (device_id, press_id),
        ).fetchone()
        if existing:
            raise bad(409, "USAGE_REPORT_EXISTS",
                      f"设备 {device_id} 的实压 {press_id} 已上报；同号改内容拒绝",
                      {"device_id": device_id, "press_id": press_id})
        report_id = body.get("report_press_id") or short_id("UR")
        conn.execute(
            """INSERT INTO powder_usage_reports(report_press_id,device_id,press_id,cloth_id,
               batch_id,occurred_at,usage_weight,composition_json,cells_json,received_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (report_id, device_id, press_id, body.get("cloth_id"), body.get("batch_id"),
             body.get("occurred_at", now), usage_weight, pw.dumps(composition),
             json.dumps(cells, ensure_ascii=False, sort_keys=True), now),
        )
        audit(conn, "workorder", "powder_usage", press_id, "receive_usage_report",
              {"device_id": device_id, "cloth_id": body.get("cloth_id"),
               "usage_weight": usage_weight}, now)
        row = conn.execute(
            "SELECT * FROM powder_usage_reports WHERE device_id=? AND press_id=?",
            (device_id, press_id),
        ).fetchone()
        result = {"ok": True, **usage_report_dict(row)}
        pw.record_request(conn, "wo-usage", rid,
                          "POST /api/powder/usage-reports", hsh, result, now)
        conn.commit()
    return result


# --------------------------------------------------------------------------- #
# batch trace
# --------------------------------------------------------------------------- #

def trace_batch(db_path: str, batch_id: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        deactivation = conn.execute(
            "SELECT * FROM powder_deactivations WHERE batch_id=?", (batch_id,)
        ).fetchone()
        # 1) confirmed affected actual presses (reported usage containing the batch)
        report_rows = conn.execute(
            "SELECT * FROM powder_usage_reports ORDER BY occurred_at, id").fetchall()
        affected_reports: list[dict[str, Any]] = []
        unified_cells: set[tuple[int, int]] = set()
        cloth_ids: set[str] = set()
        for row in report_rows:
            comp = pw.loads(row["composition_json"])
            if not pw.contains_batch(comp, batch_id):
                continue
            item = usage_report_dict(row)
            item["batch_share_mg"] = comp[batch_id]
            affected_reports.append(item)
            cloth_ids.add(row["cloth_id"])
            for cell in item["cells"]:
                unified_cells.add((int(cell["x"]), int(cell["y"])))
        cloths = []
        for cid in sorted(cloth_ids):
            cloth = conn.execute("SELECT * FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
            cloths.append({"cloth_id": cid,
                           "status": cloth["status"] if cloth else "unknown_to_workorder",
                           "delivered_at": cloth["delivered_at"] if cloth else None})

        # 2) work-order known stock containing the batch
        inventory_lots = []
        inventory_weight = 0
        for lot in conn.execute("SELECT * FROM powder_lots ORDER BY lot_id").fetchall():
            comp = pw.loads(lot["sources_json"]) if lot["lot_type"] == "mixed" else {lot["lot_id"]: lot["available_weight"]}
            if pw.contains_batch(comp, batch_id) and lot["available_weight"] > 0:
                inventory_lots.append({
                    "lot_id": lot["lot_id"], "lot_type": lot["lot_type"],
                    "available_weight": lot["available_weight"],
                    "batch_share_mg": comp.get(batch_id, 0),
                    "status": lot["status"],
                })
                inventory_weight += lot["available_weight"]

        # 3) in-transit materials: un-received dispatch lines and un-received returns
        in_transit_lines = []
        in_transit_weight = 0
        for line in conn.execute(
                "SELECT * FROM powder_order_lines WHERE status='in_transit' ORDER BY id").fetchall():
            comp = pw.loads(line["sources_json"])
            if pw.contains_batch(comp, batch_id):
                pending = line["dispatch_weight"] - line["received_weight"]
                in_transit_lines.append({
                    "order_id": line["order_id"], "device_id": line["device_id"],
                    "lot_id": line["lot_id"], "pending_weight": pending,
                    "batch_share_mg": comp.get(batch_id, 0),
                })
                in_transit_weight += pending
        in_transit_returns = []
        for ret in conn.execute(
                "SELECT * FROM powder_returns WHERE status='in_transit' ORDER BY requested_at").fetchall():
            comp = pw.loads(ret["sources_json"])
            if pw.contains_batch(comp, batch_id):
                in_transit_returns.append(return_dict(ret))
                in_transit_weight += ret["weight"]

        # 4) per-device follow-up state
        reported = {
            (r["device_id"], r["press_id"])
            for r in report_rows
        }
        device_states = []
        for dev in conn.execute("SELECT device_id FROM devices ORDER BY device_id").fetchall():
            did = dev["device_id"]
            ack = conn.execute(
                "SELECT * FROM powder_device_acks WHERE batch_id=? AND device_id=?",
                (batch_id, did),
            ).fetchone()
            reasons: list[str] = []
            missing: list[str] = []
            if not ack:
                reasons.append("设备尚未确认停用通知")
            else:
                pre_ids = load_id_list(ack["pre_notice_press_ids_json"])
                missing = sorted(p for p in pre_ids if (did, p) not in reported)
                if missing:
                    reasons.append("通知生效前的实压还未报齐")
            device_states.append({
                "device_id": did,
                "notice_acked": ack is not None,
                "acked_at": ack["acked_at"] if ack else None,
                "pre_notice_press_ids": load_id_list(ack["pre_notice_press_ids_json"]) if ack else [],
                "missing_press_ids": missing,
                "pending_verification": bool(reasons),
                "pending_reasons": reasons,
            })

        # 5) old press layers with no powder record (source unknown), learned via
        #    sealed manifests already handed across machines.
        known_presses = {(r["device_id"], r["press_id"]) for r in report_rows}
        unknown = []
        for handoff in conn.execute(
                "SELECT * FROM handoffs ORDER BY created_at").fetchall():
            manifest = json.loads(handoff["manifest_json"])
            press_ids = sorted({layer.get("press_id") for layer in manifest.get("layers", [])
                                if layer.get("press_id")})
            for pid in press_ids:
                if (handoff["from_device_id"], pid) not in known_presses:
                    unknown.append({
                        "device_id": handoff["from_device_id"],
                        "press_id": pid,
                        "cloth_id": handoff["cloth_id"],
                        "handoff_id": handoff["handoff_id"],
                        "source": "unknown",
                        "reason": "未记录用粉的旧压层，来源未知；原交付/交接记录保留",
                    })

        return {
            "batch_id": batch_id,
            "deactivated": deactivation is not None,
            "deactivation": dict(deactivation) if deactivation else None,
            "affected_usage": affected_reports,
            "affected_cloths": cloths,
            "affected_unified_cells": [
                {"x": x, "y": y} for x, y in sorted(unified_cells, key=lambda p: (p[1], p[0]))
            ],
            "known_inventory": {
                "lots": inventory_lots,
                "total_weight_mg": inventory_weight,
            },
            "in_transit_materials": {
                "dispatch_lines": in_transit_lines,
                "returns": in_transit_returns,
                "total_weight_mg": in_transit_weight,
            },
            "devices": device_states,
            "unknown_source_presses": unknown,
        }
