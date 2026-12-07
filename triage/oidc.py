"""Retrieve and cache an issuer's public signing keys over HTTPS."""

import os
import ssl
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import httpx
import jwt

CACHE_SECONDS = 300
REFRESH_BACKOFF_SECONDS = 5


class IdentityUnavailable(Exception):
    """The issuer's signing keys cannot currently be verified."""


def https_url(value, *, issuer=False):
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
        return bool(parts.scheme == "https" and parts.hostname and parts.username is None
                    and parts.password is None and not parts.fragment and (not issuer or not parts.query))
    except ValueError:
        return False


class IssuerKeys:
    def __init__(self, issuer):
        self.issuer = issuer
        self._lock = Lock()
        self._snapshot = (0, {})
        self._next_refresh = 0
        self._refresh_failed = False

    def _download(self):
        ca_file = os.getenv("TRIAGE_OIDC_CA_FILE")
        verify = ssl.create_default_context(cafile=ca_file) if ca_file else True
        with httpx.Client(timeout=5, follow_redirects=False, verify=verify) as client:
            config = client.get(self.issuer.rstrip("/") + "/.well-known/openid-configuration").raise_for_status().json()
            if not isinstance(config, dict) or config.get("issuer") != self.issuer or not https_url(config.get("jwks_uri")):
                raise ValueError("Invalid issuer metadata")
            document = client.get(config["jwks_uri"]).raise_for_status().json()
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise ValueError("Invalid signing key document")
        keys = {}
        for value in document["keys"]:
            if not isinstance(value, dict) or value.get("kty") != "RSA" or "d" in value:
                continue
            if value.get("alg", "RS256") != "RS256" or value.get("use") not in (None, "sig"):
                continue
            operations = value.get("key_ops")
            if operations is not None and (not isinstance(operations, list) or "verify" not in operations):
                continue
            kid = value.get("kid")
            if not isinstance(kid, str) or not kid:
                continue
            if kid in keys:
                raise ValueError("Ambiguous key identifier")
            key = jwt.PyJWK(value, algorithm="RS256")
            if key.key.key_size < 2048:
                continue
            keys[kid] = key
        if not keys:
            raise ValueError("No usable public signing keys")
        return keys

    def _cached(self, kid, now):
        expires, keys = self._snapshot
        return keys.get(kid) if now < expires else None

    def get_signing_key_from_jwt(self, token):
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
            raise jwt.InvalidTokenError("Unsupported token signing header")
        key = self._cached(kid, monotonic())
        if key:
            return key
        with self._lock:
            now = monotonic()
            key = self._cached(kid, now)
            if key:
                return key
            if now >= self._next_refresh:
                try:
                    keys = self._download()
                except (httpx.HTTPError, jwt.PyJWTError, OSError, TypeError, ValueError):
                    self._refresh_failed = True
                    self._next_refresh = monotonic() + REFRESH_BACKOFF_SECONDS
                else:
                    self._snapshot = (monotonic() + CACHE_SECONDS, keys)
                    self._refresh_failed = False
                    self._next_refresh = monotonic() + REFRESH_BACKOFF_SECONDS if kid not in keys else 0
            if self._refresh_failed:
                raise IdentityUnavailable("身份服务暂不可用，工作台会重试签名校验。")
            key = self._cached(kid, monotonic())
            if key:
                return key
        raise jwt.InvalidTokenError("No matching issuer key")
