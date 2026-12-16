# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Component resolution, archive-origin gate, apt policy parsing and state file."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from camlab import updater
from camlab.sensors import Sensor, SensorRegistry
from camlab.updater import Component, PackageState, UpdateError

ARCHIVE = "https://apt.kurokesu.com"

FROM_ARCHIVE = """\
camlab-rpi:
  Installed: 1.0.0
  Candidate: 1.0.1
  Version table:
     1.0.1 500
        500 https://apt.kurokesu.com trixie/main arm64 Packages
 *** 1.0.0 500
        500 https://apt.kurokesu.com trixie/main arm64 Packages
        100 /var/lib/dpkg/status
"""

HAND_INSTALLED = """\
camlab-rpi:
  Installed: 1.0.0+fork
  Candidate: 1.0.1
  Version table:
     1.0.1 500
        500 https://apt.kurokesu.com trixie/main arm64 Packages
 *** 1.0.0+fork 100
        100 /var/lib/dpkg/status
"""

NOT_INSTALLED = """\
camlab-rpi:
  Installed: (none)
  Candidate: 1.0.1
  Version table:
     1.0.1 500
        500 https://apt.kurokesu.com trixie/main arm64 Packages
"""


def fake_resolve(ident: str, registry: SensorRegistry | None = None) -> Component:
    """Stand in for registry lookups, one package named after each component but system."""
    return Component(ident, ident, () if ident == updater.SYSTEM else (f"{ident}-pkg",))


def raiser(message: str, kind: type[Exception] = UpdateError):
    def fail(*args, **kwargs):
        raise kind(message)

    return fail


