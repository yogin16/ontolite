"""SQLite connection, DDL, namespace views, and read-only SQL sandboxing."""

from __future__ import annotations

import hashlib
import sqlite3
import sys
from contextlib import contextmanager
from typing import Any, Iterator

from .models import ValidationError, validate_ident, validate_namespace

IN_CHUNK_SIZE = 500


def _allow_all(*_args: Any) -> int:
    return sqlite3.SQLITE_OK

_BASE_TEMP_VIEWS = frozenset({"entities", "relations", "preferences", "decisions", "comments", "sources"})
_SAFE_TVFS = frozenset({"json_each", "json_tree"})
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "load_extension",
        "sqlite_compileoption_get",
        "sqlite_compileoption_used",
        "sqlite_source_id",
        "sqlite_version",
        "sqlite_offset",
    }
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ol_meta (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (namespace, key)
);

CREATE TABLE IF NOT EXISTS ol_entity (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    name_fold TEXT NOT NULL,
    domain TEXT,
    aliases TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(aliases)),
    props TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(props)),
    external_ids TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(external_ids)),
    source_times TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(source_times)),
    prop_meta TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(prop_meta)),
    relevance REAL,
    usage_count INTEGER NOT NULL DEFAULT 0,
    usage_at TEXT,
    archived_at TEXT,
    merged_into TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id)
);
CREATE INDEX IF NOT EXISTS ol_entity_by_type ON ol_entity(namespace, type);
CREATE INDEX IF NOT EXISTS ol_entity_name ON ol_entity(namespace, type, name_fold);
CREATE INDEX IF NOT EXISTS ol_entity_updated ON ol_entity(namespace, updated_at);

CREATE TABLE IF NOT EXISTS ol_relation (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    from_id TEXT NOT NULL,
    type TEXT NOT NULL,
    to_id TEXT NOT NULL,
    props TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(props)),
    event_time TEXT,
    is_current INTEGER NOT NULL,
    invalidated_by TEXT,
    invalidated_at TEXT,
    invalidated_known_at TEXT,
    certified_by TEXT,
    certified_at TEXT,
    uncertified_at TEXT,
    confidence REAL NOT NULL DEFAULT 1.0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id, revision)
);
CREATE INDEX IF NOT EXISTS ol_rel_from ON ol_relation(namespace, from_id, is_current);
CREATE INDEX IF NOT EXISTS ol_rel_to ON ol_relation(namespace, to_id, is_current);
CREATE INDEX IF NOT EXISTS ol_rel_type ON ol_relation(namespace, type, is_current);
CREATE INDEX IF NOT EXISTS ol_rel_created ON ol_relation(namespace, created_at);

CREATE TABLE IF NOT EXISTS ol_preference (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    subject_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    stance TEXT NOT NULL,
    strength REAL,
    about_id TEXT,
    event_time TEXT,
    is_current INTEGER NOT NULL,
    invalidated_at TEXT,
    invalidated_known_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id, revision)
);
CREATE INDEX IF NOT EXISTS ol_pref_subject ON ol_preference(namespace, subject_id, is_current);

CREATE TABLE IF NOT EXISTS ol_decision (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    title TEXT NOT NULL,
    actor_id TEXT,
    steps TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(steps)),
    rationale TEXT,
    summary TEXT,
    outcome_id TEXT,
    alternatives TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(alternatives)),
    status TEXT,
    event_time TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id)
);

CREATE TABLE IF NOT EXISTS ol_comment (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    body TEXT NOT NULL,
    by_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id)
);
CREATE INDEX IF NOT EXISTS ol_comment_entity ON ol_comment(namespace, entity_id, created_at);

CREATE TABLE IF NOT EXISTS ol_source (
    namespace TEXT NOT NULL,
    source_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, source_id)
);

CREATE TABLE IF NOT EXISTS ol_source_version (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    text TEXT NOT NULL,
    search_text TEXT,
    content_hash TEXT NOT NULL,
    event_time TEXT,
    metadata TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    created_at TEXT NOT NULL,
    replaced_at TEXT,
    PRIMARY KEY (namespace, id)
);
CREATE INDEX IF NOT EXISTS ol_source_version_src ON ol_source_version(namespace, source_id, created_at);

CREATE TABLE IF NOT EXISTS ol_chunk (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    search_text TEXT,
    PRIMARY KEY (namespace, id)
);

CREATE TABLE IF NOT EXISTS ol_evidence (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    chunk_id TEXT,
    quote TEXT,
    confidence REAL NOT NULL DEFAULT 1.0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id)
);
CREATE INDEX IF NOT EXISTS ol_evidence_target ON ol_evidence(namespace, target_kind, target_id);
CREATE INDEX IF NOT EXISTS ol_evidence_chunk ON ol_evidence(namespace, chunk_id);

