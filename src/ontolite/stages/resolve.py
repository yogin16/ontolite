"""Cascading entity resolution stages with indexed lookups and shared fuzzy scoring."""

from __future__ import annotations

import inspect
import json
import re
from difflib import SequenceMatcher
from typing import Any

from ..models import ValidationError, entity_id, loads, validate_ident
from ..protocols import EntityCandidate, ResolutionDecision, Resolver, TierLevel, model_name
from ..rows import entity_from_row
from ._text import cosine
from .registry import stages

_NUMBERS = re.compile(r"\d+")
_GENERATIONS = frozenset({"jr", "sr", "ii", "iii", "iv"})
FUZZY_THRESHOLD = 0.92
EMBEDDING_THRESHOLD = 0.85
LLM_GRAY_MIN = 0.45
LLM_SHORTLIST_LIMIT = 8


def similarity_score(left: str, right: str) -> float | None:
    """Guarded lexical similarity ratio (None if numbers, initials, or generational suffixes differ)."""
    if _NUMBERS.findall(left) != _NUMBERS.findall(right):
        return None
    left_norm = left.replace("-", " ")
    right_norm = right.replace("-", " ")
    left_tokens = set(left_norm.split())
    right_tokens = set(right_norm.split())
    if any(len(token) == 1 for token in left_tokens.symmetric_difference(right_tokens)):
        return None
    if (left_tokens & _GENERATIONS) != (right_tokens & _GENERATIONS):
        return None
    return SequenceMatcher(None, left_norm, right_norm).ratio()


def fuzzy_score(left: str, right: str, *, threshold: float = FUZZY_THRESHOLD) -> float | None:
    """Guarded lexical fuzzy score; returns None below `threshold`."""
    score = similarity_score(left, right)
    if score is None or score < threshold:
        return None
    return score


def blocked_ids_for_candidate(kb: Any, candidate: EntityCandidate) -> set[str]:
    """Return existing entity IDs that cannot be merged with `candidate` due to do-not-merge locks."""
    self_ids: set[str] = set()
    if getattr(candidate, "id", None):
        try:
            cid, _, _ = kb._canonical(str(candidate.id))
            self_ids.add(cid)
        except ValidationError:
            pass
    try:
        self_ids.add(entity_id(candidate.type, candidate.name))
    except ValidationError:
        pass
    blocked: set[str] = set()
    for sid in self_ids:
        blocked.update(kb._non_duplicate_partners(sid))
    return blocked


def indexed_identity_match(
    kb: Any,
    candidate: EntityCandidate,
    *,
    blocked: set[str] | None = None,
) -> str | None:
    """Match an active entity by its declared schema `identity_fields` using indexed `json_extract`."""
    id_fields = kb.catalog.identity_fields(candidate.type)
    if not id_fields or not candidate.props:
        return None
    if not all(
        field_name in candidate.props and candidate.props[field_name] is not None
        for field_name in id_fields
    ):
        return None
    excl = blocked if blocked is not None else blocked_ids_for_candidate(kb, candidate)
    pairs = [(field_name, candidate.props[field_name]) for field_name in id_fields]
    for eid in kb.store_ops.entities.find_by_identity_fields(candidate.type, pairs):
        if eid not in excl:
            return eid
    return None


def indexed_exact_match(
    kb: Any,
    candidate: EntityCandidate,
    *,
    blocked: set[str] | None = None,
) -> tuple[str | None, str]:
    """Use indexed SQL lookups on external_ids, declared identity_fields, name_fold, and aliases."""
    ent_ops = kb.store_ops.entities
    excl = blocked if blocked is not None else blocked_ids_for_candidate(kb, candidate)
    for key, value in candidate.external_ids.items():
        for eid in ent_ops.find_by_external_id(candidate.type, str(key), str(value)):
            if eid not in excl:
                return eid, "external_id"

    id_hit = indexed_identity_match(kb, candidate, blocked=excl)
    if id_hit is not None:
        return id_hit, "identity_fields"

    fold = candidate.name.casefold()
    for eid in ent_ops.find_by_name_fold(candidate.type, fold):
        if eid not in excl:
            return eid, "exact"

    for eid in ent_ops.find_by_alias(candidate.type, fold, is_ascii=candidate.name.isascii()):
        if eid not in excl:
            return eid, "alias"

    return None, "none"


