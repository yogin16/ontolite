"""Query planning stages: noop, schema synonyms, catalog-aware LLM plan, and sandboxed LLM SQL."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..filters import check_where
from ..models import ValidationError, normalize_rel_type, normalize_time, validate_ident
from ..protocols import QueryPlan, QueryPlanner, TierLevel, model_name
from ._text import content_tokens
from .registry import stages


def expand_tokens(query_stems: set[str], catalog) -> set[str]:
    if catalog is None or not catalog.entity_types or not query_stems:
        return set()
    extra: set[str] = set()
    for spec in catalog.entity_types.values():
        forms = [spec.name, *spec.aliases, *spec.synonyms]
        for definition in spec.definitions:
            forms.append(str(definition.get("name") or ""))
            forms.extend(definition.get("synonyms") or [])
        for form in forms:
            stems = set(content_tokens(form))
            if stems and stems <= query_stems:
                extra.update(content_tokens(spec.name))
                for child in catalog.children(spec.name):
                    extra.update(content_tokens(child))
    return extra - query_stems


def _safe_time(value: Any) -> str | None:
    if not value:
        return None
    try:
        return normalize_time(value)
    except ValidationError:
        return None


@stages.register("query_planner", "none", tier="light")
class NoopQueryPlanner:
    name = "none"
    tier: TierLevel = "light"

    def plan(self, query: str, kb: Any, options: dict[str, Any]) -> QueryPlan:
        return QueryPlan(raw_query=query, subqueries=[query], tier_used="none")


@stages.register("query_planner", "synonyms", tier="balanced")
class SynonymQueryPlanner:
    name = "synonyms"
    tier: TierLevel = "balanced"

    def plan(self, query: str, kb: Any, options: dict[str, Any]) -> QueryPlan:
        catalog = kb.catalog
        expanded = expand_tokens(set(content_tokens(query)), catalog) if catalog.entity_types else set()
        return QueryPlan(
            raw_query=query,
            subqueries=[query],
            expanded_tokens=expanded,
            tier_used="synonyms" if catalog.entity_types else "none",
        )


@stages.register("query_planner", "llm_plan", tier="max", requires=("llm",))
class LLMQueryPlanner:
    """Catalog-aware LLM query planner emitting validated subqueries and filters."""

    name = "llm_plan"
    tier: TierLevel = "max"

    def __init__(self, llm: Any):
        self.llm = llm

    def plan(self, query: str, kb: Any, options: dict[str, Any]) -> QueryPlan:
        if self.llm is None:
            raise ValidationError("query_planner='llm_plan' needs an llm", code="missing_llm", field="query_planner")
        catalog = kb.catalog
        schema_info = {
            "entity_types": {
                name: {
                    "description": spec.description,
                    "aliases": spec.aliases,
                    "synonyms": spec.synonyms,
                    "props": spec.props,
                }
                for name, spec in catalog.entity_types.items()
            },
            "relation_types": {
                name: {
                    "description": spec.description,
                    "from_types": spec.from_types,
                    "to_types": spec.to_types,
                }
                for name, spec in catalog.relation_types.items()
            },
        }
        system = (
            "You plan a knowledge-base search query using the provided schema catalog. "
            "Emit JSON with optional subqueries, type, domain, where, relation_types, as_of, known_at. "
            "Only use property names declared in the catalog."
        )
        user = json.dumps({"query": query, "catalog": schema_info}, ensure_ascii=False)
        reply = self.llm.generate(
            system=system,
            user=user,
            output={
                "subqueries": [],
                "type": None,
                "domain": None,
                "where": {},
                "relation_types": [],
                "as_of": None,
                "known_at": None,
            },
        ) or {}

        subqueries = [str(item).strip() for item in (reply.get("subqueries") or []) if str(item).strip()]
        if query.strip() and query not in subqueries:
            subqueries.insert(0, query)
        if not subqueries:
            subqueries = [query]

        planned_type: str | None = None
        raw_type = reply.get("type")
        if isinstance(raw_type, str) and raw_type.strip():
            resolved = catalog.resolve_type(raw_type.strip())
            if resolved:
                planned_type = resolved
            else:
                try:
                    planned_type = validate_ident(raw_type.strip(), what="type")
                except ValidationError:
                    planned_type = None

        planned_domain = reply.get("domain") if isinstance(reply.get("domain"), str) and reply.get("domain") else None

        planned_where: dict[str, Any] | None = None
        raw_where = reply.get("where")
        if isinstance(raw_where, dict) and raw_where:
            prop_types = catalog.prop_types(planned_type) if planned_type and planned_type in catalog.entity_types else None
            valid_where: dict[str, Any] = {}
            for key, val in raw_where.items():
                try:
                    ident = validate_ident(str(key), what="field")
                    if prop_types is not None:
                        check_where({ident: val}, prop_types)
                    valid_where[ident] = val
                except ValidationError:
                    continue
            if valid_where:
                planned_where = valid_where

        planned_rels: list[str] | None = None
        raw_rels = reply.get("relation_types")
        if isinstance(raw_rels, list) and raw_rels:
            cleaned_rels = []
            for item in raw_rels:
                try:
                    cleaned_rels.append(normalize_rel_type(str(item)))
                except ValidationError:
                    continue
            if cleaned_rels:
                planned_rels = cleaned_rels

        planned_as_of = _safe_time(reply.get("as_of"))
        planned_known_at = _safe_time(reply.get("known_at"))

        all_stems: set[str] = set()
        for sq in subqueries:
            all_stems.update(content_tokens(sq))
        expanded = expand_tokens(all_stems, catalog) if catalog.entity_types else set()

        return QueryPlan(
            raw_query=query,
            subqueries=subqueries,
            expanded_tokens=expanded,
            type=planned_type,
            domain=planned_domain,
            where=planned_where,
            relation_types=planned_rels,
            as_of=planned_as_of,
            known_at=planned_known_at,
            tier_used="llm_plan",
            model=model_name(self.llm),
            escalated=True,
        )


@stages.register("query_planner", "llm_sql", tier="max", requires=("llm",))
class LLMSqlQueryPlanner:
    """View-aware LLM SQL planner executing read-only SQL inside the SQLite authorizer sandbox."""

    name = "llm_sql"
    tier: TierLevel = "max"

    def __init__(self, llm: Any):
        self.llm = llm

    def plan(self, query: str, kb: Any, options: dict[str, Any]) -> QueryPlan:
        if self.llm is None:
            raise ValidationError("query_planner='llm_sql' needs an llm", code="missing_llm", field="query_planner")
        views = sorted(kb.db.allowed_views())
        view_schemas: dict[str, list[str]] = {}
        for view in views:
            cols = [row["name"] for row in kb.db.fetchall(f"PRAGMA table_info({view})")]
            view_schemas[view] = cols

        system = (
            "You translate a user question into a single parameterized read-only SQLite SELECT query "
            "using ONLY the provided namespace views and columns. Return JSON with 'sql' and 'params'."
        )
        user = json.dumps({"query": query, "views": view_schemas}, ensure_ascii=False)
        reply = self.llm.generate(
            system=system,
            user=user,
            output={"sql": "", "params": []},
        ) or {}
        sql = str(reply.get("sql") or "").strip()
        params = list(reply.get("params") or []) if isinstance(reply.get("params"), (list, tuple)) else []
        sql_rows: list[dict[str, Any]] = []
        sql_entity_ids: list[str] = []
        note: str | None = None
        if sql:
            try:
                sql_rows = kb.sql(sql, params)
                seen_ids: set[str] = set()
                for row in sql_rows:
                    for col in ("id", "entity_id", "from_entity", "to_entity"):
                        val = row.get(col)
                        if isinstance(val, str) and ":" in val and val not in seen_ids:
                            seen_ids.add(val)
                            sql_entity_ids.append(val)
            except (ValidationError, sqlite3.DatabaseError) as exc:
                note = f"sql_fallback: {exc}"
        expanded = expand_tokens(set(content_tokens(query)), kb.catalog) if kb.catalog.entity_types else set()
        return QueryPlan(
            raw_query=query,
            subqueries=[query],
            expanded_tokens=expanded,
            sql=sql or None,
            sql_params=params,
            sql_rows=sql_rows,
            sql_entity_ids=sql_entity_ids,
            tier_used="llm_sql",
            model=model_name(self.llm),
            escalated=True,
            note=note,
        )


NoneQueryPlanner = NoopQueryPlanner
LLMSQLQueryPlanner = LLMSqlQueryPlanner


def build_query_planner(kb: Any, mode: Any) -> QueryPlanner:
    return stages.build("query_planner", mode, llm=kb.llm, embedder=kb.embedder)


__all__ = [
    "expand_tokens",
    "NoopQueryPlanner",
    "NoneQueryPlanner",
    "SynonymQueryPlanner",
    "LLMQueryPlanner",
    "LLMSqlQueryPlanner",
    "LLMSQLQueryPlanner",
    "build_query_planner",
]
