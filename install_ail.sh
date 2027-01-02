#!/bin/bash
#
# AIL Framework - automated installer for Debian / Ubuntu / Kali
# (and their derivatives: Linux Mint, Pop!_OS, Parrot OS, Raspberry Pi OS, WSL ...)
#
# Supported releases: Ubuntu 22.04+, Debian 12+, Kali Rolling (any apt-based distribution with Python >= 3.10)
#
# Wraps installing_deps.sh with:
#   - pre-flight checks (OS, user/sudo, git checkout, Python, apt packages, disk, RAM, TCP ports)
#   - enabling the Ubuntu "universe" component when needed
#   - automatic relocation of the Redis cache when port 6379 is already used
#   - CPU-only PyTorch on machines without an NVIDIA GPU (saves ~5 GB)
#   - Flask listen address / port configuration
#   - post-install verification and optional first launch
#
# Usage: ./install_ail.sh [options]   (run ./install_ail.sh --help)
#
# Full documentation: doc/INSTALL.md

set -o pipefail

AIL_HOME="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# Physical path (no symlink): AILENV/bin/activate records absolute paths
cd -P "${AIL_HOME}" || exit 1

GREEN="\033[1;32m"
YELLOW="\033[1;33m"
RED="\033[1;31m"
BLUE="\033[1;34m"
DEFAULT="\033[0;39m"

# Requirements
MIN_PYTHON_MINOR=10
# Free space in the AIL directory (sources, builds, AILENV, caches, data)
MIN_DISK_GB_CPU=12
MIN_DISK_GB_CUDA=20
# Free space on the system filesystem (apt packages in /usr, /usr/local libraries, apt cache in /var)
MIN_SYSTEM_DISK_GB=2
MIN_RAM_GB=4

# Defaults
LISTEN_HOST=""
FLASK_PORT=""
REDIS_CACHE_PORT=""
TORCH_MODE="auto"
START_AIL=0
CHECK_ONLY=0
SKIP_DISK_CHECK=0
ASSUME_YES=0
ALLOW_ROOT=0

# Filled by detect_os
OS_ID=""
OS_FAMILY=""
OS_NAME=""
UBUNTU_UNIVERSE_MISSING=0

LOG_DIR="${AIL_HOME}/logs"
LOG_FILE="${LOG_DIR}/install-$(date +%Y%m%d-%H%M%S).log"

ERRORS=0
WARNINGS=0

info() { echo -e "${BLUE}[*]${DEFAULT} $*"; }
ok() { echo -e "${GREEN}[+]${DEFAULT} $*"; }
warn() { echo -e "${YELLOW}[!]${DEFAULT} $*"; WARNINGS=$((WARNINGS + 1)); }
error() { echo -e "${RED}[-]${DEFAULT} $*"; ERRORS=$((ERRORS + 1)); }
die() { echo -e "${RED}[-] $*${DEFAULT}"; exit 1; }

usage() {
    cat <<EOF
AIL Framework automated installer
Supported: Ubuntu 22.04+, Debian 12+, Kali Rolling and their derivatives (Python >= 3.10)

Usage: ./install_ail.sh [options]

Options:
  --listen ADDR             Address the web UI binds to (default: keep core.cfg, 127.0.0.1).
                            Use 0.0.0.0 to reach the UI from other machines.
  --flask-port PORT         Web UI port (default: keep core.cfg, 7000)
  --redis-cache-port PORT   Port of the AIL Redis cache (default: 6379, or the first
                            free port in 6390-6399 if 6379 is already in use)
  --torch-cpu               Install CPU-only PyTorch (default when no NVIDIA GPU is found)
  --torch-cuda              Install the default PyTorch build with CUDA (~5 GB more)
  --start                   Launch AIL after the installation and wait for the web UI
  --check                   Only run the pre-flight checks, do not install anything
  --skip-disk-check         Do not abort when the free disk space looks too small
  --allow-root              Allow running as root (containers, minimal installs without sudo)
  -y, --yes                 Do not ask for confirmation
  -h, --help                Show this help

Examples:
  ./install_ail.sh --check
  ./install_ail.sh --start
  ./install_ail.sh --listen 0.0.0.0 --start
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --listen) LISTEN_HOST="$2"; shift ;;
        --flask-port) FLASK_PORT="$2"; shift ;;
        --redis-cache-port) REDIS_CACHE_PORT="$2"; shift ;;
        --torch-cpu) TORCH_MODE="cpu" ;;
        --torch-cuda) TORCH_MODE="cuda" ;;
        --start) START_AIL=1 ;;
        --check) CHECK_ONLY=1 ;;
        --skip-disk-check) SKIP_DISK_CHECK=1 ;;
        --allow-root) ALLOW_ROOT=1 ;;
        -y|--yes) ASSUME_YES=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage; die "Unknown option: $1" ;;
    esac
    shift
