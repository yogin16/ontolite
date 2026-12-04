"""Relation resource: bi-temporal create/update/versions/list/iterate/evidence/certify/uncertify/delete."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterator

from ..filters import compile_where
from ..models import (
    ConflictError,
    NotFoundError,
    Page,
    Relation,
    ValidationError,
    Warning,
    normalize_rel_type,
    relation_id,
    stored_id,
)
from ..protocols import RelationDraft
from ..rows import evidence_from_row, relation_from_row
from ..stages.contradict import build_contradiction_resolver
from ._paging import cursor_decode, iterate_pages, paginate_rows
from .._primitives import UNSET as _UNSET
from .._primitives import is_visible as _visible
from .._primitives import parse_confidence as _confidence
from .._primitives import parse_time as _time

if TYPE_CHECKING:
    from ..kb import KB


class _RelationResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def create(
        self,
        from_entity: str,
        type: str,
        to_entity: str,
        *,
        id: str | None = None,
        props: dict[str, Any] | None = None,
        properties: dict[str, Any] | None = None,
        event_time: Any = None,
        confidence: float = 1.0,
        contradiction: Any = None,
        schema_mode: str | None = None,
    ) -> Relation:
        """Create a relation between two entities and return it.

        Endpoints may be `Entity` records or ids. `type` may be a name or an `@relation` class.
        """
        kb = self._kb
        when = kb.now()
        warnings: list[Warning] = []
        eff_schema_mode = schema_mode or kb.schema_mode
        contradiction_mode = kb.tier_config.resolve_override(
            "contradiction",
            contradiction,
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        contra_resolver = build_contradiction_resolver(kb, contradiction_mode)
        src_id, _, _ = kb._canonical(from_entity)
        dst_id, _, _ = kb._canonical(to_entity)
        rel_type = normalize_rel_type(type)
        merged_props = {**dict(props or {}), **dict(properties or {})}
        eff_event_time = _time(event_time, "event_time") or when
        explicit_id = id
        conf = _confidence(confidence)
        rid = explicit_id or relation_id(src_id, rel_type, dst_id)

        # Phase 1: Evaluate contradiction OUTSIDE BEGIN IMMEDIATE.
        prepared = None
        if contradiction_mode != "off":
            draft = RelationDraft(
                id=rid,
                from_entity=src_id,
                type=rel_type,
                to_entity=dst_id,
                props=merged_props,
                event_time=eff_event_time,
                confidence=conf,
            )
            prepared = kb._prepare_contradiction(draft, contradiction_mode, contra_resolver)

        # Phase 2: Atomic commit inside BEGIN IMMEDIATE.
        with kb.db.transaction():
            src = kb._ensure_ref(from_entity, when, eff_schema_mode, warnings, False)
            dst = kb._ensure_ref(to_entity, when, eff_schema_mode, warnings, False)
            if src is None or dst is None:
                raise ValidationError("relation endpoints were rejected", code="validation")
            relation = kb._write_relation(
                from_id=src[0],
                rel_type=rel_type,
                to_id=dst[0],
                props=merged_props,
                event_time=eff_event_time,
                when=when,
                explicit_id=explicit_id,
                confidence=conf,
                contradiction=contradiction_mode,
                schema_mode=eff_schema_mode,
                warnings=warnings,
                from_text=False,
                create_only=True,
                prepared=prepared,
                contra_resolver=contra_resolver,
            )
        if relation is None:
            raise ConflictError("relation already exists", code="conflict", field="id")
        relation.warnings = warnings
        return relation

    def get(self, relation_id_: Any, *, as_of: str | None = None, known_at: str | None = None) -> Relation | None:
        """Fetch a relation by `Relation` or id, optionally time-traveling to `(as_of, known_at)`."""
        relation_id_ = stored_id(relation_id_, Relation)
        kb = self._kb
        as_of_n = _time(as_of, "as_of") if as_of else None
        known_n = _time(known_at, "known_at") if known_at else None
        rows = kb.db.fetchall(
            """
            SELECT * FROM ol_relation
            WHERE namespace = ? AND id = ?
            ORDER BY revision DESC
            """,
            (kb.namespace, relation_id_),
        )
        for row in rows:
            if _visible(row, as_of_n, known_n):
                return relation_from_row(row)
        return None

    def update(
        self,
        relation_id_: str,
        *,
        props: dict[str, Any] | None = None,
        properties: dict[str, Any] | None = None,
        set_properties: dict[str, Any] | None = None,
        remove_properties: list[str] | None = None,
        event_time: Any = _UNSET,
        contradiction: Any = None,
        expected_revision: int | None = None,
    ) -> Relation:
        """Append a new bi-temporal revision to an existing relation with optional optimistic concurrency."""
        relation_id_ = stored_id(relation_id_, Relation)
        kb = self._kb
        current = self.get(relation_id_)
        if current is None:
            raise NotFoundError(f"{relation_id_} was not found", code="not_found", field="id")
        merged_props = dict(current.props)
        merged_props.update(set_properties or {})
        merged_props.update(props or {})
        merged_props.update(properties or {})
        for key in remove_properties or []:
            merged_props.pop(key, None)
        when = kb.now()
        eff_event_time = current.event_time if event_time is _UNSET else _time(event_time, "event_time")
        contradiction_mode = kb.tier_config.resolve_override(
            "contradiction",
            contradiction,
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        contra_resolver = build_contradiction_resolver(kb, contradiction_mode)
        warnings: list[Warning] = []
        prepared = None
        if contradiction_mode != "off":
            draft = RelationDraft(
                id=current.id,
                from_entity=current.from_entity,
                type=current.type,
                to_entity=current.to_entity,
                props=merged_props,
                event_time=eff_event_time or when,
                confidence=current.confidence,
            )
            prepared = kb._prepare_contradiction(draft, contradiction_mode, contra_resolver)
        with kb.db.transaction():
            if expected_revision is not None:
                fresh = kb.db.fetchone(
                    """
                    SELECT revision FROM ol_relation
                    WHERE namespace = ? AND id = ? AND is_current = 1
                    """,
                    (kb.namespace, current.id),
                )
                fresh_rev = int(fresh["revision"]) if fresh is not None else 0
                if fresh_rev != int(expected_revision):
                    raise ConflictError(
                        f"relation {current.id} revision conflict: expected {expected_revision}, found {fresh_rev}",
                        code="revision_conflict",
                        field="revision",
                    )
            relation = kb._write_relation(
                from_id=current.from_entity,
                rel_type=current.type,
                to_id=current.to_entity,
                props=merged_props,
                event_time=eff_event_time,
                when=when,
                explicit_id=current.id,
                confidence=current.confidence,
                contradiction=contradiction_mode,
                schema_mode=kb.schema_mode,
                warnings=warnings,
                from_text=False,
                create_only=False,
                prepared=prepared,
                contra_resolver=contra_resolver,
            )
            if event_time is not _UNSET and eff_event_time != current.event_time:
                kb._settle_endpoints(
                    rel_type=current.type,
                    from_id=current.from_entity,
                    to_id=current.to_entity,
                    when=when,
                    contradiction=contradiction_mode,
                )
        assert relation is not None
        latest_versions = self.versions(current.id)
        if latest_versions:
            relation = latest_versions[0]
        relation.warnings = warnings
        return relation

    def versions(self, relation_id_: Any) -> list[Relation]:
        """Return all stored bi-temporal revisions of a relation or id, newest first."""
        relation_id_ = stored_id(relation_id_, Relation)
        rows = self._kb.db.fetchall(
            """
            SELECT * FROM ol_relation
            WHERE namespace = ? AND id = ?
            ORDER BY revision DESC
            """,
            (self._kb.namespace, relation_id_),
        )
        if not rows:
            raise NotFoundError(f"{relation_id_} was not found", code="not_found", field="id")
        return [relation_from_row(row) for row in rows]

    def history(self, relation_id_: Any) -> list[Relation]:
        """Return all stored bi-temporal revisions of a relation, newest first (matches `entities.history`)."""
        return self.versions(relation_id_)

    revisions = versions

    revisions = history

    def list(
        self,
        *,
        from_entity: str | None = None,
        to_entity: str | None = None,
        type: str | None = None,
        where: dict[str, Any] | None = None,
        event_after: Any = None,
        event_before: Any = None,
        as_of: Any = None,
        known_at: Any = None,
        include_invalidated: bool = False,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page:
        """Return a cursor-paginated `Page` of relations matching endpoint, type, property, and temporal filters."""
        kb = self._kb
        lim = int(limit or 50)
        as_of_n = _time(as_of, "as_of") if as_of is not None else None
        known_n = _time(known_at, "known_at") if known_at is not None else None
        bitemporal = as_of_n is not None or known_n is not None

        clauses = ["namespace = ?"]
        params: list[Any] = [kb.namespace]
        if not include_invalidated and not bitemporal:
            clauses.append("is_current = 1")
        if from_entity:
            eid, _, _ = kb._canonical(from_entity)
            clauses.append("from_id = ?")
            params.append(eid)
        if to_entity:
            eid, _, _ = kb._canonical(to_entity)
            clauses.append("to_id = ?")
            params.append(eid)
        if type:
            clauses.append("type = ?")
            params.append(normalize_rel_type(type))
        if event_after:
            clauses.append("event_time >= ?")
            params.append(_time(event_after, "event_after"))
        if event_before:
            clauses.append("event_time < ?")
            params.append(_time(event_before, "event_before"))
        where_sql, where_params = compile_where(where)
        if where_sql:
            clauses.append(where_sql)
            params.extend(where_params)
        decoded = cursor_decode(cursor)
        if decoded:
            clauses.append("id > ?")
            params.append(decoded["id"])
        if bitemporal or include_invalidated:
            rows = kb.db.fetchall(
                f"""
                SELECT * FROM ol_relation
                WHERE {' AND '.join(clauses)}
                ORDER BY id, revision DESC
                """,
                params,
            )
            latest = []
            seen = set()
            for row in rows:
                if row["id"] in seen:
                    continue
                if bitemporal and not _visible(row, as_of_n, known_n):
                    continue
                seen.add(row["id"])
                latest.append(row)
            page_rows = latest[: lim + 1]
        else:
            page_rows = kb.db.fetchall(
                f"SELECT * FROM ol_relation WHERE {' AND '.join(clauses)} ORDER BY id LIMIT ?",
                [*params, lim + 1],
            )
        return paginate_rows(page_rows, lim, relation_from_row)

    def iterate(
        self,
        *,
        from_entity: str | None = None,
        to_entity: str | None = None,
        type: str | None = None,
        where: dict[str, Any] | None = None,
        event_after: Any = None,
        event_before: Any = None,
        as_of: Any = None,
        known_at: Any = None,
        include_invalidated: bool = False,
        limit: int = 50,
    ) -> Iterator[Relation]:
        """Yield all matching relations across cursor pages."""
        return iterate_pages(
            lambda cursor: self.list(
                from_entity=from_entity,
                to_entity=to_entity,
                type=type,
                where=where,
                event_after=event_after,
                event_before=event_before,
                as_of=as_of,
                known_at=known_at,
                include_invalidated=include_invalidated,
                limit=limit,
                cursor=cursor,
            )
        )

    def evidence(self, relation_id_: Any, limit: int = 50, cursor: str | None = None) -> Page:
        """Return a cursor-paginated `Page` of provenance `Evidence` linked to a relation or id."""
        relation_id_ = stored_id(relation_id_, Relation)
        kb = self._kb
        params: list[Any] = [kb.namespace, relation_id_]
        sql = "SELECT * FROM ol_evidence WHERE namespace = ? AND target_kind = 'relation' AND target_id = ?"
        decoded = cursor_decode(cursor)
        if decoded:
            sql += " AND id > ?"
            params.append(decoded["id"])
        sql += " ORDER BY id LIMIT ?"
        lim = int(limit)
        params.append(lim + 1)
        rows = kb.db.fetchall(sql, params)
        return paginate_rows(rows, lim, evidence_from_row)

    def certify(self, relation_id_: Any, by: str) -> Relation:
        """Lock an active relation with a human `certified_by` stamp so automatic superseding cannot retire it."""
        relation_id_ = stored_id(relation_id_, Relation)
        kb = self._kb
        current = self.get(relation_id_)
        if current is None:
            raise NotFoundError(f"{relation_id_} was not found", code="not_found", field="id")
        if current.certified_by == by:
            return current
        when = kb.now()
        with kb.db.transaction():
            kb.store_ops.relations.certify_revision(current.id, current.revision, by=by, when=when)
            kb._emit("relation.certified", current.id, when=when, type=current.type, by=by)
        return self.get(relation_id_)  # type: ignore[return-value]

    def uncertify(self, relation_id_: Any) -> Relation:
        """Clear the human `certified_by` lock on an active relation and re-settle constrained endpoints."""
        relation_id_ = stored_id(relation_id_, Relation)
        kb = self._kb
        current = self.get(relation_id_)
        if current is None:
            raise NotFoundError(f"{relation_id_} was not found", code="not_found", field="id")
        when = kb.now()
        with kb.db.transaction():
            kb.store_ops.relations.uncertify_revision(current.id, current.revision, when=when)
            kb._emit("relation.uncertified", current.id, when=when, type=current.type)
            kb._settle_endpoints(
                rel_type=current.type,
                from_id=current.from_entity,
                to_id=current.to_entity,
                when=when,
            )
        refreshed = self.get(relation_id_)
        if refreshed is not None:
            return refreshed
        return self.versions(relation_id_)[0]

    def delete(self, relation_id_: Any) -> None:
        """Non-destructively retire an active relation and re-settle constrained `max_count` endpoints."""
        relation_id_ = stored_id(relation_id_, Relation)
        kb = self._kb
        current = self.get(relation_id_)
        if current is None:
            raise NotFoundError(f"{relation_id_} was not found", code="not_found", field="id")
        when = kb.now()
        with kb.db.transaction():
            kb._retire_relation_id(relation_id_, invalidated_at=when, invalidated_by="delete", when=when)
            kb._settle_endpoints(
                rel_type=current.type,
                from_id=current.from_entity,
                to_id=current.to_entity,
                when=when,
            )
