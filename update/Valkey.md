# Switching from Redis 5 to Valkey

The cache (6379), logs (6380) and queues (6381) start empty. No data migration
is needed. Valkey ignores existing Redis dumps and leaves them untouched.
Automatic snapshots and append-only files are disabled. Persistent AIL data
stays in Kvrocks on port 6383.

From the AIL root, stop the old installation, pull the new code and start AIL.
Let any work you want to finish drain from the queues before stopping.

```bash
./bin/LAUNCH.sh -k
git pull --ff-only
./update/bin/Update_Valkey.sh
./bin/LAUNCH.sh -l
```

If you already pulled the new code, build Valkey before running `-k`. The
new launcher uses `valkey-cli` to stop the old `Redis_AIL` screen too.

Keep the `Redis_*` and `RedisPubSub` sections in `configs/core.cfg`. AIL uses
the redis-py client for Valkey and Kvrocks. Existing virtual environments
work without changes. The launcher defaults to `$AIL_HOME/valkey/src`.
Set `AIL_VALKEY` to a directory containing `valkey-server` and `valkey-cli`
to use an existing installation.

`./bin/LAUNCH.sh --launchValkey` (`-lv`) starts only the `Valkey_AIL` screen.
Use `--launchValkeyVerify` (`-lvv`) to wait for all three ports to answer
`PING`. The old `-lr`, `-lrv`, `--launchRedis` and `--launchRedisVerify`
options still work.
