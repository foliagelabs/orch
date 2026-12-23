#!/bin/sh
# Live test of `orch hosts` against one real machine.
# Usage: sh tools/hosts_live_test.sh HOST [PROVIDER] [--clean]
#   HOST      a name in "hosts" of your config.json
#   PROVIDER  claude, codex or agy: adds one tiny PAID run (everything else is mock and free)
#   --clean   also delete the test directory ~/.local/share/orch-live-test on HOST

HOST='' PROVIDER='' CLEAN=0
for arg in "$@"; do
    case "$arg" in
        --clean) CLEAN=1 ;;
        -*) echo "unknown option: $arg" >&2; exit 2 ;;
        *) if [ -z "$HOST" ]; then HOST=$arg; elif [ -z "$PROVIDER" ]; then PROVIDER=$arg; else echo "too many arguments" >&2; exit 2; fi ;;
    esac
done
[ -n "$HOST" ] || { echo "usage: sh tools/hosts_live_test.sh HOST [PROVIDER] [--clean]" >&2; exit 2; }

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd) || exit 2
ORCH_BIN=$ROOT/bin/orch
unset PYTHONPATH ORCH_RUN_ID
REAL_CONFIG=$(python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from orch.config import config_dir; print(config_dir())' "$ROOT") || exit 2
# No inherited setting (webhook, workspace root, store) may reach the test.
for name in $(env | sed -n 's/^\(ORCH_[A-Z0-9_]*\)=.*/\1/p'); do unset "$name"; done

TMP=$(mktemp -d "${TMPDIR:-/tmp}/orch-live.XXXXXX") || exit 2
export ORCH_HOME="$TMP/home" ORCH_CONFIG_DIR="$TMP/config" PYTHONDONTWRITEBYTECODE=1
mkdir -p "$ORCH_HOME" "$ORCH_CONFIG_DIR" || exit 2
AWAY=live-away
REPO="$TMP/live test repo"
RUNS="$TMP/runs"
: > "$RUNS"

orch() { python3 -B "$ORCH_BIN" "$@"; }

end_follower() { # HOSTNAME: end only the follower that this test's store started
    pid=$(cat "$ORCH_HOME/locks/follow-$1.lock" 2>/dev/null)
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    case "$(ps -ww -o command= -p "$pid" 2>/dev/null)" in
        *"orch.hosts --follow $1"*) kill "$pid" ;;
        *) return 1 ;;
    esac
}

cleanup() {
    trap - EXIT INT TERM
    while read -r id; do
        case "$(status_of "$id")" in starting|running|waiting) orch cancel "$id" >/dev/null 2>&1 ;; esac
    done < "$RUNS"
    end_follower "$HOST" 2>/dev/null
    rm -rf -- "$TMP"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# Copy the one host entry; point it at a test directory so nothing real there is touched.
TARGET=$(python3 -B - "$REAL_CONFIG/config.json" "$ORCH_CONFIG_DIR/config.json" "$HOST" <<'PY'
import json, sys
source, dest, name = sys.argv[1:]
with open(source, encoding="utf-8") as handle:
    entry = next((h for h in json.load(handle).get("hosts") or [] if h.get("name") == name), None)
if entry is None:
    sys.exit(f'no host "{name}" in config.json')
entry.pop("workspace_root", None)
# Step 5 looks at a working run with `orch exec`, so there must be more than one place.
entry.update(orch_home="~/.local/share/orch-live-test", enabled=True, max_runs=4)
with open(dest, "w", encoding="utf-8") as handle:
    json.dump({"hosts": [entry]}, handle)
print(entry["ssh"])
PY
) || exit 2

set_config() { # KEY VALUE: change the copied entry
    python3 -B -c 'import json,sys; p,k,v=sys.argv[1:]; c=json.load(open(p)); c["hosts"][0][k]=json.loads(v); json.dump(c,open(p,"w"))' \
        "$ORCH_CONFIG_DIR/config.json" "$1" "$2"
}

plain_ssh() { # one command on the host, with the same strict options orch uses
    python3 -B -c 'import os,sys; sys.path.insert(0,sys.argv[1]); from orch.remote import ssh_argv; a=ssh_argv()+sys.argv[2:]; os.execvp(a[0],a)' \
        "$ROOT" "$TARGET" "$1"
}

now() { python3 -B -c 'import time; print(int(time.time()*1000))'; }

status_of() {
    orch inspect "$1" 2>/dev/null | python3 -B -c 'import json,sys; print(json.load(sys.stdin)["run"]["status"])' 2>/dev/null
}

