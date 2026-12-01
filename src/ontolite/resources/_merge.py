"""Transactional entity merge and unmerge helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .._primitives import merge_source_times, new_id
from ..models import MergeRecord, NotFoundError, ValidationError, dumps, loads

if TYPE_CHECKING:
    from ..kb import KB


def merge_from_row(row: Any) -> MergeRecord:
    """Convert an `ol_merge` SQLite row into a `MergeRecord`."""
    return MergeRecord(
        id=row["id"],
        keep=row["keep_id"],
        drop=row["drop_id"],
        reason=row["reason"],
        at=row["created_at"],
        reverted_at=row["reverted_at"],
    )


def _retarget_relations(kb: KB, keep_id: str, drop_id: str, merge_id: str, when: str) -> list[dict[str, Any]]:
    patch: list[dict[str, Any]] = []
    rows = kb.db.fetchall(
        """
        SELECT * FROM ol_relation
        WHERE namespace = ? AND is_current = 1 AND (from_id = ? OR to_id = ?)
        """,
        (kb.namespace, drop_id, drop_id),
    )
    for row in rows:
        new_from = keep_id if row["from_id"] == drop_id else row["from_id"]
        new_to = keep_id if row["to_id"] == drop_id else row["to_id"]
        clash = kb.db.fetchone(
            """
            SELECT id FROM ol_relation
            WHERE namespace = ? AND is_current = 1 AND from_id = ? AND type = ? AND to_id = ? AND id != ?
            """,
            (kb.namespace, new_from, row["type"], new_to, row["id"]),
        )
        kb._retire_row(row, invalidated_at=when, invalidated_by=merge_id, when=when)
        if clash:
            patch.append({"kind": "relation", "action": "drop", "id": row["id"], "revision": row["revision"]})
            continue
        revision = row["revision"] + 1
        kb.db.execute(
            """
            INSERT INTO ol_relation (
                namespace, id, revision, from_id, type, to_id, props, event_time, is_current,
                certified_by, certified_at, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                kb.namespace,
                row["id"],
                revision,
                new_from,
                row["type"],
                new_to,
                row["props"],
                row["event_time"],
                row["certified_by"],
                row["certified_at"],
                row["confidence"],
                when,
            ),
        )
        patch.append(
            {
                "kind": "relation",
                "action": "retarget",
                "id": row["id"],
                "old_revision": row["revision"],
                "new_revision": revision,
            }
        )
    return patch


def _retarget_preferences(kb: KB, keep_id: str, drop_id: str, when: str) -> list[dict[str, Any]]:
    patch: list[dict[str, Any]] = []
    rows = kb.db.fetchall(
        """
        SELECT * FROM ol_preference
        WHERE namespace = ? AND is_current = 1
          AND (subject_id = ? OR value = ? OR about_id = ?)
        """,
        (kb.namespace, drop_id, drop_id, drop_id),
    )
    for row in rows:
        new_subj = keep_id if row["subject_id"] == drop_id else row["subject_id"]
        new_val = keep_id if row["value"] == drop_id else row["value"]
        new_about = keep_id if row["about_id"] == drop_id else row["about_id"]
        kb.db.execute(
            """
            UPDATE ol_preference
            SET is_current = 0, invalidated_at = ?, invalidated_known_at = ?
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (when, when, kb.namespace, row["id"], row["revision"]),
        )
        clash = kb.db.fetchone(
            """
            SELECT id FROM ol_preference
            WHERE namespace = ? AND is_current = 1
              AND subject_id = ? AND stance = ? AND key = ? AND value = ? AND id != ?
            """,
            (kb.namespace, new_subj, row["stance"], row["key"], new_val, row["id"]),
        )
        if clash:
            patch.append({"kind": "preference", "action": "drop", "id": row["id"], "old_revision": row["revision"]})
            continue
        new_rev = row["revision"] + 1
        kb.db.execute(
            """
            INSERT INTO ol_preference (
                namespace, id, revision, subject_id, key, value, stance, strength,
                about_id, event_time, is_current, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                kb.namespace,
                row["id"],
                new_rev,
                new_subj,
                row["key"],
                new_val,
                row["stance"],
                row["strength"],
                new_about,
                row["event_time"],
                when,
            ),
        )
        patch.append(
            {
                "kind": "preference",
                "action": "retarget",
                "id": row["id"],
                "old_revision": row["revision"],
                "new_revision": new_rev,
            }
        )
    return patch


