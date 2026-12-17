#!/bin/bash
# Entrypoint of the AIL container: prepare /data, configure AIL from the environment, start all the AIL processes.
#
# AIL_PUBLIC_URL    public HTTPS URL of AIL (OAuth issuer / MCP resource), e.g. https://ail.example.com
# AIL_FLASK_HOST    address the web interface binds to inside the container (default 0.0.0.0)
# AIL_FLASK_PORT    web interface port (default 7000)
# AIL_MCP_ENABLE    true: enable MCP at startup (otherwise from Settings > MCP)
# AIL_MCP_SCOPES    scopes the instance may grant, e.g. write,delete (read is always allowed)
set -e

cd "${AIL_HOME}"
. "${AIL_VENV}/bin/activate"

# Directories and configuration kept on the /data volume (linked at build time, created here for bind mounts)
for dir in DATA_KVROCKS PASTES CRAWLED_SCREENSHOT IMAGES FAVICONS FILES HASHS BASE64 Blooms indexdir logs temp submitted; do
    mkdir -p "/data/${dir}"
done
for cfg in core.cfg update.cfg; do
    [ -f "/data/${cfg}" ] || cp "configs/${cfg}.sample" "/data/${cfg}"
done
mkdir -p "${SCREENDIR}"
chmod 700 "${SCREENDIR}"
# docker restart keeps /tmp: remove the screen sessions of the previous run
screen -wipe >/dev/null 2>&1 || true

# Apply the environment to core.cfg (the same command configures the native, LXD, CentOS and Ansible installations)
AIL_FLASK_HOST="${AIL_FLASK_HOST:-0.0.0.0}" AIL_FLASK_PORT="${AIL_FLASK_PORT:-7000}" AIL_FLASK_TLS=off python3 bin/MCP_Setup.py configure

# Add the options introduced by newer versions to core.cfg
python3 bin/Update-conf.py

# Databases first, then the default admin user on the first start
bash bin/LAUNCH.sh -lkv
for _ in $(seq 1 60); do
    if python3 -c "import socket; socket.create_connection(('127.0.0.1', 6383), 2)" 2>/dev/null; then
        break
    fi
    sleep 1
done
# create_default_user.py resets the password of an existing admin, so it only runs when the user does not exist
ADMIN_EXISTS=$(python3 -c "import os, sys; sys.path.append(os.environ['AIL_BIN']); from lib import ail_users; print(1 if ail_users.exists_user('admin@admin.test') else 0)")
if [ "${ADMIN_EXISTS}" != "1" ]; then
    (cd var/www && python3 create_default_user.py)
fi

# Optional: enable MCP and choose the allowed scopes from the environment
[ "${AIL_MCP_ENABLE}" = "true" ] && python3 bin/MCP_Setup.py enable
[ -n "${AIL_MCP_SCOPES}" ] && python3 bin/MCP_Setup.py scopes

stop_ail() {
    echo 'Stopping AIL'
    bash bin/LAUNCH.sh -k || true
    exit 0
}
trap stop_ail SIGINT SIGTERM

bash bin/LAUNCH.sh -l

# Keep the container in the foreground, the AIL processes run in screen sessions
tail -f /dev/null &
wait $!
