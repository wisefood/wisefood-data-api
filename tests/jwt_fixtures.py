"""
Real RS256 tokens for the auth tests: a key generated per run, its JWKS, and
`token(**claims)` to mint one. Default claims are a UI user's access token.
"""

import asyncio
import base64
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt

from main import config

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
)


def _b64(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


_NUMBERS = _KEY.public_key().public_numbers()
JWKS = {
    "keys": [
        {"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256",
         "n": _b64(_NUMBERS.n), "e": _b64(_NUMBERS.e)}
    ]
}
ISSUER = config.settings["KEYCLOAK_ISSUER_URL"]


def token(**overrides):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "user-1",
        "typ": "Bearer",
        "azp": "wisefood-ui",
        "aud": ["account"],
        "iat": now,
        "exp": now + 300,
        "preferred_username": "someone@example.org",
        "realm_access": {"roles": ["default-roles-master"]},
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, _PEM, algorithm="RS256", headers={"kid": "k1"})


def run(coro):
    return asyncio.run(coro)
