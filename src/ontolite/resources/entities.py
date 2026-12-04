"""Entity resource, typed EntitySet, cursor/order/aggregate/source-time helpers, candidates, and merge/unmerge."""

from __future__ import annotations

import builtins
import weakref
from typing import TYPE_CHECKING, Any, Callable, Iterator

from .._primitives import UNSET as _UNSET
from .._primitives import compile_source_time_filter as _source_time_filter
from .._primitives import is_visible as _visible
from .._primitives import merge_source_times as _merge_source_times
from .._primitives import new_id as _new
from .._primitives import parse_source_times as _source_times
from .._primitives import parse_time as _time
from ..db import chunked
from ..dsl import FilterExpr, OrderSpec, expr_to_where_dict, merge_where_specs
from ..filters import check_where, compile_where
from ..views import HopSpec, hydrate_hops_batch
from ..models import (
    Candidate,
    ConflictError,
    Entity,
    MergeRecord,
    NonDuplicate,
    NotFoundError,
    Page,
    ValidationError,
    Warning,
    bind_entity,
    dumps,
    entity_id,
    loads,
    normalize_rel_type,
    type_name,
    validate_ident,
)
from ..rows import entity_from_revision_row, entity_from_row, evidence_from_row, non_duplicate_from_row
from ..schema import Catalog, check_entity, descendant_types, read_entity_object
from ..stages._text import document_text, score_documents
from ..stages.resolve import fuzzy_score
from ._merge import execute_merge, execute_unmerge
from ._merge import merge_from_row as _merge_from_row
from ._paging import cursor_decode as _cursor_decode
from ._paging import cursor_encode as _cursor_encode
from ._paging import iterate_pages, paginate_rows
from .links import entity_links, set_links

if TYPE_CHECKING:
    from ..kb import KB


_COLUMN_ORDERS = {
    "id": ("id", False),
    "usage": ("usage_count", True),
    "created": ("created_at", True),
    "updated": ("updated_at", True),
}


def _parse_order(order: Any, type_names: list[str], catalog: Catalog) -> dict:
    if not order:
        return {"key": "id", "expr": "id", "desc": False}
    text = str(order)
    forced: bool | None = None
    if text.startswith("-"):
        forced = True
        text = text[1:]
    elif text.startswith("+"):
        forced = False
        text = text[1:]
    if text in _COLUMN_ORDERS:
        column, default_desc = _COLUMN_ORDERS[text]
        return {"key": text, "expr": column, "desc": default_desc if forced is None else forced}
    ident = validate_ident(text, what="field")
    if not type_names:
        raise ValidationError("ordering by a property needs a type", code="unordered_field", field="order")
    common: set[str] | None = None
    for type_name in type_names:
        spec = catalog.entity_types.get(type_name)
        fields = set(spec.indexed) if spec is not None else set()
        common = fields if common is None else common & fields
    if ident not in (common or ()):
        raise ValidationError(f"{ident} is not an indexed field", code="unordered_field", field="order")
    return {
        "key": ident,
        "expr": f"json_extract(props, '$.{ident}')",
        "desc": False if forced is None else forced,
    }


def _cursor_bounds(cursor: dict | None, spec: dict) -> tuple[str, list]:
    if not cursor:
        return "", []
    if "order" in cursor:
        key = cursor["order"]
        desc = bool(cursor.get("desc"))
        has_value = "value" in cursor
        value = cursor.get("value")
    elif spec["key"] == "usage" and "usage" in cursor:
        key, desc, has_value, value = "usage", True, True, cursor["usage"]
    else:
        key, desc, has_value, value = "id", False, False, None
    if key != spec["key"] or desc != bool(spec["desc"]):
        raise ValidationError("cursor does not match order", code="invalid_cursor", field="cursor")
    if "id" not in cursor:
        raise ValidationError("bad cursor", code="invalid_cursor", field="cursor")
    if spec["key"] == "id":
        op = "<" if spec["desc"] else ">"
        return f"id {op} ?", [cursor["id"]]
    if not has_value:
        raise ValidationError("bad cursor", code="invalid_cursor", field="cursor")
    op = "<" if spec["desc"] else ">"
    expr = spec["expr"]
    return f"({expr} {op} ? OR ({expr} = ? AND id > ?))", [value, value, cursor["id"]]


def _order_value(entity: Entity, spec: dict) -> Any:
    if spec["key"] == "usage":
        return entity.usage_count
    if spec["key"] == "created":
        return entity.created_at
    if spec["key"] == "updated":
        return entity.updated_at
    if spec["key"] == "id":
        return entity.id
    return entity.props.get(spec["key"])


def _aggregate_sql(op: str, field: str | None, declared: dict[str, str] | None) -> str:
    name = str(op or "").lower()
    if name not in {"count", "min", "max", "sum"}:
        raise ValidationError(f"unknown aggregation {op}", code="invalid_operator", field="op")
    if name != "count" and not field:
        raise ValidationError(f"{name} needs a field", code="invalid_where", field="field")
    ident = None
    kind = None
    if field:
        ident = validate_ident(str(field), what="field")
        if declared is not None and ident not in declared:
            raise ValidationError(f"unknown property {ident}", code="unknown_property", field=ident)
        kind = (declared or {}).get(ident)
        if name == "sum" and declared is not None and kind not in {"integer", "float", "number"}:
            raise ValidationError(
                f"sum is not valid for {kind} {ident}",
                code="invalid_operator",
                field=ident,
            )
    if name == "count" and ident is None:
        return "SELECT COUNT(*) AS value"
    expr = f"json_extract(props, '$.{ident}')"
    if name == "count":
        return f"SELECT COUNT({expr}) AS value"
    if name == "sum" or kind in {"integer", "float", "number"}:
        expr = f"CAST({expr} AS REAL)"
    return f"SELECT {name.upper()}({expr}) AS value"


def _pack_entity_filters(
    *,
    type: str | None = None,
    include_subtypes: bool = False,
    domain: str | None = None,
    where: dict[str, Any] | None = None,
    linked_to: tuple[str, str] | list[str] | None = None,
    external_id: tuple[str, str] | list[str] | None = None,
    updated_after: Any = None,
    updated_before: Any = None,
    created_after: Any = None,
    created_before: Any = None,
    source_updated_after: tuple[str, Any] | list[Any] | None = None,
    source_updated_before: tuple[str, Any] | list[Any] | None = None,
    source_created_after: tuple[str, Any] | list[Any] | None = None,
    source_created_before: tuple[str, Any] | list[Any] | None = None,
    order: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    include_archived: bool = False,
) -> dict[str, Any]:
    return {
        "type": type,
        "include_subtypes": include_subtypes,
        "domain": domain,
        "where": where,
        "linked_to": linked_to,
        "external_id": external_id,
        "updated_after": updated_after,
        "updated_before": updated_before,
        "created_after": created_after,
        "created_before": created_before,
        "source_updated_after": source_updated_after,
        "source_updated_before": source_updated_before,
        "source_created_after": source_created_after,
        "source_created_before": source_created_before,
        "order": order,
        "limit": limit,
        "cursor": cursor,
        "include_archived": include_archived,
    }


