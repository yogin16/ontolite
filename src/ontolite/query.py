"""Retrieval orchestrator: wires query planning, seeding, traversal, reranking, context rendering, and answerability."""

from __future__ import annotations

import json
from typing import Any

from .models import AnswerReport, Entity, Retrieval, Subgraph
from .stages._text import (
    BM25_B,
    BM25_K1,
    GREP_MIN_ASCII,
    GREP_WEIGHT,
    RRF_K,
    _STOP,
    content_tokens,
    document_text,
    fold,
    score_documents,
    stem,
    words,
)
from .stages.answerable import build_answerability_checker
from .stages.plan import build_query_planner, expand_tokens
from .stages.rerank import build_reranker
from .stages.seed import build_seeder
from .stages.traverse import build_traverser

HUB_DEGREE = 50


def retrieve(
    kb,
    text: str,
    *,
    type: str | None = None,
    domain: str | None = None,
    where: dict[str, Any] | None = None,
    linked_to: tuple[str, str] | list[str] | None = None,
    relation_types: list[str] | None = None,
    omit_types: list[str] | None = None,
    relation_where: dict[str, Any] | None = None,
    depth: int | None = None,
    k: int | None = None,
    budget_tokens: int = 1500,
    as_of: Any = None,
    known_at: Any = None,
    min_confidence: float = 0.0,
    skip_hubs: bool = False,
    source_updated_after: tuple[str, Any] | list[Any] | None = None,
    source_updated_before: tuple[str, Any] | list[Any] | None = None,
    source_created_after: tuple[str, Any] | list[Any] | None = None,
    source_created_before: tuple[str, Any] | list[Any] | None = None,
    query_planner: Any = None,
    seeds: Any = None,
    traversal: Any = None,
    reranker: Any = None,
    ontology_grounding: bool = False,
) -> Retrieval:
    """Execute the 4-stage retrieval pipeline (plan -> seed -> traverse -> rerank) and pack context."""
    query = text or ""
    options: dict[str, Any] = {
        "type": type,
        "domain": domain,
        "where": where,
        "linked_to": linked_to,
        "relation_types": relation_types,
        "omit_types": omit_types,
        "relation_where": relation_where,
        "depth": depth,
        "k": k,
        "budget_tokens": budget_tokens,
        "as_of": as_of,
        "known_at": known_at,
        "min_confidence": min_confidence,
        "skip_hubs": skip_hubs,
        "source_updated_after": source_updated_after,
        "source_updated_before": source_updated_before,
        "source_created_after": source_created_after,
        "source_created_before": source_created_before,
        "query_planner": query_planner,
        "seeds": seeds,
        "traversal": traversal,
        "reranker": reranker,
    }
    planner_mode = kb.tier_config.resolve_override(
        "query_planner",
        query_planner,
        has_llm=kb.llm is not None,
        has_embedder=kb.embedder is not None,
    )
    seed_mode = kb.tier_config.resolve_override(
        "seeds",
        seeds,
        has_llm=kb.llm is not None,
        has_embedder=kb.embedder is not None,
    )
    traversal_mode = kb.tier_config.resolve_override(
        "traversal",
        traversal,
        has_llm=kb.llm is not None,
        has_embedder=kb.embedder is not None,
    )
    reranker_mode = kb.tier_config.resolve_override(
        "reranker",
        reranker,
        has_llm=kb.llm is not None,
        has_embedder=kb.embedder is not None,
    )

    planner = build_query_planner(kb, planner_mode)
    seeder = build_seeder(kb, seed_mode)
    traverser = build_traverser(kb, traversal_mode)
    reranker_obj = build_reranker(kb, reranker_mode)

    if not query.strip():
        reported_seed = (
            seed_mode
            if not isinstance(seed_mode, str) or seed_mode != "synonyms"
            else ("synonyms" if kb.catalog.entity_types else "bm25")
        )
        return Retrieval(
            context="",
            seeds=[],
            subgraph=Subgraph(),
            hubs=[],
            tiers={
                "query_planner": planner_mode if isinstance(planner_mode, str) else "custom",
                "seeds": reported_seed if isinstance(reported_seed, str) else "custom",
                "traversal": traversal_mode if isinstance(traversal_mode, str) else "custom",
                "reranker": reranker_mode if isinstance(reranker_mode, str) else "custom",
            },
            query=query,
            trace={},
        )

    plan = planner.plan(query, kb, options)
    seed_hits, by_id, seed_trace = seeder.seed(plan, kb, options)

    eff_options = dict(options)
    if eff_options.get("relation_types") is None and plan.relation_types is not None:
        eff_options["relation_types"] = plan.relation_types
    if eff_options.get("as_of") is None and plan.as_of is not None:
        eff_options["as_of"] = plan.as_of
    if eff_options.get("known_at") is None and plan.known_at is not None:
        eff_options["known_at"] = plan.known_at
    eff_options["_seed_scores"] = {seed.id: seed.score for seed in seed_hits}
    eff_options["hub_degree"] = HUB_DEGREE

    seed_entities = [by_id[seed.id] for seed in seed_hits if seed.id in by_id]
    subgraph, hubs, via, walk_trace = traverser.walk(seed_entities, kb, eff_options)

    min_conf = float(min_confidence or 0.0)
    passage_query = " ".join(plan.subqueries) if plan.subqueries else query
    passages = _passages(kb, passage_query, [entity.id for entity in subgraph.entities], min_conf)
    passages, rerank_trace = reranker_obj.rerank(query, passages, subgraph, kb, eff_options)

    grounding_lines = _ontology_grounding_lines(kb, subgraph) if ontology_grounding else []
    context = _context(
        passages,
        subgraph,
        via,
        budget_tokens=int(budget_tokens or 1500),
        sql_rows=plan.sql_rows,
        grounding_lines=grounding_lines,
    )

    tiers = {
        "query_planner": plan.tier_used,
        "seeds": seed_trace.get("used", seed_mode if isinstance(seed_mode, str) else "custom"),
        "traversal": walk_trace.get("used", traversal_mode if isinstance(traversal_mode, str) else "custom"),
        "reranker": rerank_trace.get("used", reranker_mode if isinstance(reranker_mode, str) else "custom"),
    }
    trace = {
        "query_planner": {
            "configured": planner_mode if isinstance(planner_mode, str) else "custom",
            "used": plan.tier_used,
            "model": plan.model,
            "escalated": 1 if plan.escalated else 0,
            "subqueries": len(plan.subqueries),
            "sql_rows": len(plan.sql_rows),
            **({"note": plan.note} if plan.note else {}),
        },
        "seeds": seed_trace,
        "traversal": walk_trace,
        "reranker": rerank_trace,
    }
    return Retrieval(
        context=context,
        seeds=seed_hits,
        subgraph=subgraph,
        hubs=hubs,
        tiers=tiers,
        query=query,
        trace=trace,
    )


