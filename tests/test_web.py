"""Staff dashboard: Telegram sign-in, access control, read-only pages. No network."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from tests.helpers import settings_with
from tests.web_support import JASON, MATT, STRANGER, WEB_ENV, FakeOidc, csrf, sign_in
from tftp import db, overrides
from tftp.web import auth
from tftp.web.app import create_app


def test_needs_configuration(monkeypatch):
    s = settings_with(monkeypatch, dashboard_base_url="http://dash.example")
    with pytest.raises(RuntimeError, match="DASHBOARD_BASE_URL must be https"):
        create_app(s, oidc=FakeOidc())


def test_pages_need_sign_in(web):
    for path in ("/", "/sources", "/settings", "/keys", "/alerts", "/changes", "/people"):
        r = web.client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert web.client.get("/login").status_code == 200


def test_configured_admin_signs_in(web):
    r = sign_in(web, MATT)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "samesite=lax" in cookie.lower()
    page = web.client.get("/")
    assert page.status_code == 200 and "@matt · admin" in page.text
    # Redesigned overview: sidebar nav, KPI tiles, no inline styles (CSP blocks them).
    assert 'class="sidebar"' in page.text and "Sources on" in page.text
    assert "Recent alerts" in page.text and "style=" not in page.text
    row = web.conn.execute("SELECT role, telegram_user_id FROM dashboard_users").fetchone()
    assert row == {"role": "admin", "telegram_user_id": "631000001"}


def test_strangers_are_refused_and_logged(web):
    r = sign_in(web, STRANGER)
    assert r.headers["location"] == "/login?error=denied"
    assert web.client.get("/", follow_redirects=False).status_code == 303
    audit = web.conn.execute("SELECT action FROM dashboard_audit").fetchall()
    assert [a["action"] for a in audit] == ["sign_in_refused"]


def test_state_mismatch_and_bad_tokens_fail(web):
    assert sign_in(web, MATT, state_override="forged").headers["location"].endswith("failed")
    web.oidc.fail = True
    assert sign_in(web, MATT).headers["location"].endswith("failed")
    # A callback without the signed sign-in cookie fails too.
    web.client.cookies.clear()
    r = web.client.get("/auth/callback?code=c&state=x", follow_redirects=False)
    assert r.headers["location"].endswith("failed")


def test_admin_adds_editor_who_binds_on_first_sign_in(web):
    sign_in(web, MATT)
    token = csrf(web)
    r = web.client.post(
        "/people/add",
        data={"username": "@jasonr", "role": "editor", "csrf": token},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/people"
    web.client.cookies.clear()
    assert sign_in(web, JASON).headers["location"] == "/"
    assert "@JasonR · editor" in web.client.get("/").text
    # Bound to the numeric ID: a renamed account still gets in, a new owner of the
    # old username does not.
    web.client.cookies.clear()
    assert sign_in(web, {**JASON, "preferred_username": "jason_new"}).headers["location"] == "/"
    web.client.cookies.clear()
    assert (
        sign_in(web, {**STRANGER, "preferred_username": "JasonR"})
        .headers["location"]
        .endswith("denied")
    )


def test_editors_cannot_manage_people(web):
    web.conn.execute(
        "INSERT INTO dashboard_users (telegram_username, role, added_by) "
        "VALUES ('jasonr', 'editor', 'test')"
    )
    web.conn.commit()
    sign_in(web, JASON)
    assert web.client.get("/people").status_code == 403
    token = csrf(web)
    r = web.client.post("/people/add", data={"username": "evil", "csrf": token})
    assert r.status_code == 403
    for path in ("/", "/sources", "/settings", "/keys", "/alerts", "/changes"):
        assert web.client.get(path).status_code == 200, path


def test_forms_need_the_csrf_token(web):
    sign_in(web, MATT)
    r = web.client.post("/people/add", data={"username": "someone", "role": "editor"})
    assert r.status_code == 403
    assert web.conn.execute("SELECT count(*) AS n FROM dashboard_users").fetchone()["n"] == 1


def test_removed_people_lose_access_and_admins_cannot_lock_themselves_out(web):
    sign_in(web, MATT)
    token = csrf(web)
    web.client.post("/people/add", data={"username": "jasonr", "role": "admin", "csrf": token})
    me = web.conn.execute(
        "SELECT id FROM dashboard_users WHERE role = 'admin' AND telegram_user_id IS NOT NULL"
    ).fetchone()["id"]
    r = web.client.post(
        f"/people/{me}", data={"action": "deactivate", "csrf": token}, follow_redirects=False
    )
    assert r.headers["location"] == "/people?error=self"
    jason_client = TestClient(web.client.app, base_url="https://dash.example")
    other = SimpleNamespace(client=jason_client, oidc=web.oidc)
    sign_in(other, JASON)
    assert jason_client.get("/").status_code == 200
    jid = web.conn.execute(
        "SELECT id FROM dashboard_users WHERE lower(telegram_username) = 'jasonr'"
    ).fetchone()["id"]
    web.client.post(f"/people/{jid}", data={"action": "deactivate", "csrf": token})
    assert jason_client.get("/", follow_redirects=False).status_code == 303
    log = [r["action"] for r in web.conn.execute("SELECT action FROM dashboard_audit")]
    assert "person_added" in log and "person_deactivate" in log


def test_pages_never_show_secrets(web):
    sign_in(web, MATT)
    for path in ("/", "/settings", "/keys", "/people", "/changes", "/sources"):
        text = web.client.get(path).text
        for secret in ("xtok-secret", "login-secret-value", "s" * 40):
            assert secret not in text, (path, secret)
    keys = web.client.get("/keys").text
    assert "X_API_BEARER_TOKEN" in keys and "Missing" in keys and "Set" in keys


def test_settings_page_shows_dashboard_values(web):
    overrides.set_value(web.conn, web.settings, "score_breaking_min", "80", "matt")
    web.conn.commit()
    sign_in(web, MATT)
    text = web.client.get("/settings").text
    assert "Breaking: minimum score" in text and "Railway: 85" in text
    assert "score breaking min" in web.client.get("/changes").text


def test_security_headers(web):
    r = web.client.get("/login")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["strict-transport-security"].startswith("max-age=")
    assert r.headers["cache-control"] == "no-store"


# --- ID token verification (real signature checks with a local key) -----------------


@pytest.fixture
def signer(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    s = settings_with(monkeypatch, **WEB_ENV)

    class Jwks:
        def get_signing_key_from_jwt(self, token: str):
            jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
            return jwt.PyJWK({**jwk, "alg": "RS256"})

    oidc = auth.TelegramOidc(s, jwks=Jwks())

    def make(**claims: Any) -> str:
        now = int(time.time())
        body = {
            "iss": auth.ISSUER,
            "aud": "7000000001",
            "sub": "abc",
            "iat": now,
            "exp": now + 300,
            "nonce": "n1",
            "id": 631000001,
            **claims,
        }
        return jwt.encode(body, key, algorithm="RS256")

    return oidc, make


def test_valid_id_token(signer):
    oidc, make = signer
    claims = oidc.verify(make(), "n1")
    assert auth.identity(claims).telegram_user_id == "631000001"


@pytest.mark.parametrize(
    "bad",
    [
        {"aud": "123"},
        {"iss": "https://evil.example"},
        {"exp": int(time.time()) - 600},
        {"nonce": "other"},
    ],
)
def test_bad_id_tokens_are_rejected(signer, bad):
    oidc, make = signer
    with pytest.raises(auth.AuthError):
        oidc.verify(make(**bad), "n1")


def test_token_signed_by_another_key_is_rejected(signer):
    oidc, _ = signer
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    token = jwt.encode(
        {"iss": auth.ISSUER, "aud": "7000000001", "sub": "a", "iat": now, "exp": now + 60},
        other,
        algorithm="RS256",
    )
    with pytest.raises(auth.AuthError):
        oidc.verify(token, "n1")


def test_authorize_url_uses_pkce(signer):
    oidc, _ = signer
    p = auth.Pending.new()
    q = parse_qs(urlparse(oidc.authorize_url(p, "https://dash.example/auth/callback")).query)
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"] == [p.challenge]
    assert q["scope"] == ["openid profile"] and q["client_id"] == ["7000000001"]
    assert p.verifier not in str(q)


# --- editing settings (PR 3) ---------------------------------------------------------


def editor(web):
    web.conn.execute(
        "INSERT INTO dashboard_users (telegram_username, role, added_by) "
        "VALUES ('jasonr', 'editor', 'test')"
    )
    web.conn.commit()
    sign_in(web, JASON)


def test_editor_changes_scoring_and_it_is_logged(web):
    editor(web)
    token = csrf(web)
    r = web.client.post(
        "/settings/score_breaking_min",
        data={"value": "80", "note": "too strict", "csrf": token},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/settings?key=score_breaking_min&saved=1#score_breaking_min"
    assert overrides.load(web.conn) == {"score_breaking_min": 80}
    h = overrides.history(web.conn)[0]
    assert (h["changed_by"], h["note"]) == ("@JasonR", "too strict")


def test_editor_cannot_change_admin_settings(web):
    editor(web)
    token = csrf(web)
    for key, value in (("budget_x_daily", "0.5"), ("dry_run", "true"), ("database_url", "x")):
        r = web.client.post(f"/settings/{key}", data={"value": value, "csrf": token})
        assert r.status_code in (403, 404), key
    assert overrides.load(web.conn) == {}
    page = web.client.get("/settings").text
    assert 'action="/settings/score_high_min"' in page
    assert 'action="/settings/budget_x_daily"' not in page


def test_invalid_values_are_explained_not_saved(web):
    sign_in(web, MATT)
    token = csrf(web)
    r = web.client.post("/settings/budget_anthropic_daily", data={"value": "50", "csrf": token})
    assert "above the ceiling" in r.text
    r = web.client.post("/settings/score_high_min", data={"value": "95", "csrf": token})
    assert "cannot exceed" in r.text
    assert overrides.load(web.conn) == {}


def test_admin_changes_spend_then_resets_and_undoes(web):
    sign_in(web, MATT)
    token = csrf(web)
    web.client.post("/settings/budget_x_daily", data={"value": "0.50", "csrf": token})
    assert overrides.load(web.conn) == {"budget_x_daily": "0.50"}
    web.client.post("/settings/budget_x_daily/reset", data={"csrf": token})
    assert overrides.load(web.conn) == {}
    change = overrides.history(web.conn)[0]["id"]  # the reset
    page = web.client.get("/changes").text
    assert f'action="/changes/{change}/undo"' in page
    web.client.post(f"/changes/{change}/undo", data={"csrf": token})
    assert overrides.load(web.conn) == {"budget_x_daily": "0.50"}


def test_editing_needs_csrf(web):
    sign_in(web, MATT)
    r = web.client.post("/settings/score_high_min", data={"value": "60"})
    assert r.status_code == 403
    assert overrides.load(web.conn) == {}


def test_model_menu_only_offers_allowed_models(db_url, conn, monkeypatch):
    s = settings_with(
        monkeypatch,
        **WEB_ENV,
        anthropic_screen_model="claude-haiku-5-5",
        anthropic_model_choices="claude-haiku-5-5,claude-sonnet-5-5",
    )
    oidc = FakeOidc()
    client = TestClient(
        create_app(s, oidc=oidc, connect=lambda: db.connect(db_url)),
        base_url="https://dash.example",
    )
    w = SimpleNamespace(client=client, oidc=oidc)
    sign_in(w, MATT)
    page = client.get("/settings").text
    assert '<option value="claude-sonnet-5-5"' in page
    token = page.split('name="csrf" value="')[1].split('"')[0]
    r = client.post(
        "/settings/anthropic_screen_model", data={"value": "claude-opus-5-5", "csrf": token}
    )
    assert "not one of the allowed models" in r.text


def test_alert_cards_show_the_full_alert_with_safe_links(web):
    c = web.conn
    e = c.execute("INSERT INTO events (public_id, title) VALUES ('EVX1', 'Raw title') RETURNING id")
    event_id = e.fetchone()["id"]
    out = (
        '{"headline": "Flock deal approved (E1)", "factual_summary": "Council approved it.",'
        ' "why_it_matters": "Big expansion.", "limitations": ["Contract not attached"],'
        ' "claim_type": "allegation"}'
    )
    a = c.execute(
        "INSERT INTO assessments (event_id, event_version, model, prompt_version, output, "
        "score_relevance, score_freshness, score_novelty, score_evidence, score_impact, "
        "score_opportunity, score_total, lane) VALUES (%s, 1, 'm', 'v', %s::jsonb, "
        "20, 15, 10, 15, 5, 3, 68, 'standard') RETURNING id",
        (event_id, out),
    ).fetchone()["id"]
    c.execute(
        "INSERT INTO evidence (event_id, url, publisher, title) VALUES "
        "(%s, 'https://news.example/flock', 'Example News', 'Flock story'), "
        "(%s, 'javascript:alert(1)', 'Bad link', 'x')",
        (event_id, event_id),
    )
    c.execute(
        "INSERT INTO alerts (event_id, event_version, assessment_id, classification, "
        "rendered_text, status, lane, score) VALUES (%s, 1, %s, 'standard', 't', 'sent', "
        "'standard', 68)",
        (event_id, a),
    )
    c.commit()
    sign_in(web, MATT)
    text = web.client.get("/alerts").text
    assert "Flock deal approved" in text and "(E1)" not in text  # evidence refs stripped
    assert 'href="https://news.example/flock"' in text and "Open article" in text
    assert "javascript:" not in text  # unsafe links are shown as plain text
    assert "Why it matters" in text and "Big expansion." in text
    assert "Claims are allegations" in text and "Contract not attached" in text
    assert "<details" in text and "style=" not in text


@pytest.mark.parametrize("encoding", ["gzip-header", "gzip-unlabelled", "plain"])
def test_signing_keys_load_even_when_telegram_gzips_them(monkeypatch, encoding):
    import gzip
    import json as _json

    import httpx

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = {**RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "alg": "RS256", "kid": "k1"}
    raw = _json.dumps({"keys": [jwk]}).encode()
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        request = httpx.Request("GET", url)
        if encoding == "gzip-header":
            resp = httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=httpx.ByteStream(gzip.compress(raw)),
                request=request,
            )
            resp.read()  # as httpx.get does; this decodes the gzip
            return resp
        body = gzip.compress(raw) if encoding == "gzip-unlabelled" else raw
        return httpx.Response(200, content=body, request=request)

    monkeypatch.setattr(auth.httpx, "get", fake_get)
    keys = auth.TelegramJwks()
    token = jwt.encode({"a": 1}, key, algorithm="RS256", headers={"kid": "k1"})
    assert keys.get_signing_key_from_jwt(token).key_id == "k1"
    keys.get_signing_key_from_jwt(token)
    assert len(calls) == 1  # cached
    other = jwt.encode({"a": 1}, key, algorithm="RS256", headers={"kid": "nope"})
    with pytest.raises(auth.AuthError, match="unknown key"):
        keys.get_signing_key_from_jwt(other)  # refetch is rate-limited, no crash


def test_signing_key_download_failure_is_a_sign_in_failure_not_a_500(monkeypatch):
    import httpx

    def broken(url, **kw):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(auth.httpx, "get", broken)
    token = jwt.encode({"a": 1}, "s" * 32, algorithm="HS256", headers={"kid": "k1"})
    with pytest.raises(auth.AuthError, match="signing keys"):
        auth.TelegramJwks().get_signing_key_from_jwt(token)
