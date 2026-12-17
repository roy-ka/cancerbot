from .search import search_sources
from .db_connector import dbConnector

import logging
import os
import re
logger = logging.getLogger(__name__)

db = dbConnector()


def _rerank_sources(question: str, sources: list) -> list:
  """Reorder search_sources' already cosine-gated, capped list by cross-
  encoder relevance to the natural question — a precision pass, not a
  second relevance gate: it only reorders, it never drops a source the
  gate already let through (a multi-part question can have a source that
  only supports one part of the answer; dropping it here would repeat the
  "discard everything if not everything is supported" bug the prompt's
  citation rule was just fixed for). Fails open on any error — original
  RRF order is a reasonable result on its own, so a reranker outage must
  not break retrieval.
  """
  if os.getenv("RERANK_ENABLED", "true").strip().lower() not in ("1", "true", "yes"):
    return sources
  if len(sources) < 2:
    return sources

  # Local import: same reasoning as OllamaConnector below — keeps this
  # module free of the extra import chain unless reranking actually runs.
  from ..nlp import rerank

  documents = [s.get('_source', {}).get('content_for_embedding') or '' for s in sources]
  scores = rerank(question, documents)
  if scores is None:
    return sources

  for source, score in zip(sources, scores):
    source['_rerank_score'] = score
  return sorted(sources, key=lambda s: s.get('_rerank_score', 0.0), reverse=True)

def calculate_search_metrics(query: str, results: list) -> dict:
  """Calculate search metrics from results.

  Scores are stored **raw**, exactly as search_sources returns them (currently
  fused RRF scores, roughly 0.01–0.03). They are not relevance percentages.
  This function used to multiply by 100 and truncate to int on the assumption
  that scores were 0–1; the hybrid query's scores never were (~5–20 observed),
  so every row recorded a meaningless ~500–2000. Rows written before the
  columns became floats are unusable for tuning — ignore them when analysing
  search_analytics.
  """
  scores = [r.get('_score') or 0.0 for r in results if isinstance(r, dict)]

  return {
    'search_query': query[:500],
    'result_count': len(results),
    'top_score': max(scores) if scores else None,
    'avg_score': sum(scores) / len(scores) if scores else None,
    'min_score': min(scores) if scores else None,
  }

def _package(query: str, sources: list) -> dict:
  """The shape every retrieval caller consumes: the sources themselves (the
  generation context), their base ids, and search metrics."""
  metrics = calculate_search_metrics(query, sources)

  source_ids = []
  for i, source in enumerate(sources):
    source_obj = source.get('_source', {})
    doc_id = re.sub(r':c\d+$', '', source_obj.get('id') or '')
    if doc_id:
      source_ids.append(doc_id)
    else:
      logger.warning(f"[retrieval] source {i+1} missing 'id' field")

  logger.info(f"[retrieval] sources={len(source_ids)} top_score={metrics.get('top_score')}")

  return {
    'generation_context': sources,
    'sources_ids': source_ids,
    'search_metrics': metrics,
  }


def _search(query: str, disease_areas: list | None, question: str | None) -> tuple[str, list]:
  """Embed the dense text and run the hybrid search. Returns (dense_text,
  sources) — the relevance-gated, capped list, not yet reranked."""
  # Local import: keeps this module (and anything that merely imports the
  # src.retrieval package, e.g. scripts/backup_opensearch.py importing just
  # db_connector) free of OllamaConnector's heavier dependency chain
  # (groq, ollama) unless retrieval is actually performed.
  from ..classes.ollama_connector import OllamaConnector

  dense_text = (question or '').strip() or query
  logger.info("[retrieval] terms='%s' dense='%s' disease_areas=%s",
              query[:120], dense_text[:120], disease_areas)
  query_embedding = OllamaConnector.embed_text(dense_text)
  logger.info("[retrieval] embedding_dim=%d", len(query_embedding))
  # Called from a worker thread (asyncio.to_thread) and the result is needed
  # immediately, so this runs inline — handing it to another pool only added a
  # thread hop. search_sources already returns the relevance-gated, capped set
  # (variable count, not a fixed top-k), so there's nothing more to slice here.
  return dense_text, search_sources(db, query, query_embedding, disease_areas=disease_areas)


