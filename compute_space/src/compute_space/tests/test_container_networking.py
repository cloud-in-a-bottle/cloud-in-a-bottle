import socket
import subprocess

import pytest

from compute_space.core.containers import CONTAINER_GATEWAY_IP

_IMAGE = "docker.io/library/python:3.12-alpine"

# Unanswered probes would reset the connection after 4s. A plain read timeout has no errno; a reset one is ETIMEDOUT.
_IDLE_WITH_KEEPALIVE = """
import socket, sys
conn = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=10)
conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 1)
conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 1)
conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
conn.settimeout(10)
try:
    print("received", conn.recv(1))
except TimeoutError as error:
    print("idle" if error.errno is None else "reset")
"""


@pytest.mark.requires_containers
def test_idle_connection_survives_tcp_keepalive() -> None:
    with socket.create_server((CONTAINER_GATEWAY_IP, 0)) as server:
        port = server.getsockname()[1]
        result = subprocess.run(
            ["podman", "run", "--rm", _IMAGE, "python", "-c", _IDLE_WITH_KEEPALIVE, CONTAINER_GATEWAY_IP, str(port)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "idle"
