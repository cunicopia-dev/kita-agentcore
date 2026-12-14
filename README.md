# kita-agentcore

A complete, reusable pattern for hosting **FastMCP servers on Amazon Bedrock
AgentCore** — extracted from a production multi-tool deployment. Parameterised
so **a second MCP server is a second stack deploy**.

Part of [KITA](https://github.com/cunicopia-dev/kita) — Keith's Information Technology Architecture, a
micro-SaaS framework. This repo is the *multi-server* agent-serving layer:
one parameterised CloudFormation stack per MCP server, plus a runnable
FastMCP scaffold and a Firebase-backed OAuth authorization server.

## What's inside

```
app/
  server_scaffold.py   FastMCP app: contract, lifespan, credential plumbing,
                       _prune helper, ONE example tool — add yours where marked
  auth.py              per-request credential resolution (X-API-Key >
                       Authorization: Bearer > APP_API_KEY env)
  client.py            pooled httpx backend client, BackendError translation
  config.py            env settings (APP_ prefix); defaults = AgentCore contract
oauth/
  handler.py           OAuth 2.1 authorization server (Lambda, stdlib + boto3)
                       wrapping Firebase — the AS Firebase can't be
infra/
  10-ecr.yaml          ECR repo (deploy FIRST, push arm64 image)
  20-mcp-server.yaml   Runtime + Gateway + CloudFront + Route53 vanity domain
  30-oauth-server.yaml AS: Lambda + HTTP API + DynamoDB (clients/codes, TTL)
docs/
  oauth-design.md      why the AS exists, the flow, open decisions
  mcp-suite-inventory.md  what the pattern was extracted from; registry-manifest
                          pattern for publishing a hosted server without code
Dockerfile             linux/arm64, non-root, no HEALTHCHECK (POST-only /mcp)
requirements.txt       pinned fastmcp + httpx
```

## Spin up a new MCP server

Prerequisites: AWS CLI with a configured profile, Docker (arm64 build —
Apple Silicon works natively), a Route53 hosted zone, a Firebase project.

```bash
# 0. Name your service (lowercase, no hyphens — it lands in resource names)
SVC=myservice
ENV=dev
DOMAIN=mcp.APP.EXAMPLE.COM
ZONE=ZHOSTEDZONEID            # your Route53 hosted-zone id
API=https://api.APP.EXAMPLE.COM
FIREBASE_PROJECT=YOUR_FIREBASE_PROJECT

# 1. Registry for the image (validates at Runtime create time — must exist first)
aws cloudformation deploy --template-file infra/10-ecr.yaml \
  --stack-name APP-ecr-$SVC-$ENV \
  --parameter-overrides ProjectName=$SVC Environment=$ENV

# 2. Add your tools to app/server_scaffold.py, then build + push the ARM64 image
#    (the Dockerfile pins --platform=linux/arm64)
REPO=$(aws cloudformation describe-stacks --stack-name APP-ecr-$SVC-$ENV \
  --query 'Stacks[0].Outputs[?OutputKey==`RepositoryUri`].OutputValue' --output text)
docker build --platform linux/arm64 -t $REPO:latest .
docker push $REPO:latest

# 3. (optional) the OAuth authorization server — skip for API-key-only servers
aws cloudformation deploy --template-file infra/30-oauth-server.yaml \
  --stack-name APP-oauth-$SVC-$ENV \
  --parameter-overrides ProjectName=$SVC Environment=$ENV \
    DomainName=auth.APP.EXAMPLE.COM HostedZoneId=$ZONE \
    AuthorizeUrl=https://APP.EXAMPLE.COM/oauth/authorize \
    FirebaseProjectId=$FIREBASE_PROJECT FirebaseWebApiKey=$FIREBASE_WEB_KEY \
  --capabilities CAPABILITY_NAMED_IAM

# 4. The server itself: Runtime, Gateway, vanity domain
aws cloudformation deploy --template-file infra/20-mcp-server.yaml \
  --stack-name APP-mcp-$SVC-$ENV \
  --parameter-overrides ProjectName=$SVC Environment=$ENV \
    ContainerUri=$REPO:latest DomainName=$DOMAIN \
    HostedZoneId=$ZONE ApiBaseUrl=$API \
    FirebaseProjectId=$FIREBASE_PROJECT \
    AuthorizationServerUrl=https://auth.APP.EXAMPLE.COM \
    AuthorizeUrl=https://APP.EXAMPLE.COM/oauth/authorize \
  --capabilities CAPABILITY_NAMED_IAM
```

MCP clients then point at `https://mcp.APP.EXAMPLE.COM/mcp`.

## Environment shape

Container (`app/config.py` — every value is an `APP_`-prefixed env var):

| Variable | Default | Notes |
|---|---|---|
| `APP_API_BASE_URL` | `https://api.APP.EXAMPLE.COM` | Your backend REST API; every tool call proxies here |
| `APP_API_TIMEOUT` | `30` | Seconds per backend call |
| `APP_API_KEY` | *(unset)* | Fallback key for single-tenant / local dev; per-request credentials take precedence |
| `APP_MCP_HOST` | `0.0.0.0` | Do not change — AgentCore contract |
| `APP_MCP_PORT` | `8000` | Do not change — AgentCore contract |
| `APP_MCP_PATH` | `/mcp` | Do not change — AgentCore contract |
| `APP_LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |

OAuth Lambda (`oauth/handler.py` — set by `infra/30-oauth-server.yaml`):

| Variable | Source |
|---|---|
| `ISSUER` | `https://` + `DomainName` param |
| `AUTHORIZE_URL` | `AuthorizeUrl` param — your browser login page |
| `FIREBASE_API_KEY` | `FirebaseWebApiKey` param — public by design, identifies the project, confers no privilege |
| `FIREBASE_PROJECT_ID` | `FirebaseProjectId` param |
| `CLIENTS_TABLE` / `CODES_TABLE` | DynamoDB tables created by the template |
| `LOG_LEVEL` | `LogLevel` param |

No secrets live in this repo. Shapes only, never values.

## Key design decisions (from production)

- **Stateless HTTP** (`stateless_http=True`): AgentCore routes by
  `Mcp-Session-Id` for microVM affinity; the server keeps no state behind
  it, so any replica serves any request. Cold start ~780ms (FastMCP import
  dominates) vs ~2ms warm — `IdleRuntimeSessionTimeout: 180` balances that.
- **Inbound auth is the platform's**: Gateway validates the JWT; the
  container only *forwards* the caller's credential to the backend
  (`auth.py` precedence: `X-API-Key` header → `Authorization: Bearer` →
  `APP_API_KEY` env). No `?apiKey=` query fallback — credentials in URLs
  end up in access logs.
- **JWT_PASSTHROUGH, not gateway lockdown**: `AllowedWorkloadConfiguration`
  is deliberately unset — it requires a gateway-issued transaction token,
  which is incompatible with forwarding the end user's token. Trade-off:
  end-user identity flows end-to-end; the runtime stays directly reachable
  by ARN but still requires a valid JWT. Harden with SigV4 inbound if you
  prefer the opposite trade.
- **CloudFront Functions serve the OAuth discovery docs** at the edge
  (`/.well-known/oauth-protected-resource`, `/oauth-authorization-server`),
  rewriting AgentCore's defaults (which name the raw gateway host and
  Firebase's `securetoken` issuer — an issuer with no `authorization_endpoint`,
  so logins could never start).
