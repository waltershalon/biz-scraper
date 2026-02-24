"""
Anti-detection helpers for Playwright scraping.

* Rotates realistic user-agent strings
* Randomises viewport dimensions
* Provides human-like delay / scroll / mouse helpers
* CAPTCHA detection
"""

from __future__ import annotations

import asyncio
import random
from typing import Optional

from playwright.async_api import BrowserContext, Page

# ---------------------------------------------------------------------------
# User-Agent pool (Chrome on Win/Mac/Linux — all recent & realistic)
# ---------------------------------------------------------------------------

USER_AGENTS: list[str] = [
    # Chrome 120 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    # Chrome 121 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    # Chrome 120 – macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    # Chrome 121 – macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    # Chrome 119 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
    # Chrome 120 – Linux
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    # Chrome 121 – Linux
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    # Edge 120 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
    # Chrome 118 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36",
    # Chrome 122 – macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    # Chrome 122 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    # Firefox 121 – Windows (for variety)
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
]

# ---------------------------------------------------------------------------
# Known CAPTCHA selectors (Google reCAPTCHA / unusual-traffic page)
# ---------------------------------------------------------------------------

CAPTCHA_SELECTORS: list[str] = [
    "#captcha-form",
    "iframe[src*='recaptcha']",
    "iframe[src*='captcha']",
    "#recaptcha",
    ".g-recaptcha",
    "form[action*='CaptchaRedirect']",
    "#infoDiv",                       # Google "unusual traffic" page
]

CAPTCHA_TEXT_SIGNALS: list[str] = [
    "unusual traffic",
    "not a robot",
    "automated queries",
    "captcha",
    "verify you're human",
    "please verify",
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def random_viewport() -> dict[str, int]:
    """Return a slightly randomised viewport size."""
    width = random.randint(1280, 1920)
    height = random.randint(800, 1080)
    return {"width": width, "height": height}


def pick_user_agent() -> str:
    return random.choice(USER_AGENTS)


async def human_delay(lo: float = 1.0, hi: float = 4.0) -> None:
    """Sleep for a random human-like duration."""
    await asyncio.sleep(random.uniform(lo, hi))


async def human_scroll(page: Page, lo: float = 2.0, hi: float = 5.0) -> None:
    """Scroll down inside the Google Maps results panel with random amount."""
    scroll_px = random.randint(400, 900)
    # The left-side results panel is usually the first scrollable div
    # inside div[role='feed']
    await page.evaluate(
        """(px) => {
            const feed = document.querySelector('div[role="feed"]');
            if (feed) {
                feed.scrollBy(0, px);
            } else {
                window.scrollBy(0, px);
            }
        }""",
        scroll_px,
    )
    await asyncio.sleep(random.uniform(lo, hi))


async def random_mouse_move(page: Page) -> None:
    """Move the mouse to a random spot — helps look human."""
    vp = page.viewport_size or {"width": 1400, "height": 900}
    x = random.randint(100, vp["width"] - 100)
    y = random.randint(100, vp["height"] - 100)
    await page.mouse.move(x, y)
    await asyncio.sleep(random.uniform(0.1, 0.5))


async def detect_captcha(page: Page) -> bool:
    """Return True if a CAPTCHA / unusual-traffic block is detected."""
    # Check selectors
    for sel in CAPTCHA_SELECTORS:
        try:
            el = await page.query_selector(sel)
            if el:
                return True
        except Exception:
            pass

    # Check page text for known signals
    try:
        body_text = (await page.inner_text("body")).lower()
        for signal in CAPTCHA_TEXT_SIGNALS:
            if signal in body_text:
                return True
    except Exception:
        pass

    return False


async def create_stealth_context(
    browser,
    *,
    locale: str = "en-US",
) -> BrowserContext:
    """Create a BrowserContext with stealth settings applied."""
    ua = pick_user_agent()
    vp = random_viewport()

    context = await browser.new_context(
        user_agent=ua,
        viewport=vp,
        locale=locale,
        timezone_id="America/Chicago",
        geolocation=None,
        permissions=[],
        java_script_enabled=True,
        bypass_csp=False,
        ignore_https_errors=False,
    )

    # Apply playwright-stealth patches
    try:
        from playwright_stealth import stealth_async
        page = await context.new_page()
        await stealth_async(page)
        return context
    except ImportError:
        # If stealth package isn't available, proceed without it
        await context.new_page()
        return context
