"""Schema records, validation, suggestions, and model or table drafts."""

from __future__ import annotations

import dataclasses
import datetime
import enum
import inspect
import json
import math
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Annotated, Any, get_args, get_origin

from ._primitives import resolve_cardinality
from ._typing import get_hints, is_optional, own_annotations, unwrap_hint
from .models import (
    MediaRef,
    Proposal,
    SchemaPatchProposal,
    ValidationError,
    Warning,
    dumps,
    loads,
    normalize_rel_type,
    slug,
    type_name,
    validate_ident,
)
from .protocols import model_name
from .survivorship import validate_survivorship

_TYPE_MAP = {
    "bigint": "integer",
    "int": "integer",
    "integer": "integer",
    "smallint": "integer",
    "tinyint": "integer",
    "float": "float",
    "double": "float",
    "real": "float",
    "numeric": "float",
    "decimal": "float",
    "bool": "boolean",
    "boolean": "boolean",
    "date": "string",
    "datetime": "string",
    "timestamp": "string",
    "text": "string",
    "string": "string",
    "varchar": "string",
    "char": "string",
    "json": "string",
    "uuid": "string",
}


@dataclass
class InterfaceType:
    """Shared structural trait implemented by one or more entity types (Palantir Interface / TypeDB role)."""

    name: str
    description: str = ""
    props: dict[str, str] = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    indexed: list[str] = field(default_factory=list)
    survivorship: dict[str, Any] = field(default_factory=dict)
    extends: list[str] = field(default_factory=list)


@dataclass
class EntityType:
    name: str
    description: str = ""
    aliases: list[str] = field(default_factory=list)
    synonyms: list[str] = field(default_factory=list)
    props: dict[str, str] = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    definitions: list[dict[str, Any]] = field(default_factory=list)
    parent: str | None = None
    indexed: list[str] = field(default_factory=list)
    survivorship: dict[str, Any] = field(default_factory=dict)
    implements: list[str] = field(default_factory=list)
    identity_fields: list[str] = field(default_factory=list)
    constraints: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class RelationType:
    type: str
    description: str = ""
    from_types: list[str] = field(default_factory=list)
    to_types: list[str] = field(default_factory=list)
    from_max: int | None = None
    to_max: int | None = None
    synonyms: list[str] = field(default_factory=list)
    from_name: str | None = None
    to_name: str | None = None

    @property
    def cardinality(self) -> str:
        """Human-readable cardinality label (`'one_to_one'`, `'many_to_one'`, `'one_to_many'`, `'many_to_many'`, or custom caps)."""
        if self.from_max == 1 and self.to_max == 1:
            return "one_to_one"
        if self.from_max == 1 and self.to_max is None:
            return "many_to_one"
        if self.from_max is None and self.to_max == 1:
            return "one_to_many"
        if self.from_max is None and self.to_max is None:
            return "many_to_many"
        left = "N" if self.to_max is None else str(self.to_max)
        right = "M" if self.from_max is None else str(self.from_max)
        return f"{left}:{right}"


@dataclass
class Catalog:
    entity_types: dict[str, EntityType] = field(default_factory=dict)
    relation_types: dict[str, RelationType] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    interfaces: dict[str, InterfaceType] = field(default_factory=dict)

    def resolve_type(self, name: Any) -> str | None:
        if isinstance(name, type):
            name = type_name(name)
        if not isinstance(name, str) or not name:
            return None
        if name in self.entity_types:
            return name
        folded = name.casefold()
        hit = self.aliases.get(folded)
        if hit:
            return hit
        for entity_type in self.entity_types:
            if entity_type.casefold() == folded or slug(entity_type) == slug(name):
                return entity_type
        return None

    def resolve_interface(self, name: Any) -> str | None:
        """Resolve an ontology interface name or `@interface` class (case- and slug-insensitive)."""
        if isinstance(name, type):
            name = type_name(name)
        if not isinstance(name, str) or not name:
            return None
        if name in self.interfaces:
            return name
        folded = name.casefold()
        for iface_name in self.interfaces:
            if iface_name.casefold() == folded or slug(iface_name) == slug(name):
                return iface_name
        return None

    def _expand_interfaces(self, names: list[str]) -> list[str]:
        ordered: list[str] = []
        seen: set[str] = set()

        def visit(raw: str) -> None:
            resolved = self.resolve_interface(raw) or raw
            if resolved in seen:
                return
            seen.add(resolved)
            iface = self.interfaces.get(resolved)
            if iface is not None:
                for parent_iface in iface.extends:
                    visit(parent_iface)
            ordered.append(resolved)

        for item in names:
            visit(item)
        return ordered

    def entity_interfaces(self, type_name: str) -> list[str]:
        """All ontology interfaces implemented by `type_name` (including via parent entity types & extends)."""
        raw: list[str] = []
        seen: set[str] = set()
        current = self.resolve_type(type_name) or type_name
        while current and current not in seen:
            seen.add(current)
            spec = self.entity_types.get(current)
            if spec is None:
                break
            raw.extend(spec.implements)
            current = spec.parent
        return self._expand_interfaces(raw)

    def implementers(self, interface_name: str) -> list[str]:
        """Concrete entity type names implementing `interface_name` (including via subtypes or `extends`)."""
        resolved = self.resolve_interface(interface_name) or interface_name
        return [
            name
            for name in self.entity_types
            if resolved in self.entity_interfaces(name)
        ]

    def interface_props(self, interface_name: str) -> dict[str, str]:
        """Property type map declared by `interface_name` and its extended interfaces."""
        resolved = self.resolve_interface(interface_name) or interface_name
        merged: dict[str, str] = {}
        for name in self._expand_interfaces([resolved]):
            iface = self.interfaces.get(name)
            if iface is not None:
                merged.update(iface.props)
        return merged

    def type_satisfies(self, actual: str, allowed: list[str]) -> bool:
        if not allowed:
            return True
        resolved = self.resolve_type(actual) or actual
        allowed_types = {self.resolve_type(item) or item for item in allowed}
        allowed_ifaces = {
            iface
            for item in allowed
            for iface in [self.resolve_interface(item)]
            if iface is not None
        }
        seen: set[str] = set()
        current: str | None = resolved
        while current and current not in seen:
            if current in allowed_types:
                return True
            seen.add(current)
            spec = self.entity_types.get(current)
            current = spec.parent if spec else None
        if allowed_ifaces:
            impls = set(self.entity_interfaces(resolved))
            if impls & allowed_ifaces:
                return True
        return False

    def required_props(self, type_name: str) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        current = self.resolve_type(type_name) or type_name
        for iface_name in self.entity_interfaces(current):
            iface = self.interfaces.get(iface_name)
            if iface is not None:
                found.extend(iface.required)
        while current and current not in seen:
            seen.add(current)
            spec = self.entity_types.get(current)
            if spec is None:
                break
            found.extend(spec.required)
            current = spec.parent
        return list(dict.fromkeys(found))

    def prop_types(self, type_name: str) -> dict[str, str]:
        chain: list[EntityType] = []
        seen: set[str] = set()
        current = self.resolve_type(type_name) or type_name
        merged: dict[str, str] = {}
        for iface_name in self.entity_interfaces(current):
            iface = self.interfaces.get(iface_name)
            if iface is not None:
                merged.update(iface.props)
        while current and current not in seen:
            seen.add(current)
            spec = self.entity_types.get(current)
            if spec is None:
                break
            chain.append(spec)
            current = spec.parent
        for spec in reversed(chain):
            merged.update(spec.props)
        return merged

    def survivorship_rules(self, type_name: str) -> dict[str, Any]:
        chain: list[EntityType] = []
        seen: set[str] = set()
        current = self.resolve_type(type_name) or type_name
        merged: dict[str, Any] = {}
        for iface_name in self.entity_interfaces(current):
            iface = self.interfaces.get(iface_name)
            if iface is not None:
                merged.update(iface.survivorship)
        while current and current not in seen:
            seen.add(current)
            spec = self.entity_types.get(current)
            if spec is None:
                break
            chain.append(spec)
            current = spec.parent
        for spec in reversed(chain):
            merged.update(spec.survivorship)
        return merged

    def children(self, type_name: str) -> list[str]:
        return [name for name, spec in self.entity_types.items() if spec.parent == type_name]

    def identity_fields(self, type_name: str) -> list[str]:
        """Return ordered business-key identity fields declared on `type_name` (or inherited from parents)."""
        chain: list[EntityType] = []
        seen: set[str] = set()
        current = self.resolve_type(type_name) or type_name
        while current and current not in seen:
            seen.add(current)
            spec = self.entity_types.get(current)
            if spec is None:
                break
            chain.append(spec)
            current = spec.parent
        fields: list[str] = []
        for spec in reversed(chain):
            for item in spec.identity_fields:
                if item not in fields:
                    fields.append(item)
        return fields

    def prop_constraints(self, type_name: str) -> dict[str, dict[str, Any]]:
        """Return inherited property value constraints (`enum`, `min`, `max`, `pattern`) for `type_name`."""
        chain: list[EntityType] = []
        seen: set[str] = set()
        current = self.resolve_type(type_name) or type_name
        while current and current not in seen:
            seen.add(current)
            spec = self.entity_types.get(current)
            if spec is None:
                break
            chain.append(spec)
            current = spec.parent
        merged: dict[str, dict[str, Any]] = {}
        for spec in reversed(chain):
            for field_name, rule in spec.constraints.items():
                merged[field_name] = dict(rule)
        return merged

    def type_chain(self, type_name: str) -> list[str]:
        """This type, then each ancestor. Aliases resolve to the stored type name."""
        found: list[str] = []
        seen: set[str] = set()
        current = self.resolve_type(type_name) or (str(type_name) if type_name else None)
        while current and current not in seen:
            seen.add(current)
            found.append(current)
            spec = self.entity_types.get(current)
            current = spec.parent if spec is not None else None
        return found

    def link_side(self, type_name: str, side: str) -> tuple[RelationType, str]:
        """Resolve a side name such as `company` to `(relation, direction)`.

        `direction` is `out` when this type is the relation's source and `in` when it is the target.
        """
        ident = validate_ident(str(side), what="link")
        chain = self.type_chain(type_name)
        label = chain[0] if chain else str(type_name)
        matches: list[tuple[RelationType, str]] = []
        for spec in self.relation_types.values():
            if spec.from_name == ident and any(item in spec.from_types for item in chain):
                matches.append((spec, "out"))
            if spec.to_name == ident and any(item in spec.to_types for item in chain):
                matches.append((spec, "in"))
        if not matches:
            raise ValidationError(
                f"unknown link {ident!r} on {label}",
                code="unknown_link",
                field=ident,
            )
        if len(matches) > 1:
            names = ", ".join(sorted({item[0].type for item in matches}))
            raise ValidationError(
                f"link {ident!r} on {label} matches {names}",
                code="ambiguous_link",
                field=ident,
            )
        return matches[0]

    def link_names(self, type_name: str) -> list[str]:
        """Side names declared for this type and its ancestors."""
        chain = self.type_chain(type_name)
        names: list[str] = []
        for spec in self.relation_types.values():
            if spec.from_name and any(item in spec.from_types for item in chain) and spec.from_name not in names:
                names.append(spec.from_name)
            if spec.to_name and any(item in spec.to_types for item in chain) and spec.to_name not in names:
                names.append(spec.to_name)
        return names


