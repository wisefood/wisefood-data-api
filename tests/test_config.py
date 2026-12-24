"""
DC-7 (part): insecure fallbacks and safe defaults.

- A missing KEYCLOAK_CLIENT_SECRET or MINIO_ROOT_PASSWORD used to fall back to
  "secret" / "minioadmin", and DEBUG defaulted to true. The service now refuses
  to start without the secrets and runs without the debug reloader by default.
- CORS no longer ships http://localhost:3000 and https://dev.wisefood.gr.
- API docs are off unless switched on.

Run with:  PYTHONPATH=src python -m pytest tests/test_config.py
"""

import os
import unittest
from unittest import mock

from app_config import Config, InsecureConfigurationError

SECRETS = {"KEYCLOAK_CLIENT_SECRET": "kc", "MINIO_ROOT_PASSWORD": "minio"}


def _config(env):
    clean = {k: v for k, v in os.environ.items() if k not in (
        "ALLOW_INSECURE_DEFAULTS", "KEYCLOAK_CLIENT_SECRET", "MINIO_ROOT_PASSWORD",
        "DEBUG", "CORS_ORIGINS", "API_DOCS_ENABLED", "MTM_TRUSTED_CLIENTS",
        "SERVICE_CLIENT_ROLES", "AUTH_INTROSPECT", "KEYCLOAK_ALLOWED_CLIENTS",
    )}
    clean.update(env)
    with mock.patch.dict(os.environ, clean, clear=True):
        config = Config()
        config.setup()
        return config.settings


class ConfigTest(unittest.TestCase):
    def test_missing_secrets_stop_the_service(self):
        for missing in SECRETS:
            env = {k: v for k, v in SECRETS.items() if k != missing}
            with self.subTest(missing=missing):
                with self.assertRaises(InsecureConfigurationError) as raised:
                    _config(env)
                self.assertIn(missing, str(raised.exception))

    def test_the_old_fallbacks_only_on_request(self):
        settings = _config({"ALLOW_INSECURE_DEFAULTS": "true"})
        self.assertEqual(settings["KEYCLOAK_CLIENT_SECRET"], "secret")

    def test_safe_defaults(self):
        settings = _config(SECRETS)
        self.assertFalse(settings["DEBUG"])
        self.assertFalse(settings["API_DOCS_ENABLED"])
        self.assertEqual(settings["CORS_ORIGINS"], ["https://wisefood.gr"])
        self.assertEqual(settings["MTM_TRUSTED_CLIENTS"], ["foodchat", "foodscholar", "recipewrangler"])
        self.assertTrue(settings["MTM_INTERNAL_ONLY"])
        self.assertEqual(settings["AUTH_INTROSPECT"], "privileged")
        self.assertEqual(settings["SERVICE_CLIENT_ROLES"], {"foodscholar": ["pipeline"]})
        self.assertNotIn("admin-cli", settings["KEYCLOAK_ALLOWED_CLIENTS"])

    def test_settings_parse(self):
        settings = _config({
            **SECRETS,
            "CORS_ORIGINS": "http://localhost:3000, https://dev.example",
            "SERVICE_CLIENT_ROLES": "foodscholar:pipeline+reader,recipewrangler:importer",
            "DEBUG": "1",
        })
        self.assertEqual(settings["CORS_ORIGINS"], ["http://localhost:3000", "https://dev.example"])
        self.assertEqual(
            settings["SERVICE_CLIENT_ROLES"],
            {"foodscholar": ["pipeline", "reader"], "recipewrangler": ["importer"]},
        )
        self.assertTrue(settings["DEBUG"])


if __name__ == "__main__":
    unittest.main()
