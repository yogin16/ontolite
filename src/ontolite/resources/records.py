"""Preference, Decision, and Comment resources."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..models import (
    Comment,
    Decision,
    Entity,
    NotFoundError,
    Page,
    Preference,
    ValidationError,
    Warning,
    decision_id,
    dumps,
    preference_id,
    stored_id,
)
from ..rows import comment_from_row, decision_from_row, preference_from_row
from ._paging import cursor_decode, paginate_rows
from .._primitives import new_id as _new
from .._primitives import parse_time as _time
from .._primitives import parse_unit as _unit

if TYPE_CHECKING:
    from ..kb import KB


class _PreferenceResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def create(self, subject: str, key: str, value: str, **kwargs) -> Preference:
        """Record a new bi-temporal preference for `subject`."""
        when = self._kb.now()
        with self._kb.db.transaction():
            return self._create_from_spec(
                {
                    "subject": subject,
                    "key": key,
                    "value": value,
                    "stance": kwargs.get("stance") or "preference",
                    "strength": kwargs.get("strength"),
                    "about_entity": kwargs.get("about_entity"),
                    "event_time": kwargs.get("event_time"),
                    "id": kwargs.get("id"),
                },
                when,
                _time(kwargs.get("event_time"), "event_time") or when,
                [],
            )

    def _create_from_spec(self, spec: dict, when: str, event_time: str | None, warnings: list[Warning]) -> Preference:
        kb = self._kb
        stance = spec.get("stance") or "preference"
        if stance not in {"preference", "avoid"}:
            raise ValidationError("stance must be preference or avoid", code="invalid_stance", field="stance")
        strength = _unit(spec.get("strength"), "strength")
        subject_raw = spec["subject"] if isinstance(spec["subject"], Entity) else str(spec["subject"])
        subject, _, _ = kb._canonical(subject_raw)
        value_raw = spec["value"]
        if isinstance(value_raw, Entity):
            ensured = kb._ensure_ref(value_raw, when, kb.schema_mode, warnings, False)
            value = ensured[0] if ensured else value_raw.id
        else:
            value = str(value_raw)
            if ":" in value:
                ensured = kb._ensure_ref(value, when, kb.schema_mode, warnings, False)
                value = ensured[0] if ensured else value
        about = None
        if spec.get("about_entity"):
            about_raw = spec["about_entity"]
            if not isinstance(about_raw, Entity):
                about_raw = str(about_raw)
            ensured = kb._ensure_ref(about_raw, when, kb.schema_mode, warnings, False)
            about = ensured[0] if ensured else None
        if kb._entity_row(subject) is None:
            kb._ensure_ref(subject_raw, when, kb.schema_mode, warnings, False)
        pid = spec.get("id") or preference_id(subject, stance, str(spec["key"]), value)
        current = kb.db.fetchone(
            "SELECT * FROM ol_preference WHERE namespace = ? AND id = ? AND is_current = 1",
            (kb.namespace, pid),
        )
        if current and current["strength"] == strength and current["about_id"] == about and current["event_time"] == event_time and current["value"] == value:
            return preference_from_row(current)
        revision = 1 if current is None else current["revision"] + 1
        if current:
            kb.db.execute(
                """
                UPDATE ol_preference
                SET is_current = 0, invalidated_at = ?, invalidated_known_at = ?
                WHERE namespace = ? AND id = ? AND revision = ?
                """,
                (event_time, when, kb.namespace, pid, current["revision"]),
            )
        kb.db.execute(
            """
            INSERT INTO ol_preference (
                namespace, id, revision, subject_id, key, value, stance, strength, about_id,
                event_time, is_current, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (kb.namespace, pid, revision, subject, str(spec["key"]), value, stance, strength, about, event_time, when),
        )
        row = kb.db.fetchone(
            "SELECT * FROM ol_preference WHERE namespace = ? AND id = ? AND is_current = 1",
            (kb.namespace, pid),
        )
        return preference_from_row(row)

    def get(self, preference_id_: Any) -> Preference | None:
        """Fetch the active revision of a preference by record or id."""
        preference_id_ = stored_id(preference_id_, Preference)
        row = self._kb.db.fetchone(
            "SELECT * FROM ol_preference WHERE namespace = ? AND id = ? AND is_current = 1",
            (self._kb.namespace, preference_id_),
        )
        return preference_from_row(row) if row else None

    def update(self, preference_id_: Any, **kwargs) -> Preference:
        """Append a new revision to an existing preference."""
        preference_id_ = stored_id(preference_id_, Preference)
        current = self.get(preference_id_)
        if current is None:
            raise NotFoundError(f"{preference_id_} was not found", code="not_found", field="id")
        strength = current.strength
        about = current.about_entity
        event_time = current.event_time
        if "strength" in kwargs:
            strength = _unit(kwargs["strength"], "strength")
        if "about_entity" in kwargs:
            about_raw = kwargs["about_entity"]
            if isinstance(about_raw, Entity):
                ensured = self._kb._ensure_ref(about_raw, self._kb.now(), self._kb.schema_mode, [], False)
                about = ensured[0] if ensured else about_raw.id
            else:
                about = about_raw
        if "event_time" in kwargs:
            event_time = _time(kwargs["event_time"], "event_time")
        for field_name in kwargs.get("clear") or []:
            if field_name not in {"strength", "about_entity", "event_time"}:
                raise ValidationError(f"cannot clear {field_name}", code="invalid_field", field=field_name)
            if field_name == "strength":
                strength = None
            elif field_name == "about_entity":
                about = None
            else:
                event_time = None
        when = self._kb.now()
        with self._kb.db.transaction():
            return self._create_from_spec(
                {
                    "id": current.id,
                    "subject": current.subject,
                    "key": current.key,
                    "value": current.value,
                    "stance": current.stance,
                    "strength": strength,
                    "about_entity": about,
                    "event_time": event_time,
                },
                when,
                event_time,
                [],
            )

    def list(self, subject: str | None = None, limit: int = 50, cursor: str | None = None) -> Page:
        """Return a cursor-paginated `Page` of active preferences, optionally filtered by `subject`."""
        kb = self._kb
        clauses = ["namespace = ?", "is_current = 1"]
        params: list[Any] = [kb.namespace]
        if subject:
            eid, _, _ = kb._canonical(subject)
            clauses.append("subject_id = ?")
            params.append(eid)
        decoded = cursor_decode(cursor)
        if decoded:
            clauses.append("id > ?")
            params.append(decoded["id"])
        params.append(limit + 1)
        rows = kb.db.fetchall(
            f"SELECT * FROM ol_preference WHERE {' AND '.join(clauses)} ORDER BY id LIMIT ?",
            params,
        )
        return paginate_rows(rows, limit, preference_from_row)

    def versions(self, preference_id_: Any) -> list[Preference]:
        """Return all revisions of a preference or id, newest first."""
        preference_id_ = stored_id(preference_id_, Preference)
        rows = self._kb.db.fetchall(
            """
            SELECT * FROM ol_preference WHERE namespace = ? AND id = ? ORDER BY revision DESC
            """,
            (self._kb.namespace, preference_id_),
        )
        if not rows:
            raise NotFoundError(f"{preference_id_} was not found", code="not_found", field="id")
        return [preference_from_row(row) for row in rows]

    def delete(self, preference_id_: Any) -> None:
        """Non-destructively retire an active preference."""
        preference_id_ = stored_id(preference_id_, Preference)
        current = self.get(preference_id_)
        if current is None:
            raise NotFoundError(f"{preference_id_} was not found", code="not_found", field="id")
        when = self._kb.now()
        self._kb.db.execute(
            """
            UPDATE ol_preference
            SET is_current = 0, invalidated_at = ?, invalidated_known_at = ?
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (when, when, self._kb.namespace, current.id, current.revision),
        )


class _DecisionResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def create(self, title: str, **kwargs) -> Decision:
        """Record a new decision with optional actor, outcome, rationale, and alternatives."""
        when = self._kb.now()
        with self._kb.db.transaction():
            return self._create_from_spec(
                {"title": title, **kwargs},
                when,
                _time(kwargs.get("event_time"), "event_time") or when,
            )

    def _create_from_spec(self, spec: dict, when: str, event_time: str | None) -> Decision:
        kb = self._kb
        actor = spec.get("actor")
        if actor:
            actor_raw = actor if isinstance(actor, Entity) else str(actor)
            actor, _, _ = kb._canonical(actor_raw)
            if kb._entity_row(actor) is None:
                kb._ensure_ref(actor_raw, when, kb.schema_mode, [], False)
        outcome = spec.get("outcome_entity")
        if outcome:
            outcome_raw = outcome if isinstance(outcome, Entity) else str(outcome)
            ensured = kb._ensure_ref(outcome_raw, when, kb.schema_mode, [], False)
            outcome = ensured[0] if ensured else None
        alternatives = []
        for item in spec.get("alternative_entities") or []:
            item_raw = item if isinstance(item, Entity) else str(item)
            ensured = kb._ensure_ref(item_raw, when, kb.schema_mode, [], False)
            if ensured:
                alternatives.append(ensured[0])
        did = spec.get("id") or decision_id(actor, str(spec["title"]))
        existing = kb.db.fetchone(
            "SELECT * FROM ol_decision WHERE namespace = ? AND id = ?",
            (kb.namespace, did),
        )
        steps = list(spec.get("steps") or [])
        if existing:
            return decision_from_row(existing)
        kb.db.execute(
            """
            INSERT INTO ol_decision (
                namespace, id, title, actor_id, steps, rationale, summary, outcome_id,
                alternatives, status, event_time, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                kb.namespace,
                did,
                spec["title"],
                actor,
                dumps(steps),
                spec.get("rationale"),
                spec.get("summary"),
                outcome,
                dumps(alternatives),
                spec.get("status"),
                event_time,
                when,
                when,
            ),
        )
        row = kb.db.fetchone("SELECT * FROM ol_decision WHERE namespace = ? AND id = ?", (kb.namespace, did))
        return decision_from_row(row)

    def get(self, decision_id_: Any) -> Decision | None:
        """Fetch a decision by record or id."""
        decision_id_ = stored_id(decision_id_, Decision)
        row = self._kb.db.fetchone(
            "SELECT * FROM ol_decision WHERE namespace = ? AND id = ?",
            (self._kb.namespace, decision_id_),
        )
        return decision_from_row(row) if row else None

    def update(self, decision_id_: Any, **changes) -> Decision:
        """Update fields on an existing decision."""
        decision_id_ = stored_id(decision_id_, Decision)
        current = self.get(decision_id_)
        if current is None:
            raise NotFoundError(f"{decision_id_} was not found", code="not_found", field="id")
        when = self._kb.now()
        fields = {
            "title": current.title,
            "actor_id": current.actor,
            "steps": current.steps,
            "rationale": current.rationale,
            "summary": current.summary,
            "outcome_id": current.outcome_entity,
            "alternatives": current.alternative_entities,
            "status": current.status,
            "event_time": current.event_time,
        }
        mapping = {
            "title": "title",
            "actor": "actor_id",
            "steps": "steps",
            "rationale": "rationale",
            "summary": "summary",
            "outcome_entity": "outcome_id",
            "alternative_entities": "alternatives",
            "status": "status",
            "event_time": "event_time",
        }
        for key, column in mapping.items():
            if key in changes:
                fields[column] = changes[key]
        if isinstance(fields["actor_id"], Entity):
            fields["actor_id"], _, _ = self._kb._canonical(fields["actor_id"])
        if isinstance(fields["outcome_id"], Entity):
            ensured = self._kb._ensure_ref(fields["outcome_id"], when, self._kb.schema_mode, [], False)
            fields["outcome_id"] = ensured[0] if ensured else fields["outcome_id"].id
        if isinstance(fields["alternatives"], list):
            cleaned_alts = []
            for item in fields["alternatives"]:
                if isinstance(item, Entity):
                    ensured = self._kb._ensure_ref(item, when, self._kb.schema_mode, [], False)
                    if ensured:
                        cleaned_alts.append(ensured[0])
                else:
                    cleaned_alts.append(item)
            fields["alternatives"] = cleaned_alts
        if isinstance(fields["event_time"], str):
            fields["event_time"] = _time(fields["event_time"], "event_time")
        self._kb.db.execute(
            """
            UPDATE ol_decision
            SET title = ?, actor_id = ?, steps = ?, rationale = ?, summary = ?,
                outcome_id = ?, alternatives = ?, status = ?, event_time = ?, updated_at = ?
            WHERE namespace = ? AND id = ?
            """,
            (
                fields["title"],
                fields["actor_id"],
                dumps(fields["steps"] or []),
                fields["rationale"],
                fields["summary"],
                fields["outcome_id"],
                dumps(fields["alternatives"] or []),
                fields["status"],
                fields["event_time"],
                when,
                self._kb.namespace,
                decision_id_,
            ),
        )
        return self.get(decision_id_)  # type: ignore[return-value]

    def list(
        self,
        *,
        actor: str | None = None,
        status: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page:
        """Return a cursor-paginated `Page` of decisions, optionally filtered by actor or status."""
        kb = self._kb
        lim = int(limit or 50)
        clauses = ["namespace = ?"]
        params: list[Any] = [kb.namespace]
        if actor:
            eid, _, _ = kb._canonical(actor)
            clauses.append("actor_id = ?")
            params.append(eid)
        if status:
            clauses.append("status = ?")
            params.append(status)
        decoded = cursor_decode(cursor)
        if decoded:
            clauses.append("id > ?")
            params.append(decoded["id"])
        params.append(lim + 1)
        rows = kb.db.fetchall(
            f"SELECT * FROM ol_decision WHERE {' AND '.join(clauses)} ORDER BY id LIMIT ?",
            params,
        )
        return paginate_rows(rows, lim, decision_from_row)

    def delete(self, decision_id_: Any) -> None:
        """Delete a decision by record or id."""
        decision_id_ = stored_id(decision_id_, Decision)
        if self.get(decision_id_) is None:
            raise NotFoundError(f"{decision_id_} was not found", code="not_found", field="id")
        self._kb.db.execute(
            "DELETE FROM ol_decision WHERE namespace = ? AND id = ?",
            (self._kb.namespace, decision_id_),
        )


class _CommentResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def add(self, entity_id_: str, body: str, by: str | None = None) -> Comment:
        """Attach a free-text comment to an existing entity."""
        kb = self._kb
        eid, _, _ = kb._canonical(entity_id_)
        if kb._entity(eid) is None:
            raise NotFoundError(f"{eid} was not found", code="not_found", field="id")
        when = kb.now()
        comment_id = _new("comment")
        by_id = None
        if isinstance(by, Entity) or (isinstance(by, str) and ":" in by):
            by_id, _, _ = kb._canonical(by)
        elif by:
            by_id = by
        kb.db.execute(
            """
            INSERT INTO ol_comment (namespace, id, entity_id, body, by_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (kb.namespace, comment_id, eid, body, by_id, when),
        )
        return Comment(id=comment_id, entity_id=eid, body=body, by=by_id, at=when)

    def list(self, entity_id_: str | None = None, since: str | None = None, limit: int = 50, cursor: str | None = None) -> Page:
        """Return a cursor-paginated `Page` of comments, optionally filtered by entity or timestamp."""
        kb = self._kb
        clauses = ["namespace = ?"]
        params: list[Any] = [kb.namespace]
        if entity_id_:
            eid, _, _ = kb._canonical(entity_id_)
            clauses.append("entity_id = ?")
            params.append(eid)
        if since:
            clauses.append("created_at > ?")
            params.append(_time(since, "since"))
        decoded = cursor_decode(cursor)
        if decoded:
            clauses.append("id > ?")
            params.append(decoded["id"])
        params.append(limit + 1)
        rows = kb.db.fetchall(
            f"SELECT * FROM ol_comment WHERE {' AND '.join(clauses)} ORDER BY id LIMIT ?",
            params,
        )
        return paginate_rows(rows, limit, comment_from_row)

    def delete(self, comment_id: Any) -> None:
        """Delete a comment by record or id."""
        comment_id = stored_id(comment_id, Comment)
        row = self._kb.db.fetchone(
            "SELECT id FROM ol_comment WHERE namespace = ? AND id = ?",
            (self._kb.namespace, comment_id),
        )
        if row is None:
            raise NotFoundError(f"{comment_id} was not found", code="not_found", field="id")
        self._kb.db.execute(
            "DELETE FROM ol_comment WHERE namespace = ? AND id = ?",
            (self._kb.namespace, comment_id),
        )
