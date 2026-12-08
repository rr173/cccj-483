"""Frame-booking (压框预约/搬框排程) domain logic for the FlockLab work-order.

A single classroom shift (at most ``MAX_SHIFT_MINUTES`` business minutes) has two
flocking workstations identified by their existing device numbers (``DEV-A`` /
``DEV-B``), at most three movable press frames (压框) and at most six lesson
reservations.  Every lesson must use one workstation *and* one frame for a
continuous integer-minute interval inside the teacher's window, exclusively
occupying both resources.  A frame that is not already at the lesson's
workstation must be moved there first; a move occupies only that frame (never a
station), takes the registered directed duration, and leaves the frame at the
destination once the move is completed.

The scheduler is an exact small-scale backtracking CSP (MRV over bookings):

* each booking picks one of its allowed ``(station, frame)`` combos and a class
  start minute;
* classes on the same station or the same frame may not overlap (half-open
  intervals);
* for every frame, its ordered classes define a chain: between two classes at
  different stations a directed move of the registered duration is inserted
  into the gap (placed immediately before the later class); the first class is
  preceded by a move from the frame's current/prefix station when needed;
* active workstation downtime blocks class intervals only (moves may run
  during downtime and frames may be stored at a stopped station).

Started operations are injected as fixed anchors by the route layer; the
scheduler treats their remaining occupancy with the shift's reschedule rule
(estimated end while the current minute is before it, otherwise occupancy until
the shift end).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .web import ApiError

MAX_SHIFT_MINUTES = 120
MAX_STATIONS = 2
MAX_FRAMES = 3
MAX_BOOKINGS = 6
SOLVER_NODE_LIMIT = 2_000_000

MOVE_SEP = "->"


# --------------------------------------------------------------------------- #
# errors / primitive helpers
# --------------------------------------------------------------------------- #

def bad_request(code: str, message: str, details: Any = None) -> ApiError:
    return ApiError(400, code, message, details)


def bad_conflict(code: str, message: str, details: Any = None) -> ApiError:
    return ApiError(409, code, message, details)


def as_int(value: Any, name: str, *, minimum: int | None = None,
           maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise bad_request("BAD_INTEGER", f"{name} 必须是整数分钟，收到 {value!r}")
    if minimum is not None and value < minimum:
        raise bad_request("BAD_INTEGER", f"{name} 必须 ≥ {minimum}，收到 {value}")
    if maximum is not None and value > maximum:
        raise bad_request("BAD_INTEGER", f"{name} 必须 ≤ {maximum}，收到 {value}")
    return value


def intervals_overlap(a0: int, a1: int, b0: int, b1: int) -> bool:
    """Half-open interval overlap: ``[a0, a1)`` vs ``[b0, b1)``."""
    return a0 < b1 and b0 < a1


def move_key(source: str, target: str) -> str:
    return f"{source}{MOVE_SEP}{target}"


def parse_move_map(raw: Any, stations: list[str]) -> dict[tuple[str, str], int]:
    """Parse ``{"DEV-A->DEV-B": 10, ...}`` (or nested direction maps)."""
    if not isinstance(raw, dict) or not raw:
        raise bad_request("BAD_MOVE_DURATIONS",
                          "每副压框必须给出两个方向各自的搬运时长 move_minutes")
    durations: dict[tuple[str, str], int] = {}
    # Accept either {"A->B": 10} or {"A": {"B": 10}}.
    for key, value in raw.items():
        if isinstance(value, dict):
            src = str(key)
            for dst, mins in value.items():
                durations[(src, str(dst))] = as_int(
                    mins, f"move_minutes[{src}->{dst}]", minimum=1,
                    maximum=MAX_SHIFT_MINUTES)
            continue
        if not isinstance(key, str) or MOVE_SEP not in key:
            raise bad_request("BAD_MOVE_DURATIONS",
                              f"搬运时长键必须形如 'DEV-A->DEV-B'，收到 {key!r}")
        src, dst = key.split(MOVE_SEP, 1)
        durations[(src, dst)] = as_int(
            value, f"move_minutes[{key}]", minimum=1, maximum=MAX_SHIFT_MINUTES)
    for src in stations:
        for dst in stations:
            if src == dst:
                continue
            if (src, dst) not in durations:
                raise bad_request("MOVE_DURATION_MISSING",
                                   f"缺少方向 {src}->{dst} 的登记搬运时长")
    extra = [pair for pair in durations if pair[0] not in stations or pair[1] not in stations]
    if extra:
        raise bad_request("BAD_MOVE_DURATIONS",
                           f"搬运方向引用了未开班的工位：{extra}")
    return durations


# --------------------------------------------------------------------------- #
# request / config models
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class StationSpec:
    station_id: str
    name: str = ""


@dataclass(frozen=True)
class FrameSpec:
    frame_id: str
    initial_station: str
    move_minutes: dict[tuple[str, str], int]

    def move_duration(self, source: str, target: str) -> int:
        return self.move_minutes[(source, target)]


@dataclass(frozen=True)
class ShiftConfig:
    shift_id: str
    shift_end: int
    stations: tuple[StationSpec, ...]
    frames: tuple[FrameSpec, ...]

    @property
    def station_ids(self) -> list[str]:
        return [s.station_id for s in self.stations]

    def frame(self, frame_id: str) -> FrameSpec:
        for f in self.frames:
            if f.frame_id == frame_id:
                return f
        raise bad_request("FRAME_NOT_IN_SHIFT", f"压框 {frame_id} 不在开班资料中")


@dataclass(frozen=True)
class BookingSpec:
    booking_id: str
    window_start: int
    window_end: int
    minutes: int
    options: tuple[tuple[str, str], ...]  # (station_id, frame_id)

    def option_index(self, station_id: str, frame_id: str) -> int:
        return self.options.index((station_id, frame_id))


@dataclass(frozen=True)
class DowntimeInterval:
    downtime_id: str
    station_id: str
    start: int
    end: int


@dataclass(frozen=True)
class StartedAnchor:
    """A started (not yet completed) instruction preserved across re-plans."""

    op_id: str
    kind: str  # "move" | "class"
    frame_id: str
    start: int
    end: int  # scheduled/estimated end minute
    clock: int
    station_id: str | None = None
    from_station: str | None = None
    to_station: str | None = None

    def busy_until(self, shift_end: int) -> int:
        """Effective occupancy end for future scheduling.

        Before the estimated end the original estimate is used; once the
        estimated minute has arrived while the op is still running, the resource
        is treated as occupied until the shift end.
        """
        return self.end if self.clock < self.end else shift_end


@dataclass(frozen=True)
class ClassChoice:
    booking: BookingSpec
    station_id: str
    frame_id: str
    start: int

    @property
    def end(self) -> int:
        return self.start + self.booking.minutes


@dataclass(frozen=True)
class MovePlan:
    frame_id: str
    from_station: str
    to_station: str
    start: int
    end: int
    duration: int
    serves_booking_id: str
    position: str  # "prefix" | "chain"


@dataclass
class SolveResult:
    feasible: bool
    classes: list[ClassChoice] = field(default_factory=list)
    moves: list[MovePlan] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    nodes: int = 0

    def arrangement(self) -> dict[str, Any]:
        return {
            "classes": [
                {"booking_id": c.booking.booking_id, "station_id": c.station_id,
                 "frame_id": c.frame_id, "start": c.start, "end": c.end,
                 "duration": c.booking.minutes}
                for c in sorted(self.classes, key=lambda c: (c.start, c.booking.booking_id))
            ],
            "moves": [
                {"frame_id": m.frame_id, "from_station": m.from_station,
                 "to_station": m.to_station, "start": m.start, "end": m.end,
                 "duration": m.duration, "serves_booking_id": m.serves_booking_id,
                 "position": m.position}
                for m in sorted(self.moves, key=lambda m: (m.start, m.frame_id))
            ],
        }


# --------------------------------------------------------------------------- #
# opening / booking parsing
# --------------------------------------------------------------------------- #

def parse_shift_open(body: dict[str, Any]) -> ShiftConfig:
    shift_id = str(body.get("shift_id") or "").strip()
    if not shift_id:
        raise bad_request("MISSING_SHIFT_ID", "shift_id 必填：本次班次的业务编号")
    shift_end = as_int(body.get("shift_end", MAX_SHIFT_MINUTES), "shift_end",
                       minimum=1, maximum=MAX_SHIFT_MINUTES)
    raw_stations = body.get("stations")
    if not isinstance(raw_stations, list) or len(raw_stations) != MAX_STATIONS:
        raise bad_request("BAD_STATIONS",
                          f"开班必须给出恰好 {MAX_STATIONS} 个工位（用现有设备编号）")
    stations: list[StationSpec] = []
    seen_station: set[str] = set()
    for item in raw_stations:
        if not isinstance(item, dict):
            raise bad_request("BAD_STATIONS", "stations 每项必须是 {station_id, name?}")
        sid = str(item.get("station_id") or "").strip()
        if not sid:
            raise bad_request("BAD_STATIONS", "工位缺少 station_id（现有设备编号）")
        if sid in seen_station:
            raise bad_request("BAD_STATIONS", f"工位编号重复：{sid}")
        seen_station.add(sid)
        stations.append(StationSpec(sid, str(item.get("name") or sid)))

    raw_frames = body.get("frames")
    if not isinstance(raw_frames, list) or not (1 <= len(raw_frames) <= MAX_FRAMES):
        raise bad_request("BAD_FRAMES",
                          f"开班必须给出 1..{MAX_FRAMES} 副压框的初始工位与双向搬运时长")
    frames: list[FrameSpec] = []
    seen_frame: set[str] = set()
    for item in raw_frames:
        if not isinstance(item, dict):
            raise bad_request("BAD_FRAMES", "frames 每项必须是压框资料对象")
        fid = str(item.get("frame_id") or "").strip()
        if not fid:
            raise bad_request("BAD_FRAMES", "压框缺少 frame_id")
        if fid in seen_frame:
            raise bad_request("BAD_FRAMES", f"压框编号重复：{fid}")
        seen_frame.add(fid)
        initial = str(item.get("initial_station") or "").strip()
        if initial not in seen_station:
            raise bad_request("FRAME_INITIAL_STATION_UNKNOWN",
                              f"压框 {fid} 的初始工位 {initial!r} 不在开班工位中")
        durations = parse_move_map(item.get("move_minutes"), [s.station_id for s in stations])
        frames.append(FrameSpec(fid, initial, durations))
    return ShiftConfig(shift_id, shift_end, tuple(stations), tuple(frames))


def parse_booking(body: dict[str, Any], cfg: ShiftConfig) -> BookingSpec:
    bid = str(body.get("booking_id") or body.get("reservation_id") or "").strip()
    if not bid:
        raise bad_request("MISSING_BOOKING_ID",
                          "booking_id 必填：老师预约的业务编号（同号重放返回原结果）")
    w0 = as_int(body.get("window_start"), "window_start", minimum=0,
                maximum=cfg.shift_end)
    w1 = as_int(body.get("window_end"), "window_end", minimum=0,
                maximum=cfg.shift_end)
    if w1 <= w0:
        raise bad_request("BAD_WINDOW",
                          f"时间窗口必须左闭右开且 window_end({w1}) > window_start({w0})")
    minutes = as_int(body.get("minutes") or body.get("duration_minutes"),
                     "minutes", minimum=1, maximum=cfg.shift_end)
    if minutes > w1 - w0:
        raise bad_request("WINDOW_TOO_SHORT",
                          f"连续上课 {minutes} 分钟无法完整落入窗口 [{w0},{w1})（长 {w1-w0}）")
    raw_options = body.get("options") or body.get("combos")
    if not isinstance(raw_options, list) or not raw_options:
        raise bad_request("MISSING_OPTIONS",
                          "options 必填：老师给出的可用「工位、压框」组合列表")
    options: list[tuple[str, str]] = []
    for item in raw_options:
        if isinstance(item, dict):
            sid = str(item.get("station_id") or item.get("device_id") or "").strip()
            fid = str(item.get("frame_id") or "").strip()
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            sid, fid = str(item[0]).strip(), str(item[1]).strip()
        else:
            raise bad_request("BAD_OPTIONS",
                              "每个组合必须是 {station_id, frame_id} 或 [station_id, frame_id]")
        if not sid or not fid:
            raise bad_request("BAD_OPTIONS", f"组合缺少工位/压框：{item!r}")
        if sid not in cfg.station_ids:
            raise bad_request("OPTION_STATION_UNKNOWN",
                               f"预约 {bid} 的可选工位 {sid} 不是开班工位")
        if fid not in {f.frame_id for f in cfg.frames}:
            raise bad_request("OPTION_FRAME_UNKNOWN",
                              f"预约 {bid} 的可选压框 {fid} 不在开班压框中")
        pair = (sid, fid)
        if pair not in options:
            options.append(pair)
    return BookingSpec(bid, w0, w1, minutes, tuple(options))


def parse_downtime(body: dict[str, Any], cfg: ShiftConfig,
                   downtime_id: str | None = None) -> DowntimeInterval:
    did = str(downtime_id or body.get("downtime_id") or "").strip()
    if not did:
        raise bad_request("MISSING_DOWNTIME_ID", "downtime_id 必填：停用时段业务编号")
    sid = str(body.get("station_id") or "").strip()
    if sid not in cfg.station_ids:
        raise bad_request("DOWNTIME_STATION_UNKNOWN", f"停用工位 {sid!r} 不是开班工位")
    start = as_int(body.get("start") if body.get("start") is not None
                   else body.get("start_min"), "start", minimum=0,
                   maximum=cfg.shift_end)
    end = as_int(body.get("end") if body.get("end") is not None
                 else body.get("end_min"), "end", minimum=0,
                 maximum=cfg.shift_end)
    if end <= start:
        raise bad_request("BAD_DOWNTIME_INTERVAL",
                          f"停用时段必须满足 0 ≤ start < end ≤ {cfg.shift_end}")
    return DowntimeInterval(did, sid, start, end)


# --------------------------------------------------------------------------- #
# solver
# --------------------------------------------------------------------------- #

@dataclass
class _FramePrefix:
    ready: int          # earliest minute a new op on this frame may start
    station: str        # station the frame is at once the prefix is done
    busy_end: int       # fixed anchor occupancy end (== ready when anchor exists)


def _frame_prefix(frame_id: str, cfg: ShiftConfig, clock: int,
                  positions: dict[str, str], anchors: list[StartedAnchor]) -> _FramePrefix:
    initial = next(f.initial_station for f in cfg.frames if f.frame_id == frame_id)
    ready = clock
    station = positions.get(frame_id, initial)
    busy_end = clock
    for a in anchors:
        if a.frame_id != frame_id:
            continue
        be = a.busy_until(cfg.shift_end)
        if be > busy_end:
            busy_end = be
        ready = max(ready, be)
        if a.kind == "move":
            station = a.to_station or station
        else:
            station = a.station_id or station
    return _FramePrefix(ready=ready, station=station, busy_end=busy_end)


def _candidate_starts(b: BookingSpec, clock: int, shift_end: int) -> list[int]:
    lo = max(b.window_start, clock)
    hi = min(b.window_end - b.minutes, shift_end - b.minutes)
    if hi < lo:
        return []
    return list(range(lo, hi + 1))


def _station_blocked_by_downtime(start: int, end: int, station: str,
                                downtimes: list[DowntimeInterval]) -> bool:
    return any(d.station_id == station and intervals_overlap(start, end, d.start, d.end)
               for d in downtimes)


def _chain_check(frame_id: str, classes: list[ClassChoice],
                  prefix: _FramePrefix, cfg: ShiftConfig
                  ) -> tuple[bool, str | None, list[MovePlan]]:
    """Validate one frame's ordered class chain and derive its moves.

    Returns (ok, reason, moves).  ``classes`` may be unsorted; the function
    sorts by start.
    """
    ordered = sorted(classes, key=lambda c: (c.start, c.booking.booking_id))
    moves: list[MovePlan] = []
    prev_end = prefix.ready
    prev_station = prefix.station
    for idx, c in enumerate(ordered):
        if c.start < prev_end:
            return False, (f"压框 {frame_id} 在 {c.start} 分钟仍被前一占用至 {prev_end}"), []
        need_move = c.station_id != prev_station
        if need_move:
            duration = cfg.frame(frame_id).move_duration(prev_station, c.station_id)
            move_start = c.start - duration
            if move_start < prev_end:
                return False, (
                    f"压框 {frame_id} 需从 {prev_station} 搬到 {c.station_id} "
                    f"（登记 {duration} 分钟），但 {c.booking.booking_id} 的上课 "
                    f"[{c.start},{c.end}) 与前序占用 [{prev_end} 起] 之间放不下搬运"), []
            if move_start < 0:
                return False, "搬运开始分钟为负", []
            moves.append(MovePlan(
                frame_id=frame_id, from_station=prev_station, to_station=c.station_id,
                start=move_start, end=c.start, duration=duration,
                serves_booking_id=c.booking.booking_id,
                position="prefix" if idx == 0 else "chain"))
        prev_end = c.end
        prev_station = c.station_id
    return True, None, moves


def solve_schedule(
    *,
    cfg: ShiftConfig,
    clock: int,
    downtimes: list[DowntimeInterval],
    positions: dict[str, str],
    anchors: list[StartedAnchor],
    bookings: list[BookingSpec],
) -> SolveResult:
    """Find one complete feasible arrangement; exact DFS with MRV.

    ``positions`` gives the frame station after all completed moves/classes at
    the current business minute; ``anchors`` are started-but-unfinished ops.
    """
    result = SolveResult(feasible=False)
    if not bookings:
        result.feasible = True
        return result

    station_ids = set(cfg.station_ids)
    frame_ids = {f.frame_id for f in cfg.frames}
    prefixes: dict[str, _FramePrefix] = {
        fid: _frame_prefix(fid, cfg, clock, positions, anchors) for fid in frame_ids
    }
    # Fixed station occupancy from started classes (started moves do not occupy
    # stations by the domain rule).
    station_busy: dict[str, list[tuple[int, int, str]]] = {sid: [] for sid in station_ids}
    for a in anchors:
        if a.kind == "class" and a.station_id in station_ids:
            be = a.busy_until(cfg.shift_end)
            station_busy[a.station_id].append((a.start, be, a.op_id))

    # Pre-filter candidate starts per booking/combo (window + downtime only).
    domains: dict[str, list[ClassChoice]] = {}
    for b in bookings:
        choices: list[ClassChoice] = []
        for idx, (sid, fid) in enumerate(b.options):
            if sid not in station_ids or fid not in frame_ids:
                continue
            for c in _candidate_starts(b, clock=clock, shift_end=cfg.shift_end):
                end = c + b.minutes
                if _station_blocked_by_downtime(c, end, sid, downtimes):
                    continue
                choices.append(ClassChoice(b, sid, fid, c))
            # Keep deterministic combo ordering via a stable sort key later.
        choices.sort(key=lambda ch: (ch.start, b.option_index(ch.station_id, ch.frame_id),
                                     ch.station_id, ch.frame_id))
        domains[b.booking_id] = choices

    assignment: dict[str, ClassChoice] = {}
    station_classes: dict[str, list[ClassChoice]] = {sid: [] for sid in station_ids}
    frame_classes: dict[str, list[ClassChoice]] = {fid: [] for fid in frame_ids}
    node_count = 0

    def compatible(ch: ClassChoice) -> bool:
        # Station exclusivity against committed classes and started class anchors.
        for other in station_classes[ch.station_id]:
            if intervals_overlap(ch.start, ch.end, other.start, other.end):
                return False
        for a0, a1, _op in station_busy[ch.station_id]:
            if intervals_overlap(ch.start, ch.end, a0, a1):
                return False
        # Frame chain (includes overlap + travel gaps + fixed prefix anchor).
        chain = frame_classes[ch.frame_id] + [ch]
        ok, _reason, _moves = _chain_check(
            ch.frame_id, chain, prefixes[ch.frame_id], cfg)
        return ok

    def dfs() -> bool:
        nonlocal node_count
        node_count += 1
        if node_count > SOLVER_NODE_LIMIT:
            return False
        if len(assignment) == len(bookings):
            return True
        # MRV: unassigned booking with the fewest currently compatible choices.
        best_b: BookingSpec | None = None
        best_opts: list[ClassChoice] | None = None
        for b in bookings:
            if b.booking_id in assignment:
                continue
            opts = [ch for ch in domains[b.booking_id] if compatible(ch)]
            if best_opts is None or len(opts) < len(best_opts):
                best_b, best_opts = b, opts
                if len(opts) == 0:
                    break
        assert best_b is not None and best_opts is not None
        if not best_opts:
            return False
        for ch in best_opts:
            assignment[best_b.booking_id] = ch
            station_classes[ch.station_id].append(ch)
            frame_classes[ch.frame_id].append(ch)
            if dfs():
                return True
            station_classes[ch.station_id].remove(ch)
            frame_classes[ch.frame_id].remove(ch)
            del assignment[best_b.booking_id]
        return False

    found = dfs()
    result.nodes = node_count
    if not found:
        result.diagnostics = build_diagnostics(bookings, domains, prefixes, cfg, clock,
                                               downtimes, station_busy)
        return result

    result.feasible = True
    result.classes = [assignment[b.booking_id] for b in bookings]
    all_moves: list[MovePlan] = []
    for fid in frame_ids:
        classes = frame_classes[fid]
        if not classes:
            continue
        ok, reason, moves = _chain_check(fid, classes, prefixes[fid], cfg)
        if not ok:  # pragma: no cover - DFS guarantees compatibility
            result.feasible = False
            result.diagnostics.append({"booking_id": None, "code": "SOLVER_CHAIN_ERROR",
                                       "message": reason})
            return result
        all_moves.extend(moves)
    result.moves = all_moves
    return result


def build_diagnostics(bookings: list[BookingSpec], domains: dict[str, list[ClassChoice]],
                      prefixes: dict[str, _FramePrefix], cfg: ShiftConfig, clock: int,
                      downtimes: list[DowntimeInterval],
                      station_busy: dict[str, list[tuple[int, int, str]]]
                      ) -> list[dict[str, Any]]:
    """Best-effort per-booking reasons for an unsatisfiable joint set."""
    diags: list[dict[str, Any]] = []
    for b in bookings:
        reasons: list[str] = []
        if not domains.get(b.booking_id):
            for sid, fid in b.options:
                lo = max(b.window_start, clock)
                hi = min(b.window_end - b.minutes, cfg.shift_end - b.minutes)
                if hi < lo:
                    reasons.append(
                        f"窗口 [{b.window_start},{b.window_end}) 或当前分钟 {clock} "
                        f"容纳不下 {b.minutes} 分钟上课")
                    break
                blocked = [d.downtime_id for d in downtimes
                           if d.station_id == sid and intervals_overlap(
                               lo, lo + b.minutes, d.start, d.end)]
                # Check every possible start for downtime blocks.
                any_clean = False
                for c in range(lo, hi + 1):
                    if not _station_blocked_by_downtime(c, c + b.minutes, sid, downtimes):
                        any_clean = True
                        break
                if not any_clean:
                    reasons.append(f"工位 {sid} 的停用时段覆盖了全部可行上课起点")
            if not reasons:
                reasons.append("所有可选组合在窗口内均无可行起点")
        else:
            reasons.append("与其他已接受预约在工位/压框占用或搬运衔接上冲突")
        diags.append({
            "booking_id": b.booking_id,
            "code": "BOOKING_NOT_FEASIBLE",
            "message": "；".join(reasons) or "整组预约无法一起兑现",
            "window": {"start": b.window_start, "end": b.window_end, "minutes": b.minutes},
            "options": [{"station_id": s, "frame_id": f} for s, f in b.options],
        })
    return diags


# --------------------------------------------------------------------------- #
# plan verification (used by tests / defensive checks)
# --------------------------------------------------------------------------- #

def verify_arrangement(cfg: ShiftConfig, classes: list[ClassChoice],
                       moves: list[MovePlan], downtimes: list[DowntimeInterval],
                       clock: int = 0) -> list[str]:
    """Return a list of invariant violations (empty == valid)."""
    problems: list[str] = []
    for c in classes:
        if c.start < clock:
            problems.append(f"{c.booking.booking_id}: class start {c.start} < clock {clock}")
        if c.start < c.booking.window_start or c.end > c.booking.window_end:
            problems.append(f"{c.booking.booking_id}: class {c.start}-{c.end} outside window")
        if c.end > cfg.shift_end:
            problems.append(f"{c.booking.booking_id}: ends after shift")
        if (c.station_id, c.frame_id) not in c.booking.options:
            problems.append(f"{c.booking.booking_id}: combo not allowed")
        for d in downtimes:
            if d.station_id == c.station_id and intervals_overlap(
                    c.start, c.end, d.start, d.end):
                problems.append(f"{c.booking.booking_id}: class overlaps downtime {d.downtime_id}")
    # station class exclusivity
    by_station: dict[str, list[ClassChoice]] = {}
    for c in classes:
        by_station.setdefault(c.station_id, []).append(c)
    for sid, cs in by_station.items():
        cs.sort(key=lambda c: c.start)
        for a, b in zip(cs, cs[1:]):
            if intervals_overlap(a.start, a.end, b.start, b.end):
                problems.append(f"station {sid}: classes {a.booking.booking_id} and "
                                f"{b.booking.booking_id} overlap")
    # frame resource exclusivity across classes AND moves
    frame_intervals: dict[str, list[tuple[int, int, str]]] = {}
    for c in classes:
        frame_intervals.setdefault(c.frame_id, []).append(
            (c.start, c.end, f"class:{c.booking.booking_id}"))
    for m in moves:
        if m.duration != m.end - m.start:
            problems.append(f"move {m.frame_id} {m.start}-{m.end} duration mismatch")
        expected = cfg.frame(m.frame_id).move_duration(m.from_station, m.to_station)
        if m.duration != expected:
            problems.append(f"move {m.frame_id} {m.from_station}->{m.to_station} "
                            f"duration {m.duration} != registered {expected}")
        frame_intervals.setdefault(m.frame_id, []).append(
            (m.start, m.end, f"move:{m.serves_booking_id}"))
    for fid, ivs in frame_intervals.items():
        ivs.sort()
        for (a0, a1, ra), (b0, b1, rb) in zip(ivs, ivs[1:]):
            if intervals_overlap(a0, a1, b0, b1):
                problems.append(f"frame {fid}: {ra} [{a0},{a1}) overlaps {rb} [{b0},{b1})")
    return problems
