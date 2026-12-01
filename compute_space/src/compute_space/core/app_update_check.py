import asyncio
import os
import re
import sqlite3
import subprocess
from pathlib import Path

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
from compute_space.core.prebuilt_image import SIGNING_ORG
from compute_space.core.prebuilt_image import github_repository
from compute_space.core.releases import follows_releases
from openhost_system_agent.git_commands import git_command
from openhost_system_agent.release_tags import newest_release

# Our apps' CI (app-template's app-image.yml) keeps this tag on the newest release's image. Other repos may use it for
# something else (their default branch's head, say), so only our org's apps are asked about it.
LATEST_TAG = "latest"
_ACCEPT = (
    "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"
)
_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")


class UpdateCheckError(RuntimeError):
    """Whether there's a newer version couldn't be told."""


async def check_for_update(app_row: sqlite3.Row) -> bool:
    """Whether the app's upstream has a newer version than the one checked out: its newest release, for an app that
    follows releases, else the head of the branch it tracks. Doesn't change the checkout. Raises
    :class:`UpdateCheckError` when it can't be told (not a git checkout, the upstream unreachable).

    Asks the image registry first when it can answer (registry_says_newest_is), since that's two HEAD requests;
    otherwise lists the upstream's refs with ``git ls-remote``, which fetches nothing."""
    repo_path, repo_url = app_row["repo_path"], app_row["repo_url"]
    if not repo_path or not repo_url or not os.path.isdir(os.path.join(repo_path, ".git")):
        raise UpdateCheckError("not installed from a git repository")
    try:
        _, ref = parse_repo_url(repo_url)
    except ValueError as e:
        raise UpdateCheckError(str(e)) from e
    if ref is not None and _COMMIT_RE.fullmatch(ref):
        return False  # pinned to a commit, which never moves
    try:
        manifest: AppManifest | None = parse_manifest_from_string(app_row["manifest_raw"] or "")
    except ValueError:
        manifest = None
    try:
        head = await get_head_sha(Path(repo_path))
    except ValueError as e:
        raise UpdateCheckError("no commit checked out") from e

    if manifest is not None and follows_releases(repo_url, manifest):
        newest_is_head = await registry_says_newest_is(manifest, repo_url, head)
        if newest_is_head is not None:
            return not newest_is_head
        refs = await _remote_refs(repo_path, "--tags", "origin", "v*")
        newest = newest_release([name.removeprefix("refs/tags/") for name in refs])
        if newest is None:
            raise UpdateCheckError("the upstream has no vX.Y.Z release tag")
        return refs[f"refs/tags/{newest}"] != head

    refs = await _remote_refs(repo_path, "origin", ref or "HEAD")
    wanted = ["HEAD"] if ref is None else [f"refs/heads/{ref}", f"refs/tags/{ref}"]
    remote = next((refs[name] for name in wanted if name in refs), None)
    if remote is None:
        raise UpdateCheckError(f"the upstream has no {ref or 'HEAD'}")
    return remote != head


async def registry_says_newest_is(manifest: AppManifest, repo_url: str, commit_sha: str) -> bool | None:
    """Whether ``commit_sha`` is the newest release, by its image registry: True if `latest` is the image built from
    it, False if `latest` is another image. None if the registry can't say: no prebuilt image from our org, no
    `latest` tag, or the registry couldn't be reached."""
    image = manifest.prebuilt_image
    repository = github_repository(repo_url)
    if image is None or repository is None or repository.split("/", 1)[0].lower() != SIGNING_ORG:
        return None
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "cloud-in-a-bottle-update-check"}) as client:
            latest = await _tag_digest(client, image, LATEST_TAG)
            current = await _tag_digest(client, image, commit_sha) if latest is not None else None
    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.warning("could not check {} for a newer release: {}", image, e)
        return None
    if latest is None or current is None:
        return None
    return latest == current


async def _tag_digest(client: httpx.AsyncClient, image: str, tag: str) -> str | None:
    """The digest ``image:tag`` points to (a HEAD, so nothing is downloaded), or None if there's no such tag. Answers
    an anonymous token challenge as public registries ask (realm, service and scope in WWW-Authenticate)."""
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
        return None
    response.raise_for_status()
    return response.headers["Docker-Content-Digest"]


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
