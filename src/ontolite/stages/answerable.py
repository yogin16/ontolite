"""Answerability checking stages: lexical coverage/connectivity and gray-zone LLM escalation."""

from __future__ import annotations

import json
from typing import Any

from .._primitives import DEFAULT_HUB_DEGREE
from ..models import AnswerReport, Entity, TermHit, ValidationError
from ..protocols import AnswerabilityChecker, TierLevel
from ._text import _STOP, content_tokens, document_text, fold, stem, words
from .registry import stages


def _hub_degree(options: dict[str, Any]) -> int:
    raw = options.get("hub_degree")
    return DEFAULT_HUB_DEGREE if raw is None else int(raw)


@stages.register("answerability", "lexical", tier="light")
class LexicalAnswerabilityChecker:
    name = "lexical"
    tier: TierLevel = "light"

    def check(self, question: str, kb: Any, options: dict[str, Any]) -> AnswerReport:
        return _check_answerable_lexical(kb, question, **options)


@stages.register("answerability", "llm", tier="max", requires=("llm",))
class LLMAnswerabilityChecker:
    """Cascading answerability checker: lexical first, escalates ONLY `partial` or `uncertain` to LLM."""

    name = "llm"
    tier: TierLevel = "max"

    def __init__(self, llm: Any):
        self.llm = llm

    def check(self, question: str, kb: Any, options: dict[str, Any]) -> AnswerReport:
        if self.llm is None:
            raise ValidationError("answerability='llm' needs an llm", code="missing_llm", field="answerability")
        report = _check_answerable_lexical(kb, question, **options)
        if report.verdict not in {"partial", "uncertain"}:
            return report
        matched_ids = sorted({eid for hit in report.terms for eid in hit.matches})
        matched_entities = kb._entities_by_ids(matched_ids)
        system = (
            "You assess whether the knowledge base has enough evidence to answer the question. "
            "Return JSON with 'verdict' in ['answerable', 'partial', 'uncertain', 'not_answerable'] and 'reason'."
        )
        user = json.dumps(
            {
                "question": question,
                "lexical_verdict": report.verdict,
                "missing_terms": report.missing,
                "hub_only_terms": report.hub_only,
                "matched_entities": [
                    {"id": e.id, "type": e.type, "name": e.name, "props": e.props}
                    for e in matched_entities.values()
                ],
            },
            ensure_ascii=False,
        )
        reply = self.llm.generate(
            system=system,
            user=user,
            output={"verdict": report.verdict, "reason": ""},
        ) or {}
        verdict = str(reply.get("verdict") or report.verdict).strip().lower()
        if verdict not in {"answerable", "partial", "uncertain", "not_answerable"}:
            verdict = report.verdict
        reason = str(reply.get("reason") or "") or None
        return AnswerReport(
            verdict=verdict,
            terms=report.terms,
            missing=report.missing,
            hub_only=report.hub_only,
            tier="llm",
            reason=reason,
        )


def build_answerability_checker(kb: Any, mode: Any) -> AnswerabilityChecker:
    return stages.build("answerability", mode, llm=kb.llm, embedder=kb.embedder)