def _same_type_rows(kb: Any, type_name: str, limit: int = 500) -> list[Any]:
    return kb.store_ops.entities.list_active_by_type(type_name, limit=limit)


@stages.register("resolver", "exact", tier="light")
class ExactResolver:
    """Light tier resolver: matches declared business-key `identity_fields`, never merges distinct surfaces."""

    name = "exact"
    tier: TierLevel = "light"

    def resolve(self, candidate: EntityCandidate, kb: Any) -> ResolutionDecision:
        target = indexed_identity_match(kb, candidate)
        if target is not None:
            return ResolutionDecision(
                target_id=target,
                confidence=1.0,
                match="identity_fields",
                tier_used="exact",
            )
        return ResolutionDecision(target_id=None, confidence=1.0, match="none", tier_used="exact")


@stages.register("resolver", "default", tier="balanced")
class DefaultResolver:
    """Balanced tier resolver: indexed external_ids, exact name_fold, and aliases."""

    name = "default"
    tier: TierLevel = "balanced"

    def resolve(self, candidate: EntityCandidate, kb: Any) -> ResolutionDecision:
        target, match = indexed_exact_match(kb, candidate)
        return ResolutionDecision(
            target_id=target,
            confidence=1.0 if target else 0.0,
            match=match,
            tier_used="default",
        )


@stages.register("resolver", "fuzzy", tier="balanced")
class FuzzyResolver:
    """Deterministic resolver: default -> guarded lexical fuzzy >= 0.92."""

    name = "fuzzy"
    tier: TierLevel = "balanced"

    def resolve(self, candidate: EntityCandidate, kb: Any) -> ResolutionDecision:
        blocked = blocked_ids_for_candidate(kb, candidate)
        base = DefaultResolver().resolve(candidate, kb)
        if base.target_id:
            return base
        fold = candidate.name.casefold()
        best_id: str | None = None
        best_score = 0.0
        for row in _same_type_rows(kb, candidate.type):
            if row["id"] in blocked:
                continue
            score = fuzzy_score(fold, row["name_fold"])
            if score is not None and score > best_score:
                best_id = row["id"]
                best_score = score
            for alias in loads(row["aliases"], []):
                alias_score = fuzzy_score(fold, str(alias).casefold())
                if alias_score is not None and alias_score > best_score:
                    best_id = row["id"]
                    best_score = alias_score
        if best_id:
            return ResolutionDecision(
                target_id=best_id,
                confidence=round(best_score, 4),
                match="fuzzy",
                tier_used="fuzzy",
            )
        return ResolutionDecision(target_id=None, confidence=0.0, match="none", tier_used="fuzzy")


@stages.register("resolver", "embedding", tier="semantic", requires=("embedder",))
class EmbeddingResolver:
    """Semantic tier resolver: default -> bounded cosine similarity via Embedder (and optional cache)."""

    name = "embedding"
    tier: TierLevel = "semantic"

    def __init__(self, embedder: Any, *, threshold: float = EMBEDDING_THRESHOLD):
        self.embedder = embedder
        self.threshold = threshold

    def resolve(self, candidate: EntityCandidate, kb: Any) -> ResolutionDecision:
        if self.embedder is None:
            raise ValidationError("resolver='embedding' needs an embedder", code="missing_embedder", field="resolver")
        blocked = blocked_ids_for_candidate(kb, candidate)
        base = DefaultResolver().resolve(candidate, kb)
        if base.target_id:
            return base
        rows = [row for row in _same_type_rows(kb, candidate.type, limit=200) if row["id"] not in blocked]
        if not rows:
            return ResolutionDecision(target_id=None, confidence=0.0, match="none", tier_used="embedding")
        entities = [entity_from_row(row) for row in rows]
        candidate_text = " ".join(
            part for part in [candidate.name, candidate.type, *candidate.aliases] if part
        )
        query_vec = self.embedder.embed([candidate_text])[0]
        entity_vecs = kb._embed_entities(entities, embedder=self.embedder)
        best_id: str | None = None
        best_score = -1.0
        for entity in entities:
            vec = entity_vecs.get(entity.id)
            if vec is None:
                continue
            sim = cosine(query_vec, vec)
            if sim > best_score:
                best_score = sim
                best_id = entity.id
        if best_id is not None and best_score >= self.threshold:
            return ResolutionDecision(
                target_id=best_id,
                confidence=round(best_score, 4),
                match="embedding",
                reason=f"cosine={best_score:.3f}",
                tier_used="embedding",
                model=model_name(self.embedder),
                escalated=True,
            )
        return ResolutionDecision(
            target_id=None,
            confidence=round(max(0.0, best_score), 4),
            match="none",
            tier_used="embedding",
            model=model_name(self.embedder),
            escalated=True,
        )


