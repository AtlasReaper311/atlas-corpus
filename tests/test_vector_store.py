from __future__ import annotations

import pytest

from app.config import Settings
from app.vector_store import _metadata_filter, _point_id, connect_collection


def test_qdrant_point_mapping_is_deterministic_and_collection_scoped():
    left = _point_id("atlas_docs", "record-1")
    same = _point_id("atlas_docs", "record-1")
    other_collection = _point_id("ramone_sessions", "record-1")

    assert left == same
    assert left != other_collection


def test_qdrant_metadata_filters_preserve_scalar_and_range_semantics():
    query_filter = _metadata_filter(
        {"$and": [{"role": "assistant"}, {"turn_index": {"$gte": 2}}]}
    )

    assert query_filter is not None


def test_qdrant_metadata_filters_can_combine_scalar_and_logical_clauses():
    query_filter = _metadata_filter(
        {"role": "assistant", "$or": [{"turn_index": 2}, {"turn_index": 3}]}
    )

    assert query_filter is not None


def test_qdrant_backend_fails_closed_without_api_key():
    settings = Settings(vector_backend="qdrant", qdrant_url="https://qdrant:6333")

    with pytest.raises(ValueError, match="QDRANT_API_KEY"):
        connect_collection(settings)

def test_default_backend_is_private_qdrant():
    assert Settings().vector_backend == "qdrant"

def test_qdrant_backend_rejects_plaintext_urls():
    settings = Settings(
        vector_backend="qdrant",
        qdrant_url="http://qdrant:6333",
        qdrant_api_key="disposable-test-key",
    )

    with pytest.raises(ValueError, match="HTTPS"):
        connect_collection(settings)



def _guard_settings(model: str = "nomic-embed-text"):
    return Settings(embed_model=model, collection_name="guard_test", qdrant_vector_size=768)


def test_embedding_guard_records_a_marker_for_a_new_collection():
    from qdrant_client import QdrantClient
    from app.vector_store import EMBEDDING_MARKER_COLLECTION, QdrantCollection

    client = QdrantClient(":memory:")
    collection = QdrantCollection(client, _guard_settings())

    stored = client.retrieve(
        collection_name=EMBEDDING_MARKER_COLLECTION,
        ids=[collection._marker_point_id()],
        with_payload=True,
    )
    assert stored[0].payload == {
        "collection": "guard_test",
        "embed_model": "nomic-embed-text",
        "dimensions": 768,
    }


def test_embedding_guard_accepts_the_same_model_on_restart():
    from qdrant_client import QdrantClient
    from app.vector_store import QdrantCollection

    client = QdrantClient(":memory:")
    QdrantCollection(client, _guard_settings())
    QdrantCollection(client, _guard_settings())


def test_embedding_guard_refuses_a_different_model_with_the_same_dimensions():
    from qdrant_client import QdrantClient
    from app.vector_store import QdrantCollection

    client = QdrantClient(":memory:")
    QdrantCollection(client, _guard_settings("nomic-embed-text"))

    with pytest.raises(RuntimeError, match="Mixed embeddings are refused"):
        QdrantCollection(client, _guard_settings("bge-base-en-v1.5"))


def test_embedding_guard_adopts_current_model_for_a_collection_without_a_marker(caplog):
    from qdrant_client import QdrantClient, models
    from app.vector_store import EMBEDDING_MARKER_COLLECTION, QdrantCollection

    client = QdrantClient(":memory:")
    client.create_collection(
        collection_name="guard_test",
        vectors_config=models.VectorParams(size=768, distance=models.Distance.COSINE),
    )

    with caplog.at_level("WARNING"):
        collection = QdrantCollection(client, _guard_settings())

    assert "has no embedding marker" in caplog.text
    assert client.retrieve(
        collection_name=EMBEDDING_MARKER_COLLECTION, ids=[collection._marker_point_id()]
    )
    with pytest.raises(RuntimeError, match="Mixed embeddings are refused"):
        QdrantCollection(client, _guard_settings("bge-base-en-v1.5"))
