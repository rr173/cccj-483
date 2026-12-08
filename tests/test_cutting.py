"""Unit tests for the cut-and-assemble (裁拼) domain and HTTP router."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from flocklab import cutting as ct
from flocklab.db import init_db
from flocklab.server import AppHandler, FlockServer
from flocklab.web import ApiError


def make_source(kind: str, sid: str, width: int, height: int,
                grid: list[list[int]], reuse: set[tuple[int, int]] | None = None,
                taken: set[tuple[int, int]] | None = None) -> ct.Source:
    reuse = {(x, y) for y in range(height) for x in range(width)} if reuse is None else reuse
    taken = taken or set()
    cells = {}
    for (x, y) in reuse:
        if (x, y) in taken:
            continue
        cells[(x, y)] = ct.SourceCell(x, y, grid[y][x], sid, x, y)
    return ct.Source(kind, sid, width, height, cells, reuse=reuse)


def board_body(board_id: str, width: int, height: int, cells: list[dict],
               slots: list[dict]) -> dict:
    return {"board_id": board_id, "width": width, "height": height,
            "cells": cells, "slots": slots}


class GeometryTests(unittest.TestCase):
    def test_vertical_column_rotates_into_horizontal_row(self):
        slot = ct.Slot("B", "S", 0, 0, 4, 1)
        mappings = ct.maps_for_rect(slot, {"x": 1, "y": 0, "w": 1, "h": 4}, 90)
        # Source column values [1,2,3,2] at y=0..3 mount left-to-right as
        # [2,3,2,1] because clockwise R90 maps source y=3 to board x=0.
        by_src = {(m["source_x"], m["source_y"]): (m["board_x"], m["board_y"]) for m in mappings}
        self.assertEqual(by_src[(1, 0)], (3, 0))
        self.assertEqual(by_src[(1, 2)], (1, 0))
        self.assertEqual([m["board_x"] for m in mappings], [0, 1, 2, 3])

    def test_rect_size_must_match_rotation(self):
        slot = ct.Slot("B", "S", 0, 0, 2, 2)
        with self.assertRaises(ApiError):
            ct.maps_for_rect(slot, {"x": 0, "y": 0, "w": 1, "h": 2}, 0)
        # R90 turns a 1x2 source into a 2x1 box -> does not fit a 2x2 slot.
        with self.assertRaises(ApiError):
            ct.maps_for_rect(slot, {"x": 0, "y": 0, "w": 1, "h": 2}, 90)
        # A 2x2 source at R90 fits a 2x2 slot.
        mappings = ct.maps_for_rect(slot, {"x": 0, "y": 0, "w": 2, "h": 2}, 90)
        self.assertEqual(len(mappings), 4)


class SpecValidationTests(unittest.TestCase):
    def test_slots_must_tile_without_overlap(self):
        body = {"boards": [board_body(
            "B1", 3, 2, [],
            [{"slot_id": "A", "x": 0, "y": 0, "w": 2, "h": 2},
             {"slot_id": "B", "x": 2, "y": 0, "w": 1, "h": 2}])]}
        boards = ct.parse_batch_boards(body)
        self.assertEqual(sum(len(b.slots) for b in boards), 2)

        bad_rect = {"boards": [board_body(
            "B1", 3, 2, [],
            [{"slot_id": "A", "x": 0, "y": 0, "w": 2, "h": 2},
             {"slot_id": "C", "x": 0, "y": 2, "w": 3, "h": 0}])]}
        with self.assertRaises(ApiError) as ctx:
            ct.parse_batch_boards(bad_rect)
        self.assertEqual(ctx.exception.code, "BAD_SLOT_RECT")

        gap = {"boards": [board_body(
            "B1", 3, 2, [],
            [{"slot_id": "A", "x": 0, "y": 0, "w": 2, "h": 2}])]}
        with self.assertRaises(ApiError) as ctx:
            ct.parse_batch_boards(gap)
        self.assertEqual(ctx.exception.code, "SLOTS_NOT_TILING")

        overlap2 = {"boards": [board_body(
            "B1", 3, 2, [],
            [{"slot_id": "A", "x": 0, "y": 0, "w": 2, "h": 2},
             {"slot_id": "B", "x": 1, "y": 0, "w": 2, "h": 2}])]}
        with self.assertRaises(ApiError) as ctx:
            ct.parse_batch_boards(overlap2)
        self.assertEqual(ctx.exception.code, "SLOT_OVERLAP")

    def test_blank_cells_default_to_zero_interval(self):
        spec = ct.parse_board_spec(board_body(
            "B1", 2, 2,
            [{"x": 1, "y": 1, "min": 2, "max": 3}],
            [{"slot_id": "S", "x": 0, "y": 0, "w": 2, "h": 2}]))
        self.assertEqual(spec.bounds[(0, 0)], (0, 0))
        self.assertEqual(spec.bounds[(1, 1)], (2, 3))


class SolverTests(unittest.TestCase):
    def _demo_sources(self):
        a_grid = [
            [0, 1, 0, 1, 1, 0],
            [0, 2, 0, 2, 2, 0],
            [0, 3, 0, 3, 3, 0],
            [0, 2, 0, 2, 2, 0],
        ]
        reuse_a = {(1, y) for y in range(4)} | {(x, y) for x in (3, 4) for y in range(4)}
        src_a = make_source("cloth", "CL-A", 6, 4, a_grid, reuse_a)
        z_grid = [[0, 0, 1, 1], [0, 0, 2, 2], [0, 0, 1, 2]]
        src_z = make_source("cloth", "CL-Z", 4, 3, z_grid)
        return [src_a, src_z]

    def test_batch_allocates_disjoint_pieces_across_boards(self):
        body = {"boards": [
            board_body("B-JIA", 4, 1,
                       [{"x": 0, "y": 0, "min": 2, "max": 3},
                        {"x": 1, "y": 0, "min": 3, "max": 3},
                        {"x": 2, "y": 0, "min": 2, "max": 3},
                        {"x": 3, "y": 0, "min": 1, "max": 2}],
                       [{"slot_id": "S-JIA", "x": 0, "y": 0, "w": 4, "h": 1}]),
            board_body("B-LING", 3, 2,
                       [{"x": 2, "y": 0, "min": 1, "max": 2},
                        {"x": 2, "y": 1, "min": 2, "max": 3}],
                       [{"slot_id": "S-L0", "x": 0, "y": 0, "w": 2, "h": 2},
                        {"slot_id": "S-L1", "x": 2, "y": 0, "w": 1, "h": 2}]),
        ]}
        boards = ct.parse_batch_boards(body)
        out = ct.solve_batch(boards, self._demo_sources())
        self.assertTrue(out["feasible"], out["diagnostics"])
        # Every slot assigned exactly once.
        self.assertEqual({a["slot_id"] for a in out["assignments"]},
                         {"S-JIA", "S-L0", "S-L1"})
        # All consumed source cells are pairwise disjoint across the batch.
        consumed: set[tuple] = set()
        for a in out["assignments"]:
            for m in a["mounted"]:
                key = (a["source_kind"], a["source_id"], m["source_x"], m["source_y"])
                self.assertNotIn(key, consumed, f"cell reused: {key}")
                consumed.add(key)
            # Every mounted thickness satisfies the board pattern.
            spec = next(b for b in boards if b.board_id == a["board_id"])
            for m in a["mounted"]:
                lo, hi = spec.bounds[(m["board_x"], m["board_y"])]
                self.assertTrue(lo <= m["thickness"] <= hi)
        # The blank-pattern 2x2 slot must be filled by zero-thickness cloth.
        zero_slot = next(a for a in out["assignments"] if a["slot_id"] == "S-L0")
        self.assertEqual(zero_slot["source_id"], "CL-Z")
        self.assertTrue(all(m["thickness"] == 0 for m in zero_slot["mounted"]))
        # The graded strip is rotated R90 into the 4x1 board slot.
        jia = next(a for a in out["assignments"] if a["slot_id"] == "S-JIA")
        self.assertEqual(jia["source_id"], "CL-A")
        self.assertEqual(jia["orientation"], 90)
        self.assertEqual(jia["cut_rect"], {"x": 1, "y": 0, "w": 1, "h": 4})
        self.assertEqual(jia["thickness_matrix"], [[2, 3, 2, 1]])

    def test_thickness_gap_makes_batch_unfulfillable_with_diagnostics(self):
        body = {"boards": [board_body(
            "B-NOPE", 2, 2,
            [{"x": x, "y": y, "min": 5, "max": 9} for y in range(2) for x in range(2)],
            [{"slot_id": "S", "x": 0, "y": 0, "w": 2, "h": 2}])]}
        boards = ct.parse_batch_boards(body)
        out = ct.solve_batch(boards, self._demo_sources())
        self.assertFalse(out["feasible"])
        self.assertEqual(out["assignments"], [])
        slot_diag = next(d for d in out["diagnostics"] if d["level"] == "slot")
        self.assertTrue(any("厚度区间不匹配" in r for r in slot_diag["reasons"]))
        batch_diag = next(d for d in out["diagnostics"] if d["level"] == "batch")
        self.assertEqual(batch_diag["code"], "NO_COVERING_PIECE")

    def test_global_cell_conflict_is_reported(self):
        # Two 1x1 slots each need the only thickness-2 cell of a 1x1 cloth,
        # but they are in the SAME batch: the joint problem is infeasible.
        race = make_source("cloth", "CL-RACE", 1, 1, [[2]])
        body = {"boards": [
            board_body("B1", 1, 1, [{"x": 0, "y": 0, "min": 2, "max": 2}],
                       [{"slot_id": "S1", "x": 0, "y": 0, "w": 1, "h": 1}]),
            board_body("B2", 1, 1, [{"x": 0, "y": 0, "min": 2, "max": 2}],
                       [{"slot_id": "S2", "x": 0, "y": 0, "w": 1, "h": 1}]),
        ]}
        boards = ct.parse_batch_boards(body)
        out = ct.solve_batch(boards, [race])
        self.assertFalse(out["feasible"])
        batch_diag = next(d for d in out["diagnostics"] if d["level"] == "batch")
        self.assertEqual(batch_diag["code"], "SOURCE_CELL_CONFLICT")

    def test_taken_and_non_reuse_cells_are_not_candidates(self):
        grid = [[1, 1], [1, 1]]
        src = make_source("cloth", "CL-X", 2, 2, grid,
                          reuse={(0, 0), (1, 0)}, taken={(0, 0)})
        slot = ct.Slot("B", "S", 0, 0, 1, 1)
        options = ct.enumerate_slot_options(
            slot, {(0, 0): (1, 1)}, [src])
        self.assertEqual(len(options), 1)
        self.assertEqual((options[0].rect_x, options[0].rect_y), (1, 0))


class HttpCutFlowTests(unittest.TestCase):
    """In-process real HTTP server + SQLite for the cutting API happy path."""

    server: FlockServer | None = None
    thread: threading.Thread | None = None
    tmp: tempfile.TemporaryDirectory | None = None
    base: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.tmp.name) / "workorder.db")
        init_db(db_path, "workorder")
        cls.server = FlockServer(("127.0.0.1", 0), AppHandler, "workorder", db_path, {})
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server is not None:
            cls.server.shutdown()
            cls.server.server_close()
        if cls.tmp is not None:
            cls.tmp.cleanup()

    def call(self, method: str, path: str, payload: dict | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # noqa: F821
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_full_register_plan_confirm_retest_ship_chain(self):
        manifest = {
            "schema": "flocklab-manifest/1", "cloth_id": "CL-T1",
            "device_id": "DEV-A",
            "pattern": {"pattern_id": "P", "width": 2, "height": 2, "cells": []},
            "actual_cells": [
                {"x": 0, "y": 0, "thickness": 2},
                {"x": 1, "y": 0, "thickness": 2},
                {"x": 0, "y": 1, "thickness": 3},
                {"x": 1, "y": 1, "thickness": 3},
            ],
        }
        status, reg = self.call("POST", "/api/cut/cloths/register", {
            "cloth_id": "CL-T1", "manifest": manifest,
            "reuse_cells": [{"x": 0, "y": 0}, {"x": 1, "y": 0},
                            {"x": 0, "y": 1}, {"x": 1, "y": 1}]})
        self.assertEqual(status, 200, reg)
        self.assertFalse(reg["idempotent"])

        # Duplicate registration with same content is idempotent.
        status, reg2 = self.call("POST", "/api/cut/cloths/register", {
            "cloth_id": "CL-T1", "manifest": manifest,
            "reuse_cells": [{"x": 1, "y": 1}, {"x": 0, "y": 1},
                            {"x": 1, "y": 0}, {"x": 0, "y": 0}]})
        self.assertEqual(status, 200, reg2)
        self.assertTrue(reg2["idempotent"])

        board_t1 = board_body(
            "B-T1", 2, 2,
            [{"x": 0, "y": 0, "min": 2, "max": 2},
             {"x": 1, "y": 0, "min": 2, "max": 2},
             {"x": 0, "y": 1, "min": 3, "max": 3},
             {"x": 1, "y": 1, "min": 3, "max": 3}],
            [{"slot_id": "S", "x": 0, "y": 0, "w": 2, "h": 2}])
        plan_body = {"plan_id": "PLAN-T1", "boards": [board_t1],
                     "sources": {"cloth_ids": ["CL-T1"], "board_ids": []}}
        status, plan = self.call("POST", "/api/cut/plans", plan_body)
        self.assertEqual(status, 200, plan)
        self.assertTrue(plan["feasible"], plan)

        status, conf = self.call("POST", "/api/cut/plans/PLAN-T1/confirm",
                                 {"confirm_id": "CF-T1"})
        self.assertEqual(status, 200, conf)
        self.assertEqual(conf["board_count"], 1)
        # Retry same business number returns the original result.
        status, replay = self.call("POST", "/api/cut/plans/PLAN-T1/confirm",
                                    {"confirm_id": "CF-T1"})
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["cuts"][0]["cut_id"], conf["cuts"][0]["cut_id"])
        # Same number, changed content -> conflict.
        status, conflict = self.call("POST", "/api/cut/plans/PLAN-T1/confirm",
                                     {"confirm_id": "CF-T1", "note": "changed"})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "REQUEST_CONFLICT")

        status, board = self.call("GET", "/api/cut/boards/B-T1")
        self.assertEqual(status, 200)
        self.assertTrue(board["coverage"]["complete"])
        self.assertTrue(board["deviation"]["compliant"])
        self.assertEqual(board["cells"][2]["provenance"]["origin_cloth_id"], "CL-T1")

        # Late retest bumps origin (0,1) from 3 to 5 -> board now over target.
        status, rt = self.call("POST", "/api/cut/cloths/CL-T1/retest",
                               {"retest_id": "RT-T1",
                                "measurements": [{"x": 0, "y": 1, "thickness": 5}]})
        self.assertEqual(status, 200, rt)
        self.assertTrue(any(a["board_id"] == "B-T1" for a in rt["affected_boards"]))
        status, board2 = self.call("GET", "/api/cut/boards/B-T1")
        over = next(c for c in board2["cells"] if c["x"] == 0 and c["y"] == 1)
        self.assertEqual(over["thickness"], 5)
        self.assertEqual(over["status"], "over")
        self.assertFalse(board2["deviation"]["compliant"])

        # Shipping a non-compliant board is rejected.
        status, ship_err = self.call("POST", "/api/cut/boards/B-T1/ship",
                                     {"ship_id": "SHIP-T1"})
        self.assertEqual(status, 409)
        self.assertEqual(ship_err["error"]["code"], "SHIP_THICKNESS_NOT_OK")

        # Corrective retest (last accepted wins) restores compliance; ship OK.
        status, _ = self.call("POST", "/api/cut/cloths/CL-T1/retest",
                              {"retest_id": "RT-T2",
                               "measurements": [{"x": 0, "y": 1, "thickness": 3}]})
        self.assertEqual(status, 200)
        status, ship = self.call("POST", "/api/cut/boards/B-T1/ship",
                                 {"ship_id": "SHIP-T1"})
        self.assertEqual(status, 200, ship)
        self.assertEqual(ship["status"], "shipped")
        self.assertTrue(ship["shipment"]["deviation"]["compliant"])
        # A further late retest changes latest deviation but not the frozen one.
        status, _ = self.call("POST", "/api/cut/cloths/CL-T1/retest",
                              {"retest_id": "RT-T3",
                               "measurements": [{"x": 0, "y": 1, "thickness": 4}]})
        self.assertEqual(status, 200)
        status, shipped = self.call("GET", "/api/cut/boards/B-T1")
        self.assertEqual(shipped["status"], "shipped")
        self.assertTrue(shipped["shipment"]["deviation"]["compliant"])
        frozen_cell = next(c for c in shipped["shipment"]["frozen_cells"]
                           if c["x"] == 0 and c["y"] == 1)
        self.assertEqual(frozen_cell["thickness"], 3)
        latest_over = next(c for c in shipped["latest_deviation"]["cells"]
                           if c["x"] == 0 and c["y"] == 1)
        self.assertEqual(latest_over["actual"], 4)
        self.assertEqual(latest_over["status"], "over")

        # Shipped board is excluded from cutting sources.
        board_t2 = board_body(
            "B-T2", 1, 1, [{"x": 0, "y": 0, "min": 2, "max": 2}],
            [{"slot_id": "S", "x": 0, "y": 0, "w": 1, "h": 1}])
        plan2 = {"plan_id": "PLAN-T2", "boards": [board_t2],
                 "sources": {"cloth_ids": [], "board_ids": ["B-T1"]}}
        status, p2 = self.call("POST", "/api/cut/plans", plan2)
        self.assertEqual(status, 409)
        self.assertEqual(p2["error"]["code"], "BOARD_SHIPPED_EXCLUDED")

        status, state = self.call("GET", "/api/cut/state")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(state["counts"]["cut_boards"], 1)


if __name__ == "__main__":
    unittest.main()
