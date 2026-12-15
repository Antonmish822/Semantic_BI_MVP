"""Run an isolated Compose email-access smoke test. Requires Docker and httpx.

Creates and removes only its own project, network and volumes.
"""
import os
import secrets
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]


def main():
    name = "crm-email-test-" + secrets.token_hex(4)
    network = name + "-rdf"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as temp:
        envfile = Path(temp) / "test.env"
        envfile.write_text(f"""AUTH_ENABLED=1
AUTH_EMAIL_ACCESS_ENABLED=1
AUTH_BOOTSTRAP_ADMIN_EMAIL=admin@example.com
AUTH_ALLOWED_DOMAINS=example.com
AUTH_INTERNAL_SECRET={secrets.token_hex(32)}
AUTH_PUBLIC_ORIGIN={origin}
AUTH_COOKIE_SECURE=0
AUTH_COOKIE_NAME=crm_test_session
YANDEX_CLIENT_ID=fixture
YANDEX_CLIENT_SECRET=fixture
YANDEX_REDIRECT_URI={origin}/auth/callback
YANDEX_AUTH_URL=http://yandex-stub:8099/authorize
YANDEX_TOKEN_URL=http://yandex-stub:8099/token
YANDEX_PROFILE_URL=http://yandex-stub:8099/info
""")
        env = {**os.environ, "CRM_MONITOR_ENV_FILE": str(envfile), "CRM_PULSE_MONITOR_PORT": str(port),
               "RDF_DOCKER_NETWORK": network, "AUTH_TEST_IMAGE": name + "-auth"}
        compose = ["docker", "compose", "-p", name, "-f", "compose.yaml", "-f", "tests/compose/email-access.yaml"]

        def run(args, **kwargs):
            return subprocess.run(args, cwd=ROOT, env=env, check=True, **kwargs)

        def dc(*args):
            run([*compose, *args])

        def wait_ready(client):
            for _ in range(90):
                try:
                    if client.get("/health").status_code == 200 and client.get("/auth/status").status_code == 401:
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(1)
            raise RuntimeError("Gateway/Auth did not become ready")

        def login(client, code):
            start = client.get("/auth/login")
            assert start.status_code == 302, start.text
            state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
            return client.get("/auth/callback", params={"state": state, "code": code})

        run(["docker", "network", "create", network])
        try:
            dc("build", "auth-service", "crm-pulse-monitor")
            dc("up", "-d", "--no-deps", "auth-redis", "yandex-stub", "auth-service", "crm-pulse-monitor")
            with httpx.Client(base_url=origin, timeout=5, trust_env=False) as admin, \
                    httpx.Client(base_url=origin, timeout=5, trust_env=False) as staff, \
                    httpx.Client(base_url=origin, timeout=5, trust_env=False) as other:
                wait_ready(other)
                assert login(admin, "first").status_code == 302
                assert len(admin.get("/api/admin/users").json()["users"]) == 1
                assert login(other, "other").status_code == 403
                headers = {"Origin": origin}
                endpoint = "/api/admin/users"
                assert admin.post(endpoint, json={"email": " Staff@Example.com ", "role": "user"}, headers=headers).status_code == 201
                assert login(staff, "staff").status_code == 302
                assert staff.get("/admin").status_code == 403
                assert staff.get(endpoint).status_code == 403
                assert admin.patch(endpoint + "/admin@example.com", json={"role": "user"}, headers=headers).status_code == 403
                assert admin.patch(endpoint + "/staff@example.com", json={"role": "admin"}).status_code == 403
                assert admin.delete(endpoint + "/staff@example.com", headers={"Origin": "https://evil.example"}).status_code == 403
                assert admin.patch(endpoint + "/staff@example.com", json={"role": "admin"}, headers=headers).status_code == 200
                assert staff.get("/admin").status_code == 200
                assert staff.get("/auth/status").json()["role"] == "admin"
                assert admin.patch(endpoint + "/staff@example.com", json={"role": "user"}, headers=headers).status_code == 200
                assert staff.get("/admin").status_code == 403
                assert staff.get("/auth/status").json()["role"] == "user"
                dc("restart", "auth-redis")
                for _ in range(30):
                    response = admin.get(endpoint)
                    if response.status_code == 200:
                        break
                    time.sleep(1)
                assert any(item["email"] == "staff@example.com" for item in response.json()["users"])
                dc("stop", "auth-redis")
                try:
                    assert staff.get("/auth/status").status_code == 503
                    assert admin.get(endpoint).status_code == 503
                finally:
                    dc("start", "auth-redis")
                for _ in range(30):
                    response = admin.get(endpoint)
                    if response.status_code == 200:
                        break
                    time.sleep(1)
                assert response.status_code == 200
                assert admin.delete(endpoint + "/staff@example.com", headers=headers).status_code == 200
                assert staff.get("/auth/status").status_code == 401
                assert admin.post(endpoint, json={"email": "staff@example.com", "role": "admin"}, headers=headers).status_code == 201
                assert staff.get("/auth/status").status_code == 401
                assert login(staff, "staff").status_code == 302
                assert staff.get("/admin").status_code == 200
                print("Email access Compose smoke passed")
        finally:
            try:
                dc("down", "--volumes", "--remove-orphans", "--rmi", "local")
            finally:
                run(["docker", "network", "rm", network])
                subprocess.run(["docker", "image", "rm", env["AUTH_TEST_IMAGE"]], cwd=ROOT, env=env,
                               check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
