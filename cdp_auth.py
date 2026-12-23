"""CDP request signing for the x402 facilitator, without the cdp-sdk package.

Importing any part of cdp-sdk loads its whole client (web3, eth-account, about
1,300 modules, some 80 MB resident) and this service only needs a short-lived
JWT per facilitator call. The claims and header follow cdp-sdk 1.48.1
`cdp.auth.utils.jwt.generate_jwt`.
"""

from __future__ import annotations

import base64
import binascii
import secrets
import time
from collections.abc import Callable
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

JWT_TTL_SECONDS = 120
CORRELATION_CONTEXT = "sdk_language=python,source=x402,source_version=2.0.0"


def _private_key(secret: str):
    """A PEM EC key or a base64 Ed25519 key (32-byte seed + 32-byte public)."""
    secret = secret.replace("\\n", "\n")
    try:
        key = serialization.load_pem_private_key(secret.encode(), password=None)
        if isinstance(key, ec.EllipticCurvePrivateKey):
            return key, "ES256"
    except ValueError:
        pass
    try:
        raw = base64.b64decode(secret)
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) == 64:
        return ed25519.Ed25519PrivateKey.from_private_bytes(raw[:32]), "EdDSA"
    # Never include the value: this message can reach the logs.
    raise ValueError("CDP key must be a PEM EC key or a base64 Ed25519 key")


def bearer_token(key_id: str, secret: str, method: str, url: str) -> str:
    """A JWT bound to one method and one URL."""
    key, algorithm = _private_key(secret)
    parts = urlsplit(url)
    now = int(time.time())
    claims = {
        "sub": key_id,
        "iss": "cdp",
        "aud": None,
        "nbf": now,
        "exp": now + JWT_TTL_SECONDS,
        "uris": [f"{method} {parts.netloc}{parts.path}"],
    }
    nonce = "".join(secrets.choice("0123456789") for _ in range(16))
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": key_id, "nonce": nonce})


def create_auth_headers(
    key_id: str, secret: str, facilitator_url: str
) -> Callable[[], dict[str, dict[str, str]]]:
    """Headers for each facilitator endpoint, freshly signed on every call."""
    base = facilitator_url.rstrip("/")

    def signed(method: str, endpoint: str) -> dict[str, str]:
        token = bearer_token(key_id, secret, method, f"{base}/{endpoint}")
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Correlation-Context": CORRELATION_CONTEXT,
        }

    def create() -> dict[str, dict[str, str]]:
        return {
            "verify": signed("POST", "verify"),
            "settle": signed("POST", "settle"),
            "supported": signed("GET", "supported"),
            "list": {"Correlation-Context": CORRELATION_CONTEXT},
        }

    return create
