"""End-to-end Legal Fact Intelligence & Chronologies Service on `ontolite`.

Demonstrates how a litigation / internal-investigations application (modeled on
Legora Fact Intelligence and Harvey Facts & Chronologies / Fact Graph) layers
cleanly on top of OntoLite's embedded single-file SQLite ontology engine while
keeping OCR / PDF parsing / distributed LLM extraction outside the core DB:

- One SQLite file per matter (`meridian_v_halcyon.db`) for strict ethical walls
  and portable trial-counsel handoffs (`kb.backup()`, `kb.export_snapshot()`)
- Deduplicated content extraction with multi-copy Bates provenance: extract once
  per `content_hash`, cite every forwarded copy (`MFH-0041882`, `MFH-0032823`,
  `MFH-0013482`) with sender/folder/page/quote on `CITED_IN` relation props
- Master Chronology with anchor milestones, fuzzy legal date windows, and
  multi-operator ISO date range queries (`event_date={">=": ..., "<=": ...}`)
- "Who knew what, and when" knowledge timeline via bi-temporal `event_time`
- Partner `Verify` / blue-shield human locks (`pin` + `certify`) immune to
  automated overwrites from late-arriving discovery batches
- Reconciling facts without collapsing distinct events (March 14 payment
  instruction vs. March 15 settlement locked apart via `reject_duplicate`)
- Side-by-side `Inconsistency` ledger (`critical` / `severe` / `minor`)
- Living Work Product staleness detection: `EventBus` automatically marks
  grounded briefs `stale` when late discovery revises or contradicts a cited fact
- Read-only Agent Position Testing (`test_position`) exposed over MCP & OpenAI tools

Run offline with zero dependencies:
    PYTHONPATH=src python3 examples/legal_fact_intelligence.py
"""

from __future__ import annotations

import argparse
import hashlib
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated, Any

import ontolite
from ontolite import (
    KB,
    Event,
    Schema,
    Service,
    ToolRegistry,
    entity,
    prop,
    relation,
    source_priority,
)


# ---------------------------------------------------------------------------
# 1. Domain Ontology (Normalized per docs/guides/modeling-schema.md)
# ---------------------------------------------------------------------------

PARTNER_LADDER = source_priority("partner_review", "senior_associate", "forensic_audit", "agent_extractor")


@entity
class Document:
    """Individual Bates-stamped discovery file copy (`MFH-0041882`)."""

    bates_number: Annotated[str, prop(identity=True)]
    content_hash: Annotated[str, prop(index=True)]
    doc_type: Annotated[
        str,
        prop(enum=("email", "contract", "transcript", "ledger", "forensic_report", "certificate", "ticket"), index=True),
    ]
    batch_id: Annotated[str, prop(index=True)]
    sent_at: Annotated[str, prop(index=True)] = ""
    folder_path: str = ""
    sender: str = ""
    custodian: Annotated[str, prop(index=True)] = ""


@entity
class Fact:
    """Discrete, verifiable factual assertion linked to dates, actors, issues, and Bates sources."""

    key: Annotated[str, prop(identity=True)]
    event_date: Annotated[str, prop(index=True, survivorship=PARTNER_LADDER)]
    date_display: str = ""
    date_precision: Annotated[str, prop(enum=("day", "month", "quarter", "approx"), index=True)] = "day"
    date_end: str = ""
    status: Annotated[
        str,
        prop(enum=("alleged", "verified", "disputed", "undisputed"), index=True, survivorship=PARTNER_LADDER),
    ] = "alleged"
    posture: Annotated[
        str,
        prop(enum=("favorable", "unfavorable", "neutral"), index=True, survivorship=PARTNER_LADDER),
    ] = "neutral"
    key_event: Annotated[bool, prop(index=True)] = False
    is_milestone: Annotated[bool, prop(index=True)] = False
    needs_review: Annotated[bool, prop(index=True, survivorship=PARTNER_LADDER)] = True
    summary: Annotated[str, prop(survivorship="longest")] = ""


@entity
class Person:
    """Individual witness, executive, custodian, or author involved in the dispute."""

    key: Annotated[str, prop(identity=True)]
    role: Annotated[str, prop(index=True)] = ""
    is_witness: Annotated[bool, prop(index=True)] = False


@entity
class Organization:
    """Party or third-party entity in the dispute."""

    key: Annotated[str, prop(identity=True)]
    party_role: Annotated[str, prop(enum=("claimant", "respondent", "third_party"), index=True)] = "third_party"


@entity
class Issue:
    """Legal issue or claim element tracked across the matter (`Issue 1`, `Issue 2`)."""

    key: Annotated[str, prop(identity=True)]
    code: Annotated[str, prop(index=True)]
    burden_of_proof: str = ""
    summary: str = ""


@entity
class Inconsistency:
    """Side-by-side discrepancy between two or more competing factual accounts."""

    key: Annotated[str, prop(identity=True)]
    severity: Annotated[str, prop(enum=("critical", "severe", "minor"), index=True)]
    status: Annotated[str, prop(enum=("open", "resolved", "dismissed"), index=True)] = "open"
    explanation: Annotated[str, prop(survivorship="longest")] = ""
    raised_by: str = "fact_agent"


