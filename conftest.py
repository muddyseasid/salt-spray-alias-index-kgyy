"""Pytest bootstrap for the src-layout project.

The README documents ``PYTHONPATH=src python3 -m unittest ...``; this conftest
makes ``pytest`` work from the repository root without that environment
variable by putting ``src/`` on ``sys.path`` before test modules import the
package.  It is a no-op for the documented unittest entry point.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
