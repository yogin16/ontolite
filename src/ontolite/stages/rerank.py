"""Passage reranking stages: lexical pass-through, embedding cosine, and LLM ranking."""

from __future__ import annotations

import json
from typing import Any

from ..models import Subgraph, ValidationError
from ..protocols import Reranker, TierLevel, model_name
from ._text import cosine
from .registry import stages


@stages.register("reranker", "lexical", tier="light")
class LexicalReranker:
    name = "lexical"
    tier: TierLevel = "light"

    def rerank(
        self,
        query: str,
        passages: list[str],
        subgraph: Subgraph,
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[list[str], dict[str, Any]]:
        return passages, {"configured": "lexical", "used": "lexical", "count": len(passages), "escalated": 0}


@stages.register("reranker", "embedding", tier="semantic", requires=("embedder",))
class EmbeddingReranker:
    name = "embedding"
    tier: TierLevel = "semantic"

    def __init__(self, embedder: Any):
        self.embedder = embedder

    def rerank(
        self,
        query: str,
        passages: list[str],
        subgraph: Subgraph,
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[list[str], dict[str, Any]]:
        if self.embedder is None:
            raise ValidationError("reranker='embedding' needs an embedder", code="missing_embedder", field="reranker")
        if len(passages) <= 1:
            return passages, {"configured": "embedding", "used": "lexical", "count": len(passages), "escalated": 0}
        vectors = self.embedder.embed([query, *passages])
        if len(vectors) != len(passages) + 1:
            raise ValidationError("embedder returned the wrong number of vectors", code="embedding_dimensions")
        qvec = vectors[0]
        scored = [(cosine(qvec, vec), idx, text) for idx, (vec, text) in enumerate(zip(vectors[1:], passages))]
        scored.sort(key=lambda item: (-item[0], item[1]))
        ordered = [text for _, _, text in scored]
        return ordered, {
            "configured": "embedding",
            "used": "embedding",
            "model": model_name(self.embedder),
            "count": len(ordered),
            "escalated": 1,
        }


@stages.register("reranker", "llm", tier="max", requires=("llm",))
class LLMReranker:
    name = "llm"
    tier: TierLevel = "max"

    def __init__(self, llm: Any):
        self.llm = llm

    def rerank(
        self,
        query: str,
        passages: list[str],
        subgraph: Subgraph,
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[list[str], dict[str, Any]]:
        if self.llm is None:
            raise ValidationError("reranker='llm' needs an llm", code="missing_llm", field="reranker")
        if len(passages) <= 1:
            return passages, {"configured": "llm", "used": "lexical", "count": len(passages), "escalated": 0}
        system = (
            "Rank the numbered passages from most relevant to least relevant for answering the query. "
            "Return JSON with 'order': a list of 0-based integer indices."
        )
        user = json.dumps(
            {"query": query, "passages": [{"index": i, "text": p} for i, p in enumerate(passages)]},
            ensure_ascii=False,
        )
        reply = self.llm.generate(system=system, user=user, output={"order": []}) or {}
        raw_order = reply.get("order") or []
        ordered: list[str] = []
        used: set[int] = set()
        for idx in raw_order:
            if isinstance(idx, int) and 0 <= idx < len(passages) and idx not in used:
                used.add(idx)
                ordered.append(passages[idx])
        for i, text in enumerate(passages):
            if i not in used:
                ordered.append(text)
        return ordered, {
            "configured": "llm",
            "used": "llm",
            "model": model_name(self.llm),
            "count": len(ordered),
            "escalated": 1,
        }


def build_reranker(kb: Any, mode: Any) -> Reranker:
    return stages.build("reranker", mode, llm=kb.llm, embedder=kb.embedder)


__all__ = [
    "LexicalReranker",
    "EmbeddingReranker",
    "LLMReranker",
    "build_reranker",
]
