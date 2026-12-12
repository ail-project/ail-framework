AIL in Docker (with TLS reverse proxy and MCP)
==============================================

The stack runs AIL (Redis, Kvrocks, the processing modules and the web interface in one container) behind a
[Caddy](https://caddyserver.com/) TLS reverse proxy. Data and configuration live on the `ail-data` volume.

Requirements: Docker Engine with the Compose plugin (`docker compose`), a git clone of AIL (the build uses the git
metadata for the submodules and the version) and Internet access during the build. The first build is long (about
30 minutes: Kvrocks, Redis and YARA are compiled) and needs about 10 GB of free disk space.

The OCR and QR code modules need PyTorch (several GB) and are **not** installed by default. Build with
`WITH_OCR=true` (in `.env`, or `--build-arg WITH_OCR=true`) to include them.

1. Configure
------------

```bash
cd other_installers/docker
cp .env.example .env
# AIL_DOMAIN     public DNS name of the server (localhost for a local test)
# AIL_PUBLIC_URL https://<AIL_DOMAIN>, the OAuth issuer and MCP base URL seen by the AI agents
```

For a public DNS name, Caddy obtains a Let's Encrypt certificate automatically (ports 80 and 443 must be reachable).
With `localhost`, Caddy uses its own local CA.

2. Build and start
------------------

```bash
docker compose up -d --build
docker compose logs -f ail     # the first start prints the default admin password (admin@admin.test)
```

AIL is then available on `https://<AIL_DOMAIN>/`. Change the default password at the first login. The AIL web port
(7000) is only reachable through the proxy.

3. Enable MCP
-------------

1. Log in as an administrator and open `Settings > MCP`.
2. Click **Enable MCP**. Enable the scopes you want to allow (`ail:write`, `ail:delete`, `ail:admin` are disabled by
   default, `ail:read` is always available).
3. Add the endpoint shown on the page to your AI agent, for example:

```bash
claude mcp add --transport http ail https://<AIL_DOMAIN>/mcp
```

The agent discovers the OAuth authorization server by itself and opens the AIL login and consent page.
See [doc/mcp.md](../../doc/mcp.md).

Build in two steps (optional)
-----------------------------

Docker may garbage-collect the long compilation steps from its build cache when disk space is low. To keep the compiled
components as a tagged image:

```bash
docker build -f other_installers/docker/Dockerfile --target native -t ail-native:build .
docker build -f other_installers/docker/Dockerfile --build-arg NATIVE=ail-native:build -t ail-framework:local .
```

Operations
----------

```bash
docker compose ps                         # health
docker compose exec ail bash -lc 'cd /opt/AIL && ./bin/LAUNCH.sh -h'
docker compose down                       # stop (the data is kept)
docker compose down -v                    # stop and DELETE all the data (volumes)
```

Configuration is stored in the `ail-data` volume (`/data/core.cfg`). The environment variables `AIL_PUBLIC_URL`,
`AIL_FLASK_HOST` and `AIL_FLASK_PORT` are applied to it at each start with `bin/MCP_Setup.py configure` (the same command as the other installation
methods, see `doc/mcp.md`). `AIL_MCP_ENABLE=true` and `AIL_MCP_SCOPES=write,delete` in `.env` enable MCP and choose the allowed scopes at startup;
check with `docker compose exec ail python3 bin/MCP_Setup.py status`. The Caddy configuration is `other_installers/proxy/Caddyfile`, shared with the native installations. Other options (Meilisearch, Lacus, MISP ...)
can be edited with:

```bash
docker compose exec ail vi /data/core.cfg && docker compose restart ail
```

Automatic updates are disabled in the image (`auto_update = False`): update AIL by rebuilding the image
(`git pull && docker compose up -d --build`).

Notes
-----

- Run the build from a git clone with the tags fetched (`git fetch --tags`), or set `AIL_VERSION` in `.env`.
- Optional services (Lacus crawler, Meilisearch, MISP modules, D4) are not part of this stack: configure their URLs in
  `/data/core.cfg`.
- `pystemon/` is a legacy example and is not used by this stack.
