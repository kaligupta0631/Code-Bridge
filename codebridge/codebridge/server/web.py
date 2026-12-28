"""Sign-in pages, and the check in front of everything else.

`RequireSession` sits before Streamlit: without a valid session cookie no page, file, upload or websocket of the
app is reachable. The cookie holds a random token, is HttpOnly (scripts in the page cannot read it), Secure and
SameSite=Lax; the server keeps only its hash. No secret is ever sent to the browser."""
from __future__ import annotations

import hmac
import html
import os
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection, Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

from .config import data_dir
from .store import MIN_PASSWORD, Refused, Store

COOKIE = "codebridge_session"
PUBLIC = {"/login", "/signup", "/healthz"}
HEADERS = [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"), (b"referrer-policy", b"same-origin"),
           (b"permissions-policy", b"camera=(), microphone=(), geolocation=()")]
FORM_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title} | CodeBridge</title><style>
:root{{color-scheme:light dark}} body{{font:16px/1.5 system-ui,sans-serif;max-width:24rem;margin:12vh auto;padding:0 1rem}}
label{{display:block;margin:1rem 0 .25rem}} input,button{{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;border-radius:.4rem;border:1px solid #888}}
button{{margin-top:1.5rem;background:#1f5fbf;color:#fff;border:0;cursor:pointer}} .err{{border-left:4px solid #c33;padding-left:.75rem}}
.note{{font-size:.875rem;opacity:.8}}</style></head><body><h1>{title}</h1>{error}
<form method="post">{fields}<button>{title}</button></form>{below}</body></html>"""

_store: Store | None = None


def get_store() -> Store:
    global _store
    if _store is None:
        _store = Store(data_dir() / "server.sqlite")
    return _store


def signup_code() -> str:
    return os.environ.get("CODEBRIDGE_SIGNUP_CODE", "")


def cookie_token(headers) -> str | None:
    for k, v in headers:
        if k.lower() == b"cookie":
            try:
                c = SimpleCookie(v.decode("latin-1"))
            except CookieError:
                continue
            if COOKIE in c:
                return c[COOKIE].value
    return None


class RequireSession:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *HEADERS]}
            await send(message)

        if scope["type"] == "websocket" and not same_origin(HTTPConnection(scope)):
            await receive()       # refused here: Streamlit would first look up its own address on the internet
            return await send({"type": "websocket.close", "code": 4403})
        if scope["path"] not in PUBLIC:
            user = await run_in_threadpool(get_store().session_user, cookie_token(scope["headers"]))
            if user is None:
                if scope["type"] == "websocket":
                    await receive()                                   # websocket.connect
                    return await send({"type": "websocket.close", "code": 4401})
                r = RedirectResponse("/login", 303) if scope["path"] == "/" else PlainTextResponse("Sign in first.", 401)
                return await r(scope, receive, send_with_headers)
        await self.app(scope, receive, send_with_headers)


def client_ip(request: Request) -> str:
    """Caddy is the only way in and sets X-Forwarded-For itself, replacing what the client sent."""
    fwd = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return fwd or (request.client.host if request.client else "")


def same_origin(request: HTTPConnection) -> bool:
    """A form on another site must not be able to sign someone in, up or out."""
    origin = request.headers.get("origin")
    return origin is None or urlsplit(origin).netloc == request.headers.get("host")


def page(title: str, fields: str, below: str, error: str = "", status: int = 200) -> HTMLResponse:
    err = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(PAGE.format(title=title, error=err, fields=fields, below=below), status,
                        {"Content-Security-Policy": FORM_CSP, "Cache-Control": "no-store"})


NAME_FIELD = ('<label for="name">User name</label><input id="name" name="name" required maxlength="32" '
              'autocomplete="username" autofocus>')


def login_page(error="", status=200):
    return page("Sign in", NAME_FIELD + '<label for="pw">Password</label><input id="pw" name="password" type="password" '
                'required autocomplete="current-password">', '<p>No account yet? <a href="/signup">Create one</a></p>',
                error, status)


def signup_page(error="", status=200):
    code = ('<label for="code">Sign-up code</label><input id="code" name="code" required autocomplete="off">'
            '<p class="note">You get the code from the person who runs this server.</p>') if signup_code() else ""
    return page("Create account", NAME_FIELD + f'<label for="pw">Password (at least {MIN_PASSWORD} characters)</label>'
                f'<input id="pw" name="password" type="password" required minlength="{MIN_PASSWORD}" '
                f'autocomplete="new-password">{code}', '<p>Have an account? <a href="/login">Sign in</a></p>'
                '<p class="note">There is no password reset by e-mail: if you forget it, ask the server\'s owner.</p>',
                error, status)


def signed_in(token: str) -> RedirectResponse:
    r = RedirectResponse("/", 303)
    r.set_cookie(COOKIE, token, max_age=get_store().limits.session_days * 86400, httponly=True, samesite="lax",
                 secure=os.environ.get("CODEBRIDGE_INSECURE_COOKIE") != "1")
    return r


async def login(request: Request):
    if request.method == "GET":
        return login_page()
    if not same_origin(request):
        return PlainTextResponse("Wrong origin.", 403)
    form = await request.form(max_files=0, max_fields=5)
    try:
        token = await run_in_threadpool(get_store().sign_in, str(form.get("name", "")), str(form.get("password", "")),
                                        client_ip(request))
    except Refused as ex:
        return login_page(str(ex), 401)
    return signed_in(token)


async def signup(request: Request):
    if request.method == "GET":
        return signup_page()
    if not same_origin(request):
        return PlainTextResponse("Wrong origin.", 403)
    form = await request.form(max_files=0, max_fields=5)
    ip, st = client_ip(request), get_store()

    def create() -> str:
        st.check_throttle(ip)
        if signup_code() and not hmac.compare_digest(str(form.get("code", "")).strip().encode(), signup_code().encode()):
            st.failed(ip)
            raise Refused("Wrong sign-up code.")
        return st.new_session(st.sign_up(str(form.get("name", "")), str(form.get("password", "")), ip).id)

    try:
        return signed_in(await run_in_threadpool(create))
    except Refused as ex:
        return signup_page(str(ex), 400)


async def healthz(request: Request):
    return PlainTextResponse("ok")


ROUTES = [Route("/login", login, methods=["GET", "POST"]), Route("/signup", signup, methods=["GET", "POST"]),
          Route("/healthz", healthz)]
