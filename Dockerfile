# FastMCP on Bedrock AgentCore: linux/arm64 REQUIRED (pinned in FROM so an
# x86 build fails loudly instead of producing an image AgentCore refuses).
# No HEALTHCHECK: /mcp is POST-only and AgentCore probes the runtime itself.
# AgentCore Runtime requires linux/arm64. Pinning the platform in FROM means an
# accidental `docker build` on an x86 machine fails loudly here instead of
# producing an image that AgentCore silently refuses to start.
FROM --platform=linux/arm64 python:3.12-slim AS builder

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM --platform=linux/arm64 python:3.12-slim

COPY --from=builder /install /usr/local

WORKDIR /srv
COPY app/ ./app/

RUN useradd --create-home --uid 1000 APP
USER APP

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_MCP_HOST=0.0.0.0 \
    APP_MCP_PORT=8000 \
    APP_MCP_PATH=/mcp

# The AgentCore MCP contract: 0.0.0.0:8000, POST /mcp.
EXPOSE 8000

# No HEALTHCHECK: /mcp is POST-only and AgentCore probes the runtime itself, so
# a container-level GET healthcheck would only ever report a false failure.

CMD ["python", "-m", "app.server"]
