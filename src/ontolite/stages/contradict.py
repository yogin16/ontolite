"""Cascading contradiction resolution: off, warn, deterministic supersede, and LLM rival judgment."""

from __future__ import annotations

import json
from typing import Any

from ..models import Relation, ValidationError, Warning
from ..protocols import (
    ContradictionDecision,
    ContradictionResolver,
    RelationDraft,
    RivalVerdict,
    TierLevel,
    model_name,
)
from ..rows import relation_from_row
from .registry import stages

_VALID_ACTIONS = frozenset({"supersede", "refine", "coexist", "warn", "reject_new"})
_NON_SUPERSEDE_REASONS = frozenset(
    {"delete", "replace_source", "prune", "unmerge", "update", "contradiction", "llm"}
)


def _is_supersede_retirement(invalidated_by: str | None) -> bool:
    if not invalidated_by:
        return False
    if invalidated_by in _NON_SUPERSEDE_REASONS:
        return False
    if invalidated_by.startswith("merge:"):
        return False
    return True


def _pick_displacer(
    item_stamp: str,
    keepers: list[tuple[str, str]],
    fallback_time: str,
) -> tuple[str, str]:
    """Deterministically pick `(invalidated_at, displacer_id)` from surviving keepers."""
    if not keepers:
        return fallback_time, "contradiction"
    later = [entry for entry in keepers if entry[0] >= item_stamp]
    if later:
        later.sort(key=lambda entry: (entry[0], entry[1]))
        return later[0][0], later[0][1]
    ordered = sorted(keepers, key=lambda entry: (entry[0], entry[1]), reverse=True)
    return ordered[0][0], ordered[0][1]


def fetch_rivals(kb: Any, draft: RelationDraft, *, include_schema_free: bool = False) -> list[Relation]:
    """Fetch current active relations that may conflict with `draft`."""
    spec = kb.catalog.relation_types.get(draft.type)
    found: dict[str, Relation] = {}
    rel_ops = kb.store_ops.relations

    def _collect(column: str, endpoint: str) -> None:
        for rel in rel_ops.fetch_active_rivals(draft.type, column, endpoint, draft.id):
            found[rel.id] = rel

    if spec is not None:
        if spec.from_max is not None:
            _collect("from_id", draft.from_entity)
        if spec.to_max is not None:
            _collect("to_id", draft.to_entity)
    if include_schema_free:
        _collect("from_id", draft.from_entity)
        _collect("to_id", draft.to_entity)

    return list(found.values())


@stages.register("contradiction", "off", tier="light")
class OffContradictionResolver:
    name = "off"
    tier: TierLevel = "light"

    def evaluate(self, draft: RelationDraft, rivals: list[Relation], kb: Any) -> ContradictionDecision:
        return ContradictionDecision(tier_used="off")


@stages.register("contradiction", "warn", tier="light")
class WarnContradictionResolver:
    name = "warn"
    tier: TierLevel = "light"

    def evaluate(self, draft: RelationDraft, rivals: list[Relation], kb: Any) -> ContradictionDecision:
        spec = kb.catalog.relation_types.get(draft.type)
        if spec is None:
            return ContradictionDecision(tier_used="warn")
        warnings: list[Warning] = []
        verdicts: list[RivalVerdict] = []
        for side, endpoint, cap in (
            ("from", draft.from_entity, spec.from_max),
            ("to", draft.to_entity, spec.to_max),
        ):
            if cap is None:
                continue
            side_rivals = [
                r
                for r in rivals
                if (r.from_entity if side == "from" else r.to_entity) == endpoint and r.type == draft.type
            ]
            if len(side_rivals) + 1 > cap:
                warnings.append(
                    Warning(
                        "contradiction",
                        f"{draft.type} on {side} {endpoint} exceeds max_count {cap}",
                        field=endpoint,
                    )
                )
                for r in side_rivals:
                    verdicts.append(
                        RivalVerdict(
                            rival_id=r.id,
                            rival_revision=r.revision,
                            action="warn",
                            reason=f"exceeds {side}_max={cap}",
                            certified_by=r.certified_by,
                        )
                    )
        return ContradictionDecision(verdicts=verdicts, warnings=warnings, tier_used="warn")


