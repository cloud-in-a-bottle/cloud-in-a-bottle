from __future__ import annotations

from collections.abc import Sequence

from openhost_system_agent.migrations.base import SystemMigration
from openhost_system_agent.migrations.versions.v0002_baseline import Migration0002Baseline
from openhost_system_agent.migrations.versions.v0003_remove_obsolete_hairpin_nat import (
    Migration0003RemoveObsoleteHairpinNat,
)
from openhost_system_agent.migrations.versions.v0004_pixi_version import Migration0004PixiVersion
from openhost_system_agent.migrations.versions.v0005_pixi_ownership_failsafe import Migration0005PixiOwnershipFailsafe
from openhost_system_agent.migrations.versions.v0006_journald_size_cap import Migration0006JournaldSizeCap
from openhost_system_agent.migrations.versions.v0007_seed_domains_and_scrub import Migration0007SeedDomainsAndScrub
from openhost_system_agent.migrations.versions.v0008_restart_on_failure import Migration0008RestartOnFailure
from openhost_system_agent.migrations.versions.v0009_swap_file import Migration0009SwapFile
from openhost_system_agent.migrations.versions.v0010_journal_read_for_oom import Migration0010JournalReadForOom
from openhost_system_agent.migrations.versions.v0011_git_http_version import Migration0011GitHttpVersion
from openhost_system_agent.migrations.versions.v0012_uniform_certificate_paths import (
    Migration0012UniformCertificatePaths,
)
from openhost_system_agent.migrations.versions.v0013_pixi_run_as_is import Migration0013PixiRunAsIs
from openhost_system_agent.migrations.versions.v0014_selective_ownership_repair import (
    Migration0014SelectiveOwnershipRepair,
)
from openhost_system_agent.migrations.versions.v0015_host_only_app_checkouts import Migration0015HostOnlyAppCheckouts
from openhost_system_agent.migrations.versions.v0016_retry_default_apps_failed_on_row_access import (
    Migration0016RetryDefaultAppsFailedOnRowAccess,
)

# Numbered migrations in apply order. Versions MUST start at 2 and be
# contiguous. v1 is the baseline produced by ansible setup.yml.
REGISTRY: list[SystemMigration] = [
    Migration0002Baseline(),
    Migration0003RemoveObsoleteHairpinNat(),
    Migration0004PixiVersion(),
    Migration0005PixiOwnershipFailsafe(),
    Migration0006JournaldSizeCap(),
    Migration0007SeedDomainsAndScrub(),
    Migration0008RestartOnFailure(),
    Migration0009SwapFile(),
    Migration0010JournalReadForOom(),
    Migration0011GitHttpVersion(),
    Migration0012UniformCertificatePaths(),
    Migration0013PixiRunAsIs(),
    Migration0014SelectiveOwnershipRepair(),
    Migration0015HostOnlyAppCheckouts(),
    Migration0016RetryDefaultAppsFailedOnRowAccess(),
]


def validate_registry(registry: Sequence[SystemMigration]) -> None:
    if not registry:
        return
    versions = [m.version for m in registry]
    expected = list(range(2, 2 + len(versions)))
    if versions != expected:
        raise RuntimeError(
            f"Migration registry is not strictly increasing and contiguous starting at 2: "
            f"got {versions}, expected {expected}"
        )


def latest_registry_version(registry: Sequence[SystemMigration]) -> int:
    if not registry:
        return 1
    return registry[-1].version
