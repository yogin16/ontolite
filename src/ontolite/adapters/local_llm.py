"""Zero-dependency HTTP adapters implementing `LLMClient` and `Embedder` for OpenAI-compatible / Ollama servers."""

from __future__ import annotations

import json
from typing import Any
import urllib.request


class OpenAICompatibleModel:
    """Implements `ontolite.LLMClient` against Ollama, vLLM, LM Studio, or OpenAI."""

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "http://localhost:11434/v1",
        api_key: str = "local",
        timeout: float = 30.0,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def generate(self, *, system: str, user: str, output: dict[str, Any]) -> dict[str, Any]:
        """Request a structured JSON object matching `output` from `/v1/chat/completions`."""
        payload = {
            "model": self.model,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": f"{system}\n\nReturn ONLY valid JSON matching this shape: {json.dumps(output)}",
                },
                {"role": "user", "content": user},
            ],
        }
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        return json.loads(content)

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Request a JSON completion matching `schema` for a single prompt."""
        return self.generate(system="Return ONLY valid JSON.", user=prompt, output=schema)


class OpenAICompatibleEmbedder:
    """Implements `ontolite.Embedder` against Ollama (`/v1/embeddings`) or any OpenAI-compatible server."""

    def __init__(
        self,
        model: str = "nomic-embed-text",
        *,
        base_url: str = "http://localhost:11434/v1",
        api_key: str = "local",
        timeout: float = 30.0,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed `texts` via `/v1/embeddings` and return vectors aligned with input order."""
        payload = {"model": self.model, "input": texts}
        req = urllib.request.Request(
            f"{self.base_url}/embeddings",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [item["embedding"] for item in sorted(data["data"], key=lambda x: x["index"])]
