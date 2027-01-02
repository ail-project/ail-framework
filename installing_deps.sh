#!/bin/bash

# halt on errors
set -e

## bash debug mode toggle below
#set -x

# System packages, shared by Debian, Ubuntu and Kali.
# Old package names are kept on purpose: on newer releases they are provided by their renamed
# replacements (libzbar0 -> libzbar0t64, libadns1 -> libadns1t64, libmagic1 -> libmagic1t64,
# libfreetype6-dev -> libfreetype-dev, p7zip-full -> 7zip).
# On Ubuntu, the "universe" component must be enabled (virtualenv, libadns1-dev, libfuzzy-dev, p7zip-full).
APT_PACKAGES=(
    git python3-pip virtualenv python3-dev python3-tk libfreetype6-dev screen g++ unzip libsnappy-dev cmake
    automake libtool make gcc pkg-config
    # Needed for downloading jemalloc
    wget
    # Needed for bloom filters
    libssl-dev python3-numpy
    # pycld3
    protobuf-compiler libprotobuf-dev
    # qrcode
    python3-opencv libzbar0
    # python-magic
    libmagic1
    # DNS deps
    libadns1 libadns1-dev
    # Needed for redis-lvlDB  # TODO NEED REVIEW
    libev-dev libgmp-dev
    # Need for generate-data-flow graph
    graphviz
    # ssdeep
    libfuzzy-dev build-essential libffi-dev autoconf
    # sflock, gz requirement  # TODO REMOVE ME
    p7zip-full
)

# Used by install_ail.sh to check the packages before installing anything
if [ "$1" = "--print-packages" ]; then
    echo "${APT_PACKAGES[@]}"
    exit 0
fi

sudo apt-get update

# DEBIAN_FRONTEND must be passed through sudo, which resets the environment
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${APT_PACKAGES[@]}"

# SUBMODULES #
# Shallow clones (--depth 1): only the pinned versions are downloaded, not the full git history
# Not needed (and not possible) in a copy without .git (zip/archive): the submodule content is shipped with it
if git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
    git submodule update --init --recursive --depth 1
fi

# REDIS #
test ! -d redis/ && git clone --depth 1 -b 5.0 https://github.com/redis/redis.git
pushd redis/
git checkout 5.0
# Redis 5.0 bundles jemalloc 5.1, whose C++ shim no longer compiles with recent
# GCC/libstdc++ (GCC >= 16: std::__throw_bad_alloc was removed).
# Fall back to the libc allocator if the default build fails.
if ! make; then
    echo "Redis build with jemalloc failed, retrying with MALLOC=libc"
    make distclean
    make MALLOC=libc
fi
popd

# tlsh
test ! -d tlsh && git clone --depth 1 https://github.com/trendmicro/tlsh.git
pushd tlsh/
./make.sh
pushd build/release/
sudo make install
sudo ldconfig
popd
popd

# pgpdump
test ! -d pgpdump && git clone --depth 1 https://github.com/kazu-yamamoto/pgpdump.git
pushd pgpdump/
autoreconf -fiW all
./configure
make
sudo make install
popd

# Yara
YARA_VERSION="4.3.0"
rm -rf yara_temp
mkdir yara_temp
wget https://github.com/VirusTotal/yara/archive/v${YARA_VERSION}.zip -O yara_temp/yara.zip
unzip yara_temp/yara.zip -d yara_temp/
pushd yara_temp/yara-${YARA_VERSION}
./bootstrap.sh
./configure
make
sudo make install
make check
popd
rm -rf yara_temp


# ARDB #
#test ! -d ardb/ && git clone https://github.com/ail-project/ardb.git
#pushd ardb/
#make
#popd

DEFAULT_HOME=$(pwd)

#### KVROCKS ####
# If we are on debian, we can get the kvrocks deb package:
#   download the right version from https://github.com/RocksLabs/kvrocks-fpm/releases
#   then sudo dpkg -i kvrocks_2.11.1-1_amd64.deb   (change the version number to yours)

test ! -d kvrocks/ && git clone --depth 1 https://github.com/apache/incubator-kvrocks.git kvrocks
pushd kvrocks
# Build Kvrocks in portable mode
#export PORTABLE=1
./x.py build -j 4
popd

# configs/6383.conf uses the relative path "dir DATA_KVROCKS" (Kvrocks is launched from AIL_HOME)
DEFAULT_KVROCKS_DATA=$DEFAULT_HOME/DATA_KVROCKS
mkdir -p $DEFAULT_KVROCKS_DATA
##-- KVROCKS --##



# Config File
if [ ! -f configs/core.cfg ]; then
    cp configs/core.cfg.sample configs/core.cfg
fi

# create AILENV + install python packages
./install_virtualenv.sh

# force AILENV activation: AIL_HOME, AIL_BIN and AIL_FLASK are only defined by the AILENV activate script
. ./AILENV/bin/activate

pushd ${AIL_HOME}/tools/gen_cert
./gen_root.sh
wait
./gen_cert.sh
wait
popd

cp ${AIL_HOME}/tools/gen_cert/server.crt ${AIL_FLASK}/server.crt
cp ${AIL_HOME}/tools/gen_cert/server.key ${AIL_FLASK}/server.key

mkdir -p $AIL_HOME/PASTES

#### DB SETUP ####

# init update version
pushd ${AIL_HOME}
if git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
    # shallow clone
    git fetch --depth=500 --tags --prune
    if [ ! -z "$TRAVIS" ]; then
        echo "Travis detected"
        git fetch --unshallow
    fi
fi
if AIL_VERSION=$(git describe --abbrev=0 --tags 2> /dev/null); then
    echo -n "${AIL_VERSION}" > ${AIL_HOME}/update/current_version
    echo "AIL current version: ${AIL_VERSION}"
elif [ -f ${AIL_HOME}/update/current_version ]; then
    echo "AIL current version: $(cat ${AIL_HOME}/update/current_version)"
else
    echo "WARNING: no git tag found (fork without tags or archive download), update/current_version not set"
fi
popd

# LAUNCH Kvrocks
bash ${AIL_BIN}/LAUNCH.sh -lkv &
wait
echo ""

# create default user
pushd ${AIL_FLASK}
python3 create_default_user.py
popd

bash ${AIL_BIN}/LAUNCH.sh -k &
wait
echo ""
