"""Offline tests for stdlib HTTP adapters with mocked urllib.request.urlopen (zero network calls)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from ontolite.adapters.local_llm import OpenAICompatibleEmbedder, OpenAICompatibleModel


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class LocalLLMAdapterTest(unittest.TestCase):
    def test_openai_compatible_model_generate_and_complete_json(self):
        captured: list[dict] = []

        def fake_urlopen(req, timeout=None):
            captured.append(
                {
                    "url": req.full_url,
                    "method": req.get_method(),
                    "auth": req.get_header("Authorization"),
                    "content_type": req.get_header("Content-type"),
                    "body": json.loads(req.data.decode("utf-8")),
                    "timeout": timeout,
                }
            )
            return _FakeHTTPResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps({"entities": [{"type": "Person", "name": "Ada"}], "relations": []})
                            }
                        }
                    ]
                }
            )

        client = OpenAICompatibleModel(
            "llama3.2",
            base_url="http://127.0.0.1:11434/v1/",
            api_key="test-key",
            timeout=12.5,
        )
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            out = client.generate(
                system="Extract graph facts.",
                user="Ada founded the lab.",
                output={"entities": [], "relations": []},
            )
            out2 = client.complete_json("Ada founded the lab.", {"entities": []})

        self.assertEqual(out["entities"][0]["name"], "Ada")
        self.assertEqual(out2["entities"][0]["name"], "Ada")
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["url"], "http://127.0.0.1:11434/v1/chat/completions")
        self.assertEqual(captured[0]["method"], "POST")
        self.assertEqual(captured[0]["auth"], "Bearer test-key")
        self.assertEqual(captured[0]["timeout"], 12.5)
        self.assertEqual(captured[0]["body"]["model"], "llama3.2")
        self.assertEqual(captured[0]["body"]["response_format"], {"type": "json_object"})
        self.assertIn("Return ONLY valid JSON", captured[0]["body"]["messages"][0]["content"])

    def test_openai_compatible_embedder_sorts_by_index(self):
        captured: list[dict] = []

        def fake_urlopen(req, timeout=None):
            captured.append(
                {
                    "url": req.full_url,
                    "auth": req.get_header("Authorization"),
                    "body": json.loads(req.data.decode("utf-8")),
                    "timeout": timeout,
                }
            )
            return _FakeHTTPResponse(
                {
                    "data": [
                        {"index": 1, "embedding": [0.0, 1.0]},
                        {"index": 0, "embedding": [1.0, 0.0]},
                    ]
                }
            )

        embedder = OpenAICompatibleEmbedder(
            "nomic-embed-text",
            base_url="http://127.0.0.1:11434/v1/",
            api_key="embed-key",
            timeout=9.0,
        )
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            vectors = embedder.embed(["first", "second"])

        self.assertEqual(vectors, [[1.0, 0.0], [0.0, 1.0]])
        self.assertEqual(captured[0]["url"], "http://127.0.0.1:11434/v1/embeddings")
        self.assertEqual(captured[0]["auth"], "Bearer embed-key")
        self.assertEqual(captured[0]["body"], {"model": "nomic-embed-text", "input": ["first", "second"]})
        self.assertEqual(captured[0]["timeout"], 9.0)


if __name__ == "__main__":
    unittest.main()
