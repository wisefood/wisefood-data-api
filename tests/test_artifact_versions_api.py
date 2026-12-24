"""
The artifact routes over HTTP: role gates, status codes, headers, and the
backward-compatible shapes of the routes the console and clients already use.

Token verification is replaced at its seam (`auth.api_verify_token`) by a
lookup from a fake token to a principal; storage is catalog_fakes.

Run with:  python -m pytest tests/test_artifact_versions_api.py
"""

import unittest
from unittest import mock
from urllib.parse import quote

import catalog_fakes as cf  # noqa: F401  (installs the stubs first)
from catalog_fakes import ADMIN, EXPERT, FAKE_ES, READER

from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import kutils
from routers import artifacts as artifact_routes
from routers.generic import install_error_handler

PRINCIPALS = {
    "admin-token": ADMIN,
    "expert-token": EXPERT,
    "reader-token": READER,
    # Signed and unexpired, but its session was revoked in Keycloak.
    "revoked-admin-token": ADMIN,
}


async def _verify(token):
    if token not in PRINCIPALS:
        from exceptions import AuthenticationError

        raise AuthenticationError(detail="bad token")
    return PRINCIPALS[token]


def _introspect(token):
    from exceptions import AuthenticationError

    if token not in PRINCIPALS or token.startswith("revoked"):
        raise AuthenticationError(detail="Token is invalid or expired")
    return {"active": True, **PRINCIPALS[token]}


def _app() -> FastAPI:
    app = FastAPI()
    install_error_handler(app)
    app.include_router(artifact_routes.router)
    return app


def h(token):
    return {"Authorization": f"Bearer {token}"}


