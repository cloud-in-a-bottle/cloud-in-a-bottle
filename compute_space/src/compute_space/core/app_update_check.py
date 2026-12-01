import asyncio
import os
import re
import sqlite3
import subprocess
from enum import StrEnum
from pathlib import Path

import attr
import httpx

from compute_space.core.git_ops import get_head_sha
from compute_space.core.git_ops import github_token_git_config
from compute_space.core.git_ops import is_github_repo_url
from compute_space.core.git_ops import parse_repo_url
from compute_space.core.logging import logger
from compute_space.core.manifest import AppManifest
from compute_space.core.manifest import parse_manifest_from_string
from compute_space.core.oauth import OAuthRequired
from compute_space.core.oauth import get_oauth_token
from compute_space.core.releases import follows_releases
from openhost_system_agent.git_commands import git_command
from openhost_system_agent.release_tags import newest_release

_ACCEPT = (
    "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"
)
_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")


class UpdateCheckError(RuntimeError):
    """Whether there's a newer version couldn't be told."""


class InstallSource(StrEnum):
    # The target commit's prebuilt image is in the registry, so installing it pulls that (apps.prepare_app_image).
    PREBUILT_IMAGE = "PREBUILT_IMAGE"
    # Installing it builds the repo: the app has no prebuilt image, or there isn't one for that commit.
    BUILD = "BUILD"
    # The app has a prebuilt image, but the registry couldn't be asked whether there's one for that commit.
    UNKNOWN = "UNKNOWN"


@attr.s(auto_attribs=True, frozen=True)
class UpdateCheck:
    current_commit: str
    # What an update would move to: the newest release, for an app that follows releases, else the head of the branch
    # it tracks (or the pinned commit itself).
    target_commit: str
    # The target's release tag, for an app that follows releases.
    target_release: str | None
    source: InstallSource

    @property
    def update_available(self) -> bool:
        return self.target_commit != self.current_commit


async def check_for_update(app_row: sqlite3.Row) -> UpdateCheck:
    """What an update of the app would install, and from where, without changing its checkout: the target from its
    upstream's refs (``git ls-remote``, which fetches nothing), and whether the registry has the target's prebuilt
    image (a HEAD request). Raises :class:`UpdateCheckError` when the target can't be told (not a git checkout, the
    upstream unreachable)."""
    repo_path, repo_url = app_row["repo_path"], app_row["repo_url"]
    if not repo_path or not repo_url or not os.path.isdir(os.path.join(repo_path, ".git")):
        raise UpdateCheckError("not installed from a git repository")
    try:
        _, ref = parse_repo_url(repo_url)
    except ValueError as e:
        raise UpdateCheckError(str(e)) from e
    try:
        manifest: AppManifest | None = parse_manifest_from_string(app_row["manifest_raw"] or "")
    except ValueError:
        manifest = None
    try:
        current = await get_head_sha(Path(repo_path))
    except ValueError as e:
        raise UpdateCheckError("no commit checked out") from e

    if ref is not None and _COMMIT_RE.fullmatch(ref):
        # Pinned to a commit, which never moves, and which is built rather than pulled.
        return UpdateCheck(
            current_commit=current, target_commit=current, target_release=None, source=InstallSource.BUILD
        )

    if manifest is not None and follows_releases(repo_url, manifest):
        refs = await _remote_refs(repo_path, "--tags", "origin", "v*")
        release = newest_release([name.removeprefix("refs/tags/") for name in refs])
        if release is None:
            raise UpdateCheckError("the upstream has no vX.Y.Z release tag")
        target = refs[f"refs/tags/{release}"]
        return UpdateCheck(
            current_commit=current,
            target_commit=target,
            target_release=release,
            source=await _source(manifest.prebuilt_image, target),
        )

    refs = await _remote_refs(repo_path, "origin", ref or "HEAD")
    wanted = ["HEAD"] if ref is None else [f"refs/heads/{ref}", f"refs/tags/{ref}"]
    head = next((refs[name] for name in wanted if name in refs), None)
    if head is None:
        raise UpdateCheckError(f"the upstream has no {ref or 'HEAD'}")
    # Only releases are pulled as prebuilt images; anything else is built.
    return UpdateCheck(current_commit=current, target_commit=head, target_release=None, source=InstallSource.BUILD)


async def _source(prebuilt_image: str | None, commit: str) -> InstallSource:
    if prebuilt_image is None:
        return InstallSource.BUILD
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "cloud-in-a-bottle-update-check"}) as client:
            exists = await _image_exists(client, prebuilt_image, commit)
    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.warning("could not check {} for {}'s image: {}", prebuilt_image, commit, e)
        return InstallSource.UNKNOWN
    return InstallSource.PREBUILT_IMAGE if exists else InstallSource.BUILD


async def _image_exists(client: httpx.AsyncClient, image: str, tag: str) -> bool:
    """Whether ``image:tag`` exists, from a HEAD of its manifest (so nothing is downloaded). Answers an anonymous
    token challenge as public registries ask (realm, service and scope in WWW-Authenticate)."""
    host, _, repository = image.partition("/")
    url = f"https://{host}/v2/{repository}/manifests/{tag}"
    response = await client.head(url, headers={"Accept": _ACCEPT})
    if response.status_code == 401:
        params = dict(re.findall(r'(\w+)="([^"]*)"', response.headers.get("WWW-Authenticate", "")))
        token_response = await client.get(params.pop("realm"), params=params)
        token_response.raise_for_status()
        token = token_response.json()["token"]
        response = await client.head(url, headers={"Accept": _ACCEPT, "Authorization": f"Bearer {token}"})
    if response.status_code == 404:
        return False
    response.raise_for_status()
    return True


async def _remote_refs(repo_path: str, *args: str) -> dict[str, str]:
    """``git ls-remote <args>`` in the checkout, as ref name to commit (an annotated tag by the commit it points to).
    Tries anonymously, then with the stored GitHub grant, as the update's pull does (a private repo)."""
    result = await _ls_remote(repo_path, [], args)
    if result.returncode != 0 and is_github_repo_url(_remote_url(repo_path)):
        try:
            token = await get_oauth_token("github", ["repo"], return_to="/settings")
        except (OAuthRequired, RuntimeError):
            pass
        else:
            result = await _ls_remote(repo_path, github_token_git_config(token), args)
    if result.returncode != 0:
        raise UpdateCheckError(f"git ls-remote failed: {result.stderr.strip()}")
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name.endswith("^{}"):
            refs[name.removesuffix("^{}")] = sha  # the commit an annotated tag points to wins over the tag object
        else:
            refs.setdefault(name, sha)
    return refs


async def _ls_remote(repo_path: str, config: list[str], args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    try:
        return await asyncio.to_thread(
            subprocess.run,
            git_command(*config, "ls-remote", *args),
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
            # Nobody is there to type a password: fail instead of waiting for one.
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as e:
        raise UpdateCheckError("git ls-remote timed out") from e


def _remote_url(repo_path: str) -> str:
    result = subprocess.run(
        git_command("remote", "get-url", "origin"), cwd=repo_path, capture_output=True, text=True, timeout=10
    )
    return result.stdout.strip()
