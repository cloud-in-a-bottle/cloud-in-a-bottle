import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from compute_space.core.app_update_check import InstallSource
from compute_space.core.app_update_check import UpdateCheckError
from compute_space.core.app_update_check import check_for_update

_RELEASES = '[app]\nname = "x"\nversion = "1.0.0"\nrelease_tag_format = "semver"\n\n[runtime.container]\nimage = "Dockerfile"\nport = 5000\n'
_PLAIN = '[app]\nname = "x"\nversion = "1.0.0"\n\n[runtime.container]\nimage = "Dockerfile"\nport = 5000\n'


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    """An upstream with two commits (v1.0.0 tagged on the first, annotated), and a checkout of it at the first."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    _git(upstream, "commit", "-q", "--allow-empty", "-m", "one")
    _git(upstream, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    _git(upstream, "commit", "-q", "--allow-empty", "-m", "two")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(upstream), str(checkout))
    _git(checkout, "reset", "-q", "--hard", "v1.0.0")
    return upstream, checkout


def _row(checkout: Path, repo_url: str, manifest: str) -> dict[str, Any]:
    return {"repo_path": str(checkout), "repo_url": repo_url, "manifest_raw": manifest}


@pytest.mark.asyncio
async def test_branch_tracking_app_is_behind_until_it_has_the_head(repos: tuple[Path, Path]) -> None:
    _, checkout = repos
    row = _row(checkout, "https://github.com/x/y", _PLAIN)
    assert (await check_for_update(row)).update_available  # type: ignore[arg-type]
    _git(checkout, "reset", "-q", "--hard", "origin/main")
    assert not (await check_for_update(row)).update_available  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_release_app_compares_with_the_newest_release_tag(repos: tuple[Path, Path]) -> None:
    upstream, checkout = repos
    row = _row(checkout, "https://github.com/x/y", _RELEASES)
    # The head moved on, but no newer release: up to date.
    assert not (await check_for_update(row)).update_available  # type: ignore[arg-type]
    _git(upstream, "tag", "v1.1.0")
    assert (await check_for_update(row)).update_available  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_commit_pin_never_has_an_update(repos: tuple[Path, Path]) -> None:
    _, checkout = repos
    check = await check_for_update(_row(checkout, "https://github.com/x/y@abc1234", _PLAIN))  # type: ignore[arg-type]
    assert not check.update_available
    assert check.source == InstallSource.BUILD


@pytest.mark.asyncio
async def test_unreachable_upstream_cant_tell(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, checkout = repos
    _git(checkout, "remote", "set-url", "origin", str(tmp_path / "gone"))
    with pytest.raises(UpdateCheckError):
        await check_for_update(_row(checkout, "https://github.com/x/y", _PLAIN))  # type: ignore[arg-type]


def _serve_registry(monkeypatch: pytest.MonkeyPatch, handle: object) -> list[httpx.Request]:
    """A fake registry that asks for an anonymous token first, as ours does. Returns the requests it got."""
    requests: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/registry-token":
            return httpx.Response(200, json={"token": "t0ken"})
        if request.headers.get("Authorization") != "Bearer t0ken":
            challenge = 'Bearer realm="https://registry.example/registry-token",service="registry.example"'
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        assert request.method == "HEAD"
        return handle(request)  # type: ignore[operator, no-any-return]

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(serve), **kw))
    return requests


@pytest.mark.parametrize(
    ("answer", "source"),
    [
        (lambda _r: httpx.Response(200), InstallSource.PREBUILT_IMAGE),
        (lambda _r: httpx.Response(404), InstallSource.BUILD),
        (lambda _r: httpx.Response(503), InstallSource.UNKNOWN),
    ],
    ids=["image-there", "no-image", "registry-down"],
)
@pytest.mark.asyncio
async def test_release_source_is_the_registry_when_it_has_the_targets_image(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, answer: object, source: InstallSource
) -> None:
    upstream, checkout = repos
    _git(upstream, "tag", "v1.1.0")
    requests = _serve_registry(monkeypatch, answer)
    manifest = _RELEASES.replace("port = 5000", 'port = 5000\nprebuilt_image = "registry.example/thing"')
    check = await check_for_update(_row(checkout, "https://github.com/x/y", manifest))  # type: ignore[arg-type]
    assert check.update_available and check.target_release == "v1.1.0"
    assert check.source == source
    assert requests[-1].url.path == f"/v2/thing/manifests/{check.target_commit}"


@pytest.mark.asyncio
async def test_no_prebuilt_image_builds_without_asking_a_registry(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, checkout = repos
    requests = _serve_registry(monkeypatch, lambda _r: httpx.Response(200))
    check = await check_for_update(_row(checkout, "https://github.com/x/y", _RELEASES))  # type: ignore[arg-type]
    assert check.source == InstallSource.BUILD
    assert requests == []
