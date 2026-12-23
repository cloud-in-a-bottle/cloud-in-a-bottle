from __future__ import annotations

import fcntl
import os
import sys
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

import attr
import git
from loguru import logger

from openhost_system_agent.detach import APPLY_UNIT
from openhost_system_agent.detach import ApplyAlreadyRunningError
from openhost_system_agent.detach import apply_is_running
from openhost_system_agent.detach import detach_apply
from openhost_system_agent.detach import is_detached
from openhost_system_agent.detach import stop_openhost
from openhost_system_agent.detach import wait_for_apply
from openhost_system_agent.git_commands import HooklessGit
from openhost_system_agent.git_commands import HooklessRepo
from openhost_system_agent.os_upgrade import os_upgrade_is_running
from openhost_system_agent.protocol import DiffCommit
from openhost_system_agent.protocol import DiffResult
from openhost_system_agent.protocol import FetchResult
from openhost_system_agent.protocol import RemoteInfo
from openhost_system_agent.protocol import UpdateChannel
from openhost_system_agent.reclaim import reclaim_host_ownership
from openhost_system_agent.release_tags import RC_TAG as _RC_TAG
from openhost_system_agent.release_tags import RELEASE_TAG as _RELEASE_TAG
from openhost_system_agent.release_tags import is_version_tag as _is_version_tag
from openhost_system_agent.release_tags import version_key as _version_key
from openhost_system_agent.updater import progress
from openhost_system_agent.updater.launcher import launch_updater
from openhost_system_agent.updater.launcher import stop_updater

_PACKAGE_DIR = Path(__file__).resolve().parent
_PROJECT_DIR = _PACKAGE_DIR.parent.parent.parent


def _ensure_repo_trusted() -> None:
    # The agent runs as root but the repo is owned by 'host'; tell git to trust
    # it so root operations don't fail with "detected dubious ownership".
    project = str(_PROJECT_DIR)
    g = HooklessGit()
    try:
        existing = g.config("--global", "--get-all", "safe.directory").split("\n")
    except git.GitCommandError:
        existing = []
    if project not in existing:
        g.config("--global", "--add", "safe.directory", project)


def _repo() -> git.Repo:
    _ensure_repo_trusted()
    return HooklessRepo(_PROJECT_DIR)


def _get_remote(repo: git.Repo) -> git.Remote:
    try:
        return repo.remote("origin")
    except (AttributeError, ValueError) as e:
        raise RuntimeError("remote 'origin' is not set") from e


