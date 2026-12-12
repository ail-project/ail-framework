# MCP feature handoff

Implemented (see `doc/mcp.md` for the user documentation):

- `bin/lib/mcp/`: `config.py` (settings, URLs, stats, rate limit), `oauth.py` (authorization server), `auth.py` (bearer
  validation), `registry.py` (tool decorator, argument validation, result building), `server.py` (JSON-RPC dispatcher,
  dual-era protocol), `coverage.py` (endpoint -> tool manifest), `tools/*.py` (213 tools).
- `var/www/blueprints/mcp_b.py` (`/mcp`, `/mcp/oauth/*`, `/.well-known/*`; the well-known blueprint has no url prefix),
  registered in `Flask_server.py`.
- Settings UI: `/settings/mcp` (`settings_b.py`, `templates/settings/mcp.html`, sidebar entry), "My MCP connections" card in the
  user profile, consent / error pages in `templates/mcp/`.
- `configs/core.cfg.sample` `[MCP]` (no `update/` script: `Update-conf.py` merges new sections; defaults apply when the
  section is missing).
- Docker: `other_installers/docker/` rewritten (Dockerfile, compose, Caddy TLS proxy, entrypoint, README).

## Storage (keys added)

Kvrocks_DB (no TTL, expiry checked in code): `ail:mcp:config` (hash), `ail:mcp:clients` (hash client_id -> json),
`ail:mcp:grants` (hash grant_id -> json), `ail:mcp:refresh` (hash sha256(refresh token) -> grant_id),
`ail:mcp:grants:{user_id}` (set), `ail:mcp:clients:{client_id}:grants` (set), `ail:mcp:tokens` (hash sha256(access token) -> grant_id, Bearer
access tokens created from the web interface; the grant has `type: pat` and an `expires_at`, 0 = never).
Note: the plan listed `ail:mcp:refresh` as hash -> json; a separate `ail:mcp:grants` hash was used instead so that reuse
detection and revocation by grant are possible. Please confirm these keys.
Redis_Cache: `mcp:enabled`, `mcp:access:*`, `mcp:authcode:*`, `mcp:txn:*`, `mcp:cimd:*` (TTL), `mcp:rl:*`, `mcp:failed:*` (TTL),
`mcp:stats:*` (counters). Redis 5 compatible (no GETDEL; atomic pipeline pop).

## Status / known gaps

- Coverage manifest: 432 endpoints = 383 mapped to 265 tools, 49 exempt (pages, binary downloads, secrets, MCP
  self-administration), 0 `todo:` (see `bin/lib/mcp/coverage.py`).
- Verified: `tests/mcp` (fake Redis, stubbed libraries) and, on a real instance running in the Docker image (Kvrocks,
  Redis, all AIL processes): `tests/mcp_smoke.py` (OAuth flow with dynamic client registration, PKCE, consent,
  protocol, every tool without required arguments, tracker / investigation / cookiejar / submission lifecycles, refresh token
  rotation and revocation) and a sweep calling every one of the 265 tools with dummy arguments (0 internal errors) plus a
  data scenario (submitted text -> item, tags, correlations, tracker matches, Markdown reports, retro hunt, MISP export,
  organisations / users, crawler tasks and settings).
- Known limits: forum creation needs the optional `forum_extractor` package (parser types list is empty without it); the OCR / QR
  modules need the `WITH_OCR=true` Docker build; tools that call external services (VirusTotal, MISP, TheHive, Lacus, Rulezet,
  Meilisearch, Ollama) were not exercised.
- ~265 tools can be heavy for the model context (a read-only token sees ~125, `tools/list` is paginated by 250). A search /
  describe meta tool or toolsets would help.
- Possible follow-ups: personal access tokens issued by the authorization server for clients without OAuth, SSE / progress
  notifications for long tools, per-client scope caps.
