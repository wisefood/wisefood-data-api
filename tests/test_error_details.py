"""
DC-7 (part): internal error messages are logged, not returned.

`InternalError(f"Failed to ... {e}")` is raised throughout the entities with
the raw backend error in it (index names, host:port, storage keys, Keycloak
responses), and the error handler returned it to the caller verbatim.

Run with:  PYTHONPATH=src python -m pytest tests/test_error_details.py
"""

import unittest

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from exceptions import InternalError, NotFoundError, ServiceUnavailableError
from routers import generic


class InternalErrorTest(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        generic.install_error_handler(app)

        @app.get("/internal")
        @generic.render()
        def internal(request: Request):
            raise InternalError("Failed to update guide: ConnectionError(elastic:9200 refused)")

        @app.get("/missing")
        @generic.render()
        def missing(request: Request):
            raise NotFoundError("Guide with URN urn:guide:x not found.")

        @app.get("/unavailable")
        @generic.render()
        def unavailable(request: Request):
            raise ServiceUnavailableError("Could not confirm the token with the identity provider")

        self.client = TestClient(app)

    def test_internal_details_are_logged_not_returned(self):
        with self.assertLogs("routers.generic", level="ERROR") as logs:
            response = self.client.get("/internal")
        self.assertEqual(response.status_code, 500)
        error = response.json()["error"]
        self.assertNotIn("elastic:9200", response.text)
        self.assertEqual(error["detail"], generic.INTERNAL_ERROR_DETAIL)
        self.assertTrue(any("api.internal_error" in line for line in logs.output))

    def test_errors_meant_for_the_caller_pass_through(self):
        self.assertIn("urn:guide:x", self.client.get("/missing").json()["error"]["detail"])
        self.assertIn("identity provider", self.client.get("/unavailable").json()["error"]["detail"])


if __name__ == "__main__":
    unittest.main()