@pytest.fixture(autouse=True)
def pinned_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Archive URL is read from the environment at import, pin it for tests."""
    monkeypatch.setattr(updater, "ARCHIVE_URL", ARCHIVE)


@pytest.fixture
def registry() -> SensorRegistry:
    return SensorRegistry(
        [
            Sensor(name="IMX585", overlay="imx585", driver_package="imx585-rpi-dkms"),
            Sensor(name="AR0234", overlay="ar0234", driver_package="ar0234-rpi-dkms"),
            Sensor(name="OV5647", overlay="ov5647"),  # in-tree driver, no package
        ]
    )


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch):
    """Feed apt-cache policy output and treat any differing candidate as newer."""

    def feed(text: str) -> None:
        monkeypatch.setattr(updater, "_run", lambda cmd: text)
        monkeypatch.setattr(updater, "_newer", lambda cand, inst: cand != inst)

    return feed


@pytest.fixture
def package_sets(monkeypatch: pytest.MonkeyPatch):
    """Stub the two package inventories components() builds on."""

    def build(served: set[str], installed: set[str]) -> None:
        monkeypatch.setattr(updater, "archive_packages", lambda: served)
        monkeypatch.setattr(updater, "installed_packages", lambda: installed)

    return build


class TestReason:
    """A failure is recorded as one line, so it should be the one naming the problem."""

    def test_first_error_wins_over_apt_summary(self):
        text = (
            "Err:1 https://apt.kurokesu.com trixie InRelease\n"
            "  Could not connect to apt.kurokesu.com\n"
            "E: Failed to fetch https://apt.kurokesu.com/dists/trixie/InRelease\n"
            "E: Some index files failed to download.\n"
        )
        assert updater._reason(text).startswith("E: Failed to fetch")

    def test_without_error_line_last_one_stands(self):
        assert updater._reason("dpkg: warning\nsomething went wrong\n") == "something went wrong"

    def test_no_output_reads_as_empty(self):
        assert updater._reason("") == ""


class TestPolicy:
    def test_reads_installed_and_candidate(self, policy):
        policy(FROM_ARCHIVE)
        state = updater.package_states(["camlab-rpi"])["camlab-rpi"]
        assert (state.installed, state.candidate) == ("1.0.0", "1.0.1")

    def test_uninstalled_reads_as_none(self, policy):
        policy(NOT_INSTALLED)
        assert updater.package_states(["camlab-rpi"])["camlab-rpi"].installed is None

    def test_archive_version_is_flagged(self, policy):
        policy(FROM_ARCHIVE)
        assert updater.package_states(["camlab-rpi"])["camlab-rpi"].from_archive

    def test_hand_installed_version_is_not(self, policy):
        """Only dpkg offers it, so the archive did not put it there."""
        policy(HAND_INSTALLED)
        assert not updater.package_states(["camlab-rpi"])["camlab-rpi"].from_archive

    def test_staging_archive_on_disk_counts(self, policy, monkeypatch):
        """apt prints file: URLs with one slash, validation runs against such an archive."""
        monkeypatch.setattr(updater, "ARCHIVE_URL", "file:///srv/camlab-staging")
        policy(FROM_ARCHIVE.replace("https://apt.kurokesu.com", "file:/srv/camlab-staging"))
        assert updater.package_states(["camlab-rpi"])["camlab-rpi"].from_archive

    def test_newer_candidate_is_pending(self, policy):
        policy(FROM_ARCHIVE)
        assert updater.package_states(["camlab-rpi"])["camlab-rpi"].pending == "1.0.1"

    def test_same_version_is_not_pending(self, policy, monkeypatch):
        policy(FROM_ARCHIVE)
        monkeypatch.setattr(updater, "_newer", lambda cand, inst: False)
        assert updater.package_states(["camlab-rpi"])["camlab-rpi"].pending == ""

    def test_unknown_package_is_absent(self, policy):
        """apt-cache prints nothing for a name it does not know."""
        policy("")
        assert updater.package_states(["camlab-rpi"]) == {}

    def test_no_names_skips_apt(self, monkeypatch):
        monkeypatch.setattr(updater, "_run", lambda cmd: pytest.fail("apt-cache called"))
        assert updater.package_states([]) == {}


class TestArchivePackages:
    def test_reads_archive_index_only(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(updater, "APT_LISTS", tmp_path)
        (tmp_path / "apt.kurokesu.com_dists_trixie_main_binary-arm64_Packages").write_text(
            "Package: camlab-rpi\nVersion: 1.0.0\n\nPackage: libcamera0.7\nVersion: 1:0.7.1\n"
        )
        (tmp_path / "deb.debian.org_debian_dists_trixie_main_binary-arm64_Packages").write_text(
            "Package: coreutils\nVersion: 9.4\n"
        )
        assert updater.archive_packages() == {"camlab-rpi", "libcamera0.7"}

    def test_missing_index_reads_as_empty(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(updater, "APT_LISTS", tmp_path / "gone")
        assert updater.archive_packages() == set()

    def test_staging_archive_path_becomes_index_prefix(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(updater, "APT_LISTS", tmp_path)
        monkeypatch.setattr(updater, "ARCHIVE_URL", "file:///srv/camlab-staging")
        (tmp_path / "_srv_camlab-staging_dists_trixie_main_binary-arm64_Packages").write_text(
            "Package: camlab-rpi\nVersion: 1.0.0\n"
        )
        assert updater.archive_packages() == {"camlab-rpi"}

    def test_unreadable_index_is_skipped(self, tmp_path: Path, monkeypatch):
        """An index apt never fetched must not take the whole survey down with it."""
        monkeypatch.setattr(updater, "APT_LISTS", tmp_path)
        (tmp_path / "apt.kurokesu.com_dists_trixie_main_binary-arm64_Packages").mkdir()
        assert updater.archive_packages() == set()


class TestComponents:
    def test_app_comes_first(self, registry, package_sets):
        package_sets({"camlab-rpi"}, {"camlab-rpi"})
        assert updater.components(registry)[0] == Component("app", "camlab-rpi", ("camlab-rpi",))

    def test_driver_ids_follow_registry_and_system_comes_last(self, registry, package_sets):
        package_sets(set(), set())
        ids = [c.id for c in updater.components(registry)]
        assert ids == ["app", "driver:ar0234", "driver:imx585", "system"]

    def test_system_names_no_package(self, registry, package_sets):
        """apt picks what moves, so the shim still never takes a package name."""
        package_sets(set(), set())
        assert updater.resolve("system", registry).packages == ()

    def test_driver_component_names_model_rather_than_overlay(self, package_sets):
        package_sets(set(), set())
        sensor = Sensor("IMX477", "kurokesu-imx477", "imx477-rpi-dkms", model="imx477")
        driver = updater.components(SensorRegistry([sensor]))[1]
        assert (driver.id, driver.label) == ("driver:imx477", "imx477 driver")

    def test_sensor_without_package_gets_no_component(self, registry, package_sets):
        package_sets(set(), set())
        assert "driver:ov5647" not in [c.id for c in updater.components(registry)]

    def test_stack_is_no_component(self, registry, package_sets):
        """It rides an app update."""
        package_sets({"camlab-rpi", "libcamera0.7"}, {"camlab-rpi", "libcamera0.7"})
        assert "stack" not in [c.id for c in updater.components(registry)]

    def test_stack_takes_rest_of_archive(self, package_sets):
        package_sets(
            {"camlab-rpi", "ar0234-rpi-dkms", "libcamera0.7", "python3-libcamera"},
            {"camlab-rpi", "ar0234-rpi-dkms", "libcamera0.7", "python3-libcamera", "coreutils"},
        )
        assert updater.stack_packages(["ar0234-rpi-dkms"]) == ["libcamera0.7", "python3-libcamera"]

    def test_stack_skips_uninstalled_archive_packages(self, package_sets):
        package_sets({"camlab-rpi", "libcamera0.7"}, {"camlab-rpi"})
        assert updater.stack_packages([]) == []

    def test_binary_packages_collapse_onto_their_source(self, package_sets, monkeypatch):
        """Two libcamera binaries ship one fork version, so the card wants one row."""
        package_sets(
            {"camlab-rpi", "libcamera0.7", "python3-libcamera", "rpicam-apps-core"},
            {"camlab-rpi", "libcamera0.7", "python3-libcamera", "rpicam-apps-core"},
        )
        monkeypatch.setattr(
            updater,
            "_run",
            lambda cmd: (
                "installed libcamera 1:0.7.2+krks2-1\n"
                "installed libcamera 1:0.7.2+krks2-1\n"
                "installed rpicam-apps 1:1.13.0+krks1-1\n"
            ),
        )
        assert updater.stack_versions([]) == {
            "libcamera": "1:0.7.2+krks2-1",
            "rpicam-apps": "1:1.13.0+krks1-1",
        }

    def test_no_stack_asks_dpkg_nothing(self, package_sets, monkeypatch):
        package_sets({"camlab-rpi"}, {"camlab-rpi"})
        monkeypatch.setattr(updater, "_run", lambda cmd: pytest.fail("dpkg-query called"))
        assert updater.stack_versions([]) == {}

    def test_resolve_maps_id_to_packages(self, registry, package_sets):
        package_sets(set(), set())
        assert updater.resolve("driver:ar0234", registry).packages == ("ar0234-rpi-dkms",)

    def test_resolve_rejects_anything_else(self, registry, package_sets):
        """The shim takes ids, never package names, so an unknown id installs nothing."""
        package_sets(set(), set())
        with pytest.raises(UpdateError, match="unknown component"):
            updater.resolve("libcamera0.7", registry)


class TestGate:
    def test_archive_install_gets_updates(self, policy):
        policy(FROM_ARCHIVE)
        assert updater.update_path() == ""

    def test_tarball_install_gets_none(self, policy):
        policy("")
        assert updater.update_path() == "camlab-rpi was not installed as a package"

    def test_foreign_build_gets_none(self, policy):
        """The reason names the archive it should have come from, the card prints it as is."""
        policy(HAND_INSTALLED)
        assert updater.update_path() == "camlab-rpi was not installed from apt.kurokesu.com"


class TestSurvey:
    @pytest.fixture(autouse=True)
    def one_pending_driver(self, monkeypatch, package_sets):
        package_sets(set(), set())
        states = {
            "camlab-rpi": PackageState("camlab-rpi", "1.0.0", "1.0.0", True, ""),
            "ar0234-rpi-dkms": PackageState("ar0234-rpi-dkms", "0.1.0", "0.2.0", True, "0.2.0"),
        }
        monkeypatch.setattr(updater, "package_states", lambda names: states)

    def test_pending_rolls_up_to_component(self, registry):
        by_id = {c["id"]: c for c in updater.survey(registry)["components"]}
        assert by_id["driver:ar0234"]["pending"] is True
        assert by_id["app"]["pending"] is False

    def test_uninstalled_component_is_left_out(self, registry):
        assert "driver:imx585" not in [c["id"] for c in updater.survey(registry)["components"]]

    def test_system_stays_out_so_update_all_never_takes_it(self, registry):
        assert "system" not in [c["id"] for c in updater.survey(registry)["components"]]


class TestInstalledVersions:
    def feed(self, monkeypatch, stdout: str) -> None:
        monkeypatch.setattr(
            updater.subprocess,
            "run",
            lambda cmd, **kwargs: SimpleNamespace(stdout=stdout, returncode=0),
        )

    def test_version_comes_back_per_package(self, monkeypatch):
        self.feed(monkeypatch, "installed camlab-rpi 1.0.0-1\ninstalled libcamera0.7 1:0.7.1-4\n")
        assert updater.installed_versions(["camlab-rpi", "libcamera0.7"]) == {
            "camlab-rpi": "1.0.0-1",
            "libcamera0.7": "1:0.7.1-4",
        }

    def test_unknown_name_keeps_rest(self, monkeypatch):
        """dpkg-query exits 1 over a name it does not know, having printed the ones it does."""
        self.feed(monkeypatch, "installed camlab-rpi 1.0.0-1\n")
        assert updater.installed_versions(["camlab-rpi", "never-heard-of-it"]) == {
            "camlab-rpi": "1.0.0-1"
        }

    def test_removed_but_configured_is_not_installed(self, monkeypatch):
        self.feed(monkeypatch, "config-files ar0822-rpi-dkms 0.1.0-1\n")
        assert updater.installed_versions(["ar0822-rpi-dkms"]) == {}

    def test_no_names_skips_dpkg(self, monkeypatch):
        monkeypatch.setattr(
            updater.subprocess, "run", lambda *a, **k: pytest.fail("dpkg-query called")
        )
        assert updater.installed_versions([]) == {}


class TestInventory:
    """What About shows with networking off, so dpkg and uname are all it may ask."""

    @pytest.fixture(autouse=True)
    def unit(self, monkeypatch, package_sets):
        package_sets(
            {
                "camlab-rpi",
                "ar0234-rpi-dkms",
                "imx585-rpi-dkms",
                "libcamera0.7",
                "python3-libcamera",
            },
            {"camlab-rpi", "ar0234-rpi-dkms", "libcamera0.7", "python3-libcamera"},
        )
        # raising=False: os.uname is Linux only, and the suite runs on Windows too
        monkeypatch.setattr(
            updater.os,
            "uname",
            lambda: SimpleNamespace(release="6.18.34+rpt-rpi-2712"),
            raising=False,
        )
        self.versions = {
            "camlab-rpi": "1.0.0~beta.11-1",
            "ar0234-rpi-dkms": "0.1.0-1",
        }
        monkeypatch.setattr(
            updater,
            "installed_versions",
            lambda packages: {k: v for k, v in self.versions.items() if k in packages},
        )
        self.sources = {"libcamera": "1:0.7.1+krks1-4", "rpicam-apps": "1:1.13.0+krks1-1"}
        monkeypatch.setattr(updater, "stack_versions", lambda drivers: self.sources)

    def rows(self, registry) -> dict[str, dict]:
        return {r["id"]: r for r in updater.inventory(registry)}

    def test_every_sensor_gets_its_own_row(self, registry):
        """Three driver rows and three missing sensors would read as three missing drivers."""
        assert [r["id"] for r in updater.inventory(registry)] == [
            "app",
            "driver:ar0234",
            "driver:imx585",
            "driver:ov5647",
            "stack:libcamera",
            "stack:rpicam-apps",
            "system",
        ]

    def test_mainline_sensor_names_itself(self, registry):
        row = self.rows(registry)["driver:ov5647"]
        assert (row["installed"], row["updatable"]) == (updater.MAINLINE, False)

    def test_driver_absent_from_unit_says_so(self, registry):
        row = self.rows(registry)["driver:imx585"]
        assert (row["installed"], row["updatable"]) == (updater.ABSENT, False)

    def test_installed_driver_carries_its_version(self, registry):
        row = self.rows(registry)["driver:ar0234"]
        assert (row["installed"], row["updatable"]) == ("0.1.0", True)

    def test_system_carries_running_kernel_and_is_updatable(self, registry):
        row = self.rows(registry)["system"]
        assert (row["installed"], row["updatable"]) == ("6.18.34+rpt-rpi-2712", True)

    def test_each_fork_carries_its_own_version_and_no_button(self, registry):
        """Forks version apart, so one row for both could only show a count."""
        rows = self.rows(registry)
        assert (rows["stack:libcamera"]["installed"], rows["stack:libcamera"]["updatable"]) == (
            "0.7.1+krks1-4",
            False,
        )
        assert rows["stack:rpicam-apps"]["installed"] == "1.13.0+krks1"

    def test_driver_row_names_model_rather_than_overlay(self):
        sensor = Sensor("IMX477", "kurokesu-imx477", "imx477-rpi-dkms", model="imx477")
        assert self.rows(SensorRegistry([sensor]))["driver:imx477"]["label"] == "imx477 driver"

    def test_fork_row_is_labeled_by_its_source_package(self, registry):
        assert self.rows(registry)["stack:libcamera"]["label"] == "libcamera"

    def test_epoch_stays_out_of_row(self, registry):
        """An epoch only orders apt's comparisons, so it is noise on a card."""
        assert ":" not in self.rows(registry)["stack:libcamera"]["installed"]

    def test_first_packaging_revision_stays_out_of_row(self, registry):
        """Revision 1 is the convention for a first build. A later one tells builds apart."""
        rows = self.rows(registry)
        assert rows["driver:ar0234"]["installed"] == "0.1.0"
        assert rows["stack:libcamera"]["installed"].endswith("-4")

    def test_stack_missing_from_dpkg_adds_no_rows(self, registry):
        self.sources = {}
        assert [r["id"] for r in updater.inventory(registry) if r["id"].startswith("stack")] == []

    def test_unit_that_never_checked_still_answers(self, registry, tmp_path, monkeypatch):
        """No update.json at all is the offline case the card exists for."""
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(tmp_path / "update.json"))
        assert updater.read_state() == {}
        assert self.rows(registry)["app"]["installed"] == "1.0.0~beta.11"


