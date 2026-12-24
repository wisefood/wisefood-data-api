"""
DC-2: POST /system/mtm gives a trusted service a token for ITSELF, and only
inside the cluster.

History: the route first ignored the credentials it was sent and handed this
API's service-account token to anyone; then (ebb07dc) it checked the caller's
own secret but still handed back this API's token. That client holds the realm
`admin` role in Keycloak's master realm, so a leaked FoodChat or FoodScholar
secret became super-admin of the identity provider. Now the token returned is
the one Keycloak issued to the caller, and this API's own client is never asked
for one.

Keycloak is stubbed at its seams: `keycloak.KeycloakOpenID` is the caller's own
client, `kutils.KEYCLOAK_OPENID_CLIENT` is this API's.

Run with:  PYTHONPATH=src python -m pytest tests/test_mtm_login.py
"""

import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from keycloak import (
    KeycloakAuthenticationError,
    KeycloakConnectionError,
    KeycloakPostError,
)

import kutils
from exceptions import AuthenticationError
from main import config
from routers import core, generic

CALLER_TOKEN = {
    "access_token": "foodscholar-own-token",
    "expires_in": 300,
    "refresh_expires_in": 0,
    "token_type": "Bearer",
    "scope": "profile email",
    "not-before-policy": 0,
}


class _MtmTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = dict(config.settings)
        self.addCleanup(self._restore)
        config.settings["MTM_TRUSTED_CLIENTS"] = ["foodchat", "foodscholar", "recipewrangler"]

        caller = mock.patch("keycloak.KeycloakOpenID")
        api = mock.patch.object(kutils, "KEYCLOAK_OPENID_CLIENT")
        self.caller_cls = caller.start()
        self.api_client = api.start()
        self.caller_cls.return_value.token.return_value = dict(CALLER_TOKEN)
        self.addCleanup(mock.patch.stopall)

    def _restore(self):
        config.settings.clear()
        config.settings.update(self._saved)


class GetClientTokenTest(_MtmTestCase):
    def test_untrusted_client_is_refused_without_asking_keycloak(self):
        with self.assertRaises(AuthenticationError):
            kutils.get_client_token(client_id="anything", client_secret="anything")
        self.caller_cls.assert_not_called()
        self.api_client.assert_not_called()

    def test_wisefood_api_is_not_trusted_by_default(self):
        self.assertNotIn("wisefood-api", self._saved["MTM_TRUSTED_CLIENTS"])

    def test_trusted_client_with_a_bad_secret_gets_nothing(self):
        for error in (
            KeycloakAuthenticationError(error_message="invalid_client", response_code=401),
            KeycloakPostError(error_message="unauthorized_client", response_code=400),
        ):
            with self.subTest(response_code=error.response_code):
                self.caller_cls.return_value.token.side_effect = error
                with self.assertRaises(AuthenticationError):
                    kutils.get_client_token(client_id="foodchat", client_secret="wrong")
        self.api_client.assert_not_called()

    def test_keycloak_being_down_is_not_reported_as_bad_credentials(self):
        self.caller_cls.return_value.token.side_effect = KeycloakConnectionError("down")
        with self.assertRaises(Exception) as raised:
            kutils.get_client_token(client_id="foodchat", client_secret="right")
        self.assertNotIsInstance(raised.exception, AuthenticationError)

    def test_the_caller_gets_its_own_token_and_this_apis_client_is_never_asked(self):
        token = kutils.get_client_token(client_id="foodscholar", client_secret="right")

        self.assertEqual(
            token,
            {
                "access_token": "foodscholar-own-token",
                "expires_in": 300,
                "token_type": "Bearer",
                "scope": "profile email",
            },
        )
        kwargs = self.caller_cls.call_args.kwargs
        self.assertEqual(kwargs["client_id"], "foodscholar")
        self.assertEqual(kwargs["client_secret_key"], "right")
        self.caller_cls.return_value.token.assert_called_once_with(
            grant_type="client_credentials"
        )
        self.api_client.assert_not_called()

    def test_refresh_and_id_tokens_are_never_passed_on(self):
        self.caller_cls.return_value.token.return_value = {
            **CALLER_TOKEN, "refresh_token": "r", "id_token": "i",
        }
        token = kutils.get_client_token(client_id="foodscholar", client_secret="right")
        self.assertNotIn("refresh_token", token)
        self.assertNotIn("id_token", token)


class MtmRouteTest(_MtmTestCase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        generic.install_error_handler(app)
        app.include_router(core.router)
        self.client = TestClient(app)
        self.body = {"client_id": "foodscholar", "client_secret": "right"}

    def test_in_cluster_call_works_like_the_sdk_expects(self):
        response = self.client.post("/api/v1/system/mtm", json=self.body)
        self.assertEqual(response.status_code, 200, response.text)
        # wisefood.Client reads result.access_token and result.expires_in
        result = response.json()["result"]
        self.assertEqual(result["access_token"], "foodscholar-own-token")
        self.assertEqual(result["expires_in"], 300)

    def test_through_the_ingress_it_is_refused_before_keycloak_is_asked(self):
        for header in ("X-Forwarded-For", "X-Real-IP", "X-Forwarded-Host", "Forwarded"):
            with self.subTest(header=header):
                response = self.client.post(
                    "/api/v1/system/mtm", json=self.body, headers={header: "203.0.113.9"}
                )
                self.assertEqual(response.status_code, 403)
        self.caller_cls.assert_not_called()

    def test_internal_only_can_be_relaxed(self):
        config.settings["MTM_INTERNAL_ONLY"] = False
        response = self.client.post(
            "/api/v1/system/mtm", json=self.body, headers={"X-Forwarded-For": "203.0.113.9"}
        )
        self.assertEqual(response.status_code, 200)

    def test_disabled_route_is_absent(self):
        config.settings["MTM_ENABLED"] = False
        response = self.client.post("/api/v1/system/mtm", json=self.body)
        self.assertEqual(response.status_code, 404)
        self.caller_cls.assert_not_called()

    def test_password_login_stays_public_unless_restricted(self):
        with mock.patch.object(kutils, "get_token", return_value={"access_token": "t"}):
            headers = {"X-Forwarded-For": "203.0.113.9"}
            body = {"username": "u", "password": "p"}
            self.assertEqual(
                self.client.post("/api/v1/system/login", json=body, headers=headers).status_code, 200
            )
            config.settings["LOGIN_INTERNAL_ONLY"] = True
            self.assertEqual(
                self.client.post("/api/v1/system/login", json=body, headers=headers).status_code, 403
            )
            self.assertEqual(self.client.post("/api/v1/system/login", json=body).status_code, 200)


if __name__ == "__main__":
    unittest.main()
