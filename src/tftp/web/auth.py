"""Staff sign-in: Log In with Telegram (OpenID Connect, authorization code + PKCE).

Flow: /auth/start sends the browser to oauth.telegram.org with a random state, a PKCE
challenge and a nonce (kept in a short-lived signed cookie). Telegram redirects back to
/auth/callback with a code; the server exchanges it (with the client secret) for an ID
token, verifies the token's signature against Telegram's published keys plus issuer,
audience, expiry and nonce, and only then looks the person up in `dashboard_users`.

Nobody gets in unless Matt added them (or they are a configured admin ID).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx
import jwt
import psycopg

from tftp.config import Settings

ISSUER = "https://oauth.telegram.org"
AUTH_URL = f"{ISSUER}/auth"
TOKEN_URL = f"{ISSUER}/token"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
ALGORITHMS = ["RS256", "ES256", "EdDSA", "ES256K"]
SCOPE = "openid profile"


class AuthError(Exception):
    """Sign-in failed. The message is safe to log, never shown with secrets."""


@dataclass(frozen=True)
class Pending:
    """What /auth/start remembers (in a signed cookie) until the callback."""

    state: str
    verifier: str
    nonce: str

    @classmethod
    def new(cls) -> Pending:
        return cls(secrets.token_urlsafe(32), secrets.token_urlsafe(64), secrets.token_urlsafe(32))

    @property
    def challenge(self) -> str:
        digest = hashlib.sha256(self.verifier.encode()).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class SigningKeys(Protocol):
    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK: ...


class TelegramJwks:
    """Telegram's published signing keys, fetched with httpx and cached.

    Not jwt.PyJWKClient: it reads with urllib, which can't handle the gzip-compressed
    reply oauth.telegram.org sometimes sends (15 Dec 2026 sign-in failures).
    """

    def __init__(self, url: str = JWKS_URL, lifespan: int = 3600, min_refresh: int = 60) -> None:
        self.url = url
        self.lifespan = lifespan
        self.min_refresh = min_refresh
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched = 0.0
        self._lock = threading.Lock()

    def _fetch(self) -> None:
        try:
            resp = httpx.get(self.url, timeout=10, headers={"Accept": "application/json"})
            resp.raise_for_status()
            body = resp.content  # httpx already undoes Content-Encoding: gzip
            if body[:2] == b"\x1f\x8b":  # compressed without saying so
                body = gzip.decompress(body)
            keyset = jwt.PyJWKSet.from_dict(json.loads(body))
        except (httpx.HTTPError, OSError, ValueError, jwt.PyJWTError) as exc:
            raise AuthError(f"couldn't load Telegram's signing keys: {type(exc).__name__}") from exc
        self._keys = {k.key_id: k for k in keyset.keys if k.key_id}
        self._fetched = time.monotonic()

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            raise AuthError(f"ID token rejected: {type(exc).__name__}") from exc
        with self._lock:
            age = time.monotonic() - self._fetched
            stale = not self._keys or age > self.lifespan
            unknown = kid not in self._keys and age > self.min_refresh
            if stale or unknown:
                self._fetch()
            key = self._keys.get(kid) if kid else None
            if key is None and not kid and len(self._keys) == 1:
                key = next(iter(self._keys.values()))
        if key is None:
            raise AuthError("ID token signed with an unknown key")
        return key


class OidcClient(Protocol):
    def authorize_url(self, pending: Pending, redirect_uri: str) -> str: ...

    def exchange(self, code: str, pending: Pending, redirect_uri: str) -> dict[str, Any]: ...


class TelegramOidc:
    def __init__(self, settings: Settings, jwks: SigningKeys | None = None) -> None:
        if not settings.telegram_login_client_id or not settings.telegram_login_client_secret:
            raise AuthError("Telegram login is not configured")
        self.client_id = settings.telegram_login_client_id
        self._secret = settings.telegram_login_client_secret
        self._jwks = jwks or TelegramJwks()

    def authorize_url(self, pending: Pending, redirect_uri: str) -> str:
        query = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": pending.state,
            "nonce": pending.nonce,
            "code_challenge": pending.challenge,
            "code_challenge_method": "S256",
        }
        return f"{AUTH_URL}?{urlencode(query)}"

    def exchange(self, code: str, pending: Pending, redirect_uri: str) -> dict[str, Any]:
        basic = base64.b64encode(
            f"{self.client_id}:{self._secret.get_secret_value()}".encode()
        ).decode()
        try:
            resp = httpx.post(
                TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": self.client_id,
                    "code_verifier": pending.verifier,
                },
                headers={"Authorization": f"Basic {basic}"},
                timeout=15,
            )
        except httpx.HTTPError as exc:
            raise AuthError(f"token request failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise AuthError(f"token request returned HTTP {resp.status_code}")
        id_token = resp.json().get("id_token")
        if not isinstance(id_token, str):
            raise AuthError("token response had no id_token")
        return self.verify(id_token, pending.nonce)

    def verify(self, id_token: str, nonce: str) -> dict[str, Any]:
        try:
            key = self._jwks.get_signing_key_from_jwt(id_token)
            claims = jwt.decode(
                id_token,
                key,
                algorithms=ALGORITHMS,
                audience=self.client_id,
                issuer=ISSUER,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                leeway=30,
            )
        except jwt.PyJWTError as exc:
            raise AuthError(f"ID token rejected: {type(exc).__name__}") from exc
        if "nonce" in claims and not secrets.compare_digest(str(claims["nonce"]), nonce):
            raise AuthError("ID token nonce mismatch")
        return claims


@dataclass(frozen=True)
class Identity:
    telegram_user_id: str
    username: str | None
    name: str | None


def identity(claims: dict[str, Any]) -> Identity:
    """The numeric Telegram user ID (profile scope's `id`), username and name."""
    raw = claims.get("id", claims.get("sub"))
    uid = str(raw) if raw is not None else ""
    if not uid.isdigit():
        raise AuthError("ID token has no numeric Telegram user ID")
    username = claims.get("preferred_username")
    return Identity(uid, str(username) if username else None, claims.get("name"))


def audit(conn: psycopg.Connection, actor: str, action: str, **detail: Any) -> None:
    conn.execute(
        "INSERT INTO dashboard_audit (actor, action, detail) VALUES (%s, %s, %s::jsonb)",
        (actor, action, json.dumps(detail, default=str)),
    )


def sign_in(conn: psycopg.Connection, settings: Settings, who: Identity) -> dict[str, Any]:
    """Find (or bind) the dashboard user for a verified Telegram identity."""
    label = f"@{who.username}" if who.username else who.telegram_user_id
    row = conn.execute(
        "SELECT * FROM dashboard_users WHERE telegram_user_id = %s", (who.telegram_user_id,)
    ).fetchone()
    if row is None and who.telegram_user_id in settings.dashboard_admin_ids():
        row = conn.execute(
            """
            INSERT INTO dashboard_users (telegram_user_id, telegram_username, role, added_by)
            VALUES (%s, %s, 'admin', 'configured admin ID') RETURNING *
            """,
            (who.telegram_user_id, who.username),
        ).fetchone()
    if row is None and who.username:
        row = conn.execute(
            """
            UPDATE dashboard_users SET telegram_user_id = %s
            WHERE telegram_user_id IS NULL AND lower(telegram_username) = lower(%s)
            RETURNING *
            """,
            (who.telegram_user_id, who.username),
        ).fetchone()
    if row is None or not row["active"]:
        audit(conn, label, "sign_in_refused", telegram_user_id=who.telegram_user_id)
        conn.commit()
        raise AuthError("not on the dashboard's list")
    # Configured admin IDs are always admins, even if someone demoted them.
    if who.telegram_user_id in settings.dashboard_admin_ids() and row["role"] != "admin":
        conn.execute("UPDATE dashboard_users SET role = 'admin' WHERE id = %s", (row["id"],))
    row = conn.execute(
        """
        UPDATE dashboard_users SET last_login_at = now(), display_name = %s,
            telegram_username = COALESCE(%s, telegram_username)
        WHERE id = %s RETURNING *
        """,
        (who.name, who.username, row["id"]),
    ).fetchone()
    audit(conn, label, "sign_in", user_id=row["id"])
    conn.commit()
    return row