def _retarget_decisions(kb: KB, keep_id: str, drop_id: str, when: str) -> list[dict[str, Any]]:
    patch: list[dict[str, Any]] = []
    for row in kb.db.fetchall("SELECT * FROM ol_decision WHERE namespace = ?", (kb.namespace,)):
        alts = loads(row["alternatives"], [])
        if row["actor_id"] != drop_id and row["outcome_id"] != drop_id and drop_id not in alts:
            continue
        new_actor = keep_id if row["actor_id"] == drop_id else row["actor_id"]
        new_outcome = keep_id if row["outcome_id"] == drop_id else row["outcome_id"]
        new_alts = list(dict.fromkeys(keep_id if item == drop_id else item for item in alts))
        kb.db.execute(
            """
            UPDATE ol_decision
            SET actor_id = ?, outcome_id = ?, alternatives = ?, updated_at = ?
            WHERE namespace = ? AND id = ?
            """,
            (new_actor, new_outcome, dumps(new_alts), when, kb.namespace, row["id"]),
        )
        patch.append(
            {
                "kind": "decision",
                "id": row["id"],
                "old_actor": row["actor_id"],
                "old_outcome": row["outcome_id"],
                "old_alternatives": alts,
            }
        )
    return patch


def _retarget_comments(kb: KB, keep_id: str, drop_id: str) -> list[dict[str, Any]]:
    patch: list[dict[str, Any]] = []
    rows = kb.db.fetchall(
        """
        SELECT * FROM ol_comment
        WHERE namespace = ? AND (entity_id = ? OR by_id = ?)
        """,
        (kb.namespace, drop_id, drop_id),
    )
    for row in rows:
        new_entity = keep_id if row["entity_id"] == drop_id else row["entity_id"]
        new_by = keep_id if row["by_id"] == drop_id else row["by_id"]
        kb.db.execute(
            "UPDATE ol_comment SET entity_id = ?, by_id = ? WHERE namespace = ? AND id = ?",
            (new_entity, new_by, kb.namespace, row["id"]),
        )
        patch.append(
            {
                "kind": "comment",
                "id": row["id"],
                "old_entity_id": row["entity_id"],
                "old_by_id": row["by_id"],
            }
        )
    return patch


def _retarget_evidence(kb: KB, keep_id: str, drop_id: str) -> list[dict[str, Any]]:
    patch: list[dict[str, Any]] = []
    rows = kb.db.fetchall(
        """
        SELECT id, target_id FROM ol_evidence
        WHERE namespace = ? AND target_kind = 'entity' AND target_id = ?
        """,
        (kb.namespace, drop_id),
    )
    for row in rows:
        kb.db.execute(
            "UPDATE ol_evidence SET target_id = ? WHERE namespace = ? AND id = ?",
            (keep_id, kb.namespace, row["id"]),
        )
        patch.append({"kind": "evidence", "id": row["id"], "old_target_id": row["target_id"]})
    return patch


def _absorb_drop_into_keep(kb: KB, keep_id: str, drop_id: str, merge_id: str, when: str) -> None:
    keep_row = kb._entity_row(keep_id)
    drop_row = kb._entity_row(drop_id)
    aliases = loads(keep_row["aliases"], [])
    for alias in [drop_row["name"], *loads(drop_row["aliases"], [])]:
        if alias and alias != keep_row["name"] and alias not in aliases:
            aliases.append(alias)
    external = loads(drop_row["external_ids"], {})
    external.update(loads(keep_row["external_ids"], {}))
    sources = merge_source_times(
        loads(drop_row["source_times"], {}),
        loads(keep_row["source_times"], {}),
    )
    kb.db.execute(
        """
        UPDATE ol_entity
        SET aliases = ?, external_ids = ?, source_times = ?, updated_at = ?
        WHERE namespace = ? AND id = ?
        """,
        (dumps(aliases), dumps(external), dumps(sources), when, kb.namespace, keep_id),
    )
    kb._record_entity_revision(keep_id, when=when, event_time=when, invalidated_by=merge_id)
    keep_entity = kb._entity(keep_id, include_hidden=True)
    if keep_entity:
        kb._touch_fts(keep_entity)
    kb.db.execute(
        """
        UPDATE ol_entity SET archived_at = ?, merged_into = ?, updated_at = ?
        WHERE namespace = ? AND id = ?
        """,
        (when, keep_id, when, kb.namespace, drop_id),
    )
    kb._record_entity_revision(drop_id, when=when, event_time=when, invalidated_by=merge_id)
    kb.db.fts_entity(drop_id, None)