done

for port in "${FLASK_PORT}" "${REDIS_CACHE_PORT}"; do
    if [ -n "${port}" ] && ! [[ "${port}" =~ ^[0-9]+$ && "${port}" -ge 1 && "${port}" -le 65535 ]]; then
        die "Invalid port: ${port}"
    fi
done

########################################################################
#                              Helpers                                 #
########################################################################

# Read a value from an INI section: get_cfg <file> <section> <key>
get_cfg() {
    awk -F '=' -v section="[$2]" -v key="$3" '/^\[/ {current=$0} current==section && $1 ~ "^"key"[ \t]*$" {sub(/^[^=]*=[ \t]*/, ""); sub(/[ \t\r]+$/, ""); print; exit}' "$1"
}

# Set a value in an INI section: set_cfg <file> <section> <key> <value>
set_cfg() {
    local tmp_file
    tmp_file="$(mktemp)"
    awk -v section="[$2]" -v key="$3" -v value="$4" '/^\[/ {current=$0} current==section && $0 ~ "^"key"[ \t]*=" {$0 = key " = " value} {print}' "$1" > "${tmp_file}" && cat "${tmp_file}" > "$1"
    rm -f "${tmp_file}"
}

port_in_use() {
    if command -v ss > /dev/null 2>&1; then
        ss -ltnH "( sport = :$1 )" 2>/dev/null | grep -q .
    else
        (echo > "/dev/tcp/127.0.0.1/$1") > /dev/null 2>&1
    fi
}

port_owner() {
    if command -v ss > /dev/null 2>&1; then
        ss -ltnpH "( sport = :$1 )" 2>/dev/null | grep -oE 'users:\(\("[^"]+"' | head -1 | cut -d '"' -f 2
    fi
}

# Run a command as root (directly when the installer already runs as root)
as_root() {
    if [ "${EUID}" -eq 0 ]; then
        "$@"
    else
        sudo "$@"
    fi
}

# Read /etc/os-release and classify the distribution: ubuntu, debian or kali family
detect_os() {
    local id_like=""
    unset ID ID_LIKE PRETTY_NAME
    if [ -f /etc/os-release ]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        OS_ID="${ID:-unknown}"
        OS_NAME="${PRETTY_NAME:-${OS_ID}}"
        id_like="${ID_LIKE:-}"
    else
        OS_ID="unknown"
        OS_NAME="unknown"
    fi
    case " ${OS_ID} ${id_like} " in
        *" kali "*) OS_FAMILY="kali" ;;
        *" ubuntu "*) OS_FAMILY="ubuntu" ;;
        *" debian "*) OS_FAMILY="debian" ;;
        *) OS_FAMILY="unknown" ;;
    esac
}

# Ubuntu: virtualenv, libadns1-dev, libfuzzy-dev and p7zip-full are in the "universe" component
ubuntu_universe_enabled() {
    grep -qsE '^[^#]*\buniverse\b' /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources
}

