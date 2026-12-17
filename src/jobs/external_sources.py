"""arq job: the external search a local-first answer skipped.

When a message is answered from saved sources (src/retrieval/__init__.py:
retrieve_if_sufficient), search_and_embed skips PubMed, CrossRef, Wikipedia
and ClinicalTrials.gov for that request and enqueues this job instead
(conversation_helper._try_local_first). It runs exactly the search the
request would have run, indexes whatever is new, and records the results —
so the corpus keeps growing for topics it already covers, and the next
question on the topic can cite papers published since.

Only external sources are indexed here, never the generated answer: an
answer indexed as a source would end up cited as evidence for itself.

Enqueued with a deterministic job id per term set (refresh_job_id), so repeat
questions on one topic trigger at most one search per hour.
"""

import asyncio
import logging
from uuid import UUID

from src.db.session import SessionLocal

logger = logging.getLogger(__name__)


async def refresh_external_sources_job(
    ctx,
    *,
    terms: list[str],
    entity_groups: list[dict],
    conversation_id: str | None = None,
    message_id: str | None = None,
    original_query: str = "",
) -> dict:
    from src.routers.conversation_helper import (
        _embed_and_index_sources,
        record_external_search_results,
        search_external_sources,
    )

    found = await search_external_sources(terms, entity_groups)
    merged = [*found["pubmed"], *found["crossref"], *found["wikipedia"], *found["clinicaltrials"]]
    indexed, skipped = await asyncio.to_thread(_embed_and_index_sources, merged, terms, entity_groups)
    logger.info(
        "[refresh-sources] found=%d indexed=%d skipped=%d terms=%s",
        len(merged), indexed, skipped, terms[:10],
    )

    db = SessionLocal()
    try:
        record_external_search_results(db, {
            "original_query": original_query,
            # Ids arrive as strings (job arguments); the columns are UUIDs.
            "conversation_id": UUID(conversation_id) if conversation_id else None,
            "message_id": UUID(message_id) if message_id else None,
            "extracted_terms": terms,
            **{f"{name}_sources": items for name, items in found.items()},
        })
    finally:
        db.close()
    return {"found": len(merged), "indexed": indexed, "skipped": skipped}
