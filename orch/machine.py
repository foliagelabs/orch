"""One reading of this machine: processor, memory, graphics cards, and drives.

``orch machine`` prints a reading and changes nothing. ``orch report-machine`` also keeps a
short history in ``<ORCH_HOME>/machine.json`` and sends one document to the optional status
webhook (collection ``machine-readings``, see the README "Webhook protocol" section).

Rules that hold for every value:

* what cannot be read is left out, never sent as 0;
* a used amount is never above its total;
* every external tool, and every look at a drive, runs in a child process with a time
  limit, so a missing tool or a drive that does not answer cannot hang a reading;
* paths, device names, and serial numbers are never part of the document.

Units: ``*Mb`` is MiB (as ``free -m``) and ``*Gb`` is GiB (as ``df -h``).
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

from . import __version__
from .config import data_dir, expand_path, load_config
from .usage_sync import default_machine, sanitize_doc_id

COLLECTION = "machine-readings"
DEFAULT_INTERVAL_SEC = 60
RECENT_LIMIT = 15
CPU_SAMPLE_SEC = 0.4
CHILD_LIMIT_SEC = 1.5
SEND_TIMEOUT_SEC = 2.0
LOCK_WAIT_SEC = 1.0
MAX_STATE_BYTES = 256 * 1024
KEPT_DAY_STARTS = 8
KEPT_CARDS = 16
MIB = 1024**2
GIB = 1024**3
SECTOR_BYTES = 512  # /proc/diskstats always counts 512-byte sectors, whatever the device uses

_AMD_VENDOR = "0x1002"
_NVIDIA_VENDOR = "0x10de"
_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_RECENT_FIELDS = ("gpuTemperatureC", "vramUsedMb", "cpuPct", "memoryUsedMb")
_DRIVE_FIELDS = ("name", "role", "freePct", "freeGb", "writtenTodayGb", "writeCapGb")
_NVIDIA_QUERY = "--query-gpu=pci.bus_id,name,memory.total,memory.used,temperature.gpu,utilization.gpu"
_DARWIN_SYSCTLS = ("hw.memsize", "vm.loadavg", "kern.boottime")

# Runs in a child process: a stat on a dead network mount or a failing disk can block forever.
_DRIVE_PROBE = (
    "import json,os,sys\n"
    "p=os.path.realpath(sys.argv[1])\n"
    "d=os.stat(p).st_dev\n"
    "s=os.statvfs(p)\n"
    "print(json.dumps([p,os.major(d),os.minor(d),s.f_frsize,s.f_blocks,s.f_bfree,s.f_bavail]))\n"
)


@dataclass(frozen=True)
class Sources:
    """Where readings come from (tests point these at temporary folders)."""

    platform: str = sys.platform
    proc: Path = Path("/proc")
    sys: Path = Path("/sys")
    share: Path = Path("/usr/share")

    @property
    def os_name(self) -> str:
        if self.platform.startswith("linux"):
            return "linux"
        if self.platform == "darwin":
            return "macos"
        raise RuntimeError(f"machine readings support Linux and macOS, not {self.platform}")


SOURCES = Sources()


# --- small readers -------------------------------------------------------------------


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _number(raw: Any) -> float | None:
    """A finite number, or None for anything else ("[N/A]", "", None)."""
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _count(path: Path) -> int | None:
    value = _number(_text(path))
    return int(value) if value is not None and value >= 0 else None


def _percent(value: float | None) -> float | None:
    return None if value is None else round(min(100.0, max(0.0, value)), 1)


def _temperature(value: float | None) -> float | None:
    """Drop impossible values: a sensor that does not answer often reads 0."""
    return round(value, 1) if value is not None and 0 < value < 200 else None


def _known(**values: Any) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def _used_of_total(used: float | None, total: float | None) -> tuple[int | None, int | None]:
    """Whole MiB for (used, total) given in bytes, with used capped at total."""
    whole = int(total // MIB) if total is not None and total > 0 else None
    part = int(used // MIB) if used is not None and used >= 0 else None
    return (min(part, whole) if part is not None and whole is not None else part), whole


def _process_identity(pid: int) -> str | None:
    """Something that tells ``pid`` from a later process with the same number; None once it is gone."""
    if sys.platform.startswith("linux"):
        # The name in parentheses may hold spaces; the state and the start time come after it.
        fields = (_text(Path(f"/proc/{pid}/stat")) or "").rpartition(")")[2].split()
        if len(fields) < 20 or fields[0] in ("Z", "X"):
            return None
        return f"{_text(Path('/proc/sys/kernel/random/boot_id'))} {fields[19]}"
    try:
        done = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    state, _, started = done.stdout.strip().partition(" ")
    return started.strip() or None if not state.startswith("Z") else None


def _stuck_record(kind: str) -> Path:
    """Where a probe that could not be killed is remembered.

    The per-user runtime folder is preferred: it is in memory, so it still works when the
    disk that got the probe stuck is full or read-only.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    folder = Path(runtime) / "orch" if os.path.isabs(runtime) and os.path.isdir(runtime) else data_dir() / "locks"
    return folder / f"stuck-{hashlib.sha256(kind.encode('utf-8', 'surrogateescape')).hexdigest()[:16]}"


