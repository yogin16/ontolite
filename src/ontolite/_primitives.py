"""Shared internal primitives (IDs, time/bi-temporal visibility, bounds, source timestamps).

Layer 0 helper module depending only on `models.py`, keeping the package import graph strictly acyclic.
"""

from __future__ import annotations

import uuid
from typing import Any

from .models import ValidationError, normalize_time, validate_ident

UNSET: Any = object()
DEFAULT_HUB_DEGREE = 50
_SOURCE_TIME_FIELDS = frozenset({"created_at", "updated_at"})


def new_id(prefix: str) -> str:
    """Return a unique opaque identifier prefixed with `prefix:`."""
    return f"{prefix}:{uuid.uuid4().hex[:16]}"


def parse_unit(value: Any, field_name: str) -> float | None:
    """Validate an optional float in `[0.0, 1.0]`."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= float(value) <= 1:
        raise ValidationError(f"{field_name} must be between 0 and 1", code="invalid_number", field=field_name)
    return float(value)


def parse_confidence(value: Any) -> float:
    """Validate an optional confidence value, preserving `0.0` and defaulting `None` to `1.0`."""
    parsed = parse_unit(value, "confidence")
    return 1.0 if parsed is None else parsed


_CARDINALITY_PRESETS: dict[str, tuple[int | None, int | None]] = {
    "1:1": (1, 1),
    "one_to_one": (1, 1),
    "one-to-one": (1, 1),
    "n:1": (1, None),
    "m:1": (1, None),
    "many_to_one": (1, None),
    "many-to-one": (1, None),
    "1:n": (None, 1),
    "1:m": (None, 1),
    "one_to_many": (None, 1),
    "one-to-many": (None, 1),
    "m:n": (None, None),
    "n:m": (None, None),
    "n:n": (None, None),
    "many_to_many": (None, None),
    "many-to-many": (None, None),
}


def parse_cardinality(value: Any, field_name: str) -> int | None:
    """Validate an optional non-negative integer cardinality limit (`0` allowed, booleans rejected)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(
            f"{field_name} must be a non-negative integer",
            code="invalid_cardinality",
            field=field_name,
        )
    return value


def resolve_cardinality(
    cardinality: str | None = None,
    *,
    from_max: Any = None,
    to_max: Any = None,
    max_outgoing: Any = None,
    max_incoming: Any = None,
) -> tuple[int | None, int | None]:
    """Resolve readable `cardinality` (`'N:1'`, `'1:N'`, `'1:1'`, `'M:N'`, `'many_to_one'`, ...) or numeric caps into `(from_max, to_max)`."""
    if from_max is not None and max_outgoing is not None:
        raise ValidationError(
            "specify either max_outgoing or from_max, not both",
            code="invalid_cardinality",
            field="max_outgoing",
        )
    if to_max is not None and max_incoming is not None:
        raise ValidationError(
            "specify either max_incoming or to_max, not both",
            code="invalid_cardinality",
            field="max_incoming",
        )
    out_val = parse_cardinality(max_outgoing, "max_outgoing") if max_outgoing is not None else parse_cardinality(from_max, "from_max")
    in_val = parse_cardinality(max_incoming, "max_incoming") if max_incoming is not None else parse_cardinality(to_max, "to_max")
    if cardinality is not None:
        if not isinstance(cardinality, str) or not cardinality.strip():
            raise ValidationError(
                "cardinality must be one of '1:1', 'N:1', '1:N', 'M:N' (or 'one_to_one', 'many_to_one', 'one_to_many', 'many_to_many')",
                code="invalid_cardinality",
                field="cardinality",
            )
        key = "_".join(cardinality.strip().lower().replace("-", " ").split())
        if key not in _CARDINALITY_PRESETS:
            raise ValidationError(
                f"unknown cardinality {cardinality!r}; expected 'many_to_one', 'one_to_many', 'one_to_one', 'many_to_many' (or 'N:1', '1:N', '1:1', 'M:N')",
                code="invalid_cardinality",
                field="cardinality",
            )
        if out_val is not None or in_val is not None:
            raise ValidationError(
                "cannot combine cardinality preset with explicit max_outgoing/max_incoming/from_max/to_max",
                code="invalid_cardinality",
                field="cardinality",
            )
        return _CARDINALITY_PRESETS[key]
    return out_val, in_val


def is_visible(row: Any, as_of: str | None, known_at: str | None) -> bool:
    """Evaluate bi-temporal visibility of a revision row at `(as_of, known_at)`."""
    if known_at is not None:
        if row["created_at"] > known_at:
            return False
        known_end = row["invalidated_known_at"]
        if known_end and known_end <= known_at:
            return False
    if as_of is not None:
        start = row["event_time"] or row["created_at"]
        if start > as_of:
            return False
        end = row["invalidated_at"]
        if end and end <= as_of:
            known_end = row["invalidated_known_at"]
            if known_at is None or (known_end and known_end <= known_at):
                return False
        return True
    if known_at is not None:
        return True
    return bool(row["is_current"])


def parse_time(value: Any, field_name: str) -> str | None:
    """Normalize an optional timestamp/date string or `datetime` to UTC ISO-8601."""
    if value is None:
        return None
    return normalize_time(value, field_name=field_name)


def parse_source_times(value: Any) -> dict[str, dict[str, str]]:
    """Validate external source created/updated timestamps keyed by source system identifier."""
    if not value:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("source_times must be an object", code="invalid_time", field="source_times")
    cleaned: dict[str, dict[str, str]] = {}
    for system, times in value.items():
        ident = validate_ident(str(system), what="source")
        if not isinstance(times, dict):
            raise ValidationError(
                f"source times for {ident} must be an object",
                code="invalid_time",
                field=ident,
            )
        unknown = set(times) - _SOURCE_TIME_FIELDS
        if unknown:
            raise ValidationError(
                f"unknown source time {next(iter(unknown))}",
                code="unknown_key",
                field=ident,
            )
        slot: dict[str, str] = {}
        for key in ("created_at", "updated_at"):
            if key in times and times[key] is not None:
                slot[key] = normalize_time(times[key], field_name=f"{ident}.{key}")
        if slot:
            cleaned[ident] = slot
    return cleaned


def merge_source_times(
    current: dict[str, dict[str, str]],
    patch: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    """Merge per-source external timestamp dicts without mutating inputs."""
    merged = {system: dict(times) for system, times in current.items()}
    for system, times in patch.items():
        merged.setdefault(system, {}).update(times)
    return merged


def compile_source_time_filter(name: str, value: Any) -> tuple[str, str, str]:
    """Parse a `(source, timestamp)` filter argument into `(source_ident, field_leaf, iso_time)`."""
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValidationError(f"{name} is (source, time)", code="invalid_time", field=name)
    system, moment = value
    ident = validate_ident(str(system), what="source")
    leaf = "created_at" if "created" in name else "updated_at"
    return ident, leaf, parse_time(moment, name) or ""
