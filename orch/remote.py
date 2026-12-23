"""ssh transport for orch hosts: one short connection per request, strict options, no secrets.

Rules that every connection follows:

* the system ``ssh`` with BatchMode, strict host keys, a connect timeout, keepalives, and without
  agent, X11 or port forwarding; orch never adds or changes a known host;
* requests (prompts included) travel on stdin as one JSON line, never as arguments;
* errors are reduced to a short plain sentence: ssh's own text can contain addresses and user
  names, and what is stored here may be shown on a board or sent to a webhook.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
from typing import Any, BinaryIO, Callable, IO

from .config import load_config
from .host_agent import FRAME_MARK, PROTOCOL, REPLY_MARK, build_id

CONNECT_TIMEOUT = 5
HEARTBEAT_SECONDS = 10
NO_PYTHON, NOT_INSTALLED = 86, 87
OFFLINE_KINDS = ("unreachable", "timeout", "lost", "host-key", "auth")


@dataclass(frozen=True)
class Host:
    name: str
    ssh: str
    workspace_root: str
    orch_home: str
    providers: list[str]
    max_runs: int
    nice: int
    min_free_memory: Any
    min_free_disk: Any
    memory_limits: dict[str, Any]
    path: list[str]
    note: str
    enabled: bool

    def limits(self) -> dict[str, Any]:
        keys = ("workspace_root", "max_runs", "nice", "min_free_memory", "min_free_disk", "memory_limits")
        return {key: getattr(self, key) for key in keys}


class RemoteError(RuntimeError):
    """A host could not do what was asked. ``kind`` says why; the text is safe to store and show."""

    def __init__(self, host: str, kind: str, reason: str):
        super().__init__(f"{host}: {reason}")
        self.host, self.kind, self.reason = host, kind, reason

    @property
    def offline(self) -> bool:
        """True when the request may never have arrived (or its answer was lost)."""
        return self.kind in OFFLINE_KINDS


def configured_hosts() -> list[Host]:
    return [Host(**{k: v for k, v in item.items()}) for item in load_config().get("hosts") or []]


def get_host(name: str) -> Host:
    hosts = configured_hosts()
    for host in hosts:
        if host.name == name:
            return host
    known = ", ".join(h.name for h in hosts) or "none"
    raise ValueError(f'No host "{name}" in config.json (configured: {known})')


def ssh_argv(*, tty: bool = False) -> list[str]:
    """ssh plus the options that every connection uses; add the target and the remote command."""
    options = [
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "UpdateHostKeys=no",
        f"ConnectTimeout={CONNECT_TIMEOUT}",
        "ConnectionAttempts=1",
        "ServerAliveInterval=5",
        "ServerAliveCountMax=3",
        "ForwardAgent=no",
        "ForwardX11=no",
        "ClearAllForwardings=yes",
        "PermitLocalCommand=no",
        "RemoteCommand=none",
        # A shared connection that survived a sleeping laptop would hang every later request.
        "ControlMaster=no",
        "ControlPath=none",
        "LogLevel=ERROR",
        f"RequestTTY={'yes' if tty else 'no'}",
    ]
    return ["ssh", *(part for option in options for part in ("-o", option))]


def shell_path(raw: str) -> str:
    """Quote a configured path for the remote shell; only a leading ``~/`` stays special."""
    if raw.startswith("~/"):
        return '"$HOME"/' + shlex.quote(raw[2:])
    return shlex.quote(raw)


def _sh(script: str) -> str:
    # The login shell of the other machine may be bash, zsh or fish: give it one quoted argument for sh.
    return f"sh -c {shlex.quote(script)}"


def _path_setup(host: Host) -> str:
    """ssh sessions get a bare PATH; add where people usually install Python and the CLIs."""
    extra = [shell_path(p) for p in host.path]
    usual = ['"$HOME"/.local/bin', '"$HOME"/bin', "/opt/homebrew/bin", "/usr/local/bin"]
    return f'PATH={":".join([*extra, *usual])}:"$PATH"; export PATH; '


def _with_python(host: Host, then: str) -> str:
    return _sh(
        _path_setup(host)
        + f"h={shell_path(host.orch_home)}; o=none; v=; "
        "for p in python3 python3.14 python3.13 python3.12 python3.11; do "
        """v=$("$p" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null) || { v=; continue; }; """
        'case "$v" in 3.1[1-9].*|3.[2-9][0-9].*) break;; esac; o=$v; v=; done; '
        f'if [ -z "$v" ]; then echo "{REPLY_MARK} python $o" >&2; exit {NO_PYTHON}; fi; ' + then
    )


def agent_command(host: Host) -> str:
    boot = (
        "import os, sys; sys.path.insert(0, os.path.realpath(sys.argv[1] + '/app/current')); "
        "from orch.host_agent import main; sys.exit(main(sys.argv[1]))"
    )
    return _with_python(
        host,
        'if [ ! -f "$h/app/current/orch/host_agent.py" ]; then '
        f'echo "{REPLY_MARK} python $v" >&2; exit {NOT_INSTALLED}; fi; '
        f'exec "$p" -I -c {shlex.quote(boot)} "$h"',
    )


def classify_ssh(stderr: str) -> tuple[str, str] | None:
    """(kind, plain sentence) for ssh's error text, or None when it is not an ssh problem."""
    text = stderr.lower()
    for needles, kind, reason in (
        (("identification has changed",), "host-key",
         "its ssh host key has CHANGED; orch will not connect until you have checked why and fixed known_hosts yourself"),
        (("host key verification failed", "host key is known"), "host-key",
         "its ssh host key is not known here; connect once by hand and check the key, orch never accepts one for you"),
        (("permission denied", "too many authentication failures"), "auth", "ssh refused the key login"),
        (("could not resolve hostname", "name or service not known"), "unreachable", "its name cannot be resolved"),
        (("timed out", "timeout, server"), "unreachable", "no answer in time (asleep, switched off or on another network?)"),
        (("connection refused",), "unreachable", "the machine is up but refuses ssh connections"),
        (("no route to host", "network is unreachable", "host is down"), "unreachable", "no network route to it"),
        (("connection closed", "connection reset", "broken pipe", "closed by remote host", "lost connection",
          "remote end hung up", "early eof"), "lost", "the ssh connection was lost"),
    ):
        if any(needle in text for needle in needles):
            return kind, reason
    return None