CREATE TABLE IF NOT EXISTS ol_entity_type (
    namespace TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    aliases TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(aliases)),
    synonyms TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(synonyms)),
    props TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(props)),
    required TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(required)),
    definitions TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(definitions)),
    parent TEXT,
    indexed TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(indexed)),
    survivorship TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(survivorship)),
    PRIMARY KEY (namespace, name)
);

CREATE TABLE IF NOT EXISTS ol_relation_type (
    namespace TEXT NOT NULL,
    type TEXT NOT NULL,
    description TEXT,
    from_types TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(from_types)),
    to_types TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(to_types)),
    from_max INTEGER,
    to_max INTEGER,
    synonyms TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(synonyms)),
    PRIMARY KEY (namespace, type)
);

CREATE TABLE IF NOT EXISTS ol_merge (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    keep_id TEXT NOT NULL,
    drop_id TEXT NOT NULL,
    reason TEXT,
    patch TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(patch)),
    created_at TEXT NOT NULL,
    reverted_at TEXT,
    PRIMARY KEY (namespace, id)
);

CREATE TABLE IF NOT EXISTS ol_ingest (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    event_time TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id)
);

CREATE TABLE IF NOT EXISTS ol_audit (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    stage TEXT NOT NULL,
    target_id TEXT,
    tier_used TEXT NOT NULL,
    model TEXT,
    verdict TEXT NOT NULL,
    reason TEXT,
    confidence REAL,
    meta TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(meta)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id)
);
CREATE INDEX IF NOT EXISTS ol_audit_stage ON ol_audit(namespace, stage, created_at);
CREATE INDEX IF NOT EXISTS ol_audit_target ON ol_audit(namespace, target_id, created_at);

CREATE TABLE IF NOT EXISTS ol_embedding (
    namespace TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    model TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    vector TEXT NOT NULL CHECK (json_valid(vector)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, entity_id, model)
);
CREATE INDEX IF NOT EXISTS ol_embedding_hash ON ol_embedding(namespace, model, content_hash);

CREATE TABLE IF NOT EXISTS ol_non_duplicate (
    namespace TEXT NOT NULL,
    left_id TEXT NOT NULL,
    right_id TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, left_id, right_id),
    CHECK (left_id < right_id)
);

CREATE TABLE IF NOT EXISTS ol_entity_revision (
    namespace TEXT NOT NULL,
    id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    domain TEXT,
    aliases TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(aliases)),
    props TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(props)),
    external_ids TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(external_ids)),
    source_times TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(source_times)),
    prop_meta TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(prop_meta)),
    event_time TEXT,
    is_current INTEGER NOT NULL,
    invalidated_at TEXT,
    invalidated_known_at TEXT,
    invalidated_by TEXT,
    archived_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id, revision)
);
CREATE INDEX IF NOT EXISTS ol_entity_rev_current ON ol_entity_revision(namespace, id, is_current);
CREATE INDEX IF NOT EXISTS ol_entity_rev_created ON ol_entity_revision(namespace, created_at);

CREATE TABLE IF NOT EXISTS ol_media_blob (
    namespace TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    encoding TEXT NOT NULL DEFAULT 'zlib',
    size_bytes INTEGER NOT NULL,
    stored_bytes INTEGER NOT NULL,
    data BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (namespace, sha256)
);

