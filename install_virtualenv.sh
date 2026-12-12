#!/bin/bash

# halt on errors
set -e

## bash debug mode toggle below
#set -x

if [ -z "$VIRTUAL_ENV" ]; then

    virtualenv -p ${AIL_PYTHON:-python3} AILENV

    echo export AIL_HOME=$(pwd) >> ./AILENV/bin/activate
    echo export AIL_BIN=$(pwd)/bin/ >> ./AILENV/bin/activate
    echo export AIL_FLASK=$(pwd)/var/www/ >> ./AILENV/bin/activate
    echo export AIL_REDIS=$(pwd)/redis/src/ >> ./AILENV/bin/activate
    echo export AIL_KVROCKS=$(pwd)/kvrocks/src/ >> ./AILENV/bin/activate

fi


# activate virtual environment
. ./AILENV/bin/activate


pip3 install -U pip setuptools wheel
pip3 install 'git+https://github.com/D4-project/BGP-Ranking.git/@7e698f87366e6f99b4d0d11852737db28e3ddc62#egg=pybgpranking&subdirectory=client'
# AIL_WITHOUT_OCR=1: skip easyocr / qreader and PyTorch (several GB), the OCR and QR code modules are then unavailable
if [ "${AIL_WITHOUT_OCR}" = "1" ]; then
    grep -v -i -E '^(easyocr|qreader)' requirements.txt > "${VIRTUAL_ENV}/requirements.no-ocr.txt"
    pip3 install -U -r "${VIRTUAL_ENV}/requirements.no-ocr.txt"
    pip3 install opencv-python-headless
else
    pip3 install -U -r requirements.txt
fi

# Py tlsh
pushd tlsh/py_ext
pip3 install --no-build-isolation .

# Download the necessary NLTK corpora and sentiment vader
HOME=$(pwd) python3 -m textblob.download_corpora
python3 -m nltk.downloader vader_lexicon
python3 -m nltk.downloader punkt
popd

pushd ${AIL_FLASK}
./update_thirdparty.sh
popd
