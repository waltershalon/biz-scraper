"""
Google Maps scraper powered by Playwright (headless Chromium).

Flow
----
1.  Navigate to  google.com/maps/search/{category}+in+{location}
2.  Wait for the results feed to load.
3.  Scroll the left-side panel N times to accumulate listings.
4.  For each listing card, extract preview data (name, rating, etc.)
5.  Click into each listing for full details (phone, website, hours …)
    — each click respects the rate-limiter interval.
6.  Store every result immediately in SQLite (crash-safe).

Also supports **area gridding**: splitting a large city search into
multiple ZIP-code-targeted queries.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

from playwright.async_api import async_playwright, Page, Browser

from core.stealth import (
    create_stealth_context,
    detect_captcha,
    human_delay,
    human_scroll,
    random_mouse_move,
)
from core.storage import Storage
from core.throttle import RateLimiter
from utils.config import Config

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# CSS selectors (Google Maps, subject to change)
# ------------------------------------------------------------------

SEL_FEED = 'div[role="feed"]'
SEL_RESULT_CARDS = 'div[role="feed"] > div > div > a'
SEL_RESULT_LINKS = 'div[role="feed"] a[href*="/maps/place/"]'
SEL_TITLE = 'h1'
SEL_RATING = 'div[role="img"][aria-label*="star"]'
SEL_REVIEW_COUNT = 'span[aria-label*="review"]'
SEL_ADDRESS = 'button[data-item-id="address"]'
SEL_PHONE = 'button[data-item-id*="phone"]'
SEL_WEBSITE = 'a[data-item-id="authority"]'
SEL_HOURS = 'div[aria-label*="hour" i]'
SEL_CATEGORY = 'button[jsaction*="category"]'
SEL_PRICE = 'span[aria-label*="Price"]'
SEL_PLUS_CODE = 'button[data-item-id="oloc"]'
SEL_BACK_BTN = 'button[aria-label="Back"]'


# ------------------------------------------------------------------
# Parsing helpers
# ------------------------------------------------------------------

_FLOAT_RE = re.compile(r"(\d+\.?\d*)")
_INT_RE = re.compile(r"(\d[\d,]*)")


def _parse_float(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    m = _FLOAT_RE.search(text)
    return float(m.group(1)) if m else None


def _parse_int(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    m = _INT_RE.search(text)
    return int(m.group(1).replace(",", "")) if m else None


async def _safe_text(page: Page, selector: str) -> Optional[str]:
    """Return innerText of *first* match, or None."""
    try:
        el = await page.query_selector(selector)
        if el:
            return (await el.inner_text()).strip()
    except Exception:
        pass
    return None


async def _safe_attr(page: Page, selector: str, attr: str) -> Optional[str]:
    try:
        el = await page.query_selector(selector)
        if el:
            return await el.get_attribute(attr)
    except Exception:
        pass
    return None


# ------------------------------------------------------------------
# Core scrape logic
# ------------------------------------------------------------------

async def _extract_listing_detail(page: Page) -> Dict[str, Any]:
    """
    With a listing detail pane open, extract every field we can find.
    """
    await human_delay(1.5, 3.0)

    name = await _safe_text(page, SEL_TITLE)

    # Rating
    rating_label = await _safe_attr(page, SEL_RATING, "aria-label")
    google_rating = _parse_float(rating_label)

    # Review count
    review_text = await _safe_attr(page, SEL_REVIEW_COUNT, "aria-label")
    review_count = _parse_int(review_text)

    # Address
    address = await _safe_text(page, SEL_ADDRESS)

    # Phone
    phone = await _safe_text(page, SEL_PHONE)

    # Website
    website_url = await _safe_attr(page, SEL_WEBSITE, "href")

    # Hours
    hours_text = await _safe_text(page, SEL_HOURS)
    hours = {}
    if hours_text:
        # Attempt to grab the expanded hours table
        try:
            # Click to expand hours if collapsed
            hours_el = await page.query_selector(
                'div[aria-label*="hour" i]'
            )
            if hours_el:
                await hours_el.click()
                await human_delay(0.5, 1.0)
                rows = await page.query_selector_all(
                    'table[class*="hour"] tr, div[aria-label*="hour"] table tr'
                )
                for row in rows:
                    cells = await row.query_selector_all("td")
                    if len(cells) >= 2:
                        day = (await cells[0].inner_text()).strip()
                        time_val = (await cells[1].inner_text()).strip()
                        hours[day] = time_val
        except Exception:
            hours = {"raw": hours_text}

    # Category / type
    category_text = await _safe_text(page, SEL_CATEGORY)
    business_types = [category_text] if category_text else []

    # Price level
    price_level = await _safe_text(page, SEL_PRICE)

    # Plus code
    plus_code = await _safe_text(page, SEL_PLUS_CODE)

    # Try to get lat/lng from the URL
    lat, lng = None, None
    try:
        url = page.url
        coord_match = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)", url)
        if coord_match:
            lat = float(coord_match.group(1))
            lng = float(coord_match.group(2))
    except Exception:
        pass

    return {
        "name": name,
        "address": address,
        "lat": lat,
        "lng": lng,
        "phone": phone,
        "website_url": website_url,
        "google_rating": google_rating,
        "review_count": review_count or 0,
        "business_types": business_types,
        "hours": hours,
        "price_level": price_level,
        "plus_code": plus_code,
    }


def _bbox_to_zoom(bbox: Dict[str, float]) -> int:
    """Estimate a Google Maps zoom level from a bounding box."""
    lat_span = abs(bbox["north"] - bbox["south"])
    lng_span = abs(bbox["east"] - bbox["west"])
    span = max(lat_span, lng_span)
    if span <= 0:
        return 15
    # Rough heuristic: zoom ≈ log2(360/span), clamped 10-18
    zoom = int(math.log2(360 / span))
    return max(10, min(zoom, 18))


def subdivide_bbox(
    bbox: Dict[str, float],
    max_span_deg: float = 0.04,
) -> List[Dict[str, float]]:
    """
    Split a bounding box into a grid of smaller boxes.

    Each sub-box spans at most *max_span_deg* degrees (~4.4 km at equator).
    Small areas return a single-element list (no subdivision).
    """
    s, w, n, e = bbox["south"], bbox["west"], bbox["north"], bbox["east"]
    lat_span = n - s
    lng_span = e - w

    rows = max(1, math.ceil(lat_span / max_span_deg))
    cols = max(1, math.ceil(lng_span / max_span_deg))

    d_lat = lat_span / rows
    d_lng = lng_span / cols

    cells: List[Dict[str, float]] = []
    for r in range(rows):
        for c in range(cols):
            cells.append({
                "south": s + r * d_lat,
                "north": s + (r + 1) * d_lat,
                "west": w + c * d_lng,
                "east": w + (c + 1) * d_lng,
            })
    return cells


async def scrape_google_maps(
    query: str,
    location: str,
    scroll_iterations: int,
    rate_limiter: RateLimiter,
    storage: Storage,
    job_id: Optional[int] = None,
    bbox: Optional[Dict[str, float]] = None,
    headless: bool = True,
    on_progress: Optional[Callable[[str], None]] = None,
    on_captcha: Optional[Callable[[], None]] = None,
) -> List[Dict[str, Any]]:
    """
    Main entry point.  Returns a list of business dicts saved to the DB.

    Parameters
    ----------
    query       : business category, e.g. "plumber"
    location    : e.g. "Austin TX"
    scroll_iterations : how many times to scroll the results panel
    rate_limiter: the Google-Maps RateLimiter instance
    storage     : Storage singleton
    job_id      : FK for the jobs table
    bbox        : optional bounding box dict {south, west, north, east}.
                  When provided, searches use coordinate-based URLs and
                  large areas are automatically subdivided into a grid.
    headless    : run Chromium headless
    on_progress : callback(status_string)
    on_captcha  : callback() when a CAPTCHA is detected
    """

    # ── Build search URL(s) ──────────────────────────────────────
    # If a bbox is provided, build coordinate-based URL(s).
    # Large bboxes get subdivided so each sub-search covers ~4 km².
    search_cells: List[Optional[Dict[str, float]]] = [None]  # default: single text search

    if bbox:
        cells = subdivide_bbox(bbox)
        search_cells = cells
        logger.info("Bbox provided — subdivided into %d cell(s)", len(cells))

    if not bbox:
        search_url = (
            f"https://www.google.com/maps/search/"
            f"{quote_plus(query)}+in+{quote_plus(location)}"
        )
    else:
        search_url = "(coordinate-based, per cell)"

    logger.info("=" * 60)
    logger.info("STARTING SCRAPE JOB")
    logger.info("  Query:      %s", query)
    logger.info("  Location:   %s", location)
    logger.info("  Bbox:       %s", bbox)
    logger.info("  Grid cells: %d", len(search_cells))
    logger.info("  Scrolls:    %d", scroll_iterations)
    logger.info("  Headless:   %s", headless)
    logger.info("  Search URL: %s", search_url)
    logger.info("=" * 60)

    results: List[Dict[str, Any]] = []
    captcha_hit = False

    async with async_playwright() as pw:
        logger.info("[1/5] Launching Chromium browser...")
        browser: Browser = await pw.chromium.launch(headless=headless)
        context = await create_stealth_context(browser)
        pages = context.pages
        page: Page = pages[0] if pages else await context.new_page()
        logger.info("[1/5] Browser launched. Page ready.")

        try:
            # ── Loop over grid cells (1 cell for text search) ─────
            for cell_idx, cell in enumerate(search_cells):
                if captcha_hit or rate_limiter.budget_exhausted:
                    break

                # Build URL for this cell
                if cell is not None:
                    clat = (cell["south"] + cell["north"]) / 2
                    clng = (cell["west"] + cell["east"]) / 2
                    zoom = _bbox_to_zoom(cell)
                    cell_url = (
                        f"https://www.google.com/maps/search/"
                        f"{quote_plus(query)}/@{clat},{clng},{zoom}z"
                    )
                    cell_label = f"cell {cell_idx + 1}/{len(search_cells)}"
                else:
                    cell_url = (
                        f"https://www.google.com/maps/search/"
                        f"{quote_plus(query)}+in+{quote_plus(location)}"
                    )
                    cell_label = "text search"

                # ── Navigate to search ────────────────────────────
                if on_progress:
                    on_progress(f"Loading {cell_label}: {query}")

                logger.info("[2/5] Navigating (%s)...", cell_label)
                logger.info("  URL: %s", cell_url)
                await rate_limiter.async_wait()
                await page.goto(cell_url, wait_until="domcontentloaded", timeout=30_000)
                rate_limiter.record_request("scrape", cell_url, "loaded")
                logger.info("[2/5] Page loaded. Current URL: %s", page.url)

                logger.info("[2/5] Waiting for page to settle...")
                await human_delay(3.0, 5.0)

                if await detect_captcha(page):
                    logger.warning("CAPTCHA detected on initial load!")
                    if on_captcha:
                        on_captcha()
                    captcha_hit = True
                    break
                logger.info("[2/5] No CAPTCHA detected. Proceeding.")

                # ── Scroll the results feed ───────────────────────
                logger.info("[3/5] Scrolling results feed (%d iterations)...", scroll_iterations)
                for scroll_i in range(scroll_iterations):
                    if on_progress:
                        on_progress(
                            f"{cell_label} — scrolling ({scroll_i + 1}/{scroll_iterations})"
                        )
                    logger.info("  Scroll %d/%d", scroll_i + 1, scroll_iterations)
                    await human_scroll(
                        page,
                        lo=Config.SCROLL_PAUSE_MIN,
                        hi=Config.SCROLL_PAUSE_MAX,
                    )
                    await random_mouse_move(page)

                    if await detect_captcha(page):
                        logger.warning("CAPTCHA during scroll %d!", scroll_i + 1)
                        if on_captcha:
                            on_captcha()
                        captcha_hit = True
                        break

                if captcha_hit:
                    break

                # ── Collect listing links ─────────────────────────
                logger.info("[4/5] Collecting listing URLs...")
                link_elements = await page.query_selector_all(SEL_RESULT_LINKS)
                hrefs: list[str] = []
                seen: set[str] = set()
                for el in link_elements:
                    href = await el.get_attribute("href")
                    if href and href not in seen:
                        seen.add(href)
                        hrefs.append(href)

                if on_progress:
                    on_progress(f"{cell_label} — {len(hrefs)} listings found")

                logger.info("[4/5] Collected %d unique listing URLs", len(hrefs))
                for i, h in enumerate(hrefs):
                    logger.info("  [%d] %s", i + 1, h[:120])

                # ── Visit each listing ────────────────────────────
                logger.info("[5/5] Visiting each listing for details...")
                for idx, href in enumerate(hrefs):
                    if rate_limiter.budget_exhausted:
                        logger.warning("Budget exhausted at listing %d", idx)
                        break

                    if on_progress:
                        on_progress(
                            f"{cell_label} — listing {idx + 1}/{len(hrefs)}"
                        )

                    logger.info("  --- Listing %d/%d ---", idx + 1, len(hrefs))
                    logger.info("  Waiting for rate limiter...")
                    await rate_limiter.async_wait()

                    try:
                        logger.info("  Loading: %s", href[:120])
                        await page.goto(href, wait_until="domcontentloaded", timeout=30_000)
                        rate_limiter.record_request("scrape", href, "loaded")
                        logger.info("  Page loaded. URL: %s", page.url[:120])
                    except Exception as exc:
                        logger.error("  FAILED to load listing: %s", exc)
                        rate_limiter.record_request("scrape", href, "error")
                        continue

                    await human_delay(1.5, 3.0)

                    if await detect_captcha(page):
                        logger.warning("  CAPTCHA at listing %d!", idx + 1)
                        if on_captcha:
                            on_captcha()
                        captcha_hit = True
                        break

                    biz = await _extract_listing_detail(page)
                    biz["job_id"] = job_id

                    if not biz.get("name"):
                        logger.warning("  SKIPPED — no name extracted")
                        continue

                    storage.upsert_business(biz)
                    results.append(biz)
                    logger.info(
                        "  ✓ Saved: %s | %s | Phone: %s | Website: %s | Rating: %s (%s reviews)",
                        biz.get("name", "?"),
                        biz.get("address", "?"),
                        biz.get("phone", "—"),
                        "yes" if biz.get("website_url") else "no",
                        biz.get("google_rating", "?"),
                        biz.get("review_count", 0),
                    )

        except Exception as exc:
            logger.error("Scrape failed: %s", exc, exc_info=True)
            raise
        finally:
            await context.close()
            await browser.close()

    logger.info("=" * 60)
    logger.info("SCRAPE COMPLETE — %d businesses saved", len(results))
    logger.info("=" * 60)

    return results


# ------------------------------------------------------------------
# Area-gridding helper
# ------------------------------------------------------------------

def generate_grid_queries(
    category: str,
    city: str,
    state: str,
    zip_codes: List[str],
) -> List[tuple[str, str]]:
    """
    Generate (query, location) pairs for ZIP-code based area gridding.

    Example
    -------
    >>> generate_grid_queries("hair salon", "Phoenix", "AZ", ["85001","85003"])
    [("hair salon", "Phoenix AZ 85001"), ("hair salon", "Phoenix AZ 85003")]
    """
    return [
        (category, f"{city} {state} {z}")
        for z in zip_codes
    ]
