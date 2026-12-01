"""Per-property survivorship rules and built-in golden-record conflict resolution. Pure Python stdlib."""

from __future__ import annotations

from typing import Any

from .models import ValidationError, validate_ident
from .protocols import SurvivorshipDecision, SurvivorshipPolicy

SURVIVORSHIP_STRATEGIES = frozenset(
    {
        "last_write",
        "first_write",
        "source_priority",
        "most_recent_source_time",
        "longest",
        "union",
    }
)


def validate_rule(rule: Any, *, field_name: str = "survivorship") -> Any:
    """Validate and normalize a single property survivorship rule."""
    if isinstance(rule, str):
        strategy = rule.strip()
        if strategy not in SURVIVORSHIP_STRATEGIES:
            raise ValidationError(
                f"unknown survivorship strategy {rule!r}",
                code="invalid_survivorship",
                field=field_name,
            )
        if strategy == "source_priority":
            raise ValidationError(
                "source_priority requires a {'strategy': 'source_priority', 'priority': [...]} mapping",
                code="invalid_survivorship",
                field=field_name,
            )
        return strategy
    if isinstance(rule, dict):
        raw_strategy = rule.get("strategy")
        if not isinstance(raw_strategy, str) or raw_strategy.strip() not in SURVIVORSHIP_STRATEGIES:
            raise ValidationError(
                f"unknown survivorship strategy {raw_strategy!r}",
                code="invalid_survivorship",
                field=field_name,
            )
        strategy = raw_strategy.strip()
        normalized: dict[str, Any] = {"strategy": strategy}
        if strategy == "source_priority":
            priority = rule.get("priority")
            if (
                not isinstance(priority, (list, tuple))
                or not priority
                or not all(isinstance(item, str) and item.strip() for item in priority)
            ):
                raise ValidationError(
                    "source_priority requires a non-empty list of source names in 'priority'",
                    code="invalid_survivorship",
                    field=field_name,
                )
            normalized["priority"] = [item.strip() for item in priority]
        return normalized
    raise ValidationError(
        f"invalid survivorship rule for {field_name!r}",
        code="invalid_survivorship",
        field=field_name,
    )


def validate_survivorship(rules: dict[str, Any] | None) -> dict[str, Any]:
    """Validate a mapping of field name (or '*') -> survivorship rule."""
    if rules is None:
        return {}
    if not isinstance(rules, dict):
        raise ValidationError(
            "survivorship rules must be a mapping",
            code="invalid_survivorship",
            field="survivorship",
        )
    cleaned: dict[str, Any] = {}
    for key, rule in rules.items():
        key_str = str(key)
        if key_str != "*":
            validate_ident(key_str, what="field")
        cleaned[key_str] = validate_rule(rule, field_name=key_str)
    return cleaned


def split_survivorship(spec: Any) -> tuple[SurvivorshipPolicy | None, dict[str, Any]]:
    """Split a caller-supplied survivorship argument into `(policy, rule_map)`."""
    if spec is None:
        return None, {}
    if isinstance(spec, dict):
        return None, validate_survivorship(spec)
    if isinstance(spec, SurvivorshipPolicy):
        return spec, {}
    raise ValidationError(
        "survivorship must be a rule mapping or a SurvivorshipPolicy",
        code="invalid_survivorship",
        field="survivorship",
    )


def resolve_field_rule(
    field_name: str,
    *,
    call_rules: dict[str, Any] | None = None,
    type_rules: dict[str, Any] | None = None,
    default_rules: dict[str, Any] | None = None,
) -> Any:
    """Resolve the effective rule for `field_name`: per-call -> type schema -> KB default -> 'last_write'."""
    for layer in (call_rules, type_rules, default_rules):
        if not layer:
            continue
        if field_name in layer:
            return layer[field_name]
        if "*" in layer:
            return layer["*"]
    return "last_write"


def _union_lists(current_value: list[Any], incoming_value: list[Any]) -> list[Any]:
    merged: list[Any] = []
    seen_hashable: set[Any] = set()
    unhashable: list[Any] = []
    for item in [*current_value, *incoming_value]:
        try:
            if item in seen_hashable:
                continue
            seen_hashable.add(item)
            merged.append(item)
        except TypeError:
            if any(existing == item for existing in unhashable):
                continue
            unhashable.append(item)
            merged.append(item)
    return merged


def _resolve_last_write(
    field: str,
    current_value: Any,
    incoming_value: Any,
    current_meta: dict[str, Any],
    incoming_meta: dict[str, Any],
    rule_cfg: dict[str, Any],
) -> SurvivorshipDecision:
    return SurvivorshipDecision(
        value=incoming_value,
        winner="incoming",
        reason="last_write",
        strategy="last_write",
    )


def _resolve_first_write(
    field: str,
    current_value: Any,
    incoming_value: Any,
    current_meta: dict[str, Any],
    incoming_meta: dict[str, Any],
    rule_cfg: dict[str, Any],
) -> SurvivorshipDecision:
    if current_value is not None:
        return SurvivorshipDecision(
            value=current_value,
            winner="current",
            reason=f"first_write kept existing value for {field!r}",
            strategy="first_write",
        )
    return SurvivorshipDecision(
        value=incoming_value,
        winner="incoming",
        reason="first_write accepted non-null value",
        strategy="first_write",
    )


