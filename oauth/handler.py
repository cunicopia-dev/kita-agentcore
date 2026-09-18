"""OAuth 2.1 authorization server backed by Firebase.

Firebase Auth is not an authorization server -- its discovery document publishes
only `issuer` and `jwks_uri`, so a client can validate a token but has no way to
start a login. This service supplies the missing half while leaving Firebase as
the identity provider: the access token handed to clients IS a Firebase ID
token, so every downstream validator (the AgentCore Gateway authorizer, the
backend's FirebaseAuthorizer) keeps working unchanged.

Endpoints:
    GET  /.well-known/oauth-authorization-server   RFC 8414 metadata
    POST /register                                 RFC 7591 dynamic registration
    POST /authorize/complete                       called by the login page
    POST /token                                    authorization_code + refresh_token

The browser-facing /authorize lives in the Nuxt SPA, which already knows how to
sign a user in with Google, Apple, or email+password. That page collects the
Firebase tokens and posts them here to be exchanged for an authorization code.

No third-party dependencies: Firebase ID tokens are verified by calling
Identity Toolkit rather than by validating signatures locally, which keeps this
to the standard library.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

ISSUER = os.environ["ISSUER"]
AUTHORIZE_URL = os.environ["AUTHORIZE_URL"]
FIREBASE_API_KEY = os.environ["FIREBASE_API_KEY"]
FIREBASE_PROJECT_ID = os.environ["FIREBASE_PROJECT_ID"]
CLIENTS_TABLE = os.environ["CLIENTS_TABLE"]
CODES_TABLE = os.environ["CODES_TABLE"]

AUTH_CODE_TTL = 300          # 5 minutes; RFC 6749 recommends <= 10
REGISTRATION_TTL = 90 * 86400

_ddb = boto3.resource("dynamodb")
_clients = _ddb.Table(CLIENTS_TABLE)
_codes = _ddb.Table(CODES_TABLE)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _respond(status: int, body: dict, extra_headers: dict | None = None) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Cache-Control": "no-store",
        # MCP clients are browser- and CLI-based and call these cross-origin.
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    }
    headers.update(extra_headers or {})
    return {"statusCode": status, "headers": headers, "body": json.dumps(body)}


def _error(status: int, code: str, description: str) -> dict:
    """RFC 6749 §5.2 error shape."""
    logger.warning("oauth error %s: %s", code, description)
    return _respond(status, {"error": code, "error_description": description})


def _parse_body(event: dict) -> dict:
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    ctype = ""
    for k, v in (event.get("headers") or {}).items():
        if k.lower() == "content-type":
            ctype = v or ""
    if "application/json" in ctype:
        try:
            return json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
    return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode())
        except Exception:
            return exc.code, {}
    except urllib.error.URLError as exc:
        logger.error("upstream unreachable: %s", exc)
        return 503, {}


def _verify_firebase_id_token(id_token: str) -> dict | None:
    """Confirm a Firebase ID token is genuine and return its user record.

    Identity Toolkit does the signature, expiry, and project checks for us. The
    login page is untrusted input -- without this, anyone could POST an
    arbitrary token to /authorize/complete and be issued a code for it.
    """
    status, body = _post_json(
        f"https://identitytoolkit.googleapis.com/v1/accounts:lookup?key={FIREBASE_API_KEY}",
        {"idToken": id_token},
    )
    if status != 200:
        return None
    users = body.get("users") or []
    return users[0] if users else None


def _pkce_matches(verifier: str, challenge: str) -> bool:
    """OAuth 2.1 requires S256; the `plain` method is deliberately unsupported."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return secrets.compare_digest(computed, challenge)


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------

def metadata(_event: dict) -> dict:
    return _respond(200, {
        "issuer": ISSUER,
        "authorization_endpoint": AUTHORIZE_URL,
        "token_endpoint": f"{ISSUER}/token",
        "registration_endpoint": f"{ISSUER}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["openid", "email", "profile"],
    })


def register(event: dict) -> dict:
    """RFC 7591 dynamic client registration, open by policy.

    Open registration is what lets a listed MCP server be added without the user
    pasting a client id. Clients are public (no secret) because MCP clients are
    CLIs and desktop apps that cannot keep one -- PKCE is what actually binds
    the authorization code to the requester.
    """
    body = _parse_body(event)
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return _error(400, "invalid_redirect_uri", "redirect_uris is required")

    for uri in redirect_uris:
        parsed = urllib.parse.urlparse(uri)
        # Loopback is how CLI clients receive the callback; everything else must
        # be https so the code cannot be intercepted in transit.
        is_loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if parsed.scheme != "https" and not is_loopback:
            return _error(400, "invalid_redirect_uri", f"{uri} must be https or loopback")

    client_id = f"mcp_{secrets.token_urlsafe(24)}"
    now = int(time.time())
    _clients.put_item(Item={
        "client_id": client_id,
        "redirect_uris": redirect_uris,
        "client_name": body.get("client_name", "unknown"),
        "created_at": now,
        "expires_at": now + REGISTRATION_TTL,
    })
    return _respond(201, {
        "client_id": client_id,
        "client_id_issued_at": now,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    })


