import sqlite3
from typing import Any
from typing import AnyStr

from litestar import Router
from litestar import WebSocket
from litestar import get
from litestar import websocket
from litestar.di import NamedDependency
from litestar.response import Template

from compute_space.core.auth.security_audit import external_ports
from compute_space.core.auth.security_audit import list_listening_ports
from compute_space.core.terminal import handle_terminal_ws
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.auth.auth import verify_owner_ws


# sync_to_thread: listing the ports runs `ss`.
@get("/system/", guards=[require_owner_auth], sync_to_thread=True)
def system_page(db: NamedDependency[sqlite3.Connection]) -> Template:
    """Serve the System Info page (security audit, storage, logs)."""
    # The ports table draws this many placeholder rows, so it keeps its height when the page script fills it in. An
    # empty or failed listing still shows one row, saying so.
    port_rows = max(1, len(external_ports(list_listening_ports(db=db))))
    return Template(template_name="system.html", context={"port_rows": port_rows})


@get("/diagnostics/", guards=[require_owner_auth])
async def diagnostics_page() -> Template:
    """Serve the Diagnostics page (copyable/downloadable debug bundle)."""
    return Template(template_name="diagnostics.html")


@get("/terminal/", guards=[require_owner_auth])
async def terminal_page() -> Template:
    """Serve the web terminal UI."""
    return Template(template_name="terminal.html")


class _LitestarTerminalAdapter:
    """Adapt a Litestar WebSocket to the framework-neutral ``TerminalWebsocket``
    Protocol that ``handle_terminal_ws`` expects."""

    def __init__(self, ws: WebSocket[Any, Any, Any]) -> None:
        self._ws = ws

    async def send(self, data: bytes) -> None:
        await self._ws.send_bytes(data)

    async def receive(self) -> AnyStr:
        data: AnyStr = await self._ws.receive_bytes()  # type: ignore[assignment]
        return data


@websocket("/terminal/ws")
async def terminal_ws(socket: WebSocket[Any, Any, Any]) -> None:
    """WebSocket endpoint for the terminal PTY bridge."""
    if not await verify_owner_ws(socket):
        return
    await socket.accept()
    await handle_terminal_ws(_LitestarTerminalAdapter(socket))


pages_system_routes = Router(
    path="/",
    route_handlers=[system_page, diagnostics_page, terminal_page, terminal_ws],
)
