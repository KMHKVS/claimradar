"""
ClaimDepot.com scraper
Targets: /settlements — structured settlement pages with eligibility, deadlines, amounts
"""

import asyncio
import hashlib
import logging
import re

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE = "https://www.claimdepot.com"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0 Safari/537.36"
    ),
}
DELAY = 2.0


class ClaimDepotScraper:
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
        urls = await self._collect_settlement_urls()
        logger.info(f"ClaimDepot.com: found {len(urls)} settlement pages")

        for url in urls:
            try:
                new = await self._scrape_settlement(url)
                results["scraped"] += 1
                results["new"] += 1 if new else 0
                await asyncio.sleep(DELAY)
            except Exception as e:
                logger.error(f"Error scraping {url}: {e}")
                results["errors"] += 1

        return results

    async def _collect_settlement_urls(self) -> list[str]:
        urls = []
        r = await self.client.get(f"{BASE}/settlements")
        soup = BeautifulSoup(r.text, "html.parser")

        for a in soup.select("a[href]"):
            href = a["href"]
            if "/settlements/" in href and href != "/settlements":
                full = BASE + href if href.startswith("/") else href
                if full not in urls:
                    urls.append(full)

        # Also grab from paginated listing if it exists
        for page in range(2, 30):
            r = await self.client.get(f"{BASE}/settlements?page={page}")
            if r.status_code != 200:
                break
            soup = BeautifulSoup(r.text, "html.parser")
            new_links = [
                BASE + a["href"]
                for a in soup.select("a[href*='/settlements/']")
                if a["href"] not in urls and a["href"] != "/settlements"
            ]
            if not new_links:
                break
            urls.extend(new_links)
            await asyncio.sleep(DELAY)

        return list(set(urls))

    async def _scrape_settlement(self, url: str) -> bool:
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
        text = soup.get_text(" ", strip=True)

        raw_data = {
            "title":            _text(soup, "h1, .settlement-title"),
            "defendant":        _extract_defendant(soup, text),
            "deadline":         _extract_deadline(soup, text),
            "payout_min":       _extract_payout_min(text),
            "payout_max":       _extract_payout_max(text),
            "no_proof":         _has_no_proof(text),
            "eligibility":      _extract_eligibility(soup),
            "portal_url":       _extract_portal(soup),
            "case_name":        _text(soup, ".case-name, .lawsuit-name"),
            "categories":       _extract_categories(soup, text),
            "stage":            _extract_stage(text),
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
                "claimdepot.com",
                url,
                r.text[:500_000],
                raw_data,
            )
        logger.info(f"Saved: {raw_data.get('title', url)[:80]}")
        return True


def _text(soup, selector) -> str | None:
    el = soup.select_one(selector)
    return el.get_text(strip=True) if el else None


def _extract_defendant(soup, text) -> str | None:
    el = soup.select_one("h1")
    if el:
        t = el.text
        if " v. " in t:
            return t.split(" v. ")[-1].strip()
        if " vs. " in t:
            return t.split(" vs. ")[-1].strip()
    m = re.search(r"against ([A-Z][A-Za-z\s&,\.]+?)(?:\.|,|\n|for)", text)
    return m.group(1).strip() if m else None


def _extract_deadline(soup, text) -> str | None:
    for sel in [".deadline", "time", "[class*='deadline']"]:
        el = soup.select_one(sel)
        if el:
            return el.get_text(strip=True)
    m = re.search(
        r"(?:deadline|claim by|file by|submit by)[:\s]+([A-Z][a-z]+ \d{1,2},? \d{4})",
        text, re.I
    )
    return m.group(1) if m else None


def _extract_payout_min(text) -> float | None:
    m = re.search(r"up to \$?([\d,]+)", text, re.I)
    if m:
        return float(m.group(1).replace(",", ""))
    m = re.search(r"\$([\d,]+)\s*(?:to|-)\s*\$[\d,]+", text)
    if m:
        return float(m.group(1).replace(",", ""))
    return None


def _extract_payout_max(text) -> float | None:
    m = re.search(r"up to \$?([\d,]+)", text, re.I)
    if m:
        return float(m.group(1).replace(",", ""))
    m = re.search(r"\$[\d,]+\s*(?:to|-)\s*\$([\d,]+)", text)
    if m:
        return float(m.group(1).replace(",", ""))
    return None


def _has_no_proof(text) -> bool:
    return "no proof" in text.lower() or "no documentation" in text.lower()


def _extract_eligibility(soup) -> str:
    for sel in [".eligibility", "#eligibility", "[class*='qualify']", "section"]:
        el = soup.select_one(sel)
        if el and len(el.text.strip()) > 50:
            return el.get_text(" ", strip=True)[:2000]
    return ""


def _extract_portal(soup) -> str | None:
    for a in soup.select("a"):
        text = a.text.lower()
        if any(k in text for k in ["file a claim", "file claim", "submit claim", "claim now"]):
            href = a.get("href", "")
            return href if href.startswith("http") else BASE + href
    return None


def _extract_categories(soup, text) -> list[str]:
    cats = []
    keywords = {
        "data_breach": ["data breach", "privacy", "personal information"],
        "product_liability": ["defective", "product", "recall"],
        "employment": ["wage", "overtime", "employment", "worker"],
        "consumer": ["overcharge", "subscription", "billing", "mislead"],
        "securities": ["investor", "stock", "securities", "fraud"],
        "insurance": ["insurance", "policyholder", "coverage"],
    }
    lower = text.lower()
    for cat, kws in keywords.items():
        if any(kw in lower for kw in kws):
            cats.append(cat)
    return cats


def _extract_stage(text) -> str:
    lower = text.lower()
    if "settlement" in lower and ("open" in lower or "file" in lower):
        return "settlement"
    if "investigation" in lower:
        return "investigation"
    if "lawsuit" in lower or "filed" in lower:
        return "lawsuit"
    return "unknown"
