import base64
import subprocess
import sys
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

import cdp_auth

URL = "https://api.cdp.coinbase.com/platform/v2/x402"
RAW = serialization.Encoding.Raw, serialization.PublicFormat.Raw


def ed_key():
    key = ed25519.Ed25519PrivateKey.generate()
    public = key.public_key()
    return base64.b64encode(key.private_bytes_raw() + public.public_bytes(*RAW)).decode(), public


def ec_key():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


@pytest.mark.parametrize("make,algorithm", [(ed_key, "EdDSA"), (ec_key, "ES256")])
def test_each_endpoint_gets_its_own_signed_token(make, algorithm):
    secret, public = make()
    headers = cdp_auth.create_auth_headers("key-id", secret, URL)()
    for name, method in (("verify", "POST"), ("settle", "POST"), ("supported", "GET")):
        token = headers[name]["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, public, algorithms=[algorithm])
        assert claims["uris"] == [f"{method} api.cdp.coinbase.com/platform/v2/x402/{name}"]
        assert claims["sub"] == "key-id" and claims["iss"] == "cdp"
        assert claims["exp"] - claims["nbf"] == 120
        head = jwt.get_unverified_header(token)
        assert head["kid"] == "key-id" and head["alg"] == algorithm and len(head["nonce"]) == 16
    assert "Authorization" not in headers["list"]


def test_escaped_newlines_in_the_env_value_are_accepted():
    secret, public = ec_key()
    token = cdp_auth.bearer_token("k", secret.replace("\n", "\\n"), "GET", URL)
    jwt.decode(token, public, algorithms=["ES256"])


def test_a_bad_key_is_refused_without_echoing_it():
    with pytest.raises(ValueError) as error:
        cdp_auth.bearer_token("k", "not-a-real-key", "GET", URL)
    assert "not-a-real-key" not in str(error.value)


def test_the_payment_module_does_not_load_cdp_sdk():
    code = "import sys, x402_solana, cdp_auth; sys.exit(any(m == 'cdp' or m == 'web3' for m in sys.modules))"
    root = Path(__file__).resolve().parents[1]
    assert subprocess.run([sys.executable, "-c", code], cwd=root).returncode == 0