class TestCmdline:
    @pytest.fixture(autouse=True)
    def readonly_root(self, tmp_path: Path, monkeypatch) -> Path:
        cmdline = tmp_path / "cmdline.txt"
        cmdline.write_text("console=serial0,115200 root=PARTUUID=abc rootwait quiet\n")
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(tmp_path / "update.json"))
        monkeypatch.setattr(updater, "CMDLINE", cmdline)
        monkeypatch.setattr(updater, "_boot_rw", lambda: None)
        monkeypatch.setattr(updater, "OVERLAY_CONF", tmp_path / "overlayroot.local.conf")
        (tmp_path / "overlayroot.local.conf").touch()
        return cmdline

    def test_unlock_appends_token(self, readonly_root: Path):
        updater.unlock_next_boot()
        assert readonly_root.read_text().split()[-1] == updater.WRITABLE

    def test_unlock_twice_leaves_one_token(self, readonly_root: Path):
        updater.unlock_next_boot()
        updater.unlock_next_boot()
        assert readonly_root.read_text().count(updater.WRITABLE) == 1

    def test_relock_drops_it_and_keeps_rest(self, readonly_root: Path):
        updater.unlock_next_boot()
        updater.relock()
        assert readonly_root.read_text().split() == [
            "console=serial0,115200",
            "root=PARTUUID=abc",
            "rootwait",
            "quiet",
        ]

    def test_relock_without_token_is_no_op(self, readonly_root: Path):
        before = readonly_root.read_text().split()
        updater.relock()
        assert readonly_root.read_text().split() == before

    def test_relock_waits_while_kernel_is_staged(self, readonly_root: Path):
        """Boot that drops a failed kernel has to purge its packages."""
        updater.unlock_next_boot()
        updater.write_state({"version": 1}, updater.trial_file())
        updater.relock()
        assert updater.WRITABLE in readonly_root.read_text()

    def test_writable_root_keeps_cmdline_untouched(self, readonly_root: Path, monkeypatch):
        """No overlay config means the root is already writable, nothing to flip."""
        monkeypatch.setattr(updater, "OVERLAY_CONF", readonly_root.parent / "absent")
        updater.unlock_next_boot()
        assert updater.WRITABLE not in readonly_root.read_text()


class TestArm:
    @pytest.fixture(autouse=True)
    def armable(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(tmp_path / "update.json"))
        monkeypatch.setattr(updater, "OVERLAY_CONF", tmp_path / "absent")
        monkeypatch.setattr(updater, "update_path", lambda states=None: "")
        monkeypatch.setattr(updater, "resolve", fake_resolve)

    def test_plan_records_ids(self):
        updater.arm(["app", "driver:ar0234"])
        assert updater.read_plan()["ids"] == ["app", "driver:ar0234"]

    def test_arm_refuses_without_update_path(self, monkeypatch):
        monkeypatch.setattr(updater, "update_path", lambda states=None: "tarball install")
        with pytest.raises(UpdateError, match="tarball install"):
            updater.arm(["app"])

    def test_disarm_clears_plan(self):
        updater.arm(["app"])
        updater.disarm()
        assert updater.read_plan() == {}

    def test_plan_without_writable_boot_is_dropped(self, monkeypatch):
        """Otherwise the next boot runs an update it cannot install and says so."""
        monkeypatch.setattr(updater, "unlock_next_boot", raiser("cmdline.txt missing"))
        with pytest.raises(UpdateError):
            updater.arm(["app"])
        assert updater.read_plan() == {}


