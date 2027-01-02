#!/bin/bash

# halt on errors
set -e

## bash debug mode toggle below
#set -x

# Create AILENV if it does not exist yet.
# Do not rely on $VIRTUAL_ENV: if another virtualenv is active, AILENV would never be created.
if [ ! -f ./AILENV/bin/activate ]; then

    virtualenv -p python3 AILENV

    echo export AIL_HOME=$(pwd) >> ./AILENV/bin/activate
    echo export AIL_BIN=$(pwd)/bin/ >> ./AILENV/bin/activate
    echo export AIL_FLASK=$(pwd)/var/www/ >> ./AILENV/bin/activate
    echo export AIL_REDIS=$(pwd)/redis/src/ >> ./AILENV/bin/activate
    echo export AIL_KVROCKS=$(pwd)/kvrocks/src/ >> ./AILENV/bin/activate

    # Keep caches and downloaded models inside the AIL directory instead of $HOME
    echo export PIP_CACHE_DIR=$(pwd)/.cache/pip >> ./AILENV/bin/activate
    echo export EASYOCR_MODULE_PATH=$(pwd)/.cache/easyocr >> ./AILENV/bin/activate
    echo export YOLO_CONFIG_DIR=$(pwd)/.cache/ultralytics >> ./AILENV/bin/activate

fi


# activate virtual environment
. ./AILENV/bin/activate


# virtualenv no longer seeds setuptools/wheel for Python >= 3.12, they are needed to build the tlsh bindings
pip3 install -U pip setuptools wheel
pip3 install 'git+https://github.com/D4-project/BGP-Ranking.git/@7e698f87366e6f99b4d0d11852737db28e3ddc62#egg=pybgpranking&subdirectory=client'
pip3 install -U -r requirements.txt

# Py tlsh
pip3 install ./tlsh/py_ext

# Download the necessary NLTK corpora and sentiment vader into AILENV/nltk_data
# (searched by NLTK through sys.prefix, keeps the data inside the AIL directory)
# NLTK >= 3.10 refuses data directories writable by other accounts (default umask 002 on Debian/Ubuntu/Kali)
mkdir -p "${VIRTUAL_ENV}/nltk_data"
chmod go-w "${VIRTUAL_ENV}/nltk_data"
NLTK_DATA="${VIRTUAL_ENV}/nltk_data" python3 -m textblob.download_corpora
# punkt_tab is required by word_tokenize (TextBlob tokens) with NLTK >= 3.8.2
python3 -m nltk.downloader -d "${VIRTUAL_ENV}/nltk_data" vader_lexicon punkt punkt_tab

pushd ${AIL_FLASK}
./update_thirdparty.sh
popd