@stages.register("resolver", "llm", tier="max", requires=("llm",))
class LLMResolver:
    """Max tier cascading resolver: default -> fuzzy auto-accept -> gray-zone shortlist -> LLM."""

    name = "llm"
    tier: TierLevel = "max"

    def __init__(self, llm: Any, embedder: Any = None):
        self.llm = llm
        self.embedder = embedder

    def resolve(self, candidate: EntityCandidate, kb: Any) -> ResolutionDecision:
        if self.llm is None:
            raise ValidationError("resolver='llm' needs an llm", code="missing_llm", field="resolver")
        blocked = blocked_ids_for_candidate(kb, candidate)
        base = DefaultResolver().resolve(candidate, kb)
        if base.target_id:
            return base
        fuzzy = FuzzyResolver().resolve(candidate, kb)
        if fuzzy.target_id:
            return fuzzy
        rows = [row for row in _same_type_rows(kb, candidate.type, limit=200) if row["id"] not in blocked]
        if not rows:
            return ResolutionDecision(target_id=None, confidence=0.0, match="none", tier_used="default")
        fold = candidate.name.casefold()
        cand_tokens = {tok for tok in re.findall(r"\w+", fold) if len(tok) > 1}
        shortlist: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            sim = similarity_score(fold, row["name_fold"])
            aliases = loads(row["aliases"], [])
            for alias in aliases:
                a_sim = similarity_score(fold, str(alias).casefold())
                if a_sim is not None and (sim is None or a_sim > sim):
                    sim = a_sim
            row_tokens = {tok for tok in re.findall(r"\w+", row["name_fold"]) if len(tok) > 1}
            for alias in aliases:
                row_tokens.update(tok for tok in re.findall(r"\w+", str(alias).casefold()) if len(tok) > 1)
            overlap = len(cand_tokens & row_tokens) / max(len(cand_tokens | row_tokens), 1)
            score = max(sim or 0.0, overlap)
            if (sim is not None and sim >= LLM_GRAY_MIN) or overlap > 0.0:
                shortlist.append(
                    (
                        score,
                        {
                            "id": row["id"],
                            "type": row["type"],
                            "name": row["name"],
                            "aliases": aliases,
                            "domain": row["domain"],
                            "props": loads(row["props"], {}),
                            "score": round(score, 3),
                        },
                    )
                )
        if not shortlist and self.embedder is not None:
            entities = [entity_from_row(row) for row in rows]
            cand_text = " ".join(part for part in [candidate.name, candidate.type, *candidate.aliases] if part)
            qvec = self.embedder.embed([cand_text])[0]
            evecs = kb._embed_entities(entities, embedder=self.embedder)
            for entity in entities:
                vec = evecs.get(entity.id)
                if vec is None:
                    continue
                sim = cosine(qvec, vec)
                if sim >= 0.55:
                    shortlist.append(
                        (
                            sim,
                            {
                                "id": entity.id,
                                "type": entity.type,
                                "name": entity.name,
                                "aliases": entity.aliases,
                                "domain": entity.domain,
                                "props": entity.props,
                                "score": round(sim, 3),
                            },
                        )
                    )
        if not shortlist:
            return ResolutionDecision(target_id=None, confidence=0.0, match="none", tier_used="fuzzy")
        shortlist.sort(key=lambda item: (-item[0], item[1]["id"]))
        top = [item for _, item in shortlist[:LLM_SHORTLIST_LIMIT]]
        allowed_ids = {item["id"] for item in top}
        system = (
            "You resolve whether a candidate entity refers to one of the existing entities of the same type. "
            "Return target_id from the provided candidates or null if it is a distinct entity."
        )
        user = json.dumps(
            {
                "candidate": {
                    "type": candidate.type,
                    "name": candidate.name,
                    "aliases": candidate.aliases,
                    "external_ids": candidate.external_ids,
                    "domain": candidate.domain,
                    "props": candidate.props,
                },
                "existing": top,
            },
            ensure_ascii=False,
        )
        reply = self.llm.generate(
            system=system,
            user=user,
            output={"target_id": None, "confidence": 0.0, "reason": ""},
        ) or {}
        chosen = reply.get("target_id")
        if chosen is not None:
            chosen = str(chosen)
            if chosen not in allowed_ids:
                chosen = None
        conf = reply.get("confidence")
        try:
            conf_f = float(conf) if conf is not None else (0.9 if chosen else 0.0)
        except (TypeError, ValueError):
            conf_f = 0.9 if chosen else 0.0
        conf_f = max(0.0, min(1.0, conf_f))
        reason = str(reply.get("reason") or "") or None
        return ResolutionDecision(
            target_id=chosen,
            confidence=conf_f,
            match="llm" if chosen else "none",
            reason=reason,
            tier_used="llm",
            model=model_name(self.llm),
            escalated=True,
        )


