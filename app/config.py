# Environment-based settings. Defaults satisfy the AgentCore Runtime MCP
# contract (0.0.0.0:8000, POST /mcp) with no configuration at all.
"""Configuration for the AgentCore MCP server.

Every value comes from a APP_-prefixed environment variable. Defaults are
chosen so the container satisfies the AgentCore Runtime contract with no
configuration at all.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    # Backend
    api_base_url: str
    api_timeout: int
    # Optional server-wide key. Per-request credentials take precedence; this is
    # the fallback for single-tenant deployments and local development.
    api_key: str | None

    # Transport. These defaults ARE the AgentCore Runtime MCP contract:
    # host 0.0.0.0, port 8000, POST /mcp. Changing them breaks deployment.
    host: str
    port: int
    path: str

    log_level: str


def load_settings() -> Settings:
    return Settings(
        api_base_url=_env("APP_API_BASE_URL", "https://api.APP.EXAMPLE.COM").rstrip("/"),
        api_timeout=_env_int("APP_API_TIMEOUT", 30),
        api_key=os.environ.get("APP_API_KEY") or None,
        host=_env("APP_MCP_HOST", "0.0.0.0"),
        port=_env_int("APP_MCP_PORT", 8000),
        path=_env("APP_MCP_PATH", "/mcp"),
        log_level=_env("APP_LOG_LEVEL", "INFO").upper(),
    )