def authorize_complete(event: dict) -> dict:
    """Exchange a Firebase login for an authorization code.

    Called by the login page after the user signs in. Everything here is
    attacker-controllable, so the Firebase token is verified against Identity
    Toolkit and the redirect_uri is checked against the registration.
    """
    body = _parse_body(event)
    for field in ("client_id", "redirect_uri", "code_challenge", "firebase_id_token", "firebase_refresh_token"):
        if not body.get(field):
            return _error(400, "invalid_request", f"{field} is required")

    if body.get("code_challenge_method", "S256") != "S256":
        return _error(400, "invalid_request", "code_challenge_method must be S256")

    client = _clients.get_item(Key={"client_id": body["client_id"]}).get("Item")
    if not client:
        return _error(400, "invalid_client", "unknown client_id")

    # Exact match only. Prefix matching here is a classic redirect hijack.
    if body["redirect_uri"] not in client.get("redirect_uris", []):
        return _error(400, "invalid_request", "redirect_uri does not match registration")

    user = _verify_firebase_id_token(body["firebase_id_token"])
    if not user:
        return _error(401, "access_denied", "Firebase ID token is not valid")

    code = secrets.token_urlsafe(32)
    _codes.put_item(Item={
        "code": code,
        "client_id": body["client_id"],
        "redirect_uri": body["redirect_uri"],
        "code_challenge": body["code_challenge"],
        "id_token": body["firebase_id_token"],
        "refresh_token": body["firebase_refresh_token"],
        "uid": user.get("localId"),
        "email": user.get("email"),
        "expires_at": int(time.time()) + AUTH_CODE_TTL,
    })
    logger.info("issued code for uid=%s client=%s", user.get("localId"), body["client_id"])
    return _respond(200, {"code": code, "state": body.get("state")})


def token(event: dict) -> dict:
    body = _parse_body(event)
    grant = body.get("grant_type")
    if grant == "authorization_code":
        return _token_authorization_code(body)
    if grant == "refresh_token":
        return _token_refresh(body)
    return _error(400, "unsupported_grant_type", f"unsupported grant_type: {grant!r}")


def _token_authorization_code(body: dict) -> dict:
    code = body.get("code")
    verifier = body.get("code_verifier")
    if not code or not verifier:
        return _error(400, "invalid_request", "code and code_verifier are required")

    # Delete-on-read: an authorization code is single-use, and returning the
    # old attributes lets us detect nothing else raced us to it.
    try:
        item = _codes.delete_item(
            Key={"code": code}, ReturnValues="ALL_OLD"
        ).get("Attributes")
    except Exception:
        logger.exception("code lookup failed")
        return _error(500, "server_error", "could not redeem code")

    if not item:
        return _error(400, "invalid_grant", "code is unknown, already used, or expired")

    # DynamoDB TTL deletion is eventual, so check the expiry ourselves.
    if int(item.get("expires_at", 0)) < int(time.time()):
        return _error(400, "invalid_grant", "code has expired")

    if body.get("client_id") and body["client_id"] != item["client_id"]:
        return _error(400, "invalid_grant", "code was issued to a different client")

    if body.get("redirect_uri") and body["redirect_uri"] != item["redirect_uri"]:
        return _error(400, "invalid_grant", "redirect_uri does not match the request")

    if not _pkce_matches(verifier, item["code_challenge"]):
        return _error(400, "invalid_grant", "PKCE verification failed")

    return _respond(200, {
        "access_token": item["id_token"],
        "token_type": "Bearer",
        "expires_in": 3600,          # Firebase ID tokens are valid for one hour
        "refresh_token": item["refresh_token"],
        "scope": "openid email profile",
    })


def _token_refresh(body: dict) -> dict:
    """Refresh straight against Firebase.

    The refresh token we hand out is Firebase's own, so this is a passthrough.
    The trade-off is that we cannot revoke a session independently of Firebase;
    revoking has to happen there.
    """
    refresh_token = body.get("refresh_token")
    if not refresh_token:
        return _error(400, "invalid_request", "refresh_token is required")

    status, result = _post_json(
        f"https://securetoken.googleapis.com/v1/token?key={FIREBASE_API_KEY}",
        {"grant_type": "refresh_token", "refresh_token": refresh_token},
    )
    if status != 200:
        return _error(400, "invalid_grant", "refresh token was rejected by Firebase")

    return _respond(200, {
        "access_token": result["id_token"],
        "token_type": "Bearer",
        "expires_in": int(result.get("expires_in", 3600)),
        "refresh_token": result.get("refresh_token", refresh_token),
        "scope": "openid email profile",
    })


ROUTES = {
    ("GET", "/.well-known/oauth-authorization-server"): metadata,
    ("GET", "/.well-known/openid-configuration"): metadata,
    ("POST", "/register"): register,
    ("POST", "/authorize/complete"): authorize_complete,
    ("POST", "/token"): token,
}


def handler(event: dict, _context) -> dict:
    ctx = event.get("requestContext", {}).get("http", {})
    method = ctx.get("method", event.get("httpMethod", "GET"))
    path = ctx.get("path", event.get("path", "/")).rstrip("/") or "/"

    if method == "OPTIONS":
        return _respond(204, {})

    route = ROUTES.get((method, path))
    if not route:
        return _error(404, "not_found", f"no route for {method} {path}")
    try:
        return route(event)
    except Exception:
        logger.exception("unhandled error on %s %s", method, path)
        return _error(500, "server_error", "internal error")
