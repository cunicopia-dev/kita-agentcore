# MCP suite inventory

Every MCP-shaped asset found in the source platform, verified to exist.

## 1. `mcp-server/agentcore/` — the live server (source monorepo)

**Status**: current generation, deployed at `https://mcp.APP.EXAMPLE.COM/mcp`.

- **What**: stateless FastMCP (v3.4.5) server on **Amazon Bedrock AgentCore
  Runtime** — a thin, read-only layer over a REST API. 8 tools: `pulse`
  (market snapshot), `investigate` (entity research), `screen` (opportunity
  scan), `assess` (position health), `institutional` (13F intel), `search`
  (full-text), `graph` (knowledge-graph traverse), `account_status`.
- **Layout**: `app/server.py` (tools + entrypoint), `app/auth.py`
  (per-request credential resolution), `app/client.py` (pooled httpx backend
  client), `app/config.py` (env settings), `oauth/handler.py` (OAuth 2.1
  authorization server, Lambda, stdlib-only + boto3), `infra/10-ecr.yaml`,
  `infra/20-mcp-server.yaml` (Runtime + Gateway + CloudFront + Route53),
  `infra/30-oauth-server.yaml` (AS: Lambda + API Gateway + DynamoDB),
  `docs/` (oauth design, tool reference, directory submission packet),
  `Dockerfile` (linux/arm64), `requirements.txt` (pinned).
- **Architecture**: MCP client → CloudFront (vanity domain, serves OAuth
  discovery docs via Lambda@Edge-style CloudFront Functions) → AgentCore
  Gateway (validates Firebase JWT) → AgentCore Runtime (arm64 container,
  JWT passthrough) → backend REST API. Login runs against a separate AS
  (`auth.APP.EXAMPLE.COM`) that wraps Firebase, because Firebase publishes
  no `authorization_endpoint`; the access token **is** a Firebase ID token,
  so gateway and backend validators work unchanged.
- **Reuse**: this is what `scaffold/` is extracted from.

## 2. Public registry-manifest repo

**Status**: registry-manifest repo only — **no server code**.

Contains `server.json` (MCP registry manifest, schema
`2025-12-11`, name `io.github.APP/mcp-server`, version 2.2.2,
`remotes: [{type: streamable-http, url: https://mcp.APP.EXAMPLE.COM/mcp}]`),
`README.md`, `SECURITY.md`, `CONTRIBUTING.md`, `.mcp.json`, `artifacts/`,
`assets/`. It is the public listing entry that points at the hosted
AgentCore deployment above — the pattern for "publish a hosted MCP server
to the registry without publishing its code."

## 3. Archived manifest snapshot (private)

**Status**: identical manifest-only structure (same file SHAs as #2) —
a snapshot of the previous registry generation. No code.

## 4. Legacy server (pre-AgentCore)

Referenced in `docs/oauth-design.md` and the `aws/` templates; the code
itself is gone from the source monorepo (`mcp-server/` has no `src/` anymore).

- **Hosting**: `aws/mcp-alb.yaml` (internet-facing ALB),
  `aws/mcp-hosting-ec2.yaml` (ECS on EC2), `aws/bench/mcp-hosting-ecs.yaml`,
  `aws/ecr/ecr-mcp-server.yaml`, `aws/ecr/` siblings.
- **Earlier OAuth attempt** (per oauth-design.md): Google-only `/authorize`,
  minted Firebase tokens from a Google-asserted email (impersonation-by-email
  flaw), process-local PKCE/code stores (broke across replicas). Both defects
  are what the AgentCore-era `oauth/handler.py` was written to fix.
- **Client config pattern**: `mcp-server/config/mcp_config.schema.json` +
  `mcp_config.example.json` — JSON-schema'd client config (api base_url /
  timeout / retry, auth method api_key|oauth, server mode stdio, tool
  categories + limits + cache TTL). Usable as a client-side config pattern.

## Shared scaffolding across generations

| Piece | Generations | Notes |
|---|---|---|
| `server.json` registry manifest | #2, #3 | Public listing without code |
| `README`/`SECURITY`/`CONTRIBUTING` | monorepo `mcp-server/`, #2, #3 | Same doc set |
| `.mcp.json` | monorepo root, #2 | Local MCP client wiring |
| Credential precedence (header → bearer → env) | legacy → agentcore | Kept, minus the `?apiKey=` query fallback (dropped: credentials in URLs land in logs) |
| Pooled backend client | agentcore (fix for legacy per-call client leak, commit `a27b8cb`) | — |

## What was NOT found

- No Bedrock *AgentCore* "agent runtime" beyond the MCP hosting — despite the
  directory name, `agentcore/` is an MCP-on-AgentCore deployment, not an
  autonomous agent framework. The multi-*server* pattern (one parameterised
  stack per server) is the reusable unit, not multi-agent orchestration.
- The legacy Python server code (`src/server.py`, `src/utils/*`) is deleted;
  only its hosting templates and the design doc's critique survive.
