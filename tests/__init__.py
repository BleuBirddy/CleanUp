# SPDX-License-Identifier: GPL-3.0-or-later
"""Make `import cleanup` work when tests run from the repository root without installing."""
import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
