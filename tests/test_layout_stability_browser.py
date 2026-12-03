"""The settings and system pages keep their layout when their data arrives.

Each page draws placeholders the size of what its scripts will fill in. These tests hold every API call, note where the
section headings sit, let the calls answer and check that nothing moved.
"""

import json
import socket
import sqlite3
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import closing

import pytest
import requests
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Browser
from playwright.sync_api import Page
from playwright.sync_api import Route
from test_accessibility import WCAG_AA_TAGS

from compute_space.tests.local_stack import LocalStack
from compute_space.tests.local_stack import complete_setup
from compute_space.tests.local_stack import make_local_stack_config
from compute_space.tests.utils import managed_router

# The local stack has no system agent, and its archive mount fails without sudo; answer those calls as a healthy
# instance would.
FAKE_RESPONSES = {
    "/api/settings/get-remote": {
        "url": "https://github.com/cloud-in-a-bottle/cloud-in-a-bottle",
        "ref": "v1.0.0",
        "channel": "tags",
        "prereleases": False,
    },
    "/api/settings/update": {"state": "UP_TO_DATE"},
    "/api/storage/archive_backend": {
        "backend": "local",
        "archive_dir": "/home/host/.openhost/local_compute_space/app_archive",
        "local_archive_apps": [],
    },
}

HEADINGS = "h2, h3"


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalStack]:
    config = make_local_stack_config(
        data_root_dir=str(tmp_path_factory.mktemp("layout-stability")),
        port=_unused_port(),
        zone_name="layoutstability",
        default_apps=[],
    )
    with managed_router(config):
        yield LocalStack(config=config)


@pytest.fixture(scope="module")
def owner(stack: LocalStack) -> requests.Session:
    session = complete_setup(stack)
    for name in ("token-one", "token-two", "token-three"):
        r = session.post(f"{stack.router_url}/api/tokens", json={"name": name, "expiry_hours": "never"}, timeout=10)
        assert r.ok, r.text
    with closing(sqlite3.connect(stack.config.db_path)) as db, db:
        db.execute(
            "INSERT INTO apps (app_id, name, version, repo_path, local_port, status)"
            " VALUES ('notesapp0001', 'notes', '1.0', '/tmp/notes', 29998, 'running')"
        )
        db.execute(
            "INSERT INTO service_providers_v2 (service_url, app_id, service_version, endpoint)"
            " VALUES ('github.com/example/notes', 'notesapp0001', '1.0', '/')"
        )
        last_runs = {
            "auto_update_last_run_at": "2026-12-02T10:00:33+00:00",
            "auto_update_last_run_outcome": "up_to_date",
            "app_auto_update_last_run": json.dumps(
                {
                    "at": "2026-12-02T10:00:20+00:00",
                    "results": [
                        {
                            "app_id": "notesapp0001",
                            "app_name": "notes",
                            "outcome": "needs_approval",
                            "detail": "approve changes to: Public paths",
                        }
                    ],
                }
            ),
        }
        db.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", last_runs.items())
    return session


def _heading_tops(page: Page) -> dict[str, float]:
    tops: dict[str, float] = page.locator(HEADINGS).evaluate_all(
        """headings => Object.fromEntries(headings.map((h, i) =>
             [i + ' ' + h.textContent.trim(), h.getBoundingClientRect().top + window.scrollY]))"""
    )
    return tops


def _open_held(
    browser: Browser, stack: LocalStack, owner: requests.Session, path: str, width: int
) -> tuple[Page, Callable[[], None]]:
    """Open ``path`` with every API call held, and return the page with the function that lets them answer."""
    context = browser.new_context(viewport={"width": width, "height": 900}, locale="en-US", timezone_id="UTC")
    context.add_cookies([{"name": c.name, "value": c.value, "url": stack.router_url} for c in owner.cookies])
    page = context.new_page()
    held: list[Route] = []
    released: list[bool] = []

    def answer(route: Route) -> None:
        api_path = route.request.url.removeprefix(stack.router_url).split("?")[0]
        if route.request.method == "GET" and api_path in FAKE_RESPONSES:
            route.fulfill(json=FAKE_RESPONSES[api_path])
        else:
            route.continue_()

    def hold(route: Route) -> None:
        if released:
            answer(route)
        else:
            held.append(route)

    def release() -> None:
        released.append(True)
        for route in held:
            answer(route)

    page.route("**/api/**", hold)
    response = page.goto(f"{stack.router_url}{path}")
    assert response is not None and response.ok
    page.wait_for_load_state("load")
    return page, release


@pytest.mark.parametrize("path", ["/settings", "/system/"])
@pytest.mark.parametrize("width", [1280, 390])
def test_headings_stay_put_when_the_data_arrives(
    browser: Browser, stack: LocalStack, owner: requests.Session, path: str, width: int
) -> None:
    page, release = _open_held(browser, stack, owner, path, width)
    try:
        assert page.locator(".skeleton").count() > 0
        before = _heading_tops(page)
        release()
        page.wait_for_function("() => !document.querySelector('[aria-busy=\"true\"], .skeleton')")
        after = _heading_tops(page)
        moved = {
            name: (round(before[name]), round(after[name])) for name in before if abs(before[name] - after[name]) > 1
        }
        assert not moved, f"headings moved when {path} loaded at {width}px: {moved}"
    finally:
        page.context.close()


@pytest.mark.parametrize("path", ["/settings", "/system/"])
def test_placeholders_have_no_automatically_detectable_wcag_2_2_aa_violations(
    browser: Browser, stack: LocalStack, owner: requests.Session, path: str
) -> None:
    page, _ = _open_held(browser, stack, owner, path, 1280)
    try:
        results = Axe().run(
            page, options={"runOnly": {"type": "tag", "values": WCAG_AA_TAGS}, "resultTypes": ["violations"]}
        )
        violations = [f"{v['id']}: {v['help']}" for v in results.response["violations"]]
        assert not violations, violations
    finally:
        page.context.close()
