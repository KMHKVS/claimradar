"""
ClaimRadar API
FastAPI app exposing REST endpoints for users, claims, matches, submissions
"""

import sys, os
sys.path.insert(0, "/pipeline")
sys.path.insert(0, "/scraper")
sys.path.insert(0, "/matching")

from contextlib import asynccontextmanager
import asyncpg
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr
from typing import Optional
import os

DATABASE_URL = os.environ["DATABASE_URL"]
db_pool = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global db_pool
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
    yield
    await db_pool.close()


app = FastAPI(title="ClaimRadar API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Schemas ────────────────────────────────────────────────────────────────

class UserCreate(BaseModel):
    email: EmailStr
    full_name: Optional[str] = None
    locations: list[str] = []
    purchase_history: list[str] = []
    devices: list[str] = []
    data_breach_emails: list[str] = []
    employment_history: list[str] = []

class UserUpdate(BaseModel):
    locations: Optional[list[str]] = None
    purchase_history: Optional[list[str]] = None
    devices: Optional[list[str]] = None
    data_breach_emails: Optional[list[str]] = None
    employment_history: Optional[list[str]] = None

class SubmissionCreate(BaseModel):
    claim_id: str
    submission_type: str = "manual"   # auto | manual | assisted
    form_data: dict = {}


# ─── Health ─────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok"}


# ─── Users ──────────────────────────────────────────────────────────────────

@app.post("/users", status_code=201)
async def create_user(body: UserCreate):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO users (email, full_name, locations, purchase_history,
                               devices, data_breach_emails, employment_history)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT (email) DO UPDATE SET full_name = EXCLUDED.full_name
            RETURNING id, email, created_at
            """,
            body.email, body.full_name, body.locations, body.purchase_history,
            body.devices, body.data_breach_emails, body.employment_history,
        )
    return dict(row)


@app.get("/users/{user_id}")
async def get_user(user_id: str):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, email, full_name, locations, purchase_history, "
            "devices, employment_history, subscription_tier, created_at "
            "FROM users WHERE id = $1", user_id
        )
    if not row:
        raise HTTPException(404, "User not found")
    return dict(row)


@app.patch("/users/{user_id}")
async def update_user(user_id: str, body: UserUpdate):
    updates = {k: v for k, v in body.dict().items() if v is not None}
    if not updates:
        raise HTTPException(400, "No fields to update")

    set_clause = ", ".join(f"{k} = ${i+2}" for i, k in enumerate(updates))
    async with db_pool.acquire() as conn:
        await conn.execute(
            f"UPDATE users SET {set_clause}, profile_vector = NULL, updated_at = NOW() WHERE id = $1",
            user_id, *updates.values()
        )
    return {"updated": True}


# ─── Claims ─────────────────────────────────────────────────────────────────

@app.get("/claims")
async def list_claims(
    stage: Optional[str] = None,
    category: Optional[str] = None,
    no_proof: Optional[bool] = None,
    limit: int = 50,
    offset: int = 0,
):
    filters = ["1=1"]
    params = []
    i = 1

    if stage:
        filters.append(f"stage = ${i}"); params.append(stage); i += 1
    if category:
        filters.append(f"$%s = ANY(categories)" % i); params.append(category); i += 1
    if no_proof is not None:
        filters.append(f"no_proof_required = ${i}"); params.append(no_proof); i += 1

    where = " AND ".join(filters)
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT id, title, defendant, stage, deadline,
                   payout_min, payout_max, no_proof_required,
                   categories, source, source_url, claim_portal_url
            FROM claims
            WHERE {where}
              AND (deadline IS NULL OR deadline >= CURRENT_DATE)
            ORDER BY deadline ASC NULLS LAST
            LIMIT ${i} OFFSET ${i+1}
            """,
            *params, limit, offset
        )
    return [dict(r) for r in rows]


@app.get("/claims/{claim_id}")
async def get_claim(claim_id: str):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM claims WHERE id = $1", claim_id)
    if not row:
        raise HTTPException(404, "Claim not found")
    r = dict(row)
    r.pop("eligibility_vector", None)
    return r


# ─── Matches ────────────────────────────────────────────────────────────────

