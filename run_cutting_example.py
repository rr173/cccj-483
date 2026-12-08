#!/usr/bin/env python3
"""Repeatable end-to-end example for the FlockLab cut-and-assemble (裁拼) service.

The scenario runs a single independent work-order process (all cutting state —
scrap cloths, plans, confirmations, boards, leftovers and shipments — lives on
the work-order table) and drives everything over local HTTP:

  1. 老师登记已收回的报废样布：设备封样清单（统一坐标 + 实际厚度）+ 允许留用格位，
     厚度为零的格位也可留用；已交付样布拒绝登记。
  2. 第一批三块展板（色阶横条 / 旧展板 / 留空展板）一次排齐，系统在两块样布之间
     分配互不重叠的矩形裁片，含直角旋转与留空格（厚度 0）填充。
  3. 确认整批：同一业务编号重试返回原结果，同号改内容拒绝；源件留缺口、余料仍在。
  4. 把第一批造出的未发运旧展板再裁一次，旋转拼出第三块新展板，出处链跨两次裁切。
  5. 拼不齐的批次返回逐槽无法配齐原因。
  6. 确认时厚度漂移会使整批失败；重新排后成功。
  7. 并发确认争用同一片 1x1 布：最多一方取走。
  8. 发运校验铺满 + 当前厚度达标；发运冻结当时偏差；迟到复测沿原始样布编号与
     原始格位传到经过再裁/旋转的展板，查询同时给出冻结偏差与最新偏差；更正复测
     以最后接受为准，恢复后才能发运再裁展板。
  9. 重启工单台，幂等重试与全部账保留。

Run:
    python3 run_cutting_example.py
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

from flocklab.coords import manifest_hash as compute_manifest_hash  # noqa: E402
from flocklab.cutting import Slot, maps_for_rect  # noqa: E402
from flocklab.httpclient import HttpError, http_json  # noqa: E402

RUNTIME = ROOT / "runtime" / "cutting-demo"
LOG_DIR = RUNTIME / "logs"


# --------------------------------------------------------------------------- #
# tiny reporter / process harness (same style as run_example.py)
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
        self.proc: subprocess.Popen[bytes] | None = None  # type: ignore[name-defined]
        self.log_file = None

    def start(self, base_url: str) -> dict[str, Any]:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_path.open("ab", buffering=0)
        self.proc = subprocess.Popen(
            self.cmd, cwd=str(ROOT), stdout=self.log_file,
            stderr=subprocess.STDOUT, env=os.environ.copy(),
        )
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


# --------------------------------------------------------------------------- #
# demo fixtures: device seal manifests in the flocklab-manifest/1 shape
# --------------------------------------------------------------------------- #

def seal_manifest(cloth_id: str, device_id: str, width: int, height: int,
                  grid: list[list[int]]) -> dict[str, Any]:
    actual_cells = [
        {"x": x, "y": y, "thickness": int(grid[y][x])}
        for y in range(height) for x in range(width)
    ]
    base = {
        "schema": "flocklab-manifest/1",
        "cloth_id": cloth_id,
        "device_id": device_id,
        "batch_id": "B-SEAL-CLASSROOM",
        "pattern": {"pattern_id": f"P-{cloth_id}", "name": f"{cloth_id} 封样图案",
                    "width": width, "height": height, "cells": []},
        "sealed_at": "2026-12-08T09:05:00+00:00",
        "layers": [],
        "actual_cells": actual_cells,
        "press_count": 0,
        "powder_usage": [],
        "powder_unknown_press_ids": [],
        "waste_pieces": [],
        "note": "报废样布随设备封样清单收回工单台；坐标为统一网格坐标，厚度为封样实测",
    }
    base["manifest_hash"] = compute_manifest_hash(base)
    return base


def allocation_lines(plan: dict[str, Any]) -> list[str]:
    lines = []
    for a in plan.get("assignments", []):
        matrix = a.get("thickness_matrix")
        matrix_str = f"装后厚度矩阵={matrix}" if matrix is not None else ""
        lines.append(
            f"    - 展板 {a['board_id']}/{a['slot_id']} <- {a['source_kind']}:{a['source_id']} "
            f"裁切范围 {a['cut_rect']} 旋转 {a['orientation']}° "
            f"厚度区间 {a.get('thickness_range')} {matrix_str}"
        )
        chain = ", ".join(
            f"({m['board_x']},{m['board_y']})←源({m['source_x']},{m['source_y']})"
            f"[出处 {m['origin_cloth_id']}({m['origin_x']},{m['origin_y']}) t={m['thickness']}]"
            for m in a["mounted"]
        )
        lines.append(f"        格位映射: {chain}")
    return lines


def main() -> int:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    reporter = Reporter()
    processes: list[ServiceProcess] = []

    port = free_port()
    wo_base = f"http://127.0.0.1:{port}"
    py = sys.executable
    wo_cmd = [py, "-m", "flocklab.server", "--role", "workorder",
              "--db", str(RUNTIME / "workorder.db"), "--host", "127.0.0.1",
              "--port", str(port)]
    wo = ServiceProcess("workorder", wo_cmd, LOG_DIR / "workorder.log")
    processes.append(wo)

    try:
        reporter.step("0. 启动工单台（裁拼服务全部在工单台处理，无需设备进程）")
        wo.start(wo_base)
        health = get(wo_base, "/health")
        reporter.check(health["role"] == "workorder", "工单台健康检查返回 role=workorder",
                        json.dumps(health, ensure_ascii=False))
        reporter.info(f"工单台地址 {wo_base}，数据库 {RUNTIME/'workorder.db'}")

        # --- legacy delivered sample: cannot be registered as scrap ---------
        reporter.step("1. 已交付样布不可登记；登记校验先于落账")
        post(wo_base, "/api/patterns", {
            "pattern_id": "P-LEGACY", "name": "旧系统图案", "width": 2, "height": 2,
            "cells": [{"x": 0, "y": 0, "min": 1, "max": 2}]})
        post(wo_base, "/api/cloths", {"cloth_id": "CL-LEGACY-DEL", "pattern_id": "P-LEGACY"})
        post(wo_base, "/api/deliveries", {
            "delivery_id": "DEL-LEGACY-1", "cloth_id": "CL-LEGACY-DEL",
            "device_id": "DEV-LEGACY",
            "target_snapshot": {"pattern_id": "P-LEGACY", "width": 2, "height": 2,
                                "cells": [{"x": 0, "y": 0, "min": 1, "max": 2}]},
            "actual_cells": [{"x": 0, "y": 0, "thickness": 1}]})
        reporter.info("旧生产流程中 CL-LEGACY-DEL 已交付（POST /api/deliveries）")
        legacy_manifest = seal_manifest("CL-LEGACY-DEL", "DEV-A", 2, 2, [[1, 0], [0, 0]])
        reporter.expect_error(
            lambda: post(wo_base, "/api/cut/cloths/register", {
                "cloth_id": "CL-LEGACY-DEL", "manifest": legacy_manifest,
                "reuse_cells": [{"x": 0, "y": 0}]}),
            409, "CUT_CLOTH_DELIVERED", "已交付样布登记裁拼原料被拒绝")
        reporter.expect_error(
            lambda: post(wo_base, "/api/cut/cloths/register", {
                "cloth_id": "CL-BAD-GRID",
                "manifest": seal_manifest("CL-BAD-GRID", "DEV-A", 6, 4,
                                          [[0] * 6 for _ in range(4)]),
                "reuse_cells": [{"x": 9, "y": 0}]}),
            400, "REUSE_CELL_OUT_OF_GRID", "允许留用格位越界返回 400")
        reporter.expect_error(
            lambda: post(wo_base, "/api/cut/cloths/register",
                         {"cloth_id": "CL-NO-MANIFEST", "reuse_cells": [{"x": 0, "y": 0}]}),
            400, "MISSING_MANIFEST", "缺少设备封样清单返回 400")

        # --- register the three recovered scrap cloths ----------------------
        reporter.step("2. 登记收回的报废样布：封样清单统一坐标/实际厚度 + 允许留用格位")
        # CL-SCRAP-A: 6x4，两条完好色阶区；非留用列即使厚度为 0 也不可裁。
        grid_a = [
            [0, 1, 0, 1, 1, 0],
            [0, 2, 0, 2, 2, 0],
            [0, 3, 0, 3, 3, 0],
            [0, 2, 0, 2, 2, 0],
        ]
        reuse_a = [{"x": 1, "y": y} for y in range(4)] + [
            {"x": x, "y": y} for x in (3, 4) for y in range(4)]
        reg_a = post(wo_base, "/api/cut/cloths/register", {
            "cloth_id": "CL-SCRAP-A", "device_id": "DEV-A",
            "note": "甲机封样的报废色阶样布，完好部分为 x=1 竖条与 x=3..4 区块",
            "manifest": seal_manifest("CL-SCRAP-A", "DEV-A", 6, 4, grid_a),
            "reuse_cells": reuse_a})
        reporter.check(reg_a["ok"] and not reg_a["idempotent"],
                       "CL-SCRAP-A 登记成功（6x4，12 个允许留用格）",
                       json.dumps(reg_a["cloth"]["counts"], ensure_ascii=False))

        # CL-SCRAP-Z: 4x3，左两列是厚度 0 的裸布，可填留空格。
        grid_z = [
            [0, 0, 1, 1],
            [0, 0, 2, 2],
            [0, 0, 1, 2],
        ]
        reuse_z = [{"x": x, "y": y} for y in range(3) for x in range(4)]
        reg_z = post(wo_base, "/api/cut/cloths/register", {
            "cloth_id": "CL-SCRAP-Z", "device_id": "DEV-B",
            "note": "乙机封样的报废样布，左半为零厚度裸布",
            "manifest": seal_manifest("CL-SCRAP-Z", "DEV-B", 4, 3, grid_z),
            "reuse_cells": reuse_z})
        reporter.check(reg_z["cloth"]["counts"]["zero_thickness_reuse_cells"] == 6,
                       "留用格包含 6 个厚度为零的布格（零厚度允许登记/裁用）")

        # CL-SCRAP-R: 1x1 仅一格，专供并发争用演示。
        reg_r = post(wo_base, "/api/cut/cloths/register", {
            "cloth_id": "CL-SCRAP-R", "device_id": "DEV-A",
            "manifest": seal_manifest("CL-SCRAP-R", "DEV-A", 1, 1, [[2]]),
            "reuse_cells": [{"x": 0, "y": 0}]})
        reporter.check(reg_r["cloth"]["counts"]["available_cells"] == 1,
                       "CL-SCRAP-R 是 1x1、厚度 2 的唯一格原料")

        # Same registration content (shuffled reuse order) replays; changed reuse
        # list on an existing cloth is rejected — retest is the update path.
        replay_reg = post(wo_base, "/api/cut/cloths/register", {
            "cloth_id": "CL-SCRAP-A", "device_id": "DEV-A",
            "manifest": seal_manifest("CL-SCRAP-A", "DEV-A", 6, 4, grid_a),
            "reuse_cells": list(reversed(reuse_a))})
        reporter.check(replay_reg.get("idempotent") is True,
                       "同一登记内容（留用格顺序不同）重复提交返回原记录")
        reporter.expect_error(
            lambda: post(wo_base, "/api/cut/cloths/register", {
                "cloth_id": "CL-SCRAP-A", "device_id": "DEV-A",
                "manifest": seal_manifest("CL-SCRAP-A", "DEV-A", 6, 4, grid_a),
                "reuse_cells": reuse_a + [{"x": 0, "y": 0}]}),
            409, "CUT_CLOTH_EXISTS", "已登记样布改留用清单被拒绝（厚度变化走复测）")
        cloth_a = get(wo_base, "/api/cut/cloths/CL-SCRAP-A")
        reporter.check(next(c for c in cloth_a["cells"] if c["x"] == 3 and c["y"] == 2)[
                          "thickness"] == 3,
                       "原料厚度取自封样清单统一坐标：CL-SCRAP-A(3,2)=3")

        # --- batch 1: three boards, four slots, two source cloths ----------
        reporter.step("3. 提交第一批展板规格：3 块板 / 4 个铺满槽位，系统求整批方案")
        batch1 = {
            "plan_id": "CPLAN-CLASS-01",
            "batch_id": "CB-CLASS-01",
            "boards": [
                {
                    "board_id": "B-JIA", "name": "展板一·色阶横条（4x1）",
                    "width": 4, "height": 1,
                    "cells": [
                        {"x": 0, "y": 0, "min": 2, "max": 3},
                        {"x": 1, "y": 0, "min": 3, "max": 3},
                        {"x": 2, "y": 0, "min": 2, "max": 3},
                        {"x": 3, "y": 0, "min": 1, "max": 2}],
                    "slots": [{"slot_id": "S-JIA", "x": 0, "y": 0, "w": 4, "h": 1}],
                },
                {
                    "board_id": "B-JIU", "name": "展板二·旧展板雏形（2x2）",
                    "width": 2, "height": 2,
                    "cells": [{"x": x, "y": y, "min": 1, "max": 4}
                              for y in range(2) for x in range(2)],
                    "slots": [{"slot_id": "S-JIU", "x": 0, "y": 0, "w": 2, "h": 2}],
                },
                {
                    "board_id": "B-LING", "name": "展板三·留空与色带（3x2）",
                    "width": 3, "height": 2,
                    # (0,0)/(1,0)/(0,1)/(1,1) 故意不列出 -> 沿用留空格规则 [0,0]
                    "cells": [
                        {"x": 2, "y": 0, "min": 1, "max": 2},
                        {"x": 2, "y": 1, "min": 2, "max": 3}],
                    "slots": [
                        {"slot_id": "S-L0", "x": 0, "y": 0, "w": 2, "h": 2},
                        {"slot_id": "S-L1", "x": 2, "y": 0, "w": 1, "h": 2}],
                },
            ],
            "sources": {"cloth_ids": ["CL-SCRAP-A", "CL-SCRAP-Z"], "board_ids": []},
        }
        plan1 = post(wo_base, "/api/cut/plans", batch1)
        reporter.check(plan1["feasible"] and plan1["status"] == "feasible",
                       "第一批整批拼齐：plan 状态 feasible",
                       f"槽位 {plan1['summary']['slot_count']} 个，搜索节点 {plan1['summary']['search_nodes']}")
        for line in allocation_lines(plan1):
            reporter.info(line)
        assignments = {a["slot_id"]: a for a in plan1["assignments"]}
        reporter.check(
            assignments["S-JIA"]["source_id"] == "CL-SCRAP-A"
            and assignments["S-JIA"]["cut_rect"] == {"x": 1, "y": 0, "w": 1, "h": 4}
            and assignments["S-JIA"]["orientation"] == 90
            and assignments["S-JIA"]["thickness_matrix"] == [[2, 3, 2, 1]],
            "S-JIA：CL-SCRAP-A 的 1x4 色阶竖条 R90 旋转成 4x1，装后厚度 [2,3,2,1]",
            json.dumps(assignments["S-JIA"]["thickness_matrix"], ensure_ascii=False))
        reporter.check(
            assignments["S-JIU"]["source_id"] == "CL-SCRAP-A"
            and assignments["S-JIU"]["cut_rect"] == {"x": 3, "y": 2, "w": 2, "h": 2}
            and assignments["S-JIU"]["orientation"] == 0,
            "S-JIU：CL-SCRAP-A 的 2x2 区块 R0 整块裁出，分给展板二")
        reporter.check(
            assignments["S-L0"]["source_id"] == "CL-SCRAP-Z"
            and all(m["thickness"] == 0 for m in assignments["S-L0"]["mounted"]),
            "S-L0：留空格 [0,0] 由 CL-SCRAP-Z 的 2x2 零厚度裸布整块填充")
        reporter.check(
            assignments["S-L1"]["source_id"] == "CL-SCRAP-A"
            and assignments["S-L1"]["cut_rect"] == {"x": 3, "y": 0, "w": 1, "h": 2},
            "S-L1：展板三的 1x2 色带由 CL-SCRAP-A 另一处 1x2 矩形提供",
            "同一块 CL-SCRAP-A 被多槽位取不同格，且整批格位互不重叠")
        used_cells: set[tuple] = set()
        disjoint = True
        for a in plan1["assignments"]:
            for m in a["mounted"]:
                key = (a["source_kind"], a["source_id"], m["source_x"], m["source_y"])
                if key in used_cells:
                    disjoint = False
                used_cells.add(key)
        reporter.check(disjoint and len(used_cells) == 14,
                       "整批 4 个裁片共取 14 个源格，两两不重复（同布同格整批最多取一次）")
        reporter.info("原料分配汇总：" + json.dumps(plan1.get("source_usage"), ensure_ascii=False))

        # --- confirm batch 1 atomically --------------------------------------
        reporter.step("4. 老师确认第一批整批裁拼：一次落实全部裁切与 3 块新展板")
        conf1 = post(wo_base, "/api/cut/plans/CPLAN-CLASS-01/confirm",
                     {"confirm_id": "CF-CLASS-01"})
        reporter.check(conf1["ok"] and conf1["cut_count"] == 4 and conf1["board_count"] == 3,
                       "确认成功：4 条裁切、3 块展板在同一事务落实",
                       f"cuts={conf1['cut_count']} boards={conf1['board_count']}")
        replay1 = post(wo_base, "/api/cut/plans/CPLAN-CLASS-01/confirm",
                       {"confirm_id": "CF-CLASS-01"})
        reporter.check(replay1.get("idempotent") is True
                       and replay1["cuts"][0]["cut_id"] == conf1["cuts"][0]["cut_id"]
                       and replay1["board_count"] == 3,
                       "同一业务编号 CF-CLASS-01 重试只返回原结果，不重复裁切")
        reporter.expect_error(
            lambda: post(wo_base, "/api/cut/plans/CPLAN-CLASS-01/confirm",
                         {"confirm_id": "CF-CLASS-01", "note": "老师改了主意"}),
            409, "REQUEST_CONFLICT", "同一确认号改内容被拒绝")
        state = get(wo_base, "/api/cut/state")
        reporter.check(state["counts"]["cut_events"] == 4
                      and state["counts"]["cut_taken_cells"] == 14
                      and state["counts"]["cut_board_cells"] == 14,
                      "裁切事件/缺口台账/展板格位账一致（14 取格 = 14 个新展板格）",
                      json.dumps({k: state["counts"][k] for k in
                                 ("cut_events", "cut_taken_cells", "cut_board_cells")}))
        cloth_a_after = get(wo_base, "/api/cut/cloths/CL-SCRAP-A")
        reporter.check(cloth_a_after["counts"]["taken_cells"] == 10
                       and cloth_a_after["counts"]["available_cells"] == 2,
                       "CL-SCRAP-A 取走 10 格留下缺口，余 2 个留用格仍可使用",
                       json.dumps(cloth_a_after["counts"], ensure_ascii=False))
        cloth_z_after = get(wo_base, "/api/cut/cloths/CL-SCRAP-Z")
        reporter.check(cloth_z_after["counts"]["taken_cells"] == 4
                       and cloth_z_after["counts"]["available_cells"] == 8,
                       "CL-SCRAP-Z 取走 4 个零厚度格，余 8 格仍在手")
        leftovers = get(wo_base, "/api/cut/leftovers")
        reporter.info(f"余料台账：{leftovers['summary']}")
        reporter.check(leftovers["summary"]["available_cell_count"] >= 11,
                       "工单台余料接口能看到所有仍可裁的格位（样布余料 + 在手表板）")

        # --- ship B-JIA: frozen compliant snapshot ---------------------------
        reporter.step("5. 发运展板一：铺满且当前厚度达标才登记；冻结当时偏差")
        board_jia = get(wo_base, "/api/cut/boards/B-JIA")
        reporter.check(board_jia["coverage"]["complete"]
                       and board_jia["deviation"]["compliant"],
                       "B-JIA 铺满 4 格且厚度全部达标",
                       json.dumps(board_jia["deviation"]["violations"], ensure_ascii=False))
        ship_jia = post(wo_base, "/api/cut/boards/B-JIA/ship", {"ship_id": "SHIP-JIA-01"})
        reporter.check(ship_jia["status"] == "shipped"
                       and ship_jia["shipment"]["deviation"]["compliant"],
                       "B-JIA 发运登记成功，发运记录冻结合规偏差")
        ship_jia_retry = post(wo_base, "/api/cut/boards/B-JIA/ship", {"ship_id": "SHIP-JIA-01"})
        reporter.check(ship_jia_retry.get("idempotent") is True,
                       "同一发运编号重试返回原发运记录")
        board_jia_shipped = get(wo_base, "/api/cut/boards/B-JIA")
        reporter.check(board_jia_shipped["status"] == "shipped"
                       and board_jia_shipped["shipment"] is not None
                       and board_jia_shipped["shipment"]["deviation"]["compliant"],
                       "已发运 B-JIA 的查询带冻结发运快照")

        # --- batch 2: re-cut a rectangle from the unshipped old board B-JIU --
        reporter.step("6. 第二批：从未发运旧展板 B-JIU 上再裁一块，旋转拼出 B-XIN")
        a_jiu = assignments["S-JIU"]
        # Choose B-JIU's left 1x2 column (board coordinates) as the re-cut rect;
        # rotate R90 to fit the new 2x1 slot.  Build exact target ranges from the
        # thickness the cells had on B-JIU after batch 1.
        jiu_thickness = {(m["board_x"], m["board_y"]): m["thickness"]
                         for m in a_jiu["mounted"]}
        sub_maps = maps_for_rect(Slot("B-XIN", "S-X", 0, 0, 2, 1),
                                 {"x": 0, "y": 0, "w": 1, "h": 2}, 90)
        xin_cells = []
        for m in sub_maps:
            t = jiu_thickness[(m["source_x"], m["source_y"])]
            xin_cells.append({"x": m["board_x"], "y": m["board_y"],
                              "min": t, "max": t})
        reporter.info("再裁映射（B-JIU 左列 1x2 -> R90 -> B-XIN 2x1）："
                     + json.dumps([{"board": (m["board_x"], m["board_y"]),
                                    "from_jiu": (m["source_x"], m["source_y"]),
                                    "thickness": jiu_thickness[(m["source_x"], m["source_y"])]}
                                   for m in sub_maps], ensure_ascii=False))
        batch2 = {
            "plan_id": "CPLAN-RECUT-01",
            "batch_id": "CB-CLASS-02",
            "boards": [{
                "board_id": "B-XIN", "name": "展板四·再裁旋转条（2x1，出自旧展板）",
                "width": 2, "height": 1,
                "cells": xin_cells,
                "slots": [{"slot_id": "S-X", "x": 0, "y": 0, "w": 2, "h": 1}],
            }],
            # 显式不要样布，只允许从在手旧展板 B-JIU 再裁
            "sources": {"cloth_ids": [], "board_ids": ["B-JIU"]},
        }
        plan2 = post(wo_base, "/api/cut/plans", batch2)
        reporter.check(plan2["feasible"], "第二批方案可行：裁片只能来自 B-JIU",
                       json.dumps(plan2.get("diagnostics"), ensure_ascii=False))
        a_xin_plan = plan2["assignments"][0]
        reporter.check(a_xin_plan["source_kind"] == "board"
                       and a_xin_plan["source_id"] == "B-JIU"
                       and a_xin_plan["cut_rect"] == {"x": 0, "y": 0, "w": 1, "h": 2}
                       and a_xin_plan["orientation"] == 90
                       and a_xin_plan["thickness_matrix"] == [[2, 3]],
                       "B-XIN 分配到 B-JIU 左列、R90 旋转，装后厚度行 [2,3]")
        conf2 = post(wo_base, "/api/cut/plans/CPLAN-RECUT-01/confirm",
                     {"confirm_id": "CF-RECUT-01"})
        reporter.check(conf2["ok"] and conf2["cut_count"] == 1,
                       "第二批确认成功：B-JIU 上取走左列并造出 B-XIN")
        board_jiu_after = get(wo_base, "/api/cut/boards/B-JIU")
        reporter.check(
            not board_jiu_after["coverage"]["complete"]
            and {(c["x"], c["y"]) for c in board_jiu_after["coverage"]["missing_cells"]}
                == {(0, 0), (0, 1)},
            "再裁后 B-JIU 左列留下两个缺口，其余格仍在",
            json.dumps(board_jiu_after["coverage"]["missing_cells"], ensure_ascii=False))
        board_xin = get(wo_base, "/api/cut/boards/B-XIN")
        cell_xin_right = next(c for c in board_xin["cells"] if c["x"] == 1 and c["y"] == 0)
        prov = cell_xin_right["provenance"]
        reporter.check(
            board_xin["coverage"]["complete"] and board_xin["deviation"]["compliant"]
            and prov["origin_cloth_id"] == "CL-SCRAP-A"
            and (prov["origin_x"], prov["origin_y"]) == (3, 2)
            and len(prov["lineage"]) == 2
            and [link["orientation"] for link in prov["lineage"]] == [0, 90],
            "B-XIN(1,0) 能看到原始出处 CL-SCRAP-A(3,2) 与两次裁切/旋转链路 [R0, R90]",
            json.dumps(prov, ensure_ascii=False))
        xin_critical_origin = (prov["origin_cloth_id"], prov["origin_x"], prov["origin_y"],
                                cell_xin_right["upper"], cell_xin_right["thickness_at_cut"])
        reporter.info(f"B-XIN 关键格追溯：{xin_critical_origin}（最新厚度将随复测变化）")

        # --- impossible batch ------------------------------------------------
        reporter.step("7. 拼不齐的批次：返回无法配齐的逐槽原因（不产生展板/裁切）")
        impossible = {
            "plan_id": "CPLAN-NOPE", "batch_id": "CB-IMPOSSIBLE",
            "boards": [{
                "board_id": "B-NOPE", "name": "缺料展板（要求厚度 5..9）",
                "width": 2, "height": 2,
                "cells": [{"x": x, "y": y, "min": 5, "max": 9}
                          for y in range(2) for x in range(2)],
                "slots": [{"slot_id": "S", "x": 0, "y": 0, "w": 2, "h": 2}],
            }],
        }
        plan_nope = post(wo_base, "/api/cut/plans", impossible)
        reporter.check(plan_nope["status"] == "unfulfillable"
                       and plan_nope["feasible"] is False
                       and plan_nope["assignments"] == [],
                       "高厚度要求批次返回 unfulfillable，且没有分配方案")
        slot_diag = next(d for d in plan_nope["diagnostics"] if d["level"] == "slot")
        reporter.check(any("厚度区间不匹配" in r for r in slot_diag["reasons"]),
                       "诊断明确给出厚度不匹配的原料格与要求区间",
                       slot_diag["reasons"][0][:160])
        reporter.expect_error(
            lambda: get(wo_base, "/api/cut/boards/B-NOPE"),
            404, "CUT_BOARD_NOT_FOUND", "无法配齐的批次没有创建任何展板")

        # --- stale confirmation then re-plan ---------------------------------
        reporter.step("8. 方案排好后原料厚度被复测改变：确认整批失败，重新排成功")
        stale_body = {
            "plan_id": "CPLAN-STALE", "batch_id": "CB-STALE",
            "boards": [{"board_id": "B-STALE", "name": "漂移小板（1x1）",
                        "width": 1, "height": 1,
                        "cells": [{"x": 0, "y": 0, "min": 1, "max": 1}],
                        "slots": [{"slot_id": "S", "x": 0, "y": 0, "w": 1, "h": 1}]}],
            "sources": {"cloth_ids": ["CL-SCRAP-Z"], "board_ids": []},
        }
        plan_stale = post(wo_base, "/api/cut/plans", stale_body)
        a_stale = plan_stale["assignments"][0]
        stale_cell = a_stale["mounted"][0]
        reporter.check((stale_cell["source_x"], stale_cell["source_y"]) == (2, 0)
                       and stale_cell["thickness"] == 1,
                       "漂移方案选中 CL-SCRAP-Z(2,0) 厚度 1",
                       json.dumps(stale_cell, ensure_ascii=False))
        post(wo_base, f"/api/cut/cloths/CL-SCRAP-Z/retest", {
            "retest_id": "RT-STALE-1", "reason": "复测发现该格实测偏厚",
            "measurements": [{"x": stale_cell["source_x"], "y": stale_cell["source_y"],
                              "thickness": 9}]})
        stale_fail = reporter.expect_error(
            lambda: post(wo_base, "/api/cut/plans/CPLAN-STALE/confirm",
                         {"confirm_id": "CF-STALE-1"}),
            409, "CONFIRMATION_STALE", "确认时厚度已不符合目标，整批确认失败且零落实")
        failed_code = stale_fail["error"]["details"]["failed"][0]["issues"][0]["code"]
        reporter.check(failed_code == "THICKNESS_DRIFT",
                       "失败明细定位到 THICKNESS_DRIFT 格位与最新厚度", failed_code)
        reporter.expect_error(
            lambda: get(wo_base, "/api/cut/boards/B-STALE"),
            404, "CUT_BOARD_NOT_FOUND", "失败的确认没有创建 B-STALE")
        z_state = get(wo_base, "/api/cut/cloths/CL-SCRAP-Z")
        reporter.check(z_state["counts"]["taken_cells"] == 4,
                       "失败事务回滚：CL-SCRAP-Z 取走格数仍为第一批的 4 个")

        stale_body2 = dict(stale_body)
        stale_body2["plan_id"] = "CPLAN-STALE-2"
        plan_stale2 = post(wo_base, "/api/cut/plans", stale_body2)
        a_stale2 = plan_stale2["assignments"][0]
        reporter.check(plan_stale2["feasible"]
                       and (a_stale2["mounted"][0]["source_x"],
                            a_stale2["mounted"][0]["source_y"]) !=
                       (stale_cell["source_x"], stale_cell["source_y"])
                       and a_stale2["mounted"][0]["thickness"] == 1,
                       "重新排方案避开复测漂移格，选中另一个厚度 1 的在手格",
                       json.dumps(a_stale2["mounted"][0], ensure_ascii=False))
        conf_stale2 = post(wo_base, "/api/cut/plans/CPLAN-STALE-2/confirm",
                           {"confirm_id": "CF-STALE-2"})
        reporter.check(conf_stale2["ok"] and conf_stale2["board_count"] == 1,
                       "重新排后确认成功，B-STALE 落账")
        replay_stale = post(wo_base, "/api/cut/plans/CPLAN-STALE-2/confirm",
                            {"confirm_id": "CF-STALE-2"})
        reporter.check(replay_stale.get("idempotent") is True
                       and replay_stale["cuts"][0]["cut_id"] == conf_stale2["cuts"][0]["cut_id"],
                       "CF-STALE-2 重试返回原结果")
        reporter.expect_error(
            lambda: post(wo_base, "/api/cut/plans/CPLAN-STALE-2/confirm",
                         {"confirm_id": "CF-STALE-2", "note": "同号改内容"}),
            409, "REQUEST_CONFLICT", "CF-STALE-2 同号改内容被拒绝")

        # --- late retest of the ORIGINAL cloth propagates through re-cut ----
        reporter.step("9. 原样布迟到复测：沿原始格位传到再裁展板；发运冻结 vs 最新偏差")
        _, ox, oy, xin_upper, xin_cut_t = xin_critical_origin
        jia_cell = next(c for c in board_jia_shipped["cells"]
                        if c["x"] == 1 and c["y"] == 0)
        jia_prov = jia_cell["provenance"]
        retest_main = post(wo_base, "/api/cut/cloths/CL-SCRAP-A/retest", {
            "retest_id": "RT-MAIN-1",
            "reason": "教室复测：原始样布两个格位实测厚度更新（迟到复测）",
            "measurements": [
                {"x": ox, "y": oy, "thickness": xin_upper + 1},
                {"x": jia_prov["origin_x"], "y": jia_prov["origin_y"],
                 "thickness": jia_cell["upper"] + 1},
            ]})
        affected_ids = {(a["board_id"], a["board_cell"]["x"], a["board_cell"]["y"])
                        for a in retest_main["affected_boards"]}
        reporter.check(
            ("B-XIN", 1, 0) in affected_ids
            and ("B-JIA", 1, 0) in affected_ids,
            "复测影响清单同时包含再裁展板 B-XIN 与已发运 B-JIA 的 descendent 格",
            json.dumps(sorted(affected_ids), ensure_ascii=False))
        board_xin_late = get(wo_base, "/api/cut/boards/B-XIN")
        xin_late_cell = next(c for c in board_xin_late["cells"]
                             if c["x"] == 1 and c["y"] == 0)
        reporter.check(xin_late_cell["thickness"] == xin_upper + 1
                       and xin_late_cell["status"] == "over"
                       and not board_xin_late["deviation"]["compliant"],
                       f"B-XIN 经 B-JIU 再裁+R90 后，原始格 CL-SCRAP-A({ox},{oy}) 的"
                       f"最新厚度 {xin_upper}->{xin_upper + 1}，该格变为超差",
                       json.dumps({"cell": xin_late_cell,
                                   "violations": board_xin_late["deviation"]["violations"]},
                                  ensure_ascii=False)[:400])
        reporter.expect_error(
            lambda: post(wo_base, "/api/cut/boards/B-XIN/ship", {"ship_id": "SHIP-XIN-01"}),
            409, "SHIP_THICKNESS_NOT_OK", "当前厚度不达标时 B-XIN 发运登记失败")

        jia_late = get(wo_base, "/api/cut/boards/B-JIA")
        frozen_cell = next(c for c in jia_late["shipment"]["frozen_cells"]
                           if c["x"] == 1 and c["y"] == 0)
        latest_jia_cell = next(c for c in jia_late["latest_deviation"]["cells"]
                               if c["x"] == 1 and c["y"] == 0)
        reporter.check(
            jia_late["shipment"]["deviation"]["compliant"]
            and frozen_cell["thickness"] == 3
            and jia_late["latest_deviation"]["violations"]
            and latest_jia_cell["actual"] == jia_cell["upper"] + 1
            and latest_jia_cell["status"] == "over",
            "已发运 B-JIA：发运记录冻结当时厚度 3/合规偏差；查询同时给出迟到复测后的最新超差",
            f"frozen={frozen_cell['thickness']} latest={latest_jia_cell['actual']}")

        # Corrective retest on the same original cell: last accepted wins.
        post(wo_base, "/api/cut/cloths/CL-SCRAP-A/retest", {
            "retest_id": "RT-MAIN-2",
            "reason": "复测复核更正：以最后接受的实测为准",
            "measurements": [{"x": ox, "y": oy, "thickness": xin_cut_t}]})
        board_xin_fixed = get(wo_base, "/api/cut/boards/B-XIN")
        xin_fixed_cell = next(c for c in board_xin_fixed["cells"]
                              if c["x"] == 1 and c["y"] == 0)
        reporter.check(xin_fixed_cell["thickness"] == xin_cut_t
                       and xin_fixed_cell["status"] == "ok"
                       and board_xin_fixed["deviation"]["compliant"],
                       f"更正复测后 B-XIN 关键格恢复厚度 {xin_cut_t} 并重新达标（最后接受为准）")
        ship_xin = post(wo_base, "/api/cut/boards/B-XIN/ship", {"ship_id": "SHIP-XIN-01"})
        reporter.check(ship_xin["status"] == "shipped"
                       and ship_xin["shipment"]["deviation"]["compliant"],
                       "B-XIN 在厚度恢复后发运成功，冻结合规偏差")
        ship_xin_retry = post(wo_base, "/api/cut/boards/B-XIN/ship",
                              {"ship_id": "SHIP-XIN-01"})
        reporter.check(ship_xin_retry.get("idempotent") is True,
                       "B-XIN 发运编号重试返回原记录")
        jia_still_late = get(wo_base, "/api/cut/boards/B-JIA")
        reporter.check(not jia_still_late["latest_deviation"]["compliant"],
                       "B-JIA 原始格的迟到复测未被后续更正覆盖（不同格），最新偏差仍提示超差")

        # --- parallel confirmation contention --------------------------------
        reporter.step("10. 并行确认争用同一片 CL-SCRAP-R(1x1)：最多一方取走")
        race_boards = [
            ("CPLAN-RACE-A", "B-RACE-A", "CF-RACE-A"),
            ("CPLAN-RACE-B", "B-RACE-B", "CF-RACE-B"),
        ]
        for plan_id, board_id, _cf in race_boards:
            post(wo_base, "/api/cut/plans", {
                "plan_id": plan_id, "batch_id": "CB-RACE",
                "boards": [{"board_id": board_id, "name": f"争用板 {board_id}",
                            "width": 1, "height": 1,
                            "cells": [{"x": 0, "y": 0, "min": 2, "max": 2}],
                            "slots": [{"slot_id": "S", "x": 0, "y": 0, "w": 1, "h": 1}]}],
                "sources": {"cloth_ids": ["CL-SCRAP-R"], "board_ids": []}})
        barrier = threading.Barrier(2)
        race_results: list[tuple[str, str, Any]] = []
        race_lock = threading.Lock()

        def race_confirm(plan_id: str, confirm_id: str) -> None:
            barrier.wait()
            try:
                res = post(wo_base, f"/api/cut/plans/{plan_id}/confirm",
                           {"confirm_id": confirm_id})
                with race_lock:
                    race_results.append(("ok", confirm_id, res))
            except HttpError as exc:
                with race_lock:
                    race_results.append(("err", confirm_id, exc))

        threads = [threading.Thread(target=race_confirm, args=(p, c))
                   for p, _b, c in race_boards]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        ok_results = [r for r in race_results if r[0] == "ok"]
        err_results = [r for r in race_results if r[0] == "err"]
        reporter.check(len(race_results) == 2 and len(ok_results) == 1 and len(err_results) == 1,
                       "两个并行确认恰好一个成功、一个被拒绝",
                       json.dumps([(r[0], r[1],
                                    getattr(r[2], "status", None),
                                    (r[2].payload or {}).get("error", {}).get("code")
                                    if isinstance(r[2], HttpError) else "ok")
                                   for r in race_results], ensure_ascii=False))
        loser = err_results[0][2]
        loser_payload = loser.payload if isinstance(loser.payload, dict) else {}
        loser_code = loser_payload.get("error", {}).get("code")
        loser_issue_codes = [
            iss["code"]
            for failed in loser_payload.get("error", {}).get("details", {}).get("failed", [])
            for iss in failed.get("issues", [])]
        reporter.check(loser.status == 409 and loser_code == "CONFIRMATION_STALE"
                       and "CELL_ALREADY_TAKEN" in loser_issue_codes,
                       "败方收到 409 CONFIRMATION_STALE，明细为 CELL_ALREADY_TAKEN",
                       f"status={loser.status} code={loser_code} issues={loser_issue_codes}")
        race_cloth = get(wo_base, "/api/cut/cloths/CL-SCRAP-R")
        reporter.check(race_cloth["counts"]["taken_cells"] == 1
                       and race_cloth["counts"]["available_cells"] == 0,
                       "CL-SCRAP-R 唯一格只被一方取走，缺口台账严格为 1")
        winner_board = ok_results[0][2]["board_count"]
        winner_bid = ok_results[0][2]["boards"][0]["board_id"]
        race_board_states = {}
        for _p, bid, _c in race_boards:
            try:
                race_board_states[bid] = get(wo_base, f"/api/cut/boards/{bid}")["status"]
            except HttpError as exc:
                race_board_states[bid] = f"HTTP{exc.status}:{exc.payload.get('error',{}).get('code')}"
        reporter.check(winner_board == 1 and race_board_states.get(winner_bid) == "assembled"
                       and sum(1 for v in race_board_states.values() if v == "assembled") == 1,
                       "只有胜方对应的展板被创建，败方展板不存在",
                       json.dumps(race_board_states, ensure_ascii=False))

        # --- restart persistence ---------------------------------------------
        reporter.step("11. 重启工单台：账、出处链、幂等重试全部保留")
        wo.stop()
        wo.start(wo_base)
        state2 = get(wo_base, "/api/cut/state")
        reporter.check(state2["counts"]["cut_boards"] == 6
                       and state2["counts"]["cut_shipments"] == 2
                       and state2["counts"]["cut_plans"] == 7
                       and state2["counts"]["cut_confirm_log"] == 4,
                       "重启后裁拼账计数不变（6 板 / 2 发运 / 7 方案 / 4 个成功确认号）",
                       json.dumps(state2["counts"], ensure_ascii=False))
        replay_after_restart = post(wo_base, "/api/cut/plans/CPLAN-CLASS-01/confirm",
                                    {"confirm_id": "CF-CLASS-01"})
        reporter.check(replay_after_restart.get("idempotent") is True
                       and replay_after_restart["confirm_id"] == "CF-CLASS-01",
                       "重启后用原确认号重试成功确认仍只返回原结果")
        xin_after_restart = get(wo_base, "/api/cut/boards/B-XIN")
        xin_cell = next(c for c in xin_after_restart["cells"] if c["x"] == 1 and c["y"] == 0)
        reporter.check(xin_cell["thickness"] == xin_cut_t
                       and xin_cell["provenance"]["origin_cloth_id"] == "CL-SCRAP-A"
                       and len(xin_cell["provenance"]["lineage"]) == 2,
                       "重启后 B-XIN 的最新厚度与两次裁切出处链完整可读")
        wo_state = get(wo_base, "/api/state")
        reporter.info("工单台总计数（含旧生产/粉账表与裁拼表）："
                      + json.dumps({k: v for k, v in wo_state["counts"].items()
                                    if k.startswith("cut_")}, ensure_ascii=False))

        reporter.step("12. 不变量汇总")
        # Every board cell with a provenance chain resolves to a registered cloth.
        all_boards = get(wo_base, "/api/cut/boards")
        provenance_ok = True
        shipped_ok = True
        for b in all_boards:
            for c in b["cells"]:
                if c["provenance"] is not None:
                    p = c["provenance"]
                    cloth = get(wo_base, f"/api/cut/cloths/{p['origin_cloth_id']}")
                    if not any(cell["x"] == p["origin_x"] and cell["y"] == p["origin_y"]
                               for cell in cloth["cells"]):
                        provenance_ok = False
            if b["status"] == "shipped":
                shipped_ok = b["coverage"]["complete"] and b["shipment"]["deviation"]["compliant"]
        reporter.check(provenance_ok, "所有展板格的原始出处都能回到已登记样布的原始格位")
        reporter.check(shipped_ok, "所有已发运展板在发运时均铺满且达标（冻结快照合规）")
        leftovers_final = get(wo_base, "/api/cut/leftovers")
        reporter.info("最终余料（样布缺口 + 在手旧展板剩余格）："
                      + json.dumps(leftovers_final["summary"], ensure_ascii=False))

        report_path = RUNTIME / "cutting-demo-report.txt"
        report_path.write_text("\n".join(reporter.lines) + "\n", encoding="utf-8")
        summary = {
            "passed": all(ok for ok, _, _ in reporter.checks),
            "check_count": len(reporter.checks),
            "failed": [name for ok, name, _ in reporter.checks if not ok],
            "runtime_dir": str(RUNTIME),
            "workorder_url": wo_base,
            "report": str(report_path),
        }
        (RUNTIME / "cutting-demo-result.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nALL CUTTING CHECKS PASSED: {len(reporter.checks)} assertions", flush=True)
        print(f"Report: {report_path}", flush=True)
        print(f"Example HTTP base: {wo_base} (server stopped at end; rerun via "
              f"python3 run_cutting_example.py)", flush=True)
        return 0

    except Exception as exc:
        print(f"\nCUTTING DEMO FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        log_path = LOG_DIR / "workorder.log"
        if log_path.exists():
            print("\n--- tail workorder.log ---", file=sys.stderr, flush=True)
            print("\n".join(log_path.read_text(errors="replace").splitlines()[-40:]),
                  file=sys.stderr, flush=True)
        try:
            (RUNTIME / "cutting-demo-result.json").write_text(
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
