"""
AI Extraction Pipeline
- Reads raw_claims with status='pending_extraction'
- Uses Claude to extract structured data + OpenAI to embed eligibility text
- Writes to claims table with vector
"""

import json
import logging
from datetime import datetime

import anthropic
import openai

logger = logging.getLogger(__name__)

EXTRACTION_PROMPT = """You are a legal data extraction engine. Given raw HTML/text from a class action lawsuit or settlement page, extract structured information.

Return ONLY valid JSON with these fields:
{
  "title": "Short, clear title of the lawsuit/settlement",
  "defendant": "Company/entity being sued",
  "case_number": "Court case number if present, else null",
  "stage": "One of: investigation | lawsuit | settlement | closed",
  "deadline": "Claim deadline as YYYY-MM-DD if present, else null",
  "payout_min": "Minimum payout in dollars as number, null if unknown",
  "payout_max": "Maximum payout in dollars as number, null if unknown",
  "no_proof_required": true or false,
  "eligibility_text": "Clear, concise description of who qualifies. Include: geographic restrictions, time periods, products/services involved, actions required (e.g. bought X, worked at Y, received notice)",
  "categories": ["array of: data_breach, product_liability, employment, consumer, securities, insurance, medical, automotive, food_beverage, other"],
  "claim_portal_url": "Direct URL to file a claim, null if not present"
}

Raw content:
"""


class ExtractionPipeline:
    def __init__(self, db_pool):
        self.db = db_pool
        self.claude = anthropic.Anthropic()
        self.oai = openai.OpenAI()

    async def run_batch(self, batch_size: int = 20) -> dict:
        results = {"processed": 0, "succeeded": 0, "failed": 0}

        async with self.db.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, source, source_url, raw_html, raw_data
                FROM raw_claims
                WHERE status = 'pending_extraction'
                ORDER BY scraped_at ASC
                LIMIT $1
                """,
                batch_size,
            )

        for row in rows:
            try:
                await self._process_one(row)
                results["processed"] += 1
                results["succeeded"] += 1
            except Exception as e:
                logger.error(f"Extraction failed for {row['source_url']}: {e}")
                await self._mark_failed(row["id"])
                results["failed"] += 1

        return results

    async def _process_one(self, row):
        raw_id = row["id"]
        source = row["source"]
        url = row["source_url"]

        # Prepare content for Claude — combine structured raw_data + snippet of HTML
        raw_data = row["raw_data"] or {}
        content_for_llm = f"""
Source: {source}
URL: {url}
Pre-extracted fields: {json.dumps(raw_data, indent=2)}

HTML snippet (first 8000 chars):
{(row['raw_html'] or '')[:8000]}
"""

        # Step 1: Claude extracts structured data
        extracted = await self._extract_with_claude(content_for_llm)

        # Step 2: OpenAI embeds the eligibility text for vector search
        eligibility_text = extracted.get("eligibility_text", "")
        embedding = await self._embed(eligibility_text) if eligibility_text else None

        # Step 3: Upsert into claims table
        async with self.db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO claims (
                    raw_claim_id, title, defendant, case_number, stage,
                    deadline, payout_min, payout_max, no_proof_required,
                    eligibility_text, eligibility_vector, categories,
                    claim_portal_url, source, source_url
                ) VALUES (
                    $1, $2, $3, $4, $5,
                    $6, $7, $8, $9,
                    $10, $11, $12,
                    $13, $14, $15
                )
                ON CONFLICT (raw_claim_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    defendant = EXCLUDED.defendant,
                    eligibility_text = EXCLUDED.eligibility_text,
                    eligibility_vector = EXCLUDED.eligibility_vector,
                    updated_at = NOW()
                """,
                raw_id,
                extracted.get("title"),
                extracted.get("defendant"),
                extracted.get("case_number"),
                extracted.get("stage"),
                _parse_date(extracted.get("deadline")),
                extracted.get("payout_min"),
                extracted.get("payout_max"),
                extracted.get("no_proof_required", False),
                eligibility_text,
                embedding,
                extracted.get("categories", []),
                extracted.get("claim_portal_url") or raw_data.get("portal_url"),
                source,
                url,
            )

            # Mark raw claim as extracted
            await conn.execute(
                "UPDATE raw_claims SET status = 'extracted' WHERE id = $1", raw_id
            )

        logger.info(f"Extracted: {extracted.get('title', url)[:80]}")

    async def _extract_with_claude(self, content: str) -> dict:
        msg = self.claude.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=1500,
            messages=[{"role": "user", "content": EXTRACTION_PROMPT + content}],
        )
        text = msg.content[0].text.strip()
        # Strip markdown fences if present
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        return json.loads(text)

    async def _embed(self, text: str) -> list[float]:
        resp = self.oai.embeddings.create(
            model="text-embedding-3-small",
            input=text[:8000],
        )
        return resp.data[0].embedding

    async def _mark_failed(self, raw_id):
        async with self.db.acquire() as conn:
            await conn.execute(
                "UPDATE raw_claims SET status = 'failed' WHERE id = $1", raw_id
            )


def _parse_date(s):
    if not s:
        return None
    for fmt in ["%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%m/%d/%Y"]:
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            pass
    return None
