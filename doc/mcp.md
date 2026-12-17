# MCP (Model Context Protocol) server

AIL embeds an MCP server so that AI agents (Claude, Cursor, VS Code, custom agents ...) can read and drive AIL. It runs in
the AIL Flask application (no extra process or port) and uses the Streamable HTTP transport (stateless, JSON responses).
Authentication uses a built-in OAuth 2.1 authorization server backed by the AIL users (password + 2FA).

## Enable it

1. Set the public HTTPS URL of AIL in `configs/core.cfg` (Docker: `AIL_PUBLIC_URL`):

```ini
[MCP]
public_url = https://ail.example.com
```

   Remote clients require HTTPS (TLS reverse proxy, see `other_installers/docker`). If `public_url` is empty,
   `[Notifications] ail_domain` is used.
2. Log in as an administrator, open **Settings > MCP** and click **Enable MCP**. The page shows the endpoints, the
   protocol versions, the allowed scopes, the registered clients, the active grants (revocable), the call statistics and
   the list of tools.
3. Add `https://ail.example.com/mcp` to the agent. Example: `claude mcp add --transport http ail https://ail.example.com/mcp`.

## Installation methods

All the installers use the same three building blocks, so that MCP works identically everywhere:

| Block | What it does |
|---|---|
| `bin/MCP_Setup.py` | `configure` (writes `core.cfg`: public URL, Flask host/port/TLS), `enable`, `disable`, `scopes`, `settings`, `status` |
| `other_installers/proxy/` | Caddy reverse proxy (`install-proxy.sh`, `Caddyfile` shared with Docker), nginx example |
| `other_installers/systemd/` | `ail.service` (AIL starts at boot) and `install-service.sh` |

| Installation | HTTPS + public URL | Start at boot | Enable MCP |
|---|---|---|---|
| Docker (`other_installers/docker`) | `AIL_DOMAIN`, `AIL_PUBLIC_URL` in `.env` (Caddy container) | `restart: unless-stopped` | Settings > MCP, or `AIL_MCP_ENABLE=true`, `AIL_MCP_SCOPES=write` |
| Native Debian/Ubuntu (`installing_deps.sh`) | `AIL_INSTALL_PROXY_DOMAIN=...` or `install-proxy.sh --domain ...` | `AIL_INSTALL_SERVICE=1` or `install-service.sh` | Settings > MCP, or `bin/MCP_Setup.py enable` |
| LXD (`other_installers/LXD/INSTALL.sh`) | `--domain`, `--proxy`, `--public-url` | installed by default (`--no-service` to skip) | `--enable-mcp` |
| CentOS/RHEL (`centos_installing_deps.sh`) | same variables as `installing_deps.sh` | same | same |
| Ansible (`other_installers/ansible`) | `ail_domain`, `ail_install_proxy`, `ail_public_url` | `ail_install_service` | `ail_enable_mcp`, `ail_mcp_scopes` |

Without a proxy (local tests only) AIL serves `https://localhost:7000` with the certificate of `tools/gen_cert`; the MCP client must
trust `tools/gen_cert/rootCA.crt`. Check an installation with `bin/MCP_Setup.py status` (it also probes the metadata endpoint) and
`tests/mcp_smoke.py`.

Troubleshooting: the proxy must keep the `Authorization` header and must not buffer responses; `public_url` must be the URL seen by the client
(without `[Flask] baseUrl`); on SELinux hosts allow the proxy to reach AIL (`setsebool -P httpd_can_network_connect 1`);
`screen -ls` of the service needs `SCREENDIR=/run/ail-screen`.

MCP is disabled by default. When disabled, `/mcp`, `/.well-known/oauth-*` and `/mcp/oauth/*` return 404 and the
issued tokens are rejected immediately.

## Authorization (OAuth 2.1)

| Endpoint | Standard |
|---|---|
| `/.well-known/oauth-protected-resource/mcp` | RFC 9728 |
| `/.well-known/oauth-authorization-server` | RFC 8414 (with `iss` response parameter, RFC 9207) |
| `/mcp/oauth/authorize` | authorization code + PKCE (`S256` only), resource indicator (RFC 8707) |
| `/mcp/oauth/token` | `authorization_code` and `refresh_token` (rotation, reuse revokes the grant) |
| `/mcp/oauth/revoke` | RFC 7009 |
| `/mcp/oauth/register` | RFC 7591 Dynamic Client Registration (optional, can be disabled) |
| client id = HTTPS URL | OAuth Client ID Metadata Documents (fetched through an SSRF-safe public-only HTTP client) |

- Public clients only (`token_endpoint_auth_method=none`); redirect URIs: `https`, loopback `http` (any port) or a
  private-use scheme (`cursor://`, `vscode://` ...).
- Access tokens (15 min) are opaque, hashed in Redis_Cache and bound to the MCP resource (`aud`). Refresh tokens (30 days,
  rotated at each use) are hashed in Kvrocks. Only tokens issued by this server are accepted (no token passthrough).
- The user logs in with the usual AIL login (and 2FA) and approves a consent screen listing the scopes; each scope can be
  unticked.
- Every request is re-checked: grant still active, user not disabled, role, instance scope policy.
- Errors follow RFC 6750: `401` + `WWW-Authenticate: Bearer resource_metadata=...`, `403 insufficient_scope`.

## Access tokens (Bearer)