@entity
class WorkProduct:
    """Living legal work product (chronology, SJ brief section, witness outline) grounded in facts."""

    key: Annotated[str, prop(identity=True)]
    kind: Annotated[str, prop(enum=("chronology", "brief_section", "witness_outline", "memo"), index=True)]
    status: Annotated[str, prop(enum=("draft", "current", "stale", "filed"), index=True)] = "draft"
    stale_reason: str = ""
    fact_count: int = 0
    citation_count: int = 0


@relation(from_=Fact, to=Document, cardinality="M:N")
class CITED_IN:
    """Source citation linking a fact to every Bates copy (`props`: bates_number, page, quote, copy_folder, sender)."""


@relation(from_=Fact, to=[Person, Organization], cardinality="M:N")
class INVOLVES:
    """Actor participation (`props`: role='author'|'recipient'|'actor'|'mentioned'|'witness')."""


@relation(from_=Fact, to=Issue, cardinality="M:N")
class RELATES_TO_ISSUE:
    """Connects a fact to a legal issue with explicit evidentiary stance (`props`: stance='supports'|'undermines'|'neutral')."""


@relation(from_=Inconsistency, to=Fact, cardinality="M:N")
class CONFLICTS_WITH:
    """Links an inconsistency to each competing factual account."""


@relation(from_=Inconsistency, to=Issue, cardinality="M:N")
class AFFECTS_ISSUE:
    """Links an inconsistency to the legal issues it impacts."""


@relation(from_=WorkProduct, to=Fact, cardinality="M:N")
class GROUNDED_IN:
    """Tracks exact `fact_revision_at_draft` so later fact updates or conflicts flag stale briefs."""


@relation(from_=Person, to=Organization, cardinality="N:1")
class AFFILIATED_WITH:
    """Maps a person to their employing or affiliated organization."""


MATTER_SCHEMA = Schema.from_models(
    Document,
    Fact,
    Person,
    Organization,
    Issue,
    Inconsistency,
    WorkProduct,
    CITED_IN,
    INVOLVES,
    RELATES_TO_ISSUE,
    CONFLICTS_WITH,
    AFFECTS_ISSUE,
    GROUNDED_IN,
    AFFILIATED_WITH,
)


# ---------------------------------------------------------------------------
# 2. Service Blueprint: Governed Operations, Living Staleness Hook & MCP
# ---------------------------------------------------------------------------

svc = Service(
    "legal_fact_intelligence",
    schema=MATTER_SCHEMA,
    views=["Document", "Fact", "Person", "Organization", "Issue", "Inconsistency", "WorkProduct"],
)


def _mark_dependent_work_products_stale(kb: KB, fact_id: str, reason: str) -> list[str]:
    """Flag every WorkProduct grounded in `fact_id` as `stale` with an exact explanation."""
    links = kb.relations.list(to_entity=fact_id, type="GROUNDED_IN", limit=200).items
    flagged: list[str] = []
    for edge in links:
        wp = kb.entities.get(edge.from_entity)
        if wp is None:
            continue
        if wp.props.get("status") != "stale" or wp.props.get("stale_reason") != reason:
            kb.entities.update(
                wp.id,
                props={"status": "stale", "stale_reason": reason},
                source="staleness_watcher",
            )
            flagged.append(wp.id)
    return flagged


@svc.on("entity.updated")
def _watch_fact_revisions(kb: KB, event: Event) -> None:
    """Harvey-style living work-product watcher: flag briefs whenever a grounded Fact advances revision."""
    if not event.target_id or not event.target_id.startswith("fact:"):
        return
    fact = kb.entities.get(event.target_id)
    if fact is None:
        return
    links = kb.relations.list(to_entity=fact.id, type="GROUNDED_IN", limit=200).items
    for edge in links:
        draft_rev = int(edge.props.get("fact_revision_at_draft") or 0)
        if fact.revision > draft_rev:
            _mark_dependent_work_products_stale(
                kb,
                fact.id,
                f"Cited fact {fact.props.get('key')} advanced from rev {draft_rev} to rev {fact.revision}",
            )


@svc.on("relation.created")
def _watch_new_conflicts(kb: KB, event: Event) -> None:
    """Flag grounded work products immediately whenever a new Inconsistency challenges a cited Fact."""
    if event.data.get("type") != "CONFLICTS_WITH" or not event.target_id:
        return
    rel = kb.relations.get(event.target_id)
    if rel is None:
        return
    inc = kb.entities.get(rel.from_entity)
    fact = kb.entities.get(rel.to_entity)
    if inc is None or fact is None:
        return
    reason = (
        f"New {inc.props.get('severity')} inconsistency {inc.props.get('key')} "
        f"challenges cited fact {fact.props.get('key')}"
    )
    _mark_dependent_work_products_stale(kb, fact.id, reason)


