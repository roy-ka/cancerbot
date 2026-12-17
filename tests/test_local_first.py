"""Local-first retrieval: answer from the saved OpenSearch corpus when it
already covers the question, skip the external APIs for that request, and run
the skipped search as a background job (src/jobs/external_sources.py)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.retrieval import (
    LOCAL_FIRST_MIN_COSINE,
    LOCAL_FIRST_MIN_SOURCES,
    retrieve_if_sufficient,
    sufficiency,
)
from src.routers.conversation_helper import refresh_job_id, search_and_embed

GBM = {"term": "glioblastoma", "synonyms": ["GBM", "grade IV astrocytoma"], "category": "brain cancer"}
TMZ = {"term": "temozolomide", "synonyms": ["Temodar"], "category": "brain cancer"}


def _src(text, cosine=0.8, title="", sid=None):
    return {
        "_source": {"id": f"{sid or 'pmid:' + str(abs(hash(text)) % 10**6)}:c0", "title": title, "content_for_embedding": text},
        "_relevance_cosine": cosine,
    }


def _three(text="Temozolomide extends survival in glioblastoma.", cosine=0.8):
    return [_src(text, cosine, sid=f"pmid:{i}") for i in range(LOCAL_FIRST_MIN_SOURCES)]


class TestSufficiency:
    def test_enough_on_topic_sources_covering_every_concept(self):
        ok, reason = sufficiency(_three(), [GBM, TMZ])
        assert ok, reason

    def test_too_few_sources(self):
        ok, reason = sufficiency(_three()[:-1], [GBM, TMZ])
        assert not ok
        assert "only 2" in reason

    def test_sources_below_the_cosine_threshold_do_not_count(self):
        sources = _three()
        sources[0]["_relevance_cosine"] = LOCAL_FIRST_MIN_COSINE - 0.01
        assert sufficiency(sources, [GBM, TMZ])[0] is False

    def test_search_fallback_without_a_cosine_never_counts(self):
        """search_sources keeps its top hit even below MIN_COSINE; that hit
        carries no qualifying cosine and must not make up the count."""
        sources = _three()
        sources[0]["_relevance_cosine"] = None
        assert sufficiency(sources, [GBM, TMZ])[0] is False

    def test_a_concept_no_source_mentions_means_search(self):
        sources = _three("Radiotherapy outcomes in glioblastoma.")
        ok, reason = sufficiency(sources, [GBM, TMZ])
        assert not ok
        assert "temozolomide" in reason

    def test_a_synonym_counts_as_coverage(self):
        sources = _three("Temodar after resection of GBM.")
        assert sufficiency(sources, [GBM, TMZ])[0] is True

    def test_coverage_spans_the_counted_sources(self):
        sources = [_src("Glioblastoma biology.", sid="a"), _src("Temozolomide pharmacology.", sid="b"),
                   _src("Glioblastoma imaging.", sid="c")]
        assert sufficiency(sources, [GBM, TMZ])[0] is True

    def test_a_low_cosine_source_cannot_supply_coverage(self):
        sources = _three("Glioblastoma biology.") + [_src("Temozolomide.", cosine=0.5, sid="low")]
        assert sufficiency(sources, [GBM, TMZ])[0] is False

    def test_title_counts_as_coverage(self):
        sources = [_src("Survival outcomes.", title="Temozolomide in glioblastoma", sid=f"t{i}") for i in range(3)]
        assert sufficiency(sources, [GBM, TMZ])[0] is True

    def test_match_is_whole_word(self):
        ras = {"term": "ras", "synonyms": []}
        sources = _three("Rasburicase for tumour lysis syndrome.")
        assert sufficiency(sources, [ras])[0] is False

    def test_no_concepts_means_search(self):
        """The word-split fallback has no entity groups — coverage can't be
        judged, so it searches."""
        assert sufficiency(_three(), [])[0] is False


class TestRetrieveIfSufficient:
    def test_returns_the_reranked_package_on_a_hit(self):
        sources = _three()
        with patch("src.retrieval._search", return_value=("q", sources)), \
             patch("src.retrieval._rerank_sources", side_effect=lambda q, s: list(reversed(s))) as rerank:
            result = retrieve_if_sufficient("terms", [], "q", [GBM, TMZ])
        rerank.assert_called_once()
        assert result["sources_ids"] == ["pmid:2", "pmid:1", "pmid:0"]

    def test_returns_none_and_skips_the_rerank_on_a_miss(self):
        with patch("src.retrieval._search", return_value=("q", _three()[:1])), \
             patch("src.retrieval._rerank_sources") as rerank:
            assert retrieve_if_sufficient("terms", [], "q", [GBM, TMZ]) is None
        rerank.assert_not_called()


class _Msg:
    def __init__(self, content):
        self.content = content
        self.extracted_terms = None
        self.role = "user"
        self.id = "1a2b3c4d-5e6f-4a1b-9c2d-3e4f5a6b7c8d"


class _Conv:
    def __init__(self, text):
        self.messages = [_Msg(text)]
        self.id = "2f3e1a7c-9b4d-4e21-8c3a-5d6e7f8a9b0c"


@pytest.fixture
def local_first_on(monkeypatch):
    monkeypatch.setenv("LOCAL_FIRST_ENABLED", "true")


def _patched(local_result, urls=()):
    groups = AsyncMock(return_value=(["glioblastoma", "temozolomide"], [GBM, TMZ]))
    external = AsyncMock(return_value={"pubmed": [], "crossref": [], "wikipedia": [], "clinicaltrials": []})
    enqueue = AsyncMock()
    patches = [
        patch("src.routers.conversation_helper._extract_term_groups_from_message", groups),
        patch("src.routers.conversation_helper._extract_urls_from_texts", return_value=list(urls)),
        patch("src.routers.conversation_helper.fetch_url_contents", new=AsyncMock(return_value=[])),
        patch("src.routers.conversation_helper.search_external_sources", external),
        patch("src.routers.conversation_helper._embed_and_index_sources", return_value=(0, 0)),
        patch("src.routers.conversation_helper.retrieve_if_sufficient", **(
            {"side_effect": local_result} if isinstance(local_result, Exception) else {"return_value": local_result}
        )),
        patch("src.queue.enqueue", enqueue),
    ]
    return patches, external, enqueue


async def _run(patches, conv, emit=None):
    from contextlib import ExitStack
    with ExitStack() as stack:
        mocks = [stack.enter_context(p) for p in patches]
        result = await search_and_embed(conv, emit=emit or AsyncMock())
        return result, mocks


class TestSearchAndEmbedLocalFirst:
    LOCAL = {"generation_context": [{"_source": {"id": "pmid:1:c0"}}], "sources_ids": ["pmid:1"], "search_metrics": {}}

    @pytest.mark.asyncio
    async def test_a_hit_skips_the_external_apis_and_enqueues_the_refresh(self, local_first_on):
        patches, external, enqueue = _patched(self.LOCAL)
        emit = AsyncMock()
        result, _ = await _run(patches, _Conv("Does temozolomide help glioblastoma?"), emit)

        assert result["local_context"] is self.LOCAL
        external.assert_not_awaited()
        enqueue.assert_awaited_once()
        args, kwargs = enqueue.call_args
        assert args == ("refresh_external_sources_job",)
        assert kwargs["terms"] == result["terms"]
        assert kwargs["entity_groups"] == result["entity_groups"]
        assert kwargs["_job_id"] == refresh_job_id(result["terms"])
        assert kwargs["message_id"] == "1a2b3c4d-5e6f-4a1b-9c2d-3e4f5a6b7c8d"
        stages = [c.args[0] for c in emit.call_args_list]
        assert "checking_saved_sources" in stages and "using_saved_sources" in stages
        assert "searching_the_internet" not in stages

    @pytest.mark.asyncio
    async def test_a_miss_searches_the_apis_as_before(self, local_first_on):
        patches, external, enqueue = _patched(None)
        result, _ = await _run(patches, _Conv("Does temozolomide help glioblastoma?"))
        assert "local_context" not in result
        external.assert_awaited_once()
        enqueue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failing_check_falls_back_to_the_apis(self, local_first_on):
        patches, external, _ = _patched(RuntimeError("opensearch down"))
        result, _ = await _run(patches, _Conv("Does temozolomide help glioblastoma?"))
        assert "local_context" not in result
        external.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_message_with_a_url_always_searches(self, local_first_on):
        patches, external, _ = _patched(self.LOCAL, urls=["https://example.org/paper"])
        url_item = {"id": "url:abc", "title": "Paper", "content_for_embedding": "x " * 30, "url": "https://example.org/paper"}
        patches[2] = patch("src.routers.conversation_helper.fetch_url_contents", new=AsyncMock(return_value=[url_item]))
        result, mocks = await _run(patches, _Conv("Read https://example.org/paper about glioblastoma"))
        mocks[5].assert_not_called()  # retrieve_if_sufficient
        assert "local_context" not in result

    @pytest.mark.asyncio
    async def test_disabled_never_checks(self, monkeypatch):
        monkeypatch.setenv("LOCAL_FIRST_ENABLED", "false")
        patches, external, _ = _patched(self.LOCAL)
        result, mocks = await _run(patches, _Conv("Does temozolomide help glioblastoma?"))
        mocks[5].assert_not_called()
        external.assert_awaited_once()


class TestRefreshJobId:
    def test_order_and_case_insensitive(self):
        assert refresh_job_id(["GBM", "temozolomide"]) == refresh_job_id(["Temozolomide", "gbm "])

    def test_different_terms_get_different_ids(self):
        assert refresh_job_id(["gbm"]) != refresh_job_id(["breast cancer"])


class TestRouteUsesLocalContext:
    def test_local_context_is_answered_from_without_a_second_retrieval(self, client):
        local = {
            "generation_context": [{"_source": {"id": "pmid:42:c0", "content_for_embedding": "Saved source."}}],
            "sources_ids": ["pmid:42"],
            "search_metrics": {},
        }
        meta = {"terms": ["glioblastoma"], "latest_terms": ["glioblastoma"], "entity_groups": [GBM],
                "rewritten_query": "what is gbm", "indexed": 0, "skipped": 0, "local_context": local}

        async def _stream(*args, **kwargs):
            yield "Answer [source1]."
            yield {"source1": "pmid:42"}

        with patch("src.routers.conversations.search_and_embed", new=AsyncMock(return_value=meta)), \
             patch("src.routers.conversations.run_retrieval") as run_retrieval, \
             patch("src.routers.conversations.OllamaConnector.stream_text", new=_stream):
            response = client.post("/conversations/new", json={"content": "what is gbm"})

        assert response.status_code == 200
        run_retrieval.assert_not_called()


class TestRefreshExternalSourcesJob:
    @pytest.mark.asyncio
    async def test_searches_indexes_and_records(self, TestingSessionLocal, db_session):
        from src.db.models import ExternalSearchResult
        from src.jobs.external_sources import refresh_external_sources_job

        found = {"pubmed": [{"title": "P1", "url": "https://pubmed/1"}], "crossref": [], "wikipedia": [], "clinicaltrials": []}
        with patch("src.routers.conversation_helper.search_external_sources", new=AsyncMock(return_value=found)) as search, \
             patch("src.routers.conversation_helper._embed_and_index_sources", return_value=(1, 0)) as index, \
             patch("src.jobs.external_sources.SessionLocal", TestingSessionLocal):
            result = await refresh_external_sources_job(
                {}, terms=["glioblastoma"], entity_groups=[GBM],
                conversation_id="2f3e1a7c-9b4d-4e21-8c3a-5d6e7f8a9b0c",
                message_id="1a2b3c4d-5e6f-4a1b-9c2d-3e4f5a6b7c8d",
                original_query="what is gbm",
            )

        search.assert_awaited_once_with(["glioblastoma"], [GBM])
        assert index.call_args.args[0] == found["pubmed"]
        assert result == {"found": 1, "indexed": 1, "skipped": 0}
        rows = db_session.query(ExternalSearchResult).all()
        assert {r.source for r in rows} == {"pubmed", "crossref", "wikipedia", "clinicaltrials"}
        assert next(r for r in rows if r.source == "pubmed").top_result_title == "P1"

    @pytest.mark.asyncio
    async def test_never_indexes_the_generated_answer(self, TestingSessionLocal):
        """Only external search results go to the indexer."""
        from src.jobs.external_sources import refresh_external_sources_job
        empty = {"pubmed": [], "crossref": [], "wikipedia": [], "clinicaltrials": []}
        with patch("src.routers.conversation_helper.search_external_sources", new=AsyncMock(return_value=empty)), \
             patch("src.routers.conversation_helper._embed_and_index_sources", return_value=(0, 0)) as index, \
             patch("src.jobs.external_sources.SessionLocal", TestingSessionLocal):
            await refresh_external_sources_job({}, terms=["gbm"], entity_groups=[])
        assert index.call_args.args[0] == []
