"""
ClassAction.org scraper
Targets: /lawsuits (active investigations) and /open-class-action-settlements
"""

import asyncio
import hashlib
import logging
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE = "https://www.classaction.org"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
DELAY = 2.5  # seconds between requests


class ClassActionScraper:
    def __init__(self, db_pool):
        self.db = db_pool
        self.client = None

    async def __aenter__(self):
        self.client = httpx.AsyncClient(headers=HEADERS, timeout=30, follow_redirects=True)
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()

    async def run(self) -> dict:
        results = {"scraped": 0, "new": 0, "errors": 0}
        urls = await self._collect_urls()
        logger.info(f"ClassAction.org: found {len(urls)} pages to scrape")

        for url in urls:
            try:
                new = await self._scrape_page(url)
                results["scraped"] += 1
                results["new"] += 1 if new else 0
                await asyncio.sleep(DELAY)
            except Exception as e:
                logger.error(f"Error scraping {url}: {e}")
                results["errors"] += 1

        return results

    async def _collect_urls(self) -> list[str]:
        urls = []
        for section in ["/open-class-action-settlements", "/list-of-lawsuits"]:
            page = 1
            while True:
                r = await self.client.get(f"{BASE}{section}?page={page}")
                if r.status_code != 200:
                    break
                soup = BeautifulSoup(r.text, "html.parser")

                # Grab all article/settlement links
                links = soup.select("a[href^='/news/'], a[href^='/settlements/']")
                if not links:
                    break

                for a in links:
                    href = a.get("href", "")
                    if href and href not in urls:
                        urls.append(BASE + href if href.startswith("/") else href)

                # Check for next page
                next_btn = soup.select_one("a[rel='next'], .pagination-next")
                if not next_btn:
                    break
                page += 1
                if page > 50:  # safety cap
                    break
                await asyncio.sleep(DELAY)
        return list(set(urls))

    async def _scrape_page(self, url: str) -> bool:
        """Scrape a single claim/settlement page. Returns True if new record."""
        url_hash = hashlib.sha256(url.encode()).hexdigest()

        # Skip if already scraped
        async with self.db.acquire() as conn:
            exists = await conn.fetchval(
                "SELECT 1 FROM raw_claims WHERE source_url = $1", url
            )
            if exists:
                return False

        r = await self.client.get(url)
        if r.status_code != 200:
            return False

        soup = BeautifulSoup(r.text, "html.parser")

        raw_data = {
            "title": _text(soup, "h1"),
            "summary": _text(soup, "article p") or _text(soup, ".summary"),
            "defendant": _extract_defendant(soup),
            "deadline": _text(soup, ".deadline, .claim-deadline, time[class*='deadline']"),
            "payout": _text(soup, ".payout, .settlement-amount, [class*='amount']"),
            "categories": _extract_categories(soup),
            "portal_url": _extract_portal(soup),
            "breadcrumb": [b.text.strip() for b in soup.select(".breadcrumb a")],
        }

        async with self.db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO raw_claims (source, source_url, raw_html, raw_data, status)
                VALUES ($1, $2, $3, $4, 'pending_extraction')
                ON CONFLICT (source_url) DO UPDATE
                  SET raw_data = EXCLUDED.raw_data,
                      scraped_at = NOW(),
                      status = 'pending_extraction'
                """,
                "classaction.org",
                url,
                r.text[:500_000],  # cap at 500KB
                raw_data,
            )
        logger.info(f"Saved: {raw_data.get('title', url)[:80]}")
        return True


def _text(soup, selector) -> str | None:
    el = soup.select_one(selector)
    return el.get_text(strip=True) if el else None


def _extract_defendant(soup) -> str | None:
    for label in soup.find_all(["dt", "strong", "b"]):
        if "defendant" in label.text.lower() or "against" in label.text.lower():
            nxt = label.find_next_sibling()
            if nxt:
                return nxt.text.strip()
    title = _text(soup, "h1") or ""
    if " v. " in title:
        return title.split(" v. ")[-1].strip()
    return None


def _extract_categories(soup) -> list[str]:
    cats = []
    for tag in soup.select(".tag, .category, .badge, [class*='category']"):
        t = tag.text.strip().lower()
        if t:
            cats.append(t)
    return cats[:10]


def _extract_portal(soup) -> str | None:
    for a in soup.select("a"):
        text = a.text.lower()
        if any(kw in text for kw in ["file a claim", "submit claim", "claim now", "file claim"]):
            return a.get("href")
    return None
