#!/bin/bash
# Build the same Valkey release for new installs and upgrades.
set -e

cd "$(dirname "$0")/../.."
version=9.2.2
if [ ! -e valkey ]; then
    git clone --depth 1 --branch "$version" https://github.com/valkey-io/valkey.git valkey
elif [ ! -d valkey/.git ]; then
    echo "Expected a Valkey checkout in $PWD/valkey" >&2
    exit 1
elif ! git -C valkey describe --tags --exact-match --match "$version" HEAD >/dev/null 2>&1; then
    git -C valkey fetch --depth 1 origin "refs/tags/$version:refs/tags/$version"
    git -C valkey checkout --detach "refs/tags/$version"
fi

make -C valkey -j 4
valkey/src/valkey-server --version
valkey/src/valkey-cli --version
