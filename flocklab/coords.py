"""Coordinate transforms and bounded feasibility analysis for flock layers.

All coordinates are integer grid coordinates in the unified cloth frame:
x grows to the right and y grows downward.  A template is a small integer grid
described by its active cells and bounding width/height.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable
import hashlib
import json

ORIENTATIONS = (0, 90, 180, 270)
FACES = ("front", "back")


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def manifest_hash(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(manifest)).hexdigest()


def rotate_cell(x: int, y: int, width: int, height: int, degrees: int) -> tuple[int, int]:
    """Rotate one template cell clockwise by degrees in {0,90,180,270}."""
    if degrees == 0:
        return x, y
    if degrees == 90:
        return height - 1 - y, x
    if degrees == 180:
        return width - 1 - x, height - 1 - y
    if degrees == 270:
        return y, width - 1 - x
    raise ValueError(f"unsupported orientation: {degrees}")


def transform_template(
    template: dict[str, Any],
    orientation: int,
    mirror: bool = False,
) -> tuple[list[tuple[int, int]], int, int]:
    """Return transformed active cells and transformed bounding size."""
    if orientation not in ORIENTATIONS:
        raise ValueError(f"orientation must be one of {ORIENTATIONS}")
    width = int(template["width"])
    height = int(template["height"])
    cells = [(int(x), int(y)) for x, y in template["cells"]]
    if mirror:
        cells = [(width - 1 - x, y) for x, y in cells]
    rotated = [rotate_cell(x, y, width, height, orientation) for x, y in cells]
    if orientation in (90, 270):
        rw, rh = height, width
    else:
        rw, rh = width, height
    return rotated, rw, rh


def map_press(
    template: dict[str, Any],
    *,
    orientation: int,
    face: str,
    origin_x: int,
    origin_y: int,
    cloth_width: int,
    cloth_height: int,
    mirror: bool = False,
) -> list[dict[str, int]]:
    """Map every template layer cell into unified cloth coordinates.

    Pipeline: optional template mirror -> clockwise orientation -> placement
    origin -> face conversion (back mirrors the whole cloth around x).
    """
    if face not in FACES:
        raise ValueError(f"face must be one of {FACES}")
    cells, _, _ = transform_template(template, orientation, mirror)
    mapped: list[dict[str, int]] = []
    for rx, ry in cells:
        px = origin_x + rx
        py = origin_y + ry
        ux = px if face == "front" else cloth_width - 1 - px
        uy = py
        if not (0 <= ux < cloth_width and 0 <= uy < cloth_height):
            raise ValueError(
                f"mapped cell ({ux},{uy}) is outside cloth "
                f"{cloth_width}x{cloth_height}"
            )
        mapped.append({"x": ux, "y": uy, "raw_x": rx, "raw_y": ry})
    return mapped


def target_map(cells: Iterable[dict[str, Any]] | None, width: int, height: int) -> dict[tuple[int, int], tuple[int, int]]:
    """Build full grid bounds; unlisted/blank cells have upper bound zero."""
    target: dict[tuple[int, int], tuple[int, int]] = {
        (x, y): (0, 0) for x in range(width) for y in range(height)
    }
    for cell in cells or []:
        x, y = int(cell["x"]), int(cell["y"])
        lo = int(cell.get("min", cell.get("lower", 0)))
        hi = int(cell.get("max", cell.get("upper", 0)))
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError(f"target cell ({x},{y}) outside {width}x{height}")
        if lo < 0 or hi < 0 or lo > hi:
            raise ValueError(f"invalid bounds at ({x},{y}): [{lo},{hi}]")
        target[(x, y)] = (lo, hi)
    return target


def actual_from_rows(rows: Iterable[dict[str, Any]]) -> dict[tuple[int, int], int]:
    actual: dict[tuple[int, int], int] = {}
    for row in rows:
        key = (int(row["x"]), int(row["y"]))
        actual[key] = actual.get(key, 0) + int(row["thickness"])
    return actual


@dataclass
class PressOption:
    device_id: str
    template_id: str
    thickness: int
    orientation: int
    face: str
    mirror: bool
    origin_x: int
    origin_y: int
    cells: list[tuple[int, int]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "template_id": self.template_id,
            "thickness": self.thickness,
            "orientation": self.orientation,
            "face": self.face,
            "mirror": self.mirror,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "cells": [{"x": x, "y": y} for x, y in self.cells],
        }


def enumerate_options(
    capability: dict[str, Any],
    width: int,
    height: int,
    *,
    allow_mirror: bool = False,
    allow_back_face: bool = True,
    safe_target: dict[tuple[int, int], tuple[int, int]] | None = None,
) -> list[PressOption]:
    """Enumerate legal press placements.

    If safe_target is supplied, retain only presses whose positive-thickness
    marks land on cells with a positive upper bound.  This is the relevant
    set for finishing an existing target without contaminating blank cells.
    """
    template = capability["template"]
    thickness = int(capability["thickness"])
    orientations = list(capability.get("orientations", ORIENTATIONS))
    mirrors = [False, True] if allow_mirror else [False]
    faces = ["front", "back"] if allow_back_face else ["front"]
    options: list[PressOption] = []
    seen: set[tuple[Any, ...]] = set()

    for orientation in orientations:
        for mirror in mirrors:
            try:
                oriented, rw, rh = transform_template(template, int(orientation), mirror)
            except ValueError:
                continue
            if rw > width or rh > height:
                continue
            for origin_x in range(width - rw + 1):
                for origin_y in range(height - rh + 1):
                    for face in faces:
                        try:
                            mapped = map_press(
                                template,
                                orientation=int(orientation),
                                face=face,
                                origin_x=origin_x,
                                origin_y=origin_y,
                                cloth_width=width,
                                cloth_height=height,
                                mirror=mirror,
                            )
                        except ValueError:
                            continue
                        cells = [(m["x"], m["y"]) for m in mapped]
                        if safe_target is not None and any(
                            safe_target.get(p, (0, 0))[1] <= 0 for p in cells
                        ):
                            continue
                        signature = (
                            int(orientation), mirror, face, origin_x, origin_y,
                            tuple(sorted(cells)), thickness,
                        )
                        if signature in seen:
                            continue
                        seen.add(signature)
                        options.append(
                            PressOption(
                                device_id=str(capability.get("device_id", "?")),
                                template_id=str(template.get("template_id", "?")),
                                thickness=thickness,
                                orientation=int(orientation),
                                face=face,
                                mirror=mirror,
                                origin_x=origin_x,
                                origin_y=origin_y,
                                cells=cells,
                            )
                        )
    return options


def _cell_label(p: tuple[int, int]) -> str:
    return f"({p[0]},{p[1]})"


def analyze_feasibility(
    *,
    width: int,
    height: int,
    target: dict[tuple[int, int], tuple[int, int]],
    actual: dict[tuple[int, int], int],
    capabilities: list[dict[str, Any]],
    remaining_layers: int,
    allow_mirror: bool = False,
) -> dict[str, Any]:
    """Check whether the target can still be reached.

    Returns per-cell blockers and, for small option sets, an exact bounded
    multiset plan using at most remaining_layers presses.
    """
    remaining_layers = max(0, int(remaining_layers))
    blockers: list[dict[str, Any]] = []
    all_options: list[PressOption] = []
    safe_options: list[PressOption] = []

    for cap in capabilities:
        all_options.extend(
            enumerate_options(
                cap, width, height, allow_mirror=allow_mirror, safe_target=None
            )
        )
        safe_options.extend(
            enumerate_options(
                cap, width, height, allow_mirror=allow_mirror, safe_target=target
            )
        )

    coverers: dict[tuple[int, int], list[PressOption]] = {}
    for opt in all_options:
        for p in opt.cells:
            coverers.setdefault(p, []).append(opt)

    safe_coverers: dict[tuple[int, int], list[PressOption]] = {}
    for opt in safe_options:
        for p in opt.cells:
            safe_coverers.setdefault(p, []).append(opt)

    for y in range(height):
        for x in range(width):
            p = (x, y)
            lo, hi = target[p]
            cur = int(actual.get(p, 0))
            cell_blockers: list[str] = []

            if cur > hi:
                cell_blockers.append(
                    f"当前实际厚度 {cur} 已超过上限 {hi}；后续压层只增不减，"
                    "只能由质检订正数据或改作其他目标"
                )

            if lo > cur:
                if not coverers.get(p):
                    dim_reason = _dimension_reason(capabilities, width, height, allow_mirror)
                    cell_blockers.append(
                        f"没有任何合法朝向/镜面/翻面/摆放能覆盖该格；{dim_reason}"
                    )
                else:
                    max_gain = remaining_layers * max(o.thickness for o in coverers[p])
                    if cur + max_gain < lo:
                        cell_blockers.append(
                            f"剩余 {remaining_layers} 压层即使每层都覆盖该格并取最大厚度，"
                            f"最多再加 {max_gain}，实际至多 {cur + max_gain}，仍低于下界 {lo}"
                        )
                    elif not safe_coverers.get(p):
                        cell_blockers.append(
                            "所有能覆盖该格的合法压层都会同时压到上限为 0 的留空格；"
                            "在不污染留空格的前提下没有可续压路径"
                        )

            if cell_blockers:
                blockers.append(
                    {
                        "x": x,
                        "y": y,
                        "lower": lo,
                        "upper": hi,
                        "actual": cur,
                        "locations": [_cell_label(p)],
                        "reasons": cell_blockers,
                        "impossible": True,
                    }
                )

    plan = _search_plan(target, actual, safe_options, remaining_layers)
    continuable = plan is not None and not any(
        b["actual"] > b["upper"] for b in blockers
    ) and all(
        int(actual.get((b["x"], b["y"]), 0)) <= b["upper"] for b in blockers
    )

    return {
        "continuable": bool(continuable),
        "remaining_layers": remaining_layers,
        "allow_mirror": allow_mirror,
        "option_count": len(safe_options),
        "plan": plan,
        "blockers": blockers,
        "diagnosis": _summary(blockers, plan, remaining_layers),
    }


def _dimension_reason(capabilities: list[dict[str, Any]], width: int, height: int, allow_mirror: bool) -> str:
    parts: list[str] = []
    for cap in capabilities:
        t = cap["template"]
        for ori in cap.get("orientations", ORIENTATIONS):
            for mirror in ([False, True] if allow_mirror else [False]):
                try:
                    _, rw, rh = transform_template(t, int(ori), mirror)
                except ValueError:
                    continue
                if rw > width or rh > height:
                    flip = "并允许镜面翻转" if mirror else "不考虑镜面翻转"
                    parts.append(
                        f"设备 {cap.get('device_id')} 模板在朝向 {ori}"
                        f"{'/镜像' if mirror else ''} 下占位 {rw}x{rh}，"
                        f"样布仅 {width}x{height}（{flip}，镜像不改变长短边）"
                    )
    if parts:
        return "；".join(parts)
    return "模板摆放原点或朝向在该网格内无合法位置"


def _summary(blockers: list[dict[str, Any]], plan: dict[str, Any] | None, remaining: int) -> str:
    if plan is not None:
        return f"在剩余 {remaining} 压层内存在满足全部厚度上下界的压层序列"
    if blockers:
        return "存在永远无法按原图案达标的格，详见 blockers"
    return "当前状态无需继续压层即可达标；若仍有剩余层，可选择不压"


def _search_plan(
    target: dict[tuple[int, int], tuple[int, int]],
    actual: dict[tuple[int, int], int],
    options: list[PressOption],
    max_presses: int,
) -> dict[str, Any] | None:
    """Find a multiset of at most max_presses safe presses meeting bounds."""
    active_cells = [p for p, (lo, hi) in target.items() if lo > 0 or hi > 0]
    if all(
        int(actual.get(p, 0)) >= lo and int(actual.get(p, 0)) <= hi
        for p, (lo, hi) in target.items()
    ):
        return {"presses": [], "final_actual": {_cell_label(p): actual.get(p, 0) for p in target}}

    # DFS over option multiplicities.  The demo grids are tiny; cap recursion.
    ordered = sorted(
        options,
        key=lambda o: (-len(o.cells), -o.thickness, o.device_id, o.orientation),
    )
    counts = [0] * len(ordered)
    best: dict[str, Any] | None = None

    def final_ok(state: dict[tuple[int, int], int]) -> bool:
        for p, (lo, hi) in target.items():
            v = state.get(p, 0)
            if v < lo or v > hi:
                return False
        return True

    def dfs(idx: int, used: int, state: dict[tuple[int, int], int]) -> None:
        nonlocal best
        if best is not None:
            return
        if idx == len(ordered):
            if used <= max_presses and final_ok(state):
                presses: list[dict[str, Any]] = []
                for i, opt in enumerate(ordered):
                    for _ in range(counts[i]):
                        presses.append(opt.to_dict())
                best = {
                    "press_count": used,
                    "presses": presses,
                    "final_actual": {
                        _cell_label(p): state.get(p, 0)
                        for p in active_cells
                    },
                }
            return
        opt = ordered[idx]
        # Upper bound pruning for cells touched by this option.
        max_count = max_presses - used
        for p in opt.cells:
            hi = target[p][1]
            room = max(0, hi - state.get(p, 0))
            max_by_room = room // opt.thickness
            max_count = min(max_count, max_by_room)
        for c in range(max_count + 1):
            counts[idx] = c
            if c:
                for p in opt.cells:
                    state[p] = state.get(p, 0) + c * opt.thickness
            dfs(idx + 1, used + c, state)
            if c:
                for p in opt.cells:
                    state[p] -= c * opt.thickness
                    if state[p] == 0:
                        state.pop(p, None)
            counts[idx] = 0

    dfs(0, 0, dict(actual))
    return best
