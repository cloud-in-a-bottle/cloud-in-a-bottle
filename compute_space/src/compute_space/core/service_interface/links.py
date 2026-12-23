"""Links to other instances, whose services apps here may call.

A link is one-way: this instance holds a scoped token for the other one and makes every request. The other instance
is never told where this one is, and what it returns is treated as untrusted.
"""

import asyncio
import json
import sqlite3
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

import attr
import httpx
from packaging.specifiers import InvalidSpecifier
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion
from packaging.version import Version

from compute_space.core.app_id import ROUTER_APP_ID
from compute_space.core.app_id import is_valid_app_id
from compute_space.core.app_id import new_app_id
from compute_space.core.auth.permissions_v2 import Grant
from compute_space.core.logging import logger
from compute_space.core.service_interface.provider import NoProviderError
from compute_space.core.service_interface.provider import ProviderNotRunningError
from compute_space.core.service_interface.provider import ProviderUnavailable
from compute_space.core.service_interface.provider import ProviderVersionError
from compute_space.core.service_interface.provider import ServiceProvider

# App ids have no underscore, so a linked provider's id can't clash with one.
_LINK_ID_PREFIX = "link_"
_MAX_AGE = timedelta(seconds=60)
_TIMEOUT_SECONDS = 10.0
_MAX_RESPONSE_BYTES = 1_000_000
_MAX_TEXT_LENGTH = 300


class LinkError(RuntimeError):
    """The other instance couldn't be reached, or gave an unusable answer."""


@attr.s(auto_attribs=True, frozen=True)
class LinkedInstance:
    link_id: str
    name: str
    base_url: str
    token: str = attr.ib(repr=False)
    refreshed_at: str | None
    error: str | None


@attr.s(auto_attribs=True, frozen=True)
class RemoteProvider:
    """A provider on the other instance, and the grants our token holds for it."""

    service_url: str
    app_id: str
    app_name: str
    service_version: str
    status: str
    grants: list[Grant]


@attr.s(auto_attribs=True, frozen=True)
class LinkedProvider:
    link: LinkedInstance
    remote: RemoteProvider
    enabled: bool

    @property
    def provider_id(self) -> str:
        return f"{self.link.link_id}:{self.remote.app_id}"

    def as_provider(self, is_default: bool) -> ServiceProvider:
        return ServiceProvider(
            service_url=self.remote.service_url,
            app_id=self.provider_id,
            app_name=self.remote.app_name,
            service_version=self.remote.service_version,
            endpoint="/",
            status="unavailable" if self.link.error else self.remote.status,
            is_default=is_default,
            linked_instance=self.link.name,
        )


def is_linked_provider_id(provider_id: str) -> bool:
    return provider_id.startswith(_LINK_ID_PREFIX)


# ─── Talking to the other instance ───