@stages.register("contradiction", "supersede", tier="balanced")
class SupersedeContradictionResolver:
    """Deterministic cardinality + event_time + certified_by lock resolver."""

    name = "supersede"
    tier: TierLevel = "balanced"

    def evaluate(self, draft: RelationDraft, rivals: list[Relation], kb: Any) -> ContradictionDecision:
        spec = kb.catalog.relation_types.get(draft.type)
        if spec is None:
            return ContradictionDecision(tier_used="supersede")
        warnings: list[Warning] = []
        verdicts_by_id: dict[str, RivalVerdict] = {}
        reject_new = False
        rejected_inv_at: str | None = None
        rejected_by: str | None = None
        draft_time = draft.event_time or kb.now()

        for side, endpoint, cap in (
            ("from", draft.from_entity, spec.from_max),
            ("to", draft.to_entity, spec.to_max),
        ):
            if cap is None:
                continue
            side_rivals = [
                r
                for r in rivals
                if (r.from_entity if side == "from" else r.to_entity) == endpoint and r.type == draft.type
            ]
            if len(side_rivals) + 1 <= cap:
                continue
            protected = [r for r in side_rivals if r.certified_by]
            ordinary: list[tuple[str, str, Relation | None]] = [
                (r.event_time or r.created_at, r.id, r) for r in side_rivals if not r.certified_by
            ]
            ordinary.append((draft_time, draft.id, None))
            ordinary.sort(key=lambda item: (item[0], item[1]), reverse=True)
            slots = max(cap - len(protected), 0)
            keep_ordinary = ordinary[:slots]
            drop_ordinary = ordinary[slots:]
            if protected and drop_ordinary:
                warnings.append(
                    Warning(
                        "certified_kept",
                        f"certified {draft.type} kept at {endpoint}",
                        field=endpoint,
                    )
                )
            keepers: list[tuple[str, str]] = [
                (r.event_time or r.created_at, r.id) for r in protected
            ] + [(item[0], item[1]) for item in keep_ordinary]
            for stamp, item_id, rel in drop_ordinary:
                inv_at, displacer = _pick_displacer(stamp, keepers, draft_time)
                if rel is None:
                    reject_new = True
                    if rejected_inv_at is None or (inv_at, displacer) < (rejected_inv_at, rejected_by or ""):
                        rejected_inv_at = inv_at
                        rejected_by = displacer
                else:
                    verdicts_by_id[rel.id] = RivalVerdict(
                        rival_id=rel.id,
                        rival_revision=rel.revision,
                        action="supersede",
                        reason=f"superseded by {draft.id} under {side}_max={cap}",
                        invalidated_at=inv_at,
                        certified_by=rel.certified_by,
                    )

        return ContradictionDecision(
            verdicts=list(verdicts_by_id.values()),
            reject_new=reject_new,
            warnings=warnings,
            tier_used="supersede",
            rejected_invalidated_at=rejected_inv_at,
            rejected_by=rejected_by,
        )


def _rank_endpoint_rows(
    rows: list[Any],
    cap: int,
) -> tuple[list[Any], list[Any]]:
    """Split eligible latest rows at a constrained endpoint into `(winners, losers)`."""
    protected = [r for r in rows if r["certified_by"]]
    ordinary = [r for r in rows if not r["certified_by"]]
    ordinary.sort(key=lambda r: (r["event_time"] or r["created_at"], r["id"]), reverse=True)
    slots = max(cap - len(protected), 0)
    return protected + ordinary[:slots], ordinary[slots:]


