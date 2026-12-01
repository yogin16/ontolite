"""Side-named relation accessors. A link is a relation, addressed from each endpoint."""

from __future__ import annotations

from typing import Any, Iterator

from ..models import ConflictError, Entity, Relation, ValidationError, bound_kb


def _other_type(spec: Any, direction: str) -> str | None:
    types = spec.to_types if direction == "out" else spec.from_types
    if len(types) == 1:
        return types[0]
    return None


def _is_many(spec: Any, direction: str) -> bool:
    cap = spec.from_max if direction == "out" else spec.to_max
    return cap != 1


class _LinkEnd:
    """One named side of a relation on a single entity."""

    def __init__(self, kb: Any, entity: Entity, spec: Any, direction: str, name: str):
        self._kb = kb
        self._entity = entity
        self._spec = spec
        self._direction = direction
        self._name = name

    def _singleton(self) -> Any:
        return self._kb.entities._only(self._entity)

    def _targets(self) -> Any:
        target = _other_type(self._spec, self._direction)
        return self._singleton().pivot(self._spec.type, direction=self._direction, target_type=target)

    def _current(self) -> list[Relation]:
        kwargs: dict[str, Any] = {"type": self._spec.type}
        if self._direction == "out":
            kwargs["from_entity"] = self._entity
        else:
            kwargs["to_entity"] = self._entity
        return list(self._kb.relations.iterate(**kwargs))

    def _endpoint(self, relation: Relation) -> str:
        return relation.to_entity if self._direction == "out" else relation.from_entity

    def get(self) -> Entity | None:
        """Return the one linked entity, or `None` when the side is empty."""
        if _is_many(self._spec, self._direction):
            raise ValidationError(
                f"{self._name} links to many entities; use all()",
                code="invalid_argument",
                field=self._name,
            )
        found = self._targets().all()
        if not found:
            return None
        if len(found) > 1:
            raise ValidationError(
                f"{self._name} has {len(found)} links",
                code="ambiguous_link",
                field=self._name,
            )
        return found[0]

    def all(self) -> list[Entity]:
        """Return every entity on this side."""
        return self._targets().all()

    def where(self, conditions: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        """Filter the entities on this side."""
        return self._targets().where(conditions, **kwargs)

    def __iter__(self) -> Iterator[Entity]:
        return iter(self.all())

    def add(self, target: Any, **kwargs: Any) -> Relation:
        """Add a relation from this entity to `target`."""
        return self._write(target, replace=False, **kwargs)

    def set(self, target: Any, **kwargs: Any) -> Relation:
        """Point this one-side at `target`, retiring the previous link."""
        if _is_many(self._spec, self._direction):
            raise ValidationError(
                f"{self._name} links to many entities; use add()",
                code="invalid_argument",
                field=self._name,
            )
        return self._write(target, replace=True, **kwargs)

    def clear(self) -> None:
        """Retire every current link on this side."""
        for relation in self._current():
            if relation.certified_by:
                raise ConflictError(
                    f"{self._name} is certified by {relation.certified_by}",
                    code="certified",
                    field=self._name,
                )
            self._kb.relations.delete(relation)

    def _write(self, target: Any, *, replace: bool, **kwargs: Any) -> Relation:
        kb = self._kb
        target_id, _, _ = kb._canonical(target)
        existing = self._current()
        for relation in existing:
            if self._endpoint(relation) == target_id:
                return relation
        if replace:
            for relation in existing:
                if relation.certified_by:
                    raise ConflictError(
                        f"{self._name} is certified by {relation.certified_by}",
                        code="certified",
                        field=self._name,
                    )
            for relation in existing:
                kb.relations.delete(relation)
        if self._direction == "out":
            return kb.relations.create(self._entity, self._spec.type, target, **kwargs)
        return kb.relations.create(target, self._spec.type, self._entity, **kwargs)


class _EntityLinks:
    def __init__(self, kb: Any, entity: Entity):
        self._kb = kb
        self._entity = entity

    def __getattr__(self, name: str) -> _LinkEnd:
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]

    def __getitem__(self, name: str) -> _LinkEnd:
        spec, direction = self._kb.catalog.link_side(self._entity.type, name)
        return _LinkEnd(self._kb, self._entity, spec, direction, str(name))

    def __dir__(self) -> list[str]:
        return sorted(self._kb.catalog.link_names(self._entity.type))


class _SetLinks:
    def __init__(self, entity_set: Any):
        self._set = entity_set

    def _types(self) -> list[str]:
        if self._set.type:
            return [self._set.type]
        return list(self._set._types or [])

    def _resolve(self, name: str) -> Any:
        types = self._types()
        if not types:
            raise ValidationError("this set has no entity type", code="unknown_link", field=str(name))
        resolved: tuple[Any, str] | None = None
        for type_name in types:
            found = self._set._kb.catalog.link_side(type_name, name)
            if resolved is None:
                resolved = found
                continue
            if found[0].type != resolved[0].type or found[1] != resolved[1]:
                raise ValidationError(
                    f"link {name!r} differs across {', '.join(types)}",
                    code="ambiguous_link",
                    field=str(name),
                )
        assert resolved is not None
        spec, direction = resolved
        target = _other_type(spec, direction)
        return self._set.pivot(spec.type, direction=direction, target_type=target)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]

    def __getitem__(self, name: str) -> Any:
        return self._resolve(name)

    def __dir__(self) -> list[str]:
        names: list[str] = []
        catalog = self._set._kb.catalog
        for type_name in self._types():
            for name in catalog.link_names(type_name):
                if name not in names:
                    names.append(name)
        return sorted(names)


def entity_links(entity: Entity) -> _EntityLinks:
    """Return the side-named links of a stored entity."""
    return _EntityLinks(bound_kb(entity), entity)


def set_links(entity_set: Any) -> _SetLinks:
    """Return the side-named links of an entity set."""
    return _SetLinks(entity_set)