def check_instance_url(url: str) -> httpx.URL:
    """Raises LinkError unless this is a bare https origin (or http on localhost, where the token stays put)."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as e:
        raise LinkError("That isn't a valid URL") from e
    is_localhost = parsed.host == "localhost" or parsed.host.endswith(".localhost")
    if not parsed.host or (parsed.scheme != "https" and not (parsed.scheme == "http" and is_localhost)):
        raise LinkError("The instance URL must start with https://")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.userinfo:
        raise LinkError("The instance URL must be just the address, with no path")
    return parsed


def is_same_zone(host: str, instance_host: str) -> bool:
    return host == instance_host or host.endswith("." + instance_host)


async def find_router_url(instance_url: str) -> str:
    """Where the instance at this address serves its API, which may be on one of its subdomains."""
    entered = check_instance_url(instance_url)
    origin = str(entered.copy_with(raw_path=b"/")).rstrip("/")
    body = await _get_json(f"{origin}/.well-known/cloud-in-a-bottle", {})
    if not isinstance(body, dict):
        raise LinkError("No Cloud in a Bottle instance answered at that address")
    router = check_instance_url(_text(body.get("router_url")))
    if router.scheme != entered.scheme or not is_same_zone(router.host, entered.host):
        raise LinkError("The instance says its API is on an unrelated domain")
    return str(router.copy_with(raw_path=b"/")).rstrip("/")


async def fetch_remote_providers(base_url: str, token: str) -> list[RemoteProvider]:
    """What our token may use on the other instance."""
    headers = {"X-OpenHost-Authorization": f"Bearer {token}"}
    body: Any = await _get_json(f"{base_url}/api/services/v2/access", headers)
    try:
        return [
            RemoteProvider(
                service_url=_text(service["service_url"]),
                app_id=_app_id(provider["app_id"]),
                app_name=_text(provider["app_name"]),
                service_version=str(Version(_text(provider["service_version"]))),
                status="running" if provider["status"] == "running" else "stopped",
                grants=[
                    _grant(g["grant"])
                    for g in service["grants"]
                    if g["scope"] == "global" or g["provider_app_id"] == provider["app_id"]
                ],
            )
            for service in body["services"]
            for provider in service["providers"]
        ]
    except (KeyError, TypeError, InvalidVersion) as e:
        raise LinkError("The instance gave an unexpected answer") from e


async def _get_json(url: str, headers: dict[str, str]) -> object:
    try:
        async with (
            httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client,
            client.stream("GET", url, headers={"Accept": "application/json", **headers}) as response,
        ):
            if response.status_code == 401:
                raise LinkError("The instance didn't accept the token")
            if response.status_code != 200:
                raise LinkError(f"The instance answered with status {response.status_code}")
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise LinkError("The instance's answer is too large")
        result: object = json.loads(body)
        return result
    except httpx.HTTPError as e:
        raise LinkError("Couldn't reach the instance") from e
    except ValueError as e:
        raise LinkError("The instance gave an unexpected answer") from e


def _text(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_TEXT_LENGTH or not value.isprintable():
        raise LinkError("The instance gave an unexpected answer")
    return value


def _app_id(value: object) -> str:
    app_id = _text(value)
    if app_id != ROUTER_APP_ID and not is_valid_app_id(app_id):
        raise LinkError("The instance gave an unexpected answer")
    return app_id


def _grant(value: object) -> Grant:
    if not isinstance(value, (str, list, dict)):
        raise LinkError("The instance gave an unexpected answer")
    return value


# ─── Stored links ───


def _link_from_row(row: sqlite3.Row) -> LinkedInstance:
    return LinkedInstance(**{f.name: row[f.name] for f in attr.fields(LinkedInstance)})


def list_links(db: sqlite3.Connection) -> list[LinkedInstance]:
    return [_link_from_row(r) for r in db.execute("SELECT * FROM linked_instances ORDER BY created_at, link_id")]


def find_link(link_id: str, db: sqlite3.Connection) -> LinkedInstance | None:
    row = db.execute("SELECT * FROM linked_instances WHERE link_id = ?", (link_id,)).fetchone()
    return _link_from_row(row) if row is not None else None


async def create_link(name: str, instance_url: str, token: str, db: sqlite3.Connection) -> str:
    """Link another instance, with none of its services enabled yet. Returns the link's id."""
    base_url = await find_router_url(instance_url)
    remotes = await fetch_remote_providers(base_url, token)
    link_id = _LINK_ID_PREFIX + new_app_id()
    db.execute(
        "INSERT INTO linked_instances (link_id, name, base_url, token) VALUES (?, ?, ?, ?)",
        (link_id, name, base_url, token),
    )
    _store_remote_providers(link_id, remotes, db)
    db.commit()
    return link_id


