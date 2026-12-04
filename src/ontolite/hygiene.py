"""Caller-triggered maintenance. Nothing here runs from open()."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .db import chunked
from .models import (
    AuditEntry,
    Contradiction,
    DecayResult,
    DedupePlan,
    Diff,
    Duplicate,
    Entity,
    ExpireItem,
    ExpirePlan,
    Lint,
    OrphanReport,
    PruneResult,
    Readiness,
    ValidationError,
    age_days,
    dumps,
    loads,
    normalize_rel_type,
    normalize_time,
)
from .protocols import model_name
from .stages.resolve import fuzzy_score
from .rows import audit_from_row, entity_from_row, relation_from_row


def _window(kb, since, until):
    start = normalize_time(since, field_name="since")
    end = kb.now() if until is None else normalize_time(until, field_name="until")
    return start, end


def diff(kb, since, until=None) -> Diff:
    """Compute a `Diff` of entities, revisions, and relations created or invalidated within `[since, until]`."""
    if not since:
        start, end = "1970-01-01T00:00:00Z", kb.now() if until is None else normalize_time(until, field_name="until")
    else:
        start, end = _window(kb, since, until)
    ns = kb.namespace

    def ids(sql: str, params: tuple) -> list[str]:
        return [row[0] for row in kb.db.fetchall(sql, params)]

    return Diff(
        entities_created=ids(
            """
            SELECT id FROM ol_entity
            WHERE namespace = ? AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        entities_revised=ids(
            """
            SELECT DISTINCT id FROM ol_entity_revision
            WHERE namespace = ? AND revision > 1 AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        relations_added=ids(
            """
            SELECT DISTINCT id FROM ol_relation
            WHERE namespace = ? AND revision = 1 AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        relations_revised=ids(
            """
            SELECT DISTINCT id FROM ol_relation
            WHERE namespace = ? AND revision > 1 AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        relations_retired=ids(
            """
            SELECT DISTINCT id FROM ol_relation
            WHERE namespace = ? AND invalidated_known_at > ? AND invalidated_known_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        relations_certified=ids(
            """
            SELECT DISTINCT id FROM ol_relation
            WHERE namespace = ? AND certified_at > ? AND certified_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        relations_uncertified=ids(
            """
            SELECT DISTINCT id FROM ol_relation
            WHERE namespace = ? AND uncertified_at > ? AND uncertified_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        preferences_added=ids(
            """
            SELECT DISTINCT id FROM ol_preference
            WHERE namespace = ? AND revision = 1 AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        preferences_revised=ids(
            """
            SELECT DISTINCT id FROM ol_preference
            WHERE namespace = ? AND revision > 1 AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        decisions_created=ids(
            """
            SELECT id FROM ol_decision
            WHERE namespace = ? AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        decisions_updated=ids(
            """
            SELECT id FROM ol_decision
            WHERE namespace = ? AND updated_at > ? AND updated_at <= ? AND updated_at != created_at
            ORDER BY id
            """,
            (ns, start, end),
        ),
        entities_merged=ids(
            """
            SELECT id FROM ol_merge
            WHERE namespace = ? AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        entities_unmerged=ids(
            """
            SELECT id FROM ol_merge
            WHERE namespace = ? AND reverted_at > ? AND reverted_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        source_versions_added=ids(
            """
            SELECT id FROM ol_source_version
            WHERE namespace = ? AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
        comments_added=ids(
            """
            SELECT id FROM ol_comment
            WHERE namespace = ? AND created_at > ? AND created_at <= ?
            ORDER BY id
            """,
            (ns, start, end),
        ),
    )


def _protected(kb) -> set[str]:
    rows = kb.db.fetchall(
        """
        SELECT from_id, to_id FROM ol_relation
        WHERE namespace = ? AND is_current = 1 AND certified_by IS NOT NULL
        """,
        (kb.namespace,),
    )
    found: set[str] = set()
    for row in rows:
        found.add(row["from_id"])
        found.add(row["to_id"])
    return found


def decay(kb, half_life_days: float = 30.0, dry_run: bool = True) -> DecayResult:
    """Recompute entity relevance scores using exponential half-life decay (dry-run by default)."""
    when = kb.now()
    rows = kb.db.fetchall(
        """
        SELECT * FROM ol_entity
        WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
        """,
        (kb.namespace,),
    )
    entities = [entity_from_row(row) for row in rows]
    entity_ids = [entity.id for entity in entities]
    degrees = kb._degrees_batch(entity_ids, None, None) if entity_ids else {}
    sources_map = kb._source_counts(entity_ids) if entity_ids else {}

    planned = []
    for entity in entities:
        degree = degrees.get(entity.id, 0)
        sources = sources_map.get(entity.id, 0)
        recency = 0.5 ** (age_days(when, entity.updated_at or when) / half_life_days) if half_life_days else 0.0
        count = sources + degree
        frequency = count / (count + 1) if count else 0.0
        relevance = round(recency * (1.0 + frequency) / 2.0, 6)
        planned.append({"id": entity.id, "relevance": relevance})

    if not dry_run and planned:
        with kb.db.transaction():
            for item in planned:
                kb.db.execute(
                    "UPDATE ol_entity SET relevance = ? WHERE namespace = ? AND id = ?",
                    (item["relevance"], kb.namespace, item["id"]),
                )
    return DecayResult(dry_run=dry_run, entities=planned)


def prune(
    kb,
    *,
    min_relevance: float | None = None,
    older_than: str | None = None,
    types: list[str] | None = None,
    relation_types: list[str] | None = None,
    include_certified: bool = False,
    delete: bool = False,
    dry_run: bool = True,
) -> PruneResult:
    """Archive or delete low-relevance/stale entities and relations while honoring `certified_by` locks."""
    when = kb.now()
    older = normalize_time(older_than, field_name="older_than") if older_than else None
    protected = set() if include_certified else _protected(kb)
    entity_ids: list[str] = []
    if min_relevance is not None or older or types:
        rows = kb.db.fetchall(
            """
            SELECT * FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
            """,
            (kb.namespace,),
        )
        for row in rows:
            if types and row["type"] not in types:
                continue
            if row["id"] in protected:
                continue
            if min_relevance is not None:
                relevance = row["relevance"]
                if relevance is None or relevance >= min_relevance:
                    continue
            if older and (row["updated_at"] or "") >= older:
                continue
            entity_ids.append(row["id"])
    relation_ids: list[str] = []
    if relation_types:
        for rel_type in relation_types:
            rows = kb.db.fetchall(
                """
                SELECT * FROM ol_relation
                WHERE namespace = ? AND is_current = 1 AND type = ?
                """,
                (kb.namespace, rel_type),
            )
            for row in rows:
                if row["certified_by"] and not include_certified:
                    continue
                stamp = row["event_time"] or row["created_at"]
                if older and stamp >= older:
                    continue
                if older is None and min_relevance is None:
                    relation_ids.append(row["id"])
                elif older and stamp < older:
                    relation_ids.append(row["id"])
    if not dry_run:
        with kb.db.transaction():
            for entity_id in entity_ids:
                if delete:
                    kb.entities.delete(entity_id)
                else:
                    kb.db.execute(
                        "UPDATE ol_entity SET archived_at = ?, updated_at = ? WHERE namespace = ? AND id = ?",
                        (when, when, kb.namespace, entity_id),
                    )
                    kb._record_entity_revision(entity_id, when=when, event_time=when, invalidated_by="prune")
                    kb.db.fts_entity(entity_id, None)
            for relation_id in relation_ids:
                kb._retire_relation_id(relation_id, invalidated_at=when, invalidated_by="prune", when=when)
    return PruneResult(dry_run=dry_run, entities=entity_ids, relations=relation_ids)


def duplicates(kb, type_name: str | None = None) -> list[Duplicate]:
    """Scan active entities for candidate duplicates, excluding pairs marked in `ol_non_duplicate`."""
    sql = """
        SELECT id, type, name_fold FROM ol_entity
        WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
    """
    params: list[Any] = [kb.namespace]
    if type_name:
        sql += " AND type = ?"
        params.append(type_name)
    sql += " ORDER BY id"
    rows = kb.db.fetchall(sql, params)
    rejected = kb._all_non_duplicate_pairs()
    by_type: dict[str, list] = defaultdict(list)
    for row in rows:
        by_type[row["type"]].append(row)
    found: list[Duplicate] = []
    for group in by_type.values():
        for index, left in enumerate(group):
            for right in group[index + 1 :]:
                lo, hi = (left["id"], right["id"]) if left["id"] < right["id"] else (right["id"], left["id"])
                if (lo, hi) in rejected:
                    continue
                score = fuzzy_score(left["name_fold"], right["name_fold"])
                if score is None:
                    continue
                found.append(Duplicate(left=left["id"], right=right["id"], score=round(score, 4)))
    return found


def contradictions(kb) -> list[Contradiction]:
    """Return active relation groups that exceed schema `from_max` or `to_max` cardinality limits."""
    catalog = kb.catalog
    found: list[Contradiction] = []
    for spec in catalog.relation_types.values():
        for side, column, cap in (
            ("from", "from_id", spec.from_max),
            ("to", "to_id", spec.to_max),
        ):
            if cap is None:
                continue
            rows = kb.db.fetchall(
                f"""
                SELECT {column} AS endpoint, id FROM ol_relation
                WHERE namespace = ? AND is_current = 1 AND type = ?
                ORDER BY id
                """,
                (kb.namespace, spec.type),
            )
            grouped: dict[str, list[str]] = defaultdict(list)
            for row in rows:
                grouped[row["endpoint"]].append(row["id"])
            for endpoint, relation_ids in grouped.items():
                if len(relation_ids) > cap:
                    found.append(
                        Contradiction(
                            type=spec.type,
                            side=side,
                            entity_id=endpoint,
                            max_count=cap,
                            relation_ids=relation_ids,
                        )
                    )
    return found


def dedupe_relations(kb, dry_run: bool = True) -> DedupePlan:
    """Find or retire duplicate active relations with identical `(from_id, type, to_id)` endpoints."""
    rows = [
        relation_from_row(row)
        for row in kb.db.fetchall(
            """
            SELECT * FROM ol_relation
            WHERE namespace = ? AND is_current = 1
            ORDER BY id
            """,
            (kb.namespace,),
        )
    ]
    groups: dict[tuple, list] = defaultdict(list)
    for relation in rows:
        groups[(relation.from_entity, relation.type, relation.to_entity)].append(relation)
    planned = []
    when = kb.now()
    for key, relations in groups.items():
        if len(relations) < 2:
            continue
        relations.sort(key=lambda item: (0 if item.certified_by else 1, item.id))
        keeper = relations[0]
        drop = relations[1:]
        merged = dict(keeper.props)
        for relation in drop:
            for prop_key, prop_value in relation.props.items():
                merged.setdefault(prop_key, prop_value)
        planned.append(
            {
                "keep": keeper.id,
                "drop": [relation.id for relation in drop],
                "from_entity": key[0],
                "type": key[1],
                "to_entity": key[2],
            }
        )
        if dry_run:
            continue
        with kb.db.transaction():
            if merged != keeper.props:
                kb.db.execute(
                    "UPDATE ol_relation SET props = ? WHERE namespace = ? AND id = ? AND revision = ?",
                    (dumps(merged), kb.namespace, keeper.id, keeper.revision),
                )
            for relation in drop:
                if relation.certified_by:
                    continue
                kb._retire_relation_id(relation.id, invalidated_at=when, invalidated_by=keeper.id, when=when)
    return DedupePlan(dry_run=dry_run, groups=planned)


def reindex_embeddings(kb, *, type_name: str | None = None, batch_size: int = 64) -> dict[str, Any]:
    """Explicitly compute and store embeddings in `ol_embedding` for active entities."""
    if kb.embedder is None:
        raise ValidationError("reindex_embeddings needs an embedder", code="missing_embedder")
    sql = """
        SELECT * FROM ol_entity
        WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
    """
    params: list[Any] = [kb.namespace]
    if type_name:
        resolved = kb.catalog.resolve_type(type_name) or type_name
        sql += " AND type = ?"
        params.append(resolved)
    sql += " ORDER BY id"
    rows = kb.db.fetchall(sql, params)
    entities = [entity_from_row(row) for row in rows]
    model = model_name(kb.embedder) or "default"
    indexed = 0
    cached = 0
    for batch in chunked(entities, max(1, int(batch_size))):
        _, stats = kb._embed_entities_with_stats(batch, embedder=kb.embedder, force_store=True)
        indexed += stats["computed"]
        cached += stats["cached"]
    return {
        "model": model,
        "total": len(entities),
        "indexed": indexed,
        "cached": cached,
    }


def readiness(kb) -> Readiness:
    """Build a `Readiness` summary of counts, schema coverage, duplicates, contradictions, and lints."""
    try:
        ns = kb.namespace
        counts = {
            "entities": kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_entity WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL",
                (ns,),
            )["n"],
            "relations": kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_relation WHERE namespace = ? AND is_current = 1",
                (ns,),
            )["n"],
            "preferences": kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_preference WHERE namespace = ? AND is_current = 1",
                (ns,),
            )["n"],
            "decisions": kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_decision WHERE namespace = ?",
                (ns,),
            )["n"],
            "sources": kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_source WHERE namespace = ?",
                (ns,),
            )["n"],
        }
        pending_actions = 0
        dead_letter_actions = 0
        dead_letter_lints: list[Lint] = []
        for row in kb.db.fetchall(
            "SELECT key, value FROM ol_meta WHERE namespace = ? AND key LIKE 'action:queue:%'",
            (ns,),
        ):
            payload = loads(row["value"], None)
            if not isinstance(payload, dict):
                continue
            status = str(payload.get("status") or "pending")
            if status == "dead_letter":
                dead_letter_actions += 1
                dead_letter_lints.append(
                    Lint(
                        "dead_letter_action",
                        str(payload.get("id") or row["key"]),
                        f"action {payload.get('action')!r} dead-lettered: {payload.get('last_error') or 'max retries exceeded'}",
                    )
                )
            elif status == "pending":
                pending_actions += 1
        counts["pending_actions"] = pending_actions
        counts["dead_letter_actions"] = dead_letter_actions
        lint: list[Lint] = list(dead_letter_lints)
        entities = kb.db.fetchall(
            """
            SELECT id, type FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
            """,
            (ns,),
        )
        linked = set()
        for row in kb.db.fetchall(
            "SELECT from_id, to_id FROM ol_relation WHERE namespace = ? AND is_current = 1",
            (ns,),
        ):
            linked.add(row["from_id"])
            linked.add(row["to_id"])
        for row in kb.db.fetchall(
            "SELECT subject_id, value, about_id FROM ol_preference WHERE namespace = ? AND is_current = 1",
            (ns,),
        ):
            linked.add(row["subject_id"])
            linked.add(row["value"])
            if row["about_id"]:
                linked.add(row["about_id"])
        catalog = kb.catalog
        for row in entities:
            if row["id"] not in linked:
                lint.append(Lint("orphan_entity", row["id"], "entity has no current link"))
            if catalog.entity_types and catalog.resolve_type(row["type"]) is None:
                lint.append(Lint("type_off_schema", row["id"], f"{row['type']} is not in the schema"))
        evidenced = {
            row["target_id"]
            for row in kb.db.fetchall(
                """
                SELECT target_id FROM ol_evidence
                WHERE namespace = ? AND target_kind = 'relation'
                """,
                (ns,),
            )
        }
        for row in kb.db.fetchall(
            "SELECT id FROM ol_relation WHERE namespace = ? AND is_current = 1",
            (ns,),
        ):
            if row["id"] not in evidenced:
                lint.append(Lint("unsupported_fact", row["id"], "current relation has no evidence"))
        current_relations = {
            row["id"]
            for row in kb.db.fetchall(
                "SELECT id FROM ol_relation WHERE namespace = ? AND is_current = 1",
                (ns,),
            )
        }
        for row in kb.db.fetchall("SELECT id, steps FROM ol_decision WHERE namespace = ?", (ns,)):
            for step in loads(row["steps"], []):
                if step not in current_relations:
                    lint.append(Lint("stale_decision_step", row["id"], f"missing step {step}"))
        return Readiness(
            ready=True,
            counts=counts,
            lint=lint,
            has_schema=bool(catalog.entity_types),
        )
    except Exception as exc:  # store unreadability is a report, not a raise
        return Readiness(
            ready=False,
            counts={},
            lint=[Lint("store", "", str(exc))],
            has_schema=False,
        )


