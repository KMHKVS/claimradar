"""
Celery tasks — scheduled pipeline jobs
"""

import asyncio
import logging
import os

import asyncpg
from celery import Celery
from celery.schedules import crontab

logger = logging.getLogger(__name__)

DATABASE_URL = os.environ["DATABASE_URL"]
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")

app = Celery("claimradar", broker=REDIS_URL, backend=REDIS_URL)

app.conf.beat_schedule = {
    "scrape-classaction": {
        "task": "tasks.scrape_classaction",
        "schedule": crontab(hour=2, minute=0),   # 2am daily
    },
    "scrape-claimdepot": {
        "task": "tasks.scrape_claimdepot",
        "schedule": crontab(hour=2, minute=30),
    },
    "extract-claims": {
        "task": "tasks.extract_claims",
        "schedule": crontab(hour=3, minute=0),   # after scrape
    },
    "match-all-users": {
        "task": "tasks.match_all_users",
        "schedule": crontab(hour=4, minute=0),   # after extraction
    },
}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def _get_pool():
    return await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)


@app.task(name="tasks.scrape_classaction")
def scrape_classaction():
    from scraper.classaction_scraper import ClassActionScraper

    async def _run_it():
        pool = await _get_pool()
        async with ClassActionScraper(pool) as scraper:
            result = await scraper.run()
        await pool.close()
        return result

    result = _run(_run_it())
    logger.info(f"ClassAction.org scrape: {result}")
    return result


@app.task(name="tasks.scrape_claimdepot")
def scrape_claimdepot():
    from scraper.claimdepot_scraper import ClaimDepotScraper

    async def _run_it():
        pool = await _get_pool()
        async with ClaimDepotScraper(pool) as scraper:
            result = await scraper.run()
        await pool.close()
        return result

    result = _run(_run_it())
    logger.info(f"ClaimDepot.com scrape: {result}")
    return result


@app.task(name="tasks.extract_claims")
def extract_claims():
    from pipeline.extraction import ExtractionPipeline

    async def _run_it():
        pool = await _get_pool()
        pipeline = ExtractionPipeline(pool)
        result = await pipeline.run_batch(batch_size=50)
        await pool.close()
        return result

    result = _run(_run_it())
    logger.info(f"Extraction: {result}")
    return result


@app.task(name="tasks.match_all_users")
def match_all_users():
    from matching.matcher import EligibilityMatcher

    async def _run_it():
        pool = await _get_pool()
        matcher = EligibilityMatcher(pool)
        result = await matcher.run_daily_batch()
        await pool.close()
        return result

    result = _run(_run_it())
    logger.info(f"Matching: {result}")
    return result


# ── Helper functions called from FastAPI background tasks ──────────────────

async def run_scrapers(source: str = "all"):
    pool = await _get_pool()
    if source in ("all", "classaction"):
        from scraper.classaction_scraper import ClassActionScraper
        async with ClassActionScraper(pool) as s:
            await s.run()
    if source in ("all", "claimdepot"):
        from scraper.claimdepot_scraper import ClaimDepotScraper
        async with ClaimDepotScraper(pool) as s:
            await s.run()
    await pool.close()


async def run_extraction():
    pool = await _get_pool()
    from pipeline.extraction import ExtractionPipeline
    p = ExtractionPipeline(pool)
    await p.run_batch(batch_size=50)
    await pool.close()


async def run_match_all():
    pool = await _get_pool()
    from matching.matcher import EligibilityMatcher
    m = EligibilityMatcher(pool)
    await m.run_daily_batch()
    await pool.close()