def _restore_patch_item(kb: KB, item: dict[str, Any], when: str) -> None:
    kind = item.get("kind")
    if kind == "relation":
        current = kb.db.fetchone(
            "SELECT * FROM ol_relation WHERE namespace = ? AND id = ? AND is_current = 1",
            (kb.namespace, item["id"]),
        )
        if current:
            kb._retire_row(current, invalidated_at=when, invalidated_by="unmerge", when=when)
        kb.db.execute(
            """
            UPDATE ol_relation
            SET is_current = 1, invalidated_at = NULL, invalidated_by = NULL, invalidated_known_at = NULL
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (kb.namespace, item["id"], item.get("old_revision", item.get("revision"))),
        )
    elif kind == "preference":
        if item.get("new_revision") is not None:
            kb.db.execute(
                """
                UPDATE ol_preference
                SET is_current = 0, invalidated_at = ?, invalidated_known_at = ?
                WHERE namespace = ? AND id = ? AND revision = ?
                """,
                (when, when, kb.namespace, item["id"], item["new_revision"]),
            )
        kb.db.execute(
            """
            UPDATE ol_preference
            SET is_current = 1, invalidated_at = NULL, invalidated_known_at = NULL
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (kb.namespace, item["id"], item["old_revision"]),
        )
    elif kind == "decision":
        kb.db.execute(
            """
            UPDATE ol_decision
            SET actor_id = ?, outcome_id = ?, alternatives = ?, updated_at = ?
            WHERE namespace = ? AND id = ?
            """,
            (
                item["old_actor"],
                item["old_outcome"],
                dumps(item["old_alternatives"]),
                when,
                kb.namespace,
                item["id"],
            ),
        )
    elif kind == "comment":
        kb.db.execute(
            "UPDATE ol_comment SET entity_id = ?, by_id = ? WHERE namespace = ? AND id = ?",
            (item["old_entity_id"], item["old_by_id"], kb.namespace, item["id"]),
        )
    elif kind == "evidence":
        kb.db.execute(
            "UPDATE ol_evidence SET target_id = ? WHERE namespace = ? AND id = ?",
            (item["old_target_id"], kb.namespace, item["id"]),
        )


