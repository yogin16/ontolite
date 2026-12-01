"""Cascading text extraction stages: regex, schema-seeded rules, and catalog/chunk-aware LLM."""

from __future__ import annotations

import inspect
import json
import re
from typing import Any

from ..models import ValidationError
from ..protocols import (
    ChunkInput,
    ExtractedChunkFacts,
    ExtractionContext,
    ExtractionOutput,
    Extractor,
    TierLevel,
    model_name,
)
from .registry import stages

_PROPER_NOUN = re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\b")
_ACRONYM = re.compile(r"\b([A-Z]{2,6})\b")
_SKIP_PROPER = {"an", "the", "a", "in", "on", "at", "to", "of", "for", "and", "or", "but", "if", "is", "are", "was", "were"}
_SKIP_ACRONYM = {
    "IN", "ON", "AT", "TO", "OF", "OR", "AN", "AS", "BY", "IF", "IS", "IT",
    "NO", "SO", "US", "WE", "OK", "ID", "AM", "PM", "BE", "DO", "GO", "HE",
    "ME", "MY", "UP", "THE", "AND", "FOR", "NOT", "ARE", "WAS", "BUT", "ALL",
}


def split_chunks(text: str, search_text: str | None, version_id: str) -> list[ChunkInput]:
    """Split source text into paragraph chunks with deterministic chunk IDs."""
    parts = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()] or [text.strip()]
    chunks: list[ChunkInput] = []
    for ordinal, part in enumerate(parts):
        chunks.append(
            ChunkInput(
                chunk_id=f"{version_id}:{ordinal}",
                ordinal=ordinal,
                text=part,
                search_text=search_text if len(parts) == 1 else None,
            )
        )
    return chunks


def _regex_entities_in(text: str) -> list[dict[str, Any]]:
    hits: list[tuple[int, str]] = []
    seen: set[str] = set()
    for match in _PROPER_NOUN.finditer(text):
        name = match.group(1)
        if name.casefold() in _SKIP_PROPER or name in seen:
            continue
        seen.add(name)
        hits.append((match.start(), name))
    for match in _ACRONYM.finditer(text):
        token = match.group(1)
        if token in _SKIP_ACRONYM or token in seen:
            continue
        seen.add(token)
        hits.append((match.start(), token))
    hits.sort(key=lambda item: item[0])
    return [{"type": "Thing", "name": name} for _, name in hits]


@stages.register("extraction", "regex", tier="light")
class RegexExtractor:
    """Light tier deterministic extractor for proper nouns and acronyms."""

    name = "regex"
    tier: TierLevel = "light"

    def extract(self, chunks: list[ChunkInput], context: ExtractionContext) -> ExtractionOutput:
        chunk_facts: list[ExtractedChunkFacts] = []
        for chunk in chunks:
            found = _regex_entities_in(chunk.text)
            relations: list[dict[str, Any]] = []
            for left, right in zip(found, found[1:]):
                relations.append(
                    {
                        "from_entity": f"{left['type']}:{left['name']}",
                        "type": "RELATED_TO",
                        "to_entity": f"{right['type']}:{right['name']}",
                    }
                )
            chunk_facts.append(
                ExtractedChunkFacts(
                    chunk_id=chunk.chunk_id,
                    entities=found,
                    relations=relations,
                )
            )
        return ExtractionOutput(chunks=chunk_facts, tier_used="regex")


