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

## Installation methods (shared building blocks)

All the installers rely on the same pieces, see the table in `doc/mcp.md`:
- `bin/MCP_Setup.py` (`configure | enable | disable | scopes | settings | status`), `[Flask] tls` in `core.cfg`.
- `other_installers/proxy/` (Caddy `install-proxy.sh`, `Caddyfile` shared with Docker, nginx example) and
  `other_installers/systemd/` (`ail.service`, `install-service.sh`).
- `installing_deps.sh` (`AIL_SKIP_PACKAGES`, `AIL_INSTALL_PROXY_DOMAIN`, `AIL_INSTALL_SERVICE`, `AIL_PUBLIC_URL`), `install_virtualenv.sh`
  (`AIL_PYTHON`, `AIL_WITHOUT_OCR`, setuptools/wheel, tlsh via pip), `requirements.txt` (`shapely`).
- Docker, LXD (`INSTALL.sh` flags, `build/build.sh`), CentOS/RHEL (`centos_installing_deps.sh` rewritten on top of `installing_deps.sh`) and Ansible
  (role `ail-host` rewritten) use them. CI runs `tests/mcp`, the route coverage test and `tests/mcp_smoke.py`.

Verification done on this host (24 GB disk, so Kvrocks was NOT recompiled in the native / Rocky / Ansible tests: a prebuilt
binary replaced `kvrocks/x.py`; everything else ran for real):
- Ubuntu 24.04 container with systemd: `installing_deps.sh` + `AIL_INSTALL_PROXY_DOMAIN` + `AIL_INSTALL_SERVICE=1`, then
  `MCP_Setup.py enable/scopes/status` and `tests/mcp_smoke.py` through Caddy (internal CA): 0 failures; `systemctl restart/stop ail` OK;
  `pytest tests/mcp` 28 passed, `tests/test_mcp_coverage.py` 3 passed.
- Ansible role (`ansible-core` 2.21): syntax check and a real run on that container (install task skipped through the `.ansible_installed`
  marker): proxy, service, configuration and MCP enablement OK.
- Rocky Linux 9: `centos_installing_deps.sh` package step (EPEL/CRB, Python 3.11, `libstdc++-static` needed by Kvrocks), Redis, tlsh,
  pgpdump, YARA (self-tests fail with OpenSSL 3: now non-fatal), the Kvrocks CMake configuration, the Python 3.11 virtualenv and the
  certificates. The databases could not be started there (the prebuilt Kvrocks of the harness is an Ubuntu binary, glibc too recent for EL9),
  so MCP itself was not run on Rocky.
- Not run: LXD (`INSTALL.sh`, `build/build.sh` only checked with `bash -n` and shellcheck, LXD is not installed here); a full Kvrocks compilation
  outside Docker; OCR build (`AIL_WITHOUT_OCR` was used).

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
