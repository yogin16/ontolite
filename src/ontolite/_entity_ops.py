"""Internal entity revision history, property survivorship, and upsert persistence helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ._primitives import is_visible, merge_source_times, parse_source_times, parse_time
from .models import ConflictError, Entity, ValidationError, Warning, bind_entity, dumps, slug
from .rows import entity_from_revision_row, entity_from_row
from .survivorship import resolve_field_rule, split_survivorship

if TYPE_CHECKING:
    from .kb import KB


def record_entity_revision(
    kb: KB,
    eid: str,
    *,
    when: str,
    event_time: str | None = None,
    invalidated_by: str = "update",
) -> int:
    """Append a bi-temporal snapshot revision row for entity `eid` and retire its predecessor."""
    row = kb._entity_row(eid)
    if row is None:
        return 0
    rev_event_time = event_time or when
    prev = kb._current_entity_rev_row(eid)
    if prev is not None:
        revision = prev["revision"] + 1
        kb.db.execute(
            """
            UPDATE ol_entity_revision
            SET is_current = 0, invalidated_at = ?, invalidated_known_at = ?, invalidated_by = ?
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (rev_event_time, when, invalidated_by, kb.namespace, eid, prev["revision"]),
        )
    else:
        prior = kb.db.fetchone(
            "SELECT MAX(revision) AS revision FROM ol_entity_revision WHERE namespace = ? AND id = ?",
            (kb.namespace, eid),
        )
        revision = (prior["revision"] + 1) if (prior and prior["revision"]) else 1
    kb.db.execute(
        """
        INSERT INTO ol_entity_revision (
            namespace, id, revision, type, name, domain, aliases, props,
            external_ids, source_times, prop_meta, event_time, is_current,
            invalidated_at, invalidated_known_at, invalidated_by, archived_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL, NULL, ?, ?)
        """,
        (
            kb.namespace,
            eid,
            revision,
            row["type"],
            row["name"],
            row["domain"],
            row["aliases"],
            row["props"],
            row["external_ids"],
            row["source_times"],
            row["prop_meta"],
            rev_event_time,
            row["archived_at"],
            when,
        ),
    )
    return revision


def retire_entity_revision(
    kb: KB,
    eid: str,
    *,
    invalidated_at: str,
    invalidated_by: str,
    when: str,
) -> None:
    """Mark the current revision of entity `eid` as non-current without deleting history."""
    kb.db.execute(
        """
        UPDATE ol_entity_revision
        SET is_current = 0, invalidated_at = ?, invalidated_known_at = ?, invalidated_by = ?
        WHERE namespace = ? AND id = ? AND is_current = 1
        """,
        (invalidated_at, when, invalidated_by, kb.namespace, eid),
    )


def pick_entity_revision(
    rows: list[Any],
    as_of_n: str | None,
    known_n: str | None,
    *,
    fallback_to_first: bool = False,
) -> Any:
    """Select the entity revision visible at `(as_of_n, known_n)` from DESC-ordered rows."""
    if not rows:
        return None
    for row in rows:
        if is_visible(row, as_of_n, known_n):
            return None if row["archived_at"] else row
    if fallback_to_first and as_of_n is not None:
        rev1 = rows[-1]
        if known_n is not None and rev1["created_at"] > known_n:
            return None
        if rev1["archived_at"]:
            return None
        start = rev1["event_time"] or rev1["created_at"]
        if start > as_of_n:
            end = rev1["invalidated_at"]
            known_end = rev1["invalidated_known_at"]
            invalidated_visible = bool(
                end and end <= as_of_n and (known_n is None or (known_end and known_end <= known_n))
            )
            if not invalidated_visible:
                return rev1
    return None


