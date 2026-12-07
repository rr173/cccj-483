"""Independent process entry point.

Examples:
  python -m flocklab.server --role workorder --db runtime/workorder.db --port 18080
  python -m flocklab.server --role device --db runtime/device_a.db \
      --port 18081 --device-config configs/device_a.json \
      --workorder-url http://127.0.0.1:18080
"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .db import audit, init_db
from .routes_device import route_device
from .routes_workorder import route_workorder
from .timeutil import now_iso
from .web import ApiError, JsonHTTPHandler


class FlockServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[JsonHTTPHandler],
                 role: str, db_path: str, config: dict[str, Any]):
        super().__init__(address, handler)
        self.role = role
        self.db_path = db_path
        self.config = config


class AppHandler(JsonHTTPHandler):
    server: FlockServer

    def do_GET(self) -> None:  # noqa: N802
        self.dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self.dispatch("POST")

    def dispatch(self, method: str) -> None:
        path, query = self.parsed()
        try:
            if path == "/health":
                self.send_json(200, {
                    "ok": True,
                    "role": self.server.role,
                    "device_id": self.server.config.get("device_id"),
                    "db": str(self.server.db_path),
                    "time": now_iso(),
                })
                return
            body: Any = {}
            if method == "POST":
                body = self.read_json()
            if self.server.role == "workorder":
                result = route_workorder(self, method, path, query, body)
            elif self.server.role == "device":
                result = route_device(self, method, path, query, body)
            else:
                raise ApiError(500, "BAD_ROLE", f"unknown role {self.server.role}")
            self.send_json(200, result)
        except ApiError as exc:
            self.send_json(exc.status, {
                "error": {"code": exc.code, "message": exc.message, "details": exc.details}
            })
        except Exception as exc:  # noqa: BLE001 - keep process alive and report
            import traceback
            traceback.print_exc()
            try:
                self.send_json(500, {"error": {"code": "INTERNAL", "message": str(exc)}})
            except Exception:
                pass


def load_config(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_absolute():
        p = Path.cwd() / p
    with p.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def initialize_device(db_path: str, config: dict[str, Any], host: str, port: int,
                      workorder_url: str | None) -> None:
    from .db import connect

    now = now_iso()
    with connect(db_path) as conn:
        for key in ("device_id", "name", "base_url", "workorder_base_url"):
            value = config.get(key)
            if key == "base_url" and not value:
                value = f"http://{host}:{port}"
            if key == "workorder_base_url" and workorder_url:
                value = workorder_url
            if value is not None:
                conn.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )
        template = config["template"]
        conn.execute(
            """INSERT INTO templates(template_id,name,width,height,cells_json,layer_thickness,
               orientations_json,updated_at) VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(template_id) DO UPDATE SET name=excluded.name,width=excluded.width,
                 height=excluded.height,cells_json=excluded.cells_json,
                 layer_thickness=excluded.layer_thickness,orientations_json=excluded.orientations_json,
                 updated_at=excluded.updated_at""",
            (template["template_id"], template.get("name", template["template_id"]),
             int(template["width"]), int(template["height"]),
             json.dumps(template["cells"], ensure_ascii=False),
             int(config.get("layer_thickness", template.get("layer_thickness", 1))),
             json.dumps(config.get("orientations", template.get("orientations", [0])), ensure_ascii=False),
             now),
        )
        audit(conn, "device", "service", config.get("device_id", "device"), "start",
              {"port": port, "template": template["template_id"],
               "orientations": config.get("orientations")}, now)
        conn.commit()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FlockLab SQLite HTTP service")
    parser.add_argument("--role", required=True, choices=["workorder", "device"])
    parser.add_argument("--db", required=True, help="path to this process's SQLite database")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--device-config", help="JSON config for role=device")
    parser.add_argument("--workorder-url", help="work-order base URL for device callbacks/sync")
    args = parser.parse_args(argv)

    init_db(args.db, args.role)
    config = load_config(args.device_config) if args.role == "device" else {}
    if args.role == "device":
        if not config:
            print("device role requires --device-config", file=sys.stderr)
            return 2
        initialize_device(args.db, config, args.host, args.port, args.workorder_url)

    server = FlockServer((args.host, args.port), AppHandler, args.role, args.db, config)
    print(
        f"FlockLab {args.role} listening on http://{args.host}:{args.port} "
        f"db={Path(args.db).resolve()} device={config.get('device_id', '-')}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
