# ClaimRadar

Automated class action claim discovery, matching, and submission platform.

Scrapes **ClassAction.org** and **ClaimDepot.com**, extracts structured data with Claude AI, stores eligibility embeddings in pgvector, and matches users to claims they qualify for.

---

## Architecture

```
ClassAction.org  ──┐
                   ├──► Scraper ──► Raw DB ──► AI Extraction ──► Claims + Vectors
ClaimDepot.com   ──┘                                                    │
                                                                        ▼
User Profile ──────────────────────────────────────────────► Eligibility Matcher
                                                                        │
                                                                        ▼
                                                            User Claim Feed ──► API
```

---

## Prerequisites

- Docker + Docker Compose
- Python 3.11+ (for local/CLI usage)
- An **Anthropic API key** (Claude for extraction)
- An **OpenAI API key** (text-embedding-3-small for vectors)

---

## Quick Start (Docker — recommended)

### 1. Clone and configure

```bash
git clone <your-repo>
cd claimradar

cp .env.example .env
# Edit .env and add your ANTHROPIC_API_KEY and OPENAI_API_KEY
nano .env
```

### 2. Start all services

```bash
docker-compose up --build
```

This starts:
- **PostgreSQL** with pgvector on port 5432
- **Redis** on port 6379
- **API** (FastAPI) on port 8000
- **Celery Worker** (processes pipeline tasks)
- **Celery Beat** (schedules daily scraping)

### 3. Verify it's running

```bash
curl http://localhost:8000/health
# {"status":"ok"}

curl http://localhost:8000/admin/stats
# {"raw_claims":0,"pending":0,"claims":0,"users":0,"matches":0,"submissions":0}
```

---

## Running the Pipeline

### Option A: API triggers (curl)

```bash
# Trigger scraping
curl -X POST "http://localhost:8000/admin/scrape?source=all"

# Trigger AI extraction (after scraping)
curl -X POST http://localhost:8000/admin/extract

# Run matching for all users (after extraction)
curl -X POST http://localhost:8000/admin/match-all

# Check stats
curl http://localhost:8000/admin/stats
```

### Option B: CLI (local Python)

```bash
# Install dependencies
pip install -r api/requirements.txt

# Run individual steps
python scripts/run.py scrape              # scrape both sites
python scripts/run.py scrape classaction  # only ClassAction.org
python scripts/run.py scrape claimdepot   # only ClaimDepot.com
python scripts/run.py extract             # AI extraction + embedding
python scripts/run.py match-all           # match all users
python scripts/run.py stats               # print DB counts

# Full pipeline in one command
python scripts/run.py full
```

### Option C: Celery (automatic daily)

Celery Beat runs these automatically on schedule:
- **2:00am** — Scrape ClassAction.org
- **2:30am** — Scrape ClaimDepot.com
- **3:00am** — AI extraction + embedding
- **4:00am** — Match all users

Run workers manually:
```bash
# Start worker
celery -A api.tasks worker --loglevel=info

# Start scheduler
celery -A api.tasks beat --loglevel=info
```

---

## API Usage

### Create a user

```bash
curl -X POST http://localhost:8000/users \
  -H "Content-Type: application/json" \
  -d '{
    "email": "john@example.com",
    "full_name": "John Doe",
    "locations": ["California", "Texas"],
    "purchase_history": ["Samsung", "Toyota", "LastPass"],
    "devices": ["iPhone", "Samsung Galaxy"],
    "data_breach_emails": ["john@example.com"],
    "employment_history": ["Amazon", "Walmart"]
  }'
```

### Get matched claims for a user

```bash
USER_ID="<uuid-from-above>"

curl "http://localhost:8000/users/$USER_ID/matches"
```

### Refresh matches (re-run matching)

```bash
curl -X POST "http://localhost:8000/users/$USER_ID/matches/refresh"
```

### Submit a claim

```bash
curl -X POST "http://localhost:8000/users/$USER_ID/submissions" \
  -H "Content-Type: application/json" \
  -d '{
    "claim_id": "<claim-uuid>",
    "submission_type": "manual",
    "form_data": {"name": "John Doe", "email": "john@example.com"}
  }'
```

### Browse all claims

```bash
# All open settlements
curl "http://localhost:8000/claims?stage=settlement"

# No-proof-required claims
curl "http://localhost:8000/claims?no_proof=true"

# Data breach claims
curl "http://localhost:8000/claims?category=data_breach"
```

---

## Database Access

```bash
# Connect to Postgres inside Docker
docker-compose exec postgres psql -U claimradar -d claimradar

# Useful queries
SELECT source, COUNT(*), status FROM raw_claims GROUP BY source, status;
SELECT title, deadline, payout_max FROM claims ORDER BY deadline NULLS LAST LIMIT 20;
SELECT u.email, COUNT(m.id) AS matches FROM users u
  LEFT JOIN user_claim_matches m ON m.user_id = u.id
  GROUP BY u.email;
```

---

## Project Structure

```
claimradar/
├── docker-compose.yml
├── .env.example
│
├── db/
│   └── init.sql              # PostgreSQL schema with pgvector
│
├── scraper/
│   ├── classaction_scraper.py
│   └── claimdepot_scraper.py
│
├── pipeline/
│   └── extraction.py         # Claude AI extraction + OpenAI embedding
│
├── matching/
│   └── matcher.py            # Vector similarity + rule-based eligibility
│
├── api/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── main.py               # FastAPI app
│   └── tasks.py              # Celery scheduled jobs
│
└── scripts/
    └── run.py                # CLI for manual pipeline runs
```

---

## Environment Variables

| Variable | Description |
|----------|-------------|
| `DATABASE_URL` | PostgreSQL connection string |
| `REDIS_URL` | Redis connection string |
| `ANTHROPIC_API_KEY` | Claude API key (extraction) |
| `OPENAI_API_KEY` | OpenAI key (embeddings) |

---

## Stopping / Resetting

```bash
# Stop all containers
docker-compose down

# Stop and wipe database (full reset)
docker-compose down -v
```