class TestRun:
    @pytest.fixture(autouse=True)
    def update_boot(self, tmp_path: Path, monkeypatch):
        """An armed unit with apt, converge and the framebuffer stubbed out."""
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(tmp_path / "update.json"))
        monkeypatch.setattr(updater, "OVERLAY_CONF", tmp_path / "absent")
        monkeypatch.setattr(updater, "FBSPLASH", tmp_path / "absent")
        monkeypatch.setattr(updater, "resolve", fake_resolve)
        monkeypatch.setattr(updater.os, "access", lambda path, mode: True)
        mounts = tmp_path / "mounts"
        mounts.write_text("/dev/mmcblk0p2 / ext4 rw,relatime 0 0\n")
        monkeypatch.setattr(updater, "MOUNTS", mounts)
        monkeypatch.setattr(updater, "configure_pending", lambda progress=None: None)
        monkeypatch.setattr(updater, "repair", lambda progress=None: [])
        monkeypatch.setattr(updater, "_refresh_with_retry", self.refresh)
        monkeypatch.setattr(updater, "converge", lambda progress=None: True)
        self.full_refresh: list[bool] = []
        self.upgraded = 0
        self.staging = ""
        monkeypatch.setattr(updater, "upgrade_system", self.upgrade_system)
        monkeypatch.setattr(updater, "survey", lambda reg=None: {"version": 1, "components": []})
        self.installed: list[list[str]] = []
        monkeypatch.setattr(
            updater, "_install", lambda packages, progress=None: self.installed.append(packages)
        )
        self.auto: set[str] = set()
        self.marked: list[list[str]] = []
        monkeypatch.setattr(updater, "_run", self.apt_mark)

    def apt_mark(self, cmd: list[str], env=None) -> str:
        if cmd[:2] == ["apt-mark", "showauto"]:
            return "".join(f"{p}\n" for p in cmd[2:] if p in self.auto)
        self.marked.append(cmd)
        return ""

    def refresh(self, progress=None, full=False) -> None:
        self.full_refresh.append(full)

    def upgrade_system(self, progress) -> None:
        self.upgraded += 1
        if self.staging:
            updater.write_state({"version": 1, "kernel": self.staging}, updater.trial_file())

    def arm(self, attempts: int = 0, ids: tuple[str, ...] = ("app",)) -> None:
        plan = {"version": 1, "ids": list(ids), "attempts": attempts, "armed": "now"}
        updater.write_state(plan, updater.plan_file())

    def test_installs_what_plan_names(self):
        self.arm()
        assert updater.run() == ""
        assert self.installed == [["app-pkg"]]

    def test_package_update_refreshes_archive_alone(self):
        self.arm()
        updater.run()
        assert (self.full_refresh, self.upgraded) == ([False], 0)

    def test_system_update_refreshes_every_source_and_upgrades(self):
        self.arm(ids=("system",))
        assert updater.run() == ""
        assert (self.full_refresh, self.upgraded, self.installed) == ([True], 1, [])

    def test_update_keeps_auto_marks_it_found(self):
        """Depends holds the driver, so an update must not pin it manual."""
        self.auto = {"driver:ar0234-pkg"}
        self.arm(ids=("app", "driver:ar0234"))
        assert updater.run() == ""
        assert self.marked == [["apt-mark", "auto", "driver:ar0234-pkg"]]

    def test_manual_package_stays_manual(self):
        self.arm()
        updater.run()
        assert self.marked == []

    def test_success_disarms(self):
        self.arm()
        updater.run()
        assert updater.read_plan() == {}

    def test_failure_disarms_and_is_recorded(self, monkeypatch):
        self.arm()
        monkeypatch.setattr(updater, "_refresh_with_retry", raiser("no dns"))
        assert updater.run() == "no dns"
        assert updater.read_plan() == {}
        assert updater.read_state()["last_run"]["error"] == "no dns"

    def test_last_attempt_gives_up_without_installing(self):
        """A power cut counted an attempt, so this boot stops instead of retrying forever."""
        self.arm(attempts=updater.MAX_ATTEMPTS)
        assert "did not finish" in updater.run()
        assert self.installed == []

    def test_attempt_is_counted_before_work(self, monkeypatch):
        seen = []
        monkeypatch.setattr(
            updater,
            "_install",
            lambda packages, progress=None: seen.append(updater.read_plan()["attempts"]),
        )
        self.arm()
        updater.run()
        assert seen == [1]

    def test_unarmed_boot_does_nothing(self):
        assert updater.run() == ""
        assert self.installed == []

    def test_read_only_root_stops_before_apt(self, monkeypatch):
        """The cmdline flip did not take, so this boot cannot install anything."""
        self.arm()
        monkeypatch.setattr(updater.os, "access", lambda path, mode: False)
        assert "read-only" in updater.run()
        assert self.installed == []

    def test_overlay_root_stops_before_apt(self, tmp_path: Path):
        """A locked root is writable through a tmpfs upper, so only its type gives it away."""
        self.arm()
        (tmp_path / "mounts").write_text("overlayroot / overlay rw,relatime,lowerdir=/ 0 0\n")
        assert "overlay" in updater.run()
        assert self.installed == []

    def test_any_failure_is_recorded(self, monkeypatch):
        """Not just UpdateError. A bare crash told the operator the update had worked."""
        self.arm()
        monkeypatch.setattr(updater, "converge", raiser("boom", ValueError))
        assert updater.run() == "boom"
        assert updater.read_plan() == {}
        assert updater.read_state()["last_run"]["error"] == "boom"

    def test_failure_without_message_still_names_itself(self, monkeypatch):
        self.arm()
        monkeypatch.setattr(updater, "converge", raiser("", FileNotFoundError))
        assert updater.run() == "FileNotFoundError"

    def test_relock_failure_reaches_record(self, monkeypatch):
        """A unit left writable is the one failure the reboot cannot fix by itself."""
        self.arm()
        monkeypatch.setattr(updater, "relock", raiser("cmdline.txt missing"))
        assert "cmdline.txt missing" in updater.run()
        assert "cmdline.txt missing" in updater.read_state()["last_run"]["error"]

    def test_staged_kernel_leaves_record_to_its_trial(self):
        self.staging = "6.18.65+rpt-rpi-2712"
        self.arm(ids=("system",))
        assert updater.run() == ""
        assert "last_run" not in updater.read_state()
        assert updater.read_plan() == {}

    def test_staging_cut_short_is_dropped_before_work(self, monkeypatch):
        """Its kernel never booted, so staging starts over."""
        order: list[str] = []

        def drop(kernel: str) -> None:
            order.append(kernel)
            updater.trial_file().unlink()

        monkeypatch.setattr(updater, "drop_kernel", drop)
        monkeypatch.setattr(
            updater, "configure_pending", lambda progress=None: order.append("dpkg")
        )
        kernel = "6.18.65+rpt-rpi-2712"
        updater.write_state({"version": 1, "kernel": kernel}, updater.trial_file())
        self.arm(ids=("system",))
        assert updater.run() == ""
        assert (order, self.upgraded) == ([kernel, "dpkg"], 1)
        assert updater.read_state()["last_run"]["error"] == ""

    def test_last_install_is_finished_before_this_one(self, monkeypatch):
        """A power cut leaves dpkg mid-install, and apt then refuses every later update."""
        order = []
        monkeypatch.setattr(
            updater, "configure_pending", lambda progress=None: order.append("dpkg")
        )
        monkeypatch.setattr(updater, "repair", lambda progress=None: order.append("repair"))
        monkeypatch.setattr(
            updater, "_install", lambda packages, progress=None: order.append("install")
        )
        self.arm()
        updater.run()
        assert order == ["dpkg", "repair", "install"]


