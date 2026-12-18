from __future__ import annotations

import json
import mimetypes
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from .catalog import SUPPORTED
from .products import REQUIRED_COLUMNS
from .web_session import SessionManager, default_values, json_safe


STATIC_DIR = Path(__file__).resolve().parent / "static"
MANAGER = SessionManager()


class WebHandler(BaseHTTPRequestHandler):
    server_version = "SNASPWeb/0.1"

    def log_message(self, fmt, *args):
        print(f"[SNASP Web] {self.address_string()} - {fmt % args}")

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 2_000_000:
            raise ValueError("请求内容过大")
        if not length:
            return {}
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求内容必须是 JSON 对象")
        return data

    def _send_json(self, data, status: int = 200) -> None:
        body = json.dumps(json_safe(data), ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, download_name: str | None = None) -> None:
        if not path.is_file():
            raise KeyError("文件不存在")
        content = path.read_bytes()
        self.send_response(200)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or path.suffix in {".js", ".csv"}:
            content_type += "; charset=utf-8"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(content)

    def _dispatch(self, method: str) -> None:
        try:
            path = unquote(urlparse(self.path).path)
            parts = [part for part in path.split("/") if part]
            if path.startswith("/api/"):
                self._api(method, parts)
            elif method == "GET":
                self._static(path)
            else:
                self._send_json({"error": "不支持的请求"}, 405)
        except KeyError as exc:
            message = exc.args[0] if exc.args else "资源不存在"
            self._send_json({"error": str(message)}, 404)
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:
            traceback.print_exc()
            self._send_json({"error": str(exc)}, 500)

    def _api(self, method: str, parts: list[str]) -> None:
        if parts == ["api", "defaults"] and method == "GET":
            self._send_json({
                "values": default_values(),
                "catalogs": sorted(SUPPORTED),
                "columns": REQUIRED_COLUMNS,
            })
            return
        if parts == ["api", "sessions"] and method == "POST":
            body = self._json_body()
            values = body.get("values")
            if not isinstance(values, dict):
                raise ValueError("缺少测光配置")
            session = MANAGER.create(values)
            self._send_json(session.state(), 202)
            return
        if len(parts) >= 3 and parts[:2] == ["api", "sessions"]:
            session = MANAGER.get(parts[2])
            if len(parts) == 3 and method == "GET":
                self._send_json(session.state())
                return
            if len(parts) == 5 and parts[3] == "export" and method == "GET":
                kind = parts[4]
                path = session.export(kind)
                self._send_file(path, path.name)
                return
            if len(parts) == 4 and parts[3] == "tracks":
                if method == "POST":
                    body = self._json_body()
                    track = session.add_track(str(body.get("name", "")))
                    self._send_json({"track": track}, 201)
                    return
            if len(parts) == 5 and parts[3] == "tracks":
                track_id = parts[4]
                if method == "PATCH":
                    body = self._json_body()
                    session.rename_track(track_id, str(body.get("name", "")))
                    self._send_json({"ok": True})
                    return
                if method == "DELETE":
                    body = self._json_body()
                    session.delete_track(track_id, body.get("move_to"))
                    self._send_json({"ok": True})
                    return
            if len(parts) == 6 and parts[3] == "images" and parts[5] == "move" and method == "POST":
                image_id = int(parts[4])
                body = self._json_body()
                session.move_image(image_id, str(body.get("track_id", "")))
                self._send_json({"ok": True})
                return
            if len(parts) == 4 and parts[3] == "uniform-groups" and method == "POST":
                body = self._json_body()
                summary = session.uniform_groups(body.get("size"))
                self._send_json(summary)
                return
            if len(parts) == 4 and parts[3] == "groups" and method == "POST":
                body = self._json_body()
                group = session.add_group(str(body.get("track_id", "")), body.get("image_ids", []))
                self._send_json({"group": group}, 201)
                return
            if len(parts) == 5 and parts[3] == "groups" and method == "DELETE":
                session.delete_group(int(parts[4]))
                self._send_json({"ok": True})
                return
            if len(parts) == 4 and parts[3] == "stacks" and method == "POST":
                session.start_stacks()
                self._send_json({"ok": True}, 202)
                return
        self._send_json({"error": "接口不存在"}, 404)

    def _static(self, path: str) -> None:
        files = {
            "/": "index.html",
            "/index.html": "index.html",
            "/app.js": "app.js",
            "/style.css": "style.css",
        }
        if path not in files:
            self._send_json({"error": "页面不存在"}, 404)
            return
        self._send_file(STATIC_DIR / files[path])

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")


def serve(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), WebHandler)
    server.daemon_threads = True
    return server
