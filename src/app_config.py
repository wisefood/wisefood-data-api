"""
Settings of the data catalog, read once from the environment.

Kept apart from ``main`` so the rules can be tested without starting the
service (``main`` loads the embedding model and connects to Elasticsearch at
import time).

Two rules govern what is read here:

- A credential has no built-in fallback. ``KEYCLOAK_CLIENT_SECRET`` and
  ``MINIO_ROOT_PASSWORD`` used to default to ``"secret"`` and ``"minioadmin"``,
  so a deployment with a missing Secret reference started anyway and talked to
  the identity provider and the object store with a well-known password. It
  now refuses to start instead. ``ALLOW_INSECURE_DEFAULTS=true`` brings the
  fallbacks back for a laptop, never for a cluster.
- Anything that widens what the public can see or do is off unless switched
  on: API docs, the debug reloader, cross-origin callers.
"""

from __future__ import annotations

import os
from typing import Dict, List, Optional


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _csv(name: str, default: str) -> List[str]:
    raw = os.getenv(name)
    if raw is None:
        raw = default
    return [item.strip() for item in raw.split(",") if item.strip()]


def _role_map(name: str, default: str) -> Dict[str, List[str]]:
    """
    ``client:role[+role],client:role`` → ``{client: [roles]}``.

    Used for SERVICE_CLIENT_ROLES, e.g. ``foodscholar:pipeline``.
    """
    mapping: Dict[str, List[str]] = {}
    for item in _csv(name, default):
        client, _, roles = item.partition(":")
        client = client.strip()
        role_list = [r.strip().lower() for r in roles.split("+") if r.strip()]
        if client and role_list:
            mapping.setdefault(client, []).extend(role_list)
    return mapping


class InsecureConfigurationError(RuntimeError):
    """Raised at start-up when a required credential is missing."""


# Credentials that must be supplied by the deployment. The value is the old
# fallback, kept only for ALLOW_INSECURE_DEFAULTS (local development).
_REQUIRED_SECRETS = {
    "KEYCLOAK_CLIENT_SECRET": "secret",
    "MINIO_ROOT_PASSWORD": "minioadmin",
}