@stages.register("extraction", "rules", tier="balanced")
class RuleExtractor:
    """Balanced tier schema-seeded deterministic extractor."""

    name = "rules"
    tier: TierLevel = "balanced"

    def extract(self, chunks: list[ChunkInput], context: ExtractionContext) -> ExtractionOutput:
        catalog = context.catalog
        known = list(context.known_entities or [])
        known_patterns: list[tuple[re.Pattern[str], dict[str, Any]]] = []
        for item in known:
            forms = [item["name"], *(item.get("aliases") or [])]
            for form in sorted((f for f in forms if f and len(str(f).strip()) >= 2), key=len, reverse=True):
                pat = re.compile(r"(?<!\w)" + re.escape(str(form).strip()) + r"(?!\w)", re.IGNORECASE)
                known_patterns.append((pat, item))

        type_names: list[str] = []
        if catalog is not None and catalog.entity_types:
            for spec in catalog.entity_types.values():
                type_names.append(spec.name)
                type_names.extend(spec.aliases)
                type_names.extend(spec.synonyms)
        type_names = sorted({t for t in type_names if t}, key=len, reverse=True)

        rel_patterns: list[tuple[re.Pattern[str], str]] = []
        if catalog is not None and catalog.relation_types:
            for spec in catalog.relation_types.values():
                phrases = [spec.type.replace("_", " ").lower(), *(spec.synonyms or [])]
                for phrase in sorted({p.strip() for p in phrases if p and p.strip()}, key=len, reverse=True):
                    rel_patterns.append((re.compile(r"\b" + re.escape(phrase) + r"\b", re.IGNORECASE), spec.type))

        chunk_facts: list[ExtractedChunkFacts] = []
        for chunk in chunks:
            text = chunk.text
            found: list[tuple[int, dict[str, Any]]] = []
            seen_names: set[str] = set()

            for pat, item in known_patterns:
                m = pat.search(text)
                if m:
                    key = item["name"].casefold()
                    if key not in seen_names:
                        seen_names.add(key)
                        found.append((m.start(), {"type": item["type"], "name": item["name"]}))

            if type_names and catalog is not None:
                alt = "|".join(re.escape(t) for t in type_names)
                typed_re = re.compile(
                    rf"\b(?i:{alt})\s*:\s*(?:\"([^\"]+)\"|([A-Z0-9][A-Za-z0-9_\-]*(?:\s+[A-Z0-9][A-Za-z0-9_\-]*)*)|([A-Za-z0-9][A-Za-z0-9 _\-]{{1,60}}?)(?=[.,;:\n]|$))"
                )
                for m in typed_re.finditer(text):
                    raw_type = m.group(0).split(":", 1)[0].strip()
                    ent_name = (m.group(1) or m.group(2) or m.group(3) or "").strip()
                    resolved = catalog.resolve_type(raw_type) or _resolve_synonym_type(catalog, raw_type) or raw_type
                    if ent_name and ent_name.casefold() not in seen_names:
                        seen_names.add(ent_name.casefold())
                        found.append((m.start(), {"type": resolved, "name": ent_name}))

            for ent in _regex_entities_in(text):
                if ent["name"].casefold() in seen_names:
                    continue
                if any(ent["name"].casefold() in existing for existing in seen_names):
                    continue
                seen_names.add(ent["name"].casefold())
                pos = text.find(ent["name"])
                found.append((pos if pos >= 0 else len(text), ent))

            found.sort(key=lambda item: item[0])
            entities = [ent for _, ent in found]
            relations: list[dict[str, Any]] = []
            seen_rels: set[tuple[str, str, str]] = set()

            for idx, (pos_a, ent_a) in enumerate(found):
                for pos_b, ent_b in found[idx + 1 :]:
                    between = text[pos_a:pos_b]
                    matched_rel = None
                    for rpat, rtype in rel_patterns:
                        if rpat.search(between):
                            matched_rel = rtype
                            break
                    if matched_rel:
                        key = (f"{ent_a['type']}:{ent_a['name']}", matched_rel, f"{ent_b['type']}:{ent_b['name']}")
                        if key not in seen_rels:
                            seen_rels.add(key)
                            relations.append(
                                {
                                    "from_entity": key[0],
                                    "type": matched_rel,
                                    "to_entity": key[2],
                                }
                            )

            if not relations and len(entities) >= 2:
                for left, right in zip(entities, entities[1:]):
                    relations.append(
                        {
                            "from_entity": f"{left['type']}:{left['name']}",
                            "type": "RELATED_TO",
                            "to_entity": f"{right['type']}:{right['name']}",
                        }
                    )

            chunk_facts.append(
                ExtractedChunkFacts(
                    chunk_id=chunk.chunk_id,
                    entities=entities,
                    relations=relations,
                )
            )
        return ExtractionOutput(chunks=chunk_facts, tier_used="rules")


def _resolve_synonym_type(catalog: Any, raw: str) -> str | None:
    folded = raw.casefold()
    for spec in catalog.entity_types.values():
        if any(s.casefold() == folded for s in spec.synonyms):
            return spec.name
    return None


def _catalog_prompt_summary(catalog: Any) -> str:
    if catalog is None or (not catalog.entity_types and not catalog.relation_types):
        return ""
    lines = ["Schema catalog:"]
    if catalog.entity_types:
        lines.append("Entity types:")
        for spec in catalog.entity_types.values():
            parts = [spec.name]
            if spec.description:
                parts.append(f"({spec.description})")
            if spec.props:
                parts.append("props=" + ",".join(f"{k}:{v}" for k, v in spec.props.items()))
            if spec.required:
                parts.append("required=" + ",".join(spec.required))
            lines.append("  - " + " ".join(parts))
    if catalog.relation_types:
        lines.append("Relation types:")
        for spec in catalog.relation_types.values():
            parts = [spec.type]
            if spec.from_types or spec.to_types:
                parts.append(f"{spec.from_types or ['*']} -> {spec.to_types or ['*']}")
            if spec.from_max is not None:
                parts.append(f"from_max={spec.from_max}")
            if spec.to_max is not None:
                parts.append(f"to_max={spec.to_max}")
            if spec.description:
                parts.append(f"({spec.description})")
            lines.append("  - " + " ".join(parts))
    return "\n".join(lines)


