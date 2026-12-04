"""Internal backend-portable storage repository boundary (`StoreOps` & `SQLiteStoreOps`).

Isolates dialect-specific SQL (SQLite `json_extract`, `json_each`, FTS5, revision
tables, and partial indexes) behind focused domain operation interfaces so future
storage backends (e.g. Postgres, DuckDB) can plug in without modifying `KB`,
`Service`, `Actions`, `ObjectSet`, or stage pipelines.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .db import create_partial_index, create_type_view
from .models import dumps, loads, validate_ident
from .rows import relation_from_row


@runtime_checkable
class EntityStoreOps(Protocol):
    """Entity lookup, revision, FTS, and do-not-merge storage operations."""

    def get_row(self, entity_id: str) -> Any: ...
    def get_current_revision(self, entity_id: str) -> Any: ...
    def get_revisions(self, entity_id: str) -> list[Any]: ...
    def find_by_external_id(self, type_name: str, key: str, value: str) -> list[str]: ...
    def find_by_identity_fields(self, type_name: str, fields: list[tuple[str, Any]]) -> list[str]: ...
    def find_by_name_fold(self, type_name: str, fold: str) -> list[str]: ...
    def find_by_alias(self, type_name: str, fold: str, *, is_ascii: bool) -> list[str]: ...
    def list_active_by_type(self, type_name: str, *, limit: int = 500) -> list[Any]: ...
    def non_duplicate_partners(self, entity_id: str) -> set[str]: ...


@runtime_checkable
class RelationStoreOps(Protocol):
    """Bi-temporal relation rival lookup, certification, and revision storage operations."""

    def get_current(self, relation_id: str) -> Any: ...
    def get_revisions(self, relation_id: str) -> list[Any]: ...
    def fetch_active_rivals(self, rel_type: str, column: str, endpoint: str, exclude_id: str) -> list[Any]: ...
    def fetch_latest_by_endpoint(self, rel_type: str, column: str, endpoint: str) -> list[Any]: ...
    def retire_revision(
        self,
        relation_id: str,
        revision: int,
        *,
        invalidated_at: str,
        invalidated_by: str,
        when: str,
    ) -> None: ...
    def append_restored_revision(self, row: Any, *, when: str) -> int: ...
    def append_retired_revision(
        self,
        row: Any,
        *,
        invalidated_at: str,
        invalidated_by: str,
        when: str,
    ) -> int: ...
    def certify_revision(self, relation_id: str, revision: int, *, by: str, when: str) -> None: ...
    def uncertify_revision(self, relation_id: str, revision: int, *, when: str) -> None: ...


@runtime_checkable
class SchemaStoreOps(Protocol):
    """Catalog metadata, partial index, and typed SQL view storage operations."""

    def get_meta(self, key: str, default: Any = None) -> Any: ...
    def set_meta(self, key: str, value: Any) -> None: ...
    def delete_meta(self, key: str) -> None: ...
    def create_partial_index(self, type_name: str, field_name: str) -> None: ...
    def create_type_view(self, type_name: str, fields: list[str]) -> str: ...
    def delete_entity_type(self, name: str) -> None: ...
    def delete_relation_type(self, rel_type: str) -> None: ...


@runtime_checkable
class RecordStoreOps(Protocol):
    """Audit and auxiliary namespace metadata operations."""

    def write_audit(
        self,
        *,
        audit_id: str,
        stage: str,
        target_id: str | None,
        tier_used: str,
        model: str | None,
        verdict: str,
        reason: str | None,
        confidence: float,
        meta: dict[str, Any] | None,
        when: str,
    ) -> None: ...


@runtime_checkable
class SearchStoreOps(Protocol):
    """Full-text and cached vector search storage operations."""

    def fts_entity(self, entity_id: str, text: str) -> None: ...
    def fts_delete_entity(self, entity_id: str) -> None: ...
    def get_embedding(self, target_kind: str, target_id: str, model: str) -> list[float] | None: ...
    def put_embedding(
        self,
        target_kind: str,
        target_id: str,
        model: str,
        vector: list[float],
        text_hash: str,
        when: str,
    ) -> None: ...


@runtime_checkable
class StoreOps(Protocol):
    """Unified repository facade exposed by a storage backend."""

    entities: EntityStoreOps
    relations: RelationStoreOps
    schema: SchemaStoreOps
    records: RecordStoreOps
    search: SearchStoreOps


class SQLiteEntityOps:
    """SQLite implementation of `EntityStoreOps`."""

    def __init__(self, db: Any, namespace: str):
        self._db = db
        self._ns = namespace

    def get_row(self, entity_id: str) -> Any:
        """Fetch raw `ol_entity` row by id."""
        return self._db.fetchone(
            "SELECT * FROM ol_entity WHERE namespace = ? AND id = ?",
            (self._ns, entity_id),
        )

    def get_current_revision(self, entity_id: str) -> Any:
        """Fetch current `ol_entity_revision` row for `entity_id`."""
        return self._db.fetchone(
            """
            SELECT * FROM ol_entity_revision
            WHERE namespace = ? AND id = ? AND is_current = 1
            """,
            (self._ns, entity_id),
        )

    def get_revisions(self, entity_id: str) -> list[Any]:
        """Fetch all `ol_entity_revision` rows for `entity_id` newest first."""
        return self._db.fetchall(
            """
            SELECT * FROM ol_entity_revision
            WHERE namespace = ? AND id = ?
            ORDER BY revision DESC
            """,
            (self._ns, entity_id),
        )

    def find_by_external_id(self, type_name: str, key: str, value: str) -> list[str]:
        """Return active entity IDs of `type_name` matching `external_ids[key] == value`."""
        ident = validate_ident(str(key), what="external_id")
        rows = self._db.fetchall(
            f"""
            SELECT id FROM ol_entity
            WHERE namespace = ? AND type = ? AND archived_at IS NULL AND merged_into IS NULL
              AND json_extract(external_ids, '$.{ident}') = ?
            ORDER BY id
            """,
            (self._ns, type_name, str(value)),
        )
        return [row["id"] for row in rows]

    def find_by_identity_fields(self, type_name: str, fields: list[tuple[str, Any]]) -> list[str]:
        """Return active entity IDs of `type_name` matching all `(field, value)` pairs."""
        if not fields:
            return []
        conds: list[str] = []
        params: list[Any] = [self._ns, type_name]
        for field_name, raw_val in fields:
            ident = validate_ident(str(field_name), what="field")
            sql_val = (1 if raw_val else 0) if isinstance(raw_val, bool) else raw_val
            conds.append(f"json_extract(props, '$.{ident}') = ?")
            params.append(sql_val)
        rows = self._db.fetchall(
            f"""
            SELECT id FROM ol_entity
            WHERE namespace = ? AND type = ? AND archived_at IS NULL AND merged_into IS NULL
              AND {' AND '.join(conds)}
            ORDER BY id
            """,
            params,
        )
        return [row["id"] for row in rows]

    def find_by_name_fold(self, type_name: str, fold: str) -> list[str]:
        """Return active entity IDs of `type_name` matching folded name."""
        rows = self._db.fetchall(
            """
            SELECT id FROM ol_entity
            WHERE namespace = ? AND type = ? AND name_fold = ?
              AND archived_at IS NULL AND merged_into IS NULL
            ORDER BY id
            """,
            (self._ns, type_name, fold),
        )
        return [row["id"] for row in rows]

    def find_by_alias(self, type_name: str, fold: str, *, is_ascii: bool) -> list[str]:
        """Return active entity IDs of `type_name` containing `fold` in `aliases`."""
        if is_ascii:
            rows = self._db.fetchall(
                """
                SELECT id FROM ol_entity
                WHERE namespace = ? AND type = ? AND archived_at IS NULL AND merged_into IS NULL
                  AND EXISTS (SELECT 1 FROM json_each(aliases) WHERE lower(value) = ?)
                ORDER BY id
                """,
                (self._ns, type_name, fold),
            )
            return [row["id"] for row in rows]
        found: list[str] = []
        for row in self._db.fetchall(
            """
            SELECT id, aliases FROM ol_entity
            WHERE namespace = ? AND type = ? AND archived_at IS NULL AND merged_into IS NULL
            ORDER BY id
            """,
            (self._ns, type_name),
        ):
            aliases = [str(item).casefold() for item in loads(row["aliases"], [])]
            if fold in aliases:
                found.append(row["id"])
        return found

    def list_active_by_type(self, type_name: str, *, limit: int = 500) -> list[Any]:
        """Return up to `limit` active non-merged entity rows of `type_name`."""
        return self._db.fetchall(
            """
            SELECT * FROM ol_entity
            WHERE namespace = ? AND type = ? AND archived_at IS NULL AND merged_into IS NULL
            ORDER BY id
            LIMIT ?
            """,
            (self._ns, type_name, limit),
        )

    def non_duplicate_partners(self, entity_id: str) -> set[str]:
        """Return all entity IDs locked as non-duplicates with `entity_id`."""
        rows = self._db.fetchall(
            """
            SELECT left_id, right_id FROM ol_non_duplicate
            WHERE namespace = ? AND (left_id = ? OR right_id = ?)
            """,
            (self._ns, entity_id, entity_id),
        )
        partners: set[str] = set()
        for row in rows:
            partners.add(row["right_id"] if row["left_id"] == entity_id else row["left_id"])
        return partners


class SQLiteRelationOps:
    """SQLite implementation of `RelationStoreOps`."""

    def __init__(self, db: Any, namespace: str):
        self._db = db
        self._ns = namespace

    def get_current(self, relation_id: str) -> Any:
        """Fetch current active `ol_relation` row by id."""
        return self._db.fetchone(
            """
            SELECT * FROM ol_relation
            WHERE namespace = ? AND id = ? AND is_current = 1
            """,
            (self._ns, relation_id),
        )

    def get_revisions(self, relation_id: str) -> list[Any]:
        """Fetch all `ol_relation` revisions for `relation_id` newest first."""
        return self._db.fetchall(
            """
            SELECT * FROM ol_relation
            WHERE namespace = ? AND id = ?
            ORDER BY revision DESC
            """,
            (self._ns, relation_id),
        )

    def fetch_active_rivals(self, rel_type: str, column: str, endpoint: str, exclude_id: str) -> list[Any]:
        """Fetch active relations sharing `(rel_type, column=endpoint)` excluding `exclude_id`."""
        if column not in {"from_id", "to_id"}:
            raise ValueError(f"invalid relation endpoint column: {column}")
        rows = self._db.fetchall(
            f"""
            SELECT * FROM ol_relation
            WHERE namespace = ? AND is_current = 1 AND type = ? AND {column} = ? AND id != ?
            ORDER BY id
            """,
            (self._ns, rel_type, endpoint, exclude_id),
        )
        return [relation_from_row(row) for row in rows]

    def fetch_latest_by_endpoint(self, rel_type: str, column: str, endpoint: str) -> list[Any]:
        """Fetch the latest revision row of every relation at `(rel_type, column=endpoint)`."""
        if column not in {"from_id", "to_id"}:
            raise ValueError(f"invalid relation endpoint column: {column}")
        rows = self._db.fetchall(
            f"""
            SELECT * FROM ol_relation
            WHERE namespace = ? AND type = ? AND {column} = ?
            ORDER BY id, revision DESC
            """,
            (self._ns, rel_type, endpoint),
        )
        latest: list[Any] = []
        seen: set[str] = set()
        for row in rows:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            latest.append(row)
        return latest

    def retire_revision(
        self,
        relation_id: str,
        revision: int,
        *,
        invalidated_at: str,
        invalidated_by: str,
        when: str,
    ) -> None:
        """Stamp bi-temporal retirement fields on a single relation revision."""
        self._db.execute(
            """
            UPDATE ol_relation
            SET is_current = 0, invalidated_at = ?, invalidated_by = ?, invalidated_known_at = ?
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (invalidated_at, invalidated_by, when, self._ns, relation_id, revision),
        )

    def append_restored_revision(self, row: Any, *, when: str) -> int:
        """Append a new current revision restoring a previously superseded relation without mutating history."""
        new_rev = int(row["revision"]) + 1
        self._db.execute(
            """
            INSERT INTO ol_relation (
                namespace, id, revision, from_id, type, to_id, props, event_time,
                is_current, invalidated_by, invalidated_at, invalidated_known_at,
                certified_by, certified_at, uncertified_at, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL, NULL, ?, ?, ?, ?, ?)
            """,
            (
                self._ns,
                row["id"],
                new_rev,
                row["from_id"],
                row["type"],
                row["to_id"],
                row["props"],
                row["event_time"],
                row["certified_by"],
                row["certified_at"],
                row["uncertified_at"],
                row["confidence"],
                when,
            ),
        )
        return new_rev

    def append_retired_revision(
        self,
        row: Any,
        *,
        invalidated_at: str,
        invalidated_by: str,
        when: str,
    ) -> int:
        """Append a new retired revision updating the superseding displacer while keeping prior history immutable."""
        new_rev = int(row["revision"]) + 1
        self._db.execute(
            """
            INSERT INTO ol_relation (
                namespace, id, revision, from_id, type, to_id, props, event_time,
                is_current, invalidated_by, invalidated_at, invalidated_known_at,
                certified_by, certified_at, uncertified_at, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self._ns,
                row["id"],
                new_rev,
                row["from_id"],
                row["type"],
                row["to_id"],
                row["props"],
                row["event_time"],
                invalidated_by,
                invalidated_at,
                when,
                row["certified_by"],
                row["certified_at"],
                row["uncertified_at"],
                row["confidence"],
                when,
            ),
        )
        return new_rev

    def certify_revision(self, relation_id: str, revision: int, *, by: str, when: str) -> None:
        """Stamp `certified_by` lock on a specific relation revision."""
        self._db.execute(
            """
            UPDATE ol_relation
            SET certified_by = ?, certified_at = ?, uncertified_at = NULL
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (by, when, self._ns, relation_id, revision),
        )

    def uncertify_revision(self, relation_id: str, revision: int, *, when: str) -> None:
        """Clear `certified_by` lock and stamp `uncertified_at` on a specific relation revision."""
        self._db.execute(
            """
            UPDATE ol_relation
            SET certified_by = NULL, certified_at = NULL, uncertified_at = ?
            WHERE namespace = ? AND id = ? AND revision = ?
            """,
            (when, self._ns, relation_id, revision),
        )


