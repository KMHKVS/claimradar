-- Enable pgvector
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- Raw scraped data (before AI extraction)
CREATE TABLE raw_claims (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    source VARCHAR(50) NOT NULL,         -- 'classaction.org' | 'claimdepot.com'
    source_url TEXT UNIQUE NOT NULL,
    raw_html TEXT,
    raw_data JSONB,
    scraped_at TIMESTAMPTZ DEFAULT NOW(),
    status VARCHAR(30) DEFAULT 'pending_extraction'  -- pending_extraction | extracted | failed
);

-- Structured claims (after AI extraction)
CREATE TABLE claims (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    raw_claim_id UUID REFERENCES raw_claims(id),
    title TEXT NOT NULL,
    defendant TEXT,
    case_number TEXT,
    stage VARCHAR(30),                   -- investigation | lawsuit | settlement | closed
    deadline DATE,
    payout_min NUMERIC,
    payout_max NUMERIC,
    no_proof_required BOOLEAN DEFAULT FALSE,
    eligibility_text TEXT,               -- human-readable rules
    eligibility_vector vector(1536),     -- OpenAI embedding for semantic search
    categories TEXT[],                   -- data_breach | product_liability | employment | etc
    claim_portal_url TEXT,
    source VARCHAR(50),
    source_url TEXT,
    extracted_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- Vector index for fast similarity search
CREATE INDEX claims_vec_idx ON claims USING ivfflat (eligibility_vector vector_cosine_ops)
    WITH (lists = 100);

-- Users
CREATE TABLE users (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    email TEXT UNIQUE NOT NULL,
    full_name TEXT,
    locations TEXT[],                    -- states or zip codes
    purchase_history TEXT[],             -- brands/products they've bought
    devices TEXT[],                      -- phone brands, car makes, etc
    data_breach_emails TEXT[],           -- emails that may appear in breaches
    employment_history TEXT[],           -- employers for wage/hour claims
    profile_vector vector(1536),         -- embedding of full user profile
    subscription_tier VARCHAR(20) DEFAULT 'free',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX users_vec_idx ON users USING ivfflat (profile_vector vector_cosine_ops)
    WITH (lists = 50);

-- Matched claims per user
CREATE TABLE user_claim_matches (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    claim_id UUID REFERENCES claims(id) ON DELETE CASCADE,
    match_score FLOAT NOT NULL,          -- 0.0 - 1.0
    match_reasons JSONB,                 -- {"location": true, "device": true, ...}
    status VARCHAR(20) DEFAULT 'new',    -- new | viewed | dismissed | submitted
    matched_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(user_id, claim_id)
);

-- Claim submissions
CREATE TABLE claim_submissions (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    user_id UUID REFERENCES users(id),
    claim_id UUID REFERENCES claims(id),
    submission_type VARCHAR(20),         -- auto | manual | assisted
    form_data JSONB,
    external_ref TEXT,                   -- ID from the claim portal
    status VARCHAR(20) DEFAULT 'submitted', -- submitted | confirmed | rejected | pending
    submitted_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

-- Notifications log
CREATE TABLE notifications (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    user_id UUID REFERENCES users(id),
    type VARCHAR(20),                    -- email | sms | push
    payload JSONB,
    sent_at TIMESTAMPTZ DEFAULT NOW(),
    status VARCHAR(20) DEFAULT 'sent'
);

-- Scraper run log
CREATE TABLE scraper_runs (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    source VARCHAR(50),
    started_at TIMESTAMPTZ DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    claims_scraped INT DEFAULT 0,
    claims_new INT DEFAULT 0,
    status VARCHAR(20) DEFAULT 'running'
);
