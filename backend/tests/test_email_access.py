"""Email access policy and HTTP boundaries, using a versioned in-memory Redis."""
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError, WatchError

from services.auth import app as auth
from services.auth import email_access as access

SECRET = "test-gateway-secret-" * 3
ORIGIN = "https://app.example.com"
HEADERS = {"X-Gateway-Secret": SECRET, "Origin": ORIGIN}


class MemoryRedis:
    def __init__(self):
        self.data = {}
        self.hashes = {}
        self.version = {}
        self.lock = threading.RLock()

    def touch(self, key):
        self.version[key] = self.version.get(key, 0) + 1

    def get(self, key):
        with self.lock:
            return self.data.get(key)

    def setex(self, key, ttl, value):
        with self.lock:
            self.data[key] = value
            self.touch(key)

    def getdel(self, key):
        with self.lock:
            self.touch(key)
            return self.data.pop(key, None)

    def delete(self, key):
        return self.getdel(key) is not None

    def hget(self, key, field):
        with self.lock:
            return self.hashes.get(key, {}).get(field)

    def hgetall(self, key):
        with self.lock:
            return dict(self.hashes.get(key, {}))

    def hset(self, key, field, value):
        with self.lock:
            self.hashes.setdefault(key, {})[field] = value
            self.touch(key)

    def hdel(self, key, field):
        with self.lock:
            self.hashes.get(key, {}).pop(field, None)
            self.touch(key)

    def pipeline(self):
        return MemoryPipeline(self)


class MemoryPipeline:
    def __init__(self, store):
        self.store = store
        self.watched = {}
        self.commands = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def watch(self, *keys):
        with self.store.lock:
            self.watched = {key: self.store.version.get(key, 0) for key in keys}

    def get(self, key):
        return self.store.get(key)

    def hget(self, key, field):
        return self.store.hget(key, field)

    def multi(self):
        pass

    def hset(self, *args):
        self.commands.append((self.store.hset, args))

    def hdel(self, *args):
        self.commands.append((self.store.hdel, args))

    def execute(self):
        with self.store.lock:
            if any(self.store.version.get(key, 0) != version for key, version in self.watched.items()):
                raise WatchError()
            for command, args in self.commands:
                command(*args)


class EmailAccessTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "AUTH_ENABLED": "1", "AUTH_EMAIL_ACCESS_ENABLED": "1",
            "AUTH_BOOTSTRAP_ADMIN_EMAIL": " Admin@Example.com ",
            "AUTH_INTERNAL_SECRET": SECRET, "AUTH_PUBLIC_ORIGIN": ORIGIN,
            "AUTH_ALLOWED_DOMAINS": "example.com", "AUTH_COOKIE_SECURE": "0",
            "AUTH_COOKIE_NAME": "test_session", "AUTH_COOKIE_DOMAIN": "",
            "YANDEX_CLIENT_ID": "test", "YANDEX_CLIENT_SECRET": "test",
            "YANDEX_REDIRECT_URI": ORIGIN + "/auth/callback",
        })
        self.env.start()
        self.store = MemoryRedis()
        self.redis_patch = patch.object(auth, "_redis", return_value=self.store)
        self.redis_patch.start()
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.redis_patch.stop()
        self.env.stop()

    def login(self, primary, secondary=None):
        client = TestClient(auth.app, follow_redirects=False)
        self.clients.append(client)
        start = client.get("/auth/login")
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        profile = {"id": primary, "default_email": primary, "emails": secondary or []}
        with patch.object(auth, "_post_form", return_value={"access_token": "fixture"}), \
                patch.object(auth, "_get_profile", return_value=profile):
            result = client.get("/auth/callback", params={"code": "fixture", "state": state})
        return client, result

    def admin(self):
        client, result = self.login(" ADMIN@example.COM ")
        self.assertEqual(result.status_code, 302)
        return client

    def post(self, client, email, role="user", headers=HEADERS):
        return client.post("/api/admin/users", json={"email": email, "role": role}, headers=headers)

    def session(self, client, admin=False):
        return client.get("/internal/admin" if admin else "/internal/session", headers=HEADERS)

    def test_empty_list_primary_only_and_normalization(self):
        admin = self.admin()
        listing = admin.get("/api/admin/users", headers=HEADERS).json()["users"]
        self.assertEqual(listing, [{"email": "admin@example.com", "role": "admin", "bootstrap": True}])
        self.assertEqual(self.login("other@example.com")[1].status_code, 403)
        self.assertEqual(self.login("other@example.com", ["admin@example.com"])[1].status_code, 403)
        self.assertEqual(self.post(admin, "  Staff@Example.com  ").status_code, 201)
        staff, result = self.login(" STAFF@example.COM ")
        self.assertEqual(result.status_code, 302)
        self.assertEqual(self.session(staff).json()["role"], "user")
        self.assertEqual(self.post(admin, "staff@example.com").status_code, 409)
        self.assertEqual(self.post(admin, "*@example.com").status_code, 400)

    def test_secondary_only_profile_is_denied(self):
        client = TestClient(auth.app, follow_redirects=False)
        self.clients.append(client)
        start = client.get("/auth/login")
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        with patch.object(auth, "_post_form", return_value={"access_token": "fixture"}), \
                patch.object(auth, "_get_profile", return_value={"id": "1", "emails": ["admin@example.com"]}):
            self.assertEqual(client.get("/auth/callback", params={"code": "fixture", "state": state}).status_code, 403)

    def test_role_changes_revocation_and_new_grant(self):
        admin = self.admin()
        self.post(admin, "staff@example.com")
        staff, _ = self.login("staff@example.com")
        original = json.loads(self.store.hget(access.ACCESS_KEY, "staff@example.com"))["grant_id"]
        url = "/api/admin/users/staff@example.com"
        self.assertEqual(self.session(staff, True).status_code, 403)
        self.assertEqual(staff.get("/api/admin/users", headers=HEADERS).status_code, 403)
        for role in ("admin", "user"):
            self.assertEqual(admin.patch(url, json={"role": role}, headers=HEADERS).status_code, 200)
            self.assertEqual(self.session(staff).json()["role"], role)
            self.assertEqual(json.loads(self.store.hget(access.ACCESS_KEY, "staff@example.com"))["grant_id"], original)
        self.assertEqual(admin.delete(url, headers=HEADERS).status_code, 200)
        self.assertEqual(self.session(staff).status_code, 401)
        self.assertEqual(self.post(admin, "staff@example.com", "admin").status_code, 201)
        self.assertNotEqual(json.loads(self.store.hget(access.ACCESS_KEY, "staff@example.com"))["grant_id"], original)
        self.assertEqual(self.session(staff).status_code, 401)
        fresh, _ = self.login("staff@example.com")
        self.assertEqual(self.session(fresh, True).status_code, 200)

    def test_origin_bootstrap_secret_and_invalid_configuration(self):
        admin = self.admin()
        for headers in ({"X-Gateway-Secret": SECRET}, {**HEADERS, "Origin": "https://evil.example"}):
            self.assertEqual(self.post(admin, "staff@example.com", headers=headers).status_code, 403)
        url = "/api/admin/users/admin@example.com"
        self.assertEqual(self.post(admin, "admin@example.com").status_code, 403)
        self.assertEqual(admin.patch(url, json={"role": "user"}, headers=HEADERS).status_code, 403)
        self.assertEqual(admin.delete(url, headers=HEADERS).status_code, 403)
        self.assertEqual(admin.get("/api/admin/users").status_code, 403)
        for env in ({"AUTH_ENABLED": "0"}, {"AUTH_BOOTSTRAP_ADMIN_EMAIL": ""},
                    {"AUTH_BOOTSTRAP_ADMIN_EMAIL": "*@example.com"}, {"YANDEX_CLIENT_ID": ""}):
            with patch.dict(os.environ, env):
                self.assertEqual(self.session(admin).status_code, 503)
                self.assertEqual(admin.get("/auth/status").status_code, 503)

    def test_legacy_session_requires_new_login_and_domain_mode_remains(self):
        with patch.dict(os.environ, {"AUTH_EMAIL_ACCESS_ENABLED": "0"}):
            legacy, result = self.login("old@example.com")
            self.assertEqual(result.status_code, 302)
            self.assertEqual(self.session(legacy).status_code, 200)
            self.assertEqual(self.login("old@elsewhere.com")[1].status_code, 403)
        self.assertEqual(self.session(legacy).status_code, 401)
        admin = self.admin()
        self.assertEqual(self.session(admin).status_code, 200)

    def test_store_failure_is_closed(self):
        admin = self.admin()
        with patch.object(auth, "_redis", side_effect=ConnectionError("offline")):
            self.assertEqual(self.session(admin).status_code, 503)
            self.assertEqual(admin.get("/api/admin/users", headers=HEADERS).status_code, 503)
            self.assertEqual(self.post(admin, "staff@example.com").status_code, 503)

    def test_concurrent_duplicate_add_has_one_winner(self):
        admin = self.admin()
        cookie = admin.cookies.get("test_session")
        def add(_):
            with TestClient(auth.app) as client:
                client.cookies.set("test_session", cookie)
                return self.post(client, "staff@example.com").status_code
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(add, range(16)))
        self.assertEqual(statuses.count(201), 1)
        self.assertEqual(statuses.count(409), 15)