@contextmanager
def _repo_lock() -> Iterator[None]:
    """Serialize the agent's commands that fetch or write the repo.

    Each Settings check is its own agent process, and a reload, a second tab or the
    schedule can overlap them. Unserialized, two fetches race on ref lockfiles ("cannot
    lock ref"), and one's ownership reclaim trips over the other's transient lockfiles.
    The lock is not inherited across exec, so the walk releases it on handing off.

    Not reentrant: each use opens the lock file anew, so a command holding it that
    enters it again (one decorated function calling another) deadlocks. Only use it
    on top-level commands.
    """
    with open(Path(_repo().git_dir) / "openhost-repo.flock", "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _fetch_chown_host(repo: git.Repo, *args: str, **kwargs: object) -> None:
    """The openhost service needs the repo to be host owned."""
    try:
        repo.git.fetch(*args, **kwargs)
    finally:
        if os.geteuid() == 0:
            reclaim_host_ownership()


_KNOWN_SCHEMES = {"http", "https", "ssh", "git", "file"}


def _strip_credentials(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.username or parsed.password:
        host_port = parsed.hostname or ""
        if parsed.port:
            host_port = f"{host_port}:{parsed.port}"
        return parsed._replace(netloc=host_port).geturl()
    return url


# ── Tag helpers ──────────────────────────────────────────────────────

# Tag parsing and ordering live in release_tags.py, shared with apply_after_checkout.py and app releases.


def _get_sorted_tags(repo: git.Repo) -> list[str]:
    return sorted([t.name for t in repo.tags if _RELEASE_TAG.fullmatch(t.name)], key=_version_key)


def _newest_candidate(repo: git.Repo) -> str | None:
    return max((t.name for t in repo.tags if _RC_TAG.fullmatch(t.name)), key=_version_key, default=None)


def _current_tag(repo: git.Repo) -> str | None:
    """The highest release or candidate tag on HEAD itself.

    Not ``git describe --exact-match``: a release is often tagged on its last candidate's commit, and describe may
    name the candidate, which would make the walk "step" onto the release's (identical) commit forever.
    """
    tags = [t for t in repo.git.tag("--points-at", "HEAD").split() if _is_version_tag(t)]
    return max(tags, key=_version_key, default=None)


def _latest_ancestor_tag(repo: git.Repo) -> str | None:
    """The highest release or candidate tag in HEAD's history (HEAD included).

    Candidates count so that a host on one is measured from there: otherwise a fix release on the older line (v1.2.1
    while on v1.3.0-rc.2) would walk it backwards, and with the candidate hop, back and forth forever.

    Not ``git describe``: it returns only the nearest tag of any name, so an unrecognized tag nearer to HEAD would
    hide every release behind it, and the walk would restart from the oldest tag.

    Kept in sync with apply_after_checkout._latest_ancestor_tag.
    """
    merged: str = repo.git.tag("--merged", "HEAD")
    return max((t for t in merged.split() if _is_version_tag(t)), key=_version_key, default=None)


# ── Target ref (pin to a branch/commit instead of the latest tag) ────


# Persisted in git config. When set, updates walk the release tags as usual but
# end on this ref (a branch tip or commit) instead of the latest tag. Unset →
# the latest tag is the destination. Kept in sync with apply_after_checkout.py.
_TARGET_REF_CONFIG = "openhost.target-ref"

# Persisted in git config. When true, the walk takes one more hop after the
# releases: to the newest release candidate, if it is newer than where the
# releases left the host. Only honored on the tags channel: a pinned target ref
# decides the destination by itself. Kept in sync with apply_after_checkout.py.
_PRERELEASES_CONFIG = "openhost.prereleases"

# Without a ceiling a hung connection blocks every future update attempt.
_FETCH_TIMEOUT_SECONDS = 300


def _get_target_ref(repo: git.Repo) -> str | None:
    try:
        value: str = repo.git.config("--get", _TARGET_REF_CONFIG)
    except git.GitCommandError:
        return None
    return value.strip() or None


def _set_target_ref(repo: git.Repo, ref: str | None) -> None:
    if ref:
        repo.git.config(_TARGET_REF_CONFIG, ref)
        return
    try:
        repo.git.config("--unset-all", _TARGET_REF_CONFIG)
    except git.GitCommandError:
        pass  # already unset


def _get_prereleases_setting(repo: git.Repo) -> bool:
    try:
        value: str = repo.git.config("--get", "--bool", _PRERELEASES_CONFIG)
    except git.GitCommandError as e:
        if e.status == 1:  # Unset: candidates are off by default.
            return False
        raise RuntimeError("Failed to read openhost.prereleases; set it to true or false.") from e
    return value.strip() == "true"


def _tags_destination(repo: git.Repo) -> str | None:
    """Where the tags channel ends: the latest release, or the newest candidate if opted in and newer."""
    tags = _get_sorted_tags(repo)
    latest = tags[-1] if tags else None
    candidate = _newest_candidate(repo) if _get_prereleases_setting(repo) else None
    if candidate is not None and (latest is None or _version_key(candidate) > _version_key(latest)):
        return candidate
    return latest


def _resolve_ref_sha(repo: git.Repo, ref: str) -> str | None:
    """Resolve a ref to a commit sha, preferring the fetched remote branch tip."""
    for candidate in (f"origin/{ref}", ref):
        try:
            return str(repo.git.rev_parse("--verify", "--quiet", f"{candidate}^{{commit}}"))
        except git.GitCommandError:
            continue
    return None


def _is_ancestor(repo: git.Repo, ancestor: str, descendant: str) -> bool:
    """True if ``ancestor`` is an ancestor of (or equal to) ``descendant``."""
    try:
        repo.git.merge_base("--is-ancestor", ancestor, descendant)
        return True
    except git.GitCommandError:
        return False


def _next_step(repo: git.Repo) -> str | None:
    """The next ref to check out while walking toward the destination, or None
    when already there.

    Release tags are walked in ascending version order as stepping stones, then
    the pinned target ref (if any) is the final hop. The destination is the
    pinned target when set, otherwise the latest release tag, or the newest
    release candidate when the owner opted in and it is newer.

    When a target is pinned we must (1) treat "HEAD already at the target sha"
    as terminal *before* walking tags, and (2) only walk tags that are ancestors
    of the target. Otherwise a target that doesn't contain the newest tag (a
    branch cut from an older release, or a rollback pin) would oscillate forever
    between the newest tag and the target."""
    target = _get_target_ref(repo)
    target_sha = _resolve_ref_sha(repo, target) if target is not None else None

    # Pinned to a ref that no longer resolves (typo, or a branch/commit deleted
    # on the remote after it was pinned). Stop instead of silently walking to the
    # latest tag, which would abandon the operator's pin and jump the host onto a
    # release they explicitly opted out of. Mirrors fetch_updates.
    if target is not None and target_sha is None:
        raise RuntimeError(
            f"Pinned target ref '{target}' could not be resolved on the remote. "
            "Fix or clear the pin with 'set_remote' (a URL with no #branch or @ref clears it)."
        )

    # Terminal: already sitting on the pinned destination.
    if target_sha is not None and repo.head.commit.hexsha == target_sha:
        return None

    prereleases = _get_prereleases_setting(repo) if target is None else False
    base = _current_tag(repo) or _latest_ancestor_tag(repo)
    later = [t for t in _get_sorted_tags(repo) if base is None or _version_key(t) > _version_key(base)]
    if target_sha is not None:
        # Only step through tags the pinned target actually contains, so the
        # walk stays monotonic toward the target instead of ping-ponging.
        later = [t for t in later if _is_ancestor(repo, t, target_sha)]
    if later:
        return later[0]

    # Tags exhausted (or none applicable): the pinned target is the final hop.
    if target_sha is not None:
        return target

    # Releases exhausted on the tags channel: an opted-in host jumps straight to the newest candidate. Never through
    # the ones before it, as a release never goes through its candidates either.
    candidate = _newest_candidate(repo) if prereleases else None
    if candidate is not None and (base is None or _version_key(candidate) > _version_key(base)):
        return candidate
    return None


# ── Fetch / diff / apply ─────────────────────────────────────────────


@_repo_lock()
def fetch_updates() -> FetchResult:
    repo = _repo()
    _get_remote(repo)
    _fetch_chown_host(repo, "origin", "--tags")

    if repo.is_dirty(untracked_files=True):
        return FetchResult(state="DIRTY")

    target = _get_target_ref(repo)
    if target is not None:
        sha = _resolve_ref_sha(repo, target)
        if sha is None:
            # The instance is pinned (git config openhost.target-ref) to a ref
            # that does not exist on the remote after fetching — a typo'd or
            # deleted branch/commit. Surface it instead of silently reporting
            # UP_TO_DATE, which would hide the operator's broken pin forever.
            raise RuntimeError(
                f"Pinned target ref '{target}' could not be resolved on the remote. "
                "Fix or clear the pin with 'set_remote' (a URL with no #branch or @ref clears it)."
            )
        if repo.head.commit.hexsha != sha:
            return FetchResult(state="BEHIND_REMOTE")
        return FetchResult(state="UP_TO_DATE")

    latest = _tags_destination(repo)
    if latest is None:
        return FetchResult(state="UP_TO_DATE")

    current = _current_tag(repo) or _latest_ancestor_tag(repo)

    if current is None or _version_key(current) < _version_key(latest):
        return FetchResult(state="BEHIND_REMOTE")
    return FetchResult(state="UP_TO_DATE")


def show_diff() -> DiffResult:
    repo = _repo()
    current = _current_tag(repo) or _latest_ancestor_tag(repo) or repo.head.commit.hexsha[:8]

    target = _get_target_ref(repo)
    dest_label: str | None
    if target is not None:
        dest: str | None = _resolve_ref_sha(repo, target)
        dest_label = target
    else:
        dest = _tags_destination(repo)
        dest_label = dest

    if dest is None:
        return DiffResult(commits=[], current_ref=current, remote_ref=None)

    commits = []
    for commit in repo.iter_commits(f"{current}..{dest}"):
        commits.append(
            DiffCommit(
                sha=commit.hexsha[:8],
                message=str(commit.message).strip().split("\n")[0],
            )
        )
    return DiffResult(commits=commits, current_ref=current, remote_ref=dest_label)


# STABILITY CONTRACT: this execs the checked-out tag's apply file by path
# and depends only on its exit code. Keep the path and that contract
# stable. Once a new tag is cut, the contract resets to that tag's code.
_APPLY_ENTRYPOINT = _PACKAGE_DIR / "apply_after_checkout.py"


def start_apply(wait: bool = False, finishing_os_upgrade: bool = False) -> None:
    """Entry point for `update apply`: hand the walk to systemd, then return.

    ``wait`` blocks until the walk finishes and raises if it failed, so scripts
    keep an exit code. The dashboard never waits -- the walk stops the process
    that would be doing the waiting. When already running as the detached unit
    this is the walk itself and never returns.
    """
    if is_detached():
        apply_update()  # NoReturn
        return

    # Check before resetting: an apply already in flight owns the progress log,
    # and blanking it would strand the page watching that update.
    if apply_is_running() or (os_upgrade_is_running() and not finishing_os_upgrade):
        raise ApplyAlreadyRunningError("An update is already in progress.")

    # Reset here rather than in the detached copy, which would blank the log under
    # a browser that is already polling it.
    progress.reset_progress()
    try:
        detach_apply()
    except ApplyAlreadyRunningError:
        raise  # lost the race; the winner's log is the live one now
    except BaseException as e:
        progress.record(progress.Phase.FAILED, f"Update failed: {e}")
        raise

    if not wait:
        return
    if not wait_for_apply():
        raise RuntimeError(f"{APPLY_UNIT} did not finish in time; see `journalctl -u {APPLY_UNIT}`")
    # A successful walk ends on the non-terminal "restarting" (only the freshly
    # started compute_space appends "done"), so only "failed" is a failure.
    entries = progress.read_entries()
    last = entries[-1] if entries else {}
    if last.get("phase") == progress.Phase.FAILED:
        raise RuntimeError(str(last.get("message") or "the update failed"))


@_repo_lock()
def apply_update() -> NoReturn:
    """The walk, running as openhost-apply.service outside openhost's cgroup.

    Stops the service before touching the working tree, so migrations no longer
    race a live router. That is not the same as a quiesced system, and a migration
    must not assume one: juicefs keeps the archive meta DB and its mount open in
    the data dir, app containers keep conmon and their logs there, and both they
    and this process run from the pixi env that `pixi install` rewrites.
    """
    try:
        # Fetch and preflight first, with the router still up: they only read the
        # repo, and they are the steps most likely to fail or hang. A dirty tree or
        # an unreachable remote therefore costs no downtime at all.
        repo = _repo()

        if repo.is_dirty(untracked_files=True):
            raise RuntimeError("Working tree has uncommitted changes. Stash or commit first.")

        progress.record("fetch", "Fetching latest code\u2026")
        _fetch_chown_host(repo, "origin", "--tags", kill_after_timeout=_FETCH_TIMEOUT_SECONDS)
        # Candidates count here whatever the setting: this only refuses a remote with nothing tagged at all.
        if not _get_sorted_tags(repo) and _newest_candidate(repo) is None and _get_target_ref(repo) is None:
            raise RuntimeError("No tags found on remote. Tag a release first.")

        # The first step; apply_after_checkout tail-calls through the rest.
        step = _next_step(repo)

        # From here the tree changes, so the router has to be down. Cover the
        # downtime first, so the page is poised to take 80/443 as Caddy frees them.
        launch_updater()
        try:
            stop_openhost()
        except BaseException:
            # Nothing to cover: the updater would idle and could then take 80/443
            # during a later, unrelated restart.
            stop_updater()
            raise

        if step is not None:
            logger.info(f"Checking out {step}...")
            progress.record("checkout", f"Checking out {step}\u2026", ref=step)
            repo.git.checkout(_resolve_ref_sha(repo, step) or step)
            repo.git.clean("-fd")
    except BaseException as e:
        progress.record(progress.Phase.FAILED, f"Update failed: {e}")
        raise  # ExecStopPost still starts openhost, so a failure here still serves

    # Hand off to the checked-out ref's own apply code, replacing this process.
    os.execv(sys.executable, [sys.executable, str(_APPLY_ENTRYPOINT)])


# ── Remote management ────────────────────────────────────────────────


@attr.s(auto_attribs=True, frozen=True)
class ParsedRemote:
    url: str
    ref: str | None
    channel: UpdateChannel


def parse_remote(spec: str) -> ParsedRemote:
    """Split ``<url>``, ``<url>#<branch>`` or ``<url>@<ref>`` into its parts.

    Mirrored by parseRemote in compute_space/web/static/js/settings.js, which shows the channel and validation errors
    as the owner types. Keep the two in sync.

    The ``@`` is only looked for in the URL path, so ``user@host`` in the netloc is not mistaken for a ref.
    """
    spec = spec.strip()
    parsed = urllib.parse.urlparse(spec)
    if parsed.scheme not in _KNOWN_SCHEMES:
        parsed = urllib.parse.urlparse("https://" + spec)
    if any(c.isspace() for c in spec):
        raise ValueError("The remote must not contain spaces.")

    branch = parsed.fragment or None
    if "#" in spec and branch is None:
        raise ValueError("Missing branch name after '#'.")
    path = parsed.path
    ref: str | None = None
    if "@" in path:
        if path.count("@") > 1:
            raise ValueError("Only one '@ref' is allowed.")
        path, ref = path.split("@")
        if not ref:
            raise ValueError("Missing tag or commit after '@'.")
    if branch is not None and ref is not None:
        raise ValueError("Use either '#branch' or '@ref', not both.")
    if branch is not None and "#" in branch:
        raise ValueError("Only one '#branch' is allowed.")

    url = parsed._replace(path=path, fragment="").geturl()
    if branch is not None:
        return ParsedRemote(url=url, ref=branch, channel=UpdateChannel.BRANCH)
    if ref is not None:
        return ParsedRemote(url=url, ref=ref, channel=UpdateChannel.PINNED)
    return ParsedRemote(url=url, ref=None, channel=UpdateChannel.TAGS)


def _is_remote_branch(repo: git.Repo, name: str) -> bool:
    try:
        repo.git.rev_parse("--verify", "--quiet", f"refs/remotes/origin/{name}")
        return True
    except git.GitCommandError:
        return False


@_repo_lock()
def set_remote_url(spec: str) -> RemoteInfo:
    remote = parse_remote(spec)

    repo = _repo()
    try:
        with _get_remote(repo).config_writer as cw:
            cw.set("url", remote.url)
    except RuntimeError:
        repo.create_remote("origin", remote.url)

    # Both channels persist the same target-ref; _resolve_ref_sha prefers origin/<ref>, so a branch follows its tip
    # and a tag or commit stays put. That makes "is it a remote branch" the whole distinction, so check it here, and
    # resolve so a typo raises instead of leaving a broken pin that fetch_updates would report as UP_TO_DATE forever.
    # Do NOT check out or restart: the update walk does that, after running migrations.
    if remote.ref is not None:
        _fetch_chown_host(repo, "origin", "--tags")
        is_branch = _is_remote_branch(repo, remote.ref)
        if remote.channel == UpdateChannel.BRANCH and not is_branch:
            raise RuntimeError(f"Branch '{remote.ref}' was not found on the remote.")
        if remote.channel == UpdateChannel.PINNED and is_branch:
            raise RuntimeError(
                f"'{remote.ref}' is a branch. Use #{remote.ref} to follow it, or @<commit> to pin a commit."
            )
        if _resolve_ref_sha(repo, remote.ref) is None:
            raise RuntimeError(f"'{remote.ref}' could not be resolved on the remote. Check the tag or commit.")

    _set_target_ref(repo, remote.ref)

    return get_remote_info()


@_repo_lock()
def set_prereleases(enabled: bool) -> RemoteInfo:
    """Opt in to (or out of) release candidates on the tags channel.

    Like set_remote_url this only records the choice; the next update walk acts on it. Opting out while on a
    candidate leaves the host there until the next release, since nothing older is walked back to.
    """
    repo = _repo()
    try:
        repo.git.config("--bool", _PRERELEASES_CONFIG, "true" if enabled else "false")
    finally:
        # git rewrites .git/config via rename, so a root write leaves it root-owned.
        if os.geteuid() == 0:
            reclaim_host_ownership()
    return get_remote_info()


def _channel_for_target(repo: git.Repo, target: str | None) -> UpdateChannel:
    if target is None:
        return UpdateChannel.TAGS
    return UpdateChannel.BRANCH if _is_remote_branch(repo, target) else UpdateChannel.PINNED


def get_remote_info() -> RemoteInfo:
    repo = _repo()
    remote = _get_remote(repo)
    url = _strip_credentials(remote.url) if remote.url else None
    target = _get_target_ref(repo)
    # On the tags channel, still report the resolved current tag for display; the channel tells the dashboard not to
    # round-trip it back into a pin.
    ref = target or _current_tag(repo) or _latest_ancestor_tag(repo) or repo.head.commit.hexsha[:8]
    prereleases_error = None
    try:
        prereleases = _get_prereleases_setting(repo)
    except RuntimeError as e:
        # Keep Settings usable so the owner can overwrite an invalid choice.
        # Fetch and apply still reject it instead of silently opting out.
        prereleases = False
        prereleases_error = str(e)
    return RemoteInfo(
        url=url,
        ref=ref,
        channel=_channel_for_target(repo, target),
        prereleases=prereleases,
        prereleases_error=prereleases_error,
    )
