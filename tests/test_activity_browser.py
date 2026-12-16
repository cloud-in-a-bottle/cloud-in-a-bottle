import socket
import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest
import requests
from playwright.sync_api import Browser
from playwright.sync_api import Page
from playwright.sync_api import Route

from compute_space.tests.local_stack import LocalStack
from compute_space.tests.local_stack import complete_setup
from compute_space.tests.local_stack import make_local_stack_config
from compute_space.tests.utils import managed_router

# The page re-checks idleness every 10s, so this is past the 5 minute timeout however the checks line up.
PAST_IDLE_MS = 5 * 60 * 1000 + 15_000
OWNER_PAGES = ["/dashboard", "/app_detail/notes", "/system/", "/settings", "/add_app", "/diagnostics/"]

# Lets a test hide and show the tab: headless Chromium always reports it visible.
VISIBILITY_SCRIPT = """
window.__visibility = 'visible';
Object.defineProperty(document, 'visibilityState', {get: () => window.__visibility, configurable: true});
window.__setVisibility = (v) => {
  window.__visibility = v;
  document.dispatchEvent(new Event('visibilitychange'));
};
"""

# Records every WebSocket the page opens, so a test can see which are still open.
SOCKET_TRACKING_SCRIPT = """
window.__sockets = [];
const NativeWebSocket = window.WebSocket;
window.WebSocket = class extends NativeWebSocket {
  constructor(...args) { super(...args); window.__sockets.push(this); }
};
"""
SOCKET_STATES = "window.__sockets.map(s => s.readyState === WebSocket.CLOSED ? 'closed' : 'open')"
LOG_LINE = "line from the app"


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalStack]:
    config = make_local_stack_config(
        data_root_dir=str(tmp_path_factory.mktemp("activity")),
        port=_unused_port(),
        zone_name="activity",
        default_apps=[],
    )
    with managed_router(config):
        yield LocalStack(config=config)


@pytest.fixture(scope="module")
def owner(stack: LocalStack) -> requests.Session:
    session = complete_setup(stack)
    with closing(sqlite3.connect(stack.config.db_path)) as db, db:
        db.execute(
            "INSERT INTO apps (app_id, name, version, repo_path, local_port, status)"
            " VALUES ('notesapp0001', 'notes', '1.0', '/tmp/notes', 29998, 'running')"
        )
    return session


def _fake_system_agent(route: Route) -> None:
    # The local stack has no system agent; answer the update calls the settings page makes on load.
    if route.request.url.endswith("/api/settings/get-remote"):
        route.fulfill(json={"url": "https://github.com/cloud-in-a-bottle/cloud-in-a-bottle", "ref": "v1.0.0"})
    else:
        route.fulfill(json={"state": "UP_TO_DATE"})


@pytest.fixture
def page(browser: Browser, stack: LocalStack, owner: requests.Session) -> Iterator[Page]:
    context = browser.new_context()
    context.add_cookies([{"name": c.name, "value": c.value, "url": stack.router_url} for c in owner.cookies])
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route_web_socket("**/app_logs_stream/notesapp0001", lambda ws: ws.send(LOG_LINE))
    page.route("**/api/app_status/notesapp0001", lambda route: route.fulfill(json={"status": "running"}))
    page.route("**/api/settings/get-remote", _fake_system_agent)
    page.route("**/api/settings/update", _fake_system_agent)
    page.add_init_script(VISIBILITY_SCRIPT)
    page.add_init_script(SOCKET_TRACKING_SCRIPT)
    page.clock.install()
    yield page
    context.close()
    assert not errors, errors


def _record_requests(page: Page) -> list[str]:
    urls: list[str] = []
    page.on("request", lambda r: urls.append(r.url))
    return urls


