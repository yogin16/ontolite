"""ontolite — a versioned knowledge base in one SQLite file."""

from __future__ import annotations

import os
from typing import Any

from ._config import load_config_file, resolve_kb_config
from .branching import Branch, ScenarioHandle
from .dsl import FieldRef, FilterExpr, OrderSpec, refs
from .events import EVENT_NAMES, Event, EventBus
from .export_md import export_markdown
from .kb import KB, SQLiteStore, TemporalKB
from .maintenance import Maintenance, MaintenanceReport, TaskOutcome, TaskSpec
from .models import (
    AnswerReport,
    AuditEntry,
    BranchConflict,
    BranchDiff,
    BranchRef,
    BriefResult,
    Candidate,
    ChangeProposal,
    Checkpoint,
    Comment,
    ConflictError,
    Decision,
    Diff,
    Entity,
    Evidence,
    ExpireItem,
    ExpirePlan,
    InsertResult,
    Lint,
    MediaChunk,
    MediaItem,
    MediaRef,
    MergeRecord,
    Neighborhood,
    NonDuplicate,
    NotFoundError,
    OntoliteError,
    OrphanReport,
    Page,
    Preference,
    PromoteResult,
    Proposal,
    ProposalCheck,
    ProposalCheckReport,
    ProposalMergeResult,
    ProposalReview,
    PruneResult,
    Readiness,
    RecallResult,
    Relation,
    Retrieval,
    SchemaPatchProposal,
    SourceDiff,
    TermHit,
    ValidationError,
    Warning,
    WikiEntry,
    WikiHit,
    WikiPage,
    decision_id,
    entity_id,
    normalize_rel_type,
    normalize_wiki_path,
    preference_id,
    relation_id,
    wiki_page_id,
)
from .protocols import (
    AccessPolicy,
    AnswerabilityChecker,
    BlobStore,
    ChunkInput,
    ContradictionDecision,
    ContradictionResolver,
    Embedder,
    EntityCandidate,
    ExtractedChunkFacts,
    ExtractionContext,
    ExtractionOutput,
    Extractor,
    LLMClient,
    QueryPlan,
    QueryPlanner,
    RelationDraft,
    Reranker,
    ResolutionDecision,
    Resolver,
    RivalVerdict,
    SecurityContext,
    Seeder,
    Stage,
    Store,
    StoreCapabilities,
    StoreConnection,
    SurvivorshipContext,
    SurvivorshipDecision,
    SurvivorshipPolicy,
    TierLevel,
    Traverser,
)
from .actions import (
    ActionContext,
    ActionJob,
    ActionJobResult,
    ActionPreview,
    ActionSpec,
    ActionTrigger,
    Actions,
    BoundActions,
    DrainReport,
    action,
    trigger,
)
from .presets import apply_preset, list_presets, load_preset, render_mcp_config
from .resources.entities import EntitySet
from .resources.media import LocalBlobStore, SQLiteBlobStore
from .schema import InterfaceType, Schema, entity, indexed, interface, link, prop, relation, source_priority
from .service import Service
from .stages import StageRegistry, stages
from .storage_ops import SQLiteStoreOps, StoreOps
from .survivorship import DefaultSurvivorshipPolicy
from .tiers import TierConfig
from .tools import ToolRegistry
from .views import EdgeHop, GraphView, ViewSet, hop
from .viz import export_graph_html, render_dot, render_graph_html, render_mermaid

__version__ = "0.3.0"


def open(
    path: str | os.PathLike[str] | Store | SQLiteStore = ":memory:",
    *,
    namespace: str = "default",
    level: str | None = None,
    max_tier: str | None = None,
    cap_policy: str | None = None,
    config: TierConfig | None = None,
    preset: str | os.PathLike[str] | None = None,
    schema: dict[str, Any] | Schema | None = None,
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
) -> KB:
    """Open a knowledge base. A path creates the SQLite file. ``":memory:"`` never touches disk."""
    store = SQLiteStore(path) if isinstance(path, (str, os.PathLike)) else path
    return KB(
        store,
        namespace=namespace,
        level=level,
        max_tier=max_tier,
        cap_policy=cap_policy,
        config=config,
        preset=preset,
        schema=schema,
        schema_mode=schema_mode,
        contradiction=contradiction,
        resolver=resolver,
        llm=llm,
        embedder=embedder,
        extractor=extractor,
        extraction=extraction,
        query_planner=query_planner,
        seeds=seeds,
        traversal=traversal,
        reranker=reranker,
        answerability=answerability,
        survivorship=survivorship,
        vector_cache=vector_cache,
        blob_store=blob_store,
        actions=actions,
        clock=clock,
    )


