"""
Website enrichment — lightweight httpx-based crawler.

For each business with a website URL:
  1. HEAD  → check if site is live
  2. GET /  → parse homepage for emails & social links
  3. GET /contact, /about, /contact-us  → parse for more emails
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from core.storage import Storage
from core.throttle import RateLimiter
from utils.config import Config

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Patterns
# ------------------------------------------------------------------

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")

SOCIAL_DOMAINS: dict[str, str] = {
    "facebook.com": "facebook",
    "fb.com": "facebook",
    "instagram.com": "instagram",
    "linkedin.com": "linkedin",
    "tiktok.com": "tiktok",
    "yelp.com": "yelp",
    "twitter.com": "twitter",
    "x.com": "twitter",
    "youtube.com": "youtube",
}

JUNK_EMAIL_DOMAINS: set[str] = {
    "example.com", "sentry.io", "wixpress.com", "w3.org",
    "schema.org", "googleapis.com", "cloudflare.com",
    "wordpress.org", "gravatar.com", "jquery.com",
}


def _is_junk_email(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(j in domain for j in JUNK_EMAIL_DOMAINS)


def _extract_emails(html: str) -> Set[str]:
    found: Set[str] = set()
    for m in EMAIL_RE.finditer(html):
        addr = m.group(0).lower().rstrip(".")
        if not _is_junk_email(addr):
            found.add(addr)
    return found


def _extract_social_links(soup: BeautifulSoup) -> Dict[str, str]:
    socials: Dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"]
        try:
            host = urlparse(href).netloc.lower().lstrip("www.")
        except Exception:
            continue
        for dom, platform in SOCIAL_DOMAINS.items():
            if dom in host and platform not in socials:
                socials[platform] = href
                break
    return socials


def _fetch_page(
    client: httpx.Client, url: str, timeout: int
) -> Optional[str]:
    """GET a URL and return HTML body, or None on failure."""
    try:
        resp = client.get(url, timeout=timeout)
        ct = resp.headers.get("content-type", "")
        if resp.status_code < 400 and "text/html" in ct:
            return resp.text
    except (httpx.TimeoutException, httpx.RequestError):
        pass
    except Exception as exc:
        logger.debug("Fetch error for %s: %s", url, exc)
    return None


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------

def enrich_business(
    biz: Dict[str, Any],
    storage: Storage,
    rate_limiter: RateLimiter,
    timeout: int = 10,
) -> Dict[str, Any]:
    """Crawl one business website.  Updates DB and returns result dict."""

    biz_id = biz["id"]
    url = biz.get("website_url")

    if not url:
        storage.update_enrichment(biz_id, False, [], {})
        return {"website_live": False, "emails": [], "social_links": {}}

    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    website_live = False
    all_emails: Set[str] = set()
    all_socials: Dict[str, str] = {}

    with httpx.Client(
        follow_redirects=True,
        headers={"User-Agent": Config.USER_AGENT_ENRICHMENT},
    ) as client:

        # ── HEAD check ────────────────────────────────────────
        rate_limiter.wait()
        try:
            head = client.head(url, timeout=timeout)
            rate_limiter.record_request("enrichment", f"HEAD:{url}", head.status_code)
            if head.status_code < 400:
                website_live = True
        except Exception as exc:
            logger.debug("HEAD failed for %s: %s", url, exc)
            rate_limiter.record_request("enrichment", f"HEAD:{url}", "error")

        if not website_live:
            storage.update_enrichment(biz_id, False, [], {})
            return {"website_live": False, "emails": [], "social_links": {}}

        # ── Pages to crawl ────────────────────────────────────
        pages_to_crawl = [url]
        for path in Config.EXTRA_PATHS:
            pages_to_crawl.append(urljoin(url, path))

        for page_url in pages_to_crawl:
            rate_limiter.wait()
            html = _fetch_page(client, page_url, timeout)
            rate_limiter.record_request(
                "enrichment", f"GET:{page_url}", "ok" if html else "fail"
            )
            if not html:
                continue

            all_emails |= _extract_emails(html)

            soup = BeautifulSoup(html, "html.parser")
            for platform, link in _extract_social_links(soup).items():
                if platform not in all_socials:
                    all_socials[platform] = link

    email_list = sorted(all_emails)
    storage.update_enrichment(biz_id, website_live, email_list, all_socials)

    return {
        "website_live": website_live,
        "emails": email_list,
        "social_links": all_socials,
    }


def enrich_all(
    storage: Storage,
    rate_limiter: RateLimiter,
    timeout: int = 10,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    stop_flag: Optional[Callable[[], bool]] = None,
) -> int:
    """Enrich every un-enriched business.  Returns count enriched."""
    businesses = storage.get_unenriched_businesses()
    total = len(businesses)
    done = 0

    for i, biz in enumerate(businesses):
        if stop_flag and stop_flag():
            break
        try:
            enrich_business(biz, storage, rate_limiter, timeout)
            done += 1
        except Exception as exc:
            logger.error("Enrich failed for %s: %s", biz.get("name"), exc)
        if progress_callback:
            progress_callback(i + 1, total)

    return done
