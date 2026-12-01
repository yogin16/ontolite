"""Candidate seeding stages: FTS5/BM25, schema synonyms, hybrid embeddings, and `ol_embedding` cache helpers."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Any

from ..db import chunked
from ..models import Entity, Seed, ValidationError, dumps, loads
from ..protocols import QueryPlan, Seeder, TierLevel, model_name
from ._text import (
    band,
    content_tokens,
    cosine,
    dampen,
    document_text,
    fts_match_expression,
    reverse_time,
    rrf,
    score_documents,
)
from .plan import expand_tokens
from .registry import stages


def embed_entities_with_stats(
    kb: Any,
    entities: list[Entity],
    *,
    embedder: Any = None,
    force_store: bool = False,
) -> tuple[dict[str, list[float]], dict[str, int]]:
    """Compute or read cached entity embeddings in `ol_embedding`."""
    emb = embedder or kb.embedder
    if emb is None:
        raise ValidationError("embedding requires an embedder", code="missing_embedder")
    if not entities:
        return {}, {"cached": 0, "computed": 0}
    model = model_name(emb) or "default"
    hashes = {
        entity.id: hashlib.sha256(document_text(entity).encode("utf-8")).hexdigest()
        for entity in entities
    }
    use_store = bool(kb.vector_cache or force_store)
    vectors: dict[str, list[float]] = {}
    misses: list[Entity] = []
    if use_store:
        stored: dict[str, tuple[str, list[float]]] = {}
        entity_ids = [entity.id for entity in entities]
        for batch in chunked(entity_ids):
            marks = ", ".join("?" for _ in batch)
            rows = kb.db.fetchall(
                f"""
                SELECT entity_id, content_hash, vector FROM ol_embedding
                WHERE namespace = ? AND model = ? AND entity_id IN ({marks})
                """,
                [kb.namespace, model, *batch],
            )
            for row in rows:
                stored[row["entity_id"]] = (row["content_hash"], loads(row["vector"], []))
        for entity in entities:
            hit = stored.get(entity.id)
            if hit is not None and hit[0] == hashes[entity.id] and hit[1]:
                vectors[entity.id] = hit[1]
            else:
                misses.append(entity)
    else:
        misses = list(entities)

    cached = len(vectors)
    computed = len(misses)
    if misses:
        texts = [document_text(entity) for entity in misses]
        raw_vecs = emb.embed(texts)
        if len(raw_vecs) != len(misses):
            raise ValidationError("embedder returned the wrong number of vectors", code="embedding_dimensions")
        width = len(raw_vecs[0]) if raw_vecs else 0
        for vec in raw_vecs:
            if len(vec) != width:
                raise ValidationError("embedder returned vectors of different lengths", code="embedding_dimensions")
        for entity, vec in zip(misses, raw_vecs):
            vectors[entity.id] = vec
        if use_store:
            when = kb.now()
            with kb.db.transaction():
                for entity, vec in zip(misses, raw_vecs):
                    kb.db.execute(
                        """
                        INSERT INTO ol_embedding (namespace, entity_id, model, content_hash, vector, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(namespace, entity_id, model) DO UPDATE SET
                            content_hash = excluded.content_hash,
                            vector = excluded.vector,
                            updated_at = excluded.updated_at
                        """,
                        (kb.namespace, entity.id, model, hashes[entity.id], dumps(vec), when),
                    )
    return vectors, {"cached": cached, "computed": computed}


def embed_entities(kb: Any, entities: list[Entity], *, embedder: Any = None) -> dict[str, list[float]]:
    vectors, _ = embed_entities_with_stats(kb, entities, embedder=embedder, force_store=False)
    return vectors


def _authority(entity: Entity) -> float:
    value = entity.props.get("authority")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _rank_seeds(kb: Any, by_id: dict[str, Entity], scores: dict[str, float], *, limit: int) -> list[Seed]:
    certified = kb._certified_entity_ids(list(by_id))
    ranked_ids = [eid for eid, score in scores.items() if score > 0 and eid in by_id]
    ranked_ids.sort(
        key=lambda eid: (
            -band(scores[eid]),
            0 if eid in certified else 1,
            -_authority(by_id[eid]),
            reverse_time(by_id[eid].updated_at),
            -(by_id[eid].relevance or 0.0),
            -scores[eid],
            eid,
        )
    )
    return [Seed(id=eid, score=scores[eid]) for eid in ranked_ids[:limit]]


def _source_time_kwargs(options: dict[str, Any]) -> dict[str, Any]:
    return {
        key: options.get(key)
        for key in (
            "source_updated_after",
            "source_updated_before",
            "source_created_after",
            "source_created_before",
        )
        if options.get(key) is not None
    }


def _fetch_candidate_entities(
    kb: Any,
    plan: QueryPlan,
    options: dict[str, Any],
    expanded: set[str],
    *,
    limit: int,
    for_embeddings: bool = False,
) -> tuple[list[Entity], bool]:
    """Use FTS5 (`ol_entity_fts` + `ol_chunk_fts`) for candidate seeding with safe fallback."""
    eff_type = options.get("type") if options.get("type") is not None else plan.type
    eff_domain = options.get("domain") if options.get("domain") is not None else plan.domain
    eff_where = options.get("where") if options.get("where") is not None else plan.where
    eff_as_of = options.get("as_of") if options.get("as_of") is not None else plan.as_of
    eff_known_at = options.get("known_at") if options.get("known_at") is not None else plan.known_at
    source_times = _source_time_kwargs(options)
    min_conf = float(options.get("min_confidence") or 0.0)

    fts_limit = max(limit * 10, 200)
    match_expr, has_single = fts_match_expression(plan.subqueries or [plan.raw_query], expanded)
    fts_ids: list[str] = []
    if eff_as_of is None and eff_known_at is None and match_expr and not has_single:
        fts_ids = kb._fts_candidate_ids(match_expr, limit=fts_limit, min_confidence=min_conf)

    if fts_ids and not for_embeddings and (len(fts_ids) >= limit or kb._active_entity_count() > 500):
        filtered = kb._candidate_entities(
            type_name=eff_type,
            domain=eff_domain,
            where=eff_where,
            linked_to=options.get("linked_to"),
            as_of=eff_as_of,
            known_at=eff_known_at,
            source_times=source_times,
            candidate_ids=fts_ids,
        )
        if filtered and (len(filtered) >= limit or kb._active_entity_count() > 500):
            return filtered, True

    if for_embeddings and fts_ids and len(fts_ids) >= fts_limit:
        filtered = kb._candidate_entities(
            type_name=eff_type,
            domain=eff_domain,
            where=eff_where,
            linked_to=options.get("linked_to"),
            as_of=eff_as_of,
            known_at=eff_known_at,
            source_times=source_times,
            candidate_ids=fts_ids,
        )
        if len(filtered) >= limit:
            return filtered, True

    entities = kb._candidate_entities(
        type_name=eff_type,
        domain=eff_domain,
        where=eff_where,
        linked_to=options.get("linked_to"),
        as_of=eff_as_of,
        known_at=eff_known_at,
        source_times=source_times,
    )
    return entities, False


@stages.register("seeds", "bm25", tier="light")
class BM25Seeder:
    """FTS5 candidate selection + BM25 + grep bonus + chunk evidence + tie-break ladder."""

    name = "bm25"
    tier: TierLevel = "light"

    def __init__(self, mode: str = "bm25"):
        self.mode = mode

    def seed(
        self,
        plan: QueryPlan,
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[list[Seed], dict[str, Entity], dict[str, Any]]:
        query = plan.raw_query
        limit = int(options.get("k") or 20)
        use_synonyms = self.mode != "bm25"
        expanded = plan.expanded_tokens if use_synonyms else set()
        if use_synonyms and not expanded and kb.catalog.entity_types:
            all_stems: set[str] = set()
            for sq in (plan.subqueries or [query]):
                all_stems.update(content_tokens(sq))
            expanded = expand_tokens(all_stems, kb.catalog)
        reported = "synonyms" if (use_synonyms and kb.catalog.entity_types) else "bm25"

        entities, fts_used = _fetch_candidate_entities(kb, plan, options, expanded, limit=limit)
        if not entities and not plan.sql_entity_ids:
            return [], {}, {"configured": self.mode, "used": reported, "fts_used": fts_used, "candidates": 0}

        by_id = {entity.id: entity for entity in entities}
        eff_as_of = options.get("as_of") if options.get("as_of") is not None else plan.as_of
        eff_known_at = options.get("known_at") if options.get("known_at") is not None else plan.known_at
        if plan.sql_entity_ids:
            missing_sql_ids = [eid for eid in plan.sql_entity_ids if eid not in by_id]
            if missing_sql_ids:
                fetched = kb._entities_by_ids(missing_sql_ids, as_of=eff_as_of, known_at=eff_known_at)
                for eid, ent in fetched.items():
                    by_id[eid] = ent
                    entities.append(ent)

        if not entities:
            return [], {}, {"configured": self.mode, "used": reported, "fts_used": fts_used, "candidates": 0}

        texts = [document_text(entity) for entity in entities]
        subqueries = plan.subqueries or [query]
        best_lex = [0.0 for _ in entities]
        for sq in subqueries:
            scores = score_documents(sq, texts, expanded if use_synonyms else set())
            for idx, sc in enumerate(scores):
                if sc > best_lex[idx]:
                    best_lex[idx] = sc

        entity_ids = [entity.id for entity in entities]
        source_counts = kb._source_counts(entity_ids)
        min_conf = float(options.get("min_confidence") or 0.0)
        chunk_rows = kb._chunk_evidence(entity_ids, min_conf)
        chunk_texts = [row["match_text"] for row in chunk_rows]
        best_chunk: dict[str, float] = defaultdict(float)
        if chunk_texts:
            for sq in subqueries:
                chunk_scores = score_documents(sq, chunk_texts, expanded if use_synonyms else set())
                for row, sc in zip(chunk_rows, chunk_scores):
                    if sc > best_chunk[row["entity_id"]]:
                        best_chunk[row["entity_id"]] = sc

        scores_by_id: dict[str, float] = {}
        for entity, lex in zip(entities, best_lex):
            combined = lex + best_chunk.get(entity.id, 0.0)
            scores_by_id[entity.id] = dampen(combined, source_counts.get(entity.id, 0))

        if plan.sql_entity_ids:
            top_score = max(scores_by_id.values(), default=1.0)
            boost_base = max(top_score, 1.0) + 1.0
            for rank, eid in enumerate(plan.sql_entity_ids):
                if eid in by_id:
                    scores_by_id[eid] = max(scores_by_id.get(eid, 0.0), boost_base - rank * 0.001)

        seeds = _rank_seeds(kb, by_id, scores_by_id, limit=limit)
        trace = {
            "configured": self.mode,
            "used": reported,
            "fts_used": fts_used,
            "candidates": len(entities),
            "escalated": 0,
        }
        return seeds, by_id, trace


@stages.register("seeds", "synonyms", tier="balanced")
class SynonymSeeder(BM25Seeder):
    """Balanced tier seeder combining FTS5/BM25 with schema synonym expansion."""

    name = "synonyms"
    tier: TierLevel = "balanced"

    def __init__(self):
        super().__init__(mode="synonyms")


@stages.register("seeds", "embeddings", tier="semantic", requires=("embedder",))
class EmbeddingSeeder:
    """Hybrid lexical + embedding cosine RRF seeder with optional `ol_embedding` JSON cache."""

    name = "embeddings"
    tier: TierLevel = "semantic"

    def __init__(self, embedder: Any):
        self.embedder = embedder

    def seed(
        self,
        plan: QueryPlan,
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[list[Seed], dict[str, Entity], dict[str, Any]]:
        if self.embedder is None:
            raise ValidationError("seeds='embeddings' needs an embedder", code="missing_embedder", field="seeds")
        query = plan.raw_query
        limit = int(options.get("k") or 20)
        expanded = plan.expanded_tokens
        if not expanded and kb.catalog.entity_types:
            expanded = expand_tokens(set(content_tokens(query)), kb.catalog)

        entities, fts_used = _fetch_candidate_entities(kb, plan, options, expanded, limit=limit, for_embeddings=True)
        if not entities and not plan.sql_entity_ids:
            return [], {}, {"configured": "embeddings", "used": "embeddings", "fts_used": fts_used, "candidates": 0}

        by_id = {entity.id: entity for entity in entities}
        eff_as_of = options.get("as_of") if options.get("as_of") is not None else plan.as_of
        eff_known_at = options.get("known_at") if options.get("known_at") is not None else plan.known_at
        if plan.sql_entity_ids:
            missing = [eid for eid in plan.sql_entity_ids if eid not in by_id]
            if missing:
                for eid, ent in kb._entities_by_ids(missing, as_of=eff_as_of, known_at=eff_known_at).items():
                    by_id[eid] = ent
                    entities.append(ent)

        texts = [document_text(entity) for entity in entities]
        lexical = score_documents(query, texts, expanded)
        entity_ids = [entity.id for entity in entities]
        source_counts = kb._source_counts(entity_ids)
        min_conf = float(options.get("min_confidence") or 0.0)
        chunk_rows = kb._chunk_evidence(entity_ids, min_conf)
        chunk_texts = [row["match_text"] for row in chunk_rows]
        best_chunk: dict[str, float] = defaultdict(float)
        if chunk_texts:
            chunk_scores = score_documents(query, chunk_texts, expanded)
            for row, sc in zip(chunk_rows, chunk_scores):
                if sc > best_chunk[row["entity_id"]]:
                    best_chunk[row["entity_id"]] = sc

        lexical_scores: dict[str, float] = {}
        for entity, sc in zip(entities, lexical):
            lexical_scores[entity.id] = dampen(sc + best_chunk.get(entity.id, 0.0), source_counts.get(entity.id, 0))

        cache_stats = {"cached": 0, "computed": 0}
        if kb.vector_cache:
            query_vec = self.embedder.embed([query])[0]
            entity_vecs, cache_stats = kb._embed_entities_with_stats(entities, embedder=self.embedder, force_store=False)
            width = len(query_vec)
            cosine_rank = []
            for entity in entities:
                vec = entity_vecs[entity.id]
                if len(vec) != width:
                    raise ValidationError("embedder returned vectors of different lengths", code="embedding_dimensions")
                cosine_rank.append((entity.id, cosine(query_vec, vec)))
        else:
            vectors = self.embedder.embed([query, *texts])
            if len(vectors) != len(texts) + 1:
                raise ValidationError("embedder returned the wrong number of vectors", code="embedding_dimensions")
            query_vec = vectors[0]
            width = len(query_vec)
            cosine_rank = []
            for entity, vec in zip(entities, vectors[1:]):
                if len(vec) != width:
                    raise ValidationError("embedder returned vectors of different lengths", code="embedding_dimensions")
                cosine_rank.append((entity.id, cosine(query_vec, vec)))
            cache_stats["computed"] = len(texts)

        cosine_rank.sort(key=lambda item: (-item[1], item[0]))
        lexical_rank = sorted(
            (eid for eid, sc in lexical_scores.items() if sc > 0),
            key=lambda eid: (-lexical_scores[eid], eid),
        )
        vector_rank = [eid for eid, sc in cosine_rank if sc > 0]
        fused = rrf([lexical_rank, vector_rank])

        if plan.sql_entity_ids:
            top_score = max(fused.values(), default=1.0)
            for rank, eid in enumerate(plan.sql_entity_ids):
                if eid in by_id:
                    fused[eid] = max(fused.get(eid, 0.0), top_score + 1.0 - rank * 0.001)

        seeds = _rank_seeds(kb, by_id, fused, limit=limit)
        trace = {
            "configured": "embeddings",
            "used": "embeddings",
            "model": model_name(self.embedder),
            "fts_used": fts_used,
            "candidates": len(entities),
            "vector_cache": bool(kb.vector_cache),
            "cache_hits": cache_stats["cached"],
            "embedded": cache_stats["computed"],
            "escalated": 1,
        }
        return seeds, by_id, trace


def build_seeder(kb: Any, mode: Any) -> Seeder:
    return stages.build("seeds", mode, llm=kb.llm, embedder=kb.embedder)


__all__ = [
    "score_documents",
    "embed_entities_with_stats",
    "embed_entities",
    "BM25Seeder",
    "SynonymSeeder",
    "EmbeddingSeeder",
    "build_seeder",
]