class TestSystemUpgrade:
    RUNNING = "6.18.39+rpt-rpi-2712"
    NEW = "6.18.65+rpt-rpi-2712"
    WITH_KERNEL = (
        "Inst linux-image-6.18.65+rpt-rpi-2712 (1:6.18.65-1+rpt1 stable [arm64])\n"
        "Inst network-manager [1.52.1-1+rpt4] (1.52.1-1+rpt5 stable [arm64]) []\n"
        "Inst linux-headers-6.18.65+rpt-common-rpi (1:6.18.65-1+rpt1 stable [all])\n"
        "Inst linux-headers-6.18.65+rpt-rpi-2712 (1:6.18.65-1+rpt1 stable [arm64])\n"
        "Inst linux-headers-rpi-2712 [1:6.18.39-1+rpt1] (1:6.18.65-1+rpt1 stable [arm64]) []\n"
        "Conf linux-image-6.18.65+rpt-rpi-2712 (1:6.18.65-1+rpt1 stable [arm64])\n"
    )

    UPGRADE_ONLY = "Inst network-manager [1.52.1-1+rpt4] (1.52.1-1+rpt5 stable [arm64])\n"

    @pytest.fixture(autouse=True)
    def unit(self, tmp_path: Path, monkeypatch):
        """Running kernel with one DKMS driver, apt and kernel.sh recorded rather than run."""
        monkeypatch.setattr(
            updater.os, "uname", lambda: SimpleNamespace(release=self.RUNNING), raising=False
        )
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(tmp_path / "update.json"))
        self.staged: list[str] = []
        monkeypatch.setattr(
            updater, "stage_kernel", lambda kernel, progress: self.staged.append(kernel)
        )
        monkeypatch.setattr(updater.shutil, "which", lambda name: f"/usr/sbin/{name}")
        monkeypatch.setattr(
            updater,
            "components",
            lambda registry=None: [
                Component("app", "camlab-rpi", ("camlab-rpi",)),
                Component("driver:ar0822", "ar0822 driver", ("ar0822-rpi-dkms",)),
                Component("system", "system", ()),
            ],
        )
        self.simulated = self.WITH_KERNEL
        self.built = {self.RUNNING: ["ar0822-rpi-dkms"], self.NEW: ["ar0822-rpi-dkms"]}
        self.apt: list[list[str]] = []
        self.logged: list[list[str]] = []
        monkeypatch.setattr(updater, "_run", self.run)
        monkeypatch.setattr(updater, "_apt", lambda args, progress: self.apt.append(list(args)))
        monkeypatch.setattr(updater, "_run_logged", lambda cmd: self.logged.append(cmd))

    def run(self, cmd: list[str], env=None) -> str:
        if cmd[:2] == ["apt-get", "-s"]:
            return self.simulated
        if cmd[:3] == ["dkms", "status", "-k"]:
            return "".join(f"{m}/1.0.0, {cmd[3]}, aarch64: installed\n" for m in self.built[cmd[3]])
        pytest.fail(f"unexpected {cmd}")

    def verbs(self) -> list[str]:
        return [args[0] for args in self.apt]

    def test_new_kernel_is_staged_ahead_of_full_upgrade(self):
        """Failed kernel then leaves nothing else moved."""
        updater.upgrade_system(updater._Progress())
        assert (self.staged, self.apt) == ([self.NEW], [])

    def test_full_upgrade_lifts_hold_and_keeps_config_files(self):
        self.simulated = self.UPGRADE_ONLY
        updater.upgrade_system(updater._Progress())
        upgrade = self.apt[-1]
        assert {"--ignore-hold", "Dpkg::Options::=--force-confold"} <= set(upgrade)

    def test_kernel_sh_trims_only_after_full_upgrade(self, monkeypatch):
        """Metapackages still depend on the replaced kernel until full-upgrade moves them."""
        self.simulated = self.UPGRADE_ONLY
        order: list[str] = []
        monkeypatch.setattr(updater, "_apt", lambda args, progress: order.append(args[0]))
        monkeypatch.setattr(updater, "_run_logged", lambda cmd: order.append(Path(cmd[0]).name))
        updater.upgrade_system(updater._Progress())
        assert order == ["full-upgrade", "kernel.sh"]

    def test_kernel_that_failed_trial_stays_held_while_rest_moves(self):
        updater.write_state({"version": 1, "kernel_failed": self.NEW})
        updater.upgrade_system(updater._Progress())
        assert self.verbs() == ["full-upgrade"]
        assert "--ignore-hold" not in self.apt[0]
        assert self.staged == []

    def test_removing_app_or_driver_refuses_before_apt(self):
        self.simulated += "Remv ar0822-rpi-dkms [0.2.0-1]\n"
        with pytest.raises(UpdateError, match="would remove ar0822-rpi-dkms"):
            updater.upgrade_system(updater._Progress())
        assert self.apt == []

    def test_upgrade_without_new_kernel_stages_nothing(self):
        self.simulated = self.UPGRADE_ONLY
        updater.upgrade_system(updater._Progress())
        assert (self.staged, self.verbs()) == ([], ["full-upgrade"])

    def test_nothing_to_upgrade_runs_no_apt(self):
        self.simulated = "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
        updater.upgrade_system(updater._Progress())
        assert self.apt == []

    def test_other_flavor_and_metapackage_are_no_new_kernel(self):
        installs = ["linux-headers-6.18.65+rpt-rpi-v8", "linux-headers-rpi-2712"]
        assert updater.new_kernel_headers(installs) == ""

    def test_driver_built_for_running_kernel_alone_is_missing(self):
        self.built[self.NEW] = []
        assert updater.dkms_missing(self.NEW) == ["ar0822-rpi-dkms"]

    def test_unit_without_dkms_misses_no_driver(self, monkeypatch):
        monkeypatch.setattr(updater.shutil, "which", lambda name: None)
        assert updater.dkms_missing(self.NEW) == []


