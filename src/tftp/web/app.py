"""The staff dashboard (FastAPI, server-rendered pages, no front-end build).

Run with `tftp web`. Every page needs a signed-in person from `dashboard_users`; the
People page and its forms need an admin. Forms carry a CSRF token tied to the session.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import psycopg
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer

from tftp import db, overrides, source_admin
from tftp.config import Settings
from tftp.web import auth, data

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
SESSION_COOKIE = "tftp_session"
PENDING_COOKIE = "tftp_signin"
PENDING_MAX_AGE = 600
USERNAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_")


class _RateLimit:
    """Sign-in attempts per client address (in memory; one small web process)."""

    def __init__(self, limit: int = 20, window: int = 600) -> None:
        self.limit, self.window = limit, window
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


def _security_headers(https: bool) -> dict[str, str]:
    headers = {
        "Content-Security-Policy": (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'none'; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "X-Frame-Options": "DENY",
        "Cache-Control": "no-store",
    }
    if https:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    return headers


def create_app(
    settings: Settings,
    oidc: auth.OidcClient | None = None,
    connect: Callable[[], Any] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    problems = settings.web_problems()
    if problems:
        raise RuntimeError("dashboard not configured: " + "; ".join(problems))
    assert settings.dashboard_base_url and settings.dashboard_session_secret
    base_url = settings.dashboard_base_url.rstrip("/")
    https = base_url.startswith("https://")
    redirect_uri = f"{base_url}/auth/callback"
    signer = URLSafeTimedSerializer(
        settings.dashboard_session_secret.get_secret_value(), salt="tftp-dashboard"
    )
    session_max_age = settings.dashboard_session_hours * 3600
    oidc_client = oidc or auth.TelegramOidc(settings)
    limiter = _RateLimit()
    tz = ZoneInfo(settings.alert_timezone)
    database_url = settings.require_database_url()
    open_conn = connect or (lambda: db.connect(database_url))

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")

    def local(value: Any) -> str:
        if not value:
            return "never"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        return value.astimezone(tz).strftime("%b %-d, %-I:%M %p")

    templates.env.filters["local"] = local

    @app.middleware("http")
    async def headers(request: Request, call_next: Callable[[Request], Any]) -> Response:
        response = await call_next(request)
        for k, v in _security_headers(https).items():
            response.headers.setdefault(k, v)
        return response

    def get_conn() -> Iterator[psycopg.Connection]:
        with open_conn() as conn:
            yield conn

    def set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
        response.set_cookie(
            name, value, max_age=max_age, httponly=True, secure=https, samesite="lax", path="/"
        )

    class SignIn(Exception):
        pass

    @app.exception_handler(SignIn)
    async def to_login(request: Request, exc: SignIn) -> Response:
        return RedirectResponse("/login", status_code=303)

    def current_user(
        request: Request, conn: psycopg.Connection = Depends(get_conn)
    ) -> dict[str, Any]:
        raw = request.cookies.get(SESSION_COOKIE)
        if not raw:
            raise SignIn
        try:
            sess = signer.loads(raw, max_age=session_max_age)
        except BadSignature as exc:
            raise SignIn from exc
        user = conn.execute(
            "SELECT * FROM dashboard_users WHERE id = %s AND active", (sess.get("uid"),)
        ).fetchone()
        if user is None:
            raise SignIn
        user = dict(user)
        user["csrf"] = sess["csrf"]
        user["label"] = (
            f"@{user['telegram_username']}"
            if user["telegram_username"]
            else user["display_name"] or user["telegram_user_id"]
        )
        return user

    def admin_user(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user["role"] != "admin":
            raise HTTPException(403, "Admins only")
        return user

    def check_csrf(user: dict[str, Any], token: str) -> None:
        if not hmac.compare_digest(str(user["csrf"]), token or ""):
            raise HTTPException(403, "Form expired; reload the page and try again")

    def page(request: Request, name: str, user: dict[str, Any] | None, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request, name, {"user": user, "path": request.url.path, **ctx}
        )

    def client_key(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    # --- sign-in -----------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    def login(request: Request, error: str | None = None) -> HTMLResponse:
        messages = {
            "denied": "That Telegram account isn't on the dashboard's list. Ask Matt to add "
            "your Telegram username.",
            "failed": "Sign-in didn't complete. Please try again.",
            "busy": "Too many sign-in attempts. Wait a few minutes and try again.",
        }
        return page(request, "login.html", None, error=messages.get(error or ""))

    @app.get("/auth/start")
    def auth_start(request: Request) -> Response:
        if not limiter.allow(client_key(request)):
            return RedirectResponse("/login?error=busy", status_code=303)
        pending = auth.Pending.new()
        response = RedirectResponse(oidc_client.authorize_url(pending, redirect_uri), 303)
        token = signer.dumps(
            {"state": pending.state, "verifier": pending.verifier, "nonce": pending.nonce},
            salt="tftp-signin",
        )
        set_cookie(response, PENDING_COOKIE, token, PENDING_MAX_AGE)
        return response

    @app.get("/auth/callback")
    def auth_callback(
        request: Request,
        code: str = "",
        state: str = "",
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        if not limiter.allow(client_key(request)):
            return RedirectResponse("/login?error=busy", status_code=303)
        failed = RedirectResponse("/login?error=failed", status_code=303)
        failed.delete_cookie(PENDING_COOKIE, path="/")
        try:
            saved = signer.loads(
                request.cookies.get(PENDING_COOKIE, ""), max_age=PENDING_MAX_AGE, salt="tftp-signin"
            )
        except BadSignature:
            return failed
        if not code or not hmac.compare_digest(str(saved.get("state", "")), state):
            return failed
        pending = auth.Pending(saved["state"], saved["verifier"], saved["nonce"])
        try:
            who = auth.identity(oidc_client.exchange(code, pending, redirect_uri))
        except auth.AuthError as exc:
            log.warning("dashboard.sign_in_failed", extra={"reason": str(exc)})
            return failed
        try:
            user = auth.sign_in(conn, settings, who)
        except auth.AuthError:
            denied = RedirectResponse("/login?error=denied", status_code=303)
            denied.delete_cookie(PENDING_COOKIE, path="/")
            return denied
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(PENDING_COOKIE, path="/")
        session = signer.dumps({"uid": user["id"], "csrf": secrets.token_urlsafe(24)})
        set_cookie(response, SESSION_COOKIE, session, session_max_age)
        return response

    @app.post("/logout")
    def logout(csrf: str = Form(""), user: dict[str, Any] = Depends(current_user)) -> Response:
        check_csrf(user, csrf)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # --- pages -------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def overview(
        request: Request,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        eff = data.effective(conn, settings)
        return page(
            request,
            "overview.html",
            user,
            o=data.overview(conn, eff.settings, now()),
            rejected=eff.rejected,
        )

    @app.get("/sources", response_class=HTMLResponse)
    def sources(
        request: Request,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        rows = data.sources(conn)
        return page(
            request,
            "sources.html",
            user,
            rows=rows,
            enabled=sum(r["enabled"] for r in rows),
            failing=sum(1 for r in rows if r["enabled"] and r["failure_count"]),
        )

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(
        request: Request,
        error: str | None = None,
        key: str | None = None,
        saved: str | None = None,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        cron = data.base(conn, settings)
        eff = overrides.resolve(cron, overrides.load(conn))
        groups = data.settings_groups(cron, eff)
        for g in groups:
            for r in g["rows"]:
                r["editable"] = data.can_edit(user, r["key"])
        return page(
            request,
            "settings.html",
            user,
            groups=groups,
            error=error,
            error_key=key,
            saved=saved,
        )

    def back_to_settings(**query: str) -> RedirectResponse:
        anchor = f"#{query['key']}" if query.get("key") else ""
        return RedirectResponse(f"/settings?{urlencode(query)}{anchor}", status_code=303)

    def editable_or_403(user: dict[str, Any], key: str) -> None:
        if key not in overrides.TUNABLE:
            raise HTTPException(404, "Unknown setting")
        if not data.can_edit(user, key):
            raise HTTPException(403, "Only admins can change this setting")

    @app.post("/settings/{key}")
    def settings_save(
        key: str,
        value: str = Form(""),
        note: str = Form(""),
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        editable_or_403(user, key)
        try:
            overrides.set_value(
                conn,
                data.base(conn, settings),
                key,
                value,
                user["label"],
                note.strip()[:300] or None,
            )
        except overrides.SettingError as exc:
            conn.rollback()
            return back_to_settings(key=key, error=str(exc)[:300])
        conn.commit()
        return back_to_settings(key=key, saved="1")

    @app.post("/settings/{key}/reset")
    def settings_reset(
        key: str,
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        editable_or_403(user, key)
        try:
            overrides.unset(
                conn, data.base(conn, settings), key, user["label"], "back to Railway value"
            )
        except overrides.SettingError as exc:
            conn.rollback()
            return back_to_settings(key=key, error=str(exc)[:300])
        conn.commit()
        return back_to_settings(key=key, saved="1")

    @app.post("/changes/{change_id}/undo")
    def changes_undo(
        change_id: int,
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        row = conn.execute(
            "SELECT key FROM settings_history WHERE id = %s", (change_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Unknown change")
        editable_or_403(user, row["key"])
        try:
            overrides.undo(conn, data.base(conn, settings), change_id, user["label"])
        except overrides.SettingError as exc:
            conn.rollback()
            return RedirectResponse(
                "/changes?" + urlencode({"error": str(exc)[:300]}), status_code=303
            )
        conn.commit()
        return RedirectResponse("/changes", status_code=303)

    @app.get("/keys", response_class=HTMLResponse)
    def keys(
        request: Request,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        return page(
            request, "keys.html", user, rows=data.credentials(conn, data.base(conn, settings))
        )

    @app.get("/alerts", response_class=HTMLResponse)
    def alerts(
        request: Request,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        eff = data.effective(conn, settings)
        return page(request, "alerts.html", user, rows=data.alert_cards(conn, eff.settings))

    @app.get("/changes", response_class=HTMLResponse)
    def changes(
        request: Request,
        error: str | None = None,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        rows = [dict(r) for r in data.changes(conn)]
        for r in rows:
            r["undoable"] = r["kind"] == "setting" and data.can_edit(user, r["what"])
        return page(request, "changes.html", user, rows=rows, error=error)

    # --- sources and keywords ------------------------------------------------------

    def actor(user: dict[str, Any]) -> source_admin.Actor:
        return source_admin.Actor(user["label"], user["role"])

    def source_page(
        request: Request,
        user: dict[str, Any],
        conn: psycopg.Connection,
        key: str,
        error: str | None = None,
        test: dict[str, Any] | None = None,
        saved: bool = False,
    ) -> HTMLResponse:
        try:
            row = source_admin.get(conn, key)
        except source_admin.SourceError as exc:
            raise HTTPException(404, "Unknown source") from exc
        eff = overrides.without_placeholders(data.effective(conn, settings).settings)
        return page(
            request,
            "source.html",
            user,
            s=row,
            list_keys=source_admin.list_keys(row),
            testable=row["source_type"] in source_admin_collectors(),
            error=error,
            test=test,
            saved=saved,
            x_lookup_ready=bool(
                eff.x_api_enabled and eff.x_price_user_read and eff.x_api_bearer_token
            ),
            x_price=eff.x_price_user_read,
        )

    def source_admin_collectors() -> set[str]:
        from tftp.adapters import COLLECTORS

        return set(COLLECTORS)

    def back_to_source(key: str, error: str | None = None) -> RedirectResponse:
        q = "?" + urlencode({"error": error[:300]}) if error else "?saved=1"
        return RedirectResponse(f"/sources/{quote(key)}{q}", status_code=303)

    @app.get("/sources/new", response_class=HTMLResponse)
    def source_new(
        request: Request,
        error: str | None = None,
        user: dict[str, Any] = Depends(current_user),
    ) -> HTMLResponse:
        return page(request, "source_new.html", user, error=error)

    @app.post("/sources/new")
    def source_create(
        kind: str = Form(""),
        source_id: str = Form(""),
        url: str = Form(""),
        entity: str = Form(""),
        interval_min: str = Form("60"),
        link_pattern: str = Form(""),
        handle: str = Form(""),
        display_name: str = Form(""),
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        try:
            if kind == "x_account":
                key = source_admin.add_x_account(conn, actor(user), handle)
            else:
                key = source_admin.add_direct(
                    conn,
                    actor(user),
                    kind,
                    source_id,
                    url,
                    entity,
                    interval_min,
                    link_pattern,
                    display_name,
                )
        except source_admin.SourceError as exc:
            conn.rollback()
            return RedirectResponse(
                "/sources/new?" + urlencode({"error": str(exc)[:300]}), status_code=303
            )
        conn.commit()
        return back_to_source(key)

    @app.get("/sources/{key:path}", response_class=HTMLResponse)
    def source_detail(
        request: Request,
        key: str,
        error: str | None = None,
        saved: str | None = None,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        return source_page(request, user, conn, key, error=error, saved=bool(saved))

    @app.post("/sources/{key:path}/fields")
    def source_fields(
        key: str,
        enabled: str = Form(...),
        interval_min: str = Form(...),
        priority: str = Form(...),
        note: str = Form(""),
        name: str = Form(""),
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        try:
            if name.strip():  # blank keeps the current display name
                source_admin.edit_field(conn, key, "name", name, actor(user))
            # Off switches and tuning first, so a refused "on" still saves the rest.
            for field, value in (
                ("interval_min", interval_min),
                ("priority", priority),
                ("note", note),
                ("enabled", enabled),
            ):
                source_admin.edit_field(conn, key, field, value, actor(user))
        except source_admin.SourceError as exc:
            conn.commit()
            return back_to_source(key, str(exc))
        conn.commit()
        return back_to_source(key)

    @app.post("/sources/{key:path}/list/{cfg_key}")
    def source_list(
        key: str,
        cfg_key: str,
        terms: str = Form(""),
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        try:
            source_admin.edit_list(conn, key, cfg_key, terms, actor(user))
        except source_admin.SourceError as exc:
            conn.rollback()
            return back_to_source(key, str(exc))
        conn.commit()
        return back_to_source(key)

    @app.post("/sources/{key:path}/test", response_class=HTMLResponse)
    def source_test(
        request: Request,
        key: str,
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        check_csrf(user, csrf)
        if not limiter.allow(f"test:{user['id']}"):
            return source_page(request, user, conn, key, error="Too many tests; wait a bit.")
        eff = overrides.without_placeholders(data.effective(conn, settings).settings)
        try:
            result = source_admin.run_test(conn, eff, key, actor(user))
        except source_admin.SourceError as exc:
            return source_page(request, user, conn, key, error=str(exc))
        conn.commit()
        return source_page(request, user, conn, key, test=result)

    @app.post("/sources/{key:path}/lookup")
    def source_lookup(
        key: str,
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(admin_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        eff = overrides.without_placeholders(data.effective(conn, settings).settings)
        try:
            source_admin.lookup_x_id(conn, eff, key, actor(user))
        except source_admin.SourceError as exc:
            conn.commit()  # keep the budget record of a paid attempt
            return back_to_source(key, str(exc))
        conn.commit()
        return back_to_source(key)

    @app.get("/keywords", response_class=HTMLResponse)
    def keywords(
        request: Request,
        error: str | None = None,
        saved: str | None = None,
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        return page(
            request,
            "keywords.html",
            user,
            groups=source_admin.topic_groups(conn),
            error=error,
            saved=saved,
        )

    @app.post("/keywords")
    def keywords_save(
        kind: str = Form(""),
        name: str = Form(""),
        terms: str = Form(""),
        weak: str = Form(""),
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(current_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        try:
            source_admin.edit_topic(conn, actor(user), kind, name, terms, weak == "on")
        except source_admin.SourceError as exc:
            conn.rollback()
            return RedirectResponse(
                "/keywords?" + urlencode({"error": str(exc)[:300]}), status_code=303
            )
        conn.commit()
        return RedirectResponse(f"/keywords?saved={quote(name)}#{quote(name)}", status_code=303)

    # --- people (admins) ---------------------------------------------------------

    @app.get("/people", response_class=HTMLResponse)
    def people(
        request: Request,
        error: str | None = None,
        user: dict[str, Any] = Depends(admin_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        return page(
            request,
            "people.html",
            user,
            rows=data.people(conn),
            admin_ids=settings.dashboard_admin_ids(),
            error=error,
        )

    def back_to_people(error: str | None = None) -> RedirectResponse:
        return RedirectResponse("/people" + (f"?error={error}" if error else ""), 303)

    @app.post("/people/add")
    def people_add(
        username: str = Form(""),
        role: str = Form("editor"),
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(admin_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        name = username.strip().removeprefix("@").lower()
        if not (5 <= len(name) <= 32 and set(name) <= USERNAME_CHARS) or role not in (
            "admin",
            "editor",
        ):
            return back_to_people("username")
        exists = conn.execute(
            "SELECT 1 FROM dashboard_users WHERE lower(telegram_username) = %s", (name,)
        ).fetchone()
        if exists:
            return back_to_people("exists")
        conn.execute(
            "INSERT INTO dashboard_users (telegram_username, role, added_by) VALUES (%s, %s, %s)",
            (name, role, user["label"]),
        )
        auth.audit(conn, user["label"], "person_added", username=name, role=role)
        conn.commit()
        return back_to_people()

    @app.post("/people/{person_id}")
    def people_update(
        person_id: int,
        action: str = Form(""),
        csrf: str = Form(""),
        user: dict[str, Any] = Depends(admin_user),
        conn: psycopg.Connection = Depends(get_conn),
    ) -> Response:
        check_csrf(user, csrf)
        target = conn.execute(
            "SELECT * FROM dashboard_users WHERE id = %s", (person_id,)
        ).fetchone()
        if target is None:
            return back_to_people("missing")
        updates = {
            "make_admin": ("role", "admin"),
            "make_editor": ("role", "editor"),
            "deactivate": ("active", False),
            "reactivate": ("active", True),
        }
        if action not in updates:
            return back_to_people("action")
        losing_admin = action in ("make_editor", "deactivate") and target["role"] == "admin"
        if losing_admin and (
            target["id"] == user["id"]
            or target["telegram_user_id"] in settings.dashboard_admin_ids()
        ):
            return back_to_people("self")
        column, value = updates[action]
        conn.execute(
            f"UPDATE dashboard_users SET {column} = %s WHERE id = %s",  # noqa: S608 (fixed names)
            (value, person_id),
        )
        auth.audit(
            conn,
            user["label"],
            f"person_{action}",
            person=target["telegram_username"] or target["telegram_user_id"],
        )
        conn.commit()
        return back_to_people()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