@svc.write(reads=["Document", "Fact"], writes=["Document", "CITED_IN"])
def ingest_document_copy(
    kb: KB,
    *,
    bates_number: str,
    title: str,
    raw_content: str,
    doc_type: str,
    batch_id: str,
    sent_at: str = "",
    folder_path: str = "",
    sender: str = "",
    custodian: str = "",
) -> dict[str, Any]:
    """Legora pattern: hash content once, reuse extracted facts, and cite EVERY Bates copy."""
    digest = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()[:16]
    prior_copies = kb.entities.of("Document").where(content_hash=digest).all()
    doc = kb.entities.create(
        title,
        "Document",
        props={
            "bates_number": bates_number,
            "content_hash": digest,
            "doc_type": doc_type,
            "batch_id": batch_id,
            "sent_at": sent_at,
            "folder_path": folder_path,
            "sender": sender,
            "custodian": custodian,
        },
        external_ids={"bates": bates_number},
        source=f"discovery:{batch_id}",
    )
    deduped = False
    propagated_citations = 0
    if prior_copies:
        # Upstream pipeline skips LLM re-extraction on identical content hash,
        # but OntoLite attaches a fresh CITED_IN edge for this copy's Bates/folder/sender.
        deduped = True
        canonical_doc = prior_copies[0]
        prior_cites = kb.relations.list(to_entity=canonical_doc.id, type="CITED_IN", limit=500).items
        for cite in prior_cites:
            kb.relations.create(
                cite.from_entity,
                "CITED_IN",
                doc.id,
                props={
                    "bates_number": bates_number,
                    "page": cite.props.get("page", 1),
                    "quote": cite.props.get("quote", ""),
                    "copy_folder": folder_path,
                    "sender": sender,
                    "custodian": custodian,
                },
                event_time=cite.event_time or sent_at or None,
            )
            propagated_citations += 1
    return {
        "document_id": doc.id,
        "bates_number": bates_number,
        "content_hash": digest,
        "deduped_extraction": deduped,
        "propagated_citations": propagated_citations,
    }


@svc.write(reads=["Document", "Person", "Organization", "Issue"], writes=["Fact", "CITED_IN", "INVOLVES", "RELATES_TO_ISSUE"])
def record_fact(
    kb: KB,
    *,
    key: str,
    statement: str,
    event_date: str,
    date_display: str = "",
    date_precision: str = "day",
    date_end: str = "",
    status: str = "alleged",
    posture: str = "neutral",
    key_event: bool = False,
    is_milestone: bool = False,
    summary: str = "",
    citations: list[dict[str, Any]] | None = None,
    actors: list[dict[str, str]] | None = None,
    issues: list[dict[str, str]] | None = None,
    source: str = "agent_extractor",
) -> dict[str, Any]:
    """Record a source-linked Fact with Bates citations, actor roles, and legal issue stances."""
    res = kb.insert.facts(
        {
            "entities": [
                {
                    "type": "Fact",
                    "name": statement,
                    "props": {
                        "key": key,
                        "event_date": event_date,
                        "date_display": date_display or event_date,
                        "date_precision": date_precision,
                        "date_end": date_end or event_date,
                        "status": status,
                        "posture": posture,
                        "key_event": key_event,
                        "is_milestone": is_milestone,
                        "needs_review": status != "verified",
                        "summary": summary or statement,
                    },
                }
            ]
        },
        source=source,
        event_time=f"{event_date}T00:00:00Z" if len(event_date) == 10 else event_date,
    )
    fact = res.entities[0]
    ev_time = f"{event_date}T00:00:00Z" if len(event_date) == 10 else event_date

    for cite in citations or []:
        docs = kb.entities.of("Document").where(bates_number=cite["bates_number"]).all()
        if not docs:
            continue
        doc = docs[0]
        kb.relations.create(
            fact.id,
            "CITED_IN",
            doc.id,
            props={
                "bates_number": cite["bates_number"],
                "page": cite.get("page", 1),
                "quote": cite.get("quote", ""),
                "copy_folder": doc.props.get("folder_path", ""),
                "sender": doc.props.get("sender", ""),
                "custodian": doc.props.get("custodian", ""),
            },
            event_time=ev_time,
        )

    for actor in actors or []:
        target = actor["entity_id"]
        kb.relations.create(
            fact.id,
            "INVOLVES",
            target,
            props={"role": actor.get("role", "mentioned")},
            event_time=ev_time,
        )

    for iss in issues or []:
        kb.relations.create(
            fact.id,
            "RELATES_TO_ISSUE",
            iss["issue_id"],
            props={"stance": iss.get("stance", "neutral")},
            event_time=ev_time,
        )

    return {"fact_id": fact.id, "key": key, "revision": fact.revision}


