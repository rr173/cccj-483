#!/usr/bin/env python3
"""Repeatable end-to-end HTTP example for the FlockLab frame-booking (压框预约) service.

One work-order process hosts the whole frame-booking service (``/api/frame/*``
in the work-order SQLite database); the two flocking machines are identified by
their existing device numbers DEV-A / DEV-B (registered through the normal
device API).  The script drives the service entirely over local HTTP and asserts
every invariant from the task statement:

  1. 开班资料：两个工位 DEV-A/DEV-B、两副可搬动压框 F1/F2、每副框的初始工位
     与两个方向各自的搬运时长；同号开班重放返回原结果、同号改内容拒绝。
  2. 同一副 F1 先在 DEV-A 上第一节，随后必须搬到 DEV-B 上第二节：发布的完整安排
     含 A->B 搬运指令 [10,20) 与乙机上课 [20,35)，区间左闭右开、资源独占。
  3. 幂等预约、开始报告同号重放/同号改内容冲突；开始必须在所排分钟办理，
     错分钟被 START_MINUTE_MISMATCH 拒绝。
  4. 搬运晚到叙事（本示例的核心）：
       - F1 的 A->B 搬运在第 10 分钟准时开始，登记时长 10；
       - 第 15 分钟就报完工（实际 5 < 登记 10）被 MOVE_DURATION_TOO_SHORT 拒绝，
         框位置不变；
       - 业务分钟推进到 22（超过预计结束 20）仍未完工：重排把该框视为占用至
         班末 120，BK-F1-B 转为待重排，查询给出在途/逾期状态与原因；
       - 第 26 分钟才如实报完工（实际 16 >= 10，迟到 6 分钟），框此刻才落到
         DEV-B；系统从当前分钟 26 重新发布，后续上课改排 [26,41) 并顺利办完。
  5. 工位停用时段 [50,70) 迫使甲机上课落到 [70,90)，B->A 搬运 [58,70) 正好
     卡在停用结束前、停用期间仍允许取送框；把停用变更为 [60,80) 后撤下未开始
     指令并重排为搬运 [68,80)、上课 [80,100)。
  6. 排不齐的新预约（BK-TIGHT）被 409 BOOKING_NOT_FULFILLABLE 拒绝且不留预约；
     取消未开工的 BK-CANCEL 撤下其指令；两个并发预约争用同一「乙机+F2」组合，
     线程屏障下恰好一方接受、一方 409。
  7. 重启工单台进程：账与业务分钟保留；原搬运完工编号重送仍返回原结果；
     对胜方上课的并发开始报告恰好一方成功（OP_ALREADY_STARTED）。
  8. 把剩余指令按排程办完，最终所有预约终态正确、无待重排、无可执行指令、
     框的实际位置与在途状态正确；全部完工搬运实际时长不少于登记时长。

Run:
    python3 run_frame_example.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from flocklab.httpclient import HttpError, http_json  # noqa: E402

RUNTIME = ROOT / "runtime" / "frame-demo"
LOG_DIR = RUNTIME / "logs"
CONFIGS = ROOT / "configs"


# --------------------------------------------------------------------------- #
# reporter / process harness (same style as run_cutting_example.py)
# --------------------------------------------------------------------------- #

class Reporter:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.checks: list[tuple[bool, str, str]] = []

    def step(self, title: str) -> None:
        line = f"\n=== {title} ==="
        print(line, flush=True)
        self.lines.append(line)

    def info(self, message: str) -> None:
        print(f"  · {message}", flush=True)
        self.lines.append(f"  · {message}")

    def check(self, condition: bool, name: str, detail: str = "") -> bool:
        self.checks.append((condition, name, detail))
        mark = "PASS" if condition else "FAIL"
        line = f"  [{mark}] {name}" + (f" — {detail}" if detail else "")
        print(line, flush=True)
        self.lines.append(line)
        if not condition:
            raise AssertionError(f"check failed: {name} {detail}")
        return True

    def expect_error(self, fn: Any, expected_status: int, expected_code: str,
                     name: str) -> dict[str, Any]:
        try:
            fn()
        except HttpError as exc:
            payload = exc.payload if isinstance(exc.payload, dict) else {}
            code = payload.get("error", {}).get("code")
            ok = exc.status == expected_status and code == expected_code
            self.check(ok, name, f"got HTTP {exc.status}/{code}: {exc.message}")
            return payload
        raise AssertionError(f"expected {expected_status}/{expected_code} but request succeeded: {name}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_health(base_url: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=1.5) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            last = exc
            time.sleep(0.25)
    raise RuntimeError(f"service did not become healthy at {base_url}: {last}")


class ServiceProcess:
    def __init__(self, name: str, cmd: list[str], log_path: Path):
        self.name = name
        self.cmd = cmd
        self.log_path = log_path
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_file = None

    def start(self, base_url: str) -> dict[str, Any]:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_path.open("ab", buffering=0)
        self.proc = subprocess.Popen(
            self.cmd, cwd=str(ROOT), stdout=self.log_file,
            stderr=subprocess.STDOUT, env=os.environ.copy())
        health = wait_health(base_url)
        print(f"  started {self.name} pid={self.proc.pid} health={health['role']} db={health['db']}",
              flush=True)
        return health

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        print(f"  stopped {self.name}", flush=True)


def get(base: str, path: str) -> Any:
    return http_json("GET", base + path, timeout=10)


def post(base: str, path: str, payload: dict[str, Any]) -> Any:
    return http_json("POST", base + path, payload, timeout=10)


def find_op(container: dict[str, Any], booking_id: str, kind: str,
            status: str | None = "scheduled") -> dict[str, Any]:
    ops = container.get("ops") if isinstance(container, dict) and "ops" in container \
        else container.get("executable", [])
    matches = [o for o in ops if o.get("booking_id") == booking_id and o.get("kind") == kind
               and (status is None or o.get("status") == status)]
    if not matches:
        raise AssertionError(
            f"op not found: booking={booking_id} kind={kind} status={status}; "
            f"ops={[(o.get('op_id'), o.get('booking_id'), o.get('kind'), o.get('status')) for o in ops]}")
    return matches[0]


def arrangement_lines(plan: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    arr = plan.get("arrangement", {})
    for m in arr.get("moves", []):
        lines.append(
            f"    搬运 {m['frame_id']}: {m['from_station']} -> {m['to_station']} "
            f"[{m['start']},{m['end']}) 登记 {m['duration']} 分钟（服务 {m['serves_booking_id']}）")
    for c in arr.get("classes", []):
        lines.append(
            f"    上课 {c['booking_id']}: {c['station_id']} / {c['frame_id']} "
            f"[{c['start']},{c['end']}) 连续 {c['duration']} 分钟")
    return lines


def booking_body(bid: str, w0: int, w1: int, minutes: int,
                 options: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "booking_id": bid, "window_start": w0, "window_end": w1, "minutes": minutes,
        "options": [{"station_id": s, "frame_id": f} for s, f in options],
    }


# --------------------------------------------------------------------------- #
# main narrative
# --------------------------------------------------------------------------- #

def main() -> int:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    reporter = Reporter()
    processes: list[ServiceProcess] = []

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    py = sys.executable
    cmd = [py, "-m", "flocklab.server", "--role", "workorder",
           "--db", str(RUNTIME / "workorder.db"), "--host", "127.0.0.1",
           "--port", str(port)]
    wo = ServiceProcess("workorder", cmd, LOG_DIR / "workorder.log")
    processes.append(wo)

    try:
        reporter.step("0. 启动 FlockLab 工单台（压框预约服务 /api/frame 随工单台提供）")
        wo.start(base)
        health = get(base, "/health")
        reporter.check(health["role"] == "workorder", "工单台健康检查 role=workorder",
                       json.dumps(health, ensure_ascii=False))
        reporter.info(f"工单台地址 {base}，数据库 {RUNTIME / 'workorder.db'}")

        # --- register the two existing flocking devices --------------------
        reporter.step("1. 用现有设备编号登记两个工位，并开班（两工位 / 两副框 / 双向时长）")
        for cfg_name, base_port in (("device_a.json", 18081), ("device_b.json", 18082)):
            dev_cfg = json.loads((CONFIGS / cfg_name).read_text(encoding="utf-8"))
            reg = post(base, "/api/devices/register", {
                "device_id": dev_cfg["device_id"],
                "name": dev_cfg["name"],
                "base_url": f"http://127.0.0.1:{base_port}",
                "template": dev_cfg["template"],
                "layer_thickness": dev_cfg.get("layer_thickness", 1),
                "orientations": dev_cfg.get("orientations", [0]),
            })
            reporter.check(reg.get("ok") is True and reg["device_id"] == dev_cfg["device_id"],
                           f"现有设备 {dev_cfg['device_id']} 已在工单台登记为工位编号")

        shift_body = {
            "shift_id": "SHIFT-FRAME-CLASS-20261208",
            "shift_end": 120,
            "stations": [
                {"station_id": "DEV-A", "name": "手作教室植绒机甲"},
                {"station_id": "DEV-B", "name": "手作教室植绒机乙"},
            ],
            "frames": [
                {"frame_id": "F1", "initial_station": "DEV-A",
                 "move_minutes": {"DEV-A->DEV-B": 10, "DEV-B->DEV-A": 12}},
                {"frame_id": "F2", "initial_station": "DEV-B",
                 "move_minutes": {"DEV-A->DEV-B": 8, "DEV-B->DEV-A": 8}},
            ],
        }
        opened = post(base, "/api/frame/shift/open", shift_body)
        reporter.check(opened["ok"] and opened["clock"] == 0
                       and len(opened["shift"]["stations"]) == 2
                       and len(opened["frames"]) == 2,
                       "开班成功：班次上限 120 分钟，2 工位，F1 初始在 DEV-A、F2 在 DEV-B",
                       json.dumps({f["frame_id"]: f["current_station"] for f in opened["frames"]},
                                  ensure_ascii=False))
        replay_open = post(base, "/api/frame/shift/open", shift_body)
        reporter.check(replay_open.get("idempotent") is True,
                        "同号开班重放返回原结果（idempotent=true）")
        reporter.expect_error(
            lambda: post(base, "/api/frame/shift/open", {**shift_body, "shift_end": 90}),
            409, "REQUEST_CONFLICT", "同号开班改内容（shift_end 120→90）被拒绝")
        overview = get(base, "/api/frame/overview")
        f1 = next(f for f in overview["frames"] if f["frame_id"] == "F1")
        reporter.check(f1["location"]["state"] == "at_station"
                       and f1["location"]["station"] == "DEV-A",
                       "查询给出 F1 实际位置：在 DEV-A（F2 在 DEV-B）")

        # --- headline: same frame switches workstations ---------------------
        reporter.step("2. 两节课都指定 F1：第一节在 DEV-A，第二节只能在 DEV-B —— 必须换工位")
        b_a = booking_body("BK-F1-A", 0, 60, 10, [("DEV-A", "F1")])
        b_b = booking_body("BK-F1-B", 0, 90, 15, [("DEV-B", "F1")])
        ra = post(base, "/api/frame/bookings", b_a)
        reporter.check(ra["accepted"] and ra["plan"]["seq"] == 1,
                       "BK-F1-A（甲机/F1，[0,60) 内连续 10 分钟）接受并发布 FP-0001")
        rb = post(base, "/api/frame/bookings", b_b)
        reporter.check(rb["accepted"] and rb["plan"]["seq"] == 2,
                       "BK-F1-B（乙机/F1，[0,90) 内连续 15 分钟）与已接受预约联合排齐并发布完整安排 FP-0002")
        print("\n".join(arrangement_lines(rb["plan"])), flush=True)
        arr = rb["arrangement"]
        move_ab = next(m for m in arr["moves"] if m["frame_id"] == "F1"
                       and m["from_station"] == "DEV-A" and m["to_station"] == "DEV-B")
        class_a = next(c for c in arr["classes"] if c["booking_id"] == "BK-F1-A")
        class_b = next(c for c in arr["classes"] if c["booking_id"] == "BK-F1-B")
        reporter.check((class_a["start"], class_a["end"]) == (0, 10),
                       "第一节 BK-F1-A 排在 [0,10)，工位 DEV-A / 框 F1")
        reporter.check((move_ab["start"], move_ab["end"], move_ab["duration"]) == (10, 20, 10),
                       "F1 换工位搬运 A->B 排在 [10,20)，时长取开班登记的 10 分钟，紧接第一节结束")
        reporter.check((class_b["start"], class_b["end"]) == (20, 35),
                       "第二节 BK-F1-B 排在搬运结束后的 [20,35)，同一副 F1 此时在 DEV-B")
        # idempotency on booking numbers
        ra_rep = post(base, "/api/frame/bookings", b_a)
        reporter.check(ra_rep.get("idempotent") is True
                       and ra_rep["plan"]["plan_id"] == ra["plan"]["plan_id"],
                       "BK-F1-A 同号同内容重放返回首次安排（同一 plan_id）")
        reporter.expect_error(
            lambda: post(base, "/api/frame/bookings", {**b_a, "minutes": 12}),
            409, "REQUEST_CONFLICT", "BK-F1-A 同号改内容（10→12 分钟）返回 409 REQUEST_CONFLICT")

        # --- execute first lesson ------------------------------------------
        reporter.step("3. 现场按排程领框开工：开始分钟必须与所排一致，报告号幂等")
        plan = get(base, "/api/frame/plan")
        c_a_op = find_op(plan, "BK-F1-A", "class")
        reporter.expect_error(
            lambda: post(base, f"/api/frame/ops/{c_a_op['op_id']}/start",
                         {"report_id": "R-CA-BAD", "actual_start": 1}),
            409, "START_MINUTE_MISMATCH",
            f"在非所排分钟 1 开始 {c_a_op['op_id']}（所排 {c_a_op['start_min']}）被拒绝")
        s_ca = post(base, f"/api/frame/ops/{c_a_op['op_id']}/start",
                    {"report_id": "R-CA-START", "actual_start": 0})
        reporter.check(s_ca["op"]["status"] == "started" and s_ca["clock"] == 0,
                       f"第一节 {c_a_op['op_id']} 在所排第 0 分钟准时开始，资源占用生效")
        s_ca_rep = post(base, f"/api/frame/ops/{c_a_op['op_id']}/start",
                        {"report_id": "R-CA-START", "actual_start": 0})
        reporter.check(s_ca_rep.get("idempotent") is True
                       and s_ca_rep["op"]["op_id"] == c_a_op["op_id"],
                       "开始报告以原业务编号 R-CA-START 重送返回原结果")
        reporter.expect_error(
            lambda: post(base, f"/api/frame/ops/{c_a_op['op_id']}/start",
                         {"report_id": "R-CA-START", "actual_start": 2}),
            409, "REQUEST_CONFLICT", "同号开始报告改实际分钟被拒绝")
        e_ca = post(base, f"/api/frame/ops/{c_a_op['op_id']}/complete",
                    {"report_id": "R-CA-END", "actual_end": 10})
        reporter.check(e_ca["op"]["status"] == "completed" and e_ca["clock"] == 10,
                       "第一节第 10 分钟准点完工，BK-F1-A 置为 finished")

        # --- the late transport centerpiece ---------------------------------
        reporter.step("4. 核心叙事：F1 搬运晚到，后续第二节如何转为待重排并在晚到后继续")
        plan = get(base, "/api/frame/plan")
        mv_op = find_op(plan, "BK-F1-B", "move")
        c_b_op = find_op(plan, "BK-F1-B", "class")
        reporter.check((mv_op["start_min"], mv_op["end_min"]) == (10, 20),
                       f"第一节完工后的重排发布了新搬运指令 {mv_op['op_id']} [10,20)（未开始安排可挪动，指令号更新）")
        s_mv = post(base, f"/api/frame/ops/{mv_op['op_id']}/start",
                    {"report_id": "R-MV-START", "actual_start": 10})
        reporter.check(s_mv["op"]["status"] == "started",
                       f"搬运 {mv_op['op_id']} 第 10 分钟准时开始（登记时长 10 分钟，A->B）")
        reporter.expect_error(
            lambda: post(base, f"/api/frame/ops/{mv_op['op_id']}/complete",
                         {"report_id": "R-MV-SHORT", "actual_end": 15}),
            409, "MOVE_DURATION_TOO_SHORT",
            "第 15 分钟报完工（实际 5 分钟 < 登记 10 分钟）被拒绝，框位置不改变")
        ov = get(base, "/api/frame/overview")
        f1 = next(f for f in ov["frames"] if f["frame_id"] == "F1")
        reporter.check(f1["location"]["state"] == "in_transit"
                       and f1["location"]["from_station"] == "DEV-A"
                       and f1["location"]["to_station"] == "DEV-B"
                       and f1["current_station"] == "DEV-A",
                       "搬运未办完：查询显示 F1 在途 A->B，实际位置仍记在 DEV-A（办完才换位）")

        adv = post(base, "/api/frame/clock/advance", {"to": 22})
        reporter.check(adv["clock"] == 22 and adv["reconcile"]["published"] is False,
                       "业务分钟推进到 22（超过搬运预计结束 20）：当前整组已无完整方案，不发布新安排")
        pending_ids = [b["booking_id"] for b in adv["reconcile"]["pending_reschedule"]]
        reporter.check(pending_ids == ["BK-F1-B"],
                       "所有尚未开始的预约（BK-F1-B 的第二节）转为待重排",
                       json.dumps(pending_ids, ensure_ascii=False))
        ov = get(base, "/api/frame/overview")
        f1 = next(f for f in ov["frames"] if f["frame_id"] == "F1")
        reporter.check(f1["location"]["estimated_end_passed"] is True
                       and f1["location"]["effective_busy_until"] == 120,
                       "到预计结束仍未完工：重排规则把该框视为占用至班末 120")
        pending = ov["pending_reschedule"]
        reporter.check(len(pending) == 1 and pending[0]["booking_id"] == "BK-F1-B"
                       and pending[0]["diagnostics"] is not None,
                       "查询给出待重排预约及其原因诊断")
        rp = post(base, "/api/frame/replan", {"request_id": "RP-LATE-1"})
        reporter.check(rp["published"] is False
                       and any(d["booking_id"] == "BK-F1-B" for d in rp["diagnostics"]),
                       "老师按原窗口主动重排：搬运仍未完工且占用至班末，依然排不齐")
        rp_rep = post(base, "/api/frame/replan", {"request_id": "RP-LATE-1"})
        reporter.check(rp_rep.get("idempotent") is True, "重排请求号 RP-LATE-1 重放返回原结果")

        me = post(base, f"/api/frame/ops/{mv_op['op_id']}/complete",
                  {"report_id": "R-MV-LATE-END", "actual_end": 26})
        reporter.check(me["op"]["status"] == "completed" and me["late"] is True
                       and me["deviation_minutes"] == 6,
                       "迟到完工照实登记：实际 [10,26) 共 16 分钟 ≥ 登记 10，比预计晚 6 分钟")
        reporter.check(me["frame_position"] == {
            "frame_id": "F1", "station": "DEV-B", "changed_at_minute": 26,
            "op_id": mv_op["op_id"], "actual_duration": 16,
            "registered_duration": 10},
            "完工事务内才把 F1 位置改为目的工位 DEV-B（实际 16 分钟 ≥ 登记 10）")
        reporter.check(me["reconcile"]["published"] is True
                       and me["reconcile"]["pending_reschedule"] == [],
                       "晚到完工触发从当前分钟 26 起的完整重排：BK-F1-B 恢复接受，无待重排")
        plan = get(base, "/api/frame/plan")
        c_b_new = find_op(plan, "BK-F1-B", "class")
        reporter.check((c_b_new["start_min"], c_b_new["end_min"]) == (26, 41)
                       and c_b_new["op_id"] != c_b_op["op_id"],
                       f"后续第二节改排到原窗口内的 [26,41)（原排 [20,35)），新指令 {c_b_new['op_id']} 引用当前安排")
        ov = get(base, "/api/frame/overview")
        f1 = next(f for f in ov["frames"] if f["frame_id"] == "F1")
        reporter.check(f1["location"]["state"] == "at_station"
                       and f1["location"]["station"] == "DEV-B",
                       "查询确认 F1 实际位置：已在 DEV-B")
        cs = post(base, f"/api/frame/ops/{c_b_new['op_id']}/start",
                  {"report_id": "R-CB-START", "actual_start": 26})
        reporter.check(cs["op"]["status"] == "started", "重排后的第二节在第 26 分钟准时开始（框已在乙机、资源空闲）")
        ce = post(base, f"/api/frame/ops/{c_b_new['op_id']}/complete",
                  {"report_id": "R-CB-END", "actual_end": 41})
        reporter.check(ce["op"]["status"] == "completed"
                       and ce["reconcile"]["pending_reschedule"] == [],
                       "第二节第 41 分钟完工：同一副 F1 换工位后的后续预约继续办理完毕")
        reporter.info("晚到叙事时间线：原排搬运 [10,20) → 逾期判定占用至 120、预约待重排 → "
                      "26 分钟迟到完工换位 → 新课 [26,41) 顺利办完")

        # --- downtime change pulls unstarted instructions -------------------
        reporter.step("5. 工位停用时段：上课避让，搬运不受阻；变更停用撤下未开始指令")
        dt = post(base, "/api/frame/downtime", {
            "downtime_id": "DT-A-1", "station_id": "DEV-A", "start": 50, "end": 70,
            "note": "甲机例行保养"})
        reporter.check(dt["ok"] and dt["downtime"]["status"] == "active",
                       "登记 DEV-A 停用 [50,70)")
        b_dt = booking_body("BK-DT-A", 40, 110, 20, [("DEV-A", "F1")])
        r_dt = post(base, "/api/frame/bookings", b_dt)
        reporter.check(r_dt["accepted"], "BK-DT-A（甲机/F1，20 分钟）联合排齐并接受")
        plan = get(base, "/api/frame/plan")
        c_dt1 = find_op(plan, "BK-DT-A", "class")
        m_dt1 = find_op(plan, "BK-DT-A", "move")
        reporter.check((c_dt1["start_min"], c_dt1["end_min"]) == (70, 90),
                       "停用 [50,70) 下甲机 20 分钟课只能排在停用结束后 [70,90)")
        reporter.check((m_dt1["from_station"], m_dt1["to_station"],
                        m_dt1["start_min"], m_dt1["end_min"]) == ("DEV-B", "DEV-A", 58, 70),
                       "F1 从 DEV-B 搬回 DEV-A（登记 B->A=12）排在 [58,70)，"
                       "其区间与停用 [50,70) 重叠但搬运只占框、停用期间仍可取送")
        chg = post(base, "/api/frame/downtime/DT-A-1/change",
                   {"change_id": "CHG-DT-1", "start": 60, "end": 80, "note": "保养延长"})
        reporter.check(chg["ok"] and chg["reconcile"]["published"] is True,
                       "停用时段变更为 [60,80)（change_id=CHG-DT-1）并触发完整重排")
        plan = get(base, "/api/frame/plan")
        c_dt2 = find_op(plan, "BK-DT-A", "class")
        m_dt2 = find_op(plan, "BK-DT-A", "move")
        reporter.check((c_dt2["start_min"], c_dt2["end_min"]) == (80, 100),
                       "新停用 [60,80) 下上课改排 [80,100)")
        reporter.check((m_dt2["start_min"], m_dt2["end_min"]) == (68, 80),
                       "搬运相应改排 [68,80)（12 分钟），仍在停用结束时刻抵达甲机")
        old_c = get(base, f"/api/frame/ops/{c_dt1['op_id']}")
        old_m = get(base, f"/api/frame/ops/{m_dt1['op_id']}")
        reporter.check(old_c["status"] == "withdrawn" and old_m["status"] == "withdrawn",
                       "变更停用后，旧的未开始上课/搬运指令均已撤下（withdrawn）")

        # --- infeasible new request rejected without disturbing plan --------
        reporter.step("6. 排不齐的新请求被拒绝；取消未开工预约；并发预约争用恰好一方成功")
        plan_before = get(base, "/api/frame/plan")["plan_id"]
        reporter.expect_error(
            lambda: post(base, "/api/frame/bookings",
                         booking_body("BK-TIGHT", 70, 110, 30, [("DEV-A", "F1")])),
            409, "BOOKING_NOT_FULFILLABLE",
            "BK-TIGHT（[70,110) 内 30 分钟且只许甲机/F1）与 BK-DT-A 无法一起兑现，被拒绝")
        ov = get(base, "/api/frame/overview")
        reporter.check("BK-TIGHT" not in [b["booking_id"] for b in ov["bookings"]],
                       "被拒请求不留预约记录（事务回滚）")
        plan_after = get(base, "/api/frame/plan")["plan_id"]
        reporter.check(plan_before == plan_after,
                       "拒绝新请求不改变已发布的完整安排（当前 plan_id 不变）",
                       f"{plan_before} == {plan_after}")

        b_cancel = booking_body("BK-CANCEL", 0, 120, 20, [("DEV-A", "F2")])
        r_cancel = post(base, "/api/frame/bookings", b_cancel)
        reporter.check(r_cancel["accepted"], "BK-CANCEL（甲机/F2）提交成功，F2 从乙机搬甲机的指令已入安排")
        plan = get(base, "/api/frame/plan")
        c_cancel = find_op(plan, "BK-CANCEL", "class")
        canc = post(base, "/api/frame/bookings/BK-CANCEL/cancel",
                    {"cancel_id": "CANCEL-BK4", "reason": "老师临时改期"})
        reporter.check(canc["status"] == "cancelled", "取消未开工的 BK-CANCEL 成功")
        c_cancel_after = get(base, f"/api/frame/ops/{c_cancel['op_id']}")
        reporter.check(c_cancel_after["status"] == "withdrawn",
                       "取消后该预约未开始的上课指令撤下")
        canc_rep = post(base, "/api/frame/bookings/BK-CANCEL/cancel",
                        {"cancel_id": "CANCEL-BK4", "reason": "老师临时改期"})
        reporter.check(canc_rep.get("idempotent") is True, "取消号 CANCEL-BK4 重放返回原取消结果")
        reporter.expect_error(
            lambda: post(base, "/api/frame/bookings/BK-CANCEL/cancel",
                         {"cancel_id": "CANCEL-BK4", "reason": "不同内容"}),
            409, "REQUEST_CONFLICT", "同一取消号改内容被拒绝")
        reporter.expect_error(
            lambda: post(base, "/api/frame/bookings/BK-F1-A/cancel",
                         {"cancel_id": "CANCEL-F1A"}),
            409, "BOOKING_FINISHED", "已完工预约不能取消")

        # concurrent booking race on the same (DEV-B, F2) combo
        race_bodies = [
            booking_body("BK-RACE-1", 41, 90, 40, [("DEV-B", "F2")]),
            booking_body("BK-RACE-2", 41, 90, 40, [("DEV-B", "F2")]),
        ]
        race_results: list[tuple[str, int, Any]] = []
        race_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def race_bookings(body: dict[str, Any]) -> None:
            barrier.wait()
            try:
                res = post(base, "/api/frame/bookings", body)
                with race_lock:
                    race_results.append((body["booking_id"], 200, res))
            except HttpError as exc:
                with race_lock:
                    race_results.append((body["booking_id"], exc.status, exc))

        threads = [threading.Thread(target=race_bookings, args=(b,)) for b in race_bodies]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        ok_race = [r for r in race_results if r[1] == 200]
        err_race = [r for r in race_results if r[1] == 409]
        reporter.check(len(race_results) == 2 and len(ok_race) == 1 and len(err_race) == 1,
                       "两个并发预约争用同一「乙机+F2」（各需 40 分钟、窗口仅 49 个起点）："
                       "BEGIN IMMEDIATE 串行化后恰好一方接受、一方 409",
                       json.dumps([(rid, st) for rid, st, _ in race_results], ensure_ascii=False))
        reporter.check(err_race[0][2].payload.get("error", {}).get("code")
                       == "BOOKING_NOT_FULFILLABLE",
                       "并发败方收到 409 BOOKING_NOT_FULFILLABLE 及诊断")
        winner_bid = ok_race[0][0]
        loser_bid = err_race[0][0]
        ov = get(base, "/api/frame/overview")
        stored_ids = {b["booking_id"]: b["status"] for b in ov["bookings"]}
        reporter.check(stored_ids.get(winner_bid) == "accepted"
                       and loser_bid not in stored_ids
                       and sum(1 for k in stored_ids if k.startswith("BK-RACE")) == 1
                       and len(stored_ids) == 5,
                       "只有胜方预约落账（败方事务回滚）；当前共 5 项预约记录",
                       json.dumps(stored_ids, ensure_ascii=False))

        # --- restart persistence --------------------------------------------
        reporter.step("7. 重启工单台进程：账、业务分钟、幂等记录全部保留，原编号重送返回原结果")
        wo.stop()
        wo.start(base)
        health2 = get(base, "/health")
        reporter.check(health2["role"] == "workorder", "重启后工单台健康")
        state = get(base, "/api/frame/state")
        reporter.check(state["clock"] == 41
                       and state["counts"]["fb_bookings"] == 5
                       and state["counts"]["fb_bookings_finished"] == 2
                       and state["counts"]["fb_bookings_cancelled"] == 1
                       and state["counts"]["fb_ops"] >= 10
                       and state["counts"]["fb_request_log"] >= 8,
                       "重启后业务分钟=41、5 项预约（2 完工 / 1 取消 / 2 在排）、指令与幂等日志计数保留",
                       json.dumps(state["counts"], ensure_ascii=False))
        replay_late = post(base, f"/api/frame/ops/{mv_op['op_id']}/complete",
                           {"report_id": "R-MV-LATE-END", "actual_end": 26})
        reporter.check(replay_late.get("idempotent") is True
                       and replay_late["frame_position"]["station"] == "DEV-B"
                       and replay_late["op"]["status"] == "completed",
                       "重启后用原搬运完工业务编号 R-MV-LATE-END 重送：返回原结果，不重复换位/记账")
        replay_booking = post(base, "/api/frame/bookings", b_a)
        reporter.check(replay_booking.get("idempotent") is True,
                       "重启后预约编号 BK-F1-A 重放仍返回首次接受响应")
        ov = get(base, "/api/frame/overview")
        winner_class = find_op(ov, winner_bid, "class")
        reporter.check(winner_class["status"] == "scheduled"
                       and (winner_class["start_min"], winner_class["end_min"]) == (41, 81),
                       f"胜方 {winner_bid} 的上课指令在重启后的当前安排中仍可执行 [41,81)（F2 在 DEV-B）")

        # --- concurrent start reports on the same instruction ----------------
        reporter.step("8. 并发报告同一指令开始：一致结果（恰好一方登记成功）")
        start_results: list[tuple[str, int, str]] = []
        start_lock = threading.Lock()
        start_barrier = threading.Barrier(2)

        def race_start(report_id: str) -> None:
            start_barrier.wait()
            try:
                res = post(base, f"/api/frame/ops/{winner_class['op_id']}/start",
                           {"report_id": report_id,
                            "actual_start": winner_class["start_min"]})
                with start_lock:
                    start_results.append((report_id, 200, res["op"]["status"]))
            except HttpError as exc:
                code = (exc.payload or {}).get("error", {}).get("code")
                with start_lock:
                    start_results.append((report_id, exc.status, code or ""))

        t1 = threading.Thread(target=race_start, args=("R-RACE-S-1",))
        t2 = threading.Thread(target=race_start, args=("R-RACE-S-2",))
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        ok_starts = [r for r in start_results if r[1] == 200]
        bad_starts = [r for r in start_results if r[1] == 409]
        reporter.check(len(ok_starts) == 1 and len(bad_starts) == 1
                       and bad_starts[0][2] == "OP_ALREADY_STARTED",
                       "两个并发开始报告同一条指令：恰一方 200，另一方 409 OP_ALREADY_STARTED",
                       json.dumps(start_results, ensure_ascii=False))

        # --- finish the remaining schedule ----------------------------------
        reporter.step("9. 按当前有效安排办完剩余指令；晚到后的后续计划从当前分钟继续")
        ov = get(base, "/api/frame/overview")
        dt_move = find_op(ov, "BK-DT-A", "move")
        post(base, f"/api/frame/ops/{dt_move['op_id']}/start",
             {"report_id": "R-DTM-START", "actual_start": dt_move["start_min"]})
        dt_move_done = post(base, f"/api/frame/ops/{dt_move['op_id']}/complete",
                            {"report_id": "R-DTM-END", "actual_end": dt_move["end_min"]})
        reporter.check(dt_move_done["op"]["status"] == "completed"
                       and dt_move_done["frame_position"]["station"] == "DEV-A",
                       f"BK-DT-A 的 B->A 搬运 {dt_move['op_id']} 按登记 12 分钟准时办完，F1 落到 DEV-A")
        # Completion re-published BK-DT-A's class with a fresh op id.
        ov = get(base, "/api/frame/overview")
        dt_class = find_op(ov, "BK-DT-A", "class")
        reporter.check((dt_class["start_min"], dt_class["end_min"]) == (80, 100),
                       "搬运完工后当前安排中 BK-DT-A 上课仍为 [80,100)（新指令号）")
        post(base, f"/api/frame/ops/{dt_class['op_id']}/start",
             {"report_id": "R-DTC-START", "actual_start": dt_class["start_min"]})
        race_started = find_op(get(base, "/api/frame/overview"), winner_bid, "class",
                               status="started")
        race_end = post(base, f"/api/frame/ops/{race_started['op_id']}/complete",
                        {"report_id": "R-RACE-END", "actual_end": race_started["end_min"]})
        reporter.check(race_end["op"]["status"] == "completed",
                       f"并发胜出的 {winner_bid} 上课 [41,81) 办完（F2 一直在 DEV-B）")
        dt_class_done = post(base, f"/api/frame/ops/{dt_class['op_id']}/complete",
                             {"report_id": "R-DTC-END", "actual_end": dt_class["end_min"]})
        reporter.check(dt_class_done["op"]["status"] == "completed",
                       "BK-DT-A 甲机课 [80,100) 办完")

        # --- final invariants -----------------------------------------------
        reporter.step("10. 终态与全局不变量")
        ov = get(base, "/api/frame/overview")
        final_status = {b["booking_id"]: b["status"] for b in ov["bookings"]}
        reporter.check(final_status == {
            "BK-F1-A": "finished", "BK-F1-B": "finished", "BK-DT-A": "finished",
            "BK-CANCEL": "cancelled", winner_bid: "finished"},
            "五项预约终态正确：4 项上课完工、1 项取消",
            json.dumps(final_status, ensure_ascii=False))
        reporter.check(ov["pending_reschedule"] == [] and ov["executable"] == [],
                       "无待重排预约，当前无可执行（未开始/进行中）指令")
        locs = {f["frame_id"]: f["location"] for f in ov["frames"]}
        reporter.check(locs["F1"]["state"] == "at_station" and locs["F1"]["station"] == "DEV-A"
                       and locs["F2"]["state"] == "at_station" and locs["F2"]["station"] == "DEV-B",
                       "框的实际位置正确：F1 留在最后上课的 DEV-A，F2 留在 DEV-B；无在途框",
                       json.dumps(locs, ensure_ascii=False))
        current_plan = get(base, "/api/frame/plan")
        bad_durations = []
        for op in current_plan["ops"]:
            if op["kind"] == "move" and op["status"] == "completed":
                actual = (op["actual_end"] or 0) - (op["actual_start"] or op["start_min"])
                if actual < op["duration"]:
                    bad_durations.append(op["op_id"])
            if op["kind"] == "class" and op["status"] == "completed":
                if op["actual_end"] is None or op["actual_start"] is None:
                    bad_durations.append(op["op_id"] + "(missing actual)")
        reporter.check(not bad_durations,
                       "所有已完工搬运的实际时长均 ≥ 登记时长，所有完工上课都有实际起止",
                       json.dumps(bad_durations, ensure_ascii=False))
        plans = get(base, "/api/frame/plans")
        reporter.check(len(plans) >= 8, "每次接受/取消/停用/进度重排都发布了完整安排版本（plan 历史保留）",
                       f"plans={len(plans)}")
        state = get(base, "/api/frame/state")
        reporter.info("最终服务计数：" + json.dumps(state["counts"], ensure_ascii=False))
        reporter.info("示例叙事完成：同一副 F1 两次换工位（A→B 晚到后从 26 分钟续排 B 机课，"
                      "之后 B→A 避让停用完成甲机课）；所有并发、幂等、重启与终态断言通过")

        report_path = RUNTIME / "frame-demo-report.txt"
        report_path.write_text("\n".join(reporter.lines) + "\n", encoding="utf-8")
        summary = {
            "passed": all(ok for ok, _, _ in reporter.checks),
            "check_count": len(reporter.checks),
            "failed": [name for ok, name, _ in reporter.checks if not ok],
            "runtime_dir": str(RUNTIME),
            "workorder_url": base,
            "report": str(report_path),
        }
        (RUNTIME / "frame-demo-result.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nALL FRAME CHECKS PASSED: {len(reporter.checks)} assertions", flush=True)
        print(f"Report: {report_path}", flush=True)
        print(f"Example HTTP base: {base} (server stopped at end; rerun via "
              f"python3 run_frame_example.py)", flush=True)
        return 0

    except Exception as exc:
        print(f"\nFRAME DEMO FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        log_path = LOG_DIR / "workorder.log"
        if log_path.exists():
            print("\n--- tail workorder.log ---", file=sys.stderr, flush=True)
            print("\n".join(log_path.read_text(errors="replace").splitlines()[-40:]),
                  file=sys.stderr, flush=True)
        try:
            (RUNTIME / "frame-demo-result.json").write_text(
                json.dumps({"passed": False, "error": f"{type(exc).__name__}: {exc}"},
                           ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return 1
    finally:
        for proc in reversed(processes):
            proc.stop()


if __name__ == "__main__":
    raise SystemExit(main())
