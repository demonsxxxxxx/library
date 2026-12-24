"""Accept one private connection at a time. Only the existing broker reads requests."""
import os
import socket
import subprocess
import sys
from pathlib import Path

from library.share_index.connector import peer_uid

OWNER_UID = 1001


def main() -> None:
    os.umask(0o077)
    memory = Path('/sys/fs/cgroup/memory')
    limit = int((memory / 'memory.limit_in_bytes').read_text())
    if limit != 192 * 1024**2 or int((memory / 'memory.memsw.limit_in_bytes').read_text()) != limit:
        raise SystemExit('Broker requires its 192 MiB cgroup with no swap')

    scratch = Path('/run/library-share-broker-private')
    scratch.mkdir(mode=0o700)
    command = [
        sys.executable, '-B', '/opt/release/scripts/share_index_broker.py',
        '--scratch', str(scratch), '--client-uid', str(OWNER_UID), *sys.argv[1:],
    ]
    endpoint = Path('/ipc/broker.sock')
    if endpoint.is_socket():
        endpoint.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(endpoint))
        os.chown(endpoint, 0, OWNER_UID)
        endpoint.chmod(0o660)
        listener.listen(2)
        while True:
            client, _ = listener.accept()
            with client:
                if peer_uid(client) != OWNER_UID:
                    continue
                with subprocess.Popen(
                    command, stdin=client, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ) as child:
                    try:
                        child.wait(timeout=100)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=10)


if __name__ == '__main__':
    main()