def _still_stuck(kind: str) -> bool:
    """True while an earlier probe of this kind lives on; forgets it once it is gone."""
    record = _stuck_record(kind)
    pid, _, identity = (_text(record) or "").partition(" ")
    if pid.isdecimal() and len(pid) < 12 and identity and _process_identity(int(pid)) == identity:
        return True
    with suppress(OSError):
        record.unlink()
    return False


def _remember_stuck(kind: str, pid: int) -> None:
    identity = _process_identity(pid)
    if identity is None:
        return
    record = _stuck_record(kind)
    with suppress(OSError):
        if record.parent.parent == data_dir():
            _private_home()
        record.parent.mkdir(exist_ok=True, mode=0o700)
        record.write_text(f"{pid} {identity}", encoding="utf-8")


class _Child:
    """A child process that is given up on, not waited for, once its time is over.

    One that even a kill does not end is remembered by its ``kind``, and no other of that
    kind is started while it lives: otherwise a dead drive would collect one every minute.
    """

    def __init__(self, argv: list[str], kind: str) -> None:
        self._kind = kind
        self._proc: subprocess.Popen[str] | None = None
        if _still_stuck(kind):
            return
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                errors="replace",
                env={**os.environ, "LC_ALL": "C"},
            )
        except OSError:
            pass

    def output(self, deadline: float) -> str | None:
        """Everything it printed, or None when it is missing, failed, or took too long."""
        if self._proc is None:
            return None
        try:
            out, _ = self._proc.communicate(timeout=max(0.05, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self._proc.kill()
            try:
                self._proc.communicate(timeout=0.2)
            except subprocess.TimeoutExpired:  # stuck in the kernel: even kill has to wait
                if self._proc.stdout:
                    self._proc.stdout.close()
                _remember_stuck(self._kind, self._proc.pid)
            return None
        return out if self._proc.returncode == 0 else None


def _tool(name: str, *args: str) -> _Child | None:
    found = shutil.which(name)
    return _Child([found, *args], name) if found else None


# --- Linux ---------------------------------------------------------------------------


def _cpu_ticks(src: Sources) -> tuple[int, int] | None:
    """(busy, total) ticks since boot from the first line of /proc/stat."""
    line = (_text(src.proc / "stat") or "").partition("\n")[0].split()
    if len(line) < 5 or line[0] != "cpu":
        return None
    try:
        # user nice system idle iowait irq softirq steal; guest time is already part of user.
        ticks = [int(x) for x in line[1:9]]
    except ValueError:
        return None
    total = sum(ticks)
    return total - sum(ticks[3:5]), total


def _cpu_percent(before: tuple[int, int] | None, after: tuple[int, int] | None) -> float | None:
    if before is None or after is None or after[1] <= before[1]:
        return None
    return _percent(100.0 * (after[0] - before[0]) / (after[1] - before[1]))


def _linux_memory(src: Sources) -> dict[str, int]:
    kib: dict[str, int] = {}
    for line in (_text(src.proc / "meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        words = rest.split()
        if words and words[0].isdigit():
            kib[key] = int(words[0])
    total, available = kib.get("MemTotal"), kib.get("MemAvailable")
    used_bytes = max(0, total - available) * 1024 if total is not None and available is not None else None
    used, whole = _used_of_total(used_bytes, total * 1024 if total is not None else None)
    return _known(usedMb=used, totalMb=whole)


@dataclass(frozen=True)
class _Card:
    """One graphics card. Its address is kept on this machine and never sent."""

    address: str | None
    gpu: dict[str, Any]
    answered: bool = True  # False: asleep or silent, so the name is only a guess from the PCI id


def _pci_address(raw: str) -> str | None:
    """``0000:01:00.0`` as /sys writes it; nvidia-smi writes ``00000000:01:00.0``, in upper case."""
    match = re.fullmatch(r"([0-9a-f]{4,8}):([0-9a-f]{2}:[0-9a-f]{2}\.[0-7])", raw.strip().lower())
    return f"{int(match.group(1), 16):04x}:{match.group(2)}" if match else None


def _asleep(device: Path) -> bool:
    """Whether the card is powered down. Asking it for anything more could wake it up."""
    return _text(device / "power" / "runtime_status") in ("suspended", "suspending")


def _pci_name(vendor: str, chip: str, src: Sources) -> str | None:
    """The name in the system's PCI id list."""
    for folder in ("hwdata", "misc"):
        in_vendor = False
        for line in (_text(src.share / folder / "pci.ids") or "").splitlines():
            if line[:1] not in ("\t", "#", ""):
                in_vendor = line.startswith(vendor.removeprefix("0x"))
            elif in_vendor and chip and line.startswith(f"\t{chip} "):
                return line.split(None, 1)[1].strip()[:80]
    return None


def _amd_name(device: Path, src: Sources) -> str:
    """Marketing name from the card itself, else libdrm's or the PCI id list, else a plain name."""
    own = _text(device / "product_name")
    if own:
        return own[:80]
    chip = (_text(device / "device") or "").removeprefix("0x").lower()
    revision = (_text(device / "revision") or "").removeprefix("0x").lower()
    if chip:
        for line in (_text(src.share / "libdrm" / "amdgpu.ids") or "").splitlines():
            parts = [p.strip() for p in line.split(",", 2)]
            if len(parts) == 3 and parts[0].lower() == chip and parts[1].lower().zfill(2) == revision.zfill(2):
                return parts[2][:80]
    return _pci_name(_AMD_VENDOR, chip, src) or "AMD GPU"


def _amd_temperature(device: Path) -> float | None:
    for hwmon in sorted(device.glob("hwmon/hwmon*")):
        for label in sorted(hwmon.glob("temp*_label")):
            if _text(label) == "edge":
                raw = _number(_text(label.with_name(label.name.replace("_label", "_input"))))
                return _temperature(raw / 1000 if raw is not None else None)
    return None


def _amd_cards(src: Sources) -> list[_Card]:
    found = []
    cards = [p for p in (src.sys / "class" / "drm").glob("card*") if re.fullmatch(r"card\d+", p.name)]
    for card in sorted(cards, key=lambda p: int(p.name[4:])):
        device = card / "device"
        if _text(device / "vendor") != _AMD_VENDOR:
            continue
        asleep = _asleep(device)  # then only its size is read
        used, total = _used_of_total(
            None if asleep else _count(device / "mem_info_vram_used"), _count(device / "mem_info_vram_total")
        )
        gpu = _known(
            name=_amd_name(device, src),
            vramTotalMb=total,
            vramUsedMb=used,
            temperatureC=None if asleep else _amd_temperature(device),
            busyPct=None if asleep else _percent(_count(device / "gpu_busy_percent")),
        )
        found.append(_Card(_pci_address(device.resolve().name), gpu))
    return found


def _ask_nvidia(src: Sources) -> tuple[_Child | None, list[_Card]]:
    """(query for the cards that are awake, every card in /sys by name only).

    Choosing cards by PCI address matters: with an index nvidia-smi may open every card.
    """
    if not shutil.which("nvidia-smi"):
        return None, []
    present: list[_Card] = []
    awake: list[str] = []
    for device in sorted((src.sys / "bus" / "pci" / "devices").glob("*")):
        if _text(device / "vendor") != _NVIDIA_VENDOR or not (_text(device / "class") or "").startswith("0x03"):
            continue  # 0x03 is the display class; the card's sound device is listed separately
        chip = (_text(device / "device") or "").removeprefix("0x").lower()
        name = _pci_name(_NVIDIA_VENDOR, chip, src) or "NVIDIA GPU"
        present.append(_Card(_pci_address(device.name), {"name": name}, answered=False))
        if not _asleep(device):
            awake.append(device.name)
    if present and not awake:
        return None, present
    only = ["-i", ",".join(awake)] if len(awake) < len(present) else []
    return _tool("nvidia-smi", _NVIDIA_QUERY, "--format=csv,noheader,nounits", *only), present


def _nvidia_cards(text: str | None, present: list[_Card]) -> list[_Card]:
    """Every card once, in a fixed order: with its values if it answered, else by name."""
    answers = []
    for row in csv.reader((text or "").splitlines(), skipinitialspace=True):
        if len(row) != 6:
            continue
        total, used, temperature, busy = (_number(cell) for cell in row[2:])
        used_mb, total_mb = _used_of_total(
            used * MIB if used is not None else None, total * MIB if total is not None else None
        )
        gpu = _known(
            name=row[1].strip()[:80] or "NVIDIA GPU",
            vramTotalMb=total_mb,
            vramUsedMb=used_mb,
            temperatureC=_temperature(temperature),
            busyPct=_percent(busy),
        )
        answers.append(_Card(_pci_address(row[0]), gpu))
    by_address = {card.address: card for card in answers}
    listed = {card.address for card in present}
    return [by_address.get(card.address, card) for card in present] + [c for c in answers if c.address not in listed]


# --- macOS ---------------------------------------------------------------------------


def _darwin_sysctl(text: str | None, now: float) -> dict[str, Any]:
    values = {}
    for line in (text or "").splitlines():
        key, sep, rest = line.partition(":")
        if sep:
            values[key.strip()] = rest.strip()
    load = re.search(r"[\d.]+", values.get("vm.loadavg", ""))
    boot = re.search(r"\bsec\s*=\s*(\d+)", values.get("kern.boottime", ""))
    uptime = now - int(boot.group(1)) if boot else -1
    return _known(
        memsize=_number(values.get("hw.memsize")),
        load1=_number(load.group(0)) if load else None,
        uptimeSec=int(uptime) if uptime >= 0 else None,
    )


def _darwin_memory(vm_stat: str | None, total: float | None) -> dict[str, int]:
    """App memory + wired + compressed, which is how Activity Monitor counts used memory."""
    text = vm_stat or ""
    size = re.search(r"page size of (\d+) bytes", text)
    pages = {key.strip(' "'): int(n) for key, n in re.findall(r"^(.+?):\s+(\d+)\.?\s*$", text, re.MULTILINE)}
    used = None
    try:
        count = (
            max(0, pages["Anonymous pages"] - pages["Pages purgeable"])
            + pages["Pages wired down"]
            + pages["Pages occupied by compressor"]
        )
        used = count * int(size.group(1)) if size else None
    except KeyError:
        pass
    used_mb, total_mb = _used_of_total(used, total)
    return _known(usedMb=used_mb, totalMb=total_mb)


def _darwin_cpu(iostat: str | None) -> float | None:
    """Busy share from the last `iostat` row (the first row is an average since boot)."""
    rows = [line.split() for line in (iostat or "").splitlines()]
    header = next((row for row in rows if "us" in row and "id" in row), None)
    samples = [row for row in rows if header and len(row) == len(header) and row != header]
    if header is None or len(samples) < 2:
        return None
    idle = _number(samples[-1][header.index("id")])
    return _percent(100.0 - idle) if idle is not None else None


# --- drives --------------------------------------------------------------------------


@dataclass(frozen=True)
class DriveSpec:
    name: str
    path: str
    role: str | None = None
    write_cap_gb: float | None = None
    free: bool = True


@dataclass(frozen=True)
class _Mount:
    """What the probe learned: sizes in blocks and, on Linux, the block device behind the path."""

    dev: tuple[int, int]
    device: str | None
    block_size: int
    blocks: int
    blocks_free: int
    blocks_available: int


def drive_specs() -> tuple[list[DriveSpec], bool]:
    """(drives, configured): the ``drives`` setting, else the home folder's filesystem and ``/``."""
    configured = load_config().get("drives")
    if configured is None:
        return [DriveSpec("home", str(Path.home()), "home"), DriveSpec("root", "/", "system")], False
    return [
        DriveSpec(d["name"], str(expand_path(d["path"])), d.get("role"), d.get("write_cap_gb"), d.get("free", True))
        for d in configured
    ], True


def _diskstats(src: Sources) -> dict[str, tuple[tuple[int, int], int]]:
    """Device name -> ((major, minor), sectors written since the counter started)."""
    out: dict[str, tuple[tuple[int, int], int]] = {}
    for line in (_text(src.proc / "diskstats") or "").splitlines():
        words = line.split()
        try:
            out[words[2]] = ((int(words[0]), int(words[1])), int(words[9]))
        except (IndexError, ValueError):
            continue
    return out


def _block_device(src: Sources, path: str, dev: tuple[int, int]) -> str | None:
    """The disk or partition that holds ``path``, by its /proc/diskstats name."""
    stats = _diskstats(src)
    for name, (number, _) in stats.items():
        if number == dev:
            return name
    # btrfs reports a made-up device number, so look the mount up by path instead.
    best, source = -1, ""
    for line in (_text(src.proc / "self" / "mountinfo") or "").splitlines():
        left, sep, right = line.partition(" - ")
        fields, tail = left.split(), right.split()
        if not sep or len(fields) < 5 or len(tail) < 2:
            continue
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
        inside = path == mount or path.startswith(mount.rstrip("/") + "/")
        if inside and len(mount) >= best:  # a later mount on the same folder hides the earlier one
            best, source = len(mount), tail[1]
    if not source.startswith("/dev/"):
        return None
    name = os.path.basename(os.path.realpath(source))
    return name if name in stats else None


def _mount(src: Sources, text: str | None) -> _Mount | None:
    try:
        path, major, minor, size, blocks, free, available = json.loads(text or "")
    except (TypeError, ValueError):
        return None
    dev = (major, minor)
    device = _block_device(src, path, dev) if src.os_name == "linux" else None
    return _Mount(dev, device, size, blocks, free, available)


def _drive_document(spec: DriveSpec, mount: _Mount | None) -> dict[str, Any]:
    doc = _known(name=spec.name, role=spec.role, writeCapGb=spec.write_cap_gb)
    if mount and mount.blocks > 0:
        # Same view as `df`: space reserved for the system counts as neither used nor free.
        reachable = mount.blocks - mount.blocks_free + mount.blocks_available
        if reachable > 0:
            doc["freePct"] = _percent(100.0 * mount.blocks_available / reachable)
        doc["freeGb"] = round(mount.blocks_available * mount.block_size / GIB, 1)
    return doc


# --- the reading ---------------------------------------------------------------------


@dataclass
class Reading:
    doc: dict[str, Any]
    devices: dict[str, tuple[str, str]]  # drive name -> (path, block device); never sent
    unanswered: list[str]  # drives that were asked and gave no reading
    cards: list[_Card]  # one for each entry of doc["gpus"], in the same order


def take_reading(src: Sources | None = None, *, now: float | None = None) -> Reading:
    """Read this machine once. Writes nothing and sends nothing."""
    src = src or SOURCES
    now = time.time() if now is None else now
    os_name = src.os_name
    specs, configured = drive_specs()
    machine = default_machine()

    deadline = time.monotonic() + CHILD_LIMIT_SEC
    probes = {
        s.name: _Child([sys.executable, "-I", "-S", "-c", _DRIVE_PROBE, s.path], f"drive {s.path}")
        for s in specs
        if s.free
    }
    if os_name == "linux":
        nvidia, present = _ask_nvidia(src)
        tools = {"nvidia": nvidia}
    else:
        tools = {
            "sysctl": _tool("sysctl", *_DARWIN_SYSCTLS),
            "vm_stat": _tool("vm_stat"),
            "iostat": _tool("iostat", "-n", "0", "-w", "1", "-c", "2"),
        }
    answers = {key: child.output(deadline) if child else None for key, child in tools.items()}
    mounts = {name: _mount(src, child.output(deadline)) for name, child in probes.items()}

    doc: dict[str, Any] = {
        "id": sanitize_doc_id(machine),
        "machine": machine,
        "at": datetime.fromtimestamp(now, timezone.utc).strftime(_AT_FORMAT),
        "os": os_name,
    }
    cards: list[_Card] = []
    if os_name == "linux":
        uptime = _number(((_text(src.proc / "uptime") or "").split() or [None])[0])
        load = _number(((_text(src.proc / "loadavg") or "").split() or [None])[0])
        memory = _linux_memory(src)
        cards = _amd_cards(src) + _nvidia_cards(answers["nvidia"], present)
        # Sampled last, once the child processes are gone, so a reading does not measure itself.
        before = _cpu_ticks(src)
        time.sleep(CPU_SAMPLE_SEC)
        cpu = _cpu_percent(before, _cpu_ticks(src))
    else:
        facts = _darwin_sysctl(answers["sysctl"], now)
        uptime, load = facts.get("uptimeSec"), facts.get("load1")
        memory = _darwin_memory(answers["vm_stat"], facts.get("memsize"))
        cpu = _darwin_cpu(answers["iostat"])
    doc.update(_known(uptimeSec=int(uptime) if uptime is not None else None, cpuPct=cpu, load1=load))
    if memory:
        doc["memory"] = memory
    if cards:
        doc["gpus"] = [card.gpu for card in cards]

    if not configured:
        home, root = mounts["home"], mounts["root"]
        if home and root and (home.dev == root.dev or (home.device and home.device == root.device)):
            specs = specs[:1]
    doc["drives"] = [_drive_document(spec, mounts.get(spec.name)) for spec in specs]
    devices = {s.name: (s.path, m.device) for s in specs if (m := mounts.get(s.name)) and m.device}
    unanswered = [s.name for s in specs if s.free and mounts.get(s.name) is None]
    return Reading(doc, devices, unanswered, cards)


# --- state: recent readings and written-today counters ---------------------------------


def state_path() -> Path:
    return data_dir() / "machine.json"


def _private_home() -> Path:
    """ORCH_HOME, created for the owner only.

    ``mkdir(parents=True, mode=...)`` gives the mode to the last folder alone, so ORCH_HOME
    has to be made on its own before anything inside it.
    """
    root = data_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


@contextmanager
def _state_lock() -> Iterator[None]:
    """Exclusive lock with a time limit (raises TimeoutError, an OSError)."""
    folder = _private_home() / "locks"
    folder.mkdir(exist_ok=True, mode=0o700)
    with (folder / "machine.lock").open("a") as fh:
        give_up = time.monotonic() + LOCK_WAIT_SEC
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    raise TimeoutError("another reading holds the state file") from None
                time.sleep(0.05)
        yield  # closing the file releases the lock


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**64


def _is_time(value: Any) -> bool:
    try:
        return datetime.strptime(value, _AT_FORMAT).strftime(_AT_FORMAT) == value
    except (TypeError, ValueError):
        return False


def _clean_counter(item: Any) -> dict[str, Any] | None:
    """One drive's counter as :func:`_advance` wrote it, or None when it is damaged."""
    if not isinstance(item, dict) or not (_is_count(item.get("last")) and _is_count(item.get("total"))):
        return None
    starts = item.get("starts")
    if not isinstance(starts, dict) or not all(
        isinstance(s, dict) and _is_count(s.get("at")) and _is_count(s.get("total")) and s["total"] <= item["total"]
        for s in starts.values()
    ):
        return None
    clean = {key: item[key] if isinstance(item.get(key), str) else None for key in ("path", "device", "boot")}
    kept = {day: {"at": s["at"], "total": s["total"], "left": s.get("left") is True} for day, s in starts.items()}
    return {**clean, "last": item["last"], "total": item["total"], "starts": kept}


def _clean_rows(rows: Any) -> list[dict[str, Any]]:
    clean = []
    for item in rows if isinstance(rows, list) else ():
        if isinstance(item, dict) and _is_time(item.get("at")):
            values = {
                k: item[k] for k in _RECENT_FIELDS if type(item.get(k)) in (int, float) and _number(item[k]) is not None
            }
            clean.append({"at": item["at"], **values})
    return clean


def _clean_cards(cards: Any) -> dict[str, dict[str, Any]]:
    clean = {}
    for address, item in cards.items() if isinstance(cards, dict) else ():
        if _pci_address(address) == address and isinstance(item, dict):
            name, size = item.get("name"), item.get("vramTotalMb")
            if isinstance(name, str) and 0 < len(name) <= 80:
                clean[address] = _known(name=name, vramTotalMb=size if _is_count(size) else None)
    return clean


def load_state() -> dict[str, Any]:
    """The kept state; anything damaged is dropped, never trusted."""
    path = state_path()
    raw: Any = None
    try:
        if path.stat().st_size <= MAX_STATE_BYTES:
            raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # RecursionError: nested too deeply to parse
        pass
    raw = raw if isinstance(raw, dict) else {}
    counters = raw["written"] if isinstance(raw.get("written"), dict) else {}
    written = {name: clean for name, item in counters.items() if (clean := _clean_counter(item))}
    return {
        "recent": _clean_rows(raw.get("recent")),
        "ahead": _clean_rows(raw.get("ahead")),
        "written": written,
        "cards": _clean_cards(raw.get("cards")),
    }


def _save_state(state: dict[str, Any]) -> None:
    path = state_path()
    fd, tmp = tempfile.mkstemp(dir=_private_home(), prefix=".machine-")  # created with mode 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _advance(prev: dict[str, Any] | None, fresh: dict[str, Any]) -> dict[str, Any]:
    """Move the running total from the previous counter value to the ``fresh`` one.

    The total only ever grows, whatever the date is: a day's figure is the total now minus
    the total at that day's start.
    """
    if not prev or prev["path"] != fresh["path"]:
        return {**fresh, "total": 0, "starts": {}}
    same_device = prev["device"] == fresh["device"]
    if prev["boot"] != fresh["boot"] or (same_device and fresh["last"] < prev["last"]):
        added = fresh["last"]  # the counter started again at 0 after the previous reading
    elif not same_device:
        added = 0  # another disk behind the same path: its earlier writes are unknown
    else:
        added = fresh["last"] - prev["last"]
    return {**fresh, "total": prev["total"] + added, "starts": prev["starts"]}


def _count_written(reading: Reading, state: dict[str, Any], src: Sources, now: float, *, start: bool) -> None:
    """Add ``writtenTodayGb`` to the drives and move the counters in ``state`` forward.

    ``start`` says that ``state`` is about to be stored, so a drive without a start for today
    gets one here. Otherwise its figure is left out: there is nothing to count from.
    """
    counters = _diskstats(src)
    boot = _text(src.proc / "sys" / "kernel" / "random" / "boot_id")
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    # Drives that did not answer keep their entry; drives that are no longer listed lose it.
    listed = {drive["name"] for drive in reading.doc["drives"]}
    written = {name: item for name, item in state["written"].items() if name in listed}
    for drive in reading.doc["drives"]:
        drive.pop("writtenTodayGb", None)  # from an attempt that could not be stored
        path, device = reading.devices.get(drive["name"], ("", ""))
        if device not in counters:
            continue
        fresh = {"path": path, "device": device, "boot": boot, "last": counters[device][1]}
        entry = _advance(written.get(drive["name"]), fresh)
        # Starts of other days are kept, so today's is still there when a clock that jumped
        # comes back. A start made by a clock that ran ahead is replaced once its day really
        # comes: earlier days were read after it, and it still lies ahead of now.
        starts = {d: {**s, "left": s["left"] or d > day} for d, s in entry["starts"].items()}
        today = starts.pop(day, None)
        if today is None or (today["left"] and today["at"] > now):
            if not start:
                continue
            today = {"at": max(0, int(now)), "total": entry["total"], "left": False}
        starts[day] = today  # last, so the days used least recently are the ones that go
        entry["starts"] = dict(list(starts.items())[-KEPT_DAY_STARTS:])
        written[drive["name"]] = entry
        drive["writtenTodayGb"] = round((entry["total"] - today["total"]) * SECTOR_BYTES / GIB, 2)
    reading.doc["drives"] = [{k: d[k] for k in _DRIVE_FIELDS if k in d} for d in reading.doc["drives"]]
    state["written"] = written


def _recall_cards(reading: Reading, state: dict[str, Any]) -> None:
    """Remember the cards that answered, and give the others the name they had when they did."""
    known = state["cards"]
    for card in reading.cards:
        if card.address is None:
            continue
        before = known.pop(card.address, {})
        if card.answered:
            before = {**before, **{k: card.gpu[k] for k in ("name", "vramTotalMb") if k in card.gpu}}
        elif before:
            card.gpu["name"] = before["name"]
        if before:
            known[card.address] = before  # last, so cards that are long gone are the ones that go
    state["cards"] = dict(list(known.items())[-KEPT_CARDS:])


def _recent_entry(reading: Reading, known: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The history row. With several graphics cards it follows the one with the most memory.

    A card that sleeps does not tell its size, so the remembered size counts as well: the row
    then has no graphics values instead of those of a smaller card.
    """

    def size(card: _Card) -> int:
        return card.gpu.get("vramTotalMb") or known.get(card.address or "", {}).get("vramTotalMb", 0)

    doc = reading.doc
    gpu = max(reading.cards, key=size).gpu if reading.cards else {}
    return {
        "at": doc["at"],
        **_known(
            gpuTemperatureC=gpu.get("temperatureC"),
            vramUsedMb=gpu.get("vramUsedMb"),
            cpuPct=doc.get("cpuPct"),
            memoryUsedMb=doc.get("memory", {}).get("usedMb"),
        ),
    }


def _add_to_history(state: dict[str, Any], row: dict[str, Any]) -> None:
    """Put ``row`` last in ``recent`` and set rows that lie in the future aside.

    Either those rows or this one came from a wrong clock, and one reading cannot tell which.
    Rows set aside come back once they are in the past; if the next reading still finds them
    in the future they go, because they would push out every new row.
    """
    now = row["at"]
    rows = {r["at"]: r for r in [*state["ahead"], *state["recent"]] if r["at"] < now}
    state["ahead"] = [r for r in state["recent"] if r["at"] > now][-RECENT_LIMIT:]
    state["recent"] = [*(rows[at] for at in sorted(rows)), row][-RECENT_LIMIT:]


def current_reading(src: Sources | None = None, *, now: float | None = None) -> dict[str, Any]:
    """The reading `orch machine` prints: the document without its history and reporter."""
    src = src or SOURCES
    now = time.time() if now is None else now
    reading = take_reading(src, now=now)
    state = load_state()
    _count_written(reading, state, src, now, start=False)
    _recall_cards(reading, state)
    return reading.doc


def build_report(
    *,
    interval_sec: int = DEFAULT_INTERVAL_SEC,
    keep: bool = True,
    src: Sources | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Return ``(document, warning)``; ``keep`` stores the reading for the next report.

    A state file that cannot be written is a warning, not an error: a full disk is exactly
    when the reading matters.
    """
    src = src or SOURCES
    now = time.time() if now is None else now
    reading = take_reading(src, now=now)

    def finish(*, stored: bool) -> dict[str, Any]:
        state = load_state()
        _count_written(reading, state, src, now, start=stored)
        _recall_cards(reading, state)
        _add_to_history(state, _recent_entry(reading, state["cards"]))
        return state

    warning = None
    if keep:
        try:
            with _state_lock():  # counters are read under the lock, so they never run backwards
                state = finish(stored=True)
                _save_state(state)
        except OSError as exc:
            warning = f"the reading was not kept ({exc.strerror or exc})"
            state = finish(stored=False)
    else:
        state = finish(stored=False)
    reporter = {"version": __version__, "intervalSec": interval_sec}
    return {**reading.doc, "recent": state["recent"], "reporter": reporter}, warning


# --- text output -----------------------------------------------------------------------


def _show(value: Any, unit: str = "") -> str:
    return "-" if value is None else f"{value}{unit}"


def _duration(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    days, rest = divmod(seconds, 86400)
    return f"{days}d {rest // 3600}h {rest % 3600 // 60}m"


def format_reading(doc: dict[str, Any]) -> str:
    """Terminal table; "-" marks what could not be read."""
    memory = doc.get("memory", {})
    rows = [
        ("machine", f"{doc['machine']} ({doc['os']})"),
        ("at", doc["at"]),
        ("uptime", _duration(doc.get("uptimeSec"))),
        ("cpu", f"{_show(doc.get('cpuPct'), ' %')}, load {_show(doc.get('load1'))}"),
        ("memory", f"{_show(memory.get('usedMb'))} of {_show(memory.get('totalMb'))} MB used"),
    ]
    for gpu in doc.get("gpus", []):
        rows.append(
            (
                "gpu",
                f"{gpu['name']}: {_show(gpu.get('temperatureC'), ' C')}, {_show(gpu.get('busyPct'), ' %')} busy, "
                f"{_show(gpu.get('vramUsedMb'))} of {_show(gpu.get('vramTotalMb'))} MB used",
            )
        )
    for drive in doc["drives"]:
        label = drive["name"] + (f" ({drive['role']})" if drive.get("role") else "")
        cap = f" of {drive['writeCapGb']:g} GB" if "writeCapGb" in drive else ""
        rows.append(
            (
                "drive",
                f"{label}: {_show(drive.get('freePct'), ' %')} free, {_show(drive.get('freeGb'), ' GB')}, "
                f"written today {_show(drive.get('writtenTodayGb'), ' GB')}{cap}",
            )
        )
    return "\n".join(f"{label:<8} {value}" for label, value in rows)


def describe_reading(reading: Reading) -> tuple[bool, str]:
    """(complete, one line) for `orch doctor`."""
    doc = reading.doc
    missing = [label for key, label in (("cpuPct", "cpu"), ("memory", "memory"), ("load1", "load")) if key not in doc]
    missing += [f"drive {name}" for name in reading.unanswered]
    detail = f"readings can be taken (gpus: {len(doc.get('gpus', []))}, drives: {len(doc['drives'])})"
    return not missing, detail + (f"; not readable: {', '.join(missing)}" if missing else "")
