"""Public records, errors, identifiers, and the identifier check used by DDL."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from typing import Any, Callable

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NAMESPACE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_SLUG = re.compile(r"[^\w\s]+", re.UNICODE)
_CAMEL_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")

# Organization-like types share a slug once the legal tail is gone.
_ORG_TYPES = {
    "company",
    "organization",
    "organisation",
    "org",
    "corporation",
    "corp",
    "business",
    "firm",
    "institution",
    "agency",
    "employer",
    "vendor",
    "bank",
    "subsidiary",
    "brand",
}
_ORG_SUFFIXES = {
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "co",
    "company",
    "ltd",
    "limited",
    "llc",
    "llp",
    "lp",
    "plc",
    "group",
    "holdings",
    "gmbh",
    "ag",
    "sa",
    "nv",
    "the",
}

ENTITY_KEYS = {
    "id",
    "type",
    "name",
    "aliases",
    "external_ids",
    "source_times",
    "domain",
    "props",
    "properties",
    "event_time",
    "confidence",
}
RELATION_KEYS = {
    "id",
    "from_entity",
    "from",
    "to_entity",
    "to",
    "type",
    "props",
    "properties",
    "event_time",
    "confidence",
}
PREFERENCE_KEYS = {
    "id",
    "subject",
    "key",
    "value",
    "stance",
    "strength",
    "about_entity",
    "event_time",
}
DECISION_KEYS = {
    "id",
    "title",
    "actor",
    "steps",
    "rationale",
    "summary",
    "outcome_entity",
    "alternative_entities",
    "status",
    "event_time",
}


class OntoliteError(Exception):
    """Every failure raised by the library."""

    code = "error"

    def __init__(self, message: str, *, code: str | None = None, field: str | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.field = field


class ValidationError(OntoliteError):
    code = "validation"


class NotFoundError(OntoliteError):
    code = "not_found"


class ConflictError(OntoliteError):
    code = "conflict"


def validate_ident(name: str, *, what: str = "identifier") -> str:
    """Reject anything that is not a safe SQL identifier."""
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValidationError(
            f"invalid {what} {name!r}",
            code="invalid_ident",
            field=what,
        )
    return name


def validate_namespace(name: str) -> str:
    if not isinstance(name, str) or not _NAMESPACE.fullmatch(name):
        raise ValidationError(
            f"invalid namespace {name!r}",
            code="invalid_namespace",
            field="namespace",
        )
    return name


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def loads(value: str | None, default: Any) -> Any:
    if value is None or value == "":
        return default
    return json.loads(value)


def plain(value: Any) -> Any:
    if is_dataclass(value):
        return {key: plain(item) for key, item in asdict(value).items()}
    if callable(getattr(value, "model_dump", None)):
        try:
            return plain(value.model_dump(mode="json"))
        except TypeError:
            return plain(value.model_dump())
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_time(value: Any, *, field_name: str = "time") -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"invalid {field_name}", code="invalid_time", field=field_name)
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text + "T00:00:00Z"
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(
            f"invalid {field_name} {value!r}",
            code="invalid_time",
            field=field_name,
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def age_days(now: str, then: str) -> float:
    end = datetime.fromisoformat(now.replace("Z", "+00:00"))
    start = datetime.fromisoformat(then.replace("Z", "+00:00"))
    return max(0.0, (end - start).total_seconds() / 86400.0)


def slug(text: str) -> str:
    folded = unicodedata.normalize("NFC", text).casefold()
    folded = folded.replace("+", " plus ").replace("#", " sharp ")
    folded = _SLUG.sub(" ", folded)
    folded = folded.replace("_", " ")
    parts = [part for part in folded.split() if part]
    return "-".join(parts)


def _orgish(type_name: str) -> bool:
    token = slug(type_name).split("-")[0] if type_name else ""
    return token in _ORG_TYPES or type_name.casefold() in _ORG_TYPES


def name_slug(type_name: str, name: str) -> str:
    base = slug(name)
    if not _orgish(type_name):
        return base
    parts = [part for part in base.split("-") if part]
    if parts and parts[0] == "the":
        parts = parts[1:]
    while len(parts) > 1 and parts[-1] in _ORG_SUFFIXES:
        parts = parts[:-1]
    return "-".join(parts)


def entity_id(type_name: str, name: str) -> str:
    type_part = slug(type_name)
    leaf = name_slug(type_name, name)
    if not type_part or not leaf:
        raise ValidationError(
            "type and name are required to build an entity id",
            code="invalid_id",
            field="id",
        )
    return f"{type_part}:{leaf}"


def type_name(value: Any) -> str:
    """Return a type name from a string or an `@entity`, `@interface`, or `@relation` class."""
    if isinstance(value, str):
        return value
    if isinstance(value, type):
        for attr, key in (
            ("__ontolite_relation__", "type"),
            ("__ontolite_entity__", "name"),
            ("__ontolite_interface__", "name"),
        ):
            opts = value.__dict__.get(attr)
            if isinstance(opts, dict):
                named = opts.get(key)
                return str(named) if named else value.__name__
        return value.__name__
    raise ValidationError(
        f"expected a type name or model class, got {type(value).__name__}",
        code="invalid_type",
        field="type",
    )


def normalize_rel_type(value: Any) -> str:
    """Normalize a relation type string or `@relation` class to its stored name."""
    if not isinstance(value, str):
        value = type_name(value)
    text = value.strip()
    text = _CAMEL_1.sub(r"\1_\2", text)
    text = _CAMEL_2.sub(r"\1_\2", text)
    text = re.sub(r"[\s\-]+", "_", text)
    text = re.sub(r"[^A-Za-z0-9_]", "", text)
    text = re.sub(r"_+", "_", text).strip("_")
    if not text:
        raise ValidationError("empty relation type", code="invalid_relation_type", field="type")
    return text.upper()


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def relation_id(src: str, rel_type: str, dst: str) -> str:
    return "relation:" + _digest(f"{src}\n{normalize_rel_type(rel_type)}\n{dst}")


def preference_id(subject: str, stance: str, key: str, value: str) -> str:
    return "preference:" + _digest(f"{subject}|{stance}|{key}|{value}")


def decision_id(actor: str | None, title: str) -> str:
    return "decision:" + _digest(f"{actor or ''}|{slug(title)}")


def display_from_slug(value: str) -> str:
    words = [part for part in value.split("-") if part]
    return " ".join(word[:1].upper() + word[1:] if word else word for word in words)


def closest_key(given: str, known: set[str]) -> str | None:
    import difflib

    match = difflib.get_close_matches(given, sorted(known), n=1, cutoff=0.6)
    return match[0] if match else None


def reject_unknown(payload: dict, known: set[str], *, where: str) -> None:
    for key in payload:
        if key in known:
            continue
        guess = closest_key(str(key), known)
        hint = f"; did you mean {guess!r}" if guess else ""
        raise ValidationError(
            f"unknown key {key!r} in {where}{hint}",
            code="unknown_key",
            field=str(key),
        )


@dataclass
class Warning:
    code: str
    message: str
    field: str | None = None


@dataclass
class Entity:
    id: str
    type: str
    name: str
    domain: str | None = None
    aliases: list[str] = field(default_factory=list)
    props: dict[str, Any] = field(default_factory=dict)
    external_ids: dict[str, str] = field(default_factory=dict)
    source_times: dict[str, dict[str, str]] = field(default_factory=dict)
    relevance: float | None = None
    usage_count: int = 0
    created_at: str = ""
    updated_at: str = ""
    archived_at: str | None = None
    prop_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    revision: int = 1
    event_time: str | None = None
    is_current: bool = True
    invalidated_at: str | None = None
    invalidated_known_at: str | None = None
    warnings: list[Warning] = field(default_factory=list)

    @property
    def properties(self) -> dict[str, Any]:
        return self.props

    @property
    def pinned_props(self) -> dict[str, dict[str, str]]:
        pinned: dict[str, dict[str, str]] = {}
        for key, meta in self.prop_meta.items():
            if isinstance(meta, dict) and meta.get("pinned_by"):
                entry: dict[str, str] = {"pinned_by": str(meta["pinned_by"])}
                if meta.get("pinned_at"):
                    entry["pinned_at"] = str(meta["pinned_at"])
                pinned[key] = entry
        return pinned

    @property
    def link(self) -> Any:
        """Relations named from this entity, as in `contract.link.company`."""
        return bound_kb(self).entities._links_for(self)


def bind_entity(entity: Entity, kb: Any) -> Entity:
    """Attach a stored entity to the knowledge base that loaded it."""
    if entity is not None:
        object.__setattr__(entity, "_kb", kb)
    return entity


def bound_kb(entity: Entity) -> Any:
    """Return the knowledge base that produced `entity`."""
    kb = getattr(entity, "_kb", None)
    if kb is None:
        raise ValidationError(
            "this entity is not attached to a knowledge base",
            code="unbound_entity",
            field="entity",
        )
    return kb


@dataclass
class Relation:
    id: str
    revision: int
    from_entity: str
    type: str
    to_entity: str
    props: dict[str, Any] = field(default_factory=dict)
    event_time: str | None = None
    is_current: bool = True
    invalidated_by: str | None = None
    invalidated_at: str | None = None
    invalidated_known_at: str | None = None
    certified_by: str | None = None
    certified_at: str | None = None
    confidence: float = 1.0
    created_at: str = ""
    warnings: list[Warning] = field(default_factory=list)

    @property
    def properties(self) -> dict[str, Any]:
        return self.props

    @property
    def certified(self) -> bool:
        return bool(self.certified_by)


@dataclass
class Preference:
    id: str
    revision: int
    subject: str
    key: str
    value: str
    stance: str
    strength: float | None = None
    about_entity: str | None = None
    event_time: str | None = None
    is_current: bool = True
    created_at: str = ""


@dataclass
class Decision:
    id: str
    title: str
    actor: str | None = None
    steps: list[str] = field(default_factory=list)
    rationale: str | None = None
    summary: str | None = None
    outcome_entity: str | None = None
    alternative_entities: list[str] = field(default_factory=list)
    status: str | None = None
    event_time: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass
class Comment:
    id: str
    entity_id: str
    body: str
    by: str | None
    at: str


def stored_id(value: Any, *kinds: type) -> str:
    """Return `value.id` for a stored record, or `value` when it is already an id string."""
    if kinds and isinstance(value, kinds):
        return value.id
    if isinstance(value, str):
        return value
    expected = ", ".join(kind.__name__ for kind in kinds) if kinds else "record"
    raise ValidationError(
        f"expected a {expected} or id, got {type(value).__name__}",
        code="invalid_id",
        field="id",
    )


@dataclass
class Evidence:
    source: str
    version: str
    chunk: str | None
    quote: str | None
    confidence: float
    target_id: str | None = None


@dataclass
class Page:
    items: list[Any]
    next_cursor: str | None = None


@dataclass
class MergeRecord:
    id: str
    keep: str
    drop: str
    reason: str | None
    at: str
    reverted_at: str | None = None


@dataclass
class NonDuplicate:
    left: str
    right: str
    reason: str | None = None
    at: str = ""


@dataclass
class SourceDiff:
    kept: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)


@dataclass
class AuditEntry:
    id: str
    stage: str
    target_id: str | None
    tier_used: str
    model: str | None
    verdict: str
    reason: str | None = None
    confidence: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""


@dataclass
class InsertResult:
    entities: list[Entity] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    preferences: list[Preference] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    warnings: list[Warning] = field(default_factory=list)
    tiers: dict[str, str] = field(default_factory=dict)
    source_diff: SourceDiff | None = None
    trace: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class Seed:
    id: str
    score: float


@dataclass
class Candidate:
    id: str
    type: str
    name: str
    score: float
    match: str


@dataclass
class Subgraph:
    entities: list[Entity] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    preferences: list[Preference] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)


@dataclass
class Retrieval:
    context: str
    seeds: list[Seed]
    subgraph: Subgraph
    hubs: list[str]
    tiers: dict[str, str]
    query: str
    trace: dict[str, dict[str, Any]] = field(default_factory=dict)

    def _repr_html_(self) -> str:
        """Render an interactive offline SVG graph widget for Jupyter notebooks."""
        from ontolite.viz import render_graph_html

        return render_graph_html(self, embedded=True)


@dataclass
class TermHit:
    term: str
    status: str
    matches: list[str]
    certified: bool


@dataclass
class AnswerReport:
    verdict: str
    terms: list[TermHit]
    missing: list[str]
    hub_only: list[str]
    tier: str = "lexical"
    reason: str | None = None


@dataclass
class Lint:
    code: str
    id: str
    message: str


@dataclass
class Readiness:
    ready: bool
    counts: dict[str, int]
    lint: list[Lint]
    has_schema: bool


@dataclass
class Diff:
    entities_created: list[str] = field(default_factory=list)
    entities_revised: list[str] = field(default_factory=list)
    relations_added: list[str] = field(default_factory=list)
    relations_revised: list[str] = field(default_factory=list)
    relations_retired: list[str] = field(default_factory=list)
    relations_certified: list[str] = field(default_factory=list)
    relations_uncertified: list[str] = field(default_factory=list)
    preferences_added: list[str] = field(default_factory=list)
    preferences_revised: list[str] = field(default_factory=list)
    decisions_created: list[str] = field(default_factory=list)
    decisions_updated: list[str] = field(default_factory=list)
    entities_merged: list[str] = field(default_factory=list)
    entities_unmerged: list[str] = field(default_factory=list)
    source_versions_added: list[str] = field(default_factory=list)
    comments_added: list[str] = field(default_factory=list)


@dataclass
class DecayResult:
    dry_run: bool
    entities: list[dict[str, Any]]


@dataclass
class PruneResult:
    dry_run: bool
    entities: list[str]
    relations: list[str]


@dataclass
class Duplicate:
    left: str
    right: str
    score: float


@dataclass
class Contradiction:
    type: str
    side: str
    entity_id: str
    max_count: int
    relation_ids: list[str]


@dataclass
class DedupePlan:
    dry_run: bool
    groups: list[dict[str, Any]]


@dataclass
class Proposal:
    type: str
    fields: list[str]
    count: int
    entity_ids: list[str]


@dataclass
class SchemaPatchProposal:
    """Reviewable ontology evolution patch returned by `kb.schema.propose_patch()`."""

    entities: list[dict[str, Any]] = field(default_factory=list)
    relations: list[dict[str, Any]] = field(default_factory=list)
    interfaces: list[dict[str, Any]] = field(default_factory=list)
    remove_fields: list[tuple[str, str]] = field(default_factory=list)
    remove_relations: list[str] = field(default_factory=list)
    remove_entities: list[str] = field(default_factory=list)
    classification: str = "noop"
    reasons: list[str] = field(default_factory=list)
    tier_used: str = "deterministic"
    model: str | None = None

    @property
    def is_empty(self) -> bool:
        """True when the proposal contains no schema additions, edits, or removals."""
        return not (
            self.entities
            or self.relations
            or self.interfaces
            or self.remove_fields
            or self.remove_relations
            or self.remove_entities
        )

    def to_patch_kwargs(self) -> dict[str, Any]:
        """Return keyword arguments ready for `kb.schema.patch(**proposal.to_patch_kwargs())`."""
        return {
            "interfaces": list(self.interfaces),
            "entities": list(self.entities),
            "relations": list(self.relations),
            "remove_fields": list(self.remove_fields),
            "remove_relations": list(self.remove_relations),
            "remove_entities": list(self.remove_entities),
        }


@dataclass
class Neighborhood:
    entity: Entity | None
    outgoing: list[Relation] = field(default_factory=list)
    incoming: list[Relation] = field(default_factory=list)
    neighbors: dict[str, Entity] = field(default_factory=dict)
    as_of: str | None = None
    known_at: str | None = None

    def _repr_html_(self) -> str:
        """Render an interactive offline 1-hop SVG graph widget for Jupyter notebooks."""
        from ontolite.viz import render_graph_html

        return render_graph_html(self, embedded=True)


@dataclass
class Checkpoint:
    name: str
    recorded_at: str
    previous_at: str
    diff: Diff
    snapshot_path: str | None = None


@dataclass
class ExpireItem:
    entity_id: str
    expired_at: str
    previous_status: str | None
    retired_relations: list[str] = field(default_factory=list)
    unpinned_self: list[str] = field(default_factory=list)
    unpinned_related: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class ExpirePlan:
    dry_run: bool
    type: str
    items: list[ExpireItem] = field(default_factory=list)


@dataclass
class OrphanReport:
    type: str
    relation_type: str
    direction: str
    unlinked: list[str] = field(default_factory=list)
    inactive_linked: list[str] = field(default_factory=list)


Clock = Callable[[], Any]
EmbedFn = Callable[[list[str]], list[list[float]]]
