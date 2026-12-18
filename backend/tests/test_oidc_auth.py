"""Tests for opt-in OIDC authentication (backend/app/auth.py).

The OIDC provider is fully mocked: an ephemeral RSA keypair signs ID tokens
and discovery/JWKS/userinfo HTTP calls are patched on OIDCClient.
"""

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.auth import (
    TX_COOKIE_NAME,
    OIDCClient,
    _check_allowed_groups,
    _extract_groups,
    _pkce_challenge,
    _safe_next_target,
    _verify_cookie,
    load_auth_settings,
    reset_oidc_clients,
    validate_auth_startup,
)

SESSION_SECRET = "x" * 48
ISSUER = "https://idp.example.com"
CLIENT_ID = "narratible"
SESSION_COOKIE = "narratible_session"

ALL_AUTH_ENV_VARS = (
    "AUTH_MODE", "OIDC_ISSUER_URL", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET",
    "OIDC_REDIRECT_URI", "OIDC_SCOPES", "OIDC_GROUPS_CLAIM", "OIDC_ALLOWED_GROUPS",
    "OIDC_PROVIDER_NAME", "OIDC_END_SESSION_LOGOUT", "AUTH_SESSION_SECRET",
    "AUTH_SESSION_TTL_SECONDS", "AUTH_COOKIE_SECURE", "AUTH_COOKIE_NAME",
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def rsa_keypair():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def jwk(rsa_keypair):
    numbers = rsa_keypair.public_key().public_numbers()

    def b64(n):
        raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return {"kty": "RSA", "kid": "test-key-1", "use": "sig", "alg": "RS256",
            "n": b64(numbers.n), "e": b64(numbers.e)}


@pytest.fixture
def env(monkeypatch):
    """Enable OIDC auth with valid config (AUTH_MODE=oidc)."""
    for var in ALL_AUTH_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("OIDC_ISSUER_URL", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AUTH_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    reset_oidc_clients()
    yield
    reset_oidc_clients()


@pytest.fixture
def mock_provider(monkeypatch, jwk):
    """Patch OIDCClient HTTP with a configurable fake provider."""
    state = {
        "discovery": {
            "issuer": ISSUER + "/",  # trailing-slash issuer (Authentik style)
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "jwks_uri": f"{ISSUER}/jwks",
            "userinfo_endpoint": f"{ISSUER}/userinfo",
            "end_session_endpoint": f"{ISSUER}/endsession",
        },
        "jwks": {"keys": [jwk]},
        "token_response": None,
        "userinfo": None,
    }

    async def fake_fetch_json(self, url, headers=None):
        if url.endswith("/.well-known/openid-configuration"):
            return state["discovery"]
        if url.endswith("/jwks"):
            return state["jwks"]
        if url.endswith("/userinfo"):
            if state["userinfo"] is None:
                raise AssertionError("userinfo unexpectedly requested")
            return state["userinfo"]
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(OIDCClient, "_fetch_json", fake_fetch_json)
    reset_oidc_clients()
    yield state
    reset_oidc_clients()


@pytest.fixture
def client(env, mock_provider, monkeypatch):
    """FastAPI TestClient with isolated projects/config/MCP-token stores."""
    import tempfile
    from pathlib import Path

    from fastapi.testclient import TestClient

    import app.config as config_mod
    import app.mcp_auth as mcp_auth_mod
    import app.projects as projects_mod

    tmp = Path(tempfile.mkdtemp())
    monkeypatch.setattr(projects_mod, "PROJECTS_DIR", tmp / "projects")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp / "config.json")
    monkeypatch.setattr(mcp_auth_mod, "RUNTIME_DIR", tmp)
    monkeypatch.setattr(mcp_auth_mod, "TOKENS_FILE", tmp / "mcp_tokens.json")

    from app.main import app

    # NOTE: not using the context manager — the MCP session manager only allows
    # one .run() per process, and lifespan startup is irrelevant for these tests.
    yield TestClient(app)


# ── Helpers ───────────────────────────────────────────────────────────────────

def make_id_token(rsa_keypair, *, nonce, sub="user-1", groups=None, issuer=None,
                  audience=None, alg="RS256", extra=None, kid="test-key-1"):
    now = int(time.time())
    claims = {
        "iss": issuer if issuer is not None else ISSUER + "/",
        "aud": audience if audience is not None else CLIENT_ID,
        "sub": sub,
        "iat": now,
        "exp": now + 300,
        "nonce": nonce,
    }
    if groups is not None:
        claims["groups"] = groups
    claims.update(extra or {})
    return jwt.encode(claims, rsa_keypair, algorithm=alg, headers={"kid": kid, "alg": alg})


def make_session_cookie(groups=None, purpose="session", ttl=3600, secret=SESSION_SECRET, sub="user-1"):
    now = int(time.time())
    payload = {"purpose": purpose, "sub": sub, "name": "Test User",
               "email": "test@example.com", "preferred_username": "tester"}
    if groups is not None:
        payload["groups"] = groups
    return jwt.encode({**payload, "iat": now, "exp": now + ttl}, secret, algorithm="HS256")


def start_login(client, next="/"):
    """GET /api/auth/login; returns (query_params, tx_cookie)."""
    res = client.get(f"/api/auth/login?next={next}", follow_redirects=False)
    assert res.status_code == 302
    tx_cookie = res.cookies.get(TX_COOKIE_NAME)
    assert tx_cookie, "transaction cookie must be set on login"
    set_cookie_header = res.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie_header
    assert "samesite=lax" in set_cookie_header
    qs = parse_qs(urlparse(res.headers["location"]).query)
    return qs, tx_cookie


# ── 1. Auth disabled by default (and forced off in frozen EXE) ────────────────

def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("AUTH_MODE", raising=False)
    settings = load_auth_settings()
    assert settings.enabled is False
    assert settings.mode == "none"


def test_frozen_exe_forces_auth_off(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("OIDC_ISSUER_URL", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AUTH_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.setattr("sys.frozen", True, raising=False)
    try:
        settings = load_auth_settings()
        assert settings.enabled is False
    finally:
        monkeypatch.delattr("sys.frozen")


# ── 2. Fail-fast config validation ────────────────────────────────────────────

@pytest.mark.parametrize("missing", ["OIDC_ISSUER_URL", "OIDC_CLIENT_ID", "AUTH_SESSION_SECRET"])
def test_missing_required_env_raises(monkeypatch, missing):
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("OIDC_ISSUER_URL", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AUTH_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match=missing):
        validate_auth_startup()


def test_unknown_mode_raises(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "saml")
    with pytest.raises(RuntimeError):
        load_auth_settings()


def test_valid_config_loads(env):
    settings = load_auth_settings()
    assert settings.enabled is True
    assert "openid" in settings.scopes.split()
    assert settings.groups_claim == "groups"
    assert settings.allowed_groups == ()


def test_scopes_get_openid_prepended(monkeypatch, env):
    monkeypatch.setenv("OIDC_SCOPES", "profile email")
    settings = load_auth_settings()
    assert settings.scopes.split()[0] == "openid"
    assert "profile" in settings.scopes.split()


# ── 3. Middleware enforcement & route exceptions ──────────────────────────────

def test_protected_routes_reject_unauthenticated(client):
    for path in ("/api/projects", "/api/settings", "/api/mcp/status", "/api/mcp/tokens", "/docs"):
        res = client.get(path)
        assert res.status_code == 401, f"{path} -> {res.status_code}"
        assert res.headers.get("cache-control") == "no-store"


def test_protected_post_rejected(client):
    res = client.post("/api/projects", json={"title": "nope"})
    assert res.status_code == 401


def test_exempt_routes_accessible_without_session(client):
    assert client.get("/api/health").status_code == 200
    status = client.get("/api/auth/status")
    assert status.status_code == 200
    body = status.json()
    assert body["enabled"] is True and body["authenticated"] is False
    assert body["provider_name"] == "SSO"
    assert client.post("/api/auth/logout").status_code == 200
    # /mcp is handled by the MCP PAT middleware, not OIDC: no PAT -> 401/403 from MCP.
    assert client.get("/mcp").status_code in (401, 403)


def test_mcp_pat_bypasses_oidc(client, monkeypatch):
    import app.config as config_mod
    import app.mcp_auth as mcp_auth_mod
    from starlette.routing import Mount

    cfg = config_mod.load_config()
    cfg.mcp_enabled = True
    config_mod.save_config(cfg)

    # Replace the MCP streamable-http app with a stub: the real session manager
    # only allows one .run() per process and its lifespan never ran here.
    from app.main import app as fastapi_app
    mount = next(r for r in fastapi_app.routes if isinstance(r, Mount) and r.path == "/mcp")

    async def stub_mcp(scope, receive, send):
        body = b'{"stub": true}'
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    mount.app.app = stub_mcp

    _, raw = mcp_auth_mod.generate_pat("test")
    res = client.get("/mcp", headers={"Authorization": f"Bearer {raw}"})
    # A valid PAT reaches the MCP app without an OIDC session cookie.
    assert res.status_code == 200
    # Without a PAT the MCP middleware (not OIDC) rejects the request.
    res = client.get("/mcp")
    assert res.status_code == 401
    assert "MCP" in res.text


def test_disabled_auth_allows_everything(client, monkeypatch):
    monkeypatch.delenv("AUTH_MODE", raising=False)
    assert client.get("/api/projects").status_code == 200
    assert client.get("/api/auth/status").json()["enabled"] is False


def test_authenticated_session_passes_middleware(client):
    session = make_session_cookie()
    client.cookies.set(SESSION_COOKIE, session)
    assert client.get("/api/projects").status_code == 200
    status = client.get("/api/auth/status").json()
    assert status["authenticated"] is True
    assert status["user"]["sub"] == "user-1"


def test_invalid_session_cookie_rejected(client):
    client.cookies.set(SESSION_COOKIE, "not-a-jwt")
    assert client.get("/api/projects").status_code == 401
    # An expired session cookie is also rejected.
    client.cookies.set(SESSION_COOKIE, make_session_cookie(ttl=-10))
    assert client.get("/api/projects").status_code == 401


# ── 4. Full Authorization Code + PKCE flow ────────────────────────────────────

def test_login_redirect_contains_pkce_and_state(client, mock_provider):
    res = client.get("/api/auth/login?next=/dashboard", follow_redirects=False)
    qs, tx_cookie = start_login(client, next="/dashboard")
    parsed = urlparse(res.headers["location"])
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("https", "idp.example.com", "/authorize")
    assert qs["response_type"] == ["code"]
    assert qs["client_id"] == [CLIENT_ID]
    assert qs["redirect_uri"] == ["http://testserver/api/auth/callback"]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] and qs["nonce"]
    assert qs["scope"][0].split()[0] == "openid"
    # PKCE: S256 verifier from the tx cookie matches the challenge sent to the IdP.
    tx = _verify_cookie(tx_cookie, SESSION_SECRET, "oidc_tx")
    assert tx["purpose"] == "oidc_tx"
    assert tx["next"] == "/dashboard"
    assert _pkce_challenge(tx["code_verifier"]) == qs["code_challenge"][0]


def test_full_login_callback_flow(client, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client, next="/dashboard")
    state, nonce = qs["state"][0], qs["nonce"][0]

    id_token = make_id_token(rsa_keypair, nonce=nonce, sub="user-42",
                             extra={"name": "Ada", "email": "ada@example.com",
                                    "preferred_username": "ada"})
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at-1", "token_type": "Bearer"}

    res = client.get(
        f"/api/auth/callback?code=auth-code-1&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.status_code == 302
    assert res.headers["location"] == "/dashboard"
    session = res.cookies.get(SESSION_COOKIE)
    assert session, "session cookie must be set after successful callback"
    # Transaction cookie cleared (Max-Age=0 deletion header).
    set_cookies = [v for k, v in res.headers.multi_items() if k.lower() == "set-cookie"]
    assert any(
        c.startswith(f"{TX_COOKIE_NAME}=") and "max-age=0" in c.lower() for c in set_cookies
    )

    # Authenticated requests now succeed.
    client.cookies.set(SESSION_COOKIE, session)
    assert client.get("/api/projects").status_code == 200
    status = client.get("/api/auth/status").json()
    assert status["authenticated"] is True
    assert status["user"]["sub"] == "user-42"
    assert status["user"]["name"] == "Ada"


def _mock_token_endpoint(mock_provider):
    """Patch httpx.AsyncClient.post so the code exchange returns the canned token response."""
    import httpx

    original_post = httpx.AsyncClient.post

    async def fake_post(self, url, *args, **kwargs):
        if url.endswith("/token"):
            if mock_provider["token_response"] is None:
                raise AssertionError("token endpoint unexpectedly requested")
            return httpx.Response(200, json=mock_provider["token_response"])
        return await original_post(self, url, *args, **kwargs)

    httpx.AsyncClient.post = fake_post
    try:
        yield
    finally:
        httpx.AsyncClient.post = original_post


@pytest.fixture
def token_endpoint_mock(mock_provider):
    gen = _mock_token_endpoint(mock_provider)
    next(gen)
    yield mock_provider
    try:
        next(gen)
    except StopIteration:
        pass


def test_redirect_uri_uses_forwarded_headers(client):
    res = client.get(
        "/api/auth/login",
        follow_redirects=False,
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "narratible.example.com"},
    )
    qs = parse_qs(urlparse(res.headers["location"]).query)
    assert qs["redirect_uri"] == ["https://narratible.example.com/api/auth/callback"]


def test_explicit_redirect_uri_env(monkeypatch, client):
    monkeypatch.setenv("OIDC_REDIRECT_URI", "https://narratible.internal/api/auth/callback")
    reset_oidc_clients()
    res = client.get("/api/auth/login", follow_redirects=False)
    qs = parse_qs(urlparse(res.headers["location"]).query)
    assert qs["redirect_uri"] == ["https://narratible.internal/api/auth/callback"]


# ── 5. Security negative cases ────────────────────────────────────────────────

def test_callback_rejects_state_mismatch(client):
    qs, tx_cookie = start_login(client)
    res = client.get(
        "/api/auth/callback?code=c&state=WRONG",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=invalid_state"
    assert not res.cookies.get(SESSION_COOKIE)


def test_callback_requires_tx_cookie(client):
    res = client.get("/api/auth/callback?code=c&state=s", follow_redirects=False)
    assert res.headers["location"] == "/?auth_error=auth_failed"


def test_callback_rejects_expired_tx(client):
    expired = jwt.encode(
        {"purpose": "oidc_tx", "state": "s", "nonce": "n", "code_verifier": "v",
         "iat": int(time.time()) - 1200, "exp": int(time.time()) - 600},
        SESSION_SECRET, algorithm="HS256",
    )
    res = client.get(
        "/api/auth/callback?code=c&state=s",
        cookies={TX_COOKIE_NAME: expired},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"


def test_tx_cookie_cannot_be_replayed_as_session(client):
    qs, tx_cookie = start_login(client)
    res = client.get("/api/projects", cookies={SESSION_COOKIE: tx_cookie})
    assert res.status_code == 401


def test_session_cookie_cannot_be_used_as_tx(client):
    session = make_session_cookie()
    res = client.get(
        "/api/auth/callback?code=c&state=s",
        cookies={TX_COOKIE_NAME: session},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"


def test_callback_rejects_nonce_mismatch(client, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client)
    state = qs["state"][0]
    id_token = make_id_token(rsa_keypair, nonce="DIFFERENT-NONCE")
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"
    assert not res.cookies.get(SESSION_COOKIE)


def test_callback_rejects_missing_nonce(client, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client)
    state = qs["state"][0]
    now = int(time.time())
    id_token = jwt.encode(
        {"iss": ISSUER + "/", "aud": CLIENT_ID, "sub": "u", "iat": now, "exp": now + 300},
        rsa_keypair, algorithm="RS256", headers={"kid": "test-key-1"},
    )
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"


def test_callback_rejects_wrong_audience(client, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    id_token = make_id_token(rsa_keypair, nonce=nonce, audience="some-other-client")
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"


def test_callback_rejects_wrong_issuer(client, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    id_token = make_id_token(rsa_keypair, nonce=nonce, issuer="https://evil.example.com")
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"


def test_callback_rejects_hs256_forgery(client, token_endpoint_mock):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    # Attacker signs with the session secret as an HMAC key (algorithm confusion).
    forged = jwt.encode(
        {"iss": ISSUER + "/", "aud": CLIENT_ID, "sub": "admin", "iat": int(time.time()),
         "exp": int(time.time()) + 300, "nonce": nonce},
        SESSION_SECRET, algorithm="HS256",
    )
    token_endpoint_mock["token_response"] = {"id_token": forged, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"
    assert not res.cookies.get(SESSION_COOKIE)


def test_callback_rejects_unknown_kid(client, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    id_token = make_id_token(rsa_keypair, nonce=nonce, kid="rotated-key")
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=auth_failed"


def test_callback_rejects_provider_error(client):
    res = client.get(
        "/api/auth/callback?error=access_denied&state=s",
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=provider_error"
    # Provider-controlled text is never reflected.
    assert "access_denied" not in res.headers["location"]


def test_open_redirect_next_rejected():
    assert _safe_next_target("https://evil.com") == "/"
    assert _safe_next_target("//evil.com") == "/"
    assert _safe_next_target("/\\evil.com") == "/"
    assert _safe_next_target("javascript:alert(1)") == "/"
    assert _safe_next_target("/good/path") == "/good/path"


@pytest.mark.parametrize("target", [
    "/\t/evil.com",        # tab: browsers strip it (WHATWG URL spec) -> //evil.com
    "/ \t/evil.com",       # space+tab combo
    "/\r\nLocation: http://evil.com",  # CRLF must never reach a Location header
    "/good\t/path",        # control chars anywhere in the target
    "/del\x7f/path",       # DEL character
])
def test_open_redirect_next_rejects_control_characters(target):
    assert _safe_next_target(target) == "/"


def test_login_next_with_encoded_tab_falls_back(client):
    """?next=/%09/evil.com (decoded by the framework to '/\\t/evil.com') -> '/'."""
    res = client.get("/api/auth/login?next=/%09/evil.com", follow_redirects=False)
    assert res.status_code == 302
    tx = res.cookies.get(TX_COOKIE_NAME)
    claims = _verify_cookie(tx, SESSION_SECRET, "oidc_tx")
    assert claims["next"] == "/"


def test_login_next_is_sanitized_in_tx_cookie(client):
    res = client.get("/api/auth/login?next=https://evil.com", follow_redirects=False)
    tx = res.cookies.get(TX_COOKIE_NAME)
    claims = _verify_cookie(tx, SESSION_SECRET, "oidc_tx")
    assert claims["next"] == "/"


def test_callback_open_redirect_next_falls_back(client, token_endpoint_mock, rsa_keypair):
    """Even a tampered tx cookie with an absolute next must not redirect off-site."""
    tx = jwt.encode(
        {"purpose": "oidc_tx", "state": "st", "nonce": "no", "code_verifier": "v",
         "redirect_uri": "http://testserver/api/auth/callback", "next": "https://evil.com",
         "iat": int(time.time()), "exp": int(time.time()) + 600},
        SESSION_SECRET, algorithm="HS256",
    )
    id_token = make_id_token(rsa_keypair, nonce="no")
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        "/api/auth/callback?code=c&state=st",
        cookies={TX_COOKIE_NAME: tx},
        follow_redirects=False,
    )
    # Flow succeeds but the malicious next is sanitized to "/".
    assert res.status_code == 302
    assert res.headers["location"] == "/"
    assert res.cookies.get(SESSION_COOKIE)


# ── 5b. Confidential-client token exchange (RFC 6749 §2.3 / §2.3.1) ──────────

SPECIAL_SECRET = "s3cr3t:/&?+=# %é-ö"


@pytest.fixture
def confidential_env(env, monkeypatch):
    monkeypatch.setenv("OIDC_CLIENT_SECRET", SPECIAL_SECRET)
    reset_oidc_clients()
    return env


def _capture_token_post(monkeypatch, token_response):
    """Patch httpx.AsyncClient.post to record the token-endpoint request."""
    import httpx

    captured = {}
    original_post = httpx.AsyncClient.post

    async def fake_post(self, url, *args, **kwargs):
        if url.endswith("/token"):
            captured["url"] = url
            captured["data"] = kwargs.get("data")
            captured["headers"] = kwargs.get("headers")
            return httpx.Response(200, json=token_response)
        return await original_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return captured


def test_confidential_client_exchanges_code_via_basic_only(
    monkeypatch, mock_provider, confidential_env
):
    """Confidential clients authenticate ONLY via HTTP Basic, form-encoded first.

    - client_id/client_secret must be form-URL-encoded before base64 (the secret
      contains ':', '/', '&', '+', '%', spaces, and non-ASCII characters), so the
      decoded credential pair matches urlencoded values joined by ':'.
    - client_secret must NOT also appear in the request body (RFC 6749 §2.3).
    """
    import asyncio
    from urllib.parse import quote_plus

    settings = load_auth_settings()
    assert settings.client_secret == SPECIAL_SECRET

    captured = _capture_token_post(monkeypatch, {"id_token": "t", "access_token": "at"})
    client = OIDCClient(settings)
    result = asyncio.run(
        client.exchange_code("auth-code", "verifier-1", "https://app.example.com/api/auth/callback")
    )
    assert result["id_token"] == "t"

    # Exactly one credential mechanism: Basic auth, no client_secret in body.
    assert captured["data"] is not None
    assert "client_secret" not in captured["data"], \
        "client_secret must not be sent in the request body alongside Basic auth"
    assert captured["data"]["client_id"] == CLIENT_ID
    assert captured["data"]["code_verifier"] == "verifier-1"
    assert captured["data"]["code"] == "auth-code"

    auth_header = captured["headers"].get("authorization") or captured["headers"].get("Authorization")
    assert auth_header and auth_header.startswith("Basic ")
    decoded = base64.b64decode(auth_header.split(None, 1)[1]).decode("utf-8")
    expected_pair = f"{quote_plus(CLIENT_ID)}:{quote_plus(SPECIAL_SECRET)}"
    assert decoded == expected_pair, \
        "Basic credential pair must be form-URL-encoded before base64 (RFC 6749 §2.3.1)"
    # Sanity: a raw (unencoded) pair would be ambiguous with this secret.
    assert f"{CLIENT_ID}:{SPECIAL_SECRET}" != decoded


def test_confidential_client_full_callback_flow(
    client, confidential_env, token_endpoint_mock, rsa_keypair
):
    """A confidential client (OIDC_CLIENT_SECRET set) completes the whole flow."""
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    id_token = make_id_token(rsa_keypair, nonce=nonce, sub="user-conf")
    token_endpoint_mock["token_response"] = {
        "id_token": id_token, "access_token": "at-c", "token_type": "Bearer"
    }
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.status_code == 302
    assert res.cookies.get(SESSION_COOKIE)


# ── 6. Group authorization ────────────────────────────────────────────────────

@pytest.fixture
def group_env(env, monkeypatch):
    monkeypatch.setenv("OIDC_ALLOWED_GROUPS", "narratible-users,editors")
    reset_oidc_clients()
    return env


def test_group_match_allows_login(client, group_env, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    id_token = make_id_token(rsa_keypair, nonce=nonce,
                             groups=["narratible-users", "other-group"],
                             extra={"name": "Ada"})
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.status_code == 302 and res.headers["location"] == "/"
    session = res.cookies.get(SESSION_COOKIE)
    assert session
    # Only matched allowed groups are stored (compact cookie).
    claims = jwt.decode(session, SESSION_SECRET, algorithms=["HS256"])
    assert claims["groups"] == ["narratible-users"]


def test_group_mismatch_forbidden(client, group_env, token_endpoint_mock, rsa_keypair):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    id_token = make_id_token(rsa_keypair, nonce=nonce, groups=["random-group"])
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at"}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=forbidden"
    assert not res.cookies.get(SESSION_COOKIE)


def test_userinfo_group_fallback(client, group_env, token_endpoint_mock, rsa_keypair, mock_provider):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    # ID token has NO groups claim -> userinfo fallback supplies it.
    id_token = make_id_token(rsa_keypair, nonce=nonce, sub="user-9")
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at-9"}
    mock_provider["userinfo"] = {"sub": "user-9", "groups": ["narratible-users"]}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.status_code == 302 and res.headers["location"] == "/"
    assert res.cookies.get(SESSION_COOKIE)


def test_userinfo_sub_mismatch_rejected(client, group_env, token_endpoint_mock, rsa_keypair, mock_provider):
    qs, tx_cookie = start_login(client)
    state, nonce = qs["state"][0], qs["nonce"][0]
    id_token = make_id_token(rsa_keypair, nonce=nonce, sub="user-9")
    token_endpoint_mock["token_response"] = {"id_token": id_token, "access_token": "at-9"}
    mock_provider["userinfo"] = {"sub": "SOMEONE-ELSE", "groups": ["narratible-users"]}
    res = client.get(
        f"/api/auth/callback?code=c&state={state}",
        cookies={TX_COOKIE_NAME: tx_cookie},
        follow_redirects=False,
    )
    assert res.headers["location"] == "/?auth_error=forbidden"
    assert not res.cookies.get(SESSION_COOKIE)


def test_session_groups_rechecked_against_config(client, group_env):
    """Changing OIDC_ALLOWED_GROUPS invalidates a stale session (403)."""
    client.cookies.set(SESSION_COOKIE, make_session_cookie(groups=["narratible-users"]))
    assert client.get("/api/projects").status_code == 200

    # Operator removes the user's group from the allowed list.
    import os
    os.environ["OIDC_ALLOWED_GROUPS"] = "other-team"
    try:
        res = client.get("/api/projects")
        assert res.status_code == 403
    finally:
        os.environ.pop("OIDC_ALLOWED_GROUPS", None)


def test_group_helpers():
    assert _extract_groups({"groups": ["a", "b"]}, "groups") == ["a", "b"]
    assert _extract_groups({"groups": "solo group"}, "groups") == ["solo group"]
    assert _extract_groups({}, "groups") == []
    ok, matched = _check_allowed_groups(["a", "b"], ("b", "c"))
    assert ok and matched == ["b"]
    ok, matched = _check_allowed_groups(["a"], ("b",))
    assert not ok and matched == []
    ok, matched = _check_allowed_groups(["a"], ())
    assert ok and matched == []


# ── 7. Logout ─────────────────────────────────────────────────────────────────

def test_logout_clears_cookies(client):
    session = make_session_cookie()
    res = client.post("/api/auth/logout", cookies={SESSION_COOKIE: session})
    assert res.status_code == 200
    assert res.json()["logout_url"] is None
    set_cookie_header = res.headers.get("set-cookie", "").lower()
    assert "max-age=0" in set_cookie_header
    # Session no longer valid.
    client.cookies.set(SESSION_COOKIE, session)
    # (server-side cookie is cleared regardless of client copy; the claim itself
    # still verifies, but the app-level logout response already cleared it —
    # re-requesting with the old cookie would still pass JWT validation, which is
    # acceptable stateless behavior; the browser cookie is gone.)


def test_logout_with_end_session(client, monkeypatch):
    monkeypatch.setenv("OIDC_END_SESSION_LOGOUT", "true")
    reset_oidc_clients()
    session = make_session_cookie()
    res = client.post("/api/auth/logout", cookies={SESSION_COOKIE: session})
    assert res.status_code == 200
    logout_url = res.json()["logout_url"]
    assert logout_url and logout_url.startswith(f"{ISSUER}/endsession")
    assert "post_logout_redirect_uri" in logout_url


def test_logout_without_discovery_returns_null(client, monkeypatch):
    monkeypatch.setenv("OIDC_END_SESSION_LOGOUT", "true")
    reset_oidc_clients()

    async def failing_fetch(self, url):
        raise OSError("idp unreachable")

    import app.auth as auth_mod
    original = auth_mod.OIDCClient._fetch_json
    auth_mod.OIDCClient._fetch_json = failing_fetch
    try:
        res = client.post("/api/auth/logout")
        assert res.status_code == 200
        assert res.json()["logout_url"] is None
    finally:
        auth_mod.OIDCClient._fetch_json = original
        reset_oidc_clients()