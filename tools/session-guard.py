#!/usr/bin/env python3
"""Workspace PreToolUse / BeforeTool hook. Exit 2 blocks in both clients."""

import json
from pathlib import Path
import re
import shlex
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orch.guard import Refused, allowed_item, policy, verified_lock


# Keep quoted strings and escapes intact when removing shell comments.
SHELL_TEXT = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|(?<![^\s;&|()])\#[^\n]*""")


def commands(command: str):
    """Split visible commands without losing newlines after comments."""
    command = command.replace("\\\n", "")
    command = SHELL_TEXT.sub(lambda m: "" if m[0].startswith("#") else m[0], command)
    separators = ";&|()<>\n`"
    lexer = shlex.shlex(command, posix=True, punctuation_chars=separators)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    words = []
    for word in lexer:
        if word and all(c in separators for c in word):
            if words:
                yield words
                words = []
        else:
            words.append(word)
    if words:
        yield words


def executable(words: list[str]) -> list[str]:
    """Skip shell assignments and common launch wrappers."""
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("-u", "--unset", "-C", "--chdir"):
            index += 2
        elif (re.match(r"[A-Za-z_]\w*=", word) or word.startswith("-")
              or Path(word).name in ("env", "command", "exec", "sudo", "time", "if", "then", "do", "{", "!")):
            index += 1
        else:
            break
    return words[index:]


def publication(words: list[str]) -> bool:
    if not words:
        return False
    program = Path(words[0]).name
    args = words[1:]
    if program in ("git-push", "git-merge", "git-send-pack", "git-receive-pack"):
        return True
    if program == "git":
        # Only the subcommand matters. In particular, stash push and
        # merge-base are local operations, and a -C directory can be "stash".
        index = 0
        while index < len(args) and args[index].startswith("-"):
            option = args[index]
            index += 2 if option in ("-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                     "--super-prefix", "--config-env") else 1
        if index < len(args) and args[index] in ("push", "merge", "send-pack", "receive-pack", "update-ref"):
            return True
    if program == "gh" and "pr" in args:
        index = args.index("pr") + 1
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in ("-R", "--repo") else 1
        if index < len(args) and args[index] == "merge":
            return True
    if any(re.search(r"(?:^|/)(?:merges|git/refs?)(?:[/?#]|$)|/merge(?:[/?#]|$)|mergePullRequest", arg, re.I) for arg in args):
        return True
    # Quoted shell programs and command substitutions can contain more commands.
    for arg in args:
        if ("$(" in arg or "`" in arg or program in ("sh", "bash", "dash", "zsh", "eval")) and " " in arg:
            if any(publication(executable(part)) for part in commands(arg)):
                return True
    return False


def guarded_helper(words: list[str], cwd: Path, leads: Path) -> None:
    if words and Path(words[0]).name in ("bash", "sh", "dash", "zsh"):
        words = executable(words[1:])
    if not words or Path(words[0]).name not in ("lead-merge.sh", "merge-pr.sh"):
        return
    helper = (cwd / words[0]).resolve()
    if helper == leads / "lead-merge.sh" or (
        helper.match("*-engine/tools/lanes/merge-pr.sh") and helper.parents[3] == leads.parents[1]
    ):
        if any(line.lstrip().startswith('"$HOME/.local/bin/orch" merge-check ')
               for line in helper.read_text().splitlines()):
            return
    raise Refused("Use a patched workspace merge helper")


def check(event: dict) -> None:
    settings = policy()
    workspace = settings.leads.resolve().parents[1]
    cwd = Path(event["cwd"])
    if not cwd.resolve().is_relative_to(workspace):
        return
    if not settings.required:
        raise Refused("Session guard requires a configured lock")
    lock = verified_lock(settings)
    if not lock:
        return
    tool = event["tool_name"]
    if tool not in ("Bash", "run_shell_command"):
        if re.search(r"merge|push|update_ref|create_commit", tool, re.I):
            raise Refused("Use the guarded workspace workflow")
        return
    command = event["tool_input"]["command"]
    for part in commands(command):
        words = executable(part)
        guarded_helper(words, cwd, settings.leads.resolve())
        if publication(words):
            break
    else:
        return
    if not re.fullmatch(r"ORCH_ITEM=[\w-]+\s+git (?:-C [./\w-]+ )?push (?:-u )?origin HEAD:(?:refs/heads/)?orch/[\w./-]+",
                        command.strip()):
        raise Refused("Use a guarded merge helper or a single item-tagged orch branch push")
    words = command.split()
    if words[2] == "-C":
        cwd /= words[3]
    repo = cwd.resolve()
    if repo.parent != workspace:
        raise Refused("Push must target a workspace repository")
    allowed_item(lock, words[0].split("=", 1)[1], repo.name)


if __name__ == "__main__":
    try:
        check(json.load(sys.stdin))
    except Exception:
        print("Workspace guard refused action. Check the lock, item tag and guarded workflow.", file=sys.stderr)
        sys.exit(2)
