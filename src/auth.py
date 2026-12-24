# auth_fastapi.py
"""
Bearer-token authentication and role checks for every route.

Which tokens are accepted (all must hold):

- signed by the configured realm (JWKS of KEYCLOAK_REALM) and issued by it
  (``iss`` == KEYCLOAK_ISSUER_URL), not expired;
- an access token (``typ`` == ``Bearer``), not an ID token;
- ``aud`` names one of KEYCLOAK_AUDIENCES — required, not merely checked when
  present;
- ``azp``, the client the token was issued to, is one of
  KEYCLOAK_ALLOWED_CLIENTS. Before this, a token minted for any client of the
  realm (admin-cli, security-admin-console, minio, ...) was accepted, because
  nearly every token carries ``aud: account``.

Roles are realm roles plus this API's own client roles (see
``catalog_access.extract_roles``); client roles of other clients no longer
count.

Revocation: AUTH_INTROSPECT=privileged (the default) also asks Keycloak
whether the token is still active on every role-gated route, cached for a few
seconds per token. A deleted guest, a disabled editor or a logged-out session
stops being able to write at once instead of when the token expires.
"""
from __future__ import annotations

import asyncio
import hashlib
import threading
import time
import urllib.parse
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union, Callable

import httpx

import obs_context
from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from exceptions import (
    APIException,
    AuthenticationError,
    AuthorizationError,
    ServiceUnavailableError,
)

# Prefer extracting settings to avoid circular imports:
from main import config
import kutils
from catalog_access import extract_roles

# ---------------- Security scheme (shown in Swagger) ----------------
security_scheme_name = "BearerAuth"
bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name=security_scheme_name,
    description="An OAuth2 token issued by the WiseFood IDP.",
)
security_doc = security_scheme_name

# ---------------- HTTP client (pooled) ----------------
_http: httpx.AsyncClient | None = None


def http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=5.0)
    return _http


# ---------------- JWKS cache with retry on unknown kid ----------------
_JWKS: Dict[str, Any] | None = None
_JWKS_TS: float = 0.0
_JWKS_TTL = 600  # seconds


def _jwks_url() -> str:
    return f"{config.settings['KEYCLOAK_URL']}/realms/{config.settings['KEYCLOAK_REALM']}/protocol/openid-connect/certs"


async def _get_jwks(force: bool = False) -> Dict[str, Any]:
    global _JWKS, _JWKS_TS
    now = time.time()
    if not force and _JWKS and (now - _JWKS_TS < _JWKS_TTL):
        return _JWKS
    resp = await http().get(_jwks_url())
    resp.raise_for_status()
    _JWKS = resp.json()
    _JWKS_TS = now
    return _JWKS