def _failure(host: Host, code: int, stderr: str) -> RemoteError:
    mark = next((ln.split()[-1] for ln in stderr.splitlines() if ln.startswith(f"{REPLY_MARK} python ")), "none")
    if code == NO_PYTHON:
        found = "no Python 3" if mark == "none" else f"only Python {mark}"
        return RemoteError(host.name, "no-python", f"{found} found there; orch needs Python 3.11 or newer")
    if code == NOT_INSTALLED:
        return RemoteError(
            host.name, "not-installed", f"orch is not installed there (Python {mark} is); run `orch hosts setup {host.name}`"
        )
    if code == 255:
        kind, reason = classify_ssh(stderr) or ("unreachable", "ssh could not connect")
        return RemoteError(host.name, kind, reason)
    return RemoteError(host.name, "failed", f"the request ended without an answer (exit code {code})")


def _request(host: Host, op: str, params: dict[str, Any]) -> tuple[str, bytes]:
    nonce = secrets.token_hex(8)
    req = {"protocol": PROTOCOL, "op": op, "nonce": nonce, "host": host.limits(), **params}
    return nonce, json.dumps(req).encode() + b"\n"


def _check_reply(host: Host, payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("ok"):
        return {**payload["result"], "_version": payload.get("version"), "_build": payload.get("build")}
    kind, text = str(payload.get("kind") or "failed"), str(payload.get("error") or "unknown error")
    if kind == "version":
        text += f"; run `orch hosts setup {host.name}`"
    raise RemoteError(host.name, kind, text)


def _find_reply(nonce: str, stdout: bytes) -> dict[str, Any] | None:
    mark = f"{REPLY_MARK} {nonce} ".encode()
    for line in stdout.splitlines():
        if line.startswith(mark):
            try:
                return json.loads(line[len(mark) :])
            except ValueError:
                return None  # cut off in the middle
    return None


def _ssh_run(host: Host, command: str, data: bytes, timeout: float) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            [*ssh_argv(), host.ssh, command], input=data, capture_output=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise RemoteError(host.name, "timeout", f"no answer within {timeout:.0f} s") from None
    except OSError as exc:
        raise RemoteError(host.name, "failed", f"cannot start ssh ({exc.strerror})") from None


def call(host: Host, op: str, *, timeout: float = 30, **params: Any) -> dict[str, Any]:
    """One request, one answer. Raises :class:`RemoteError` for everything else."""
    nonce, data = _request(host, op, params)
    proc = _ssh_run(host, agent_command(host), data, timeout)
    payload = _find_reply(nonce, proc.stdout)
    if payload is None:
        raise _failure(host, proc.returncode, proc.stderr.decode(errors="replace"))
    return _check_reply(host, payload)


def git_env() -> dict[str, str]:
    """Environment that makes git use the same strict ssh."""
    return {
        **os.environ,
        "GIT_SSH_COMMAND": shlex.join(ssh_argv()),
        "GIT_SSH_VARIANT": "ssh",
        "GIT_TERMINAL_PROMPT": "0",
    }


def git_over_ssh(host: Host, repo: Path, *args: str, timeout: float = 3600) -> None:
    proc = subprocess.run(
        # No hooks: a hook of the source repository is about its real remote (LFS uploads, long checks).
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        env=git_env(),
        check=False,
        timeout=timeout,
    )
    if proc.returncode != 0:
        known = classify_ssh(proc.stderr)
        if known:
            raise RemoteError(host.name, *known)
        raise RemoteError(host.name, "failed", f"git {args[0]} over ssh failed (exit code {proc.returncode})")


class Stream:
    """A request whose answer keeps coming: the reply line first, then frames or raw bytes.

    Heartbeats on stdin tell the other side that we are still here. When they stop, or when this
    object is closed, the other side ends the command and cleans up.
    """

    def __init__(self, host: Host, op: str, params: dict[str, Any]):
        self.host = host
        self.nonce, data = _request(host, op, params)
        self.proc = subprocess.Popen(
            [*ssh_argv(), host.ssh, agent_command(host)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,  # Ctrl-C reaches us, and we tell the other side in order
        )
        self._stop = threading.Event()
        self._errors = b""
        self._threads = [threading.Thread(target=t, args=a, daemon=True) for t, a in ((self._beat, (data,)), (self._drain, ()))]
        for thread in self._threads:
            thread.start()

    def _beat(self, first: bytes) -> None:
        assert self.proc.stdin is not None
        data = first
        try:
            while True:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
                data = b"\n"
                if self._stop.wait(HEARTBEAT_SECONDS):
                    break
        except (OSError, ValueError):
            pass
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def _drain(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._errors = (self._errors + line)[-8192:]

    @property
    def stdout(self) -> IO[bytes]:
        assert self.proc.stdout is not None
        return self.proc.stdout

    def reply(self) -> dict[str, Any]:
        for line in self.stdout:
            payload = _find_reply(self.nonce, line)
            if payload is not None:
                return _check_reply(self.host, payload)
        raise self.failure()

    def failure(self) -> RemoteError:
        code = self.proc.wait()
        self._threads[1].join(2)
        return _failure(self.host, code, self._errors.decode(errors="replace"))

    def close(self) -> None:
        self._stop.set()
        self._threads[0].join(2)
        try:
            self.proc.wait(timeout=20)  # the other side stops the tree and deletes the clone
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._threads[1].join(2)
        for pipe in (self.proc.stdout, self.proc.stderr):
            if pipe:
                pipe.close()


def exec_stream(host: Host, params: dict[str, Any], out: Callable[[str, bytes], None]) -> tuple[int, str]:
    """Run a command there; ``out("o"|"e", data)`` gets its output as it comes. Returns (exit code, note)."""
    stream = Stream(host, "exec", params)
    try:
        stream.reply()
        mark = f"{FRAME_MARK} {stream.nonce} ".encode()
        for line in stream.stdout:
            if not line.startswith(mark) or not line.endswith(b"\n"):
                continue
            kind, data = line[len(mark) :].split(b" ", 1)
            chunk = base64.b64decode(data)
            if kind == b"x":
                end = json.loads(chunk)
                return int(end["code"]), str(end["note"])
            out(kind.decode(), chunk)
        raise RemoteError(host.name, "lost", "the connection was lost before the command ended; it is stopped there too")
    finally:
        stream.close()


def fetch_files(host: Host, run_id: str, paths: list[str], limit: int, dest: Path) -> dict[str, int]:
    """Copy untracked files of a remote workspace into the local one (never outside of it)."""
    stream = Stream(host, "files", {"run_id": run_id, "paths": paths, "limit": limit})
    root = dest.resolve()
    done: dict[str, int] = {}
    try:
        manifest = stream.reply()["files"]
        try:
            with tarfile.open(fileobj=_NoSeek(stream.stdout), mode="r|") as tar:
                for member in tar:
                    pure = PurePosixPath(member.name)
                    odd = pure.is_absolute() or ".." in pure.parts or ".git" in (p.lower() for p in pure.parts)
                    if not member.isfile() or member.name not in manifest or odd:
                        raise RemoteError(host.name, "failed", "it sent a file that was not announced")
                    _write_inside(root, member, tar.extractfile(member))
                    done[member.name] = member.size
        except (tarfile.TarError, EOFError, OSError) as exc:
            if done.keys() != manifest.keys():
                raise RemoteError(host.name, "lost", f"the copy stopped after {len(done)} of {len(manifest)} files") from exc
        if done.keys() != manifest.keys():
            raise RemoteError(host.name, "lost", f"the copy stopped after {len(done)} of {len(manifest)} files")
        return done
    finally:
        stream.close()


class _NoSeek(io.RawIOBase):
    """tarfile stream mode only needs read()."""

    def __init__(self, raw: IO[bytes]):
        self._raw = raw

    def read(self, size: int = -1) -> bytes:
        return self._raw.read(size)


def _write_inside(root: Path, member: tarfile.TarInfo, source: IO[bytes] | None) -> None:
    target = root / member.name
    if not target.parent.resolve().is_relative_to(root) or target.is_symlink() or target.is_dir() or source is None:
        raise RemoteError("local workspace", "failed", f"refusing to write {member.name!r}: something else is in its place")
    target.parent.mkdir(parents=True, exist_ok=True)
    # A new file with a random name: a link that an agent left in the workspace is never followed.
    fd, tmp = tempfile.mkstemp(prefix=".orch-part-", dir=target.parent)
    try:
        left = member.size
        with os.fdopen(fd, "wb") as handle:
            while left:
                chunk = source.read(min(left, 1 << 20))
                if not chunk:
                    raise EOFError
                handle.write(chunk)
                left -= len(chunk)
            os.fchmod(handle.fileno(), member.mode & 0o755 | 0o600)
        os.replace(tmp, target)
    except BaseException:
        os.unlink(tmp)
        raise


# -- installing orch on a host -----------------------------------------------------------------

# Sent on stdin and run by the Python found there: no package index, no sudo, nothing outside orch_home.
_INSTALLER = '''
import base64, hashlib, io, json, os, re, shutil, sys, tarfile, tempfile
home, nonce, build = sys.argv[1:4]
app = os.path.join(home, "app")
os.makedirs(home, mode=0o700, exist_ok=True)
os.makedirs(app, mode=0o700, exist_ok=True)
final = os.path.join(app, build)
def installed():
    digest, folder = hashlib.sha256(), os.path.join(final, "orch")
    for name in sorted(n for n in os.listdir(folder) if n.endswith(".py")) if os.path.isdir(folder) else []:
        with open(os.path.join(folder, name), "rb") as handle:
            digest.update(name.encode() + b"\\0" + handle.read() + b"\\0")
    return digest.hexdigest()[:12]
if installed() != build:
    tmp = tempfile.mkdtemp(prefix=".new-", dir=app)
    os.mkdir(os.path.join(tmp, "orch"))
    digest = hashlib.sha256()
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(DATA))) as tar:
        for member in tar:
            if not member.isfile() or not re.fullmatch(r"orch/[a-z_]+[.]py", member.name):
                sys.exit("unexpected file in the package")
            data = tar.extractfile(member).read()
            digest.update(os.path.basename(member.name).encode() + b"\\0" + data + b"\\0")
            with open(os.path.join(tmp, member.name), "wb") as handle:
                handle.write(data)
    if digest.hexdigest()[:12] != build:
        shutil.rmtree(tmp)
        sys.exit("the package arrived damaged")
    shutil.rmtree(final, ignore_errors=True)
    os.rename(tmp, final)
os.utime(final)
link = os.path.join(app, ".current-" + nonce)
os.symlink(build, link)
os.replace(link, os.path.join(app, "current"))
start = "import os, sys; sys.path.insert(0, os.path.realpath(%r)); from orch.cli import main; sys.exit(main())"
import shlex
os.makedirs(os.path.join(home, "bin"), mode=0o700, exist_ok=True)
launcher = os.path.join(home, "bin", "orch")
with open(launcher + ".new", "w") as handle:
    handle.write("#!/bin/sh\\n# Installed by `orch hosts setup`.\\nORCH_HOME=%s; export ORCH_HOME\\nexec %s -I -c %s \\"$@\\"\\n" % (
        shlex.quote(home), shlex.quote(sys.executable), shlex.quote(start % os.path.join(app, "current"))))
os.chmod(launcher + ".new", 0o700)
os.replace(launcher + ".new", launcher)
builds = [os.path.join(app, n) for n in os.listdir(app) if re.fullmatch("[0-9a-f]{12}", n)]
for old in sorted(builds, key=os.path.getmtime, reverse=True)[3:]:
    shutil.rmtree(old, ignore_errors=True)
print("\\nORCH-REPLY " + nonce + " " + json.dumps({"ok": True, "result": {}}))
'''


def package_tar() -> bytes:
    """This checkout's own ``orch/*.py`` and nothing else."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(Path(__file__).resolve().parent.glob("*.py")):
            info = tarfile.TarInfo(f"orch/{path.name}")
            data = path.read_bytes()
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def install(host: Host) -> None:
    nonce = secrets.token_hex(8)
    program = f'DATA = "{base64.b64encode(package_tar()).decode()}"\n{_INSTALLER}'
    command = _with_python(host, f'exec "$p" -I - "$h" {nonce} {build_id()}')
    proc = _ssh_run(host, command, program.encode(), 120)
    payload = _find_reply(nonce, proc.stdout)
    if payload is None:
        if proc.returncode in (NO_PYTHON, 255):
            raise _failure(host, proc.returncode, proc.stderr.decode(errors="replace"))
        lines = proc.stderr.decode(errors="replace").strip().splitlines() or ["no output"]
        raise RemoteError(host.name, "failed", f"the installation failed: {lines[-1][:200]}")


def write_out(kind: str, data: bytes) -> None:
    """Default sink of :func:`exec_stream`: this process's own stdout and stderr."""
    target: BinaryIO = sys.stdout.buffer if kind == "o" else sys.stderr.buffer
    target.write(data)
    target.flush()