# check_free_space <path> <min GB> <description>
check_free_space() {
    local free_gb mount_point
    free_gb=$(df -Pk "$1" | awk 'NR==2 {print int($4 / 1024 / 1024)}')
    mount_point=$(df -P "$1" | awk 'NR==2 {print $6}')
    if [ "${free_gb}" -ge "$2" ]; then
        ok "Free disk space on ${mount_point}: ${free_gb} GB (${3})"
    elif [ "${SKIP_DISK_CHECK}" -eq 1 ]; then
        warn "Only ${free_gb} GB free on ${mount_point}, at least ${2} GB recommended (${3})"
    else
        error "Only ${free_gb} GB free on ${mount_point}, at least ${2} GB are needed (${3}). Free some space, clone AIL on a bigger partition, or use --skip-disk-check"
    fi
}

ail_is_running() {
    screen -ls 2>/dev/null | grep -qE '[0-9]+\.(Redis_AIL|KVROCKS_AIL|Script_AIL|Flask_AIL)'
}

########################################################################
#                         Pre-flight checks                            #
########################################################################

preflight() {
    echo
    info "Pre-flight checks"

    # OS
    detect_os
    if ! command -v apt-get > /dev/null 2>&1; then
        error "apt-get not found (${OS_NAME}): this installer supports Debian, Ubuntu, Kali and their derivatives only"
    elif [ "${OS_FAMILY}" = "unknown" ]; then
        warn "Unknown distribution ${OS_NAME}: continuing as a Debian derivative"
        OS_FAMILY="debian"
    else
        ok "OS: ${OS_NAME} (${OS_FAMILY} family, $(uname -m))"
    fi
    case "$(uname -m)" in
        x86_64|aarch64) ;;
        *) warn "Architecture $(uname -m) is not tested: some Python packages may have to be compiled" ;;
    esac
    if grep -qi microsoft /proc/version 2>/dev/null; then
        info "WSL detected: the web UI is reachable from Windows on https://localhost:<port>"
    fi

    # user / sudo
    if [ "${EUID}" -eq 0 ]; then
        if [ "${ALLOW_ROOT}" -eq 1 ]; then
            warn "Running as root (--allow-root): AIL files will be owned by root"
        else
            error "Do not run the installer as root: use a regular user with sudo rights, or --allow-root (containers)"
        fi
    else
        ok "Running as user $(id -un)"
        if ! command -v sudo > /dev/null 2>&1; then
            error "sudo is not installed. As root: apt-get install sudo && usermod -aG sudo $(id -un), then log in again"
        elif ! sudo -n true 2>/dev/null && ! id -nG | grep -qwE 'sudo|admin|wheel'; then
            warn "$(id -un) is not in the sudo group: make sure it has sudo rights (as root: usermod -aG sudo $(id -un))"
        fi
    fi

    # git checkout (submodules, tags and updates require a git clone). A packaged copy (zip) ships the submodules and update/current_version.
    if [ ! -d "${AIL_HOME}/.git" ]; then
        if [ -f "${AIL_HOME}/update/current_version" ] && [ -n "$(ls -A "${AIL_HOME}/files/misp-taxonomies" 2>/dev/null)" ]; then
            warn "${AIL_HOME} is not a git clone (packaged copy): AIL will run, but ./bin/LAUNCH.sh cannot update it with git"
        else
            error "${AIL_HOME} is not a git clone. Use: git clone https://github.com/ail-project/ail-framework.git"
        fi
    elif ! git -C "${AIL_HOME}" describe --tags --abbrev=0 > /dev/null 2>&1; then
        warn "No git tag found locally, the installer will fetch tags from origin"
    fi

    # Python
    if ! command -v python3 > /dev/null 2>&1; then
        warn "python3 not found, it will be installed"
    else
        py_minor=$(python3 -c 'import sys; print(sys.version_info.minor if sys.version_info.major == 3 else 0)')
        if [ "${py_minor}" -lt "${MIN_PYTHON_MINOR}" ]; then
            error "Python $(python3 -V 2>&1 | cut -d ' ' -f 2) is too old, Python >= 3.${MIN_PYTHON_MINOR} is required: upgrade to Ubuntu 22.04+ / Debian 12+ / current Kali"
        else
            ok "$(python3 -V 2>&1)"
        fi
    fi
    # apt packages (simulation, nothing is installed)
    if [ "${OS_FAMILY}" = "ubuntu" ] && ! ubuntu_universe_enabled; then
        UBUNTU_UNIVERSE_MISSING=1
        warn "The Ubuntu 'universe' component is not enabled, the installer will enable it"
    elif command -v apt-get > /dev/null 2>&1; then
        # shellcheck disable=SC2207
        apt_packages=($(bash "${AIL_HOME}/installing_deps.sh" --print-packages))
        if apt-get install -s "${apt_packages[@]}" > /dev/null 2>&1; then
            ok "All ${#apt_packages[@]} system packages are available"
        else
            warn "Some system packages are not available with the current package lists (checked again after apt-get update):"
            apt-get install -s "${apt_packages[@]}" 2>&1 | grep -E '^E: ' | head -5
        fi
    fi

    if [ -n "${VIRTUAL_ENV:-}" ] && [ "${VIRTUAL_ENV}" != "${AIL_HOME}/AILENV" ]; then
        warn "Another virtualenv is active (${VIRTUAL_ENV}), it is ignored: AIL uses ${AIL_HOME}/AILENV"
    fi

    # GPU / PyTorch
    if [ "${TORCH_MODE}" = "auto" ]; then
        if command -v nvidia-smi > /dev/null 2>&1; then
            TORCH_MODE="cuda"
        else
            TORCH_MODE="cpu"
        fi
    fi
    ok "PyTorch build: ${TORCH_MODE}"

    # disk: everything is stored in the AIL directory (see install_virtualenv.sh: AILENV, caches, models),
    # only the apt packages and the /usr/local libraries go to the system filesystem
    if [ "${TORCH_MODE}" = "cpu" ]; then
        min_disk=${MIN_DISK_GB_CPU}
    else
        min_disk=${MIN_DISK_GB_CUDA}
    fi
    ail_fs=$(df -P "${AIL_HOME}" | awk 'NR==2 {print $6}')
    system_fs=$(df -P /usr | awk 'NR==2 {print $6}')
    if [ "${ail_fs}" = "${system_fs}" ]; then
        min_disk=$((min_disk + MIN_SYSTEM_DISK_GB))
    else
        check_free_space /usr "${MIN_SYSTEM_DISK_GB}" "system packages (apt, /usr/local)"
    fi
    check_free_space "${AIL_HOME}" "${min_disk}" "AIL directory: builds, Python packages, caches, data"

    # RAM
    ram_gb=$(awk '/MemTotal/ {print int($2 / 1024 / 1024 + 0.5)}' /proc/meminfo)
    if [ "${ram_gb}" -lt "${MIN_RAM_GB}" ]; then
        warn "Only ${ram_gb} GB RAM: building Kvrocks may fail or be very slow (>= ${MIN_RAM_GB} GB recommended)"
    else
        ok "RAM: ${ram_gb} GB"
    fi

    # TCP ports
    if ail_is_running; then
        error "AIL is already running, stop it first: ./bin/LAUNCH.sh -k"
        return
    fi

    cfg_file="${AIL_HOME}/configs/core.cfg"
    [ -f "${cfg_file}" ] || cfg_file="${AIL_HOME}/configs/core.cfg.sample"

    if [ -z "${REDIS_CACHE_PORT}" ]; then
        REDIS_CACHE_PORT=$(get_cfg "${cfg_file}" Redis_Cache port)
        REDIS_CACHE_PORT=${REDIS_CACHE_PORT:-6379}
        if port_in_use "${REDIS_CACHE_PORT}"; then
            owner=$(port_owner "${REDIS_CACHE_PORT}")
            warn "Port ${REDIS_CACHE_PORT} (AIL Redis cache) is already used${owner:+ by ${owner}} (another Redis/Docker container?)"
            for candidate in $(seq 6390 6399); do
                if ! port_in_use "${candidate}"; then
                    REDIS_CACHE_PORT=${candidate}
                    break
                fi
            done
            if port_in_use "${REDIS_CACHE_PORT}"; then
                error "No free port found in 6390-6399 for the Redis cache, use --redis-cache-port"
            else
                warn "The AIL Redis cache will use port ${REDIS_CACHE_PORT} instead"
            fi
        fi
    elif port_in_use "${REDIS_CACHE_PORT}"; then
        error "Port ${REDIS_CACHE_PORT} (--redis-cache-port) is already in use"
    fi
    ok "Redis cache port: ${REDIS_CACHE_PORT}"

    for port in 6380 6381 6383; do
        if port_in_use "${port}"; then
            owner=$(port_owner "${port}")
            error "Port ${port} is already in use${owner:+ by ${owner}}: AIL needs it (Redis log/queues: 6380, 6381 - Kvrocks: 6383)"
        fi
    done

    if [ -z "${FLASK_PORT}" ]; then
        FLASK_PORT=$(get_cfg "${cfg_file}" Flask port)
        FLASK_PORT=${FLASK_PORT:-7000}
    fi
    if port_in_use "${FLASK_PORT}"; then
        owner=$(port_owner "${FLASK_PORT}")
        error "Web UI port ${FLASK_PORT} is already in use${owner:+ by ${owner}}, use --flask-port"
    else
        ok "Web UI port: ${FLASK_PORT}"
    fi
    if [ -z "${LISTEN_HOST}" ]; then
        LISTEN_HOST=$(get_cfg "${cfg_file}" Flask host)
        LISTEN_HOST=${LISTEN_HOST:-127.0.0.1}
    fi
    ok "Web UI listen address: ${LISTEN_HOST}"

    # network
    if ! curl -sI --max-time 15 https://github.com > /dev/null 2>&1 && ! wget -q --spider --timeout=15 https://github.com > /dev/null 2>&1; then
        warn "github.com does not seem reachable (proxy?), the installation downloads from GitHub and PyPI"
    fi
}