class SQLiteSchemaOps:
    """SQLite implementation of `SchemaStoreOps`."""

    def __init__(self, db: Any, namespace: str):
        self._db = db
        self._ns = namespace

    def get_meta(self, key: str, default: Any = None) -> Any:
        """Read a JSON-encoded key from `ol_meta`."""
        row = self._db.fetchone(
            "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
            (self._ns, key),
        )
        return loads(row["value"], default) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        """Upsert a JSON-encoded key into `ol_meta`."""
        self._db.execute(
            """
            INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
            ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
            """,
            (self._ns, key, dumps(value)),
        )

    def delete_meta(self, key: str) -> None:
        """Delete a key from `ol_meta`."""
        self._db.execute(
            "DELETE FROM ol_meta WHERE namespace = ? AND key = ?",
            (self._ns, key),
        )

    def create_partial_index(self, type_name: str, field_name: str) -> None:
        """Materialize a partial expression index on `ol_entity`."""
        create_partial_index(self._db, type_name, field_name)

    def create_type_view(self, type_name: str, fields: list[str]) -> str:
        """Materialize a namespace-scoped read-only SQL `VIEW` for `type_name`."""
        return create_type_view(self._db, type_name, fields)

    def delete_entity_type(self, name: str) -> None:
        """Delete an entity type catalog entry."""
        self._db.execute(
            "DELETE FROM ol_entity_type WHERE namespace = ? AND name = ?",
            (self._ns, name),
        )

    def delete_relation_type(self, rel_type: str) -> None:
        """Delete a relation type catalog entry."""
        self._db.execute(
            "DELETE FROM ol_relation_type WHERE namespace = ? AND type = ?",
            (self._ns, rel_type),
        )


