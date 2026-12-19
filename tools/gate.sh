#!/bin/sh
# PR gate: byte-compile everything, then run the offline (zero-token) test suite,
# including the OSS leak guard (tests/test_oss_hygiene.py). POSIX sh on purpose.
set -eu

cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"

"$PY" -m compileall -q orch tests
"$PY" -m py_compile bin/orch
"$PY" -B -W error::ResourceWarning -m unittest discover -s tests -v