# ---------------- Token extraction ----------------
def _extract_bearer_from_header(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthenticationError(detail="Authorization header is missing or malformed")
    return parts[1].strip()


def _get_token_from_request(
    request: Request,
    authorization: Optional[str],
    credentials: Optional[HTTPAuthorizationCredentials],
) -> str:
    token = None
    if credentials and credentials.scheme.lower() == "bearer":
        token = credentials.credentials
    if token is None and authorization:
        token = _extract_bearer_from_header(authorization)
    if not token:
        raise AuthenticationError(detail="Bearer token is missing")
    return urllib.parse.unquote(token).strip()


def get_current_token(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> str:
    return _get_token_from_request(
        request, authorization, credentials
    )


# ---------------- Token acceptance rules ----------------
def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def _check_claims(claims: Dict[str, Any]) -> None:
    """The checks python-jose does not make (or makes only when a claim exists)."""
    if claims.get("typ") != "Bearer":
        raise AuthenticationError(detail="Bearer token could not be verified")

    accepted_audiences = set(config.settings.get("KEYCLOAK_AUDIENCES") or [])
    if "*" not in accepted_audiences:
        token_audiences = set(_as_list(claims.get("aud")))
        # python-jose skips the audience check entirely when `aud` is absent.
        if not token_audiences or not (token_audiences & accepted_audiences):
            raise AuthenticationError(detail="Bearer token could not be verified")

    allowed_clients = list(config.settings.get("KEYCLOAK_ALLOWED_CLIENTS") or [])
    if allowed_clients and "*" not in allowed_clients:
        if claims.get("azp") not in allowed_clients:
            raise AuthenticationError(detail="Bearer token could not be verified")


# ---------------- Local JWT verify (with retry on unknown kid) ----------------
async def api_verify_token(token: str) -> Dict[str, Any]:
    issuer = config.settings["KEYCLOAK_ISSUER_URL"]

    try:
        jwks = await _get_jwks()
        unverified_header = jwt.get_unverified_header(token)

        def pick_key(jwks_data: Dict[str, Any]) -> Optional[Dict[str, str]]:
            for key in jwks_data.get("keys", []):
                if key.get("kid") == unverified_header.get("kid"):
                    return {
                        "kty": key["kty"],
                        "kid": key["kid"],
                        "use": key["use"],
                        "n": key["n"],
                        "e": key["e"],
                    }
            return None

        rsa_key = pick_key(jwks)
        # Retry once if unknown kid (rotation)
        if not rsa_key:
            jwks = await _get_jwks(force=True)
            rsa_key = pick_key(jwks)
        if not rsa_key:
            raise AuthenticationError(detail="Signing key not found for provided token")

        try:
            claims = jwt.decode(
                token,
                rsa_key,
                algorithms=["RS256"],
                issuer=issuer,
                # Checked by _check_claims, which also requires `aud` to exist.
                options={"verify_aud": False},
            )
        except JWTError as e:
            raise AuthenticationError(
                detail="Bearer token could not be verified"
            ) from e

        _check_claims(claims)
        return claims

    except AuthenticationError:
        raise
    except httpx.HTTPError as e:
        raise APIException(
            status_code=502,
            detail="Failed to fetch JWKS from identity provider",
            code="upstream/bad_gateway",
            extra={"title": "BadGatewayError"},
        ) from e
    except JWTError as e:
        raise AuthenticationError(detail="Error decoding token") from e
    except Exception as e:
        raise APIException(
            status_code=500,
            detail="Internal server error during token verification",
            code="server/internal",
            extra={"title": "InternalError"},
        ) from e


# ---------------- Roles / permissions ----------------
def _parse_permissions(perms: Optional[Union[str, Iterable[str]]]) -> List[str]:
    if perms is None:
        return []
    if isinstance(perms, str):
        return [p.strip().lower() for p in perms.split(",") if p.strip()]
    return [str(p).strip().lower() for p in perms if str(p).strip()]


def _extract_roles(payload: Dict[str, Any]) -> List[str]:
    """Realm roles + this API's client roles + service-account grants."""
    return sorted(extract_roles(payload))


def _check_permissions(user_roles: List[str], required: List[str], match: str) -> bool:
    if not required:
        return True
    return (
        all(r in user_roles for r in required)
        if match == "all"
        else any(r in user_roles for r in required)
    )


# ---------------- Introspection cache (short TTL, bounded) ----------------
class _IntrospectionCache:
    """
    Token -> (expires_at, active), keyed by a hash of the token.

    Bounded: the oldest entries go first once MAX_ENTRIES is reached, so a
    stream of distinct tokens cannot grow the process. An entry never outlives
    the token's own `exp`.
    """

    MAX_ENTRIES = 10_000
    TTL = 30.0  # seconds

    def __init__(self) -> None:
        self._entries: "OrderedDict[str, Tuple[float, bool]]" = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def get(self, token: str, now: float) -> Optional[bool]:
        k = self.key(token)
        with self._lock:
            hit = self._entries.get(k)
            if hit is None:
                return None
            if now >= hit[0]:
                del self._entries[k]
                return None
            return hit[1]

    def put(self, token: str, active: bool, now: float, token_exp: Optional[float]) -> None:
        expires_at = now + self.TTL
        if token_exp is not None:
            expires_at = min(expires_at, float(token_exp))
        k = self.key(token)
        with self._lock:
            self._entries[k] = (expires_at, active)
            self._entries.move_to_end(k)
            while len(self._entries) > self.MAX_ENTRIES:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


_INTROSPECT_CACHE = _IntrospectionCache()


async def _introspect_active(token: str, token_exp: Optional[float] = None) -> None:
    now = time.time()
    hit = _INTROSPECT_CACHE.get(token, now)
    if hit is True:
        return
    if hit is False:
        raise AuthenticationError(detail="Token is no longer active")

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, kutils.introspect_token, token)
    except AuthenticationError:
        _INTROSPECT_CACHE.put(token, False, now, token_exp)
        raise AuthenticationError(detail="Token is no longer active") from None
    except Exception as e:
        # Keycloak unreachable or misconfigured: say so, do not call the token
        # invalid (the caller would drop a good token) and do not let it in.
        raise ServiceUnavailableError(
            detail="Could not confirm the token with the identity provider"
        ) from e
    _INTROSPECT_CACHE.put(token, True, now, token_exp)


def _effective_mode(mode: Optional[str], required: List[str]) -> str:
    if mode:
        return mode.lower()
    policy = str(config.settings.get("AUTH_INTROSPECT") or "off").lower()
    if policy == "all":
        return "both"
    if policy == "privileged" and required:
        return "both"
    return "local"


# ---------------- Unified dependency ----------------
def auth(
    permissions: Optional[Union[str, Iterable[str]]] = None,
    *,
    match: str = "any",  # "any" or "all"
    mode: Optional[str] = None,  # "local" | "introspect" | "both"; None = AUTH_INTROSPECT
) -> Callable[..., Dict[str, Any]]:
    required = _parse_permissions(permissions)
    match = (match or "any").lower()

    async def dependency(
        token: str = Depends(get_current_token),
    ) -> Dict[str, Any]:
        effective = _effective_mode(mode, required)
        payload: Dict[str, Any] | None = None

        if effective in {"local", "both", "introspect"}:
            # Always verified locally first: introspection alone would accept
            # a token of another realm/client that Keycloak considers active.
            payload = await api_verify_token(token)

        if payload is None:
            raise AuthenticationError(detail="Unsupported auth mode")

        if required:
            roles = _extract_roles(payload)
            if not _check_permissions(roles, required, match):
                # The caller's roles are not echoed back.
                raise AuthorizationError(
                    detail="Insufficient permissions",
                    extra={"required": required, "match": match},
                )

        if effective in {"introspect", "both"}:
            await _introspect_active(token, payload.get("exp"))

        # Recorded for the rest of the request. This service verifies a JWT on
        # every call and then used it for authorization only — the identity was
        # discarded, which is why catalog reads and searches were invisible per
        # user. Set here, at the one place the token is actually verified, so a
        # route cannot report an identity that was never checked.
        obs_context.set_user_sub(str(payload.get("sub") or "") or None)
        return payload

    # Read by tests/test_route_authorization.py, which checks every write
    # route of every router declares the roles it needs.
    dependency.required_roles = tuple(required)
    return dependency


def optional_auth() -> Callable[..., Optional[Dict[str, Any]]]:
    """
    The verified claims when a valid bearer token is sent, otherwise None.

    For routes that answer everyone but tell signed-in staff more. A missing,
    malformed or invalid token is simply anonymous — never an error.
    """

    async def dependency(
        request: Request,
        authorization: Optional[str] = Header(None, alias="Authorization"),
    ) -> Optional[Dict[str, Any]]:
        try:
            token = _get_token_from_request(request, authorization, None)
            return await api_verify_token(token)
        except APIException:
            return None

    return dependency


def has_any_role(claims: Optional[Dict[str, Any]], roles: Iterable[str]) -> bool:
    return bool(claims) and bool(set(_extract_roles(claims)) & {r.lower() for r in roles})
