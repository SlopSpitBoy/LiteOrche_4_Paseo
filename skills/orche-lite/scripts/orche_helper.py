#!/usr/bin/env python3
"""Thin entry point delegating to the standalone Orche-lite CLI."""

import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from liteorche.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