@app.get("/users/{user_id}/matches")
async def get_user_matches(user_id: str, background_tasks: BackgroundTasks, status: str = "new"):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.id, m.match_score, m.match_reasons, m.status, m.matched_at,
                   c.title, c.defendant, c.stage, c.deadline,
                   c.payout_min, c.payout_max, c.no_proof_required,
                   c.categories, c.claim_portal_url, c.source_url
            FROM user_claim_matches m
            JOIN claims c ON c.id = m.claim_id
            WHERE m.user_id = $1 AND m.status = $2
            ORDER BY m.match_score DESC
            LIMIT 100
            """,
            user_id, status
        )

    # If no matches yet, trigger matching in background
    if not rows:
        background_tasks.add_task(_run_matching, user_id)
        return {"status": "matching_in_progress", "matches": []}

    return {"matches": [dict(r) for r in rows]}


@app.post("/users/{user_id}/matches/refresh")
async def refresh_matches(user_id: str, background_tasks: BackgroundTasks):
    background_tasks.add_task(_run_matching, user_id)
    return {"status": "matching_started"}


@app.patch("/users/{user_id}/matches/{match_id}")
async def update_match_status(user_id: str, match_id: str, status: str):
    if status not in ("viewed", "dismissed", "submitted"):
        raise HTTPException(400, "Invalid status")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_claim_matches SET status = $1 WHERE id = $2 AND user_id = $3",
            status, match_id, user_id
        )
    return {"updated": True}


# ─── Submissions ────────────────────────────────────────────────────────────

@app.post("/users/{user_id}/submissions", status_code=201)
async def create_submission(user_id: str, body: SubmissionCreate):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO claim_submissions (user_id, claim_id, submission_type, form_data)
            VALUES ($1, $2, $3, $4)
            RETURNING id, status, submitted_at
            """,
            user_id, body.claim_id, body.submission_type, body.form_data
        )
        # Update match status
        await conn.execute(
            """
            UPDATE user_claim_matches SET status = 'submitted'
            WHERE user_id = $1 AND claim_id = $2
            """,
            user_id, body.claim_id
        )
    return dict(row)


@app.get("/users/{user_id}/submissions")
async def list_submissions(user_id: str):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.id, s.submission_type, s.status, s.submitted_at,
                   c.title, c.defendant, c.payout_max
            FROM claim_submissions s
            JOIN claims c ON c.id = s.claim_id
            WHERE s.user_id = $1
            ORDER BY s.submitted_at DESC
            """,
            user_id
        )
    return [dict(r) for r in rows]


# ─── Admin / Pipeline triggers ──────────────────────────────────────────────

@app.post("/admin/scrape")
async def trigger_scrape(background_tasks: BackgroundTasks, source: str = "all"):
    from tasks import run_scrapers
    background_tasks.add_task(run_scrapers, source)
    return {"status": "scraping_started", "source": source}


@app.post("/admin/extract")
async def trigger_extraction(background_tasks: BackgroundTasks):
    from tasks import run_extraction
    background_tasks.add_task(run_extraction)
    return {"status": "extraction_started"}


@app.post("/admin/match-all")
async def trigger_match_all(background_tasks: BackgroundTasks):
    from tasks import run_match_all
    background_tasks.add_task(run_match_all)
    return {"status": "matching_started"}


@app.get("/admin/stats")
async def get_stats():
    async with db_pool.acquire() as conn:
        stats = await conn.fetchrow(
            """
            SELECT
                (SELECT COUNT(*) FROM raw_claims) AS raw_claims,
                (SELECT COUNT(*) FROM raw_claims WHERE status = 'pending_extraction') AS pending,
                (SELECT COUNT(*) FROM claims) AS claims,
                (SELECT COUNT(*) FROM users) AS users,
                (SELECT COUNT(*) FROM user_claim_matches) AS matches,
                (SELECT COUNT(*) FROM claim_submissions) AS submissions
            """
        )
    return dict(stats)


# ─── Background helpers ─────────────────────────────────────────────────────

async def _run_matching(user_id: str):
    from matching.matcher import EligibilityMatcher
    matcher = EligibilityMatcher(db_pool)
    await matcher.match_user(user_id)
