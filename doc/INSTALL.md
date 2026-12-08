# AIL Framework - Installation Guide

This guide covers installing AIL on Debian, Ubuntu, Kali Linux and their
derivatives, both with the automated installer (`install_ail.sh`) and manually,
plus configuration, first launch, verification and troubleshooting.

---

## 1. What gets installed

| Component | Source | Location | Purpose |
|---|---|---|---|
| Redis 5.0 | compiled from `github.com/redis/redis` | `redis/` | in-memory cache, logs, queues (ports 6379, 6380, 6381) |
| Kvrocks | compiled from `github.com/apache/incubator-kvrocks` | `kvrocks/` | persistent database (port 6383, data in `DATA_KVROCKS/`) |
| YARA 4.3.0 | compiled | `/usr/local` | YARA trackers / retro hunts |
| tlsh | compiled | `tlsh/`, `/usr/local` | fuzzy hashing (C library + Python binding) |
| pgpdump | compiled | `pgpdump/`, `/usr/local/bin` | PGP block parsing |
| Python virtualenv | `virtualenv` + `requirements.txt` | `AILENV/` | all AIL Python dependencies |
| UI third-party assets | `var/www/update_thirdparty.sh` | `var/www/static/` | jQuery, Bootstrap, D3, Font Awesome, DataTables, ECharts |
| TLS certificate | `tools/gen_cert/` | `var/www/server.crt`, `server.key` | self-signed HTTPS for the web UI |
| Default admin user | `var/www/create_default_user.py` | `DEFAULT_PASSWORD` | first login |

Everything except the compiled C libraries (`make install` into `/usr/local`) and
the apt packages stays inside the repository directory, including the caches and
models that would otherwise go to `$HOME`:

| Data | Location |
|---|---|
| Python packages | `AILENV/` |
| NLTK / TextBlob corpora (~150 MB) | `AILENV/nltk_data/` |
| pip cache | `.cache/pip/` (`PIP_CACHE_DIR`, safe to delete) |
| EasyOCR models (downloaded at first OCR) | `.cache/easyocr/` (`EASYOCR_MODULE_PATH`) |
| Ultralytics / QR detector settings | `.cache/ultralytics/` (`YOLO_CONFIG_DIR`) |
| temporary build files during install | `.cache/tmp/` (`TMPDIR`, removed at the end) |
| Kvrocks database, items, screenshots, images, logs | `DATA_KVROCKS/`, `PASTES/`, `CRAWLED_SCREENSHOT/`, `IMAGES/`, `logs/` ... |

The environment variables are written to `AILENV/bin/activate`, which `bin/LAUNCH.sh`
sources before starting the modules and the web UI.

### 1.1 Installing on a separate data partition

Because all AIL files live in the repository directory, put the clone on the
partition with the most free space; the system disk only needs ~2 GB:

```bash
cd /path/to/data/partition            # e.g. /home/user/data or /srv
git clone https://github.com/ail-project/ail-framework.git
cd ail-framework && ./install_ail.sh --check
```

An existing (not yet installed) clone can simply be moved, optionally leaving a
symlink at the old path: `mv ~/ail-framework /data/ && ln -s /data/ail-framework ~/ail-framework`.
Do not move an **installed** AIL directory: `AILENV/bin/activate` contains absolute
paths (re-run the installer after moving it).

---

## 2. Requirements

