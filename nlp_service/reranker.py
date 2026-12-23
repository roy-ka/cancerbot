"""The cross-encoder used by /rerank, pinned to one revision.

Both the Docker build (which bakes the model into the image) and app.py load it
through here, so they can't ask for different copies. Bump the revision
deliberately, and rerun test_reranker.py when you do: an unpinned name would
pull whatever the model's repository holds on the day of the build.
"""

RERANKER_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"
RERANKER_REVISION = "233902d25c440f23af6f7d6e94d2946bac0bee0a"


def load_reranker():
    # Imported here so that reading the constants doesn't pull in torch.
    from sentence_transformers import CrossEncoder

    return CrossEncoder(RERANKER_MODEL, revision=RERANKER_REVISION)
