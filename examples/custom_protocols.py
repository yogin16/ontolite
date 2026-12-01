"""Plugging custom `Extractor`, `Resolver`, and `Reranker` Protocols into OntoLite."""

from __future__ import annotations

import ontolite
from ontolite.protocols import (
    ChunkInput,
    EntityCandidate,
    ExtractedChunkFacts,
    ExtractionContext,
    ExtractionOutput,
    ResolutionDecision,
)


class TagExtractor:
    """Custom Extractor reading `#Type:Name` tags directly from source text."""

    def extract(self, chunks: list[ChunkInput], context: ExtractionContext) -> ExtractionOutput:
        out: list[ExtractedChunkFacts] = []
        for chunk in chunks:
            entities = []
            for token in chunk.text.split():
                if token.startswith("#") and ":" in token:
                    kind, name = token[1:].split(":", 1)
                    entities.append({"type": kind, "name": name.replace("_", " ").rstrip(".,")})
            out.append(ExtractedChunkFacts(chunk_id=chunk.chunk_id, entities=entities, relations=[]))
        return ExtractionOutput(chunks=out, tier_used="custom")


class AcronymResolver:
    """Custom Resolver mapping known org acronyms to canonical entity IDs."""

    def __init__(self, table: dict[str, str]):
        self.table = {k.casefold(): v for k, v in table.items()}

    def resolve(self, candidate: EntityCandidate, kb) -> ResolutionDecision:
        target = self.table.get(candidate.name.casefold())
        if target:
            return ResolutionDecision(
                target_id=target,
                confidence=0.98,
                match="custom",
                reason="acronym table",
                tier_used="custom",
                escalated=True,
            )
        return ResolutionDecision(target_id=None, confidence=0.0, match="none", tier_used="custom")


class KeywordBoostReranker:
    """Custom Reranker prioritizing passages containing a required marker."""

    def __init__(self, keyword: str):
        self.keyword = keyword.casefold()

    def rerank(self, query: str, passages: list[str], subgraph, kb, options: dict):
        ordered = sorted(passages, key=lambda p: (0 if self.keyword in p.casefold() else 1, p))
        return ordered, {"configured": "custom", "used": "custom", "count": len(ordered), "escalated": 1}


def main() -> None:
    with ontolite.open(
        ":memory:",
        extraction=TagExtractor(),
        resolver=AcronymResolver({"AU": "definition:active-user"}),
        reranker=KeywordBoostReranker("official"),
    ) as kb:
        kb.entities.create("Active user", "Definition", id="definition:active-user")
        kb.insert.text("Draft note mentioning #Definition:AU for quick sync.", source_id="draft")
        kb.insert.text("Official guidance: #Definition:AU uses a 28-day rolling window.", source_id="official")

        found = kb.retrieve("active user window")
        print("Tiers:", found.tiers)
        print("Entities in KB:", [e.id for e in kb.entities.list().items])
        print("Context:\n" + found.context)


if __name__ == "__main__":
    main()
