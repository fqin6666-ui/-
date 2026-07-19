#!/usr/bin/env python3
import json
import time
import uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

HOST = "127.0.0.1"
PORT = 8795

COMMANDS = []
RESULTS = []
CLIENTS = {}


def json_response(handler, payload, status=200):
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def html_response(handler, body, status=200):
    raw = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def read_json(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if length <= 0:
        return {}
    raw = handler.rfile.read(length).decode("utf-8")
    return json.loads(raw) if raw else {}


class BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_OPTIONS(self):
        json_response(self, {"ok": True})

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            now = time.time()
            connected = [
                client_id for client_id, seen_at in CLIENTS.items()
                if now - seen_at < 3
            ]
            return html_response(self, f"""<!doctype html>
<meta charset="utf-8">
<title>Card Maker UXP Bridge</title>
<style>
body {{ margin: 24px; font: 14px/1.5 system-ui, sans-serif; color: #e5eefc; background: #0b1020; }}
code, a {{ color: #8ec5ff; }}
.box {{ max-width: 720px; padding: 18px; border: 1px solid #263858; border-radius: 10px; background: #121a2e; }}
</style>
<div class="box">
  <h2>Card Maker UXP Bridge</h2>
  <p>Bridge is running. Connected UXP clients: <strong>{len(connected)}</strong></p>
  <p>Status API: <a href="/api/status">/api/status</a></p>
</div>""")
        if parsed.path == "/api/status":
            now = time.time()
            return json_response(self, {
                "ok": True,
                "pending": len(COMMANDS),
                "results": len(RESULTS),
                "clients": CLIENTS,
                "connectedClients": [
                    client_id for client_id, seen_at in CLIENTS.items()
                    if now - seen_at < 3
                ],
                "time": now,
            })
        if parsed.path == "/api/commands/result":
            qs = parse_qs(parsed.query)
            command_id = qs.get("id", [""])[0]
            result = next((item for item in reversed(RESULTS) if item.get("id") == command_id), None)
            return json_response(self, {"ok": bool(result), "result": result})
        if parsed.path == "/api/commands/next":
            qs = parse_qs(parsed.query)
            client_id = qs.get("clientId", [""])[0]
            if client_id:
                CLIENTS[client_id] = time.time()
            command = COMMANDS.pop(0) if COMMANDS else {"type": "noop"}
            command["clientId"] = client_id
            return json_response(self, command)
        return json_response(self, {"error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            data = read_json(self)
            if parsed.path == "/api/commands":
                command = {
                    "id": data.get("id") or str(uuid.uuid4()),
                    "type": data.get("type") or "focusRow",
                    "row": int(data.get("row") or 0),
                    "side": data.get("side") or "front",
                    "psdTemplate": data.get("psdTemplate") or "",
                    "createdAt": time.time(),
                }
                COMMANDS.append(command)
                return json_response(self, {"ok": True, "command": command, "pending": len(COMMANDS)})
            if parsed.path == "/api/commands/result":
                data["receivedAt"] = time.time()
                RESULTS.append(data)
                del RESULTS[:-100]
                return json_response(self, {"ok": True})
            return json_response(self, {"error": "not found"}, 404)
        except Exception as exc:
            return json_response(self, {"error": str(exc)}, 500)


def main():
    server = ThreadingHTTPServer((HOST, PORT), BridgeHandler)
    print(f"UXP bridge listening on http://{HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
