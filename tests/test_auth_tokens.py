"""
DC-3: which tokens are accepted, which roles count, and revocation.

Tokens are real RS256 JWTs signed with a key generated here; only the JWKS
fetch and Keycloak's introspection endpoint are stubbed.

- A token minted for any client of the realm used to pass, because nearly every
  token carries `aud: account`. Now `azp` must be an allowed client, `aud` must
  exist and name an accepted audience, and ID tokens are refused.
- A role on some other client (`resource_access.minio.roles: [admin]`) used to
  grant catalog writes. Now only realm roles and this API's client roles count.
- A role-gated route asks Keycloak whether the token is still active (cached).

Run with:  PYTHONPATH=src python -m pytest tests/test_auth_tokens.py
"""

import time
import unittest
from unittest import mock

import auth
from exceptions import (
    AuthenticationError,
    AuthorizationError,
    ServiceUnavailableError,
)
from jwt_fixtures import JWKS, run, token
from main import config


class _AuthTestCase(unittest.TestCase):
    def setUp(self):
        jwks = mock.patch.object(auth, "_get_jwks", mock.AsyncMock(return_value=JWKS))
        jwks.start()
        self.addCleanup(mock.patch.stopall)
        self._saved = dict(config.settings)
        self.addCleanup(self._restore)
        auth._INTROSPECT_CACHE.clear()

    def _restore(self):
        config.settings.clear()
        config.settings.update(self._saved)


class TokenAcceptanceTest(_AuthTestCase):
    def test_a_ui_token_is_accepted(self):
        claims = run(auth.api_verify_token(token()))
        self.assertEqual(claims["azp"], "wisefood-ui")

    def test_platform_service_and_gateway_tokens_are_accepted(self):
        for client in ("wisefood-api", "foodchat", "foodscholar", "recipewrangler"):
            with self.subTest(client=client):
                run(auth.api_verify_token(token(azp=client)))

    def test_tokens_minted_for_other_clients_of_the_realm_are_refused(self):
        for client in ("admin-cli", "security-admin-console", "minio", "account-console"):
            with self.subTest(client=client):
                with self.assertRaises(AuthenticationError):
                    run(auth.api_verify_token(token(azp=client)))

    def test_a_token_without_azp_is_refused(self):
        with self.assertRaises(AuthenticationError):
            run(auth.api_verify_token(token(azp=None)))

    def test_the_client_check_can_be_switched_off(self):
        config.settings["KEYCLOAK_ALLOWED_CLIENTS"] = ["*"]
        run(auth.api_verify_token(token(azp="admin-cli")))

    def test_audience_is_required_not_just_checked_when_present(self):
        with self.assertRaises(AuthenticationError):
            run(auth.api_verify_token(token(aud=None)))

    def test_an_unaccepted_audience_is_refused(self):
        with self.assertRaises(AuthenticationError):
            run(auth.api_verify_token(token(aud=["minio"])))

    def test_audiences_follow_the_setting(self):
        config.settings["KEYCLOAK_AUDIENCES"] = ["wisefood-api"]
        run(auth.api_verify_token(token(aud=["account", "wisefood-api"])))
        with self.assertRaises(AuthenticationError):
            run(auth.api_verify_token(token(aud=["account"])))

    def test_the_audience_check_can_be_switched_off(self):
        config.settings["KEYCLOAK_AUDIENCES"] = ["*"]
        run(auth.api_verify_token(token(aud=None)))

    def test_id_tokens_are_refused(self):
        with self.assertRaises(AuthenticationError):
            run(auth.api_verify_token(token(typ="ID", aud="wisefood-api")))

    def test_another_realm_is_refused(self):
        with self.assertRaises(AuthenticationError):
            run(auth.api_verify_token(token(iss="https://auth.example.test/realms/other")))

    def test_expired_tokens_are_refused(self):
        with self.assertRaises(AuthenticationError):
            run(auth.api_verify_token(token(exp=int(time.time()) - 10)))