_SINGULAR_RELATION_HINTS = {
    "OWNS",
    "BELONGS_TO",
    "PART_OF",
    "PART_OF_REGULATION",
    "ACCOUNTABLE_FOR",
    "EMITTED_BY",
    "REPORTED_BY",
    "REVIEWED_BY",
    "COLLECTED_BY",
    "UNDERWRITTEN_UNDER",
    "OCCURS_FOR",
    "COVERS",
}

_SEVERITY_RANK = {
    "p0": 0,
    "critical": 0,
    "sev0": 0,
    "p1": 1,
    "high": 1,
    "sev1": 1,
    "p2": 2,
    "medium": 2,
    "sev2": 2,
    "p3": 3,
    "low": 3,
    "sev3": 3,
}


def schema_lint(kb) -> list[Lint]:
    """Audit catalog entity types, relation cardinalities, and survivorship rules for modeling smells."""
    catalog = kb.catalog
    lints: list[Lint] = []

    # 1) Detect scalar properties that look like unnormalized foreign keys or actor refs.
    for type_name, spec in sorted(catalog.entity_types.items()):
        for prop_name, prop_kind in sorted(spec.props.items()):
            if prop_kind == "string" and (
                prop_name.endswith("_id")
                or prop_name.endswith("_ref")
                or prop_name.endswith("_by")
            ):
                lints.append(
                    Lint(
                        code="potential_unnormalized_ref",
                        id=f"{type_name}.{prop_name}",
                        message=(
                            f"scalar string '{prop_name}' on {type_name} looks like a reference; "
                            "consider normalizing to a relation or storing upstream IDs in external_ids"
                        ),
                    )
                )

    # 2) Detect relations whose names imply singular ownership/membership without a cardinality cap.
    for rel_type, rspec in sorted(catalog.relation_types.items()):
        if rspec.from_max is not None or rspec.to_max is not None:
            continue
        if rel_type in _SINGULAR_RELATION_HINTS:
            lints.append(
                Lint(
                    code="unbounded_singular_relation",
                    id=rel_type,
                    message=(
                        f"relation {rel_type} has no from_max/to_max cap; "
                        "set from_max=1 (N:1) or to_max=1 (1:N) if only one active link is valid"
                    ),
                )
            )

    # 3) Detect multi-source entity types that lack explicit survivorship rules.
    sources_by_type: dict[str, set[str]] = defaultdict(set)
    for row in kb.db.fetchall(
        """
        SELECT type, prop_meta FROM ol_entity
        WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
        """,
        (kb.namespace,),
    ):
        meta = loads(row["prop_meta"], {})
        if not isinstance(meta, dict):
            continue
        for entry in meta.values():
            if isinstance(entry, dict) and entry.get("source"):
                sources_by_type[row["type"]].add(str(entry["source"]))

    for type_name, spec in sorted(catalog.entity_types.items()):
        seen = sources_by_type.get(type_name)
        if seen and len(seen) >= 2 and not spec.survivorship:
            lints.append(
                Lint(
                    code="multi_source_no_survivorship",
                    id=type_name,
                    message=(
                        f"{type_name} receives writes from {len(seen)} sources ({', '.join(sorted(seen))}) "
                        "but defines no survivorship rules"
                    ),
                )
            )

    return lints


