# Pooled httpx backend client. One AsyncClient per process, shared by all tool
# calls; credentials are per-request headers, never baked into the client.
# Extracted from production; adapted to generic APP_ naming.
"""HTTP client for the APP backend.

One pooled httpx.AsyncClient is created at server startup and shared by every
tool call. The legacy server built (and sometimes failed to close) a fresh
client per invocation -- see commit a27b8cb, "close httpx clients in MCP tool
calls to stop memory leak". Pooling removes that failure mode entirely and
reuses TLS connections across calls.

Credentials are per-request, so they are passed as a header on each call rather
than baked into the client at construction time.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .auth import Credential
from .config import Settings

logger = logging.getLogger(__name__)

USER_AGENT = "APP-mcp-agentcore/1.0"


class BackendError(Exception):
    """A backend call failed in a way the caller should see."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class BackendClient:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._client = httpx.AsyncClient(
            base_url=settings.api_base_url,
            timeout=settings.api_timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get(
        self,
        path: str,
        credential: Credential,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """GET `path` on the backend and return the decoded JSON body."""
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}

        try:
            response = await self._client.get(
                path,
                params=clean_params,
                headers={"Authorization": credential.auth_header()},
            )
        except httpx.TimeoutException as exc:
            raise BackendError(
                f"APP API timed out after {self._settings.api_timeout}s"
            ) from exc
        except httpx.HTTPError as exc:
            raise BackendError(f"Could not reach the APP API: {exc}") from exc

        if response.is_success:
            try:
                return response.json()
            except ValueError as exc:
                raise BackendError("Backend returned a non-JSON response") from exc

        raise translate_error(response)


def translate_error(response: httpx.Response) -> BackendError:
    """Convert a failed backend response into the error an agent will read.

    TODO: decide the policy here -- this is a product decision, not a
    plumbing one, so the current implementation is a placeholder.

    Whatever this returns is fed straight back to the calling LLM, which will
    act on it. The trade-offs:

      * Pass the backend body through verbatim. Maximum debuggability, but
        leaks internal detail (stack traces, table names, upstream vendor
        names) to anyone with an API key, and a long body burns context.
      * Map status codes to fixed, friendly sentences. Safe and cheap, but an
        agent hitting a 422 learns nothing about *which* argument was wrong and
        will usually retry the same bad call.
      * Hybrid: trust 4xx bodies (the caller caused it, and the detail helps
        them self-correct) and replace 5xx bodies with a generic message plus a
        request id for your logs.

    Worth deciding explicitly: on 401/403, should the agent be told to
    re-authenticate, or is that an invitation to loop?
    """
    detail = response.text.strip()
    if len(detail) > 500:
        detail = detail[:500] + "..."
    logger.warning("Backend %s on %s: %s", response.status_code, response.url.path, detail)
    return BackendError(
        f"APP API returned {response.status_code}: {detail or 'no detail'}",
        status_code=response.status_code,
    )
