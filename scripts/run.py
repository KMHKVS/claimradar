#!/usr/bin/env python3
"""
ClaimRadar CLI — run pipeline steps manually without Docker
Usage:
    python scripts/run.py scrape            # scrape both sources
    python scripts/run.py scrape classaction
    python scripts/run.py scrape claimdepot
    python scripts/run.py extract           # AI extraction + embedding
    python scripts/run.py match <user_id>   # match one user
    python scripts/run.py match-all         # match all users
    python scripts/run.py full              # full pipeline
"""

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../pipeline"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../scraper"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../matching"))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), "../.env"))

import asyncpg

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cli")


async def get_pool():
    url = os.environ.get("DATABASE_URL", "postgresql://claimradar:claimradar@localhost:5432/claimradar")
    return await asyncpg.create_pool(url, min_size=1, max_size=5)


async def cmd_scrape(source="all"):
    pool = await get_pool()
    if source in ("all", "classaction"):
        logger.info("Scraping ClassAction.org...")
        from classaction_scraper import ClassActionScraper
        async with ClassActionScraper(pool) as s:
            r = await s.run()
        logger.info(f"ClassAction.org result: {r}")

    if source in ("all", "claimdepot"):
        logger.info("Scraping ClaimDepot.com...")
        from claimdepot_scraper import ClaimDepotScraper
        async with ClaimDepotScraper(pool) as s:
            r = await s.run()
        logger.info(f"ClaimDepot.com result: {r}")

    await pool.close()


async def cmd_extract():
    pool = await get_pool()
    from extraction import ExtractionPipeline
    logger.info("Running extraction pipeline...")
    p = ExtractionPipeline(pool)
    r = await p.run_batch(batch_size=50)
    logger.info(f"Extraction result: {r}")
    await pool.close()


async def cmd_match(user_id=None):
    pool = await get_pool()
    from matcher import EligibilityMatcher
    m = EligibilityMatcher(pool)
    if user_id:
        logger.info(f"Matching user {user_id}...")
        matches = await m.match_user(user_id)
        logger.info(f"Found {len(matches)} matches")
        for match in matches[:10]:
            logger.info(f"  {match.score:.2f} - {match.claim_id} ({match.reasons})")
    else:
        logger.info("Matching all users...")
        r = await m.run_daily_batch()
        logger.info(f"Match-all result: {r}")
    await pool.close()


async def cmd_stats():
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT
                (SELECT COUNT(*) FROM raw_claims) AS raw_claims,
                (SELECT COUNT(*) FROM raw_claims WHERE status = 'pending_extraction') AS pending,
                (SELECT COUNT(*) FROM claims) AS claims,
                (SELECT COUNT(*) FROM users) AS users,
                (SELECT COUNT(*) FROM user_claim_matches) AS matches
        """)
    logger.info(f"Stats: {dict(row)}")
    await pool.close()


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(0)

    cmd = args[0]

    if cmd == "scrape":
        source = args[1] if len(args) > 1 else "all"
        asyncio.run(cmd_scrape(source))
    elif cmd == "extract":
        asyncio.run(cmd_extract())
    elif cmd == "match":
        user_id = args[1] if len(args) > 1 else None
        asyncio.run(cmd_match(user_id))
    elif cmd == "match-all":
        asyncio.run(cmd_match(None))
    elif cmd == "full":
        async def full():
            await cmd_scrape("all")
            await cmd_extract()
            await cmd_match(None)
        asyncio.run(full())
    elif cmd == "stats":
        asyncio.run(cmd_stats())
    else:
        print(f"Unknown command: {cmd}")
        print(__doc__)
        sys.exit(1)