def expire_entities(
    kb,
    type_name: str,
    *,
    date_field: str = "expires_at",
    status_field: str = "status",
    active_statuses: list[str] | set[str] | tuple[str, ...] | None = None,
    expired_status: str = "expired",
    source: str = "sla_policy",
    unpin_fields: list[str] | None = None,
    retire_relations: list[str] | None = None,
    unpin_related: dict[str, list[str]] | None = None,
    dry_run: bool = True,
) -> ExpirePlan:
    """Expire time-bounded entities past `date_field`, optionally retiring links and auto-unpinning fields."""
    resolved = kb.catalog.resolve_type(type_name) or type_name
    now = kb.now()
    allowed_active = set(active_statuses) if active_statuses is not None else None
    norm_retire = [normalize_rel_type(rt) for rt in (retire_relations or [])]
    norm_unpin_related = {
        normalize_rel_type(rt): list(fields) for rt, fields in (unpin_related or {}).items()
    }
    self_unpin = list(unpin_fields or [])
    items: list[ExpireItem] = []

    for ent in kb.entities.of(resolved).iterate():
        exp = ent.props.get(date_field)
        if not isinstance(exp, str) or not exp or exp > now:
            continue
        cur_status = ent.props.get(status_field)
        if cur_status == expired_status:
            continue
        if allowed_active is not None and cur_status not in allowed_active:
            continue

        to_retire: list[str] = []
        for rt in norm_retire:
            for rel in kb.relations.list(from_entity=ent.id, type=rt).items:
                to_retire.append(rel.id)

        unpin_self_hit = [f for f in self_unpin if f in ent.pinned_props]

        related_hits: dict[str, list[str]] = {}
        for rt, fields in norm_unpin_related.items():
            for rel in kb.relations.list(from_entity=ent.id, type=rt).items:
                target = kb.entities.get(rel.to_entity)
                if not target:
                    continue
                pinned_hit = [f for f in fields if f in target.pinned_props]
                if pinned_hit:
                    related_hits.setdefault(target.id, []).extend(
                        f for f in pinned_hit if f not in related_hits.get(target.id, [])
                    )

        items.append(
            ExpireItem(
                entity_id=ent.id,
                expired_at=exp,
                previous_status=str(cur_status) if cur_status is not None else None,
                retired_relations=to_retire,
                unpinned_self=unpin_self_hit,
                unpinned_related=related_hits,
            )
        )

        if not dry_run:
            with kb.batch():
                if unpin_self_hit:
                    kb.entities.unpin(ent.id, unpin_self_hit)
                kb.entities.update(ent.id, props={status_field: expired_status}, source=source)
                for rel_id in to_retire:
                    kb.relations.delete(rel_id)
                for target_id, fields in related_hits.items():
                    kb.entities.unpin(target_id, fields)
                    kb.comments.add(
                        target_id,
                        f"Maintenance: {ent.id} expired on {exp}; unpinned {', '.join(fields)}.",
                    )

    return ExpirePlan(dry_run=dry_run, type=resolved, items=items)


