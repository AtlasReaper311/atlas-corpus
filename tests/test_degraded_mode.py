"""Locks the behaviour that keeps atlas-corpus useful while Ollama is down.

Before this, an Ollama outage took the service out three separate ways:
startup raised and the container never came up, _run_search let the
embedding error escape as a 500, and the one existing fallback caught
only httpx.TimeoutException, so a refused connection missed it. The BM25
index never needed Ollama at all; it was simply unreachable without
going through the embedding step first.
"""

from __future__ import annotations

import unittest

import httpx

from app.hybrid import HybridIndex
from app.main import (
    ANSWER_GROUNDING_RULES,
    ANSWER_RUNTIME_DISCLOSURE_RULES,
    _answer_from_hits,
    _fallback_answer_from_hits,
)
from app.models import SearchHit
from app.searcher import lexical_search


class FakeCollection:
    """Minimal Chroma stand-in covering only what the lexical path uses."""

    def __init__(self, ids=None, documents=None):
        self.ids = ids if ids is not None else ["zone-doc", "backup-doc", "other-doc"]
        self.documents = (
            documents
            if documents is not None
            else [
                "wrangler route uses zone_id and never zone_name",
                "backup retention policy for the vault",
                "unrelated prose about nothing in particular",
            ]
        )
        self.metadatas = [
            {
                "source_repo": f"repo-{i}",
                "file_path": f"file-{i}.md",
                "doc_type": "doc",
                "last_updated": "2026-01-01T00:00:00Z",
                "chunk_index": i,
            }
            for i in range(len(self.ids))
        ]

    def count(self):
        return len(self.ids)

    def get(self, *, include, limit=None, offset=None, ids=None):
        if ids is not None:
            positions = [self.ids.index(cid) for cid in ids]
            return {
                "ids": [self.ids[i] for i in positions],
                "documents": [self.documents[i] for i in positions],
                "metadatas": [self.metadatas[i] for i in positions],
            }
        start = offset or 0
        stop = start + (limit or len(self.ids))
        return {"ids": self.ids[start:stop], "documents": self.documents[start:stop]}

    def query(self, **kwargs):  # pragma: no cover - must never be reached
        raise AssertionError("lexical_search must not issue a vector query")


def _hit(score: float, text: str = "wrangler route uses zone_id") -> SearchHit:
    return SearchHit(
        text=text,
        score=score,
        source_repo="atlas-infra",
        file_path="docs/decisions.md",
        doc_type="doc",
        last_updated="2026-01-01T00:00:00Z",
        chunk_index=0,
    )


class LexicalSearchTests(unittest.TestCase):
    def test_ranks_without_any_embedding(self):
        collection = FakeCollection()
        hits = lexical_search(collection, HybridIndex(), "zone_name wrangler", 3)
        self.assertTrue(hits)
        self.assertEqual(hits[0].file_path, "file-0.md")

    def test_every_score_is_zero_rather_than_a_fake_cosine(self):
        collection = FakeCollection()
        hits = lexical_search(collection, HybridIndex(), "zone_name wrangler", 3)
        self.assertTrue(all(hit.score == 0.0 for hit in hits))

    def test_empty_collection_returns_nothing(self):
        collection = FakeCollection(ids=[], documents=[])
        self.assertEqual(lexical_search(collection, HybridIndex(), "anything", 3), [])

    def test_query_with_no_lexical_overlap_returns_nothing(self):
        collection = FakeCollection()
        hits = lexical_search(collection, HybridIndex(), "zzzzqqqq", 3)
        self.assertEqual(hits, [])


class FallbackAnswerTests(unittest.TestCase):
    def test_unavailable_keeps_excerpts_despite_zero_scores(self):
        # lexical hits always score 0.0, so the timeout path's 0.5 cosine
        # threshold would throw away every usable result.
        answer = _fallback_answer_from_hits([_hit(0.0)], unavailable=True)
        self.assertTrue(answer.degraded)
        self.assertTrue(answer.sources)
        self.assertIn("not a synthesized answer", answer.answer)

    def test_timeout_path_still_suppresses_weak_matches(self):
        answer = _fallback_answer_from_hits([_hit(0.1)])
        self.assertFalse(answer.degraded)
        self.assertEqual(answer.sources, [])

    def test_timeout_path_still_answers_on_strong_matches(self):
        answer = _fallback_answer_from_hits([_hit(0.9)])
        self.assertFalse(answer.degraded)
        self.assertTrue(answer.sources)
        self.assertIn("public request timeout", answer.answer)

    def test_no_hits_reports_nothing_found(self):
        answer = _fallback_answer_from_hits([], unavailable=True)
        self.assertEqual(answer.sources, [])
        self.assertTrue(answer.degraded)


