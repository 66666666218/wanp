"""`python -m qqdrive.webui` 的入口。"""

from __future__ import annotations

import sys

from qqdrive.webui.server import main

if __name__ == "__main__":
    sys.exit(main())
