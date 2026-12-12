#!/bin/bash
# Install the ail.service systemd unit: AIL (and the embedded MCP server) starts at boot and stops cleanly.
#
#   other_installers/systemd/install-service.sh [--user ail] [--home /home/ail/ail-framework] [--no-start]
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AIL_HOME="$(cd "${SCRIPT_DIR}/../.." && pwd)"
AIL_USER="$(stat -c %U "${AIL_HOME}")"
START=true

while [ $# -gt 0 ]; do
    case "$1" in
        --user) AIL_USER="$2"; shift 2;;
        --home) AIL_HOME="$2"; shift 2;;
        --no-start) START=false; shift;;
        -h|--help) sed -n 2,5p "$0"; exit 0;;
        *) echo "Unknown option: $1" >&2; exit 1;;
    esac
done

[ -f "${AIL_HOME}/AILENV/bin/activate" ] || { echo "AILENV not found in ${AIL_HOME}: run installing_deps.sh first" >&2; exit 1; }
[ -d /run/systemd/system ] || { echo "systemd is not running on this host" >&2; exit 1; }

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
AIL_GROUP="$(id -gn "${AIL_USER}")"

# A previous manual start would conflict with the service
as_user bash -c ". '${AIL_HOME}/AILENV/bin/activate' && bash '${AIL_HOME}/bin/LAUNCH.sh' -k" >/dev/null 2>&1 || true

sed -e "s|@AIL_HOME@|${AIL_HOME}|g" -e "s|@AIL_USER@|${AIL_USER}|g" -e "s|@AIL_GROUP@|${AIL_GROUP}|g" "${SCRIPT_DIR}/ail.service" | ${SUDO} tee /etc/systemd/system/ail.service >/dev/null
${SUDO} systemctl daemon-reload
${SUDO} systemctl enable ail
if ${START}; then
    ${SUDO} systemctl start ail
fi
echo "ail.service installed (user ${AIL_USER}, ${AIL_HOME}). Status: systemctl status ail"
