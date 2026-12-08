"""Tests for the frame-booking (压框预约/搬框排程) domain and HTTP router."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from flocklab import framebooking as fb
from flocklab.db import init_db
from flocklab.server import AppHandler, FlockServer
from flocklab.timeutil import now_iso


SHIFT_BODY = {
    "shift_id": "SHIFT-TEST-1",
    "shift_end": 120,
    "stations": [
        {"station_id": "DEV-A", "name": "植绒机甲甲"},
        {"station_id": "DEV-B", "name": "植绒机甲乙"},
    ],
    "frames": [
        {"frame_id": "F1", "initial_station": "DEV-A",
         "move_minutes": {"DEV-A->DEV-B": 10, "DEV-B->DEV-A": 10}},
        {"frame_id": "F2", "initial_station": "DEV-B",
         "move_minutes": {"DEV-A->DEV-B": 8, "DEV-B->DEV-A": 8}},
    ],
}


def booking(bid: str, w0: int, w1: int, minutes: int,
            options: list[tuple[str, str]]) -> dict:
    return {
        "booking_id": bid, "window_start": w0, "window_end": w1,
        "minutes": minutes,
        "options": [{"station_id": s, "frame_id": f} for s, f in options],
    }


class DomainSolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = fb.parse_shift_open(SHIFT_BODY)

    def test_headline_same_frame_switches_station(self) -> None:
        b1 = fb.parse_booking(booking("BK-A", 0, 60, 10, [("DEV-A", "F1")]), self.cfg)
        b2 = fb.parse_booking(booking("BK-B", 0, 90, 15, [("DEV-B", "F1")]), self.cfg)
        res = fb.solve_schedule(
            cfg=self.cfg, clock=0, downtimes=[],
            positions={"F1": "DEV-A", "F2": "DEV-B"}, anchors=[], bookings=[b1, b2])
        self.assertTrue(res.feasible, res.diagnostics)
        arr = res.arrangement()
        self.assertEqual([c["booking_id"] for c in arr["classes"]], ["BK-A", "BK-B"])
        move = next(m for m in arr["moves"] if m["frame_id"] == "F1")
        self.assertEqual((move["from_station"], move["to_station"]),
                         ("DEV-A", "DEV-B"))
        # BK-A [0,10); move [10,20) of 10; BK-B earliest [20,35).
        self.assertEqual((move["start"], move["end"]), (10, 20))
        cb = next(c for c in arr["classes"] if c["booking_id"] == "BK-B")
        self.assertEqual((cb["start"], cb["end"]), (20, 35))
        self.assertEqual(fb.verify_arrangement(
            self.cfg, res.classes, res.moves, []), [])

    def test_downtime_blocks_class_but_not_move(self) -> None:
        # F1 starts at DEV-A; lesson at DEV-A with a long downtime covering
        # every early start; only the post-downtime slot works.
        down = [fb.DowntimeInterval("DT1", "DEV-A", 50, 80)]
        b = fb.parse_booking(booking("BK-D", 40, 110, 20, [("DEV-A", "F1")]), self.cfg)
        res = fb.solve_schedule(
            cfg=self.cfg, clock=41, downtimes=down,
            positions={"F1": "DEV-B", "F2": "DEV-B"}, anchors=[], bookings=[b])
        self.assertTrue(res.feasible, res.diagnostics)
        c = res.classes[0]
        self.assertEqual((c.start, c.end), (80, 100))
        # Move B->A of 10 is placed [70,80), inside/around downtime but allowed.
        m = res.moves[0]
        self.assertEqual((m.from_station, m.to_station, m.start, m.end),
                         ("DEV-B", "DEV-A", 70, 80))
        problems = fb.verify_arrangement(self.cfg, res.classes, res.moves, down, clock=41)
        self.assertEqual(problems, [])

    def test_overdue_started_move_occupies_frame_till_shift_end(self) -> None:
        b = fb.parse_booking(booking("BK-LATE", 0, 120, 10, [("DEV-B", "F1")]), self.cfg)
        anchor = fb.StartedAnchor(
            op_id="OP-MV-1", kind="move", frame_id="F1", start=10, end=20, clock=22,
            from_station="DEV-A", to_station="DEV-B")
        res = fb.solve_schedule(
            cfg=self.cfg, clock=22, downtimes=[],
            positions={"F1": "DEV-A", "F2": "DEV-B"}, anchors=[anchor], bookings=[b])
        self.assertFalse(res.feasible)
        self.assertTrue(res.diagnostics)

    def test_parse_rejects_bad_windows_and_unknown_combos(self) -> None:
        with self.assertRaises(fb.ApiError) as ctx:
            fb.parse_booking(booking("X", 0, 5, 10, [("DEV-A", "F1")]), self.cfg)
        self.assertEqual(ctx.exception.code, "WINDOW_TOO_SHORT")
        with self.assertRaises(fb.ApiError) as ctx:
            fb.parse_booking(booking("X", 0, 60, 10, [("DEV-C", "F1")]), self.cfg)
        self.assertEqual(ctx.exception.code, "OPTION_STATION_UNKNOWN")
        # One frame is legal; exactly two stations are required.
        one_frame = fb.parse_shift_open({**SHIFT_BODY, "frames": SHIFT_BODY["frames"][:1]})
        self.assertEqual(len(one_frame.frames), 1)
        bad = {**SHIFT_BODY, "stations": SHIFT_BODY["stations"][:1]}
        with self.assertRaises(fb.ApiError) as ctx2:
            fb.parse_shift_open(bad)
        self.assertEqual(ctx2.exception.code, "BAD_STATIONS")

    def test_six_bookings_three_frames_scale(self) -> None:
        cfg = fb.parse_shift_open({
            **SHIFT_BODY,
            "frames": SHIFT_BODY["frames"] + [
                {"frame_id": "F3", "initial_station": "DEV-A",
                 "move_minutes": {"DEV-A->DEV-B": 5, "DEV-B->DEV-A": 5}}],
        })
        bookings = [
            fb.parse_booking(booking(f"B{i}", 0, 120, 10,
                                     [("DEV-A", f"F{(i % 3) + 1}"),
                                      ("DEV-B", f"F{(i % 3) + 1}")]), cfg)
            for i in range(6)
        ]
        res = fb.solve_schedule(cfg=cfg, clock=0, downtimes=[],
                                positions={"F1": "DEV-A", "F2": "DEV-B", "F3": "DEV-A"},
                                anchors=[], bookings=bookings)
        self.assertTrue(res.feasible, res.diagnostics)
        self.assertEqual(fb.verify_arrangement(
            cfg, res.classes, res.moves, []), [])


class HttpFrameFlowTests(unittest.TestCase):
    server: FlockServer | None = None
    thread: threading.Thread | None = None
    tmp: tempfile.TemporaryDirectory | None = None
    base: str = ""
    db_path: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = str(Path(cls.tmp.name) / "workorder.db")
        init_db(cls.db_path, "workorder")
        cls.server = FlockServer(("127.0.0.1", 0), AppHandler, "workorder",
                                 cls.db_path, {})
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
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def post(self, path: str, payload: dict | None = None):
        return self.call("POST", path, payload or {})

    def get(self, path: str):
        return self.call("GET", path)

    def find_op(self, overview: dict, booking_id: str, kind: str,
                status: str | None = "scheduled") -> dict:
        ops = [o for o in overview["executable"]
               if o["booking_id"] == booking_id and o["kind"] == kind
               and (status is None or o["status"] == status)]
        self.assertTrue(ops, f"no {kind} op for {booking_id} in {overview['executable']}")
        return ops[0]

    def test_full_lifecycle_idempotency_and_restart(self) -> None:
        # 1. open shift (no devices registered yet -> soft linkage passes)
        status, opened = self.post("/api/frame/shift/open", SHIFT_BODY)
        self.assertEqual(status, 200, opened)
        self.assertFalse(opened["idempotent"])
        # same shift id replay / conflict
        status, replay = self.post("/api/frame/shift/open", SHIFT_BODY)
        self.assertEqual(status, 200)
        self.assertTrue(replay["idempotent"])
        status, conflict = self.post("/api/frame/shift/open", {**SHIFT_BODY, "shift_end": 90})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "REQUEST_CONFLICT")

        # 2. headline pair: same F1 must switch DEV-A -> DEV-B
        b_h1 = booking("BK-H1", 0, 60, 10, [("DEV-A", "F1")])
        b_h2 = booking("BK-H2", 0, 90, 15, [("DEV-B", "F1")])
        status, r1 = self.post("/api/frame/bookings", b_h1)
        self.assertEqual(status, 200, r1)
        status, r2 = self.post("/api/frame/bookings", b_h2)
        self.assertEqual(status, 200, r2)
        moves = [m for m in r2["arrangement"]["moves"] if m["frame_id"] == "F1"]
        self.assertEqual(len(moves), 1)
        self.assertEqual((moves[0]["from_station"], moves[0]["to_station"]),
                         ("DEV-A", "DEV-B"))
        self.assertEqual((moves[0]["start"], moves[0]["end"]), (10, 20))
        # booking idempotency + same-id changed content
        status, r1_replay = self.post("/api/frame/bookings", b_h1)
        self.assertEqual(status, 200)
        self.assertTrue(r1_replay["idempotent"])
        self.assertEqual(r1_replay["plan"]["plan_id"], r1["plan"]["plan_id"])
        status, bconf = self.post("/api/frame/bookings", {**b_h1, "minutes": 12})
        self.assertEqual(status, 409)
        self.assertEqual(bconf["error"]["code"], "REQUEST_CONFLICT")

        ov = self.get("/api/frame/overview")[1]
        c_h1 = self.find_op(ov, "BK-H1", "class")
        self.assertEqual((c_h1["start_min"], c_h1["end_min"]), (0, 10))
        m_h = self.find_op(ov, "BK-H2", "move")
        c_h2 = self.find_op(ov, "BK-H2", "class")
        self.assertEqual((m_h["start_min"], m_h["end_min"]), (10, 20))
        self.assertEqual((c_h2["start_min"], c_h2["end_min"]), (20, 35))

        # 3. start H1 exactly at scheduled minute; wrong minute rejected
        status, bad_start = self.post(f"/api/frame/ops/{c_h1['op_id']}/start",
                                      {"report_id": "R-H1-S", "actual_start": 1})
        self.assertEqual(status, 409)
        self.assertEqual(bad_start["error"]["code"], "START_MINUTE_MISMATCH")
        status, s1 = self.post(f"/api/frame/ops/{c_h1['op_id']}/start",
                               {"report_id": "R-H1-S", "actual_start": 0})
        self.assertEqual(status, 200, s1)
        # replay same report number returns original; changed content conflicts
        status, s1_rep = self.post(f"/api/frame/ops/{c_h1['op_id']}/start",
                                   {"report_id": "R-H1-S", "actual_start": 0})
        self.assertEqual(status, 200)
        self.assertTrue(s1_rep["idempotent"])
        status, s1_conf = self.post(f"/api/frame/ops/{c_h1['op_id']}/start",
                                    {"report_id": "R-H1-S", "actual_start": 2})
        self.assertEqual(status, 409)
        self.assertEqual(s1_conf["error"]["code"], "REQUEST_CONFLICT")
        # double start with a new report id rejected
        status, double = self.post(f"/api/frame/ops/{c_h1['op_id']}/start",
                                   {"report_id": "R-H1-S2", "actual_start": 0})
        self.assertEqual(status, 409)
        self.assertEqual(double["error"]["code"], "OP_ALREADY_STARTED")
        # complete H1 on time
        status, e1 = self.post(f"/api/frame/ops/{c_h1['op_id']}/complete",
                               {"report_id": "R-H1-E", "actual_end": 10})
        self.assertEqual(status, 200, e1)
        self.assertEqual(e1["op"]["status"], "completed")

        # 4. start the F1 move at 10; report it late: overdue past estimate
        ov = self.get("/api/frame/overview")[1]
        m_now = self.find_op(ov, "BK-H2", "move")
        status, ms = self.post(f"/api/frame/ops/{m_now['op_id']}/start",
                               {"report_id": "R-MH-S", "actual_start": 10})
        self.assertEqual(status, 200, ms)
        # too-short completion must be rejected and leave position unchanged
        status, short = self.post(f"/api/frame/ops/{m_now['op_id']}/complete",
                                  {"report_id": "R-MH-E-SHORT", "actual_end": 15})
        self.assertEqual(status, 409)
        self.assertEqual(short["error"]["code"], "MOVE_DURATION_TOO_SHORT")
        ov = self.get("/api/frame/overview")[1]
        f1 = next(f for f in ov["frames"] if f["frame_id"] == "F1")
        self.assertEqual(f1["location"]["state"], "in_transit")
        self.assertEqual(f1["current_station"], "DEV-A")

        # advance past estimated end (20) without completion -> cascade pending
        status, adv = self.post("/api/frame/clock/advance", {"to": 22})
        self.assertEqual(status, 200, adv)
        self.assertFalse(adv["reconcile"]["published"])
        self.assertTrue(any(b["booking_id"] == "BK-H2"
                            for b in adv["reconcile"]["pending_reschedule"]))
        ov = self.get("/api/frame/overview")[1]
        self.assertEqual([b["booking_id"] for b in ov["pending_reschedule"]], ["BK-H2"])
        f1 = next(f for f in ov["frames"] if f["frame_id"] == "F1")
        self.assertTrue(f1["location"]["estimated_end_passed"])
        self.assertEqual(f1["location"]["effective_busy_until"], 120)
        # explicit replan still impossible while move overdue till shift end
        status, rp = self.post("/api/frame/replan", {"request_id": "RP-OVERDUE"})
        self.assertEqual(status, 200)
        self.assertFalse(rp["published"])
        status, rp_rep = self.post("/api/frame/replan", {"request_id": "RP-OVERDUE"})
        self.assertTrue(rp_rep["idempotent"])

        # 5. late completion at 26 (actual 16 >= registered 10): position moves
        status, me = self.post(f"/api/frame/ops/{m_now['op_id']}/complete",
                               {"report_id": "R-MH-E-LATE", "actual_end": 26})
        self.assertEqual(status, 200, me)
        self.assertTrue(me["late"])
        self.assertEqual(me["frame_position"]["station"], "DEV-B")
        self.assertTrue(me["reconcile"]["published"])
        ov = self.get("/api/frame/overview")[1]
        self.assertEqual(ov["pending_reschedule"], [])
        f1 = next(f for f in ov["frames"] if f["frame_id"] == "F1")
        self.assertEqual(f1["location"]["state"], "at_station")
        self.assertEqual(f1["location"]["station"], "DEV-B")
        c2 = self.find_op(ov, "BK-H2", "class")
        self.assertEqual((c2["start_min"], c2["end_min"]), (26, 41))
        # run the rescheduled lesson to completion
        status, cs = self.post(f"/api/frame/ops/{c2['op_id']}/start",
                               {"report_id": "R-C2-S", "actual_start": 26})
        self.assertEqual(status, 200, cs)
        status, ce = self.post(f"/api/frame/ops/{c2['op_id']}/complete",
                               {"report_id": "R-C2-E", "actual_end": 41})
        self.assertEqual(status, 200, ce)
        self.assertEqual(ce["reconcile"]["pending_reschedule"], [])

        # 6. downtime + booking that must avoid it; change downtime re-pulls ops
        status, dt = self.post("/api/frame/downtime", {
            "downtime_id": "DT-A-1", "station_id": "DEV-A", "start": 50, "end": 70,
            "note": "甲机保养"})
        self.assertEqual(status, 200, dt)
        b3 = booking("BK-DT", 40, 110, 20, [("DEV-A", "F1")])
        status, r3 = self.post("/api/frame/bookings", b3)
        self.assertEqual(status, 200, r3)
        ov = self.get("/api/frame/overview")[1]
        cdt = self.find_op(ov, "BK-DT", "class")
        self.assertEqual((cdt["start_min"], cdt["end_min"]), (70, 90))
        mdt = self.find_op(ov, "BK-DT", "move")
        self.assertEqual((mdt["start_min"], mdt["end_min"]), (60, 70))
        status, chg = self.post("/api/frame/downtime/DT-A-1/change",
                                {"change_id": "CHG-1", "start": 60, "end": 80})
        self.assertEqual(status, 200, chg)
        self.assertTrue(chg["reconcile"]["published"])
        ov = self.get("/api/frame/overview")[1]
        cdt2 = self.find_op(ov, "BK-DT", "class")
        self.assertEqual((cdt2["start_min"], cdt2["end_min"]), (80, 100))
        mdt2 = self.find_op(ov, "BK-DT", "move")
        self.assertEqual((mdt2["start_min"], mdt2["end_min"]), (70, 80))
        # old instruction ids were withdrawn
        old_op = self.get(f"/api/frame/ops/{cdt['op_id']}")[1]
        self.assertEqual(old_op["status"], "withdrawn")

        # 7. infeasible new request is rejected and changes nothing
        b4 = booking("BK-TIGHT", 70, 110, 30, [("DEV-A", "F1")])
        status, rej = self.post("/api/frame/bookings", b4)
        self.assertEqual(status, 409)
        self.assertEqual(rej["error"]["code"], "BOOKING_NOT_FULFILLABLE")
        self.assertTrue(rej["error"]["details"]["diagnostics"])
        status, ov2 = self.get("/api/frame/overview")
        self.assertEqual(status, 200)
        self.assertNotIn("BK-TIGHT", [b["booking_id"] for b in ov2["bookings"]])

        # 8. cancel an unstarted booking withdraws its instructions
        b5 = booking("BK-CANCEL", 0, 120, 20, [("DEV-A", "F2")])
        status, r5 = self.post("/api/frame/bookings", b5)
        self.assertEqual(status, 200, r5)
        ov = self.get("/api/frame/overview")[1]
        c5 = self.find_op(ov, "BK-CANCEL", "class")
        status, canc = self.post("/api/frame/bookings/BK-CANCEL/cancel",
                                 {"cancel_id": "CANCEL-1", "reason": "老师改期"})
        self.assertEqual(status, 200, canc)
        self.assertEqual(canc["status"], "cancelled")
        status, c5old = self.get(f"/api/frame/ops/{c5['op_id']}")
        self.assertEqual(c5old["status"], "withdrawn")
        status, canc_rep = self.post("/api/frame/bookings/BK-CANCEL/cancel",
                                     {"cancel_id": "CANCEL-1", "reason": "老师改期"})
        self.assertTrue(canc_rep["idempotent"])
        # cancel a started class is refused
        status, cancel_done = self.post("/api/frame/bookings/BK-H1/cancel",
                                        {"cancel_id": "CANCEL-H1"})
        self.assertEqual(status, 409)
        self.assertEqual(cancel_done["error"]["code"], "BOOKING_FINISHED")

        # 9. restart: a second in-process server on the same SQLite file keeps
        #    the books and old report numbers still return the original result.
        server2 = FlockServer(("127.0.0.1", 0), AppHandler, "workorder",
                              self.db_path, {})
        base2 = f"http://127.0.0.1:{server2.server_address[1]}"
        t2 = threading.Thread(target=server2.serve_forever, daemon=True)
        t2.start()
        try:
            def call2(method: str, path: str, payload: dict | None = None):
                data = None
                headers = {"Accept": "application/json"}
                if payload is not None:
                    data = json.dumps(payload).encode("utf-8")
                    headers["Content-Type"] = "application/json"
                req = urllib.request.Request(base2 + path, data=data, headers=headers,
                                             method=method)
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode())
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode())

            status, ov_restart = call2("GET", "/api/frame/overview")
            self.assertEqual(status, 200)
            self.assertEqual(ov_restart["clock"], 41)
            self.assertEqual(ov_restart["shift"]["shift_id"], "SHIFT-TEST-1")
            self.assertEqual(len(ov_restart["frames"]), 2)
            status, replay_late = call2(
                "POST", f"/api/frame/ops/{m_now['op_id']}/complete",
                {"report_id": "R-MH-E-LATE", "actual_end": 26})
            self.assertEqual(status, 200, replay_late)
            self.assertTrue(replay_late["idempotent"])
            self.assertEqual(replay_late["frame_position"]["station"], "DEV-B")
            status, state = call2("GET", "/api/frame/state")
            self.assertEqual(status, 200)
            self.assertEqual(state["counts"]["fb_bookings"], 4)
            self.assertEqual(state["counts"]["fb_bookings_cancelled"], 1)
        finally:
            server2.shutdown()
            server2.server_close()


class HttpConcurrencyTests(unittest.TestCase):
    """Two contending bookings submitted in parallel: exactly one is accepted."""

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
        status, opened = cls.call_static("POST", "/api/frame/shift/open", SHIFT_BODY)
        assert status == 200, opened

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server is not None:
            cls.server.shutdown()
            cls.server.server_close()
        if cls.tmp is not None:
            cls.tmp.cleanup()

    @classmethod
    def call_static(cls, method: str, path: str, payload: dict | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(cls.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_parallel_bookings_serialize(self) -> None:
        # Both want DEV-B/F2 for 40 minutes inside [41,90): each alone fits
        # [41,81), jointly they cannot both fit station B.
        bodies = [
            booking("BK-RACE-A", 41, 90, 40, [("DEV-B", "F2")]),
            booking("BK-RACE-B", 41, 90, 40, [("DEV-B", "F2")]),
        ]
        results: list[tuple[str, int, dict]] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def race(body: dict) -> None:
            barrier.wait()
            status, payload = self.call_static("POST", "/api/frame/bookings", body)
            with lock:
                results.append((body["booking_id"], status, payload))

        threads = [threading.Thread(target=race, args=(b,)) for b in bodies]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(results), 2)
        ok = [r for r in results if r[1] == 200]
        err = [r for r in results if r[1] == 409]
        self.assertEqual(len(ok), 1, results)
        self.assertEqual(len(err), 1, results)
        self.assertEqual(err[0][2]["error"]["code"], "BOOKING_NOT_FULFILLABLE")
        status, ov = self.call_static("GET", "/api/frame/overview")
        stored = {b["booking_id"]: b["status"] for b in ov["bookings"]}
        # The loser's transaction rolled back its tentative booking row.
        self.assertEqual(len(stored), 1)
        self.assertIn(ok[0][0], stored)
        self.assertEqual(stored[ok[0][0]], "accepted")


if __name__ == "__main__":
    unittest.main()
