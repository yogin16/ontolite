"""Row mapping. Shared by writes and retrieval."""

from __future__ import annotations

from .models import (
    AuditEntry,
    Comment,
    Decision,
    Entity,
    Evidence,
    NonDuplicate,
    Preference,
    Relation,
    loads,
)


def entity_from_row(row, *, rev_row=None) -> Entity:
    keys = row.keys()
    revision = rev_row["revision"] if rev_row is not None else (row["revision"] if "revision" in keys else 1)
    event_time = rev_row["event_time"] if rev_row is not None else (row["event_time"] if "event_time" in keys else None)
    is_current = bool(rev_row["is_current"]) if rev_row is not None else (bool(row["is_current"]) if "is_current" in keys else True)
    invalidated_at = (
        rev_row["invalidated_at"]
        if rev_row is not None
        else (row["invalidated_at"] if "invalidated_at" in keys else None)
    )
    invalidated_known_at = (
        rev_row["invalidated_known_at"]
        if rev_row is not None
        else (row["invalidated_known_at"] if "invalidated_known_at" in keys else None)
    )
    return Entity(
        id=row["id"],
        type=row["type"],
        name=row["name"],
        domain=row["domain"],
        aliases=loads(row["aliases"], []),
        props=loads(row["props"], {}),
        external_ids=loads(row["external_ids"], {}),
        source_times=loads(row["source_times"], {}) if "source_times" in keys else {},
        relevance=row["relevance"],
        usage_count=row["usage_count"] or 0,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        archived_at=row["archived_at"],
        prop_meta=loads(row["prop_meta"], {}) if "prop_meta" in keys else {},
        revision=revision,
        event_time=event_time,
        is_current=is_current,
        invalidated_at=invalidated_at,
        invalidated_known_at=invalidated_known_at,
    )


def entity_from_revision_row(row, *, current_row=None) -> Entity:
    keys = row.keys()
    return Entity(
        id=row["id"],
        type=row["type"],
        name=row["name"],
        domain=row["domain"],
        aliases=loads(row["aliases"], []),
        props=loads(row["props"], {}),
        external_ids=loads(row["external_ids"], {}),
        source_times=loads(row["source_times"], {}) if "source_times" in keys else {},
        relevance=current_row["relevance"] if current_row is not None else None,
        usage_count=(current_row["usage_count"] or 0) if current_row is not None else 0,
        created_at=row["created_at"],
        updated_at=row["created_at"],
        archived_at=row["archived_at"],
        prop_meta=loads(row["prop_meta"], {}) if "prop_meta" in keys else {},
        revision=row["revision"],
        event_time=row["event_time"],
        is_current=bool(row["is_current"]),
        invalidated_at=row["invalidated_at"],
        invalidated_known_at=row["invalidated_known_at"],
    )


def non_duplicate_from_row(row) -> NonDuplicate:
    return NonDuplicate(
        left=row["left_id"],
        right=row["right_id"],
        reason=row["reason"],
        at=row["created_at"],
    )


def relation_from_row(row) -> Relation:
    return Relation(
        id=row["id"],
        revision=row["revision"],
        from_entity=row["from_id"],
        type=row["type"],
        to_entity=row["to_id"],
        props=loads(row["props"], {}),
        event_time=row["event_time"],
        is_current=bool(row["is_current"]),
        invalidated_by=row["invalidated_by"],
        invalidated_at=row["invalidated_at"],
        invalidated_known_at=row["invalidated_known_at"],
        certified_by=row["certified_by"],
        certified_at=row["certified_at"],
        confidence=row["confidence"] if row["confidence"] is not None else 1.0,
        created_at=row["created_at"],
    )


def preference_from_row(row) -> Preference:
    return Preference(
        id=row["id"],
        revision=row["revision"],
        subject=row["subject_id"],
        key=row["key"],
        value=row["value"],
        stance=row["stance"],
        strength=row["strength"],
        about_entity=row["about_id"],
        event_time=row["event_time"],
        is_current=bool(row["is_current"]),
        created_at=row["created_at"],
    )


def decision_from_row(row) -> Decision:
    return Decision(
        id=row["id"],
        title=row["title"],
        actor=row["actor_id"],
        steps=loads(row["steps"], []),
        rationale=row["rationale"],
        summary=row["summary"],
        outcome_entity=row["outcome_id"],
        alternative_entities=loads(row["alternatives"], []),
        status=row["status"],
        event_time=row["event_time"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def comment_from_row(row) -> Comment:
    return Comment(
        id=row["id"],
        entity_id=row["entity_id"],
        body=row["body"],
        by=row["by_id"],
        at=row["created_at"],
    )


def evidence_from_row(row) -> Evidence:
    return Evidence(
        source=row["source_id"],
        version=row["version_id"],
        chunk=row["chunk_id"],
        quote=row["quote"],
        confidence=row["confidence"] if row["confidence"] is not None else 1.0,
        target_id=row["target_id"],
    )


def audit_from_row(row) -> AuditEntry:
    return AuditEntry(
        id=row["id"],
        stage=row["stage"],
        target_id=row["target_id"],
        tier_used=row["tier_used"],
        model=row["model"],
        verdict=row["verdict"],
        reason=row["reason"],
        confidence=row["confidence"],
        meta=loads(row["meta"], {}),
        created_at=row["created_at"],
    )
