import errno
import os
import sqlite3
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

import compute_space.core.data as data_mod
from compute_space.config import DefaultConfig
from compute_space.core.app_checkouts import app_checkout_dir
from compute_space.core.apps import move_clone_to_app_checkout_dir
from compute_space.core.containers import app_container_name
from compute_space.core.containers import build_image
from compute_space.core.containers import run_container
from compute_space.core.containers import stop_container
from compute_space.core.data import deprovision_data
from compute_space.core.data import deprovision_temp_data
from compute_space.core.manifest import AppManifest
from openhost_system_agent.migrations.versions import v0015_host_only_app_checkouts as migration


@pytest.mark.parametrize("all_data", [False, True])
def test_checkout_is_outside_every_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, all_data: bool) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    clone = tmp_path / "clone/repo"
    clone.mkdir(parents=True)
    (clone / "source.txt").write_text("source")
    checkout = Path(move_clone_to_app_checkout_dir(str(clone), "myapp", config))
    assert checkout == Path(config.temporary_data_dir) / "app_checkouts/myapp"
    assert (checkout / "source.txt").read_text() == "source"
    assert not clone.parent.exists()
    assert checkout.parent.stat().st_mode & 0o777 == 0o700
    manifest = AppManifest(name="myapp", version="1", app_temp_data=True, access_all_app_data=all_data)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "container-id", ""))
    monkeypatch.setattr(subprocess, "run", run)
    run_container(
        "myapp",
        "image",
        manifest,
        local_port=9001,
        env_vars={},
        data_dir=config.persistent_data_dir,
        temp_data_dir=config.temporary_data_dir,
        archive_dir=config.app_archive_dir,
    )
    argv = next(call.args[0] for call in run.call_args_list if call.args[0][:2] == ["podman", "run"])
    mounts = [Path(value.split(":")[0]) for previous, value in zip(argv, argv[1:], strict=False) if previous == "-v"]
    assert mounts
    for mount in mounts:
        assert not checkout.is_relative_to(mount)
    assert all(
        not value.endswith(":ro,idmap") for previous, value in zip(argv, argv[1:], strict=False) if previous == "-v"
    )


@pytest.mark.parametrize("delete_data", [False, True])
def test_removal_cleans_checkout_and_scratch(tmp_path: Path, delete_data: bool) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    checkout = Path(app_checkout_dir(config.temporary_data_dir, "notes"))
    scratch = Path(config.temporary_data_dir) / "app_temp_data/notes"
    data = Path(config.persistent_data_dir) / "app_data/notes"
    peer_checkout = Path(app_checkout_dir(config.temporary_data_dir, "peer"))
    for directory in (checkout, scratch, data, peer_checkout):
        directory.mkdir(parents=True)
        (directory / "keep.txt").write_text("data")
    if delete_data:
        deprovision_data("notes", config.persistent_data_dir, config.temporary_data_dir, config.app_archive_dir)
    else:
        deprovision_temp_data("notes", config.temporary_data_dir)
    assert not checkout.exists() and not scratch.exists()
    assert data.exists() is not delete_data
    assert (peer_checkout / "keep.txt").read_text() == "data"


@pytest.mark.parametrize("symlink_on", ["app_logs", "app_logs/myapp"])
def test_deprovision_never_deletes_through_a_symlinked_log_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlink_on: str
) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    temp_root = Path(config.temporary_data_dir)
    # Outside the router's data. A remover that followed the symlink would land on
    # elsewhere/myapp whichever component the symlink is on, so that is where the file is.
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "myapp").mkdir(parents=True)
    (elsewhere / "myapp" / "keep.txt").write_text("keep")
    log_parent = temp_root / "app_logs"
    log_parent.mkdir(exist_ok=True)
    if symlink_on == "app_logs":
        log_parent.rmdir()
    # The symlink sits on app_logs itself, or on the app's own log directory.
    (temp_root / symlink_on).symlink_to(elsewhere)

    deprovision_temp_data("myapp", config.temporary_data_dir)

    assert (elsewhere / "myapp" / "keep.txt").read_text() == "keep"
    assert not (temp_root / "app_temp_data" / "myapp").exists()


def test_deprovision_removes_the_pinned_log_directory_when_its_path_is_swapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    temp_root = Path(config.temporary_data_dir)
    log_parent = temp_root / "app_logs"
    (log_parent / "myapp").mkdir(parents=True)
    (log_parent / "myapp" / "docker.log").write_text("log")
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "myapp").mkdir(parents=True)
    (elsewhere / "myapp" / "keep.txt").write_text("keep")

    # The app's log directory holds a subdirectory, which the removal opens relative to the
    # app's directory once that has been reached through the pinned log parent. Swap the log
    # parent for a symlink to elsewhere at that moment: the pin is taken by then, and nothing
    # has been removed yet.
    (log_parent / "myapp" / "sub").mkdir()
    (log_parent / "myapp" / "sub" / "docker.log").write_text("log")
    real_open = os.open
    swapped = False

    def swapping_open(path: str, flags: int, *args: object, **kwargs: object) -> int:
        nonlocal swapped
        fd = real_open(path, flags, *args, **kwargs)
        if path == "sub" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            os.rename(log_parent, temp_root / "app_logs-moved")
            log_parent.symlink_to(elsewhere, target_is_directory=True)
        return fd

    monkeypatch.setattr(data_mod.os, "open", swapping_open)
    deprovision_temp_data("myapp", config.temporary_data_dir)

    assert swapped, "the test never reached the app's log directory"
    assert not (temp_root / "app_logs-moved" / "myapp").exists()
    assert (elsewhere / "myapp" / "keep.txt").read_text() == "keep"


