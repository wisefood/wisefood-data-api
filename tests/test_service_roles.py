"""
DC-2 companion: FoodScholar's guideline pipeline works with its OWN token.

/system/mtm used to hand FoodScholar wisefood-api's token (a Keycloak master
admin), and its guideline workers relied on that for admin/expert-only catalog
writes. Now it gets its own token, and SERVICE_CLIENT_ROLES grants its own
service account the narrow `pipeline` role, accepted exactly on the writes the
pipeline makes and nowhere else.

Run with:  PYTHONPATH=src python -m pytest tests/test_service_roles.py
"""

import unittest

import auth
from route_inventory import all_routes

AGENT = {
    "azp": "foodchat",
    "preferred_username": "service-account-foodchat",
    "realm_access": {"roles": ["agent"]},
}


class ServiceRolesTest(unittest.TestCase):
    def test_foodscholars_service_account_gets_the_pipeline_role(self):
        claims = {
            "azp": "foodscholar",
            "preferred_username": "service-account-foodscholar",
            "realm_access": {"roles": ["agent"]},
        }
        self.assertEqual(auth._extract_roles(claims), ["agent", "pipeline"])

    def test_a_person_signing_in_through_that_client_does_not(self):
        claims = {"azp": "foodscholar", "preferred_username": "alice@example.org"}
        self.assertNotIn("pipeline", auth._extract_roles(claims))

    def test_other_services_do_not(self):
        claims = {"azp": "foodchat", "preferred_username": "service-account-foodchat"}
        self.assertNotIn("pipeline", auth._extract_roles(claims))

    def test_introspection_replies_are_read_the_same_way(self):
        # Keycloak's introspection reply carries client_id/username.
        claims = {"client_id": "foodscholar", "username": "service-account-foodscholar"}
        self.assertIn("pipeline", auth._extract_roles(claims))


class PipelineRoleTest(unittest.TestCase):
    """DC-2 companion: FoodScholar's own token can make its pipeline writes."""

    def test_pipeline_writes_accept_the_pipeline_role_and_nothing_wider(self):
        seen = {(m, p): roles for m, p, roles in all_routes()}
        for route in (
            ("POST", "/api/v1/guidelines/by-guide/{guide_urn}/import"),
            ("POST", "/api/v1/guidelines/enrich-batch"),
            ("PATCH", "/api/v1/guidelines/{id}/enrich"),
            ("PATCH", "/api/v1/guidelines/{id}"),
            ("POST", "/api/v1/guidelines/editorial-policy"),
        ):
            with self.subTest(route=route):
                self.assertTrue(any("pipeline" in r for r in seen[route]))
        for method, path, roles in all_routes():
            if path.startswith("/api/v1/guidelines"):
                continue
            with self.subTest(route=f"{method} {path}"):
                self.assertFalse(any("pipeline" in r for r in roles))

    def test_the_pipeline_sees_unreviewed_guides(self):
        from catalog_access import can_view_unapproved_catalog

        foodscholar = {
            "azp": "foodscholar",
            "preferred_username": "service-account-foodscholar",
            "realm_access": {"roles": ["agent"]},
        }
        self.assertTrue(can_view_unapproved_catalog(foodscholar))
        self.assertFalse(can_view_unapproved_catalog(AGENT))


if __name__ == "__main__":
    unittest.main()
