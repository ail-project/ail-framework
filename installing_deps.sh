#!/bin/bash

# halt on errors
set -e

## bash debug mode toggle below
#set -x

# AIL_SKIP_PACKAGES=1: the system packages are already installed (used by other_installers/centos_installing_deps.sh)
if [ "${AIL_SKIP_PACKAGES}" != "1" ]; then

    sudo apt-get update

    sudo apt-get install python3-pip virtualenv python3-dev python3-tk libfreetype6-dev \
        screen g++ unzip libsnappy-dev cmake -qq

    sudo apt-get install automake libtool make gcc pkg-config -qq

    #Needed for downloading jemalloc
    sudo apt-get install wget -qq

    #Needed for bloom filters
    sudo apt-get install libssl-dev libfreetype6-dev python3-numpy -qq

    # pycld3
    sudo apt-get install protobuf-compiler libprotobuf-dev -qq

    # qrcode
    sudo apt-get install python3-opencv -y
    sudo apt-get install libzbar0 libgl1 libglib2.0-0 -y

    # DNS deps
    sudo apt-get install libadns1 libadns1-dev -qq

    #Needed for redis-lvlDB
    sudo apt-get install libev-dev libgmp-dev -qq # TODO NEED REVIEW

    #Need for generate-data-flow graph
    sudo apt-get install graphviz -qq

    # ssdeep
    sudo apt-get install libfuzzy-dev -qq
    sudo apt-get install build-essential libffi-dev autoconf -qq

    # sflock, gz requirement
    sudo apt-get install p7zip-full -qq # TODO REMOVE ME

fi

# SUBMODULES #
git submodule update --init --recursive

# REDIS #
test ! -d redis/ && git clone https://github.com/redis/redis.git
pushd redis/
git checkout 5.0
make
popd

# tlsh
test ! -d tlsh && git clone https://github.com/trendmicro/tlsh.git
pushd tlsh/
./make.sh
pushd build/release/
sudo make install
sudo ldconfig
popd
popd

# pgpdump
test ! -d pgpdump && git clone https://github.com/kazu-yamamoto/pgpdump.git
pushd pgpdump/
autoreconf -fiW all
./configure
make
sudo make install
popd

# Yara
YARA_VERSION="4.3.0"
mkdir yara_temp
wget https://github.com/VirusTotal/yara/archive/v${YARA_VERSION}.zip -O yara_temp/yara.zip
unzip yara_temp/yara.zip -d yara_temp/
pushd yara_temp/yara-${YARA_VERSION}
./bootstrap.sh
./configure
make
sudo make install
make check || echo "Warning: the YARA self-tests failed (known with OpenSSL 3), continuing"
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

test ! -d kvrocks/ && git clone https://github.com/apache/incubator-kvrocks.git kvrocks
pushd kvrocks
# Build Kvrocks in portable mode
#export PORTABLE=1
./x.py build -j 4
popd

DEFAULT_KVROCKS_DATA=$DEFAULT_HOME/DATA_KVROCKS
mkdir -p $DEFAULT_KVROCKS_DATA

sed -i "s|dir /tmp/kvrocks|dir ${DEFAULT_KVROCKS_DATA}|1" $DEFAULT_HOME/configs/6383.conf
##-- KVROCKS --##



# Config File
if [ ! -f configs/core.cfg ]; then
    cp configs/core.cfg.sample configs/core.cfg
fi

# create AILENV + install python packages
./install_virtualenv.sh

# force virtualenv activation
if [ -z "$VIRTUAL_ENV" ]; then
    . ./AILENV/bin/activate
fi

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
# shallow clone
git fetch --depth=500 --tags --prune
if [ ! -z "$TRAVIS" ]; then
    echo "Travis detected"
    git fetch --unshallow
fi
git describe --abbrev=0 --tags | tr -d '\n' > ${AIL_HOME}/update/current_version
echo "AIL current version:"
git describe --abbrev=0 --tags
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

#### OPTIONAL DEPLOYMENT (MCP public URL, TLS reverse proxy, boot service) ####
# AIL_PUBLIC_URL=https://ail.example.com         public URL used by the MCP clients (OAuth issuer)
# AIL_INSTALL_PROXY_DOMAIN=ail.example.com       install Caddy (HTTPS) in front of AIL, implies AIL_PUBLIC_URL
# AIL_INSTALL_PROXY_OPTIONS="--internal-tls"     extra options of other_installers/proxy/install-proxy.sh
# AIL_INSTALL_SERVICE=1                          install and start the ail.service systemd unit
if [ -n "${AIL_INSTALL_PROXY_DOMAIN}" ]; then
    bash ${AIL_HOME}/other_installers/proxy/install-proxy.sh --domain "${AIL_INSTALL_PROXY_DOMAIN}" --no-restart ${AIL_INSTALL_PROXY_OPTIONS}
elif [ -n "${AIL_PUBLIC_URL}" ]; then
    python3 ${AIL_BIN}/MCP_Setup.py configure
fi
if [ "${AIL_INSTALL_SERVICE}" = "1" ]; then
    bash ${AIL_HOME}/other_installers/systemd/install-service.sh
fi