class EntitySet:
    """Lazy, composable, backend-agnostic EntitySet over an entity type or ontology interface."""

    def __init__(
        self,
        kb: KB,
        type_name: str | None = None,
        *,
        include_subtypes: bool = False,
        interface_name: str | None = None,
        types: tuple[str, ...] | None = None,
        filters: dict[str, Any] | None = None,
        spec: dict[str, Any] | None = None,
        id_resolver: Callable[[], set[str]] | None = None,
        derived: tuple[tuple[str, str, str, str, Any, Any], ...] = (),
        includes: tuple[tuple[str, HopSpec, Any, Any], ...] = (),
        as_of: Any = None,
        known_at: Any = None,
    ):
        self._kb = kb
        self._interface: str | None = None
        self._types: tuple[str, ...] | None = None
        self.include_subtypes = include_subtypes
        if interface_name is not None:
            resolved_iface = kb.catalog.resolve_interface(interface_name)
            if resolved_iface is None:
                raise ValidationError(
                    f"unknown interface {interface_name}",
                    code="unknown_interface",
                    field="interface",
                )
            self._interface = resolved_iface
            self.type: str | None = None
            self._types = tuple(kb.catalog.implementers(resolved_iface))
            self.prop_types = kb.catalog.interface_props(resolved_iface)
            default_spec: dict[str, Any] = {"op": "interfaceBase", "interface": resolved_iface}
        elif type_name is not None:
            resolved = kb.catalog.resolve_type(type_name)
            if resolved is None:
                raise ValidationError(
                    f"unknown entity type {type_name}",
                    code="unknown_entity_type",
                    field="type",
                )
            self.type = resolved
            self.prop_types = kb.catalog.prop_types(resolved)
            default_spec = {"op": "base", "type": resolved, "include_subtypes": bool(include_subtypes)}
        else:
            self.type = None
            self._types = tuple(types) if types is not None else None
            merged_props: dict[str, str] = {}
            if self._types:
                for t in self._types:
                    merged_props.update(kb.catalog.prop_types(t))
            self.prop_types = merged_props
            default_spec = {"op": "base", "types": list(self._types)} if self._types is not None else {"op": "all"}
        self._filters: dict[str, Any] = dict(filters or {})
        self._spec: dict[str, Any] = spec if spec is not None else default_spec
        self._id_resolver = id_resolver
        self._derived: tuple[tuple[str, str, str, str, Any, Any], ...] = tuple(derived)
        self._includes: tuple[tuple[str, HopSpec, Any, Any], ...] = tuple(includes)
        self._as_of = as_of
        self._known_at = known_at

    def _clone(
        self,
        *,
        type_name: str | None = _UNSET,
        include_subtypes: bool | None = None,
        interface_name: str | None = _UNSET,
        types: tuple[str, ...] | None = _UNSET,
        filters: dict[str, Any] | None = None,
        spec: dict[str, Any] | None = None,
        id_resolver: Callable[[], set[str]] | None = _UNSET,
        derived: tuple[tuple[str, str, str, str, Any, Any], ...] | None = None,
        includes: tuple[tuple[str, HopSpec, Any, Any], ...] | None = None,
        as_of: Any = _UNSET,
        known_at: Any = _UNSET,
    ) -> EntitySet:
        return EntitySet(
            self._kb,
            self.type if type_name is _UNSET else type_name,
            include_subtypes=self.include_subtypes if include_subtypes is None else include_subtypes,
            interface_name=self._interface if interface_name is _UNSET else interface_name,
            types=self._types if types is _UNSET else types,
            filters=self._filters if filters is None else filters,
            spec=self._spec if spec is None else spec,
            id_resolver=self._id_resolver if id_resolver is _UNSET else id_resolver,
            derived=self._derived if derived is None else derived,
            includes=self._includes if includes is None else includes,
            as_of=self._as_of if as_of is _UNSET else as_of,
            known_at=self._known_at if known_at is _UNSET else known_at,
        )

    def rollup(
        self,
        alias: str,
        relation_type: str,
        *,
        direction: str = "out",
        agg: str = "count",
        as_of: Any = None,
        known_at: Any = None,
    ) -> EntitySet:
        """Attach a read-only batched link rollup (`count`, `names`, or `ids`) as `entity.props[alias]`."""
        validate_ident(alias, what="derived alias")
        if direction not in {"out", "in", "both"}:
            raise ValidationError(
                f"invalid direction {direction!r}; expected 'out', 'in', or 'both'",
                code="invalid_argument",
                field="direction",
            )
        if agg not in {"count", "names", "ids"}:
            raise ValidationError(
                f"invalid agg {agg!r}; expected 'count', 'names', or 'ids'",
                code="invalid_argument",
                field="agg",
            )
        rel_type = normalize_rel_type(relation_type)
        eff_as_of = as_of if as_of is not None else self._as_of
        eff_known = known_at if known_at is not None else self._known_at
        entry = (alias, rel_type, direction, agg, eff_as_of, eff_known)
        new_derived = (*self._derived, entry)
        return self._clone(
            derived=new_derived,
            spec={
                "op": "derived",
                "source": self._spec,
                "alias": alias,
                "relation": rel_type,
                "direction": direction,
                "agg": agg,
            },
        )

    with_derived = rollup

    def include(
        self,
        alias: str,
        relation_type: str,
        *,
        direction: str = "out",
        target_type: Any = None,
        many: bool = True,
        include_edge_props: bool = False,
        as_of: Any = None,
        known_at: Any = None,
    ) -> EntitySet:
        """Eagerly batch-hydrate related entities onto `entity.props[alias]` (read-only, zero N+1)."""
        validate_ident(alias, what="include alias")
        if direction not in {"out", "in", "both"}:
            raise ValidationError(
                f"invalid direction {direction!r}; expected 'out', 'in', or 'both'",
                code="invalid_argument",
                field="direction",
            )
        rel_type = normalize_rel_type(relation_type)
        t_name: str | None = None
        if target_type is not None:
            t_name = target_type if isinstance(target_type, str) else type_name(target_type)
        eff_as_of = as_of if as_of is not None else self._as_of
        eff_known = known_at if known_at is not None else self._known_at
        spec = HopSpec(
            relation_type=rel_type,
            direction=direction,
            target_type=t_name,
            many=bool(many),
            include_edge_props=bool(include_edge_props),
        )
        return self._clone(
            includes=(*self._includes, (alias, spec, eff_as_of, eff_known)),
            spec={
                "op": "include",
                "source": self._spec,
                "alias": alias,
                "relation": rel_type,
                "direction": direction,
                "target_type": t_name,
                "many": bool(many),
                "include_edge_props": bool(include_edge_props),
            },
        )

    def _apply_derived(self, items: list[Entity]) -> None:
        if not items:
            return
        if self._derived:
            ids = [e.id for e in items]
            kb = self._kb
            grouped: dict[tuple[str, str, Any, Any], list[tuple[str, str]]] = {}
            for alias, rel_type, direction, agg, as_of_v, known_v in self._derived:
                grouped.setdefault((rel_type, direction, as_of_v, known_v), []).append((alias, agg))
            for (rel_type, direction, as_of_v, known_v), specs in grouped.items():
                as_of_n = _time(as_of_v, "as_of") if as_of_v is not None else None
                known_n = _time(known_v, "known_at") if known_v is not None else None
                cur_only = as_of_n is None and known_n is None
                cur_sql = "AND r.is_current = 1" if cur_only else ""
                need_names = any(agg == "names" for _, agg in specs)
                neighbors: dict[str, list[tuple[str, str]]] = {eid: [] for eid in ids}
                for batch in chunked(ids):
                    marks = ", ".join("?" for _ in batch)
                    if direction in {"out", "both"}:
                        rows = kb.db.fetchall(
                            f"""
                            SELECT r.from_id AS src_id, r.to_id AS dst_id, COALESCE(e.name, r.to_id) AS dst_name,
                                   r.event_time, r.invalidated_at, r.created_at, r.invalidated_known_at
                            FROM ol_relation r
                            LEFT JOIN ol_entity e ON e.namespace = r.namespace AND e.id = r.to_id
                            WHERE r.namespace = ? {cur_sql} AND r.type = ? AND r.from_id IN ({marks})
                            ORDER BY dst_name, r.to_id
                            """,
                            [kb.namespace, rel_type, *batch],
                        )
                        for row in rows:
                            if not cur_only and not _visible(row, as_of_n, known_n):
                                continue
                            neighbors[row["src_id"]].append((row["dst_id"], row["dst_name"]))
                    if direction in {"in", "both"}:
                        rows = kb.db.fetchall(
                            f"""
                            SELECT r.to_id AS src_id, r.from_id AS dst_id, COALESCE(e.name, r.from_id) AS dst_name,
                                   r.event_time, r.invalidated_at, r.created_at, r.invalidated_known_at
                            FROM ol_relation r
                            LEFT JOIN ol_entity e ON e.namespace = r.namespace AND e.id = r.from_id
                            WHERE r.namespace = ? {cur_sql} AND r.type = ? AND r.to_id IN ({marks})
                            ORDER BY dst_name, r.from_id
                            """,
                            [kb.namespace, rel_type, *batch],
                        )
                        for row in rows:
                            if not cur_only and not _visible(row, as_of_n, known_n):
                                continue
                            neighbors[row["src_id"]].append((row["dst_id"], row["dst_name"]))
                for ent in items:
                    pairs = neighbors.get(ent.id, [])
                    seen: set[str] = set()
                    uniq: list[tuple[str, str]] = []
                    for dst_id, dst_name in pairs:
                        if dst_id not in seen:
                            seen.add(dst_id)
                            uniq.append((dst_id, dst_name))
                    for alias, agg in specs:
                        if agg == "count":
                            ent.props[alias] = len(uniq)
                        elif agg == "ids":
                            ent.props[alias] = [dst_id for dst_id, _ in uniq]
                        elif agg == "names" and need_names:
                            ent.props[alias] = [dst_name for _, dst_name in uniq]
        if self._includes:
            by_clock: dict[tuple[Any, Any], list[tuple[str, HopSpec, bool]]] = {}
            for alias, hspec, as_of_v, known_v in self._includes:
                by_clock.setdefault((as_of_v, known_v), []).append((alias, hspec, bool(hspec.many)))
            for (as_of_v, known_v), hop_list in by_clock.items():
                hydrated = hydrate_hops_batch(self._kb, items, hop_list, as_of=as_of_v, known_at=known_v)
                for ent in items:
                    ent.props.update(hydrated.get(ent.id, {}))

    def to_spec(self) -> dict[str, Any]:
        """Return a backend-agnostic JSON-serializable query AST describing this ObjectSet."""
        return dict(self._spec)

    def where(self, conditions: dict[str, Any] | FilterExpr | None = None, **kwargs: Any) -> EntitySet:
        """Return a narrowed EntitySet combining dict filters, `refs(Model)` expressions, or kwargs with AND."""
        incoming_expr = expr_to_where_dict(conditions)
        if kwargs:
            incoming = merge_where_specs(incoming_expr, dict(kwargs))
        else:
            incoming = dict(incoming_expr or {})
        if not incoming:
            return self
        if self.prop_types:
            check_where(incoming, self.prop_types)
        merged_where = merge_where_specs(self._filters.get("where"), incoming)
        new_filters = dict(self._filters)
        new_filters["where"] = merged_where
        return self._clone(
            filters=new_filters,
            spec={"op": "filter", "source": self._spec, "where": incoming},
        )

    def domain(self, name: str) -> _EntitySet:
        """Return a narrowed ObjectSet scoped to `domain`."""
        new_filters = dict(self._filters)
        new_filters["domain"] = name
        return self._clone(
            filters=new_filters,
            spec={"op": "filter", "source": self._spec, "domain": name},
        )

    def linked_to(self, relation: str, entity: str) -> _EntitySet:
        """Return a narrowed ObjectSet containing entities linked to `entity` via `relation`.

        `relation` may be a name or an `@relation` class. `entity` may be an `Entity` or an id.
        """
        rel_type = normalize_rel_type(relation)
        eid, _, _ = self._kb._canonical(entity)
        new_filters = dict(self._filters)
        new_filters["linked_to"] = (rel_type, eid)
        return self._clone(
            filters=new_filters,
            spec={"op": "filter", "source": self._spec, "linked_to": [rel_type, eid]},
        )

    def external_id(self, system: str, value: str) -> _EntitySet:
        """Return a narrowed ObjectSet matching `(system, value)` in `external_ids`."""
        ident = validate_ident(str(system), what="external_id")
        new_filters = dict(self._filters)
        new_filters["external_id"] = (ident, str(value))
        return self._clone(
            filters=new_filters,
            spec={"op": "filter", "source": self._spec, "external_id": [ident, str(value)]},
        )

    def order_by(self, expr: str | OrderSpec) -> EntitySet:
        """Return an EntitySet with default sort expression `expr` (string or `FieldRef.asc()`/`.desc()`)."""
        order_str = expr.to_order_str() if isinstance(expr, OrderSpec) else str(expr)
        new_filters = dict(self._filters)
        new_filters["order"] = order_str
        return self._clone(
            filters=new_filters,
            spec={"op": "order", "source": self._spec, "order": order_str},
        )

    def limit(self, n: int) -> _EntitySet:
        """Return an ObjectSet with default page size `n`."""
        new_filters = dict(self._filters)
        new_filters["limit"] = max(1, int(n))
        return self._clone(
            filters=new_filters,
            spec={"op": "limit", "source": self._spec, "limit": max(1, int(n))},
        )

    @property
    def link(self) -> Any:
        """Follow a relation by the side name declared on `@relation`, as in `.link.contracts`."""
        return set_links(self)

    def pivot(
        self,
        relation: str,
        *,
        direction: str = "out",
        target_type: str | None = None,
        as_of: Any = None,
        known_at: Any = None,
    ) -> _EntitySet:
        """Follow `relation` (`'out'`, `'in'`, or `'both'`) to produce a lazy ObjectSet of linked entities.

        `relation` may be a name or an `@relation` class. `target_type` may be a name or an `@entity` class.
        """
        rel_type = normalize_rel_type(relation)
        if direction not in {"out", "in", "both"}:
            raise ValidationError("direction must be 'out', 'in', or 'both'", code="invalid_argument", field="direction")
        resolved_target: str | None = None
        if target_type is not None:
            resolved_target = self._kb.catalog.resolve_type(target_type)
            if resolved_target is None:
                raise ValidationError(
                    f"unknown entity type {target_type}",
                    code="unknown_entity_type",
                    field="target_type",
                )
        parent_set = self
        kb = self._kb
        eff_as_of = as_of if as_of is not None else self._as_of
        eff_known = known_at if known_at is not None else self._known_at

        def _resolve_pivot() -> set[str]:
            src_ids = parent_set.ids()
            if not src_ids:
                return set()
            as_of_n = _time(eff_as_of, "as_of") if eff_as_of is not None else None
            known_n = _time(eff_known, "known_at") if eff_known is not None else None
            found: set[str] = set()
            if as_of_n is None and known_n is None:
                for batch in chunked(src_ids):
                    marks = ", ".join("?" for _ in batch)
                    if direction in {"out", "both"}:
                        rows = kb.db.fetchall(
                            f"""
                            SELECT to_id FROM ol_relation
                            WHERE namespace = ? AND is_current = 1 AND type = ? AND from_id IN ({marks})
                            """,
                            [kb.namespace, rel_type, *batch],
                        )
                        found.update(r["to_id"] for r in rows)
                    if direction in {"in", "both"}:
                        rows = kb.db.fetchall(
                            f"""
                            SELECT from_id FROM ol_relation
                            WHERE namespace = ? AND is_current = 1 AND type = ? AND to_id IN ({marks})
                            """,
                            [kb.namespace, rel_type, *batch],
                        )
                        found.update(r["from_id"] for r in rows)
            else:
                src_lookup = set(src_ids)
                chosen: dict[str, Any] = {}
                for batch in chunked(src_ids):
                    marks = ", ".join("?" for _ in batch)
                    rows = kb.db.fetchall(
                        f"""
                        SELECT * FROM ol_relation
                        WHERE namespace = ? AND type = ?
                          AND (from_id IN ({marks}) OR to_id IN ({marks}))
                        ORDER BY id, revision DESC
                        """,
                        [kb.namespace, rel_type, *batch, *batch],
                    )
                    for row in rows:
                        rid = row["id"]
                        if rid in chosen:
                            continue
                        if _visible(row, as_of_n, known_n):
                            chosen[rid] = row
                for row in chosen.values():
                    if direction in {"out", "both"} and row["from_id"] in src_lookup:
                        found.add(row["to_id"])
                    if direction in {"in", "both"} and row["to_id"] in src_lookup:
                        found.add(row["from_id"])
            return found

        pivot_spec: dict[str, Any] = {
            "op": "pivot",
            "source": self._spec,
            "relation": rel_type,
            "direction": direction,
        }
        if resolved_target is not None:
            pivot_spec["target_type"] = resolved_target
        if eff_as_of is not None:
            pivot_spec["as_of"] = str(eff_as_of)
        if eff_known is not None:
            pivot_spec["known_at"] = str(eff_known)
        return EntitySet(
            self._kb,
            resolved_target,
            filters={},
            spec=pivot_spec,
            id_resolver=_resolve_pivot,
            as_of=eff_as_of,
            known_at=eff_known,
        )

    def _combine(self, other: _EntitySet, op: str) -> _EntitySet:
        if not isinstance(other, _EntitySet):
            raise ValidationError(f"{op} requires another EntitySet", code="invalid_argument", field="other")
        left_set = self
        right_set = other

        def _resolve_set() -> set[str]:
            left_ids = set(left_set.ids())
            right_ids = set(right_set.ids())
            if op == "union":
                return left_ids | right_ids
            if op == "intersect":
                return left_ids & right_ids
            return left_ids - right_ids

        same_type = self.type if (self.type is not None and self.type == other.type) else None
        combined_types: tuple[str, ...] | None = None
        if same_type is None:
            t_set: list[str] = []
            for s in (self, other):
                if s.type:
                    if s.type not in t_set:
                        t_set.append(s.type)
                elif s._types:
                    for t in s._types:
                        if t not in t_set:
                            t_set.append(t)
            if t_set:
                combined_types = tuple(t_set)
        return _EntitySet(
            self._kb,
            same_type,
            types=combined_types,
            filters={},
            spec={"op": op, "left": self._spec, "right": other._spec},
            id_resolver=_resolve_set,
        )

    def union(self, other: _EntitySet) -> _EntitySet:
        """Return a lazy ObjectSet containing entities in either `self` or `other`."""
        return self._combine(other, "union")

    def intersect(self, other: _EntitySet) -> _EntitySet:
        """Return a lazy ObjectSet containing entities present in both `self` and `other`."""
        return self._combine(other, "intersect")

    def subtract(self, other: _EntitySet) -> _EntitySet:
        """Return a lazy ObjectSet containing entities in `self` that are not in `other`."""
        return self._combine(other, "subtract")

    def _merge_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        merged = dict(kwargs)
        base_where = self._filters.get("where")
        extra_where = expr_to_where_dict(kwargs.get("where")) if kwargs.get("where") is not None else None
        combined_where = merge_where_specs(base_where, extra_where)
        merged["where"] = combined_where or None
        for key in ("domain", "linked_to", "external_id", "order"):
            if merged.get(key) is None and self._filters.get(key) is not None:
                merged[key] = self._filters[key]
        if merged.get("limit") is None and self._filters.get("limit") is not None:
            merged["limit"] = self._filters["limit"]
        return merged

    def _call(self, kwargs: dict[str, Any], mode: str, op: str | None = None, field: str | None = None):
        merged = self._merge_kwargs(kwargs)
        if self.prop_types:
            check_where(merged.get("where"), self.prop_types)
        if self.type is not None:
            merged["type"] = self.type
            merged["include_subtypes"] = self.include_subtypes
        elif self._types is not None:
            merged["types"] = list(self._types)
        if self._id_resolver is not None:
            merged["ids"] = self._id_resolver()
        return self._kb.entities._query(
            merged,
            mode=mode,
            prop_types=self.prop_types or None,
            op=op,
            field=field,
        )

    def ids(self) -> list[str]:
        """Return all matching entity IDs in deterministic order."""
        return [entity.id for entity in self.iterate()]

    def all(self) -> list[Entity]:
        """Materialize all entities matching this ObjectSet across cursor pages."""
        return list(self.iterate())

    def first(self) -> Entity | None:
        """Return the first matching entity in this ObjectSet, or `None` if empty."""
        page = self.list(limit=1)
        return page.items[0] if page.items else None

    def exists(self) -> bool:
        """Return `True` if at least one entity matches this ObjectSet."""
        return self.count() > 0

    def list(
        self,
        *,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        order: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        include_archived: bool = False,
    ) -> Page:
        """Return a cursor-paginated `Page` of entities matching this ObjectSet."""
        eff_limit = limit if limit is not None else int(self._filters.get("limit") or 50)
        page = self._call(
            _pack_entity_filters(
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                order=order,
                limit=eff_limit,
                cursor=cursor,
                include_archived=include_archived,
            ),
            "page",
        )
        if (self._as_of is not None or self._known_at is not None) and page.items:
            hist_items: list[Entity] = []
            for ent in page.items:
                h = self._kb.entities.get(ent.id, as_of=self._as_of, known_at=self._known_at)
                if h is not None:
                    hist_items.append(h)
            page = Page(items=hist_items, next_cursor=page.next_cursor)
        if (self._derived or self._includes) and page.items:
            self._apply_derived(page.items)
        return page

    def iterate(
        self,
        *,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        order: str | None = None,
        limit: int = 50,
        include_archived: bool = False,
    ) -> Iterator[Entity]:
        """Yield all entities of this type matching the filters across cursor pages."""
        return iterate_pages(
            lambda cursor: self.list(
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                order=order,
                limit=limit,
                cursor=cursor,
                include_archived=include_archived,
            )
        )

    def count(
        self,
        *,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        include_archived: bool = False,
    ) -> int:
        """Count entities of this type matching the given filters."""
        return self._call(
            _pack_entity_filters(
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                include_archived=include_archived,
            ),
            "count",
        )

    def aggregate(
        self,
        op: str,
        field: str | None = None,
        *,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        include_archived: bool = False,
    ) -> Any:
        """Compute `count`, `min`, `max`, or `sum` over entities of this type."""
        return self._call(
            _pack_entity_filters(
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                include_archived=include_archived,
            ),
            "aggregate",
            op=op,
            field=field,
        )

    def linked(
        self,
        relation: str,
        entity: str,
        *,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        order: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        include_archived: bool = False,
    ) -> Page:
        """Return entities of this type linked to `entity` via `relation`."""
        return self.list(
            linked_to=(relation, entity),
            domain=domain,
            where=where,
            external_id=external_id,
            updated_after=updated_after,
            updated_before=updated_before,
            created_after=created_after,
            created_before=created_before,
            source_updated_after=source_updated_after,
            source_updated_before=source_updated_before,
            source_created_after=source_created_after,
            source_created_before=source_created_before,
            order=order,
            limit=limit,
            cursor=cursor,
            include_archived=include_archived,
        )

    def count_by(self, field: str) -> dict[Any, int]:
        """Count matching entities grouped by property `field` (or built-in `type` / `domain`)."""
        rows = self.group_by(field, agg={"count": "*"})
        return {row[field]: int(row["count"]) for row in rows}

    def group_by(
        self,
        field: str,
        *,
        agg: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Group matching entities by `field` and compute aggregations (`*` count, `sum`, `avg`, `min`, `max`)."""
        ident = validate_ident(str(field), what="group_by field")
        agg_map = dict(agg or {"count": "*"})
        return self._call(
            {"_group_by_field": ident, "_group_by_agg": agg_map},
            "group_by",
        )

    def candidates(
        self,
        surface: str,
        *,
        external_ids: dict | None = None,
        props: dict[str, Any] | None = None,
        domain: str | None = None,
        exclude_rejected_for: str | None = None,
        limit: int = 10,
    ) -> list[Candidate]:
        """Rank candidate entities of this type matching `surface`, `external_ids`, or `identity_fields` in `props`."""
        return self._kb.entities.candidates(
            surface,
            type=self.type,
            include_subtypes=self.include_subtypes,
            external_ids=external_ids,
            props=props,
            domain=domain,
            exclude_rejected_for=exclude_rejected_for,
            limit=limit,
        )


_EntitySet = EntitySet


def _normalize_fields(fields: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(fields, str):
        raw = [fields]
    elif isinstance(fields, (list, tuple, set)):
        raw = list(fields)
    else:
        raise ValidationError("fields must be a field name or list of field names", code="invalid_field", field="fields")
    if not raw:
        raise ValidationError("fields must not be empty", code="missing_field", field="fields")
    cleaned: list[str] = []
    for item in raw:
        ident = validate_ident(str(item), what="field")
        if ident not in cleaned:
            cleaned.append(ident)
    return cleaned


class _EntityResource:
    def __init__(self, kb: KB):
        self._kb = kb
        self._saved_objects: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    def _only(self, entity: Entity) -> _EntitySet:
        """Return an ObjectSet containing just this stored entity."""
        return _EntitySet(
            self._kb,
            entity.type,
            spec={"op": "ids", "ids": [entity.id]},
            id_resolver=lambda: {entity.id},
        )

    def _links_for(self, entity: Entity) -> Any:
        """Return the side-named links of a stored entity."""
        return entity_links(entity)

    def create(
        self,
        name: Any,
        type: Any = None,
        *,
        id: str | None = None,
        domain: Any = _UNSET,
        aliases: list[str] | None = None,
        props: dict[str, Any] | None = None,
        properties: dict[str, Any] | None = None,
        external_ids: dict[str, Any] | None = None,
        source_times: dict[str, Any] | None = None,
        source: str | None = None,
        event_time: Any = None,
        schema_mode: str | None = None,
    ) -> Entity:
        """Create a new entity and return it. `type` may be a name or an `@entity` class.

        Pass a model instance to read its type and properties:
        `kb.entities.create(Company(name="Acme", key="ACME"))`.
        The returned `Entity` can be passed anywhere an id is accepted. Fails if the entity already exists.
        """
        if not isinstance(name, str):
            if type is not None:
                raise ValidationError(
                    "an entity object already carries its type",
                    code="invalid_argument",
                    field="type",
                )
            return self._create_from_object(
                name,
                id=id,
                domain=domain,
                aliases=aliases,
                props=props,
                properties=properties,
                external_ids=external_ids,
                source_times=source_times,
                source=source,
                event_time=event_time,
                schema_mode=schema_mode,
            )
        if type is None:
            raise ValidationError("type is required", code="missing_field", field="type")
        kb = self._kb
        when = kb.now()
        eff_event_time = _time(event_time, "event_time") if event_time is not None else None
        resolved_type = kb._resolve_type_name(type)
        if id:
            eid, _, parsed_name = kb._canonical(id if isinstance(id, Entity) else str(id))
            if not name:
                name = parsed_name
        else:
            eid = entity_id(resolved_type, name)
        merged_props = dict(props or {})
        merged_props.update(properties or {})
        with kb.db.transaction():
            entity = kb._upsert_entity(
                eid=eid,
                type_name=resolved_type,
                name=name,
                aliases=list(aliases or []),
                props=merged_props,
                external_ids=external_ids or {},
                source_times=source_times or {},
                domain=None if domain is _UNSET else domain,
                when=when,
                schema_mode=schema_mode or kb.schema_mode,
                warnings=[],
                create_only=True,
                domain_set=domain is not _UNSET,
                source=source,
                event_time=eff_event_time,
            )
        if entity is None:
            raise ValidationError("entity was not stored", code="validation")
        return entity

    def _create_from_object(
        self,
        obj: Any,
        *,
        id: str | None = None,
        domain: Any = _UNSET,
        aliases: list[str] | None = None,
        props: dict[str, Any] | None = None,
        properties: dict[str, Any] | None = None,
        external_ids: dict[str, Any] | None = None,
        source_times: dict[str, Any] | None = None,
        source: str | None = None,
        event_time: Any = None,
        schema_mode: str | None = None,
        _seen: dict[int, Entity] | None = None,
    ) -> Entity:
        if isinstance(obj, Entity):
            return obj
        if isinstance(obj, type):
            raise ValidationError(
                "pass a model instance, or create(name, Type)",
                code="invalid_argument",
                field="name",
            )
        try:
            cached = self._saved_objects.get(obj)
        except TypeError:
            cached = None
        if cached is not None:
            return cached
        seen = {} if _seen is None else _seen
        key = builtins.id(obj)
        if key in seen:
            return seen[key]
        spec = read_entity_object(obj)
        merged_props = dict(spec["props"])
        merged_props.update(props or {})
        merged_props.update(properties or {})
        chosen_domain = domain
        if chosen_domain is _UNSET and spec.get("domain") is not None:
            chosen_domain = spec["domain"]
        entity = self.create(
            spec["name"],
            spec["type"],
            id=id if id is not None else spec.get("id"),
            domain=chosen_domain,
            aliases=list(spec["aliases"] if aliases is None else aliases),
            props=merged_props,
            external_ids=dict(spec["external_ids"] if external_ids is None else external_ids),
            source_times=dict(spec["source_times"] if source_times is None else source_times),
            source=source,
            event_time=event_time,
            schema_mode=schema_mode,
        )
        seen[key] = entity
        try:
            self._saved_objects[obj] = entity
        except TypeError:
            pass
        for rel_type, values in spec["links"]:
            for value in values:
                if isinstance(value, (str, Entity)):
                    target: Any = value
                else:
                    target = self._create_from_object(
                        value,
                        source=source,
                        event_time=event_time,
                        schema_mode=schema_mode,
                        _seen=seen,
                    )
                self._kb.relations.create(entity, rel_type, target, event_time=event_time, schema_mode=schema_mode)
        return entity

    def get(
        self,
        entity_id_: str,
        *,
        as_of: Any = None,
        known_at: Any = None,
    ) -> Entity | None:
        """Fetch an entity by `Entity` or id, optionally time-traveling to `(as_of, known_at)`."""
        eid, _, _ = self._kb._canonical(entity_id_)
        if as_of is None and known_at is None:
            return self._kb._entity(eid, include_hidden=False)
        return self._kb._entity_at(eid, as_of=as_of, known_at=known_at, fallback_to_first=False)

    def versions(self, entity_id_: str) -> list[Entity]:
        """Return all stored bi-temporal revisions of an entity or id, newest first."""
        kb = self._kb
        eid, _, _ = kb._canonical(entity_id_)
        rows = kb.db.fetchall(
            """
            SELECT * FROM ol_entity_revision
            WHERE namespace = ? AND id = ?
            ORDER BY revision DESC
            """,
            (kb.namespace, eid),
        )
        if not rows:
            raise NotFoundError(f"{eid} was not found", code="not_found", field="id")
        current_row = kb._entity_row(eid)
        return [bind_entity(entity_from_revision_row(row, current_row=current_row), kb) for row in rows]

    def history(self, entity_id_: str) -> list[Entity]:
        """Return all stored bi-temporal revisions of an entity, newest first (matches `relations.history`)."""
        return self.versions(entity_id_)

    def pin(self, entity_id_: str, fields: str | list[str], *, by: str) -> Entity:
        """Pin one or more property fields on an entity so automatic writes cannot overwrite them."""
        kb = self._kb
        if not isinstance(by, str) or not by.strip():
            raise ValidationError("by is required to pin properties", code="missing_field", field="by")
        actor = by.strip()
        field_list = _normalize_fields(fields)
        eid, _, _ = kb._canonical(entity_id_)
        row = kb._entity_row(eid)
        if row is None:
            raise NotFoundError(f"{eid} was not found", code="not_found", field="id")
        when = kb.now()
        prop_meta = loads(row["prop_meta"], {}) if "prop_meta" in row.keys() else {}
        updated_meta: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in prop_meta.items() if isinstance(v, dict)
        }
        for key in field_list:
            slot = dict(updated_meta.get(key) or {})
            slot["pinned_by"] = actor
            slot["pinned_at"] = when
            updated_meta[key] = slot
        with kb.db.transaction():
            kb.db.execute(
                """
                UPDATE ol_entity
                SET prop_meta = ?, updated_at = ?
                WHERE namespace = ? AND id = ?
                """,
                (dumps(updated_meta), when, kb.namespace, eid),
            )
            kb._record_entity_revision(eid, when=when, event_time=when, invalidated_by="pin")
            kb._write_audit(
                stage="survivorship",
                target_id=eid,
                tier_used="deterministic",
                model=None,
                verdict="pinned",
                reason=f"pinned {', '.join(field_list)} by {actor}",
                confidence=1.0,
                meta={"fields": field_list, "by": actor},
                when=when,
            )
            kb._emit("entity.pinned", eid, when=when, fields=field_list, by=actor)
        entity = kb._entity(eid, include_hidden=True)
        assert entity is not None
        return entity

    def unpin(self, entity_id_: str, fields: str | list[str]) -> Entity:
        """Remove human pin locks from one or more property fields on an entity."""
        kb = self._kb
        field_list = _normalize_fields(fields)
        eid, _, _ = kb._canonical(entity_id_)
        row = kb._entity_row(eid)
        if row is None:
            raise NotFoundError(f"{eid} was not found", code="not_found", field="id")
        when = kb.now()
        prop_meta = loads(row["prop_meta"], {}) if "prop_meta" in row.keys() else {}
        updated_meta: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in prop_meta.items() if isinstance(v, dict)
        }
        for key in field_list:
            if key in updated_meta:
                slot = dict(updated_meta[key])
                slot.pop("pinned_by", None)
                slot.pop("pinned_at", None)
                if slot:
                    updated_meta[key] = slot
                else:
                    updated_meta.pop(key, None)
        with kb.db.transaction():
            kb.db.execute(
                """
                UPDATE ol_entity
                SET prop_meta = ?, updated_at = ?
                WHERE namespace = ? AND id = ?
                """,
                (dumps(updated_meta), when, kb.namespace, eid),
            )
            kb._record_entity_revision(eid, when=when, event_time=when, invalidated_by="unpin")
            kb._write_audit(
                stage="survivorship",
                target_id=eid,
                tier_used="deterministic",
                model=None,
                verdict="unpinned",
                reason=f"unpinned {', '.join(field_list)}",
                confidence=1.0,
                meta={"fields": field_list},
                when=when,
            )
            kb._emit("entity.unpinned", eid, when=when, fields=field_list)
        entity = kb._entity(eid, include_hidden=True)
        assert entity is not None
        return entity

    def reject_duplicate(self, left: str, right: str, *, reason: str | None = None) -> NonDuplicate:
        """Record a persistent do-not-merge lock between `left` and `right`."""
        kb = self._kb
        lo, hi = kb._non_duplicate_pair(left, right)
        when = kb.now()
        with kb.db.transaction():
            kb.db.execute(
                """
                INSERT INTO ol_non_duplicate (namespace, left_id, right_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(namespace, left_id, right_id) DO UPDATE SET
                    reason = COALESCE(excluded.reason, ol_non_duplicate.reason)
                """,
                (kb.namespace, lo, hi, reason, when),
            )
            kb._write_audit(
                stage="non_duplicate",
                target_id=f"{lo}|{hi}",
                tier_used="deterministic",
                model=None,
                verdict="rejected_duplicate",
                reason=reason,
                confidence=1.0,
                meta={"left": lo, "right": hi},
                when=when,
            )
            kb._emit("entity.duplicate_rejected", f"{lo}|{hi}", when=when, left=lo, right=hi, reason=reason)
            row = kb.db.fetchone(
                """
                SELECT * FROM ol_non_duplicate
                WHERE namespace = ? AND left_id = ? AND right_id = ?
                """,
                (kb.namespace, lo, hi),
            )
        assert row is not None
        return non_duplicate_from_row(row)

    def allow_duplicate(self, left: str, right: str) -> bool:
        """Remove an existing do-not-merge lock between `left` and `right`."""
        kb = self._kb
        lo, hi = kb._non_duplicate_pair(left, right)
        when = kb.now()
        with kb.db.transaction():
            cur = kb.db.execute(
                """
                DELETE FROM ol_non_duplicate
                WHERE namespace = ? AND left_id = ? AND right_id = ?
                """,
                (kb.namespace, lo, hi),
            )
            removed = cur.rowcount > 0
            if removed:
                kb._write_audit(
                    stage="non_duplicate",
                    target_id=f"{lo}|{hi}",
                    tier_used="deterministic",
                    model=None,
                    verdict="allowed_duplicate",
                    reason=None,
                    confidence=1.0,
                    meta={"left": lo, "right": hi},
                    when=when,
                )
        return removed

    def rejected_duplicates(self, limit: int = 50, cursor: str | None = None) -> Page:
        """Return a cursor-paginated `Page` of recorded `NonDuplicate` pairs."""
        kb = self._kb
        lim = max(1, int(limit or 50))
        clauses = ["namespace = ?"]
        params: list[Any] = [kb.namespace]
        decoded = _cursor_decode(cursor)
        if decoded:
            clauses.append("(left_id > ? OR (left_id = ? AND right_id > ?))")
            params.extend([decoded["left"], decoded["left"], decoded["right"]])
        params.append(lim + 1)
        rows = kb.db.fetchall(
            f"""
            SELECT * FROM ol_non_duplicate
            WHERE {' AND '.join(clauses)}
            ORDER BY left_id ASC, right_id ASC
            LIMIT ?
            """,
            params,
        )
        return paginate_rows(
            rows,
            lim,
            non_duplicate_from_row,
            cursor_key=lambda last, _row: {"left": last.left, "right": last.right},
        )

    def update(
        self,
        entity_id_: str,
        *,
        name: Any = _UNSET,
        aliases: list[str] | None = None,
        remove_aliases: list[str] | None = None,
        props: dict[str, Any] | None = None,
        properties: dict[str, Any] | None = None,
        remove_properties: list[str] | None = None,
        external_ids: dict[str, Any] | None = None,
        source_times: dict[str, Any] | None = None,
        domain: Any = _UNSET,
        archived: Any = _UNSET,
        source: str | None = None,
        override_pins: bool = False,
        survivorship: Any = None,
        event_time: Any = None,
        schema_mode: str | None = None,
        expected_revision: int | None = None,
    ) -> Entity:
        """Update an entity with survivorship, pin, and optional optimistic-concurrency checks."""
        kb = self._kb
        eid, _, _ = kb._canonical(entity_id_)
        row = kb._entity_row(eid)
        if row is None:
            raise NotFoundError(f"{eid} was not found", code="not_found", field="id")
        when = kb.now()
        eff_event_time = _time(event_time, "event_time") if event_time is not None else None
        current = entity_from_row(row, rev_row=kb._current_entity_rev_row(eid))
        new_name = current.name if name is _UNSET else name
        merged_aliases = list(current.aliases)
        if aliases is not None:
            for alias in aliases:
                if alias not in merged_aliases:
                    merged_aliases.append(alias)
        for alias in remove_aliases or []:
            merged_aliases = [item for item in merged_aliases if item != alias]
        incoming_props = dict(props or {})
        incoming_props.update(properties or {})
        incoming_source_times = _source_times(source_times)
        external = dict(current.external_ids)
        external.update({str(key): str(value) for key, value in (external_ids or {}).items()})
        sources = _merge_source_times(current.source_times, incoming_source_times)
        new_domain = current.domain if domain is _UNSET else domain
        archived_at = current.archived_at
        if archived is not _UNSET:
            archived_at = None if archived is False else (current.archived_at or when)
        eff_schema_mode = schema_mode or kb.schema_mode
        warnings: list[Warning] = []
        with kb.db.transaction():
            if expected_revision is not None:
                fresh_rev_row = kb._current_entity_rev_row(eid)
                fresh_rev = int(fresh_rev_row["revision"]) if fresh_rev_row is not None else 1
                if fresh_rev != int(expected_revision):
                    raise ConflictError(
                        f"entity {eid} revision conflict: expected {expected_revision}, found {fresh_rev}",
                        code="revision_conflict",
                        field="revision",
                    )
            merged_props, merged_prop_meta = kb._apply_prop_updates(
                eid=eid,
                type_name=current.type,
                current_props=current.props,
                current_prop_meta=current.prop_meta,
                incoming_props=incoming_props,
                remove_properties=remove_properties,
                incoming_source_times=incoming_source_times,
                source=source,
                event_time=eff_event_time,
                when=when,
                override_pins=override_pins,
                survivorship=survivorship,
                warnings=warnings,
            )
            check_entity(kb.catalog, current.type, merged_props, eff_schema_mode)
            changed = (
                new_name != current.name
                or merged_aliases != current.aliases
                or merged_props != current.props
                or merged_prop_meta != current.prop_meta
                or external != current.external_ids
                or sources != current.source_times
                or new_domain != current.domain
                or archived_at != current.archived_at
            )
            if changed:
                kb.db.execute(
                    """
                    UPDATE ol_entity
                    SET name = ?, name_fold = ?, aliases = ?, props = ?, external_ids = ?,
                        source_times = ?, prop_meta = ?, domain = ?, archived_at = ?, updated_at = ?
                    WHERE namespace = ? AND id = ?
                    """,
                    (
                        new_name,
                        new_name.casefold(),
                        dumps(merged_aliases),
                        dumps(merged_props),
                        dumps(external),
                        dumps(sources),
                        dumps(merged_prop_meta),
                        new_domain,
                        archived_at,
                        when,
                        kb.namespace,
                        eid,
                    ),
                )
                kb._record_entity_revision(
                    eid,
                    when=when,
                    event_time=eff_event_time or when,
                    invalidated_by="update",
                )
                entity = kb._entity(eid, include_hidden=True)
                assert entity is not None
                kb._touch_fts(entity)
                changed_props = sorted(
                    k for k in set(current.props) | set(merged_props) if current.props.get(k) != merged_props.get(k)
                )
                kb._emit(
                    "entity.updated",
                    eid,
                    when=when,
                    type=entity.type,
                    source=source,
                    revision=entity.revision,
                    changed_props=changed_props,
                )
            else:
                entity = kb._entity(eid, include_hidden=True)
                assert entity is not None
        entity.warnings = warnings
        return entity

    def delete(self, entity_id_: str) -> None:
        """Delete an entity, retiring its active relations/preferences/revision and removing FTS/embeddings."""
        kb = self._kb
        eid, _, _ = kb._canonical(entity_id_)
        if kb._entity_row(eid) is None:
            raise NotFoundError(f"{eid} was not found", code="not_found", field="id")
        when = kb.now()
        with kb.db.transaction():
            for row in kb.db.fetchall(
                """
                SELECT * FROM ol_relation
                WHERE namespace = ? AND is_current = 1 AND (from_id = ? OR to_id = ?)
                """,
                (kb.namespace, eid, eid),
            ):
                kb._retire_row(row, invalidated_at=when, invalidated_by="delete", when=when)
            kb.db.execute(
                """
                UPDATE ol_preference SET is_current = 0, invalidated_at = ?, invalidated_known_at = ?
                WHERE namespace = ? AND is_current = 1 AND (subject_id = ? OR value = ? OR about_id = ?)
                """,
                (when, when, kb.namespace, eid, eid, eid),
            )
            kb._retire_entity_revision(eid, invalidated_at=when, invalidated_by="delete", when=when)
            kb.db.execute(
                "DELETE FROM ol_evidence WHERE namespace = ? AND target_kind = 'entity' AND target_id = ?",
                (kb.namespace, eid),
            )
            kb.db.execute("DELETE FROM ol_comment WHERE namespace = ? AND entity_id = ?", (kb.namespace, eid))
            kb.db.execute("DELETE FROM ol_embedding WHERE namespace = ? AND entity_id = ?", (kb.namespace, eid))
            kb.db.execute("DELETE FROM ol_entity WHERE namespace = ? AND id = ?", (kb.namespace, eid))
            kb.db.fts_entity(eid, None)

    def list(
        self,
        *,
        type: str | None = None,
        include_subtypes: bool = False,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        order: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        include_archived: bool = False,
    ) -> Page:
        """Return a cursor-paginated `Page` of entities matching the given filters."""
        return self._query(
            _pack_entity_filters(
                type=type,
                include_subtypes=include_subtypes,
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                order=order,
                limit=limit,
                cursor=cursor,
                include_archived=include_archived,
            ),
            mode="page",
        )

    def count(
        self,
        *,
        type: str | None = None,
        include_subtypes: bool = False,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        include_archived: bool = False,
    ) -> int:
        """Count entities matching the given filters."""
        return self._query(
            _pack_entity_filters(
                type=type,
                include_subtypes=include_subtypes,
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                include_archived=include_archived,
            ),
            mode="count",
        )

    def aggregate(
        self,
        op: str,
        field: str | None = None,
        *,
        type: str | None = None,
        include_subtypes: bool = False,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        include_archived: bool = False,
    ) -> Any:
        """Compute `count`, `min`, `max`, or `sum` over matching entities."""
        return self._query(
            _pack_entity_filters(
                type=type,
                include_subtypes=include_subtypes,
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                include_archived=include_archived,
            ),
            mode="aggregate",
            op=op,
            field=field,
        )

    def of(
        self,
        type_name: Any,
        *,
        include_subtypes: bool = False,
        as_of: Any = None,
        known_at: Any = None,
    ) -> EntitySet:
        """Return a composable `EntitySet` scoped to a type name or `@entity` class."""
        return EntitySet(self._kb, type_name, include_subtypes=include_subtypes, as_of=as_of, known_at=known_at)

    def implementing(
        self,
        interface_name: Any,
        *,
        as_of: Any = None,
        known_at: Any = None,
    ) -> EntitySet:
        """Return a polymorphic composable `EntitySet` spanning all entity types implementing `interface_name`."""
        return EntitySet(self._kb, interface_name=interface_name, as_of=as_of, known_at=known_at)

    def candidates(
        self,
        surface: str,
        *,
        type: str | None = None,
        include_subtypes: bool = False,
        external_ids: dict | None = None,
        props: dict[str, Any] | None = None,
        domain: str | None = None,
        exclude_rejected_for: str | None = None,
        limit: int = 10,
    ) -> list[Candidate]:
        """Rank existing entities that a mention might name (including `external_ids` and `identity_fields`). Writes nothing."""
        kb = self._kb
        text = str(surface or "").strip()
        ext = {validate_ident(str(k), what="external_id"): str(v) for k, v in (external_ids or {}).items()}
        in_props = dict(props or {})
        if not text and not ext and not in_props:
            return []
        blocked: set[str] = set()
        if exclude_rejected_for:
            for_id, _, _ = kb._canonical(exclude_rejected_for)
            blocked = kb._non_duplicate_partners(for_id)
        clauses = ["namespace = ?", "archived_at IS NULL", "merged_into IS NULL"]
        params: list[Any] = [kb.namespace]
        if type:
            label = type if isinstance(type, str) else type_name(type)
            resolved = kb.catalog.resolve_type(label) or label
            type_names = [resolved]
            if include_subtypes:
                type_names.extend(descendant_types(kb.catalog, resolved))
            marks = ", ".join("?" for _ in type_names)
            clauses.append(f"type IN ({marks})")
            params.extend(type_names)
        if domain is not None:
            clauses.append("domain = ?")
            params.append(domain)
        rows = kb.db.fetchall(
            f"SELECT * FROM ol_entity WHERE {' AND '.join(clauses)} ORDER BY id",
            params,
        )
        if not rows:
            return []
        entities = [entity_from_row(row) for row in rows if row["id"] not in blocked]
        fold = text.casefold()
        found: dict[str, Candidate] = {}
        unresolved: list[Entity] = []
        for entity in entities:
            if ext and any(entity.external_ids.get(k) == v for k, v in ext.items()):
                found[entity.id] = Candidate(entity.id, entity.type, entity.name, 1.0, "external_id")
                continue
            if in_props:
                id_fields = kb.catalog.identity_fields(entity.type)
                if (
                    id_fields
                    and all(k in in_props and in_props[k] is not None for k in id_fields)
                    and all(entity.props.get(k) == in_props[k] for k in id_fields)
                ):
                    found[entity.id] = Candidate(entity.id, entity.type, entity.name, 1.0, "identity_fields")
                    continue
            if text:
                derived = None
                try:
                    derived = entity_id(entity.type, text)
                except ValidationError:
                    derived = None
                if entity.name.casefold() == fold or (derived and derived == entity.id):
                    found[entity.id] = Candidate(entity.id, entity.type, entity.name, 1.0, "exact")
                    continue
                folded_aliases = [alias.casefold() for alias in entity.aliases]
                if fold in folded_aliases:
                    found[entity.id] = Candidate(entity.id, entity.type, entity.name, 0.95, "alias")
                    continue
                best_fuzzy = fuzzy_score(fold, entity.name.casefold())
                for alias in folded_aliases:
                    score = fuzzy_score(fold, alias)
                    if score is not None and (best_fuzzy is None or score > best_fuzzy):
                        best_fuzzy = score
                if best_fuzzy is not None:
                    found[entity.id] = Candidate(entity.id, entity.type, entity.name, round(best_fuzzy, 4), "fuzzy")
                    continue
            unresolved.append(entity)
        if text and unresolved:
            texts = [document_text(entity) for entity in unresolved]
            scores = score_documents(text, texts, set())
            for entity, lex in zip(unresolved, scores):
                if lex > 0:
                    norm = round(0.9 * lex / (lex + 2.0), 4)
                    found[entity.id] = Candidate(entity.id, entity.type, entity.name, norm, "lexical")
        ranked = sorted(found.values(), key=lambda item: (-item.score, item.id))
        return ranked[: max(0, int(limit))]

    def _query(self, kwargs: dict, *, mode: str, prop_types: dict | None = None, op: str | None = None, field: str | None = None):
        kb = self._kb
        clauses = ["namespace = ?", "merged_into IS NULL"]
        params: list[Any] = [kb.namespace]
        if not kwargs.get("include_archived"):
            clauses.append("archived_at IS NULL")
        type_names: list[str] = []
        if kwargs.get("types") is not None:
            raw_types = []
            for item in kwargs["types"]:
                label = item if isinstance(item, str) else type_name(item)
                raw_types.append(kb.catalog.resolve_type(label) or label)
            if not raw_types:
                if mode == "count":
                    return 0
                if mode == "aggregate":
                    return 0 if (op or "").lower() == "count" else None
                if mode == "group_by":
                    return []
                return Page(items=[], next_cursor=None)
            type_names = list(dict.fromkeys(raw_types))
            marks = ", ".join("?" for _ in type_names)
            clauses.append(f"type IN ({marks})")
            params.extend(type_names)
        elif kwargs.get("type"):
            raw = kwargs["type"]
            if not isinstance(raw, str):
                raw = type_name(raw)
            resolved = kb.catalog.resolve_type(raw) or raw
            type_names = [resolved]
            if kwargs.get("include_subtypes"):
                type_names.extend(descendant_types(kb.catalog, resolved))
            marks = ", ".join("?" for _ in type_names)
            clauses.append(f"type IN ({marks})")
            params.extend(type_names)
        elif kwargs.get("include_subtypes"):
            raise ValidationError("include_subtypes needs a type", code="invalid_where", field="type")
        if kwargs.get("ids") is not None:
            id_list = sorted(set(kwargs["ids"]))
            if not id_list:
                if mode == "count":
                    return 0
                if mode == "aggregate":
                    return 0 if (op or "").lower() == "count" else None
                if mode == "group_by":
                    return []
                return Page(items=[], next_cursor=None)
            or_parts: list[str] = []
            for batch in chunked(id_list):
                marks = ", ".join("?" for _ in batch)
                or_parts.append(f"id IN ({marks})")
                params.extend(batch)
            clauses.append(f"({' OR '.join(or_parts)})")
        if kwargs.get("domain") is not None:
            clauses.append("domain = ?")
            params.append(kwargs["domain"])
        for field_name, column, cmp_op in (
            ("updated_after", "updated_at", ">="),
            ("updated_before", "updated_at", "<"),
            ("created_after", "created_at", ">="),
            ("created_before", "created_at", "<"),
        ):
            if kwargs.get(field_name):
                clauses.append(f"{column} {cmp_op} ?")
                params.append(_time(kwargs[field_name], field_name))
        if kwargs.get("external_id"):
            key, value = kwargs["external_id"]
            ident = validate_ident(str(key), what="external_id")
            clauses.append(f"json_extract(external_ids, '$.{ident}') = ?")
            params.append(str(value))
        for field_name, cmp_op in (
            ("source_updated_after", ">="),
            ("source_updated_before", "<"),
            ("source_created_after", ">="),
            ("source_created_before", "<"),
        ):
            if kwargs.get(field_name) is not None:
                ident, leaf, moment = _source_time_filter(field_name, kwargs[field_name])
                clauses.append(f"json_extract(source_times, '$.{ident}.{leaf}') {cmp_op} ?")
                params.append(moment)
        if kwargs.get("linked_to") is not None:
            pair = kwargs["linked_to"]
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ValidationError(
                    "linked_to is (relation, entity)",
                    code="invalid_where",
                    field="linked_to",
                )
            rel_type = normalize_rel_type(pair[0])
            other, _, _ = kb._canonical(pair[1])
            clauses.append(
                """id IN (
                    SELECT from_id FROM ol_relation
                    WHERE namespace = ? AND is_current = 1 AND type = ? AND to_id = ?
                    UNION
                    SELECT to_id FROM ol_relation
                    WHERE namespace = ? AND is_current = 1 AND type = ? AND from_id = ?
                )"""
            )
            params.extend([kb.namespace, rel_type, other, kb.namespace, rel_type, other])
        declared = prop_types
        if declared is None and type_names and type_names[0] in kb.catalog.entity_types:
            declared = kb.catalog.prop_types(type_names[0])
        where_sql, where_params = compile_where(kwargs.get("where"), types=declared)
        if where_sql:
            clauses.append(where_sql)
            params.extend(where_params)
        where = " AND ".join(clauses)
        if mode == "count":
            row = kb.db.fetchone(f"SELECT COUNT(*) AS value FROM ol_entity WHERE {where}", params)
            return int(row["value"])
        if mode == "aggregate":
            sql = _aggregate_sql(op or "", field, declared)
            row = kb.db.fetchone(f"{sql} FROM ol_entity WHERE {where}", params)
            value = row["value"]
            if (op or "").lower() == "count":
                return int(value or 0)
            return value
        if mode == "group_by":
            grp_field = validate_ident(str(kwargs["_group_by_field"]), what="group_by field")
            grp_expr = grp_field if grp_field in {"type", "domain"} else f"json_extract(props, '$.{grp_field}')"
            agg_map = dict(kwargs.get("_group_by_agg") or {"count": "*"})
            select_parts = [f"{grp_expr} AS __grp_key"]
            out_aliases: list[tuple[str, str]] = []
            for idx, (alias, spec_val) in enumerate(agg_map.items()):
                clean_alias = validate_ident(str(alias), what="agg alias")
                col_alias = f"__agg_{idx}"
                if spec_val == "*" or spec_val == "count":
                    select_parts.append(f"COUNT(*) AS {col_alias}")
                    out_aliases.append((clean_alias, "count"))
                elif isinstance(spec_val, (tuple, list)) and len(spec_val) == 2:
                    agg_op = str(spec_val[0]).lower()
                    agg_field = validate_ident(str(spec_val[1]), what="agg field")
                    if agg_op not in {"sum", "avg", "min", "max", "count"}:
                        raise ValidationError(
                            f"unsupported group_by agg op {agg_op!r}",
                            code="invalid_argument",
                            field="agg",
                        )
                    target_expr = f"json_extract(props, '$.{agg_field}')"
                    if agg_op in {"sum", "avg"}:
                        select_parts.append(f"{agg_op.upper()}(CAST({target_expr} AS REAL)) AS {col_alias}")
                    elif agg_op == "count":
                        select_parts.append(f"COUNT({target_expr}) AS {col_alias}")
                    else:
                        kind = (declared or {}).get(agg_field)
                        if kind == "string":
                            select_parts.append(f"{agg_op.upper()}({target_expr}) AS {col_alias}")
                        else:
                            select_parts.append(f"{agg_op.upper()}(CAST({target_expr} AS REAL)) AS {col_alias}")
                    out_aliases.append((clean_alias, agg_op))
                else:
                    raise ValidationError(
                        f"group_by agg for {clean_alias!r} must be '*' or (op, field)",
                        code="invalid_argument",
                        field="agg",
                    )
            rows = kb.db.fetchall(
                f"SELECT {', '.join(select_parts)} FROM ol_entity WHERE {where} GROUP BY {grp_expr} ORDER BY __grp_key ASC",
                params,
            )
            grouped_out: list[dict[str, Any]] = []
            for row in rows:
                item: dict[str, Any] = {grp_field: row["__grp_key"]}
                for idx, (clean_alias, agg_op) in enumerate(out_aliases):
                    val = row[f"__agg_{idx}"]
                    if agg_op == "count":
                        val = int(val or 0)
                    elif agg_op == "sum" and isinstance(val, float) and val.is_integer():
                        val = int(val)
                    item[clean_alias] = val
                grouped_out.append(item)
            return grouped_out
        spec = _parse_order(kwargs.get("order"), type_names, kb.catalog)
        if spec["key"] not in _COLUMN_ORDERS:
            clauses.append(f"{spec['expr']} IS NOT NULL")
        cursor_sql, cursor_params = _cursor_bounds(_cursor_decode(kwargs.get("cursor")), spec)
        if cursor_sql:
            clauses.append(cursor_sql)
            params.extend(cursor_params)
        direction = "DESC" if spec["desc"] else "ASC"
        order_sql = f"{spec['expr']} {direction}, id ASC" if spec["key"] != "id" else f"id {direction}"
        limit = int(kwargs.get("limit") or 50)
        rows = kb.db.fetchall(
            f"SELECT * FROM ol_entity WHERE {' AND '.join(clauses)} ORDER BY {order_sql} LIMIT ?",
            [*params, limit + 1],
        )

        def _entity_cursor(last: Entity, _row: Any) -> dict[str, Any]:
            if spec["key"] == "id" and not spec["desc"]:
                return {"id": last.id}
            return {
                "id": last.id,
                "order": spec["key"],
                "desc": spec["desc"],
                "value": _order_value(last, spec),
            }

        page = paginate_rows(rows, limit, entity_from_row, cursor_key=_entity_cursor)
        kb._hydrate_current_revisions(page.items)
        return page

    def iterate(
        self,
        *,
        type: str | None = None,
        include_subtypes: bool = False,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        external_id: tuple[str, str] | list[str] | None = None,
        updated_after: Any = None,
        updated_before: Any = None,
        created_after: Any = None,
        created_before: Any = None,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        order: str | None = None,
        limit: int = 50,
        include_archived: bool = False,
    ) -> Iterator[Entity]:
        """Yield all matching entities across cursor pages."""
        return iterate_pages(
            lambda cursor: self.list(
                type=type,
                include_subtypes=include_subtypes,
                domain=domain,
                where=where,
                linked_to=linked_to,
                external_id=external_id,
                updated_after=updated_after,
                updated_before=updated_before,
                created_after=created_after,
                created_before=created_before,
                source_updated_after=source_updated_after,
                source_updated_before=source_updated_before,
                source_created_after=source_created_after,
                source_created_before=source_created_before,
                order=order,
                limit=limit,
                cursor=cursor,
                include_archived=include_archived,
            )
        )

    def evidence(self, entity_id_: str, limit: int = 50, cursor: str | None = None) -> Page:
        """Return a cursor-paginated `Page` of provenance `Evidence` linked to `entity_id_`."""
        kb = self._kb
        eid, _, _ = kb._canonical(entity_id_)
        params: list[Any] = [kb.namespace, eid]
        sql = """
            SELECT * FROM ol_evidence
            WHERE namespace = ? AND target_kind = 'entity' AND target_id = ?
        """
        decoded = _cursor_decode(cursor)
        if decoded:
            sql += " AND id > ?"
            params.append(decoded["id"])
        sql += " ORDER BY id LIMIT ?"
        params.append(limit + 1)
        rows = kb.db.fetchall(sql, params)
        return paginate_rows(rows, limit, evidence_from_row)

    def merges(self, limit: int = 50, cursor: str | None = None) -> Page:
        """Return a cursor-paginated `Page` of active (unreverted) `MergeRecord` entries."""
        kb = self._kb
        params: list[Any] = [kb.namespace]
        sql = "SELECT * FROM ol_merge WHERE namespace = ? AND reverted_at IS NULL"
        decoded = _cursor_decode(cursor)
        if decoded:
            sql += " AND id > ?"
            params.append(decoded["id"])
        sql += " ORDER BY id LIMIT ?"
        params.append(limit + 1)
        rows = kb.db.fetchall(sql, params)
        return paginate_rows(rows, limit, _merge_from_row)

    def merge(self, keep: str, drop: str, reason: str | None = None, *, force: bool = False) -> MergeRecord:
        """Merge duplicate entity `drop` into `keep` and return a reversible `MergeRecord`."""
        record = execute_merge(self._kb, keep, drop, reason=reason, force=force)
        self._kb._emit(
            "entity.merged",
            record.keep,
            when=record.at,
            merge_id=record.id,
            keep_id=record.keep,
            drop_id=record.drop,
            reason=record.reason,
        )
        return record

    def unmerge(self, merge_id: str, *, prevent_rematch: bool = True) -> MergeRecord:
        """Revert a previous merge by `merge_id`, optionally recording a do-not-merge pair."""
        record = execute_unmerge(self._kb, merge_id, prevent_rematch=prevent_rematch)
        self._kb._emit(
            "entity.unmerged",
            record.keep,
            when=record.reverted_at,
            merge_id=record.id,
            keep_id=record.keep,
            drop_id=record.drop,
        )
        return record
