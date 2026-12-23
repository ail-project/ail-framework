"""Exercise AIL's Valkey configurations without using a running deployment."""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import redis


ROOT = Path(__file__).resolve().parents[1]
VALKEY = os.environ.get('AIL_VALKEY') or str(ROOT / 'valkey' / 'src')
SEARCH_PATH = os.pathsep.join((VALKEY, os.environ['PATH']))
SERVER = shutil.which('valkey-server', path=SEARCH_PATH)
CLI = shutil.which('valkey-cli', path=SEARCH_PATH)


@unittest.skipUnless(SERVER and CLI, 'Build Valkey with update/bin/Update_Valkey.sh first')
class TestValkey(unittest.TestCase):
    def test_in_memory_servers(self):
        for port, old_filename in ((6379, 'dump.rdb'), (6380, 'dump2.rdb'), (6381, 'dump3.rdb')):
            with self.subTest(port=port), tempfile.TemporaryDirectory() as directory:
                config = ROOT / 'configs' / f'{port}.conf'
                self.assertIn(f'port {port}', config.read_text().splitlines())
                # Valkey would fail startup if it tried to read this as an RDB.
                old_dump = Path(directory) / old_filename
                old_dump.write_bytes(b'old cache')
                socket = os.path.join(directory, 'valkey.sock')
                command = [SERVER, str(config), '--port', '0', '--unixsocket', socket]
                with subprocess.Popen(command, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as server:
                    try:
                        for _ in range(100):
                            if server.poll() is not None:
                                self.fail(server.stdout.read().decode())
                            if os.path.exists(socket):
                                break
                            time.sleep(0.05)
                        self.assertEqual(subprocess.check_output([CLI, '-s', socket, 'PING'], timeout=5), b'PONG\n')
                        with redis.Redis(unix_socket_path=socket, db=2, decode_responses=True) as client:
                            self.assertIn('valkey_version', client.info('server'))
                            self.assertEqual(client.config_get('save')['save'], '')
                            self.assertEqual(client.config_get('appendonly')['appendonly'], 'no')
                            client.rpush('queue', 'item')
                            self.assertEqual(client.lpop('queue'), 'item')
                        subprocess.run([CLI, '-s', socket, 'SHUTDOWN'], check=True, timeout=5)
                        self.assertEqual(server.wait(timeout=5), 0)
                        self.assertEqual(old_dump.read_bytes(), b'old cache')
                        self.assertEqual(list(Path(directory).glob('*.rdb')), [old_dump])
                    finally:
                        if server.poll() is None:
                            server.kill()