def run_retrieval(
  query: str,
  disease_areas: list | None = None,
  question: str | None = None,
) -> dict:
  """Retrieve sources for a message.

  `query` is the lexical query — NLP-extracted representative terms, chosen to
  stop noise words and synonym expansion from skewing BM25. `question` is the
  user's natural-language message, used for the dense half: the terms were
  picked to fix keyword-matching behaviour, and a sentence is closer to what
  the embedding model was trained on. Falls back to `query` when absent.
  """
  dense_text, sources = _search(query, disease_areas, question)
  return _package(query, _rerank_sources(dense_text, sources))


# ---------------------------------------------------------------------------
# Local-first: answer from the saved corpus when it already covers the question
# ---------------------------------------------------------------------------
# What "enough fitting sources" means. A source only counts when its best
# chunk's cosine clears LOCAL_FIRST_MIN_COSINE — stricter than the general
# MIN_COSINE gate (0.62), because here the answer goes out with no fresh
# search behind it. Calibration of MIN_COSINE put on-topic questions at
# 0.68–0.88, so 0.70 keeps clearly on-topic sources only.
LOCAL_FIRST_MIN_SOURCES = 3
LOCAL_FIRST_MIN_COSINE = 0.70


def local_first_enabled() -> bool:
  """LOCAL_FIRST_ENABLED=false turns the saved-sources shortcut off without a
  redeploy; every message then searches the external APIs as before."""
  return os.getenv("LOCAL_FIRST_ENABLED", "true").strip().lower() in ("1", "true", "yes")


def _concept_names(group: dict) -> list[str]:
  names = [group.get('term') or '', *(group.get('synonyms') or [])]
  return [n.strip().lower() for n in names if n and len(n.strip()) >= 2]


def _mentions(text: str, name: str) -> bool:
  # Whole-word match, so a short term like "ras" doesn't match "rasburicase".
  return re.search(r'(?<![a-z0-9])' + re.escape(name) + r'(?![a-z0-9])', text) is not None


def sufficiency(sources: list, entity_groups: list | None) -> tuple[bool, str]:
  """Whether `sources` (search_sources output, before reranking) are enough
  to answer without searching the external APIs. Returns (ok, reason).

  All three must hold:
  - at least LOCAL_FIRST_MIN_SOURCES sources whose `_relevance_cosine`
    clears LOCAL_FIRST_MIN_COSINE. search_sources' "keep the top 1 anyway"
    fallback is never counted: it has no qualifying cosine by definition;
  - the question has concepts to check (entity_groups). Without them —
    e.g. the word-split fallback when term extraction failed — coverage
    can't be judged, so the answer is "search";
  - every concept (its term or any synonym) is named in at least one of the
    counted sources' title or text. Without this, ten glioblastoma papers
    would "cover" a question about a specific drug for glioblastoma that
    none of them mentions.
  """
  counted = [s for s in sources if (s.get('_relevance_cosine') or 0.0) >= LOCAL_FIRST_MIN_COSINE]
  if len(counted) < LOCAL_FIRST_MIN_SOURCES:
    return False, f"only {len(counted)} source(s) with cosine >= {LOCAL_FIRST_MIN_COSINE}"

  groups = [g for g in (entity_groups or []) if _concept_names(g)]
  if not groups:
    return False, "no concepts to check coverage against"

  texts = [
    ' '.join(str(s.get('_source', {}).get(field) or '') for field in ('title', 'content_for_embedding')).lower()
    for s in counted
  ]
  for group in groups:
    names = _concept_names(group)
    if not any(_mentions(text, name) for text in texts for name in names):
      return False, f"no counted source mentions {names[0]!r}"
  return True, f"{len(counted)} source(s) cover all {len(groups)} concept(s)"


def retrieve_if_sufficient(
  query: str,
  disease_areas: list | None,
  question: str | None,
  entity_groups: list | None,
) -> dict | None:
  """Run the normal search and return run_retrieval's result when the saved
  corpus already answers the question (see sufficiency), else None. The
  rerank runs only on success, so a miss doesn't pay for it."""
  dense_text, sources = _search(query, disease_areas, question)
  ok, reason = sufficiency(sources, entity_groups)
  logger.info(
    "[local-first] %s: %s (cosines=%s)",
    "use saved sources" if ok else "search external APIs",
    reason,
    [round(s.get('_relevance_cosine') or 0.0, 3) for s in sources],
    extra={"local_first_hit": ok, "local_first_reason": reason},
  )
  if not ok:
    return None
  return _package(query, _rerank_sources(dense_text, sources))
