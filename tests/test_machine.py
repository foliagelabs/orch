"""Machine readings: synthetic /proc and /sys trees, local sends, no real tools or network."""

from __future__ import annotations

import contextlib
import fcntl
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from _support import HermeticTestCase

from orch import machine
from orch.cli import main as cli_main
from orch.config import ConfigError, load_config
from orch.doctor import run_checks
from orch.machine import RECENT_LIMIT, Sources, build_report, current_reading, format_reading, state_path, take_reading

NOON = time.mktime((2026, 3, 10, 12, 0, 0, 0, 0, -1))
GIB_SECTORS = 1024**3 // 512
HANG = "import time\ntime.sleep(30)\n"


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(list(argv))
    return code, out.getvalue(), err.getvalue()


def put(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class MachineTestCase(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["ORCH_MACHINE"] = "dev-workstation"
        os.environ.pop("XDG_RUNTIME_DIR", None)
        self.src = Sources("linux", self.base / "proc", self.base / "sys", self.base / "share")
        for patch in (
            mock.patch.object(machine, "SOURCES", self.src),
            mock.patch.object(machine, "CPU_SAMPLE_SEC", 0),
            mock.patch("orch.machine.shutil.which", return_value=None),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.data = self.base / "data"
        self.data.mkdir()

    def write_proc(self, *, sectors: int = 1000, boot: str = "boot-1", device: str = "sda2") -> None:
        proc = self.src.proc
        put(proc / "stat", "cpu  100 0 100 700 100 0 0 0 50 0\ncpu0 1 1 1 1\n")
        put(proc / "uptime", "4242.77 9000.00\n")
        put(proc / "loadavg", "1.25 1.00 0.90 2/900 1234\n")
        put(proc / "meminfo", "MemTotal: 16384000 kB\nMemFree: 1024000 kB\nMemAvailable: 12288000 kB\n")
        put(proc / "sys" / "kernel" / "random" / "boot_id", boot + "\n")
        dev = os.stat(self.base).st_dev
        major, minor = os.major(dev), os.minor(dev)
        put(
            proc / "diskstats",
            f" 250 0 sda 1 0 0 0 9 0 {sectors + 777777} 0 0 0 0\n"
            f" {major} {minor} {device} 1 0 0 0 9 0 {sectors} 0 0 0 0\n",
        )

    def write_card(self, index: int = 0, **files: str) -> Path:
        device = self.src.sys / "class" / "drm" / f"card{index}" / "device"
        base = {
            "vendor": "0x1002",
            "device": "0xabcd",
            "revision": "0x01",
            "gpu_busy_percent": "37",
            "mem_info_vram_total": str(8192 * 1024**2),
            "mem_info_vram_used": str(2048 * 1024**2),
            "hwmon/hwmon3/temp1_label": "junction",
            "hwmon/hwmon3/temp1_input": "70000",
            "hwmon/hwmon3/temp2_label": "edge",
            "hwmon/hwmon3/temp2_input": "51500",
        }
        for name, text in {**base, **files}.items():
            put(device / name, text + "\n")
        return device

    def one_drive(self, **extra: object) -> None:
        self.write_config({"drives": [{"name": "data", "path": str(self.data), **extra}]})

    def written(self, now: float) -> float | None:
        doc, warning = build_report(now=now)
        self.assertIsNone(warning)
        return doc["drives"][0].get("writtenTodayGb")


class TestLinuxReading(MachineTestCase):
    def test_full_document_has_exactly_the_agreed_names(self) -> None:
        self.write_proc()
        self.write_card()
        put(self.src.sys / "class" / "drm" / "card0-DP-1" / "device" / "vendor", "0x1002")  # a connector, not a card
        self.one_drive(role="data", write_cap_gb=40)
        ticks = [(200, 1000), (250, 1200)]
        with mock.patch.object(machine, "_cpu_ticks", side_effect=ticks):
            doc, _ = build_report(now=NOON)
        self.assertEqual(
            list(doc),
            ["id", "machine", "at", "os", "uptimeSec", "cpuPct", "load1", "memory", "gpus", "drives", "recent", "reporter"],
        )
        self.assertEqual((doc["id"], doc["machine"], doc["os"]), ("dev-workstation", "dev-workstation", "linux"))
        self.assertRegex(doc["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((doc["uptimeSec"], doc["cpuPct"], doc["load1"]), (4242, 25.0, 1.25))
        self.assertEqual(doc["memory"], {"usedMb": 4000, "totalMb": 16000})
        self.assertEqual(
            doc["gpus"],
            [{"name": "AMD GPU", "vramTotalMb": 8192, "vramUsedMb": 2048, "temperatureC": 51.5, "busyPct": 37.0}],
        )
        drive = doc["drives"][0]
        self.assertEqual(list(drive), ["name", "role", "freePct", "freeGb", "writtenTodayGb", "writeCapGb"])
        self.assertTrue(0 <= drive["freePct"] <= 100)
        self.assertEqual(
            doc["recent"],
            [{"at": doc["at"], "gpuTemperatureC": 51.5, "vramUsedMb": 2048, "cpuPct": 25.0, "memoryUsedMb": 4000}],
        )
        self.assertEqual(doc["reporter"], {"version": machine.__version__, "intervalSec": 60})
        self.assertNotIn(str(self.base), json.dumps(doc))  # no path ever leaves the machine
        self.assertNotIn("sda", json.dumps(doc))

    def test_cpu_counts_iowait_as_idle_and_guest_time_once(self) -> None:
        self.write_proc()
        self.assertEqual(machine._cpu_ticks(self.src), (200, 1000))

    def test_what_cannot_be_read_is_left_out(self) -> None:
        self.write_config({"drives": [{"name": "gone", "path": str(self.base / "missing"), "role": "archive"}]})
        doc, _ = build_report(now=NOON)  # no /proc, no /sys at all
        self.assertEqual(set(doc), {"id", "machine", "at", "os", "drives", "recent", "reporter"})
        self.assertEqual(doc["drives"], [{"name": "gone", "role": "archive"}])
        self.assertEqual(doc["recent"], [{"at": doc["at"]}])
        self.assertIn("gone (archive): - free", format_reading(doc))

    def test_used_is_capped_and_a_zero_temperature_is_dropped(self) -> None:
        self.write_proc()
        self.write_card(**{"mem_info_vram_used": str(9000 * 1024**2), "hwmon/hwmon3/temp2_input": "0"})
        gpu = take_reading(now=NOON).doc["gpus"][0]
        self.assertEqual(gpu["vramUsedMb"], gpu["vramTotalMb"])
        self.assertNotIn("temperatureC", gpu)

    def test_amd_names_come_from_what_the_system_offers(self) -> None:
        device = self.write_card()
        name = lambda: machine._amd_name(device, self.src)  # noqa: E731
        self.assertEqual(name(), "AMD GPU")
        put(self.src.share / "misc" / "pci.ids", "1001  Other\n\tabcd  Wrong\n1002  AMD\n\tabcd  Chip [Example 100]\n")
        self.assertEqual(name(), "Chip [Example 100]")
        put(self.src.share / "libdrm" / "amdgpu.ids", "# list\n1.0.0\nABCD,\t00,\tOther\nABCD,\t01,\tExample 100 XT\n")
        self.assertEqual(name(), "Example 100 XT")
        put(device / "product_name", "Example Pro 100\n")
        self.assertEqual(name(), "Example Pro 100")

    def test_a_sleeping_card_is_not_asked_for_its_sensors(self) -> None:
        self.write_card(**{"power/runtime_status": "suspended"})
        self.assertEqual(take_reading(now=NOON).doc["gpus"], [{"name": "AMD GPU", "vramTotalMb": 8192}])

    def test_nvidia_rows(self) -> None:
        rows = (
            "00000000:0A:00.0, Example 200, 24576, 1000, 60, 5\n"
            "00010000:02:00.0, Example 50, 4096, [N/A], [N/A], [Not Supported]\nbroken line\n"
        )
        cards = machine._nvidia_cards(rows, [])
        self.assertEqual([c.address for c in cards], ["0000:0a:00.0", "10000:02:00.0"])  # as /sys writes them
        self.assertEqual(
            [c.gpu for c in cards],
            [
                {"name": "Example 200", "vramTotalMb": 24576, "vramUsedMb": 1000, "temperatureC": 60.0, "busyPct": 5.0},
                {"name": "Example 50", "vramTotalMb": 4096},
            ],
        )
        self.assertEqual(machine._nvidia_cards(None, []), [])

    def test_a_tool_or_drive_that_hangs_costs_only_the_time_limit(self) -> None:
        self.write_proc()
        self.one_drive(role="data")
        hung_tool = lambda *_: machine._Child([sys.executable, "-c", HANG], "tool")  # noqa: E731
        with (
            mock.patch.object(machine, "_DRIVE_PROBE", HANG),
            mock.patch.object(machine, "_tool", side_effect=hung_tool),
            mock.patch.object(machine, "CHILD_LIMIT_SEC", 0.3),
        ):
            started = time.monotonic()
            reading = take_reading(now=NOON)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(reading.doc["drives"], [{"name": "data", "role": "data"}])
        self.assertNotIn("gpus", reading.doc)
        self.assertEqual(reading.unanswered, ["data"])

    def nvidia_card(self, address: str, status: str, **files: str) -> None:
        files = {"vendor": "0x10de", "class": "0x030000", "device": "0xabcd", "power/runtime_status": status, **files}
        for name, text in files.items():
            put(self.src.sys / "bus" / "pci" / "devices" / address / name, text + "\n")

    @contextlib.contextmanager
    def nvidia_smi(self, *rows: str):
        """An nvidia-smi that answers for the chosen cards; yields the arguments of each call."""
        calls: list[tuple[str, ...]] = []

        def tool(_name: str, *args: str) -> mock.Mock:
            calls.append(args)
            only = args[args.index("-i") + 1].split(",") if "-i" in args else None
            text = "\n".join(r for r in rows if only is None or r.split(",")[0].removeprefix("0000") in only)
            return mock.Mock(output=lambda _deadline: text)

        with (
            mock.patch("orch.machine.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch.object(machine, "_tool", side_effect=tool),
            mock.patch.object(machine, "drive_specs", return_value=([], True)),
        ):
            yield calls

    BIG = "00000000:01:00.0, Example 200, 24576, 1000, 60, 5"
    SMALL = "00000000:02:00.0, Example 50, 4096, 300, 40, 1"

    def test_a_sleeping_nvidia_card_is_not_queried(self) -> None:
        put(self.src.share / "misc" / "pci.ids", "10de  Example\n\tabcd  Chip [Example 200]\n")
        self.nvidia_card("0000:01:00.0", "suspended")
        self.nvidia_card("0000:01:00.1", "active", **{"class": "0x040300"})  # the card's sound device does not count
        with self.nvidia_smi(self.BIG, self.SMALL) as calls:
            self.assertEqual(take_reading(now=NOON).doc["gpus"], [{"name": "Chip [Example 200]"}])
            self.assertEqual(calls, [])
            self.nvidia_card("0000:02:00.0", "active")
            gpus = take_reading(now=NOON).doc["gpus"]
            self.assertEqual(calls[-1][-2:], ("-i", "0000:02:00.0"))  # only the card that is awake
            self.assertEqual([g.get("temperatureC") for g in gpus], [None, 40.0])
            self.nvidia_card("0000:01:00.0", "active")
            gpus = take_reading(now=NOON).doc["gpus"]
            self.assertNotIn("-i", calls[-1])
            self.assertEqual([g["temperatureC"] for g in gpus], [60.0, 40.0])

    def test_a_card_keeps_its_name_and_the_history_its_card_through_sleep(self) -> None:
        self.nvidia_card("0000:01:00.0", "active")
        self.nvidia_card("0000:02:00.0", "active")
        names = ["Example 200", "Example 50"]
        with self.nvidia_smi(self.BIG, self.SMALL):
            doc, _ = build_report(now=NOON)
            self.assertEqual([g["name"] for g in doc["gpus"]], names)
            self.assertEqual(doc["recent"][-1]["gpuTemperatureC"], 60.0)
            self.nvidia_card("0000:01:00.0", "suspended")
            for minute in (1, 2):
                doc, _ = build_report(now=NOON + 60 * minute)
                self.assertEqual([g["name"] for g in doc["gpus"]], names)
                self.assertEqual(doc["gpus"][0], {"name": "Example 200"})  # asleep: a name, no values
                self.assertFalse({"gpuTemperatureC", "vramUsedMb"} & doc["recent"][-1].keys())
            self.assertEqual([g["name"] for g in current_reading(now=NOON + 150)["gpus"]], names)
            self.nvidia_card("0000:01:00.0", "active")
            doc, _ = build_report(now=NOON + 180)
            self.assertEqual(doc["recent"][-1]["gpuTemperatureC"], 60.0)
        with self.nvidia_smi():  # awake but silent
            doc, _ = build_report(now=NOON + 240)
        self.assertEqual(doc["gpus"], [{"name": name} for name in names])
        self.assertNotIn("0000:01", json.dumps(doc))  # addresses stay here

    def test_remembered_cards_are_bounded(self) -> None:
        state = {"cards": {f"0000:{i:02x}:00.0": {"name": "Example"} for i in range(40)}}
        machine._recall_cards(machine.Reading({}, {}, [], []), state)
        self.assertEqual(len(state["cards"]), machine.KEPT_CARDS)

    def test_a_probe_that_cannot_be_killed_is_not_started_again_while_it_lives(self) -> None:
        self.write_proc()
        self.one_drive()
        started: list[subprocess.Popen] = []
        real_popen, real_kill = subprocess.Popen, subprocess.Popen.kill

        def popen(*args: object, **kwargs: object) -> subprocess.Popen:
            started.append(real_popen(*args, **kwargs))
            return started[-1]

        def end_all() -> None:
            for proc in started:
                real_kill(proc)
                proc.wait(5)

        self.addCleanup(end_all)
        for runtime in (None, self.base / "runtime"):
            with self.subTest(runtime=bool(runtime)):
                if runtime:
                    runtime.mkdir()
                    os.environ["XDG_RUNTIME_DIR"] = str(runtime)
                before = len(started)
                with (
                    mock.patch("orch.machine.subprocess.Popen", side_effect=popen),
                    mock.patch.object(real_popen, "kill", lambda _self: None),
                    mock.patch.object(machine, "_DRIVE_PROBE", HANG),
                    mock.patch.object(machine, "CHILD_LIMIT_SEC", 0.2),
                ):
                    for minute in range(3):
                        doc, _ = build_report(now=NOON + 60 * minute)
                        self.assertEqual(doc["drives"], [{"name": "data"}])
                self.assertEqual(len(started) - before, 1)
                end_all()
                self.assertIn("freePct", take_reading(now=NOON).doc["drives"][0])  # gone, so asked again

    def test_a_probe_left_behind_by_an_earlier_run_is_found(self) -> None:
        self.write_proc()
        self.one_drive()
        # Another process takes the first reading and ends, as under systemd with KillMode=process.
        script = (
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            "from orch import machine\n"
            "subprocess.Popen.kill = lambda self: None\n"
            "machine._DRIVE_PROBE, machine.CHILD_LIMIT_SEC = sys.argv[1], 0.2\n"
            "machine.build_report(src=machine.Sources('linux', *map(Path, sys.argv[2:])))\n"
        )
        roots = [str(p) for p in (self.src.proc, self.src.sys, self.src.share)]
        subprocess.run(
            [sys.executable, "-B", "-c", script, HANG, *roots],
            cwd=Path(machine.__file__).resolve().parent.parent,
            check=True,
            timeout=20,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        kind = f"drive {self.data}"
        pid = int(machine._stuck_record(kind).read_text().split()[0])
        try:
            with mock.patch("orch.machine.subprocess.Popen", side_effect=AssertionError("started twice")):
                self.assertEqual(take_reading(now=NOON).unanswered, ["data"])
        finally:
            os.kill(pid, signal.SIGKILL)
        give_up = time.monotonic() + 5
        while machine._process_identity(pid) and time.monotonic() < give_up:
            time.sleep(0.02)
        self.assertIn("freePct", take_reading(now=NOON).doc["drives"][0])

    def test_systemd_does_not_wait_for_a_probe_left_behind(self) -> None:
        unit = Path(__file__).resolve().parent.parent / "systemd" / "orch-machine.service"
        self.assertIn("KillMode=process", unit.read_text(encoding="utf-8").splitlines())

    def test_a_later_process_with_the_same_number_does_not_block_a_probe(self) -> None:
        record = machine._stuck_record("tool")
        put(record, f"{os.getpid()} another-boot 1")
        self.assertFalse(machine._still_stuck("tool"))
        self.assertFalse(record.exists())
        machine._remember_stuck("tool", os.getpid())
        self.assertTrue(machine._still_stuck("tool"))
        self.assertFalse(machine._still_stuck("other tool"))

    def test_missing_program_is_no_error(self) -> None:
        self.assertIsNone(machine._Child([str(self.base / "no-such-tool")], "tool").output(time.monotonic() + 1))

    def test_unsupported_platform_is_reported_plainly(self) -> None:
        with mock.patch.object(machine, "SOURCES", Sources("sunos5")):
            code, _, err = run_cli("machine")
        self.assertEqual(code, 1)
        self.assertIn("Linux and macOS", err)


class TestMacReading(MachineTestCase):
    SYSCTL = "hw.memsize: 17179869184\nvm.loadavg: { 2.10 1.90 1.80 }\nkern.boottime: { sec = 1000, usec = 5 } Thu Jan 1\n"
    VM_STAT = (
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
        "Pages free:                               10000.\n"
        "Pages wired down:                         64000.\n"
        "Pages purgeable:                          16000.\n"
        '"Translation faults":                 123456789.\n'
        "Anonymous pages:                         144000.\n"
        "Pages occupied by compressor:             64000.\n"
    )
    IOSTAT = "      cpu    load average\n us sy id   1m   5m   15m\n  1  1 98  2.1 1.9 1.8\n 20 10 70  2.1 1.9 1.8\n"

    def test_reading_from_mac_tools(self) -> None:
        texts = {"sysctl": self.SYSCTL, "vm_stat": self.VM_STAT, "iostat": self.IOSTAT}
        fake = lambda name, *_: mock.Mock(output=lambda _deadline: texts[name])  # noqa: E731
        self.one_drive()
        with mock.patch.object(machine, "_tool", side_effect=fake):
            doc = current_reading(Sources("darwin"), now=5000)
        self.assertEqual((doc["os"], doc["uptimeSec"], doc["load1"], doc["cpuPct"]), ("macos", 4000, 2.1, 30.0))
        self.assertEqual(doc["memory"], {"usedMb": 4000, "totalMb": 16384})
        self.assertNotIn("gpus", doc)
        self.assertEqual(set(doc["drives"][0]), {"name", "freePct", "freeGb"})  # no write counter on macOS

    def test_missing_mac_tools(self) -> None:
        doc = take_reading(Sources("darwin"), now=5000).doc
        self.assertEqual(set(doc), {"id", "machine", "at", "os", "drives"})


class TestDrives(MachineTestCase):
    def test_default_is_home_and_root_only_when_it_is_another_filesystem(self) -> None:
        def probe(root_minor: int):
            def child(argv: list[str], _kind: str) -> mock.Mock:
                minor = root_minor if argv[-1] == "/" else 1
                return mock.Mock(output=lambda _d: json.dumps([argv[-1], 8, minor, 4096, 1000, 500, 450]))

            return child

        for root_minor, names in ((1, ["home"]), (2, ["home", "root"])):
            with mock.patch.object(machine, "_Child", side_effect=probe(root_minor)):
                doc = take_reading(now=NOON).doc
            self.assertEqual([d["name"] for d in doc["drives"]], names)
        self.assertEqual(doc["drives"][0]["freePct"], 47.4)  # 450 of 950, as df counts it

    def test_free_false_lists_the_drive_without_touching_it(self) -> None:
        self.write_proc()
        self.one_drive(role="archive", write_cap_gb=5, free=False)
        with mock.patch.object(machine, "_Child", side_effect=AssertionError("touched")):
            doc, _ = build_report(now=NOON)
        self.assertEqual(doc["drives"], [{"name": "data", "role": "archive", "writeCapGb": 5}])

    def test_made_up_device_numbers_are_resolved_through_the_mount_table(self) -> None:
        put(self.src.proc / "diskstats", " 8 2 sda2 1 0 0 0 9 0 10 0 0 0 0\n 8 3 sda3 1 0 0 0 9 0 20 0 0 0 0\n")
        put(
            self.src.proc / "self" / "mountinfo",
            "1 0 0:30 /@ / rw shared:1 - btrfs /dev/sda2 rw\n"
            "2 1 0:31 / /srv/my\\040data rw - btrfs /dev/sda3 rw\n"
            "3 1 0:32 / /net rw - nfs files.example.com:/x rw\n",
        )
        device = lambda path: machine._block_device(self.src, path, (0, 99))  # noqa: E731
        self.assertEqual(device("/srv/my data/x"), "sda3")
        self.assertEqual(device("/srv/my database"), "sda2")
        self.assertIsNone(device("/net/x"))

    def test_bad_drive_settings_are_refused(self) -> None:
        good = {"name": "data", "path": "/srv/data"}
        bad = {
            "not a list": {"name": "data"},
            "not an object": ["/srv/data"],
            "no name": [{"path": "/srv/data"}],
            "empty path": [{"name": "data", "path": " "}],
            "relative path": [{"name": "data", "path": "srv/data"}],
            "unset variable": [{"name": "data", "path": "$ORCH_NO_SUCH_VARIABLE/data"}],
            "misspelled key": [{**good, "fre": False}],
            "same name twice": [good, good],
            "role type": [{**good, "role": 3}],
            "free type": [{**good, "free": "no"}],
            "cap type": [{**good, "write_cap_gb": "40"}],
            "cap boolean": [{**good, "write_cap_gb": True}],
            "cap zero": [{**good, "write_cap_gb": 0}],
            "cap not finite": [{**good, "write_cap_gb": float("inf")}],
        }
        for label, drives in bad.items():
            with self.subTest(label):
                self.write_config({"drives": drives})
                with self.assertRaises(ConfigError):
                    load_config()
        code, _, err = run_cli("report-machine", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("write_cap_gb", err)
        self.write_config({"drives": [good, {"name": "home", "path": "~", "role": "home", "write_cap_gb": 1.5, "free": False}]})
        self.assertEqual(len(load_config()["drives"]), 2)


class TestWrittenToday(MachineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.one_drive()

    def test_counts_the_partition_from_the_first_reading(self) -> None:
        self.write_proc(sectors=5 * GIB_SECTORS)
        self.assertEqual(self.written(NOON), 0.0)
        self.write_proc(sectors=7 * GIB_SECTORS)
        self.assertEqual(self.written(NOON + 60), 2.0)

    def test_starts_again_after_local_midnight(self) -> None:
        try:
            with mock.patch.dict(os.environ, {"TZ": "XYZ8"}):  # eight hours behind UTC
                time.tzset()
                midnight = time.mktime((2026, 3, 11, 0, 0, 0, 0, 0, -1))
                self.assertEqual(midnight % 86400, 8 * 3600)
                self.write_proc(sectors=GIB_SECTORS)
                self.written(midnight - 9 * 3600)
                self.write_proc(sectors=3 * GIB_SECTORS)
                self.assertEqual(self.written(midnight - 1), 2.0)  # UTC midnight in between does not count
                self.write_proc(sectors=4 * GIB_SECTORS)
                self.assertEqual(self.written(midnight), 0.0)
                self.write_proc(sectors=5 * GIB_SECTORS)
                self.assertEqual(self.written(midnight + 60), 1.0)
        finally:
            time.tzset()

    def test_reboot_keeps_the_total_even_when_the_new_counter_is_already_higher(self) -> None:
        self.write_proc(sectors=1 * GIB_SECTORS)
        self.written(NOON)
        self.write_proc(sectors=2 * GIB_SECTORS)
        self.assertEqual(self.written(NOON + 60), 1.0)
        self.write_proc(sectors=3 * GIB_SECTORS, boot="boot-2", device="sdb2")  # disks may be renamed too
        self.assertEqual(self.written(NOON + 120), 4.0)

    def test_counter_that_starts_again_without_a_reboot(self) -> None:
        self.write_proc(sectors=10 * GIB_SECTORS)
        self.written(NOON)
        self.write_proc(sectors=12 * GIB_SECTORS)
        self.written(NOON + 60)
        self.write_proc(sectors=1 * GIB_SECTORS)
        self.assertEqual(self.written(NOON + 120), 3.0)

    def test_another_disk_or_path_does_not_add_its_old_writes(self) -> None:
        self.write_proc(sectors=10 * GIB_SECTORS)
        self.written(NOON)
        self.write_proc(sectors=900 * GIB_SECTORS, device="sdc1")
        self.assertEqual(self.written(NOON + 60), 0.0)
        self.write_proc(sectors=901 * GIB_SECTORS, device="sdc1")
        self.assertEqual(self.written(NOON + 120), 1.0)
        other = self.base / "other"
        other.mkdir()
        self.write_config({"drives": [{"name": "data", "path": str(other)}]})
        self.assertEqual(self.written(NOON + 180), 0.0)

    def test_an_unreadable_moment_does_not_lose_the_count(self) -> None:
        self.write_proc(sectors=1 * GIB_SECTORS)
        self.written(NOON)
        self.data.rmdir()
        self.assertIsNone(self.written(NOON + 60))
        self.data.mkdir()
        self.write_proc(sectors=4 * GIB_SECTORS)
        self.assertEqual(self.written(NOON + 120), 3.0)

    def test_the_day_survives_a_clock_that_jumps_and_comes_back(self) -> None:
        day, hour = 86400, 3600
        jumps = {
            "a year ahead": [365 * day],
            "one day ahead": [day],
            "one day back": [-day],
            "a dead clock battery": [60 - NOON, 120 - NOON],
            "some hours back on the same day": [-6 * hour, -6 * hour + 60],
        }
        for label, wrong in jumps.items():
            with self.subTest(label):
                state_path().unlink(missing_ok=True)
                self.write_proc(sectors=1 * GIB_SECTORS)
                self.written(NOON)
                self.write_proc(sectors=3 * GIB_SECTORS)
                self.assertEqual(self.written(NOON + 60), 2.0)
                for jump in wrong:
                    self.written(NOON + jump)
                self.write_proc(sectors=4 * GIB_SECTORS)
                self.assertEqual(self.written(NOON + 180), 3.0)

    def test_a_start_made_by_a_clock_that_ran_ahead_is_replaced_when_the_day_comes(self) -> None:
        self.write_proc(sectors=1 * GIB_SECTORS)
        self.written(NOON)
        self.written(NOON + 86400)  # one day ahead for a moment
        self.write_proc(sectors=6 * GIB_SECTORS)
        self.assertEqual(self.written(NOON + 60), 5.0)
        self.assertEqual(self.written(NOON + 86400 - 3600), 0.0)
        self.write_proc(sectors=7 * GIB_SECTORS)
        self.assertEqual(self.written(NOON + 86400 + 3600), 1.0)

    def test_starts_of_other_days_are_bounded(self) -> None:
        self.write_proc()
        for i in range(30):
            self.written(NOON + 86400 * i)
        [entry] = json.loads(state_path().read_text())["written"].values()
        self.assertEqual(len(entry["starts"]), machine.KEPT_DAY_STARTS)

    def test_a_dry_run_without_a_stored_start_leaves_the_figure_out(self) -> None:
        self.write_proc()
        doc, _ = build_report(now=NOON, keep=False)
        self.assertNotIn("writtenTodayGb", doc["drives"][0])

    def test_printing_uses_the_count_but_never_moves_it(self) -> None:
        self.write_proc(sectors=1 * GIB_SECTORS)
        self.assertNotIn("writtenTodayGb", current_reading(now=NOON)["drives"][0])  # nothing to count from yet
        self.assertFalse(self.orch_home.exists())
        self.written(NOON)
        kept = state_path().read_bytes()
        self.write_proc(sectors=2 * GIB_SECTORS)
        self.assertEqual(current_reading(now=NOON + 60)["drives"][0]["writtenTodayGb"], 1.0)
        doc, _ = build_report(now=NOON + 60, keep=False)
        self.assertEqual(doc["drives"][0]["writtenTodayGb"], 1.0)
        self.assertEqual(len(doc["recent"]), 2)
        self.assertEqual(state_path().read_bytes(), kept)


class TestState(MachineTestCase):
    def test_keeps_the_last_fifteen_oldest_first_in_a_private_file(self) -> None:
        self.write_proc()
        for i in range(RECENT_LIMIT + 5):
            doc, _ = build_report(now=NOON + 60 * i)
        self.assertEqual(len(doc["recent"]), RECENT_LIMIT)
        times = [row["at"] for row in doc["recent"]]
        self.assertEqual(times, sorted(times))
        self.assertEqual(times[-1], doc["at"])
        self.assertEqual(state_path().stat().st_mode & 0o777, 0o600)
        self.assertLess(state_path().stat().st_size, 8192)
        self.assertEqual(sorted(p.name for p in self.orch_home.iterdir()), ["locks", "machine.json"])

    def test_rows_from_the_future_do_not_push_out_new_ones(self) -> None:
        self.write_proc()
        for i in range(RECENT_LIMIT):
            build_report(now=NOON + 365 * 86400 + 60 * i)
        for i in range(3):
            doc, _ = build_report(now=NOON + 60 * i)
        self.assertEqual(len(doc["recent"]), 3)
        self.assertEqual(doc["recent"][-1]["at"], doc["at"])

    def test_one_reading_from_a_clock_that_runs_behind_keeps_the_history(self) -> None:
        self.write_proc()
        for i in range(RECENT_LIMIT):
            doc, _ = build_report(now=NOON + 60 * i)
        times = [row["at"] for row in doc["recent"]]
        behind, _ = build_report(now=NOON - 3600)
        self.assertEqual([row["at"] for row in behind["recent"]], [behind["at"]])  # still ends with this reading
        doc, _ = build_report(now=NOON + 60 * RECENT_LIMIT)
        self.assertEqual([row["at"] for row in doc["recent"]], [*times[1:], doc["at"]])

        build_report(now=NOON - 3600)
        build_report(now=NOON - 3540)  # twice in a row: this clock is the right one
        doc, _ = build_report(now=NOON + 60 * RECENT_LIMIT + 60)
        self.assertEqual(len(doc["recent"]), 3)

    def test_first_command_on_a_fresh_install_keeps_the_store_private(self) -> None:
        self.write_proc()
        modes = {}
        steps = {
            "report": lambda: build_report(now=NOON),
            "save": lambda: machine._save_state({}),
            "stuck probe": lambda: machine._remember_stuck("tool", os.getpid()),
        }
        old = os.umask(0o022)
        try:
            for label, step in steps.items():
                os.environ["ORCH_HOME"] = str(self.base / label)
                step()
                modes[label] = {p.stat().st_mode & 0o777 for p in (self.base / label, *(self.base / label).glob("locks"))}
        finally:
            os.umask(old)
        self.assertEqual(modes, dict.fromkeys(steps, {0o700}))

    def test_damaged_state_is_dropped(self) -> None:
        self.write_proc()
        damaged = (
            "{not json",
            "[]",
            json.dumps({"recent": 5, "written": []}),
            json.dumps({"recent": [1, {"at": 2}], "written": {"home": {"day": "x", "last": "1", "sectors": -1}}}),
            json.dumps({"recent": [], "ahead": 3, "cards": {"x": 1, "0000:01:00.0": {"name": 5}}}),
            json.dumps({"recent": [{"at": "zzz"}], "written": {"home": {"last": 1, "total": 10**400, "starts": {}}}}),
            "[" * 200_000,
            " " * (machine.MAX_STATE_BYTES + 1),
        )
        for text in damaged:
            with self.subTest(text[:20]):
                put(state_path(), text)
                doc, warning = build_report(now=NOON)
                self.assertIsNone(warning)
                self.assertEqual(len(doc["recent"]), 1)

    def test_a_busy_or_unwritable_state_is_a_warning_and_the_document_is_still_built(self) -> None:
        self.write_proc()
        self.one_drive()
        lock = self.orch_home / "locks" / "machine.lock"
        put(lock, "")
        with lock.open("a") as fh, mock.patch.object(machine, "LOCK_WAIT_SEC", 0.1):
            fcntl.flock(fh, fcntl.LOCK_EX)
            doc, warning = build_report(now=NOON)
        self.assertIn("another reading", warning or "")
        self.assertEqual(len(doc["recent"]), 1)
        self.assertFalse(state_path().exists())
        self.assertNotIn("writtenTodayGb", doc["drives"][0])  # no stored start: unknown, not 0

        full_disk = mock.patch("orch.machine.os.replace", side_effect=OSError(28, "No space left on device"))
        with full_disk:
            for sectors in (1000, 2000 + GIB_SECTORS):
                self.write_proc(sectors=sectors)
                doc, warning = build_report(now=NOON)
                self.assertNotIn("writtenTodayGb", doc["drives"][0])
        self.assertIn("No space left", warning or "")
        self.assertIn("memory", doc)
        self.assertEqual([p.name for p in self.orch_home.iterdir()], ["locks"])  # no temporary file left behind

        self.write_proc(sectors=1 * GIB_SECTORS)
        self.assertEqual(build_report(now=NOON)[0]["drives"][0]["writtenTodayGb"], 0.0)
        self.write_proc(sectors=3 * GIB_SECTORS)
        with full_disk:  # with a stored start the figure stays right
            self.assertEqual(build_report(now=NOON + 60)[0]["drives"][0]["writtenTodayGb"], 2.0)


class _Receiver(BaseHTTPRequestHandler):
    hits: list[tuple[str, str | None, list]] = []
    status = 200
    delay = 0.0

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).hits.append((self.path, self.headers.get("Authorization"), body))
        time.sleep(self.delay)
        with contextlib.suppress(OSError):  # the client may have given up already
            self.send_response(self.status)
            self.end_headers()
            self.wfile.write(b'{"written": 1}')

    def log_message(self, *args: object) -> None:
        pass


class TestCommands(MachineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_proc()
        _Receiver.hits, _Receiver.status, _Receiver.delay = [], 200, 0.0

    def serve(self) -> None:
        srv = HTTPServer(("127.0.0.1", 0), _Receiver)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        os.environ["ORCH_STATUS_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"
        os.environ["ORCH_STATUS_TOKEN"] = "t0ken"

    def test_report_sends_one_document(self) -> None:
        self.serve()
        code, out, err = run_cli("report-machine", "--interval", "300")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "dev-workstation: machine-readings=1\n")
        [(path, auth, docs)] = _Receiver.hits
        self.assertEqual((path, auth), ("/api/status/machine-readings/_batch", "Bearer t0ken"))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["id"], "dev-workstation")
        self.assertEqual(docs[0]["reporter"]["intervalSec"], 300)
        run_cli("report-machine")
        self.assertGreaterEqual(len(_Receiver.hits[1][2][0]["recent"]), 1)

    def test_a_failed_or_slow_send_exits_1_and_keeps_the_reading(self) -> None:
        self.serve()
        _Receiver.status = 503
        code, _, err = run_cli("report-machine")
        self.assertEqual(code, 1)
        self.assertIn("webhook request failed", err)
        self.assertTrue(state_path().exists())
        _Receiver.status, _Receiver.delay = 200, 1.0
        with mock.patch("orch.cli.SEND_TIMEOUT_SEC", 0.1):
            code, _, err = run_cli("report-machine")
        self.assertEqual(code, 1)
        self.assertIn("timed out", err)

    def test_without_a_webhook_it_answers_like_sync_usage(self) -> None:
        self.assertEqual(run_cli("report-machine"), run_cli("sync-usage", "--no-limits"))
        code, out, err = run_cli("report-machine")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("No status webhook is configured", err)
        self.assertFalse(state_path().exists())

    def test_dry_run_and_machine_send_and_write_nothing(self) -> None:
        self.serve()
        code, out, _ = run_cli("report-machine", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("recent", json.loads(out))
        code, out, _ = run_cli("machine", "--json")
        self.assertEqual(code, 0)
        self.assertFalse({"recent", "reporter"} & json.loads(out).keys())
        code, out, _ = run_cli("machine")
        self.assertEqual(code, 0)
        self.assertIn("memory   4000 of 16000 MB used", out)
        self.assertEqual(_Receiver.hits, [])
        self.assertFalse(self.orch_home.exists())

    def test_interval_must_be_positive(self) -> None:
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
            cli_main(["report-machine", "--interval", "0"])
        self.assertEqual(caught.exception.code, 2)

    def test_doctor_has_one_line_about_readings(self) -> None:
        def line() -> dict[str, str]:
            [found] = [c for c in run_checks(store_root=self.orch_home) if c["name"] == "machine"]
            return found

        with mock.patch.object(machine, "_cpu_ticks", side_effect=[(1, 10), (2, 20)]):
            self.assertEqual(line()["status"], "ok")
        (self.src.proc / "meminfo").unlink()
        self.write_config({"drives": [{"name": "data", "path": str(self.base / "missing")}]})
        found = line()
        self.assertEqual(found["status"], "warn")
        self.assertIn("not readable: cpu, memory, drive data", found["detail"])
        self.write_config({"drives": "x"})
        self.assertIn("config.json", line()["detail"])


if __name__ == "__main__":
    unittest.main()