- **The AS issues Firebase ID tokens as access tokens** — gateway authorizer
  and backend validators keep working unchanged, no migration. Auth codes
  are single-use (delete-on-read) in DynamoDB with TTL as backstop; PKCE
  S256 required; refresh is a passthrough to Firebase's token endpoint.
- **`_prune` response hygiene**: strip scores, fetch timestamps, internal
  ids before returning — directory review treated them as debug payload,
  and length is paid out of the caller's context.

## Local development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
APP_API_BASE_URL=http://localhost:3000 APP_API_KEY=dev-key \
  python -m app.server_scaffold
# MCP endpoint: http://localhost:8000/mcp
```

Note: `python -m app.server_scaffold` — the file is intentionally named
`server_scaffold.py` (not `server.py`) so it reads as a starting point, not
a finished server. Rename it when you add your tools.

## Not in this repo

- The domain tools of the source deployment (finance-specific) — the scaffold
  keeps the plumbing they all shared and one example tool.
- The single-server stdio scaffold — that lives in `kita-mcp-server`.
- Anything Profitelligence: brand, data, endpoints, and example payloads were
  scrubbed. What remains is framework.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
If you build on kita-agentcore, keep the NOTICE with your copy.

kita-agentcore is part of [kita](https://github.com/cunicopia-dev/kita), a kit of small parts for building micro-SaaS.