########################################################################
#                          Post-install checks                         #
########################################################################

verify_install() {
    echo
    info "Verifying the installation"
    local failed=0

    for file in redis/src/redis-server redis/src/redis-cli kvrocks/build/kvrocks AILENV/bin/python \
                var/www/server.crt var/www/server.key configs/core.cfg update/current_version DEFAULT_PASSWORD \
                var/www/static/js/jquery.js var/www/static/js/bootstrap4.min.js var/www/static/css/bootstrap4.min.css \
                var/www/static/css/font-awesome.min.css var/www/static/js/d3.min.js var/www/static/js/echarts.min.js; do
        if [ -e "${AIL_HOME}/${file}" ]; then
            ok "${file}"
        else
            error "missing: ${file}"
            failed=1
        fi
    done

    for cmd in pgpdump yara; do
        if command -v "${cmd}" > /dev/null 2>&1; then
            ok "${cmd} ($(command -v "${cmd}"))"
        else
            error "missing command: ${cmd}"
            failed=1
        fi
    done

    for module in redis flask flask_login flask_sock yara tlsh magic gcld3 zmq pyfaup pymupdf cv2 pyzbar.pyzbar imagehash \
                  DomainClassifier.domainclassifier pytaxonomies pymispgalaxies pylacus pyail textblob nltk bcrypt; do
        if "${AIL_HOME}/AILENV/bin/python" -c "import ${module}" > /dev/null 2>&1; then
            ok "python: ${module}"
        else
            error "python module not importable: ${module}"
            failed=1
        fi
    done

    return ${failed}
}