class ArtifactApiTests(unittest.TestCase):
    def setUp(self):
        cf.reset()
        self.guide = cf.seed_guide(review_status="verified", verifier_user_id="sub-ada")
        for patcher in (
            mock.patch.object(auth, "api_verify_token", _verify),
            mock.patch.object(kutils, "introspect_token", _introspect),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        auth._INTROSPECT_CACHE.clear()
        self.client = TestClient(_app())

        # The guide is reviewed: attaching a file to it is an admin's call.
        response = self.client.post(
            "/api/v1/artifacts/upload",
            headers=h("admin-token"),
            data={"parent_urn": self.guide, "title": "Οδηγός διατροφής.pdf"},
            files={"file": ("odigos.pdf", b"%PDF first", "application/pdf")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.artifact = response.json()["result"]
        self.artifact_id = self.artifact["id"]

    def upload_version(self, token="expert-token", data=b"%PDF second", **form):
        return self.client.post(
            f"/api/v1/artifacts/{self.artifact_id}/versions",
            headers=h(token),
            data=form,
            files={"file": ("v.pdf", data, "application/pdf")},
        )

    def test_upload_keeps_its_shape_and_adds_version_fields(self):
        self.assertEqual(self.artifact["active_version"], 1)
        self.assertEqual(self.artifact["parent_urn"], self.guide)
        self.assertTrue(self.artifact["file_url"].endswith(f"/artifacts/{self.artifact_id}/download"))

    def test_download_headers_name_the_version_and_survive_greek_titles(self):
        response = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/download", headers=h("reader-token")
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b"%PDF first")
        self.assertEqual(response.headers["x-artifact-version"], "1")
        self.assertEqual(response.headers["etag"], f'"{self.artifact["sha256"]}"')
        self.assertEqual(response.headers["x-artifact-sha256"], self.artifact["sha256"])
        disposition = response.headers["content-disposition"]
        self.assertIn("filename*=UTF-8''" + quote("Οδηγός διατροφής.pdf", safe=""), disposition)
        self.assertTrue(disposition.startswith('attachment; filename="'))

    def test_version_routes_need_a_curator(self):
        for method, path in (
            ("get", f"/api/v1/artifacts/{self.artifact_id}/versions"),
            ("get", f"/api/v1/artifacts/{self.artifact_id}/history"),
            ("get", f"/api/v1/artifacts/{self.artifact_id}/derived"),
            ("post", f"/api/v1/artifacts/{self.artifact_id}/versions/1/activate"),
        ):
            response = getattr(self.client, method)(path, headers=h("reader-token"))
            self.assertEqual(response.status_code, 403, f"{method} {path}: {response.text}")
        self.assertEqual(self.upload_version("reader-token").status_code, 403)

    def test_staged_upload_then_admin_activation(self):
        staged = self.upload_version(change_note="typo fixes")
        self.assertEqual(staged.status_code, 200, staged.text)
        body = staged.json()["result"]
        self.assertFalse(body["activated"])  # verified guide: staged
        self.assertEqual(body["version"]["version"], 2)

        # Readers keep getting v1; v2 is hidden from them.
        reader_v2 = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/download?version=2", headers=h("reader-token")
        )
        self.assertEqual(reader_v2.status_code, 404)
        expert_v2 = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/download?version=2", headers=h("expert-token")
        )
        self.assertEqual(expert_v2.content, b"%PDF second")
        self.assertEqual(expert_v2.headers["x-artifact-version"], "2")

        refused = self.client.post(
            f"/api/v1/artifacts/{self.artifact_id}/versions/2/activate", headers=h("expert-token")
        )
        self.assertEqual(refused.status_code, 403)
        self.assertIn("admin", refused.json()["error"]["detail"])

        activated = self.client.post(
            f"/api/v1/artifacts/{self.artifact_id}/versions/2/activate",
            headers=h("admin-token"),
            json={"note": "reviewed"},
        )
        self.assertEqual(activated.status_code, 200, activated.text)
        self.assertEqual(activated.json()["result"]["artifact"]["active_version"], 2)

        versions = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/versions", headers=h("expert-token")
        ).json()["result"]
        self.assertEqual([(v["version"], v["is_active"]) for v in versions], [(1, False), (2, True)])

        history = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/history", headers=h("expert-token")
        ).json()["result"]
        self.assertEqual(
            [e["event"] for e in history["results"]],
            ["version_activated", "version_uploaded", "created"],
        )
        self.assertEqual(history["results"][0]["note"], "reviewed")

    def test_upload_route_can_add_a_version(self):
        response = self.client.post(
            "/api/v1/artifacts/upload",
            headers=h("admin-token"),
            data={"parent_urn": self.guide, "artifact_id": self.artifact_id, "activate": "true"},
            files={"file": ("v2.pdf", b"%PDF second", "application/pdf")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertEqual(result["id"], self.artifact_id)
        self.assertEqual(result["active_version"], 2)

        bad = self.client.post(
            "/api/v1/artifacts/upload",
            headers=h("admin-token"),
            data={"parent_urn": self.guide, "artifact_id": self.artifact_id, "activate": "perhaps"},
            files={"file": ("v3.pdf", b"%PDF third", "application/pdf")},
        )
        self.assertEqual(bad.status_code, 422)

    def test_patch_returns_the_artifact_and_is_recorded(self):
        response = self.client.patch(
            f"/api/v1/artifacts/{self.artifact_id}",
            headers=h("expert-token"),
            json={"file_type": "pdf", "title": "Greek guide", "description": "2014 edition"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertEqual(result["title"], "Greek guide")
        self.assertEqual(result["description"], "2014 edition")
        self.assertEqual(result["latest_version"], 1)
        names = [e["event"] for e in FAKE_ES.all("artifact_events")]
        self.assertIn("metadata_updated", names)

        self.assertEqual(
            self.client.patch(
                f"/api/v1/artifacts/{self.artifact_id}", headers=h("expert-token"), json={"active_version": 3}
            ).status_code,
            422,
        )

    def test_deleting_the_active_version_is_a_conflict(self):
        response = self.client.delete(
            f"/api/v1/artifacts/{self.artifact_id}/versions/1", headers=h("admin-token")
        )
        self.assertEqual(response.status_code, 409)

    def test_delete_is_soft_and_purge_is_admin_only(self):
        purge = self.client.delete(
            f"/api/v1/artifacts/{self.artifact_id}?purge=true", headers=h("expert-token")
        )
        self.assertEqual(purge.status_code, 403)
        # The guide is reviewed: removing its file is an admin's call too.
        refused = self.client.delete(
            f"/api/v1/artifacts/{self.artifact_id}", headers=h("expert-token")
        )
        self.assertEqual(refused.status_code, 403)
        deleted = self.client.delete(
            f"/api/v1/artifacts/{self.artifact_id}", headers=h("admin-token")
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(
            self.client.get(f"/api/v1/artifacts/{self.artifact_id}", headers=h("admin-token")).status_code,
            404,
        )
        history = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/history", headers=h("admin-token")
        )
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()["result"]["results"][0]["event"], "artifact_deleted")

    def test_presign_reports_the_version(self):
        response = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/presign", headers=h("reader-token")
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["result"]["version"], 1)
        hidden = self.client.get(
            f"/api/v1/artifacts/{self.artifact_id}/presign?version=2", headers=h("reader-token")
        )
        self.assertEqual(hidden.status_code, 404)


if __name__ == "__main__":
    unittest.main()
