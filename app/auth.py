# Per-request credential resolution for a FastMCP server on Bedrock AgentCore.
# Inbound JWT validation is the platforms job (AgentCore Runtime/Gateway);
# this module only decides WHICH credential to forward to the backend.
# Extracted from production; adapted to generic APP_ naming.
"""Per-request credential resolution.

AgentCore Runtime validates inbound JWTs before the request reaches this
container, so anything arriving in `Authorization` has already had its issuer,
signature, and expiry checked. This module only decides *which* credential to
forward to the APP backend -- it performs no validation of its own.

Deliberately absent: the query-parameter fallback (?apiKey=...) the previous
server supported. Credentials in a URL end up in access logs, CloudWatch, and
referrer headers. Headers only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fastmcp.server.dependencies import get_http_request

CredentialKind = Literal["api_key", "bearer"]


class MissingCredential(Exception):
    """No usable credential on the request or in the environment."""


@dataclass(frozen=True)
class Credential:
    kind: CredentialKind
    value: str

    def auth_header(self) -> str:
        """Render the Authorization header the APP backend expects."""
        return f"ApiKey {self.value}" if self.kind == "api_key" else f"Bearer {self.value}"


def resolve(fallback_api_key: str | None) -> Credential:
    """Pick the credential for the current request.

    Precedence:
      1. X-API-Key header          -- programmatic / machine callers
      2. Authorization: Bearer     -- end-user JWT, already verified by Runtime
      3. APP_API_KEY env var      -- single-tenant and local development

    The env fallback is what the previous implementation documented but never
    actually did, so a container configured with only APP_API_KEY failed every
    call. See src/utils/auth.py:122 in the legacy server.
    """
    headers = _request_headers()

    api_key = headers.get("x-api-key", "").strip()
    if api_key:
        return Credential("api_key", api_key)

    authorization = headers.get("authorization", "").strip()
    if authorization:
        scheme, _, token = authorization.partition(" ")
        token = token.strip()
        if token and scheme.lower() == "bearer":
            return Credential("bearer", token)
        if token and scheme.lower() == "apikey":
            return Credential("api_key", token)

    if fallback_api_key:
        return Credential("api_key", fallback_api_key)

    raise MissingCredential(
        "No credential supplied. Send an X-API-Key header or an "
        "Authorization: Bearer <token> header."
    )


def _request_headers() -> dict[str, str]:
    """Case-insensitive header lookup, or {} when there is no HTTP request.

    get_http_request() relies on a contextvar that is only populated under an
    HTTP transport, so this returns {} during stdio runs and unit tests.
    """
    try:
        request = get_http_request()
    except Exception:
        return {}
    if request is None:
        return {}
    return {key.lower(): value for key, value in request.headers.items()}