launch_and_wait() {
    echo
    info "Launching AIL"
    # Skip the git auto-update on the first launch
    AIL_SKIP_UPDATE=1 bash "${AIL_HOME}/bin/LAUNCH.sh" -l

    info "Waiting for the web UI on https://127.0.0.1:${FLASK_PORT} (up to 3 minutes)"
    for _ in $(seq 1 90); do
        if curl -sk --max-time 2 -o /dev/null "https://127.0.0.1:${FLASK_PORT}/"; then
            ok "Web UI is up"
            return 0
        fi
        sleep 2
    done
    error "The web UI did not answer. Check the Flask screen: screen -r Flask_AIL"
    return 1
}

print_summary() {
    local url_host="${LISTEN_HOST}"
    if [ "${url_host}" = "0.0.0.0" ]; then
        url_host=$(hostname -I 2>/dev/null | awk '{print $1}')
        url_host=${url_host:-127.0.0.1}
    fi
    echo
    echo -e "${GREEN}******************************************************************${DEFAULT}"
    echo -e "${GREEN}  AIL installed${DEFAULT}"
    echo -e "  Web UI:       https://${url_host}:${FLASK_PORT}  (self-signed certificate)"
    if [ -f "${AIL_HOME}/DEFAULT_PASSWORD" ]; then
        echo -e "  Credentials:  $(grep '^email=' "${AIL_HOME}/DEFAULT_PASSWORD" | cut -d '=' -f 2) / $(grep '^password=' "${AIL_HOME}/DEFAULT_PASSWORD" | cut -d '=' -f 2-)"
        echo -e "                (stored in ${AIL_HOME}/DEFAULT_PASSWORD until the first login)"
    fi
    echo -e "  Start:        ./bin/LAUNCH.sh -l"
    echo -e "  Stop:         ./bin/LAUNCH.sh -k"
    echo -e "  Location:     ${AIL_HOME} ($(du -sh "${AIL_HOME}" 2>/dev/null | cut -f 1))"
    echo -e "  Pip cache:    ${AIL_HOME}/.cache/pip (safe to delete: rm -rf ${AIL_HOME}/.cache/pip)"
    echo -e "  Install log:  ${LOG_FILE}"
    echo -e "${GREEN}******************************************************************${DEFAULT}"
}

