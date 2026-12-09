"""Login flow, sessions, CSRF and authorisation."""

from __future__ import annotations

import re

from tests.unit.web.conftest import OWNER, STRANGER, login


async def _login_csrf(env, token: str) -> str:
    page = await env.client.get(f"/login?t={token}")
    match = re.search(r'name="csrf" value="([^"]+)"', await page.text())
    assert match
    return match.group(1)


async def test_anonymous_is_sent_to_login(env) -> None:
    resp = await env.client.get("/", allow_redirects=False)
    assert resp.status == 303
    assert resp.headers["Location"] == "/login"
    page = await env.client.get("/login")
    assert "/web" in await page.text()


async def test_get_with_token_does_not_consume_it(env) -> None:
    # Link previews and prefetchers only GET: the token must survive them.
    token = await env.bot_data["web_repo"].create_login_token(OWNER)
    page = await env.client.get(f"/login?t={token}")
    assert page.status == 200
    body = await page.text()
    assert token in body
    match = re.search(r'name="csrf" value="([^"]+)"', body)
    assert match
    resp = await env.client.post(
        "/login", data={"t": token, "csrf": match.group(1)}, allow_redirects=False
    )
    assert resp.status == 303
    cookie = resp.cookies["ptb_session"]
    assert cookie["httponly"]
    assert cookie["samesite"] == "Lax"


async def test_login_token_is_single_use(env) -> None:
    token = await env.bot_data["web_repo"].create_login_token(OWNER)
    csrf1 = await _login_csrf(env, token)
    first = await env.client.post("/login", data={"t": token, "csrf": csrf1}, allow_redirects=False)
    assert first.status == 303
    env.client.session.cookie_jar.clear()
    csrf2 = await _login_csrf(env, token)
    second = await env.client.post(
        "/login", data={"t": token, "csrf": csrf2}, allow_redirects=False
    )
    assert second.status == 400
    assert "expired" in (await second.text()).lower()


async def test_unauthorised_user_cannot_sign_in(env) -> None:
    token = await env.bot_data["web_repo"].create_login_token(STRANGER)
    csrf = await _login_csrf(env, token)
    resp = await env.client.post("/login", data={"t": token, "csrf": csrf}, allow_redirects=False)
    assert resp.status == 400


async def test_revoked_user_is_locked_out(env) -> None:
    await env.bot_data["user_repo"].add_user(user_id=5, added_by=OWNER)
    await login(env, user_id=5)
    assert (await env.client.get("/", allow_redirects=False)).status == 200
    await env.bot_data["user_repo"].remove_user(5)
    resp = await env.client.get("/", allow_redirects=False)
    assert resp.status == 303


async def test_post_without_csrf_is_rejected(env) -> None:
    await login(env)
    resp = await env.client.post("/settings", data={"shop_name": "Evil"})
    assert resp.status == 403
    assert await env.bot_data["settings"].shop_name(OWNER) is None


async def test_logout(env) -> None:
    csrf = await login(env)
    resp = await env.client.post("/logout", data={"csrf": csrf}, allow_redirects=False)
    assert resp.status == 303
    assert (await env.client.get("/", allow_redirects=False)).status == 303


async def test_logout_everywhere(env) -> None:
    csrf = await login(env)
    await env.client.post("/settings/logout-all", data={"csrf": csrf}, allow_redirects=False)
    assert (await env.client.get("/", allow_redirects=False)).status == 303


async def test_security_headers(env) -> None:
    resp = await env.client.get("/login")
    assert "default-src 'self'" in resp.headers["Content-Security-Policy"]
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Cache-Control"] == "no-store"


async def test_static_and_health(env) -> None:
    assert (await env.client.get("/healthz")).status == 200
    css = await env.client.get("/static/app.css")
    assert css.status == 200
    assert "Cache-Control" not in css.headers or css.headers["Cache-Control"] != "no-store"


async def test_html_404_page(env) -> None:
    await login(env)
    resp = await env.client.get("/shipments/999999")
    assert resp.status == 404
    assert "Not found" in await resp.text()


async def _post_login(env, headers: dict[str, str], *, fetch_csrf: bool = True) -> tuple[int, str]:
    token = await env.bot_data["web_repo"].create_login_token(OWNER)
    data = {"t": token}
    if fetch_csrf:
        data["csrf"] = await _login_csrf(env, token)
    resp = await env.client.post("/login", data=data, headers=headers, allow_redirects=False)
    return resp.status, token


async def test_sign_in_posted_from_another_site_is_refused(env) -> None:
    for headers in (
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "https://evil.example"},
    ):
        status, token = await _post_login(env, headers)
        assert status == 403, headers
        assert "ptb_session" not in env.client.session.cookie_jar.filter_cookies(
            env.client.make_url("/")
        )
        # The refused attempt did not burn the token.
        assert await env.bot_data["web_repo"].consume_login_token(token) == OWNER


async def test_sandboxed_origin_null_login_csrf_without_cookie_is_refused(env) -> None:
    status, token = await _post_login(env, {"Origin": "null"}, fetch_csrf=False)
    assert status == 403
    assert await env.bot_data["web_repo"].consume_login_token(token) == OWNER


async def test_malformed_login_body_returns_400_not_500(env) -> None:
    bad_utf8 = await env.client.post(
        "/login",
        data=b"t=\xff\xfe",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert bad_utf8.status == 400
    bad_charset = await env.client.post(
        "/login",
        data=b"t=abc",
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=bogus"},
    )
    assert bad_charset.status == 400
    bad_multipart = await env.client.post(
        "/login",
        data=b"junk",
        headers={"Content-Type": "multipart/form-data"},
    )
    assert bad_multipart.status == 400


async def test_sign_in_from_the_dashboard_itself_works(env) -> None:
    for headers in (
        {"Sec-Fetch-Site": "same-origin", "Origin": "null"},
        {"Sec-Fetch-Site": "none"},
        # Referrer-Policy: no-referrer makes browsers send Origin: null on same-origin posts.
        {"Origin": "null"},
        {"Origin": "http://testserver"},
        {},
    ):
        env.client.session.cookie_jar.clear()
        status, _token = await _post_login(env, headers)
        assert status == 303, headers


async def test_non_ascii_csrf_value_is_a_403_not_a_crash(env) -> None:
    await login(env)
    resp = await env.client.post("/settings", data={"csrf": "é", "shop_name": "Evil"})
    assert resp.status == 403


async def test_concurrent_login_pages_preserve_csrf_cookie(env) -> None:
    token = await env.bot_data["web_repo"].create_login_token(OWNER)
    p1 = await env.client.get(f"/login?t={token}")
    csrf1 = re.search(r'name="csrf" value="([^"]+)"', await p1.text())
    assert csrf1 is not None
    # Opening /login again with the cookie jar intact must not invalidate csrf1
    p2 = await env.client.get("/login")
    assert p2.status == 200
    resp = await env.client.post(
        "/login", data={"t": token, "csrf": csrf1.group(1)}, allow_redirects=False
    )
    assert resp.status == 303


async def test_ngettext_literal_percent_in_translation_does_not_crash() -> None:
    from parcel_tracker.web.render import build_environment

    env = build_environment()
    tmpl = env.from_string('{{ ngettext("%(num)d%% ok", "%(num)d%% ok", n) }}')
    assert tmpl.render(n=2) == "2% ok"