CREATE VIRTUAL TABLE IF NOT EXISTS ol_entity_fts USING fts5(
    entity_id UNINDEXED,
    namespace UNINDEXED,
    body,
    tokenize = 'porter unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS ol_chunk_fts USING fts5(
    chunk_id UNINDEXED,
    namespace UNINDEXED,
    body,
    tokenize = 'porter unicode61'
);
"""


def chunked(items: list[Any], size: int = IN_CHUNK_SIZE) -> Iterator[list[Any]]:
    """Yield slices of at most `size` items to stay below SQLITE_MAX_VARIABLE_NUMBER."""
    step = max(1, int(size))
    for start in range(0, len(items), step):
        yield items[start : start + step]


def namespace_ident(namespace: str) -> str:
    """Convert a validated namespace into a safe, collision-free SQL identifier."""
    validate_namespace(namespace)
    if "-" not in namespace:
        return validate_ident(namespace, what="namespace")
    digest = hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:6]
    safe = f"{namespace.replace('-', '_')}_{digest}"
    return validate_ident(safe, what="namespace")


class Database:
    def __init__(self, path: str, namespace: str):
        self.path = path
        self.namespace = validate_namespace(namespace)
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self._depth = 0
        self._on_commit: Any = None
        self._on_rollback: Any = None
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        self.conn.executescript(SCHEMA_SQL)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(ol_entity)")}
        if "source_times" not in columns:
            self.conn.execute("ALTER TABLE ol_entity ADD COLUMN source_times TEXT NOT NULL DEFAULT '{}'")
        if "prop_meta" not in columns:
            self.conn.execute("ALTER TABLE ol_entity ADD COLUMN prop_meta TEXT NOT NULL DEFAULT '{}'")
        et_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(ol_entity_type)")}
        if "survivorship" not in et_columns:
            self.conn.execute("ALTER TABLE ol_entity_type ADD COLUMN survivorship TEXT NOT NULL DEFAULT '{}'")
        self.conn.execute(
            """
            INSERT OR IGNORE INTO ol_entity_revision (
                namespace, id, revision, type, name, domain, aliases, props,
                external_ids, source_times, prop_meta, event_time, is_current,
                invalidated_at, invalidated_known_at, invalidated_by, archived_at, created_at
            )
            SELECT
                e.namespace, e.id, 1, e.type, e.name, e.domain, e.aliases, e.props,
                e.external_ids, e.source_times, e.prop_meta, e.created_at, 1,
                NULL, NULL, NULL, e.archived_at, e.created_at
            FROM ol_entity e
            WHERE NOT EXISTS (
                SELECT 1 FROM ol_entity_revision r
                WHERE r.namespace = e.namespace AND r.id = e.id
            )
            """
        )
        self.conn.execute("PRAGMA user_version=6")
        self.install_views()

    def close(self) -> None:
        self.conn.close()

    def backup(self, dest: str) -> str:
        target_path = str(dest or "").strip()
        if not target_path:
            raise ValueError("backup path is required")
        target = sqlite3.connect(target_path)
        try:
            self.conn.backup(target)
        finally:
            target.close()
        return target_path

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def fetchone(self, sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self.conn.execute("BEGIN IMMEDIATE")
        self._depth = 1
        committed = False
        try:
            yield
            self.conn.execute("COMMIT")
            committed = True
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0
            if committed:
                if self._on_commit is not None:
                    self._on_commit()
            elif self._on_rollback is not None:
                self._on_rollback()

    def allowed_views(self) -> set[str]:
        """Views safe to read via kb.sql() for this namespace."""
        allowed = set(_BASE_TEMP_VIEWS)
        existing = {
            row["name"]
            for row in self.fetchall("SELECT name FROM sqlite_master WHERE type = 'view'")
        }
        for row in self.fetchall(
            "SELECT name FROM ol_entity_type WHERE namespace = ?",
            (self.namespace,),
        ):
            candidate = view_name(row["name"], self.namespace)
            if candidate in existing:
                allowed.add(candidate)
        return allowed

    @contextmanager
    def readonly_authorizer(self, allowed_views: set[str] | None = None) -> Iterator[None]:
        """Install an airtight SQLite authorizer allowing read-only SELECT over namespace views."""
        views = {name.lower() for name in (allowed_views if allowed_views is not None else self.allowed_views())}

        def _authorizer(action: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION:
                func = str(arg2 or "").lower()
                if func in _FORBIDDEN_FUNCTIONS:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ:
                table = str(arg1 or "").lower()
                src = str(source).lower() if source else None
                if src is None:
                    if table in views or table in _SAFE_TVFS:
                        return sqlite3.SQLITE_OK
                    return sqlite3.SQLITE_DENY
                if src in views and (table.startswith("ol_") or table in views or table in _SAFE_TVFS):
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_DENY

        self.conn.set_authorizer(_authorizer)
        try:
            yield
        finally:
            if sys.version_info >= (3, 11):
                self.conn.set_authorizer(None)
            else:
                self.conn.set_authorizer(_allow_all)

    def execute_readonly(self, statement: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        text = statement.strip()
        if text.endswith(";"):
            text = text[:-1].strip()
        if ";" in text:
            raise ValidationError("one statement only", code="multiple_statements")
        if not text:
            raise ValidationError("sql statement is empty", code="invalid_sql")
        views = self.allowed_views()
        try:
            with self.readonly_authorizer(views):
                cursor = self.conn.execute(text, tuple(params or ()))
                if cursor.description is None:
                    return []
                columns = [item[0] for item in cursor.description]
                return [dict(zip(columns, row)) for row in cursor.fetchall()]
        except sqlite3.DatabaseError as exc:
            raise ValidationError(
                f"sql is limited to read-only queries on this namespace: {exc}",
                code="invalid_sql",
            ) from exc

    def install_views(self) -> None:
        ns = self.namespace.replace("'", "''")
        script = f"""
        DROP VIEW IF EXISTS entities;
        CREATE TEMP VIEW entities AS
            SELECT id, type, name, domain, aliases, props, external_ids, source_times, prop_meta,
                   relevance, usage_count, created_at, updated_at, archived_at
            FROM ol_entity
            WHERE namespace = '{ns}' AND archived_at IS NULL AND merged_into IS NULL;

        DROP VIEW IF EXISTS relations;
        CREATE TEMP VIEW relations AS
            SELECT id, revision, from_id AS from_entity, type, to_id AS to_entity,
                   props, event_time, certified_by, certified_at, confidence, created_at
            FROM ol_relation
            WHERE namespace = '{ns}' AND is_current = 1;

        DROP VIEW IF EXISTS preferences;
        CREATE TEMP VIEW preferences AS
            SELECT id, revision, subject_id AS subject, key, value, stance, strength,
                   about_id AS about_entity, event_time, created_at
            FROM ol_preference
            WHERE namespace = '{ns}' AND is_current = 1;

        DROP VIEW IF EXISTS decisions;
        CREATE TEMP VIEW decisions AS
            SELECT id, title, actor_id AS actor, steps, rationale, summary,
                   outcome_id AS outcome_entity, alternatives AS alternative_entities,
                   status, event_time, created_at, updated_at
            FROM ol_decision
            WHERE namespace = '{ns}';

        DROP VIEW IF EXISTS comments;
        CREATE TEMP VIEW comments AS
            SELECT id, entity_id, body, by_id AS by, created_at AS at
            FROM ol_comment
            WHERE namespace = '{ns}';

        DROP VIEW IF EXISTS sources;
        CREATE TEMP VIEW sources AS
            SELECT source_id, created_at
            FROM ol_source
            WHERE namespace = '{ns}';
        """
        self.conn.executescript(script)

    def fts_entity(self, entity_id: str, body: str | None) -> None:
        self.execute(
            "DELETE FROM ol_entity_fts WHERE entity_id = ? AND namespace = ?",
            (entity_id, self.namespace),
        )
        if body:
            self.execute(
                "INSERT INTO ol_entity_fts(entity_id, namespace, body) VALUES (?, ?, ?)",
                (entity_id, self.namespace, body),
            )

    def fts_chunk(self, chunk_id: str, body: str | None) -> None:
        self.execute(
            "DELETE FROM ol_chunk_fts WHERE chunk_id = ? AND namespace = ?",
            (chunk_id, self.namespace),
        )
        if body:
            self.execute(
                "INSERT INTO ol_chunk_fts(chunk_id, namespace, body) VALUES (?, ?, ?)",
                (chunk_id, self.namespace, body),
            )


def index_name(namespace: str, type_name: str, field_name: str) -> str:
    ns_ident = namespace_ident(namespace)
    validate_ident(type_name, what="type")
    validate_ident(field_name, what="field")
    name = f"idx_{ns_ident}_{type_name}_{field_name}"
    return validate_ident(name, what="index")


def view_name(type_name: str, namespace: str = "default") -> str:
    validate_ident(type_name, what="type")
    if namespace == "default":
        return validate_ident("v_" + type_name.lower(), what="view")
    ns_ident = namespace_ident(namespace).lower()
    return validate_ident(f"v_{ns_ident}_{type_name.lower()}", what="view")


def create_partial_index(db: Database, type_name: str, field_name: str) -> None:
    name = index_name(db.namespace, type_name, field_name)
    ns = db.namespace.replace("'", "''")
    kind = type_name.replace("'", "''")
    path = "$." + validate_ident(field_name, what="field")
    db.execute(
        f"""
        CREATE INDEX IF NOT EXISTS {name}
        ON ol_entity (json_extract(props, '{path}'))
        WHERE namespace = '{ns}' AND type = '{kind}' AND archived_at IS NULL
        """
    )


def create_type_view(db: Database, type_name: str, fields: list[str]) -> None:
    view = view_name(type_name, db.namespace)
    ns = db.namespace.replace("'", "''")
    kind = type_name.replace("'", "''")
    columns = ["id", "name", "domain"]
    for field_name in fields:
        ident = validate_ident(field_name, what="field")
        columns.append(f"json_extract(props, '$.{ident}') AS {ident}")
    select = ", ".join(columns)
    db.execute(f"DROP VIEW IF EXISTS {view}")
    db.execute(
        f"""
        CREATE VIEW {view} AS
        SELECT {select}
        FROM ol_entity
        WHERE namespace = '{ns}' AND type = '{kind}' AND archived_at IS NULL
        """
    )
