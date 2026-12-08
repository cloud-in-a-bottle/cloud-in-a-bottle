import sqlite3
from typing import Any
from typing import AnyStr

from litestar import Router
from litestar import WebSocket
from litestar import get
from litestar import websocket
from litestar.di import NamedDependency
from litestar.response import Template
from litestar.serialization import decode_json
from litestar.serialization import encode_json

from compute_space.config import Config
from compute_space.core.storage import latest_usage_snapshot
from compute_space.core.terminal import handle_terminal_ws
from compute_space.web.auth.auth import require_owner_auth
from compute_space.web.auth.auth import verify_owner_ws
from compute_space.web.routes.api.system import listening_ports_response


# sync_to_thread: listing the ports runs `ss`.
@get("/system/", guards=[require_owner_auth], sync_to_thread=True)
def system_page(config: NamedDependency[Config], db: NamedDependency[sqlite3.Connection]) -> Template:
    """Serve the System Info page (security audit, storage, logs)."""
    # Sent with the page, so these sections are filled in at first paint. Storage comes along once the background
    # loop has measured it; before that, measuring takes seconds, so the page script fetches it.
    return Template(
        template_name="system.html",
        context={
            "listening_ports": decode_json(encode_json(listening_ports_response(db))),
            "storage_status": decode_json(encode_json(latest_usage_snapshot(config))),
        },
    )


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