def execute_merge(kb: KB, keep: str, drop: str, reason: str | None = None, *, force: bool = False) -> MergeRecord:
    """Merge `drop` into `keep`, retargeting all links/records and recording a reversible patch."""
    keep_id, _, _ = kb._canonical(keep)
    drop_id, _, _ = kb._canonical(drop)
    if keep_id == drop_id:
        raise ValidationError("keep and drop are the same entity", code="invalid_merge", field="drop")
    if kb._entity_row(keep_id) is None or kb._entity_row(drop_id) is None:
        raise NotFoundError("keep and drop must both exist", code="not_found")
    blocked_pair = kb._is_non_duplicate(keep_id, drop_id)
    if blocked_pair and not force:
        raise ValidationError(
            f"{keep_id} and {drop_id} are marked as non-duplicates; pass force=True to override",
            code="rejected_duplicate",
            field="drop",
        )
    when = kb.now()
    merge_id = new_id("merge")
    with kb.db.transaction():
        if blocked_pair and force:
            lo, hi = (keep_id, drop_id) if keep_id < drop_id else (drop_id, keep_id)
            kb.db.execute(
                "DELETE FROM ol_non_duplicate WHERE namespace = ? AND left_id = ? AND right_id = ?",
                (kb.namespace, lo, hi),
            )
            kb._write_audit(
                stage="non_duplicate",
                target_id=f"{lo}|{hi}",
                tier_used="deterministic",
                model=None,
                verdict="forced_merge",
                reason=reason,
                confidence=1.0,
                meta={"left": lo, "right": hi, "merge_id": merge_id},
                when=when,
            )
        patch = [
            *_retarget_relations(kb, keep_id, drop_id, merge_id, when),
            *_retarget_preferences(kb, keep_id, drop_id, when),
            *_retarget_decisions(kb, keep_id, drop_id, when),
            *_retarget_comments(kb, keep_id, drop_id),
            *_retarget_evidence(kb, keep_id, drop_id),
        ]
        _absorb_drop_into_keep(kb, keep_id, drop_id, merge_id, when)
        kb.db.execute(
            """
            INSERT INTO ol_merge (namespace, id, keep_id, drop_id, reason, patch, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (kb.namespace, merge_id, keep_id, drop_id, reason, dumps(patch), when),
        )
    return MergeRecord(id=merge_id, keep=keep_id, drop=drop_id, reason=reason, at=when)


def execute_unmerge(kb: KB, merge_id: str, *, prevent_rematch: bool = True) -> MergeRecord:
    """Revert a recorded merge, restoring dropped entity and retargeted records."""
    row = kb.db.fetchone("SELECT * FROM ol_merge WHERE namespace = ? AND id = ?", (kb.namespace, merge_id))
    if row is None:
        raise NotFoundError(f"{merge_id} was not found", code="not_found", field="id")
    if row["reverted_at"]:
        return merge_from_row(row)
    when = kb.now()
    with kb.db.transaction():
        affected_rel_ids: list[str] = []
        for item in loads(row["patch"], []):
            _restore_patch_item(kb, item, when)
            if item.get("kind") == "relation" and item.get("id"):
                affected_rel_ids.append(str(item["id"]))
        settled_keys: set[tuple[str, str, str]] = set()
        for rel_id in affected_rel_ids:
            rel_row = kb.store_ops.relations.get_current(rel_id)
            if rel_row is not None:
                key = (str(rel_row["type"]), str(rel_row["from_id"]), str(rel_row["to_id"]))
                if key not in settled_keys:
                    settled_keys.add(key)
                    kb._settle_endpoints(
                        rel_type=key[0],
                        from_id=key[1],
                        to_id=key[2],
                        when=when,
                    )
        kb.db.execute(
            "UPDATE ol_entity SET archived_at = NULL, merged_into = NULL, updated_at = ? WHERE namespace = ? AND id = ?",
            (when, kb.namespace, row["drop_id"]),
        )
        kb._record_entity_revision(row["drop_id"], when=when, event_time=when, invalidated_by="unmerge")
        revived = kb._entity(row["drop_id"], include_hidden=True)
        if revived:
            kb._touch_fts(revived)
        kept = kb._entity(row["keep_id"], include_hidden=True)
        if kept:
            kb._touch_fts(kept)
        kb.db.execute(
            "UPDATE ol_merge SET reverted_at = ? WHERE namespace = ? AND id = ?",
            (when, kb.namespace, merge_id),
        )
        if prevent_rematch:
            lo, hi = kb._non_duplicate_pair(row["keep_id"], row["drop_id"])
            kb.db.execute(
                """
                INSERT INTO ol_non_duplicate (namespace, left_id, right_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(namespace, left_id, right_id) DO UPDATE SET
                    reason = COALESCE(ol_non_duplicate.reason, excluded.reason)
                """,
                (kb.namespace, lo, hi, "unmerged", when),
            )
            kb._write_audit(
                stage="non_duplicate",
                target_id=f"{lo}|{hi}",
                tier_used="deterministic",
                model=None,
                verdict="rejected_duplicate",
                reason="unmerged",
                confidence=1.0,
                meta={"left": lo, "right": hi, "merge_id": merge_id},
                when=when,
            )
    return merge_from_row(
        kb.db.fetchone("SELECT * FROM ol_merge WHERE namespace = ? AND id = ?", (kb.namespace, merge_id))
    )