class TestKernelTrial:
    OLD = "6.18.60+rpt-rpi-2712"
    KERNEL = "6.18.65+rpt-rpi-2712"

    @pytest.fixture(autouse=True)
    def boot(self, tmp_path: Path, monkeypatch) -> Path:
        """Boot partition holding the old kernel, apt standing in for install hooks."""
        fw = tmp_path / "firmware"
        (fw / "overlays").mkdir(parents=True)
        for name in ("kernel_2712.img", "initramfs_2712", "bcm2712-rpi-5-b.dtb"):
            (fw / name).write_text("old")
        (fw / "overlays" / "README").write_text("old")
        (fw / "overlays" / "imx585.dtbo").write_text("driver package")
        (fw / "config.txt").write_text("dtoverlay=imx585\n")
        (fw / "cmdline.txt").write_text(f"root=PARTUUID=abc {updater.WRITABLE}\n")
        monkeypatch.setattr(updater, "FW_DIR", fw)
        monkeypatch.setattr(updater, "CMDLINE", fw / "cmdline.txt")
        monkeypatch.setattr(updater, "TRIAL_DIR", fw / "trial")
        monkeypatch.setattr(updater, "TRYBOOT", fw / "tryboot.txt")
        monkeypatch.setattr(updater, "_boot_rw", lambda: None)
        monkeypatch.setattr(updater, "OVERLAY_CONF", tmp_path / "absent")
        monkeypatch.setattr(updater, "FBSPLASH", tmp_path / "absent")
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(tmp_path / "update.json"))
        self.boot_id = tmp_path / "boot_id"
        self.boot_id.write_text("staging\n")
        monkeypatch.setattr(updater, "BOOT_ID", self.boot_id)
        self.flag = tmp_path / "tryboot"
        monkeypatch.setattr(updater, "TRYBOOT_FLAG", self.flag)
        monkeypatch.setattr(updater, "TRIAL_WAIT", 0)
        self.wrappers: list[list[str]] = []
        self.installed: list[list[str]] = []
        monkeypatch.setattr(updater, "_apt", self.hooks)
        self.missing: list[str] = []
        monkeypatch.setattr(updater, "dkms_missing", lambda kernel: self.missing)
        self.purged: list[list[str]] = []
        monkeypatch.setattr(updater, "_run_logged", self.purged.append)
        monkeypatch.setattr(updater, "configure_pending", lambda progress=None, wrapper=(): None)
        monkeypatch.setattr(
            updater, "_dpkg_states", lambda: [("installed", f"linux-image-{self.KERNEL}")]
        )
        monkeypatch.setattr(updater, "_free_display", lambda: None)
        monkeypatch.setattr(updater, "survey", lambda reg=None: {"version": 1, "components": []})
        self.ran = 0
        monkeypatch.setattr(updater, "run", self.run)
        self.release = self.OLD
        monkeypatch.setattr(updater.os, "uname", lambda: SimpleNamespace(release=self.release))
        return fw

    def hooks(self, args, progress, wrapper=()) -> None:
        self.installed.append(list(args))
        self.wrappers.append(list(wrapper))
        trial = updater.TRIAL_DIR
        for name in ("kernel_2712.img", "initramfs_2712", "bcm2712-rpi-5-b.dtb"):
            (trial / name).write_text("new")
        (trial / "overlays" / "imx662.dtbo").write_text("new")

    def run(self) -> str:
        self.ran += 1
        return ""

    def next_boot(self, tryboot: bool) -> None:
        self.boot_id.write_text("next\n")
        self.flag.write_bytes((1 if tryboot else 0).to_bytes(4, "big"))
        self.release = self.KERNEL if tryboot else self.OLD

    def boot_files(self, boot: Path) -> dict[str, bytes]:
        return {
            str(p.relative_to(boot)): p.read_bytes()
            for p in boot.rglob("*")
            if p.is_file() and "trial" not in p.parts and p.name != "tryboot.txt"
        }

    def test_staged_kernel_boots_through_tryboot_only(self, boot: Path):
        updater.stage_kernel(self.KERNEL, updater._Progress())
        assert (boot / "trial" / "kernel_2712.img").read_text() == "new"
        assert (boot / "trial" / "overlays" / "imx585.dtbo").is_file()
        assert (boot / "trial" / "overlays" / "imx662.dtbo").is_file()
        assert (boot / "trial" / "cmdline.txt").read_text().split()[-2:] == [
            updater.WRITABLE,
            "panic=10",
        ]
        tryboot = (boot / "tryboot.txt").read_text()
        assert "os_prefix=trial/" in tryboot
        assert "kernel_watchdog_timeout=" in tryboot

    def test_boot_files_in_use_stay_untouched(self, boot: Path):
        before = self.boot_files(boot)
        updater.stage_kernel(self.KERNEL, updater._Progress())
        assert self.boot_files(boot) == before

    def test_image_and_headers_install_with_trial_bound_over_boot_files(self, boot: Path):
        updater.stage_kernel(self.KERNEL, updater._Progress())
        assert self.installed[0][-2:] == [
            f"linux-image-{self.KERNEL}",
            f"linux-headers-{self.KERNEL}",
        ]
        wrapper = self.wrappers[0]
        assert wrapper[:2] == ["unshare", "--mount"]
        assert wrapper[-2:] == [str(boot / "trial"), str(boot)]

    def test_failed_install_drops_staged_kernel(self, boot: Path, monkeypatch):
        def broken(args, progress, wrapper=()):
            self.hooks(args, progress, wrapper)
            raise UpdateError("apt-get failed (exit 100), see the journal")

        monkeypatch.setattr(updater, "_apt", broken)
        with pytest.raises(UpdateError, match=f"kernel {re.escape(self.KERNEL)} not installed"):
            updater.stage_kernel(self.KERNEL, updater._Progress())
        assert not (boot / "trial").exists()
        assert not (boot / "tryboot.txt").exists()
        assert self.purged == [["apt-get", "purge", "-y", f"linux-image-{self.KERNEL}"]]
        assert updater.read_trial() == {}

    def test_driver_that_does_not_build_drops_kernel(self, boot: Path):
        self.missing = ["ar0822-rpi-dkms"]
        with pytest.raises(UpdateError, match="ar0822-rpi-dkms did not build"):
            updater.stage_kernel(self.KERNEL, updater._Progress())
        assert not (boot / "tryboot.txt").exists()
        assert self.purged == [["apt-get", "purge", "-y", f"linux-image-{self.KERNEL}"]]

    def test_reboot_tries_kernel_from_staging_boot_only(self):
        updater.stage_kernel(self.KERNEL, updater._Progress())
        assert updater.reboot_command()[-1] == "--reboot-argument=0 tryboot"
        self.next_boot(tryboot=False)
        assert updater.reboot_command() == ["systemctl", "reboot", "--no-wall"]

    def test_staging_boot_leaves_trial_alone(self):
        updater.stage_kernel(self.KERNEL, updater._Progress())
        assert updater.trial() == ""
        assert updater.read_trial()["kernel"] == self.KERNEL

    def test_kernel_is_kept_once_app_started_on_it(self, boot: Path):
        updater.stage_kernel(self.KERNEL, updater._Progress())
        self.next_boot(tryboot=True)
        updater.mark_started()
        assert updater.trial() == ""
        assert (boot / "kernel_2712.img").read_text() == "new"
        assert not (boot / "trial").exists()
        assert not (boot / "tryboot.txt").exists()
        assert updater.read_trial() == {}
        assert (updater.read_plan()["ids"], self.ran) == ([updater.SYSTEM], 1)

    def test_app_that_never_started_leaves_drop_to_old_kernel(self, boot: Path):
        updater.stage_kernel(self.KERNEL, updater._Progress())
        self.next_boot(tryboot=True)
        assert "did not start" in updater.trial()
        assert updater.read_trial()["kernel"] == self.KERNEL
        assert self.purged == []

    def test_old_kernel_boot_drops_trial_kernel_and_remembers_it(self, boot: Path):
        updater.stage_kernel(self.KERNEL, updater._Progress())
        self.next_boot(tryboot=False)
        error = updater.trial()
        assert error == f"kernel {self.KERNEL} did not pass its trial boot, kept {self.OLD}"
        assert (boot / "kernel_2712.img").read_text() == "old"
        assert not (boot / "trial").exists()
        assert self.purged == [["apt-get", "purge", "-y", f"linux-image-{self.KERNEL}"]]
        state = updater.read_state()
        assert (state["kernel_failed"], state["last_run"]["error"]) == (self.KERNEL, error)
        assert updater.read_trial() == {}

    def test_tryboot_on_wrong_kernel_drops_trial_kernel(self, boot: Path):
        """Firmware falls back to boot files in use when trial/ lacks one."""
        updater.stage_kernel(self.KERNEL, updater._Progress())
        self.next_boot(tryboot=True)
        self.release = self.OLD
        updater.mark_started()
        assert "did not pass its trial boot" in updater.trial()
        assert (boot / "kernel_2712.img").read_text() == "old"
        assert updater.read_state()["kernel_failed"] == self.KERNEL

    def test_failed_purge_still_ends_trial(self, monkeypatch):
        """A retry would loop through reboots."""
        updater.stage_kernel(self.KERNEL, updater._Progress())
        self.next_boot(tryboot=False)
        monkeypatch.setattr(updater, "_run_logged", raiser("apt-get failed (exit 100)"))
        assert "purge failed" in updater.trial()
        assert updater.read_trial() == {}

    def test_half_installed_kernel_finishes_into_trial_before_purge(self, boot: Path, monkeypatch):
        order: list[list[str]] = []
        monkeypatch.setattr(
            updater,
            "configure_pending",
            lambda progress=None, wrapper=(): order.append(list(wrapper[-2:])),
        )
        monkeypatch.setattr(updater, "_run_logged", lambda cmd: order.append(cmd[:2]))
        updater.drop_kernel(self.KERNEL)
        assert order == [[str(boot / "trial"), str(boot)], ["apt-get", "purge"]]
        assert not (boot / "trial").exists()

    def test_record_without_kernel_purges_nothing(self, monkeypatch):
        """Empty release matches every package."""
        monkeypatch.setattr(
            updater, "_dpkg_states", lambda: [("installed", "camlab-rpi"), ("installed", "dkms")]
        )
        updater.drop_kernel("")
        assert self.purged == []

    def test_promotion_cut_short_finishes_on_any_boot(self, boot: Path):
        """Boot files may already be half new."""
        updater.stage_kernel(self.KERNEL, updater._Progress())
        updater.write_state({**updater.read_trial(), "promoting": True}, updater.trial_file())
        self.next_boot(tryboot=False)
        assert updater.trial() == ""
        assert (boot / "kernel_2712.img").read_text() == "new"
        assert self.purged == []


