"""Work-order HTTP routes for the cut-and-assemble (裁拼) service.

All cutting state lives in the work-order SQLite database; boards and leftover
material are both handled here.  The router returns ``None`` for paths outside
``/api/cut/`` so :mod:`flocklab.routes_workorder` can chain it like the powder
router.

Concurrency / idempotency rules implemented here:

* Confirmation opens ``BEGIN IMMEDIATE``; two concurrent confirms contending
  for the same source cell are serialized by SQLite and the loser re-validates
  against the winner's committed gaps, failing with ``CONFIRMATION_STALE``.
* A successful confirmation is keyed by the teacher's business number
  (``confirm_id``).  Same number + same content replays the stored response;
  same number + different content is ``409 REQUEST_CONFLICT``.
* Shipping is likewise idempotent by ``ship_id`` and freezes thickness/deviation.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from . import cutting as ct
from .coords import canonical_json, manifest_hash as compute_manifest_hash
from .db import audit, begin_immediate, connect
from .quality import actual_map_from_cells, build_deviation
from .timeutil import now_iso, short_id
from .web import ApiError


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def bad(status: int, code: str, message: str, details: Any = None) -> ApiError:
    return ApiError(status, code, message, details)


def loads(value: Any, default: Any = None) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def content_hash(endpoint: str, body: Any) -> str:
    return hashlib.sha256(
        canonical_json({"endpoint": endpoint, "body": body})
    ).hexdigest()


def cell_key_list(cells: list[dict[str, Any]]) -> list[tuple[int, int]]:
    return [(int(c["x"]), int(c["y"])) for c in cells]


# --------------------------------------------------------------------------- #
# source state construction
# --------------------------------------------------------------------------- #

def thickness_map(conn: sqlite3.Connection, cloth_id: str) -> dict[tuple[int, int], int]:
    rows = conn.execute(
        "SELECT x,y,thickness FROM cut_cell_thickness WHERE cloth_id=?", (cloth_id,)
    ).fetchall()
    return {(r["x"], r["y"]): int(r["thickness"]) for r in rows}


def taken_set(conn: sqlite3.Connection, kind: str, source_id: str) -> set[tuple[int, int]]:
    return {
        (r["x"], r["y"])
        for r in conn.execute(
            "SELECT x,y FROM cut_taken_cells WHERE source_kind=? AND source_id=?",
            (kind, source_id),
        )
    }


def cloth_source(conn: sqlite3.Connection, row: sqlite3.Row) -> ct.Source:
    reuse = {(int(c["x"]), int(c["y"]))
             for c in loads(row["reuse_cells_json"], [])}
    taken = taken_set(conn, "cloth", row["cloth_id"])
    thick = thickness_map(conn, row["cloth_id"])
    available: dict[tuple[int, int], ct.SourceCell] = {}
    for key in reuse:
        if key in taken:
            continue
        x, y = key
        available[key] = ct.SourceCell(
            x=x, y=y, thickness=int(thick.get(key, 0)),
            origin_cloth_id=row["cloth_id"], origin_x=x, origin_y=y, lineage=[])
    return ct.Source("cloth", row["cloth_id"], row["width"], row["height"],
                     available, reuse=reuse)


def board_source(conn: sqlite3.Connection, row: sqlite3.Row) -> ct.Source:
    taken = taken_set(conn, "board", row["board_id"])
    thickness_cache: dict[str, dict[tuple[int, int], int]] = {}
    available: dict[tuple[int, int], ct.SourceCell] = {}
    for cell in conn.execute(
        "SELECT * FROM cut_board_cells WHERE board_id=? ORDER BY id", (row["board_id"],)
    ):
        key = (int(cell["x"]), int(cell["y"]))
        if key in taken:
            continue  # cut out by a later batch: the old board has a gap
        origin_cloth = cell["origin_cloth_id"]
        if origin_cloth not in thickness_cache:
            thickness_cache[origin_cloth] = thickness_map(conn, origin_cloth)
        t = thickness_cache[origin_cloth].get(
            (int(cell["origin_x"]), int(cell["origin_y"])),
            int(cell["thickness_at_cut"]))
        available[key] = ct.SourceCell(
            x=key[0], y=key[1], thickness=int(t),
            origin_cloth_id=origin_cloth,
            origin_x=int(cell["origin_x"]), origin_y=int(cell["origin_y"]),
            lineage=loads(cell["lineage_json"], []))
    return ct.Source("board", row["board_id"], row["width"], row["height"], available)


def build_sources(conn: sqlite3.Connection, body: dict[str, Any]) -> list[ct.Source]:
    raw_filter = body.get("sources")
    filt = raw_filter if isinstance(raw_filter, dict) else {}
    cloth_ids = filt.get("cloth_ids")
    if cloth_ids is None:
        cloth_ids = body.get("cloth_ids")
    board_ids = filt.get("board_ids")
    if board_ids is None:
        board_ids = body.get("board_ids")

    sources: list[ct.Source] = []
    if cloth_ids is not None:
        if not isinstance(cloth_ids, list) or not all(isinstance(v, str) for v in cloth_ids):
            raise bad(400, "BAD_SOURCE_FILTER", "sources.cloth_ids 必须是样布编号字符串列表")
        for cid in cloth_ids:
            row = conn.execute("SELECT * FROM cut_cloths WHERE cloth_id=?", (cid,)).fetchone()
            if row is None:
                raise bad(404, "CUT_CLOTH_NOT_FOUND", f"登记样布 {cid} 不存在，不能作为可选原料")
            sources.append(cloth_source(conn, row))
    else:
        for row in conn.execute("SELECT * FROM cut_cloths ORDER BY cloth_id").fetchall():
            sources.append(cloth_source(conn, row))

    if board_ids is not None:
        if not isinstance(board_ids, list) or not all(isinstance(v, str) for v in board_ids):
            raise bad(400, "BAD_SOURCE_FILTER", "sources.board_ids 必须是展板编号字符串列表")
        for bid in board_ids:
            row = conn.execute("SELECT * FROM cut_boards WHERE board_id=?", (bid,)).fetchone()
            if row is None:
                raise bad(404, "CUT_BOARD_NOT_FOUND", f"旧展板 {bid} 不存在，不能作为可选原料")
            if row["status"] == "shipped":
                raise bad(409, "BOARD_SHIPPED_EXCLUDED",
                          f"展板 {bid} 已发运，发运后的板退出可裁原料，不能再从它上面裁片")
            sources.append(board_source(conn, row))
    else:
        for row in conn.execute(
            "SELECT * FROM cut_boards WHERE status='assembled' ORDER BY board_id"
        ).fetchall():
            sources.append(board_source(conn, row))
    return sources


# --------------------------------------------------------------------------- #
# serializers
# --------------------------------------------------------------------------- #

def cloth_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    cid = row["cloth_id"]
    reuse = {(int(c["x"]), int(c["y"]))
             for c in loads(row["reuse_cells_json"], [])}
    taken = taken_set(conn, "cloth", cid)
    thick = thickness_map(conn, cid)
    cells = []
    for y in range(row["height"]):
        for x in range(row["width"]):
            key = (x, y)
            cells.append({
                "x": x, "y": y,
                "thickness": int(thick.get(key, 0)),
                "reuse_allowed": key in reuse,
                "taken": key in taken,
                "available": key in reuse and key not in taken,
            })
    retests = []
    for r in conn.execute(
        "SELECT * FROM cut_retests WHERE cloth_id=? ORDER BY rowid", (cid,)
    ).fetchall():
        retests.append({
            "retest_id": r["retest_id"], "items": loads(r["items_json"], []),
            "reason": r["reason"], "created_at": r["created_at"],
        })
    return {
        "cloth_id": cid,
        "device_id": row["device_id"],
        "note": row["note"],
        "width": row["width"],
        "height": row["height"],
        "manifest_hash": row["manifest_hash"],
        "registered_at": row["registered_at"],
        "reuse_cells": [{"x": x, "y": y} for x, y in sorted(reuse)],
        "cells": cells,
        "counts": {
            "grid_cells": row["width"] * row["height"],
            "reuse_cells": len(reuse),
            "taken_cells": len(taken & reuse),
            "available_cells": len(reuse - taken),
            "zero_thickness_reuse_cells": sum(
                1 for k in reuse - taken if int(thick.get(k, 0)) == 0),
            "retest_count": len(retests),
        },
        "retests": retests,
        "rule": "厚度以工单台最后接受的复测为准；已取走格位留下缺口，其余格仍可使用",
    }


def board_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    bid = row["board_id"]
    width, height = row["width"], row["height"]
    spec_cells = loads(row["cells_spec_json"], [])
    slots = loads(row["slots_json"], [])
    bounds = ct.target_map(spec_cells, width, height)
    taken_board = taken_set(conn, "board", bid)

    thickness_cache: dict[str, dict[tuple[int, int], int]] = {}
    cell_rows = {
        (int(c["x"]), int(c["y"])): c
        for c in conn.execute(
            "SELECT * FROM cut_board_cells WHERE board_id=? ORDER BY id", (bid,)
        ).fetchall()
    }

    view_cells: list[dict[str, Any]] = []
    actual: dict[tuple[int, int], int] = {}
    missing: list[dict[str, int]] = []
    for y in range(height):
        for x in range(width):
            key = (x, y)
            lo, hi = bounds[key]
            c = cell_rows.get(key)
            if c is None or key in taken_board:
                missing.append({"x": x, "y": y})
                view_cells.append({
                    "x": x, "y": y, "slot_id": None,
                    "lower": lo, "upper": hi,
                    "thickness": None, "status": "missing",
                    "provenance": None,
                })
                continue
            origin_cloth = c["origin_cloth_id"]
            if origin_cloth not in thickness_cache:
                thickness_cache[origin_cloth] = thickness_map(conn, origin_cloth)
            latest = int(thickness_cache[origin_cloth].get(
                (int(c["origin_x"]), int(c["origin_y"])),
                int(c["thickness_at_cut"])))
            actual[key] = latest
            status = "ok" if lo <= latest <= hi else ("under" if latest < lo else "over")
            view_cells.append({
                "x": x, "y": y, "slot_id": c["slot_id"],
                "lower": lo, "upper": hi,
                "thickness": latest,
                "thickness_at_cut": int(c["thickness_at_cut"]),
                "status": status,
                "provenance": {
                    "origin_cloth_id": origin_cloth,
                    "origin_x": int(c["origin_x"]),
                    "origin_y": int(c["origin_y"]),
                    "source_kind": c["source_kind"],
                    "source_id": c["source_id"],
                    "source_x": int(c["source_x"]),
                    "source_y": int(c["source_y"]),
                    "orientation": int(c["orientation"]),
                    "cut_id": c["cut_id"],
                    "lineage": loads(c["lineage_json"], []),
                },
            })

    deviation = build_deviation(width, height, spec_cells, actual)
    shipment_row = conn.execute(
        "SELECT * FROM cut_shipments WHERE board_id=?", (bid,)
    ).fetchone()
    shipment = None
    if shipment_row is not None:
        shipment = {
            "ship_id": shipment_row["ship_id"],
            "shipped_at": shipment_row["created_at"],
            "frozen_cells": loads(shipment_row["frozen_cells_json"], []),
            "deviation": loads(shipment_row["deviation_json"], {}),
        }

    return {
        "board_id": bid,
        "name": row["name"],
        "plan_id": row["plan_id"],
        "confirm_id": row["confirm_id"],
        "batch_id": row["batch_id"],
        "width": width,
        "height": height,
        "status": row["status"],
        "created_at": row["created_at"],
        "shipped_at": row["shipped_at"],
        "pattern_cells": spec_cells,
        "slots": slots,
        "coverage": {
            "filled_cells": width * height - len(missing),
            "total_cells": width * height,
            "complete": not missing,
            "missing_cells": missing,
        },
        "cells": view_cells,
        "deviation": deviation,
        "shipment": shipment,
        "latest_deviation": deviation,
        "rule": "每个现有格的厚度按最初样布编号+原始格位的最后接受复测实时计算；"
                "发运记录冻结当时厚度与偏差，迟到复测只改变 latest_deviation",
    }


def plan_dict(conn: sqlite3.Connection, row: sqlite3.Row, *, fresh: bool = False) -> dict[str, Any]:
    request = loads(row["request_json"], {})
    result: dict[str, Any] = {
        "plan_id": row["plan_id"],
        "batch_id": row["batch_id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "confirmed_at": row["confirmed_at"],
        "confirm_id": row["confirm_id"],
        "request": {
            "boards": request.get("boards"),
            "sources": request.get("sources"),
            "cloth_ids": request.get("cloth_ids"),
            "board_ids": request.get("board_ids"),
        },
        "boards": [ct.parse_board_spec(b, i).public()
                   for i, b in enumerate(request.get("boards") or [])],
        "assignments": loads(row["solution_json"], {}).get("assignments", [])
        if row["solution_json"] else [],
        "diagnostics": loads(row["diagnostics_json"], []),
    }
    solution = loads(row["solution_json"]) or {}
    if "source_usage" in solution:
        result["source_usage"] = solution["source_usage"]
        result["search_nodes"] = solution.get("search_nodes")
    if fresh and row["status"] == "feasible":
        boards = ct.parse_batch_boards(request)
        specs = {b.board_id: b for b in boards}
        issues, _ = validate_assignments(conn, specs, result["assignments"])
        result["fresh_check"] = {"valid": not issues, "issues": issues}
    return result


# --------------------------------------------------------------------------- #
# registration + retest
# --------------------------------------------------------------------------- #

def manifest_dimensions(manifest: dict[str, Any]) -> tuple[int, int, dict[tuple[int, int], int]]:
    pattern = manifest.get("pattern") if isinstance(manifest.get("pattern"), dict) else {}
    width = manifest.get("width") or pattern.get("width")
    height = manifest.get("height") or pattern.get("height")
    if not isinstance(width, int) or isinstance(width, bool) or not isinstance(height, int) \
            or isinstance(height, bool):
        raise bad(400, "BAD_MANIFEST", "封样清单必须包含整数 width/height（或 pattern.width/height）")
    if not (1 <= width <= ct.MAX_GRID and 1 <= height <= ct.MAX_GRID):
        raise bad(400, "BAD_MANIFEST_SIZE",
                  f"封样清单网格须在 1..{ct.MAX_GRID}，收到 {width}x{height}")
    actual = actual_map_from_cells(manifest.get("actual_cells") or [])
    for (x, y), t in actual.items():
        if not (0 <= x < width and 0 <= y < height):
            raise bad(400, "MANIFEST_CELL_OUT_OF_GRID",
                      f"封样清单实际厚度格 ({x},{y}) 超出 {width}x{height}")
        if t < 0:
            raise bad(400, "BAD_MANIFEST_THICKNESS", f"封样清单格 ({x},{y}) 厚度为负 {t}")
    return width, height, actual


def register_cloth(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    cid = str(body.get("cloth_id") or "").strip()
    if not cid:
        raise bad(400, "MISSING_FIELDS", "cloth_id 必填：已收回报废样布的最初样布编号")
    manifest = body.get("manifest")
    if not isinstance(manifest, dict):
        raise bad(400, "MISSING_MANIFEST",
                  "manifest 必填：对应的设备封样清单（含统一坐标与实际厚度 actual_cells）")
    raw_reuse = body.get("reuse_cells")
    if not isinstance(raw_reuse, list) or not raw_reuse:
        raise bad(400, "BAD_REUSE_CELLS", "reuse_cells 必须是非空列表：老师允许留用的格位")
    width, height, actual = manifest_dimensions(manifest)

    reuse: set[tuple[int, int]] = set()
    for i, raw in enumerate(raw_reuse):
        if not isinstance(raw, dict):
            raise bad(400, "BAD_REUSE_CELLS", f"reuse_cells[{i}] 必须是 {{x,y}} 对象")
        x, y = ct._as_int(raw.get("x"), f"reuse_cells[{i}].x"), ct._as_int(raw.get("y"), f"reuse_cells[{i}].y")
        if not (0 <= x < width and 0 <= y < height):
            raise bad(400, "REUSE_CELL_OUT_OF_GRID",
                      f"允许留用格位 ({x},{y}) 超出样布 {width}x{height}")
        reuse.add((x, y))
    reuse_json = json.dumps(
        [{"x": x, "y": y} for x, y in sorted(reuse)], ensure_ascii=False)
    manifest_hash_value = manifest.get("manifest_hash") or compute_manifest_hash(manifest)
    manifest_json = json.dumps(manifest, ensure_ascii=False)

    with connect(db_path) as conn:
        legacy = conn.execute("SELECT status FROM cloths WHERE cloth_id=?", (cid,)).fetchone()
        if legacy is not None and legacy["status"] == "delivered":
            raise bad(409, "CUT_CLOTH_DELIVERED",
                      f"样布 {cid} 在工单台已有已交付记录；已交付的样布不可登记为裁拼原料")
        existing = conn.execute("SELECT * FROM cut_cloths WHERE cloth_id=?", (cid,)).fetchone()
        if existing is not None:
            same_manifest = existing["manifest_hash"] == manifest_hash_value
            stored_reuse = [{"x": c["x"], "y": c["y"]}
                            for c in sorted(loads(existing["reuse_cells_json"], []),
                                            key=lambda d: (d["x"], d["y"]))]
            submitted_reuse = [{"x": x, "y": y} for x, y in sorted(reuse)]
            if same_manifest and stored_reuse == submitted_reuse:
                return {"ok": True, "idempotent": True,
                        "cloth": cloth_dict(conn, existing),
                        "note": "同一登记内容重复提交，返回原原料记录"}
            raise bad(409, "CUT_CLOTH_EXISTS",
                      f"样布 {cid} 已登记为裁拼原料；封样清单/留用格不可覆盖，"
                      "新的实测厚度请用 POST /api/cut/cloths/{cloth_id}/retest",
                      {"cloth_id": cid})
        conn.execute(
            """INSERT INTO cut_cloths(cloth_id,manifest_json,manifest_hash,device_id,
               width,height,reuse_cells_json,note,registered_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (cid, manifest_json, manifest_hash_value, body.get("device_id"),
             width, height, reuse_json, body.get("note", ""), now),
        )
        for y in range(height):
            for x in range(width):
                conn.execute(
                    """INSERT INTO cut_cell_thickness(cloth_id,x,y,thickness,source,updated_at)
                       VALUES(?,?,?,?, 'manifest',?)""",
                    (cid, x, y, int(actual.get((x, y), 0)), now),
                )
        audit(conn, "workorder", "cut_cloth", cid, "register_scrap_cloth",
              {"width": width, "height": height, "reuse_cells": len(reuse),
               "manifest_hash": manifest_hash_value,
               "zero_reuse_cells": sum(1 for p in reuse if int(actual.get(p, 0)) == 0)}, now)
        conn.commit()
        row = conn.execute("SELECT * FROM cut_cloths WHERE cloth_id=?", (cid,)).fetchone()
        cloth = cloth_dict(conn, row)
    return {"ok": True, "idempotent": False, "cloth": cloth}