def overdue_entities(
    kb,
    type_name: str,
    *,
    due_field: str = "due_date",
    status_field: str = "status",
    active_statuses: list[str] | set[str] | tuple[str, ...] | None = None,
    severity_field: str | None = None,
) -> list[Entity]:
    """Return active entities of `type_name` past `due_field`, ordered by severity rank then due date."""
    resolved = kb.catalog.resolve_type(type_name) or type_name
    now = kb.now()
    allowed_active = set(active_statuses) if active_statuses is not None else None
    found: list[Entity] = []
    for ent in kb.entities.of(resolved).iterate():
        if allowed_active is not None and ent.props.get(status_field) not in allowed_active:
            continue
        due = ent.props.get(due_field)
        if isinstance(due, str) and due and due <= now:
            found.append(ent)

    def _sort_key(ent: Entity):
        sev = str(ent.props.get(severity_field, "")).lower() if severity_field else ""
        rank = _SEVERITY_RANK.get(sev, 9) if severity_field else 0
        return (rank, str(ent.props.get(due_field, "")), ent.id)

    return sorted(found, key=_sort_key)


def orphan_entities(
    kb,
    type_name: str,
    *,
    relation_type: str,
    direction: str = "incoming",
    actor_active_field: str | None = None,
) -> OrphanReport:
    """Detect entities missing an active `relation_type` link or linked solely to inactive counterparties."""
    if direction not in {"incoming", "outgoing", "either"}:
        raise ValidationError(
            "direction must be 'incoming', 'outgoing', or 'either'",
            code="invalid_direction",
            field="direction",
        )
    resolved = kb.catalog.resolve_type(type_name) or type_name
    rel_type = normalize_rel_type(relation_type)
    unlinked: list[str] = []
    inactive_linked: list[str] = []

    for ent in kb.entities.of(resolved).iterate():
        counterparties: list[str] = []
        if direction in {"incoming", "either"}:
            for rel in kb.relations.list(to_entity=ent.id, type=rel_type).items:
                counterparties.append(rel.from_entity)
        if direction in {"outgoing", "either"}:
            for rel in kb.relations.list(from_entity=ent.id, type=rel_type).items:
                counterparties.append(rel.to_entity)

        if not counterparties:
            unlinked.append(ent.id)
            continue

        if actor_active_field:
            any_active = False
            for cp_id in counterparties:
                cp = kb.entities.get(cp_id)
                if cp is not None and bool(cp.props.get(actor_active_field, True)):
                    any_active = True
                    break
            if not any_active:
                inactive_linked.append(ent.id)

    return OrphanReport(
        type=resolved,
        relation_type=rel_type,
        direction=direction,
        unlinked=sorted(unlinked),
        inactive_linked=sorted(inactive_linked),
    )


def conflict_digest(
    kb,
    *,
    since: Any = None,
    limit: int = 50,
) -> list[AuditEntry]:
    """Return recent `pinned_kept`, `survivorship_kept`, and `reject_new` lock/conflict audit entries."""
    clauses = [
        "namespace = ?",
        "stage IN ('survivorship', 'contradiction')",
        "verdict IN ('pinned_kept', 'survivorship_kept', 'reject_new')",
    ]
    params: list[Any] = [kb.namespace]
    if since is not None:
        clauses.append("created_at >= ?")
        params.append(normalize_time(since, field_name="since"))
    params.append(max(1, int(limit)))
    rows = kb.db.fetchall(
        f"""
        SELECT * FROM ol_audit
        WHERE {' AND '.join(clauses)}
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        params,
    )
    return [audit_from_row(row) for row in rows]