def check_answerable(
    kb,
    question: str,
    *,
    terms: list[str] | None = None,
    as_of: Any = None,
    known_at: Any = None,
    depth: int | None = None,
    answerability: Any = None,
) -> AnswerReport:
    """Evaluate whether the graph contains connected evidence to answer `question`."""
    mode = kb.tier_config.resolve_override(
        "answerability",
        answerability,
        has_llm=kb.llm is not None,
        has_embedder=kb.embedder is not None,
    )
    checker = build_answerability_checker(kb, mode)
    return checker.check(
        question,
        kb,
        {
            "terms": terms,
            "as_of": as_of,
            "known_at": known_at,
            "depth": depth,
            "answerability": answerability,
            "hub_degree": HUB_DEGREE,
        },
    )


def _passages(kb, query: str, entity_ids: list[str], min_confidence: float) -> list[str]:
    rows = kb._passages_for(entity_ids, min_confidence)
    query_stems = set(content_tokens(query))
    ranked = []
    for row in rows:
        haystack = row["text"] + " " + (row.get("search_text") or "")
        stems = set(content_tokens(haystack))
        overlap = len(query_stems & stems) if query_stems else 0
        lexical_hit = any(word in fold(haystack) for word in words(query) if word not in _STOP and len(word) > 2)
        if query_stems and overlap == 0 and not lexical_hit:
            continue
        ranked.append((overlap, row["text"]))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    seen = set()
    passages = []
    for _, text in ranked:
        if text in seen:
            continue
        seen.add(text)
        passages.append(text)
        if len(passages) == 6:
            break
    return passages


def _entity_summary_snippet(entity: Entity) -> str | None:
    for key in ("text", "summary", "description"):
        val = entity.props.get(key)
        if isinstance(val, str) and val.strip():
            cleaned = " ".join(val.split())
            if len(cleaned) > 160:
                cleaned = cleaned[:157] + "..."
            return cleaned
    return None


