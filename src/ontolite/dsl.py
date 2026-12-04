"""Typed filter expression DSL (`refs(Model)`) with composable `&`, `|`, `~` operators."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import ValidationError, validate_ident


@dataclass(frozen=True)
class OrderSpec:
    """Typed sort specification returned by `FieldRef.asc()` / `FieldRef.desc()`."""

    field: str
    descending: bool = False

    def to_order_str(self) -> str:
        ident = validate_ident(self.field, what="field")
        return f"-{ident}" if self.descending else ident

    def to_spec(self) -> dict[str, Any]:
        return {"field": self.field, "direction": "desc" if self.descending else "asc"}


class FilterExpr:
    """Immutable, backend-agnostic filter expression AST supporting `&`, `|`, and `~`."""

    def __and__(self, other: FilterExpr) -> FilterExpr:
        if not isinstance(other, FilterExpr):
            raise ValidationError("can only combine FilterExpr with another FilterExpr", code="invalid_where")
        left_items = list(self.items) if isinstance(self, _AndExpr) else [self]
        right_items = list(other.items) if isinstance(other, _AndExpr) else [other]
        return _AndExpr(tuple(left_items + right_items))

    def __or__(self, other: FilterExpr) -> FilterExpr:
        if not isinstance(other, FilterExpr):
            raise ValidationError("can only combine FilterExpr with another FilterExpr", code="invalid_where")
        left_items = list(self.items) if isinstance(self, _OrExpr) else [self]
        right_items = list(other.items) if isinstance(other, _OrExpr) else [other]
        return _OrExpr(tuple(left_items + right_items))

    def __invert__(self) -> FilterExpr:
        if isinstance(self, _NotExpr):
            return self.inner
        return _NotExpr(self)

    def to_spec(self) -> dict[str, Any]:
        raise NotImplementedError


@dataclass(frozen=True)
class _FieldPredicate(FilterExpr):
    field: str
    op: str
    value: Any

    def to_spec(self) -> dict[str, Any]:
        if self.op == "==":
            return {self.field: self.value}
        return {self.field: {self.op: self.value}}


@dataclass(frozen=True)
class _AndExpr(FilterExpr):
    items: tuple[FilterExpr, ...]

    def to_spec(self) -> dict[str, Any]:
        return {"$and": [item.to_spec() for item in self.items]}


@dataclass(frozen=True)
class _OrExpr(FilterExpr):
    items: tuple[FilterExpr, ...]

    def to_spec(self) -> dict[str, Any]:
        return {"$or": [item.to_spec() for item in self.items]}


@dataclass(frozen=True)
class _NotExpr(FilterExpr):
    inner: FilterExpr

    def to_spec(self) -> dict[str, Any]:
        return {"$not": self.inner.to_spec()}


class FieldRef:
    """Typed reference to a single property on an entity model."""

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = validate_ident(str(name), what="field")

    @property
    def name(self) -> str:
        return self._name

    def __eq__(self, other: Any) -> FilterExpr:  # type: ignore[override]
        return _FieldPredicate(self._name, "==", other)

    def __ne__(self, other: Any) -> FilterExpr:  # type: ignore[override]
        return _FieldPredicate(self._name, "!=", other)

    def __ge__(self, other: Any) -> FilterExpr:
        return _FieldPredicate(self._name, ">=", other)

    def __gt__(self, other: Any) -> FilterExpr:
        return _FieldPredicate(self._name, ">", other)

    def __le__(self, other: Any) -> FilterExpr:
        return _FieldPredicate(self._name, "<=", other)

    def __lt__(self, other: Any) -> FilterExpr:
        return _FieldPredicate(self._name, "<", other)

    def in_(self, values: list[Any] | tuple[Any, ...]) -> FilterExpr:
        return _FieldPredicate(self._name, "in", list(values))

    def nin(self, values: list[Any] | tuple[Any, ...]) -> FilterExpr:
        return _FieldPredicate(self._name, "nin", list(values))

    def not_in(self, values: list[Any] | tuple[Any, ...]) -> FilterExpr:
        return self.nin(values)

    def exists(self, present: bool = True) -> FilterExpr:
        return _FieldPredicate(self._name, "exists", bool(present))

    def prefix(self, value: str) -> FilterExpr:
        return _FieldPredicate(self._name, "prefix", str(value))

    def contains(self, value: Any) -> FilterExpr:
        """Match JSON array fields containing `value`."""
        return _FieldPredicate(self._name, "contains", value)

    def substring(self, value: str) -> FilterExpr:
        """Case-sensitive substring match on a string field."""
        return _FieldPredicate(self._name, "substring", str(value))

    def icontains(self, value: str) -> FilterExpr:
        """Case-insensitive substring match on a string field."""
        return _FieldPredicate(self._name, "icontains", str(value))

    def asc(self) -> OrderSpec:
        return OrderSpec(self._name, descending=False)

    def desc(self) -> OrderSpec:
        return OrderSpec(self._name, descending=True)

    def __repr__(self) -> str:
        return f"FieldRef({self._name!r})"


def _declared_fields_for_model(model: Any) -> set[str] | None:
    if not isinstance(model, type):
        return None
    fields: set[str] = set()
    # Pydantic v2 support without importing pydantic
    for attr in ("model_fields", "__pydantic_fields__"):
        pf = getattr(model, attr, None)
        if isinstance(pf, dict) and pf:
            fields.update(str(k) for k in pf.keys())
    # Dataclasses / plain annotated classes (including inherited @interface mixins)
    for cls in model.__mro__:
        if cls is object:
            continue
        ann = cls.__dict__.get("__annotations__")
        if isinstance(ann, dict):
            fields.update(str(k) for k in ann.keys() if not str(k).startswith("_"))
    fields.discard("id")
    fields.discard("name")
    fields.discard("domain")
    return fields or None


class ModelRefs:
    """Attribute proxy returned by `refs(Model)` producing validated `FieldRef` handles."""

    __slots__ = ("_model_name", "_allowed", "_root_attr", "_root_refs")

    def __init__(self, model: Any = None) -> None:
        self._root_attr: str | None = None
        self._root_refs: ModelRefs | None = None
        if isinstance(model, type) and bool(getattr(model, "__ontolite_graph_view__", False)):
            root_attr, root_model = getattr(model, "_resolve_root_spec")()
            self._model_name = model.__name__
            self._root_attr = root_attr
            self._root_refs = ModelRefs(root_model)
            self._allowed = self._root_refs._allowed
        elif isinstance(model, type):
            opts = model.__dict__.get("__ontolite_entity__") or model.__dict__.get("__ontolite_interface__")
            self._model_name = (opts.get("name") if isinstance(opts, dict) else None) or model.__name__
            self._allowed = _declared_fields_for_model(model)
        elif isinstance(model, str):
            self._model_name = model
            self._allowed = None
        else:
            self._model_name = "Entity"
            self._allowed = None

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if self._root_attr is not None and name == self._root_attr and self._root_refs is not None:
            return self._root_refs
        if self._allowed is not None and name not in self._allowed:
            raise AttributeError(
                f"{self._model_name!r} has no declared property {name!r}; "
                f"available: {sorted(self._allowed)}"
            )
        return FieldRef(name)

    def __getitem__(self, name: str) -> FieldRef:
        return self.__getattr__(name)

    def __repr__(self) -> str:
        return f"ModelRefs({self._model_name!r})"


def refs(model: Any = None) -> ModelRefs:
    """Create a typed property-reference proxy for building `&` / `|` / `~` filter expressions."""
    return ModelRefs(model)


def expr_to_where_dict(expr: FilterExpr | dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a `FilterExpr` or `dict` into a canonical JSON-serializable `where` dict."""
    if expr is None:
        return None
    if isinstance(expr, FilterExpr):
        return expr.to_spec()
    if isinstance(expr, dict):
        return expr
    raise ValidationError("where must be a dict or FilterExpr", code="invalid_where", field="where")


def merge_where_specs(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    """Combine two canonical `where` specs with logical AND without losing boolean keys."""
    if not left:
        return dict(right or {})
    if not right:
        return dict(left)
    bool_keys = {"$and", "$or", "$not"}
    if (bool_keys & set(left.keys())) or (bool_keys & set(right.keys())):
        items: list[dict[str, Any]] = []
        if set(left.keys()) == {"$and"} and isinstance(left["$and"], list):
            items.extend(left["$and"])
        else:
            items.append(dict(left))
        if set(right.keys()) == {"$and"} and isinstance(right["$and"], list):
            items.extend(right["$and"])
        else:
            items.append(dict(right))
        return {"$and": items}
    merged = dict(left)
    for k, v in right.items():
        if k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
            overlap = set(merged[k].keys()) & set(v.keys())
            if overlap:
                return {"$and": [dict(left), dict(right)]}
            merged[k] = {**merged[k], **v}
        elif k in merged and merged[k] != v:
            return {"$and": [dict(left), dict(right)]}
        else:
            merged[k] = v
    return merged


__all__ = [
    "FieldRef",
    "FilterExpr",
    "ModelRefs",
    "OrderSpec",
    "expr_to_where_dict",
    "merge_where_specs",
    "refs",
]