class SQLiteRecordOps:
    """SQLite implementation of `RecordStoreOps`."""

    def __init__(self, db: Any, namespace: str):
        self._db = db
        self._ns = namespace

    def write_audit(
        self,
        *,
        audit_id: str,
        stage: str,
        target_id: str | None,
        tier_used: str,
        model: str | None,
        verdict: str,
        reason: str | None,
        confidence: float,
        meta: dict[str, Any] | None,
        when: str,
    ) -> None:
        """Insert a structured audit row into `ol_audit`."""
        self._db.execute(
            """
            INSERT INTO ol_audit (
                namespace, id, stage, target_id, tier_used, model, verdict, reason, confidence, meta, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self._ns,
                audit_id,
                stage,
                target_id,
                tier_used,
                model,
                verdict,
                reason,
                confidence,
                dumps(meta or {}),
                when,
            ),
        )


class SQLiteSearchOps:
    """SQLite implementation of `SearchStoreOps`."""

    def __init__(self, db: Any, namespace: str):
        self._db = db
        self._ns = namespace

    def fts_entity(self, entity_id: str, text: str) -> None:
        """Upsert entity document text into the SQLite FTS5 index."""
        self._db.fts_entity(entity_id, text)

    def fts_delete_entity(self, entity_id: str) -> None:
        """Remove an entity from the SQLite FTS5 index."""
        self._db.fts_delete_entity(entity_id)

    def get_embedding(self, target_kind: str, target_id: str, model: str) -> list[float] | None:
        """Fetch a cached JSON embedding vector if present."""
        row = self._db.fetchone(
            """
            SELECT vector FROM ol_embedding
            WHERE namespace = ? AND target_kind = ? AND target_id = ? AND model = ?
            """,
            (self._ns, target_kind, target_id, model),
        )
        if row is None:
            return None
        vec = loads(row["vector"], None)
        return list(vec) if isinstance(vec, list) else None

    def put_embedding(
        self,
        target_kind: str,
        target_id: str,
        model: str,
        vector: list[float],
        text_hash: str,
        when: str,
    ) -> None:
        """Upsert a cached JSON embedding vector."""
        self._db.execute(
            """
            INSERT INTO ol_embedding (namespace, target_kind, target_id, model, dim, vector, text_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace, target_kind, target_id, model) DO UPDATE SET
                dim = excluded.dim,
                vector = excluded.vector,
                text_hash = excluded.text_hash,
                created_at = excluded.created_at
            """,
            (self._ns, target_kind, target_id, model, len(vector), dumps(vector), text_hash, when),
        )


class SQLiteStoreOps:
    """Default SQLite repository container implementing `StoreOps`."""

    def __init__(self, db: Any, namespace: str):
        self.entities = SQLiteEntityOps(db, namespace)
        self.relations = SQLiteRelationOps(db, namespace)
        self.schema = SQLiteSchemaOps(db, namespace)
        self.records = SQLiteRecordOps(db, namespace)
        self.search = SQLiteSearchOps(db, namespace)


__all__ = [
    "EntityStoreOps",
    "RecordStoreOps",
    "RelationStoreOps",
    "SQLiteEntityOps",
    "SQLiteRecordOps",
    "SQLiteRelationOps",
    "SQLiteSchemaOps",
    "SQLiteSearchOps",
    "SQLiteStoreOps",
    "SchemaStoreOps",
    "SearchStoreOps",
    "StoreOps",
]