class TestRepair:
    """What a power cut during an install leaves behind."""

    @pytest.fixture(autouse=True)
    def dpkg(self, monkeypatch):
        self.ran: list[list[str]] = []
        monkeypatch.setattr(updater.subprocess, "run", lambda cmd, check: self.ran.append(cmd))
        monkeypatch.setattr(updater, "_run_logged", lambda cmd: self.ran.append(cmd[:4]))

    def feed(self, monkeypatch, text: str) -> None:
        monkeypatch.setattr(updater, "_run", lambda cmd, env=None: text)

    def test_half_installed_packages_are_named(self, monkeypatch):
        self.feed(
            monkeypatch,
            "installed camlab-rpi\nhalf-installed ar0822-rpi-dkms\nconfig-files old-thing\n"
            "unpacked imx585-rpi-dkms\nnot-installed never-here\n",
        )
        assert updater.broken_packages() == ["ar0822-rpi-dkms", "imx585-rpi-dkms"]

    def test_reinstall_covers_them(self, monkeypatch):
        self.feed(monkeypatch, "half-configured ar0822-rpi-dkms\n")
        assert updater.repair() == ["ar0822-rpi-dkms"]
        assert self.ran == [["apt-get", "install", "-y", "--reinstall"]]

    def test_clean_unit_reinstalls_nothing(self, monkeypatch):
        self.feed(monkeypatch, "installed camlab-rpi\n")
        assert updater.repair() == []
        assert self.ran == []

    def test_pending_configure_runs_offline(self):
        """Before the refresh, so it heals a unit that cannot reach the archive either."""
        updater.configure_pending()
        assert self.ran == [["dpkg", "--configure", "-a"]]

    def test_splash_says_so_while_dpkg_works(self, monkeypatch):
        """dpkg finishes the common case on its own, under a label about checking for updates."""
        painted = []
        progress = updater._Progress()
        monkeypatch.setattr(progress, "step", lambda done, label=None: painted.append(label))
        self.feed(monkeypatch, "unpacked ar0822-rpi-dkms\n")
        updater.configure_pending(progress)
        assert painted == ["Finishing last update"]

    def test_clean_unit_paints_nothing(self, monkeypatch):
        progress = updater._Progress()
        monkeypatch.setattr(progress, "step", lambda done, label=None: pytest.fail("painted"))
        self.feed(monkeypatch, "installed camlab-rpi\n")
        updater.configure_pending(progress)


class TestSplashProgress:
    @pytest.fixture(autouse=True)
    def painter(self, monkeypatch):
        self.paints: list[tuple[float, str]] = []
        monkeypatch.setattr(
            updater,
            "_paint",
            lambda fraction, label: self.paints.append((round(fraction, 3), label)),
        )

    def test_phase_maps_onto_its_slice(self):
        progress = updater._Progress()
        progress.phase(0.10, 0.70, "Downloading updates")
        progress.step(0.5)
        assert self.paints == [(0.10, "Downloading updates"), (0.40, "Downloading updates")]

    def test_small_movement_does_not_repaint(self):
        """Every paint spawns a process per framebuffer, so apt chatter must not drive it."""
        progress = updater._Progress()
        progress.phase(0.0, 1.0, "Installing updates")
        progress.step(0.001)
        assert self.paints == [(0.0, "Installing updates")]

    def test_new_label_always_repaints(self):
        progress = updater._Progress()
        progress.phase(0.0, 1.0, "Installing updates")
        progress.step(0.001, "Rebuilding camera drivers")
        assert [label for _, label in self.paints] == [
            "Installing updates",
            "Rebuilding camera drivers",
        ]

    def test_fetch_and_install_split_phase(self):
        progress = updater._Progress()
        progress.phase(0.0, 1.0, "start")
        updater._report_apt("dlstatus:camlab-rpi:100:Retrieved\n", progress)
        updater._report_apt("pmstatus:camlab-rpi:0:Unpacking\n", progress)
        assert self.paints[1:] == [(0.25, "Downloading updates"), (0.25, "Installing updates")]

    def test_driver_configure_names_rebuild(self):
        progress = updater._Progress()
        progress.phase(0.0, 1.0, "start")
        updater._report_apt("pmstatus:ar0822-rpi-dkms:40:Setting up\n", progress)
        assert self.paints[-1] == (0.55, "Rebuilding camera drivers")

    def test_kernel_configure_names_rebuild(self):
        """DKMS builds every driver while new kernel sets up."""
        progress = updater._Progress()
        progress.phase(0.0, 1.0, "start")
        updater._report_apt("pmstatus:linux-image-6.18.65+rpt-rpi-2712:40:Setting up\n", progress)
        assert self.paints[-1] == (0.55, "Rebuilding camera drivers")

    def test_line_without_percentage_is_ignored(self):
        updater._report_apt("nonsense\n", updater._Progress())
        assert self.paints == []


class TestRefreshRetry:
    def test_keeps_trying_while_network_settles(self, monkeypatch):
        calls = []

        def flaky(full: bool = False) -> None:
            calls.append(1)
            if len(calls) < 3:
                raise UpdateError("temporary failure resolving")

        monkeypatch.setattr(updater, "refresh", flaky)
        updater._refresh_with_retry(tries=5, delay=0)
        assert len(calls) == 3

    def test_gives_up_with_apt_own_reason(self, monkeypatch):
        monkeypatch.setattr(updater, "refresh", raiser("could not resolve host"))
        monkeypatch.setattr(updater, "drop_lists", lambda: 0)
        with pytest.raises(UpdateError, match="could not resolve host"):
            updater._refresh_with_retry(tries=2, delay=0)

    def test_unreadable_index_is_dropped_at_once(self, monkeypatch):
        """It fails the same way however long we wait, and waiting cost 82 s of a recovery boot."""
        calls, slept = [], []
        monkeypatch.setattr(updater, "drop_lists", lambda: 1)
        monkeypatch.setattr(updater.time, "sleep", lambda seconds: slept.append(seconds))

        def flaky(full: bool = False) -> None:
            calls.append(1)
            if len(calls) < 2:
                raise UpdateError("E: The package lists could not be parsed or opened")

        monkeypatch.setattr(updater, "refresh", flaky)
        updater._refresh_with_retry(tries=6, delay=10)
        assert len(calls) == 2
        assert slept == []

    def test_absent_network_still_gets_its_minute(self, monkeypatch):
        """The drop is for a poisoned index, not for an archive that is merely late."""
        calls = []
        monkeypatch.setattr(updater, "drop_lists", lambda: pytest.fail("dropped too early"))

        def flaky(full: bool = False) -> None:
            calls.append(1)
            if len(calls) < 3:
                raise UpdateError("Temporary failure resolving apt.kurokesu.com")

        monkeypatch.setattr(updater, "refresh", flaky)
        updater._refresh_with_retry(tries=6, delay=0)
        assert len(calls) == 3

    def test_failed_attempt_says_why(self, monkeypatch, capsys):
        """The 82 s above had no explanation in the journal at all."""
        monkeypatch.setattr(updater, "refresh", raiser("could not resolve host"))
        monkeypatch.setattr(updater, "drop_lists", lambda: 0)
        with pytest.raises(UpdateError):
            updater._refresh_with_retry(tries=2, delay=0)
        assert capsys.readouterr().err.count("could not resolve host") == 2


class TestUnreadableIndex:
    """Which apt failures are worth dropping an index for, measured on hardware."""

    def test_apt_names_file_it_cannot_parse(self):
        """The wording a poisoned Packages file gets, and the one that cost 50 s unmatched."""
        assert updater._unreadable_index(
            "E: Unable to parse package file "
            "/var/lib/apt/lists/apt.kurokesu.com_dists_trixie_main_binary-arm64_Packages (1)"
        )

    def test_generic_summary_counts_too(self):
        """What the round two power cut recorded."""
        assert updater._unreadable_index("E: The package lists or status file could not be parsed")

    def test_broken_dpkg_status_is_not_ours_to_drop(self):
        """Same wording, but no index we delete can fix it."""
        assert not updater._unreadable_index(
            "E: Unable to parse package file /var/lib/dpkg/status (1)"
        )

    def test_another_archive_is_not_ours_either(self):
        assert not updater._unreadable_index(
            "E: Unable to parse package file "
            "/var/lib/apt/lists/deb.debian.org_dists_trixie_main_binary-arm64_Packages (1)"
        )

    def test_absent_archive_is_not_unreadable(self):
        assert not updater._unreadable_index("E: Failed to fetch file:/srv/camlab-staging")


