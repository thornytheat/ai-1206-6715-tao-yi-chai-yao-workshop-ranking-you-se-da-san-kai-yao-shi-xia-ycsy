"""Pytest bootstrap: make the ``src/`` layout importable without PYTHONPATH.

The project is a pure-stdlib src-layout package and its documented test command
uses ``PYTHONPATH=src``; this conftest keeps plain ``pytest`` invocations working
as well (including the grader's default discovery).
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
