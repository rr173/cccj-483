"""HTTP routes and SQLite transactions for the frame-booking (压框预约) service.

All frame-booking state lives in the work-order SQLite database under ``fb_*``
tables; the router returns ``None`` outside ``/api/frame/`` so
:mod:`flocklab.routes_workorder` can chain it like the powder/cutting routers.

Concurrency and idempotency
---------------------------
Every mutating command opens ``BEGIN IMMEDIATE`` and runs the whole
acceptance / reconciliation / publication sequence in one transaction, so
concurrent bookings, downtime changes, plan publications and progress reports
serialize into one total order.  Business numbers (booking id, shift id,
downtime/change/revoke ids, report ids, optional request ids) are recorded in
``fb_request_log``: same number + same content replays the stored first
response; same number + different content is ``409 REQUEST_CONFLICT``.

The business clock is integer minutes and only moves forward.  Start reports
must match the scheduled start minute of a current-plan instruction; completion
of a move changes the frame position only then, and every progress event runs
the same reconcile/re-publish rule described in :mod:`flocklab.framebooking`.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from . import framebooking as fb
from .coords import canonical_json
from .db import audit, begin_immediate, connect
from .timeutil import now_iso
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


def _meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM fb_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row is not None else default


def _set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO fb_meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def current_clock(conn: sqlite3.Connection) -> int:
    return int(_meta(conn, "clock", "0") or 0)


def load_config(conn: sqlite3.Connection) -> fb.ShiftConfig:
    row = conn.execute("SELECT * FROM fb_shift ORDER BY opened_at LIMIT 1").fetchone()
    if row is None:
        raise bad(404, "SHIFT_NOT_OPEN",
                  "班次尚未开班：请先 POST /api/frame/shift/open 提交开班资料")
    body = loads(row["config_json"], {})
    return fb.parse_shift_open(body)


def check_idempotent_log(conn: sqlite3.Connection, scope: str, request_id: str,
                         hsh: str) -> dict[str, Any] | None:
    """Return the stored response for a replay, or raise on same-id/diff-content."""
    row = conn.execute(
        "SELECT * FROM fb_request_log WHERE scope=? AND request_id=?",
        (scope, request_id),
    ).fetchone()
    if row is None:
        return None
    if row["content_hash"] != hsh:
        raise bad(
            409, "REQUEST_CONFLICT",
            f"业务编号 {request_id}（{scope}）已用于不同内容；同号改内容被拒绝，"
            "原结果保持不变",
            {"scope": scope, "request_id": request_id},
        )
    replay = json.loads(row["response_json"])
    if isinstance(replay, dict):
        replay["idempotent"] = True
    return replay


def store_log(conn: sqlite3.Connection, scope: str, request_id: str, endpoint: str,
               hsh: str, response: dict[str, Any], now: str) -> None:
    conn.execute(
        """INSERT INTO fb_request_log(scope,request_id,endpoint,content_hash,
           response_json,created_at) VALUES(?,?,?,?,?,?)""",
        (scope, request_id, endpoint, hsh,
         json.dumps(response, ensure_ascii=False, sort_keys=True), now),
    )


def add_event(conn: sqlite3.Connection, at_minute: int | None, kind: str,
              ref: str | None, detail: dict[str, Any] | None, now: str) -> None:
    conn.execute(
        "INSERT INTO fb_events(at_minute,kind,ref,detail_json,created_at) "
        "VALUES(?,?,?,?,?)",
        (at_minute, kind, ref,
         json.dumps(detail or {}, ensure_ascii=False, sort_keys=True), now),
    )


# --------------------------------------------------------------------------- #
# serializers / views
# --------------------------------------------------------------------------- #

def op_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def downtime_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "downtime_id": row["downtime_id"],
        "station_id": row["station_id"],
        "start": row["start_min"],
        "end": row["end_min"],
        "note": row["note"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def station_view(conn: sqlite3.Connection, sid: str, name: str) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM fb_downtime WHERE station_id=? ORDER BY start_min, downtime_id",
        (sid,),
    ).fetchall()
    return {
        "station_id": sid,
        "name": name,
        "downtime": [downtime_dict(r) for r in rows],
        "active_downtime": [
            downtime_dict(r) for r in rows
            if r["status"] == "active"
            and r["start_min"] <= current_clock(conn) < r["end_min"]
        ],
    }


def frame_view(conn: sqlite3.Connection, row: sqlite3.Row, cfg: fb.ShiftConfig) -> dict[str, Any]:
    durations = loads(row["move_minutes_json"], {})
    transit = conn.execute(
        "SELECT * FROM fb_ops WHERE frame_id=? AND kind='move' AND status='started' "
        "ORDER BY actual_start DESC, rowid DESC LIMIT 1",
        (row["frame_id"],),
    ).fetchone()
    clock = current_clock(conn)
    view: dict[str, Any] = {
        "frame_id": row["frame_id"],
        "initial_station": row["initial_station"],
        "move_minutes": durations,
        "current_station": row["current_station"],
        "updated_at": row["updated_at"],
    }
    if transit is not None:
        est_end = int(transit["end_min"])
        busy_until = est_end if clock < est_end else cfg.shift_end
        view["location"] = {
            "state": "in_transit",
            "op_id": transit["op_id"],
            "from_station": transit["from_station"],
            "to_station": transit["to_station"],
            "scheduled_start": transit["start_min"],
            "scheduled_end": est_end,
            "actual_start": transit["actual_start"],
            "actual_end": transit["actual_end"],
            "clock": clock,
            "estimated_end_passed": clock >= est_end,
            "effective_busy_until": busy_until,
            "note": "搬运只占用该压框；实际完工登记后框才落到目的工位",
        }
    else:
        view["location"] = {
            "state": "at_station",
            "station": row["current_station"],
            "note": "框在该工位存放；同一工位可存放多副框，停用期间仍可取送",
        }
    last_move = conn.execute(
        "SELECT * FROM fb_ops WHERE frame_id=? AND kind='move' AND status='completed' "
        "ORDER BY actual_end DESC, rowid DESC LIMIT 1",
        (row["frame_id"],),
    ).fetchone()
    view["last_completed_move"] = op_dict(last_move) if last_move is not None else None
    return view


def booking_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    current_plan_id = _meta(conn, "current_plan_id")
    ops = []
    if current_plan_id:
        ops = [
            op_dict(r) for r in conn.execute(
                "SELECT * FROM fb_ops WHERE booking_id=? AND plan_id=? "
                "ORDER BY seq_in_plan, op_id",
                (row["booking_id"], current_plan_id),
            )
        ]
    class_ops = [o for o in ops if o["kind"] == "class"]
    progress = "scheduled"
    if row["status"] == "cancelled":
        progress = "cancelled"
    elif row["status"] == "finished" or any(o["status"] == "completed" for o in class_ops):
        progress = "completed"
    elif any(o["status"] == "started" for o in class_ops):
        progress = "in_class"
    elif row["status"] == "pending":
        progress = "pending_reschedule"
    elif any(o["status"] == "started" for o in ops):
        progress = "move_in_progress"
    return {
        "booking_id": row["booking_id"],
        "status": row["status"],
        "progress": progress,
        "request": loads(row["request_json"], {}),
        "window": {"start": row["window_start"], "end": row["window_end"],
                   "minutes": row["minutes"]},
        "options": loads(row["options_json"], []),
        "diagnostics": loads(row["diagnostics_json"], None),
        "current_ops": ops,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "cancelled_at": row["cancelled_at"],
        "cancel_reason": row["cancel_reason"],
    }


def plan_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    ops = [
        op_dict(r) for r in conn.execute(
            "SELECT * FROM fb_ops WHERE plan_id=? ORDER BY seq_in_plan, op_id",
            (row["plan_id"],),
        )
    ]
    return {
        "plan_id": row["plan_id"],
        "seq": row["seq"],
        "reason": row["reason"],
        "clock_at_publish": row["clock_at_publish"],
        "created_at": row["created_at"],
        "arrangement": loads(row["arrangement_json"], {}),
        "ops": ops,
    }


def current_plan_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    pid = _meta(conn, "current_plan_id")
    if not pid:
        return None
    return conn.execute("SELECT * FROM fb_plans WHERE plan_id=?", (pid,)).fetchone()


def build_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    shift_row = conn.execute("SELECT * FROM fb_shift ORDER BY opened_at LIMIT 1").fetchone()
    if shift_row is None:
        raise bad(404, "SHIFT_NOT_OPEN", "班次尚未开班")
    cfg = fb.parse_shift_open(loads(shift_row["config_json"], {}))
    clock = current_clock(conn)
    stations = [
        station_view(conn, s.station_id, s.name) for s in cfg.stations
    ]
    frames = [
        frame_view(conn, r, cfg)
        for r in conn.execute("SELECT * FROM fb_frames ORDER BY frame_id")
    ]
    bookings = [
        booking_view(conn, r)
        for r in conn.execute("SELECT * FROM fb_bookings ORDER BY created_at, booking_id")
    ]
    plan_row = current_plan_row(conn)
    plan = plan_dict(conn, plan_row) if plan_row is not None else None
    executable = [
        op_dict(r) for r in conn.execute(
            "SELECT * FROM fb_ops WHERE plan_id=? AND status IN ('scheduled','started') "
            "ORDER BY start_min, seq_in_plan, op_id",
            (plan_row["plan_id"],),
        )
    ] if plan_row is not None else []
    pending = [b for b in bookings if b["status"] == "pending"]
    return {
        "ok": True,
        "service": "frame-booking",
        "shift": {
            "shift_id": cfg.shift_id,
            "shift_end": cfg.shift_end,
            "business_clock": clock,
            "stations": stations,
            "limits": {"stations": fb.MAX_STATIONS, "frames": fb.MAX_FRAMES,
                       "bookings": fb.MAX_BOOKINGS},
        },
        "clock": clock,
        "frames": frames,
        "bookings": bookings,
        "current_plan": plan,
        "executable": executable,
        "pending_reschedule": pending,
        "counts": {
            "frames": len(frames),
            "bookings": len(bookings),
            "accepted": sum(1 for b in bookings if b["status"] == "accepted"),
            "pending": len(pending),
            "cancelled": sum(1 for b in bookings if b["status"] == "cancelled"),
            "finished": sum(1 for b in bookings if b["status"] == "finished"),
            "plans": conn.execute("SELECT COUNT(*) c FROM fb_plans").fetchone()["c"],
            "ops": conn.execute("SELECT COUNT(*) c FROM fb_ops").fetchone()["c"],
            "downtime_active": conn.execute(
                "SELECT COUNT(*) c FROM fb_downtime WHERE status='active'").fetchone()["c"],
        },
        "rules": [
            "一节课同一工位同一副框，区间左闭右开且完整落在老师窗口内，独占二者",
            "搬运只占用该压框；实际完工登记后框才留在目的工位；搬运实际时长不少于登记时长",
            "停用时段只阻挡上课，不阻挡取送框；同一工位可存放多副框",
            "只有新请求与全部已接受预约能一起兑现才接受并发布完整安排；未开始安排可挪动，已开始操作保留",
            "错过所排开始分钟或重排不齐时，未开始预约转待重排；有完整方案后才重新发布指令",
        ],
    }


# --------------------------------------------------------------------------- #
# solver input assembly + publication + reconciliation
# --------------------------------------------------------------------------- #

def build_solver_inputs(conn: sqlite3.Connection, cfg: fb.ShiftConfig,
                        include_pending: bool, now: str
                        ) -> tuple[int, list[fb.DowntimeInterval], dict[str, str],
                                   list[fb.StartedAnchor], list[fb.BookingSpec]]:
    clock = current_clock(conn)
    positions = {
        r["frame_id"]: r["current_station"]
        for r in conn.execute("SELECT frame_id, current_station FROM fb_frames")
    }
    downtimes = [
        fb.DowntimeInterval(r["downtime_id"], r["station_id"],
                            r["start_min"], r["end_min"])
        for r in conn.execute(
            "SELECT * FROM fb_downtime WHERE status='active' ORDER BY start_min")
    ]
    anchors = [
        fb.StartedAnchor(
            op_id=r["op_id"], kind=r["kind"], frame_id=r["frame_id"],
            start=r["start_min"], end=r["end_min"], clock=clock,
            station_id=r["station_id"], from_station=r["from_station"],
            to_station=r["to_station"],
        )
        for r in conn.execute("SELECT * FROM fb_ops WHERE status='started'")
    ]
    bookings: list[fb.BookingSpec] = []
    rows = conn.execute(
        "SELECT * FROM fb_bookings WHERE status IN ('accepted','pending') "
        "ORDER BY created_at, booking_id").fetchall()
    for r in rows:
        class_done = conn.execute(
            "SELECT 1 FROM fb_ops WHERE booking_id=? AND kind='class' "
            "AND status='completed' LIMIT 1", (r["booking_id"],)).fetchone()
        class_started = conn.execute(
            "SELECT 1 FROM fb_ops WHERE booking_id=? AND kind='class' "
            "AND status='started' LIMIT 1", (r["booking_id"],)).fetchone()
        if class_done:
            if r["status"] != "finished":
                conn.execute(
                    "UPDATE fb_bookings SET status='finished', updated_at=? "
                    "WHERE booking_id=?", (now, r["booking_id"]))
            continue
        if class_started:
            # The lesson itself is running: its anchor keeps resources; no new
            # class is planned for this booking.
            continue
        if not include_pending and r["status"] == "pending":
            continue
        options = tuple(
            (str(o["station_id"]), str(o["frame_id"]))
            for o in loads(r["options_json"], [])
        )
        bookings.append(fb.BookingSpec(
            r["booking_id"], int(r["window_start"]), int(r["window_end"]),
            int(r["minutes"]), options))
    return clock, downtimes, positions, anchors, bookings


def publish_arrangement(conn: sqlite3.Connection, cfg: fb.ShiftConfig,
                        solve: fb.SolveResult, reason: str, now: str, clock: int,
                        solved_booking_ids: list[str]) -> dict[str, Any]:
    seq = int(conn.execute("SELECT COALESCE(MAX(seq),0)+1 s FROM fb_plans")
              .fetchone()["s"])
    plan_id = f"FP-{seq:04d}"
    # Unstarted instructions from the previous arrangement are moved away;
    # started/completed operations are carried into the new arrangement.
    conn.execute(
        "UPDATE fb_ops SET status='withdrawn', invalid_reason='SUPERSEDED_BY_REPLAN', "
        "updated_at=? WHERE status='scheduled'", (now,))
    conn.execute(
        "UPDATE fb_ops SET plan_id=?, updated_at=? WHERE status IN ('started','completed')",
        (plan_id, now))

    specs: list[tuple[str, str | None, str, str | None, str | None, str | None,
                      int, int, int]] = []
    for m in solve.moves:
        specs.append(("move", m.serves_booking_id, m.frame_id, None,
                      m.from_station, m.to_station, m.start, m.end, m.duration))
    for c in solve.classes:
        specs.append(("class", c.booking.booking_id, c.frame_id, c.station_id,
                      None, None, c.start, c.end, c.booking.minutes))
    specs.sort(key=lambda x: (x[6], 0 if x[0] == "move" else 1, x[1] or "", x[2]))

    new_op_ids: list[str] = []
    for idx, (kind, bid, fid, sid, fs, ts, start, end, duration) in enumerate(specs, 1):
        op_id = f"OP-{seq:04d}-{idx:02d}"
        new_op_ids.append(op_id)
        conn.execute(
            """INSERT INTO fb_ops(op_id,plan_id,seq_in_plan,kind,booking_id,frame_id,
               station_id,from_station,to_station,start_min,end_min,duration,status,
               created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'scheduled',?,?)""",
            (op_id, plan_id, idx, kind, bid, fid, sid, fs, ts,
             start, end, duration, now, now),
        )

    arrangement = solve.arrangement()
    arrangement["plan_id"] = plan_id
    arrangement["new_op_ids"] = new_op_ids
    arrangement["carried_op_ids"] = [
        r["op_id"] for r in conn.execute(
            "SELECT op_id FROM fb_ops WHERE plan_id=? AND status IN ('started','completed') "
            "ORDER BY start_min, op_id", (plan_id,))
    ]
    conn.execute(
        "INSERT INTO fb_plans(plan_id,seq,reason,clock_at_publish,arrangement_json,"
        "created_at) VALUES(?,?,?,?,?,?)",
        (plan_id, seq, reason, clock,
         json.dumps(arrangement, ensure_ascii=False), now),
    )
    _set_meta(conn, "current_plan_id", plan_id)
    for bid in solved_booking_ids:
        conn.execute(
            "UPDATE fb_bookings SET status='accepted', diagnostics_json=NULL, "
            "updated_at=? WHERE booking_id=?", (now, bid))
    row = conn.execute("SELECT * FROM fb_plans WHERE plan_id=?", (plan_id,)).fetchone()
    return plan_dict(conn, row)


def pending_views(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        booking_view(conn, r)
        for r in conn.execute(
            "SELECT * FROM fb_bookings WHERE status='pending' ORDER BY updated_at, booking_id")
    ]


def reconcile(conn: sqlite3.Connection, cfg: fb.ShiftConfig, *, reason: str,
              include_pending: bool, now: str) -> dict[str, Any]:
    """Expire missed starts, re-solve the open set, publish or cascade pending."""
    clock = current_clock(conn)
    expired = conn.execute(
        "SELECT op_id, booking_id, kind FROM fb_ops "
        "WHERE status='scheduled' AND start_min < ? ORDER BY start_min, op_id",
        (clock,),
    ).fetchall()
    for r in expired:
        conn.execute(
            "UPDATE fb_ops SET status='invalid', invalid_reason='MISSED_SCHEDULED_START', "
            "updated_at=? WHERE op_id=?", (now, r["op_id"]))
        add_event(conn, clock, "op_expired", r["op_id"],
                  {"booking_id": r["booking_id"], "kind": r["kind"],
                   "reason": "missed scheduled start minute"}, now)

    clock, downtimes, positions, anchors, bookings = build_solver_inputs(
        conn, cfg, include_pending=include_pending, now=now)
    solve = fb.solve_schedule(
        cfg=cfg, clock=clock, downtimes=downtimes, positions=positions,
        anchors=anchors, bookings=bookings)

    outcome: dict[str, Any] = {
        "clock": clock,
        "reason": reason,
        "expired_op_ids": [r["op_id"] for r in expired],
        "solved_booking_ids": [b.booking_id for b in bookings],
    }
    if solve.feasible:
        plan = publish_arrangement(
            conn, cfg, solve, reason=reason, now=now, clock=clock,
            solved_booking_ids=[b.booking_id for b in bookings])
        outcome.update({"published": True, "plan": plan,
                        "pending_reschedule": pending_views(conn)})
        add_event(conn, clock, "plan_published", plan["plan_id"],
                 {"reason": reason, "new_ops": len(plan["arrangement"].get("new_op_ids", [])),
                  "bookings": outcome["solved_booking_ids"]}, now)
        return outcome

    # No complete plan: every not-yet-started booking in the solved set goes
    # to pending and its unstarted instructions are pulled.
    diag_by_bid = {d.get("booking_id"): d for d in solve.diagnostics}
    for b in bookings:
        diag = diag_by_bid.get(b.booking_id) or {
            "booking_id": b.booking_id, "code": "BOOKING_NOT_FEASIBLE",
            "message": "当前资源与时间窗下整组预约无法一起兑现"}
        conn.execute(
            "UPDATE fb_bookings SET status='pending', diagnostics_json=?, updated_at=? "
            "WHERE booking_id=?",
            (json.dumps(diag, ensure_ascii=False), now, b.booking_id))
    conn.execute(
        "UPDATE fb_ops SET status='withdrawn', invalid_reason='INFEASIBLE_RESCHEDULE', "
        "updated_at=? WHERE status='scheduled'", (now,))
    plan_row = current_plan_row(conn)
    outcome.update({
        "published": False,
        "diagnostics": solve.diagnostics,
        "nodes": solve.nodes,
        "pending_reschedule": pending_views(conn),
        "current_plan": plan_dict(conn, plan_row) if plan_row is not None else None,
    })
    add_event(conn, clock, "reschedule_blocked", None,
              {"reason": reason, "pending": [b.booking_id for b in bookings]}, now)
    return outcome


def public_outcome(outcome: dict[str, Any]) -> dict[str, Any]:
    """Trim reconcile output for command responses (keep the plan)."""
    return outcome


# --------------------------------------------------------------------------- #
# command handlers
# --------------------------------------------------------------------------- #

def open_shift(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    cfg = fb.parse_shift_open(body)
    endpoint = "POST /api/frame/shift/open"
    hsh = content_hash(endpoint, body)
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = check_idempotent_log(conn, "shift", cfg.shift_id, hsh)
        if replay is not None:
            return replay
        if conn.execute("SELECT 1 FROM fb_shift WHERE shift_id=?",
                        (cfg.shift_id,)).fetchone():
            raise bad(409, "SHIFT_ALREADY_OPEN",
                      f"班次 {cfg.shift_id} 已开班；开班资料不可覆盖，同号同内容重放返回原结果")
        # Soft linkage with the existing device registry: when the work-order
        # already knows DEV-A/DEV-B, station ids must be registered devices.
        registered = {r["device_id"] for r in conn.execute(
            "SELECT device_id FROM devices").fetchall()}
        if registered:
            missing = [s.station_id for s in cfg.stations if s.station_id not in registered]
            if missing:
                raise bad(400, "UNREGISTERED_STATION_DEVICE",
                          f"工位编号必须使用已注册设备编号；未注册：{missing}",
                          {"registered": sorted(registered)})
        conn.execute(
            """INSERT INTO fb_shift(shift_id,shift_end,stations_json,config_json,opened_at)
               VALUES(?,?,?,?,?)""",
            (cfg.shift_id, cfg.shift_end,
             json.dumps([{"station_id": s.station_id, "name": s.name}
                         for s in cfg.stations], ensure_ascii=False),
             json.dumps(body, ensure_ascii=False), now),
        )
        for f in cfg.frames:
            durations = {fb.move_key(a, b): d for (a, b), d in f.move_minutes.items()}
            conn.execute(
                """INSERT INTO fb_frames(frame_id,initial_station,current_station,
                   move_minutes_json,created_at,updated_at) VALUES(?,?,?,?,?,?)""",
                (f.frame_id, f.initial_station, f.initial_station,
                 json.dumps(durations, ensure_ascii=False), now, now),
            )
        _set_meta(conn, "clock", 0)
        add_event(conn, 0, "shift_opened", cfg.shift_id,
                  {"stations": cfg.station_ids,
                   "frames": [f.frame_id for f in cfg.frames],
                   "shift_end": cfg.shift_end}, now)
        audit(conn, "workorder", "frame_shift", cfg.shift_id, "open",
              {"stations": cfg.station_ids, "frames": [f.frame_id for f in cfg.frames]}, now)
        overview = build_overview(conn)
        response = {
            "ok": True, "idempotent": False,
            "shift_id": cfg.shift_id, "shift_end": cfg.shift_end,
            "clock": 0,
            "shift": overview["shift"],
            "frames": overview["frames"],
            "overview_path": "/api/frame/overview",
            "rule": "开班资料固定每副框初始工位与双向搬运时长；后续预约只在该班次内排程",
        }
        store_log(conn, "shift", cfg.shift_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def create_booking(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    endpoint = "POST /api/frame/bookings"
    with connect(db_path) as conn:
        begin_immediate(conn)
        cfg = load_config(conn)
        booking = fb.parse_booking(body, cfg)
        hsh = content_hash(endpoint, body)
        replay = check_idempotent_log(conn, "booking", booking.booking_id, hsh)
        if replay is not None:
            return replay
        if conn.execute("SELECT 1 FROM fb_bookings WHERE booking_id=?",
                        (booking.booking_id,)).fetchone():
            raise bad(409, "BOOKING_ID_EXISTS",
                      f"预约编号 {booking.booking_id} 已存在；同号改内容请使用新编号")
        active = conn.execute(
            "SELECT COUNT(*) c FROM fb_bookings WHERE status!='cancelled'").fetchone()["c"]
        if active >= fb.MAX_BOOKINGS:
            raise bad(409, "BOOKING_LIMIT_REACHED",
                      f"一个班次最多 {fb.MAX_BOOKINGS} 项预约（含待重排与已完成）；"
                      "请先取消未开工预约或使用新班次",
                      {"max": fb.MAX_BOOKINGS, "active": active})

        conn.execute(
            """INSERT INTO fb_bookings(booking_id,request_json,window_start,window_end,
               minutes,options_json,status,created_at,updated_at)
               VALUES(?,?,?,?,?,?, 'accepted',?,?)""",
            (booking.booking_id,
             json.dumps(body, ensure_ascii=False),
             booking.window_start, booking.window_end, booking.minutes,
             json.dumps([{"station_id": s, "frame_id": f} for s, f in booking.options],
                        ensure_ascii=False), now, now),
        )
        clock, downtimes, positions, anchors, open_bookings = build_solver_inputs(
            conn, cfg, include_pending=False, now=now)
        solve = fb.solve_schedule(
            cfg=cfg, clock=clock, downtimes=downtimes, positions=positions,
            anchors=anchors, bookings=open_bookings)
        if not solve.feasible:
            # Raising rolls back the tentative booking insert; the old arrangement
            # stays exactly as published.
            raise bad(
                409, "BOOKING_NOT_FULFILLABLE",
                f"新预约 {booking.booking_id} 与所有已接受预约无法一起兑现；"
                "本次请求未被接受，已有安排不变",
                {"clock": clock, "diagnostics": solve.diagnostics,
                 "nodes": solve.nodes},
            )
        plan = publish_arrangement(
            conn, cfg, solve, reason=f"booking_accept:{booking.booking_id}",
            now=now, clock=clock,
            solved_booking_ids=[b.booking_id for b in open_bookings])
        add_event(conn, clock, "booking_accepted", booking.booking_id,
                  {"plan_id": plan["plan_id"],
                   "class_start": next(
                       (c["start"] for c in plan["arrangement"]["classes"]
                        if c["booking_id"] == booking.booking_id), None)}, now)
        audit(conn, "workorder", "frame_booking", booking.booking_id, "accept",
              {"plan_id": plan["plan_id"], "window": [booking.window_start, booking.window_end],
               "minutes": booking.minutes}, now)
        response = {
            "ok": True, "idempotent": False,
            "booking_id": booking.booking_id, "accepted": True,
            "clock": clock,
            "plan": plan,
            "arrangement": plan["arrangement"],
            "pending_reschedule": pending_views(conn),
            "rule": "新请求与全部已接受预约联合求解成功后才接受，并发布覆盖全部安排的新版本",
        }
        store_log(conn, "booking", booking.booking_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def cancel_booking(db_path: str, bid: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    cancel_id = str(body.get("cancel_id") or body.get("request_id") or f"CANCEL-{bid}")
    endpoint = f"POST /api/frame/bookings/{bid}/cancel"
    hsh = content_hash(endpoint, body)
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = check_idempotent_log(conn, "cancel", cancel_id, hsh)
        if replay is not None:
            return replay
        row = conn.execute("SELECT * FROM fb_bookings WHERE booking_id=?", (bid,)).fetchone()
        if row is None:
            raise bad(404, "BOOKING_NOT_FOUND", f"预约 {bid} 不存在")
        if row["status"] == "cancelled":
            return {"ok": True, "idempotent": True, "booking_id": bid,
                    "status": "cancelled", "cancel_id": cancel_id}
        if conn.execute(
                "SELECT 1 FROM fb_ops WHERE booking_id=? AND kind='class' "
                "AND status='completed' LIMIT 1", (bid,)).fetchone():
            raise bad(409, "BOOKING_FINISHED", f"预约 {bid} 的上课已完工，不能取消")
        if conn.execute(
                "SELECT 1 FROM fb_ops WHERE booking_id=? AND kind='class' "
                "AND status='started' LIMIT 1", (bid,)).fetchone():
            raise bad(409, "BOOKING_CLASS_STARTED",
                      f"预约 {bid} 的上课已经开始；已开始的操作保留，不能取消")
        reason = str(body.get("reason") or "teacher cancel before start")
        conn.execute(
            "UPDATE fb_bookings SET status='cancelled', cancelled_at=?, cancel_reason=?, "
            "updated_at=? WHERE booking_id=?", (now, reason, now, bid))
        withdrawn = conn.execute(
            "UPDATE fb_ops SET status='withdrawn', invalid_reason='BOOKING_CANCELLED', "
            "updated_at=? WHERE booking_id=? AND status='scheduled'",
            (now, bid))
        add_event(conn, current_clock(conn), "booking_cancelled", bid,
                  {"cancel_id": cancel_id, "reason": reason}, now)
        audit(conn, "workorder", "frame_booking", bid, "cancel",
              {"cancel_id": cancel_id, "reason": reason}, now)
        cfg = load_config(conn)
        outcome = reconcile(conn, cfg, reason=f"cancel:{bid}",
                            include_pending=True, now=now)
        response = {
            "ok": True, "idempotent": False, "booking_id": bid,
            "status": "cancelled", "cancel_id": cancel_id, "reason": reason,
            "reconcile": outcome,
            "rule": "取消未开工预约会撤下其尚未开始的指令；已开始的搬运/上课保留并继续占用至实际完工",
        }
        store_log(conn, "cancel", cancel_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def register_downtime(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    endpoint = "POST /api/frame/downtime"
    with connect(db_path) as conn:
        begin_immediate(conn)
        cfg = load_config(conn)
        interval = fb.parse_downtime(body, cfg)
        hsh = content_hash(endpoint, body)
        replay = check_idempotent_log(conn, "downtime", interval.downtime_id, hsh)
        if replay is not None:
            return replay
        if conn.execute("SELECT 1 FROM fb_downtime WHERE downtime_id=?",
                        (interval.downtime_id,)).fetchone():
            raise bad(409, "DOWNTIME_EXISTS",
                      f"停用时段 {interval.downtime_id} 已存在；变更请走 /change，"
                      "同号改内容会被幂等校验拒绝")
        conn.execute(
            """INSERT INTO fb_downtime(downtime_id,station_id,start_min,end_min,note,
               status,created_at,updated_at) VALUES(?,?,?,?,?, 'active',?,?)""",
            (interval.downtime_id, interval.station_id, interval.start, interval.end,
             body.get("note"), now, now),
        )
        add_event(conn, interval.start, "downtime_registered", interval.downtime_id,
                  {"station_id": interval.station_id,
                   "start": interval.start, "end": interval.end}, now)
        audit(conn, "workorder", "frame_downtime", interval.downtime_id, "register",
              {"station_id": interval.station_id, "start": interval.start,
               "end": interval.end}, now)
        outcome = reconcile(conn, cfg, reason=f"downtime_register:{interval.downtime_id}",
                            include_pending=True, now=now)
        row = conn.execute("SELECT * FROM fb_downtime WHERE downtime_id=?",
                           (interval.downtime_id,)).fetchone()
        response = {"ok": True, "idempotent": False,
                    "downtime": downtime_dict(row), "reconcile": outcome,
                    "rule": "停用时段只阻挡上课；搬运与取送框不受影响"}
        store_log(conn, "downtime", interval.downtime_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def change_downtime(db_path: str, did: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    change_id = str(body.get("change_id") or body.get("request_id") or "").strip()
    if not change_id:
        raise bad(400, "MISSING_CHANGE_ID",
                  "change_id 必填：变更停用时段的业务编号（同号重放返回原结果）")
    endpoint = f"POST /api/frame/downtime/{did}/change"
    hsh = content_hash(endpoint, body)
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = check_idempotent_log(conn, "fb-change", change_id, hsh)
        if replay is not None:
            return replay
        row = conn.execute("SELECT * FROM fb_downtime WHERE downtime_id=?", (did,)).fetchone()
        if row is None:
            raise bad(404, "DOWNTIME_NOT_FOUND", f"停用时段 {did} 不存在")
        if row["status"] == "revoked":
            raise bad(409, "DOWNTIME_REVOKED",
                      f"停用时段 {did} 已撤销；请登记新的停用时段编号")
        cfg = load_config(conn)
        change_body = {
            **body,
            "downtime_id": did,
            "station_id": body.get("station_id") or row["station_id"],
        }
        interval = fb.parse_downtime(change_body, cfg, downtime_id=did)
        conn.execute(
            "UPDATE fb_downtime SET station_id=?, start_min=?, end_min=?, note=?, "
            "updated_at=? WHERE downtime_id=?",
            (interval.station_id, interval.start, interval.end,
             body.get("note", row["note"]), now, did),
        )
        conn.execute(
            """INSERT INTO fb_downtime_changes(change_id,downtime_id,start_min,end_min,
               content_hash,response_json,created_at) VALUES(?,?,?,?,?,?,?)""",
            (change_id, did, interval.start, interval.end, hsh, None, now),
        )
        add_event(conn, interval.start, "downtime_changed", did,
                  {"change_id": change_id, "station_id": interval.station_id,
                   "start": interval.start, "end": interval.end}, now)
        audit(conn, "workorder", "frame_downtime", did, "change",
              {"change_id": change_id, "start": interval.start, "end": interval.end}, now)
        outcome = reconcile(conn, cfg, reason=f"downtime_change:{change_id}",
                            include_pending=True, now=now)
        updated = conn.execute("SELECT * FROM fb_downtime WHERE downtime_id=?",
                               (did,)).fetchone()
        response = {"ok": True, "idempotent": False, "change_id": change_id,
                    "downtime": downtime_dict(updated), "reconcile": outcome,
                    "rule": "变更停用时段会撤下尚未开始的指令并按新时段重排；已开始操作保留"}
        conn.execute("UPDATE fb_downtime_changes SET response_json=? WHERE change_id=?",
                     (json.dumps(response, ensure_ascii=False, sort_keys=True), change_id))
        store_log(conn, "fb-change", change_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def revoke_downtime(db_path: str, did: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    revoke_id = str(body.get("revoke_id") or body.get("request_id") or f"REVOKE-{did}")
    endpoint = f"POST /api/frame/downtime/{did}/revoke"
    hsh = content_hash(endpoint, body)
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = check_idempotent_log(conn, "fb-revoke", revoke_id, hsh)
        if replay is not None:
            return replay
        row = conn.execute("SELECT * FROM fb_downtime WHERE downtime_id=?", (did,)).fetchone()
        if row is None:
            raise bad(404, "DOWNTIME_NOT_FOUND", f"停用时段 {did} 不存在")
        if row["status"] == "revoked":
            return {"ok": True, "idempotent": True, "downtime_id": did,
                    "status": "revoked", "revoke_id": revoke_id}
        reason = str(body.get("reason") or "downtime revoked")
        conn.execute("UPDATE fb_downtime SET status='revoked', note=?, updated_at=? "
                     "WHERE downtime_id=?", (reason, now, did))
        add_event(conn, current_clock(conn), "downtime_revoked", did,
                  {"revoke_id": revoke_id, "reason": reason}, now)
        audit(conn, "workorder", "frame_downtime", did, "revoke",
              {"revoke_id": revoke_id, "reason": reason}, now)
        cfg = load_config(conn)
        outcome = reconcile(conn, cfg, reason=f"downtime_revoke:{revoke_id}",
                            include_pending=True, now=now)
        updated = conn.execute("SELECT * FROM fb_downtime WHERE downtime_id=?",
                               (did,)).fetchone()
        response = {"ok": True, "idempotent": False, "revoke_id": revoke_id,
                    "downtime": downtime_dict(updated), "reconcile": outcome}
        store_log(conn, "fb-revoke", revoke_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def advance_clock(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    endpoint = "POST /api/frame/clock/advance"
    with connect(db_path) as conn:
        begin_immediate(conn)
        cfg = load_config(conn)
        raw_to = body.get("to", body.get("minute"))
        to = fb.as_int(raw_to, "to", minimum=0, maximum=cfg.shift_end)
        clock = current_clock(conn)
        if to < clock:
            raise bad(409, "CLOCK_BACKWARDS",
                      f"业务分钟不得倒退：当前已推进到 {clock}，不能报到 {to}",
                      {"clock": clock, "to": to})
        advance_id = str(body.get("advance_id") or body.get("request_id") or "").strip()
        hsh = content_hash(endpoint, body)
        if advance_id:
            replay = check_idempotent_log(conn, "clock", advance_id, hsh)
            if replay is not None:
                return replay
        _set_meta(conn, "clock", to)
        add_event(conn, to, "clock_advance", advance_id or None,
                  {"from": clock, "to": to}, now)
        outcome = reconcile(conn, cfg, reason="clock_advance",
                            include_pending=True, now=now)
        response = {"ok": True, "idempotent": False, "clock": to,
                    "previous_clock": clock, "advance_id": advance_id or None,
                    "reconcile": outcome}
        if advance_id:
            store_log(conn, "clock", advance_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def replan(db_path: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    request_id = str(body.get("request_id") or body.get("replan_id") or "").strip()
    endpoint = "POST /api/frame/replan"
    hsh = content_hash(endpoint, body)
    with connect(db_path) as conn:
        begin_immediate(conn)
        if request_id:
            replay = check_idempotent_log(conn, "replan", request_id, hsh)
            if replay is not None:
                return replay
        cfg = load_config(conn)
        outcome = reconcile(conn, cfg, reason="teacher_replan",
                            include_pending=True, now=now)
        response = {"ok": True, "idempotent": False, "request_id": request_id or None,
                    "published": outcome["published"], **outcome}
        if request_id:
            store_log(conn, "replan", request_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def _parse_report_minute(body: dict[str, Any], *names: str) -> int:
    for name in names:
        if body.get(name) is not None:
            return fb.as_int(body[name], name, minimum=0, maximum=fb.MAX_SHIFT_MINUTES)
    raise bad(400, "MISSING_REPORT_MINUTE",
              f"必须提供实际分钟（{'/'.join(names)}）")


def start_op(db_path: str, oid: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    report_id = str(body.get("report_id") or body.get("request_id") or f"{oid}:start")
    endpoint = f"POST /api/frame/ops/{oid}/start"
    hsh = content_hash(endpoint, body)
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = check_idempotent_log(conn, "fb-report", report_id, hsh)
        if replay is not None:
            return replay
        op = conn.execute("SELECT * FROM fb_ops WHERE op_id=?", (oid,)).fetchone()
        if op is None:
            raise bad(404, "OP_NOT_FOUND", f"指令 {oid} 不存在")
        cfg = load_config(conn)
        if op["status"] == "started":
            raise bad(409, "OP_ALREADY_STARTED",
                      f"指令 {oid} 已在 {op['actual_start']} 分钟开始；"
                      "完工请用原指令编号报告实际结束")
        if op["status"] == "completed":
            raise bad(409, "OP_ALREADY_COMPLETED", f"指令 {oid} 已完工")
        if op["status"] == "withdrawn":
            raise bad(409, "OP_NOT_CURRENT",
                      f"指令 {oid} 已被后续完整安排撤下，不能再凭它开工；请领取当前安排中的新指令")
        if op["status"] == "invalid":
            raise bad(409, "OP_EXPIRED",
                      f"指令 {oid} 已错过所排开始分钟 {op['start_min']} 而失效")
        current_plan_id = _meta(conn, "current_plan_id")
        if op["status"] == "scheduled" and op["plan_id"] != current_plan_id:
            raise bad(409, "OP_NOT_CURRENT",
                      f"指令 {oid} 不属于当前有效安排 {current_plan_id}（属于 {op['plan_id']}），"
                      "请按最新发布的安排领取指令")
        actual_start = _parse_report_minute(body, "actual_start", "start_minute", "at")
        if actual_start != int(op["start_min"]):
            raise bad(409, "START_MINUTE_MISMATCH",
                      f"开始须在所排的开始分钟 {op['start_min']} 办理；"
                      f"报告的实际开始分钟为 {actual_start}",
                      {"op_id": oid, "scheduled_start": op["start_min"],
                       "actual_start": actual_start})
        clock = current_clock(conn)
        if actual_start < clock:
            raise bad(409, "CLOCK_BACKWARDS",
                      f"报告开始分钟 {actual_start} 早于已保存业务分钟 {clock}",
                      {"clock": clock, "actual_start": actual_start})

        fid = op["frame_id"]
        frame = conn.execute("SELECT * FROM fb_frames WHERE frame_id=?", (fid,)).fetchone()
        if op["kind"] == "move":
            if frame is None or frame["current_station"] != op["from_station"]:
                raise bad(409, "START_FRAME_NOT_AT_STATION",
                          f"搬运开始时压框 {fid} 须在 {op['from_station']}，"
                          f"实际位置为 {frame['current_station'] if frame else '?'}",
                          {"frame_id": fid, "required_station": op["from_station"],
                           "actual_station": frame["current_station"] if frame else None})
            busy = conn.execute(
                "SELECT op_id FROM fb_ops WHERE frame_id=? AND status='started' "
                "AND op_id!=? LIMIT 1", (fid, oid)).fetchone()
            if busy:
                raise bad(409, "START_RESOURCE_BUSY",
                          f"压框 {fid} 正被进行中的指令 {busy['op_id']} 占用",
                          {"frame_id": fid, "busy_op": busy["op_id"]})
        else:
            sid = op["station_id"]
            if frame is None or frame["current_station"] != sid:
                raise bad(409, "START_FRAME_NOT_AT_STATION",
                          f"上课开始时压框 {fid} 须在工位 {sid}，"
                          f"实际位置为 {frame['current_station'] if frame else '?'}；"
                          "请先按当前安排完成对应搬运",
                          {"frame_id": fid, "required_station": sid,
                           "actual_station": frame["current_station"] if frame else None})
            busy_frame = conn.execute(
                "SELECT op_id FROM fb_ops WHERE frame_id=? AND status='started' "
                "AND op_id!=? LIMIT 1", (fid, oid)).fetchone()
            if busy_frame:
                raise bad(409, "START_RESOURCE_BUSY",
                          f"压框 {fid} 正被进行中的指令 {busy_frame['op_id']} 占用",
                          {"frame_id": fid, "busy_op": busy_frame["op_id"]})
            busy_station = conn.execute(
                "SELECT op_id FROM fb_ops WHERE station_id=? AND kind='class' "
                "AND status='started' AND op_id!=? LIMIT 1", (sid, oid)).fetchone()
            if busy_station:
                raise bad(409, "START_RESOURCE_BUSY",
                          f"工位 {sid} 正被进行中的上课 {busy_station['op_id']} 占用",
                          {"station_id": sid, "busy_op": busy_station["op_id"]})
            down = conn.execute(
                "SELECT downtime_id FROM fb_downtime WHERE station_id=? AND status='active' "
                "AND start_min <= ? AND ? < end_min LIMIT 1", (sid, actual_start, actual_start)
            ).fetchone()
            if down:
                raise bad(409, "START_STATION_DOWN",
                          f"工位 {sid} 在 {actual_start} 分钟处于停用时段 {down['downtime_id']}，"
                          "不能开课",
                          {"station_id": sid, "downtime_id": down["downtime_id"],
                           "minute": actual_start})

        conn.execute(
            "UPDATE fb_ops SET status='started', actual_start=?, report_start_id=?, "
            "updated_at=? WHERE op_id=?", (actual_start, report_id, now, oid))
        new_clock = max(clock, actual_start)
        _set_meta(conn, "clock", new_clock)
        add_event(conn, actual_start, "op_started", oid,
                  {"report_id": report_id, "kind": op["kind"],
                   "booking_id": op["booking_id"]}, now)
        audit(conn, "workorder", "frame_op", oid, "start",
              {"report_id": report_id, "actual_start": actual_start}, now)
        updated = conn.execute("SELECT * FROM fb_ops WHERE op_id=?", (oid,)).fetchone()
        response = {
            "ok": True, "idempotent": False, "report_id": report_id,
            "op": op_dict(updated), "clock": new_clock,
            "message": "开始已登记；资源占用持续到实际完工报告",
        }
        store_log(conn, "fb-report", report_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def complete_op(db_path: str, oid: str, body: dict[str, Any], now: str) -> dict[str, Any]:
    report_id = str(body.get("report_id") or body.get("request_id") or f"{oid}:complete")
    endpoint = f"POST /api/frame/ops/{oid}/complete"
    hsh = content_hash(endpoint, body)
    with connect(db_path) as conn:
        begin_immediate(conn)
        replay = check_idempotent_log(conn, "fb-report", report_id, hsh)
        if replay is not None:
            return replay
        op = conn.execute("SELECT * FROM fb_ops WHERE op_id=?", (oid,)).fetchone()
        if op is None:
            raise bad(404, "OP_NOT_FOUND", f"指令 {oid} 不存在")
        if op["status"] == "completed":
            raise bad(409, "OP_ALREADY_COMPLETED",
                      f"指令 {oid} 已完工；请用原完工业务编号重送以取得原结果")
        if op["status"] != "started":
            code = "OP_NOT_CURRENT" if op["status"] in ("withdrawn", "invalid") else "OP_NOT_STARTED"
            raise bad(409, code,
                      f"指令 {oid} 当前状态为 {op['status']}，只有已开始的操作可以凭原编号完工")
        cfg = load_config(conn)
        actual_end = _parse_report_minute(body, "actual_end", "end_minute", "at")
        actual_start = int(op["actual_start"] or op["start_min"])
        if actual_end < actual_start:
            raise bad(400, "BAD_ACTUAL_END",
                      f"实际结束 {actual_end} 早于实际开始 {actual_start}")
        clock = current_clock(conn)
        if actual_end < clock:
            raise bad(409, "CLOCK_BACKWARDS",
                      f"报告完工分钟 {actual_end} 早于已保存业务分钟 {clock}；班次时间不得倒退",
                      {"clock": clock, "actual_end": actual_end})

        frame_position = None
        if op["kind"] == "move":
            actual_duration = actual_end - actual_start
            registered = int(op["duration"])
            if actual_duration < registered:
                raise bad(409, "MOVE_DURATION_TOO_SHORT",
                          f"搬运 {oid} 实际时长 {actual_duration} 分钟少于登记时长 "
                          f"{registered} 分钟；不能登记完工，框位置不变",
                          {"op_id": oid, "registered_minutes": registered,
                           "actual_minutes": actual_duration})
            conn.execute(
                "UPDATE fb_frames SET current_station=?, updated_at=? WHERE frame_id=?",
                (op["to_station"], now, op["frame_id"]))
            frame_position = {"frame_id": op["frame_id"], "station": op["to_station"],
                              "changed_at_minute": actual_end, "op_id": oid,
                              "actual_duration": actual_duration,
                              "registered_duration": registered}
        else:
            conn.execute(
                "UPDATE fb_bookings SET status='finished', updated_at=? WHERE booking_id=?",
                (now, op["booking_id"]))

        conn.execute(
            "UPDATE fb_ops SET status='completed', actual_end=?, report_end_id=?, "
            "updated_at=? WHERE op_id=?", (actual_end, report_id, now, oid))
        new_clock = max(clock, actual_end)
        _set_meta(conn, "clock", new_clock)
        deviation = actual_end - int(op["end_min"])
        add_event(conn, actual_end, "op_completed", oid,
                  {"report_id": report_id, "kind": op["kind"],
                   "booking_id": op["booking_id"], "actual_start": actual_start,
                   "actual_end": actual_end, "scheduled_end": op["end_min"],
                   "deviation_minutes": deviation}, now)
        audit(conn, "workorder", "frame_op", oid, "complete",
              {"report_id": report_id, "actual_end": actual_end,
               "deviation_minutes": deviation}, now)

        outcome = reconcile(conn, cfg, reason=f"complete:{oid}",
                           include_pending=True, now=now)
        updated = conn.execute("SELECT * FROM fb_ops WHERE op_id=?", (oid,)).fetchone()
        response = {
            "ok": True, "idempotent": False, "report_id": report_id,
            "op": op_dict(updated), "clock": new_clock,
            "deviation_minutes": deviation,
            "late": deviation > 0,
            "frame_position": frame_position,
            "reconcile": outcome,
            "rule": "迟到完工照实登记；占用持续到实际完工，后续安排从当前分钟起排",
        }
        store_log(conn, "fb-report", report_id, endpoint, hsh, response, now)
        conn.commit()
    return response


def get_op(db_path: str, oid: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM fb_ops WHERE op_id=?", (oid,)).fetchone()
        if row is None:
            raise bad(404, "OP_NOT_FOUND", f"指令 {oid} 不存在")
        return op_dict(row)


def list_plans(db_path: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM fb_plans ORDER BY seq").fetchall()
        return [plan_dict(conn, r) for r in rows]


def get_plan(db_path: str, pid: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM fb_plans WHERE plan_id=?", (pid,)).fetchone()
        if row is None:
            raise bad(404, "PLAN_NOT_FOUND", f"安排版本 {pid} 不存在")
        return plan_dict(conn, row)


def list_bookings(db_path: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        return [booking_view(conn, r)
                for r in conn.execute(
                    "SELECT * FROM fb_bookings ORDER BY created_at, booking_id")]


def get_booking(db_path: str, bid: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM fb_bookings WHERE booking_id=?", (bid,)).fetchone()
        if row is None:
            raise bad(404, "BOOKING_NOT_FOUND", f"预约 {bid} 不存在")
        return booking_view(conn, row)


def frame_state(db_path: str) -> dict[str, Any]:
    with connect(db_path) as conn:
        def count(table: str, where: str = "") -> int:
            return conn.execute(f"SELECT COUNT(*) c FROM {table} {where}").fetchone()["c"]
        shift = conn.execute("SELECT shift_id, shift_end FROM fb_shift LIMIT 1").fetchone()
        return {
            "ok": True,
            "service": "frame-booking",
            "shift_id": shift["shift_id"] if shift else None,
            "shift_end": shift["shift_end"] if shift else None,
            "clock": current_clock(conn),
            "counts": {
                "fb_shift": count("fb_shift"),
                "fb_frames": count("fb_frames"),
                "fb_bookings": count("fb_bookings"),
                "fb_bookings_accepted": count("fb_bookings", "WHERE status='accepted'"),
                "fb_bookings_pending": count("fb_bookings", "WHERE status='pending'"),
                "fb_bookings_cancelled": count("fb_bookings", "WHERE status='cancelled'"),
                "fb_bookings_finished": count("fb_bookings", "WHERE status='finished'"),
                "fb_plans": count("fb_plans"),
                "fb_ops": count("fb_ops"),
                "fb_ops_scheduled": count("fb_ops", "WHERE status='scheduled'"),
                "fb_ops_started": count("fb_ops", "WHERE status='started'"),
                "fb_ops_completed": count("fb_ops", "WHERE status='completed'"),
                "fb_ops_withdrawn": count("fb_ops", "WHERE status='withdrawn'"),
                "fb_ops_invalid": count("fb_ops", "WHERE status='invalid'"),
                "fb_downtime_active": count("fb_downtime", "WHERE status='active'"),
                "fb_request_log": count("fb_request_log"),
                "fb_events": count("fb_events"),
            },
        }


# --------------------------------------------------------------------------- #
# router entry
# --------------------------------------------------------------------------- #

def route_frame_workorder(h: Any, method: str, path: str,
                          query: dict[str, list[str]], body: Any) -> Any:
    if not path.startswith("/api/frame/"):
        return None
    db_path = h.server.db_path
    parts = [p for p in path.split("/") if p]
    now = now_iso()

    if path == "/api/frame/state" and method == "GET":
        return frame_state(db_path)
    if path == "/api/frame/overview" and method == "GET":
        with connect(db_path) as conn:
            return build_overview(conn)
    if path == "/api/frame/plan" and method == "GET":
        with connect(db_path) as conn:
            row = current_plan_row(conn)
            if row is None:
                return {"ok": True, "current_plan": None, "note": "尚未发布任何安排"}
            return plan_dict(conn, row)
    if path == "/api/frame/plans" and method == "GET":
        return list_plans(db_path)
    if path == "/api/frame/bookings" and method == "GET":
        return list_bookings(db_path)
    if path == "/api/frame/downtime" and method == "POST":
        return register_downtime(db_path, body, now)
    if path == "/api/frame/bookings" and method == "POST":
        return create_booking(db_path, body, now)
    if path == "/api/frame/shift/open" and method == "POST":
        return open_shift(db_path, body, now)
    if path == "/api/frame/clock/advance" and method == "POST":
        return advance_clock(db_path, body, now)
    if path == "/api/frame/replan" and method == "POST":
        return replan(db_path, body, now)

    # /api/frame/plans/{plan_id}
    if len(parts) == 4 and parts[:3] == ["api", "frame", "plans"] and method == "GET":
        return get_plan(db_path, parts[3])

    # /api/frame/bookings/{booking_id}
    if len(parts) == 4 and parts[:3] == ["api", "frame", "bookings"] and method == "GET":
        return get_booking(db_path, parts[3])

    # /api/frame/bookings/{booking_id}/cancel
    if (len(parts) == 5 and parts[:3] == ["api", "frame", "bookings"]
            and parts[4] == "cancel" and method == "POST"):
        return cancel_booking(db_path, parts[3], body, now)

    # /api/frame/downtime/{downtime_id}/change|revoke
    if (len(parts) == 5 and parts[:3] == ["api", "frame", "downtime"]
            and method == "POST"):
        if parts[4] == "change":
            return change_downtime(db_path, parts[3], body, now)
        if parts[4] == "revoke":
            return revoke_downtime(db_path, parts[3], body, now)

    # /api/frame/ops/{op_id}
    if len(parts) == 4 and parts[:3] == ["api", "frame", "ops"] and method == "GET":
        return get_op(db_path, parts[3])
    if (len(parts) == 5 and parts[:3] == ["api", "frame", "ops"]
            and method == "POST"):
        if parts[4] == "start":
            return start_op(db_path, parts[3], body, now)
        if parts[4] == "complete":
            return complete_op(db_path, parts[3], body, now)

    raise ApiError(404, "ROUTE_NOT_FOUND", f"frame route not found: {method} {path}")