wait_status() { # RUN STATUS SECONDS: asks `status` (which restarts a follower) until it matches
    end=$(($(date +%s) + $3))
    while [ "$(date +%s)" -lt "$end" ]; do
        orch status >/dev/null 2>&1
        [ "$(status_of "$1")" = "$2" ] && return 0
        sleep 1
    done
    return 1
}

dispatch() { # extra dispatch arguments; sets RUN and OUT
    OUT=$(orch dispatch --repo "$REPO" --host "$HOST" --mode solo --title "live test" "$@" 2>&1)
    code=$?
    RUN=$(printf '%s\n' "$OUT" | sed -n 's/^Dispatched \([^ ]*\) .*/\1/p')
    [ -z "$RUN" ] || printf '%s\n' "$RUN" >> "$RUNS"
    return "$code"
}

last_line() { printf '%s\n' "$1" | tail -n 1 | cut -c1-200; }

PASSED=0 FAILED=0 SKIPPED=0
pass() { PASSED=$((PASSED + 1)); echo "PASS $1"; }
fail() { FAILED=$((FAILED + 1)); echo "FAIL $1"; }
skip() { SKIPPED=$((SKIPPED + 1)); echo "SKIP $1"; }

mkdir -p "$REPO/tools" || exit 2
(
    cd "$REPO" || exit 1
    git init -q -b main . &&
    git config user.name "Live Test" && git config user.email "live-test@example.com" &&
    printf '#!/bin/sh\necho gate ok\n' > tools/gate.sh &&
    printf '*.bin\n' > .gitignore &&
    git add .gitignore tools/gate.sh && git commit -q -m "live test base"
) || { echo "cannot create the test repo" >&2; exit 2; }

# 1
if OUT=$(orch hosts setup "$HOST" 2>&1) && orch hosts list "$HOST" 2>&1 | grep -q "^$HOST  *ready"; then
    pass "1 setup: the host is ready"
else
    fail "1 setup: $(printf '%s' "$OUT" | tr '\n' ' ' | cut -c1-300)"
fi

# 2
PROMPT='two  spaces, "double" and '\''single'\'' quotes; echo no $(echo no) `echo no` $HOME \ end'
FIRST=''
if dispatch --provider mock --prompt "$PROMPT" --wait; then
    FIRST=$RUN
    WS="$ORCH_HOME/workspaces/$RUN"
    git init -q --bare "$TMP/guard.git"
    if [ "$(git -C "$WS" symbolic-ref --short HEAD 2>/dev/null)" = "orch/$RUN" ] &&
        git -C "$WS" push -q "$TMP/guard.git" "HEAD:refs/heads/orch/probe" >/dev/null 2>&1 &&
        ! git -C "$WS" push -q "$TMP/guard.git" "HEAD:refs/heads/main" >/dev/null 2>&1 &&
        python3 -B -c 'import sys; d=open(sys.argv[1],"rb").read(); sys.exit(d.split(b"prompt=",1)[1] != sys.argv[2].encode()+b"\n")' \
            "$WS/.orch-mock-output.txt" "$PROMPT"; then
        pass "2 mock run: branch pulled, main is guarded, prompt arrived byte for byte"
    else
        fail "2 mock run: the pulled workspace, its guard or the prompt is wrong"
    fi
else
    fail "2 mock run: $(last_line "$OUT")"
fi

# 3
if dispatch --provider mock --prompt "detached" --mock-duration 8; then
    sleep 1
    if end_follower "$HOST"; then
        sleep 10
        if wait_status "$RUN" "done" 40; then
            pass "3 detached: the follower was ended, status brought the run back as done"
        else
            fail "3 detached: the run did not come back as done (now: $(status_of "$RUN"))"
        fi
    else
        fail "3 detached: no local follower to end"
        wait_status "$RUN" "done" 40
    fi
else
    fail "3 detached: $(last_line "$OUT")"
fi

# 4
if [ -z "$FIRST" ]; then
    skip "4 steer: no finished run from step 2"
elif OUT=$(orch steer "$FIRST" "one more turn" 2>&1) && [ "$(status_of "$FIRST")" = "done" ]; then
    pass "4 steer: the follow-up turn ended as done"
else
    fail "4 steer: $(last_line "$OUT")"
fi

