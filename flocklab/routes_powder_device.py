"""Device-side routes: local powder inventory, mixing tank, returns and notices."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

from . import powder as pw
from .db import audit, begin_immediate, connect
from .httpclient import HttpError, http_json
from .timeutil import now_iso, short_id
from .web import ApiError


def bad(status: int, code: str, message: str, details: Any = None) -> ApiError:
    return ApiError(status, code, message, details)


# --------------------------------------------------------------------------- #
# small local helpers
# --------------------------------------------------------------------------- #

def meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def tracking_enabled(conn: sqlite3.Connection) -> bool:
    return (meta(conn, "powder_tracking_enabled") or "0") == "1"


def tank_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    last = conn.execute(
        "SELECT * FROM mixing_tank_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if last is None:
        return {"weight": 0, "sources": {}, "event_count": 0}
    sources = pw.loads(last["sources_after_json"])
    count = conn.execute("SELECT COUNT(*) c FROM mixing_tank_events").fetchone()["c"]
    return {"weight": pw.total_weight(sources), "sources": sources, "event_count": count}


def blocked_batches(conn: sqlite3.Connection) -> set[str]:
    return {r["batch_id"] for r in conn.execute("SELECT batch_id FROM powder_notices")}


def inventory_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM powder_inventory WHERE remaining_weight>0 ORDER BY lot_id, order_id"
    ).fetchall()
    blocked = blocked_batches(conn)
    result = []
    for r in rows:
        sources = pw.loads(r["sources_json"])
        result.append({
            "lot_id": r["lot_id"], "lot_type": r["lot_type"],
            "order_id": r["order_id"],
            "remaining_weight": r["remaining_weight"],
            "sources": sources,
            "contains_deactivated": pw.contains_any(sources, blocked),
            "updated_at": r["updated_at"],
        })
    return result


def usage_rows(conn: sqlite3.Connection, synced_only: bool | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM powder_usage"
    params: list[Any] = []
    if synced_only is not None:
        sql += " WHERE synced=?"
        params.append(1 if synced_only else 0)
    sql += " ORDER BY created_at"
    out = []
    for r in conn.execute(sql, params).fetchall():
        try:
            cells = json.loads(r["cells_json"]) if r["cells_json"] else []
        except (TypeError, json.JSONDecodeError):
            cells = []
        out.append({
            "press_id": r["press_id"], "cloth_id": r["cloth_id"], "batch_id": r["batch_id"],
            "usage_weight": r["usage_weight"], "composition": pw.loads(r["composition_json"]),
            "cells": cells, "synced": bool(r["synced"]),
            "created_at": r["created_at"],
        })
    return out


def append_tank_event(conn: sqlite3.Connection, kind: str, weight: int,
                      before: dict[str, int], after: dict[str, int],
                      ref_id: str | None, now: str) -> None:
    conn.execute(
        """INSERT INTO mixing_tank_events(event_id,kind,weight,sources_before_json,
           sources_after_json,ref_id,created_at) VALUES(?,?,?,?,?,?,?)""",
        (short_id("TE"), kind, weight, pw.dumps(before), pw.dumps(after), ref_id, now),
    )


# --------------------------------------------------------------------------- #
# entry point — returns None when the path is not a device powder route
# --------------------------------------------------------------------------- #

def route_powder_device(h: Any, method: str, path: str,
                        query: dict[str, list[str]], body: Any) -> Any:
    db_path = h.server.db_path
    parts = [p for p in path.split("/") if p]
    now = now_iso()

    if path == "/api/powder/tracking" and method in ("GET", "POST"):
        return tracking(h, body if method == "POST" else None, now, method)
    if path == "/api/powder/sync-notices" and method == "POST":
        return sync_notices(h, body, now)
    if path == "/api/powder/notices" and method == "GET":
        with closing(connect(db_path)) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM powder_notices ORDER BY noticed_at")]

    if path == "/api/powder/orders/receive" and method == "POST":
        return receive_dispatched_order(h, body, now)
    if path == "/api/powder/orders" and method == "GET":
        with closing(connect(db_path)) as conn:
            return [
                {"order_id": r["order_id"], "status": r["status"],
                 "lines": json.loads(r["lines_json"]).get("lines", []),
                 "created_at": r["created_at"], "received_at": r["received_at"]}
                for r in conn.execute("SELECT * FROM powder_orders_local ORDER BY created_at")
            ]

    if path == "/api/powder/inventory" and method == "GET":
        with closing(connect(db_path)) as conn:
            return inventory_rows(conn)

    if path == "/api/powder/tank" and method == "GET":
        with closing(connect(db_path)) as conn:
            snap = tank_snapshot(conn)
            blocked = blocked_batches(conn)
            return {
                **snap,
                "contains_deactivated": pw.contains_any(snap["sources"], blocked),
                "blocked_batches_in_tank": pw.contains_any(snap["sources"], blocked),
            }
    if path == "/api/powder/tank/load" and method == "POST":
        return load_tank(h, body, now)
    if path == "/api/powder/tank/return" and method == "POST":
        return return_from_tank(h, body, now)
    if path == "/api/powder/tank/clear" and method == "POST":
        return clear_tank(h, body, now)
    if path == "/api/powder/tank/events" and method == "GET":
        with closing(connect(db_path)) as conn:
            return [
                {"event_id": r["event_id"], "kind": r["kind"], "weight": r["weight"],
                 "sources_before": pw.loads(r["sources_before_json"]),
                 "sources_after": pw.loads(r["sources_after_json"]),
                 "ref_id": r["ref_id"], "created_at": r["created_at"]}
                for r in conn.execute("SELECT * FROM mixing_tank_events ORDER BY id")
            ]

    if path == "/api/powder/returns" and method == "POST":
        return return_inventory(h, body, now)
    if path == "/api/powder/returns" and method == "GET":
        with closing(connect(db_path)) as conn:
            return [
                {"return_id": r["return_id"], "lot_id": r["lot_id"], "lot_type": r["lot_type"],
                 "weight": r["weight"], "sources": pw.loads(r["sources_json"]),
                 "status": r["status"], "created_at": r["created_at"],
                 "received_at": r["received_at"]}
                for r in conn.execute("SELECT * FROM powder_returns_local ORDER BY created_at")
            ]

    if path == "/api/powder/usage" and method == "GET":
        with closing(connect(db_path)) as conn:
            synced_param = h.q(query, "synced")
            synced_only = None
            if synced_param is not None:
                synced_only = synced_param in ("1", "true", "True")
            return usage_rows(conn, synced_only)
    if path == "/api/powder/usage/sync" and method == "POST":
        return sync_usage(h, body, now)
    if path == "/api/powder/trace" and method == "GET":
        batch_id = h.q(query, "batch_id")
        if not batch_id:
            raise bad(400, "MISSING_FIELDS", "batch_id 查询参数必填")
        return local_trace(db_path, batch_id)

    return None


# --------------------------------------------------------------------------- #
# tracking switch
# --------------------------------------------------------------------------- #

def tracking(h: Any, body: dict[str, Any] | None, now: str, method: str) -> dict[str, Any]:
    db_path = h.server.db_path
    with closing(connect(db_path)) as conn:
        if method == "GET":
            return {"powder_tracking_enabled": tracking_enabled(conn)}
        begin_immediate(conn)
        enabled = bool(body.get("enabled"))
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('powder_tracking_enabled',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("1" if enabled else "0",),
        )
        audit(conn, "device", "powder", "tracking", "set_tracking",
              {"enabled": enabled}, now)
        conn.commit()
        return {"ok": True, "powder_tracking_enabled": enabled,
                "rule": "启用后每次实压必须报实际用量并从混料槽扣粉；停用前的旧压层保留来源未知"}


# --------------------------------------------------------------------------- #
# notices
# --------------------------------------------------------------------------- #

def sync_notices(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    """Pull the work-order deactivation list and confirm each new notice."""
    db_path = h.server.db_path
    device_id = h.server.config.get("device_id")
    with closing(connect(db_path)) as conn:
        wo_url = meta(conn, "workorder_base_url")
    if not wo_url:
        raise bad(400, "WORKORDER_URL_MISSING", "设备未配置工单台地址")
    try:
        remote = http_json("GET", f"{wo_url.rstrip('/')}/api/powder/deactivations", timeout=5)
    except HttpError as exc:
        raise bad(502, "WORKORDER_UNAVAILABLE", f"拉取停用通知失败: {exc.message}") from exc

    applied: list[str] = []
    acks: list[dict[str, Any]] = []
    with closing(connect(db_path)) as conn:
        begin_immediate(conn)
        known = blocked_batches(conn)
        for item in remote:
            batch_id = item["batch_id"]
            if batch_id in known:
                continue
            # Snapshot every tracked press that already happened locally: these
            # are the pre-notice presses the work-order must expect to be reported.
            pre_press_ids = [
                r["press_id"] for r in conn.execute(
                    "SELECT press_id FROM powder_usage ORDER BY created_at").fetchall()
            ]
            conn.execute(
                "INSERT INTO powder_notices(batch_id,reason,noticed_at,created_at) "
                "VALUES(?,?,?,?)",
                (batch_id, item.get("reason"), now, now),
            )
            audit(conn, "device", "powder_notice", batch_id, "receive_deactivation",
                  {"pre_notice_press_ids": pre_press_ids}, now)
            applied.append(batch_id)
            acks.append({"batch_id": batch_id, "pre_notice_press_ids": pre_press_ids})
        conn.commit()

    ack_results = []
    for ack in acks:
        payload = {
            "device_id": device_id,
            "pre_notice_press_ids": ack["pre_notice_press_ids"],
            "request_id": f"ack:{ack['batch_id']}:{device_id}",
        }
        try:
            resp = http_json(
                "POST",
                f"{wo_url.rstrip('/')}/api/powder/deactivations/{ack['batch_id']}/acks",
                payload, timeout=5,
            )
            ack_results.append({"batch_id": ack["batch_id"], "ok": True, "response": resp})
        except HttpError as exc:
            ack_results.append({"batch_id": ack["batch_id"], "ok": False,
                                "error": exc.message, "payload": exc.payload})
    return {"ok": True, "new_notices": applied, "ack_results": ack_results,
            "rule": "通知确认后本机拦住含停用批的用粉；未同步期间的离线实压仍可补报"}


# --------------------------------------------------------------------------- #
# receiving dispatched powder
# --------------------------------------------------------------------------- #

def receive_dispatched_order(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    db_path = h.server.db_path
    order_id = body.get("order_id")
    if not order_id:
        raise bad(400, "MISSING_FIELDS", "order_id 必填")
    rid = pw.request_id_of(body, [f"device-receive:{order_id}", "order_id"])
    hsh = pw.content_hash("POST /api/powder/orders/receive",
                          {k: v for k, v in body.items() if k != "request_id"})
    with closing(connect(db_path)) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "dev-order", rid, hsh)
        if replay is not None:
            return replay
        local = conn.execute("SELECT * FROM powder_orders_local WHERE order_id=?",
                             (order_id,)).fetchone()
        if local:
            raise bad(409, "POWDER_ORDER_EXISTS",
                      f"本机已接收拨料单 {order_id}；同号改内容拒绝", {"order_id": order_id})
        wo_url = meta(conn, "workorder_base_url")
        if not wo_url:
            raise bad(400, "WORKORDER_URL_MISSING", "设备未配置工单台地址")
        try:
            remote = http_json("GET",
                               f"{wo_url.rstrip('/')}/api/powder/orders/{order_id}", timeout=5)
        except HttpError as exc:
            raise bad(502, "WORKORDER_UNAVAILABLE",
                      f"无法从工单台读取拨料单 {order_id}: {exc.message}") from exc
        lines = remote["lines"]
        device_id = h.server.config.get("device_id")
        if remote["device_id"] != device_id:
            raise bad(409, "DEVICE_MISMATCH",
                      f"拨料单 {order_id} 派给 {remote['device_id']}，本机是 {device_id}")
        # Only confirmed (actually received) powder may be used: store every line
        # as un-tanked local inventory, then confirm receipt back at the work order.
        stored = []
        for line in lines:
            sources = pw.normalize_sources(line["sources"])
            if pw.total_weight(sources) != line["dispatch_weight"]:
                raise bad(500, "BAD_STORED_COMPOSITION",
                          f"工单台拨料行 {line['lot_id']} 成分重量与拨量不符")
            conn.execute(
                """INSERT INTO powder_inventory(lot_id,lot_type,remaining_weight,
                   sources_json,order_id,updated_at) VALUES(?,?,?,?,?,?)
                   ON CONFLICT(lot_id,order_id) DO UPDATE SET
                     remaining_weight=excluded.remaining_weight,
                     sources_json=excluded.sources_json,updated_at=excluded.updated_at""",
                (line["lot_id"], line["lot_type"], line["dispatch_weight"],
                 pw.dumps(sources), order_id, now),
            )
            stored.append({"lot_id": line["lot_id"], "weight": line["dispatch_weight"]})
        conn.execute(
            """INSERT INTO powder_orders_local(order_id,status,lines_json,created_at,received_at)
               VALUES(?, 'received', ?, ?, ?)""",
            (order_id, json.dumps(remote, ensure_ascii=False, sort_keys=True), now, now),
        )
        audit(conn, "device", "powder_order", order_id, "receive",
              {"lines": stored}, now)
        result = {"ok": True, "order_id": order_id, "received_lines": stored,
                  "inventory": inventory_rows(conn)}
        pw.record_request(conn, "dev-order", rid,
                          "POST /api/powder/orders/receive", hsh, result, now)
        conn.commit()

    # Confirm to the work order. A failure is reported but local receipt stands;
    # re-sending the same request id retries safely.
    callback = {"ok": False, "error": None}
    try:
        http_json("POST",
                  f"{wo_url.rstrip('/')}/api/powder/orders/{order_id}/receive",
                  {"device_id": device_id,
                   "request_id": f"receive-order:{order_id}"}, timeout=5)
        callback["ok"] = True
    except HttpError as exc:
        callback["error"] = exc.message
    result["workorder_confirm"] = callback
    return result


# --------------------------------------------------------------------------- #
# mixing tank
# --------------------------------------------------------------------------- #

def _find_inventory(conn: sqlite3.Connection, lot_id: str, order_id: str | None) -> sqlite3.Row:
    if order_id:
        row = conn.execute(
            "SELECT * FROM powder_inventory WHERE lot_id=? AND order_id=?",
            (lot_id, order_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM powder_inventory WHERE lot_id=? AND remaining_weight>0 "
            "ORDER BY updated_at, order_id LIMIT 1",
            (lot_id,),
        ).fetchone()
    if not row:
        raise bad(404, "INVENTORY_LOT_NOT_FOUND",
                  f"本机未入槽库存中没有可用批号 {lot_id}", {"lot_id": lot_id})
    return row


def load_tank(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    db_path = h.server.db_path
    lot_id = body.get("lot_id")
    weight = pw.positive_int(body.get("weight"), "weight")
    if not lot_id:
        raise bad(400, "MISSING_FIELDS", "lot_id 和 weight 必填")
    rid = pw.request_id_of(body, [f"load:{lot_id}:{weight}"])
    hsh = pw.content_hash("POST /api/powder/tank/load",
                          {k: v for k, v in body.items() if k != "request_id"})
    with closing(connect(db_path)) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "dev-load", rid, hsh)
        if replay is not None:
            return replay
        row = _find_inventory(conn, lot_id, body.get("order_id"))
        if row["remaining_weight"] < weight:
            raise bad(409, "INSUFFICIENT_POWDER",
                      f"{lot_id} 未入槽库存仅 {row['remaining_weight']}mg，需要 {weight}mg")
        sources = pw.loads(row["sources_json"])
        taken, remaining = pw.split_sources(sources, weight)
        before = tank_snapshot(conn)["sources"]
        # Uniform mixing: loaded pile merges into the tank composition.
        after = pw.merge_sources(before, taken)
        new_remaining = row["remaining_weight"] - weight
        if new_remaining == 0:
            conn.execute("DELETE FROM powder_inventory WHERE lot_id=? AND order_id=?",
                         (row["lot_id"], row["order_id"]))
        else:
            conn.execute(
                "UPDATE powder_inventory SET remaining_weight=?,sources_json=?,updated_at=? "
                "WHERE lot_id=? AND order_id=?",
                (new_remaining, pw.dumps(remaining), now, row["lot_id"], row["order_id"]),
            )
        append_tank_event(conn, "load", weight, before, after,
                          body.get("ref_id") or f"load:{lot_id}", now)
        audit(conn, "device", "powder_tank", lot_id, "load",
              {"weight": weight, "tank_total": pw.total_weight(after)}, now)
        result = {"ok": True, "loaded": {"lot_id": lot_id, "weight": weight,
                                         "composition": taken},
                  "tank": {"weight": pw.total_weight(after), "sources": after,
                           "contains_deactivated": pw.contains_any(after, blocked_batches(conn))},
                  "inventory": inventory_rows(conn)}
        pw.record_request(conn, "dev-load", rid, "POST /api/powder/tank/load", hsh, result, now)
        conn.commit()
    return result


def _tank_return(conn: sqlite3.Connection, weight: int, kind: str,
                 return_id: str, now: str) -> dict[str, Any]:
    snap = tank_snapshot(conn)
    before = snap["sources"]
    if snap["weight"] < weight:
        raise bad(409, "INSUFFICIENT_POWDER",
                  f"混料槽仅 {snap['weight']}mg，不能退 {weight}mg")
    taken, remaining = pw.split_sources(before, weight)
    append_tank_event(conn, kind, weight, before, remaining, return_id, now)
    return {"taken": taken, "remaining": remaining}


def return_from_tank(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    db_path = h.server.db_path
    return_id = body.get("return_id") or short_id("PR")
    weight = pw.positive_int(body.get("weight"), "weight")
    rid = pw.request_id_of(body, ["return_id"])
    hsh = pw.content_hash("POST /api/powder/tank/return",
                          {k: v for k, v in body.items() if k != "request_id"})
    device_id = h.server.config.get("device_id")
    with closing(connect(db_path)) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "dev-return", rid, hsh)
        if replay is not None:
            return replay
        if conn.execute("SELECT 1 FROM powder_returns_local WHERE return_id=?",
                        (return_id,)).fetchone():
            raise bad(409, "RETURN_EXISTS", f"退料单 {return_id} 已存在")
        split = _tank_return(conn, weight, "return", return_id, now)
        conn.execute(
            """INSERT INTO powder_returns_local(return_id,lot_id,lot_type,weight,
               sources_json,status,created_at,received_at)
               VALUES(?, NULL, 'tank', ?, ?, 'in_transit', ?, NULL)""",
            (return_id, weight, pw.dumps(split["taken"]), now),
        )
        audit(conn, "device", "powder_return", return_id, "tank_return",
              {"weight": weight, "sources": split["taken"]}, now)
        result = {"ok": True, "return_id": return_id, "deducted_now": True,
                  "returned_sources": split["taken"],
                  "tank": {"weight": pw.total_weight(split["remaining"]),
                           "sources": split["remaining"]},
                  "status": "in_transit",
                  "rule": "设备办成退料后本机立即扣除；工单台确认收货后才计入库存"}
        pw.record_request(conn, "dev-return", rid,
                          "POST /api/powder/tank/return", hsh, result, now)
        conn.commit()
        with closing(connect(db_path)) as conn2:
            wo_url = meta(conn2, "workorder_base_url")
    callback = {"ok": False, "error": None}
    if wo_url:
        try:
            http_json("POST", f"{wo_url.rstrip('/')}/api/powder/returns", {
                "return_id": return_id, "device_id": device_id, "lot_type": "mixed",
                "weight": weight, "sources": split["taken"],
                "device_created_at": now, "request_id": return_id,
            }, timeout=5)
            callback["ok"] = True
        except HttpError as exc:
            callback["error"] = exc.message
    result["workorder_register"] = callback
    return result


def clear_tank(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    db_path = h.server.db_path
    rid = pw.request_id_of(body, [f"clear:{now}", "clear_id"])
    hsh = pw.content_hash("POST /api/powder/tank/clear",
                          {k: v for k, v in body.items() if k != "request_id"})
    with closing(connect(db_path)) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "dev-clear", rid, hsh)
        if replay is not None:
            return replay
        snap = tank_snapshot(conn)
        if snap["weight"] == 0:
            result = {"ok": True, "idempotent_empty": True, "tank": snap}
            pw.record_request(conn, "dev-clear", rid,
                              "POST /api/powder/tank/clear", hsh, result, now)
            conn.commit()
            return result
        append_tank_event(conn, "clear", snap["weight"], snap["sources"], {},
                          body.get("ref_id", "clear"), now)
        audit(conn, "device", "powder_tank", "tank", "clear",
              {"weight": snap["weight"]}, now)
        result = {"ok": True, "cleared_weight": snap["weight"],
                  "tank": tank_snapshot(conn)}
        pw.record_request(conn, "dev-clear", rid,
                          "POST /api/powder/tank/clear", hsh, result, now)
        conn.commit()
    return result


# --------------------------------------------------------------------------- #
# returns of un-tanked powder
# --------------------------------------------------------------------------- #

def return_inventory(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    db_path = h.server.db_path
    return_id = body.get("return_id") or short_id("PR")
    lot_id = body.get("lot_id")
    weight = pw.positive_int(body.get("weight"), "weight")
    if not lot_id:
        raise bad(400, "MISSING_FIELDS", "lot_id 和 weight 必填")
    rid = pw.request_id_of(body, ["return_id"])
    hsh = pw.content_hash("POST /api/powder/returns",
                          {k: v for k, v in body.items() if k != "request_id"})
    device_id = h.server.config.get("device_id")
    with closing(connect(db_path)) as conn:
        begin_immediate(conn)
        replay = pw.replay_or_none(conn, "dev-return", rid, hsh)
        if replay is not None:
            return replay
        if conn.execute("SELECT 1 FROM powder_returns_local WHERE return_id=?",
                        (return_id,)).fetchone():
            raise bad(409, "RETURN_EXISTS", f"退料单 {return_id} 已存在")
        row = _find_inventory(conn, lot_id, body.get("order_id"))
        if row["remaining_weight"] < weight:
            raise bad(409, "INSUFFICIENT_POWDER",
                      f"{lot_id} 本机仅 {row['remaining_weight']}mg，不能退 {weight}mg")
        sources = pw.loads(row["sources_json"])
        taken, remaining = pw.split_sources(sources, weight)
        lot_type = row["lot_type"]
        new_remaining = row["remaining_weight"] - weight
        if new_remaining == 0:
            conn.execute("DELETE FROM powder_inventory WHERE lot_id=? AND order_id=?",
                         (row["lot_id"], row["order_id"]))
        else:
            conn.execute(
                "UPDATE powder_inventory SET remaining_weight=?,sources_json=?,updated_at=? "
                "WHERE lot_id=? AND order_id=?",
                (new_remaining, pw.dumps(remaining), now, row["lot_id"], row["order_id"]),
            )
        # Raw returns keep their own identity; mixed returns carry every source.
        ret_lot_id = lot_id if lot_type == "raw" else None
        conn.execute(
            """INSERT INTO powder_returns_local(return_id,lot_id,lot_type,weight,
               sources_json,status,created_at,received_at)
               VALUES(?,?,?,?,?, 'in_transit', ?, NULL)""",
            (return_id, ret_lot_id, lot_type, weight, pw.dumps(taken), now),
        )
        audit(conn, "device", "powder_return", return_id, "inventory_return",
              {"lot_id": lot_id, "lot_type": lot_type, "weight": weight}, now)
        result = {"ok": True, "return_id": return_id, "deducted_now": True,
                  "lot_type": lot_type, "returned_sources": taken,
                  "status": "in_transit", "inventory": inventory_rows(conn)}
        pw.record_request(conn, "dev-return", rid, "POST /api/powder/returns", hsh, result, now)
        conn.commit()
        with closing(connect(db_path)) as conn2:
            wo_url = meta(conn2, "workorder_base_url")
    callback = {"ok": False, "error": None}
    if wo_url:
        try:
            http_json("POST", f"{wo_url.rstrip('/')}/api/powder/returns", {
                "return_id": return_id, "device_id": device_id,
                "lot_id": ret_lot_id, "lot_type": lot_type,
                "weight": weight, "sources": taken,
                "device_created_at": now, "request_id": return_id,
            }, timeout=5)
            callback["ok"] = True
        except HttpError as exc:
            callback["error"] = exc.message
    result["workorder_register"] = callback
    return result


# --------------------------------------------------------------------------- #
# usage synchronization
# --------------------------------------------------------------------------- #

def sync_usage(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    db_path = h.server.db_path
    device_id = h.server.config.get("device_id")
    press_ids = body.get("press_ids")
    with closing(connect(db_path)) as conn:
        wo_url = meta(conn, "workorder_base_url")
        if press_ids:
            rows = conn.execute(
                f"SELECT * FROM powder_usage WHERE press_id IN "
                f"({','.join('?' for _ in press_ids)}) ORDER BY created_at",
                list(press_ids),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM powder_usage WHERE synced=0 ORDER BY created_at").fetchall()
        pending = [dict(r) for r in rows]
    if not wo_url:
        raise bad(400, "WORKORDER_URL_MISSING", "设备未配置工单台地址")
    results = []
    for row in pending:
        payload = {
            "device_id": device_id,
            "press_id": row["press_id"],
            "cloth_id": row["cloth_id"],
            "batch_id": row["batch_id"],
            "occurred_at": row["created_at"],
            "usage_weight": row["usage_weight"],
            "composition": pw.loads(row["composition_json"]),
            "cells": json.loads(row["cells_json"]) if row["cells_json"] else [],
            "request_id": f"usage:{device_id}:{row['press_id']}",
        }
        try:
            http_json("POST", f"{wo_url.rstrip('/')}/api/powder/usage-reports",
                      payload, timeout=5)
            with closing(connect(db_path)) as conn:
                conn.execute("UPDATE powder_usage SET synced=1 WHERE press_id=?",
                             (row["press_id"],))
                conn.commit()
            results.append({"press_id": row["press_id"], "ok": True})
        except HttpError as exc:
            results.append({"press_id": row["press_id"], "ok": False,
                            "status": exc.status, "error": exc.message,
                            "payload": exc.payload})
    return {"ok": all(r["ok"] for r in results), "synced": results,
            "rule": "离线实压恢复通信后照实补报；同号重送不重复记账"}


# --------------------------------------------------------------------------- #
# local trace view
# --------------------------------------------------------------------------- #

def local_trace(db_path: str, batch_id: str) -> dict[str, Any]:
    with closing(connect(db_path)) as conn:
        notice = conn.execute("SELECT * FROM powder_notices WHERE batch_id=?",
                              (batch_id,)).fetchone()
        inventory = []
        for item in inventory_rows(conn):
            if pw.contains_batch(item["sources"], batch_id):
                inventory.append({**item, "batch_share_mg": item["sources"][batch_id]})
        tank = tank_snapshot(conn)
        usage = []
        unknown_press_ids: set[str] = set()
        for row in conn.execute("SELECT * FROM powder_usage ORDER BY created_at").fetchall():
            comp = pw.loads(row["composition_json"])
            if pw.contains_batch(comp, batch_id):
                usage.append({
                    "press_id": row["press_id"], "cloth_id": row["cloth_id"],
                    "usage_weight": row["usage_weight"],
                    "batch_share_mg": comp[batch_id],
                    "cells": json.loads(row["cells_json"]) if row["cells_json"] else [],
                    "synced": bool(row["synced"]),
                    "created_at": row["created_at"],
                })
        # Old press layers without any powder record stay source-unknown.
        tracked_press_ids = {r["press_id"] for r in conn.execute(
            "SELECT press_id FROM powder_usage").fetchall()}
        for row in conn.execute("SELECT DISTINCT press_id, cloth_id FROM press_events").fetchall():
            if row["press_id"] not in tracked_press_ids:
                unknown_press_ids.add(row["press_id"])
        returns = []
        for row in conn.execute("SELECT * FROM powder_returns_local ORDER BY created_at").fetchall():
            comp = pw.loads(row["sources_json"])
            if pw.contains_batch(comp, batch_id):
                returns.append({"return_id": row["return_id"], "lot_type": row["lot_type"],
                                "weight": row["weight"], "status": row["status"],
                                "batch_share_mg": comp[batch_id]})
        return {
            "device_id": None,
            "batch_id": batch_id,
            "notice_received": notice is not None,
            "notice": dict(notice) if notice else None,
            "blocked_for_use": notice is not None,
            "inventory": inventory,
            "tank": {"weight": tank["weight"], "sources": tank["sources"],
                     "batch_share_mg": tank["sources"].get(batch_id, 0)},
            "affected_usage": usage,
            "returns": returns,
            "unknown_source_press_ids": sorted(unknown_press_ids),
        }
