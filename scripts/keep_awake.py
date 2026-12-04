"""Keep the Streamlit Cloud commission tracker from going to sleep.

Streamlit Community Cloud puts an app to sleep after a stretch with no
visitors, and then shows a "Yes, get this app back up!" button. This opens
the app in a headless browser (a real visit, not just a ping), clicks that
button if the app is asleep, and waits until the app has actually loaded.

Run by .github/workflows/keep-awake.yml on a timer. It reads no data and
never gets past the PIN screen; it only loads the page.

Exit code 0 = app is up. Exit code 1 = the app never loaded, so the GitHub
run fails and GitHub emails you.
"""

import sys
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

APP_URL = "https://commission-tracker-het6wgm32ejrzf4sgfpken.streamlit.app/"
LOAD_TIMEOUT_S = 300  # a cold wake can take a few minutes
STAY_S = 20  # stay on the page so it counts as a visit


def app_loaded(page) -> bool:
    """True once app.py has actually run and drawn something (the PIN box or
    any text), which only happens after a live connection to the server.
    The app sits in an iframe, so check every frame."""
    drawn_by_app = (
        '[data-testid="stTextInput"], [data-testid="stMarkdownContainer"], '
        '[data-testid="stButton"]'
    )
    for frame in page.frames:
        try:
            if frame.locator(drawn_by_app).count() > 0:
                return True
        except Exception:
            pass
    return False


def main() -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(APP_URL, wait_until="domcontentloaded", timeout=90_000)

        # The sleep page is drawn by Streamlit's outer page (not the app's
        # iframe). Match the button by its test id OR its text, in case one
        # of them changes in a Streamlit update.
        button = page.locator(
            '[data-testid^="wakeup-button"], button:has-text("get this app back up")'
        ).first
        try:
            button.wait_for(state="visible", timeout=20_000)
            print("App was asleep. Clicking the wake button.")
            button.click()
        except PlaywrightTimeout:
            print("App was already awake (no wake button).")

        deadline = time.time() + LOAD_TIMEOUT_S
        while time.time() < deadline:
            # The wake button can come back if the first click didn't take.
            try:
                if button.is_visible():
                    print("Wake button still showing. Clicking again.")
                    button.click()
            except Exception:
                pass
            if app_loaded(page):
                waited = int(LOAD_TIMEOUT_S - (deadline - time.time()))
                print(f"App is up (after about {waited}s).")
                page.wait_for_timeout(STAY_S * 1000)
                browser.close()
                return 0
            page.wait_for_timeout(5_000)

        print(f"App did not load within {LOAD_TIMEOUT_S}s.")
        print("Page title:", page.title())
        browser.close()
        return 1


if __name__ == "__main__":
    sys.exit(main())
