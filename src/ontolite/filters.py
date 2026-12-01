"""Property filters. Keys are identifiers; values are bound parameters."""

from __future__ import annotations

from typing import Any

from .models import ValidationError, validate_ident

_OPS = {">=", ">", "<=", "<", "!=", "in", "nin", "exists", "prefix", "contains"}


def _prefix(value: str) -> str:
    escaped = str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def compile_where(
    where: dict | None,
    *,
    column: str = "props",
    types: dict[str, str] | None = None,
) -> tuple[str, list[Any]]:
    if not where:
        return "", []
    if not isinstance(where, dict):
        raise ValidationError("where must be an object", code="invalid_where", field="where")
    clauses: list[str] = []
    params: list[Any] = []
    for key, expected in where.items():
        ident = validate_ident(str(key), what="field")
        expr = f"json_extract({column}, '$.{ident}')"
        if isinstance(expected, dict):
            if not expected:
                raise ValidationError(
                    f"operator object for {ident} cannot be empty",
                    code="invalid_where",
                    field=ident,
                )
            for op, value in expected.items():
                if op not in _OPS:
                    raise ValidationError(f"unknown operator {op!r}", code="unknown_operator", field=ident)
                if op == "in":
                    values = _members(value, ident, op)
                    if not values:
                        clauses.append("0")
                        continue
                    marks = ", ".join("?" for _ in values)
                    clauses.append(f"{expr} IN ({marks})")
                    params.extend(values)
                elif op == "nin":
                    values = _members(value, ident, op)
                    if not values:
                        continue
                    marks = ", ".join("?" for _ in values)
                    clauses.append(f"({expr} IS NULL OR {expr} NOT IN ({marks}))")
                    params.extend(values)
                elif op == "exists":
                    if value:
                        clauses.append(f"json_type({column}, '$.{ident}') IS NOT NULL")
                    else:
                        clauses.append(f"json_type({column}, '$.{ident}') IS NULL")
                elif op == "prefix":
                    clauses.append(f"{expr} LIKE ? ESCAPE '\\'")
                    params.append(_prefix(value))
                elif op == "contains":
                    clauses.append(
                        f"(json_type({column}, '$.{ident}') = 'array' "
                        f"AND EXISTS (SELECT 1 FROM json_each({column}, '$.{ident}') WHERE value = ?))"
                    )
                    params.append(value)
                elif op == "!=":
                    clauses.append(f"({expr} IS NULL OR {expr} != ?)")
                    params.append(value)
                else:
                    kind = (types or {}).get(ident)
                    if kind == "string" or isinstance(value, str):
                        clauses.append(f"{expr} {op} ?")
                    else:
                        clauses.append(f"CAST({expr} AS REAL) {op} ?")
                    params.append(value)
        else:
            clauses.append(f"{expr} = ?")
            params.append(expected)
    return " AND ".join(clauses), params


def props_match(props: dict, where: dict | None) -> bool:
    if not where:
        return True
    for key, expected in where.items():
        validate_ident(str(key), what="field")
        value = props.get(key)
        present = key in props and value is not None
        if isinstance(expected, dict):
            if not expected:
                raise ValidationError(
                    f"operator object for {key} cannot be empty",
                    code="invalid_where",
                    field=str(key),
                )
            for op, target in expected.items():
                if op == "exists":
                    if bool(target) != present:
                        return False
                elif op == "in":
                    if value not in _members(target, str(key), op):
                        return False
                elif op == "nin":
                    if value in _members(target, str(key), op):
                        return False
                elif op == "prefix":
                    if not isinstance(value, str) or not value.startswith(str(target)):
                        return False
                elif op == "contains":
                    if not isinstance(value, list) or target not in value:
                        return False
                elif op == "!=":
                    if value == target:
                        return False
                elif op in {">=", ">", "<=", "<"}:
                    if value is None:
                        return False
                    if op == ">=" and not value >= target:
                        return False
                    if op == ">" and not value > target:
                        return False
                    if op == "<=" and not value <= target:
                        return False
                    if op == "<" and not value < target:
                        return False
                else:
                    raise ValidationError(f"unknown operator {op!r}", code="unknown_operator", field=str(key))
        elif value != expected:
            return False
    return True


_OPS_FOR = {
    "string": {"!=", "in", "nin", "exists", "prefix", ">=", ">", "<=", "<"},
    "integer": {"!=", "in", "nin", "exists", ">=", ">", "<=", "<"},
    "float": {"!=", "in", "nin", "exists", ">=", ">", "<=", "<"},
    "number": {"!=", "in", "nin", "exists", ">=", ">", "<=", "<"},
    "boolean": {"!=", "exists"},
}


def _members(value: Any, ident: str, op: str) -> list:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValidationError(f"{op} expects a list", code="invalid_where", field=ident)
    return list(value)


def _value_ok(kind: str, value: Any) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind in {"float", "number"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    return False


def check_where(where: dict | None, prop_types: dict[str, str]) -> None:
    """Reject a where clause that names a field the type did not declare."""
    if not where:
        return
    if not isinstance(where, dict):
        raise ValidationError("where must be an object", code="invalid_where", field="where")
    for key, expected in where.items():
        ident = validate_ident(str(key), what="field")
        kind = prop_types.get(ident)
        if kind not in _OPS_FOR:
            raise ValidationError(f"unknown property {ident}", code="unknown_property", field=ident)
        if not isinstance(expected, dict):
            if expected is not None and not _value_ok(kind, expected):
                raise ValidationError(f"{ident} must be {kind}", code="property_type_mismatch", field=ident)
            continue
        if not expected:
            raise ValidationError(
                f"operator object for {ident} cannot be empty",
                code="invalid_where",
                field=ident,
            )
        for op, value in expected.items():
            if op not in _OPS:
                raise ValidationError(f"unknown operator {op!r}", code="unknown_operator", field=ident)
            if op not in _OPS_FOR[kind]:
                raise ValidationError(
                    f"{op} is not valid for {kind} {ident}",
                    code="invalid_operator",
                    field=ident,
                )
            if op == "exists":
                if not isinstance(value, bool):
                    raise ValidationError(
                        f"exists on {ident} must be true or false",
                        code="invalid_where",
                        field=ident,
                    )
            elif op == "prefix":
                if not isinstance(value, str):
                    raise ValidationError(
                        f"prefix on {ident} must be a string",
                        code="property_type_mismatch",
                        field=ident,
                    )
            elif op in {"in", "nin"}:
                values = _members(value, ident, op)
                if any(not _value_ok(kind, item) for item in values):
                    raise ValidationError(f"{ident} must be {kind}", code="property_type_mismatch", field=ident)
            elif value is not None and not _value_ok(kind, value):
                raise ValidationError(f"{ident} must be {kind}", code="property_type_mismatch", field=ident)
