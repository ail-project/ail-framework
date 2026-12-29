#!/bin/bash
# Install Caddy as the TLS reverse proxy of a native AIL installation (Debian/Ubuntu or RHEL family),
# point AIL to its public URL and switch the AIL web server to HTTP on the loopback interface.
#
#   other_installers/proxy/install-proxy.sh --domain ail.example.com [--email you@example.com] [--internal-tls]
#                                           [--upstream 127.0.0.1:7000] [--ail-user ail] [--no-restart]
#
# --internal-tls  use Caddy's internal CA instead of Let's Encrypt (lab, LAN, localhost)
# Nginx is also supported, see other_installers/proxy/README.md.
set -e

DOMAIN=""
EMAIL=""
UPSTREAM="127.0.0.1:7000"
INTERNAL_TLS=false
RESTART=true
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AIL_HOME="$(cd "${SCRIPT_DIR}/../.." && pwd)"
AIL_USER="$(stat -c %U "${AIL_HOME}")"

while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="$2"; shift 2;;
        --email) EMAIL="$2"; shift 2;;
        --upstream) UPSTREAM="$2"; shift 2;;
        --internal-tls) INTERNAL_TLS=true; shift;;
        --ail-user) AIL_USER="$2"; shift 2;;
        --no-restart) RESTART=false; shift;;
        -h|--help) sed -n 2,10p "$0"; exit 0;;
        *) echo "Unknown option: $1" >&2; exit 1;;
    esac
done
[ -n "${DOMAIN}" ] || { echo "--domain is required" >&2; exit 1; }

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo"
as_user() {
    if [ "$(id -un)" = "${AIL_USER}" ]; then
        "$@"
    elif [ "$(id -u)" -eq 0 ]; then
        runuser -u "${AIL_USER}" -- "$@"
    else
        sudo -u "${AIL_USER}" "$@"
    fi
}
HAS_SYSTEMD=false
[ -d /run/systemd/system ] && HAS_SYSTEMD=true

# 1. Caddy
if ! command -v caddy >/dev/null 2>&1; then
    . /etc/os-release
    case "${ID} ${ID_LIKE}" in
        *debian*|*ubuntu*)
            ${SUDO} apt-get update -qq
            ${SUDO} apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gpg
            curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | ${SUDO} gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
            curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | ${SUDO} tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
            ${SUDO} apt-get update -qq
            ${SUDO} apt-get install -y -qq caddy
            ;;
        *rhel*|*fedora*|*centos*|*rocky*|*almalinux*)
            ${SUDO} dnf -y -q install 'dnf-command(copr)'
            ${SUDO} dnf -y -q copr enable @caddy/caddy
            ${SUDO} dnf -y -q install caddy
            ;;
        *)
            echo "Unsupported distribution, install Caddy manually (https://caddyserver.com/docs/install)" >&2
            exit 1
            ;;
    esac
fi

# 2. Caddyfile, generated from the template shared with the Docker deployment
TLS_LINE="# tls internal"
${INTERNAL_TLS} && TLS_LINE="tls internal"
[ -n "${EMAIL}" ] && ! ${INTERNAL_TLS} && TLS_LINE="tls ${EMAIL}"
${SUDO} mkdir -p /etc/caddy
sed -e "s|{\$AIL_DOMAIN:localhost}|${DOMAIN}|" \
    -e "s|{\$AIL_UPSTREAM:127.0.0.1:7000}|${UPSTREAM}|" \
    -e "s|# @TLS@|${TLS_LINE}|" \
    "${SCRIPT_DIR}/Caddyfile" | ${SUDO} tee /etc/caddy/Caddyfile >/dev/null
echo "Caddyfile written: /etc/caddy/Caddyfile"

# 3. AIL: public URL, HTTP on the loopback interface behind the proxy
HOST="${UPSTREAM%:*}"
PORT="${UPSTREAM##*:}"
AIL_ENV="AIL_HOME=${AIL_HOME} AIL_BIN=${AIL_HOME}/bin/ AIL_FLASK=${AIL_HOME}/var/www/"
SETUP="${AIL_HOME}/AILENV/bin/python3 ${AIL_HOME}/bin/MCP_Setup.py configure --public-url https://${DOMAIN} --flask-host ${HOST} --flask-port ${PORT} --tls off"
as_user env ${AIL_ENV} ${SETUP}

# RHEL family: SELinux (the proxy talks to AIL) and firewalld (80/443)
if command -v getenforce >/dev/null 2>&1 && [ "$(getenforce)" = "Enforcing" ]; then
    ${SUDO} setsebool -P httpd_can_network_connect 1 || true
fi
if command -v firewall-cmd >/dev/null 2>&1 && ${SUDO} firewall-cmd --state >/dev/null 2>&1; then
    ${SUDO} firewall-cmd --permanent --add-service=http --add-service=https >/dev/null
    ${SUDO} firewall-cmd --reload >/dev/null
fi

# 4. (Re)start
if ${HAS_SYSTEMD}; then
    ${SUDO} systemctl enable caddy >/dev/null 2>&1 || true
    ${SUDO} systemctl restart caddy
    if ${RESTART} && ${SUDO} systemctl cat ail.service >/dev/null 2>&1; then
        ${SUDO} systemctl restart ail
    else
        echo "Restart AIL to apply the new configuration: bin/LAUNCH.sh -k && bin/LAUNCH.sh -l"
    fi
else
    echo "systemd is not running: start Caddy with 'caddy run --config /etc/caddy/Caddyfile' and restart AIL (bin/LAUNCH.sh -k && bin/LAUNCH.sh -l)"
fi
echo "Public URL: https://${DOMAIN}   MCP endpoint: https://${DOMAIN}/mcp"