class Config:
    def __init__(self):
        self.settings: Dict[str, object] = {}

    def _secret(self, name: str) -> Optional[str]:
        value = os.getenv(name)
        if value:
            return value
        if self.settings.get("ALLOW_INSECURE_DEFAULTS"):
            return _REQUIRED_SECRETS[name]
        raise InsecureConfigurationError(
            f"{name} is not set. The data catalog no longer starts with a "
            f"built-in default for it; set it from the deployment's Secret "
            f"(or ALLOW_INSECURE_DEFAULTS=true on a development machine)."
        )

    def setup(self):
        s = self.settings
        s["ALLOW_INSECURE_DEFAULTS"] = _flag("ALLOW_INSECURE_DEFAULTS", False)

        s["HOST"] = os.getenv("HOST", "127.0.0.1")
        s["PORT"] = int(os.getenv("PORT", 8000))
        # Off by default: DEBUG turns on uvicorn's reloader and SQL echo.
        s["DEBUG"] = _flag("DEBUG", False)
        s["CONTEXT_PATH"] = os.getenv("CONTEXT_PATH", "")
        s["APP_EXT_DOMAIN"] = os.getenv("APP_EXT_DOMAIN", "http://wisefood.gr")

        # /docs, /redoc and /openapi.json. The schema describes every route,
        # parameter and internal model; it is for developers, not the public.
        s["API_DOCS_ENABLED"] = _flag("API_DOCS_ENABLED", False)
        # Browser origins allowed to call this API cross-origin. The UI is
        # served from the same host as /dc, so it needs none of these.
        s["CORS_ORIGINS"] = _csv("CORS_ORIGINS", "https://wisefood.gr")

        s["ELASTIC_HOST"] = os.getenv("ELASTIC_HOST", "http://elasticsearch:9200")
        s["ES_DIM"] = int(os.getenv("ES_DIM", 384))
        s["EMBEDDING_MODEL"] = os.getenv(
            "EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"
        )

        s["MINIO_ENDPOINT"] = os.getenv("MINIO_ENDPOINT", "http://minio:9000")
        s["MINIO_ROOT"] = os.getenv("MINIO_ROOT", "root")
        s["MINIO_ROOT_PASSWORD"] = self._secret("MINIO_ROOT_PASSWORD")
        s["MINIO_EXT_URL_CONSOLE"] = os.getenv(
            "MINIO_EXT_URL_CONSOLE", "https://s3.wisefood.gr/console"
        )
        s["MINIO_EXT_URL_API"] = os.getenv("MINIO_EXT_URL_API", "https://s3.wisefood.gr")
        s["MINIO_BUCKET"] = os.getenv("MINIO_BUCKET", "catalog")
        s["MINIO_PRESIGNED_URL_EXPIRY_SECONDS"] = int(
            os.getenv("MINIO_PRESIGNED_URL_EXPIRY_SECONDS", 3600)
        )

        s["KEYCLOAK_URL"] = os.getenv("KEYCLOAK_URL", "http://keycloak:8080")
        s["KEYCLOAK_EXT_URL"] = os.getenv("KEYCLOAK_EXT_URL", "https://auth.wisefood.gr")
        s["KEYCLOAK_ISSUER_URL"] = os.getenv(
            "KEYCLOAK_ISSUER_URL", "https://auth.wisefood.gr/realms/master"
        )
        s["KEYCLOAK_REALM"] = os.getenv("KEYCLOAK_REALM", "master")
        s["KEYCLOAK_CLIENT_ID"] = os.getenv("KEYCLOAK_CLIENT_ID", "wisefood-api")
        s["KEYCLOAK_CLIENT_SECRET"] = self._secret("KEYCLOAK_CLIENT_SECRET")

        # --- Which tokens are accepted -----------------------------------
        # `aud` must name one of these. `account` is on nearly every token of
        # the realm, which is why the next setting exists; `wisefood-api` is
        # what the wisefood-api-scope audience mapper adds. Narrow this to
        # `wisefood-api` once a UI token is confirmed to carry it. `*` turns
        # the check off (an escape hatch, not a setting to run with).
        s["KEYCLOAK_AUDIENCES"] = _csv(
            "KEYCLOAK_AUDIENCES", "wisefood-api,account,master-realm"
        )
        # `azp` (the client the token was issued to) must be one of these.
        # Tokens minted for admin-cli, security-admin-console, minio or any
        # other client of the realm are refused. `*` turns the check off.
        s["KEYCLOAK_ALLOWED_CLIENTS"] = _csv(
            "KEYCLOAK_ALLOWED_CLIENTS",
            "wisefood-ui,wisefood-api,foodchat,foodscholar,recipewrangler",
        )
        # Catalog roles a platform service's own service account holds here,
        # on top of its token's roles. A stop-gap until Keycloak carries them
        # as `wisefood-api` client roles: FoodScholar's guideline pipeline
        # used to borrow wisefood-api's (master admin) token for its writes;
        # `pipeline` is the narrow role those routes now accept instead.
        s["SERVICE_CLIENT_ROLES"] = _role_map("SERVICE_CLIENT_ROLES", "foodscholar:pipeline")
        # Revocation. `privileged` asks Keycloak whether the token is still
        # active on every role-gated route (writes and admin reads), cached
        # for 30 s per token; `all` does it on every route; `off` never does.
        s["AUTH_INTROSPECT"] = (os.getenv("AUTH_INTROSPECT", "privileged") or "").strip().lower()

        # --- Machine-to-machine login (POST /system/mtm) -----------------
        s["MTM_ENABLED"] = _flag("MTM_ENABLED", True)
        # Refuse the route when the request came through the ingress (it
        # carries the forwarding headers the ingress sets). Platform
        # services reach this API in-cluster at http://data-catalog:8000.
        s["MTM_INTERNAL_ONLY"] = _flag("MTM_INTERNAL_ONLY", True)
        # Platform services that may log in through POST /system/mtm. Each one
        # must still prove its own client secret to Keycloak first, and gets
        # back a token for its own client — never this API's.
        s["MTM_TRUSTED_CLIENTS"] = _csv(
            "MTM_TRUSTED_CLIENTS", "foodchat,foodscholar,recipewrangler"
        )
        # POST /system/login (password grant through this API's client).
        # Public by default because external SDK users log in with it.
        s["LOGIN_INTERNAL_ONLY"] = _flag("LOGIN_INTERNAL_ONLY", False)

        # Bound on any single search; ES returns what it has when it expires.
        s["ELASTIC_SEARCH_TIMEOUT"] = os.getenv("ELASTIC_SEARCH_TIMEOUT", "10s")

        s["CACHE_ENABLED"] = _flag("CACHE_ENABLED", False)
        s["REDIS_HOST"] = os.getenv("REDIS_HOST", "redis")
        s["REDIS_PORT"] = int(os.getenv("REDIS_PORT", 6379))
        # Allow separating cache vs queue keyspaces if desired
        s["REDIS_DB"] = int(os.getenv("REDIS_DB", 1))
        s["REDIS_QUEUE_DB"] = int(os.getenv("REDIS_QUEUE_DB", 2))


def docs_routes(settings) -> Dict[str, Optional[str]]:
    """
    FastAPI's /docs, /redoc and /openapi.json, only where API_DOCS_ENABLED is set.

    The schema lists every route and model of the service; on the public host
    it was 150 KB of internals for anyone who asked.
    """
    if settings.get("API_DOCS_ENABLED"):
        return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}
