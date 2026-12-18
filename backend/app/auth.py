"""Opt-in OIDC authentication for Helm/Kubernetes deployments.

Authentication is DISABLED by default (``AUTH_MODE=none``) so local development,
Docker Compose, and the frozen Windows EXE run completely unauthenticated.
Helm deployments enable it with ``AUTH_MODE=oidc`` plus the ``OIDC_*`` and
``AUTH_SESSION_*`` environment variables.

Design notes:
- ``AuthMiddleware`` is a pure ASGI middleware (like ``MCPProtectedApp`` in
  main.py) so large PDF uploads and streaming/range audio responses are never
  buffered.
- ID tokens are only accepted with asymmetric algorithms; ``none``/``HS*`` are
  rejected to prevent algorithm-confusion attacks.
- Transaction and session cookies are signed HS256 JWTs with distinct
  ``purpose`` claims so a transaction cookie can never be replayed as a
  session cookie.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote_plus, urlencode

import httpx
import jwt
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.responses import Response

logger = logging.getLogger(__name__)

TX_COOKIE_NAME = "narratible_oidc_tx"
SESSION_COOKIE_PURPOSE = "session"
TX_COOKIE_PURPOSE = "oidc_tx"
TX_COOKIE_MAX_AGE = 600  # 10 minutes to finish the IdP round-trip

# Only asymmetric algorithms are accepted for ID tokens (algorithm-confusion
# defense): HS* and "none" must never validate against our public key/JWKS.
ALLOWED_ID_TOKEN_ALGORITHMS = (
    "RS256", "RS384", "RS512",
    "ES256", "ES384", "ES512",
    "PS256", "PS384", "PS512",
    "EdDSA",
)

_JWKS_CACHE_TTL_SECONDS = 3600  # 1 hour


# ── Settings ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class AuthSettings:
    enabled: bool
    mode: str = "none"
    # OIDC connection
    issuer_url: str = ""
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""  # empty = derive from request forwarded headers
    scopes: str = "openid profile email groups"
    groups_claim: str = "groups"
    allowed_groups: tuple[str, ...] = ()
    provider_name: str = "SSO"
    end_session_logout: bool = False
    # Session cookies
    session_secret: str = ""
    session_ttl_seconds: int = 604800  # 7 days
    cookie_secure: str = "auto"  # "auto" | "true" | "false"
    cookie_name: str = "narratible_session"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        logger.warning("Ignoring invalid integer for %s: %r", name, raw)
        return default


def load_auth_settings() -> AuthSettings:
    """Read auth configuration from the environment.

    Frozen (PyInstaller EXE) builds always force auth off regardless of any
    environment variables — the desktop app must stay unauthenticated.
    """
    if getattr(sys, "frozen", False):
        return AuthSettings(enabled=False)

    mode = (os.environ.get("AUTH_MODE") or "none").strip().lower()
    if mode not in ("none", "oidc"):
        raise RuntimeError(
            f"Unknown AUTH_MODE {mode!r}. Valid values are 'none' and 'oidc'."
        )
    if mode == "none":
        return AuthSettings(enabled=False, mode="none")

    # mode == "oidc": fail closed on missing required configuration.
    issuer_url = (os.environ.get("OIDC_ISSUER_URL") or "").strip()
    client_id = (os.environ.get("OIDC_CLIENT_ID") or "").strip()
    session_secret = (os.environ.get("AUTH_SESSION_SECRET") or "").strip()
    missing = [
        name
        for name, value in (
            ("OIDC_ISSUER_URL", issuer_url),
            ("OIDC_CLIENT_ID", client_id),
            ("AUTH_SESSION_SECRET", session_secret),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "AUTH_MODE=oidc requires the following environment variables to be set: "
            + ", ".join(missing)
        )
    if len(session_secret) < 32:
        logger.warning(
            "AUTH_SESSION_SECRET is shorter than 32 characters — generate a longer "
            "random secret for production deployments."
        )

    scopes = (os.environ.get("OIDC_SCOPES") or "").strip() or "openid profile email groups"
    scope_list = scopes.split()
    if "openid" not in scope_list:
        scope_list.insert(0, "openid")
        scopes = " ".join(scope_list)

    raw_groups = (os.environ.get("OIDC_ALLOWED_GROUPS") or "")
    allowed_groups = tuple(g.strip() for g in raw_groups.split(",") if g.strip())

    cookie_secure = (os.environ.get("AUTH_COOKIE_SECURE") or "auto").strip().lower()
    if cookie_secure not in ("auto", "true", "false"):
        logger.warning("Invalid AUTH_COOKIE_SECURE %r; falling back to 'auto'.", cookie_secure)
        cookie_secure = "auto"

    return AuthSettings(
        enabled=True,
        mode="oidc",
        issuer_url=issuer_url,
        client_id=client_id,
        client_secret=(os.environ.get("OIDC_CLIENT_SECRET") or "").strip(),
        redirect_uri=(os.environ.get("OIDC_REDIRECT_URI") or "").strip(),
        scopes=scopes,
        groups_claim=(os.environ.get("OIDC_GROUPS_CLAIM") or "groups").strip() or "groups",
        allowed_groups=allowed_groups,
        provider_name=(os.environ.get("OIDC_PROVIDER_NAME") or "SSO").strip() or "SSO",
        end_session_logout=_env_bool("OIDC_END_SESSION_LOGOUT", False),
        session_secret=session_secret,
        session_ttl_seconds=_env_int("AUTH_SESSION_TTL_SECONDS", 604800),
        cookie_secure=cookie_secure,
        cookie_name=(os.environ.get("AUTH_COOKIE_NAME") or "narratible_session").strip() or "narratible_session",
    )


def validate_auth_startup() -> None:
    """Validate auth configuration at startup; raises RuntimeError on bad config."""
    settings = load_auth_settings()
    if settings.enabled:
        logger.info(
            "OIDC authentication enabled (issuer=%s, client_id=%s, allowed_groups=%d).",
            settings.issuer_url,
            settings.client_id,
            len(settings.allowed_groups),
        )


# ── PKCE helpers ──────────────────────────────────────────────────────────────

def _generate_pkce_verifier() -> str:
    # 43-128 chars from the unreserved character set (RFC 7636 §4.1).
    return base64.urlsafe_b64encode(secrets.token_bytes(48)).decode("ascii").rstrip("=")


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


# ── Cookie signing (HS256 JWTs with a purpose claim) ─────────────────────────

def _sign_cookie(payload: dict, secret: str, max_age: int) -> str:
    now = int(time.time())
    claims = {
        **payload,
        "iat": now,
        "exp": now + max_age,
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def _verify_cookie(token: str, secret: str, expected_purpose: str) -> Optional[dict]:
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            options={"require": ["exp", "iat", "purpose"]},
        )
    except jwt.PyJWTError:
        return None
    if claims.get("purpose") != expected_purpose:
        return None
    return claims


def _cookie_secure_flag(settings: AuthSettings, request: Request) -> bool:
    if settings.cookie_secure == "true":
        return True
    if settings.cookie_secure == "false":
        return False
    # auto: secure whenever the client connected over HTTPS, including when
    # TLS is terminated upstream and X-Forwarded-Proto is forwarded.
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto:
        return proto == "https"
    return request.url.scheme == "https"


def _set_signed_cookie(response: Response, name: str, value: str, settings: AuthSettings,
                        request: Request, path: str, max_age: Optional[int]) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=path,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure_flag(settings, request),
    )


def _clear_signed_cookie(response: Response, name: str, settings: AuthSettings,
                         request: Request, path: str) -> None:
    response.set_cookie(
        name,
        "",
        max_age=0,
        path=path,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure_flag(settings, request),
    )


# ── Redirect target validation (open-redirect defense) ────────────────────────

def _safe_next_target(raw: Optional[str]) -> str:
    """Only allow relative paths: must start with a single '/'.

    ASCII control characters (including \\t, \\r, \\n — e.g. from ``?next=/%09/evil.com``)
    are rejected: browsers strip them per the WHATWG URL spec (which can turn a
    same-site path into an off-site host) and CR/LF must never reach a
    ``Location`` response header.
    """
    if not raw:
        return "/"
    target = raw.strip()
    if not target.startswith("/") or target.startswith("//") or target.startswith("/\\"):
        return "/"
    if "\\" in target:
        return "/"
    # Reject any control character or DEL anywhere in the target.
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        return "/"
    return target


# ── Group helpers ─────────────────────────────────────────────────────────────

def _extract_groups(claims: dict, claim_name: str) -> list[str]:
    raw = claims.get(claim_name)
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(g).strip() for g in raw if str(g).strip()]
    if isinstance(raw, str):
        # Single string — do NOT split on spaces (group names may contain them).
        value = raw.strip()
        return [value] if value else []
    return []


def _check_allowed_groups(user_groups: list[str], allowed_groups: tuple[str, ...]) -> tuple[bool, list[str]]:
    if not allowed_groups:
        return True, []
    allowed_set = set(allowed_groups)
    matched = [g for g in user_groups if g in allowed_set]
    return bool(matched), matched


# ── OIDC client (discovery + JWKS + token exchange) ───────────────────────────

class OIDCError(Exception):
    pass


class OIDCClient:
    """Minimal OpenID Connect Relying Party client.

    Discovery and JWKS fetches are lazy and cached for one hour, so the pod
    starts cleanly even when the IdP is not reachable yet. An unknown ``kid``
    triggers one forced JWKS refresh to survive key rotation.
    """

    def __init__(self, settings: AuthSettings):
        self.settings = settings
        self._discovery: Optional[dict] = None
        self._discovery_fetched_at: float = 0.0
        self._jwks: dict[str, dict] = {}
        self._jwks_fetched_at: float = 0.0

    # -- HTTP helpers (isolated for testability) --

    async def _fetch_json(self, url: str, headers: Optional[dict] = None) -> dict:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()

    # -- Discovery --

    async def discovery(self) -> dict:
        now = time.monotonic()
        if self._discovery is not None and now - self._discovery_fetched_at < _JWKS_CACHE_TTL_SECONDS:
            return self._discovery
        try:
            # Trailing-slash pitfall: strip ours, but validate ID tokens against
            # the discovery document's exact "issuer" string (e.g. Authentik).
            url = self.settings.issuer_url.rstrip("/") + "/.well-known/openid-configuration"
            doc = await self._fetch_json(url)
        except Exception as exc:
            logger.error("OIDC discovery failed for %s: %s", self.settings.issuer_url, exc)
            raise OIDCError("discovery_failed") from exc
        if not isinstance(doc, dict) or not doc.get("issuer"):
            raise OIDCError("invalid_discovery_document")
        self._discovery = doc
        self._discovery_fetched_at = now
        return doc

    def _require_discovery_endpoint(self, name: str) -> str:
        endpoint = self._discovery.get(name) if self._discovery else None
        if not endpoint:
            raise OIDCError(f"missing_{name}")
        return endpoint

    # -- JWKS --

    async def _fetch_jwks(self, force: bool = False) -> dict[str, dict]:
        now = time.monotonic()
        if (
            not force
            and self._jwks
            and now - self._jwks_fetched_at < _JWKS_CACHE_TTL_SECONDS
        ):
            return self._jwks
        try:
            jwks_uri = self._require_discovery_endpoint("jwks_uri")
            doc = await self._fetch_json(jwks_uri)
            keys = {}
            for key in doc.get("keys", []):
                kid = key.get("kid")
                if kid:
                    keys[str(kid)] = key
        except OIDCError:
            raise
        except Exception as exc:
            logger.error("OIDC JWKS fetch failed: %s", exc)
            raise OIDCError("jwks_fetch_failed") from exc
        self._jwks = keys
        self._jwks_fetched_at = now
        return keys

    async def _get_signing_key(self, kid: str):
        keys = await self._fetch_jwks(force=False)
        key_data = keys.get(kid)
        if key_data is None:
            # Unknown kid: one forced refresh for key rotation.
            keys = await self._fetch_jwks(force=True)
            key_data = keys.get(kid)
        if key_data is None:
            return None
        kty = key_data.get("kty")
        if kty == "RSA":
            return jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key_data))
        if kty == "EC":
            return jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(key_data))
        if kty == "OKP":
            return jwt.algorithms.OKPAlgorithm.from_jwk(json.dumps(key_data))
        return None

    # -- ID token verification --

    async def verify_id_token(self, id_token: str, expected_nonce: str, discovery: dict) -> dict:
        header = jwt.get_unverified_header(id_token)
        alg = header.get("alg")
        if alg not in ALLOWED_ID_TOKEN_ALGORITHMS:
            raise OIDCError("invalid_token_algorithm")
        kid = header.get("kid")
        if not kid:
            raise OIDCError("missing_token_kid")
        key = await self._get_signing_key(str(kid))
        if key is None:
            raise OIDCError("unknown_signing_key")

        try:
            claims = jwt.decode(
                id_token,
                key,
                algorithms=list(ALLOWED_ID_TOKEN_ALGORITHMS),
                audience=self.settings.client_id,
                issuer=discovery["issuer"],
                options={
                    "require": ["exp", "iat", "sub", "iss", "aud", "nonce"],
                    "verify_nonce": False,  # nonce checked manually below (constant-time)
                },
            )
        except jwt.PyJWTError as exc:
            logger.warning("ID token validation failed: %s", exc)
            raise OIDCError("invalid_id_token") from exc

        nonce = claims.get("nonce")
        if not isinstance(nonce, str) or not hmac.compare_digest(nonce, expected_nonce):
            raise OIDCError("invalid_nonce")

        # Multi-audience tokens must pin the authorized party (OIDC Core §3.1.3.7).
        aud = claims.get("aud")
        if isinstance(aud, (list, tuple)) and len(aud) > 1:
            if claims.get("azp") != self.settings.client_id:
                raise OIDCError("invalid_azp")

        if not claims.get("sub"):
            raise OIDCError("missing_subject")
        return claims

    # -- Token exchange & userinfo --

    async def exchange_code(self, code: str, code_verifier: str, redirect_uri: str) -> dict:
        discovery = await self.discovery()
        token_endpoint = self._require_discovery_endpoint("token_endpoint")
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": self.settings.client_id,
            "code_verifier": code_verifier,
        }
        if self.settings.client_secret:
            # Confidential client (RFC 6749 §2.3.1): authenticate ONLY via
            # HTTP Basic, with client_id/client_secret form-URL-encoded before
            # base64 encoding (secrets may contain ':', '&', '+', '/', '%').
            # The secret must NOT also appear in the request body — sending
            # both credentials is disallowed and breaks strict providers.
            basic = base64.b64encode(
                f"{quote_plus(self.settings.client_id)}:{quote_plus(self.settings.client_secret)}".encode("ascii")
            ).decode("ascii")
            headers = {"Authorization": f"Basic {basic}"}
        else:
            headers = {}

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            response = await client.post(token_endpoint, data=data, headers=headers)
        if response.status_code >= 400:
            logger.warning("OIDC token endpoint returned HTTP %s", response.status_code)
            raise OIDCError("token_exchange_failed")
        try:
            token_response = response.json()
        except ValueError as exc:
            raise OIDCError("invalid_token_response") from exc
        if not token_response.get("id_token"):
            raise OIDCError("missing_id_token")
        return token_response

    async def fetch_userinfo(self, access_token: str, expected_sub: str) -> dict:
        discovery = await self.discovery()
        userinfo_endpoint = discovery.get("userinfo_endpoint")
        if not userinfo_endpoint:
            raise OIDCError("userinfo_not_available")
        try:
            userinfo = await self._fetch_json(
                userinfo_endpoint,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except Exception as exc:
            logger.warning("OIDC userinfo fetch failed: %s", exc)
            raise OIDCError("userinfo_fetch_failed") from exc
        # Bind the userinfo response to the verified ID token subject.
        if userinfo.get("sub") != expected_sub:
            raise OIDCError("userinfo_subject_mismatch")
        return userinfo

    # -- End-session logout --

    def logout_url(self, redirect_uri: str) -> Optional[str]:
        discovery = self._discovery or {}
        end_session_endpoint = discovery.get("end_session_endpoint")
        if not end_session_endpoint:
            return None
        params = {"post_logout_redirect_uri": redirect_uri}
        return f"{end_session_endpoint}?{urlencode(params)}"


# Per-issuer client cache so discovery/JWKS caches survive across requests.
_oidc_clients: dict[str, OIDCClient] = {}


def get_oidc_client(settings: AuthSettings) -> OIDCClient:
    client = _oidc_clients.get(settings.issuer_url)
    if client is None:
        client = OIDCClient(settings)
        _oidc_clients[settings.issuer_url] = client
    return client


def reset_oidc_clients() -> None:
    """Test helper: drop cached OIDC clients."""
    _oidc_clients.clear()


# ── ASGI auth middleware ──────────────────────────────────────────────────────

EXEMPT_EXACT_PATHS = frozenset({
    "/api/health",
    "/mcp",
})
EXEMPT_PREFIXES = (
    "/api/auth/",
    "/mcp/",
)


def _is_exempt_path(path: str) -> bool:
    if path in EXEMPT_EXACT_PATHS:
        return True
    return path.startswith(EXEMPT_PREFIXES)


def _parse_cookie_header(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name:
            cookies[name] = value
    return cookies


async def _send_json_error(send, status_code: int, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class AuthMiddleware:
    """Pure ASGI middleware enforcing OIDC sessions on all non-exempt routes.

    Disabled (pass-through) when ``AUTH_MODE`` is not ``oidc`` — including all
    frozen EXE builds. Exempt paths: ``/api/health``, ``/api/auth/*``,
    ``/mcp`` and ``/mcp/*`` (protected by the MCP PAT middleware instead).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        try:
            settings = load_auth_settings()
        except RuntimeError:
            # Misconfigured deployment: fail closed rather than expose data.
            await _send_json_error(send, 500, {"detail": "Server authentication is misconfigured."})
            return

        if not settings.enabled:
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        if method == "OPTIONS" or _is_exempt_path(path):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw_cookies = headers.get(b"cookie", b"").decode("latin1")
        cookies = _parse_cookie_header(raw_cookies)
        session_token = cookies.get(settings.cookie_name)
        if not session_token:
            await _send_json_error(send, 401, {"detail": "Authentication required.", "auth": "login_required"})
            return

        claims = _verify_cookie(session_token, settings.session_secret, SESSION_COOKIE_PURPOSE)
        if claims is None:
            await _send_json_error(send, 401, {"detail": "Session expired. Please sign in again.", "auth": "session_expired"})
            return

        if settings.allowed_groups:
            # Live re-check: the session's matched groups must still be allowed.
            session_groups = claims.get("groups") or []
            still_allowed = any(g in set(settings.allowed_groups) for g in session_groups)
            if not still_allowed:
                await _send_json_error(send, 403, {"detail": "Access no longer permitted for your account.", "auth": "forbidden"})
                return

        scope.setdefault("state", {})["user"] = {
            "sub": claims.get("sub"),
            "name": claims.get("name"),
            "email": claims.get("email"),
            "preferred_username": claims.get("preferred_username"),
            "groups": claims.get("groups") or [],
        }
        await self.app(scope, receive, send)


# ── Auth routes ───────────────────────────────────────────────────────────────

def _current_user(request: Request) -> Optional[dict]:
    user = request.scope.get("state", {}).get("user") if "state" in request.scope else None
    if user:
        return user
    # Auth-exempt routes still need the user for /api/auth/status.
    try:
        settings = load_auth_settings()
    except RuntimeError:
        return None
    if not settings.enabled:
        return None
    raw_cookies = request.headers.get("cookie", "")
    cookies = _parse_cookie_header(raw_cookies)
    token = cookies.get(settings.cookie_name)
    if not token:
        return None
    claims = _verify_cookie(token, settings.session_secret, SESSION_COOKIE_PURPOSE)
    if claims is None:
        return None
    if settings.allowed_groups:
        session_groups = claims.get("groups") or []
        if not any(g in set(settings.allowed_groups) for g in session_groups):
            return None
    return {
        "sub": claims.get("sub"),
        "name": claims.get("name"),
        "email": claims.get("email"),
        "preferred_username": claims.get("preferred_username"),
        "groups": claims.get("groups") or [],
    }


def _derive_redirect_uri(request: Request) -> str:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    forwarded_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    scheme = forwarded_proto or request.url.scheme
    host = forwarded_host or request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}/api/auth/callback"


def create_auth_router() -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["auth"])

    @router.get("/status")
    async def auth_status(request: Request):
        try:
            settings = load_auth_settings()
        except RuntimeError as exc:
            return JSONResponse(
                {"enabled": True, "authenticated": False, "provider_name": "SSO", "user": None,
                 "error": str(exc)},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        if not settings.enabled:
            return JSONResponse(
                {"enabled": False, "authenticated": True, "provider_name": None, "user": None},
                headers={"Cache-Control": "no-store"},
            )
        user = _current_user(request)
        return JSONResponse(
            {
                "enabled": True,
                "authenticated": user is not None,
                "provider_name": settings.provider_name,
                "user": user,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/login")
    async def auth_login(request: Request):
        settings = load_auth_settings()
        if not settings.enabled:
            return RedirectResponse(_safe_next_target(request.query_params.get("next")), status_code=302)

        next_target = _safe_next_target(request.query_params.get("next"))
        redirect_uri = settings.redirect_uri or _derive_redirect_uri(request)
        client = get_oidc_client(settings)
        try:
            discovery = await client.discovery()
            authorization_endpoint = client._require_discovery_endpoint("authorization_endpoint")
        except OIDCError as exc:
            logger.error("Cannot start OIDC login: %s", exc)
            return RedirectResponse("/?auth_error=provider_error", status_code=302)

        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        code_verifier = _generate_pkce_verifier()
        tx_token = _sign_cookie(
            {
                "purpose": TX_COOKIE_PURPOSE,
                "state": state,
                "nonce": nonce,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
                "next": next_target,
            },
            settings.session_secret,
            TX_COOKIE_MAX_AGE,
        )

        params = {
            "response_type": "code",
            "client_id": settings.client_id,
            "redirect_uri": redirect_uri,
            "scope": settings.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": _pkce_challenge(code_verifier),
            "code_challenge_method": "S256",
        }
        response = RedirectResponse(f"{authorization_endpoint}?{urlencode(params)}", status_code=302)
        _set_signed_cookie(response, TX_COOKIE_NAME, tx_token, settings, request, "/api/auth", TX_COOKIE_MAX_AGE)
        return response

    @router.get("/callback")
    async def auth_callback(request: Request):
        try:
            settings = load_auth_settings()
        except RuntimeError as exc:
            logger.error("OIDC callback with misconfigured auth: %s", exc)
            return RedirectResponse("/?auth_error=provider_error", status_code=302)
        if not settings.enabled:
            return RedirectResponse("/", status_code=302)

        query = request.query_params
        provider_error = query.get("error")
        if provider_error:
            # Fixed codes only — never reflect provider-controlled text.
            return RedirectResponse("/?auth_error=provider_error", status_code=302)

        code = query.get("code")
        state = query.get("state")
        if not code or not state:
            return RedirectResponse("/?auth_error=auth_failed", status_code=302)

        raw_cookies = request.headers.get("cookie", "")
        cookies = _parse_cookie_header(raw_cookies)
        tx_token = cookies.get(TX_COOKIE_NAME)
        if not tx_token:
            return RedirectResponse("/?auth_error=auth_failed", status_code=302)

        tx_claims = _verify_cookie(tx_token, settings.session_secret, TX_COOKIE_PURPOSE)
        if tx_claims is None:
            return RedirectResponse("/?auth_error=auth_failed", status_code=302)

        expected_state = tx_claims.get("state")
        if not isinstance(expected_state, str) or not hmac.compare_digest(state, expected_state):
            return RedirectResponse("/?auth_error=invalid_state", status_code=302)

        next_target = _safe_next_target(tx_claims.get("next"))
        redirect_uri = tx_claims.get("redirect_uri") or _derive_redirect_uri(request)
        client = get_oidc_client(settings)

        try:
            token_response = await client.exchange_code(
                code,
                tx_claims.get("code_verifier", ""),
                redirect_uri,
            )
            discovery = await client.discovery()
            claims = await client.verify_id_token(
                token_response["id_token"],
                tx_claims.get("nonce", ""),
                discovery,
            )
        except OIDCError as exc:
            logger.warning("OIDC callback failed: %s", exc)
            response = RedirectResponse("/?auth_error=auth_failed", status_code=302)
            _clear_signed_cookie(response, TX_COOKIE_NAME, settings, request, "/api/auth")
            return response

        # Group authorization. Prefer the ID token; fall back to userinfo when
        # the groups claim is absent from the token.
        user_groups = _extract_groups(claims, settings.groups_claim)
        access_token = token_response.get("access_token")
        if not user_groups and access_token and discovery.get("userinfo_endpoint"):
            try:
                userinfo = await client.fetch_userinfo(access_token, claims.get("sub", ""))
                userinfo_groups = _extract_groups(userinfo, settings.groups_claim)
                if userinfo_groups:
                    user_groups = userinfo_groups
            except OIDCError as exc:
                logger.warning("OIDC userinfo fallback failed: %s", exc)

        allowed, matched_groups = _check_allowed_groups(user_groups, settings.allowed_groups)
        if not allowed:
            logger.info("OIDC login denied: user %s lacks any allowed group.", claims.get("sub"))
            response = RedirectResponse("/?auth_error=forbidden", status_code=302)
            _clear_signed_cookie(response, TX_COOKIE_NAME, settings, request, "/api/auth")
            return response

        session_payload = {
            "purpose": SESSION_COOKIE_PURPOSE,
            "sub": claims.get("sub"),
            "name": claims.get("name") or claims.get("nickname") or "",
            "email": claims.get("email") or "",
            "preferred_username": claims.get("preferred_username") or "",
        }
        if settings.allowed_groups:
            # Store only the *matched* allowed groups to keep the cookie small
            # even for users with 100+ IdP groups.
            session_payload["groups"] = matched_groups

        session_token = _sign_cookie(session_payload, settings.session_secret, settings.session_ttl_seconds)
        response = RedirectResponse(next_target, status_code=302)
        _set_signed_cookie(
            response, settings.cookie_name, session_token, settings, request, "/", settings.session_ttl_seconds
        )
        _clear_signed_cookie(response, TX_COOKIE_NAME, settings, request, "/api/auth")
        return response

    @router.post("/logout")
    async def auth_logout(request: Request):
        settings = load_auth_settings()
        logout_url = None
        if settings.enabled and settings.end_session_logout:
            try:
                client = get_oidc_client(settings)
                if client._discovery is None:
                    await client.discovery()
                redirect_uri = settings.redirect_uri or _derive_redirect_uri(request)
                app_root_redirect = redirect_uri.rsplit("/api/auth/", 1)[0] + "/"
                logout_url = client.logout_url(app_root_redirect)
            except OIDCError:
                logout_url = None

        response = JSONResponse({"status": "ok", "logout_url": logout_url}, headers={"Cache-Control": "no-store"})
        _clear_signed_cookie(response, settings.cookie_name, settings, request, "/")
        _clear_signed_cookie(response, TX_COOKIE_NAME, settings, request, "/api/auth")
        return response

    return router