For clients that can not run the OAuth flow, a user can create a long-lived **access token** (a Bearer token issued by the
same authorization server) from their profile (**My MCP connections > New access token**) or, for administrators, from
**Settings > MCP**:

- name, scopes (limited to the user role and to the instance policy) and lifetime (7, 30, 90, 365 days or never);
- the token (`ailmcp_...`) is displayed **once**; only its SHA-256 hash is stored;
- send it as `Authorization: Bearer <token>`, e.g. `claude mcp add --transport http ail https://ail.example.com/mcp --header "Authorization: Bearer <token>"`;
- it is bound to the MCP resource, listed (with last use and expiry) next to the OAuth grants, and revoked from the same
  place; it stops working when the user is disabled / deleted, when the role no longer allows its scopes, or when
  **Access tokens (Bearer)** is switched off in **Settings > MCP**;
- tokens can only be created from the web interface (an agent can not mint tokens).

## Scopes and roles

| Scope | Content | Minimum AIL role |
|---|---|---|
| `ail:read` | read objects, search, correlations, trackers, statistics | read_only |
| `ail:write` | create / edit: crawler tasks, tags, trackers, investigations, imports | user |
| `ail:delete` | delete data (destructive) | user (AIL ACL still applies) |
| `ail:admin` | users, organisations, system settings, AIL-to-AIL sync (destructive) | admin |

The effective permission is the intersection of the granted scopes, the instance policy (Settings > MCP: `ail:write`
is allowed by default, `ail:delete` and `ail:admin` are **off by default**) and the AIL role / organisation ACL of the
user (the tools call the same `api_*` library functions, with the same ACL checks, as the web interface and REST API).
The role `user_no_api` can not use MCP. Each tool declares MCP annotations (`readOnlyHint`, `destructiveHint`).

## Protocol

Dual-era Streamable HTTP, stateless:
- revision `2026-07-28`: per-request `_meta`, `MCP-Protocol-Version` / `Mcp-Method` / `Mcp-Name` headers validated
  (`HeaderMismatch` -32020, `UnsupportedProtocolVersion` -32022), `server/discover`, `resultType`, cache hints;
- revisions `2025-11-25`, `2025-06-18`, `2025-03-26`: `initialize` handshake (no session id), notifications return 202.

Supported methods: `server/discover`, `initialize`, `ping`, `tools/list` (filtered by scope and role, paginated),
`tools/call`, `resources/templates/list`, `resources/read` (`ail://object/{global_id}`), `prompts/list`, `prompts/get`.
Not implemented: SSE streams, `subscriptions/listen`, sampling / elicitation.
The `Origin` header is validated (public URL origin + `allowed_origins`). Requests are limited to 1 MB and to
`rate_limit_per_minute` calls per user; tool results are truncated at `max_response_bytes`.

## Prompt injection

AIL stores untrusted data (crawled sites, chats, leaks). Tools returning such content are marked `untrusted`: their result
starts with a notice telling the agent to treat the content as data only, and the server instructions ask the client to
confirm destructive calls with the user. Use the minimum scopes, keep `ail:delete` / `ail:admin` disabled unless needed
and prefer clients that ask the user to confirm tool calls. Secrets (API keys, passwords, OTP secrets, integration
credentials) are never returned by the tools.

## Tools

265 tools, prefixed `ail_`, grouped by domain (`bin/lib/mcp/tools/`): core, objects (+ browse, content, diff,
descriptions), tags / taxonomies / galaxies, trackers and retro hunts, investigations, crawlers (tasks, schedules, domains,
cookiejars, blacklist, interactive captures, settings), chats, forums (+ administration), users / organisations,
AIL-to-AIL sync, MISP / TheHive exports, submissions, subtype objects, decoded, PDF, settings (passive DNS / SSH,
Meilisearch, MISP modules, imports). Every web route is covered by a tool or explicitly exempt (pages, binary downloads,
secrets, MCP self-administration).

The web interface routes are mapped to tools in `bin/lib/mcp/coverage.py` (a tool, or `exempt:` for pages / binaries /
secrets; `todo:` is also accepted for work in progress), and `tests/test_mcp_coverage.py` fails when a new route is not listed. Add a tool in a module of
`bin/lib/mcp/tools/` with the `@tool(...)` decorator (`bin/lib/mcp/registry.py`) and list the module in
`TOOL_MODULES` (`bin/lib/mcp/server.py`).

## Configuration (`[MCP]` in `configs/core.cfg`)

`public_url`, `access_token_ttl`, `refresh_token_ttl`, `auth_code_ttl`, `max_response_bytes`, `max_clients`,
`rate_limit_per_minute`, `allowed_origins` (see `configs/core.cfg.sample`). The on/off switch and the policy toggles are
stored in the database and managed from the web interface.

## Tests

```bash
# self-contained (fake Redis, stubbed libraries), run separately from the other tests
pip install fakeredis flask flask-login pytest
python -m pytest tests/mcp
# in a configured AIL environment
python -m pytest tests/test_mcp_coverage.py
```

End-to-end check against a running instance (OAuth flow with dynamic client registration, protocol, every tool without
required arguments, create / read / delete lifecycles). MCP must be enabled with the scopes to test:

```bash
python3 tests/mcp_smoke.py --base-url http://127.0.0.1:7000 --user admin@admin.test --password '<password>'
```