| Requirement | Value |
|---|---|
| OS | see the support matrix below (any apt-based distribution with Python ≥ 3.10) |
| User | a **regular user with sudo rights** (root only with `--allow-root`, e.g. in containers) |
| Python | 3.10 or newer (the distribution's `python3`) |
| Disk (AIL directory) | **≥ 12 GB free** with CPU-only PyTorch, **≥ 20 GB** with the CUDA build, plus room for collected data |
| Disk (system, `/usr` and `/var`) | **≥ 2 GB free** for apt packages and `/usr/local` libraries (checked separately when AIL is on another partition) |
| RAM | ≥ 4 GB (Kvrocks compilation), 8 GB+ recommended for running AIL |
| Network | access to GitHub, PyPI, `download.pytorch.org` and a few CDNs (jsdelivr, datatables, jquery, d3js) |
| Install method | **`git clone`**: a ZIP/tarball download does not work (git submodules and tags are required) |
| Free TCP ports | 6379 (or another port, see 5.2), 6380, 6381, 6383, 7000 |
| Architecture | x86_64 or aarch64 (arm64) |

### 2.1 Operating system support matrix

| Distribution | Release | Python | Status | Notes |
|---|---|---|---|---|
| Ubuntu | 24.04 LTS (noble) | 3.12 | supported | `universe` component required (enabled automatically) |
| Ubuntu | 22.04 LTS (jammy) | 3.10 | supported | `universe` component required (enabled automatically) |
| Ubuntu | 20.04 LTS (focal) | 3.8 | **not supported** | Python too old |
| Debian | 13 (trixie) | 3.13 | supported | renamed `t64` libraries are resolved automatically |
| Debian | 12 (bookworm) | 3.11 | supported | |
| Debian | 11 (bullseye) | 3.9 | **not supported** | Python too old |
| Kali Linux | Rolling | 3.13 / 3.14 | supported | GCC ≥ 16: Redis is built with `MALLOC=libc` automatically |
| Linux Mint, Pop!_OS, Zorin, elementary | Ubuntu 22.04+ based | | supported | detected as Ubuntu (`ID_LIKE`) |
| Parrot OS, Raspberry Pi OS, other Debian derivatives | Debian 12+ based | | supported | detected as Debian (`ID_LIKE`) |
| WSL 2 (Ubuntu / Debian / Kali) | | | supported | UI reachable from Windows on `https://localhost:7000` |
| Fedora, RHEL, Arch, macOS | | | not supported by `install_ail.sh` | see `other_installers/` (CentOS) or Docker |

How portability is handled:

- **Package names**: `installing_deps.sh` keeps a single package list
  (`./installing_deps.sh --print-packages`). Old names (`libzbar0`, `libadns1`,
  `libmagic1`, `libfreetype6-dev`, `p7zip-full`) are provided by their renamed
  replacements on newer releases (`libzbar0t64`, `libadns1t64`, `libmagic1t64`,
  `libfreetype-dev`, `7zip`), so the same list works on every supported release.
  The installer simulates the installation (`apt-get install -s`) before changing anything.
- **Ubuntu universe**: `virtualenv`, `libadns1-dev`, `libfuzzy-dev` and
  `p7zip-full` live in `universe`, which is often disabled on minimal/cloud images.
  The installer enables it with `add-apt-repository universe`.
- **Non-interactive apt**: packages are installed with `DEBIAN_FRONTEND=noninteractive`
  (no tzdata/keyboard prompts on minimal systems and containers).
- **Root / containers**: with `--allow-root` the installer runs without sudo and
  installs `sudo` itself if missing (used by `installing_deps.sh`).
- **Python packages**: the requirements resolve with binary wheels on Python 3.10
  to 3.14 (glibc ≥ 2.35); `gcld3`, `yara-python`, `crcmod` are compiled from
  source with the installed build tools.
- **Compilers**: Redis 5.0 falls back to the libc allocator on GCC ≥ 16.

---

## 3. Automated installation (recommended)

```bash
git clone https://github.com/ail-project/ail-framework.git
cd ail-framework

# 1. Pre-flight checks only (installs nothing)
./install_ail.sh --check

# 2. Install, then launch AIL and wait for the web UI
./install_ail.sh --start
```

### 3.1 Options

| Option | Description |
|---|---|
| `--listen ADDR` | Address the web UI binds to. Default `127.0.0.1` (local only). Use `0.0.0.0` to reach it from other machines. |
| `--flask-port PORT` | Web UI port (default 7000). |
| `--redis-cache-port PORT` | Port of the AIL Redis cache. Default 6379. If 6379 is busy, the first free port in 6390-6399 is used automatically. |
| `--torch-cpu` | Install CPU-only PyTorch (default when `nvidia-smi` is not found). Saves about 5 GB. |
| `--torch-cuda` | Install the default PyTorch build from PyPI (with CUDA libraries). |
| `--start` | Launch AIL after the installation and wait until the web UI answers. |
| `--check` | Run the pre-flight checks and exit. |
| `--skip-disk-check` | Continue even if free disk space is below the minimum. |
| `--allow-root` | Allow running as root (Docker/LXC containers, minimal installs without sudo). |
| `-y`, `--yes` | Do not ask for confirmation. |

Run the installer from a terminal: sudo asks for the password once and the
credentials are kept alive during the build. Without a terminal (IDE/agent shells,
automation), sudo cannot prompt; set `SUDO_ASKPASS` to a helper program that prints
the password (and `chmod 700` it, delete it afterwards). Every sudo call of the
installer and of `installing_deps.sh` then uses `sudo -A`:

```bash
SUDO_ASKPASS=/path/to/private/askpass.sh ./install_ail.sh -y --start < /dev/null
```

### 3.2 What the installer does

1. **Pre-flight checks**: distribution and family (Ubuntu / Debian / Kali,
   derivatives via `ID_LIKE`), architecture, WSL, user and sudo rights, git clone,
   Python version, availability of every system package (`apt-get install -s`),
   Ubuntu `universe`, active foreign virtualenv, GPU detection, free disk, RAM,
   TCP ports (6379/6380/6381/6383/7000), GitHub reachability. Any error aborts
   the installation before anything is changed.
2. Asks for the sudo password once and keeps it alive during the long build
   (as root with `--allow-root`: installs `sudo` if it is missing).
3. On Ubuntu, enables the `universe` component if needed.
4. Installs base packages (`git curl wget openssl iproute2 python3-dev python3-venv virtualenv screen`)
   and checks again that all the packages of `installing_deps.sh` are available.
5. Initializes git submodules and fetches tags (needed by the AIL updater).
6. Creates `configs/core.cfg` (from `core.cfg.sample`) and writes the Redis cache
   port, Flask host and Flask port.
7. Runs `installing_deps.sh` (see section 4); everything is logged to
   `logs/install-<date>.log`.
8. Verifies the installation: compiled binaries, certificate, default password,
   UI assets, and imports of the main Python modules inside `AILENV`.
9. With `--start`: runs `bin/LAUNCH.sh -l` (with `AIL_SKIP_UPDATE=1`) and polls
   `https://127.0.0.1:<port>/` for up to 3 minutes.
10. Prints the URL and the default credentials.

The installer can be run again after fixing a failure: every step is idempotent
(existing clones and `AILENV` are reused).

---

## 4. Manual installation

```bash
# Ubuntu only: enable the universe component
sudo apt-get install -y software-properties-common && sudo add-apt-repository -y universe

git clone https://github.com/ail-project/ail-framework.git
cd ail-framework
git submodule update --init --recursive
./installing_deps.sh
```

`installing_deps.sh` performs, in order:

| Step | Details |
|---|---|
| apt packages | `git python3-pip virtualenv python3-dev python3-tk libfreetype6-dev screen g++ unzip libsnappy-dev cmake automake libtool make gcc pkg-config wget libssl-dev python3-numpy protobuf-compiler libprotobuf-dev python3-opencv libzbar0 libmagic1 libadns1 libadns1-dev libev-dev libgmp-dev graphviz libfuzzy-dev build-essential libffi-dev autoconf p7zip-full` (list printed by `./installing_deps.sh --print-packages`), installed non-interactively. On Debian 13, Ubuntu 24.04 and Kali the old names resolve automatically to their `t64` / renamed replacements. |
| submodules | `ail-yara-rules`, `misp-taxonomies`, `misp-galaxy` |
| Redis 5.0 | `make`; if it fails (GCC ≥ 16) it is rebuilt with `make MALLOC=libc` |
| tlsh | `./make.sh` + `sudo make install` + `ldconfig` |
| pgpdump | `autoreconf`, `./configure`, `make`, `sudo make install` |
| YARA 4.3.0 | `bootstrap`, `configure`, `make`, `sudo make install`, `make check` |
| Kvrocks | `./x.py build -j 4` (the longest step: 10-30 minutes), creates `DATA_KVROCKS/` |
| `configs/core.cfg` | copied from `core.cfg.sample` if it does not exist |
| `install_virtualenv.sh` | creates `AILENV` (adds `AIL_HOME`, `AIL_BIN`, `AIL_FLASK`, `AIL_REDIS`, `AIL_KVROCKS` to its activate script), installs `pip setuptools wheel`, `pybgpranking`, `requirements.txt`, the tlsh Python binding, the NLTK/TextBlob corpora, and runs `var/www/update_thirdparty.sh` |
| certificate | `tools/gen_cert/gen_root.sh` + `gen_cert.sh`, copied to `var/www/` |
| version | `git describe --tags` → `update/current_version` |
| default user | launches Kvrocks, runs `create_default_user.py`, stops everything |

To get CPU-only PyTorch with a manual install, run
`export PIP_EXTRA_INDEX_URL=https://download.pytorch.org/whl/cpu` before `./installing_deps.sh`.

---

## 5. Configuration

The local configuration is `configs/core.cfg` (not tracked by git; new keys from
`core.cfg.sample` are merged automatically at each launch, existing values are kept).

### 5.1 Web UI address (dashboard not reachable)

By default the UI listens on **`127.0.0.1:7000`** and is only reachable from the
AIL host itself, over **HTTPS**:

```ini
[Flask]
baseUrl = /
host = 127.0.0.1
port = 7000
```

To access it from another machine, set `host = 0.0.0.0` (or install with
`--listen 0.0.0.0`), open the port in the firewall / cloud security group, restart
the UI (`./bin/LAUNCH.sh -k && ./bin/LAUNCH.sh -l`), and browse to
`https://<server-ip>:7000` (accept the self-signed certificate). Alternatively keep
`127.0.0.1` and use an SSH tunnel: `ssh -L 7000:127.0.0.1:7000 user@server`.

### 5.2 Ports and an existing Redis server

| Port | Service | Config |
|---|---|---|
| 6379 | Redis cache | `configs/6379.conf`, `[Redis_Cache] port` in `core.cfg` |
| 6380 | Redis log | `configs/6380.conf` |
| 6381 | Redis queues | `configs/6381.conf` |
| 6383 | Kvrocks | `configs/6383.conf` (password `ail`) |
| 7000 | Web UI | `[Flask] port` |

Port 6379 is the default Redis port and is often already used (a system
`redis-server`, Docker containers such as Wazuh/MISP/TheHive stacks…). If another
Redis answers on 6379, AIL connects to the wrong server (authentication errors,
`500 Internal Server Error` at login, data written to a foreign Redis).

Move the AIL cache to a free port by editing **only** `configs/core.cfg`:

```ini
[Redis_Cache]
host = localhost
port = 6390
```

`bin/LAUNCH.sh` reads this value and starts the AIL cache with `--port 6390`
(no tracked file needs to be edited). The installer does this automatically when
6379 is busy.

### 5.3 Other settings

- Crawler (Lacus) URL and API key: UI → Settings → Crawler.
- Kvrocks data directory: `dir DATA_KVROCKS` in `configs/6383.conf` (relative to the AIL directory).
- Syslog output: `[Logs]` section of `core.cfg`.

---

## 6. Running AIL

```bash
./bin/LAUNCH.sh -l     # launch Redis, Kvrocks, modules and the web UI
./bin/LAUNCH.sh -k     # stop everything
./bin/LAUNCH.sh -r     # restart
./bin/LAUNCH.sh -t     # run the test suite
./bin/LAUNCH.sh -rp    # reset the admin password
./bin/LAUNCH.sh -u     # update AIL (git pull + migrations)
./bin/LAUNCH.sh -ut    # re-download the UI third-party assets
./bin/LAUNCH.sh -m     # interactive menu
```

`LAUNCH.sh -l` first runs the auto-updater (`git pull` on master). Set
`AIL_SKIP_UPDATE=1` to skip it. If tracked files are modified locally, the updater
prints "Please, commit your changes or stash them" and skips the update; AIL still
starts.

Components run in `screen` sessions: `Redis_AIL`, `KVROCKS_AIL`, `Script_AIL`,
`Flask_AIL`, `Logging_AIL`. Inspect one with `screen -r Flask_AIL`
(`Ctrl+A N`/`P` to switch windows, `Ctrl+A D` to detach). Module logs are in `logs/`.

### First login

The credentials are printed at the end of the installation and stored in
`DEFAULT_PASSWORD` (deleted after the first login):

```
email=admin@admin.test
password=<generated>
```

---

## 7. Verifying an installation

```bash
. ./AILENV/bin/activate
ls redis/src/redis-server kvrocks/build/kvrocks var/www/server.crt DEFAULT_PASSWORD
python -c "import redis, flask, yara, tlsh, magic, gcld3, pyfaup, pymupdf, cv2"
screen -ls                                   # Redis_AIL, KVROCKS_AIL, Script_AIL, Flask_AIL
./redis/src/redis-cli -p 6383 -a ail PING    # Kvrocks -> PONG
curl -k https://127.0.0.1:7000/              # web UI
./bin/LAUNCH.sh -t                           # test suite
```

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `src/jemalloc_cpp.cpp: 'std::__throw_bad_alloc' is not a member of 'std'` while building Redis | Redis 5.0 bundled jemalloc vs GCC ≥ 16 | fixed: `installing_deps.sh` retries with `make MALLOC=libc` |
| `git checkout 5.0: pathspec '5.0' did not match` (#266) | Redis cloned from the old `antirez/redis` repo | fixed in the CentOS script; delete `redis/` and re-run |
| `ModuleNotFoundError: No module named 'setuptools'` at the tlsh step | virtualenv no longer installs setuptools for Python ≥ 3.12 | fixed: `pip install -U pip setuptools wheel`, tlsh installed with `pip install ./tlsh/py_ext` |
| `./AILENV/bin/activate: No such file or directory`, or `pushd /tools/gen_cert` fails | installer run while another virtualenv was active: AILENV was never created and `AIL_HOME` stayed empty | fixed: AILENV creation and activation no longer depend on `$VIRTUAL_ENV` |
| `mkdir: cannot create directory 'yara_temp': File exists` on a second run | leftover from an interrupted run | fixed: the directory is cleaned first |
| `git describe ... No names found` | fork without tags | fixed: warning instead of abort; run `git fetch --tags https://github.com/ail-project/ail-framework.git` |
| UI without CSS/JS/icons, blank dashboard (#194) | `update_thirdparty.sh` downloads failed silently | fixed: the script now checks the assets and exits with an error; re-run `./bin/LAUNCH.sh -ut` |
| Dashboard not reachable from another machine (#204, #452) | Flask listens on `127.0.0.1` | section 5.1 |
| `500 Internal Server Error` at login, `AUTH`/`NOAUTH` errors (#314) | another Redis on port 6379 | section 5.2 |
| `Error 111 connecting to localhost:6383` (#186) | Kvrocks not running / not built | check `kvrocks/build/kvrocks`, `screen -r KVROCKS_AIL` |
| `6380 Redis not ready` loop (#216) | Redis not built or port conflict | check `redis/src/redis-server`, `ss -ltnp | grep 638` |
| Flask: `ssl ... No such file` | certificate not generated (installation stopped early) | `cd tools/gen_cert && ./gen_root.sh && ./gen_cert.sh && cp server.crt server.key ../../var/www/` |
| `No space left on device` (pip / Kvrocks build) | not enough disk (PyTorch + CUDA ≈ 8 GB) | free space, or use CPU-only PyTorch (`--torch-cpu`) |
| Install stuck for a long time on `Cloning into ...` | slow connection to GitHub (PyPI and apt mirrors are often much faster) | fixed: shallow clones; check the speed with `curl -o /dev/null -w '%{speed_download}' https://codeload.github.com/...` |
| Very slow install / Kvrocks build killed | low RAM | add swap or use a machine with ≥ 4 GB RAM |
| `E: Unable to locate package virtualenv` / `libadns1-dev` / `libfuzzy-dev` (Ubuntu) | `universe` component disabled | `sudo add-apt-repository -y universe && sudo apt-get update` (done automatically by `install_ail.sh`) |
| `E: Package 'libzbar0' has no installation candidate` | outdated package lists | `sudo apt-get update`, then re-run |
| `Python 3.8/3.9 is too old` | Ubuntu 20.04 / Debian 11 | upgrade the OS to Ubuntu 22.04+ / Debian 12+ |
| `sudo: command not found` / user not in sudoers (Debian) | Debian installed with a root password: the first user has no sudo rights | as root: `apt-get install sudo && usermod -aG sudo <user>`, log out and in again |
| `sudo: a terminal is required to read the password` / "no terminal is available" | installer started without a terminal (e.g. `!` command in an IDE/agent) | run it in a terminal window, or use `SUDO_ASKPASS` (section 3.1) |
| Installer stops on "Do not run the installer as root" | running as root (containers, Kali live/root sessions) | use a regular user, or `--allow-root` |
| apt waits for a timezone/keyboard answer | interactive package configuration | fixed: `DEBIAN_FRONTEND=noninteractive` is passed through sudo |
| `LookupError: Resource 'punkt_tab' not found` / `MissingCorpusError` (term trackers, CEDetector) | `punkt_tab` not downloaded, or corpora downloaded to a directory NLTK does not search | fixed: corpora in `AILENV/nltk_data`, `punkt_tab` added. Manual fix: `. AILENV/bin/activate && python -m nltk.downloader -d "$VIRTUAL_ENV/nltk_data" punkt punkt_tab vader_lexicon` |
| `RuntimeWarning: NLTK will not read data from ... writable by another account` | NLTK ≥ 3.10 ignores group/world-writable data directories; Debian/Ubuntu/Kali users have umask 002 | fixed: `chmod go-w` on the data directory before downloading. Manual fix: `chmod -R go-w AILENV/nltk_data ~/nltk_data` then download again |

Useful logs: `logs/install-*.log` (automated installer), `logs/` (modules),
`screen -r Flask_AIL` (web UI errors).

---

## 9. Installation issues fixed in this repository

| # | File | Root cause | Fix |
|---|---|---|---|
| 1 | `installing_deps.sh`, `update/bin/Update_Redis.sh`, `other_installers/centos_installing_deps.sh` | Redis 5.0 does not compile with GCC ≥ 16 (bundled jemalloc 5.1 uses a removed libstdc++ symbol) | fallback build with `MALLOC=libc` |
| 2 | `install_virtualenv.sh` | `virtualenv` does not seed `setuptools`/`wheel` for Python ≥ 3.12; `setup.py install` is deprecated | install `pip setuptools wheel`; `pip install ./tlsh/py_ext` |
| 3 | `install_virtualenv.sh`, `installing_deps.sh`, CentOS script | AILENV creation and activation guarded by `[ -z "$VIRTUAL_ENV" ]`: with another venv active, AILENV was never created and `AIL_HOME`/`AIL_FLASK` stayed empty | test for `AILENV/bin/activate`, always activate AILENV |
| 4 | `installing_deps.sh` | `mkdir yara_temp` aborts a re-run after an interrupted install | `rm -rf yara_temp` first |
| 5 | `installing_deps.sh` | `git describe --tags` aborts the install when no tag exists (forks) | warning instead of abort |
| 6 | `installing_deps.sh` | dead `sed` on `configs/6383.conf` (pattern `dir /tmp/kvrocks` no longer exists) | removed, documented |
| 7 | `var/www/update_thirdparty.sh` | download failures are silent → broken UI (#194); dead `mv temp/font-awesome/` | asset check + non-zero exit; dead line removed |
| 8 | `bin/LAUNCH.sh` | Redis cache port hard-coded to 6379 → conflicts with any existing Redis (#314) | port read from `[Redis_Cache]` in `core.cfg` and passed with `--port` |
| 9 | `other_installers/centos_installing_deps.sh` | tagless `antirez/redis` repo (#266), non-existent `bin/helper/gen_cert` path | `redis/redis` repo, `tools/gen_cert` |
| 10 | `installing_deps.sh` | apt packages spread over many commands, interactive prompts possible (`DEBIAN_FRONTEND` dropped by sudo), `libmagic1` (python-magic) and `git` not installed | single `APT_PACKAGES` list (`--print-packages`), non-interactive install, missing packages added |
| 11 | `install_virtualenv.sh` | NLTK/TextBlob corpora downloaded with `HOME=tlsh/py_ext` (a directory NLTK never searches) and to `~/nltk_data`; `punkt_tab` missing (required by NLTK ≥ 3.8.2); NLTK ≥ 3.10 refuses group-writable data directories (umask 002) → term trackers crash with `LookupError` | corpora in `AILENV/nltk_data` with `go-w`, `punkt_tab` added |
| 12 | `install_virtualenv.sh`, `install_ail.sh` | pip cache, EasyOCR models, Ultralytics settings and build temp files written to `$HOME` and `/tmp` (system disk) | kept inside the AIL directory (`.cache/`), disk space checked per filesystem |
| 13 | `installing_deps.sh`, `install_ail.sh` | full-history git clones (Redis 218 MB, misp-galaxy 57 MB): hours of download on slow links to GitHub | shallow clones (`--depth 1`) for Redis, tlsh, pgpdump, Kvrocks and the submodules |
| 14 | new `install_ail.sh` | no OS detection, Ubuntu `universe` not enabled, no pre-flight checks (disk, ports, user, packages, git clone), no logging, no verification | automated multi-distribution installer |

---

## 10. Updating and resetting

```bash
./bin/LAUNCH.sh -u                 # update AIL code, submodules and run migrations
. ./AILENV/bin/activate && pip install -U -r requirements.txt   # refresh Python packages
./bin/LAUNCH.sh -ut                # refresh UI assets
./reset_AIL.sh                     # reset AIL data (destructive, read the script first)
```