class LegacyResolverAdapter:
    """Supports both new Resolver(candidate: EntityCandidate, kb) and legacy resolver(dict, list[dict])."""

    name = "custom"
    tier: TierLevel = "light"

    def __init__(self, resolver: Any):
        self.resolver = resolver
        self._is_new = _detect_new_resolver(resolver)

    def resolve(self, candidate: EntityCandidate, kb: Any) -> ResolutionDecision:
        if self._is_new:
            out = self.resolver.resolve(candidate, kb)
            if isinstance(out, ResolutionDecision):
                return out
            if isinstance(out, dict):
                return ResolutionDecision(
                    target_id=str(out["target_id"]) if out.get("target_id") else None,
                    confidence=float(out.get("confidence", 1.0)),
                    match="custom" if out.get("target_id") else "none",
                    reason=out.get("reason"),
                    tier_used="custom",
                    escalated=True,
                )
            return ResolutionDecision(target_id=None, tier_used="custom")

        base = DefaultResolver().resolve(candidate, kb)
        if base.target_id:
            return base
        blocked = blocked_ids_for_candidate(kb, candidate)
        rows = [row for row in _same_type_rows(kb, candidate.type, limit=500) if row["id"] not in blocked]
        existing = [
            {
                "id": row["id"],
                "type": row["type"],
                "name": row["name"],
                "aliases": loads(row["aliases"], []),
            }
            for row in rows
        ]
        choice = self.resolver.resolve(
            {"type": candidate.type, "name": candidate.name, "external_ids": candidate.external_ids},
            existing,
        )
        if isinstance(choice, ResolutionDecision):
            return choice
        if choice and choice.get("target_id"):
            return ResolutionDecision(
                target_id=str(choice["target_id"]),
                confidence=float(choice.get("confidence", 1.0)),
                match="custom",
                reason=choice.get("reason"),
                tier_used="custom",
                escalated=True,
            )
        return ResolutionDecision(target_id=None, confidence=0.0, match="none", tier_used="custom")


def _detect_new_resolver(resolver: Any) -> bool:
    fn = getattr(resolver, "resolve", None)
    if fn is None:
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    if len(params) >= 2 and params[1].name == "kb":
        return True
    if params and "EntityCandidate" in str(params[0].annotation):
        return True
    return False


def _adapt_custom_resolver(obj: Any) -> Resolver:
    if isinstance(obj, Resolver) and _detect_new_resolver(obj):
        return obj
    return LegacyResolverAdapter(obj)


stages.register_custom_adapter("resolver", _adapt_custom_resolver)


def build_resolver(kb: Any, mode: Any) -> Resolver:
    return stages.build("resolver", mode, llm=kb.llm, embedder=kb.embedder)


__all__ = [
    "FUZZY_THRESHOLD",
    "EMBEDDING_THRESHOLD",
    "similarity_score",
    "fuzzy_score",
    "indexed_exact_match",
    "ExactResolver",
    "DefaultResolver",
    "FuzzyResolver",
    "EmbeddingResolver",
    "LLMResolver",
    "LegacyResolverAdapter",
    "build_resolver",
]