########################################################################
#                               Main                                   #
########################################################################

preflight

if [ "${ERRORS}" -gt 0 ]; then
    echo
    die "Pre-flight checks failed (${ERRORS} error(s)). Fix them and run the installer again."
fi
ok "Pre-flight checks passed (${WARNINGS} warning(s))"

if [ "${CHECK_ONLY}" -eq 1 ]; then
    exit 0
fi

if [ "${ASSUME_YES}" -ne 1 ]; then
    echo
    read -r -p "Install AIL in ${AIL_HOME}? This takes 20-60 minutes. [y/N] " answer
    [[ "${answer}" =~ ^[Yy]$ ]] || die "Aborted"
fi

mkdir -p "${LOG_DIR}"
info "Full log: ${LOG_FILE}"

if [ "${EUID}" -eq 0 ]; then
    # installing_deps.sh calls sudo: make sure it exists in minimal systems / containers
    if ! command -v sudo > /dev/null 2>&1; then
        info "Installing sudo"
        apt-get update 2>&1 | tee -a "${LOG_FILE}" || die "apt-get update failed"
        DEBIAN_FRONTEND=noninteractive apt-get install -y sudo 2>&1 | tee -a "${LOG_FILE}" || die "apt-get install sudo failed"
    fi
else
    # Ask for the sudo password once and keep the credentials alive during the long build
    # sudo can only ask for the password in a terminal (not in IDE/agent shells or cron).
    # Without a terminal, an askpass helper can be used: SUDO_ASKPASS=/path/to/helper ./install_ail.sh
    if [ ! -t 0 ] && [ -n "${SUDO_ASKPASS:-}" ]; then
        # sudo credentials are not shared between processes without a terminal:
        # make every sudo call of this script and of its child scripts use the askpass helper
        sudo() { command sudo -A "$@"; }
        export -f sudo
    elif [ ! -t 0 ] && ! sudo -n true 2>/dev/null; then
        die "sudo needs your password but no terminal is available: run ./install_ail.sh from a terminal window, or set SUDO_ASKPASS"
    fi
    sudo -v || die "sudo authentication failed"
    while true; do sudo -n true; sleep 50; kill -0 "$$" 2>/dev/null || exit; done 2>/dev/null &
    SUDO_KEEPALIVE_PID=$!
    trap 'kill ${SUDO_KEEPALIVE_PID} 2>/dev/null' EXIT
fi

