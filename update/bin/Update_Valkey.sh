#!/bin/bash
# Build the latest stable Valkey release for new installs and upgrades.
set -eo pipefail

cd "$(dirname "$0")/../.."
repo=https://github.com/valkey-io/valkey.git
# Only MAJOR.MINOR.PATCH tags are releases. Exclude release candidates.
if ! version=$(git ls-remote --tags --refs "$repo" |
    sed -nE 's#^[[:xdigit:]]+[[:space:]]+refs/tags/([0-9]+\.[0-9]+\.[0-9]+)$#\1#p' |
    sort -V | tail -n 1) || [[ -z $version ]]; then
    version=9.2.2
    echo "Could not determine the latest stable Valkey release. Using $version." >&2
fi

valkey_is_current() {
    [[ -x valkey/src/valkey-server && -x valkey/src/valkey-cli ]] &&
        [[ "$(valkey/src/valkey-server --version) " == *" v=$version "* ]] &&
        [[ "$(valkey/src/valkey-cli --version) " == "valkey-cli $version "* ]]
}

if valkey_is_current; then
    echo "Valkey $version is already installed"
    exit 0
fi

echo "Building Valkey $version"
if [ ! -e valkey ]; then
    git clone --depth 1 --branch "$version" "$repo" valkey
elif [ ! -d valkey/.git ]; then
    echo "Expected a Valkey checkout in $PWD/valkey" >&2
    exit 1
elif ! git -C valkey describe --tags --exact-match --match "$version" HEAD >/dev/null 2>&1; then
    git -C valkey fetch --depth 1 "$repo" "refs/tags/$version:refs/tags/$version"
    git -C valkey checkout --detach "refs/tags/$version"
fi

make -C valkey -j 4
if ! valkey_is_current; then
    echo "Expected Valkey $version for both the server and CLI after building" >&2
    exit 1
fi
echo "Installed Valkey $version"
