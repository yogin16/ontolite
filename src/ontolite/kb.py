"""Knowledge base. One SQLite file, no background work."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from typing import Any, Iterator

from ._entity_ops import (
    apply_prop_updates,
    entity_at,
    pick_entity_revision,
    record_entity_revision,
    retire_entity_revision,
    upsert_entity,
)
from ._primitives import compile_source_time_filter as _source_time_filter
from ._primitives import is_visible as _visible
from ._primitives import new_id as _new
from ._primitives import parse_time as _time
from .resources import (
    _AuditResource,
    _CommentResource,
    _ContradictionResource,
    _DecisionResource,
    _EntityResource,
    _ExportResource,
    _InsertResource,
    _MaintenanceResource,
    _MediaResource,
    _MetaResource,
    _PreferenceResource,
    _RelationResource,
    _SchemaResource,
    _TemporalMediaView,
    _TemporalWikiView,
    _UsageResource,
    _WikiResource,
)
from .branching import (
    Branch,
    ScenarioHandle,
    _BranchResource,
    _ProposalResource,
    create_branch,
    detailed_branch_diff,
    diff_branch,
    promote_branch,
)
from .actions import Actions, BoundActions
from .views import _ViewResource
from .db import Database, chunked
from .events import Event, EventBus
from .export_md import export_markdown as _export_markdown
from .presets import apply_preset, load_preset
from .filters import compile_where, props_match
from .hygiene import diff, readiness
from .models import (
    AnswerReport,
    BranchDiff,
    BriefResult,
    Checkpoint,
    ConflictError,
    Decision,
    Entity,
    Neighborhood,
    Preference,
    PromoteResult,
    RecallResult,
    Relation,
    Retrieval,
    ValidationError,
    Warning,
    bind_entity,
    display_from_slug,
    dumps,
    entity_id,
    loads,
    name_slug,
    normalize_rel_type,
    normalize_time,
    relation_id,
    slug,
    type_name,
    utcnow,
)
from .protocols import (
    ContradictionDecision,
    EntityCandidate,
    RelationDraft,
    ResolutionDecision,
    Store,
    StoreCapabilities,
)
from .query import check_answerable, document_text, retrieve
from .rows import (
    decision_from_row,
    entity_from_revision_row,
    entity_from_row,
    preference_from_row,
    relation_from_row,
)
from .schema import (
    Catalog,
    Schema,
    check_endpoints,
    check_entity,
    load_catalog,
)
from .stages.contradict import build_contradiction_resolver, fetch_rivals, settle_relation_endpoints
from .stages.seed import embed_entities, embed_entities_with_stats
from .storage_ops import SQLiteStoreOps, StoreOps
from .survivorship import DEFAULT_SURVIVORSHIP_POLICY, split_survivorship
from .tiers import TierConfig

_SLUG_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


_SQLITE_CAPABILITIES = StoreCapabilities(
    backend="sqlite",
    transactions=True,
    bitemporal=True,
    fts=True,
    sql_views=True,
    vector_index=False,
    multi_writer=False,
    optimistic_concurrency=True,
    single_file=True,
)


class SQLiteStore:
    """Default single-file SQLite backend implementing the pluggable `Store` protocol."""

    backend: str = "sqlite"
    capabilities: StoreCapabilities = _SQLITE_CAPABILITIES

    def __init__(self, path: str | os.PathLike[str] = ":memory:"):
        self.path = os.fspath(path)

    def connect(self, namespace: str) -> Database:
        """Open a namespace-scoped `Database` connection for this SQLite store."""
        return Database(self.path, namespace)

    def ops(self, db: Any, namespace: str) -> SQLiteStoreOps:
        """Return the `StoreOps` repository facade for `(db, namespace)`."""
        return SQLiteStoreOps(db, namespace)


class KB:
    """Passive, single-file SQLite knowledge base with bi-temporal history and tiered pipelines."""

    def __init__(
        self,
        store: Store | SQLiteStore | str | os.PathLike[str],
        *,
        namespace: str = "default",
        level: str | None = None,
        max_tier: str | None = None,
        cap_policy: str | None = None,
        config: TierConfig | None = None,
        preset: str | os.PathLike[str] | None = None,
        schema: dict | Schema | None = None,
        schema_mode: str = "warn",
        contradiction: Any = None,
        resolver: Any = None,
        llm: Any = None,
        embedder: Any = None,
        extractor: Any = None,
        extraction: Any = None,
        query_planner: Any = None,
        seeds: Any = None,
        traversal: Any = None,
        reranker: Any = None,
        answerability: Any = None,
        survivorship: Any = None,
        vector_cache: bool = False,
        blob_store: Any = None,
        actions: Any = None,
        clock: Any = None,
    ):
        if schema_mode not in {"warn", "strict", "off"}:
            raise ValidationError("schema_mode must be warn, strict, or off", code="invalid_schema_mode")
        preset_data = load_preset(preset) if preset is not None else None
        preset_cfg = dict((preset_data or {}).get("config") or {})
        eff_level = level if level is not None else (preset_cfg.get("level") if config is None else None)
        eff_contradiction = (
            contradiction if contradiction is not None else (preset_cfg.get("contradiction") if config is None else None)
        )
        if config is not None:
            if not isinstance(config, TierConfig):
                raise ValidationError("config must be a TierConfig", code="invalid_tier", field="config")
            tier_config = TierConfig.resolve(
                level=level if level is not None else config.level,
                max_tier=max_tier if max_tier is not None else config.max_tier,
                cap_policy=cap_policy if cap_policy is not None else config.cap_policy,
                llm=llm,
                embedder=embedder,
                extractor=extractor,
                extraction=extraction if extraction is not None else config.extraction,
                resolver=resolver if resolver is not None else config.resolver,
                contradiction=contradiction if contradiction is not None else config.contradiction,
                query_planner=query_planner if query_planner is not None else config.query_planner,
                seeds=seeds if seeds is not None else config.seeds,
                traversal=traversal if traversal is not None else config.traversal,
                reranker=reranker if reranker is not None else config.reranker,
                answerability=answerability if answerability is not None else config.answerability,
            )
        else:
            tier_config = TierConfig.resolve(
                level="balanced" if eff_level is None else eff_level,
                max_tier=max_tier,
                cap_policy="raise" if cap_policy is None else cap_policy,
                llm=llm,
                embedder=embedder,
                extractor=extractor,
                extraction=extraction,
                resolver=resolver,
                contradiction=eff_contradiction,
                query_planner=query_planner,
                seeds=seeds,
                traversal=traversal,
                reranker=reranker,
                answerability=answerability,
            )
        self.namespace = namespace
        self.tier_config = tier_config
        self.level = tier_config.level
        self.max_tier = tier_config.max_tier
        self.cap_policy = tier_config.cap_policy
        self.schema_mode = schema_mode
        self.llm = llm
        self.embedder = embedder
        self.extractor = extractor
        self.contradiction = tier_config.contradiction
        self.resolver = tier_config.resolver
        surv_policy, surv_rules = split_survivorship(survivorship)
        self._survivorship_policy = surv_policy or DEFAULT_SURVIVORSHIP_POLICY
        self._survivorship_rules = surv_rules
        self.survivorship = survivorship
        self.vector_cache = bool(vector_cache)
        self._clock = clock or utcnow
        if isinstance(store, (str, os.PathLike)):
            resolved_store: Any = SQLiteStore(store)
        elif hasattr(store, "connect") and callable(store.connect):
            resolved_store = store
        else:
            raise ValidationError(
                "store must be a path, SQLiteStore, or object implementing Store.connect(namespace)",
                code="invalid_store",
                field="store",
            )
        self.store = resolved_store
        self.db = resolved_store.connect(namespace)
        self.store_ops: StoreOps = (
            resolved_store.ops(self.db, namespace)
            if hasattr(resolved_store, "ops") and callable(resolved_store.ops)
            else SQLiteStoreOps(self.db, namespace)
        )
        self.events = EventBus(kb=self)
        self.db._on_commit = self.events.flush
        self.db._on_rollback = self.events.discard
        self._catalog: Catalog | None = None
        self.insert = _InsertResource(self)
        self.entities = _EntityResource(self)
        self.relations = _RelationResource(self)
        self.preferences = _PreferenceResource(self)
        self.decisions = _DecisionResource(self)
        self.comments = _CommentResource(self)
        self.schema = _SchemaResource(self)
        self.maintenance = _MaintenanceResource(self)
        self.contradictions = _ContradictionResource(self)
        self.audit = _AuditResource(self)
        self.usage = _UsageResource(self)
        self.meta = _MetaResource(self)
        self.views = _ViewResource(self)
        self.export = _ExportResource(self)
        self.branches = _BranchResource(self)
        self.proposals = _ProposalResource(self)
        self.media = _MediaResource(self, blob_store=blob_store)
        self.wiki = _WikiResource(self)
        if actions is None:
            self._actions_registry: Actions = Actions()
        elif isinstance(actions, Actions):
            self._actions_registry = actions
        else:
            self._actions_registry = Actions.from_functions(actions)
        self.actions: BoundActions = self._actions_registry.attach(self)
        if preset is not None:
            apply_preset(self, preset)
        if schema is not None:
            self._apply_schema(schema)

    @property
    def capabilities(self) -> StoreCapabilities:
        """Declared capability matrix of the active storage backend."""
        caps = getattr(self.store, "capabilities", None)
        return caps if isinstance(caps, StoreCapabilities) else _SQLITE_CAPABILITIES

    @property
    def effective(self) -> str:
        """Effective highest tier currently active across configured pipeline stages."""
        return self.tier_config.effective

    @property
    def seeds(self) -> Any:
        """Configured seeding stage mode or custom `Seeder`."""
        return self.tier_config.seeds

    @property
    def extraction(self) -> Any:
        """Configured extraction stage mode or custom `Extractor`."""
        return self.tier_config.extraction

    @property
    def query_planner(self) -> Any:
        """Configured query planning stage mode or custom `QueryPlanner`."""
        return self.tier_config.query_planner

    @property
    def traversal(self) -> Any:
        """Configured graph traversal stage mode or custom `Traverser`."""
        return self.tier_config.traversal

    @property
    def reranker(self) -> Any:
        """Configured reranking stage mode or custom `Reranker`."""
        return self.tier_config.reranker

    @property
    def answerability(self) -> Any:
        """Configured answerability stage mode or custom `AnswerabilityChecker`."""
        return self.tier_config.answerability

    @property
    def tiers(self) -> dict[str, str]:
        """Effective tier and per-stage mode map as a plain dictionary."""
        return self.tier_config.as_dict()

    @property
    def catalog(self) -> Catalog:
        """Cached ontology catalog for this namespace, loaded lazily from SQLite."""
        if self._catalog is None:
            self._catalog = load_catalog(self.db, self.namespace)
        return self._catalog

    def now(self) -> str:
        """Return the current UTC ISO-8601 timestamp from the configured clock."""
        raw = self._clock() if callable(self._clock) else self._clock
        return normalize_time(raw)

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self.db.close()

    def backup(self, path: str | os.PathLike[str]) -> str:
        """Write a consistent snapshot of this SQLite file to `path`."""
        target = os.fspath(path).strip()
        if not target:
            raise ValidationError("backup path is required", code="invalid_path", field="path")
        return self.db.backup(target)

    def export_snapshot(self, *, include_audit: bool = False) -> dict[str, Any]:
        """Export a backend-agnostic, versioned logical snapshot of this namespace for backup or migration."""
        ns = self.namespace
        cat = self.catalog
        schema_doc = {
            "interfaces": [
                {
                    "name": iface.name,
                    "description": iface.description,
                    "props": dict(iface.props),
                    "required": list(iface.required),
                    "index": list(iface.indexed),
                    "survivorship": dict(iface.survivorship),
                    "extends": list(iface.extends),
                }
                for iface in cat.interfaces.values()
            ],
            "entities": [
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
                for spec in cat.entity_types.values()
            ],
            "relations": [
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
                for rel in cat.relation_types.values()
            ],
        }
        entities = [
            {
                "id": r["id"],
                "type": r["type"],
                "name": r["name"],
                "domain": r["domain"],
                "aliases": loads(r["aliases"], []),
                "props": loads(r["props"], {}),
                "external_ids": loads(r["external_ids"], {}),
                "source_times": loads(r["source_times"], {}),
                "prop_meta": loads(r["prop_meta"], {}),
                "relevance": r["relevance"],
                "usage_count": r["usage_count"],
                "usage_at": r["usage_at"],
                "archived_at": r["archived_at"],
                "merged_into": r["merged_into"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in self.db.fetchall("SELECT * FROM ol_entity WHERE namespace = ? ORDER BY id", (ns,))
        ]
        entity_revisions = [
            {
                "id": r["id"],
                "revision": r["revision"],
                "type": r["type"],
                "name": r["name"],
                "domain": r["domain"],
                "aliases": loads(r["aliases"], []),
                "props": loads(r["props"], {}),
                "external_ids": loads(r["external_ids"], {}),
                "source_times": loads(r["source_times"], {}),
                "prop_meta": loads(r["prop_meta"], {}),
                "event_time": r["event_time"],
                "is_current": bool(r["is_current"]),
                "invalidated_at": r["invalidated_at"],
                "invalidated_known_at": r["invalidated_known_at"],
                "invalidated_by": r["invalidated_by"],
                "archived_at": r["archived_at"],
                "created_at": r["created_at"],
            }
            for r in self.db.fetchall(
                "SELECT * FROM ol_entity_revision WHERE namespace = ? ORDER BY id, revision", (ns,)
            )
        ]
        relations = [
            {
                "id": r["id"],
                "revision": r["revision"],
                "from_entity": r["from_id"],
                "type": r["type"],
                "to_entity": r["to_id"],
                "props": loads(r["props"], {}),
                "event_time": r["event_time"],
                "is_current": bool(r["is_current"]),
                "invalidated_by": r["invalidated_by"],
                "invalidated_at": r["invalidated_at"],
                "invalidated_known_at": r["invalidated_known_at"],
                "certified_by": r["certified_by"],
                "certified_at": r["certified_at"],
                "uncertified_at": r["uncertified_at"],
                "confidence": r["confidence"],
                "created_at": r["created_at"],
            }
            for r in self.db.fetchall(
                "SELECT * FROM ol_relation WHERE namespace = ? ORDER BY id, revision", (ns,)
            )
        ]
        preferences = [
            {
                "id": r["id"],
                "revision": r["revision"],
                "subject": r["subject_id"],
                "key": r["key"],
                "value": r["value"],
                "stance": r["stance"],
                "strength": r["strength"],
                "about_entity": r["about_id"],
                "event_time": r["event_time"],
                "is_current": bool(r["is_current"]),
                "invalidated_at": r["invalidated_at"],
                "invalidated_known_at": r["invalidated_known_at"],
                "created_at": r["created_at"],
            }
            for r in self.db.fetchall(
                "SELECT * FROM ol_preference WHERE namespace = ? ORDER BY id, revision", (ns,)
            )
        ]
        decisions = [
            {
                "id": r["id"],
                "title": r["title"],
                "actor": r["actor_id"],
                "steps": loads(r["steps"], []),
                "rationale": r["rationale"],
                "summary": r["summary"],
                "outcome_entity": r["outcome_id"],
                "alternative_entities": loads(r["alternatives"], []),
                "status": r["status"],
                "event_time": r["event_time"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in self.db.fetchall("SELECT * FROM ol_decision WHERE namespace = ? ORDER BY id", (ns,))
        ]
        comments = [
            {
                "id": r["id"],
                "entity_id": r["entity_id"],
                "body": r["body"],
                "by": r["by_id"],
                "created_at": r["created_at"],
            }
            for r in self.db.fetchall("SELECT * FROM ol_comment WHERE namespace = ? ORDER BY id", (ns,))
        ]
        non_duplicates = [
            {
                "left_id": r["left_id"],
                "right_id": r["right_id"],
                "reason": r["reason"],
                "created_at": r["created_at"],
            }
            for r in self.db.fetchall(
                "SELECT * FROM ol_non_duplicate WHERE namespace = ? ORDER BY left_id, right_id", (ns,)
            )
        ]
        meta = {
            r["key"]: loads(r["value"], r["value"])
            for r in self.db.fetchall("SELECT key, value FROM ol_meta WHERE namespace = ? ORDER BY key", (ns,))
            if not r["key"].startswith("schema:")
        }
        snapshot: dict[str, Any] = {
            "format_version": 1,
            "backend": self.capabilities.backend,
            "namespace": ns,
            "exported_at": self.now(),
            "schema": schema_doc,
            "entities": entities,
            "entity_revisions": entity_revisions,
            "relations": relations,
            "preferences": preferences,
            "decisions": decisions,
            "comments": comments,
            "non_duplicates": non_duplicates,
            "meta": meta,
        }
        if include_audit:
            snapshot["audit"] = [
                {
                    "id": r["id"],
                    "stage": r["stage"],
                    "target_id": r["target_id"],
                    "tier_used": r["tier_used"],
                    "model": r["model"],
                    "verdict": r["verdict"],
                    "reason": r["reason"],
                    "confidence": r["confidence"],
                    "meta": loads(r["meta"], {}),
                    "created_at": r["created_at"],
                }
                for r in self.db.fetchall("SELECT * FROM ol_audit WHERE namespace = ? ORDER BY created_at, id", (ns,))
            ]
        return snapshot

    def import_snapshot(self, snapshot: dict[str, Any], *, merge: bool = False) -> dict[str, int]:
        """Load a canonical `export_snapshot()` payload into this namespace preserving full bi-temporal history."""
        if not isinstance(snapshot, dict) or snapshot.get("format_version") != 1:
            raise ValidationError(
                "snapshot must be a dict with format_version == 1",
                code="invalid_snapshot",
                field="snapshot",
            )
        ns = self.namespace
        counts = {
            "entities": 0,
            "entity_revisions": 0,
            "relations": 0,
            "preferences": 0,
            "decisions": 0,
            "comments": 0,
            "non_duplicates": 0,
        }
        with self.db.transaction():
            if not merge:
                for table in (
                    "ol_entity_fts",
                    "ol_entity_revision",
                    "ol_entity",
                    "ol_relation",
                    "ol_preference",
                    "ol_decision",
                    "ol_comment",
                    "ol_non_duplicate",
                    "ol_entity_type",
                    "ol_relation_type",
                    "ol_meta",
                ):
                    self.db.execute(f"DELETE FROM {table} WHERE namespace = ?", (ns,))
            schema_doc = snapshot.get("schema")
            if isinstance(schema_doc, dict):
                self._apply_schema(schema_doc)
            for item in snapshot.get("entities") or []:
                name = str(item["name"])
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO ol_entity (
                        namespace, id, type, name, name_fold, domain, aliases, props,
                        external_ids, source_times, prop_meta, relevance, usage_count, usage_at,
                        archived_at, merged_into, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ns,
                        item["id"],
                        item["type"],
                        name,
                        name.casefold(),
                        item.get("domain"),
                        dumps(list(item.get("aliases") or [])),
                        dumps(dict(item.get("props") or {})),
                        dumps(dict(item.get("external_ids") or {})),
                        dumps(dict(item.get("source_times") or {})),
                        dumps(dict(item.get("prop_meta") or {})),
                        item.get("relevance"),
                        int(item.get("usage_count") or 0),
                        item.get("usage_at"),
                        item.get("archived_at"),
                        item.get("merged_into"),
                        item.get("created_at") or self.now(),
                        item.get("updated_at") or self.now(),
                    ),
                )
                row = self._entity_row(item["id"])
                if row is not None and not row["archived_at"] and not row["merged_into"]:
                    self.db.fts_entity(item["id"], document_text(entity_from_row(row)))
                counts["entities"] += 1
            for item in snapshot.get("entity_revisions") or []:
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO ol_entity_revision (
                        namespace, id, revision, type, name, domain, aliases, props,
                        external_ids, source_times, prop_meta, event_time, is_current,
                        invalidated_at, invalidated_known_at, invalidated_by, archived_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ns,
                        item["id"],
                        int(item["revision"]),
                        item["type"],
                        item["name"],
                        item.get("domain"),
                        dumps(list(item.get("aliases") or [])),
                        dumps(dict(item.get("props") or {})),
                        dumps(dict(item.get("external_ids") or {})),
                        dumps(dict(item.get("source_times") or {})),
                        dumps(dict(item.get("prop_meta") or {})),
                        item.get("event_time"),
                        1 if item.get("is_current") else 0,
                        item.get("invalidated_at"),
                        item.get("invalidated_known_at"),
                        item.get("invalidated_by"),
                        item.get("archived_at"),
                        item.get("created_at") or self.now(),
                    ),
                )
                counts["entity_revisions"] += 1
            for item in snapshot.get("relations") or []:
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO ol_relation (
                        namespace, id, revision, from_id, type, to_id, props, event_time,
                        is_current, invalidated_by, invalidated_at, invalidated_known_at,
                        certified_by, certified_at, uncertified_at, confidence, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ns,
                        item["id"],
                        int(item["revision"]),
                        item["from_entity"],
                        item["type"],
                        item["to_entity"],
                        dumps(dict(item.get("props") or {})),
                        item.get("event_time"),
                        1 if item.get("is_current") else 0,
                        item.get("invalidated_by"),
                        item.get("invalidated_at"),
                        item.get("invalidated_known_at"),
                        item.get("certified_by"),
                        item.get("certified_at"),
                        item.get("uncertified_at"),
                        float(item.get("confidence", 1.0)),
                        item.get("created_at") or self.now(),
                    ),
                )
                counts["relations"] += 1
            for item in snapshot.get("preferences") or []:
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO ol_preference (
                        namespace, id, revision, subject_id, key, value, stance, strength,
                        about_id, event_time, is_current, invalidated_at, invalidated_known_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ns,
                        item["id"],
                        int(item["revision"]),
                        item["subject"],
                        item["key"],
                        item["value"],
                        item["stance"],
                        item.get("strength"),
                        item.get("about_entity"),
                        item.get("event_time"),
                        1 if item.get("is_current") else 0,
                        item.get("invalidated_at"),
                        item.get("invalidated_known_at"),
                        item.get("created_at") or self.now(),
                    ),
                )
                counts["preferences"] += 1
            for item in snapshot.get("decisions") or []:
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO ol_decision (
                        namespace, id, title, actor_id, steps, rationale, summary,
                        outcome_id, alternatives, status, event_time, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ns,
                        item["id"],
                        item["title"],
                        item.get("actor"),
                        dumps(list(item.get("steps") or [])),
                        item.get("rationale"),
                        item.get("summary"),
                        item.get("outcome_entity"),
                        dumps(list(item.get("alternative_entities") or [])),
                        item.get("status"),
                        item.get("event_time"),
                        item.get("created_at") or self.now(),
                        item.get("updated_at") or self.now(),
                    ),
                )
                counts["decisions"] += 1
            for item in snapshot.get("comments") or []:
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO ol_comment (namespace, id, entity_id, body, by_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ns, item["id"], item["entity_id"], item["body"], item.get("by"), item.get("created_at") or self.now()),
                )
                counts["comments"] += 1
            for item in snapshot.get("non_duplicates") or []:
                left_id, right_id = sorted([item["left_id"], item["right_id"]])
                self.db.execute(
                    """
                    INSERT OR REPLACE INTO ol_non_duplicate (namespace, left_id, right_id, reason, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (ns, left_id, right_id, item.get("reason"), item.get("created_at") or self.now()),
                )
                counts["non_duplicates"] += 1
            for key, value in (snapshot.get("meta") or {}).items():
                if str(key).startswith("schema:"):
                    continue
                self.db.execute(
                    """
                    INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
                    ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
                    """,
                    (ns, str(key), dumps(value)),
                )
        self._catalog = None
        return counts

    def __enter__(self) -> KB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def batch(self) -> Iterator[KB]:
        """Group multiple write operations into a single atomic SQLite transaction."""
        with self.db.transaction():
            yield self

    def on(self, pattern: str, fn: Any = None, *, on_error: str = "raise") -> Any:
        """Subscribe a lifecycle event listener to `pattern` (`entity.*`, `conflict.*`, `*`)."""
        return self.events.on(pattern, fn, on_error=on_error)

    def _emit(
        self,
        _event_name: str,
        target_id: str | None = None,
        *,
        when: str | None = None,
        immediate: bool = False,
        **data: Any,
    ) -> None:
        if not self.events.has_listeners():
            return
        event = Event(
            name=_event_name,
            namespace=self.namespace,
            occurred_at=when or self.now(),
            target_id=target_id,
            data=dict(data),
        )
        if not immediate and self.db._depth > 0:
            self.events.buffer(event)
        else:
            self.events.emit(event)

    def retrieve(
        self,
        query: str,
        *,
        type: str | None = None,
        domain: str | None = None,
        where: dict[str, Any] | None = None,
        linked_to: tuple[str, str] | list[str] | None = None,
        relation_types: list[str] | None = None,
        omit_types: list[str] | None = None,
        relation_where: dict[str, Any] | None = None,
        depth: int | None = None,
        k: int | None = None,
        budget_tokens: int | None = None,
        max_tokens: int | None = None,
        detail: str | None = None,
        as_of: Any = None,
        known_at: Any = None,
        min_confidence: float = 0.0,
        skip_hubs: bool = False,
        source_updated_after: tuple[str, Any] | list[Any] | None = None,
        source_updated_before: tuple[str, Any] | list[Any] | None = None,
        source_created_after: tuple[str, Any] | list[Any] | None = None,
        source_created_before: tuple[str, Any] | list[Any] | None = None,
        query_planner: Any = None,
        seeds: Any = None,
        traversal: Any = None,
        reranker: Any = None,
        ontology_grounding: bool = False,
        grounding: bool | None = None,
    ) -> Retrieval:
        """Retrieve relevant entities, relations, and a token-budgeted context string for `query`."""
        if detail is not None and detail not in {"compact", "summary", "full"}:
            raise ValidationError(
                f"invalid detail {detail!r}; expected 'compact', 'summary', or 'full'",
                code="invalid_argument",
                field="detail",
            )
        default_budget = 400 if detail == "compact" else (3000 if detail == "full" else 1500)
        eff_budget = (
            int(max_tokens)
            if max_tokens is not None
            else (int(budget_tokens) if budget_tokens is not None else default_budget)
        )
        eff_grounding = (
            bool(grounding)
            if grounding is not None
            else (bool(ontology_grounding) or detail == "full")
        )
        return retrieve(
            self,
            query,
            type=type,
            domain=domain,
            where=where,
            linked_to=linked_to,
            relation_types=relation_types,
            omit_types=omit_types,
            relation_where=relation_where,
            depth=depth,
            k=k,
            budget_tokens=eff_budget,
            as_of=as_of,
            known_at=known_at,
            min_confidence=min_confidence,
            skip_hubs=skip_hubs,
            source_updated_after=source_updated_after,
            source_updated_before=source_updated_before,
            source_created_after=source_created_after,
            source_created_before=source_created_before,
            query_planner=query_planner,
            seeds=seeds,
            traversal=traversal,
            reranker=reranker,
            ontology_grounding=eff_grounding,
        )

    def check_answerable(
        self,
        question: str,
        *,
        terms: list[str] | None = None,
        as_of: Any = None,
        known_at: Any = None,
        depth: int | None = None,
        answerability: Any = None,
    ) -> AnswerReport:
        """Assess whether the graph contains connected evidence to answer `question`."""
        return check_answerable(
            self,
            question,
            terms=terms,
            as_of=as_of,
            known_at=known_at,
            depth=depth,
            answerability=answerability,
        )

    def readiness(self):
        """Return a `Readiness` snapshot summarizing graph counts, coverage, and hygiene signals."""
        return readiness(self)

    def diff(self, since, until=None):
        """Return a `Diff` of entities, revisions, and relations created or retired in `[since, until]`."""
        return diff(self, since, until)

    def brief(
        self,
        topic: str | None = None,
        *,
        since: str | None = None,
        limit: int = 8,
        detail: str = "summary",
        max_tokens: int | None = None,
        grounding: bool | None = None,
    ) -> BriefResult:
        """Return a typed `BriefResult` with progressive disclosure (`detail`: `'compact'`, `'summary'`, or `'full'`)."""
        if detail not in {"compact", "summary", "full"}:
            raise ValidationError(
                f"invalid detail {detail!r}; expected 'compact', 'summary', or 'full'",
                code="invalid_argument",
                field="detail",
            )
        lim = max(1, int(limit or 8))
        default_tok = 400 if detail == "compact" else (3000 if detail == "full" else 1500)
        budget_tok = int(max_tokens) if max_tokens is not None else default_tok
        eff_grounding = bool(grounding) if grounding is not None else (detail == "full")
        retrieval = (
            self.retrieve(
                topic,
                k=lim,
                max_tokens=budget_tok,
                grounding=eff_grounding,
            )
            if topic
            else None
        )
        raw_entities = retrieval.subgraph.entities if retrieval is not None else []
        raw_relations = retrieval.subgraph.relations if retrieval is not None else []
        prefs = self.preferences.list(limit=lim).items
        decs = self.decisions.list(limit=lim).items
        context = retrieval.context if retrieval is not None else ""
        if detail == "compact":
            entities_out: list[Any] = [{"id": e.id, "type": e.type, "name": e.name} for e in raw_entities]
            relations_out: list[Any] = [
                {"id": r.id, "type": r.type, "from_entity": r.from_entity, "to_entity": r.to_entity}
                for r in raw_relations
            ]
            prefs_out: list[Any] = [{"id": p.id, "key": p.key, "value": p.value} for p in prefs]
            decs_out: list[Any] = [{"id": d.id, "title": d.title, "summary": d.summary} for d in decs]
        else:
            entities_out = list(raw_entities)
            relations_out = list(raw_relations)
            prefs_out = list(prefs)
            decs_out = list(decs)
        comments_map: dict[str, list[Any]] | None = None
        if detail == "full" and raw_entities:
            extra_lines: list[str] = []
            comments_map = {}
            for ent in raw_entities[:lim]:
                ent_comments = self.comments.list(entity_id_=ent.id, limit=5).items
                if ent_comments:
                    comments_map[ent.id] = ent_comments
                    for c in ent_comments:
                        extra_lines.append(f"- [{ent.name}] ({c.by or 'reviewer'}): {c.body}")
            if extra_lines:
                context = (context + "\n\n## Review comments\n" + "\n".join(extra_lines)).strip()
        diff_res = self.diff(since) if since else None
        return BriefResult(
            topic=topic,
            detail=detail,
            preset=self.meta.get("preset"),
            context=context,
            entities=entities_out,
            relations=relations_out,
            preferences=prefs_out,
            decisions=decs_out,
            open_contradictions=self.contradictions.list(),
            comments=comments_map,
            diff=diff_res,
        )

    def recall(
        self,
        question: str,
        *,
        as_of: Any = None,
        known_at: Any = None,
        type: str | None = None,
        domain: str | None = None,
        depth: int = 2,
        k: int = 8,
        budget_chars: int | None = None,
        max_tokens: int | None = None,
        detail: str = "summary",
        ontology_grounding: bool = False,
        grounding: bool | None = None,
    ) -> RecallResult:
        """Return a typed `RecallResult` with citation-backed context and answerability verdict."""
        if detail not in {"compact", "summary", "full"}:
            raise ValidationError(
                f"invalid detail {detail!r}; expected 'compact', 'summary', or 'full'",
                code="invalid_argument",
                field="detail",
            )
        default_tok = 400 if detail == "compact" else (3000 if detail == "full" else 1500)
        budget_tok = int(max_tokens) if max_tokens is not None else default_tok
        default_chars = 1200 if detail == "compact" else (12000 if detail == "full" else 4000)
        budget = (
            int(budget_chars)
            if budget_chars is not None
            else (int(max_tokens) * 4 if max_tokens is not None else default_chars)
        )
        eff_grounding = (
            bool(grounding)
            if grounding is not None
            else (bool(ontology_grounding) or detail == "full")
        )
        ret = self.retrieve(
            question,
            as_of=as_of,
            known_at=known_at,
            type=type,
            domain=domain,
            depth=depth,
            k=k,
            max_tokens=budget_tok,
            grounding=eff_grounding,
        )
        ans = self.check_answerable(question, as_of=as_of, known_at=known_at)
        context = ret.context or ""
        comments_map: dict[str, list[Any]] | None = {} if detail == "full" else None
        if detail == "full":
            comment_lines: list[str] = []
            for ent in ret.subgraph.entities[: max(1, int(k or 8))]:
                ent_comments = self.comments.list(entity_id_=ent.id, limit=5).items
                if ent_comments:
                    assert comments_map is not None
                    comments_map[ent.id] = ent_comments
                    for c in ent_comments:
                        comment_lines.append(f"- [{ent.name}] ({c.by or 'reviewer'}): {c.body}")
            if comment_lines:
                context = (context + "\n\n## Review comments\n" + "\n".join(comment_lines)).strip()
        truncated = False
        if budget > 0 and len(context) > budget:
            context = context[: max(0, budget - 3)].rstrip() + "..."
            truncated = True
        if detail == "compact":
            entities_out: list[Any] = [{"id": e.id, "type": e.type, "name": e.name} for e in ret.subgraph.entities]
            relations_out: list[Any] = [
                {"id": r.id, "type": r.type, "from_entity": r.from_entity, "to_entity": r.to_entity}
                for r in ret.subgraph.relations
            ]
        else:
            entities_out = list(ret.subgraph.entities)
            relations_out = list(ret.subgraph.relations)
        return RecallResult(
            question=question,
            detail=detail,
            answerable=ans.verdict,
            answer_report=ans,
            context=context,
            truncated=truncated,
            entities=entities_out,
            relations=relations_out,
            comments=comments_map,
        )

    def remember(
        self,
        content: str | None = None,
        *,
        kind: str = "fact",
        title: str | None = None,
        entity_type: str | None = None,
        entity_name: str | None = None,
        entity_id: str | None = None,
        props: dict[str, Any] | None = None,
        relations: list[dict[str, Any]] | None = None,
        entities: list[dict[str, Any]] | None = None,
        subject: str | None = None,
        key: str | None = None,
        value: str | None = None,
        stance: str | None = None,
        rationale: str | None = None,
        status: str | None = None,
        source: str | None = None,
        actor: str | None = None,
        by: str | None = None,
        event_time: Any = None,
    ) -> Any:
        """Simplified write verb storing a `fact`, `text`, `decision`, `preference`, or `note` with provenance."""
        norm = (kind or "fact").strip().lower()
        provenance = source or actor or by
        if norm == "preference":
            val = value if value is not None else (content or "")
            if not val:
                raise ValidationError("preference requires `value` or `content`", code="missing_field", field="value")
            return self.preferences.create(
                subject or "user:default",
                key or "general",
                val,
                stance=stance or "preference",
                about_entity=entity_id,
                event_time=event_time,
            )
        if norm == "decision":
            dec_title = title or content or ""
            if not dec_title:
                raise ValidationError("decision requires `title` or `content`", code="missing_field", field="title")
            return self.decisions.create(
                dec_title,
                rationale=rationale or (content if title else None),
                summary=content if title else None,
                actor=actor or by or source,
                status=status or "accepted",
                outcome_entity=entity_id,
                event_time=event_time,
            )
        if norm == "note":
            if not entity_id:
                raise ValidationError("note requires `entity_id`", code="missing_field", field="entity_id")
            if not content:
                raise ValidationError("note requires `content`", code="missing_field", field="content")
            return self.comments.add(entity_id, content, by=by or actor or source)
        if norm == "text":
            if not content:
                raise ValidationError("text requires `content`", code="missing_field", field="content")
            return self.insert.text(content, source_id=provenance, event_time=event_time)
        if norm == "fact":
            ent_list = list(entities or [])
            if entity_name:
                ent_item: dict[str, Any] = {
                    "type": entity_type or "Fact",
                    "name": entity_name,
                    "props": dict(props or {}),
                }
                if content and "summary" not in ent_item["props"]:
                    ent_item["props"]["summary"] = content
                ent_list.append(ent_item)
            elif not ent_list and not relations and content:
                ent_list.append(
                    {
                        "type": entity_type or "Fact",
                        "name": title or content[:80],
                        "props": {"summary": content, **(props or {})},
                    }
                )
            payload: dict[str, Any] = {}
            if ent_list:
                payload["entities"] = ent_list
            if relations:
                payload["relations"] = list(relations)
            if not payload:
                raise ValidationError(
                    "fact requires `entities`, `relations`, `entity_name`, or `content`",
                    code="missing_field",
                    field="content",
                )
            return self.insert.facts(payload, source=provenance, event_time=event_time)
        raise ValidationError(
            f"unknown remember kind {kind!r}; expected one of ['decision', 'fact', 'note', 'preference', 'text']",
            code="invalid_kind",
            field="kind",
        )

    def neighborhood(
        self,
        entity_id_: str,
        *,
        as_of: Any = None,
        known_at: Any = None,
        relation_types: list[str] | None = None,
    ) -> Neighborhood:
        """Fetch an entity and its 1-hop incoming/outgoing relations and neighbors at `(as_of, known_at)`."""
        eid, _, _ = self._canonical(entity_id_)
        as_of_n = _time(as_of, "as_of") if as_of is not None else None
        known_n = _time(known_at, "known_at") if known_at is not None else None
        center = self.entities.get(eid, as_of=as_of_n, known_at=known_n)
        rels = self._adjacent_batch(
            [eid],
            relation_types=relation_types,
            as_of=as_of_n,
            known_at=known_n,
        ).get(eid, [])
        outgoing = sorted([r for r in rels if r.from_entity == eid], key=lambda r: (r.type, r.to_entity, r.id))
        incoming = sorted([r for r in rels if r.to_entity == eid], key=lambda r: (r.type, r.from_entity, r.id))
        neighbor_ids = sorted({r.to_entity for r in outgoing} | {r.from_entity for r in incoming} - {eid})
        neighbors: dict[str, Entity] = {}
        for nid in neighbor_ids:
            ent = self.entities.get(nid, as_of=as_of_n, known_at=known_n)
            if ent is not None:
                neighbors[nid] = ent
        return Neighborhood(
            entity=center,
            outgoing=outgoing,
            incoming=incoming,
            neighbors=neighbors,
            as_of=as_of_n,
            known_at=known_n,
        )

    def checkpoint(
        self,
        name: str,
        *,
        prev_name: str | None = None,
        snapshot_path: str | os.PathLike[str] | None = None,
    ) -> Checkpoint:
        """Record a named watermark in `meta`, compute its `diff`, and optionally write a SQLite backup."""
        clean = str(name or "").strip()
        if not clean:
            raise ValidationError("checkpoint name is required", code="invalid_name", field="name")
        now_ts = self.now()
        prev_ts = (
            str(self.meta.get(f"checkpoint:{prev_name.strip()}"))
            if prev_name and self.meta.get(f"checkpoint:{prev_name.strip()}")
            else "1970-01-01T00:00:00Z"
        )
        movement = self.diff(prev_ts, now_ts)
        self.meta.set(f"checkpoint:{clean}", now_ts)
        saved_snapshot: str | None = None
        if snapshot_path is not None:
            saved_snapshot = self.backup(snapshot_path)
        self._emit(
            "checkpoint.created",
            clean,
            when=now_ts,
            name=clean,
            previous_at=prev_ts,
            snapshot_path=saved_snapshot,
        )
        return Checkpoint(
            name=clean,
            recorded_at=now_ts,
            previous_at=prev_ts,
            diff=movement,
            snapshot_path=saved_snapshot,
        )

    def at(self, as_of: Any = None, known_at: Any = None) -> TemporalKB:
        """Return a read-only bi-temporal view of this KB pinned to `(as_of, known_at)`."""
        as_of_n = _time(as_of, "as_of") if as_of is not None else None
        known_n = _time(known_at, "known_at") if known_at is not None else None
        return TemporalKB(self, as_of=as_of_n, known_at=known_n)

    def scenario(self, name: str = "scenario") -> ScenarioHandle:
        """Open an ephemeral what-if SQLite clone that discards cleanly on context exit."""
        return ScenarioHandle(self, name=name)

    def branch(self, name: str, *, path: str | os.PathLike[str] | None = None) -> KB:
        """Create a short-lived staging branch SQLite file cloned from this KB."""
        return create_branch(self, name, path=path)

    def diff_branch(self, branch: KB | str | os.PathLike[str]) -> BranchDiff:
        """Compute a semantic diff and lock/conflict report between a staging branch and this KB."""
        return diff_branch(self, branch)

    def promote(
        self,
        branch: KB | str | os.PathLike[str],
        *,
        on_conflict: str = "raise",
        dry_run: bool = False,
        actor: str = "promote",
    ) -> PromoteResult:
        """Atomically promote changes from a staging branch into this KB while honoring pins and certifications."""
        return promote_branch(self, branch, on_conflict=on_conflict, dry_run=dry_run, actor=actor)

    def export_markdown(
        self,
        dest_dir: str | os.PathLike[str],
        *,
        body_prop: str | None = None,
        types: list[str] | None = None,
        clean: bool = True,
        layout: str = "flat",
    ) -> dict[str, Any]:
        """Export a strictly one-way Obsidian-compatible Markdown wiki or 3-layer Brain workspace into `dest_dir`."""
        return _export_markdown(self, dest_dir, body_prop=body_prop, types=types, clean=clean, layout=layout)

    def sql(self, statement: str, params: list | tuple | None = None) -> list[dict]:
        """Run a read-only SQL `SELECT` against materialized namespace views via SQLite's authorizer."""
        return self.db.execute_readonly(statement, tuple(params or ()))

    def _write_audit(
        self,
        *,
        stage: str,
        target_id: str | None,
        tier_used: str,
        model: str | None,
        verdict: str,
        reason: str | None = None,
        confidence: float | None = None,
        meta: dict[str, Any] | None = None,
        when: str | None = None,
    ) -> str:
        audit_id = _new("audit")
        self.db.execute(
            """
            INSERT INTO ol_audit (
                namespace, id, stage, target_id, tier_used, model, verdict, reason, confidence, meta, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.namespace,
                audit_id,
                stage,
                target_id,
                tier_used,
                model,
                verdict,
                reason,
                confidence,
                dumps(meta or {}),
                when or self.now(),
            ),
        )
        return audit_id

    def _embed_entities_with_stats(
        self,
        entities: list[Entity],
        *,
        embedder: Any = None,
        force_store: bool = False,
    ) -> tuple[dict[str, list[float]], dict[str, int]]:
        return embed_entities_with_stats(self, entities, embedder=embedder, force_store=force_store)

    def _embed_entities(self, entities: list[Entity], *, embedder: Any = None) -> dict[str, list[float]]:
        return embed_entities(self, entities, embedder=embedder)

    def _apply_schema(self, schema: dict | Schema) -> None:
        payload = schema.to_dict() if isinstance(schema, Schema) else schema
        for spec in payload.get("interfaces") or []:
            self.schema.define_interface(
                spec["name"],
                description=spec.get("description") or "",
                props=spec.get("props"),
                required=spec.get("required"),
                index=spec.get("index") or spec.get("indexed"),
                survivorship=spec.get("survivorship"),
                extends=spec.get("extends"),
            )
        for spec in payload.get("entities") or []:
            self.schema.define(
                spec["name"],
                description=spec.get("description") or "",
                aliases=spec.get("aliases"),
                synonyms=spec.get("synonyms"),
                props=spec.get("props"),
                required=spec.get("required"),
                index=spec.get("index"),
                definitions=spec.get("definitions"),
                parent=spec.get("parent"),
                survivorship=spec.get("survivorship"),
                implements=spec.get("implements"),
                identity_fields=spec.get("identity_fields"),
                constraints=spec.get("constraints"),
            )
        for spec in payload.get("relations") or []:
            from_spec = spec.get("from") if isinstance(spec.get("from"), dict) else {}
            to_spec = spec.get("to") if isinstance(spec.get("to"), dict) else {}
            self.schema.define_relation(
                spec.get("type") or spec.get("name"),
                from_types=spec.get("from_types") or from_spec.get("types"),
                to_types=spec.get("to_types") or to_spec.get("types"),
                cardinality=spec.get("cardinality"),
                max_outgoing=spec.get("max_outgoing"),
                max_incoming=spec.get("max_incoming"),
                from_max=spec.get("from_max", from_spec.get("max_count")),
                to_max=spec.get("to_max", to_spec.get("max_count")),
                synonyms=spec.get("synonyms"),
                description=spec.get("description") or "",
                from_name=spec.get("from_name"),
                to_name=spec.get("to_name"),
            )

    def _entity_row(self, entity_id_: str):
        return self.store_ops.entities.get_row(entity_id_)

    def _current_entity_rev_row(self, entity_id_: str):
        return self.store_ops.entities.get_current_revision(entity_id_)

    def _hydrate_current_revisions(self, entities: list[Entity]) -> list[Entity]:
        if not entities:
            return entities
        ids = [entity.id for entity in entities]
        rev_map: dict[str, Any] = {}
        for batch in chunked(list(dict.fromkeys(ids))):
            marks = ", ".join("?" for _ in batch)
            rows = self.db.fetchall(
                f"""
                SELECT id, revision, event_time, is_current, invalidated_at, invalidated_known_at
                FROM ol_entity_revision
                WHERE namespace = ? AND is_current = 1 AND id IN ({marks})
                """,
                [self.namespace, *batch],
            )
            for row in rows:
                rev_map[row["id"]] = row
        for entity in entities:
            bind_entity(entity, self)
            rev = rev_map.get(entity.id)
            if rev is not None:
                entity.revision = rev["revision"]
                entity.event_time = rev["event_time"]
                entity.is_current = bool(rev["is_current"])
                entity.invalidated_at = rev["invalidated_at"]
                entity.invalidated_known_at = rev["invalidated_known_at"]
        return entities

    def _entity(self, entity_id_: str, *, include_hidden: bool = False) -> Entity | None:
        row = self._entity_row(entity_id_)
        if row is None:
            return None
        if not include_hidden and (row["archived_at"] or row["merged_into"]):
            return None
        rev_row = self._current_entity_rev_row(entity_id_)
        return bind_entity(entity_from_row(row, rev_row=rev_row), self)

    def _record_entity_revision(
        self,
        eid: str,
        *,
        when: str,
        event_time: str | None = None,
        invalidated_by: str = "update",
    ) -> int:
        return record_entity_revision(self, eid, when=when, event_time=event_time, invalidated_by=invalidated_by)

    def _retire_entity_revision(
        self,
        eid: str,
        *,
        invalidated_at: str,
        invalidated_by: str,
        when: str,
    ) -> None:
        retire_entity_revision(self, eid, invalidated_at=invalidated_at, invalidated_by=invalidated_by, when=when)

    def _pick_entity_revision(
        self,
        rows: list[Any],
        as_of_n: str | None,
        known_n: str | None,
        *,
        fallback_to_first: bool = False,
    ):
        return pick_entity_revision(rows, as_of_n, known_n, fallback_to_first=fallback_to_first)

    def _entity_at(
        self,
        eid: str,
        *,
        as_of: Any = None,
        known_at: Any = None,
        fallback_to_first: bool = False,
    ) -> Entity | None:
        return entity_at(self, eid, as_of=as_of, known_at=known_at, fallback_to_first=fallback_to_first)

    def _non_duplicate_pair(self, left: str, right: str) -> tuple[str, str]:
        left_id, _, _ = self._canonical(left)
        right_id, _, _ = self._canonical(right)
        if left_id == right_id:
            raise ValidationError(
                "cannot mark an entity as a non-duplicate of itself",
                code="invalid_pair",
                field="right",
            )
        return (left_id, right_id) if left_id < right_id else (right_id, left_id)

    def _is_non_duplicate(self, left: str, right: str) -> bool:
        if left == right:
            return False
        lo, hi = (left, right) if left < right else (right, left)
        row = self.db.fetchone(
            """
            SELECT 1 FROM ol_non_duplicate
            WHERE namespace = ? AND left_id = ? AND right_id = ?
            """,
            (self.namespace, lo, hi),
        )
        return row is not None

    def _non_duplicate_partners(self, entity_id_: str) -> set[str]:
        rows = self.db.fetchall(
            """
            SELECT left_id, right_id FROM ol_non_duplicate
            WHERE namespace = ? AND (left_id = ? OR right_id = ?)
            """,
            (self.namespace, entity_id_, entity_id_),
        )
        partners: set[str] = set()
        for row in rows:
            partners.add(row["right_id"] if row["left_id"] == entity_id_ else row["left_id"])
        return partners

    def _all_non_duplicate_pairs(self) -> set[tuple[str, str]]:
        rows = self.db.fetchall(
            "SELECT left_id, right_id FROM ol_non_duplicate WHERE namespace = ?",
            (self.namespace,),
        )
        return {(row["left_id"], row["right_id"]) for row in rows}

    def _touch_fts(self, entity: Entity) -> None:
        if entity.archived_at:
            self.db.fts_entity(entity.id, None)
        else:
            self.db.fts_entity(entity.id, document_text(entity))

    def _resolve_type_name(self, raw: Any) -> str:
        if not isinstance(raw, str):
            raw = type_name(raw)
        found = self.catalog.resolve_type(raw)
        if found:
            return found
        if raw[:1].isupper():
            return raw
        if "-" in raw:
            return "".join(part[:1].upper() + part[1:] for part in raw.split("-") if part)
        return raw[:1].upper() + raw[1:]

    def _canonical(self, raw: Any) -> tuple[str, str, str]:
        if isinstance(raw, Entity):
            raw = raw.id
        if not isinstance(raw, str) or ":" not in raw:
            raise ValidationError(f"expected Type:Name, got {raw!r}", code="invalid_id", field="id")
        left, right = raw.split(":", 1)
        type_name = self._resolve_type_name(left.strip())
        type_part = slug(type_name)
        leaf_source = right.strip()
        if _SLUG_ID.fullmatch(leaf_source):
            leaf = leaf_source
            name = display_from_slug(leaf_source)
        else:
            name = leaf_source
            leaf = name_slug(type_name, leaf_source)
        if not type_part or not leaf:
            raise ValidationError(f"invalid id {raw!r}", code="invalid_id", field="id")
        return f"{type_part}:{leaf}", type_name, name

    def _resolve_entity_plan(
        self,
        spec: dict,
        resolver_obj: Any,
    ) -> tuple[str, str, str, ResolutionDecision | None]:
        type_raw = spec.get("type")
        name = spec.get("name")
        if spec.get("id"):
            eid, parsed_type, parsed_name = self._canonical(str(spec["id"]))
            type_name = self._resolve_type_name(type_raw) if type_raw else parsed_type
            return eid, type_name, name or parsed_name, None
        if not type_raw or not name:
            raise ValidationError("entity needs a type and a name", code="missing_field", field="name")
        type_name = self._resolve_type_name(str(type_raw))
        external = {str(key): str(value) for key, value in (spec.get("external_ids") or {}).items()}
        derived = entity_id(type_name, str(name))
        if self._entity_row(derived) is not None:
            return derived, type_name, str(name), None
        props = dict(spec.get("props") or {})
        props.update(spec.get("properties") or {})
        candidate = EntityCandidate(
            type=type_name,
            name=str(name),
            aliases=list(spec.get("aliases") or []),
            external_ids=external,
            props=props,
            domain=spec.get("domain"),
        )
        decision = resolver_obj.resolve(candidate, self)
        if decision and decision.target_id:
            if self._is_non_duplicate(derived, decision.target_id):
                return (
                    derived,
                    type_name,
                    str(name),
                    ResolutionDecision(
                        target_id=None,
                        confidence=0.0,
                        match="none",
                        reason=f"blocked by non-duplicate lock with {decision.target_id}",
                        tier_used=decision.tier_used,
                        model=decision.model,
                        escalated=decision.escalated,
                    ),
                )
            target_row = self._entity_row(decision.target_id)
            if target_row is not None and not target_row["archived_at"] and not target_row["merged_into"]:
                return decision.target_id, type_name, str(name), decision
        return derived, type_name, str(name), decision

    def _apply_prop_updates(
        self,
        *,
        eid: str,
        type_name: str,
        current_props: dict[str, Any],
        current_prop_meta: dict[str, dict[str, Any]],
        incoming_props: dict[str, Any],
        remove_properties: list[str] | None,
        incoming_source_times: dict[str, dict[str, str]],
        source: str | None,
        event_time: str | None,
        when: str,
        override_pins: bool,
        survivorship: Any,
        warnings: list[Warning],
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        return apply_prop_updates(
            self,
            eid=eid,
            type_name=type_name,
            current_props=current_props,
            current_prop_meta=current_prop_meta,
            incoming_props=incoming_props,
            remove_properties=remove_properties,
            incoming_source_times=incoming_source_times,
            source=source,
            event_time=event_time,
            when=when,
            override_pins=override_pins,
            survivorship=survivorship,
            warnings=warnings,
        )

    def _schema_check(self, type_name: str, props: dict, schema_mode: str, from_text: bool, warnings: list[Warning]) -> bool:
        try:
            warnings.extend(check_entity(self.catalog, type_name, props, schema_mode))
            return True
        except ValidationError as exc:
            if from_text:
                warnings.append(Warning(exc.code, str(exc), exc.field))
                return False
            raise

    def _upsert_entity(
        self,
        *,
        eid: str,
        type_name: str,
        name: str,
        aliases: list[str] | None,
        props: dict | None,
        external_ids: dict | None,
        source_times: dict | None,
        domain: str | None,
        when: str,
        schema_mode: str,
        warnings: list[Warning],
        from_text: bool = False,
        create_only: bool = False,
        domain_set: bool = False,
        source: str | None = None,
        event_time: str | None = None,
        survivorship: Any = None,
        override_pins: bool = False,
    ) -> Entity | None:
        return upsert_entity(
            self,
            eid=eid,
            type_name=type_name,
            name=name,
            aliases=aliases,
            props=props,
            external_ids=external_ids,
            source_times=source_times,
            domain=domain,
            when=when,
            schema_mode=schema_mode,
            warnings=warnings,
            from_text=from_text,
            create_only=create_only,
            domain_set=domain_set,
            source=source,
            event_time=event_time,
            survivorship=survivorship,
            override_pins=override_pins,
        )

    def _ensure_ref(self, raw: str, when: str, schema_mode: str, warnings: list[Warning], from_text: bool) -> tuple[str, str] | None:
        eid, type_name, name = self._canonical(raw)
        if self._entity_row(eid):
            row = self._entity_row(eid)
            return eid, row["type"]
        entity = self._upsert_entity(
            eid=eid,
            type_name=type_name,
            name=name,
            aliases=[],
            props={},
            external_ids={},
            source_times={},
            domain=None,
            when=when,
            schema_mode=schema_mode,
            warnings=warnings,
            from_text=from_text,
        )
        if entity is None:
            return None
        return entity.id, entity.type

    def _prepare_contradiction(
        self,
        draft: RelationDraft,
        contradiction_mode: Any,
        contra_resolver: Any,
    ) -> tuple[ContradictionDecision, dict[str, tuple[int, str | None]], bool]:
        if contradiction_mode == "off":
            return ContradictionDecision(tier_used="off"), {}, False
        include_schema_free = contradiction_mode == "llm" or not isinstance(contradiction_mode, str)
        rivals = fetch_rivals(self, draft, include_schema_free=include_schema_free)
        fingerprints = {rival.id: (rival.revision, rival.certified_by) for rival in rivals}
        decision = contra_resolver.evaluate(draft, rivals, self)
        return decision, fingerprints, include_schema_free

    def _commit_contradiction(
        self,
        relation: Relation,
        decision: ContradictionDecision,
        fingerprints: dict[str, tuple[int, str | None]],
        include_schema_free: bool,
        when: str,
        warnings: list[Warning],
        *,
        verify_fingerprints: bool = True,
    ) -> Relation:
        if verify_fingerprints and (decision.escalated or decision.verdicts or fingerprints):
            draft = RelationDraft(
                id=relation.id,
                from_entity=relation.from_entity,
                type=relation.type,
                to_entity=relation.to_entity,
                props=relation.props,
                event_time=relation.event_time,
                confidence=relation.confidence,
            )
            current_rivals = {
                rival.id: rival
                for rival in fetch_rivals(self, draft, include_schema_free=include_schema_free)
            }
            for rival_id, (expected_rev, expected_cert) in fingerprints.items():
                cur = current_rivals.get(rival_id)
                if cur is None or cur.revision != expected_rev or cur.certified_by != expected_cert:
                    raise ConflictError(
                        f"rival relation {rival_id} changed before commit",
                        code="conflict",
                        field=rival_id,
                    )
            if decision.escalated:
                unexpected = set(current_rivals) - set(fingerprints)
                if unexpected:
                    first = sorted(unexpected)[0]
                    raise ConflictError(
                        f"new rival relation {first} appeared before commit",
                        code="conflict",
                        field=first,
                    )

        warnings.extend(decision.warnings)
        reject_new = bool(decision.reject_new)
        logged_verdicts = 0

        for verdict in decision.verdicts:
            action = verdict.action
            if action in {"supersede", "refine"}:
                row = self.db.fetchone(
                    """
                    SELECT * FROM ol_relation
                    WHERE namespace = ? AND id = ? AND is_current = 1
                    """,
                    (self.namespace, verdict.rival_id),
                )
                if row is not None and row["certified_by"]:
                    # HARD INVARIANT: certified_by human lock is NEVER overridden.
                    reason = f"certified_by={row['certified_by']} blocked {action}"
                    warnings.append(
                        Warning(
                            "certified_kept",
                            f"certified {row['type']} ({row['id']}) blocked {action}",
                            field=row["id"],
                        )
                    )
                    reject_new = True
                    self._write_audit(
                        stage="contradiction",
                        target_id=relation.id,
                        tier_used=decision.tier_used,
                        model=decision.model,
                        verdict="reject_new",
                        reason=reason,
                        confidence=verdict.confidence,
                        meta={
                            "rival_id": row["id"],
                            "rival_revision": row["revision"],
                            "certified_by": row["certified_by"],
                            "requested_action": action,
                            "reject_new": True,
                        },
                        when=when,
                    )
                    self._emit(
                        "conflict.certified_lock",
                        row["id"],
                        when=when,
                        new_relation_id=relation.id,
                        type=row["type"],
                        certified_by=row["certified_by"],
                        requested_action=action,
                    )
                    logged_verdicts += 1
                    continue
                if row is not None:
                    inv_at = verdict.invalidated_at or relation.event_time or when
                    self._retire_row(row, invalidated_at=inv_at, invalidated_by=relation.id, when=when)
                    wcode = "relation_refined" if action == "refine" else "relation_superseded"
                    warnings.append(Warning(wcode, f"retired {row['id']}", field=row["id"]))
                    self._emit(
                        "relation.superseded",
                        row["id"],
                        when=when,
                        new_relation_id=relation.id,
                        type=row["type"],
                        action=action,
                    )

            if action == "reject_new" and verdict.certified_by:
                self._emit(
                    "conflict.certified_lock",
                    verdict.rival_id,
                    when=when,
                    new_relation_id=relation.id,
                    type=relation.type,
                    certified_by=verdict.certified_by,
                    requested_action=action,
                )
            self._write_audit(
                stage="contradiction",
                target_id=relation.id,
                tier_used=decision.tier_used,
                model=decision.model,
                verdict=action,
                reason=verdict.reason,
                confidence=verdict.confidence,
                meta={
                    "rival_id": verdict.rival_id,
                    "rival_revision": verdict.rival_revision,
                    "certified_by": verdict.certified_by,
                    "reject_new": reject_new,
                },
                when=when,
            )
            logged_verdicts += 1

        if reject_new:
            self._retire_relation_id(
                relation.id,
                invalidated_at=decision.rejected_invalidated_at or relation.event_time or when,
                invalidated_by=decision.rejected_by or "contradiction",
                when=when,
            )
            if logged_verdicts == 0:
                self._write_audit(
                    stage="contradiction",
                    target_id=relation.id,
                    tier_used=decision.tier_used,
                    model=decision.model,
                    verdict="reject_new",
                    reason=decision.reason or (decision.warnings[0].message if decision.warnings else "rejected by contradiction policy"),
                    confidence=1.0,
                    meta={"reject_new": True},
                    when=when,
                )
                cert_warning = next((w for w in decision.warnings if w.code == "certified_kept"), None)
                if cert_warning is not None:
                    self._emit(
                        "conflict.certified_lock",
                        relation.id,
                        when=when,
                        type=relation.type,
                        from_id=relation.from_entity,
                        to_id=relation.to_entity,
                        reason=cert_warning.message,
                    )
        elif decision.escalated and logged_verdicts == 0:
            self._write_audit(
                stage="contradiction",
                target_id=relation.id,
                tier_used=decision.tier_used,
                model=decision.model,
                verdict="coexist",
                reason=decision.reason,
                confidence=1.0,
                meta={"reject_new": False},
                when=when,
            )

        refreshed = self._relation_current(relation.id)
        if refreshed is not None:
            self._emit(
                "relation.created",
                refreshed.id,
                when=when,
                type=refreshed.type,
                from_id=refreshed.from_entity,
                to_id=refreshed.to_entity,
                revision=refreshed.revision,
            )
            return refreshed
        retired = self.db.fetchone(
            """
            SELECT * FROM ol_relation
            WHERE namespace = ? AND id = ?
            ORDER BY revision DESC
            LIMIT 1
            """,
            (self.namespace, relation.id),
        )
        return relation_from_row(retired) if retired else relation

    def _write_relation(
        self,
        *,
        from_id: str,
        rel_type: str,
        to_id: str,
        props: dict,
        event_time: str | None,
        when: str,
        explicit_id: str | None,
        confidence: float,
        contradiction: Any,
        schema_mode: str,
        warnings: list[Warning],
        from_text: bool,
        create_only: bool,
        prepared: tuple[ContradictionDecision, dict[str, tuple[int, str | None]], bool] | None = None,
        contra_resolver: Any = None,
    ) -> Relation | None:
        from_row = self._entity_row(from_id)
        to_row = self._entity_row(to_id)
        try:
            warnings.extend(
                check_endpoints(
                    self.catalog,
                    rel_type,
                    from_row["type"] if from_row else None,
                    to_row["type"] if to_row else None,
                    schema_mode,
                )
            )
        except ValidationError as exc:
            if from_text:
                warnings.append(Warning(exc.code, str(exc), exc.field))
                return None
            raise
        rid = explicit_id or relation_id(from_id, rel_type, to_id)
        current = self.db.fetchone(
            """
            SELECT * FROM ol_relation
            WHERE namespace = ? AND id = ? AND is_current = 1
            """,
            (self.namespace, rid),
        )
        if current and create_only:
            raise ConflictError(f"{rid} already exists", code="conflict", field="id")
        if current is not None:
            same_event = event_time is None or current["event_time"] == event_time
            if loads(current["props"], {}) == props and same_event and current["confidence"] == confidence:
                return relation_from_row(current)
        stored_event = event_time or (current["event_time"] if current else when)
        if prepared is None:
            resolver = contra_resolver or build_contradiction_resolver(self, contradiction)
            draft = RelationDraft(
                id=rid,
                from_entity=from_id,
                type=rel_type,
                to_entity=to_id,
                props=props,
                event_time=stored_event,
                confidence=confidence,
            )
            decision, fingerprints, include_schema_free = self._prepare_contradiction(
                draft, contradiction, resolver
            )
            verify_fp = False
        else:
            decision, fingerprints, include_schema_free = prepared
            verify_fp = True

        revision = 1
        if current:
            revision = current["revision"] + 1
            self._retire_row(current, invalidated_at=stored_event or when, invalidated_by=rid, when=when)
        elif explicit_id is None:
            prior = self.db.fetchone(
                """
                SELECT MAX(revision) AS revision FROM ol_relation
                WHERE namespace = ? AND id = ?
                """,
                (self.namespace, rid),
            )
            if prior and prior["revision"]:
                revision = prior["revision"] + 1
        self.db.execute(
            """
            INSERT INTO ol_relation (
                namespace, id, revision, from_id, type, to_id, props, event_time,
                is_current, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                self.namespace,
                rid,
                revision,
                from_id,
                rel_type,
                to_id,
                dumps(props),
                stored_event,
                confidence,
                when,
            ),
        )
        relation = self._relation_current(rid)
        assert relation is not None
        return self._commit_contradiction(
            relation,
            decision,
            fingerprints,
            include_schema_free,
            when,
            warnings,
            verify_fingerprints=verify_fp,
        )

    def _retire_row(self, row, *, invalidated_at: str, invalidated_by: str, when: str) -> None:
        self.store_ops.relations.retire_revision(
            row["id"],
            int(row["revision"]),
            invalidated_at=invalidated_at,
            invalidated_by=invalidated_by,
            when=when,
        )

    def _retire_relation_id(self, relation_id_: str, *, invalidated_at: str, invalidated_by: str, when: str) -> None:
        row = self.store_ops.relations.get_current(relation_id_)
        if row:
            self._retire_row(row, invalidated_at=invalidated_at, invalidated_by=invalidated_by, when=when)

    def _relation_current(self, relation_id_: str) -> Relation | None:
        row = self.store_ops.relations.get_current(relation_id_)
        return relation_from_row(row) if row else None

    def _settle_endpoints(
        self,
        *,
        rel_type: str,
        from_id: str | None,
        to_id: str | None,
        when: str,
        contradiction: Any = None,
    ) -> int:
        mode = self.contradiction if contradiction is None else contradiction
        if mode not in {"supersede", "llm"}:
            return 0
        return settle_relation_endpoints(
            self,
            rel_type=rel_type,
            from_id=from_id,
            to_id=to_id,
            when=when,
        )

    def _active_entity_count(self) -> int:
        row = self.db.fetchone(
            "SELECT COUNT(*) AS n FROM ol_entity WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL",
            (self.namespace,),
        )
        return int(row["n"]) if row else 0

    def _fts_candidate_ids(
        self,
        match_expr: str,
        *,
        limit: int = 200,
        min_confidence: float = 0.0,
    ) -> list[str]:
        if not match_expr:
            return []
        found: list[str] = []
        seen: set[str] = set()
        try:
            entity_rows = self.db.fetchall(
                """
                SELECT entity_id FROM ol_entity_fts
                WHERE namespace = ? AND body MATCH ?
                ORDER BY bm25(ol_entity_fts)
                LIMIT ?
                """,
                (self.namespace, match_expr, limit),
            )
            for row in entity_rows:
                eid = row["entity_id"]
                if eid not in seen:
                    seen.add(eid)
                    found.append(eid)
            chunk_rows = self.db.fetchall(
                """
                SELECT chunk_id FROM ol_chunk_fts
                WHERE namespace = ? AND body MATCH ?
                ORDER BY bm25(ol_chunk_fts)
                LIMIT ?
                """,
                (self.namespace, match_expr, limit),
            )
            chunk_ids = [row["chunk_id"] for row in chunk_rows]
            if chunk_ids:
                for batch in chunked(chunk_ids):
                    marks = ", ".join("?" for _ in batch)
                    ev_rows = self.db.fetchall(
                        f"""
                        SELECT target_id, confidence FROM ol_evidence
                        WHERE namespace = ? AND target_kind = 'entity' AND chunk_id IN ({marks})
                        """,
                        [self.namespace, *batch],
                    )
                    for row in ev_rows:
                        if row["confidence"] is not None and row["confidence"] < min_confidence:
                            continue
                        eid = row["target_id"]
                        if eid not in seen:
                            seen.add(eid)
                            found.append(eid)
        except sqlite3.OperationalError:
            return []
        return found[:limit]

    def _entities_by_ids(
        self,
        entity_ids: list[str],
        *,
        as_of: Any = None,
        known_at: Any = None,
    ) -> dict[str, Entity]:
        if not entity_ids:
            return {}
        found: dict[str, Entity] = {}
        unique = list(dict.fromkeys(entity_ids))
        if as_of is not None or known_at is not None:
            as_of_n = _time(as_of, "as_of") if as_of is not None else None
            known_n = _time(known_at, "known_at") if known_at is not None else None
            grouped: dict[str, list[Any]] = defaultdict(list)
            current_rows: dict[str, Any] = {}
            for batch in chunked(unique):
                marks = ", ".join("?" for _ in batch)
                for row in self.db.fetchall(
                    f"""
                    SELECT * FROM ol_entity_revision
                    WHERE namespace = ? AND id IN ({marks})
                    ORDER BY id, revision DESC
                    """,
                    [self.namespace, *batch],
                ):
                    grouped[row["id"]].append(row)
                for crow in self.db.fetchall(
                    f"""
                    SELECT id, relevance, usage_count FROM ol_entity
                    WHERE namespace = ? AND id IN ({marks})
                    """,
                    [self.namespace, *batch],
                ):
                    current_rows[crow["id"]] = crow
            for eid in unique:
                chosen = self._pick_entity_revision(
                    grouped.get(eid, []),
                    as_of_n,
                    known_n,
                    fallback_to_first=True,
                )
                if chosen is not None:
                    found[eid] = entity_from_revision_row(chosen, current_row=current_rows.get(eid))
            return found
        for batch in chunked(unique):
            marks = ", ".join("?" for _ in batch)
            rows = self.db.fetchall(
                f"""
                SELECT * FROM ol_entity
                WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL AND id IN ({marks})
                """,
                [self.namespace, *batch],
            )
            for row in rows:
                entity = entity_from_row(row)
                found[entity.id] = entity
        return found

    def _candidate_entities(
        self,
        *,
        type_name,
        domain,
        where,
        linked_to,
        as_of,
        known_at,
        source_times: dict | None = None,
        candidate_ids: list[str] | None = None,
    ) -> list[Entity]:
        resolved = None
        if type_name:
            if isinstance(type_name, str):
                resolved = self.catalog.resolve_type(type_name) or type_name
            else:
                resolved = self.catalog.resolve_type(type_name)
        as_of_n = _time(as_of, "as_of") if as_of else None
        known_n = _time(known_at, "known_at") if known_at else None

        if as_of_n is not None or known_n is not None:
            grouped: dict[str, list[Any]] = defaultdict(list)
            if candidate_ids is not None:
                if not candidate_ids:
                    return []
                for batch in chunked(list(dict.fromkeys(candidate_ids))):
                    marks = ", ".join("?" for _ in batch)
                    for row in self.db.fetchall(
                        f"""
                        SELECT * FROM ol_entity_revision
                        WHERE namespace = ? AND id IN ({marks})
                        ORDER BY id, revision DESC
                        """,
                        [self.namespace, *batch],
                    ):
                        grouped[row["id"]].append(row)
            else:
                for row in self.db.fetchall(
                    """
                    SELECT * FROM ol_entity_revision
                    WHERE namespace = ?
                    ORDER BY id, revision DESC
                    """,
                    (self.namespace,),
                ):
                    grouped[row["id"]].append(row)

            chosen_rows: list[Any] = []
            for eid in sorted(grouped):
                picked = self._pick_entity_revision(
                    grouped[eid],
                    as_of_n,
                    known_n,
                    fallback_to_first=True,
                )
                if picked is not None:
                    chosen_rows.append(picked)

            current_rows: dict[str, Any] = {}
            chosen_ids = [row["id"] for row in chosen_rows]
            for batch in chunked(chosen_ids):
                marks = ", ".join("?" for _ in batch)
                for crow in self.db.fetchall(
                    f"""
                    SELECT id, relevance, usage_count FROM ol_entity
                    WHERE namespace = ? AND id IN ({marks})
                    """,
                    [self.namespace, *batch],
                ):
                    current_rows[crow["id"]] = crow

            parsed_st_filters: list[tuple[str, str, str, str]] = []
            for field_name, cmp_op in (
                ("source_updated_after", ">="),
                ("source_updated_before", "<"),
                ("source_created_after", ">="),
                ("source_created_before", "<"),
            ):
                if source_times and source_times.get(field_name) is not None:
                    ident, leaf, moment = _source_time_filter(field_name, source_times[field_name])
                    parsed_st_filters.append((ident, leaf, cmp_op, moment))

            entities: list[Entity] = []
            for row in chosen_rows:
                entity = entity_from_revision_row(row, current_row=current_rows.get(row["id"]))
                if resolved and entity.type != resolved:
                    continue
                if domain is not None and entity.domain != domain:
                    continue
                if parsed_st_filters:
                    st_ok = True
                    for ident, leaf, cmp_op, moment in parsed_st_filters:
                        val = (entity.source_times.get(ident) or {}).get(leaf)
                        if not val:
                            st_ok = False
                            break
                        if cmp_op == ">=" and not (val >= moment):
                            st_ok = False
                            break
                        if cmp_op == "<" and not (val < moment):
                            st_ok = False
                            break
                    if not st_ok:
                        continue
                if where and not props_match(entity.props, where):
                    continue
                entities.append(entity)
        else:
            clauses = ["namespace = ?", "archived_at IS NULL", "merged_into IS NULL"]
            params: list[Any] = [self.namespace]
            if resolved:
                clauses.append("type = ?")
                params.append(resolved)
            if domain is not None:
                clauses.append("domain = ?")
                params.append(domain)
            for field_name, cmp_op in (
                ("source_updated_after", ">="),
                ("source_updated_before", "<"),
                ("source_created_after", ">="),
                ("source_created_before", "<"),
            ):
                if source_times and source_times.get(field_name) is not None:
                    ident, leaf, moment = _source_time_filter(field_name, source_times[field_name])
                    clauses.append(f"json_extract(source_times, '$.{ident}.{leaf}') {cmp_op} ?")
                    params.append(moment)
            declared = None
            if resolved and resolved in self.catalog.entity_types:
                declared = self.catalog.prop_types(resolved)
            where_sql, where_params = compile_where(where, types=declared)
            if where_sql:
                clauses.append(where_sql)
                params.extend(where_params)
            if candidate_ids is not None:
                if not candidate_ids:
                    return []
                by_id: dict[str, Entity] = {}
                base_where = " AND ".join(clauses)
                for batch in chunked(list(dict.fromkeys(candidate_ids))):
                    marks = ", ".join("?" for _ in batch)
                    rows = self.db.fetchall(
                        f"SELECT * FROM ol_entity WHERE {base_where} AND id IN ({marks}) ORDER BY id",
                        [*params, *batch],
                    )
                    for row in rows:
                        entity = entity_from_row(row)
                        by_id[entity.id] = entity
                entities = [by_id[eid] for eid in sorted(by_id)]
            else:
                rows = self.db.fetchall(
                    f"SELECT * FROM ol_entity WHERE {' AND '.join(clauses)} ORDER BY id",
                    params,
                )
                entities = [entity_from_row(row) for row in rows]
        if not linked_to:
            return entities
        rel_type, target = linked_to
        rel_type = normalize_rel_type(rel_type)
        target_id, _, _ = self._canonical(target)
        allowed = set()
        for row in self._relation_rows():
            if not _visible(row, as_of_n, known_n):
                continue
            if row["type"] != rel_type:
                continue
            if row["to_id"] == target_id:
                allowed.add(row["from_id"])
            elif row["from_id"] == target_id:
                allowed.add(row["to_id"])
        return [entity for entity in entities if entity.id in allowed]

    def _relation_rows(self):
        return self.db.fetchall(
            "SELECT * FROM ol_relation WHERE namespace = ? ORDER BY id, revision DESC",
            (self.namespace,),
        )

    def _source_counts(self, entity_ids: list[str]) -> dict[str, int]:
        if not entity_ids:
            return {}
        counts: dict[str, set[str]] = defaultdict(set)
        for batch in chunked(list(dict.fromkeys(entity_ids))):
            marks = ", ".join("?" for _ in batch)
            rows = self.db.fetchall(
                f"""
                SELECT target_id, source_id FROM ol_evidence
                WHERE namespace = ? AND target_kind = 'entity' AND target_id IN ({marks})
                """,
                [self.namespace, *batch],
            )
            for row in rows:
                counts[row["target_id"]].add(row["source_id"])
        return {key: len(value) for key, value in counts.items()}

    def _chunk_evidence(self, entity_ids: list[str], min_confidence: float) -> list[dict]:
        if not entity_ids:
            return []
        found = []
        for batch in chunked(list(dict.fromkeys(entity_ids))):
            marks = ", ".join("?" for _ in batch)
            rows = self.db.fetchall(
                f"""
                SELECT e.target_id AS entity_id, e.confidence, c.text, c.search_text
                FROM ol_evidence e
                LEFT JOIN ol_chunk c ON c.namespace = e.namespace AND c.id = e.chunk_id
                WHERE e.namespace = ? AND e.target_kind = 'entity' AND e.target_id IN ({marks})
                """,
                [self.namespace, *batch],
            )
            for row in rows:
                if row["confidence"] is not None and row["confidence"] < min_confidence:
                    continue
                text = row["search_text"] or row["text"] or ""
                if not text:
                    continue
                found.append({"entity_id": row["entity_id"], "match_text": text})
        return found

    def _passages_for(self, entity_ids: list[str], min_confidence: float) -> list[dict]:
        if not entity_ids:
            return []
        found = []
        for batch in chunked(list(dict.fromkeys(entity_ids))):
            marks = ", ".join("?" for _ in batch)
            rows = self.db.fetchall(
                f"""
                SELECT e.confidence, c.text, c.search_text
                FROM ol_evidence e
                JOIN ol_chunk c ON c.namespace = e.namespace AND c.id = e.chunk_id
                WHERE e.namespace = ? AND e.target_kind = 'entity' AND e.target_id IN ({marks})
                """,
                [self.namespace, *batch],
            )
            for row in rows:
                if row["text"] and (row["confidence"] is None or row["confidence"] >= min_confidence):
                    found.append({"text": row["text"], "search_text": row["search_text"]})
        return found

    def _certified_entity_ids(self, entity_ids: list[str]) -> set[str]:
        if not entity_ids:
            return set()
        rows = self.db.fetchall(
            """
            SELECT from_id, to_id FROM ol_relation
            WHERE namespace = ? AND is_current = 1 AND certified_by IS NOT NULL
            """,
            (self.namespace,),
        )
        wanted = set(entity_ids)
        found = set()
        for row in rows:
            if row["from_id"] in wanted:
                found.add(row["from_id"])
            if row["to_id"] in wanted:
                found.add(row["to_id"])
        return found

    def _degrees_batch(self, entity_ids: list[str], as_of, known_at) -> dict[str, int]:
        if not entity_ids:
            return {}
        unique = list(dict.fromkeys(entity_ids))
        wanted = set(unique)
        as_of_n = _time(as_of, "as_of") if as_of else None
        known_n = _time(known_at, "known_at") if known_at else None
        seen_rels: dict[str, Any] = {}
        blocked: set[str] = set()
        if as_of_n is None and known_n is None:
            for batch in chunked(unique, 250):
                marks = ", ".join("?" for _ in batch)
                rows = self.db.fetchall(
                    f"""
                    SELECT id, from_id, to_id FROM ol_relation
                    WHERE namespace = ? AND is_current = 1
                      AND (from_id IN ({marks}) OR to_id IN ({marks}))
                    """,
                    [self.namespace, *batch, *batch],
                )
                for row in rows:
                    seen_rels[row["id"]] = row
        else:
            for batch in chunked(unique, 250):
                marks = ", ".join("?" for _ in batch)
                rows = self.db.fetchall(
                    f"""
                    SELECT * FROM ol_relation
                    WHERE namespace = ?
                      AND (from_id IN ({marks}) OR to_id IN ({marks}))
                    ORDER BY id, revision DESC
                    """,
                    [self.namespace, *batch, *batch],
                )
                for row in rows:
                    rid = row["id"]
                    if rid in seen_rels or rid in blocked:
                        continue
                    if _visible(row, as_of_n, known_n):
                        seen_rels[rid] = row
        counts: dict[str, int] = {eid: 0 for eid in unique}
        for row in seen_rels.values():
            src = row["from_id"]
            dst = row["to_id"]
            if src in wanted:
                counts[src] += 1
            if dst in wanted and dst != src:
                counts[dst] += 1
        return counts

    def _adjacent_batch(
        self,
        entity_ids: list[str],
        *,
        relation_types=None,
        omit_types=None,
        relation_where=None,
        as_of=None,
        known_at=None,
        min_confidence: float = 0.0,
    ) -> dict[str, list[Relation]]:
        if not entity_ids:
            return {}
        unique = list(dict.fromkeys(entity_ids))
        wanted = set(unique)
        as_of_n = _time(as_of, "as_of") if as_of else None
        known_n = _time(known_at, "known_at") if known_at else None
        allowed = {normalize_rel_type(item) for item in (relation_types or [])}
        omitted = {normalize_rel_type(item) for item in (omit_types or [])}
        chosen: dict[str, Any] = {}
        blocked: set[str] = set()
        if as_of_n is None and known_n is None:
            for batch in chunked(unique, 250):
                marks = ", ".join("?" for _ in batch)
                rows = self.db.fetchall(
                    f"""
                    SELECT * FROM ol_relation
                    WHERE namespace = ? AND is_current = 1
                      AND (from_id IN ({marks}) OR to_id IN ({marks}))
                    ORDER BY id
                    """,
                    [self.namespace, *batch, *batch],
                )
                for row in rows:
                    chosen[row["id"]] = row
        else:
            for batch in chunked(unique, 250):
                marks = ", ".join("?" for _ in batch)
                rows = self.db.fetchall(
                    f"""
                    SELECT * FROM ol_relation
                    WHERE namespace = ?
                      AND (from_id IN ({marks}) OR to_id IN ({marks}))
                    ORDER BY id, revision DESC
                    """,
                    [self.namespace, *batch, *batch],
                )
                for row in rows:
                    rid = row["id"]
                    if rid in chosen or rid in blocked:
                        continue
                    if not _visible(row, as_of_n, known_n):
                        continue
                    chosen[rid] = row
        adj: dict[str, list[Relation]] = {eid: [] for eid in unique}
        for row in chosen.values():
            if allowed and row["type"] not in allowed:
                continue
            if row["type"] in omitted:
                continue
            if row["confidence"] is not None and row["confidence"] < min_confidence:
                continue
            relation = relation_from_row(row)
            if not props_match(relation.props, relation_where):
                continue
            if relation.from_entity in wanted:
                adj[relation.from_entity].append(relation)
            if relation.to_entity in wanted and relation.to_entity != relation.from_entity:
                adj[relation.to_entity].append(relation)
        return adj

    def _degree(self, entity_id_: str, as_of, known_at) -> int:
        return self._degrees_batch([entity_id_], as_of, known_at).get(entity_id_, 0)

    def _adjacent(self, entity_id_, **kwargs) -> list[Relation]:
        return self._adjacent_batch(
            [entity_id_],
            relation_types=kwargs.get("relation_types"),
            omit_types=kwargs.get("omit_types"),
            relation_where=kwargs.get("relation_where"),
            as_of=kwargs.get("as_of"),
            known_at=kwargs.get("known_at"),
            min_confidence=float(kwargs.get("min_confidence", 0.0) or 0.0),
        ).get(entity_id_, [])

    def _preferences_for(self, entity_ids: list[str]) -> list[Preference]:
        if not entity_ids:
            return []
        wanted = set(entity_ids)
        found = []
        for row in self.db.fetchall(
            "SELECT * FROM ol_preference WHERE namespace = ? AND is_current = 1",
            (self.namespace,),
        ):
            item = preference_from_row(row)
            if item.subject in wanted or item.value in wanted or item.about_entity in wanted:
                found.append(item)
        return found

    def _decisions_for(self, entity_ids: list[str]) -> list[Decision]:
        if not entity_ids:
            return []
        wanted = set(entity_ids)
        found = []
        for row in self.db.fetchall("SELECT * FROM ol_decision WHERE namespace = ?", (self.namespace,)):
            item = decision_from_row(row)
            if item.actor in wanted or item.outcome_entity in wanted or wanted.intersection(item.alternative_entities):
                found.append(item)
        return found

    def _answer_graph(self, as_of, known_at):
        as_of_n = _time(as_of, "as_of") if as_of else None
        known_n = _time(known_at, "known_at") if known_at else None
        graph: dict[str, list[str]] = defaultdict(list)
        degrees: dict[str, int] = defaultdict(int)
        chosen: dict[str, Any] = {}
        for row in self._relation_rows():
            if row["id"] in chosen:
                continue
            if _visible(row, as_of_n, known_n):
                chosen[row["id"]] = row
        for row in chosen.values():
            graph[row["from_id"]].append(row["to_id"])
            graph[row["to_id"]].append(row["from_id"])
            degrees[row["from_id"]] += 1
            degrees[row["to_id"]] += 1
        return graph, degrees

    def _add_evidence(
        self,
        *,
        kind: str,
        target_id: str,
        source_id: str,
        version_id: str,
        chunk_id: str | None,
        quote: str | None,
        confidence: float,
        when: str,
    ) -> None:
        evidence_id = "evidence:" + hashlib.sha256(
            f"{kind}|{target_id}|{version_id}|{chunk_id or ''}".encode()
        ).hexdigest()[:20]
        exists = self.db.fetchone(
            "SELECT id FROM ol_evidence WHERE namespace = ? AND id = ?",
            (self.namespace, evidence_id),
        )
        if exists:
            return
        self.db.execute(
            """
            INSERT INTO ol_evidence (
                namespace, id, target_kind, target_id, source_id, version_id, chunk_id, quote, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (self.namespace, evidence_id, kind, target_id, source_id, version_id, chunk_id, quote, confidence, when),
        )


def _readonly_error(op: str) -> ValidationError:
    return ValidationError(
        f"cannot call '{op}' on a read-only temporal view (`kb.at(...)`)",
        code="read_only",
        field="temporal_view",
    )


class _TemporalEntityView:
    """Read-only entity facade pinned to `(as_of, known_at)`."""

    def __init__(self, kb: KB, *, as_of: str | None, known_at: str | None) -> None:
        self._kb = kb
        self._as_of = as_of
        self._known_at = known_at

    def get(self, entity_id_: Any) -> Entity | None:
        return self._kb.entities.get(entity_id_, as_of=self._as_of, known_at=self._known_at)

    def history(self, entity_id_: Any) -> list[Entity]:
        return self._kb.entities.history(entity_id_)

    versions = history

    def of(self, type_name: Any, *, include_subtypes: bool = False):
        return self._kb.entities.of(
            type_name,
            include_subtypes=include_subtypes,
            as_of=self._as_of,
            known_at=self._known_at,
        )

    def implementing(self, interface_name: Any):
        return self._kb.entities.implementing(
            interface_name,
            as_of=self._as_of,
            known_at=self._known_at,
        )

    def create(self, *args: Any, **kwargs: Any):
        raise _readonly_error("entities.create")

    def update(self, *args: Any, **kwargs: Any):
        raise _readonly_error("entities.update")

    def delete(self, *args: Any, **kwargs: Any):
        raise _readonly_error("entities.delete")


class _TemporalRelationView:
    """Read-only relation facade pinned to `(as_of, known_at)`."""

    def __init__(self, kb: KB, *, as_of: str | None, known_at: str | None) -> None:
        self._kb = kb
        self._as_of = as_of
        self._known_at = known_at

    def get(self, relation_id_: Any) -> Relation | None:
        return self._kb.relations.get(relation_id_, as_of=self._as_of, known_at=self._known_at)

    def history(self, relation_id_: Any) -> list[Relation]:
        return self._kb.relations.history(relation_id_)

    versions = history
    revisions = history

    def list(self, **kwargs: Any):
        kwargs.setdefault("as_of", self._as_of)
        kwargs.setdefault("known_at", self._known_at)
        return self._kb.relations.list(**kwargs)

    def create(self, *args: Any, **kwargs: Any):
        raise _readonly_error("relations.create")

    def update(self, *args: Any, **kwargs: Any):
        raise _readonly_error("relations.update")

    def delete(self, *args: Any, **kwargs: Any):
        raise _readonly_error("relations.delete")


class TemporalKB:
    """Read-only bi-temporal snapshot view returned by `kb.at(as_of=..., known_at=...)`."""

    def __init__(self, kb: KB, *, as_of: str | None = None, known_at: str | None = None) -> None:
        self._kb = kb
        self.as_of = as_of
        self.known_at = known_at
        self.namespace = kb.namespace
        self.entities = _TemporalEntityView(kb, as_of=as_of, known_at=known_at)
        self.relations = _TemporalRelationView(kb, as_of=as_of, known_at=known_at)
        self.views = _ViewResource(kb, as_of=as_of, known_at=known_at)
        self.media = _TemporalMediaView(kb, as_of=as_of, known_at=known_at)
        self.wiki = _TemporalWikiView(kb, as_of=as_of, known_at=known_at)

    def at(self, as_of: Any = None, known_at: Any = None) -> TemporalKB:
        return TemporalKB(
            self._kb,
            as_of=_time(as_of, "as_of") if as_of is not None else self.as_of,
            known_at=_time(known_at, "known_at") if known_at is not None else self.known_at,
        )

    def neighborhood(self, entity_id_: Any, *, relation_types: list[str] | None = None) -> Neighborhood:
        return self._kb.neighborhood(
            entity_id_,
            as_of=self.as_of,
            known_at=self.known_at,
            relation_types=relation_types,
        )

    def retrieve(self, query: str, **kwargs: Any) -> Retrieval:
        kwargs.setdefault("as_of", self.as_of)
        kwargs.setdefault("known_at", self.known_at)
        return self._kb.retrieve(query, **kwargs)

    def recall(self, question: str, **kwargs: Any) -> RecallResult:
        kwargs.setdefault("as_of", self.as_of)
        kwargs.setdefault("known_at", self.known_at)
        return self._kb.recall(question, **kwargs)

    def check_answerable(self, question: str, **kwargs: Any) -> AnswerReport:
        kwargs.setdefault("as_of", self.as_of)
        kwargs.setdefault("known_at", self.known_at)
        return self._kb.check_answerable(question, **kwargs)

    def remember(self, *args: Any, **kwargs: Any):
        raise _readonly_error("remember")

    def batch(self):
        raise _readonly_error("batch")
