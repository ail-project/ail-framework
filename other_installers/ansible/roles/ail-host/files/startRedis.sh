#!/bin/bash

cd /opt/AIL-framework/configs || exit 1
server=/opt/AIL-framework/valkey/src/valkey-server
"$server" 6379.conf &
"$server" 6380.conf &
exec "$server" 6381.conf
