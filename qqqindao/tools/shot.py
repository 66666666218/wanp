"""给看板拍一张整页截图（临时工具，用完可删）。

    python tools/shot.py <url> <输出png> [宽] [高]
"""

from __future__ import annotations

import sys

from playwright.sync_api import sync_playwright


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8790/"
    out = sys.argv[2] if len(sys.argv) > 2 else "shot.png"
    w = int(sys.argv[3]) if len(sys.argv) > 3 else 1440
    h = int(sys.argv[4]) if len(sys.argv) > 4 else 1000
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": w, "height": h}, device_scale_factor=2)
        pg.goto(url, wait_until="networkidle")
        pg.wait_for_timeout(1800)
        pg.screenshot(path=out, full_page=True)
        print("saved", out, pg.title())
        b.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
