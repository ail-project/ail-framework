# syntax=docker/dockerfile:1
# Build from the root of an AIL git clone (the .git directory is needed for the submodules and the version):
#   docker build -f other_installers/docker/Dockerfile -t ail-framework .
# or, from this directory: docker compose build
#
# Stages: base (system packages) -> native (Redis, Kvrocks, tlsh, pgpdump, YARA: long compilation) -> final image.
# To keep the compiled components out of the build cache garbage collection:
#   docker build -f other_installers/docker/Dockerfile --target native -t ail-native:build .
#   docker build -f other_installers/docker/Dockerfile --build-arg NATIVE=ail-native:build -t ail-framework .
ARG NATIVE=native

FROM ubuntu:24.04 AS base
ARG DEBIAN_FRONTEND=noninteractive
ENV TZ=UTC \
    LANG=C.UTF-8 \
    AIL_HOME=/opt/AIL \
    AIL_BIN=/opt/AIL/bin/ \
    AIL_FLASK=/opt/AIL/var/www/ \
    AIL_REDIS=/opt/AIL/redis/src/ \
    AIL_KVROCKS=/opt/AIL/kvrocks/src/ \
    AIL_VENV=/opt/AIL/AILENV \
    AIL_SKIP_UPDATE=1 \
    NLTK_DATA=/opt/nltk_data \
    SCREENDIR=/tmp/screens

# System dependencies (same list as installing_deps.sh)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates git curl wget unzip sudo screen procps \
        python3 python3-pip python3-venv python3-dev \
        build-essential g++ gcc make cmake automake autoconf libtool pkg-config \
        libssl-dev libffi-dev libfreetype6-dev libsnappy-dev libev-dev libgmp-dev libfuzzy-dev libadns1 libadns1-dev libzbar0 libgl1 libglib2.0-0 \
        protobuf-compiler libprotobuf-dev graphviz p7zip-full \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/AIL


FROM base AS native
ARG KVROCKS_REF=
ARG YARA_VERSION=4.3.0
# Native components (independent of the AIL sources)
RUN git clone --depth 1 --branch 5.0 https://github.com/redis/redis.git redis \
    && make -C redis -j"$(nproc)" \
    && find redis -name '*.o' -delete

RUN git clone https://github.com/apache/incubator-kvrocks.git kvrocks \
    && cd kvrocks \
    && if [ -n "${KVROCKS_REF}" ]; then git checkout "${KVROCKS_REF}"; fi \
    && ./x.py build -j 4 \
    && strip build/kvrocks && cp build/kvrocks /tmp/kvrocks && cd .. && rm -rf kvrocks && mkdir -p kvrocks/build && mv /tmp/kvrocks kvrocks/build/kvrocks

RUN git clone https://github.com/trendmicro/tlsh.git tlsh \
    && cd tlsh && ./make.sh && cd build/release && make install && ldconfig

RUN git clone https://github.com/kazu-yamamoto/pgpdump.git pgpdump \
    && cd pgpdump && autoreconf -fiW all && ./configure && make && make install

RUN mkdir yara_temp \
    && wget -q "https://github.com/VirusTotal/yara/archive/v${YARA_VERSION}.zip" -O yara_temp/yara.zip \
    && unzip -q yara_temp/yara.zip -d yara_temp \
    && cd "yara_temp/yara-${YARA_VERSION}" && ./bootstrap.sh && ./configure && make -j"$(nproc)" && make install \
    && ldconfig && cd /opt/AIL && rm -rf yara_temp


FROM ${NATIVE} AS native-src

FROM base AS final
ARG AIL_VERSION=unknown
# WITH_OCR=false skips easyocr / qreader and PyTorch (several GB): the OCR and QR code modules are then unavailable
ARG WITH_OCR=false