def test_deprovision_gives_up_on_an_unreadable_log_subdirectory_without_hanging(tmp_path: Path) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    log_dir = Path(config.temporary_data_dir) / "app_logs" / "myapp"
    locked = log_dir / "locked"
    locked.mkdir(parents=True)
    (locked / "docker.log").write_text("log")
    log_dir.joinpath("docker.log").write_text("log")
    # Make opening the subdirectory fail whatever user the tests run as (root can read a
    # mode-000 directory), by refusing that one open.
    real_open = os.open

    def refusing_open(path: str, flags: int, *args: object, **kwargs: object) -> int:
        if path == "locked" and kwargs.get("dir_fd") is not None:
            raise PermissionError(errno.EACCES, "Permission denied", "locked")
        return real_open(path, flags, *args, **kwargs)

    # The removal must not run a privileged fallback either: it would be given a path
    # through a descriptor of this process, which another process cannot see.
    sudo_runs: list[list[str]] = []
    monkey = pytest.MonkeyPatch()
    monkey.setattr(data_mod.os, "open", refusing_open)
    monkey.setattr(data_mod.subprocess, "run", lambda cmd, **_: sudo_runs.append(list(cmd)) or Mock(returncode=0))
    try:
        deprovision_temp_data("myapp", config.temporary_data_dir)
    finally:
        monkey.undo()

    # It gives up on the directory rather than retrying it forever, and it neither
    # pretends the fallback could remove it nor leaves the rest of the cleanup undone.
    assert locked.is_dir()
    assert not sudo_runs
    assert not (Path(config.temporary_data_dir) / "app_temp_data" / "myapp").exists()


def test_deprovision_unlinks_a_symlink_inside_a_read_only_log_subdirectory(tmp_path: Path) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    temp_root = Path(config.temporary_data_dir)
    # A router file outside the logs that a symlink in the app's logs happens to point at.
    router_log = temp_root / "compute_space.log"
    router_log.write_text("router log")
    router_log.chmod(0o600)
    log_dir = temp_root / "app_logs" / "myapp"
    archive_dir = log_dir / "archive"
    archive_dir.mkdir(parents=True)
    (archive_dir / "docker.log.1").symlink_to(os.path.join("..", "..", "..", "compute_space.log"))
    # Removing an entry from a directory the router cannot write to is what makes the removal
    # give the directory write permission and try again.
    archive_dir.chmod(0o555)

    deprovision_temp_data("myapp", config.temporary_data_dir)

    # The symlink is removed, and what it points at is neither removed nor changed.
    assert stat.S_IMODE(router_log.stat().st_mode) == 0o600
    assert router_log.read_text() == "router log"
    assert not log_dir.exists()


def test_deprovision_survives_the_app_swapping_its_own_subdirectory_for_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An app can write inside its own scratch directory, so it can replace a subdirectory there
    # with a symlink to somewhere it wants the removal to act on, in the moment before that
    # subdirectory is opened. Making an entry writable again must not trip over the link.
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    temp_root = Path(config.temporary_data_dir)
    for sub in ("app_temp_data/myapp/sub", "app_logs/myapp", "app_checkouts/myapp"):
        (temp_root / sub).mkdir(parents=True)
    (temp_root / "app_logs/myapp/docker.log").write_text("log")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    real_open = os.open

    def swapping_open(path: str, flags: int, *args: object, **kwargs: object) -> int:
        if path == "sub" and kwargs.get("dir_fd") is not None:
            (temp_root / "app_temp_data/myapp/sub").rmdir()
            (temp_root / "app_temp_data/myapp/sub").symlink_to(locked, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(data_mod.os, "open", swapping_open)

    deprovision_temp_data("myapp", config.temporary_data_dir)

    # Removal runs to the end: the app's logs and checkout do not stay behind, and the
    # directory the symlink pointed at is left as it was.
    assert not (temp_root / "app_logs/myapp").exists()
    assert not (temp_root / "app_checkouts/myapp").exists()
    assert locked.is_dir()


def test_deprovision_reports_a_log_path_it_cannot_open_instead_of_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A data root that keeps a leading ".." is refused when directories are created, so an
    # app should never have one. If one is reached anyway, removal must not stop halfway.
    data = tmp_path / "data" / "temporary_data"
    for sub in ("app_temp_data/demo", "app_logs/demo", "app_checkouts/demo"):
        (data / sub).mkdir(parents=True)
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")

    deprovision_temp_data("demo", "../data/temporary_data")

    assert not (data / "app_temp_data" / "demo").exists()
    assert not (data / "app_checkouts" / "demo").exists()
    # Nothing was removed through a path the router refused to open.
    assert (data / "app_logs" / "demo").exists()


@pytest.mark.parametrize("data_root", ["work/..", "../elsewhere"])
def test_a_data_root_with_dot_dot_is_refused_when_directories_are_created(tmp_path: Path, data_root: str) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "elsewhere").mkdir()
    # Without this check the failure would come later, as an unexplained error partway
    # through reading an app's logs or removing an app.
    config = DefaultConfig(data_root_dir=str(tmp_path / data_root))

    with pytest.raises(ValueError, match="must not contain"):
        config.make_all_dirs()

    # Nothing was created anywhere under the refused root.
    assert not (tmp_path / "persistent_data").exists()
    assert not (tmp_path / "elsewhere" / "persistent_data").exists()


