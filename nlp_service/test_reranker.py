"""The reranker against the real pinned model, through the /rerank endpoint.

Needs the `service` dependency group (torch, sentence-transformers):
  uv run --group service pytest
Skipped without it, so the light extraction-only environment still works.
"""
import pytest

pytest.importorskip("sentence_transformers")

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402

QUESTION = "Does temozolomide improve survival in glioblastoma?"
RELEVANT = "Adding temozolomide to radiotherapy for newly diagnosed glioblastoma improved median survival."
SAME_FIELD = "Pembrolizumab prolonged overall survival in non-small-cell lung cancer."
UNRELATED = "Bananas are a good source of potassium."


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_rerank_orders_documents_by_relevance(client):
    response = client.post("/rerank", json={"query": QUESTION, "documents": [UNRELATED, RELEVANT, SAME_FIELD]})

    assert response.status_code == 200
    unrelated, relevant, same_field = response.json()["scores"]
    assert relevant > same_field > unrelated


def test_rerank_with_no_documents(client):
    assert client.post("/rerank", json={"query": QUESTION, "documents": []}).json() == {"scores": []}
