"""
DC-1: every write route declares the roles it needs; food composition tables
and organizations are editor-only.

The FC-table and organization writes used to check only for a valid token, so
a self-registered user or an anonymous guest (POST /rest/api/v1/system/guest)
could create, rewrite and permanently delete them. The first test walks every
router so the same gap cannot reopen on another route unnoticed.

Run with:  PYTHONPATH=src python -m pytest tests/test_route_authorization.py
"""

import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
from backend.elastic import ELASTIC_CLIENT
from exceptions import AuthorizationError
from main import config
from route_inventory import PUBLIC_ROUTES, WRITE_METHODS, all_routes
from routers import fctables, generic, organizations

class EveryRouteTest(unittest.TestCase):
    def test_every_route_but_the_public_ones_needs_a_token(self):
        for method, path, roles in all_routes():
            if (method, path) in PUBLIC_ROUTES:
                continue
            with self.subTest(route=f"{method} {path}"):
                self.assertTrue(roles, "no auth() dependency")

    def test_every_write_route_requires_a_role(self):
        for method, path, roles in all_routes():
            if method not in WRITE_METHODS or (method, path) in PUBLIC_ROUTES:
                continue
            if path.endswith("/search"):
                continue  # POST for a body, but a read
            with self.subTest(route=f"{method} {path}"):
                self.assertTrue(
                    any(roles), "writes with nothing but a valid token"
                )
                for role_set in roles:
                    self.assertNotIn("guest", role_set)

    def test_fc_tables_and_organizations_are_editor_only(self):
        expected = {
            ("POST", "/api/v1/fctables"): ("admin", "expert"),
            ("PATCH", "/api/v1/fctables/{urn}"): ("admin", "expert"),
            ("DELETE", "/api/v1/fctables/{urn}"): ("admin", "expert"),
            ("POST", "/api/v1/organizations"): ("admin", "expert"),
            ("PATCH", "/api/v1/organizations/{urn}"): ("admin", "expert"),
        }
        seen = {(m, p): roles for m, p, roles in all_routes()}
        for route, roles in expected.items():
            with self.subTest(route=route):
                self.assertIn(roles, seen[route])


def _claims(*roles, **extra):
    claims = {
        "sub": "u-1",
        "azp": "wisefood-ui",
        "preferred_username": "someone@example.org",
        "realm_access": {"roles": list(roles)},
    }
    claims.update(extra)
    return claims


GUEST = _claims("guest", "default-roles-master")
SELF_REGISTERED = _claims("default-roles-master")
AGENT = _claims("agent", azp="foodchat", preferred_username="service-account-foodchat")
EXPERT = _claims("expert")
ADMIN = _claims("admin")


class _ApiTestCase(unittest.TestCase):
    routers = ()

    def setUp(self):
        self._saved = dict(config.settings)
        self.addCleanup(self._restore)
        config.settings["AUTH_INTROSPECT"] = "off"

        self.caller = GUEST
        verify = mock.patch.object(
            auth, "api_verify_token", mock.AsyncMock(side_effect=lambda _t: self.caller)
        )
        verify.start()
        self.addCleanup(mock.patch.stopall)

        self.es = mock.patch.multiple(
            ELASTIC_CLIENT,
            get_entity=mock.DEFAULT,
            index_entity=mock.DEFAULT,
            update_entity=mock.DEFAULT,
            delete_entity=mock.DEFAULT,
            search_entities=mock.DEFAULT,
        ).start()
        self.es["get_entity"].side_effect = self._stored

        app = FastAPI()
        generic.install_error_handler(app)
        for router in self.routers:
            app.include_router(router.router)
        self.client = TestClient(app)

    def _restore(self):
        config.settings.clear()
        config.settings.update(self._saved)

    def _stored(self, index_name, urn):
        return None

    def as_(self, claims):
        self.caller = claims
        return {"Authorization": "Bearer t"}


FCTABLE_DOC = {
    "urn": "urn:fctable:swiss-7",
    "id": "8d0d5e4e-5a43-4a8d-a3b6-0f8f2cfdc6b1",
    "title": "Swiss FCT",
    "status": "active",
}