def test_deprovision_removes_a_log_directory_deeper_than_the_recursion_limit(tmp_path: Path) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    log_dir = Path(config.temporary_data_dir) / "app_logs" / "myapp"
    log_dir.mkdir(parents=True)
    deep = log_dir
    for _ in range(sys.getrecursionlimit() + 100):
        deep = deep / "d"
        deep.mkdir()
    (deep / "docker.log").write_text("log")

    deprovision_temp_data("myapp", config.temporary_data_dir)

    assert not log_dir.exists()


def test_deprovision_unlinks_a_symlink_inside_the_log_directory(tmp_path: Path) -> None:
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    temp_root = Path(config.temporary_data_dir)
    precious = temp_root / "precious.txt"
    precious.write_text("keep")
    log_dir = temp_root / "app_logs" / "myapp"
    log_dir.mkdir(parents=True)
    (log_dir / "docker.log").write_text("log")
    (log_dir / "docker.log.1").symlink_to(precious)

    deprovision_temp_data("myapp", config.temporary_data_dir)

    assert not log_dir.exists()
    assert precious.read_text() == "keep"


@pytest.mark.requires_containers
@pytest.mark.parametrize("all_data", [False, True])
def test_running_app_loses_checkout_access_after_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, all_data: bool, unused_tcp_port: int
) -> None:
    name = f"checkout-test-{uuid.uuid4().hex[:12]}"
    config = DefaultConfig(data_root_dir=str(tmp_path))
    config.make_all_dirs()
    temp_root = Path(config.temporary_data_dir)
    source = temp_root / "app_temp_data" / name / "repo"
    source.mkdir(parents=True)
    # PID 1 `sleep` ignores SIGTERM; without STOPSIGNAL every stop waits the full 10s grace period.
    (source / "Dockerfile").write_text(
        'FROM docker.io/library/alpine:3.21\nSTOPSIGNAL SIGKILL\nCMD ["sleep", "infinity"]\n'
    )
    (source / "source.txt").write_text("source")
    manifest = AppManifest(
        name=name, version="1", container_port=8080, app_temp_data=True, access_all_app_data=all_data
    )
    for parent in (Path(config.persistent_data_dir) / "app_data", Path(config.app_archive_dir)):
        (parent / name).mkdir(parents=True, exist_ok=True)
    image = build_image(name, str(source), "Dockerfile")
    container_name = app_container_name(name)

    def start() -> str:
        return run_container(
            name,
            image,
            manifest,
            local_port=unused_tcp_port,
            env_vars={},
            data_dir=config.persistent_data_dir,
            temp_data_dir=config.temporary_data_dir,
            archive_dir=config.app_archive_dir,
        )

    try:
        container_id = start()
        container_repo = f"/data/app_temp_data/{name}/repo"
        subprocess.run(["podman", "exec", container_id, "test", "-f", f"{container_repo}/source.txt"], check=True)
        with sqlite3.connect(config.db_path) as db:
            db.execute(
                "CREATE TABLE apps (name TEXT, repo_path TEXT, container_id TEXT, status TEXT, error_message TEXT)"
            )
            db.execute("INSERT INTO apps VALUES (?, ?, ?, 'running', NULL)", (name, str(source), container_id))

        # CI runs rootless Podman as its own user rather than the production host user.
        stop = Mock(side_effect=lambda ids: subprocess.run(["podman", "stop", "--ignore", *ids], check=True))
        monkeypatch.setattr(migration, "stop_app_containers", stop)
        migration.migrate(Path(config.db_path), temp_root)
        stop.assert_called_once_with([container_id])
        checkout = Path(app_checkout_dir(config.temporary_data_dir, name))
        assert (checkout / "source.txt").read_text() == "source"
        container_id = start()
        for hidden_path in (container_repo, str(checkout), "/data/app_checkouts"):
            subprocess.run(["podman", "exec", container_id, "test", "!", "-e", hidden_path], check=True)
        subprocess.run(
            ["podman", "exec", container_id, "sh", "-c", f"echo scratch > /data/app_temp_data/{name}/scratch.txt"],
            check=True,
        )
        assert (source.parent / "scratch.txt").read_text() == "scratch\n"
        assert os.stat(source.parent / "scratch.txt").st_uid == os.getuid()
    finally:
        stop_container(container_name)
        subprocess.run(["podman", "rmi", "-f", image], check=True, capture_output=True)
