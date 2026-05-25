"""Test config: ensure pytest can import the script and finds asyncio fixtures.

The script lives one level up; we add it to sys.path here rather than turning
the project into a package, because a single-file script with PEP 723 metadata
is the intended distribution form.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