@svc.write(reads=["Fact", "CITED_IN"], writes=["Fact", "CITED_IN"])
def verify_fact(
    kb: KB,
    *,
    fact_key: str,
    partner: str,
    posture: str | None = None,
) -> dict[str, Any]:
    """Partner Verify / blue-shield lock: pin verified fields and certify all Bates citations."""
    fact = kb.entities.of("Fact").where(key=fact_key).first()
    if fact is None:
        raise ontolite.NotFoundError(f"fact {fact_key} not found", code="not_found")
    updates: dict[str, Any] = {"status": "verified", "needs_review": False}
    if posture is not None:
        updates["posture"] = posture
    updated = kb.entities.update(fact.id, props=updates, source="partner_review")
    pinned = kb.entities.pin(updated.id, ["status", "event_date", "posture", "needs_review"], by=partner)
    certified_edges: list[str] = []
    for cite in kb.relations.list(from_entity=fact.id, type="CITED_IN", limit=100).items:
        kb.relations.certify(cite.id, by=partner)
        certified_edges.append(cite.id)
    return {
        "fact_id": pinned.id,
        "key": fact_key,
        "verified_by": partner,
        "pinned_fields": sorted(pinned.pinned_props),
        "certified_citations": len(certified_edges),
    }


@svc.write(reads=["Fact", "Issue"], writes=["Inconsistency", "CONFLICTS_WITH", "AFFECTS_ISSUE"])
def flag_inconsistency(
    kb: KB,
    *,
    key: str,
    title: str,
    fact_keys: list[str],
    issue_ids: list[str],
    severity: str,
    explanation: str,
    raised_by: str = "fact_agent",
) -> dict[str, Any]:
    """Record a Critical/Severe/Minor inconsistency linking competing factual accounts side by side."""
    inc = kb.entities.create(
        title,
        "Inconsistency",
        props={
            "key": key,
            "severity": severity,
            "status": "open",
            "explanation": explanation,
            "raised_by": raised_by,
        },
        source=raised_by,
    )
    linked_facts: list[str] = []
    for fkey in fact_keys:
        fact = kb.entities.of("Fact").where(key=fkey).first()
        if fact is None:
            continue
        kb.relations.create(inc.id, "CONFLICTS_WITH", fact.id, props={"severity": severity})
        kb.comments.add(fact.id, f"[{severity.upper()} conflict {key}] {explanation}", by=raised_by)
        linked_facts.append(fact.id)
    for issue_id in issue_ids:
        kb.relations.create(inc.id, "AFFECTS_ISSUE", issue_id)
    return {
        "inconsistency_id": inc.id,
        "key": key,
        "severity": severity,
        "linked_facts": linked_facts,
    }


@svc.write(reads=["Fact", "CITED_IN", "RELATES_TO_ISSUE"], writes=["WorkProduct", "GROUNDED_IN"])
def draft_work_product(
    kb: KB,
    *,
    key: str,
    title: str,
    kind: str,
    issue_id: str,
) -> dict[str, Any]:
    """Draft a living work product grounded in all facts for `issue_id` with exact revision pins."""
    rel_edges = kb.relations.list(to_entity=issue_id, type="RELATES_TO_ISSUE", limit=500).items
    facts = []
    total_citations = 0
    seen_bates: set[str] = set()
    for edge in rel_edges:
        fact = kb.entities.get(edge.from_entity)
        if fact is None:
            continue
        cites = kb.relations.list(from_entity=fact.id, type="CITED_IN", limit=100).items
        bates = sorted({str(c.props.get("bates_number")) for c in cites if c.props.get("bates_number")})
        total_citations += len(cites)
        seen_bates.update(bates)
        facts.append((fact, bates))

    wp = kb.entities.create(
        title,
        "WorkProduct",
        props={
            "key": key,
            "kind": kind,
            "status": "current",
            "stale_reason": "",
            "fact_count": len(facts),
            "citation_count": total_citations,
        },
        source="drafting_agent",
    )
    for fact, bates in facts:
        kb.relations.create(
            wp.id,
            "GROUNDED_IN",
            fact.id,
            props={"fact_revision_at_draft": fact.revision, "cited_bates": bates},
        )
    return {
        "work_product_id": wp.id,
        "title": title,
        "fact_count": len(facts),
        "citation_count": total_citations,
        "unique_bates": sorted(seen_bates),
    }


