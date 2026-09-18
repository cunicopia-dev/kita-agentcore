"""Generic FastMCP server scaffold for Amazon Bedrock AgentCore Runtime.

Runtime contract (all hard requirements):
    host 0.0.0.0 | port 8000 | POST /mcp | ARM64 container | streamable HTTP

Stateless by design. AgentCore injects an Mcp-Session-Id header on every
request and routes by it for microVM affinity; this server accepts the header
and keeps no state behind it, so any replica can serve any request.

Inbound authentication is the platform's job. AgentCore Runtime validates JWTs
against the configured discovery URL and answers unauthenticated callers with
a 401 plus the RFC 9728 protected-resource metadata before the request ever
reaches this process. This server is a pure MCP resource server: it reads the
already-verified credential off the request and forwards it to the backend.

Derived from a production 8-tool server; the domain tools were replaced with
one example. Add yours where marked.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from .auth import MissingCredential, resolve
from .client import BackendClient
from .config import Settings, load_settings

SETTINGS: Settings = load_settings()

logging.basicConfig(
    level=getattr(logging, SETTINGS.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("app.mcp")

_backend_client: BackendClient | None = None


def backend() -> BackendClient:
    """The shared, pooled backend client."""
    global _backend_client
    if _backend_client is None:
        _backend_client = BackendClient(SETTINGS)
    return _backend_client


@asynccontextmanager
async def lifespan(_server: FastMCP):
    backend()
    logger.info("Backend %s, MCP on %s:%s%s",
                SETTINGS.api_base_url, SETTINGS.host, SETTINGS.port, SETTINGS.path)
    try:
        yield
    finally:
        if _backend_client is not None:
            await _backend_client.aclose()


mcp = FastMCP(
    "APP",
    version="1.0.0",
    # Keep instructions to a sentence or two: they are prepended to every
    # session, so length is paid for out of the context the tools need.
    instructions=(
        "What this server does, in one or two sentences. "
        "Name the entry-point tools a caller should start with."
    ),
    lifespan=lifespan,
)

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}


async def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve the caller's credential and issue a backend GET."""
    try:
        credential = resolve(SETTINGS.api_key)
    except MissingCredential as exc:
        raise ValueError(str(exc)) from exc
    return await backend().get(path, credential, params)


def _prune(payload: dict[str, Any], *paths: tuple[str, ...]) -> dict[str, Any]:
    """Drop internal bookkeeping the caller has no use for, in place.

    Each path is a sequence of keys ending in the field to remove; a `[]`
    segment maps over a list. Use it to strip debug payload (scores,
    fetch timestamps, internal ids) that would otherwise burn the caller's
    context on every response.
    """
    for path in paths:
        nodes: list[Any] = [payload]
        for segment in path[:-1]:
            following: list[Any] = []
            for node in nodes:
                if segment == "[]":
                    following.extend(x for x in node if isinstance(x, dict))
                elif isinstance(node, dict) and isinstance(child := node.get(segment), (dict, list)):
                    following.append(child)
            nodes = following
        for node in nodes:
            if isinstance(node, dict):
                node.pop(path[-1], None)
    return payload


# ---------------------------------------------------------------------------
# YOUR TOOLS HERE. One @mcp.tool per capability; keep them thin — resolve the
# credential, call the backend, prune the response. Validation and business
# logic live behind the API, not in the MCP layer.
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Example", **READ_ONLY})
async def example(
    q: Annotated[str, Field(min_length=2, description="What to look up")],
    limit: Annotated[int, Field(ge=1, le=100, description="Max results")] = 20,
) -> dict[str, Any]:
    """One-sentence description of what this returns and when to use it.

    Examples:
        example("widgets")
    """
    payload = await _get("/v1/example", {"q": q, "limit": limit})
    return _prune(payload, ("results", "[]", "internal_score"))


def main() -> None:
    mcp.run(
        transport="http",
        host=SETTINGS.host,
        port=SETTINGS.port,
        path=SETTINGS.path,
        stateless_http=True,
        show_banner=False,
    )


if __name__ == "__main__":
    main()
