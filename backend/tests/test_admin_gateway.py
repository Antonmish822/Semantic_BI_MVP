import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from services.gateway import app as gateway


class AdminGatewayTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(gateway.app, follow_redirects=False)
        self.env = patch.dict("os.environ", {"AUTH_ENABLED": "1", "AUTH_EMAIL_ACCESS_ENABLED": "1",
                                           "AUTH_INTERNAL_SECRET": "trusted-secret"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.client.close()

    def test_admin_page_requires_server_verified_role(self):
        for status in (401, 403, 503):
            with patch.object(gateway, "_session", return_value=(status, None)) as session:
                result = self.client.get("/admin", headers={"X-Role": "admin"})
                self.assertEqual(result.status_code, 302 if status == 401 else status)
                if status == 401:
                    self.assertEqual(result.headers["location"], "/auth/login?next=/admin")
                self.assertTrue(session.call_args.kwargs["admin"])
        with patch.object(gateway, "_session", return_value=(200, "admin")):
            self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_admin_api_forwards_only_gateway_secret_and_browser_origin(self):
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock) as upstream:
            for status in (401, 403, 503):
                upstream.return_value = httpx.Response(status, json={"detail": "denied"})
                response = self.client.patch("/api/admin/users/staff%2Btest%40example.com",
                    json={"role": "admin"}, headers={"X-Gateway-Secret": "forged",
                    "X-Authenticated-User": "forged", "Cookie": "session=abc", "Origin": "https://app.example"})
                self.assertEqual(response.status_code, status)
                headers = upstream.call_args.kwargs["headers"]
                self.assertEqual(headers["x-gateway-secret"], "trusted-secret")
                self.assertEqual(headers["cookie"], "session=abc")
                self.assertEqual(headers["origin"], "https://app.example")
                self.assertNotIn("x-authenticated-user", headers)
                self.assertIn("staff%2Btest%40example.com", upstream.call_args.args[1])
            upstream.side_effect = httpx.ConnectError("offline")
            self.assertEqual(self.client.get("/api/admin/users").status_code, 503)

    def test_internal_admin_is_never_public(self):
        self.assertEqual(self.client.get("/internal/admin").status_code, 404)

    def test_admin_session_uses_internal_admin_endpoint(self):
        with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as upstream:
            upstream.return_value = httpx.Response(403, json={"detail": "denied"})
            self.assertEqual(self.client.get("/admin").status_code, 403)
            self.assertTrue(upstream.call_args.args[0].endswith("/internal/admin"))
            upstream.return_value = httpx.Response(503)
            self.assertEqual(self.client.get("/admin").status_code, 503)

    def test_email_mode_with_auth_disabled_still_checks_service(self):
        with patch.dict("os.environ", {"AUTH_ENABLED": "0"}), \
                patch.object(gateway, "_session", return_value=(503, None)):
            self.assertEqual(self.client.get("/api/pulse").status_code, 503)