class FoodCompositionTableWritesTest(_ApiTestCase):
    routers = (fctables,)

    def _stored(self, index_name, urn):
        return dict(FCTABLE_DOC) if urn == FCTABLE_DOC["urn"] else None

    def test_guests_self_registered_users_and_agents_cannot_write(self):
        for caller in (GUEST, SELF_REGISTERED, AGENT):
            with self.subTest(caller=caller["realm_access"]["roles"]):
                h = self.as_(caller)
                self.assertEqual(self.client.post("/api/v1/fctables", json={}, headers=h).status_code, 403)
                self.assertEqual(
                    self.client.patch(f"/api/v1/fctables/{FCTABLE_DOC['urn']}", json={"title": "x"}, headers=h).status_code,
                    403,
                )
                self.assertEqual(
                    self.client.delete(f"/api/v1/fctables/{FCTABLE_DOC['urn']}", headers=h).status_code, 403
                )
        self.es["index_entity"].assert_not_called()
        self.es["update_entity"].assert_not_called()
        self.es["delete_entity"].assert_not_called()

    def test_anyone_signed_in_can_still_read(self):
        response = self.client.get(f"/api/v1/fctables/{FCTABLE_DOC['urn']}", headers=self.as_(GUEST))
        self.assertNotIn(response.status_code, (401, 403))

    def test_an_expert_delete_is_recoverable(self):
        with mock.patch("entities.fctables.ARTIFACT"):
            response = self.client.delete(
                f"/api/v1/fctables/{FCTABLE_DOC['urn']}", headers=self.as_(EXPERT)
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["result"], {"deleted": FCTABLE_DOC["urn"], "purged": False})
        document = self.es["update_entity"].call_args.kwargs["document"]
        self.assertEqual(document["status"], "deleted")
        self.assertEqual(document["urn"], FCTABLE_DOC["urn"])
        self.es["delete_entity"].assert_not_called()

    def test_only_an_admin_can_purge(self):
        url = f"/api/v1/fctables/{FCTABLE_DOC['urn']}?purge=true"
        self.assertEqual(self.client.delete(url, headers=self.as_(EXPERT)).status_code, 403)
        self.es["delete_entity"].assert_not_called()

        self.assertEqual(self.client.delete(url, headers=self.as_(ADMIN)).status_code, 200)
        self.es["delete_entity"].assert_called_once_with(
            index_name="fctables", urn=FCTABLE_DOC["urn"]
        )

    def test_search_leaves_deleted_tables_out_unless_asked_about_status(self):
        self.es["search_entities"].return_value = {"results": [], "total": 0, "facets": {}}
        h = self.as_(GUEST)

        self.client.post("/api/v1/fctables/search", json={"fq": ["region:CH"]}, headers=h)
        sent = self.es["search_entities"].call_args.kwargs["qspec"].fq
        self.assertEqual(sent, ["region:CH", "NOT status:deleted"])

        self.client.post("/api/v1/fctables/search", json={"fq": ["status:deleted"]}, headers=h)
        sent = self.es["search_entities"].call_args.kwargs["qspec"].fq
        self.assertEqual(sent, ["status:deleted"])


class OrganizationWritesTest(_ApiTestCase):
    routers = (organizations,)

    def test_guests_and_self_registered_users_cannot_write(self):
        for caller in (GUEST, SELF_REGISTERED):
            h = self.as_(caller)
            self.assertEqual(self.client.post("/api/v1/organizations", json={}, headers=h).status_code, 403)
            self.assertEqual(
                self.client.patch("/api/v1/organizations/urn:organization:fao", json={}, headers=h).status_code,
                403,
            )
        self.es["index_entity"].assert_not_called()
        self.es["update_entity"].assert_not_called()

    def test_an_expert_passes_the_role_check(self):
        with mock.patch(
            "entities.organizations.ORGANIZATION.patch", return_value=None
        ), mock.patch(
            "entities.organizations.ORGANIZATION.get_entity", return_value={"urn": "urn:organization:fao"}
        ):
            response = self.client.patch(
                "/api/v1/organizations/urn:organization:fao",
                json={"title": "FAO"},
                headers=self.as_(EXPERT),
            )
        self.assertEqual(response.status_code, 200, response.text)


class EntityLayerTest(unittest.TestCase):
    """The entities refuse on their own, whoever calls them."""

    def test_fc_table_writes(self):
        from entities.fctables import FCTABLE

        with self.assertRaises(AuthorizationError):
            FCTABLE.create({"urn": "x"}, GUEST)
        with self.assertRaises(AuthorizationError):
            FCTABLE.patch_entity("urn:fctable:x", {}, actor=None)
        with self.assertRaises(AuthorizationError):
            FCTABLE.delete_entity("urn:fctable:x", actor=SELF_REGISTERED)
        with self.assertRaises(AuthorizationError):
            FCTABLE.delete_entity("urn:fctable:x", actor=EXPERT, purge=True)

    def test_organization_writes(self):
        from entities.organizations import ORGANIZATION

        with self.assertRaises(AuthorizationError):
            ORGANIZATION.create({"urn": "x"}, None)
        with self.assertRaises(AuthorizationError):
            ORGANIZATION.patch_entity("urn:organization:x", {}, actor=GUEST)


if __name__ == "__main__":
    unittest.main()
