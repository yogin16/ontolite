"""Pluggable stage Protocols and typed contracts. Pure Python stdlib."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

TierLevel = Literal["light", "balanced", "semantic", "max"]

TIER_ORDER: dict[str, int] = {
    "light": 0,
    "balanced": 1,
    "semantic": 2,
    "max": 3,
}


@runtime_checkable
class Stage(Protocol):
    """Minimal base contract implemented by all pluggable pipeline stages."""

    name: str
    tier: TierLevel


@runtime_checkable
class LLMClient(Protocol):
    """Caller-owned JSON-generating model interface."""

    def generate(self, *, system: str, user: str, output: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class Embedder(Protocol):
    """Caller-owned embedding interface."""

    def embed(self, texts: list[str]) -> list[list[float]]: ...


@dataclass
class ChunkInput:
    chunk_id: str
    ordinal: int
    text: str
    search_text: str | None = None


@dataclass
class ExtractionContext:
    source_id: str
    catalog: Any
    known_entities: list[dict[str, Any]] = field(default_factory=list)
    instructions: Any = None
    prompts: dict[str, Any] | None = None


@dataclass
class ExtractedChunkFacts:
    chunk_id: str | None = None
    entities: list[dict[str, Any]] = field(default_factory=list)
    relations: list[dict[str, Any]] = field(default_factory=list)
    preferences: list[dict[str, Any]] = field(default_factory=list)
    decisions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ExtractionOutput:
    chunks: list[ExtractedChunkFacts] = field(default_factory=list)
    tier_used: str = "regex"
    model: str | None = None
    escalated: int = 0

    def merged_payload(self) -> dict[str, list[dict[str, Any]]]:
        entities: list[dict[str, Any]] = []
        relations: list[dict[str, Any]] = []
        preferences: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        for chunk in self.chunks:
            entities.extend(chunk.entities)
            relations.extend(chunk.relations)
            preferences.extend(chunk.preferences)
            decisions.extend(chunk.decisions)
        return {
            "entities": entities,
            "relations": relations,
            "preferences": preferences,
            "decisions": decisions,
        }


@runtime_checkable
class Extractor(Stage, Protocol):
    """Extracts structured facts from text chunks."""

    def extract(self, chunks: list[ChunkInput], context: ExtractionContext) -> ExtractionOutput: ...


@dataclass
class EntityCandidate:
    type: str
    name: str
    aliases: list[str] = field(default_factory=list)
    external_ids: dict[str, str] = field(default_factory=dict)
    props: dict[str, Any] = field(default_factory=dict)
    domain: str | None = None
    id: str | None = None


@dataclass
class ResolutionDecision:
    target_id: str | None
    confidence: float = 1.0
    match: str = "none"
    reason: str | None = None
    tier_used: str = "default"
    model: str | None = None
    escalated: bool = False


@runtime_checkable
class Resolver(Stage, Protocol):
    """Decides whether a candidate entity merges into an existing stored entity."""

    def resolve(self, candidate: EntityCandidate, kb: Any) -> ResolutionDecision: ...


@dataclass
class RelationDraft:
    id: str
    from_entity: str
    type: str
    to_entity: str
    props: dict[str, Any] = field(default_factory=dict)
    event_time: str | None = None
    confidence: float = 1.0


@dataclass
class RivalVerdict:
    rival_id: str
    rival_revision: int
    action: str  # "supersede" | "refine" | "coexist" | "warn" | "reject_new"
    reason: str | None = None
    confidence: float = 1.0
    invalidated_at: str | None = None
    certified_by: str | None = None


@dataclass
class ContradictionDecision:
    verdicts: list[RivalVerdict] = field(default_factory=list)
    reject_new: bool = False
    warnings: list[Any] = field(default_factory=list)
    tier_used: str = "warn"
    model: str | None = None
    escalated: bool = False
    reason: str | None = None
    rejected_invalidated_at: str | None = None
    rejected_by: str | None = None


@runtime_checkable
class ContradictionResolver(Stage, Protocol):
    """Evaluates a candidate relation against active rivals."""

    def evaluate(self, draft: RelationDraft, rivals: list[Any], kb: Any) -> ContradictionDecision: ...


@dataclass
class QueryPlan:
    raw_query: str
    subqueries: list[str] = field(default_factory=list)
    expanded_tokens: set[str] = field(default_factory=set)
    type: str | None = None
    domain: str | None = None
    where: dict[str, Any] | None = None
    relation_types: list[str] | None = None
    as_of: str | None = None
    known_at: str | None = None
    sql: str | None = None
    sql_params: list[Any] = field(default_factory=list)
    sql_rows: list[dict[str, Any]] = field(default_factory=list)
    sql_entity_ids: list[str] = field(default_factory=list)
    tier_used: str = "none"
    model: str | None = None
    escalated: bool = False
    note: str | None = None


@runtime_checkable
class QueryPlanner(Stage, Protocol):
    """Plans query expansion, structured filters, or sandboxed SQL before seeding."""

    def plan(self, query: str, kb: Any, options: dict[str, Any]) -> QueryPlan: ...


@runtime_checkable
class Seeder(Stage, Protocol):
    """Selects and ranks initial seed entities."""

    def seed(self, plan: QueryPlan, kb: Any, options: dict[str, Any]) -> tuple[list[Any], dict[str, Any], dict[str, Any]]: ...


@runtime_checkable
class Traverser(Stage, Protocol):
    """Expands seed entities into a subgraph."""

    def walk(self, seeds: list[Any], kb: Any, options: dict[str, Any]) -> tuple[Any, list[str], set[str], dict[str, Any]]: ...


@runtime_checkable
class Reranker(Stage, Protocol):
    """Orders retrieved passages for final context rendering."""

    def rerank(
        self,
        query: str,
        passages: list[str],
        subgraph: Any,
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[list[str], dict[str, Any]]: ...


@runtime_checkable
class AnswerabilityChecker(Stage, Protocol):
    """Checks whether the knowledge base can answer a question."""

    def check(self, question: str, kb: Any, options: dict[str, Any]) -> Any: ...


@dataclass
class SurvivorshipContext:
    entity_id: str
    entity_type: str
    field: str
    current_value: Any
    incoming_value: Any
    current_meta: dict[str, Any] = field(default_factory=dict)
    incoming_meta: dict[str, Any] = field(default_factory=dict)
    rule: Any = "last_write"


@dataclass
class SurvivorshipDecision:
    value: Any
    winner: str  # "incoming" | "current" | "merged"
    reason: str | None = None
    strategy: str = "last_write"


@runtime_checkable
class SurvivorshipPolicy(Protocol):
    """Resolves per-property value conflicts during entity writes."""

    def resolve_prop(
        self,
        field: str,
        current_value: Any,
        incoming_value: Any,
        *,
        current_meta: dict[str, Any],
        incoming_meta: dict[str, Any],
        rule: Any,
    ) -> SurvivorshipDecision: ...


@dataclass(frozen=True)
class StoreCapabilities:
    """Declared feature matrix of a storage backend so callers and stages stay backend-agnostic."""

    backend: str = "sqlite"
    transactions: bool = True
    bitemporal: bool = True
    fts: bool = True
    sql_views: bool = True
    vector_index: bool = False
    multi_writer: bool = False
    optimistic_concurrency: bool = True
    single_file: bool = True


@runtime_checkable
class StoreConnection(Protocol):
    """Minimal storage/transaction handle returned by `Store.connect(namespace)`."""

    namespace: str

    def transaction(self) -> Any: ...
    def close(self) -> None: ...
    def execute(self, sql: str, params: tuple | list = ()) -> Any: ...
    def fetchone(self, sql: str, params: tuple | list = ()) -> Any: ...
    def fetchall(self, sql: str, params: tuple | list = ()) -> list[Any]: ...
    def query_readonly(self, sql: str, params: Any = ()) -> list[dict[str, Any]]: ...


@runtime_checkable
class Store(Protocol):
    """Pluggable storage backend contract (`SQLiteStore` by default; Postgres/DuckDB/Graph in future)."""

    backend: str
    capabilities: StoreCapabilities

    def connect(self, namespace: str) -> StoreConnection: ...


@dataclass(frozen=True)
class SecurityContext:
    """Optional principal/scope/marking envelope carried through governed operations and access policies."""

    principal: str | None = None
    scopes: tuple[str, ...] = ()
    markings: tuple[str, ...] = ()
    tenant: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class AccessPolicy(Protocol):
    """Optional authorization hook invoked before governed actions or filtered reads."""

    def authorize(self, *, action: str, context: SecurityContext, resource: Any = None) -> bool: ...


@runtime_checkable
class BlobStore(Protocol):
    """Pluggable content-addressed binary storage backend for `kb.media` (SQLite, local sidecar, S3, Blobasaur, etc.)."""

    name: str

    def put(self, sha256: str, data: bytes, *, namespace: str = "default", created_at: str = "") -> dict[str, Any]: ...

    def get(self, sha256: str, *, namespace: str = "default") -> bytes | None: ...

    def exists(self, sha256: str, *, namespace: str = "default") -> bool: ...

    def delete(self, sha256: str, *, namespace: str = "default") -> bool: ...

    def list_keys(self, *, namespace: str = "default") -> list[str]: ...


def model_name(client: Any) -> str | None:
    """Best-effort model identifier for audit rows and embedding cache keys."""
    if client is None:
        return None
    for attr in ("model", "model_name", "name"):
        value = getattr(client, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return type(client).__name__


__all__ = [
    "TierLevel",
    "TIER_ORDER",
    "Stage",
    "StoreCapabilities",
    "StoreConnection",
    "Store",
    "SecurityContext",
    "AccessPolicy",
    "BlobStore",
    "LLMClient",
    "Embedder",
    "ChunkInput",
    "ExtractionContext",
    "ExtractedChunkFacts",
    "ExtractionOutput",
    "Extractor",
    "EntityCandidate",
    "ResolutionDecision",
    "Resolver",
    "RelationDraft",
    "RivalVerdict",
    "ContradictionDecision",
    "ContradictionResolver",
    "QueryPlan",
    "QueryPlanner",
    "Seeder",
    "Traverser",
    "Reranker",
    "AnswerabilityChecker",
    "SurvivorshipContext",
    "SurvivorshipDecision",
    "SurvivorshipPolicy",
    "model_name",
]
