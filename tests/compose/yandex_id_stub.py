"""Local Yandex ID token/profile fixture for the isolated email-access smoke test."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

PROFILES = {
    "first": {"id": "1", "default_email": " Admin@Example.com "},
    "staff": {"id": "2", "default_email": "staff@example.com"},
    "other": {"id": "3", "default_email": "other@example.com", "emails": ["admin@example.com"]},
}


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        code = data.get("code", [""])[0]
        self.send_json(200 if code in PROFILES else 400, {"access_token": code} if code in PROFILES else {})

    def do_GET(self):
        code = self.headers.get("Authorization", "").removeprefix("OAuth ")
        self.send_json(200 if code in PROFILES else 401, PROFILES.get(code, {}))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8099), Handler).serve_forever()
