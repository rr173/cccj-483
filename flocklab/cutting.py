"""Cut-and-assemble (裁拼) domain logic for scrap sample cloths -> display boards.

The whole classroom workflow lives on the work-order table:

* A recovered scrap sample is registered together with its device seal manifest
  (``flocklab-manifest/1``), which already carries unified grid coordinates and
  per-cell measured thickness, plus the teacher-allowed reuse cells.  Reuse
  cells may have thickness zero (bare cloth filling a blank pattern cell).
* A batch of display-board specs is submitted.  Each board is a grid whose
  pattern gives ``[min,max]`` thickness intervals per cell; cells absent from
  the pattern follow the existing blank rule ``(0, 0)``.  The board surface is
  tiled by non-overlapping rectangular slots; every slot must be filled by one
  whole rectangular cut piece from a registered cloth or from an unshipped old
  board, rotated by a multiple of 90 degrees.
* The solver is an exact backtracking CSP with MRV: every slot gets a candidate
  rectangle whose mapped cell thicknesses satisfy the board pattern, and no two
  selected rectangles may share a source cell in the whole batch.

Coordinates follow the same convention as :mod:`flocklab.coords`: x grows right,
y grows down, and rotations are clockwise in the source rectangle frame.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .coords import rotate_cell, target_map
from .web import ApiError

# Safety bounds for the classroom-scale instances handled by this prototype.
MAX_GRID = 16
MAX_BOARDS = 12
MAX_SLOTS_PER_BOARD = 128
MAX_TOTAL_SLOTS = 256
SOLVER_NODE_LIMIT = 500_000

ORIENTATIONS = (0, 90, 180, 270)


# --------------------------------------------------------------------------- #
# request validation / board specs
# --------------------------------------------------------------------------- #

def bad_request(code: str, message: str, details: Any = None) -> ApiError:
    return ApiError(400, code, message, details)


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise bad_request("BAD_INTEGER", f"{name} 必须是整数，收到 {value!r}")
    return value


def validate_thickness(value: Any, name: str = "thickness") -> int:
    value = _as_int(value, name)
    if value < 0:
        raise bad_request("BAD_THICKNESS", f"{name} 必须是非负整数（厚度为零的布也允许），收到 {value}")
    return value


@dataclass(frozen=True)
class Slot:
    board_id: str
    slot_id: str
    x: int
    y: int
    w: int
    h: int

    @property
    def area(self) -> int:
        return self.w * self.h

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.x + self.w and self.y <= y < self.y + self.h


@dataclass
class BoardSpec:
    board_id: str
    name: str
    width: int
    height: int
    bounds: dict[tuple[int, int], tuple[int, int]]
    slots: list[Slot]
    pattern_cells: list[dict[str, Any]]

    def slot_by_id(self, slot_id: str) -> Slot | None:
        for slot in self.slots:
            if slot.slot_id == slot_id:
                return slot
        return None

    def public(self) -> dict[str, Any]:
        return {
            "board_id": self.board_id,
            "name": self.name,
            "width": self.width,
            "height": self.height,
            "cells": self.pattern_cells,
            "slots": [
                {"slot_id": s.slot_id, "x": s.x, "y": s.y, "w": s.w, "h": s.h}
                for s in self.slots
            ],
        }


def parse_board_spec(spec: Any, index: int = 0) -> BoardSpec:
    if not isinstance(spec, dict):
        raise bad_request("BAD_BOARD_SPEC", f"第 {index + 1} 块板必须是对象")
    board_id = str(spec.get("board_id") or "").strip()
    if not board_id:
        raise bad_request("MISSING_BOARD_ID", f"第 {index + 1} 块板缺少 board_id")
    width = _as_int(spec.get("width"), f"board {board_id}.width")
    height = _as_int(spec.get("height"), f"board {board_id}.height")
    if not (1 <= width <= MAX_GRID and 1 <= height <= MAX_GRID):
        raise bad_request("BAD_GRID_SIZE",
                          f"board {board_id} 网格须在 1..{MAX_GRID} 之间，收到 {width}x{height}")

    pattern_cells = spec.get("cells") or []
    if not isinstance(pattern_cells, list):
        raise bad_request("BAD_PATTERN_CELLS", f"board {board_id}.cells 必须是列表")
    # target_map validates coordinates and intervals and applies the blank rule.
    bounds = target_map(pattern_cells, width, height)
    # Keep the normalized cell rows (with explicit intervals) for snapshots.
    normalized_cells = [
        {"x": int(c["x"]), "y": int(c["y"]),
         "min": int(c.get("min", c.get("lower", 0))),
         "max": int(c.get("max", c.get("upper", 0)))}
        for c in pattern_cells
    ]

    raw_slots = spec.get("slots")
    if not isinstance(raw_slots, list) or not raw_slots:
        raise bad_request("MISSING_SLOTS", f"board {board_id} 必须提供至少一个拼片槽位 slots")
    if len(raw_slots) > MAX_SLOTS_PER_BOARD:
        raise bad_request("TOO_MANY_SLOTS", f"board {board_id} 槽位超过上限 {MAX_SLOTS_PER_BOARD}")

    slots: list[Slot] = []
    seen_slot_ids: set[str] = set()
    coverage: dict[tuple[int, int], str] = {}
    for si, raw in enumerate(raw_slots):
        if not isinstance(raw, dict):
            raise bad_request("BAD_SLOT", f"board {board_id} 第 {si + 1} 个槽位必须是对象")
        slot_id = str(raw.get("slot_id") or f"S{si + 1}").strip()
        if slot_id in seen_slot_ids:
            raise bad_request("DUPLICATE_SLOT_ID", f"board {board_id} 槽位编号重复: {slot_id}")
        seen_slot_ids.add(slot_id)
        x = _as_int(raw.get("x", 0), f"slot {board_id}/{slot_id}.x")
        y = _as_int(raw.get("y", 0), f"slot {board_id}/{slot_id}.y")
        w = _as_int(raw.get("w"), f"slot {board_id}/{slot_id}.w")
        h = _as_int(raw.get("h"), f"slot {board_id}/{slot_id}.h")
        if w <= 0 or h <= 0:
            raise bad_request("BAD_SLOT_RECT",
                              f"槽位 {board_id}/{slot_id} 宽高必须为正整数，收到 {w}x{h}")
        if x < 0 or y < 0 or x + w > width or y + h > height:
            raise bad_request("SLOT_OUT_OF_BOARD",
                              f"槽位 {board_id}/{slot_id} 矩形 ({x},{y},{w}x{h}) 超出板面 "
                              f"{width}x{height}")
        for cx in range(x, x + w):
            for cy in range(y, y + h):
                key = (cx, cy)
                if key in coverage:
                    raise bad_request(
                        "SLOT_OVERLAP",
                        f"槽位 {board_id}/{slot_id} 与 {coverage[key]} 在格 ({cx},{cy}) 重叠；"
                        "拼片槽位必须互不重叠",
                        {"board_id": board_id, "cell": {"x": cx, "y": cy}})
                coverage[key] = slot_id
        slots.append(Slot(board_id, slot_id, x, y, w, h))

    missing = [
        {"x": x, "y": y}
        for y in range(height) for x in range(width)
        if (x, y) not in coverage
    ]
    if missing:
        raise bad_request(
            "SLOTS_NOT_TILING",
            f"board {board_id} 的槽位没有铺满板面，缺少 {len(missing)} 格，例如 {missing[:5]}；"
            "所有槽位矩形必须互不重叠且覆盖全部板面格位",
            {"board_id": board_id, "missing_cells": missing[:50], "missing_count": len(missing)})

    return BoardSpec(
        board_id=board_id, name=str(spec.get("name") or board_id),
        width=width, height=height, bounds=bounds, slots=slots,
        pattern_cells=normalized_cells,
    )


def parse_batch_boards(body: Any) -> list[BoardSpec]:
    if not isinstance(body, dict):
        raise bad_request("BAD_REQUEST_BODY", "请求体必须是 JSON 对象")
    raw_boards = body.get("boards")
    if not isinstance(raw_boards, list) or not raw_boards:
        raise bad_request("MISSING_BOARDS", "必须提交 boards：一批展板规格")
    if len(raw_boards) > MAX_BOARDS:
        raise bad_request("TOO_MANY_BOARDS", f"每批展板不超过 {MAX_BOARDS} 块")
    boards = [parse_board_spec(b, i) for i, b in enumerate(raw_boards)]
    ids = [b.board_id for b in boards]
    if len(set(ids)) != len(ids):
        raise bad_request("DUPLICATE_BOARD_ID", f"同一批展板编号重复: {ids}")
    total_slots = sum(len(b.slots) for b in boards)
    if total_slots > MAX_TOTAL_SLOTS:
        raise bad_request("TOO_MANY_SLOTS", f"整批槽位超过上限 {MAX_TOTAL_SLOTS}")
    return boards


# --------------------------------------------------------------------------- #
# geometry
# --------------------------------------------------------------------------- #

def source_size_for_slot(slot_w: int, slot_h: int, orientation: int) -> tuple[int, int]:
    """Required source-rectangle size (cw, ch) for a slot under rotation.

    The source rectangle is rotated clockwise by ``orientation`` and its
    transformed bounding box must equal the slot rectangle.
    """
    if orientation not in ORIENTATIONS:
        raise ValueError(f"orientation must be one of {ORIENTATIONS}")
    if orientation in (0, 180):
        return slot_w, slot_h
    return slot_h, slot_w


def maps_for_rect(
    slot: Slot,
    rect: dict[str, int] | tuple[int, int, int, int],
    orientation: int,
) -> list[dict[str, int]]:
    """Map every source-rectangle cell to its board-slot cell.

    Returns rows of ``{board_x, board_y, source_x, source_y}`` in board
    row-major order.  Raises if the rotated rectangle does not fit the slot.
    """
    if isinstance(rect, dict):
        rx, ry, cw, ch = int(rect["x"]), int(rect["y"]), int(rect["w"]), int(rect["h"])
    else:
        rx, ry, cw, ch = (int(v) for v in rect)
    need_w, need_h = source_size_for_slot(slot.w, slot.h, orientation)
    if (cw, ch) != (need_w, need_h):
        raise ApiError(
            500, "GEOMETRY_MISMATCH",
            f"裁切矩形 {cw}x{ch} 旋转 {orientation} 后应为 {need_w}x{need_h}，"
            f"与槽位 {slot.w}x{slot.h} 不符")
    rows: list[dict[str, int]] = []
    for lx in range(cw):
        for ly in range(ch):
            dx, dy = rotate_cell(lx, ly, cw, ch, orientation)
            rows.append({
                "board_x": slot.x + dx,
                "board_y": slot.y + dy,
                "source_x": rx + lx,
                "source_y": ry + ly,
            })
    rows.sort(key=lambda m: (m["board_y"], m["board_x"]))
    return rows


# --------------------------------------------------------------------------- #
# source model
# --------------------------------------------------------------------------- #

@dataclass
class SourceCell:
    x: int
    y: int
    thickness: int
    origin_cloth_id: str
    origin_x: int
    origin_y: int
    lineage: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Source:
    kind: str  # "cloth" = registered scrap sample; "board" = unshipped old board
    id: str
    width: int
    height: int
    # Currently cuttable cells keyed by coordinates in THIS source's grid.
    available: dict[tuple[int, int], SourceCell]
    reuse: set[tuple[int, int]] | None = None

    def cell_keys(self) -> set[tuple[str, str, int, int]]:
        return {(self.kind, self.id, x, y) for (x, y) in self.available}


@dataclass
class CellMap:
    board_x: int
    board_y: int
    source_x: int
    source_y: int
    thickness: int
    origin_cloth_id: str
    origin_x: int
    origin_y: int

    def to_dict(self) -> dict[str, int | str]:
        return {
            "board_x": self.board_x, "board_y": self.board_y,
            "source_x": self.source_x, "source_y": self.source_y,
            "thickness": self.thickness,
            "origin_cloth_id": self.origin_cloth_id,
            "origin_x": self.origin_x, "origin_y": self.origin_y,
        }


@dataclass
class Option:
    board_id: str
    slot_id: str
    source_kind: str
    source_id: str
    rect_x: int
    rect_y: int
    rect_w: int
    rect_h: int
    orientation: int
    maps: list[CellMap]

    def source_cell_keys(self) -> set[tuple[str, str, int, int]]:
        return {
            (self.source_kind, self.source_id, m.source_x, m.source_y)
            for m in self.maps
        }

    def cell_signature(self) -> tuple[Any, ...]:
        return (
            self.source_kind, self.source_id,
            self.rect_x, self.rect_y, self.rect_w, self.rect_h,
            self.orientation,
            tuple((m.board_x, m.board_y, m.source_x, m.source_y) for m in self.maps),
        )

    def to_assignment(self) -> dict[str, Any]:
        thicknesses = [m.thickness for m in self.maps]
        mounted = [m.to_dict() for m in self.maps]
        return {
            "board_id": self.board_id,
            "slot_id": self.slot_id,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "cut_rect": {"x": self.rect_x, "y": self.rect_y,
                         "w": self.rect_w, "h": self.rect_h},
            "orientation": self.orientation,
            "mounted": mounted,
            "thickness": thicknesses[0] if thicknesses and len(set(thicknesses)) == 1 else None,
            "thickness_range": [min(thicknesses), max(thicknesses)] if thicknesses else [0, 0],
        }


def assignment_matrix(assignment: dict[str, Any], slot: Slot) -> list[list[int]]:
    """Return installed thickness as a slot-aligned row matrix."""
    matrix = [[0] * slot.w for _ in range(slot.h)]
    for m in assignment["mounted"]:
        matrix[int(m["board_y"]) - slot.y][int(m["board_x"]) - slot.x] = int(m["thickness"])
    return matrix


# --------------------------------------------------------------------------- #
# candidate enumeration
# --------------------------------------------------------------------------- #

def enumerate_slot_options(
    slot: Slot,
    bounds: dict[tuple[int, int], tuple[int, int]],
    sources: Iterable[Source],
) -> list[Option]:
    """All legal cut pieces for one slot at the current source state."""
    options: list[Option] = []
    for src in sources:
        for orientation in ORIENTATIONS:
            cw, ch = source_size_for_slot(slot.w, slot.h, orientation)
            if cw > src.width or ch > src.height:
                continue
            for rx in range(src.width - cw + 1):
                for ry in range(src.height - ch + 1):
                    maps: list[CellMap] = []
                    legal = True
                    for lx in range(cw):
                        for ly in range(ch):
                            sx, sy = rx + lx, ry + ly
                            cell = src.available.get((sx, sy))
                            if cell is None:
                                legal = False
                                break
                            dx, dy = rotate_cell(lx, ly, cw, ch, orientation)
                            bx, by = slot.x + dx, slot.y + dy
                            lo, hi = bounds.get((bx, by), (0, 0))
                            thickness = int(cell.thickness)
                            if not (lo <= thickness <= hi):
                                legal = False
                            maps.append(CellMap(
                                board_x=bx, board_y=by,
                                source_x=sx, source_y=sy,
                                thickness=thickness,
                                origin_cloth_id=cell.origin_cloth_id,
                                origin_x=cell.origin_x, origin_y=cell.origin_y,
                            ))
                        if not legal and any(
                            (m.source_x, m.source_y) not in src.available for m in maps
                        ):
                            # A required source cell is gapped/not reusable:
                            # this rectangle can never be cut.
                            break
                    if not legal:
                        continue
                    maps.sort(key=lambda m: (m.board_y, m.board_x))
                    options.append(Option(
                        board_id=slot.board_id, slot_id=slot.slot_id,
                        source_kind=src.kind, source_id=src.id,
                        rect_x=rx, rect_y=ry, rect_w=cw, rect_h=ch,
                        orientation=orientation, maps=maps,
                    ))
    # Collapse geometrically identical correspondences (notably a 1x1 piece,
    # where every rotation is the same cut).  Options are enumerated with
    # orientations ascending, so setdefault keeps orientation 0.
    deduped: dict[tuple[Any, ...], Option] = {}
    for opt in options:
        correspondence_key = (
            opt.source_kind, opt.source_id,
            opt.rect_x, opt.rect_y, opt.rect_w, opt.rect_h,
            tuple((m.board_x, m.board_y, m.source_x, m.source_y) for m in opt.maps),
        )
        deduped.setdefault(correspondence_key, opt)
    return list(deduped.values())


# --------------------------------------------------------------------------- #
# exact batch solver
# --------------------------------------------------------------------------- #

def solve_batch(boards: list[BoardSpec], sources: list[Source]) -> dict[str, Any]:
    """Find one joint assignment for every slot in the batch.

    Returns ``{"feasible": bool, "assignments": [...], "diagnostics": [...]}``.
    """
    slots: list[Slot] = [s for b in boards for s in b.slots]
    bounds_by_key: dict[tuple[str, str], dict[tuple[int, int], tuple[int, int]]] = {
        (b.board_id, s.slot_id): b.bounds for b in boards for s in b.slots
    }
    slot_by_key: dict[tuple[str, str], Slot] = {
        (s.board_id, s.slot_id): s for s in slots
    }
    options_by_key: dict[tuple[str, str], list[Option]] = {
        (s.board_id, s.slot_id): enumerate_slot_options(
            s, bounds_by_key[(s.board_id, s.slot_id)], sources
        )
        for s in slots
    }

    assignment: dict[tuple[str, str], Option] = {}
    used: set[tuple[str, str, int, int]] = set()
    nodes = 0

    def dfs(pending: set[tuple[str, str]]) -> dict[tuple[str, str], Option] | None:
        nonlocal nodes
        if not pending:
            return dict(assignment)
        nodes += 1
        if nodes > SOLVER_NODE_LIMIT:
            raise ApiError(500, "SOLVER_LIMIT",
                            f"裁拼搜索超过 {SOLVER_NODE_LIMIT} 个节点，请缩小批次或原料范围")
        # MRV: choose the slot with the fewest currently compatible options.
        best_key: tuple[str, str] | None = None
        best_opts: list[Option] | None = None
        for key in pending:
            compatible = [
                opt for opt in options_by_key[key]
                if not (opt.source_cell_keys() & used)
            ]
            if not compatible:
                return None
            if best_opts is None or len(compatible) < len(best_opts):
                best_key = key
                best_opts = compatible
                if len(compatible) == 1:
                    break
        assert best_key is not None and best_opts is not None
        for opt in best_opts:
            keys = opt.source_cell_keys()
            used.update(keys)
            assignment[best_key] = opt
            found = dfs(pending - {best_key})
            if found is not None:
                return found
            del assignment[best_key]
            used.difference_update(keys)
        return None

    solution = dfs({(s.board_id, s.slot_id) for s in slots})
    if solution is None:
        diagnostics = diagnose_batch(boards, sources, options_by_key)
        return {
            "feasible": False,
            "assignments": [],
            "diagnostics": diagnostics,
            "search_nodes": nodes,
        }

    ordered = [solution[(s.board_id, s.slot_id)] for s in slots]
    assignments = [opt.to_assignment() for opt in ordered]
    # Attach slot-aligned thickness matrices for teacher-facing output.
    for a, opt in zip(assignments, ordered):
        slot = slot_by_key[(opt.board_id, opt.slot_id)]
        a["thickness_matrix"] = assignment_matrix(a, slot)
    usage: dict[tuple[str, str], dict[str, int]] = {}
    for opt in ordered:
        u = usage.setdefault((opt.source_kind, opt.source_id), {"pieces": 0, "cells": 0})
        u["pieces"] += 1
        u["cells"] += len(opt.maps)
    source_usage = [
        {"source_kind": k[0], "source_id": k[1], "pieces": v["pieces"], "cells": v["cells"]}
        for k, v in sorted(usage.items())
    ]
    return {
        "feasible": True,
        "assignments": assignments,
        "diagnostics": [],
        "source_usage": source_usage,
        "search_nodes": nodes,
    }


# --------------------------------------------------------------------------- #
# diagnostics for unfulfillable batches
# --------------------------------------------------------------------------- #

def _cell_label(p: tuple[int, int]) -> str:
    return f"({p[0]},{p[1]})"


def diagnose_slot(slot: Slot,
                  bounds: dict[tuple[int, int], tuple[int, int]],
                  sources: list[Source]) -> list[str]:
    reasons: list[str] = []
    standalone_candidates = 0
    for src in sources:
        dimension_ok = []
        for ori in ORIENTATIONS:
            cw, ch = source_size_for_slot(slot.w, slot.h, ori)
            if cw <= src.width and ch <= src.height:
                placements = (src.width - cw + 1) * (src.height - ch + 1)
                dimension_ok.append((ori, cw, ch, placements))
        label = f"{src.kind}:{src.id}"
        if not dimension_ok:
            reasons.append(
                f"原料 {label} 网格仅 {src.width}x{src.height}，槽位 {slot.w}x{slot.h} "
                "在 0/90/180/270 任何直角旋转下长边或短边都放不下")
            continue

        geometric = 0
        available_rects = 0
        thickness_examples: list[str] = []
        unavailable_example: tuple[int, int] | None = None
        for ori, cw, ch, _ in dimension_ok:
            for rx in range(src.width - cw + 1):
                for ry in range(src.height - ch + 1):
                    geometric += 1
                    coords = [(rx + lx, ry + ly) for lx in range(cw) for ly in range(ch)]
                    missing = [p for p in coords if p not in src.available]
                    if missing:
                        if unavailable_example is None:
                            unavailable_example = missing[0]
                        continue
                    available_rects += 1
                    mismatches: list[str] = []
                    for lx in range(cw):
                        for ly in range(ch):
                            sx, sy = rx + lx, ry + ly
                            dx, dy = rotate_cell(lx, ly, cw, ch, ori)
                            bx, by = slot.x + dx, slot.y + dy
                            lo, hi = bounds.get((bx, by), (0, 0))
                            t = src.available[(sx, sy)].thickness
                            if not (lo <= t <= hi):
                                mismatches.append(
                                    f"展板格 {_cell_label((bx, by))} 要求 [{lo},{hi}]，"
                                    f"对应原料格 {_cell_label((sx, sy))} 实测厚度 {t}")
                    if mismatches:
                        if len(thickness_examples) < 2:
                            thickness_examples.append(
                                f"朝向 {ori}、裁切范围 ({rx},{ry},{cw}x{ch})："
                                + "；".join(mismatches[:4])
                                + ("……" if len(mismatches) > 4 else ""))
                    else:
                        standalone_candidates += 1
        if available_rects == 0:
            extra = (f"，例如格 {_cell_label(unavailable_example)} 已被取走/不在允许留用清单"
                     if unavailable_example else "")
            reasons.append(
                f"原料 {label} 上 {geometric} 个几何摆放中没有一个矩形全部落在"
                f"当前仍在手且允许留用的格位内{extra}")
        elif thickness_examples:
            reasons.append(
                f"原料 {label} 有 {available_rects} 个可裁矩形，但厚度区间不匹配；"
                + " | ".join(thickness_examples))
        else:
            reasons.append(f"原料 {label} 存在单独可满足该槽位的矩形（可能与其他槽位争用同格）")
    if not reasons:
        reasons.append("没有任何可选原料")
    return reasons


def diagnose_batch(
    boards: list[BoardSpec],
    sources: list[Source],
    options_by_key: dict[tuple[str, str], list[Option]] | None = None,
) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    total_standalone = 0
    for board in boards:
        for slot in board.slots:
            bounds = board.bounds
            reasons = diagnose_slot(slot, bounds, sources)
            opt_count = (
                len(options_by_key[(board.board_id, slot.slot_id)])
                if options_by_key is not None else 0
            )
            total_standalone += opt_count
            diagnostics.append({
                "level": "slot",
                "board_id": board.board_id,
                "slot_id": slot.slot_id,
                "slot_rect": {"x": slot.x, "y": slot.y, "w": slot.w, "h": slot.h},
                "candidate_count": opt_count,
                "reasons": reasons,
            })
    if total_standalone > 0:
        diagnostics.append({
            "level": "batch",
            "code": "SOURCE_CELL_CONFLICT",
            "reason": "每个槽位单独看都有候选裁片，但候选矩形会争用同一块布的同一格"
                     "（同一块布的同一格在整批里最多取一次），不存在互不重叠的整批方案",
        })
    else:
        diagnostics.append({
            "level": "batch",
            "code": "NO_COVERING_PIECE",
            "reason": "至少一个槽位在现有原料、留用格位与厚度区间下找不到任何一整块矩形裁片",
        })
    return diagnostics