class TestDropLists:
    def test_only_this_archive_loses_its_index(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(updater, "APT_LISTS", tmp_path)
        (tmp_path / "partial").mkdir()
        for name in (
            "apt.kurokesu.com_dists_trixie_InRelease",
            "partial/apt.kurokesu.com_dists_trixie_Release",
            "deb.debian.org_dists_trixie_InRelease",
        ):
            (tmp_path / name).write_text("")
        assert updater.drop_lists() == 2
        assert [p.name for p in tmp_path.glob("*_InRelease")] == [
            "deb.debian.org_dists_trixie_InRelease"
        ]

    def test_nothing_cached_drops_nothing(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(updater, "APT_LISTS", tmp_path / "gone")
        assert updater.drop_lists() == 0


class TestConverge:
    @pytest.fixture(autouse=True)
    def setup_tree(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(updater, "CONVERGED", tmp_path / "converged")
        monkeypatch.setattr(updater, "SETUP_DIR", tmp_path / "setup")
        monkeypatch.setattr(updater, "installed_version", lambda package: "1.0.1")
        self.ran: list[str] = []
        monkeypatch.setattr(updater, "_run_logged", lambda cmd: self.ran.append(cmd[0]))

    def test_runs_wiring_scripts_when_version_moved(self, tmp_path: Path):
        (tmp_path / "converged").write_text("1.0.0\n")
        assert updater.converge()
        assert [Path(c).name for c in self.ran] == [s[0] for s in updater.CONVERGE_SCRIPTS]

    def test_first_update_converges(self):
        assert updater.converge()

    def test_same_version_skips(self, tmp_path: Path):
        (tmp_path / "converged").write_text("1.0.1\n")
        assert not updater.converge()
        assert self.ran == []

    def test_marker_records_new_version(self, tmp_path: Path):
        updater.converge()
        assert (tmp_path / "converged").read_text().strip() == "1.0.1"

    def test_operator_owned_scripts_stay_out(self):
        """config.sh writes the sensor block, drivers/deps install packages."""
        names = [s[0] for s in updater.CONVERGE_SCRIPTS]
        assert not {"config.sh", "display.sh", "deps.sh", "drivers.sh", "readonly.sh"} & set(names)


class TestStateFile:
    @pytest.fixture(autouse=True)
    def state_file(self, tmp_path: Path, monkeypatch) -> Path:
        path = tmp_path / "update.json"
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(path))
        return path

    def test_round_trip(self, state_file: Path):
        updater.write_state({"version": 1, "checked": "2026-08-06T12:00:00+00:00"})
        assert updater.read_state()["checked"] == "2026-08-06T12:00:00+00:00"

    def test_never_checked_reads_as_empty(self):
        assert updater.read_state() == {}

    def test_corrupt_file_reads_as_empty(self, state_file: Path):
        state_file.write_text("{ half written")
        assert updater.read_state() == {}

    def test_schema_bump_reads_as_empty(self, state_file: Path):
        state_file.write_text(json.dumps({"version": 99, "checked": "yesterday"}))
        assert updater.read_state() == {}

    def test_gui_user_can_read_what_root_wrote(self, state_file: Path):
        updater.write_state({"version": 1})
        assert state_file.stat().st_mode & 0o044


class TestCli:
    @pytest.fixture(autouse=True)
    def rooted(self, monkeypatch):
        # os.geteuid is absent on the dev machines these tests also run on
        monkeypatch.setattr(updater, "_require_root", lambda cmd: True)
        monkeypatch.setattr(updater, "resolve", fake_resolve)
        self.armed: list[list[str]] = []
        monkeypatch.setattr(updater, "arm", self.arm)

    def arm(self, ids) -> list[str]:
        self.armed.append(list(ids))
        return []

    def test_apply_takes_several_ids(self):
        """Ids used to be joined with a colon, which made two ids one unknown component."""
        assert updater._main(["apply", "app", "driver:ar0234", "--no-reboot"]) == 0
        assert self.armed == [["app", "driver:ar0234"]]

    def test_bare_apply_takes_everything_pending(self, monkeypatch):
        monkeypatch.setattr(
            updater,
            "survey",
            lambda: {
                "components": [
                    {"id": "app", "pending": True},
                    {"id": "driver:ar0234", "pending": 0},
                ]
            },
        )
        updater._main(["apply", "--no-reboot"])
        assert self.armed == [["app"]]

    def test_savelog_from_older_update_unit_succeeds(self):
        assert updater._main(["savelog"]) == 0

    def test_show_takes_one_id(self, capsys):
        updater._main(["show", "driver:ar0234"])
        assert capsys.readouterr().out.startswith("driver:ar0234: driver:ar0234-pkg")

    def test_check_keeps_last_update_outcome(self, tmp_path: Path, monkeypatch):
        """The GUI checks on its own, and used to wipe the record of the update it ran."""
        monkeypatch.setenv("CAMLAB_UPDATE_FILE", str(tmp_path / "update.json"))
        monkeypatch.setattr(updater, "refresh", lambda: None)
        monkeypatch.setattr(updater, "survey", lambda: {"blocked": "", "components": []})
        updater.write_state({"version": 1, "last_run": {"error": "no dns"}})
        updater._main(["check"])
        assert updater.read_state()["last_run"] == {"error": "no dns"}


class TestGuiHelpers:
    """What the updates card reads and runs. The card itself stays free of logic."""

    def _component(self, package: dict) -> dict:
        return {"id": "app", "label": "camlab-rpi", "pending": False, "packages": [package]}

    def test_single_package_shows_its_version(self):
        component = self._component({"name": "camlab-rpi", "installed": "1.0.0", "pending": ""})
        assert updater.component_summary(component) == ("1.0.0", "")

    def test_single_package_shows_what_it_moves_to(self):
        component = self._component(
            {"name": "camlab-rpi", "installed": "1.0.0", "pending": "1.0.1"}
        )
        assert updater.component_summary(component) == ("1.0.0", "1.0.1")

    def test_long_versions_show_only_what_differs(self):
        krks = "0.7.1+rpt20260429+krks1"
        component = self._component(
            {"name": "libcamera0.7", "installed": f"{krks}-4", "pending": f"{krks}-5"}
        )
        assert updater.component_summary(component) == (f"{krks}-4", "\u2026-5")

    def test_epoch_is_dropped_from_both_sides(self):
        """Stripped before the shortening, or the shared prefix would not line up."""
        krks = "0.7.1+rpt20260429+krks1"
        component = self._component(
            {"name": "libcamera0.7", "installed": f"1:{krks}-4", "pending": f"1:{krks}-5"}
        )
        assert updater.component_summary(component) == (f"{krks}-4", "\u2026-5")

    def test_short_versions_stay_whole(self):
        component = self._component(
            {"name": "camlab-rpi", "installed": "1.0.0~beta.10-1", "pending": "1.0.0~beta.11-1"}
        )
        assert updater.component_summary(component) == ("1.0.0~beta.10", "1.0.0~beta.11")

    def test_repackaged_build_still_shows_move(self):
        """Hiding revision 1 must not leave an Update button beside two equal versions."""
        component = self._component(
            {"name": "ar0234-rpi-dkms", "installed": "0.1.0-1", "pending": "0.1.0-2"}
        )
        assert updater.component_summary(component) == ("0.1.0", "0.1.0-2")

    def test_pending_ids_are_what_card_offers(self):
        state = {
            "components": [
                {"id": "app", "pending": True},
                {"id": "driver:ar0234", "pending": False},
                {"id": "driver:imx585", "pending": True},
            ]
        }
        assert updater.pending_ids(state) == ["app", "driver:imx585"]

    def test_never_checked_offers_nothing(self):
        assert updater.pending_ids({}) == []

    def test_commands_go_through_shim_sudoers_names(self):
        assert updater.check_command() == ["sudo", updater.UPDATE_BIN, "check"]
        assert updater.apply_command("driver:ar0234") == [
            "sudo",
            updater.UPDATE_BIN,
            "apply",
            "driver:ar0234",
        ]

    def test_several_ids_arm_one_boot(self):
        """One update boot installs the lot, and sudoers takes the extra argument."""
        assert updater.apply_command("app", "driver:ar0234") == [
            "sudo",
            updater.UPDATE_BIN,
            "apply",
            "app",
            "driver:ar0234",
        ]

    def test_apply_without_id_takes_everything_pending(self):
        assert updater.apply_command() == ["sudo", updater.UPDATE_BIN, "apply"]
