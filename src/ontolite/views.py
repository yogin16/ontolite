"""Declarative batched `GraphView` projections with zero N+1 SQL hydration and bi-temporal support."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, get_origin

from ._primitives import parse_time as _time
from ._typing import get_hints, unwrap_hint
from .dsl import FilterExpr, OrderSpec
from .models import Entity, Relation, ValidationError, normalize_rel_type, plain


@dataclass(frozen=True)
class HopSpec:
    """Declarative hop specification attached to a `GraphView` class attribute via `hop(...)`."""

    relation_type: str
    direction: str = "out"
    target_type: str | None = None
    many: bool | None = None
    include_edge_props: bool = False


def hop(
    relation_type: str,
    *,
    direction: str = "out",
    target_type: Any = None,
    many: bool | None = None,
    include_edge_props: bool = False,
) -> Any:
    """Declare a hydrated neighbor hop on a `GraphView` class."""
    if direction not in {"out", "in", "both"}:
        raise ValidationError(
            f"invalid direction {direction!r}; expected 'out', 'in', or 'both'",
            code="invalid_argument",
            field="direction",
        )
    rel = normalize_rel_type(relation_type)
    tgt: str | None = None
    if target_type is not None:
        if isinstance(target_type, type):
            opts = target_type.__dict__.get("__ontolite_entity__") or target_type.__dict__.get("__ontolite_interface__")
            tgt = (opts.get("name") if isinstance(opts, dict) else None) or target_type.__name__
        else:
            tgt = str(target_type)
    return HopSpec(
        relation_type=rel,
        direction=direction,
        target_type=tgt,
        many=many,
        include_edge_props=bool(include_edge_props),
    )


@dataclass(frozen=True)
class EdgeHop:
    """Hydrated neighbor paired with its connecting bi-temporal `Relation` (when `include_edge_props=True`)."""

    entity: Entity
    relation: Relation

    @property
    def props(self) -> dict[str, Any]:
        return self.relation.props

    def to_dict(self) -> dict[str, Any]:
        return {"entity": plain(self.entity), "relation": plain(self.relation)}


def _is_sequence_hint(annotation: Any) -> bool:
    unwrapped, _ = unwrap_hint(annotation)
    origin = get_origin(unwrapped)
    return origin in (list, tuple, set, frozenset)


def _resolve_model_type_name(model_or_name: Any) -> str:
    if isinstance(model_or_name, type):
        opts = model_or_name.__dict__.get("__ontolite_entity__") or model_or_name.__dict__.get("__ontolite_interface__")
        return (opts.get("name") if isinstance(opts, dict) else None) or model_or_name.__name__
    return str(model_or_name)


class GraphView:
    """Base class for declarative multi-hop graph projections hydrated in batched SQL queries.

    Example:
        class ControlDossier(GraphView):
            root: Control
            owner: Owner | None = hop("OWNED_BY", direction="out")
            requirements: list[Requirement] = hop("MAPS_TO", direction="out")
            evidence: list[Evidence] = hop("PROVES", direction="in", include_edge_props=True)
    """

    __ontolite_graph_view__ = True

    def __init__(self, **fields: Any) -> None:
        for k, v in fields.items():
            setattr(self, k, v)
        self._field_names = tuple(fields.keys())

    def to_dict(self) -> dict[str, Any]:
        return {k: plain(getattr(self, k)) for k in self._field_names}

    def __repr__(self) -> str:
        inner = ", ".join(f"{k}={getattr(self, k)!r}" for k in self._field_names)
        return f"{type(self).__name__}({inner})"

    @classmethod
    def _resolve_root_spec(cls) -> tuple[str, Any]:
        hints = get_hints(cls)
        hops = cls._resolve_hop_specs()
        # Explicit root_type class attribute wins if no annotated root field exists
        explicit_root_type = cls.__dict__.get("root_type")
        if "root" in hints and "root" not in hops:
            base_type, _ = unwrap_hint(hints["root"])
            return "root", base_type
        for name, ann in hints.items():
            if name.startswith("_") or name in hops:
                continue
            base_type, _ = unwrap_hint(ann)
            return name, base_type
        if explicit_root_type is not None:
            return "root", explicit_root_type
        raise ValidationError(
            f"GraphView {cls.__name__!r} must declare a root entity field (e.g. `root: Control`)",
            code="invalid_view",
            field="root",
        )

    @classmethod
    def _resolve_hop_specs(cls) -> dict[str, tuple[HopSpec, bool]]:
        hints = get_hints(cls)
        found: dict[str, tuple[HopSpec, bool]] = {}
        for base in reversed(cls.__mro__):
            if base in (object, GraphView):
                continue
            for name, val in base.__dict__.items():
                if isinstance(val, HopSpec):
                    ann = hints.get(name)
                    many = val.many if val.many is not None else (_is_sequence_hint(ann) if ann is not None else True)
                    found[name] = (val, bool(many))
        return found


def hydrate_hops_batch(
    kb: Any,
    roots: list[Entity],
    hops: list[tuple[str, HopSpec, bool]],
    *,
    as_of: Any = None,
    known_at: Any = None,
) -> dict[str, dict[str, Any]]:
    """Batch-hydrate all declared hops for `roots` in O(#hops) queries with zero N+1 round-trips."""
    result: dict[str, dict[str, Any]] = {e.id: {} for e in roots}
    if not roots or not hops:
        return result
    as_of_n = _time(as_of, "as_of") if as_of is not None else None
    known_n = _time(known_at, "known_at") if known_at is not None else None
    root_ids = [e.id for e in roots]
    rel_types = sorted({spec.relation_type for _, spec, _ in hops})
    adj = kb._adjacent_batch(
        root_ids,
        relation_types=rel_types,
        as_of=as_of_n,
        known_at=known_n,
    )

    # Collect every needed neighbor entity ID across all roots and hops in one pass
    needed_ids: set[str] = set()
    hop_edges: dict[tuple[str, str], list[tuple[str, Relation]]] = {}
    for ent in roots:
        rels = adj.get(ent.id, [])
        for field_name, spec, _many in hops:
            matched: list[tuple[str, Relation]] = []
            for rel in rels:
                if rel.type != spec.relation_type:
                    continue
                if spec.direction == "out" and rel.from_entity == ent.id:
                    matched.append((rel.to_entity, rel))
                    needed_ids.add(rel.to_entity)
                elif spec.direction == "in" and rel.to_entity == ent.id:
                    matched.append((rel.from_entity, rel))
                    needed_ids.add(rel.from_entity)
                elif spec.direction == "both":
                    other = rel.to_entity if rel.from_entity == ent.id else rel.from_entity
                    matched.append((other, rel))
                    needed_ids.add(other)
            hop_edges[(ent.id, field_name)] = matched

    # Hydrate all neighbor entities once (bi-temporal when as_of/known_at set, batched when current)
    hydrated: dict[str, Entity] = {}
    if needed_ids:
        if as_of_n is None and known_n is None:
            hydrated = kb._entities_by_ids(sorted(needed_ids))
        else:
            for nid in sorted(needed_ids):
                item = kb.entities.get(nid, as_of=as_of_n, known_at=known_n)
                if item is not None:
                    hydrated[nid] = item

    # Assemble typed values per root and hop deterministically
    for ent in roots:
        for field_name, spec, many in hops:
            pairs = hop_edges.get((ent.id, field_name), [])
            values: list[Any] = []
            seen: set[str] = set()
            for nid, rel in sorted(
                pairs,
                key=lambda item: (
                    hydrated[item[0]].name if item[0] in hydrated else item[0],
                    item[0],
                    item[1].id,
                ),
            ):
                neighbor = hydrated.get(nid)
                if neighbor is None:
                    continue
                if spec.target_type and neighbor.type != spec.target_type:
                    continue
                dedup_key = f"{nid}:{rel.id}" if spec.include_edge_props else nid
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                values.append(EdgeHop(entity=neighbor, relation=rel) if spec.include_edge_props else neighbor)
            result[ent.id][field_name] = values if many else (values[0] if values else None)

    return result


class ViewSet:
    """Lazy, composable query builder for a declarative `GraphView` class."""

    def __init__(
        self,
        kb: Any,
        view_cls: type[GraphView],
        *,
        entity_set: Any = None,
        as_of: Any = None,
        known_at: Any = None,
    ) -> None:
        if not (isinstance(view_cls, type) and issubclass(view_cls, GraphView)):
            raise ValidationError("view_cls must be a GraphView subclass", code="invalid_view", field="view_cls")
        self._kb = kb
        self._view_cls = view_cls
        self._root_attr, self._root_model = view_cls._resolve_root_spec()
        self._root_type = _resolve_model_type_name(self._root_model)
        self._hops = list(view_cls._resolve_hop_specs().items())
        self._as_of = as_of
        self._known_at = known_at
        if entity_set is not None:
            self._entity_set = entity_set
        elif kb.catalog.resolve_interface(self._root_type) is not None:
            self._entity_set = kb.entities.implementing(self._root_type)
        else:
            self._entity_set = kb.entities.of(self._root_type)

    def _clone(self, *, entity_set: Any = None, as_of: Any = None, known_at: Any = None) -> ViewSet:
        return ViewSet(
            self._kb,
            self._view_cls,
            entity_set=self._entity_set if entity_set is None else entity_set,
            as_of=self._as_of if as_of is None else as_of,
            known_at=self._known_at if known_at is None else known_at,
        )

    def where(self, conditions: dict[str, Any] | FilterExpr | None = None, **kwargs: Any) -> ViewSet:
        return self._clone(entity_set=self._entity_set.where(conditions, **kwargs))

    def domain(self, name: str) -> ViewSet:
        return self._clone(entity_set=self._entity_set.domain(name))

    def order_by(self, expr: str | OrderSpec) -> ViewSet:
        return self._clone(entity_set=self._entity_set.order_by(expr))

    def limit(self, n: int) -> ViewSet:
        return self._clone(entity_set=self._entity_set.limit(n))

    def at(self, *, as_of: Any = None, known_at: Any = None) -> ViewSet:
        return ViewSet(
            self._kb,
            self._view_cls,
            entity_set=self._entity_set,
            as_of=as_of if as_of is not None else self._as_of,
            known_at=known_at if known_at is not None else self._known_at,
        )

    def count(self) -> int:
        return self._entity_set.count()

    def _hydrate(self, roots: list[Entity], *, as_of: Any = None, known_at: Any = None) -> list[Any]:
        eff_as_of = as_of if as_of is not None else self._as_of
        eff_known = known_at if known_at is not None else self._known_at
        if eff_as_of is not None or eff_known is not None:
            resolved_roots: list[Entity] = []
            for ent in roots:
                hist = self._kb.entities.get(ent.id, as_of=eff_as_of, known_at=eff_known)
                if hist is not None:
                    resolved_roots.append(hist)
            roots = resolved_roots
        hop_list = [(name, spec, many) for name, (spec, many) in self._hops]
        hydrated = hydrate_hops_batch(self._kb, roots, hop_list, as_of=eff_as_of, known_at=eff_known)
        instances: list[Any] = []
        for ent in roots:
            fields: dict[str, Any] = {self._root_attr: ent}
            fields.update(hydrated.get(ent.id, {}))
            instances.append(self._view_cls(**fields))
        return instances

    def all(self, *, as_of: Any = None, known_at: Any = None) -> list[Any]:
        roots = self._entity_set.all()
        return self._hydrate(roots, as_of=as_of, known_at=known_at)

    def first(self, *, as_of: Any = None, known_at: Any = None) -> Any | None:
        root = self._entity_set.first()
        if root is None:
            return None
        items = self._hydrate([root], as_of=as_of, known_at=known_at)
        return items[0] if items else None

    def to_spec(self) -> dict[str, Any]:
        return {
            "op": "graph_view",
            "view": self._view_cls.__name__,
            "root_attr": self._root_attr,
            "source": self._entity_set.to_spec(),
            "hops": [
                {
                    "field": name,
                    "relation": spec.relation_type,
                    "direction": spec.direction,
                    "target_type": spec.target_type,
                    "many": many,
                    "include_edge_props": spec.include_edge_props,
                }
                for name, (spec, many) in self._hops
            ],
        }


class _ViewResource:
    """Declarative `GraphView` query surface attached at `kb.views`."""

    def __init__(self, kb: Any, *, as_of: Any = None, known_at: Any = None) -> None:
        self._kb = kb
        self._as_of = as_of
        self._known_at = known_at

    def of(self, view_cls: type[GraphView]) -> ViewSet:
        """Return a lazy `ViewSet` for `view_cls`."""
        return ViewSet(self._kb, view_cls, as_of=self._as_of, known_at=self._known_at)

    def get(
        self,
        view_cls: type[GraphView],
        entity_id_: str,
        *,
        as_of: Any = None,
        known_at: Any = None,
    ) -> Any | None:
        """Hydrate a single `GraphView` instance by root entity ID."""
        eff_as_of = as_of if as_of is not None else self._as_of
        eff_known = known_at if known_at is not None else self._known_at
        ent = self._kb.entities.get(entity_id_, as_of=eff_as_of, known_at=eff_known)
        if ent is None:
            return None
        vs = ViewSet(self._kb, view_cls, as_of=eff_as_of, known_at=eff_known)
        items = vs._hydrate([ent], as_of=eff_as_of, known_at=eff_known)
        return items[0] if items else None


__all__ = ["EdgeHop", "GraphView", "HopSpec", "ViewSet", "_ViewResource", "hop", "hydrate_hops_batch"]