# Processes on the host whose command line holds the run id. The id travels in two halves,
# so that the probe does not find itself.
remote_procs() {
    half=${1%??????}
    orch exec --host "$HOST" --repo "$REPO" -- sh -c \
        'ps -axww -o pid= -o command= | awk -v a="$1" -v b="$2" "index(\$0, a b) { n++ } END { print n+0 }"' \
        sh "$half" "${1#"$half"}" 2>/dev/null | tail -n 1
}

# 5
if dispatch --provider mock --prompt "long" --mock-duration 120; then
    wait_status "$RUN" "running" 30
    before=$(remote_procs "$RUN")
    OUT=$(orch cancel "$RUN" 2>&1)
    code=$?
    sleep 2
    after=$(remote_procs "$RUN")
    if [ "$code" -eq 0 ] && [ "${before:-0}" -gt 0 ] 2>/dev/null && [ "$after" = "0" ]; then
        pass "5 cancel: $before process(es) before, none left on the host"
    else
        fail "5 cancel: exit $code, processes before=${before:-?} after=${after:-?}: $(last_line "$OUT")"
    fi
else
    fail "5 cancel: $(last_line "$OUT")"
fi

# 6
orch exec --host "$HOST" --repo "$REPO" -- true >/dev/null 2>&1; zero=$?
orch exec --host "$HOST" --repo "$REPO" -- sh -c 'exit 7' >/dev/null 2>&1; seven=$?
args=$(orch exec --host "$HOST" --repo "$REPO" -- sh -c 'printf "<%s>" "$@"' sh "a b" "c'd" 'e"f' 2>/dev/null)
start=$(now); orch status >/dev/null 2>&1; code=$?; took=$(($(now) - start))
if [ "$zero" -eq 0 ] && [ "$seven" -eq 7 ] && [ "$args" = "<a b><c'd><e\"f>" ] && [ "$code" -eq 0 ] && [ "$took" -lt 5000 ]; then
    pass "6 exec: exit codes and arguments are right; status took ${took} ms"
else
    fail "6 exec: exits $zero and $seven (want 0 and 7), arguments $args, status ${took} ms (exit $code)"
fi

# 7
gate=$(orch exec --host "$HOST" --repo "$REPO" -- sh tools/gate.sh 2>&1)
if [ -n "$FIRST" ] && printf '%s\n' "$gate" | grep -qx "gate ok" && OUT=$(orch verify "$FIRST" --host "$HOST" 2>&1); then
    pass "7 gate: exec and verify --host passed"
else
    fail "7 gate: $(last_line "${OUT:-$gate}")"
fi

# 8
# Neither a mock run nor exec (a throwaway clone) can add a file to a run's workspace: write it by ssh.
if [ -z "$FIRST" ]; then
    skip "8 pull --files: no run from step 2"
else
    case "$FIRST" in
        *[!A-Za-z0-9._-]*) fail "8 pull --files: unexpected characters in the run id" ;;
        *)
            plain_ssh "sh -c 'cd \"\$HOME/.local/share/orch-live-test/workspaces/$FIRST\" && printf 0123456789 > \"big result.bin\"'" >/dev/null 2>&1
            small=$(orch pull "$FIRST" --files "big result.bin" --max-size 1 2>&1); refused=$?
            early=0; [ -e "$ORCH_HOME/workspaces/$FIRST/big result.bin" ] && early=1
            OUT=$(orch pull "$FIRST" --files "big result.bin" 2>&1)
            if [ "$refused" -ne 0 ] && [ "$early" -eq 0 ] && [ "$(cat "$ORCH_HOME/workspaces/$FIRST/big result.bin" 2>/dev/null)" = "0123456789" ]; then
                pass "8 pull --files: ignored file copied; a tiny --max-size was refused"
            else
                fail "8 pull --files: small limit exit $refused ($(last_line "$small")); copy: $(last_line "$OUT")"
            fi ;;
    esac
fi

# 9
set_config max_runs 1
for n in 1 2; do
    (orch dispatch --repo "$REPO" --host "$HOST" --mode solo --title "live test" --provider mock \
        --prompt "slot $n" --mock-duration 15 > "$TMP/slot$n" 2>&1; echo $? > "$TMP/slot$n.code") &
done
wait
ok=0 refused=0
for n in 1 2; do
    sed -n 's/^Dispatched \([^ ]*\) .*/\1/p' "$TMP/slot$n" >> "$RUNS"
    if [ "$(cat "$TMP/slot$n.code")" = "0" ]; then ok=$((ok + 1)); else refused=$((refused + 1)); fi