def entity_at(
    kb: KB,
    eid: str,
    *,
    as_of: Any = None,
    known_at: Any = None,
    fallback_to_first: bool = False,
) -> Entity | None:
    """Rehydrate entity `eid` as of `(as_of, known_at)` from `ol_entity_revision`."""
    as_of_n = parse_time(as_of, "as_of") if as_of is not None else None
    known_n = parse_time(known_at, "known_at") if known_at is not None else None
    rows = kb.db.fetchall(
        """
        SELECT * FROM ol_entity_revision
        WHERE namespace = ? AND id = ?
        ORDER BY revision DESC
        """,
        (kb.namespace, eid),
    )
    chosen = pick_entity_revision(rows, as_of_n, known_n, fallback_to_first=fallback_to_first)
    if chosen is None:
        return None
    return bind_entity(entity_from_revision_row(chosen, current_row=kb._entity_row(eid)), kb)


def _infer_source_updated(source: str | None, incoming_source_times: dict[str, dict[str, str]]) -> str | None:
    if source and source in incoming_source_times:
        slot = incoming_source_times[source]
        return slot.get("updated_at") or slot.get("created_at")
    if len(incoming_source_times) == 1:
        only_slot = next(iter(incoming_source_times.values()))
        return only_slot.get("updated_at") or only_slot.get("created_at")
    return None


def _build_prop_meta_slot(
    existing_meta: dict[str, Any],
    *,
    source: str | None,
    src_updated: str | None,
    event_time: str | None,
    when: str,
) -> dict[str, Any]:
    slot: dict[str, Any] = {"updated_at": when}
    if source:
        slot["source"] = source
    if src_updated:
        slot["source_updated_at"] = src_updated
    if event_time:
        slot["event_time"] = event_time
    if existing_meta.get("pinned_by"):
        slot["pinned_by"] = existing_meta["pinned_by"]
        if existing_meta.get("pinned_at"):
            slot["pinned_at"] = existing_meta["pinned_at"]
    return slot


def _warn_pinned(
    kb: KB,
    *,
    eid: str,
    key: str,
    pinned_by: str,
    source: str | None,
    when: str,
    warnings: list[Warning],
    action: str | None = None,
) -> None:
    warnings.append(Warning("property_pinned", f"property {key!r} is pinned by {pinned_by}", field=key))
    meta: dict[str, Any] = {"field": key, "pinned_by": pinned_by, "source": source}
    if action:
        meta["action"] = action
    kb._write_audit(
        stage="survivorship",
        target_id=eid,
        tier_used="deterministic",
        model=None,
        verdict="pinned_kept",
        reason=f"property {key!r} is pinned by {pinned_by}",
        confidence=1.0,
        meta=meta,
        when=when,
    )
    kb._emit(
        "conflict.pin_blocked",
        eid,
        when=when,
        field=key,
        pinned_by=pinned_by,
        source=source,
        action=action or "update",
    )


