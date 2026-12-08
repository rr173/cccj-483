"""Routes for each independent processing-device process."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

from .coords import analyze_feasibility, manifest_hash, map_press, target_map
from . import powder as pw
from .db import audit, begin_immediate, connect
from .httpclient import HttpError, http_json
from .quality import build_deviation, snapshot_actual_rows
from .routes_powder_device import (
    blocked_batches,
    route_powder_device,
    tank_snapshot,
    tracking_enabled,
)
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


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def default_template(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM templates ORDER BY updated_at LIMIT 1").fetchone()
    if not row:
        raise bad(503, "TEMPLATE_NOT_CONFIGURED", "device has no template")
    return {
        "template_id": row["template_id"],
        "name": row["name"],
        "width": row["width"],
        "height": row["height"],
        "cells": loads(row["cells_json"], []),
        "layer_thickness": row["layer_thickness"],
        "orientations": loads(row["orientations_json"], []),
    }


def effective_actual(conn: sqlite3.Connection, cloth_id: str) -> dict[tuple[int, int], int]:
    actual: dict[tuple[int, int], int] = {}
    for row in conn.execute(
        "SELECT x,y,thickness FROM press_layers WHERE cloth_id=?", (cloth_id,)
    ):
        key = (row["x"], row["y"])
        actual[key] = actual.get(key, 0) + int(row["thickness"])
    for row in conn.execute(
        "SELECT x,y,thickness FROM inbound_layers WHERE cloth_id=?", (cloth_id,)
    ):
        key = (row["x"], row["y"])
        actual[key] = actual.get(key, 0) + int(row["thickness"])
    for row in conn.execute(
        "SELECT x,y,delta FROM qc_corrections WHERE cloth_id=?", (cloth_id,)
    ):
        key = (row["x"], row["y"])
        actual[key] = actual.get(key, 0) + int(row["delta"])
    return actual


def cloth_state(conn: sqlite3.Connection, cloth_id: str) -> dict[str, Any]:
    task = conn.execute("SELECT * FROM cloth_tasks WHERE cloth_id=?", (cloth_id,)).fetchone()
    if not task:
        raise bad(404, "CLOTH_TASK_NOT_FOUND", f"device has no claimed/received cloth {cloth_id}")
    target_cells = loads(task["target_cells_json"], [])
    actual = effective_actual(conn, cloth_id)
    deviation = build_deviation(task["width"], task["height"], target_cells, actual)
    press_count = conn.execute(
        "SELECT COUNT(*) c FROM press_events WHERE cloth_id=?", (cloth_id,)
    ).fetchone()["c"]
    layer_count = conn.execute(
        "SELECT COUNT(*) c FROM press_layers WHERE cloth_id=?", (cloth_id,)
    ).fetchone()["c"]
    inbound = conn.execute(
        "SELECT handoff_id,status,manifest_hash,verified_at FROM inbound_handoffs WHERE cloth_id=?",
        (cloth_id,),
    ).fetchall()
    seal = conn.execute(
        "SELECT seal_id,manifest_hash,sealed_at FROM seals WHERE cloth_id=? ORDER BY sealed_at DESC LIMIT 1",
        (cloth_id,),
    ).fetchone()
    return {
        "cloth_id": cloth_id,
        "status": task["status"],
        "pattern_id": task["pattern_id"],
        "pattern_name": task["pattern_name"],
        "width": task["width"],
        "height": task["height"],
        "target_cells": target_cells,
        "target_version": task["target_version"],
        "actual_cells": snapshot_actual_rows(actual),
        "deviation": deviation,
        "local_press_count": press_count,
        "local_layer_cell_count": layer_count,
        "inbound_handoffs": [dict(r) for r in inbound],
        "seal": dict(seal) if seal else None,
    }


def route_device(h: Any, method: str, path: str, query: dict[str, list[str]], body: Any) -> Any:
    db_path = h.server.db_path
    parts = [p for p in path.split("/") if p]
    now = now_iso()

    powder_result = route_powder_device(h, method, path, query, body)
    if powder_result is not None:
        return powder_result

    if path == "/api/device" and method == "GET":
        with closing(connect(db_path)) as conn:
            template = default_template(conn)
            return {
                "device_id": get_meta(conn, "device_id"),
                "name": get_meta(conn, "name"),
                "base_url": get_meta(conn, "base_url"),
                "workorder_base_url": get_meta(conn, "workorder_base_url"),
                "template": template,
                "available_orientations": template["orientations"],
                "integer_layer_thickness": template["layer_thickness"],
                "db": str(db_path),
            }

    if path == "/api/batches/claim" and method == "POST":
        return claim_batch(h, body, now)

    if path == "/api/batches" and method == "GET":
        with closing(connect(db_path)) as conn:
            rows = conn.execute("SELECT * FROM claimed_batches ORDER BY claimed_at").fetchall()
            return [
                {
                    "batch_id": r["batch_id"],
                    "workorder_base_url": r["workorder_base_url"],
                    "status": r["status"],
                    "cloth_ids": loads(r["cloth_ids_json"], []),
                    "batch": loads(r["batch_json"], {}),
                    "claimed_at": r["claimed_at"],
                    "updated_at": r["updated_at"],
                } for r in rows
            ]

    if len(parts) == 3 and parts[0] == "api" and parts[1] == "batches" and method == "GET":
        with closing(connect(db_path)) as conn:
            row = conn.execute("SELECT * FROM claimed_batches WHERE batch_id=?", (parts[2],)).fetchone()
            if not row:
                raise bad(404, "CLAIMED_BATCH_NOT_FOUND", parts[2])
            return {
                "batch_id": row["batch_id"],
                "status": row["status"],
                "cloth_ids": loads(row["cloth_ids_json"], []),
                "pattern": loads(row["pattern_json"], {}),
                "batch": loads(row["batch_json"], {}),
                "claimed_at": row["claimed_at"],
            }

    if path == "/api/cloths" and method == "GET":
        with closing(connect(db_path)) as conn:
            rows = conn.execute("SELECT cloth_id,pattern_id,pattern_name,width,height,status,target_version,updated_at FROM cloth_tasks ORDER BY created_at").fetchall()
            return [dict(r) for r in rows]

    if len(parts) == 3 and parts[0] == "api" and parts[1] == "cloths" and method == "GET":
        with closing(connect(db_path)) as conn:
            return cloth_state(conn, parts[2])

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "cloths" and parts[3] == "state" and method == "GET":
        with closing(connect(db_path)) as conn:
            return cloth_state(conn, parts[2])

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "cloths" and parts[3] == "apply-target" and method == "POST":
        cid = parts[2]
        target = body.get("target") or body
        with closing(connect(db_path)) as conn:
            task = conn.execute("SELECT * FROM cloth_tasks WHERE cloth_id=?", (cid,)).fetchone()
            if not task:
                raise bad(404, "CLOTH_TASK_NOT_FOUND", cid)
            cells = target.get("cells", [])
            target_map(cells, int(target["width"]), int(target["height"]))
            version = int(target.get("version", task["target_version"]))
            conn.execute(
                """UPDATE cloth_tasks SET pattern_id=?,pattern_name=?,width=?,height=?,
                   target_cells_json=?,target_version=?,updated_at=? WHERE cloth_id=?""",
                (target.get("pattern_id", task["pattern_id"]), target.get("name", task["pattern_name"]),
                 int(target["width"]), int(target["height"]), json.dumps(cells, ensure_ascii=False),
                 version, now, cid),
            )
            audit(conn, "device", "cloth", cid, "apply_target",
                  {"pattern_id": target.get("pattern_id"), "version": version}, now)
            conn.commit()
            return cloth_state(conn, cid)

    if path == "/api/presses" and method == "POST":
        return create_press(h, body, now)

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "cloths" and parts[3] == "seal" and method == "POST":
        return seal_cloth(h, parts[2], body, now)

    if path == "/api/handoffs/receive" and method == "POST":
        return receive_handoff(h, body, now)

    if path == "/api/handoffs/verify" and method == "POST":
        return verify_handoff(h, body, now)

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "handoffs" and parts[3] == "verify" and method == "POST":
        body = dict(body or {})
        body["handoff_id"] = parts[2]
        return verify_handoff(h, body, now)

    if path == "/api/qc-corrections" and method == "POST":
        return device_qc_correction(h, body, now)

    if path == "/api/waste" and method == "POST":
        return record_waste(h, body, now)

    if path == "/api/waste" and method == "GET":
        with closing(connect(db_path)) as conn:
            cid = h.q(query, "cloth_id")
            sql = "SELECT * FROM waste_pieces"
            params: list[Any] = []
            if cid:
                sql += " WHERE cloth_id=?"
                params.append(cid)
            sql += " ORDER BY created_at"
            rows = conn.execute(sql, params).fetchall()
            return [{**dict(r), "locations": loads(r["locations_json"], [])} for r in rows]

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "cloths" and parts[3] == "deliver" and method == "POST":
        return deliver_cloth(h, parts[2], body, now)

    if len(parts) == 4 and parts[0] == "api" and parts[1] == "cloths" and parts[3] == "feasibility" and method == "GET":
        cid = parts[2]
        remaining = h.qint(query, "remaining_layers", 2)
        allow_mirror = h.q(query, "allow_mirror", "false") in ("1", "true", "True")
        with closing(connect(db_path)) as conn:
            state = cloth_state(conn, cid)
            template = default_template(conn)
            actual = {(int(r["x"]), int(r["y"])): int(r["thickness"]) for r in state["actual_cells"]}
            result = analyze_feasibility(
                width=state["width"], height=state["height"],
                target=target_map(state["target_cells"], state["width"], state["height"]),
                actual=actual,
                capabilities=[{
                    "device_id": get_meta(conn, "device_id"),
                    "template": template,
                    "thickness": template["layer_thickness"],
                    "orientations": template["orientations"],
                }],
                remaining_layers=remaining, allow_mirror=allow_mirror,
            )
            result["cloth_id"] = cid
            result["device_id"] = get_meta(conn, "device_id")
            return result

    if path == "/api/records" and method == "GET":
        with closing(connect(db_path)) as conn:
            def count(table: str) -> int:
                return conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
            return {
                "device_id": get_meta(conn, "device_id"),
                "db": str(db_path),
                "powder_tracking_enabled": tracking_enabled(conn),
                "counts": {
                    "claimed_batches": count("claimed_batches"),
                    "cloth_tasks": count("cloth_tasks"),
                    "press_events": count("press_events"),
                    "press_layers": count("press_layers"),
                    "seals": count("seals"),
                    "inbound_handoffs": count("inbound_handoffs"),
                    "inbound_layers": count("inbound_layers"),
                    "waste_pieces": count("waste_pieces"),
                    "qc_corrections": count("qc_corrections"),
                    "deliveries": count("deliveries"),
                    "powder_inventory": count("powder_inventory"),
                    "powder_orders_local": count("powder_orders_local"),
                    "mixing_tank_events": count("mixing_tank_events"),
                    "powder_returns_local": count("powder_returns_local"),
                    "powder_notices": count("powder_notices"),
                    "powder_usage": count("powder_usage"),
                },
                "mixing_tank": tank_snapshot(conn),
                "blocked_batches": sorted(blocked_batches(conn)),
                "powder_inventory": [
                    {**dict(r), "sources": loads(r["sources_json"], {})}
                    for r in conn.execute(
                        "SELECT * FROM powder_inventory ORDER BY lot_id, order_id")],
                "powder_usage": [
                    {**dict(r), "composition": loads(r["composition_json"], {}),
                     "cells": json.loads(r["cells_json"]) if r["cells_json"] else []}
                    for r in conn.execute("SELECT * FROM powder_usage ORDER BY created_at")],
                "waste_pieces": [{**dict(r), "locations": loads(r["locations_json"], [])}
                                 for r in conn.execute("SELECT * FROM waste_pieces ORDER BY created_at")],
                "seals": [dict(r) for r in conn.execute("SELECT seal_id,cloth_id,manifest_hash,sealed_at FROM seals ORDER BY sealed_at")],
                "inbound_handoffs": [dict(r) for r in conn.execute(
                    "SELECT handoff_id,cloth_id,from_device_id,to_device_id,status,manifest_hash,received_at,verified_at FROM inbound_handoffs ORDER BY received_at")],
            }

    raise ApiError(404, "ROUTE_NOT_FOUND", f"device route not found: {method} {path}")


def claim_batch(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    db_path = h.server.db_path
    batch = body.get("batch")
    workorder_url = body.get("workorder_base_url")
    callback_ok = False
    callback_error = None
    with closing(connect(db_path)) as conn:
        if batch is None:
            bid = body.get("batch_id")
            if not bid:
                raise bad(400, "MISSING_FIELDS", "batch_id or batch is required")
            workorder_url = workorder_url or get_meta(conn, "workorder_base_url")
            if not workorder_url:
                raise bad(400, "WORKORDER_URL_MISSING", "cannot fetch batch without workorder_base_url")
            try:
                batch = http_json("GET", f"{workorder_url.rstrip('/')}/api/batches/{bid}", timeout=5)
            except HttpError as exc:
                raise bad(502, "WORKORDER_UNAVAILABLE", f"cannot claim batch from work order: {exc.message}") from exc
        bid = batch["batch_id"]
        pattern = batch.get("pattern") or {}
        cloth_details = batch.get("cloths") or []
        cloth_ids = batch.get("cloth_ids") or [c["cloth_id"] for c in cloth_details]
        wo_url = workorder_url or batch.get("workorder_base_url") or get_meta(conn, "workorder_base_url")
        conn.execute(
            """INSERT INTO claimed_batches(batch_id,workorder_base_url,pattern_json,batch_json,cloth_ids_json,
               status,claimed_at,updated_at) VALUES(?,?,?,?,?,'claimed',?,?)
               ON CONFLICT(batch_id) DO UPDATE SET batch_json=excluded.batch_json,
                 cloth_ids_json=excluded.cloth_ids_json,updated_at=excluded.updated_at""",
            (bid, wo_url, json.dumps(pattern, ensure_ascii=False),
             json.dumps(batch, ensure_ascii=False), json.dumps(cloth_ids), now, now),
        )
        for cloth in cloth_details:
            target = cloth.get("target") or pattern
            cells = target.get("cells", [])
            conn.execute(
                """INSERT INTO cloth_tasks(cloth_id,batch_id,pattern_id,pattern_name,width,height,
                   target_cells_json,target_version,status,created_at,updated_at,note)
                   VALUES(?,?,?,?,?,?,?,?, 'claimed',?,?,'claimed snapshot')
                   ON CONFLICT(cloth_id) DO UPDATE SET batch_id=excluded.batch_id,
                     pattern_id=excluded.pattern_id,pattern_name=excluded.pattern_name,
                     width=excluded.width,height=excluded.height,
                     target_cells_json=excluded.target_cells_json,updated_at=excluded.updated_at""",
                (cloth["cloth_id"], bid, target.get("pattern_id") or pattern.get("pattern_id"),
                 target.get("name") or pattern.get("name"), int(target["width"]), int(target["height"]),
                 json.dumps(cells, ensure_ascii=False), int(target.get("version", 1)), now, now),
            )
        audit(conn, "device", "batch", bid, "claim",
              {"cloth_ids": cloth_ids, "workorder_url": wo_url, "offline_capable": True}, now)
        conn.commit()

    if wo_url and body.get("callback", True):
        try:
            http_json("POST", f"{wo_url.rstrip('/')}/api/batches/{bid}/mark-claimed",
                      {"device_id": h.server.config.get("device_id")},
                      timeout=3)
            callback_ok = True
        except Exception as exc:  # noqa: BLE001 - offline claim must survive WO outage
            callback_error = str(exc)
    return {"ok": True, "batch_id": bid, "claimed_cloth_ids": cloth_ids,
            "workorder_callback_ok": callback_ok, "workorder_callback_error": callback_error}


def create_press(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    cid = body.get("cloth_id")
    if not cid:
        raise bad(400, "MISSING_FIELDS", "cloth_id is required")
    if body.get("mirror"):
        raise bad(400, "MIRROR_NOT_AVAILABLE", "this device's configured orientations do not include mirror flips")
    key = body.get("idempotency_key")
    with closing(connect(h.server.db_path)) as conn:
        begin_immediate(conn)
        task = conn.execute("SELECT * FROM cloth_tasks WHERE cloth_id=?", (cid,)).fetchone()
        if not task:
            raise bad(404, "CLOTH_TASK_NOT_FOUND", f"cloth {cid} was not claimed/received by this device")
        if task["status"] == "delivered":
            raise bad(409, "CLOTH_DELIVERED", f"{cid} 已交付，不能再压")
        seal = conn.execute("SELECT seal_id FROM seals WHERE cloth_id=? ORDER BY sealed_at DESC LIMIT 1", (cid,)).fetchone()
        if seal:
            raise bad(409, "CLOTH_SEALED",
                      f"{cid} 已由本机封样（{seal['seal_id']}）；原机封样后不得继续压，须走交接核对")
        inbound = conn.execute(
            "SELECT * FROM inbound_handoffs WHERE cloth_id=? ORDER BY received_at DESC LIMIT 1", (cid,)
        ).fetchone()
        if inbound and inbound["status"] != "verified":
            raise bad(409, "HANDOFF_NOT_VERIFIED",
                      f"接管单 {inbound['handoff_id']} 尚未完成目标接收与原实压核对；回执不能解锁")
        if key:
            old = conn.execute("SELECT * FROM press_events WHERE idempotency_key=?", (key,)).fetchone()
            if old:
                # 同号改内容拒绝：重送必须与首次成功请求一致，才按幂等返回且不重复记账。
                new_hash = pw.content_hash(
                    "POST /api/presses",
                    {k: v for k, v in body.items() if k != "request_id"})
                if old["content_hash"] and old["content_hash"] != new_hash:
                    raise bad(409, "PRESS_REQUEST_CONFLICT",
                              f"幂等号 {key} 已用于内容不同的实压；同号改内容拒绝，不产生新压痕",
                              {"idempotency_key": key, "original_press_id": old["press_id"]})
                layers = conn.execute("SELECT * FROM press_layers WHERE press_id=? ORDER BY id", (old["press_id"],)).fetchall()
                replay_result = {
                    "idempotent": True, "press_id": old["press_id"],
                    "layers": [dict(r) for r in layers],
                    "state": cloth_state(conn, cid),
                }
                usage_row = conn.execute(
                    "SELECT * FROM powder_usage WHERE press_id=?", (old["press_id"],)
                ).fetchone()
                if usage_row:
                    comp = loads(usage_row["composition_json"], {})
                    replay_result["powder_usage"] = {
                        "press_id": old["press_id"],
                        "usage_weight_mg": usage_row["usage_weight"],
                        "composition": comp,
                    }
                return replay_result
        template = default_template(conn)
        if body.get("template_id") and body["template_id"] != template["template_id"]:
            raise bad(404, "TEMPLATE_NOT_FOUND", body["template_id"])
        orientation = int(body.get("orientation", template["orientations"][0]))
        if orientation not in template["orientations"]:
            raise bad(409, "ORIENTATION_NOT_AVAILABLE",
                      f"模板 {template['template_id']} 可用朝向为 {template['orientations']}，请求 {orientation}")
        face = body.get("face", "front")
        try:
            mapped = map_press(
                template, orientation=orientation, face=face,
                origin_x=int(body.get("origin_x", 0)), origin_y=int(body.get("origin_y", 0)),
                cloth_width=task["width"], cloth_height=task["height"],
            )
        except ValueError as exc:
            raise bad(400, "INVALID_PLACEMENT", str(exc)) from exc

        # ---- 领退料/追批：启用用粉记录后的实压必须实报实扣 ----------------
        powder_info: dict[str, Any] | None = None
        if tracking_enabled(conn):
            usage_weight = body.get("usage_weight")
            if usage_weight is None:
                raise bad(409, "USAGE_WEIGHT_REQUIRED",
                          "本机已启用用粉记录：每次实压必须报正整数毫克的实际用量 usage_weight",
                          {"cloth_id": cid})
            usage_weight = pw.positive_int(usage_weight, "usage_weight")
            tank = tank_snapshot(conn)
            if tank["weight"] < usage_weight:
                # 粉不够：在写任何压痕/槽事件之前拒绝，不留压痕、不扣粉。
                raise bad(409, "INSUFFICIENT_POWDER",
                          f"混料槽仅 {tank['weight']}mg，本次实压需要 {usage_weight}mg；"
                          "粉不够不能留下压痕",
                          {"tank_weight": tank["weight"], "requested": usage_weight})
            blocked = blocked_batches(conn)
            hit = pw.contains_any(tank["sources"], blocked)
            if hit:
                # 已确认停用通知的设备必须拦住含该批的用粉；粉仍在槽内，不扣不留痕。
                raise bad(409, "BATCH_DEACTIVATED_BLOCKED",
                          f"混料槽含已停用原粉批号 {hit}，本机已收到通知，禁止用粉实压",
                          {"blocked_batches": hit, "tank_sources": tank["sources"]})
            taken, remaining = pw.split_sources(tank["sources"], usage_weight)
            powder_info = {"usage_weight": usage_weight, "taken": taken,
                           "remaining": remaining, "tank_before": tank["sources"]}

        press_id = body.get("press_id") or short_id("PRESS")
        thickness = int(template["layer_thickness"])
        content_hash_value = pw.content_hash(
            "POST /api/presses",
            {k: v for k, v in body.items() if k != "request_id"})
        conn.execute(
            """INSERT INTO press_events(press_id,cloth_id,batch_id,template_id,orientation,face,mirror,
               origin_x,origin_y,layer_thickness,idempotency_key,note,created_at,content_hash)
               VALUES(?,?,?,?,?,?,0,?,?,?,?,?,?,?)""",
            (press_id, cid, body.get("batch_id") or task["batch_id"], template["template_id"],
             orientation, face, int(body.get("origin_x", 0)), int(body.get("origin_y", 0)),
             thickness, key, body.get("note"), now, content_hash_value),
        )
        for m in mapped:
            conn.execute(
                """INSERT INTO press_layers(press_id,cloth_id,x,y,raw_x,raw_y,thickness)
                   VALUES(?,?,?,?,?,?,?)""",
                (press_id, cid, m["x"], m["y"], m["raw_x"], m["raw_y"], thickness),
            )
        if powder_info is not None:
            # 压痕与扣粉在同一个立即事务里：对外等价于一个完整先后顺序。
            conn.execute(
                """INSERT INTO mixing_tank_events(event_id,kind,weight,sources_before_json,
                   sources_after_json,ref_id,created_at) VALUES(?, 'use', ?, ?, ?, ?, ?)""",
                (short_id("TE"), powder_info["usage_weight"],
                 pw.dumps(powder_info["tank_before"]), pw.dumps(powder_info["remaining"]),
                 press_id, now),
            )
            conn.execute(
                """INSERT INTO powder_usage(press_id,cloth_id,batch_id,usage_weight,
                   composition_json,cells_json,synced,created_at)
                   VALUES(?,?,?,?,?,?,0,?)""",
                (press_id, cid, body.get("batch_id") or task["batch_id"],
                 powder_info["usage_weight"], pw.dumps(powder_info["taken"]),
                 json.dumps(mapped, ensure_ascii=False, sort_keys=True), now),
            )
        conn.execute("UPDATE cloth_tasks SET status='in_production',updated_at=? WHERE cloth_id=?", (now, cid))
        audit(conn, "device", "press", press_id, "apply_layer",
              {"cloth_id": cid, "orientation": orientation, "face": face, "cells": mapped,
               "usage_weight": powder_info["usage_weight"] if powder_info else None}, now)
        conn.commit()
        result = {
            "ok": True, "press_id": press_id, "cloth_id": cid,
            "device_id": h.server.config.get("device_id"),
            "template_id": template["template_id"], "integer_thickness": thickness,
            "orientation": orientation, "face": face,
            "origin": [int(body.get("origin_x", 0)), int(body.get("origin_y", 0))],
            "unified_layers": mapped,
            "state": cloth_state(conn, cid),
        }
        if powder_info is not None:
            result["powder_usage"] = {
                "press_id": press_id, "usage_weight_mg": powder_info["usage_weight"],
                "composition": powder_info["taken"],
                "tank_after": {"weight": pw.total_weight(powder_info["remaining"]),
                               "sources": powder_info["remaining"]},
            }
        return result


def seal_cloth(h: Any, cid: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    with closing(connect(h.server.db_path)) as conn:
        state = cloth_state(conn, cid)
        existing = conn.execute("SELECT * FROM seals WHERE cloth_id=? ORDER BY sealed_at DESC LIMIT 1", (cid,)).fetchone()
        if existing and body.get("idempotent", True):
            return {"ok": True, "idempotent": True, "seal_id": existing["seal_id"],
                    "manifest": loads(existing["manifest_json"], {}), "manifest_hash": existing["manifest_hash"]}
        device_id = get_meta(conn, "device_id") or h.server.config.get("device_id")
        task = conn.execute("SELECT * FROM cloth_tasks WHERE cloth_id=?", (cid,)).fetchone()
        layer_rows = conn.execute(
            """SELECT l.press_id,l.x,l.y,l.thickness,l.raw_x,l.raw_y,
                      e.orientation,e.face,e.origin_x,e.origin_y,e.template_id,e.layer_thickness
               FROM press_layers l JOIN press_events e ON e.press_id=l.press_id
               WHERE l.cloth_id=? ORDER BY l.id""",
            (cid,),
        ).fetchall()
        layers = [dict(r) for r in layer_rows]
        actual = effective_actual(conn, cid)
        waste = [dict(r) for r in conn.execute("SELECT * FROM waste_pieces WHERE cloth_id=? ORDER BY created_at", (cid,))]
        powder_usage = [
            {
                "press_id": r["press_id"], "usage_weight": r["usage_weight"],
                "composition": loads(r["composition_json"], {}),
                "cells": json.loads(r["cells_json"]) if r["cells_json"] else [],
                "created_at": r["created_at"],
            }
            for r in conn.execute("SELECT * FROM powder_usage WHERE cloth_id=? ORDER BY created_at", (cid,))
        ]
        manifest_base = {
            "schema": "flocklab-manifest/1",
            "cloth_id": cid,
            "device_id": device_id,
            "batch_id": task["batch_id"],
            "pattern": {
                "pattern_id": task["pattern_id"], "name": task["pattern_name"],
                "width": task["width"], "height": task["height"],
                "cells": loads(task["target_cells_json"], []), "version": task["target_version"],
            },
            "sealed_at": now,
            "layers": layers,
            "actual_cells": snapshot_actual_rows(actual),
            "press_count": conn.execute(
                "SELECT COUNT(DISTINCT press_id) c FROM press_layers WHERE cloth_id=?", (cid,)
            ).fetchone()["c"],
            "powder_usage": powder_usage,
            "powder_unknown_press_ids": sorted(
                {r["press_id"] for r in conn.execute(
                    "SELECT DISTINCT press_id FROM press_layers WHERE cloth_id=?", (cid,))}
                - {r["press_id"] for r in conn.execute(
                    "SELECT press_id FROM powder_usage WHERE cloth_id=?", (cid,))}
            ),
            "waste_pieces": [{**w, "locations": loads(w["locations_json"], [])} for w in waste],
            "note": body.get("note", "original machine sealed sample before cross-machine handoff"),
        }
        hash_value = manifest_hash(manifest_base)
        manifest = {**manifest_base, "manifest_hash": hash_value}
        seal_id = body.get("seal_id") or short_id("SEAL")
        conn.execute(
            """INSERT INTO seals(seal_id,cloth_id,device_id,batch_id,manifest_hash,manifest_json,note,sealed_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (seal_id, cid, device_id, task["batch_id"], hash_value,
             json.dumps(manifest, ensure_ascii=False), body.get("note"), now),
        )
        conn.execute("UPDATE cloth_tasks SET status='sealed',updated_at=? WHERE cloth_id=?", (now, cid))
        audit(conn, "device", "seal", seal_id, "seal_sample",
              {"cloth_id": cid, "manifest_hash": hash_value, "layers": len(layers)}, now)
        conn.commit()
        return {"ok": True, "seal_id": seal_id, "manifest": manifest, "manifest_hash": hash_value}


