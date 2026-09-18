# Design doc preserved from the production build. Hostnames redacted.
# Read this before deploying infra/30-oauth-server.yaml.

# Firebase-backed OAuth for the APP MCP server

Goal: a user adds the server to Claude Code, a browser opens, they sign in with
**any** Firebase method they already use (Google, Apple, email/password), and it
stays connected — tokens refresh silently. That is also the bar for being listed
in the MCP registry.

## Why this is needed

Firebase Auth is not an OAuth authorization server. Its discovery document
(`https://securetoken.google.com/<project>/.well-known/openid-configuration`)
publishes only `issuer` and `jwks_uri` — enough to *validate* a token, with no
`authorization_endpoint`, `token_endpoint`, or `registration_endpoint` to
*obtain* one. So no MCP client can start a login against it.

Something must be the authorization server. We build a thin one over Firebase
rather than adopting Cognito, because Firebase stays the single source of truth
(no user migration) and is free to 50k MAU vs Cognito's 10k.

## What was wrong with the previous implementation

`src/` contains an earlier attempt. Two defects, not one:

1. **Google-only.** `/authorize` hardcodes a redirect to Google
   (`src/server.py:1206`) and the sole exchange is
   `exchange_google_token_for_firebase_token()`
   (`src/utils/token_exchange.py:106`). Apple and email/password users cannot
   log in at all.
2. **Impersonation by email.** That exchange calls
   `lookup_firebase_uid_by_email()` (`src/utils/token_exchange.py:71`) — it
   reads the email from Google's token and mints a Firebase token for whichever
   Firebase account holds that email. The trust chain is "a sibling provider
   asserted an email, therefore issue credentials for this user."

The fix for both is the same: stop proxying one provider and back-deriving a
user. Let Firebase authenticate, and return whatever Firebase issues.

Also worth carrying forward: the old PKCE and auth-code stores are process-local
dicts (`src/utils/pkce.py:18`) with the code's own "use Redis in production"
note. The flow spans three requests, so it breaks across replicas.

## Design

```
Claude Code                  auth.APP.EXAMPLE.COM          Firebase
    |                              (the AS)
    |-- POST /mcp ------------------------------------------------> 401
    |   WWW-Authenticate: resource_metadata=...
    |
    |-- GET /.well-known/oauth-protected-resource ----------------->
    |   { authorization_servers: ["https://auth.APP.EXAMPLE.COM"] }
    |                                          ^ Lambda@Edge rewrite
    |
    |-- GET /.well-known/oauth-authorization-server --> AS metadata
    |-- POST /register (DCR) ------------------> client_id
    |-- GET /authorize?code_challenge=... -----> renders EXISTING
    |                                            Firebase login UI
    |                                              |-- Google ----->|
    |                                              |-- Apple ------>|
    |                                              |-- email/pw --->|
    |                                              <-- ID token +   |
    |                                                  refresh token|
    |<-- 302 ?code=...
    |-- POST /token (code + verifier) ---------> { access_token:  <firebase id token>,
    |                                             refresh_token: <firebase refresh token> }
    |
    |-- POST /mcp  Authorization: Bearer <firebase id token>
    |       -> Gateway validates against securetoken.google.com   [already deployed]
    |       -> container forwards to the backend                       [already deployed]
```

The key property: **the access token we hand out IS a Firebase ID token.** So
the two hops that already work today keep working unchanged — the AgentCore
Gateway authorizer and the backend's `FirebaseAuthorizer` both keep validating
exactly what they validate now. No backend change, no migration.

## What the AS must implement

| Endpoint | Notes |
|---|---|
| `GET /.well-known/oauth-authorization-server` | RFC 8414 metadata |
| `POST /register` | RFC 7591 dynamic client registration — required for a frictionless listed server; without it every user must supply a client id |
| `GET /authorize` | PKCE S256 required (not optional, per OAuth 2.1). Renders the existing Firebase login UI. Accepts and echoes `resource` (RFC 8707) |
| `POST /token` | `authorization_code` + `refresh_token` grants |

Refresh is a straight passthrough to Firebase:
`POST https://securetoken.googleapis.com/v1/token?key=<web-api-key>` with
`grant_type=refresh_token`. Firebase ID tokens last 1 hour; the refresh token is
long-lived, which is what keeps Claude Code connected.

## Where each piece lives

The Nuxt app is `ssr: false` — a client-side SPA with no server runtime — so the
split follows from that:

| Piece | Home | Why |
|---|---|---|
| `/authorize` | page in the existing Nuxt SPA | It is a browser page. `src/services/firebaseAuthService.js` already implements `signInWithGoogle()`, `signInWithApple()` and `signInWithEmail()`, with Capacitor fallbacks for native. The multi-provider login is already built. |
| `/token`, `/register`, `/.well-known/oauth-authorization-server` | new Lambda behind your existing API service | Machine-to-machine endpoints need a server; this matches every other service in the account. |

## Decisions still open

1. **Auth-code + PKCE storage.** DynamoDB with a TTL. Must not repeat the
   in-memory store — the flow spans three requests and any restart or second
   replica breaks it.
2. **Client registration policy.** Open DCR (anyone can register) is what makes
   a listed server painless, but it does mean unbounded client records. TTL
   them, or gate registration.
3. **Refresh-token handling.** Firebase refresh tokens are long-lived and are
   returned to the client verbatim under this design. Decide whether that is
   acceptable or whether the AS should wrap them in its own opaque token it can
   revoke.

## Sequencing

1. Lambda@Edge on the CloudFront distribution rewriting
   `/.well-known/oauth-protected-resource` to advertise our AS. Already
   templated territory — see `infra/20-mcp-server.yaml`.
2. Build the AS endpoints.
3. Verify with `claude mcp add --transport http` and no `--header`, confirming a
   browser login and a silent refresh an hour later.
4. Submit to the MCP registry (`server.json`, `publish.sh` already exist).