def _check_answerable_lexical(kb, question: str, **kwargs) -> AnswerReport:
    supplied = kwargs.get("terms")
    if supplied is None:
        terms = []
        seen = set()
        for word in words(question or ""):
            if word in _STOP or len(word) <= 1:
                continue
            token = stem(word)
            if token not in seen:
                seen.add(token)
                terms.append(token)
    else:
        terms = [str(term) for term in supplied]
    entities = kb._candidate_entities(
        type_name=None,
        domain=None,
        where=None,
        linked_to=None,
        as_of=kwargs.get("as_of"),
        known_at=kwargs.get("known_at"),
    )
    catalog = kb.catalog
    certified = kb._certified_entity_ids([entity.id for entity in entities])
    hits: list[TermHit] = []
    missing: list[str] = []
    for term in terms:
        matches = []
        is_certified = False
        for entity in entities:
            if _term_matches(term, entity, catalog):
                matches.append(entity.id)
                if entity.id in certified:
                    is_certified = True
        if not matches and _schema_only(term, catalog, entities):
            matches = []
        if matches:
            hits.append(TermHit(term=term, status="found", matches=matches, certified=is_certified))
        else:
            missing.append(term)
            hits.append(TermHit(term=term, status="missing", matches=[], certified=False))
    if not terms or len(missing) == len(terms):
        return AnswerReport("not_answerable", hits, missing, [], tier="lexical")
    if missing:
        return AnswerReport("partial", hits, missing, [], tier="lexical")
    depth = 3 if kwargs.get("depth") is None else kwargs["depth"]
    graph, degrees = kb._answer_graph(kwargs.get("as_of"), kwargs.get("known_at"))
    hub_degree = _hub_degree(kwargs)
    hub_nodes = {node for node, degree in degrees.items() if degree >= hub_degree}
    found_sets = [set(hit.matches) for hit in hits]
    hub_only: list[str] = []
    uncertain = False
    anchor = set.union(*found_sets) if found_sets else set()
    if len(found_sets) > 1:
        for hit, group in zip(hits, found_sets):
            others = set.union(*[item for item in found_sets if item is not group]) if len(found_sets) > 1 else group
            status = _connect(group, others, graph, depth, hub_nodes)
            if status == "none":
                missing.append(hit.term)
            elif status == "hub":
                uncertain = True
                hub_only.append(hit.term)
    if missing:
        return AnswerReport("partial", hits, missing, hub_only, tier="lexical")
    if uncertain:
        return AnswerReport("uncertain", hits, [], hub_only, tier="lexical")
    if not anchor:
        return AnswerReport("not_answerable", hits, missing, [], tier="lexical")
    return AnswerReport("answerable", hits, [], [], tier="lexical")


def _term_matches(term: str, entity: Entity, catalog) -> bool:
    folded = fold(term)
    stemmed = stem(folded)
    hay = set(content_tokens(document_text(entity)))
    spec = catalog.entity_types.get(catalog.resolve_type(entity.type) or "")
    if spec:
        for form in [spec.name, *spec.aliases, *spec.synonyms]:
            hay.update(content_tokens(form))
        for definition in spec.definitions:
            hay.update(content_tokens(str(definition.get("name") or "")))
            for synonym in definition.get("synonyms") or []:
                hay.update(content_tokens(synonym))
    if stemmed in hay or folded in hay:
        return True
    return folded in fold(entity.name) or any(folded == fold(alias) for alias in entity.aliases)


def _schema_only(term: str, catalog, entities: list[Entity]) -> bool:
    folded = stem(fold(term))
    for spec in catalog.entity_types.values():
        forms = set(content_tokens(spec.name) + content_tokens(" ".join(spec.synonyms)) + content_tokens(" ".join(spec.aliases)))
        if folded not in forms and folded not in content_tokens(spec.name):
            continue
        present = [
            entity
            for entity in entities
            if (catalog.resolve_type(entity.type) or entity.type) == spec.name
            or spec.name in _ancestors(catalog, entity.type)
        ]
        if not present:
            return True
    return False


def _ancestors(catalog, type_name: str) -> set[str]:
    found = set()
    current = catalog.resolve_type(type_name) or type_name
    seen: set[str] = set()
    while current and current not in seen:
        seen.add(current)
        found.add(current)
        spec = catalog.entity_types.get(current)
        current = spec.parent if spec else None
    return found


def _connect(starts: set[str], goals: set[str], graph: dict[str, list[str]], depth: int, hubs: set[str]) -> str:
    if starts & goals:
        return "direct"
    saw_hub = False
    queue = [(node, 0, False) for node in starts]
    seen = {(node, False) for node in starts}
    while queue:
        node, dist, used_hub = queue.pop(0)
        if dist > depth:
            continue
        if node in goals and node not in starts:
            if used_hub:
                saw_hub = True
                continue
            return "direct"
        if dist == depth:
            continue
        for nxt in graph.get(node, []):
            step_hub = used_hub or (node in hubs and node not in starts)
            state = (nxt, step_hub)
            if state in seen:
                continue
            seen.add(state)
            queue.append((nxt, dist + 1, step_hub))
    return "hub" if saw_hub else "none"


__all__ = [
    "LexicalAnswerabilityChecker",
    "LLMAnswerabilityChecker",
    "build_answerability_checker",
]