def _would_survive_endpoint(
    kb: Any,
    rel_row: Any,
    *,
    column: str,
    endpoint: str,
    cap: int | None,
) -> bool:
    if cap is None:
        return True
    latest = kb.store_ops.relations.fetch_latest_by_endpoint(rel_row["type"], column, endpoint)
    eligible = [
        r
        for r in latest
        if r["is_current"] == 1 or r["id"] == rel_row["id"] or _is_supersede_retirement(r["invalidated_by"])
    ]
    winners, _ = _rank_endpoint_rows(eligible, cap)
    return any(w["id"] == rel_row["id"] for w in winners)


def settle_relation_endpoints(
    kb: Any,
    *,
    rel_type: str,
    from_id: str | None,
    to_id: str | None,
    when: str,
) -> int:
    """Re-settle constrained `max_count` endpoints non-destructively after delete, uncertify, time-shift, or unmerge."""
    spec = kb.catalog.relation_types.get(rel_type)
    if spec is None or (spec.from_max is None and spec.to_max is None):
        return 0
    rel_ops = kb.store_ops.relations
    restored = 0
    sides = (
        ("from_id", from_id, spec.from_max, "to_id", spec.to_max),
        ("to_id", to_id, spec.to_max, "from_id", spec.from_max),
    )
    for column, endpoint, cap, other_col, other_cap in sides:
        if cap is None or not endpoint:
            continue
        latest = rel_ops.fetch_latest_by_endpoint(rel_type, column, endpoint)
        eligible = [
            r for r in latest if r["is_current"] == 1 or _is_supersede_retirement(r["invalidated_by"])
        ]
        if not eligible:
            continue
        winners, losers = _rank_endpoint_rows(eligible, cap)
        active_winners: list[Any] = []
        for w in winners:
            if w["is_current"] == 1:
                active_winners.append(w)
                continue
            other_endpoint = w[other_col]
            if not _would_survive_endpoint(kb, w, column=other_col, endpoint=other_endpoint, cap=other_cap):
                losers.append(w)
                continue
            new_rev = rel_ops.append_restored_revision(w, when=when)
            restored += 1
            active_winners.append(w)
            kb._emit(
                "relation.restored",
                w["id"],
                when=when,
                type=rel_type,
                revision=new_rev,
                from_id=w["from_id"],
                to_id=w["to_id"],
            )
        keeper_pairs = [
            (w["event_time"] or w["created_at"], w["id"]) for w in active_winners
        ]
        winner_ids = {w["id"] for w in active_winners}
        for loser in losers:
            stamp = loser["event_time"] or loser["created_at"]
            inv_at, displacer = _pick_displacer(stamp, keeper_pairs, when)
            if loser["is_current"] == 1:
                rel_ops.retire_revision(
                    loser["id"],
                    int(loser["revision"]),
                    invalidated_at=inv_at,
                    invalidated_by=displacer,
                    when=when,
                )
            elif loser["invalidated_by"] not in winner_ids and loser["invalidated_by"] != displacer:
                rel_ops.append_retired_revision(
                    loser,
                    invalidated_at=inv_at,
                    invalidated_by=displacer,
                    when=when,
                )
    return restored


