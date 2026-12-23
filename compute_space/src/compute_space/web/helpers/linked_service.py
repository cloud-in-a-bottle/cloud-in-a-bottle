import json
from typing import Any

import httpx
from litestar import Request
from litestar.response.base import ASGIResponse

from compute_space.core.service_interface.links import LinkedProvider
from compute_space.core.service_interface.links import is_same_zone
from compute_space.web.helpers.proxy import read_request_body
from compute_space.web.helpers.proxy import relay_response

CALL_BY_URL_PATH = "/api/services/v2/call-by-url"

# Only these cross a link, so nothing that identifies this instance or its owner's browser leaks to the other one,
# and it can't set cookies, redirect the caller or otherwise act through the response.
_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "accept-language",
        "content-type",
        "content-language",
        "idempotency-key",
        "if-match",
        "if-modified-since",
        "if-none-match",
        "if-range",
        "if-unmodified-since",
        "last-event-id",
        "range",
    }
)
_RESPONSE_HEADERS = frozenset(
    {
        "accept-ranges",
        "cache-control",
        "content-disposition",
        "content-language",
        "content-range",
        "etag",
        "expires",
        "last-modified",
        "retry-after",
    }
)


async def call_linked_service(
    request: Request[Any, Any, Any], provider: LinkedProvider, version_specifier: str, target_path: str
) -> ASGIResponse:
    """Forward a service call to a provider on a linked instance.

    ``target_path`` is the encoded path under the service's root, already checked not to leave it.
    """
    headers = [(k, v) for k, v in request.headers.multi_items() if k.lower() in _REQUEST_HEADERS]
    headers += [
        ("Accept-Encoding", "identity"),
        ("X-OpenHost-Authorization", f"Bearer {provider.link.token}"),
        ("X-OpenHost-Service", provider.remote.service_url),
        ("X-OpenHost-Service-Version", version_specifier),
        ("X-OpenHost-Provider", provider.remote.app_id),
    ]
    url = f"{provider.link.base_url}{CALL_BY_URL_PATH}{target_path}"
    if query := request.scope["query_string"]:
        url += f"?{query.decode('utf-8')}"
    content = await read_request_body(request)

    # No read timeout, as for local services: some hold a response open for a long time.
    client = httpx.AsyncClient(timeout=httpx.Timeout(30, read=None))
    try:
        upstream_request = client.build_request(str(request.method), url, headers=headers, content=content)
        try:
            response = await client.send(upstream_request, stream=True, follow_redirects=False)
        except httpx.TimeoutException:
            await client.aclose()
            return _error(504, "The linked instance timed out")
        except httpx.TransportError:
            await client.aclose()
            return _error(502, "Couldn't reach the linked instance")
        if response.has_redirect_location or "content-encoding" in response.headers:
            await response.aclose()
            await client.aclose()
            return _error(502, "The linked instance gave an unexpected answer")
        kept = [(k, v) for k, v in response.headers.multi_items() if k.lower() in _RESPONSE_HEADERS]
        relayed = await relay_response(client, response, kept)
    except BaseException:
        await client.aclose()
        raise
    return _without_foreign_grant_url(relayed, provider) if relayed.status_code == 403 else relayed


def _error(status_code: int, message: str) -> ASGIResponse:
    return ASGIResponse(body=message.encode(), status_code=status_code, media_type="text/plain")


def _without_foreign_grant_url(response: ASGIResponse, provider: LinkedProvider) -> ASGIResponse:
    """Drop a ``grant_url`` that isn't on the linked instance: consumers send the owner there."""
    try:
        body = json.loads(response.body)
    except ValueError:
        return response
    grant = body.get("required_grant") if isinstance(body, dict) else None
    if not isinstance(grant, dict) or "grant_url" not in grant:
        return response
    base = httpx.URL(provider.link.base_url)
    try:
        grant_url = httpx.URL(grant["grant_url"])
    except (TypeError, httpx.InvalidURL):
        allowed = False
    else:
        allowed = (
            grant_url.scheme == base.scheme and is_same_zone(grant_url.host, base.host) and not grant_url.userinfo
        )
    if allowed:
        return response
    del grant["grant_url"]
    return ASGIResponse(body=json.dumps(body).encode(), status_code=403, media_type="application/json")