done
if [ "$ok" -eq 1 ] && [ "$refused" -eq 1 ]; then
    pass "9 max_runs 1: of two dispatches at once exactly one was refused"
else
    fail "9 max_runs 1: $ok accepted, $refused refused: $(last_line "$(cat "$TMP/slot1")") / $(last_line "$(cat "$TMP/slot2")")"
fi
while read -r id; do
    case "$(status_of "$id")" in starting|running|waiting) wait_status "$id" "done" 45 ;; esac
done < "$RUNS"
set_config max_runs 4

# 10
cp "$ORCH_CONFIG_DIR/config.json" "$TMP/config.saved"
python3 -B -c 'import json,sys; p,n=sys.argv[1:]; c=json.load(open(p)); c["hosts"].append({**c["hosts"][0],"name":n,"ssh":"orch-live-test.invalid"}); json.dump(c,open(p,"w"))' \
    "$ORCH_CONFIG_DIR/config.json" "$AWAY"
start=$(now); orch status >/dev/null 2>&1; code=$?; took=$(($(now) - start))
OUT=$(orch hosts list "$AWAY" 2>&1)
if [ "$code" -eq 0 ] && [ "$took" -lt 5000 ] && printf '%s\n' "$OUT" | grep -q "^$AWAY  *unreachable"; then
    pass "10 unreachable: status took ${took} ms and hosts says unreachable"
else
    fail "10 unreachable: status ${took} ms (exit $code): $(last_line "$OUT")"
fi
cp "$TMP/config.saved" "$ORCH_CONFIG_DIR/config.json"

# 11
while read -r id; do orch pull "$id" >/dev/null 2>&1; done < "$RUNS"
if OUT=$(orch prune --all-finished --force 2>&1) && [ -s "$RUNS" ]; then
    # shellcheck disable=SC2046
    left=$(orch exec --host "$HOST" --repo "$REPO" -- sh -c \
        'n=0; for id; do [ -e "$HOME/.local/share/orch-live-test/workspaces/$id" ] && n=$((n+1)); done; echo "$n"' \
        sh $(cat "$RUNS") 2>/dev/null | tail -n 1)
    if [ "$left" = "0" ]; then
        pass "11 prune: the remote workspaces of the test runs are gone"
    else
        fail "11 prune: ${left:-?} workspace(s) left: $(printf '%s\n' "$OUT" | grep -F kept | head -n 3 | tr '\n' ' ')"
    fi
else
    fail "11 prune: $(last_line "$OUT")"
fi

# 12
if [ -z "$PROVIDER" ]; then
    skip "12 real provider: none given"
elif dispatch --provider "$PROVIDER" --prompt "Create hello.txt with the word hello and commit it." --timeout 600 --wait &&
    [ "$(git -C "$ORCH_HOME/workspaces/$RUN" show HEAD:hello.txt 2>/dev/null)" = "hello" ]; then
    pass "12 real provider: hello.txt came back committed"
else
    fail "12 real provider: $(last_line "$OUT")"
fi

cat <<EOF2

Manual steps (a script cannot do these). Use your own config and a repo of yours:
 - Start: orch dispatch --host $HOST --repo REPO --provider mock --mock-duration 600 --title t --prompt p
   a) Close the lid of this machine (or of $HOST) for a few minutes. orch status must keep the last
      known state with the time of the last contact, never "failed", and catch up after waking.
   b) Restart $HOST during a run. Once it is back, the run must end as failed with a plain reason.
 - macOS host: read the "containment:" line of orch hosts list $HOST; for a CLI that is logged in only in
   a terminal there, the message must name the keychain.
 - Linux host: the containment line names linger (loginctl enable-linger keeps runs after logout);
   during a run, systemctl --user list-units 'orch-*' there must show the run's unit.
EOF2

CLEAN_CMD="sh -c 'rm -rf -- \"\$HOME/.local/share/orch-live-test\"'"
echo
if [ "$CLEAN" -eq 1 ]; then
    if plain_ssh "$CLEAN_CMD" >/dev/null 2>&1; then
        echo "Removed ~/.local/share/orch-live-test on $HOST."
    else
        fail "clean: could not remove the test directory on $HOST"
    fi
else
    echo "The test directory stays on $HOST. To remove it (or run again with --clean):"
    echo "  ssh YOUR-SSH-TARGET 'rm -rf -- \"\$HOME/.local/share/orch-live-test\"'"
fi
echo "Summary: $PASSED passed, $FAILED failed, $SKIPPED skipped"
[ "$FAILED" -eq 0 ]