@stages.register("extraction", "llm", tier="max", requires=("llm",))
class LLMExtractor:
    """Max tier catalog-aware, chunk-aware LLM extractor."""

    name = "llm"
    tier: TierLevel = "max"

    def __init__(self, llm: Any):
        self.llm = llm

    def extract(self, chunks: list[ChunkInput], context: ExtractionContext) -> ExtractionOutput:
        if self.llm is None:
            raise ValidationError("extraction is llm but no llm was given", code="missing_llm", field="extraction")
        prompt = (context.prompts or {}).get("entities") or {}
        schema_summary = _catalog_prompt_summary(context.catalog)
        default_system = "Extract entities, relations, preferences, and decisions as JSON."
        if schema_summary:
            default_system = default_system + "\n\n" + schema_summary
        system = prompt.get("system") or default_system
        template = prompt.get("user") or "{text}\n{instructions}"
        output_shape = {"entities": [], "relations": [], "preferences": [], "decisions": []}

        chunk_facts: list[ExtractedChunkFacts] = []
        calls = 0
        for chunk in chunks:
            user = template.format(
                text=chunk.text,
                instructions=json.dumps(context.instructions or {}),
            )
            data = self.llm.generate(system=system, user=user, output=output_shape) or {}
            calls += 1
            chunk_facts.append(
                ExtractedChunkFacts(
                    chunk_id=chunk.chunk_id,
                    entities=list(data.get("entities") or []),
                    relations=list(data.get("relations") or []),
                    preferences=list(data.get("preferences") or []),
                    decisions=list(data.get("decisions") or []),
                )
            )
        return ExtractionOutput(
            chunks=chunk_facts,
            tier_used="llm",
            model=model_name(self.llm),
            escalated=calls,
        )


class LegacyExtractorAdapter:
    """Wraps a caller's duck-typed extractor(text, *, source_id=...) or rich Extractor protocol."""

    name = "extractor"
    tier: TierLevel = "light"

    def __init__(self, extractor: Any, *, tier_label: str = "extractor"):
        self.extractor = extractor
        self.name = tier_label
        self._tier_label = tier_label
        self._is_legacy = _detect_legacy_extractor(extractor)

    def extract(self, chunks: list[ChunkInput], context: ExtractionContext) -> ExtractionOutput:
        if not self._is_legacy:
            out = self.extractor.extract(chunks, context)
            if isinstance(out, ExtractionOutput):
                return out
            if isinstance(out, dict):
                return _dict_to_output(out, chunks[0].chunk_id if chunks else None, self._tier_label)
            return ExtractionOutput(tier_used=self._tier_label)
        full_text = "\n\n".join(chunk.text for chunk in chunks)
        data = self.extractor.extract(full_text, source_id=context.source_id) or {}
        first_chunk_id = chunks[0].chunk_id if chunks else None
        return _dict_to_output(data, first_chunk_id, self._tier_label)


def _detect_legacy_extractor(extractor: Any) -> bool:
    fn = getattr(extractor, "extract", None)
    if fn is None:
        return True
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    if "source_id" in sig.parameters:
        return True
    params = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(params) >= 2 and params[0].name == "chunks":
        return False
    if len(params) == 1:
        return True
    return False


def _dict_to_output(data: dict[str, Any], chunk_id: str | None, tier_used: str) -> ExtractionOutput:
    return ExtractionOutput(
        chunks=[
            ExtractedChunkFacts(
                chunk_id=chunk_id,
                entities=list(data.get("entities") or []),
                relations=list(data.get("relations") or []),
                preferences=list(data.get("preferences") or []),
                decisions=list(data.get("decisions") or []),
            )
        ],
        tier_used=tier_used,
    )


def _adapt_custom_extractor(obj: Any) -> Extractor:
    if isinstance(obj, Extractor) and not _detect_legacy_extractor(obj):
        return obj
    return LegacyExtractorAdapter(obj, tier_label="custom")


stages.register(
    "extraction",
    "extractor",
    tier="light",
    requires=("extractor",),
    factory=lambda *, extractor, **_: LegacyExtractorAdapter(extractor, tier_label="extractor"),
)
stages.register_custom_adapter("extraction", _adapt_custom_extractor)


def build_extractor(kb: Any, mode: Any) -> Extractor:
    return stages.build("extraction", mode, llm=kb.llm, embedder=kb.embedder, extractor=kb.extractor)


__all__ = [
    "split_chunks",
    "RegexExtractor",
    "RuleExtractor",
    "LLMExtractor",
    "LegacyExtractorAdapter",
    "build_extractor",
]