def _ontology_grounding_lines(kb, subgraph: Subgraph) -> list[str]:
    """Build deterministic zero-LLM catalog definitions for entity/relation types present in `subgraph`."""
    ent_types = sorted({e.type for e in subgraph.entities})
    rel_types = sorted({r.type for r in subgraph.relations})
    lines: list[str] = []
    if ent_types:
        placeholders = ",".join("?" for _ in ent_types)
        rows = kb.db.fetchall(
            f"""
            SELECT name, description, definitions, synonyms, props
            FROM ol_entity_type
            WHERE namespace = ? AND name IN ({placeholders})
            ORDER BY name
            """,
            [kb.namespace, *ent_types],
        )
        for row in rows:
            desc = (row["description"] or "").strip()
            defs = [d for d in json.loads(row["definitions"] or "[]") if isinstance(d, str) and d.strip()]
            syns = [s for s in json.loads(row["synonyms"] or "[]") if isinstance(s, str) and s.strip()]
            prop_keys = sorted((json.loads(row["props"] or "{}") or {}).keys())
            parts: list[str] = []
            if desc:
                parts.append(desc)
            if defs:
                parts.append("; ".join(defs[:2]))
            if syns:
                parts.append(f"aliases: {', '.join(syns[:4])}")
            if prop_keys:
                parts.append(f"fields: {', '.join(prop_keys[:8])}")
            if parts:
                lines.append(f"- Entity `{row['name']}`: {' | '.join(parts)}")
    if rel_types:
        placeholders = ",".join("?" for _ in rel_types)
        rows = kb.db.fetchall(
            f"""
            SELECT type, description, from_types, to_types, from_max, to_max
            FROM ol_relation_type
            WHERE namespace = ? AND type IN ({placeholders})
            ORDER BY type
            """,
            [kb.namespace, *rel_types],
        )
        for row in rows:
            desc = (row["description"] or "").strip()
            ft = json.loads(row["from_types"] or "[]")
            tt = json.loads(row["to_types"] or "[]")
            sig = f"{'|'.join(ft) or '*'} -> {'|'.join(tt) or '*'}"
            card = f" [{row['from_max'] or 'N'}:{row['to_max'] or 'N'}]" if (row["from_max"] or row["to_max"]) else ""
            if desc or ft or tt:
                suffix = f": {desc}" if desc else ""
                lines.append(f"- Relation `{row['type']}` ({sig}{card}){suffix}")
    return lines


def _context(
    passages: list[str],
    subgraph: Subgraph,
    via: set[str],
    budget_tokens: int,
    *,
    sql_rows: list[dict[str, Any]] | None = None,
    grounding_lines: list[str] | None = None,
) -> str:
    def tokens(line: str) -> int:
        return max(1, len(line) // 4)

    lines: list[str] = []
    used = 0

    if sql_rows:
        sql_budget = int(budget_tokens * 0.25)
        for row in sql_rows[:20]:
            parts = [f"{k}={v}" for k, v in row.items() if v is not None]
            if not parts:
                continue
            line = "SQL | " + ", ".join(parts)
            cost = tokens(line)
            if lines and used + cost > sql_budget:
                break
            lines.append(line)
            used += cost

    passage_budget = int(budget_tokens * 0.6)
    for passage in passages:
        line = "SOURCE | " + " ".join(passage.split())
        cost = tokens(line)
        if lines and used + cost > passage_budget:
            break
        lines.append(line)
        used += cost

    names = {entity.id: entity.name for entity in subgraph.entities}
    ordered = sorted(
        subgraph.relations,
        key=lambda relation: (
            0 if relation.certified_by else 1,
            relation.id,
        ),
    )
    for relation in ordered:
        marks = []
        if relation.certified_by:
            marks.append("[certified]")
        if relation.id in via:
            marks.append("(via hub)")
        header = "GRAPH" if not marks else "GRAPH " + " ".join(marks)
        src = names.get(relation.from_entity, relation.from_entity)
        dst = names.get(relation.to_entity, relation.to_entity)
        line = f"{header} | {src} -[{relation.type}]-> {dst}"
        cost = tokens(line)
        if used + cost > budget_tokens:
            break
        lines.append(line)
        used += cost

    for entity in sorted(subgraph.entities, key=lambda item: item.id):
        snippet = _entity_summary_snippet(entity)
        if snippet:
            line = f"GRAPH | {entity.name} [{entity.type}] — {snippet}"
        else:
            line = f"GRAPH | {entity.name} [{entity.type}]"
        cost = tokens(line)
        if used + cost > budget_tokens:
            break
        lines.append(line)
        used += cost

    for pref in sorted(subgraph.preferences, key=lambda item: item.id):
        subj = names.get(pref.subject, pref.subject)
        val = names.get(pref.value, pref.value)
        line = f"PREFERENCE | {subj} {pref.stance} {pref.key}={val}"
        if pref.strength is not None:
            line += f" (strength={pref.strength})"
        cost = tokens(line)
        if used + cost > budget_tokens:
            break
        lines.append(line)
        used += cost

    for dec in sorted(subgraph.decisions, key=lambda item: item.id):
        parts = [dec.title]
        if dec.status:
            parts.append(f"[{dec.status}]")
        detail = dec.summary or dec.rationale
        if detail:
            parts.append("— " + " ".join(detail.split())[:140])
        line = "DECISION | " + " ".join(parts)
        cost = tokens(line)
        if used + cost > budget_tokens:
            break
        lines.append(line)
        used += cost

    if grounding_lines:
        lines.append("")
        lines.append("## Ontology grounding")
        for gline in grounding_lines:
            cost = tokens(gline)
            if used + cost > budget_tokens + 200:
                break
            lines.append(gline)
            used += cost

    return "\n".join(lines)


__all__ = [
    "BM25_K1",
    "BM25_B",
    "GREP_WEIGHT",
    "GREP_MIN_ASCII",
    "RRF_K",
    "HUB_DEGREE",
    "fold",
    "stem",
    "words",
    "content_tokens",
    "document_text",
    "expand_tokens",
    "score_documents",
    "retrieve",
    "check_answerable",
]