@stages.register("contradiction", "llm", tier="max", requires=("llm",))
class LLMContradictionResolver:
    """Max tier cascading contradiction resolver: deterministic supersede -> LLM judgment on remaining rivals.

    Certified relations (`certified_by IS NOT NULL`) are NEVER retired, even if the LLM requests it.
    """

    name = "llm"
    tier: TierLevel = "max"

    def __init__(self, llm: Any):
        self.llm = llm

    def evaluate(self, draft: RelationDraft, rivals: list[Relation], kb: Any) -> ContradictionDecision:
        if self.llm is None:
            raise ValidationError("contradiction='llm' needs an llm", code="missing_llm", field="contradiction")
        det = SupersedeContradictionResolver().evaluate(draft, rivals, kb)
        decided_ids = {v.rival_id for v in det.verdicts}
        remaining = [r for r in rivals if r.id not in decided_ids]
        if not remaining or det.reject_new:
            return det

        system = (
            "You judge whether a newly asserted relation contradicts existing active relations. "
            "For each rival_id, choose an action in ['supersede', 'refine', 'coexist', 'warn', 'reject_new']. "
            "Never supersede a certified relation; if a new fact conflicts with a certified relation, choose 'reject_new' or 'warn'."
        )
        user = json.dumps(
            {
                "new_relation": {
                    "id": draft.id,
                    "from_entity": draft.from_entity,
                    "type": draft.type,
                    "to_entity": draft.to_entity,
                    "props": draft.props,
                    "event_time": draft.event_time,
                    "confidence": draft.confidence,
                },
                "rivals": [
                    {
                        "id": r.id,
                        "revision": r.revision,
                        "from_entity": r.from_entity,
                        "type": r.type,
                        "to_entity": r.to_entity,
                        "props": r.props,
                        "event_time": r.event_time,
                        "certified_by": r.certified_by,
                        "confidence": r.confidence,
                    }
                    for r in remaining
                ],
            },
            ensure_ascii=False,
        )
        reply = self.llm.generate(
            system=system,
            user=user,
            output={
                "verdicts": [
                    {"rival_id": "", "action": "coexist", "reason": "", "confidence": 1.0}
                ]
            },
        ) or {}

        rival_map = {r.id: r for r in remaining}
        verdicts = list(det.verdicts)
        warnings = list(det.warnings)
        reject_new = det.reject_new
        raw_verdicts = reply.get("verdicts") or []
        if isinstance(raw_verdicts, dict):
            raw_verdicts = [raw_verdicts]

        for entry in raw_verdicts:
            if not isinstance(entry, dict):
                continue
            rid = str(entry.get("rival_id") or "")
            rival = rival_map.get(rid)
            if rival is None:
                continue
            action = str(entry.get("action") or "coexist").strip().lower()
            if action not in _VALID_ACTIONS:
                action = "warn"
            reason = str(entry.get("reason") or "") or None
            try:
                conf = float(entry.get("confidence", 1.0))
            except (TypeError, ValueError):
                conf = 1.0
            conf = max(0.0, min(1.0, conf))

            if rival.certified_by and action in {"supersede", "refine"}:
                warnings.append(
                    Warning(
                        "certified_kept",
                        f"certified {rival.type} ({rival.id}) blocked llm {action}",
                        field=rival.id,
                    )
                )
                reject_new = True
                verdicts.append(
                    RivalVerdict(
                        rival_id=rival.id,
                        rival_revision=rival.revision,
                        action="reject_new",
                        reason=f"certified_by={rival.certified_by} blocked llm {action}",
                        confidence=conf,
                        certified_by=rival.certified_by,
                    )
                )
                continue

            if action == "reject_new":
                reject_new = True
                warnings.append(
                    Warning(
                        "contradiction_rejected",
                        reason or f"new {draft.type} rejected in favor of {rival.id}",
                        field=draft.id,
                    )
                )
            elif action == "warn":
                warnings.append(
                    Warning(
                        "contradiction",
                        reason or f"{draft.type} may conflict with {rival.id}",
                        field=rival.id,
                    )
                )
            verdicts.append(
                RivalVerdict(
                    rival_id=rival.id,
                    rival_revision=rival.revision,
                    action=action,
                    reason=reason,
                    confidence=conf,
                    invalidated_at=draft.event_time,
                    certified_by=rival.certified_by,
                )
            )

        return ContradictionDecision(
            verdicts=verdicts,
            reject_new=reject_new,
            warnings=warnings,
            tier_used="llm",
            model=model_name(self.llm),
            escalated=True,
        )


def build_contradiction_resolver(kb: Any, mode: Any) -> ContradictionResolver:
    return stages.build("contradiction", mode, llm=kb.llm, embedder=kb.embedder)


__all__ = [
    "fetch_rivals",
    "settle_relation_endpoints",
    "OffContradictionResolver",
    "WarnContradictionResolver",
    "SupersedeContradictionResolver",
    "LLMContradictionResolver",
    "build_contradiction_resolver",
]