@svc.read(reads=["Fact", "Document", "Issue", "Inconsistency"])
def master_chronology(
    kb: KB,
    *,
    issue_id: str | None = None,
    person_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    posture: str | None = None,
    only_key_events: bool = False,
) -> dict[str, Any]:
    """Build a filtered Master Chronology with milestone anchors, Bates pills, verified shield, and conflicts."""
    query = kb.entities.of("Fact")
    date_filter: dict[str, str] = {}
    if date_from:
        date_filter[">="] = date_from
    if date_to:
        date_filter["<="] = date_to
    if date_filter:
        query = query.where(event_date=date_filter)
    if status:
        query = query.where(status=status)
    if posture:
        query = query.where(posture=posture)
    if only_key_events:
        query = query.where(key_event=True)
    if issue_id:
        query = query.linked_to("RELATES_TO_ISSUE", issue_id)
    if person_id:
        query = query.linked_to("INVOLVES", person_id)

    facts = query.order_by("event_date").all()
    milestones = [
        {"date": f.props["event_date"], "label": f.name, "key": f.props["key"]}
        for f in facts
        if f.props.get("is_milestone")
    ]
    rows: list[dict[str, Any]] = []
    for fact in facts:
        cites = kb.relations.list(from_entity=fact.id, type="CITED_IN", limit=50).items
        bates_pills = sorted({str(c.props.get("bates_number")) for c in cites if c.props.get("bates_number")})
        issues_linked = [
            kb.entities.get(r.to_entity).props.get("code")
            for r in kb.relations.list(from_entity=fact.id, type="RELATES_TO_ISSUE", limit=20).items
            if kb.entities.get(r.to_entity) is not None
        ]
        conflicts = kb.relations.list(to_entity=fact.id, type="CONFLICTS_WITH", limit=20).items
        rows.append(
            {
                "key": fact.props["key"],
                "date": fact.props.get("date_display") or fact.props["event_date"],
                "event_date": fact.props["event_date"],
                "fact": fact.name,
                "status": fact.props["status"],
                "posture": fact.props["posture"],
                "verified_shield": fact.props["status"] == "verified" and "status" in fact.pinned_props,
                "key_event": bool(fact.props.get("key_event")),
                "bates_citations": bates_pills,
                "issues": sorted(x for x in issues_linked if x),
                "conflict_count": len(conflicts),
            }
        )
    return {"milestones": milestones, "count": len(rows), "entries": rows}


@svc.read(reads=["Fact", "Person", "Document"])
def who_knew_what_when(kb: KB, *, person_id: str, by_date: str) -> dict[str, Any]:
    """Establish who knew what, and when, up to `by_date` with source Bates provenance."""
    person = kb.entities.get(person_id)
    facts = (
        kb.entities.of("Fact")
        .where(event_date={"<=": by_date})
        .linked_to("INVOLVES", person_id)
        .order_by("event_date")
        .all()
    )
    timeline: list[dict[str, Any]] = []
    for fact in facts:
        involvement = kb.relations.list(from_entity=fact.id, to_entity=person_id, type="INVOLVES").items
        roles = sorted({str(r.props.get("role", "mentioned")) for r in involvement})
        cites = kb.relations.list(from_entity=fact.id, type="CITED_IN", limit=20).items
        bates = sorted({str(c.props.get("bates_number")) for c in cites if c.props.get("bates_number")})
        timeline.append(
            {
                "date": fact.props["event_date"],
                "fact_key": fact.props["key"],
                "fact": fact.name,
                "roles": roles,
                "status": fact.props["status"],
                "bates": bates,
            }
        )
    return {
        "person": person.name if person else person_id,
        "by_date": by_date,
        "events_known": len(timeline),
        "timeline": timeline,
    }


@svc.read(reads=["Fact", "Issue", "Inconsistency", "Document"])
def test_position(
    kb: KB,
    *,
    proposition: str,
    issue_id: str,
    by_date: str | None = None,
) -> dict[str, Any]:
    """Legora-style position testing: separate supporting vs. undermining facts and open inconsistencies."""
    edges = kb.relations.list(to_entity=issue_id, type="RELATES_TO_ISSUE", limit=200).items
    supporting: list[dict[str, Any]] = []
    undermining: list[dict[str, Any]] = []
    for edge in edges:
        fact = kb.entities.get(edge.from_entity)
        if fact is None:
            continue
        if by_date and fact.props.get("event_date", "") > by_date:
            continue
        cites = kb.relations.list(from_entity=fact.id, type="CITED_IN", limit=20).items
        entry = {
            "key": fact.props["key"],
            "date": fact.props["event_date"],
            "fact": fact.name,
            "verified": fact.props["status"] == "verified",
            "sources": len(cites),
            "bates": sorted({str(c.props.get("bates_number")) for c in cites if c.props.get("bates_number")}),
        }
        stance = edge.props.get("stance", "neutral")
        if stance == "supports":
            supporting.append(entry)
        elif stance == "undermines":
            undermining.append(entry)

    inc_edges = kb.relations.list(to_entity=issue_id, type="AFFECTS_ISSUE", limit=100).items
    open_conflicts = []
    for edge in inc_edges:
        inc = kb.entities.get(edge.from_entity)
        if inc is not None and inc.props.get("status") == "open":
            open_conflicts.append(
                {
                    "key": inc.props["key"],
                    "severity": inc.props["severity"],
                    "title": inc.name,
                    "explanation": inc.props["explanation"],
                }
            )
    return {
        "proposition": proposition,
        "by_date": by_date,
        "supporting_facts": sorted(supporting, key=lambda x: x["date"]),
        "undermining_facts": sorted(undermining, key=lambda x: x["date"]),
        "open_inconsistencies": open_conflicts,
    }


