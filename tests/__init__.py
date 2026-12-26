# SPDX-License-Identifier: GPL-3.0-or-later
"""Make `import cleanup` work when tests run from the repository root without installing."""
import os
import shlex
import sys

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


def shell_quoted(value):
    """How the printed "cleanup undo ..." command should quote an argument on this system."""
    text = str(value)
    return '"%s"' % text if sys.platform.startswith("win") else shlex.quote(text)