def apply_prop_updates(
    kb: KB,
    *,
    eid: str,
    type_name: str,
    current_props: dict[str, Any],
    current_prop_meta: dict[str, dict[str, Any]],
    incoming_props: dict[str, Any],
    remove_properties: list[str] | None,
    incoming_source_times: dict[str, dict[str, str]],
    source: str | None,
    event_time: str | None,
    when: str,
    override_pins: bool,
    survivorship: Any,
    warnings: list[Warning],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Merge incoming entity property updates and removals respecting pins and survivorship rules."""
    call_policy, call_rules = split_survivorship(survivorship)
    policy = call_policy or kb._survivorship_policy
    type_rules = kb.catalog.survivorship_rules(type_name)
    default_rules = kb._survivorship_rules
    src_updated = _infer_source_updated(source, incoming_source_times)

    merged_props = dict(current_props)
    merged_meta: dict[str, dict[str, Any]] = {
        str(k): dict(v) for k, v in current_prop_meta.items() if isinstance(v, dict)
    }

    for key, incoming_val in incoming_props.items():
        existing_meta = dict(merged_meta.get(key) or {})
        pinned_by = existing_meta.get("pinned_by")
        has_existing = key in current_props
        existing_val = current_props.get(key)

        if pinned_by and not override_pins:
            if not has_existing or existing_val != incoming_val:
                _warn_pinned(kb, eid=eid, key=key, pinned_by=pinned_by, source=source, when=when, warnings=warnings)
            continue

        if has_existing and existing_val == incoming_val:
            if (source and existing_meta.get("source") != source) or (
                src_updated and existing_meta.get("source_updated_at") != src_updated
            ):
                slot = dict(existing_meta)
                if source:
                    slot["source"] = source
                if src_updated:
                    slot["source_updated_at"] = src_updated
                merged_meta[key] = slot
            continue

        if has_existing:
            rule = resolve_field_rule(
                key,
                call_rules=call_rules,
                type_rules=type_rules,
                default_rules=default_rules,
            )
            inc_meta = {
                "source": source,
                "source_updated_at": src_updated,
                "event_time": event_time,
                "updated_at": when,
            }
            decision = policy.resolve_prop(
                key,
                existing_val,
                incoming_val,
                current_meta=existing_meta,
                incoming_meta=inc_meta,
                rule=rule,
            )
            if decision.winner == "current" or (decision.value == existing_val and incoming_val != existing_val):
                warnings.append(
                    Warning(
                        "survivorship_kept",
                        decision.reason or f"kept existing value for {key!r} ({decision.strategy})",
                        field=key,
                    )
                )
                kb._write_audit(
                    stage="survivorship",
                    target_id=eid,
                    tier_used="deterministic",
                    model=None,
                    verdict="survivorship_kept",
                    reason=decision.reason or decision.strategy,
                    confidence=1.0,
                    meta={
                        "field": key,
                        "strategy": decision.strategy,
                        "current_source": existing_meta.get("source"),
                        "incoming_source": source,
                    },
                    when=when,
                )
                kb._emit(
                    "conflict.survivorship_kept",
                    eid,
                    when=when,
                    field=key,
                    strategy=decision.strategy,
                    current_source=existing_meta.get("source"),
                    incoming_source=source,
                )
                continue
            merged_props[key] = decision.value
        else:
            merged_props[key] = incoming_val

        merged_meta[key] = _build_prop_meta_slot(
            existing_meta,
            source=source,
            src_updated=src_updated,
            event_time=event_time,
            when=when,
        )

    for key in remove_properties or []:
        existing_meta = dict(merged_meta.get(key) or {})
        pinned_by = existing_meta.get("pinned_by")
        if pinned_by and not override_pins:
            _warn_pinned(
                kb,
                eid=eid,
                key=key,
                pinned_by=pinned_by,
                source=source,
                when=when,
                warnings=warnings,
                action="remove",
            )
            continue
        merged_props.pop(key, None)
        if not pinned_by:
            merged_meta.pop(key, None)

    return merged_props, merged_meta


def upsert_entity(
    kb: KB,
    *,
    eid: str,
    type_name: str,
    name: str,
    aliases: list[str] | None,
    props: dict[str, Any] | None,
    external_ids: dict[str, Any] | None,
    source_times: dict[str, Any] | None,
    domain: str | None,
    when: str,
    schema_mode: str,
    warnings: list[Warning],
    from_text: bool = False,
    create_only: bool = False,
    domain_set: bool = False,
    source: str | None = None,
    event_time: str | None = None,
    survivorship: Any = None,
    override_pins: bool = False,
) -> Entity | None:
    """Create or merge an entity row, record a bi-temporal revision, and refresh FTS."""
    aliases = list(aliases or [])
    props = dict(props or {})
    external_ids = {str(key): str(value) for key, value in (external_ids or {}).items()}
    parsed_source_times = parse_source_times(source_times)
    if slug(type_name) != eid.split(":", 1)[0]:
        raise ValidationError(
            f"id {eid} does not match type {type_name}",
            code="id_type_mismatch",
            field="id",
        )
    if not kb._schema_check(type_name, props, schema_mode, from_text, warnings):
        return None
    row = kb._entity_row(eid)
    if row and create_only:
        raise ConflictError(f"{eid} already exists", code="conflict", field="id")
    eff_event_time = event_time or when

    if row is None:
        initial_props, initial_meta = apply_prop_updates(
            kb,
            eid=eid,
            type_name=type_name,
            current_props={},
            current_prop_meta={},
            incoming_props=props,
            remove_properties=None,
            incoming_source_times=parsed_source_times,
            source=source,
            event_time=event_time,
            when=when,
            override_pins=True,
            survivorship=survivorship,
            warnings=warnings,
        )
        kb.db.execute(
            """
            INSERT INTO ol_entity (
                namespace, id, type, name, name_fold, domain, aliases, props, external_ids,
                source_times, prop_meta, usage_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                kb.namespace,
                eid,
                type_name,
                name,
                name.casefold(),
                domain,
                dumps(aliases),
                dumps(initial_props),
                dumps(external_ids),
                dumps(parsed_source_times),
                dumps(initial_meta),
                when,
                when,
            ),
        )
        record_entity_revision(kb, eid, when=when, event_time=eff_event_time, invalidated_by="create")
        entity = kb._entity(eid, include_hidden=True)
        assert entity is not None
        kb._touch_fts(entity)
        kb._emit(
            "entity.created",
            eid,
            when=when,
            type=entity.type,
            name=entity.name,
            source=source,
            revision=entity.revision,
        )
        return entity

    current = entity_from_row(row, rev_row=kb._current_entity_rev_row(eid))
    stored_aliases = list(current.aliases)
    if name and name != current.name and name not in stored_aliases:
        stored_aliases.append(name)
    for alias in aliases:
        if alias not in stored_aliases and alias != current.name:
            stored_aliases.append(alias)
    merged_props, merged_prop_meta = apply_prop_updates(
        kb,
        eid=eid,
        type_name=current.type,
        current_props=current.props,
        current_prop_meta=current.prop_meta,
        incoming_props=props,
        remove_properties=None,
        incoming_source_times=parsed_source_times,
        source=source,
        event_time=event_time,
        when=when,
        override_pins=override_pins,
        survivorship=survivorship,
        warnings=warnings,
    )
    merged_external = dict(current.external_ids)
    merged_external.update(external_ids)
    merged_sources = merge_source_times(current.source_times, parsed_source_times)
    merged_domain = domain if domain_set else current.domain
    changed = (
        stored_aliases != current.aliases
        or merged_props != current.props
        or merged_prop_meta != current.prop_meta
        or merged_external != current.external_ids
        or merged_sources != current.source_times
        or merged_domain != current.domain
    )
    if changed:
        kb.db.execute(
            """
            UPDATE ol_entity
            SET aliases = ?, props = ?, external_ids = ?, source_times = ?, prop_meta = ?, domain = ?, updated_at = ?
            WHERE namespace = ? AND id = ?
            """,
            (
                dumps(stored_aliases),
                dumps(merged_props),
                dumps(merged_external),
                dumps(merged_sources),
                dumps(merged_prop_meta),
                merged_domain,
                when,
                kb.namespace,
                eid,
            ),
        )
        record_entity_revision(kb, eid, when=when, event_time=eff_event_time, invalidated_by="upsert")
        entity = kb._entity(eid, include_hidden=True)
        assert entity is not None
        kb._touch_fts(entity)
        changed_props = sorted(k for k in set(current.props) | set(merged_props) if current.props.get(k) != merged_props.get(k))
        kb._emit(
            "entity.updated",
            eid,
            when=when,
            type=entity.type,
            source=source,
            revision=entity.revision,
            changed_props=changed_props,
        )
        return entity
    return bind_entity(current, kb)
