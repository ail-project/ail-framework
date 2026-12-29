#!/bin/bash
# AIL on RHEL / Rocky Linux / AlmaLinux / CentOS Stream 9 (and Fedora): system packages with dnf, then the common build of
# installing_deps.sh (Redis, Kvrocks, tlsh, pgpdump, YARA, virtualenv, certificates, default user).
#
#   ./other_installers/centos_installing_deps.sh
#
# Optional environment variables (same as installing_deps.sh):
#   AIL_PUBLIC_URL, AIL_INSTALL_PROXY_DOMAIN, AIL_INSTALL_PROXY_OPTIONS, AIL_INSTALL_SERVICE=1   public URL, Caddy HTTPS proxy, systemd service
#   AIL_WITHOUT_OCR=1                                                                        skip easyocr / qreader (PyTorch, several GB)
#   AIL_PYTHON=python3.11                                                                    interpreter of the virtualenv
# halt on errors
set -e

cd "$(dirname "${BASH_SOURCE[0]}")/.."

. /etc/os-release

# EPEL and CodeReady Builder / CRB (snappy-devel, libev-devel ...)
sudo dnf -y install epel-release 'dnf-command(config-manager)' || true
sudo dnf config-manager --set-enabled crb 2>/dev/null || sudo dnf config-manager --set-enabled powertools 2>/dev/null || true

sudo dnf -y install git wget unzip screen which procps-ng diffutils patch \
    gcc gcc-c++ make cmake automake autoconf libtool pkgconf-pkg-config bison flex \
    openssl-devel libffi-devel freetype-devel snappy-devel libev-devel gmp-devel \
    protobuf-compiler protobuf-devel libstdc++-static graphviz ssdeep-devel zbar mesa-libGL glib2 p7zip p7zip-plugins

# Python: 3.11 (AppStream) when available, python3 otherwise
if sudo dnf -y install python3.11 python3.11-devel python3.11-pip python3.11-tkinter >/dev/null 2>&1; then
    export AIL_PYTHON="${AIL_PYTHON:-python3.11}"
else
    sudo dnf -y install python3 python3-devel python3-pip python3-tkinter
fi
sudo dnf -y install python3-virtualenv || sudo python3 -m pip install virtualenv

# tlsh, YARA and pgpdump are installed in /usr/local, which is not known by the dynamic linker on RHEL
echo /usr/local/lib | sudo tee /etc/ld.so.conf.d/usr-local.conf >/dev/null
sudo ldconfig
export PKG_CONFIG_PATH="/usr/local/lib/pkgconfig:${PKG_CONFIG_PATH}"

# Everything else is shared with the Debian/Ubuntu installation
AIL_SKIP_PACKAGES=1 ./installing_deps.sh
