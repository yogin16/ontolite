"""Property filters & boolean expression compiler (`$and`, `$or`, `$not`, `FilterExpr`)."""

from __future__ import annotations

from typing import Any

from .dsl import FilterExpr, expr_to_where_dict
from .models import ValidationError, validate_ident

_OPS = {">=", ">", "<=", "<", "!=", "in", "nin", "exists", "prefix", "contains", "substring", "icontains"}
_BOOL_KEYS = {"$and", "$or", "$not"}


def _prefix(value: str) -> str:
    escaped = str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def compile_where(
    where: dict | FilterExpr | None,
    *,
    column: str = "props",
    types: dict[str, str] | None = None,
) -> tuple[str, list[Any]]:
    if where is None:
        return "", []
    spec = expr_to_where_dict(where)
    if not spec:
        return "", []
    clauses: list[str] = []
    params: list[Any] = []
    for key, expected in spec.items():
        if key == "$and":
            if not isinstance(expected, list) or not expected:
                raise ValidationError("$and expects a non-empty list", code="invalid_where", field="$and")
            sub_clauses: list[str] = []
            for item in expected:
                sub_sql, sub_params = compile_where(item, column=column, types=types)
                if sub_sql:
                    sub_clauses.append(f"({sub_sql})")
                    params.extend(sub_params)
            if sub_clauses:
                clauses.append("(" + " AND ".join(sub_clauses) + ")")
            continue
        if key == "$or":
            if not isinstance(expected, list) or not expected:
                raise ValidationError("$or expects a non-empty list", code="invalid_where", field="$or")
            sub_clauses = []
            for item in expected:
                sub_sql, sub_params = compile_where(item, column=column, types=types)
                if sub_sql:
                    sub_clauses.append(f"({sub_sql})")
                    params.extend(sub_params)
            if sub_clauses:
                clauses.append("(" + " OR ".join(sub_clauses) + ")")
            continue
        if key == "$not":
            sub_sql, sub_params = compile_where(expected, column=column, types=types)
            if not sub_sql:
                raise ValidationError("$not expects a non-empty filter", code="invalid_where", field="$not")
            clauses.append(f"NOT ({sub_sql})")
            params.extend(sub_params)
            continue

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
                elif op == "substring":
                    clauses.append(
                        f"(json_type({column}, '$.{ident}') = 'text' AND INSTR({expr}, ?) > 0)"
                    )
                    params.append(str(value))
                elif op == "icontains":
                    clauses.append(
                        f"(json_type({column}, '$.{ident}') = 'text' AND INSTR(LOWER({expr}), LOWER(?)) > 0)"
                    )
                    params.append(str(value))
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


def props_match(props: dict, where: dict | FilterExpr | None) -> bool:
    if where is None:
        return True
    spec = expr_to_where_dict(where)
    if not spec:
        return True
    for key, expected in spec.items():
        if key == "$and":
            if not isinstance(expected, list) or not expected:
                raise ValidationError("$and expects a non-empty list", code="invalid_where", field="$and")
            if not all(props_match(props, item) for item in expected):
                return False
            continue
        if key == "$or":
            if not isinstance(expected, list) or not expected:
                raise ValidationError("$or expects a non-empty list", code="invalid_where", field="$or")
            if not any(props_match(props, item) for item in expected):
                return False
            continue
        if key == "$not":
            if props_match(props, expected):
                return False
            continue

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
                elif op == "substring":
                    if not isinstance(value, str) or str(target) not in value:
                        return False
                elif op == "icontains":
                    if not isinstance(value, str) or str(target).lower() not in value.lower():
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
    "string": {"!=", "in", "nin", "exists", "prefix", "substring", "icontains", ">=", ">", "<=", "<"},
    "integer": {"!=", "in", "nin", "exists", ">=", ">", "<=", "<"},
    "float": {"!=", "in", "nin", "exists", ">=", ">", "<=", "<"},
    "number": {"!=", "in", "nin", "exists", ">=", ">", "<=", "<"},
    "boolean": {"!=", "exists"},
    "array": {"exists", "contains"},
    "list": {"exists", "contains"},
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
    if kind in {"array", "list"}:
        return True
    return False


def check_where(where: dict | FilterExpr | None, prop_types: dict[str, str]) -> None:
    """Reject a where clause that names a field the type did not declare."""
    if where is None:
        return
    spec = expr_to_where_dict(where)
    if not spec:
        return
    for key, expected in spec.items():
        if key in {"$and", "$or"}:
            if not isinstance(expected, list) or not expected:
                raise ValidationError(f"{key} expects a non-empty list", code="invalid_where", field=key)
            for item in expected:
                check_where(item, prop_types)
            continue
        if key == "$not":
            check_where(expected, prop_types)
            continue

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
            elif op in {"prefix", "substring", "icontains"}:
                if not isinstance(value, str):
                    raise ValidationError(
                        f"{op} on {ident} must be a string",
                        code="property_type_mismatch",
                        field=ident,
                    )
            elif op in {"in", "nin"}:
                values = _members(value, ident, op)
                if any(not _value_ok(kind, item) for item in values):
                    raise ValidationError(f"{ident} must be {kind}", code="property_type_mismatch", field=ident)
            elif value is not None and not _value_ok(kind, value):
                raise ValidationError(f"{ident} must be {kind}", code="property_type_mismatch", field=ident)
