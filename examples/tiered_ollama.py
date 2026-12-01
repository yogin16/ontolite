"""Tier 2/3 setup with OpenAICompatibleModel & OpenAICompatibleEmbedder + max_tier ceiling.

Runs an offline dry-run by default so it works without a live server.
Pass `--base-url http://localhost:11434/v1` to target a local Ollama or OpenAI-compatible server.
"""

from __future__ import annotations

import argparse
import json

import ontolite
from ontolite.adapters.local_llm import OpenAICompatibleEmbedder, OpenAICompatibleModel
from ontolite.models import ValidationError


class _OfflineMockEmbedder:
    model = "offline-demo-embed"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vecs: list[list[float]] = []
        for text in texts:
            low = text.lower()
            vecs.append(
                [
                    1.0 if any(k in low for k in ("k8s", "kubernetes", "cluster", "pod")) else 0.0,
                    1.0 if any(k in low for k in ("invoice", "billing", "revenue", "arr")) else 0.0,
                    0.1,
                ]
            )
        return vecs


class _OfflineMockLLM:
    model = "offline-demo-llm"

    def generate(self, *, system: str, user: str, output: dict) -> dict:
        if "verdicts" in output:
            return {"verdicts": []}
        if "subqueries" in output:
            return {"subqueries": ["Kubernetes", "cluster"]}
        if "order" in output:
            passages = json.loads(user).get("passages", [])
            return {"order": list(range(len(passages)))}
        return {
            "entities": [{"type": "System", "name": "Kubernetes Platform"}],
            "relations": [],
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Tiered Ollama / OpenAI-compatible example.")
    parser.add_argument("--base-url", default=None, help="OpenAI-compatible base URL (omit for offline dry-run).")
    parser.add_argument("--model", default="llama3.2", help="Chat model name.")
    parser.add_argument("--embed-model", default="nomic-embed-text", help="Embedding model name.")
    args = parser.parse_args()

    if args.base_url:
        llm = OpenAICompatibleModel(args.model, base_url=args.base_url)
        embedder = OpenAICompatibleEmbedder(args.embed_model, base_url=args.base_url)
        mode_label = f"live ({args.base_url})"
    else:
        # Instantiate adapters to show wiring, then run offline with deterministic mocks
        _live_llm = OpenAICompatibleModel(args.model)
        _live_embed = OpenAICompatibleEmbedder(args.embed_model)
        llm = _OfflineMockLLM()
        embedder = _OfflineMockEmbedder()
        mode_label = f"offline dry-run (adapters ready for {_live_llm.base_url})"

    print("Mode:", mode_label)
    with ontolite.open(
        ":memory:",
        level="semantic",
        max_tier="semantic",
        llm=llm,
        embedder=embedder,
        vector_cache=True,
    ) as kb:
        kb.entities.create("Kubernetes Platform", "System", props={"text": "Primary container cluster"})
        kb.entities.create("Billing Ledger", "System", props={"text": "Monthly invoices and ARR"})
        stats = kb.maintenance.reindex_embeddings()
        found = kb.retrieve("k8s pod orchestration")
        print("Active tiers:", kb.tiers)
        print("Reindex stats:", stats)
        print("Top seed:", found.seeds[0].id if found.seeds else None)
        print("Seed trace:", found.trace["seeds"])

        # Demonstrate hard max_tier ceiling preventing accidental LLM spend
        try:
            kb.retrieve("k8s pod orchestration", query_planner="llm_plan")
        except ValidationError as err:
            print("Ceiling enforced:", err.code, "-", err)


if __name__ == "__main__":
    main()
