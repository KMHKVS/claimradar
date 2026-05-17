"""
Eligibility Matching Engine
- For each user, finds claims they likely qualify for
- Uses vector similarity (profile_vector vs eligibility_vector)
  combined with rule-based scoring (location, dates, categories)
- Writes results to user_claim_matches
"""

import logging
from dataclasses import dataclass
from datetime import date

import openai

logger = logging.getLogger(__name__)

oai = openai.OpenAI()


@dataclass
class MatchResult:
    claim_id: str
    score: float
    reasons: dict


class EligibilityMatcher:
    def __init__(self, db_pool):
        self.db = db_pool

    async def match_user(self, user_id: str) -> list[MatchResult]:
        """Run full matching pipeline for a single user."""
        async with self.db.acquire() as conn:
            user = await conn.fetchrow(
                "SELECT * FROM users WHERE id = $1", user_id
            )
            if not user:
                return []

            # Ensure user has a profile vector
            if not user["profile_vector"]:
                await self._build_user_vector(user_id, user, conn)
                user = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user_id)

            # Vector similarity: top 100 claims by embedding distance
            vector_candidates = await conn.fetch(
                """
                SELECT c.*, 
                       1 - (c.eligibility_vector <=> $1::vector) AS vector_score
                FROM claims c
                WHERE c.eligibility_vector IS NOT NULL
                  AND (c.deadline IS NULL OR c.deadline >= CURRENT_DATE)
                ORDER BY c.eligibility_vector <=> $1::vector
                LIMIT 100
                """,
                user["profile_vector"],
            )

        results = []
        for claim in vector_candidates:
            score, reasons = self._rule_score(user, claim, claim["vector_score"])
            if score >= 0.25:  # threshold
                results.append(MatchResult(
                    claim_id=str(claim["id"]),
                    score=round(score, 3),
                    reasons=reasons,
                ))

        results.sort(key=lambda r: r.score, reverse=True)
        await self._save_matches(user_id, results)
        return results

    def _rule_score(self, user, claim, vector_score: float) -> tuple[float, dict]:
        """
        Combine vector score with rule-based signals.
        Final score = weighted sum, capped at 1.0
        """
        reasons = {}
        rule_score = 0.0

        eligibility = (claim["eligibility_text"] or "").lower()
        cats = claim["categories"] or []

        # Location match
        user_locations = [l.lower() for l in (user["locations"] or [])]
        if user_locations:
            for loc in user_locations:
                if loc in eligibility:
                    rule_score += 0.25
                    reasons["location_match"] = loc
                    break
            else:
                # No location restriction = everyone qualifies
                if not any(
                    state in eligibility
                    for state in _US_STATES
                ):
                    rule_score += 0.10
                    reasons["no_location_restriction"] = True

        # Category / profile match
        user_devices = [d.lower() for d in (user["devices"] or [])]
        user_purchases = [p.lower() for p in (user["purchase_history"] or [])]
        user_employers = [e.lower() for e in (user["employment_history"] or [])]

        for device in user_devices:
            if device in eligibility:
                rule_score += 0.30
                reasons["device_match"] = device
                break

        for product in user_purchases:
            if product in eligibility:
                rule_score += 0.30
                reasons["purchase_match"] = product
                break

        for employer in user_employers:
            if employer in eligibility:
                rule_score += 0.35
                reasons["employer_match"] = employer
                break

        # Data breach: email match
        if "data_breach" in cats:
            for email in (user["data_breach_emails"] or []):
                domain = email.split("@")[-1].lower()
                if domain in eligibility or "data breach" in eligibility:
                    rule_score += 0.20
                    reasons["data_breach_candidate"] = True
                    break

        # No proof bonus
        if claim["no_proof_required"]:
            rule_score += 0.10
            reasons["no_proof_required"] = True

        # Deadline urgency signal (not a match signal, but useful metadata)
        if claim["deadline"]:
            days_left = (claim["deadline"] - date.today()).days
            if 0 < days_left <= 30:
                reasons["deadline_urgent"] = days_left

        # Combine: 40% vector, 60% rules
        combined = (vector_score * 0.40) + min(rule_score, 1.0) * 0.60
        return min(combined, 1.0), reasons

    async def _save_matches(self, user_id: str, matches: list[MatchResult]):
        async with self.db.acquire() as conn:
            for m in matches:
                await conn.execute(
                    """
                    INSERT INTO user_claim_matches (user_id, claim_id, match_score, match_reasons)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id, claim_id) DO UPDATE
                      SET match_score = EXCLUDED.match_score,
                          match_reasons = EXCLUDED.match_reasons,
                          matched_at = NOW()
                    WHERE user_claim_matches.status = 'new'
                    """,
                    user_id,
                    m.claim_id,
                    m.score,
                    m.reasons,
                )

    async def _build_user_vector(self, user_id: str, user, conn):
        """Build and store embedding from user profile fields."""
        profile_text = _build_profile_text(user)
        resp = oai.embeddings.create(
            model="text-embedding-3-small",
            input=profile_text[:8000],
        )
        vector = resp.data[0].embedding
        await conn.execute(
            "UPDATE users SET profile_vector = $1 WHERE id = $2",
            vector, user_id,
        )

    async def run_daily_batch(self):
        """Match all users — run as a nightly job."""
        async with self.db.acquire() as conn:
            user_ids = await conn.fetch("SELECT id FROM users")

        results = {"users": 0, "total_matches": 0}
        for row in user_ids:
            matches = await self.match_user(str(row["id"]))
            results["users"] += 1
            results["total_matches"] += len(matches)
            logger.info(f"User {row['id']}: {len(matches)} matches")

        return results


def _build_profile_text(user) -> str:
    parts = ["User profile for claim eligibility matching:"]
    if user["locations"]:
        parts.append(f"Located in: {', '.join(user['locations'])}")
    if user["purchase_history"]:
        parts.append(f"Has purchased: {', '.join(user['purchase_history'])}")
    if user["devices"]:
        parts.append(f"Owns devices: {', '.join(user['devices'])}")
    if user["employment_history"]:
        parts.append(f"Has worked at: {', '.join(user['employment_history'])}")
    if user["data_breach_emails"]:
        parts.append(f"Email domains: {', '.join(e.split('@')[-1] for e in user['data_breach_emails'])}")
    return "\n".join(parts)


_US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon",
    "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming",
}