def delete_link(link_id: str, db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM linked_instances WHERE link_id = ?", (link_id,))
    db.execute("DELETE FROM permissions_v2 WHERE provider_app_id GLOB ?", (f"{link_id}:*",))
    db.commit()


def _store_remote_providers(link_id: str, remotes: list[RemoteProvider], db: sqlite3.Connection) -> None:
    """Record a refresh. New providers start disabled, and enabled ones that are gone are kept as unavailable."""
    db.execute("DELETE FROM linked_providers WHERE link_id = ? AND NOT enabled", (link_id,))
    db.execute("UPDATE linked_providers SET status = 'unavailable' WHERE link_id = ?", (link_id,))
    db.executemany(
        """INSERT INTO linked_providers
             (link_id, service_url, remote_app_id, app_name, service_version, status, grants)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT DO UPDATE SET app_name = excluded.app_name, service_version = excluded.service_version,
             status = excluded.status, grants = excluded.grants""",
        [
            (link_id, r.service_url, r.app_id, r.app_name, r.service_version, r.status, json.dumps(r.grants))
            for r in remotes
        ],
    )
    db.execute(
        "UPDATE linked_instances SET refreshed_at = ?, error = NULL WHERE link_id = ?",
        (datetime.now(UTC).isoformat(), link_id),
    )


async def refresh_links(links: list[LinkedInstance], db: sqlite3.Connection) -> None:
    """Update what each link offers. A link that fails is marked with the error and its services become unavailable."""

    async def fetch(link: LinkedInstance) -> list[RemoteProvider] | LinkError:
        try:
            return await fetch_remote_providers(link.base_url, link.token)
        except LinkError as e:
            return e

    results = await asyncio.gather(*(fetch(link) for link in links))
    for link, result in zip(links, results, strict=True):
        if find_link(link.link_id, db) is None:
            continue
        if isinstance(result, LinkError):
            logger.warning("Couldn't refresh linked instance {}: {}", link.name, result)
            db.execute(
                "UPDATE linked_instances SET refreshed_at = ?, error = ? WHERE link_id = ?",
                (datetime.now(UTC).isoformat(), str(result), link.link_id),
            )
        else:
            _store_remote_providers(link.link_id, result, db)
    db.commit()


async def refresh_stale_links(service_url: str, db: sqlite3.Connection) -> None:
    """Refresh the links enabled for a service, if they haven't been lately."""
    links = {p.link.link_id: p.link for p in linked_providers(db) if p.enabled and p.remote.service_url == service_url}
    await refresh_links([link for link in links.values() if _is_stale(link)], db)


def _is_stale(link: LinkedInstance) -> bool:
    return link.refreshed_at is None or datetime.now(UTC) - datetime.fromisoformat(link.refreshed_at) > _MAX_AGE


# ─── Their providers ───


def linked_providers(db: sqlite3.Connection) -> list[LinkedProvider]:
    """Everything the linked instances offer, enabled or not, oldest link first."""
    links = {link.link_id: link for link in list_links(db)}
    rows = db.execute("SELECT * FROM linked_providers ORDER BY service_url, app_name, remote_app_id").fetchall()
    return [
        LinkedProvider(
            link=link,
            remote=RemoteProvider(
                service_url=r["service_url"],
                app_id=r["remote_app_id"],
                app_name=r["app_name"],
                service_version=r["service_version"],
                status=r["status"],
                grants=json.loads(r["grants"]),
            ),
            enabled=bool(r["enabled"]),
        )
        for link in links.values()
        for r in rows
        if r["link_id"] == link.link_id
    ]


def enabled_linked_providers(service_url: str, db: sqlite3.Connection) -> list[LinkedProvider]:
    return [p for p in linked_providers(db) if p.enabled and p.remote.service_url == service_url]


def set_enabled_providers(link_id: str, enabled: list[tuple[str, str]], db: sqlite3.Connection) -> None:
    """Replace which (service_url, remote_app_id) pairs apps may use. Raises LookupError if one isn't offered."""
    offered = {(p.remote.service_url, p.remote.app_id) for p in linked_providers(db) if p.link.link_id == link_id}
    if not offered.issuperset(enabled):
        raise LookupError("The linked instance doesn't offer that service")
    db.execute("UPDATE linked_providers SET enabled = 0 WHERE link_id = ?", (link_id,))
    db.executemany(
        "UPDATE linked_providers SET enabled = 1 WHERE link_id = ? AND service_url = ? AND remote_app_id = ?",
        [(link_id, service_url, app_id) for service_url, app_id in enabled],
    )
    db.commit()


def resolve_linked_provider(
    service_url: str, version_specifier: str, db: sqlite3.Connection, provider_id: str | None = None
) -> LinkedProvider:
    """The linked provider to use for a service: ``provider_id``, or else the first of the oldest link.

    Raises a :class:`ProviderUnavailable` subclass if it can't serve the call."""
    provider = next(
        (p for p in enabled_linked_providers(service_url, db) if provider_id in (None, p.provider_id)), None
    )
    if provider is None:
        raise NoProviderError(f"No provider for service '{service_url}'")
    if provider.link.error or provider.remote.status != "running":
        reason = provider.link.error or "not running"
        raise ProviderNotRunningError(
            f"'{provider.remote.app_name}' on '{provider.link.name}' is unavailable: {reason}"
        )
    try:
        compatible = Version(provider.remote.service_version) in SpecifierSet(version_specifier)
    except InvalidSpecifier as e:
        raise ProviderUnavailable(f"Invalid version specifier: {version_specifier}") from e
    if not compatible:
        raise ProviderVersionError(
            f"'{provider.remote.app_name}' on '{provider.link.name}' is version {provider.remote.service_version}, "
            f"which does not match '{version_specifier}'"
        )
    return provider


def missing_grant(provider: LinkedProvider, held: list[Grant]) -> Grant | None:
    """A grant our token uses with this provider that the calling app doesn't hold, if any.

    The other instance only sees our token, so the app must hold everything the token does. Otherwise it would be
    borrowing access it was never given."""
    held_keys = {json.dumps(g, sort_keys=True) for g in held}
    return next((g for g in provider.remote.grants if json.dumps(g, sort_keys=True) not in held_keys), None)