class ExplodingClient:
    """Any outbound call here means the degraded short-circuit was missed."""

    async def post(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("synthesis must not be attempted while degraded")


class AnswerFromHitsTests(unittest.IsolatedAsyncioTestCase):
    async def test_degraded_skips_the_doomed_synthesis_call(self):
        answer = await _answer_from_hits(
            ExplodingClient(), None, "why 522", [_hit(0.0)], degraded=True
        )
        self.assertTrue(answer.degraded)
        self.assertTrue(answer.sources)

    async def test_connection_error_degrades_instead_of_raising(self):
        class RefusingClient:
            async def post(self, *args, **kwargs):
                raise httpx.ConnectError("connection refused")

        answer = await _answer_from_hits(
            RefusingClient(), _Settings(), "why 522", [_hit(0.8)]
        )
        self.assertTrue(answer.degraded)
        self.assertIn("answer model is unavailable", answer.answer)

    async def test_timeout_keeps_its_own_wording(self):
        class SlowClient:
            async def post(self, *args, **kwargs):
                raise httpx.ReadTimeout("too slow")

        answer = await _answer_from_hits(
            SlowClient(), _Settings(), "why 522", [_hit(0.8)]
        )
        self.assertFalse(answer.degraded)
        self.assertIn("public request timeout", answer.answer)

    async def test_prompt_answers_direct_current_runtime_questions_from_clear_evidence(self):
        captured = {}

        class CapturingClient:
            async def post(self, url, json=None, **kwargs):
                captured["prompt"] = json["prompt"]

                class Response:
                    @staticmethod
                    def raise_for_status():
                        return None

                    @staticmethod
                    def json():
                        return {"response": "Qwen 3.5 serves it. [1]"}

                return Response()

        question = "Which model currently serves public Ramone?"
        excerpt = "The current answer model for public Ramone is Qwen 3.5."
        answer = await _answer_from_hits(
            CapturingClient(), _Settings(), question, [_hit(0.8, text=excerpt)]
        )

        self.assertIn("answer that question directly", captured["prompt"])
        self.assertIn("in unrelated answers", captured["prompt"])
        self.assertIn(f"Question: {question}", captured["prompt"])
        self.assertIn(excerpt, captured["prompt"])
        self.assertEqual(answer.answer, "Qwen 3.5 serves it. [1]")

    async def test_prompt_keeps_historical_runtime_details_in_the_past(self):
        captured = {}

        class CapturingClient:
            async def post(self, url, json=None, **kwargs):
                captured["prompt"] = json["prompt"]

                class Response:
                    @staticmethod
                    def raise_for_status():
                        return None

                    @staticmethod
                    def json():
                        return {"response": "It previously used Qwen 32B. [1]"}

                return Response()

        question = "Which model did it use last year?"
        excerpt = "Historical configuration: the answer model was Qwen 32B."
        answer = await _answer_from_hits(
            CapturingClient(), _Settings(), question, [_hit(0.8, text=excerpt)]
        )

        self.assertIn("clearly marked historical excerpts", captured["prompt"])
        self.assertIn("Never present historical details as current", captured["prompt"])
        self.assertIn(f"Question: {question}", captured["prompt"])
        self.assertIn(excerpt, captured["prompt"])
        self.assertEqual(answer.answer, "It previously used Qwen 32B. [1]")

    async def test_openai_provider_targets_shared_llama_endpoint(self):
        captured = {}

        class CapturingClient:
            async def post(self, url, headers=None, json=None, timeout=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
                captured["timeout"] = timeout

                class Response:
                    @staticmethod
                    def raise_for_status():
                        return None

                    @staticmethod
                    def json():
                        return {
                            "choices": [
                                {"message": {"content": "It uses the shared endpoint. [1]"}}
                            ]
                        }

                return Response()

        answer = await _answer_from_hits(
            CapturingClient(), _OpenAISettings(), "what serves it", [_hit(0.8)]
        )

        self.assertEqual(
            captured["url"],
            "http://172.23.16.1:8095/v1/chat/completions",
        )
        self.assertEqual(captured["headers"], {"content-type": "application/json"})
        self.assertEqual(captured["json"]["model"], "qwen3.5-mtp")
        self.assertFalse(captured["json"]["stream"])
        self.assertEqual(
            captured["json"]["chat_template_kwargs"], {"enable_thinking": False}
        )
        self.assertIn(ANSWER_GROUNDING_RULES, captured["json"]["messages"][0]["content"])
        self.assertIn(ANSWER_RUNTIME_DISCLOSURE_RULES, captured["json"]["messages"][0]["content"])
        self.assertIn("Keep each source's subject and claim together", captured["json"]["messages"][0]["content"])
        self.assertEqual(answer.answer, "It uses the shared endpoint. [1]")
        self.assertTrue(answer.sources)

    async def test_uncited_model_answer_fails_closed(self):
        class UncitedClient:
            async def post(self, *args, **kwargs):
                class Response:
                    @staticmethod
                    def raise_for_status():
                        return None

                    @staticmethod
                    def json():
                        return {"choices": [{"message": {"content": "Unsupported answer"}}]}

                return Response()

        answer = await _answer_from_hits(
            UncitedClient(), _OpenAISettings(), "why 522", [_hit(0.8)]
        )
        self.assertEqual(answer.sources, [])
        self.assertIn("not cited clearly enough", answer.answer)

    async def test_one_valid_citation_survives_a_stray_number(self):
        class MixedClient:
            async def post(self, *args, **kwargs):
                class Response:
                    @staticmethod
                    def raise_for_status():
                        return None

                    @staticmethod
                    def json():
                        return {"choices": [{"message": {"content": "It uses zone_id. [1] [9]"}}]}

                return Response()

        answer = await _answer_from_hits(
            MixedClient(), _OpenAISettings(), "why 522", [_hit(0.8)]
        )
        self.assertEqual(len(answer.sources), 1)
        self.assertIn("[1]", answer.answer)


class _Settings:
    """Only the attributes _answer_from_hits reads before its request."""

    ollama_host = "http://127.0.0.1:1"
    answer_model = "test-model"
    answer_timeout_seconds = 5.0


class _OpenAISettings(_Settings):
    answer_provider = "openai"
    answer_openai_base_url = "http://172.23.16.1:8095/v1"
    answer_openai_model = "qwen3.5-mtp"
    answer_openai_api_key = ""
    answer_openai_max_tokens = 140


if __name__ == "__main__":
    unittest.main()


class EmbedderPlacementTests(unittest.IsolatedAsyncioTestCase):
    """The embedder must not quietly move back onto the GPU.

    On SPECULAR-CORE the answer model and the embedder cannot both be
    resident, so an embedder that claims GPU memory evicts the answer
    model on every query and each answer pays a full reload. This is a
    performance contract, not a style preference, so it is pinned here.
    """

    async def test_embed_request_sends_the_configured_gpu_layers(self):
        captured = {}

        class CapturingClient:
            async def post(self, url, json=None, timeout=None):
                captured.update(json or {})

                class Response:
                    @staticmethod
                    def raise_for_status():
                        return None

                    @staticmethod
                    def json():
                        return {"embeddings": [[0.1, 0.2]]}

                return Response()

        from app.embedder import embed_query

        class _S:
            ollama_host = "http://127.0.0.1:11434"
            embed_model = "nomic-embed-text"
            embed_batch_size = 16
            embed_num_gpu = 0
            embed_timeout_seconds = 5.0

        await embed_query(CapturingClient(), _S(), "a query")
        self.assertEqual(captured.get("options", {}).get("num_gpu"), 0)

    def test_default_keeps_the_embedder_off_the_gpu(self):
        from app.config import Settings

        self.assertEqual(Settings.model_fields["embed_num_gpu"].default, 0)