def retest_cloth(db_path: str, cid: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    measurements = body.get("measurements") or body.get("items")
    if not isinstance(measurements, list) or not measurements:
        raise bad(400, "MISSING_MEASUREMENTS",
                  "measurements 必填：按最初样布编号和原始格位登记的新实测厚度列表")
    with connect(db_path) as conn:
        cloth = conn.execute("SELECT * FROM cut_cloths WHERE cloth_id=?", (cid,)).fetchone()
        if cloth is None:
            raise bad(404, "CUT_CLOTH_NOT_FOUND", f"登记样布 {cid} 不存在")
        items: list[dict[str, int]] = []
        seen: set[tuple[int, int]] = set()
        for i, raw in enumerate(measurements):
            if not isinstance(raw, dict):
                raise bad(400, "BAD_MEASUREMENT", f"measurements[{i}] 必须是对象")
            x = ct._as_int(raw["x"], f"measurements[{i}].x")
            y = ct._as_int(raw["y"], f"measurements[{i}].y")
            t = ct.validate_thickness(raw.get("thickness"), f"measurements[{i}].thickness")
            if not (0 <= x < cloth["width"] and 0 <= y < cloth["height"]):
                raise bad(400, "MEASUREMENT_OUT_OF_GRID",
                          f"复测格位 ({x},{y}) 超出 {cid} 的 {cloth['width']}x{cloth['height']} 原始坐标")
            if (x, y) in seen:
                raise bad(400, "DUPLICATE_MEASUREMENT_CELL", f"复测中格位 ({x},{y}) 重复")
            seen.add((x, y))
            items.append({"x": x, "y": y, "thickness": t})
        items.sort(key=lambda d: (d["y"], d["x"]))
        rid = str(body.get("retest_id") or short_id("RT"))
        hsh = content_hash("POST /api/cut/cloths/{cid}/retest",
                           {"retest_id": rid, "items": items,
                            "reason": body.get("reason")})
        existing = conn.execute("SELECT * FROM cut_retests WHERE retest_id=?", (rid,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != hsh:
                raise bad(409, "RETEST_CONFLICT",
                          f"复测编号 {rid} 已用于不同内容；同号改内容被拒绝",
                          {"retest_id": rid})
            return {"ok": True, "idempotent": True, "retest_id": rid, "cloth_id": cid,
                    "items": loads(existing["items_json"], []),
                    "accepted_at": existing["created_at"], "affected_boards": []}

        begin_immediate(conn)
        conn.execute(
            """INSERT INTO cut_retests(retest_id,cloth_id,items_json,content_hash,reason,created_at)
               VALUES(?,?,?,?,?,?)""",
            (rid, cid, json.dumps(items, ensure_ascii=False), hsh,
             body.get("reason", "late retest"), now),
        )
        for item in items:
            conn.execute(
                """INSERT INTO cut_cell_thickness(cloth_id,x,y,thickness,source,updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(cloth_id,x,y) DO UPDATE SET thickness=excluded.thickness,
                     source=excluded.source, updated_at=excluded.updated_at""",
                (cid, item["x"], item["y"], item["thickness"], f"retest:{rid}", now),
            )
        # Which currently-present board cells descend from the retested cells?
        retested = {(i["x"], i["y"]) for i in items}
        affected: list[dict[str, Any]] = []
        latest = thickness_map(conn, cid)
        for c in conn.execute(
            "SELECT c.*, b.status AS board_status FROM cut_board_cells c "
            "JOIN cut_boards b ON b.board_id=c.board_id "
            "WHERE c.origin_cloth_id=?", (cid,)
        ).fetchall():
            if (int(c["origin_x"]), int(c["origin_y"])) not in retested:
                continue
            if (int(c["x"]), int(c["y"])) in taken_set(conn, "board", c["board_id"]):
                continue  # that board cell was itself cut away into a later board
            affected.append({
                "board_id": c["board_id"],
                "board_status": c["board_status"],
                "board_cell": {"x": c["x"], "y": c["y"]},
                "slot_id": c["slot_id"],
                "origin_cell": {"x": c["origin_x"], "y": c["origin_y"]},
                "latest_thickness": int(latest.get(
                    (int(c["origin_x"]), int(c["origin_y"])), 0)),
                "provenance_chain_length": len(loads(c["lineage_json"], [])) + 1,
            })
        audit(conn, "workorder", "cut_retest", rid, "register_late_retest",
              {"cloth_id": cid, "items": items, "affected_board_cells": len(affected)}, now)
        conn.commit()
    return {"ok": True, "idempotent": False, "retest_id": rid, "cloth_id": cid,
            "items": items, "accepted_at": now,
            "rule": "按工单台最后接受的复测为准；所有沿原始出处追溯的展板格实时显示最新厚度",
            "affected_boards": affected}


# --------------------------------------------------------------------------- #
# planning
# --------------------------------------------------------------------------- #

def create_plan(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    boards = ct.parse_batch_boards(body)
    plan_id = str(body.get("plan_id") or short_id("CPLAN"))
    request_hash_value = content_hash("POST /api/cut/plans", body)
    request_json = json.dumps(body, ensure_ascii=False, sort_keys=True)
    with connect(db_path) as conn:
        existing = conn.execute("SELECT * FROM cut_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if existing is not None:
            if existing["request_hash"] == request_hash_value:
                result = plan_dict(conn, existing)
                result["idempotent"] = True
                return result
            raise bad(409, "PLAN_ID_EXISTS",
                      f"方案编号 {plan_id} 已用于不同的展板/原料内容；重新排请使用新的 plan_id",
                      {"plan_id": plan_id})
        sources = build_sources(conn, body)
        if not sources:
            raise bad(409, "NO_SOURCE_MATERIAL",
                      "当前工单台没有任何在手原料：请先登记报废样布，或保留未发运旧展板")
        outcome = ct.solve_batch(boards, sources)
        if outcome["feasible"]:
            status = "feasible"
            solution = {
                "assignments": outcome["assignments"],
                "source_usage": outcome["source_usage"],
                "search_nodes": outcome["search_nodes"],
            }
            solution_json = json.dumps(solution, ensure_ascii=False)
            diagnostics_json = json.dumps(outcome["diagnostics"], ensure_ascii=False)
        else:
            status = "unfulfillable"
            solution_json = None
            diagnostics_json = json.dumps(outcome["diagnostics"], ensure_ascii=False)
        conn.execute(
            """INSERT INTO cut_plans(plan_id,batch_id,request_json,request_hash,status,
               solution_json,diagnostics_json,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (plan_id, body.get("batch_id"), request_json, request_hash_value, status,
             solution_json, diagnostics_json, now),
        )
        audit(conn, "workorder", "cut_plan", plan_id,
              "solve_batch_" + status,
              {"boards": len(boards), "slots": sum(len(b.slots) for b in boards),
               "sources": [f"{s.kind}:{s.id}" for s in sources],
               "feasible": outcome["feasible"]}, now)
        conn.commit()
        row = conn.execute("SELECT * FROM cut_plans WHERE plan_id=?", (plan_id,)).fetchone()
        result = plan_dict(conn, row)
    result["ok"] = True
    result["feasible"] = outcome["feasible"]
    result["summary"] = {
        "board_count": len(boards),
        "slot_count": sum(len(b.slots) for b in boards),
        "assignment_count": len(outcome["assignments"]),
        "source_count": len(sources),
        "search_nodes": outcome["search_nodes"],
    }
    return result


# --------------------------------------------------------------------------- #
# confirmation validation + atomic apply
# --------------------------------------------------------------------------- #

def validate_assignments(
    conn: sqlite3.Connection,
    specs: dict[str, ct.BoardSpec],
    assignments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Re-check a stored solution against the CURRENT hand state.

    Returns ``(issues, enriched)`` where enriched carries current thickness and
    resolved ultimate origin per mounted cell.  Never mutates the database.
    """
    issues: list[dict[str, Any]] = []
    enriched: list[dict[str, Any]] = []
    for a in assignments:
        board_id = a["board_id"]
        slot_id = a["slot_id"]
        spec = specs.get(board_id)
        slot = spec.slot_by_id(slot_id) if spec else None
        assignment_issues: list[dict[str, Any]] = []
        current_maps: list[dict[str, Any]] = []

        expected: dict[tuple[int, int], dict[str, int]] = {}
        if slot is not None:
            try:
                for m in ct.maps_for_rect(slot, a["cut_rect"], int(a["orientation"])):
                    expected[(m["board_x"], m["board_y"])] = m
            except ApiError as exc:
                assignment_issues.append({"code": "GEOMETRY_CHANGED", "message": exc.message})
        stored = {(int(m["board_x"]), int(m["board_y"])): m
                  for m in a.get("mounted", [])}
        if len(expected) != len(stored):
            assignment_issues.append({
                "code": "GEOMETRY_CHANGED",
                "message": f"槽位 {board_id}/{slot_id} 映射格数与方案不符",
            })

        for key, em in expected.items():
            m = stored.get(key)
            if m is None or (int(m["source_x"]), int(m["source_y"])) != (
                em["source_x"], em["source_y"]
            ):
                assignment_issues.append({
                    "code": "GEOMETRY_CHANGED",
                    "board_cell": {"x": key[0], "y": key[1]},
                    "message": "方案的裁切/旋转映射与槽位矩形不一致",
                })
                continue
            sx, sy = int(m["source_x"]), int(m["source_y"])
            sk = (a["source_kind"], a["source_id"], sx, sy)
            taken = conn.execute(
                "SELECT 1 FROM cut_taken_cells WHERE source_kind=? AND source_id=? AND x=? AND y=?",
                sk,
            ).fetchone()
            if taken is not None:
                assignment_issues.append({
                    "code": "CELL_ALREADY_TAKEN",
                    "source": {"kind": a["source_kind"], "id": a["source_id"],
                               "x": sx, "y": sy},
                    "message": f"源格 {a['source_kind']}:{a['source_id']} ({sx},{sy}) "
                               "已被其他确认批次取走，源件该处已是缺口",
                })

            origin_cloth = m.get("origin_cloth_id") or a["source_id"]
            origin_x = int(m.get("origin_x", sx))
            origin_y = int(m.get("origin_y", sy))

            if a["source_kind"] == "cloth":
                crow = conn.execute(
                    "SELECT reuse_cells_json FROM cut_cloths WHERE cloth_id=?",
                    (a["source_id"],),
                ).fetchone()
                if crow is None:
                    assignment_issues.append({"code": "SOURCE_MISSING",
                                              "message": f"登记样布 {a['source_id']} 不存在"})
                else:
                    reuse = {(int(c["x"]), int(c["y"]))
                             for c in loads(crow["reuse_cells_json"], [])}
                    if (sx, sy) not in reuse:
                        assignment_issues.append({
                            "code": "CELL_NOT_REUSE_ALLOWED",
                            "source": {"id": a["source_id"], "x": sx, "y": sy},
                            "message": "该格不在老师允许留用格位清单内",
                        })
            else:
                brow = conn.execute(
                    "SELECT status FROM cut_boards WHERE board_id=?", (a["source_id"],)
                ).fetchone()
                if brow is None:
                    assignment_issues.append({"code": "SOURCE_MISSING",
                                              "message": f"旧展板 {a['source_id']} 不存在"})
                elif brow["status"] == "shipped":
                    assignment_issues.append({
                        "code": "SOURCE_SHIPPED",
                        "source_id": a["source_id"],
                        "message": f"旧展板 {a['source_id']} 已发运，退出可裁原料",
                    })
                cellrow = conn.execute(
                    "SELECT origin_cloth_id,origin_x,origin_y FROM cut_board_cells "
                    "WHERE board_id=? AND x=? AND y=?",
                    (a["source_id"], sx, sy),
                ).fetchone()
                if cellrow is None:
                    assignment_issues.append({
                        "code": "SOURCE_CELL_GONE",
                        "source": {"id": a["source_id"], "x": sx, "y": sy},
                        "message": "旧展板上该格位没有现有格（可能已是缺口）",
                    })
                else:
                    origin_cloth = cellrow["origin_cloth_id"]
                    origin_x = int(cellrow["origin_x"])
                    origin_y = int(cellrow["origin_y"])

            trow = conn.execute(
                "SELECT thickness FROM cut_cell_thickness WHERE cloth_id=? AND x=? AND y=?",
                (origin_cloth, origin_x, origin_y),
            ).fetchone()
            current_t = int(trow["thickness"]) if trow is not None else 0
            lo, hi = spec.bounds.get(key, (0, 0)) if spec else (0, 0)
            if not (lo <= current_t <= hi):
                assignment_issues.append({
                    "code": "THICKNESS_DRIFT",
                    "board_cell": {"x": key[0], "y": key[1]},
                    "required": {"min": lo, "max": hi},
                    "current_thickness": current_t,
                    "origin": {"cloth_id": origin_cloth, "x": origin_x, "y": origin_y},
                    "message": f"展板格 ({key[0]},{key[1]}) 要求厚度 [{lo},{hi}]，"
                               f"原始出处 {origin_cloth} ({origin_x},{origin_y}) "
                               f"最新实测厚度为 {current_t}，已不符合目标",
                })
            current_maps.append({
                "board_x": key[0], "board_y": key[1],
                "source_x": sx, "source_y": sy,
                "current_thickness": current_t,
                "origin_cloth_id": origin_cloth,
                "origin_x": origin_x, "origin_y": origin_y,
            })

        if assignment_issues:
            issues.append({"board_id": board_id, "slot_id": slot_id,
                           "issues": assignment_issues})
        enriched.append({"assignment": a, "maps": current_maps})
    return issues, enriched


def confirm_plan(db_path: str, plan_id: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    confirm_id = str(body.get("confirm_id") or body.get("request_id") or "").strip()
    if not confirm_id:
        raise bad(400, "MISSING_CONFIRM_ID",
                  "confirm_id 必填：老师确认整批裁拼的业务编号（重试同一编号返回原结果）")
    hash_body = {k: v for k, v in body.items() if k not in ("confirm_id", "request_id")}
    hsh = content_hash(f"POST /api/cut/plans/{plan_id}/confirm", hash_body)

    with connect(db_path) as conn:
        begin_immediate(conn)
        log_row = conn.execute(
            "SELECT * FROM cut_confirm_log WHERE confirm_id=?", (confirm_id,)
        ).fetchone()
        if log_row is not None:
            if log_row["content_hash"] != hsh:
                raise bad(409, "REQUEST_CONFLICT",
                          f"确认业务编号 {confirm_id} 已用于不同内容；同号改内容被拒绝，"
                          "原成功确认不重复落实",
                          {"confirm_id": confirm_id, "plan_id": plan_id})
            replay = json.loads(log_row["response_json"])
            replay["idempotent"] = True
            return replay

        plan = conn.execute("SELECT * FROM cut_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if plan is None:
            raise bad(404, "PLAN_NOT_FOUND", f"裁拼方案 {plan_id} 不存在")
        if plan["status"] != "feasible":
            raise bad(409, "PLAN_NOT_CONFIRMABLE",
                      f"方案 {plan_id} 当前状态为 {plan['status']}；只有 feasible 方案可以确认，"
                      "请重新排一批方案")
        request = loads(plan["request_json"], {})
        boards = ct.parse_batch_boards(request)
        specs = {b.board_id: b for b in boards}
        assignments = loads(plan["solution_json"], {}).get("assignments", [])

        issues, enriched = validate_assignments(conn, specs, assignments)
        if issues:
            raise bad(
                409, "CONFIRMATION_STALE",
                "整批确认失败：确认时存在已被取走的格或最新厚度不再达标的格；"
                "本批未落实任何裁切，源件与展板均未改变，请重新排方案",
                {"plan_id": plan_id, "confirm_id": confirm_id, "failed": issues},
            )

        current_by_key: dict[tuple[str, str, int, int], dict[str, Any]] = {}
        for item in enriched:
            a = item["assignment"]
            for m in item["maps"]:
                current_by_key[(a["board_id"], a["slot_id"],
                                m["board_x"], m["board_y"])] = m

        cut_records: list[dict[str, Any]] = []
        cut_id_by_slot: dict[tuple[str, str], str] = {}
        for a in assignments:
            cut_id = short_id("CUT")
            cut_id_by_slot[(a["board_id"], a["slot_id"])] = cut_id
            taken_cells = []
            for m in a["mounted"]:
                cur = current_by_key[(a["board_id"], a["slot_id"],
                                     int(m["board_x"]), int(m["board_y"]))]
                taken_cells.append({
                    "x": int(m["source_x"]), "y": int(m["source_y"]),
                    "thickness": cur["current_thickness"],
                    "origin_cloth_id": cur["origin_cloth_id"],
                    "origin_x": cur["origin_x"], "origin_y": cur["origin_y"],
                })
                try:
                    conn.execute(
                        """INSERT INTO cut_taken_cells(source_kind,source_id,x,y,cut_id,
                           plan_id,taken_at) VALUES(?,?,?,?,?,?,?)""",
                        (a["source_kind"], a["source_id"], int(m["source_x"]),
                         int(m["source_y"]), cut_id, plan_id, now),
                    )
                except sqlite3.IntegrityError as exc:
                    raise bad(409, "CELL_ALREADY_TAKEN",
                              f"并发确认争用同一片布：{a['source_kind']}:{a['source_id']} "
                              f"({m['source_x']},{m['source_y']}) 已被另一方取走",
                              {"source": {"kind": a["source_kind"], "id": a["source_id"]}}) from exc
            conn.execute(
                """INSERT INTO cut_events(cut_id,plan_id,confirm_id,batch_id,board_id,slot_id,
                   source_kind,source_id,orientation,cut_rect_json,taken_cells_json,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cut_id, plan_id, confirm_id, plan["batch_id"], a["board_id"], a["slot_id"],
                 a["source_kind"], a["source_id"], int(a["orientation"]),
                 json.dumps(a["cut_rect"], ensure_ascii=False),
                 json.dumps(taken_cells, ensure_ascii=False), now),
            )
            cut_records.append({
                "cut_id": cut_id, "board_id": a["board_id"], "slot_id": a["slot_id"],
                "source_kind": a["source_kind"], "source_id": a["source_id"],
                "cut_rect": a["cut_rect"], "orientation": int(a["orientation"]),
                "taken_cells": taken_cells,
            })

        # Create the new boards and their provenance-bearing cells in one tx.
        board_views: list[dict[str, Any]] = []
        for board in boards:
            if conn.execute("SELECT 1 FROM cut_boards WHERE board_id=?",
                            (board.board_id,)).fetchone():
                raise bad(409, "BOARD_ID_EXISTS",
                          f"展板编号 {board.board_id} 已存在；整批确认不能重复创建同号展板")
            board_assignments = [a for a in assignments if a["board_id"] == board.board_id]
            conn.execute(
                """INSERT INTO cut_boards(board_id,plan_id,confirm_id,batch_id,name,width,height,
                   cells_spec_json,slots_json,status,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?, 'assembled',?)""",
                (board.board_id, plan_id, confirm_id, plan["batch_id"], board.name,
                 board.width, board.height,
                 json.dumps(board.pattern_cells, ensure_ascii=False),
                 json.dumps([{"slot_id": s.slot_id, "x": s.x, "y": s.y, "w": s.w, "h": s.h}
                             for s in board.slots], ensure_ascii=False), now),
            )
            for a in board_assignments:
                cut_id = cut_id_by_slot[(board.board_id, a["slot_id"])]
                for m in a["mounted"]:
                    bx, by = int(m["board_x"]), int(m["board_y"])
                    cur = current_by_key[(board.board_id, a["slot_id"], bx, by)]
                    lineage: list[dict[str, Any]] = []
                    if a["source_kind"] == "board":
                        src_cell = conn.execute(
                            "SELECT lineage_json FROM cut_board_cells "
                            "WHERE board_id=? AND x=? AND y=?",
                            (a["source_id"], int(m["source_x"]), int(m["source_y"])),
                        ).fetchone()
                        if src_cell is not None:
                            lineage = loads(src_cell["lineage_json"], [])
                    lineage.append({
                        "step": len(lineage) + 1,
                        "cut_id": cut_id,
                        "source_kind": a["source_kind"],
                        "source_id": a["source_id"],
                        "cut_rect": a["cut_rect"],
                        "orientation": int(a["orientation"]),
                        "source_x": int(m["source_x"]),
                        "source_y": int(m["source_y"]),
                        "board_x": bx,
                        "board_y": by,
                    })
                    conn.execute(
                        """INSERT INTO cut_board_cells(board_id,slot_id,x,y,thickness_at_cut,
                           source_kind,source_id,source_x,source_y,origin_cloth_id,origin_x,
                           origin_y,orientation,cut_id,lineage_json,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (board.board_id, a["slot_id"], bx, by, cur["current_thickness"],
                         a["source_kind"], a["source_id"],
                         int(m["source_x"]), int(m["source_y"]),
                         cur["origin_cloth_id"], cur["origin_x"], cur["origin_y"],
                         int(a["orientation"]), cut_id,
                         json.dumps(lineage, ensure_ascii=False), now),
                    )
            brow = conn.execute("SELECT * FROM cut_boards WHERE board_id=?",
                                (board.board_id,)).fetchone()
            board_views.append(board_view(conn, brow))

        conn.execute(
            "UPDATE cut_plans SET status='confirmed',confirmed_at=?,confirm_id=? WHERE plan_id=?",
            (now, confirm_id, plan_id),
        )
        result = {
            "ok": True,
            "confirm_id": confirm_id,
            "plan_id": plan_id,
            "batch_id": plan["batch_id"],
            "confirmed_at": now,
            "cut_count": len(cut_records),
            "board_count": len(board_views),
            "cuts": cut_records,
            "boards": board_views,
            "rule": "全部裁切与新展板在同一事务一次落实；源件取走位置留缺口，其余格仍可使用",
        }
        conn.execute(
            """INSERT INTO cut_confirm_log(confirm_id,plan_id,content_hash,response_json,created_at)
               VALUES(?,?,?,?,?)""",
            (confirm_id, plan_id, hsh,
             json.dumps(result, ensure_ascii=False, sort_keys=True), now),
        )
        audit(conn, "workorder", "cut_confirm", confirm_id, "confirm_batch_cutting",
              {"plan_id": plan_id, "boards": len(board_views),
               "cuts": len(cut_records),
               "source_cells_taken": sum(len(c["taken_cells"]) for c in cut_records)}, now)
        conn.commit()
    return result


# --------------------------------------------------------------------------- #
# boards query + shipping
# --------------------------------------------------------------------------- #

def list_boards(db_path: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM cut_boards ORDER BY created_at, board_id").fetchall()
        return [board_view(conn, r) for r in rows]


def get_board(db_path: str, bid: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM cut_boards WHERE board_id=?", (bid,)).fetchone()
        if row is None:
            raise bad(404, "CUT_BOARD_NOT_FOUND", f"展板 {bid} 不存在")
        return board_view(conn, row)


def list_leftovers(db_path: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        sources: list[dict[str, Any]] = []
        for row in conn.execute("SELECT * FROM cut_cloths ORDER BY cloth_id").fetchall():
            src = cloth_source(conn, row)
            sources.append({
                "kind": "cloth", "id": row["cloth_id"],
                "width": row["width"], "height": row["height"],
                "available_cells": [
                    {"x": c.x, "y": c.y, "thickness": c.thickness}
                    for c in sorted(src.available.values(), key=lambda c: (c.y, c.x))
                ],
                "gap_cells": sorted(taken_set(conn, "cloth", row["cloth_id"]),
                                    key=lambda p: (p[1], p[0])),
            })
        for row in conn.execute(
            "SELECT * FROM cut_boards WHERE status='assembled' ORDER BY board_id"
        ).fetchall():
            src = board_source(conn, row)
            sources.append({
                "kind": "board", "id": row["board_id"],
                "width": row["width"], "height": row["height"],
                "available_cells": [
                    {"x": c.x, "y": c.y, "thickness": c.thickness,
                     "origin_cloth_id": c.origin_cloth_id,
                     "origin_x": c.origin_x, "origin_y": c.origin_y}
                    for c in sorted(src.available.values(), key=lambda c: (c.y, c.x))
                ],
                "gap_cells": sorted(taken_set(conn, "board", row["board_id"]),
                                    key=lambda p: (p[1], p[0])),
            })
        return {
            "ok": True,
            "sources": sources,
            "summary": {
                "source_count": len(sources),
                "available_cell_count": sum(len(s["available_cells"]) for s in sources),
                "gap_cell_count": sum(len(s["gap_cells"]) for s in sources),
            },
        }


def ship_board(db_path: str, bid: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    ship_id = str(body.get("ship_id") or body.get("delivery_id") or "").strip()
    if not ship_id:
        raise bad(400, "MISSING_SHIP_ID", "ship_id 必填：发运登记业务编号（重试同号返回原记录）")
    hsh = content_hash(f"POST /api/cut/boards/{bid}/ship",
                       {k: v for k, v in body.items()
                        if k not in ("ship_id", "delivery_id")})
    with connect(db_path) as conn:
        begin_immediate(conn)
        existing_ship = conn.execute(
            "SELECT * FROM cut_shipments WHERE ship_id=?", (ship_id,)).fetchone()
        if existing_ship is not None:
            if existing_ship["content_hash"] != hsh:
                raise bad(409, "REQUEST_CONFLICT",
                          f"发运编号 {ship_id} 已用于不同内容；同号改内容被拒绝")
            board = conn.execute("SELECT * FROM cut_boards WHERE board_id=?",
                                 (existing_ship["board_id"],)).fetchone()
            replay_shipment = {
                "ship_id": ship_id,
                "board_id": existing_ship["board_id"],
                "shipped_at": existing_ship["created_at"],
                "frozen_cells": loads(existing_ship["frozen_cells_json"], []),
                "deviation": loads(existing_ship["deviation_json"], {}),
            }
            return {"ok": True, "idempotent": True, "ship_id": ship_id,
                    "board_id": existing_ship["board_id"], "status": "shipped",
                    "shipped_at": existing_ship["created_at"],
                    "shipment": replay_shipment,
                    "board": board_view(conn, board) if board else None}
        row = conn.execute("SELECT * FROM cut_boards WHERE board_id=?", (bid,)).fetchone()
        if row is None:
            raise bad(404, "CUT_BOARD_NOT_FOUND", f"展板 {bid} 不存在")
        prior = conn.execute("SELECT ship_id FROM cut_shipments WHERE board_id=?",
                             (bid,)).fetchone()
        if prior is not None:
            raise bad(409, "BOARD_ALREADY_SHIPPED",
                      f"展板 {bid} 已用发运编号 {prior['ship_id']} 登记发运；不能重复发运")
        if row["status"] == "shipped":
            raise bad(409, "BOARD_ALREADY_SHIPPED", f"展板 {bid} 状态已是 shipped")

        view = board_view(conn, row)
        if not view["coverage"]["complete"]:
            raise bad(409, "SHIP_NOT_FULL",
                      f"展板 {bid} 尚未铺满：缺少 {len(view['coverage']['missing_cells'])} 个现有格"
                      f"（可能被后续再裁切取走形成缺口），不能发运",
                      {"missing_cells": view["coverage"]["missing_cells"]})
        deviation = view["deviation"]
        if not deviation["compliant"]:
            raise bad(409, "SHIP_THICKNESS_NOT_OK",
                      f"展板 {bid} 当前厚度未全部达标，不能登记发运；"
                      f"违规格 {len(deviation['violations'])} 个",
                      {"violations": deviation["violations"]})

        frozen_cells = [
            {
                "x": c["x"], "y": c["y"], "slot_id": c["slot_id"],
                "lower": c["lower"], "upper": c["upper"],
                "thickness": c["thickness"],
                "provenance": c["provenance"],
            } for c in view["cells"]
        ]
        shipment_snapshot = {
            "ship_id": ship_id, "board_id": bid, "shipped_at": now,
            "frozen_cells": frozen_cells, "deviation": deviation,
        }
        conn.execute(
            """INSERT INTO cut_shipments(ship_id,board_id,content_hash,frozen_cells_json,
               deviation_json,created_at) VALUES(?,?,?,?,?,?)""",
            (ship_id, bid, hsh, json.dumps(frozen_cells, ensure_ascii=False),
             json.dumps(deviation, ensure_ascii=False), now),
        )
        conn.execute(
            "UPDATE cut_boards SET status='shipped',shipped_at=?,shipment_json=? WHERE board_id=?",
            (now, json.dumps(shipment_snapshot, ensure_ascii=False), bid),
        )
        audit(conn, "workorder", "cut_shipment", ship_id, "ship_board",
              {"board_id": bid, "compliant": True,
               "cell_count": len(frozen_cells)}, now)
        conn.commit()
        shipped_row = conn.execute("SELECT * FROM cut_boards WHERE board_id=?", (bid,)).fetchone()
        final_view = board_view(conn, shipped_row)
    return {"ok": True, "ship_id": ship_id, "board_id": bid, "status": "shipped",
            "shipped_at": now, "shipment": shipment_snapshot,
            "board": final_view,
            "rule": "发运记录固定当时厚度与偏差；发运后展板退出可裁原料，迟到复测只更新 latest_deviation"}


def cut_state(db_path: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        def count(table: str, where: str = "") -> int:
            return conn.execute(f"SELECT COUNT(*) c FROM {table} {where}").fetchone()["c"]
        return {
            "ok": True,
            "service": "cut-and-assemble",
            "counts": {
                "cut_cloths": count("cut_cloths"),
                "cut_retests": count("cut_retests"),
                "cut_cell_thickness": count("cut_cell_thickness"),
                "cut_plans": count("cut_plans"),
                "cut_plans_feasible": count("cut_plans", "WHERE status='feasible'"),
                "cut_plans_unfulfillable": count("cut_plans", "WHERE status='unfulfillable'"),
                "cut_plans_confirmed": count("cut_plans", "WHERE status='confirmed'"),
                "cut_confirm_log": count("cut_confirm_log"),
                "cut_events": count("cut_events"),
                "cut_taken_cells": count("cut_taken_cells"),
                "cut_boards": count("cut_boards"),
                "cut_boards_assembled": count("cut_boards", "WHERE status='assembled'"),
                "cut_boards_shipped": count("cut_boards", "WHERE status='shipped'"),
                "cut_board_cells": count("cut_board_cells"),
                "cut_shipments": count("cut_shipments"),
            },
        }


# --------------------------------------------------------------------------- #
# router entry
# --------------------------------------------------------------------------- #

def route_cutting_workorder(h: Any, method: str, path: str,
                            query: dict[str, list[str]], body: Any) -> Any:
    if not path.startswith("/api/cut/"):
        return None
    db_path = h.server.db_path
    parts = [p for p in path.split("/") if p]
    now = now_iso()

    if path == "/api/cut/state" and method == "GET":
        return cut_state(db_path)

    if path == "/api/cut/cloths/register" and method == "POST":
        return register_cloth(db_path, body, now)
    if path == "/api/cut/cloths" and method == "GET":
        with connect(db_path) as conn:
            return [cloth_dict(conn, r)
                    for r in conn.execute("SELECT * FROM cut_cloths ORDER BY registered_at, cloth_id")]
    if len(parts) == 4 and parts[:3] == ["api", "cut", "cloths"] and method == "GET":
        cid = parts[3]
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM cut_cloths WHERE cloth_id=?", (cid,)).fetchone()
            if row is None:
                raise bad(404, "CUT_CLOTH_NOT_FOUND", f"登记样布 {cid} 不存在")
            return cloth_dict(conn, row)
    if (len(parts) == 5 and parts[:3] == ["api", "cut", "cloths"]
            and parts[4] == "retest" and method == "POST"):
        return retest_cloth(db_path, parts[3], body, now)

    if path == "/api/cut/leftovers" and method == "GET":
        return list_leftovers(db_path)

    if path == "/api/cut/plans" and method == "POST":
        return create_plan(db_path, body, now)
    if path == "/api/cut/plans" and method == "GET":
        with connect(db_path) as conn:
            return [plan_dict(conn, r)
                    for r in conn.execute("SELECT * FROM cut_plans ORDER BY created_at, plan_id")]
    if len(parts) == 4 and parts[:3] == ["api", "cut", "plans"] and method == "GET":
        pid = parts[3]
        with connect(db_path) as conn:
            row = conn.execute("SELECT * FROM cut_plans WHERE plan_id=?", (pid,)).fetchone()
            if row is None:
                raise bad(404, "PLAN_NOT_FOUND", f"裁拼方案 {pid} 不存在")
            return plan_dict(conn, row, fresh=True)
    if (len(parts) == 5 and parts[:3] == ["api", "cut", "plans"]
            and parts[4] == "confirm" and method == "POST"):
        return confirm_plan(db_path, parts[3], body, now)

    if path == "/api/cut/boards" and method == "GET":
        return list_boards(db_path)
    if len(parts) == 4 and parts[:3] == ["api", "cut", "boards"] and method == "GET":
        return get_board(db_path, parts[3])
    if (len(parts) == 5 and parts[:3] == ["api", "cut", "boards"]
            and parts[4] == "ship" and method == "POST"):
        return ship_board(db_path, parts[3], body, now)

    raise ApiError(404, "ROUTE_NOT_FOUND", f"cut route not found: {method} {path}")
