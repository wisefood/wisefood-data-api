"""
POST /system/mtm only answers a trusted service that proves its own secret.

The route used to ignore the client_id and client_secret it was sent and hand
this API's service-account token (realm admin) to anyone. Keycloak is stubbed
at its seams: `keycloak.KeycloakOpenID` is the caller's own client, checked
with the caller's secret, and `kutils.KEYCLOAK_OPENID_CLIENT` is this API's.

Scope note: `main` connects to Elasticsearch at import time, so it is replaced
here by a stand-in that carries only the settings `kutils` reads.

Run with:  PYTHONPATH=src python -m pytest tests/test_mtm_login.py
"""

import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

_main = types.ModuleType("main")
_main.config = types.SimpleNamespace(
    settings={
        "KEYCLOAK_URL": "http://keycloak:8080",
        "KEYCLOAK_REALM": "master",
        "MTM_TRUSTED_CLIENTS": ["foodchat", "foodscholar"],
    }
)
sys.modules.setdefault("main", _main)

from keycloak import (  # noqa: E402
    KeycloakAuthenticationError,
    KeycloakConnectionError,
    KeycloakPostError,
)

import kutils  # noqa: E402
from exceptions import AuthenticationError  # noqa: E402

API_TOKEN = {"access_token": "api-service-account-token", "token_type": "Bearer"}


class MtmLoginTest(unittest.TestCase):
    def setUp(self):
        caller = mock.patch("keycloak.KeycloakOpenID")
        api = mock.patch.object(kutils, "KEYCLOAK_OPENID_CLIENT")
        self.caller_cls = caller.start()
        self.api = api.start().return_value
        self.api.token.return_value = API_TOKEN
        self.addCleanup(mock.patch.stopall)

    def test_untrusted_client_is_refused_without_asking_keycloak(self):
        with self.assertRaises(AuthenticationError):
            kutils.get_client_token(client_id="anything", client_secret="anything")

        self.caller_cls.assert_not_called()
        self.api.token.assert_not_called()

    def test_trusted_client_with_a_bad_secret_gets_nothing(self):
        for error in (
            KeycloakAuthenticationError(error_message="invalid_client", response_code=401),
            KeycloakPostError(error_message="unauthorized_client", response_code=400),
        ):
            with self.subTest(response_code=error.response_code):
                self.caller_cls.return_value.token.side_effect = error

                with self.assertRaises(AuthenticationError):
                    kutils.get_client_token(client_id="foodchat", client_secret="wrong")

                self.api.token.assert_not_called()

    def test_keycloak_being_down_is_not_reported_as_bad_credentials(self):
        self.caller_cls.return_value.token.side_effect = KeycloakConnectionError("down")

        with self.assertRaises(Exception) as raised:
            kutils.get_client_token(client_id="foodchat", client_secret="right")

        self.assertNotIsInstance(raised.exception, AuthenticationError)
        self.api.token.assert_not_called()

    def test_trusted_client_proves_its_own_secret_before_the_token_is_issued(self):
        token = kutils.get_client_token(client_id="foodscholar", client_secret="right")

        self.assertEqual(token, API_TOKEN)
        kwargs = self.caller_cls.call_args.kwargs
        self.assertEqual(kwargs["client_id"], "foodscholar")
        self.assertEqual(kwargs["client_secret_key"], "right")
        self.caller_cls.return_value.token.assert_called_once_with(
            grant_type="client_credentials"
        )


if __name__ == "__main__":
    unittest.main()
