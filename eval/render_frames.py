"""Render the two dashboard states the harness streams as screen frames.

Chromium screenshots of app/static/dashboard.html at 1280x720, saved as JPEG
quality 80 (Google's screen-share guidance: up to 1280 px, quality 0.8).
Requires: pip install playwright && playwright install chromium
"""

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.dashboard_data import build  # noqa: E402

OUT = ROOT / "eval" / "frames"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    data = build()
    page_url = (ROOT / "app" / "static" / "dashboard.html").as_uri()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 720}, device_scale_factor=1)
        page.add_init_script(f"window.DASHBOARD_DATA = {json.dumps(data)};")
        for key in ("initial", "final"):
            page.goto(f"{page_url}?period={key}")
            page.wait_for_function(f"window.CURRENT_PERIOD === '{key}'")
            page.evaluate("document.fonts.ready")  # vendored Barlow fonts, no network
            path = OUT / f"{key}.jpg"
            page.screenshot(path=str(path), type="jpeg", quality=80)
            print(path.name, path.stat().st_size, "bytes")
        browser.close()


if __name__ == "__main__":
    main()