def open_from_config(
    config_path: str | os.PathLike[str],
    profile: str | None = None,
    *,
    path: str | os.PathLike[str] | Store | SQLiteStore | None = None,
    namespace: str | None = None,
    schema: dict[str, Any] | Schema | None = None,
    schema_mode: str | None = None,
    llm: Any = None,
    embedder: Any = None,
    extractor: Any = None,
    survivorship: Any = None,
    vector_cache: bool | None = None,
    clock: Any = None,
) -> KB:
    """Open a `KB` from an explicit `.yaml`/`.yml`/`.toml`/`.json` config file and optional `profile`."""
    data = load_config_file(config_path)
    kb_opts, tier_dict = resolve_kb_config(data, profile=profile)
    resolved_path = path if path is not None else kb_opts.get("path", ":memory:")
    resolved_ns = namespace if namespace is not None else str(kb_opts.get("namespace", "default"))
    resolved_schema_mode = schema_mode if schema_mode is not None else str(kb_opts.get("schema_mode", "warn"))
    resolved_vector_cache = (
        vector_cache if vector_cache is not None else bool(kb_opts.get("vector_cache", False))
    )
    resolved_survivorship = survivorship if survivorship is not None else kb_opts.get("survivorship")
    tier_cfg = (
        TierConfig.resolve(llm=llm, embedder=embedder, extractor=extractor, **tier_dict)
        if tier_dict
        else None
    )
    return open(
        resolved_path,
        namespace=resolved_ns,
        config=tier_cfg,
        schema=schema,
        schema_mode=resolved_schema_mode,
        llm=llm,
        embedder=embedder,
        extractor=extractor,
        survivorship=resolved_survivorship,
        vector_cache=resolved_vector_cache,
        clock=clock,
    )


__all__ = [
    # Golden-path core surface
    "open",
    "open_from_config",
    "KB",
    "TemporalKB",
    "Service",
    "Schema",
    "entity",
    "relation",
    "interface",
    "action",
    "trigger",
    "prop",
    "link",
    "indexed",
    "source_priority",
    # Declarative GraphView, EntitySet & typed filter DSL
    "EntitySet",
    "GraphView",
    "EdgeHop",
    "ViewSet",
    "hop",
    "refs",
    "FieldRef",
    "FilterExpr",
    "OrderSpec",
    # Scenarios, branches & results
    "Branch",
    "BranchRef",
    "ScenarioHandle",
    "BriefResult",
    "RecallResult",
    "BranchConflict",
    "BranchDiff",
    "PromoteResult",
    "ChangeProposal",
    "ProposalCheck",
    "ProposalCheckReport",
    "ProposalReview",
    "ProposalMergeResult",
    "Entity",
    "Relation",
    "Preference",
    "Decision",
    "Comment",
    "Neighborhood",
    "Retrieval",
    "Diff",
    "Checkpoint",
    "Page",
    "WikiPage",
    "WikiEntry",
    "WikiHit",
    "MediaRef",
    "MediaItem",
    "MediaChunk",
    "BlobStore",
    "SQLiteBlobStore",
    "LocalBlobStore",
    # Storage, tiers & governed services
    "SQLiteStore",
    "Store",
    "StoreCapabilities",
    "StoreOps",
    "SQLiteStoreOps",
    "TierConfig",
    "Actions",
    "ActionSpec",
    "ActionPreview",
    "ActionContext",
    "ActionTrigger",
    "ActionJob",
    "ActionJobResult",
    "DrainReport",
    "BoundActions",
    "Maintenance",
    "EventBus",
    "ToolRegistry",
    "stages",
    "SecurityContext",
    "AccessPolicy",
    # Deterministic IDs & errors
    "entity_id",
    "relation_id",
    "preference_id",
    "decision_id",
    "normalize_rel_type",
    "normalize_wiki_path",
    "wiki_page_id",
    "OntoliteError",
    "ValidationError",
    "NotFoundError",
    "ConflictError",
    # Exporters (also available via kb.export.*)
    "export_markdown",
    "render_graph_html",
    "export_graph_html",
    "render_mermaid",
    "render_dot",
]
