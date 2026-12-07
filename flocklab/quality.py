"""Thickness deviation calculations."""
from __future__ import annotations

from typing import Any

from .coords import target_map


def actual_map_from_cells(cells: list[dict[str, Any]] | dict[str, int]) -> dict[tuple[int, int], int]:
    actual: dict[tuple[int, int], int] = {}
    if isinstance(cells, dict):
        for key, value in cells.items():
            x, y = (int(v) for v in key.strip("()").split(",")) if isinstance(key, str) else key
            actual[(x, y)] = int(value)
    else:
        for row in cells:
            actual[(int(row["x"]), int(row["y"]))] = int(row["thickness"])
    return actual


def build_deviation(
    width: int,
    height: int,
    target_cells: list[dict[str, Any]] | None,
    actual: dict[tuple[int, int], int],
) -> dict[str, Any]:
    target = target_map(target_cells, width, height)
    cells: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    for y in range(height):
        for x in range(width):
            lo, hi = target[(x, y)]
            value = int(actual.get((x, y), 0))
            status = "ok" if lo <= value <= hi else (
                "under" if value < lo else "over"
            )
            item = {
                "x": x,
                "y": y,
                "lower": lo,
                "upper": hi,
                "actual": value,
                "status": status,
                "delta_lower": value - lo,
                "delta_upper": value - hi,
            }
            cells.append(item)
            if status != "ok":
                violations.append(item)
    return {
        "width": width,
        "height": height,
        "cells": cells,
        "violations": violations,
        "compliant": not violations,
    }


def snapshot_actual_rows(actual: dict[tuple[int, int], int]) -> list[dict[str, int]]:
    return [
        {"x": x, "y": y, "thickness": value}
        for (x, y), value in sorted(actual.items(), key=lambda p: (p[0][1], p[0][0]))
    ]
