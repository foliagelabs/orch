"""Allow `python -m orch ...`."""

import sys

from .cli import main

sys.exit(main())
