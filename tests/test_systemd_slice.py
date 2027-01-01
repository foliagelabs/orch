"""Run scopes join a shared parent slice when one is configured or the default is installed."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Iterator
from unittest import mock

from orch.config import ConfigError, load_config, valid_slice_name
from orch.doctor import _containment_check
from orch.store import Store
from orch.supervisor import DEFAULT_SLICE, _systemd_prefix, run_worker_from_spec, slice_installed

from _support import HermeticTestCase

SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
CAPS = {"solo": ("4G", "8G"), "swarm": ("12G", "16G")}
BAD_NAMES = [
    "agents",
    "agents.service",
    "agents.slice.service",
    ".slice",
    "-.slice",
    "--property=MemoryMax=infinity.slice",
    "-pMemoryMax=infinity.slice",
    "team agents.slice",
    "team/agents.slice",
    "../agents.slice",
    "agents.slice\n",
    "agents.slice --property=MemoryMax=infinity",
    "agents;true.slice",
    "agents$(true).slice",
    "caf\u00e9.slice",
    "a" * 250 + ".slice",
    " ",
    5,
    True,
    ["agents.slice"],
    {"name": "agents.slice"},
]


def plain_prefix(mode: str) -> list[str]:
    """The command line from before slices existed."""
    high, maximum = CAPS[mode]
    return [
        SYSTEMD_RUN,
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--unit=orch-x",
        f"--property=MemoryHigh={high}",
        f"--property=MemoryMax={maximum}",
        "--property=MemorySwapMax=512M",
        "--property=OOMPolicy=continue",
        "--",
    ]


def plain_meta(mode: str) -> dict[str, str]:
    high, maximum = CAPS[mode]
    return {"containment": "cgroup", "memHigh": high, "memMax": maximum, "memSwapMax": "512M"}


class SliceCase(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.calls: list[list[str]] = []
        self.known_to_systemd = ""  # what `systemctl show` prints for the slice
        self.refused: set[str] = set()  # slices in which systemd will not start a scope
        self.user_units = self.home / ".config" / "systemd" / "user"

    def fake_run(self, argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        if argv[0] == SYSTEMCTL:
            return subprocess.CompletedProcess(argv, 0, stdout=self.known_to_systemd or "\n\n", stderr="")
        asked = next((a.partition("=")[2] for a in argv if a.startswith("--slice=")), "")
        return subprocess.CompletedProcess(argv, 1 if asked in self.refused else 0, stdout=b"", stderr=b"")

    @contextmanager
    def systemd(self, *, systemctl: bool = True) -> Iterator[None]:
        def which(name: str, *args: Any, **kwargs: Any) -> str | None:
            return None if name == "systemctl" and not systemctl else f"/usr/bin/{name}"

        with mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": str(self.base)}), mock.patch(
            "orch.supervisor.shutil.which", side_effect=which
        ), mock.patch("orch.supervisor.subprocess.run", side_effect=self.fake_run):
            yield

    def prefix(self, mode: str = "solo") -> tuple[list[str], dict[str, str]]:
        with self.systemd():
            return _systemd_prefix("orch-x", mode)

    def install(self, directory: Path, name: str = DEFAULT_SLICE) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        unit = directory / name
        unit.write_text("[Slice]\nMemoryHigh=24G\nMemoryMax=28G\n", encoding="utf-8")
        return unit

    def sliced_prefix(self, mode: str, name: str) -> list[str]:
        plain = plain_prefix(mode)
        return [*plain[:6], f"--slice={name}", *plain[6:]]

    def systemctl_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == SYSTEMCTL]


class TestDefaultSlice(SliceCase):
    def test_absent_slice_leaves_the_command_line_as_it_was(self) -> None:
        for mode in ("solo", "swarm"):
            with self.subTest(mode=mode):
                prefix, meta = self.prefix(mode)
                self.assertEqual(prefix, plain_prefix(mode))
                self.assertEqual(meta, plain_meta(mode))
        # systemd was asked about the slice and about nothing else; no scope was tried inside it.
        self.assertTrue(self.systemctl_calls())
        for call in self.systemctl_calls():
            self.assertEqual(call[1:3], ["--user", "show"])
            self.assertEqual(call[-2:], ["--", DEFAULT_SLICE])
        self.assertFalse([c for c in self.calls if any(a.startswith("--slice=") for a in c)])

    def test_absent_slice_without_systemctl_or_with_a_failing_one(self) -> None:
        with self.systemd(systemctl=False):
            self.assertEqual(_systemd_prefix("orch-x", "solo"), (plain_prefix("solo"), plain_meta("solo")))
        self.assertEqual(self.systemctl_calls(), [])

        def timing_out(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
            if argv[0] == SYSTEMCTL:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=5)
            return self.fake_run(argv)

        def failing(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
            if argv[0] == SYSTEMCTL:
                return subprocess.CompletedProcess(argv, 1, stdout="/run/unreachable\n", stderr="")
            return self.fake_run(argv)

        for effect in (timing_out, failing):
            with self.subTest(effect=effect.__name__), self.systemd(), mock.patch(
                "orch.supervisor.subprocess.run", side_effect=effect
            ):
                self.assertEqual(_systemd_prefix("orch-x", "solo"), (plain_prefix("solo"), plain_meta("solo")))

    def test_unit_file_in_the_user_directory_puts_runs_in_the_slice(self) -> None:
        self.install(self.user_units)
        for mode in ("solo", "swarm"):
            with self.subTest(mode=mode):
                prefix, meta = self.prefix(mode)
                self.assertEqual(prefix, self.sliced_prefix(mode, DEFAULT_SLICE))
                self.assertEqual(meta, {**plain_meta(mode), "slice": DEFAULT_SLICE})
        # The file answered the question: systemd was not asked.
        self.assertEqual(self.systemctl_calls(), [])

    def test_the_per_run_caps_stay_inside_the_slice(self) -> None:
        self.install(self.user_units)
        self.write_config({"memory_limits": {"swarm": ["2G", "3G"]}})
        prefix, meta = self.prefix("swarm")
        self.assertLess(prefix.index(f"--slice={DEFAULT_SLICE}"), prefix.index("--"))
        for cap in ("--property=MemoryHigh=2G", "--property=MemoryMax=3G", "--property=MemorySwapMax=512M",
                    "--property=OOMPolicy=continue", "--unit=orch-x"):
            self.assertIn(cap, prefix)
        self.assertEqual((meta["memHigh"], meta["memMax"], meta["memSwapMax"]), ("2G", "3G", "512M"))

    def test_unit_file_in_the_system_directory_or_xdg_config_home(self) -> None:
        system = self.base / "etc" / "systemd" / "user"
        self.install(system)
        self.assertEqual(self.prefix()[0], plain_prefix("solo"))  # not a directory orch reads
        with mock.patch("orch.supervisor.SYSTEM_UNIT_DIRS", (system,)):
            self.assertEqual(self.prefix()[0], self.sliced_prefix("solo", DEFAULT_SLICE))

        xdg = self.base / "xdg"
        self.install(xdg / "systemd" / "user")
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(xdg)}):
            self.assertEqual(self.prefix()[0], self.sliced_prefix("solo", DEFAULT_SLICE))
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": "relative/xdg"}):  # ignored, as XDG says
            self.assertEqual(self.prefix()[0], plain_prefix("solo"))

    def test_slice_known_to_systemd_without_a_file_orch_can_see(self) -> None:
        for shown in ("/usr/lib/systemd/user/foliage-agents.slice\n\n",
                      "\n/run/user/1000/systemd/user.control/foliage-agents.slice.d/50-MemoryMax.conf\n"):
            with self.subTest(shown=shown):
                self.known_to_systemd = shown
                prefix, meta = self.prefix()
                self.assertEqual(prefix, self.sliced_prefix("solo", DEFAULT_SLICE))
                self.assertEqual(meta["slice"], DEFAULT_SLICE)

    def test_a_masked_or_other_slice_is_not_the_default_one(self) -> None:
        self.user_units.mkdir(parents=True)
        (self.user_units / DEFAULT_SLICE).symlink_to(os.devnull)  # masked
        self.install(self.user_units, "other-agents.slice")
        (self.user_units / "foliage-agents.slice.d").mkdir()
        with self.systemd():
            self.assertFalse(slice_installed(DEFAULT_SLICE))
            self.assertTrue(slice_installed("other-agents.slice"))
        self.assertEqual(self.prefix()[0], plain_prefix("solo"))

    def test_a_slice_systemd_refuses_is_left_out_and_reported(self) -> None:
        self.install(self.user_units)
        self.refused.add(DEFAULT_SLICE)
        prefix, meta = self.prefix("swarm")
        self.assertEqual(prefix, plain_prefix("swarm"))
        self.assertEqual({k: v for k, v in meta.items() if k != "containmentNote"}, plain_meta("swarm"))
        self.assertIn(DEFAULT_SLICE, meta["containmentNote"])

        def timing_out(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
            if f"--slice={DEFAULT_SLICE}" in argv:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=5)
            return self.fake_run(argv)

        self.refused.clear()
        with self.systemd(), mock.patch("orch.supervisor.subprocess.run", side_effect=timing_out):
            prefix, meta = _systemd_prefix("orch-x", "solo")
        self.assertEqual(prefix, plain_prefix("solo"))
        self.assertIn("containmentNote", meta)

    def test_no_systemd_means_no_slice_and_no_questions(self) -> None:
        self.install(self.user_units)
        self.write_config({"systemd_slice": "team-agents.slice"})
        with mock.patch("orch.supervisor.shutil.which", return_value=None), mock.patch(
            "orch.supervisor.subprocess.run", side_effect=self.fake_run
        ):
            prefix, meta = _systemd_prefix("orch-x", "swarm")
        self.assertEqual(prefix, [])
        self.assertEqual(meta["containment"], "process-group")
        self.assertNotIn("slice", meta)
        self.assertEqual(self.calls, [])


class TestConfiguredSlice(SliceCase):
    def test_a_configured_slice_is_used_whether_installed_or_not(self) -> None:
        for name in ("team-agents.slice", DEFAULT_SLICE, "night@.slice", "a.b_c-d.slice"):
            with self.subTest(name=name):
                self.calls.clear()
                self.write_config({"systemd_slice": name})
                for mode in ("solo", "swarm"):
                    prefix, meta = self.prefix(mode)
                    self.assertEqual(prefix, self.sliced_prefix(mode, name))
                    self.assertEqual(meta, {**plain_meta(mode), "slice": name})
                self.assertEqual(self.systemctl_calls(), [])

    def test_a_configured_slice_is_passed_even_when_every_probe_fails(self) -> None:
        name = "team-agents.slice"
        self.write_config({"systemd_slice": name})
        self.refused.add(name)  # a scope probe inside the slice would be turned down

        def timing_out(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
            if argv[0] == SYSTEMCTL or f"--slice={name}" in argv:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=5)
            return self.fake_run(argv)

        def failing(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
            if argv[0] == SYSTEMCTL or f"--slice={name}" in argv:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
            return self.fake_run(argv)

        for effect in (self.fake_run, timing_out, failing):
            for installed in (False, True):
                for mode in ("solo", "swarm"):
                    with self.subTest(effect=effect.__name__, installed=installed, mode=mode), mock.patch(
                        "orch.supervisor.slice_installed", return_value=installed
                    ) as asked, self.systemd(), mock.patch("orch.supervisor.subprocess.run", side_effect=effect):
                        self.calls.clear()
                        prefix, meta = _systemd_prefix("orch-x", mode)
                        self.assertIn(f"--slice={name}", prefix)
                        self.assertEqual(prefix, self.sliced_prefix(mode, name))
                        self.assertEqual(meta, {**plain_meta(mode), "slice": name})
                        # Nothing was asked that could have talked orch out of the slice.
                        asked.assert_not_called()
                        self.assertEqual(self.systemctl_calls(), [])
                        self.assertFalse([c for c in self.calls if any(a.startswith("--slice=") for a in c)])

    def test_a_configured_slice_wins_over_an_installed_default(self) -> None:
        self.install(self.user_units)
        self.write_config({"systemd_slice": "team-agents.slice"})
        prefix, meta = self.prefix()
        self.assertEqual(prefix, self.sliced_prefix("solo", "team-agents.slice"))
        self.assertNotIn(f"--slice={DEFAULT_SLICE}", prefix)

    def test_empty_or_null_turns_the_slice_off_even_when_installed(self) -> None:
        self.install(self.user_units)
        self.known_to_systemd = "/usr/lib/systemd/user/foliage-agents.slice\n\n"
        for value in ("", None):
            with self.subTest(value=value):
                self.calls.clear()
                self.write_config({"systemd_slice": value})
                for mode in ("solo", "swarm"):
                    self.assertEqual(self.prefix(mode), (plain_prefix(mode), plain_meta(mode)))
                self.assertEqual(self.systemctl_calls(), [])
                self.assertFalse([c for c in self.calls if any(a.startswith("--slice=") for a in c)])

    def test_invalid_names_are_refused_before_anything_runs(self) -> None:
        for name in BAD_NAMES:
            with self.subTest(name=name):
                self.calls.clear()
                self.assertFalse(valid_slice_name(name))
                self.write_config({"systemd_slice": name})
                with self.assertRaises(ConfigError) as caught:
                    load_config()
                self.assertIn('"systemd_slice"', str(caught.exception))
                with self.systemd(), self.assertRaises(ConfigError):
                    _systemd_prefix("orch-x", "solo")
                self.assertFalse([c for c in self.calls if any("slice" in a for a in c)])

    def test_valid_names(self) -> None:
        for name in (DEFAULT_SLICE, "agents.slice", "team-agents-night.slice", "night@.slice", "A_b.9.slice",
                     "a" * 249 + ".slice"):
            with self.subTest(name=name):
                self.assertTrue(valid_slice_name(name))
                self.write_config({"systemd_slice": name})
                self.assertEqual(load_config()["systemd_slice"], name)


class TestDoctor(SliceCase):
    def check(self) -> dict[str, str]:
        with self.systemd():
            return _containment_check()

    def test_doctor_says_where_runs_are_held_together(self) -> None:
        plain = self.check()
        self.assertEqual(plain["status"], "ok")
        self.assertNotIn("slice", plain["detail"])

        self.install(self.user_units)
        held = self.check()
        self.assertEqual(held["status"], "ok")
        self.assertIn(DEFAULT_SLICE, held["detail"])

        self.refused.add(DEFAULT_SLICE)
        refused = self.check()
        self.assertEqual(refused["status"], "warn")
        self.assertIn(f"systemd refused {DEFAULT_SLICE}", refused["detail"])

    def test_doctor_warns_about_a_configured_slice_without_a_unit(self) -> None:
        self.write_config({"systemd_slice": "team-agents.slice"})
        bare = self.check()
        self.assertEqual(bare["status"], "warn")
        self.assertIn("team-agents.slice has no unit file", bare["detail"])

        self.install(self.user_units, "team-agents.slice")
        self.assertEqual(self.check()["status"], "ok")

    def test_doctor_survives_a_broken_config(self) -> None:
        self.write_config({"systemd_slice": "--nope"})
        self.assertEqual(self.check()["status"], "ok")


class TestRunRecord(SliceCase):
    def test_a_later_turn_outside_the_slice_drops_the_old_slice_from_the_run(self) -> None:
        store = Store(self.orch_home)
        workspace = self.base / "ws"
        workspace.mkdir()
        store.create_run(
            run_id="app-run-1",
            repo="app",
            repo_path="/workspace/acme/app",
            workspace_path=str(workspace),
            branch="orch/app-run-1",
            title="Parser hardening",
            provider="claude",
            model="test-model",
            effort="high",
            mode="solo",
            isolation="dev",
            operator="alice",
            host="dev-workstation",
        )
        store.update_run("app-run-1", metrics={**plain_meta("solo"), "slice": DEFAULT_SLICE, "turns": 1})
        spec = {"run_id": "app-run-1", "provider": "claude", "mode": "solo", "prompt": "p",
                "workspace_path": str(workspace), "timeout_sec": 30, "auto_push": False}
        event = {"type": "result", "subtype": "success", "is_error": False, "result": "Done", "session_id": "s-1"}
        argv = [sys.executable, "-c", "import sys; print(sys.argv[1], flush=True)", json.dumps(event)]
        with mock.patch("orch.supervisor.shutil.which", return_value=None), mock.patch(
            "orch.supervisor.build_command", return_value=(argv, {})
        ):
            run_worker_from_spec(store, spec)
        metrics = store.get_run("app-run-1")["metrics"]
        self.assertEqual(metrics["containment"], "process-group")
        self.assertNotIn("slice", metrics)
        self.assertEqual(metrics["turns"], 1)