if [ "${UBUNTU_UNIVERSE_MISSING}" -eq 1 ]; then
    info "Enabling the Ubuntu 'universe' component"
    as_root apt-get update 2>&1 | tee -a "${LOG_FILE}" || die "apt-get update failed"
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y software-properties-common 2>&1 | tee -a "${LOG_FILE}" || die "apt-get install software-properties-common failed"
    as_root add-apt-repository -y universe 2>&1 | tee -a "${LOG_FILE}" || die "add-apt-repository universe failed"
fi

# Base tools needed before installing_deps.sh runs
info "Installing base packages"
as_root apt-get update 2>&1 | tee -a "${LOG_FILE}" || die "apt-get update failed"
as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y git ca-certificates curl wget openssl iproute2 \
    python3 python3-dev python3-pip python3-venv virtualenv screen 2>&1 | tee -a "${LOG_FILE}" || die "apt-get install failed"

# All the packages installed by installing_deps.sh must be available now that the package lists are up to date
read -r -a apt_packages <<< "$(bash ./installing_deps.sh --print-packages)"
if ! apt-get install -s "${apt_packages[@]}" > /dev/null 2>&1; then
    apt-get install -s "${apt_packages[@]}" 2>&1 | grep -E '^E: ' | tee -a "${LOG_FILE}"
    die "Some system packages are not available on ${OS_NAME} (see above). Enable the missing repository/component and run the installer again."
fi
ok "All system packages are available"

if [ -d .git ]; then
    info "Updating git submodules and tags"
    git submodule update --init --recursive --depth 1 2>&1 | tee -a "${LOG_FILE}" || die "git submodule update failed"
    git fetch --tags origin 2>&1 | tee -a "${LOG_FILE}" || warn "git fetch --tags failed"
fi

# Configuration (configs/core.cfg is local and not tracked by git)
if [ ! -f configs/core.cfg ]; then
    cp configs/core.cfg.sample configs/core.cfg
fi
set_cfg configs/core.cfg Redis_Cache port "${REDIS_CACHE_PORT}"
set_cfg configs/core.cfg Flask host "${LISTEN_HOST}"
set_cfg configs/core.cfg Flask port "${FLASK_PORT}"
ok "configs/core.cfg: Redis cache port ${REDIS_CACHE_PORT}, web UI ${LISTEN_HOST}:${FLASK_PORT}"

if [ "${TORCH_MODE}" = "cpu" ]; then
    # torch "+cpu" wheels have a higher version than the PyPI CUDA wheels, pip selects them
    export PIP_EXTRA_INDEX_URL="https://download.pytorch.org/whl/cpu"
    info "Using CPU-only PyTorch (${PIP_EXTRA_INDEX_URL})"
fi

# Keep the pip cache and the temporary build files in the AIL directory instead of $HOME and /tmp
export PIP_CACHE_DIR="${AIL_HOME}/.cache/pip"
export TMPDIR="${AIL_HOME}/.cache/tmp"
mkdir -p "${PIP_CACHE_DIR}" "${TMPDIR}"

info "Running installing_deps.sh (compiles Redis, Kvrocks, YARA, tlsh, pgpdump and installs the Python packages)"
if ! ./installing_deps.sh 2>&1 | tee -a "${LOG_FILE}"; then
    echo
    error "installing_deps.sh failed. Last lines of the log:"
    tail -n 30 "${LOG_FILE}"
    die "Installation failed, see ${LOG_FILE} and doc/INSTALL.md (Troubleshooting)"
fi

rm -rf "${TMPDIR}"
unset TMPDIR
# Free the downloaded .deb files on the system filesystem
as_root apt-get clean

if [ "${TORCH_MODE}" = "cpu" ]; then
    # Keep the CPU-only PyTorch index for future "pip install -U" runs inside AILENV
    printf '[global]\nextra-index-url = %s\n' "${PIP_EXTRA_INDEX_URL}" > AILENV/pip.conf
fi

ERRORS=0
if ! verify_install; then
    die "Installation incomplete (see the errors above and ${LOG_FILE})"
fi

if [ "${START_AIL}" -eq 1 ]; then
    launch_and_wait
fi

print_summary
