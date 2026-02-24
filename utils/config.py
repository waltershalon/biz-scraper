"""
Configuration for biz-scraper (no API keys required).
All defaults are tuned for safe, slow scraping.
"""

from pathlib import Path


class Config:
    # ── Paths ─────────────────────────────────────────────────────
    PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
    DB_PATH: str = str(PROJECT_ROOT / "biz_scraper.db")

    # ── Google Maps scraping rate limit ───────────────────────────
    SCRAPE_DELAY: int = 10          # seconds between Google Maps page loads
    SCRAPE_DELAY_MIN: int = 5
    SCRAPE_DELAY_MAX: int = 120
    SCRAPE_JITTER: float = 0.10     # ±10 % random jitter on delay
    DAILY_BUDGET: int = 1440        # max scrape actions per day

    # ── Enrichment rate limit ─────────────────────────────────────
    ENRICHMENT_DELAY: int = 3       # seconds between website requests
    REQUEST_TIMEOUT: int = 10       # httpx timeout per request

    # ── Retry / back-off ──────────────────────────────────────────
    MAX_RETRIES: int = 3            # retries before marking job failed
    BACKOFF_BASE: int = 120         # base seconds for exponential backoff

    # ── Playwright / stealth ──────────────────────────────────────
    HEADLESS: bool = True
    SCROLL_PAUSE_MIN: float = 2.0   # seconds between scrolls (randomised)
    SCROLL_PAUSE_MAX: float = 5.0
    ACTION_DELAY_MIN: float = 1.0   # human-like pause between clicks
    ACTION_DELAY_MAX: float = 4.0
    DEFAULT_SCROLL_ITERATIONS: int = 3   # how many times to scroll results

    # ── Enrichment crawl ──────────────────────────────────────────
    EXTRA_PATHS: list = ["/contact", "/about", "/contact-us"]
    USER_AGENT_ENRICHMENT: str = (
        "Mozilla/5.0 (compatible; BizScraper/1.0; +https://example.com/bot)"
    )
