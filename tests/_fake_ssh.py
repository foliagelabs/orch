"""A stand-in for `ssh`: runs the "remote" side in a temporary directory, or fails like the real one.

Layout below $FAKE_SSH_ROOT: ``<target>/home`` is the other machine's home directory,
``<target>/mode`` says how the network behaves, ``calls.jsonl`` records every command line.

Modes: ``ok``; ``timeout``, ``refused``, ``denied``, ``unknown-key``, ``changed-key`` (ssh cannot connect);
``hang`` (connected, then silence); ``lose-reply:<op>`` (the request arrives, its answer does not);
``cut`` (written while a connection is open: the connection drops, the remote side is not signalled).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time

REQUIRED = {
    "BatchMode": "yes", "StrictHostKeyChecking": "yes", "ForwardAgent": "no", "ForwardX11": "no",
    "ClearAllForwardings": "yes", "PermitLocalCommand": "no", "UpdateHostKeys": "no",
}
FAILURES = {
    "timeout": "ssh: connect to host 192.0.2.7 port 22: Connection timed out",
    "refused": "ssh: connect to host 192.0.2.7 port 22: Connection refused",
    "denied": "alice@192.0.2.7: Permission denied (publickey).",
    "unknown-key": "No ED25519 host key is known for build-box and you have requested strict checking.\nHost key verification failed.",
    "changed-key": "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\nHost key verification failed.",
}


def give_up(text: str) -> None:
    print(text, file=sys.stderr)
    sys.stderr.flush()
    os._exit(255)


def main() -> None:
    root = Path(os.environ["FAKE_SSH_ROOT"])
    args = sys.argv[1:]
    options: dict[str, str] = {}
    while args and args[0].startswith("-"):
        flag = args.pop(0)
        if flag == "-o":
            key, _, value = args.pop(0).partition("=")
            options.setdefault(key, value)  # like ssh: the first value wins
    target, command = args[0], " ".join(args[1:])
    with (root / "calls.jsonl").open("a") as log:
        log.write(json.dumps({"target": target, "argv": sys.argv[1:]}) + "\n")
    wrong = [k for k, v in REQUIRED.items() if options.get(k) != v] + ([] if options.get("ConnectTimeout") else ["ConnectTimeout"])
    if wrong:
        give_up(f"fake ssh: unsafe options: {wrong}")
    box = root / target
    if not box.is_dir():
        give_up(f"ssh: Could not resolve hostname {target}: Name or service not known")
    mode = (box / "mode").read_text().strip()
    if mode in FAILURES:
        time.sleep(0.2 if mode == "timeout" else 0)
        give_up(FAILURES[mode])
    if mode == "hang":
        while (box / "mode").exists():  # until the test's network is torn down
            time.sleep(0.2)
        os._exit(255)

    home = box / "home"
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "USER": "alice", "LOGNAME": "alice", "SHELL": "/bin/sh"}
    if command.startswith("sh -c"):
        command = "echo 'Welcome to this machine'; " + command  # login shells like to talk
    remote = subprocess.Popen(
        ["sh", "-c", command], cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
    )
    assert remote.stdin and remote.stdout and remote.stderr
    lose = mode.partition(":")[2] if mode.startswith("lose-reply:") else ""
    seen, swallow = b"", False
    with selectors.DefaultSelector() as sel:
        try:
            sel.register(0, selectors.EVENT_READ, "in")
        except PermissionError:  # /dev/null cannot be polled
            remote.stdin.close()
        sel.register(remote.stdout, selectors.EVENT_READ, 1)
        sel.register(remote.stderr, selectors.EVENT_READ, 2)
        while len([k for k in sel.get_map().values() if k.data != "in"]):
            if (box / "mode").read_text().strip() == "cut":
                give_up("Connection to 192.0.2.7 closed by remote host.")
            for key, _ in sel.select(0.05):
                data = os.read(key.fd, 65536)
                if key.data == "in":
                    if not data:
                        sel.unregister(0)
                        remote.stdin.close()
                        continue
                    if len(seen) < 65536:
                        seen += data
                        swallow = bool(lose) and f'"op": "{lose}"'.encode() in seen
                    try:
                        remote.stdin.write(data)
                        remote.stdin.flush()
                    except BrokenPipeError:
                        pass
                elif not data:
                    sel.unregister(key.fileobj)
                elif not swallow:
                    os.write(key.data, data)
    code = remote.wait()
    if swallow:
        give_up("Connection to 192.0.2.7 closed by remote host.")
    os._exit(code if code >= 0 else 255)


main()