def _resolve_source_priority(
    field: str,
    current_value: Any,
    incoming_value: Any,
    current_meta: dict[str, Any],
    incoming_meta: dict[str, Any],
    rule_cfg: dict[str, Any],
) -> SurvivorshipDecision:
    priority = [str(item) for item in (rule_cfg.get("priority") or [])]
    rank_map = {src: idx for idx, src in enumerate(priority)}
    default_rank = len(priority)
    cur_src = current_meta.get("source")
    inc_src = incoming_meta.get("source")
    cur_rank = rank_map.get(str(cur_src), default_rank) if cur_src else default_rank
    inc_rank = rank_map.get(str(inc_src), default_rank) if inc_src else default_rank
    if inc_rank < cur_rank:
        return SurvivorshipDecision(
            value=incoming_value,
            winner="incoming",
            reason=f"source {inc_src!r} outranks {cur_src!r}",
            strategy="source_priority",
        )
    if cur_rank < inc_rank:
        return SurvivorshipDecision(
            value=current_value,
            winner="current",
            reason=f"source {cur_src!r} outranks {inc_src!r}",
            strategy="source_priority",
        )
    cur_ts = current_meta.get("source_updated_at")
    inc_ts = incoming_meta.get("source_updated_at")
    if cur_ts and inc_ts and str(cur_ts) > str(inc_ts):
        return SurvivorshipDecision(
            value=current_value,
            winner="current",
            reason=f"source_priority tie broken by newer source_updated_at ({cur_ts} > {inc_ts})",
            strategy="source_priority",
        )
    return SurvivorshipDecision(
        value=incoming_value,
        winner="incoming",
        reason="source_priority tie fell back to last_write",
        strategy="source_priority",
    )


def _resolve_most_recent_source_time(
    field: str,
    current_value: Any,
    incoming_value: Any,
    current_meta: dict[str, Any],
    incoming_meta: dict[str, Any],
    rule_cfg: dict[str, Any],
) -> SurvivorshipDecision:
    cur_ts = (
        current_meta.get("source_updated_at")
        or current_meta.get("event_time")
        or current_meta.get("updated_at")
    )
    inc_ts = (
        incoming_meta.get("source_updated_at")
        or incoming_meta.get("event_time")
        or incoming_meta.get("updated_at")
    )
    if cur_ts and inc_ts and str(cur_ts) > str(inc_ts):
        return SurvivorshipDecision(
            value=current_value,
            winner="current",
            reason=f"existing source time {cur_ts} is newer than {inc_ts}",
            strategy="most_recent_source_time",
        )
    return SurvivorshipDecision(
        value=incoming_value,
        winner="incoming",
        reason="incoming source time is newer or tied",
        strategy="most_recent_source_time",
    )


def _resolve_longest(
    field: str,
    current_value: Any,
    incoming_value: Any,
    current_meta: dict[str, Any],
    incoming_meta: dict[str, Any],
    rule_cfg: dict[str, Any],
) -> SurvivorshipDecision:
    if isinstance(current_value, str) and isinstance(incoming_value, str):
        if current_value and len(current_value) > len(incoming_value):
            return SurvivorshipDecision(
                value=current_value,
                winner="current",
                reason=f"longest kept existing string ({len(current_value)} > {len(incoming_value)})",
                strategy="longest",
            )
    return SurvivorshipDecision(
        value=incoming_value,
        winner="incoming",
        reason="longest accepted incoming value",
        strategy="longest",
    )


def _resolve_union(
    field: str,
    current_value: Any,
    incoming_value: Any,
    current_meta: dict[str, Any],
    incoming_meta: dict[str, Any],
    rule_cfg: dict[str, Any],
) -> SurvivorshipDecision:
    if isinstance(current_value, list) and isinstance(incoming_value, list):
        merged = _union_lists(current_value, incoming_value)
        if merged == current_value and incoming_value != current_value:
            return SurvivorshipDecision(
                value=merged,
                winner="current",
                reason="union retained existing list items",
                strategy="union",
            )
        if merged == incoming_value:
            return SurvivorshipDecision(
                value=merged,
                winner="incoming",
                reason="union matched incoming list",
                strategy="union",
            )
        return SurvivorshipDecision(
            value=merged,
            winner="merged",
            reason="union merged list values",
            strategy="union",
        )
    return SurvivorshipDecision(
        value=incoming_value,
        winner="incoming",
        reason="union fell back to last_write for non-list value",
        strategy="union",
    )


_STRATEGY_HANDLERS = {
    "last_write": _resolve_last_write,
    "first_write": _resolve_first_write,
    "source_priority": _resolve_source_priority,
    "most_recent_source_time": _resolve_most_recent_source_time,
    "longest": _resolve_longest,
    "union": _resolve_union,
}


class DefaultSurvivorshipPolicy:
    """Built-in pure-stdlib per-property survivorship resolver."""

    def resolve_prop(
        self,
        field: str,
        current_value: Any,
        incoming_value: Any,
        *,
        current_meta: dict[str, Any],
        incoming_meta: dict[str, Any],
        rule: Any,
    ) -> SurvivorshipDecision:
        """Select the winning value for `field` according to `rule`."""
        if isinstance(rule, dict):
            strategy = str(rule.get("strategy") or "last_write")
            rule_cfg = rule
        else:
            strategy = str(rule or "last_write")
            rule_cfg = {}

        handler = _STRATEGY_HANDLERS.get(strategy)
        if handler is None:
            raise ValidationError(
                f"unknown survivorship strategy {strategy!r}",
                code="invalid_survivorship",
                field=field,
            )
        return handler(field, current_value, incoming_value, current_meta, incoming_meta, rule_cfg)


DEFAULT_SURVIVORSHIP_POLICY = DefaultSurvivorshipPolicy()


__all__ = [
    "SURVIVORSHIP_STRATEGIES",
    "validate_rule",
    "validate_survivorship",
    "split_survivorship",
    "resolve_field_rule",
    "DefaultSurvivorshipPolicy",
    "DEFAULT_SURVIVORSHIP_POLICY",
]