@svc.read(reads=["Fact", "Document", "Inconsistency", "WorkProduct"])
def triage_dashboard(kb: KB) -> dict[str, Any]:
    """Harvey-style matter overview buckets powered by materialized read-only SQL views."""
    fact_stats = kb.sql(
        """
        SELECT
            COUNT(*) AS total_facts,
            SUM(CASE WHEN status = 'verified' THEN 1 ELSE 0 END) AS verified,
            SUM(CASE WHEN needs_review = 1 THEN 1 ELSE 0 END) AS needs_review,
            SUM(CASE WHEN key_event = 1 THEN 1 ELSE 0 END) AS key_events
        FROM v_fact
        """
    )[0]
    doc_stats = kb.sql(
        "SELECT COUNT(*) AS total_copies, COUNT(DISTINCT content_hash) AS unique_documents FROM v_document"
    )[0]
    open_inc = kb.sql(
        "SELECT severity, COUNT(*) AS n FROM v_inconsistency WHERE status = 'open' GROUP BY severity ORDER BY severity"
    )
    stale_wps = kb.sql("SELECT key, name, stale_reason FROM v_workproduct WHERE status = 'stale' ORDER BY key")
    return {
        "facts": fact_stats,
        "documents": doc_stats,
        "open_inconsistencies": {row["severity"]: row["n"] for row in open_inc},
        "stale_work_products": stale_wps,
    }


# ---------------------------------------------------------------------------
# 3. End-to-End Offline Demo: Meridian v. Halcyon (Batch 1 -> Brief -> Batch 2)
# ---------------------------------------------------------------------------