@pytest.mark.parametrize("path", OWNER_PAGES)
@pytest.mark.parametrize("inactive_by", ["idle", "hidden"])
def test_page_makes_no_requests_and_holds_no_sockets_while_inactive(
    page: Page, stack: LocalStack, path: str, inactive_by: str
) -> None:
    urls = _record_requests(page)
    page.goto(f"{stack.router_url}{path}")
    page.wait_for_load_state("networkidle")
    if inactive_by == "idle":
        page.clock.fast_forward(PAST_IDLE_MS)
    else:
        page.evaluate("window.__setVisibility('hidden')")
    # Let anything already in flight finish.
    page.wait_for_timeout(300)
    before = len(urls)

    page.clock.run_for(2 * 60 * 1000)
    page.wait_for_timeout(300)
    assert urls[before:] == []
    assert "open" not in page.evaluate(SOCKET_STATES)


def test_polling_and_log_stream_resume_on_input(page: Page, stack: LocalStack) -> None:
    urls = _record_requests(page)
    page.goto(f"{stack.router_url}/app_detail/notes")
    page.wait_for_function(f"document.getElementById('app-logs').textContent.includes('{LOG_LINE}')")
    page.clock.fast_forward(PAST_IDLE_MS)
    page.wait_for_function(f"{SOCKET_STATES}.join() === 'closed'")
    before = len(urls)

    page.mouse.move(10, 10)
    page.wait_for_function(f"{SOCKET_STATES}.join() === 'closed,open'")
    page.clock.run_for(3_000)
    page.wait_for_timeout(300)
    status_polls = [u for u in urls[before:] if u.endswith("/api/app_status/notesapp0001")]
    assert len(status_polls) >= 3


def test_page_opened_in_background_opens_log_stream_only_once_shown(page: Page, stack: LocalStack) -> None:
    page.add_init_script("window.__visibility = 'hidden'")
    page.goto(f"{stack.router_url}/app_detail/notes")
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(300)
    assert page.evaluate(SOCKET_STATES) == []

    page.evaluate("window.__setVisibility('visible')")
    page.wait_for_function(f"document.getElementById('app-logs').textContent.includes('{LOG_LINE}')")
    assert page.evaluate(SOCKET_STATES) == ["open"]


def test_status_landing_after_going_inactive_opens_no_log_stream(page: Page, stack: LocalStack) -> None:
    page.unroute("**/api/app_status/notesapp0001")
    page.route(
        "**/api/app_status/notesapp0001",
        lambda route: route.fulfill(json={"status": "running", "container_id": "first"}),
    )
    page.goto(f"{stack.router_url}/app_detail/notes")
    page.wait_for_function(f"document.getElementById('app-logs').textContent.includes('{LOG_LINE}')")

    # Hold the next poll, go inactive while it's in flight, then answer it with a new container.
    held: list[Route] = []
    page.unroute("**/api/app_status/notesapp0001")
    page.route("**/api/app_status/notesapp0001", lambda route: held.append(route))
    page.clock.run_for(1_000)
    while not held:
        page.wait_for_timeout(50)
    page.evaluate("window.__setVisibility('hidden')")
    held[0].fulfill(json={"status": "running", "container_id": "second"})
    page.wait_for_timeout(300)

    assert "open" not in page.evaluate(SOCKET_STATES)


def test_log_scrolling_itself_does_not_keep_page_active(page: Page, stack: LocalStack) -> None:
    sockets = []
    page.route_web_socket("**/app_logs_stream/notesapp0001", lambda ws: (sockets.append(ws), ws.send(LOG_LINE)))
    page.goto(f"{stack.router_url}/app_detail/notes")
    page.wait_for_function(f"document.getElementById('app-logs').textContent.includes('{LOG_LINE}')")

    # Lines arriving shortly before the idle timeout scroll the log, but nobody touched the page.
    page.clock.fast_forward(4 * 60 * 1000)
    for i in range(200):
        sockets[0].send(f"more output {i}")
    page.wait_for_function("document.getElementById('app-logs').textContent.includes('more output 199')")
    page.wait_for_function("(el => el.scrollTop > 0)(document.getElementById('app-logs'))")
    page.wait_for_timeout(300)

    page.clock.fast_forward(PAST_IDLE_MS - 4 * 60 * 1000)
    page.wait_for_function(f"{SOCKET_STATES}.join() === 'closed'")
