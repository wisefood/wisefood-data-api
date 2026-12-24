"""
Shared test set-up.

`main` loads the embedding model and `backend.elastic` connects to
Elasticsearch at import time, so neither can be imported as-is here. This
installs, once for the whole session and before any test module is imported:

- a stand-in `main` module whose `config` is the real `app_config.Config`,
  built from a test environment (no secrets needed);
- the real `backend.elastic`, imported against a fake Elasticsearch client so
  its index bootstrap does nothing. Tests that need to see what is sent to
  Elasticsearch replace `ELASTIC_CLIENT._client` with a mock.

Routers and entities can then be imported and exercised without a cluster,
Keycloak, Redis or MinIO.
"""

import os
import sys
import types
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

os.environ.setdefault("ALLOW_INSECURE_DEFAULTS", "true")
os.environ.setdefault("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/master")


def _install_main_stub() -> None:
    if "main" in sys.modules:
        return
    from app_config import Config

    config = Config()
    config.setup()
    stub = types.ModuleType("main")
    stub.config = config
    sys.modules["main"] = stub


def _fake_elasticsearch(*args, **kwargs):
    client = mock.MagicMock(name="Elasticsearch")
    client.indices.exists.return_value = False
    return client


def _install_elastic() -> None:
    if "backend.elastic" in sys.modules:
        return
    with mock.patch("elasticsearch.Elasticsearch", _fake_elasticsearch):
        import backend.elastic  # noqa: F401


_install_main_stub()
_install_elastic()
