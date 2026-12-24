"""
DC-4: what the public can learn from the system routes.

GET /system/health answered anyone with every MinIO bucket name, the object
store endpoint, the search cluster's name and shard counts, worker internals
and raw internal errors ("Error 111 connecting to redis:6379"). /docs, /redoc
and /openapi.json described the whole API on the public host.

Run with:  PYTHONPATH=src python -m pytest tests/test_system_disclosure.py
"""

import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
from app_config import docs_routes
from jwt_fixtures import JWKS, run, token
from main import config
from routers import core, generic

FULL_REPORT = {
    "elasticsearch": {
        "reachable": True,
        "cluster_name": "wisefood-es",
        "status": "yellow",
        "active_shards": 40,
        "unassigned_shards": 13,
    },
    "redis": {"reachable": False},
    "embedding_worker": {
        "alive": False,
        "queue_depth": None,
        "loop_errors": 19,
        "last_error": "Error 111 connecting to redis:6379. Connection refused.",
    },
    "storage": {
        "healthy": True,
        "endpoint": "minio:9000",
        "secure": False,
        "buckets": ["catalog", "dumps", "foodscholar-graph-build", "help-media", "images"],
    },
    "healthy": False,
}


class HealthTest(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        generic.install_error_handler(app)
        app.include_router(core.router)
        self.client = TestClient(app)
        mock.patch.object(core, "_health_report", return_value=FULL_REPORT).start()
        self.caller = None
        mock.patch.object(
            auth, "api_verify_token", mock.AsyncMock(side_effect=lambda _t: self.caller)
        ).start()
        self.addCleanup(mock.patch.stopall)

    def _get(self, roles=None):
        headers = {}
        if roles is not None:
            self.caller = {"sub": "u", "azp": "wisefood-ui", "realm_access": {"roles": roles}}
            headers["Authorization"] = "Bearer t"
        response = self.client.get("/api/v1/system/health", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.json()["result"]

    def test_anonymous_callers_get_up_or_down_and_nothing_else(self):
        result = self._get()
        self.assertEqual(
            result,
            {
                "healthy": False,
                "elasticsearch": {"reachable": True},
                "redis": {"reachable": False},
                "embedding_worker": {"alive": False},
                "storage": {"healthy": True},
            },
        )
        text = str(result)
        for leak in ("dumps", "minio:9000", "wisefood-es", "redis:6379", "shards"):
            self.assertNotIn(leak, text)

    def test_signed_in_non_admins_get_the_same(self):
        self.assertNotIn("buckets", str(self._get(["expert"])))

    def test_an_invalid_token_is_just_anonymous(self):
        auth.api_verify_token.side_effect = auth.AuthenticationError()
        response = self.client.get(
            "/api/v1/system/health", headers={"Authorization": "Bearer junk"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("buckets", response.text)

    def test_admins_get_the_full_report_the_console_shows(self):
        self.assertEqual(self._get(["admin"]), FULL_REPORT)


class InfoTest(unittest.TestCase):
    def setUp(self):
        self._saved = dict(config.settings)
        self.addCleanup(lambda: (config.settings.clear(), config.settings.update(self._saved)))
        app = FastAPI()
        generic.install_error_handler(app)
        app.include_router(core.router)
        self.client = TestClient(app)

    def test_no_object_store_console_and_no_docs_link_by_default(self):
        config.settings["API_DOCS_ENABLED"] = False
        result = self.client.get("/api/v1/system/info").json()["result"]
        self.assertNotIn("minio", result)
        self.assertNotIn("docs", result)
        self.assertIn("keycloak", result)

    def test_docs_link_when_docs_are_served(self):
        config.settings["API_DOCS_ENABLED"] = True
        self.assertEqual(self.client.get("/api/v1/system/info").json()["result"]["docs"], "/docs")


class DocsTest(unittest.TestCase):
    def test_docs_are_off_unless_enabled(self):
        self.assertEqual(
            docs_routes({}), {"docs_url": None, "redoc_url": None, "openapi_url": None}
        )
        app = FastAPI(**docs_routes({}))
        client = TestClient(app)
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(client.get(path).status_code, 404)

    def test_docs_can_be_enabled(self):
        app = FastAPI(**docs_routes({"API_DOCS_ENABLED": True}))
        client = TestClient(app)
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(client.get(path).status_code, 200)


class OptionalAuthTest(unittest.TestCase):
    def setUp(self):
        mock.patch.object(auth, "_get_jwks", mock.AsyncMock(return_value=JWKS)).start()
        self.addCleanup(mock.patch.stopall)

    def _call(self, header):
        request = mock.MagicMock()
        return run(auth.optional_auth()(request=request, authorization=header))

    def test_anonymous_and_bad_tokens_are_none(self):
        self.assertIsNone(self._call(None))
        self.assertIsNone(self._call("Bearer not-a-jwt"))
        self.assertIsNone(self._call("Basic abc"))
        self.assertIsNone(self._call(f"Bearer {token(azp='admin-cli')}"))

    def test_a_valid_token_gives_its_claims(self):
        self.assertEqual(self._call(f"Bearer {token()}")["sub"], "user-1")



if __name__ == "__main__":
    unittest.main()