def run_demo(db_path: str | Path | None = None, *, launch_console: bool = False, port: int = 8765) -> None:
    """Execute the full legal fact intelligence lifecycle offline in a SQLite matter file."""
    clock_state = ["2026-10-01T09:00:00Z"]
    if db_path is not None:
        matter_db = Path(db_path)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(matter_db) + suffix)
            if p.exists():
                p.unlink()
        ctx = nullcontext(matter_db)
    else:
        ctx = tempfile.TemporaryDirectory()
    with ctx as target:
        matter_db = Path(target) / "meridian_v_halcyon.db" if db_path is None else Path(target)
        with svc.open(matter_db, level="balanced", clock=lambda: clock_state[0]) as kb:
            ops = svc.bind(kb)

            # 1. Parties, witnesses, and legal issues
            meridian = kb.entities.create("Meridian Logistics", "Organization", props={"key": "ORG-MERIDIAN", "party_role": "claimant"})
            halcyon = kb.entities.create("Halcyon Systems", "Organization", props={"key": "ORG-HALCYON", "party_role": "respondent"})
            dressler = kb.entities.create("Elena Dressler", "Person", props={"key": "PER-DRESSLER", "role": "Head of Operations", "is_witness": True})
            marchetti = kb.entities.create("Marco Marchetti", "Person", props={"key": "PER-MARCHETTI", "role": "VP Finance", "is_witness": True})
            kb.relations.create(dressler.id, "AFFILIATED_WITH", meridian.id)
            kb.relations.create(marchetti.id, "AFFILIATED_WITH", halcyon.id)

            issue1 = kb.entities.create(
                "SLA Routing Compliance",
                "Issue",
                props={"key": "ISS-1", "code": "Issue 1", "burden_of_proof": "Claimant", "summary": "Whether Halcyon breached depot SLA uptime."},
            )
            issue2 = kb.entities.create(
                "Contractual Notice Window (§ 12.3)",
                "Issue",
                props={"key": "ISS-2", "code": "Issue 2", "burden_of_proof": "Respondent", "summary": "Whether Meridian waived breach by giving late notice."},
            )

            # 2. Discovery Batch 1: ingest primary docs + forwarded duplicate copies
            shared_email_body = "From: Elena Dressler. Two routing engine failures occurred at Bristol & Leeds depots this quarter."
            d1 = ops.ingest_document_copy(
                bates_number="MFH-0041882",
                title="Dressler 14 Mar 2024 Routing Email",
                raw_content=shared_email_body,
                doc_type="email",
                batch_id="batch-1",
                sent_at="2024-03-14",
                folder_path="/Custodians/Dressler/Sent",
                sender="e.dressler@meridian.example",
                custodian="Elena Dressler",
            )
            ops.ingest_document_copy(
                bates_number="MFH-0010001",
                title="Master Services Agreement (Signed)",
                raw_content="MSA § 12.3 requires written notice of material breach within 30 days.",
                doc_type="contract",
                batch_id="batch-1",
                sent_at="2023-03-12",
                folder_path="/Contracts/Executed",
                custodian="Legal Dept",
            )
            ops.ingest_document_copy(
                bates_number="MFH-0050110",
                title="Finance Payment Instruction Email",
                raw_content="Marchetti instructs treasury on 14 Mar 2024 to release Q1 settlement.",
                doc_type="email",
                batch_id="batch-1",
                sent_at="2024-03-14",
                custodian="Marco Marchetti",
            )
            ops.ingest_document_copy(
                bates_number="MFH-0050115",
                title="Bank Settlement Ledger Q1",
                raw_content="Treasury ledger settles Halcyon payment on 15 Mar 2024.",
                doc_type="ledger",
                batch_id="batch-1",
                sent_at="2024-03-15",
                custodian="Treasury",
            )
            ops.ingest_document_copy(
                bates_number="MFH-0061200",
                title="Halcyon Return & Deletion Certificate",
                raw_content="Halcyon certifies all Meridian routing logs were permanently deleted on 14 Oct 2025.",
                doc_type="certificate",
                batch_id="batch-1",
                sent_at="2025-10-14",
                custodian="Marco Marchetti",
            )

            # 3. Record structured facts (milestones + core events + similar-but-distinct payments)
            ops.record_fact(
                key="F-001",
                statement="Master Services Agreement signed with § 12.3 30-day breach notice window",
                event_date="2023-03-12",
                status="undisputed",
                posture="favorable",
                key_event=True,
                is_milestone=True,
                citations=[{"bates_number": "MFH-0010001", "page": 14, "quote": "written notice within 30 days"}],
                actors=[{"entity_id": meridian.id, "role": "actor"}, {"entity_id": halcyon.id, "role": "actor"}],
                issues=[{"issue_id": issue2.id, "stance": "supports"}],
            )
            f_routing = ops.record_fact(
                key="F-002",
                statement="Dressler reports two routing engine failures at Bristol and Leeds depots",
                event_date="2024-03-14",
                status="alleged",
                posture="favorable",
                key_event=True,
                is_milestone=True,
                citations=[{"bates_number": "MFH-0041882", "page": 1, "quote": "failed twice this quarter"}],
                actors=[{"entity_id": dressler.id, "role": "author"}, {"entity_id": meridian.id, "role": "actor"}],
                issues=[
                    {"issue_id": issue1.id, "stance": "undermines"},
                    {"issue_id": issue2.id, "stance": "supports"},
                ],
            )
            f_pay_instr = ops.record_fact(
                key="F-003",
                statement="Marchetti instructs finance to release Halcyon Q1 payment",
                event_date="2024-03-14",
                citations=[{"bates_number": "MFH-0050110", "page": 1, "quote": "instructs treasury to release"}],
                actors=[{"entity_id": marchetti.id, "role": "author"}],
            )
            f_pay_settle = ops.record_fact(
                key="F-004",
                statement="Treasury ledger settles Halcyon Q1 payment transfer",
                event_date="2024-03-15",
                citations=[{"bates_number": "MFH-0050115", "page": 3, "quote": "settlement posted 15 Mar"}],
                actors=[{"entity_id": marchetti.id, "role": "mentioned"}],
            )
            ops.record_fact(
                key="F-005",
                statement="Halcyon certifies permanent deletion of Meridian routing logs upon termination",
                event_date="2025-10-14",
                status="alleged",
                posture="favorable",
                key_event=True,
                is_milestone=True,
                citations=[{"bates_number": "MFH-0061200", "page": 1, "quote": "all copies permanently removed"}],
                actors=[{"entity_id": marchetti.id, "role": "author"}, {"entity_id": halcyon.id, "role": "actor"}],
                issues=[{"issue_id": issue2.id, "stance": "supports"}],
            )

            # 4. Forwarded duplicate attachments arrive -> deduplicated extraction, cited to EVERY Bates copy!
            d2 = ops.ingest_document_copy(
                bates_number="MFH-0032823",
                title="FWD: Dressler 14 Mar 2024 Routing Email",
                raw_content=shared_email_body,
                doc_type="email",
                batch_id="batch-1",
                sent_at="2024-03-15",
                folder_path="/Custodians/Board/Inbox",
                sender="e.dressler@meridian.example",
                custodian="Board Secretary",
            )
            d3 = ops.ingest_document_copy(
                bates_number="MFH-0013482",
                title="RE: Dressler 14 Mar 2024 Routing Email",
                raw_content=shared_email_body,
                doc_type="email",
                batch_id="batch-1",
                sent_at="2024-03-16",
                folder_path="/Custodians/Legal/Hold",
                sender="gc@meridian.example",
                custodian="General Counsel",
            )
            assert d1["deduped_extraction"] is False
            assert d2["deduped_extraction"] is True and d2["propagated_citations"] == 1
            assert d3["deduped_extraction"] is True and d3["propagated_citations"] == 1

            # 5. Legora reconciliation invariant: lock payment instruction (Mar 14) != settlement (Mar 15)
            kb.entities.reject_duplicate(
                f_pay_instr["fact_id"],
                f_pay_settle["fact_id"],
                reason="Instruction to pay on Mar 14 is legally distinct from ledger settlement on Mar 15",
            )

            # 6. Partner Verify (blue-shield pin + certify) -> survives later automated overwrite!
            ver = ops.verify_fact(fact_key="F-002", partner="partner:sarah_mcatominey", posture="favorable")
            assert ver["certified_citations"] == 3  # All 3 Bates copies certified!
            kb.entities.update(f_routing["fact_id"], props={"status": "alleged"}, source="agent_extractor")
            assert kb.entities.get(f_routing["fact_id"]).props["status"] == "verified"  # Pin held!

            # 7. Draft living Summary Judgment Brief grounded in Issue 2 facts
            brief = ops.draft_work_product(
                key="WP-SJ-NOTICE",
                title="§ II Notice - SJ brief.docx",
                kind="brief_section",
                issue_id=issue2.id,
            )
            assert brief["fact_count"] == 3
            assert brief["citation_count"] == 5  # 1 (MSA) + 3 (Dressler copies) + 1 (Deletion cert)
            batch1_cp = kb.checkpoint("batch-1-complete")

            # 8. Late-arriving Discovery Batch 2 (1 month later) uncovers contradicting forensic audit!
            clock_state[0] = "2026-11-02T14:30:00Z"
            ops.ingest_document_copy(
                bates_number="MFH-0099401",
                title="Independent Forensic Audit Report",
                raw_content="Forensic recovery located readable Meridian routing logs on Halcyon backup share.",
                doc_type="forensic_report",
                batch_id="batch-2",
                sent_at="2025-11-20",
                custodian="Forensic Expert",
            )
            ops.record_fact(
                key="F-006",
                statement="Forensic audit recovers readable Meridian routing logs in Halcyon supplier share",
                event_date="2025-11-20",
                status="alleged",
                posture="unfavorable",
                key_event=True,
                citations=[{"bates_number": "MFH-0099401", "page": 7, "quote": "readable copies recovered"}],
                actors=[{"entity_id": halcyon.id, "role": "actor"}],
                issues=[{"issue_id": issue2.id, "stance": "undermines"}],
                source="forensic_audit",
            )
            ops.flag_inconsistency(
                key="INC-001",
                title="Deletion certificate contradicted by forensic recovery of readable logs",
                fact_keys=["F-005", "F-006"],
                issue_ids=[issue2.id],
                severity="critical",
                explanation="Certificate MFH-0061200 claims all copies deleted; audit MFH-0099401 recovered live copies.",
                raised_by="fact_agent",
            )

            # 9. Verify EventBus automatically flagged § II Notice brief as STALE!
            wp_after = kb.entities.get(brief["work_product_id"])
            assert wp_after is not None and wp_after.props["status"] == "stale"
            assert "INC-001" in wp_after.props["stale_reason"]

            # 10. Query Master Chronology (date window + issue filter), Who Knew What When, Position Testing & Diff
            chron = ops.master_chronology(date_from="2023-01-01", date_to="2024-12-31")
            assert chron["count"] == 4
            dressler_entry = [r for r in chron["entries"] if r["key"] == "F-002"][0]
            assert dressler_entry["verified_shield"] is True
            assert dressler_entry["bates_citations"] == ["MFH-0013482", "MFH-0032823", "MFH-0041882"]

            knowledge = ops.who_knew_what_when(person_id=dressler.id, by_date="2024-03-31")
            assert knowledge["events_known"] == 1

            position = ops.test_position(
                proposition="Meridian knew of routing failures by March 2024 and waived § 12.3 notice",
                issue_id=issue2.id,
            )
            assert len(position["supporting_facts"]) == 3
            assert len(position["undermining_facts"]) == 1
            assert len(position["open_inconsistencies"]) == 1

            delta = kb.diff(batch1_cp.recorded_at)
            assert len(delta.entities_created) >= 3  # new doc + forensic fact + inconsistency

            # 11. Read-only MCP & OpenAI tool export for Litigation Agent
            agent_reg = svc.tools(base=ToolRegistry(), read_only=True)
            oai_tools = agent_reg.to_openai_tools(read_only=True)
            assert {t["function"]["name"] for t in oai_tools} >= {
                "master_chronology",
                "who_knew_what_when",
                "test_position",
                "triage_dashboard",
            }

            dashboard = ops.triage_dashboard()
            print("Legal Fact Intelligence & Chronologies demo OK:")
            print("  Documents:", dashboard["documents"])
            print("  Facts:", dashboard["facts"])
            print("  Open inconsistencies:", dashboard["open_inconsistencies"])
            print("  Stale work products:", dashboard["stale_work_products"])
            print("  Batch 1 -> Batch 2 new entities:", len(delta.entities_created))
            print("  Read-only agent tools:", sorted(t["function"]["name"] for t in oai_tools))
            if db_path is not None:
                print(f"  Saved matter DB: {matter_db}")
                print(f"  Inspect in browser: ontolite console {matter_db} --port {port} --actor partner:sarah_mcatominey")
            if launch_console:
                from ontolite.console import serve as serve_console

                serve_console(
                    kb,
                    port=port,
                    actor="partner:sarah_mcatominey",
                    title="Meridian v. Halcyon — Legal Fact Intelligence",
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the Legal Fact Intelligence & Chronologies demo.")
    parser.add_argument("--db", default=None, help="Optional path to persist the generated SQLite matter file.")
    parser.add_argument("--console", action="store_true", help="Launch the local OntoLite web console after seeding.")
    parser.add_argument("--port", type=int, default=8765, help="Port for --console (default: 8765).")
    cli_args = parser.parse_args()
    run_demo(db_path=cli_args.db, launch_console=cli_args.console, port=cli_args.port)