def receive_handoff(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    hid = body.get("handoff_id")
    manifest = body.get("manifest")
    if not hid or not manifest:
        raise bad(400, "MISSING_FIELDS", "handoff_id and manifest are required")
    claimed_hash = manifest.get("manifest_hash") or body.get("manifest_hash")
    base = {k: v for k, v in manifest.items() if k != "manifest_hash"}
    calculated = manifest_hash(base)
    if claimed_hash and claimed_hash != calculated:
        raise bad(409, "MANIFEST_HASH_MISMATCH",
                  f"原实压核对失败：收到 {claimed_hash}，重算 {calculated}")
    cid = manifest.get("cloth_id") or body.get("cloth_id")
    pattern = manifest.get("pattern", {})
    with closing(connect(h.server.db_path)) as conn:
        existing = conn.execute("SELECT * FROM inbound_handoffs WHERE handoff_id=?", (hid,)).fetchone()
        if existing and existing["status"] == "verified":
            return {"ok": True, "idempotent": True, "handoff_id": hid, "status": "verified",
                    "manifest_hash": existing["manifest_hash"]}
        conn.execute("DELETE FROM inbound_layers WHERE handoff_id=?", (hid,))
        conn.execute(
            """INSERT INTO inbound_handoffs(handoff_id,cloth_id,from_device_id,to_device_id,manifest_hash,
               manifest_json,status,received_at,verified_at) VALUES(?,?,?,?,?,?,'received_unverified',?,NULL)
               ON CONFLICT(handoff_id) DO UPDATE SET cloth_id=excluded.cloth_id,
                 from_device_id=excluded.from_device_id,to_device_id=excluded.to_device_id,
                 manifest_hash=excluded.manifest_hash,manifest_json=excluded.manifest_json,
                 status='received_unverified',received_at=excluded.received_at,verified_at=NULL""",
            (hid, cid, manifest.get("device_id", body.get("from_device_id")),
             h.server.config.get("device_id", body.get("to_device_id")),
             calculated, json.dumps(manifest, ensure_ascii=False), now),
        )
        for layer in manifest.get("layers", []):
            conn.execute(
                """INSERT INTO inbound_layers(handoff_id,cloth_id,source_press_id,x,y,thickness)
                   VALUES(?,?,?,?,?,?)""",
                (hid, cid, layer.get("press_id"), int(layer["x"]), int(layer["y"]), int(layer["thickness"])),
            )
        if pattern:
            conn.execute(
                """INSERT INTO cloth_tasks(cloth_id,batch_id,pattern_id,pattern_name,width,height,
                   target_cells_json,target_version,status,created_at,updated_at,note)
                   VALUES(?,?,?,?,?,?,?,?, 'received_unverified',?,?,'inbound handoff')
                   ON CONFLICT(cloth_id) DO UPDATE SET pattern_id=excluded.pattern_id,
                     pattern_name=excluded.pattern_name,width=excluded.width,height=excluded.height,
                     target_cells_json=excluded.target_cells_json,updated_at=excluded.updated_at""",
                (cid, manifest.get("batch_id"), pattern.get("pattern_id"), pattern.get("name"),
                 int(pattern["width"]), int(pattern["height"]),
                 json.dumps(pattern.get("cells", []), ensure_ascii=False),
                 int(pattern.get("version", 1)), now, now),
            )
        audit(conn, "device", "handoff", hid, "receive_unverified",
              {"cloth_id": cid, "hash": calculated, "layers": len(manifest.get("layers", []))}, now)
        conn.commit()
        return {"ok": True, "handoff_id": hid, "cloth_id": cid,
                "status": "received_unverified", "manifest_hash": calculated,
                "inbound_layer_rows": len(manifest.get("layers", [])),
                "next": "POST /api/handoffs/verify 核对原实压后才解锁压层"}


def verify_handoff(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    hid = body.get("handoff_id")
    if not hid:
        raise bad(400, "MISSING_FIELDS", "handoff_id is required")
    callback_ok = False
    callback_error = None
    with closing(connect(h.server.db_path)) as conn:
        row = conn.execute("SELECT * FROM inbound_handoffs WHERE handoff_id=?", (hid,)).fetchone()
        if not row:
            raise bad(404, "HANDOFF_NOT_RECEIVED", f"本机尚未接收交接单 {hid}")
        manifest = loads(row["manifest_json"], {})
        base = {k: v for k, v in manifest.items() if k != "manifest_hash"}
        calculated = manifest_hash(base)
        if calculated != row["manifest_hash"]:
            conn.execute("UPDATE inbound_handoffs SET status='rejected' WHERE handoff_id=?", (hid,))
            conn.commit()
            raise bad(409, "MANIFEST_VERIFY_FAILED", "原实压清单哈希核对失败，拒绝解锁")
        conn.execute(
            "UPDATE inbound_handoffs SET status='verified',verified_at=? WHERE handoff_id=?", (now, hid)
        )
        conn.execute("UPDATE cloth_tasks SET status='verified',updated_at=? WHERE cloth_id=?",
                     (now, row["cloth_id"]))
        audit(conn, "device", "handoff", hid, "verify_original_actual",
              {"cloth_id": row["cloth_id"], "hash": calculated}, now)
        conn.commit()
        wo_url = get_meta(conn, "workorder_base_url")
        cid = row["cloth_id"]
    if wo_url and body.get("callback_workorder", True):
        try:
            http_json("POST", f"{wo_url.rstrip('/')}/api/handoffs/{hid}/progress",
                      {"status": "verified"}, timeout=3)
            callback_ok = True
        except Exception as exc:  # noqa: BLE001
            callback_error = str(exc)
    with closing(connect(h.server.db_path)) as conn:
        state = cloth_state(conn, cid)
    return {"ok": True, "handoff_id": hid, "status": "verified",
            "manifest_hash": calculated, "workorder_callback_ok": callback_ok,
            "workorder_callback_error": callback_error, "cloth_state": state}


def device_qc_correction(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    cid = body.get("cloth_id")
    correction_id = body.get("correction_id") or short_id("QC")
    items = body.get("items") or body.get("corrections") or []
    reason = body.get("reason", "device QC actual-thickness correction")
    if not cid or not items:
        raise bad(400, "MISSING_FIELDS", "cloth_id and items are required")
    with closing(connect(h.server.db_path)) as conn:
        if not conn.execute("SELECT 1 FROM cloth_tasks WHERE cloth_id=?", (cid,)).fetchone():
            raise bad(404, "CLOTH_TASK_NOT_FOUND", cid)
        before = cloth_state(conn, cid)
        inserted = []
        for item in items:
            x, y = int(item["x"]), int(item["y"])
            delta = int(item["delta"]) if item.get("delta") is not None else int(item["new_value"]) - int(item["old_value"])
            try:
                conn.execute(
                    """INSERT INTO qc_corrections(correction_id,cloth_id,x,y,delta,old_value,new_value,
                       press_id,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?,?, 'device-qc',?)""",
                    (correction_id, cid, x, y, delta, item.get("old_value"), item.get("new_value"),
                     item.get("press_id"), reason, now),
                )
            except sqlite3.IntegrityError as exc:
                raise bad(409, "CORRECTION_DUPLICATE", f"correction {correction_id} at ({x},{y}) exists") from exc
            inserted.append({"x": x, "y": y, "delta": delta})
        audit(conn, "device", "qc_correction", correction_id, "correct_actual_thickness",
              {"cloth_id": cid, "items": inserted, "reason": reason}, now)
        conn.commit()
        after = cloth_state(conn, cid)
        return {"ok": True, "correction_id": correction_id, "cloth_id": cid, "items": inserted,
                "press_events_created": 0,
                "before_actual": before["actual_cells"], "after_actual": after["actual_cells"],
                "after_deviation": after["deviation"],
                "rule": "订正只改变有效实压厚度，不新增压痕、不重排历史"}


def record_waste(h: Any, body: dict[str, Any], now: str) -> dict[str, Any]:
    cid = body.get("cloth_id")
    locations = body.get("locations") or ([{ "x": body["x"], "y": body["y"] }] if body.get("x") is not None else [])
    reason = body.get("reason")
    if not cid or not reason or not locations:
        raise bad(400, "MISSING_FIELDS", "cloth_id, reason and locations are required")
    wid = body.get("waste_id") or short_id("WASTE")
    with closing(connect(h.server.db_path)) as conn:
        if not conn.execute("SELECT 1 FROM cloth_tasks WHERE cloth_id=?", (cid,)).fetchone():
            raise bad(404, "CLOTH_TASK_NOT_FOUND", cid)
        conn.execute(
            """INSERT INTO waste_pieces(waste_id,cloth_id,batch_id,locations_json,reason,
               related_press_id,severity,created_at) VALUES(?,?,?,?,?,?,?,?)""",
            (wid, cid, body.get("batch_id"), json.dumps(locations, ensure_ascii=False), reason,
             body.get("related_press_id"), body.get("severity", "waste"), now),
        )
        if body.get("mark_cloth_waste"):
            conn.execute("UPDATE cloth_tasks SET status='waste',updated_at=? WHERE cloth_id=?", (now, cid))
        audit(conn, "device", "waste", wid, "record_waste",
              {"cloth_id": cid, "locations": locations, "reason": reason}, now)
        conn.commit()
    return {"ok": True, "waste_id": wid, "cloth_id": cid, "locations": locations, "reason": reason,
            "immutable": True}


def deliver_cloth(h: Any, cid: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    with closing(connect(h.server.db_path)) as conn:
        state = cloth_state(conn, cid)
        if state["status"] == "delivered" and not body.get("redeliver"):
            prior = conn.execute("SELECT delivery_id FROM deliveries WHERE cloth_id=? ORDER BY created_at LIMIT 1", (cid,)).fetchone()
            raise bad(409, "DELIVERY_LOCKED", f"{cid} 已交付 {prior['delivery_id'] if prior else ''}，原交付版本不可覆盖")
        actual = {(r["x"], r["y"]): r["thickness"] for r in state["actual_cells"]}
        target_snapshot = {
            "pattern_id": state["pattern_id"], "name": state["pattern_name"],
            "width": state["width"], "height": state["height"],
            "cells": state["target_cells"], "version": state["target_version"],
        }
        deviation = build_deviation(state["width"], state["height"], state["target_cells"], actual)
        delivery_id = body.get("delivery_id") or short_id("DEL")
        total_press_count = int(conn.execute(
            "SELECT COUNT(*) c FROM press_events WHERE cloth_id=?", (cid,)).fetchone()["c"])
        inbound_press_count = int(conn.execute(
            "SELECT COUNT(DISTINCT source_press_id) c FROM inbound_layers WHERE cloth_id=? AND source_press_id IS NOT NULL",
            (cid,)).fetchone()["c"])
        press_count = total_press_count + inbound_press_count
        device_id = get_meta(conn, "device_id") or h.server.config.get("device_id")
        conn.execute(
            """INSERT INTO deliveries(delivery_id,cloth_id,device_id,target_version,target_snapshot_json,
               actual_snapshot_json,deviation_json,press_count,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (delivery_id, cid, device_id, state["target_version"],
             json.dumps(target_snapshot, ensure_ascii=False),
             json.dumps(state["actual_cells"], ensure_ascii=False),
             json.dumps(deviation, ensure_ascii=False), press_count, now),
        )
        conn.execute("UPDATE cloth_tasks SET status='delivered',updated_at=? WHERE cloth_id=?", (now, cid))
        audit(conn, "device", "delivery", delivery_id, "deliver",
              {"cloth_id": cid, "compliant": deviation["compliant"], "press_count": press_count}, now)
        conn.commit()
        wo_url = get_meta(conn, "workorder_base_url")

    sync = {"attempted": False, "ok": False, "error": None}
    if wo_url and body.get("sync_to_workorder", True):
        sync["attempted"] = True
        payload = {
            "delivery_id": delivery_id, "cloth_id": cid, "device_id": device_id,
            "target_version": state["target_version"], "target_snapshot": target_snapshot,
            "actual_cells": state["actual_cells"], "deviation": deviation,
            "press_count": press_count,
        }
        try:
            http_json("POST", f"{wo_url.rstrip('/')}/api/deliveries", payload, timeout=5)
            sync["ok"] = True
            with closing(connect(h.server.db_path)) as conn:
                conn.execute("UPDATE deliveries SET synced_at=? WHERE delivery_id=?", (now, delivery_id))
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            sync["error"] = str(exc)
    return {"ok": True, "delivery_id": delivery_id, "cloth_id": cid,
            "device_id": device_id, "press_count_total": press_count,
            "deviation": deviation, "workorder_sync": sync,
            "actual_cells": state["actual_cells"]}