class RolesTest(_AuthTestCase):
    def test_realm_roles_count(self):
        claims = {"realm_access": {"roles": ["Expert"]}}
        self.assertIn("expert", auth._extract_roles(claims))

    def test_this_apis_client_roles_count(self):
        claims = {"resource_access": {"wisefood-api": {"roles": ["admin"]}}}
        self.assertIn("admin", auth._extract_roles(claims))

    def test_roles_on_other_clients_do_not_count(self):
        claims = {
            "realm_access": {"roles": ["default-roles-master"]},
            "resource_access": {
                "minio": {"roles": ["admin"]},
                "foodchat": {"roles": ["expert", "write"]},
                "account": {"roles": ["manage-account"]},
            },
        }
        self.assertEqual(auth._extract_roles(claims), ["default-roles-master"])

    def test_refusal_does_not_echo_the_callers_roles(self):
        config.settings["AUTH_INTROSPECT"] = "off"
        dependency = auth.auth(("admin",))
        with self.assertRaises(AuthorizationError) as raised:
            run(dependency(token=token(realm_access={"roles": ["expert", "secret-role"]})))
        self.assertNotIn("roles", raised.exception.extra)
        self.assertNotIn("secret-role", str(raised.exception.extra))


class RevocationTest(_AuthTestCase):
    def setUp(self):
        super().setUp()
        config.settings["AUTH_INTROSPECT"] = "privileged"
        self.introspect = mock.patch.object(auth.kutils, "introspect_token").start()
        self.introspect.return_value = {"active": True}

    def test_role_gated_routes_ask_keycloak_once_per_token_window(self):
        dependency = auth.auth(("admin", "expert"))
        bearer = token(realm_access={"roles": ["expert"]})

        run(dependency(token=bearer))
        run(dependency(token=bearer))

        self.introspect.assert_called_once_with(bearer)

    def test_open_routes_stay_local(self):
        run(auth.auth()(token=token()))
        self.introspect.assert_not_called()

    def test_all_mode_checks_open_routes_too(self):
        config.settings["AUTH_INTROSPECT"] = "all"
        run(auth.auth()(token=token()))
        self.introspect.assert_called_once()

    def test_off_never_asks(self):
        config.settings["AUTH_INTROSPECT"] = "off"
        run(auth.auth(("expert",))(token=token(realm_access={"roles": ["expert"]})))
        self.introspect.assert_not_called()

    def test_a_revoked_token_is_refused_and_remembered(self):
        self.introspect.side_effect = AuthenticationError(detail="Token is invalid or expired")
        dependency = auth.auth(("expert",))
        bearer = token(realm_access={"roles": ["expert"]})

        for _ in range(2):
            with self.assertRaises(AuthenticationError):
                run(dependency(token=bearer))
        self.introspect.assert_called_once()

    def test_keycloak_down_is_a_503_not_a_bad_token(self):
        self.introspect.side_effect = RuntimeError("connection refused")
        with self.assertRaises(ServiceUnavailableError):
            run(auth.auth(("expert",))(token=token(realm_access={"roles": ["expert"]})))

    def test_roles_are_checked_before_keycloak_is_asked(self):
        with self.assertRaises(AuthorizationError):
            run(auth.auth(("admin",))(token=token()))
        self.introspect.assert_not_called()


class IntrospectionCacheTest(unittest.TestCase):
    def test_bounded(self):
        cache = auth._IntrospectionCache()
        cache.MAX_ENTRIES = 50
        now = time.time()
        for i in range(500):
            cache.put(f"token-{i}", True, now, None)
        self.assertEqual(len(cache), 50)
        self.assertIsNone(cache.get("token-0", now))
        self.assertTrue(cache.get("token-499", now))

    def test_entries_expire_with_the_token_or_the_ttl(self):
        cache = auth._IntrospectionCache()
        now = time.time()
        cache.put("short", True, now, token_exp=now + 5)
        cache.put("long", True, now, token_exp=now + 3600)
        self.assertIsNone(cache.get("short", now + 6))
        self.assertTrue(cache.get("long", now + 6))
        self.assertIsNone(cache.get("long", now + cache.TTL + 1))

    def test_tokens_are_not_kept_in_clear(self):
        cache = auth._IntrospectionCache()
        cache.put("eyJ.secret.token", True, time.time(), None)
        self.assertNotIn("eyJ.secret.token", cache._entries)


if __name__ == "__main__":
    unittest.main()