# Python environment (same steps as install_virtualenv.sh), independent of the native components
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv "${AIL_VENV}" \
    && printf '%s\n' \
        'export AIL_HOME=/opt/AIL' \
        'export AIL_BIN=/opt/AIL/bin/' \
        'export AIL_FLASK=/opt/AIL/var/www/' \
        'export AIL_REDIS=/opt/AIL/redis/src/' \
        'export AIL_KVROCKS=/opt/AIL/kvrocks/src/' >> "${AIL_VENV}/bin/activate" \
    && . "${AIL_VENV}/bin/activate" \
    && pip install -U pip setuptools wheel \
    && pip install 'git+https://github.com/D4-project/BGP-Ranking.git/@7e698f87366e6f99b4d0d11852737db28e3ddc62#egg=pybgpranking&subdirectory=client' \
    && if [ "${WITH_OCR}" = "true" ]; then pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu; else grep -v -i -E '^(easyocr|qreader)' /tmp/requirements.txt > /tmp/requirements.txt.new && mv /tmp/requirements.txt.new /tmp/requirements.txt; fi \
    && pip install -U -r /tmp/requirements.txt \
    && if [ "${WITH_OCR}" != "true" ]; then pip install shapely opencv-python-headless; fi \
    && python3 -m textblob.download_corpora \
    && python3 -m nltk.downloader vader_lexicon punkt

# Native components built in the native stage
COPY --from=native-src /usr/local /usr/local
COPY --from=native-src /opt/AIL/redis/src/redis-server /opt/AIL/redis/src/redis-cli /opt/AIL/redis/src/
COPY --from=native-src /opt/AIL/kvrocks/build/kvrocks /opt/AIL/kvrocks/build/kvrocks
COPY --from=native-src /opt/AIL/tlsh /opt/AIL/tlsh
RUN ldconfig && . "${AIL_VENV}/bin/activate" && cd /opt/AIL/tlsh/py_ext && pip install --no-build-isolation .

# AIL sources
COPY . /opt/AIL
RUN . "${AIL_VENV}/bin/activate" \
    && git submodule update --init --recursive \
    && (git describe --abbrev=0 --tags 2>/dev/null || echo "${AIL_VERSION}") | tr -d '\n' > update/current_version \
    && cd var/www && ./update_thirdparty.sh \
    && cd /opt/AIL && (python3 -m compileall -q bin var/www || true)

# Runtime: unprivileged user owning the AIL sources (AIL writes generated files in the tree); the virtualenv and the compiled components stay read-only.
# Data directories and configuration files live on the /data volume (symbolic links), seeded from the samples.
RUN useradd --create-home --uid 10001 ail \
    && mkdir -p /data /tmp/screens && chmod 700 /tmp/screens \
    && for dir in DATA_KVROCKS PASTES CRAWLED_SCREENSHOT IMAGES FAVICONS FILES HASHS BASE64 Blooms indexdir logs temp; do \
         rm -rf "/opt/AIL/${dir}" && mkdir -p "/data/${dir}" && ln -s "/data/${dir}" "/opt/AIL/${dir}"; \
       done \
    && mkdir -p /data/submitted && rm -rf /opt/AIL/var/www/submitted && ln -s /data/submitted /opt/AIL/var/www/submitted \
    && cp /opt/AIL/configs/core.cfg.sample /data/core.cfg \
    && cp /opt/AIL/configs/update.cfg.sample /data/update.cfg \
    && sed -i 's/^auto_update.*/auto_update = False/' /data/update.cfg \
    && ln -sf /data/core.cfg /opt/AIL/configs/core.cfg \
    && ln -sf /data/update.cfg /opt/AIL/configs/update.cfg \
    && mkdir -p /opt/AIL/var/www/static/json /opt/AIL/var/www/static/csv \
    && chown -R ail:ail /data /tmp/screens \
    && chown ail:ail /opt/AIL \
    && find /opt/AIL -mindepth 1 -maxdepth 1 ! -name AILENV ! -name kvrocks ! -name redis ! -name tlsh -exec chown -R ail:ail {} +
COPY other_installers/docker/docker_start.sh /usr/local/bin/ail-entrypoint
RUN chmod 755 /usr/local/bin/ail-entrypoint

USER ail
VOLUME ["/data"]
EXPOSE 7000
HEALTHCHECK --interval=30s --timeout=10s --start-period=180s --retries=5 CMD curl -fsS -o /dev/null http://127.0.0.1:7000/login || exit 1
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/ail-entrypoint"]