LINK_NAMES_KEY = "schema:link_names"


def load_link_names(db: Any, namespace: str) -> dict[str, dict[str, str]]:
    """Read per-relation side names stored beside the relation-type rows."""
    raw = db.fetchone(
        "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
        (namespace, LINK_NAMES_KEY),
    )
    mapping = loads(raw["value"], {}) if raw else {}
    if not isinstance(mapping, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for rel_type, item in mapping.items():
        if not isinstance(item, dict):
            continue
        slot: dict[str, str] = {}
        if item.get("from_name"):
            slot["from_name"] = str(item["from_name"])
        if item.get("to_name"):
            slot["to_name"] = str(item["to_name"])
        if slot:
            cleaned[str(rel_type)] = slot
    return cleaned


def store_link_names(db: Any, namespace: str, rel_type: str, from_name: str | None, to_name: str | None) -> None:
    """Insert or clear the side names for one relation type."""
    mapping = load_link_names(db, namespace)
    slot: dict[str, str] = {}
    if from_name:
        slot["from_name"] = from_name
    if to_name:
        slot["to_name"] = to_name
    if slot:
        mapping[rel_type] = slot
    else:
        mapping.pop(rel_type, None)
    db.execute(
        """
        INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
        ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
        """,
        (namespace, LINK_NAMES_KEY, dumps(mapping)),
    )


def descendant_types(catalog: Catalog, type_name: str) -> list[str]:
    """Child types, then their children. The type itself is not included."""
    found: list[str] = []
    seen: set[str] = set()
    queue = list(catalog.children(type_name))
    while queue:
        current = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        found.append(current)
        queue.extend(catalog.children(current))
    return found


def load_catalog(db: Any, namespace: str) -> Catalog:
    catalog = Catalog()
    raw_impls = db.fetchone(
        "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
        (namespace, "schema:implements"),
    )
    impl_map = loads(raw_impls["value"], {}) if raw_impls else {}
    if not isinstance(impl_map, dict):
        impl_map = {}
    raw_id_fields = db.fetchone(
        "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
        (namespace, "schema:identity_fields"),
    )
    id_fields_map = loads(raw_id_fields["value"], {}) if raw_id_fields else {}
    if not isinstance(id_fields_map, dict):
        id_fields_map = {}
    raw_constraints = db.fetchone(
        "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
        (namespace, "schema:constraints"),
    )
    constraints_map = loads(raw_constraints["value"], {}) if raw_constraints else {}
    if not isinstance(constraints_map, dict):
        constraints_map = {}
    link_names = load_link_names(db, namespace)
    raw_ifaces = db.fetchone(
        "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
        (namespace, "schema:interfaces"),
    )
    iface_list = loads(raw_ifaces["value"], []) if raw_ifaces else []
    if isinstance(iface_list, list):
        for item in iface_list:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            iface = InterfaceType(
                name=str(item["name"]),
                description=str(item.get("description") or ""),
                props=dict(item.get("props") or {}),
                required=list(item.get("required") or []),
                indexed=list(item.get("index") or item.get("indexed") or []),
                survivorship=dict(item.get("survivorship") or {}),
                extends=list(item.get("extends") or []),
            )
            catalog.interfaces[iface.name] = iface
    for row in db.fetchall("SELECT * FROM ol_entity_type WHERE namespace = ?", (namespace,)):
        keys = row.keys()
        spec = EntityType(
            name=row["name"],
            description=row["description"] or "",
            aliases=loads(row["aliases"], []),
            synonyms=loads(row["synonyms"], []),
            props=loads(row["props"], {}),
            required=loads(row["required"], []),
            definitions=loads(row["definitions"], []),
            parent=row["parent"],
            indexed=loads(row["indexed"], []),
            survivorship=loads(row["survivorship"], {}) if "survivorship" in keys else {},
            implements=list(impl_map.get(row["name"]) or []),
            identity_fields=list(id_fields_map.get(row["name"]) or []),
            constraints=dict(constraints_map.get(row["name"]) or {}),
        )
        catalog.entity_types[spec.name] = spec
        catalog.aliases[spec.name.casefold()] = spec.name
        catalog.aliases[slug(spec.name)] = spec.name
        for alias in spec.aliases:
            catalog.aliases[alias.casefold()] = spec.name
            catalog.aliases[slug(alias)] = spec.name
    for row in db.fetchall("SELECT * FROM ol_relation_type WHERE namespace = ?", (namespace,)):
        named = link_names.get(row["type"]) or {}
        spec = RelationType(
            type=row["type"],
            description=row["description"] or "",
            from_types=loads(row["from_types"], []),
            to_types=loads(row["to_types"], []),
            from_max=row["from_max"],
            to_max=row["to_max"],
            synonyms=loads(row["synonyms"], []),
            from_name=named.get("from_name"),
            to_name=named.get("to_name"),
        )
        catalog.relation_types[spec.type] = spec
    return catalog


def _check_value(expected: str, value: Any) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected in {"float", "number"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "list":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "media_ref":
        return isinstance(value, MediaRef) or (isinstance(value, dict) and bool(value.get("source_id")))
    return True


def validate_constraints(constraints: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Validate and normalize per-field value constraints (`enum`, `min`, `max`, `pattern`)."""
    if not constraints:
        return {}
    if not isinstance(constraints, dict):
        raise ValidationError("constraints must be a dict", code="invalid_schema", field="constraints")
    cleaned: dict[str, dict[str, Any]] = {}
    for field_name, raw_rule in constraints.items():
        ident = validate_ident(str(field_name), what="field")
        if not isinstance(raw_rule, dict):
            raise ValidationError(
                f"constraint for {ident} must be a dict",
                code="invalid_schema",
                field=ident,
            )
        rule: dict[str, Any] = {}
        if raw_rule.get("enum") is not None:
            enum_vals = raw_rule["enum"]
            if not isinstance(enum_vals, (list, tuple, set)) or not enum_vals:
                raise ValidationError(
                    f"enum constraint for {ident} must be a non-empty list",
                    code="invalid_schema",
                    field=ident,
                )
            rule["enum"] = list(enum_vals)
        if raw_rule.get("min") is not None:
            mn = raw_rule["min"]
            if isinstance(mn, bool) or not isinstance(mn, (int, float)):
                raise ValidationError(f"min constraint for {ident} must be numeric", code="invalid_schema", field=ident)
            rule["min"] = mn
        if raw_rule.get("max") is not None:
            mx = raw_rule["max"]
            if isinstance(mx, bool) or not isinstance(mx, (int, float)):
                raise ValidationError(f"max constraint for {ident} must be numeric", code="invalid_schema", field=ident)
            rule["max"] = mx
        if "min" in rule and "max" in rule and rule["min"] > rule["max"]:
            raise ValidationError(f"min > max constraint on {ident}", code="invalid_schema", field=ident)
        if raw_rule.get("pattern") is not None:
            pat = raw_rule["pattern"]
            if not isinstance(pat, str) or not pat:
                raise ValidationError(f"pattern constraint for {ident} must be a non-empty regex string", code="invalid_schema", field=ident)
            try:
                re.compile(pat)
            except re.error as exc:
                raise ValidationError(f"invalid regex pattern on {ident}: {exc}", code="invalid_schema", field=ident) from exc
            rule["pattern"] = pat
        if rule:
            cleaned[ident] = rule
    return cleaned


def _check_constraint(field_name: str, value: Any, rule: dict[str, Any]) -> str | None:
    if value is None:
        return None
    if "enum" in rule and value not in rule["enum"]:
        return f"{field_name} value {value!r} not in allowed enum {rule['enum']!r}"
    if "min" in rule:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < rule["min"]:
            return f"{field_name} value {value!r} is less than min {rule['min']}"
    if "max" in rule:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value > rule["max"]:
            return f"{field_name} value {value!r} exceeds max {rule['max']}"
    if "pattern" in rule:
        if not isinstance(value, str) or re.search(rule["pattern"], value) is None:
            return f"{field_name} value {value!r} does not match pattern {rule['pattern']!r}"
    return None


def check_entity(catalog: Catalog, type_name: str, props: dict, schema_mode: str) -> list[Warning]:
    if schema_mode == "off":
        return []
    if schema_mode == "strict" and not catalog.entity_types:
        raise ValidationError("schema_mode strict requires a schema", code="missing_schema")
    if not catalog.entity_types:
        return []
    warnings: list[Warning] = []
    resolved = catalog.resolve_type(type_name)
    if resolved is None:
        warnings.append(
            Warning(
                "unknown_entity_type",
                f"unknown entity type {type_name!r}",
                field="type",
            )
        )
    else:
        for key in catalog.required_props(resolved):
            if key not in props or props[key] is None:
                warnings.append(
                    Warning(
                        "missing_required_property",
                        f"{resolved} requires {key!r}",
                        field=key,
                    )
                )
        expected = catalog.prop_types(resolved)
        constraints = catalog.prop_constraints(resolved)
        for key, value in props.items():
            kind = expected.get(key)
            if kind and not _check_value(kind, value):
                warnings.append(
                    Warning(
                        "property_type_mismatch",
                        f"{key} should be {kind}",
                        field=key,
                    )
                )
            elif key in constraints:
                err = _check_constraint(key, value, constraints[key])
                if err:
                    warnings.append(
                        Warning(
                            "property_constraint_violation",
                            err,
                            field=key,
                        )
                    )
    return _finish(schema_mode, warnings)


def check_endpoints(
    catalog: Catalog,
    rel_type: str,
    from_type: str | None,
    to_type: str | None,
    schema_mode: str,
) -> list[Warning]:
    if schema_mode == "off" or not catalog.relation_types:
        return []
    spec = catalog.relation_types.get(rel_type)
    if spec is None:
        return []
    warnings: list[Warning] = []
    if from_type and spec.from_types and not catalog.type_satisfies(from_type, spec.from_types):
        warnings.append(
            Warning(
                "endpoint_type_violation",
                f"{rel_type} from {from_type} is not one of {spec.from_types}",
                field="from_entity",
            )
        )
    if to_type and spec.to_types and not catalog.type_satisfies(to_type, spec.to_types):
        warnings.append(
            Warning(
                "endpoint_type_violation",
                f"{rel_type} to {to_type} is not one of {spec.to_types}",
                field="to_entity",
            )
        )
    return _finish(schema_mode, warnings)


def _finish(schema_mode: str, warnings: list[Warning]) -> list[Warning]:
    if schema_mode == "strict" and warnings:
        first = warnings[0]
        raise ValidationError(first.message, code=first.code, field=first.field)
    if schema_mode == "warn":
        return warnings
    return []


def suggest_types(entities: list[dict[str, Any]], *, min_nodes: int) -> list[Proposal]:
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for entity in entities:
        keys = tuple(sorted(entity["props"]))
        if not keys:
            continue
        groups[keys].append(entity)
    proposals: list[Proposal] = []
    for keys, rows in groups.items():
        if len(rows) < min_nodes:
            continue
        counts = Counter(row["type"] for row in rows)
        type_name = counts.most_common(1)[0][0]
        proposals.append(
            Proposal(
                type=type_name,
                fields=list(keys),
                count=len(rows),
                entity_ids=[row["id"] for row in rows],
            )
        )
    proposals.sort(key=lambda item: (-item.count, item.type))
    return proposals


def _pascal(name: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", name)
    return "".join(part[:1].upper() + part[1:] for part in parts if part)


def _singular(name: str) -> str:
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"
    if name.endswith("s") and not name.endswith("ss") and len(name) > 1:
        return name[:-1]
    return name


def _table_leaf(name: str) -> str:
    leaf = name.split(".")[-1]
    return _pascal(_singular(leaf))


def _column_type(declared: str | None) -> str:
    if not declared:
        return "string"
    token = declared.split("(")[0].strip().casefold()
    return _TYPE_MAP.get(token, "string")


_ONTOLITE_TO_JSON_TYPE = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "float": {"type": "number"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "list": {"type": "array"},
    "object": {"type": "object"},
    "media_ref": {"type": "object", "x-ontolite-type": "media_ref"},
}


def _json_prop_to_ontolite(prop_schema: Any) -> str:
    if not isinstance(prop_schema, dict):
        return "string"
    if prop_schema.get("x-ontolite-type") == "media_ref":
        return "media_ref"
    raw_type = prop_schema.get("type")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if t != "null"]
        raw_type = non_null[0] if non_null else "string"
    if raw_type is None and isinstance(prop_schema.get("anyOf"), list):
        for branch in prop_schema["anyOf"]:
            if isinstance(branch, dict) and branch.get("type") not in (None, "null"):
                raw_type = branch["type"]
                break
    mapping = {
        "string": "string",
        "integer": "integer",
        "number": "float",
        "boolean": "boolean",
        "array": "list",
        "object": "object",
    }
    return mapping.get(str(raw_type or "string"), "string")


def catalog_to_schema(catalog: Catalog) -> Schema:
    """Convert a live `Catalog` into a portable `Schema` instance."""
    interfaces = [
        {
            "name": iface.name,
            "description": iface.description,
            "props": dict(iface.props),
            "required": list(iface.required),
            "index": list(iface.indexed),
            "survivorship": dict(iface.survivorship),
            "extends": list(iface.extends),
        }
        for iface in catalog.interfaces.values()
    ]
    entities = [
        {
            "name": spec.name,
            "description": spec.description,
            "aliases": list(spec.aliases),
            "synonyms": list(spec.synonyms),
            "props": dict(spec.props),
            "required": list(spec.required),
            "definitions": list(spec.definitions),
            "parent": spec.parent,
            "index": list(spec.indexed),
            "survivorship": dict(spec.survivorship),
            "implements": list(spec.implements),
            "identity_fields": list(spec.identity_fields),
            "constraints": dict(spec.constraints),
        }
        for spec in catalog.entity_types.values()
    ]
    relations = [
        {
            "type": rel.type,
            "description": rel.description,
            "from_types": list(rel.from_types),
            "to_types": list(rel.to_types),
            "from_max": rel.from_max,
            "to_max": rel.to_max,
            "synonyms": list(rel.synonyms),
            **({"from_name": rel.from_name} if rel.from_name else {}),
            **({"to_name": rel.to_name} if rel.to_name else {}),
        }
        for rel in catalog.relation_types.values()
    ]
    return Schema(entities, relations, interfaces)


class Schema:
    """A schema document. `from_tables` reads only the metadata you pass in."""

    def __init__(
        self,
        entities: list[dict] | None = None,
        relations: list[dict] | None = None,
        interfaces: list[dict] | None = None,
    ):
        self.entities = list(entities or [])
        self.relations = list(relations or [])
        self.interfaces = list(interfaces or [])

    def to_dict(self) -> dict[str, list[dict]]:
        doc: dict[str, list[dict]] = {"entities": self.entities, "relations": self.relations}
        if self.interfaces:
            doc["interfaces"] = self.interfaces
        return doc

    def to_json_schema(self, *, title: str = "OntoLiteSchema") -> dict[str, Any]:
        """Export this schema as a portable JSON Schema (Draft 2020-12) document with `x-ontolite` metadata."""
        defs: dict[str, Any] = {}
        for iface in self.interfaces:
            props_doc = {
                key: dict(_ONTOLITE_TO_JSON_TYPE.get(kind, {"type": "string"}))
                for key, kind in (iface.get("props") or {}).items()
            }
            meta: dict[str, Any] = {"kind": "interface"}
            if iface.get("index") or iface.get("indexed"):
                meta["index"] = list(iface.get("index") or iface.get("indexed") or [])
            if iface.get("survivorship"):
                meta["survivorship"] = dict(iface["survivorship"])
            if iface.get("extends"):
                meta["extends"] = list(iface["extends"])
            entry: dict[str, Any] = {
                "type": "object",
                "properties": props_doc,
                "x-ontolite": meta,
            }
            if iface.get("description"):
                entry["description"] = str(iface["description"])
            if iface.get("required"):
                entry["required"] = list(iface["required"])
            defs[str(iface["name"])] = entry

        for spec in self.entities:
            spec_constraints = dict(spec.get("constraints") or {})
            props_doc = {}
            for key, kind in (spec.get("props") or {}).items():
                prop_obj = dict(_ONTOLITE_TO_JSON_TYPE.get(kind, {"type": "string"}))
                rule = spec_constraints.get(key)
                if isinstance(rule, dict):
                    if "enum" in rule:
                        prop_obj["enum"] = list(rule["enum"])
                    if "min" in rule:
                        prop_obj["minimum"] = rule["min"]
                    if "max" in rule:
                        prop_obj["maximum"] = rule["max"]
                    if "pattern" in rule:
                        prop_obj["pattern"] = rule["pattern"]
                props_doc[key] = prop_obj
            meta = {"kind": "entity"}
            if spec.get("index") or spec.get("indexed"):
                meta["index"] = list(spec.get("index") or spec.get("indexed") or [])
            if spec.get("identity_fields"):
                meta["identity_fields"] = list(spec["identity_fields"])
            if spec.get("survivorship"):
                meta["survivorship"] = dict(spec["survivorship"])
            if spec.get("implements"):
                meta["implements"] = list(spec["implements"])
            if spec.get("parent"):
                meta["parent"] = str(spec["parent"])
            if spec.get("aliases"):
                meta["aliases"] = list(spec["aliases"])
            if spec.get("synonyms"):
                meta["synonyms"] = list(spec["synonyms"])
            if spec.get("definitions"):
                meta["definitions"] = list(spec["definitions"])
            entry = {
                "type": "object",
                "properties": props_doc,
                "x-ontolite": meta,
            }
            if spec.get("description"):
                entry["description"] = str(spec["description"])
            if spec.get("required"):
                entry["required"] = list(spec["required"])
            defs[str(spec["name"])] = entry

        relations_doc: list[dict[str, Any]] = []
        for rel in self.relations:
            rel_type = normalize_rel_type(rel.get("type") or rel.get("name"))
            from_max = rel.get("from_max")
            to_max = rel.get("to_max")
            rel_record = RelationType(
                type=rel_type,
                description=str(rel.get("description") or ""),
                from_types=list(rel.get("from_types") or []),
                to_types=list(rel.get("to_types") or []),
                from_max=from_max,
                to_max=to_max,
                synonyms=list(rel.get("synonyms") or []),
            )
            rel_entry: dict[str, Any] = {
                "type": rel_record.type,
                "from_types": rel_record.from_types,
                "to_types": rel_record.to_types,
                "cardinality": rel_record.cardinality,
                "from_max": rel_record.from_max,
                "to_max": rel_record.to_max,
            }
            if rel_record.description:
                rel_entry["description"] = rel_record.description
            if rel_record.synonyms:
                rel_entry["synonyms"] = rel_record.synonyms
            if rel.get("from_name"):
                rel_entry["from_name"] = str(rel["from_name"])
            if rel.get("to_name"):
                rel_entry["to_name"] = str(rel["to_name"])
            relations_doc.append(rel_entry)

        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": title,
            "type": "object",
            "$defs": defs,
            "x-ontolite-relations": relations_doc,
        }

    @classmethod
    def from_json_schema(cls, doc: dict[str, Any]) -> Schema:
        """Build a `Schema` from a JSON Schema document (produced by `to_json_schema()` or external tools)."""
        if not isinstance(doc, dict):
            raise ValidationError("JSON Schema document must be a dict", code="invalid_schema", field="schema")
        raw_defs = doc.get("$defs") or doc.get("definitions")
        if raw_defs is None and isinstance(doc.get("properties"), dict) and doc.get("title"):
            raw_defs = {str(doc["title"]): doc}
        if not isinstance(raw_defs, dict):
            raise ValidationError(
                "JSON Schema document must define `$defs` (or `definitions`) object types",
                code="invalid_schema",
                field="$defs",
            )
        interfaces: list[dict[str, Any]] = []
        entities: list[dict[str, Any]] = []
        for raw_name, defn in raw_defs.items():
            if not isinstance(defn, dict):
                continue
            name = str(raw_name)
            validate_ident(name, what="type")
            meta = defn.get("x-ontolite") if isinstance(defn.get("x-ontolite"), dict) else {}
            props: dict[str, str] = {}
            constraints: dict[str, dict[str, Any]] = {}
            for field_name, prop_schema in (defn.get("properties") or {}).items():
                fid = validate_ident(str(field_name), what="field")
                props[fid] = _json_prop_to_ontolite(prop_schema)
                if isinstance(prop_schema, dict):
                    raw_c: dict[str, Any] = {}
                    if "enum" in prop_schema:
                        raw_c["enum"] = prop_schema["enum"]
                    if "minimum" in prop_schema:
                        raw_c["min"] = prop_schema["minimum"]
                    if "maximum" in prop_schema:
                        raw_c["max"] = prop_schema["maximum"]
                    if "pattern" in prop_schema:
                        raw_c["pattern"] = prop_schema["pattern"]
                    if raw_c:
                        constraints[fid] = raw_c
            required = [str(item) for item in (defn.get("required") or []) if str(item) in props]
            index = [str(item) for item in (meta.get("index") or meta.get("indexed") or [])]
            if meta.get("kind") == "interface":
                interfaces.append(
                    {
                        "name": name,
                        "description": str(defn.get("description") or ""),
                        "props": props,
                        "required": required,
                        "index": index,
                        "survivorship": dict(meta.get("survivorship") or {}),
                        "extends": [str(x) for x in (meta.get("extends") or [])],
                    }
                )
            else:
                id_fields = [str(item) for item in (meta.get("identity_fields") or [])]
                for item in id_fields:
                    if item not in index:
                        index.append(item)
                entities.append(
                    {
                        "name": name,
                        "description": str(defn.get("description") or ""),
                        "aliases": [str(x) for x in (meta.get("aliases") or [])],
                        "synonyms": [str(x) for x in (meta.get("synonyms") or [])],
                        "props": props,
                        "required": required,
                        "definitions": list(meta.get("definitions") or []),
                        "parent": str(meta["parent"]) if meta.get("parent") else None,
                        "index": index,
                        "survivorship": dict(meta.get("survivorship") or {}),
                        "implements": [str(x) for x in (meta.get("implements") or [])],
                        "identity_fields": id_fields,
                        "constraints": validate_constraints(constraints),
                    }
                )
        relations: list[dict[str, Any]] = []
        for rel in doc.get("x-ontolite-relations") or []:
            if not isinstance(rel, dict):
                continue
            from_max, to_max = resolve_cardinality(
                rel.get("cardinality") if rel.get("from_max") is None and rel.get("to_max") is None else None,
                from_max=rel.get("from_max"),
                to_max=rel.get("to_max"),
                max_outgoing=rel.get("max_outgoing"),
                max_incoming=rel.get("max_incoming"),
            )
            relations.append(
                {
                    "type": normalize_rel_type(rel.get("type") or rel.get("name")),
                    "description": str(rel.get("description") or ""),
                    "from_types": [str(x) for x in (rel.get("from_types") or [])],
                    "to_types": [str(x) for x in (rel.get("to_types") or [])],
                    "from_max": from_max,
                    "to_max": to_max,
                    "synonyms": [str(x) for x in (rel.get("synonyms") or [])],
                    **({"from_name": str(rel["from_name"])} if rel.get("from_name") else {}),
                    **({"to_name": str(rel["to_name"])} if rel.get("to_name") else {}),
                }
            )
        return cls(entities, relations, interfaces)

    @classmethod
    def from_tables(cls, tables: list[dict]) -> Schema:
        entities: list[dict] = []
        relations: list[dict] = []
        by_table: dict[str, str] = {}
        for table in tables:
            raw_name = str(table.get("name") or "")
            type_name = _table_leaf(raw_name)
            if not type_name:
                continue
            validate_ident(type_name, what="type")
            by_table[raw_name] = type_name
            props: dict[str, str] = {}
            required: list[str] = []
            for column in table.get("columns") or []:
                col_name = str(column.get("name") or "")
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col_name):
                    continue
                props[col_name] = _column_type(column.get("type"))
                if column.get("nullable") is False or column.get("primary_key"):
                    required.append(col_name)
            entities.append(
                {
                    "name": type_name,
                    "description": raw_name,
                    "props": props,
                    "required": required,
                }
            )
        for table in tables:
            source = by_table.get(str(table.get("name") or ""))
            if not source:
                continue
            for column in table.get("columns") or []:
                target_table = column.get("references")
                if not target_table:
                    continue
                target = by_table.get(str(target_table)) or _table_leaf(str(target_table))
                col_name = str(column.get("name") or "ref")
                rel_type = "HAS_" + _singular(col_name.removesuffix("_id")).upper()
                rel_type = re.sub(r"[^A-Z0-9_]", "_", rel_type)
                relations.append(
                    {
                        "type": rel_type,
                        "from_types": [source],
                        "to_types": [target],
                        "from_max": 1,
                    }
                )
                if target not in {item["name"] for item in entities}:
                    entities.append({"name": target})
        return cls(entities, relations)

    @classmethod
    def from_models(cls, *models: Any) -> Schema:
        """Compile plain classes, `@dataclass`, or Pydantic v2 models into a `Schema`.

        Accepts either a sequence (`Schema.from_models([A, B])`) or variadic model
        classes (`Schema.from_models(A, B, C)`). Node columns (`id`, `name`, `domain`,
        `type`, `aliases`, `external_ids`, `source_times`) stay on `ol_entity`. Fields
        annotated with another class become relations. Classes decorated with `@interface`
        compile into shared ontology interfaces implemented by inheriting `@entity` types.
        Pydantic is never imported: classes exposing `__pydantic_fields__` / `model_fields`
        (including `FieldInfo.metadata` and `json_schema_extra`) compile identically
        to plain classes.
        """
        flat: list[type] = []
        for item in models:
            if isinstance(item, (list, tuple, set)):
                flat.extend(item)
            else:
                flat.append(item)
        entities, relations, interfaces = _compile_models(flat)
        return cls(entities, relations, interfaces)


_NODE_FIELDS = {"id", "name", "domain", "type", "aliases", "external_ids", "source_times"}
_UNSET = object()


class _Index:
    pass


class _Link:
    def __init__(
        self,
        rel_type: str,
        max_count: Any,
        explicit: bool,
        from_name: str | None = None,
        to_name: str | None = None,
    ):
        self.rel_type = rel_type
        self.max_count = max_count
        self.explicit = explicit
        self.from_name = from_name
        self.to_name = to_name


class _Prop:
    def __init__(
        self,
        *,
        default: Any = _UNSET,
        default_factory: Any = None,
        index: bool = False,
        identity: bool = False,
        survivorship: Any = None,
        required: bool | None = None,
        description: str | None = None,
        constraints: dict[str, Any] | None = None,
    ):
        self.default = default
        self.default_factory = default_factory
        self.index = bool(index or identity)
        self.identity = bool(identity)
        self.survivorship = survivorship
        self.required = required
        self.description = description
        self.constraints = dict(constraints or {})


def source_priority(*sources: str) -> dict[str, Any]:
    """Build a validated `source_priority` survivorship rule (highest-priority source first)."""
    if not sources:
        raise ValidationError(
            "source_priority requires at least one source name",
            code="invalid_survivorship",
            field="survivorship",
        )
    cleaned: list[str] = []
    for item in sources:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError(
                "source_priority source names must be non-empty strings",
                code="invalid_survivorship",
                field="survivorship",
            )
        cleaned.append(item.strip())
    return {"strategy": "source_priority", "priority": cleaned}


def prop(
    *,
    default: Any = _UNSET,
    default_factory: Any = None,
    index: bool = False,
    identity: bool = False,
    survivorship: str | dict[str, Any] | None = None,
    required: bool | None = None,
    description: str | None = None,
    enum: list[Any] | tuple[Any, ...] | None = None,
    min: int | float | None = None,
    max: int | float | None = None,
    pattern: str | None = None,
) -> Any:
    """Declare field-level indexing, business-key identity, value constraints (`enum`/`min`/`max`/`pattern`), survivorship, and optionality."""
    if default is not _UNSET and default_factory is not None:
        raise ValidationError(
            "cannot specify both default and default_factory",
            code="invalid_schema",
            field="default",
        )
    normalized_surv = None
    if survivorship is not None:
        normalized_surv = validate_survivorship({"_field": survivorship})["_field"]
    raw_constraints = {
        k: v
        for k, v in (("enum", enum), ("min", min), ("max", max), ("pattern", pattern))
        if v is not None
    }
    normalized_constraints = validate_constraints({"_field": raw_constraints}).get("_field", {}) if raw_constraints else {}
    return _Prop(
        default=default,
        default_factory=default_factory,
        index=bool(index or identity),
        identity=bool(identity),
        survivorship=normalized_surv,
        required=required,
        description=description,
        constraints=normalized_constraints,
    )


def indexed(annotation: Any) -> Any:
    """Mark a model field for a partial expression index."""
    return Annotated[annotation, _Index()]


def link(
    annotation: Any,
    *,
    type: str,
    max_count: Any = _UNSET,
    from_name: str | None = None,
    to_name: str | None = None,
) -> Any:
    """Mark a model field as a relation to another entity type.

    `from_name` and `to_name` override the guessed side names when two links would share one.
    """
    explicit = max_count is not _UNSET
    stored = None if max_count is _UNSET else max_count
    source_side = validate_ident(from_name, what="link") if from_name else None
    target_side = validate_ident(to_name, what="link") if to_name else None
    return Annotated[annotation, _Link(type, stored, explicit, source_side, target_side)]


def _resolve_type_names(items: Any) -> list[str]:
    if items is None:
        return []
    seq = list(items) if isinstance(items, (list, tuple, set)) else [items]
    names: list[str] = []
    for item in seq:
        if isinstance(item, type):
            opts = item.__dict__.get("__ontolite_entity__") or item.__dict__.get("__ontolite_interface__")
            names.append((opts.get("name") if isinstance(opts, dict) else None) or item.__name__)
        else:
            names.append(str(item))
    return names


def interface(
    _cls: type | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    extends: list[Any] | None = None,
    index: list[str] | None = None,
    survivorship: dict[str, Any] | None = None,
):
    """Declare a shared ontology interface (trait) implemented by one or more `@entity` types."""
    validated_survivorship = validate_survivorship(survivorship)
    ext_names = _resolve_type_names(extends)

    def wrap(cls):
        cls.__ontolite_interface__ = {
            "name": name,
            "description": description,
            "extends": ext_names,
            "index": list(index or []),
            "survivorship": dict(validated_survivorship),
        }
        return cls

    return wrap(_cls) if _cls is not None else wrap


def entity(
    _cls: type | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    parent: str | type | None = None,
    aliases: list[str] | None = None,
    synonyms: list[str] | None = None,
    index: list[str] | None = None,
    identity_fields: list[str] | None = None,
    survivorship: dict[str, Any] | None = None,
    implements: list[Any] | None = None,
):
    """Attach entity-type options to a class (supports both `@entity` and `@entity(...)`)."""
    validated_survivorship = validate_survivorship(survivorship)
    impl_names = _resolve_type_names(implements)
    parent_name = _resolve_type_names(parent)[0] if parent is not None else None

    def wrap(cls):
        cls.__ontolite_entity__ = {
            "name": name,
            "description": description,
            "parent": parent_name,
            "aliases": list(aliases or []),
            "synonyms": list(synonyms or []),
            "index": list(index or []),
            "identity_fields": list(identity_fields or []),
            "survivorship": dict(validated_survivorship),
            "implements": impl_names,
        }
        _install_entity_init(cls)
        return cls

    return wrap(_cls) if _cls is not None else wrap


def _snake_type_name(name: str) -> str:
    text = str(name).strip()
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", text)
    text = re.sub(r"[\s\-]+", "_", text)
    text = re.sub(r"[^A-Za-z0-9_]", "", text)
    return re.sub(r"_+", "_", text).strip("_").lower()


def _pluralize_name(name: str) -> str:
    if len(name) > 1 and name.endswith("y") and name[-2] not in "aeiou":
        return name[:-1] + "ies"
    if name.endswith(("s", "x", "z", "ch", "sh")):
        return name + "es"
    return name + "s"


def _default_side_name(type_names: list[str], many: bool) -> str | None:
    """Name a link side from the one type it points at."""
    if len(type_names) != 1:
        return None
    stem = _snake_type_name(type_names[0])
    if not stem or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", stem):
        return None
    word = _pluralize_name(stem) if many else stem
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", word):
        return None
    return word


def relation(
    _cls: type | None = None,
    *,
    type: str | None = None,
    description: str | None = None,
    from_types: list[Any] | None = None,
    to_types: list[Any] | None = None,
    from_: Any = None,
    to: Any = None,
    cardinality: str | None = None,
    max_outgoing: int | None = None,
    max_incoming: int | None = None,
    from_max: int | None = None,
    to_max: int | None = None,
    synonyms: list[str] | None = None,
    from_name: str | None = None,
    to_name: str | None = None,
):
    """Attach a relation type to a class (`@relation` or `@relation(from_=..., to=..., cardinality='N:1')`).

    `from_name` is the side name on the source type (`contract.link.company`).
    `to_name` is the side name on the target type (`company.link.contracts`).
    When a name is omitted and that end has one type, it is the other type's name:
    singular when the cardinality is one (`company`), plural when it is many (`contracts`).
    If two relations would share a side name, compilation fails and names them;
    set `from_name` or `to_name` on one of them.
    """
    resolved_from_max, resolved_to_max = resolve_cardinality(
        cardinality,
        from_max=from_max,
        to_max=to_max,
        max_outgoing=max_outgoing,
        max_incoming=max_incoming,
    )
    resolved_from = _resolve_type_names(from_types) + _resolve_type_names(from_)
    resolved_to = _resolve_type_names(to_types) + _resolve_type_names(to)
    source_side = validate_ident(from_name, what="link") if from_name else None
    target_side = validate_ident(to_name, what="link") if to_name else None

    def wrap(cls):
        cls.__ontolite_relation__ = {
            "type": type,
            "description": description,
            "from_types": list(dict.fromkeys(resolved_from)),
            "to_types": list(dict.fromkeys(resolved_to)),
            "from_max": resolved_from_max,
            "to_max": resolved_to_max,
            "synonyms": list(synonyms or []),
            "from_name": source_side,
            "to_name": target_side,
        }
        return cls

    return wrap(_cls) if _cls is not None else wrap


def _own(cls: type, attr: str) -> dict:
    value = cls.__dict__.get(attr)
    return dict(value) if isinstance(value, dict) else {}


def _description(cls: type, override: str | None) -> str:
    if override:
        return override
    return inspect.getdoc(cls) or ""


def _scalar_kind(hint: Any) -> str | None:
    origin = get_origin(hint)
    if origin is not None and str(origin).endswith("Literal"):
        args = get_args(hint)
        if args:
            if all(isinstance(item, bool) for item in args):
                return "boolean"
            if all(isinstance(item, int) and not isinstance(item, bool) for item in args):
                return "integer"
            if all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in args):
                return "float"
        return "string"
    if origin is dict:
        return "object"
    if isinstance(hint, type):
        if hint is MediaRef:
            return "media_ref"
        if hint is dict:
            return "object"
        if hint is str:
            return "string"
        if hint is bool:
            return "boolean"
        if hint is int:
            return "integer"
        if hint is float:
            return "float"
        if hint in {datetime.date, datetime.datetime, datetime.time, uuid.UUID}:
            return "string"
        if issubclass(hint, enum.Enum):
            if issubclass(hint, int) and not issubclass(hint, bool):
                return "integer"
            return "string"
    return None


def _pydantic_fields(cls: type) -> dict[str, Any] | None:
    """Return Pydantic v2 field map (`__pydantic_fields__` / `model_fields`) without importing pydantic."""
    for attr in ("__pydantic_fields__", "model_fields"):
        own = cls.__dict__.get(attr)
        if isinstance(own, dict):
            return own
    for attr in ("__pydantic_fields__", "model_fields"):
        inherited = getattr(cls, attr, None)
        if isinstance(inherited, dict):
            return inherited
    return None


def _merge_props(first: _Prop | None, second: _Prop | None) -> _Prop | None:
    if first is None:
        return second
    if second is None:
        return first
    merged_constraints = dict(first.constraints)
    merged_constraints.update(second.constraints)
    return _Prop(
        default=second.default if second.default is not _UNSET else first.default,
        default_factory=second.default_factory if second.default_factory is not None else first.default_factory,
        index=first.index or second.index,
        identity=first.identity or second.identity,
        survivorship=second.survivorship if second.survivorship is not None else first.survivorship,
        required=second.required if second.required is not None else first.required,
        description=second.description if second.description is not None else first.description,
        constraints=merged_constraints,
    )


def _hints_of(
    cls: type,
    *,
    model_set: set[type] | None = None,
) -> list[tuple[str, Any, bool, _Prop | None, list[Any]]]:
    """Return `(name, annotation, required, prop_spec, extra_marks)` for fields declared on `cls`."""
    pydantic_fields = _pydantic_fields(cls)
    if pydantic_fields is not None:
        parent_field_names: set[str] = set()
        if model_set:
            for base in cls.__mro__[1:]:
                if base in model_set and "__ontolite_relation__" not in base.__dict__:
                    base_fields = _pydantic_fields(base)
                    if base_fields:
                        parent_field_names.update(base_fields.keys())
        own_ann = own_annotations(cls)
        found: list[tuple[str, Any, bool, _Prop | None, list[Any]]] = []
        for name, info in pydantic_fields.items():
            if name.startswith("_"):
                continue
            if name in parent_field_names and name not in own_ann:
                continue
            extra_marks: list[Any] = []
            if isinstance(info, type) or get_origin(info) is not None:
                annotation = info
                required = True
                extra = None
            else:
                annotation = getattr(info, "annotation", Any)
                required = info.is_required() if hasattr(info, "is_required") else True
                extra = getattr(info, "json_schema_extra", None)
                metadata = getattr(info, "metadata", None)
                if metadata:
                    extra_marks.extend(metadata)
            prop_spec: _Prop | None = None
            if isinstance(extra, dict) and (
                extra.get("index") or extra.get("identity") or extra.get("survivorship") is not None
            ):
                prop_spec = prop(
                    index=bool(extra.get("index")),
                    identity=bool(extra.get("identity")),
                    survivorship=extra.get("survivorship"),
                )
            found.append((name, annotation, required, prop_spec, extra_marks))
        return found
    try:
        hints = get_hints(cls, include_extras=True)
    except Exception as exc:
        raise ValidationError(
            f"could not read annotations on {getattr(cls, '__name__', cls)}",
            code="invalid_schema",
            field="schema",
        ) from exc
    own = own_annotations(cls)
    if not own and hasattr(cls, "__annotations__"):
        own = dict(getattr(cls, "__annotations__", {}))
    dc_fields: dict[str, dataclasses.Field] = {}
    if hasattr(cls, "__dataclass_fields__"):
        for item in dataclasses.fields(cls):
            dc_fields[item.name] = item
    found = []
    for name in own:
        if name not in hints or name.startswith("_"):
            continue
        prop_spec = None
        if name in dc_fields:
            item = dc_fields[name]
            if isinstance(item.default, _Prop):
                prop_spec = item.default
                has_default = prop_spec.default is not _UNSET or prop_spec.default_factory is not None
                required = prop_spec.required if prop_spec.required is not None else (not has_default)
            else:
                missing = item.default is dataclasses.MISSING and item.default_factory is dataclasses.MISSING
                required = missing
                meta = item.metadata
                if meta and (meta.get("index") or meta.get("identity") or meta.get("survivorship") is not None):
                    prop_spec = prop(
                        index=bool(meta.get("index")),
                        identity=bool(meta.get("identity")),
                        survivorship=meta.get("survivorship"),
                    )
        else:
            raw_default = cls.__dict__.get(name, _UNSET)
            if isinstance(raw_default, _Prop):
                prop_spec = raw_default
                has_default = prop_spec.default is not _UNSET or prop_spec.default_factory is not None
                required = prop_spec.required if prop_spec.required is not None else (not has_default)
            else:
                required = raw_default is _UNSET
        found.append((name, hints[name], required, prop_spec, []))
    return found


def _merged_prop(annotation: Any, prop_spec: _Prop | None, extra_marks: list[Any]) -> tuple[Any, list[Any], _Prop | None]:
    inner, marks = unwrap_hint(annotation)
    all_marks = list(marks) + list(extra_marks)
    for mark in all_marks:
        if isinstance(mark, _Prop):
            prop_spec = _merge_props(prop_spec, mark)
    return inner, all_marks, prop_spec


def _field_role(
    field_name: str,
    annotation: Any,
    prop_spec: _Prop | None,
    extra_marks: list[Any],
) -> tuple[str, _Prop | None, str | None, bool]:
    """Classify a model field as `node`, `prop`, or `link`."""
    inner, all_marks, prop_spec = _merged_prop(annotation, prop_spec, extra_marks)
    if field_name in _NODE_FIELDS:
        return "node", prop_spec, None, False
    origin = get_origin(inner)
    many = origin in {list, set, tuple}
    target = inner
    if many:
        args = get_args(inner)
        if args:
            target, _extra = unwrap_hint(args[0])
    link_mark = next((mark for mark in all_marks if isinstance(mark, _Link)), None)
    scalar = None if many else _scalar_kind(inner)
    if scalar is not None or (many and isinstance(target, type) and _scalar_kind(target) is not None):
        return "prop", prop_spec, None, many
    if isinstance(target, type):
        rel = link_mark.rel_type if link_mark is not None else "has_" + field_name
        return "link", prop_spec, normalize_rel_type(rel), many
    return "prop", prop_spec, None, many


def _field_default(cls: type, field_name: str, prop_spec: _Prop | None) -> Any:
    if prop_spec is not None:
        if prop_spec.default_factory is not None:
            return prop_spec.default_factory()
        if prop_spec.default is not _UNSET:
            return prop_spec.default
    raw = cls.__dict__.get(field_name, _UNSET)
    if raw is _UNSET or isinstance(raw, (_Prop, _Link)):
        return _UNSET
    return raw


def _install_entity_init(cls: type) -> None:
    """Give a plain `@entity` class a keyword constructor. Dataclasses and Pydantic keep their own."""
    if "__init__" in cls.__dict__ or hasattr(cls, "__dataclass_fields__") or _pydantic_fields(cls) is not None:
        return
    specs = _hints_of(cls)

    def __init__(self, name: Any = None, **kwargs: Any) -> None:
        if name is not None:
            kwargs.setdefault("name", name)
        known = set(_NODE_FIELDS)
        roles: dict[str, tuple[str, _Prop | None, str | None, bool]] = {}
        for field_name, annotation, _required, prop_spec, extra_marks in specs:
            known.add(field_name)
            roles[field_name] = _field_role(field_name, annotation, prop_spec, extra_marks)
        unknown = sorted(set(kwargs) - known)
        if unknown:
            raise ValidationError(
                f"unknown field {unknown[0]!r} on {cls.__name__}",
                code="unknown_key",
                field=unknown[0],
            )
        for node in _NODE_FIELDS:
            if node in kwargs:
                setattr(self, node, kwargs[node])
        for field_name, annotation, _required, prop_spec, extra_marks in specs:
            if field_name in _NODE_FIELDS:
                continue
            role, merged, _rel, _many = roles[field_name]
            if field_name in kwargs:
                setattr(self, field_name, kwargs[field_name])
                continue
            default = _field_default(cls, field_name, merged)
            if default is not _UNSET:
                setattr(self, field_name, default)
                continue
            if role == "link" or is_optional(annotation):
                setattr(self, field_name, None)
                continue
            raise ValidationError(
                f"{cls.__name__} requires {field_name}",
                code="missing_field",
                field=field_name,
            )

    cls.__init__ = __init__


def read_entity_object(obj: Any) -> dict[str, Any]:
    """Read type, node columns, props, and link fields from a model instance."""
    cls = type(obj)
    if callable(getattr(obj, "model_dump", None)):
        raw_values = dict(obj.model_dump())
    elif hasattr(cls, "__dataclass_fields__"):
        raw_values = {item.name: getattr(obj, item.name) for item in dataclasses.fields(obj)}
    else:
        raw_values = {key: value for key, value in getattr(obj, "__dict__", {}).items() if not str(key).startswith("_")}
    specs = _hints_of(cls)
    node: dict[str, Any] = {}
    props: dict[str, Any] = {}
    links: list[tuple[str, list[Any]]] = []
    identity: list[str] = []
    opts = _own(cls, "__ontolite_entity__")
    identity.extend(str(item) for item in (opts.get("identity_fields") or []))
    seen: set[str] = set()
    for field_name, annotation, _required, prop_spec, extra_marks in specs:
        seen.add(field_name)
        role, merged, rel_type, many = _field_role(field_name, annotation, prop_spec, extra_marks)
        if merged is not None and merged.identity and field_name not in identity:
            identity.append(field_name)
        if field_name in raw_values:
            value = raw_values[field_name]
        elif hasattr(obj, field_name):
            value = getattr(obj, field_name)
        else:
            value = _field_default(cls, field_name, merged)
        if value is _UNSET or isinstance(value, (_Prop, _Link)):
            continue
        if role == "node":
            node[field_name] = value
        elif role == "link":
            if value is None:
                continue
            items = list(value) if many or isinstance(value, (list, tuple, set)) else [value]
            items = [item for item in items if item is not None]
            if items and rel_type is not None:
                links.append((rel_type, items))
        else:
            props[field_name] = value.to_dict() if isinstance(value, MediaRef) else value
    for key, value in raw_values.items():
        if key in seen or str(key).startswith("_") or isinstance(value, (_Prop, _Link)):
            continue
        if key in _NODE_FIELDS:
            node.setdefault(key, value)
        else:
            props.setdefault(key, value.to_dict() if isinstance(value, MediaRef) else value)
    name = node.get("name")
    if not name:
        for field_name in identity:
            candidate = props.get(field_name)
            if candidate is None:
                candidate = node.get(field_name)
            if candidate not in (None, ""):
                name = str(candidate)
                break
    if not name:
        raise ValidationError(
            f"{cls.__name__} needs a name or an identity field",
            code="missing_field",
            field="name",
        )
    type_label = _type_name(cls) if _own(cls, "__ontolite_entity__") or _own(cls, "__ontolite_interface__") else cls.__name__
    return {
        "type": type_label,
        "name": str(name),
        "id": node.get("id"),
        "domain": node.get("domain"),
        "aliases": list(node.get("aliases") or []),
        "external_ids": dict(node.get("external_ids") or {}),
        "source_times": dict(node.get("source_times") or {}),
        "props": props,
        "links": links,
    }


def _type_name(cls: type) -> str:
    options = _own(cls, "__ontolite_entity__")
    return options.get("name") or cls.__name__


def _interface_name(cls: type) -> str:
    options = _own(cls, "__ontolite_interface__")
    return options.get("name") or cls.__name__


def _is_interface(cls: type) -> bool:
    return "__ontolite_interface__" in cls.__dict__


def _python_parent(cls: type, models: set[type]) -> str | None:
    for base in cls.__mro__[1:]:
        if base in models and "__ontolite_relation__" not in base.__dict__ and not _is_interface(base):
            return _type_name(base)
    return None


def _python_interfaces(cls: type, models: set[type]) -> list[str]:
    found: list[str] = []
    for base in cls.__mro__[1:]:
        if _is_interface(base):
            name = _interface_name(base)
            if name not in found:
                found.append(name)
    return found


def _extract_field_specs(
    model: type,
    *,
    model_set: set[type],
    type_name: str,
    allow_links: bool,
    names: set[str],
    add_entity: Any,
    add_relation: Any,
    initial_index: list[str],
    initial_survivorship: dict[str, Any],
    initial_identity: list[str] | None = None,
) -> tuple[dict[str, str], list[str], list[str], dict[str, Any], list[str], dict[str, dict[str, Any]]]:
    props: dict[str, str] = {}
    required: list[str] = []
    index: list[str] = list(initial_index)
    survivorship: dict[str, Any] = dict(initial_survivorship)
    identity_fields: list[str] = list(initial_identity or [])
    constraints: dict[str, dict[str, Any]] = {}
    for field_name, annotation, is_required, prop_spec, extra_marks in _hints_of(model, model_set=model_set):
        if field_name in _NODE_FIELDS:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field_name):
            raise ValidationError(
                f"{field_name} is not a property name",
                code="invalid_schema",
                field=field_name,
            )
        inner, marks = unwrap_hint(annotation)
        all_marks = list(marks) + list(extra_marks)
        for mark in all_marks:
            if isinstance(mark, _Prop):
                prop_spec = _merge_props(prop_spec, mark)
        if prop_spec is not None:
            if prop_spec.required is not None:
                is_required = prop_spec.required
            elif prop_spec.default is not _UNSET or prop_spec.default_factory is not None:
                is_required = False
        wants_identity = bool(prop_spec and prop_spec.identity)
        wants_index = any(isinstance(mark, _Index) for mark in all_marks) or bool(prop_spec and prop_spec.index) or wants_identity
        link_mark = next((mark for mark in all_marks if isinstance(mark, _Link)), None)
        if prop_spec is not None and prop_spec.survivorship is not None:
            survivorship[field_name] = prop_spec.survivorship
        if prop_spec is not None and prop_spec.constraints:
            constraints[field_name] = dict(prop_spec.constraints)
        origin = get_origin(inner)
        many = origin in {list, set, tuple}
        inner_args = get_args(inner) if many else ()
        if many and not inner_args:
            raise ValidationError(
                f"{field_name} must specify an element type",
                code="unsupported_property",
                field=field_name,
            )
        target = inner_args[0] if many else inner
        if many:
            target, extra = unwrap_hint(target)
            wants_index = wants_index or any(isinstance(mark, _Index) for mark in extra)
        kind = None if many else _scalar_kind(inner)
        if kind is not None:
            props[field_name] = kind
            if is_required and not is_optional(annotation):
                required.append(field_name)
            if wants_index:
                index.append(field_name)
            if wants_identity:
                identity_fields.append(field_name)
            continue
        if many and _scalar_kind(target) is not None:
            rule = survivorship.get(field_name)
            is_union_list = rule == "union" or (isinstance(rule, dict) and rule.get("strategy") == "union")
            if prop_spec is not None and is_union_list:
                if wants_identity:
                    raise ValidationError(
                        f"{field_name} is a list property and cannot be an identity field",
                        code="invalid_schema",
                        field=field_name,
                    )
                if wants_index:
                    raise ValidationError(
                        f"{field_name} is a list property and cannot be indexed",
                        code="invalid_schema",
                        field=field_name,
                    )
                props[field_name] = "list"
                if is_required and not is_optional(annotation):
                    required.append(field_name)
                continue
            raise ValidationError(
                f"{field_name} is a list of scalars, which is not a property type",
                code="unsupported_property",
                field=field_name,
            )
        if not allow_links or not isinstance(target, type):
            raise ValidationError(
                f"{field_name} is not a property or a link",
                code="unsupported_property",
                field=field_name,
            )
        target_name = _interface_name(target) if _is_interface(target) else _type_name(target)
        validate_ident(target_name, what="type")
        if not _is_interface(target) and target_name not in names and target not in model_set:
            add_entity({"name": target_name, "description": "", "props": {}, "required": [], "index": []})
        if link_mark is not None and link_mark.explicit:
            from_max = link_mark.max_count
        elif many:
            from_max = None
        else:
            from_max = 1
        rel_type = link_mark.rel_type if link_mark is not None else "has_" + field_name
        add_relation(
            {
                "type": rel_type,
                "description": "",
                "from_types": [type_name],
                "to_types": [target_name],
                "from_max": from_max,
                "to_max": None,
                "synonyms": [],
                "from_name": link_mark.from_name if link_mark is not None else None,
                "to_name": link_mark.to_name if link_mark is not None else None,
            }
        )
    return props, required, index, survivorship, identity_fields, constraints


def _compile_models(models: list[type]) -> tuple[list[dict], list[dict], list[dict]]:
    if not isinstance(models, (list, tuple)):
        raise ValidationError("from_models expects a list of classes", code="invalid_schema", field="schema")
    model_set = set(models)
    entities: list[dict] = []
    relations: dict[str, dict] = {}
    interfaces: dict[str, dict] = {}
    names: set[str] = set()

    def add_entity(spec: dict) -> None:
        validate_ident(spec["name"], what="type")
        for index, existing in enumerate(entities):
            if existing["name"] != spec["name"]:
                continue
            if "aliases" in spec and "aliases" not in existing:
                entities[index] = spec
            return
        names.add(spec["name"])
        entities.append(spec)

    def add_relation(spec: dict) -> None:
        spec["type"] = normalize_rel_type(spec["type"])
        previous = relations.get(spec["type"])
        if previous is not None and previous != spec:
            raise ValidationError(
                f"relation {spec['type']} is declared twice",
                code="invalid_schema",
                field="type",
            )
        relations[spec["type"]] = spec

    # Pass 1: compile @interface models first (including any @interface base classes not explicitly passed).
    iface_classes: list[type] = []
    seen_ifaces: set[type] = set()
    for model in models:
        if not isinstance(model, type):
            raise ValidationError("from_models expects classes", code="invalid_schema", field="schema")
        for base in reversed(model.__mro__):
            if _is_interface(base) and base not in seen_ifaces:
                seen_ifaces.add(base)
                iface_classes.append(base)

    for iface_cls in iface_classes:
        opts = _own(iface_cls, "__ontolite_interface__")
        iface_name = _interface_name(iface_cls)
        validate_ident(iface_name, what="interface")
        props, required, index, survivorship, _, _ = _extract_field_specs(
            iface_cls,
            model_set=model_set,
            type_name=iface_name,
            allow_links=False,
            names=names,
            add_entity=add_entity,
            add_relation=add_relation,
            initial_index=list(opts.get("index") or []),
            initial_survivorship=dict(opts.get("survivorship") or {}),
        )
        extends = list(opts.get("extends") or [])
        for base_iface in _python_interfaces(iface_cls, model_set):
            if base_iface != iface_name and base_iface not in extends:
                extends.append(base_iface)
        for field_name in index:
            validate_ident(field_name, what="field")
            if field_name not in props:
                raise ValidationError(
                    f"{field_name} is not a property of interface {iface_name}",
                    code="invalid_schema",
                    field=field_name,
                )
        interfaces[iface_name] = {
            "name": iface_name,
            "description": _description(iface_cls, opts.get("description")),
            "props": props,
            "required": required,
            "index": list(dict.fromkeys(index)),
            "survivorship": validate_survivorship(survivorship),
            "extends": extends,
        }

    # Pass 2: compile @relation and @entity models.
    for model in models:
        if _is_interface(model):
            continue
        rel = _own(model, "__ontolite_relation__")
        if rel:
            hints = _hints_of(model)
            if hints:
                raise ValidationError(
                    f"{model.__name__} is a relation type and does not declare properties",
                    code="unsupported_property",
                    field=model.__name__,
                )
            rel_type = rel.get("type") or model.__name__
            if not rel.get("from_types") or not rel.get("to_types"):
                raise ValidationError(
                    f"{model.__name__} needs from_types and to_types",
                    code="invalid_schema",
                    field=model.__name__,
                )
            add_relation(
                {
                    "type": rel_type,
                    "description": _description(model, rel.get("description")),
                    "from_types": list(rel["from_types"]),
                    "to_types": list(rel["to_types"]),
                    "from_max": rel.get("from_max"),
                    "to_max": rel.get("to_max"),
                    "synonyms": list(rel.get("synonyms") or []),
                    "from_name": rel.get("from_name"),
                    "to_name": rel.get("to_name"),
                }
            )
            continue
        options = _own(model, "__ontolite_entity__")
        type_name = _type_name(model)
        implements: list[str] = list(options.get("implements") or [])
        for base_iface in _python_interfaces(model, model_set):
            if base_iface not in implements:
                implements.append(base_iface)
        props, required, index, survivorship, identity_fields, constraints = _extract_field_specs(
            model,
            model_set=model_set,
            type_name=type_name,
            allow_links=True,
            names=names,
            add_entity=add_entity,
            add_relation=add_relation,
            initial_index=list(options.get("index") or []),
            initial_survivorship=dict(options.get("survivorship") or {}),
            initial_identity=list(options.get("identity_fields") or []),
        )
        # Inherit interface properties, indexes, and survivorship transitively across `extends`.
        inherited_props: dict[str, str] = {}
        inherited_req: list[str] = []
        inherited_idx: list[str] = []
        inherited_surv: dict[str, Any] = {}
        seen_if: set[str] = set()

        def _collect_iface(if_name: str) -> None:
            if if_name in seen_if:
                return
            seen_if.add(if_name)
            spec = interfaces.get(if_name)
            if spec is None:
                return
            for parent_if in spec.get("extends") or []:
                _collect_iface(parent_if)
            inherited_props.update(spec["props"])
            inherited_req.extend(spec["required"])
            inherited_idx.extend(spec["index"])
            inherited_surv.update(spec["survivorship"])

        for iface_name in implements:
            _collect_iface(iface_name)
        inherited_props.update(props)
        props = inherited_props
        required = list(dict.fromkeys(inherited_req + required))
        identity_fields = list(dict.fromkeys(identity_fields))
        index = list(dict.fromkeys(inherited_idx + index + identity_fields))
        inherited_surv.update(survivorship)
        survivorship = inherited_surv

        parent = options.get("parent") or _python_parent(model, model_set)
        if parent:
            validate_ident(parent, what="parent")
        for field_name in identity_fields:
            validate_ident(field_name, what="field")
            if field_name not in props:
                raise ValidationError(
                    f"identity field {field_name} is not a property of {type_name}",
                    code="invalid_schema",
                    field=field_name,
                )
            if props.get(field_name) == "list":
                raise ValidationError(
                    f"{field_name} is a list property and cannot be an identity field",
                    code="invalid_schema",
                    field=field_name,
                )
        for field_name in index:
            validate_ident(field_name, what="field")
            if field_name not in props:
                raise ValidationError(
                    f"{field_name} is not a property of {type_name}",
                    code="invalid_schema",
                    field=field_name,
                )
        add_entity(
            {
                "name": type_name,
                "description": _description(model, options.get("description")),
                "aliases": list(options.get("aliases") or []),
                "synonyms": list(options.get("synonyms") or []),
                "props": props,
                "required": required,
                "index": list(dict.fromkeys(index)),
                "identity_fields": identity_fields,
                "parent": parent,
                "survivorship": validate_survivorship(survivorship),
                "implements": implements,
                "constraints": validate_constraints(constraints),
            }
        )
    for spec in relations.values():
        from_types = [str(item) for item in spec.get("from_types") or []]
        to_types = [str(item) for item in spec.get("to_types") or []]
        self_link = len(from_types) == 1 and from_types == to_types
        if not spec.get("from_name") and not self_link:
            guessed = _default_side_name(to_types, spec.get("from_max") != 1)
            if guessed:
                spec["from_name"] = guessed
        if not spec.get("to_name") and not self_link:
            guessed = _default_side_name(from_types, spec.get("to_max") != 1)
            if guessed:
                spec["to_name"] = guessed
    buckets: dict[tuple[str, str], list[str]] = {}
    for spec in relations.values():
        for owners, side in (
            (spec.get("from_types") or [], spec.get("from_name")),
            (spec.get("to_types") or [], spec.get("to_name")),
        ):
            if not side:
                continue
            for owner in owners:
                slot = buckets.setdefault((str(owner), str(side)), [])
                if spec["type"] not in slot:
                    slot.append(spec["type"])
    clashes: list[str] = []
    for (owner, side), rels in buckets.items():
        if len(rels) <= 1:
            continue
        clashes.append(f"{owner}.{side} ({', '.join(sorted(rels))})")
    if clashes:
        shared = "; ".join(sorted(clashes))
        raise ValidationError(
            f"these link names are shared by more than one relation: {shared}. "
            "Set from_name or to_name on one of them so each link has its own name.",
            code="duplicate_link_name",
            field="from_name",
        )
    return entities, list(relations.values()), list(interfaces.values())


def entity_type_row(spec: dict) -> tuple:
    name = spec["name"]
    validate_ident(name, what="type")
    parent = spec.get("parent")
    if parent:
        validate_ident(parent, what="parent")
    for field_name in spec.get("index") or []:
        validate_ident(field_name, what="field")
    survivorship = validate_survivorship(spec.get("survivorship"))
    return (
        name,
        spec.get("description") or "",
        dumps(list(spec.get("aliases") or [])),
        dumps(list(spec.get("synonyms") or [])),
        dumps(dict(spec.get("props") or {})),
        dumps(list(spec.get("required") or [])),
        dumps(list(spec.get("definitions") or [])),
        parent,
        dumps(list(spec.get("index") or [])),
        dumps(survivorship),
    )


_IDENTITY_KEY_EXACT = frozenset({"code", "key", "email", "sku", "tax_id", "ssn", "ein", "isbn", "uuid"})
_IDENTITY_KEY_SUFFIXES = ("_id", "_code", "_key", "_number", "_sku")


def _infer_value_kind(values: list[Any]) -> str:
    kinds: set[str] = set()
    for val in values:
        if val is None:
            continue
        if isinstance(val, bool):
            kinds.add("boolean")
        elif isinstance(val, int):
            kinds.add("integer")
        elif isinstance(val, float):
            kinds.add("float")
        elif isinstance(val, list):
            kinds.add("list")
        else:
            kinds.add("string")
    if not kinds:
        return "string"
    if kinds == {"integer", "float"}:
        return "float"
    if len(kinds) == 1:
        return next(iter(kinds))
    return "string"


def _looks_like_identity_key(field_name: str) -> bool:
    low = field_name.lower()
    return low in _IDENTITY_KEY_EXACT or any(low.endswith(suf) for suf in _IDENTITY_KEY_SUFFIXES)


def classify_schema_patch(catalog: Catalog, proposal: SchemaPatchProposal) -> str:
    """Classify a `SchemaPatchProposal` as `'noop'`, `'weakening'`, or `'strengthening'` against `catalog`."""
    if proposal.is_empty:
        return "noop"
    if proposal.remove_fields or proposal.remove_entities or proposal.remove_relations:
        return "strengthening"

    for iface in proposal.interfaces:
        existing_if = catalog.interfaces.get(str(iface.get("name") or ""))
        if existing_if is None:
            continue
        for req in iface.get("required") or []:
            if req not in existing_if.required:
                return "strengthening"
        for field_name, kind in (iface.get("props") or {}).items():
            if field_name in existing_if.props and existing_if.props[field_name] != kind:
                return "strengthening"

    for spec in proposal.entities:
        existing = catalog.entity_types.get(str(spec.get("name") or ""))
        if existing is None:
            continue
        for req in spec.get("required") or []:
            if req not in existing.required:
                return "strengthening"
        for field_name, kind in (spec.get("props") or {}).items():
            if field_name in existing.props and existing.props[field_name] != kind:
                return "strengthening"
        for field_name, rule in (spec.get("constraints") or {}).items():
            if not isinstance(rule, dict) or not rule:
                continue
            prev = existing.constraints.get(field_name)
            if prev is None:
                return "strengthening"
            if "enum" in rule:
                prev_enum = set(prev.get("enum") or [])
                if not prev_enum or not set(rule["enum"]).issuperset(prev_enum):
                    return "strengthening"
            if "min" in rule and (prev.get("min") is None or rule["min"] > prev["min"]):
                return "strengthening"
            if "max" in rule and (prev.get("max") is None or rule["max"] < prev["max"]):
                return "strengthening"
            if "pattern" in rule and prev.get("pattern") != rule["pattern"]:
                return "strengthening"

    for rel in proposal.relations:
        rel_type = normalize_rel_type(rel.get("type") or rel.get("name") or "")
        existing_rel = catalog.relation_types.get(rel_type)
        if existing_rel is None:
            continue
        new_from_max, new_to_max = resolve_cardinality(
            rel.get("cardinality") if rel.get("from_max") is None and rel.get("to_max") is None else None,
            from_max=rel.get("from_max"),
            to_max=rel.get("to_max"),
            max_outgoing=rel.get("max_outgoing"),
            max_incoming=rel.get("max_incoming"),
        )
        if new_from_max is not None and (existing_rel.from_max is None or new_from_max < existing_rel.from_max):
            return "strengthening"
        if new_to_max is not None and (existing_rel.to_max is None or new_to_max < existing_rel.to_max):
            return "strengthening"

    return "weakening"


def _deterministic_schema_proposal(
    kb: Any,
    *,
    min_nodes: int = 3,
    min_field_ratio: float = 0.5,
    enum_max_values: int = 8,
    infer_enums: bool = True,
    infer_relations: bool = True,
) -> SchemaPatchProposal:
    catalog = kb.catalog
    rows = kb.db.fetchall(
        """
        SELECT id, type, props FROM ol_entity
        WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
        ORDER BY id
        """,
        (kb.namespace,),
    )
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_type[str(row["type"])].append(loads(row["props"], {}))

    entities_patch: list[dict[str, Any]] = []
    reasons: list[str] = []
    min_n = max(1, int(min_nodes))

    for type_name in sorted(by_type):
        docs = by_type[type_name]
        count = len(docs)
        if count < min_n:
            continue
        try:
            validate_ident(type_name, what="type")
        except ValidationError:
            continue
        field_values: dict[str, list[Any]] = defaultdict(list)
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            for key, val in doc.items():
                if val is None or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)):
                    continue
                field_values[str(key)].append(val)

        threshold = max(min_n, int(math.ceil(count * float(min_field_ratio))))
        resolved_type = catalog.resolve_type(type_name)

        if resolved_type is None:
            inferred_props: dict[str, str] = {}
            inferred_id_fields: list[str] = []
            inferred_index: list[str] = []
            inferred_constraints: dict[str, dict[str, Any]] = {}
            for field_name in sorted(field_values):
                vals = field_values[field_name]
                if len(vals) < threshold:
                    continue
                kind = _infer_value_kind(vals)
                inferred_props[field_name] = kind
                if (
                    kind in {"string", "integer"}
                    and len(vals) == count
                    and len(set(vals)) == count
                    and _looks_like_identity_key(field_name)
                ):
                    inferred_id_fields.append(field_name)
                    inferred_index.append(field_name)
                elif (
                    infer_enums
                    and kind == "string"
                    and len(vals) >= min_n
                ):
                    distinct = sorted(set(str(v) for v in vals))
                    if 2 <= len(distinct) <= int(enum_max_values) and len(distinct) <= max(2, count // 2):
                        inferred_constraints[field_name] = {"enum": distinct}
            entry: dict[str, Any] = {
                "name": type_name,
                "props": inferred_props,
            }
            if inferred_index:
                entry["index"] = inferred_index
            if inferred_id_fields:
                entry["identity_fields"] = inferred_id_fields
            if inferred_constraints:
                entry["constraints"] = inferred_constraints
            entities_patch.append(entry)
            reasons.append(
                f"Uncataloged entity type {type_name} observed on {count} active entities"
                + (f" (identity_fields={inferred_id_fields})" if inferred_id_fields else "")
            )
        else:
            existing_spec = catalog.entity_types[resolved_type]
            known_props = catalog.prop_types(resolved_type)
            new_props: dict[str, str] = {}
            for field_name in sorted(field_values):
                if field_name in known_props:
                    continue
                vals = field_values[field_name]
                if len(vals) >= threshold:
                    new_props[field_name] = _infer_value_kind(vals)
            if new_props:
                entities_patch.append({"name": existing_spec.name, "props": new_props})
                reasons.append(
                    f"Recurring uncataloged fields {sorted(new_props)} observed on {existing_spec.name} ({count} entities)"
                )

    relations_patch: list[dict[str, Any]] = []
    if infer_relations:
        rel_rows = kb.db.fetchall(
            """
            SELECT r.type AS rel_type, r.from_id, r.to_id, fe.type AS from_type, te.type AS to_type
            FROM ol_relation r
            JOIN ol_entity fe ON fe.namespace = r.namespace AND fe.id = r.from_id
            JOIN ol_entity te ON te.namespace = r.namespace AND te.id = r.to_id
            WHERE r.namespace = ? AND r.is_current = 1
              AND fe.archived_at IS NULL AND fe.merged_into IS NULL
              AND te.archived_at IS NULL AND te.merged_into IS NULL
            """,
            (kb.namespace,),
        )
        by_rel: dict[str, list[Any]] = defaultdict(list)
        for r in rel_rows:
            by_rel[str(r["rel_type"])].append(r)
        for rel_type in sorted(by_rel):
            if rel_type in catalog.relation_types:
                continue
            items = by_rel[rel_type]
            if len(items) < min_n:
                continue
            from_types = sorted({str(item["from_type"]) for item in items})
            to_types = sorted({str(item["to_type"]) for item in items})
            out_max = max(Counter(item["from_id"] for item in items).values())
            in_max = max(Counter(item["to_id"] for item in items).values())
            relations_patch.append(
                {
                    "type": rel_type,
                    "from_types": from_types,
                    "to_types": to_types,
                    "cardinality": "many_to_many",
                }
            )
            reasons.append(
                f"Uncataloged relation {rel_type} observed on {len(items)} active links "
                f"({from_types} -> {to_types}; max_out={out_max}, max_in={in_max})"
            )

    proposal = SchemaPatchProposal(
        entities=entities_patch,
        relations=relations_patch,
        reasons=reasons,
        tier_used="deterministic",
        model=None,
    )
    proposal.classification = classify_schema_patch(catalog, proposal)
    return proposal


def propose_schema_patch(
    kb: Any,
    *,
    min_nodes: int = 3,
    min_field_ratio: float = 0.5,
    enum_max_values: int = 8,
    infer_enums: bool = True,
    infer_relations: bool = True,
    instruction: str | None = None,
    use_llm: bool = False,
    llm: Any = None,
) -> SchemaPatchProposal:
    """Propose a reviewable `SchemaPatchProposal` from graph data (Tier 0 deterministic) and optional LLM guidance.

    Never mutates the database. Pass the returned proposal to `kb.schema.apply_proposal(proposal, dry_run=...)`.
    """
    det = _deterministic_schema_proposal(
        kb,
        min_nodes=min_nodes,
        min_field_ratio=min_field_ratio,
        enum_max_values=enum_max_values,
        infer_enums=infer_enums,
        infer_relations=infer_relations,
    )
    if not use_llm and not instruction:
        return det

    client = llm if llm is not None else getattr(kb, "llm", None)
    if client is None:
        raise ValidationError(
            "propose_patch with use_llm=True or instruction requires an llm client",
            code="missing_llm",
            field="llm",
        )

    output_schema = {
        "type": "object",
        "properties": {
            "interfaces": {"type": "array"},
            "entities": {"type": "array"},
            "relations": {"type": "array"},
            "remove_fields": {"type": "array"},
            "remove_relations": {"type": "array"},
            "remove_entities": {"type": "array"},
            "reasons": {"type": "array"},
        },
    }
    system = (
        "You are an ontology architect proposing minimal, safe JSON schema patches for an OntoLite knowledge base. "
        "Return a JSON object with keys: interfaces, entities, relations, remove_fields, remove_relations, "
        "remove_entities, and reasons. Use valid Python-style identifiers for type/field names and UPPER_SNAKE_CASE for relations."
    )
    user = json.dumps(
        {
            "current_schema": catalog_to_schema(kb.catalog).to_json_schema(),
            "deterministic_observations": {
                "entities": det.entities,
                "relations": det.relations,
                "reasons": det.reasons,
            },
            "instruction": instruction or "Refine the observed ontology types, hierarchies, constraints, and relations.",
        },
        sort_keys=True,
    )
    raw = client.generate(system=system, user=user, output=output_schema)
    if not isinstance(raw, dict):
        raise ValidationError("LLM schema proposal must return a JSON object", code="invalid_schema", field="proposal")

    interfaces: list[dict[str, Any]] = []
    for item in raw.get("interfaces") or []:
        if isinstance(item, dict) and item.get("name"):
            validate_ident(str(item["name"]), what="interface")
            interfaces.append(dict(item))

    entities: list[dict[str, Any]] = []
    for item in raw.get("entities") or []:
        if isinstance(item, dict) and item.get("name"):
            validate_ident(str(item["name"]), what="type")
            clean_item = dict(item)
            if "constraints" in clean_item and clean_item["constraints"] is not None:
                clean_item["constraints"] = validate_constraints(clean_item["constraints"])
            if "survivorship" in clean_item and clean_item["survivorship"] is not None:
                clean_item["survivorship"] = validate_survivorship(clean_item["survivorship"])
            entities.append(clean_item)

    relations: list[dict[str, Any]] = []
    for item in raw.get("relations") or []:
        if isinstance(item, dict) and (item.get("type") or item.get("name")):
            clean_rel = dict(item)
            clean_rel["type"] = normalize_rel_type(str(clean_rel.get("type") or clean_rel.get("name")))
            relations.append(clean_rel)

    remove_fields: list[tuple[str, str]] = []
    for item in raw.get("remove_fields") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            remove_fields.append((validate_ident(str(item[0]), what="type"), validate_ident(str(item[1]), what="field")))
        elif isinstance(item, dict) and item.get("entity") and item.get("field"):
            remove_fields.append(
                (validate_ident(str(item["entity"]), what="type"), validate_ident(str(item["field"]), what="field"))
            )

    remove_relations = [normalize_rel_type(str(r)) for r in (raw.get("remove_relations") or []) if r]
    remove_entities = [validate_ident(str(e), what="type") for e in (raw.get("remove_entities") or []) if e]
    reasons = [str(r) for r in (raw.get("reasons") or []) if r] or list(det.reasons)

    proposal = SchemaPatchProposal(
        entities=entities,
        relations=relations,
        interfaces=interfaces,
        remove_fields=remove_fields,
        remove_relations=remove_relations,
        remove_entities=remove_entities,
        reasons=reasons,
        tier_used="llm",
        model=model_name(client),
    )
    proposal.classification = classify_schema_patch(kb.catalog, proposal)
    return proposal
