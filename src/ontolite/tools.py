"""MCP tool surface backed by signature reflection. Same operations as the library, same error codes."""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Annotated, Any, Callable, Optional, get_args, get_origin

from ._typing import get_hints, unwrap_hint
from .models import OntoliteError, ValidationError, plain
from .tiers import STAGE_MODES

_UNSET: Any = object()
_FACT_PAYLOAD_KEYS = frozenset({"entities", "relations", "preferences", "decisions"})

TOOLSETS = frozenset({"full", "agent", "readonly"})
AGENT_TOOLS = frozenset(
    {
        "brief",
        "recall",
        "remember",
        "schema_inspect",
        "sql_query",
        "neighborhood",
        "entity_get",
        "entity_list",
        "diff",
        "contradictions_list",
        "wiki_index",
        "wiki_ls",
        "wiki_read",
        "wiki_grep",
        "wiki_write",
        "media_list",
        "media_get",
        "media_search",
        "media_citations",
        "branch_list",
        "proposal_list",
        "proposal_get",
        "proposal_diff",
        "proposal_check",
        "proposal_open",
    }
)
_CERTIFY_TOOLS = frozenset({"certify", "entity_pin", "entity_unpin", "wiki_pin", "wiki_unpin"})
_DELETE_TOOLS = frozenset({"entity_delete", "relation_delete", "maintenance_prune", "wiki_delete", "media_delete"})

_MCP_INSTRUCTIONS = (
    "OntoLite is a bi-temporal SQLite knowledge base, ontology ledger, and virtual wiki. "
    "Read `ontolite://index` (or call `wiki_index` / `brief` / `recall`) before making decisions or code changes "
    "to load the knowledge map, active preferences, prior decisions, and relevant facts. Navigate living Markdown "
    "pages with `wiki_ls`, `wiki_read`, `wiki_grep`, and `wiki_write` (which automatically syncs `[[wikilinks]]` "
    "and `[cite:source]` evidence). Store durable findings with `remember` (kind='fact', 'decision', "
    "'preference', 'note', or 'text'). Call `schema_inspect` to discover entity/relation types and SQL views "
    "before calling `sql_query`. Never attempt to override human-certified (`certified_by`) relations or pinned fields."
)

_MCP_RESOURCES = (
    {
        "uri": "ontolite://index",
        "name": "Knowledge Map Index",
        "description": "Compact L0 Markdown map of wiki pages, entity types, notes, and raw sessions for prompt prefill.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "ontolite://schema",
        "name": "Ontology Schema",
        "description": "Draft 2020-12 JSON Schema, declared types, relations, and typed SQL views.",
        "mimeType": "application/json",
    },
    {
        "uri": "ontolite://preferences",
        "name": "Active Preferences",
        "description": "Current user and agent preferences stored in the knowledge base.",
        "mimeType": "application/json",
    },
    {
        "uri": "ontolite://decisions",
        "name": "Recorded Decisions",
        "description": "Architecture, product, and workflow decisions with rationale.",
        "mimeType": "application/json",
    },
    {
        "uri": "ontolite://conflicts",
        "name": "Open Conflicts",
        "description": "Unresolved cardinality contradictions and conflict digest.",
        "mimeType": "application/json",
    },
)


class EnumValues:
    """`Annotated` metadata declaring allowed enum values (static sequence or lazy callable)."""

    def __init__(self, values: Any):
        self._values = values

    def resolve(self) -> list[Any]:
        raw = self._values() if callable(self._values) else self._values
        return list(raw)


def StageMode(stage: str) -> EnumValues:
    """`Annotated` metadata deriving enum choices directly from `tiers.STAGE_MODES`."""
    return EnumValues(lambda: sorted(STAGE_MODES[stage]))


def _json_schema_for_hint(hint: Any) -> dict[str, Any]:
    inner, marks = unwrap_hint(hint)
    origin = get_origin(inner)
    schema: dict[str, Any]
    if origin is not None and str(origin).endswith("Literal"):
        values = list(get_args(inner))
        schema = {"enum": values}
        if values and all(isinstance(v, str) for v in values):
            schema["type"] = "string"
        elif values and all(isinstance(v, bool) for v in values):
            schema["type"] = "boolean"
        elif values and all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            schema["type"] = "integer"
    elif inner is str:
        schema = {"type": "string"}
    elif inner is bool:
        schema = {"type": "boolean"}
    elif inner is int:
        schema = {"type": "integer"}
    elif inner is float:
        schema = {"type": "number"}
    elif inner is dict or origin is dict:
        schema = {"type": "object"}
    elif inner in {list, tuple, set} or origin in {list, tuple, set}:
        args = get_args(inner)
        schema = {"type": "array"}
        if args:
            elem = args[0]
            if elem is not Ellipsis and elem is not Any:
                elem_schema = _json_schema_for_hint(elem)
                if elem_schema:
                    schema["items"] = elem_schema
    elif inner is Any:
        schema = {"type": "object"}
    elif isinstance(inner, type) and callable(getattr(inner, "model_json_schema", None)):
        schema = dict(inner.model_json_schema())
    else:
        schema = {"type": "string"}

    for mark in marks:
        if isinstance(mark, EnumValues):
            schema["enum"] = mark.resolve()
    return schema


@dataclass(frozen=True)
class _ToolEntry:
    name: str
    fn: Callable[..., Any]
    read_only: bool
    description: str
    accept_raw_facts: bool = False


class ToolRegistry:
    """Reflection-backed registry of MCP tools with automatic JSON Schema derivation."""

    def __init__(self) -> None:
        self._tools: dict[str, _ToolEntry] = {}

    def clone(self) -> ToolRegistry:
        copy = ToolRegistry()
        copy._tools = dict(self._tools)
        return copy

    def tool(
        self,
        name: str | None = None,
        *,
        read_only: bool = False,
        description: str | None = None,
        _accept_raw_facts: bool = False,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a `fn(kb, ...)` handler as an MCP tool."""

        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            doc = description if description is not None else (inspect.getdoc(fn) or "")
            self._tools[tool_name] = _ToolEntry(
                name=tool_name,
                fn=fn,
                read_only=bool(read_only),
                description=doc,
                accept_raw_facts=_accept_raw_facts,
            )
            return fn

        return _decorator

    def _entry_spec(self, entry: _ToolEntry) -> dict[str, Any]:
        sig = inspect.signature(entry.fn)
        hints = get_hints(entry.fn, include_extras=True)
        params = list(sig.parameters.values())[1:]  # skip leading `kb` parameter
        properties: dict[str, Any] = {}
        required: list[str] = []
        for param in params:
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            hint = hints.get(param.name, Any)
            properties[param.name] = _json_schema_for_hint(hint)
            if param.default is inspect.Parameter.empty:
                required.append(param.name)
        input_schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            input_schema["required"] = required
        return {
            "name": entry.name,
            "description": entry.description,
            "inputSchema": input_schema,
        }

    def _tool_allowed(
        self,
        entry: _ToolEntry,
        *,
        read_only: bool = False,
        toolset: str = "full",
        no_certify: bool = False,
        no_delete: bool = False,
    ) -> tuple[bool, str, str]:
        if toolset not in TOOLSETS:
            raise ValidationError(
                f"unknown toolset {toolset!r}; expected one of {sorted(TOOLSETS)}",
                code="invalid_toolset",
                field="toolset",
            )
        effective_ro = bool(read_only) or toolset == "readonly"
        if effective_ro and not entry.read_only:
            return False, "read_only", f"tool {entry.name} is disabled in read-only mode"
        if no_certify and entry.name in _CERTIFY_TOOLS:
            return False, "certify_disabled", f"tool {entry.name} is disabled by --no-certify"
        if no_delete and entry.name in _DELETE_TOOLS:
            return False, "delete_disabled", f"tool {entry.name} is disabled by --no-delete"
        if toolset == "agent" and entry.name not in AGENT_TOOLS:
            return False, "tool_not_in_toolset", f"tool {entry.name} is not enabled in the 'agent' toolset"
        return True, "", ""

    def specs(
        self,
        *,
        read_only: bool = False,
        toolset: str = "full",
        no_certify: bool = False,
        no_delete: bool = False,
    ) -> list[dict[str, Any]]:
        """Return MCP tool specifications, filtered by `read_only`, `toolset`, `no_certify`, and `no_delete`."""
        if toolset not in TOOLSETS:
            raise ValidationError(
                f"unknown toolset {toolset!r}; expected one of {sorted(TOOLSETS)}",
                code="invalid_toolset",
                field="toolset",
            )
        out: list[dict[str, Any]] = []
        for entry in self._tools.values():
            allowed, _, _ = self._tool_allowed(
                entry,
                read_only=read_only,
                toolset=toolset,
                no_certify=no_certify,
                no_delete=no_delete,
            )
            if not allowed:
                continue
            out.append(self._entry_spec(entry))
        return out

    def to_openai_tools(
        self,
        *,
        read_only: bool = False,
        toolset: str = "full",
        no_certify: bool = False,
        no_delete: bool = False,
    ) -> list[dict[str, Any]]:
        """Export tool definitions in OpenAI / LiteLLM function-calling schema format (zero dependencies)."""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": spec["inputSchema"],
                },
            }
            for spec in self.specs(
                read_only=read_only,
                toolset=toolset,
                no_certify=no_certify,
                no_delete=no_delete,
            )
        ]

    def to_anthropic_tools(
        self,
        *,
        read_only: bool = False,
        toolset: str = "full",
        no_certify: bool = False,
        no_delete: bool = False,
    ) -> list[dict[str, Any]]:
        """Export tool definitions in Anthropic tool-use schema format (zero dependencies)."""
        return [
            {
                "name": spec["name"],
                "description": spec["description"],
                "input_schema": spec["inputSchema"],
            }
            for spec in self.specs(
                read_only=read_only,
                toolset=toolset,
                no_certify=no_certify,
                no_delete=no_delete,
            )
        ]

    def copy(self) -> ToolRegistry:
        """Return a shallow copy of this registry so custom domain tools can be added safely."""
        cloned = ToolRegistry()
        cloned._tools = dict(self._tools)
        return cloned

    def call(
        self,
        kb: Any,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        read_only: bool = False,
        toolset: str = "full",
        actor: str | None = None,
        no_certify: bool = False,
        no_delete: bool = False,
    ) -> Any:
        """Dispatch an MCP tool call with signature validation, toolset filtering, and write guardrails."""
        entry = self._tools.get(name)
        if entry is None:
            raise OntoliteError(f"unknown tool {name}", code="unknown_tool")
        allowed, code, message = self._tool_allowed(
            entry,
            read_only=read_only,
            toolset=toolset,
            no_certify=no_certify,
            no_delete=no_delete,
        )
        if not allowed:
            raise OntoliteError(message, code=code)

        args = dict(arguments or {})
        sig = inspect.signature(entry.fn)
        params = list(sig.parameters.values())[1:]
        param_map = {
            p.name: p
            for p in params
            if p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        }

        if entry.accept_raw_facts and "payload" not in args:
            # Backward-compatible shortcut: allow top-level `entities`/`relations`/... without wrapping in `payload`.
            payload_data = {k: args.pop(k) for k in list(args) if k in _FACT_PAYLOAD_KEYS}
            extra_unknown = {k: args.pop(k) for k in list(args) if k not in param_map}
            payload_data.update(extra_unknown)
            args["payload"] = payload_data

        if actor and not entry.read_only:
            if "actor" in param_map and not args.get("actor"):
                args["actor"] = actor
            if "by" in param_map and not args.get("by"):
                args["by"] = actor
            if "author" in param_map and not args.get("author"):
                args["author"] = actor
            if "source" in param_map and not args.get("source"):
                args["source"] = actor

        for key in args:
            if key not in param_map:
                raise ValidationError(
                    f"unknown argument {key!r} for tool {name}",
                    code="unknown_key",
                    field=key,
                )
        for param_name, param in param_map.items():
            if param.default is inspect.Parameter.empty and param_name not in args:
                raise ValidationError(
                    f"missing required argument {param_name!r} for tool {name}",
                    code="missing_field",
                    field=param_name,
                )
        try:
            hints = get_hints(entry.fn, include_extras=True)
        except Exception:
            hints = {}
        for param_name, value in list(args.items()):
            if not isinstance(value, dict) or param_name not in hints:
                continue
            inner, _ = unwrap_hint(hints[param_name])
            validator = getattr(inner, "model_validate", None) if isinstance(inner, type) else None
            if callable(validator):
                try:
                    args[param_name] = validator(value)
                except Exception as exc:
                    raise ValidationError(
                        f"invalid {param_name}: {exc}",
                        code="invalid_argument",
                        field=param_name,
                    ) from exc
        result = entry.fn(kb, **args)
        if actor and not entry.read_only and hasattr(kb, "_write_audit"):
            target_id = None
            if isinstance(result, dict):
                target_id = result.get("id")
            elif hasattr(result, "id"):
                target_id = getattr(result, "id", None)
            with kb.db.transaction():
                kb._write_audit(
                    stage="mcp",
                    target_id=str(target_id) if target_id else None,
                    tier_used="tool",
                    model=None,
                    verdict=name,
                    reason=actor,
                    meta={"actor": actor, "tool": name},
                )
        return result


default_registry = ToolRegistry()


@default_registry.tool("insert_facts", read_only=False, _accept_raw_facts=True)
def _tool_insert_facts(
    kb: Any,
    payload: Optional[dict[str, Any]] = None,
    event_time: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    resolver: Annotated[Optional[str], StageMode("resolver")] = None,
    contradiction: Annotated[Optional[str], StageMode("contradiction")] = None,
    schema_mode: Optional[str] = None,
    source: Optional[str] = None,
) -> Any:
    """Insert entities, relations, preferences, and decisions."""
    return kb.insert.facts(
        {} if payload is None else payload,
        event_time=event_time,
        metadata=metadata,
        resolver=resolver,
        contradiction=contradiction,
        schema_mode=schema_mode,
        source=source,
    )


@default_registry.tool("insert_text", read_only=False)
def _tool_insert_text(
    kb: Any,
    text: str,
    source_id: Optional[str] = None,
    search_text: Optional[str] = None,
    event_time: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    extraction: Annotated[Optional[str], StageMode("extraction")] = None,
    resolver: Annotated[Optional[str], StageMode("resolver")] = None,
    contradiction: Annotated[Optional[str], StageMode("contradiction")] = None,
    schema_mode: Optional[str] = None,
    replace_source: Optional[bool] = None,
    instructions: Optional[dict[str, Any]] = None,
    prompts: Optional[dict[str, Any]] = None,
    source: Optional[str] = None,
) -> Any:
    """Store a source and extract facts."""
    return kb.insert.text(
        text,
        source_id=source_id,
        search_text=search_text,
        event_time=event_time,
        metadata=metadata,
        extraction=extraction,
        resolver=resolver,
        contradiction=contradiction,
        schema_mode=schema_mode,
        replace_source=bool(replace_source),
        instructions=instructions,
        prompts=prompts,
        source=source,
    )


@default_registry.tool("retrieve", read_only=True)
def _tool_retrieve(
    kb: Any,
    query: str,
    type: Optional[str] = None,
    domain: Optional[str] = None,
    where: Optional[dict[str, Any]] = None,
    linked_to: Optional[list[str]] = None,
    relation_types: Optional[list[str]] = None,
    omit_types: Optional[list[str]] = None,
    relation_where: Optional[dict[str, Any]] = None,
    depth: Optional[int] = None,
    k: Optional[int] = None,
    budget_tokens: Optional[int] = None,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
    min_confidence: Optional[float] = None,
    skip_hubs: Optional[bool] = None,
    query_planner: Annotated[Optional[str], StageMode("query_planner")] = None,
    seeds: Annotated[Optional[str], StageMode("seeds")] = None,
    traversal: Annotated[Optional[str], StageMode("traversal")] = None,
    reranker: Annotated[Optional[str], StageMode("reranker")] = None,
    ontology_grounding: Optional[bool] = None,
) -> Any:
    """Tiered retrieval: query planning, seeding, graph walk, and reranking."""
    return kb.retrieve(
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
        budget_tokens=1500 if budget_tokens is None else budget_tokens,
        as_of=as_of,
        known_at=known_at,
        min_confidence=0.0 if min_confidence is None else min_confidence,
        skip_hubs=bool(skip_hubs),
        query_planner=query_planner,
        seeds=seeds,
        traversal=traversal,
        reranker=reranker,
        ontology_grounding=bool(ontology_grounding),
    )


@default_registry.tool("check_answerable", read_only=True)
def _tool_check_answerable(
    kb: Any,
    question: str,
    terms: Optional[list[str]] = None,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
    depth: Optional[int] = None,
    answerability: Annotated[Optional[str], StageMode("answerability")] = None,
) -> Any:
    """Check whether the knowledge base can answer a question."""
    return kb.check_answerable(
        question,
        terms=terms,
        as_of=as_of,
        known_at=known_at,
        depth=depth,
        answerability=answerability,
    )


@default_registry.tool("readiness", read_only=True)
def _tool_readiness(kb: Any) -> Any:
    """Counts and lint."""
    return kb.readiness()


@default_registry.tool("diff", read_only=True)
def _tool_diff(kb: Any, since: str, until: Optional[str] = None) -> Any:
    """Changes learned between two known times."""
    return kb.diff(since, until)


@default_registry.tool("audit_list", read_only=True)
def _tool_audit_list(
    kb: Any,
    stage: Optional[str] = None,
    target_id: Optional[str] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
) -> Any:
    """List tier/model escalation and contradiction audit records."""
    return kb.audit.list(
        stage=stage,
        target_id=target_id,
        limit=50 if limit is None else limit,
        cursor=cursor,
    )


@default_registry.tool("entity_get", read_only=True)
def _tool_entity_get(
    kb: Any,
    id: str,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
) -> Any:
    """Get one entity, optionally at a historical valid/known time."""
    return kb.entities.get(id, as_of=as_of, known_at=known_at)


@default_registry.tool("entity_versions", read_only=True)
def _tool_entity_versions(kb: Any, id: str) -> Any:
    """Return all bi-temporal revisions of an entity, newest first."""
    return kb.entities.versions(id)


@default_registry.tool("entity_list", read_only=True)
def _tool_entity_list(
    kb: Any,
    type: Optional[str] = None,
    include_subtypes: Optional[bool] = None,
    domain: Optional[str] = None,
    where: Optional[dict[str, Any]] = None,
    order: Optional[str] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
    include_archived: Optional[bool] = None,
) -> Any:
    """List entities."""
    return kb.entities.list(
        type=type,
        include_subtypes=bool(include_subtypes),
        domain=domain,
        where=where,
        order=order,
        limit=50 if limit is None else limit,
        cursor=cursor,
        include_archived=bool(include_archived),
    )


@default_registry.tool("entity_candidates", read_only=True)
def _tool_entity_candidates(
    kb: Any,
    surface: str,
    type: Optional[str] = None,
    include_subtypes: Optional[bool] = None,
    external_ids: Optional[dict[str, Any]] = None,
    domain: Optional[str] = None,
    exclude_rejected_for: Optional[str] = None,
    limit: Optional[int] = None,
) -> Any:
    """Rank existing entities for a mention without writing."""
    return kb.entities.candidates(
        surface,
        type=type,
        include_subtypes=bool(include_subtypes),
        external_ids=external_ids,
        domain=domain,
        exclude_rejected_for=exclude_rejected_for,
        limit=10 if limit is None else limit,
    )


@default_registry.tool("entity_create", read_only=False)
def _tool_entity_create(
    kb: Any,
    name: str,
    type: str,
    id: Optional[str] = None,
    domain: Optional[str] = _UNSET,
    aliases: Optional[list[str]] = None,
    props: Optional[dict[str, Any]] = None,
    external_ids: Optional[dict[str, Any]] = None,
    source_times: Optional[dict[str, Any]] = None,
    source: Optional[str] = None,
    event_time: Optional[str] = None,
    schema_mode: Optional[str] = None,
) -> Any:
    """Create an entity."""
    kwargs: dict[str, Any] = {
        "id": id,
        "aliases": aliases,
        "props": props,
        "external_ids": external_ids,
        "source_times": source_times,
        "source": source,
        "event_time": event_time,
        "schema_mode": schema_mode,
    }
    if domain is not _UNSET:
        kwargs["domain"] = domain
    return kb.entities.create(name, type, **kwargs)


@default_registry.tool("entity_update", read_only=False)
def _tool_entity_update(
    kb: Any,
    id: str,
    name: Optional[str] = _UNSET,
    aliases: Optional[list[str]] = None,
    remove_aliases: Optional[list[str]] = None,
    props: Optional[dict[str, Any]] = None,
    remove_properties: Optional[list[str]] = None,
    external_ids: Optional[dict[str, Any]] = None,
    source_times: Optional[dict[str, Any]] = None,
    domain: Optional[str] = _UNSET,
    archived: Optional[bool] = _UNSET,
    source: Optional[str] = None,
    override_pins: Optional[bool] = None,
    event_time: Optional[str] = None,
    schema_mode: Optional[str] = None,
) -> Any:
    """Update an entity."""
    kwargs: dict[str, Any] = {
        "aliases": aliases,
        "remove_aliases": remove_aliases,
        "props": props,
        "remove_properties": remove_properties,
        "external_ids": external_ids,
        "source_times": source_times,
        "source": source,
        "override_pins": bool(override_pins),
        "event_time": event_time,
        "schema_mode": schema_mode,
    }
    if name is not _UNSET:
        kwargs["name"] = name
    if domain is not _UNSET:
        kwargs["domain"] = domain
    if archived is not _UNSET:
        kwargs["archived"] = archived
    return kb.entities.update(id, **kwargs)


@default_registry.tool("entity_pin", read_only=False)
def _tool_entity_pin(
    kb: Any,
    id: str,
    fields: list[str],
    by: str,
) -> Any:
    """Pin one or more entity properties against automated overwrites."""
    return kb.entities.pin(id, fields, by=by)


@default_registry.tool("entity_unpin", read_only=False)
def _tool_entity_unpin(
    kb: Any,
    id: str,
    fields: list[str],
) -> Any:
    """Remove human pins from one or more entity properties."""
    return kb.entities.unpin(id, fields)


@default_registry.tool("entity_reject_duplicate", read_only=False)
def _tool_entity_reject_duplicate(
    kb: Any,
    left: str,
    right: str,
    reason: Optional[str] = None,
) -> Any:
    """Mark two entities as a do-not-merge pair."""
    return kb.entities.reject_duplicate(left, right, reason=reason)


@default_registry.tool("entity_allow_duplicate", read_only=False)
def _tool_entity_allow_duplicate(
    kb: Any,
    left: str,
    right: str,
) -> Any:
    """Remove a do-not-merge lock between two entities."""
    return {"allowed": kb.entities.allow_duplicate(left, right)}


@default_registry.tool("entity_rejected_duplicates", read_only=True)
def _tool_entity_rejected_duplicates(
    kb: Any,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
) -> Any:
    """List do-not-merge entity pairs."""
    return kb.entities.rejected_duplicates(
        limit=50 if limit is None else limit,
        cursor=cursor,
    )


@default_registry.tool("entity_delete", read_only=False)
def _tool_entity_delete(kb: Any, id: str) -> Any:
    """Delete an entity."""
    kb.entities.delete(id)
    return {"deleted": id}


@default_registry.tool("relation_get", read_only=True)
def _tool_relation_get(
    kb: Any,
    id: str,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
) -> Any:
    """Get the current relation."""
    return kb.relations.get(id, as_of=as_of, known_at=known_at)


@default_registry.tool("relation_list", read_only=True)
def _tool_relation_list(
    kb: Any,
    from_entity: Optional[str] = None,
    to_entity: Optional[str] = None,
    type: Optional[str] = None,
    where: Optional[dict[str, Any]] = None,
    event_after: Optional[str] = None,
    event_before: Optional[str] = None,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
    include_invalidated: Optional[bool] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
) -> Any:
    """List relations."""
    return kb.relations.list(
        from_entity=from_entity,
        to_entity=to_entity,
        type=type,
        where=where,
        event_after=event_after,
        event_before=event_before,
        as_of=as_of,
        known_at=known_at,
        include_invalidated=bool(include_invalidated),
        limit=50 if limit is None else limit,
        cursor=cursor,
    )


@default_registry.tool("relation_create", read_only=False)
def _tool_relation_create(
    kb: Any,
    from_entity: str,
    type: str,
    to_entity: str,
    id: Optional[str] = None,
    props: Optional[dict[str, Any]] = None,
    event_time: Optional[str] = None,
    confidence: Optional[float] = None,
    contradiction: Annotated[Optional[str], StageMode("contradiction")] = None,
    schema_mode: Optional[str] = None,
) -> Any:
    """Create a relation."""
    return kb.relations.create(
        from_entity,
        type,
        to_entity,
        id=id,
        props=props,
        event_time=event_time,
        confidence=1.0 if confidence is None else confidence,
        contradiction=contradiction,
        schema_mode=schema_mode,
    )


@default_registry.tool("relation_update", read_only=False)
def _tool_relation_update(
    kb: Any,
    id: str,
    props: Optional[dict[str, Any]] = None,
    set_properties: Optional[dict[str, Any]] = None,
    remove_properties: Optional[list[str]] = None,
    event_time: Optional[str] = _UNSET,
    contradiction: Annotated[Optional[str], StageMode("contradiction")] = None,
) -> Any:
    """Revise a relation."""
    kwargs: dict[str, Any] = {
        "props": props,
        "set_properties": set_properties,
        "remove_properties": remove_properties,
        "contradiction": contradiction,
    }
    if event_time is not _UNSET:
        kwargs["event_time"] = event_time
    return kb.relations.update(id, **kwargs)


@default_registry.tool("relation_delete", read_only=False)
def _tool_relation_delete(kb: Any, id: str) -> Any:
    """Retire a relation."""
    kb.relations.delete(id)
    return {"deleted": id}


@default_registry.tool("certify", read_only=False)
def _tool_certify(kb: Any, id: str, by: str) -> Any:
    """Certify the current revision."""
    return kb.relations.certify(id, by=by)


@default_registry.tool("maintenance_decay", read_only=False)
def _tool_maintenance_decay(
    kb: Any,
    half_life_days: Optional[float] = None,
    dry_run: Optional[bool] = None,
) -> Any:
    """Plan or write relevance."""
    return kb.maintenance.decay(
        half_life_days=30 if half_life_days is None else half_life_days,
        dry_run=True if dry_run is None else bool(dry_run),
    )


@default_registry.tool("maintenance_prune", read_only=False)
def _tool_maintenance_prune(
    kb: Any,
    min_relevance: Optional[float] = None,
    older_than: Optional[str] = None,
    types: Optional[list[str]] = None,
    relation_types: Optional[list[str]] = None,
    include_certified: Optional[bool] = None,
    delete: Optional[bool] = None,
    dry_run: Optional[bool] = None,
) -> Any:
    """Plan or archive low-relevance rows."""
    return kb.maintenance.prune(
        min_relevance=min_relevance,
        older_than=older_than,
        types=types,
        relation_types=relation_types,
        include_certified=bool(include_certified),
        delete=bool(delete),
        dry_run=True if dry_run is None else bool(dry_run),
    )


@default_registry.tool("preference_create", read_only=False)
def _tool_preference_create(
    kb: Any,
    subject: str,
    key: str,
    value: str,
    stance: Optional[str] = None,
    strength: Optional[float] = None,
    about_entity: Optional[str] = None,
    event_time: Optional[str] = None,
) -> Any:
    """Record a bi-temporal preference or avoidance rule for a subject."""
    return kb.preferences.create(
        subject,
        key,
        value,
        stance=stance or "preference",
        strength=strength,
        about_entity=about_entity,
        event_time=event_time,
    )


@default_registry.tool("preference_list", read_only=True)
def _tool_preference_list(
    kb: Any,
    subject: Optional[str] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
) -> Any:
    """List active preferences, optionally filtered by subject."""
    return kb.preferences.list(subject=subject, limit=limit or 50, cursor=cursor)


@default_registry.tool("decision_create", read_only=False)
def _tool_decision_create(
    kb: Any,
    title: str,
    rationale: Optional[str] = None,
    summary: Optional[str] = None,
    actor: Optional[str] = None,
    status: Optional[str] = None,
    outcome_entity: Optional[str] = None,
    alternative_entities: Optional[list[str]] = None,
    steps: Optional[list[str]] = None,
    event_time: Optional[str] = None,
) -> Any:
    """Record an architecture, workflow, or domain decision with rationale and alternatives."""
    return kb.decisions.create(
        title,
        rationale=rationale,
        summary=summary,
        actor=actor,
        status=status,
        outcome_entity=outcome_entity,
        alternative_entities=alternative_entities,
        steps=steps,
        event_time=event_time,
    )


@default_registry.tool("decision_list", read_only=True)
def _tool_decision_list(
    kb: Any,
    actor: Optional[str] = None,
    status: Optional[str] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
) -> Any:
    """List recorded decisions, optionally filtered by actor or status."""
    return kb.decisions.list(actor=actor, status=status, limit=limit or 50, cursor=cursor)


@default_registry.tool("comment_add", read_only=False)
def _tool_comment_add(
    kb: Any,
    entity_id: str,
    body: str,
    by: Optional[str] = None,
) -> Any:
    """Attach a timestamped note or comment to an existing entity."""
    return kb.comments.add(entity_id, body, by=by)


@default_registry.tool("comment_list", read_only=True)
def _tool_comment_list(
    kb: Any,
    entity_id: Optional[str] = None,
    since: Optional[str] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
) -> Any:
    """List comments, optionally filtered by entity id or timestamp."""
    return kb.comments.list(entity_id_=entity_id, since=since, limit=limit or 50, cursor=cursor)


def _schema_summary(kb: Any) -> dict[str, Any]:
    views = sorted(kb.db.allowed_views()) if hasattr(kb, "db") and hasattr(kb.db, "allowed_views") else []
    counts = kb.db.fetchall(
        """
        SELECT type, COUNT(*) AS n
        FROM ol_entity
        WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
        GROUP BY type
        ORDER BY type
        """,
        (kb.namespace,),
    )
    return {
        "preset": kb.meta.get("preset"),
        "json_schema": kb.schema.to_json_schema(),
        "views": views,
        "entity_counts": {row["type"]: int(row["n"]) for row in counts},
        "tiers": kb.tiers,
    }


@default_registry.tool("schema_inspect", read_only=True)
def _tool_schema_inspect(kb: Any) -> Any:
    """Inspect declared entity/relation types, constraints, typed SQL views, and live entity counts."""
    return _schema_summary(kb)


@default_registry.tool("schema_lint", read_only=True)
def _tool_schema_lint(kb: Any) -> Any:
    """Validate active entities and relations against declared schema constraints and cardinalities."""
    return kb.schema.lint()


@default_registry.tool("schema_patch", read_only=False)
def _tool_schema_patch(
    kb: Any,
    entities: Optional[list[dict[str, Any]]] = None,
    relations: Optional[list[dict[str, Any]]] = None,
    interfaces: Optional[list[dict[str, Any]]] = None,
    check_existing_data: Optional[bool] = None,
) -> Any:
    """Atomically add or extend entity types, relation types, or interfaces in the catalog."""
    return kb.schema.patch(
        entities=entities,
        relations=relations,
        interfaces=interfaces,
        check_existing_data=bool(check_existing_data),
    )


@default_registry.tool("schema_propose_patch", read_only=True)
def _tool_schema_propose_patch(
    kb: Any,
    min_nodes: Optional[int] = None,
    instruction: Optional[str] = None,
) -> Any:
    """Propose an incremental schema patch from observed graph data (and optional instruction)."""
    return kb.schema.propose_patch(min_nodes=min_nodes or 2, instruction=instruction)


@default_registry.tool("neighborhood", read_only=True)
def _tool_neighborhood(
    kb: Any,
    entity_id: str,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
    relation_types: Optional[list[str]] = None,
) -> Any:
    """Fetch an entity and its 1-hop incoming/outgoing relations and neighbor entities."""
    return kb.neighborhood(entity_id, as_of=as_of, known_at=known_at, relation_types=relation_types)


@default_registry.tool("sql_query", read_only=True)
def _tool_sql_query(
    kb: Any,
    query: str,
    params: Optional[list[Any]] = None,
) -> Any:
    """Execute a read-only SQL query against materialized views under SQLite's authorizer sandbox."""
    return kb.sql(query, tuple(params or ()))


@default_registry.tool("contradictions_list", read_only=True)
def _tool_contradictions_list(kb: Any) -> Any:
    """List active relation groups that violate declared schema cardinality constraints."""
    return kb.contradictions.list()


@default_registry.tool("brief", read_only=True)
def _tool_brief(
    kb: Any,
    topic: Optional[str] = None,
    since: Optional[str] = None,
    limit: Optional[int] = None,
    detail: Annotated[str, EnumValues(("compact", "summary", "full"))] = "summary",
) -> Any:
    """One-shot task briefing with progressive disclosure (`compact`, `summary`, or `full`)."""
    return kb.brief(topic=topic, since=since, limit=limit or 8, detail=detail or "summary")


@default_registry.tool("recall", read_only=True)
def _tool_recall(
    kb: Any,
    question: str,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
    type: Optional[str] = None,
    domain: Optional[str] = None,
    depth: Optional[int] = None,
    k: Optional[int] = None,
    budget_chars: Optional[int] = None,
    detail: Annotated[str, EnumValues(("compact", "summary", "full"))] = "summary",
    ontology_grounding: Optional[bool] = None,
) -> Any:
    """Retrieve citation-backed context and answerability status sized to a character budget and disclosure level."""
    return kb.recall(
        question,
        as_of=as_of,
        known_at=known_at,
        type=type,
        domain=domain,
        depth=depth if depth is not None else 2,
        k=k if k is not None else 8,
        budget_chars=budget_chars,
        detail=detail or "summary",
        ontology_grounding=bool(ontology_grounding),
    )


@default_registry.tool("remember", read_only=False)
def _tool_remember(
    kb: Any,
    kind: Annotated[str, EnumValues(("fact", "text", "decision", "preference", "note"))] = "fact",
    content: Optional[str] = None,
    title: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_name: Optional[str] = None,
    entity_id: Optional[str] = None,
    props: Optional[dict[str, Any]] = None,
    relations: Optional[list[dict[str, Any]]] = None,
    entities: Optional[list[dict[str, Any]]] = None,
    subject: Optional[str] = None,
    key: Optional[str] = None,
    value: Optional[str] = None,
    stance: Optional[str] = None,
    rationale: Optional[str] = None,
    status: Optional[str] = None,
    source: Optional[str] = None,
    actor: Optional[str] = None,
    by: Optional[str] = None,
    event_time: Optional[str] = None,
) -> Any:
    """Unified write verb to store a structured fact, text note, decision, preference, or entity comment."""
    return kb.remember(
        content=content,
        kind=kind,
        title=title,
        entity_type=entity_type,
        entity_name=entity_name,
        entity_id=entity_id,
        props=props,
        relations=relations,
        entities=entities,
        subject=subject,
        key=key,
        value=value,
        stance=stance,
        rationale=rationale,
        status=status,
        source=source,
        actor=actor,
        by=by,
        event_time=event_time,
    )


@default_registry.tool("wiki_index", read_only=True)
def _tool_wiki_index(
    kb: Any,
    format: Annotated[str, EnumValues(("markdown", "dict"))] = "markdown",
    max_pages: Optional[int] = None,
    include_notes: Optional[bool] = None,
    include_sessions: Optional[bool] = None,
) -> Any:
    """Return the compact L0 Knowledge Map of wiki pages, entity types, notes, and raw sessions."""
    return kb.wiki.index(
        format=format or "markdown",
        max_pages=100 if max_pages is None else max_pages,
        include_notes=True if include_notes is None else bool(include_notes),
        include_sessions=True if include_sessions is None else bool(include_sessions),
    )


@default_registry.tool("wiki_ls", read_only=True)
def _tool_wiki_ls(
    kb: Any,
    prefix: Optional[str] = None,
    recursive: Optional[bool] = None,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
) -> Any:
    """List virtual wiki directories and pages under `prefix`."""
    return kb.wiki.ls(
        prefix or "",
        recursive=bool(recursive),
        as_of=as_of,
        known_at=known_at,
    )


@default_registry.tool("wiki_read", read_only=True)
def _tool_wiki_read(
    kb: Any,
    path: str,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
) -> Any:
    """Read a virtual wiki page by path, optionally at historical `(as_of, known_at)`."""
    return kb.wiki.read(path, as_of=as_of, known_at=known_at)


@default_registry.tool("wiki_grep", read_only=True)
def _tool_wiki_grep(
    kb: Any,
    query: str,
    prefix: Optional[str] = None,
    regex: Optional[bool] = None,
    include_entities: Optional[bool] = None,
    include_sessions: Optional[bool] = None,
    limit: Optional[int] = None,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
) -> Any:
    """Search virtual wiki pages (and optionally entities and raw sessions) with line numbers and snippets."""
    return kb.wiki.grep(
        query,
        prefix=prefix or "",
        regex=bool(regex),
        include_entities=bool(include_entities),
        include_sessions=bool(include_sessions),
        limit=20 if limit is None else limit,
        as_of=as_of,
        known_at=known_at,
    )


@default_registry.tool("wiki_write", read_only=False)
def _tool_wiki_write(
    kb: Any,
    path: str,
    body: str,
    title: Optional[str] = None,
    summary: Optional[str] = None,
    tags: Optional[list[str]] = None,
    source: Optional[str] = None,
    event_time: Optional[str] = None,
    override_pins: Optional[bool] = None,
) -> Any:
    """Create or update a versioned virtual wiki page, auto-syncing `[[wikilinks]]` and `[cite:]` evidence."""
    return kb.wiki.write(
        path,
        body,
        title=title,
        summary=summary,
        tags=tags,
        source=source,
        event_time=event_time,
        override_pins=bool(override_pins),
    )


@default_registry.tool("wiki_history", read_only=True)
def _tool_wiki_history(kb: Any, path: str) -> Any:
    """Return all bi-temporal revisions of a virtual wiki page, newest first."""
    return kb.wiki.history(path)


@default_registry.tool("wiki_backlinks", read_only=True)
def _tool_wiki_backlinks(
    kb: Any,
    path_or_id: str,
    as_of: Optional[str] = None,
    known_at: Optional[str] = None,
) -> Any:
    """Return all active wiki pages linking to `path_or_id` via `[[wikilinks]]`."""
    return kb.wiki.backlinks(path_or_id, as_of=as_of, known_at=known_at)


@default_registry.tool("wiki_pin", read_only=False)
def _tool_wiki_pin(
    kb: Any,
    path: str,
    by: str,
    fields: Optional[list[str]] = None,
) -> Any:
    """Pin a wiki page's body (or specified fields) against automated overwrites."""
    return kb.wiki.pin(path, by=by, fields=fields)


@default_registry.tool("wiki_unpin", read_only=False)
def _tool_wiki_unpin(
    kb: Any,
    path: str,
    fields: Optional[list[str]] = None,
) -> Any:
    """Remove human pin locks from a wiki page."""
    return kb.wiki.unpin(path, fields=fields)


@default_registry.tool("wiki_delete", read_only=False)
def _tool_wiki_delete(kb: Any, path: str) -> Any:
    """Archive a virtual wiki page and retire its uncertified outgoing links."""
    kb.wiki.delete(path)
    return {"deleted": path}


@default_registry.tool("media_list", read_only=True)
def _tool_media_list(
    kb: Any,
    mime_type: Optional[str] = None,
    prefix: Optional[str] = None,
    include_replaced: Optional[bool] = None,
    limit: Optional[int] = None,
) -> Any:
    """List stored unstructured media items (`MediaItem`) in `kb.media`."""
    return kb.media.list(
        mime_type=mime_type,
        prefix=prefix,
        include_replaced=bool(include_replaced),
        limit=50 if limit is None else limit,
    )


@default_registry.tool("media_get", read_only=True)
def _tool_media_get(
    kb: Any,
    source_id: str,
    version_id: Optional[str] = None,
    as_of: Optional[str] = None,
) -> Any:
    """Read metadata and indexed text of a versioned `MediaItem` by `source_id`."""
    return kb.media.get(source_id, version_id=version_id, as_of=as_of)


@default_registry.tool("media_search", read_only=True)
def _tool_media_search(
    kb: Any,
    query: str,
    mime_type: Optional[str] = None,
    limit: Optional[int] = None,
) -> Any:
    """Full-text FTS5 BM25 search across active `MediaItem` chunks."""
    return kb.media.search(query, mime_type=mime_type, limit=20 if limit is None else limit)


@default_registry.tool("media_citations", read_only=True)
def _tool_media_citations(kb: Any, source_id: str) -> Any:
    """Return all typed entities, relations, and evidence rows grounded in `source_id`."""
    return kb.media.citations(source_id)


@default_registry.tool("media_attach", read_only=False)
def _tool_media_attach(
    kb: Any,
    target: str,
    source_id: str,
    target_kind: Optional[str] = None,
    version_id: Optional[str] = None,
    chunk_id: Optional[str] = None,
    quote: Optional[str] = None,
    confidence: Optional[float] = None,
) -> Any:
    """Attach a stored `MediaItem` (and optional chunk/quote) as `ol_evidence` on an entity or relation."""
    return kb.media.attach(
        target,
        source_id,
        target_kind=target_kind,
        version_id=version_id,
        chunk_id=chunk_id,
        quote=quote,
        confidence=1.0 if confidence is None else confidence,
    )


@default_registry.tool("media_delete", read_only=False)
def _tool_media_delete(kb: Any, source_id: str) -> Any:
    """Non-destructively retire active version(s) of a `MediaItem`."""
    return kb.media.delete(source_id)


@default_registry.tool("branch_list", read_only=True)
def _tool_branch_list(kb: Any, include_missing: Optional[bool] = None) -> Any:
    """List staging branches registered on this knowledge base."""
    return kb.branches.list(include_missing=bool(include_missing))


@default_registry.tool("proposal_list", read_only=True)
def _tool_proposal_list(
    kb: Any,
    status: Optional[str] = None,
    author: Optional[str] = None,
    label: Optional[str] = None,
    limit: Optional[int] = None,
) -> Any:
    """List pull-request-style change proposals (`open`, `merged`, or `closed`)."""
    return kb.proposals.list(
        status=status,
        author=author,
        label=label,
        limit=50 if limit is None else limit,
    )


@default_registry.tool("proposal_get", read_only=True)
def _tool_proposal_get(kb: Any, proposal_id: str) -> Any:
    """Fetch a change proposal by ID (e.g. `'pr:1'`)."""
    return kb.proposals.get(proposal_id)


@default_registry.tool("proposal_diff", read_only=True)
def _tool_proposal_diff(
    kb: Any,
    proposal_id: str,
    detailed: Optional[bool] = None,
) -> Any:
    """Return structured field/relation diffs, lock warnings, and citations for a proposal (`detailed=True` by default)."""
    return kb.proposals.diff(proposal_id, detailed=True if detailed is None else bool(detailed))


@default_registry.tool("proposal_check", read_only=True)
def _tool_proposal_check(kb: Any, proposal_id: str, fail_on_locks: Optional[bool] = None) -> Any:
    """Run passive checks (`schema_lint`, `readiness`, `lock_conflicts`, `concurrent_edits`) on a proposal."""
    return kb.proposals.check(proposal_id, fail_on_locks=bool(fail_on_locks))


@default_registry.tool("proposal_open", read_only=False)
def _tool_proposal_open(
    kb: Any,
    branch: str,
    title: str,
    description: Optional[str] = None,
    author: Optional[str] = None,
    reviewers: Optional[list[str]] = None,
    labels: Optional[list[str]] = None,
) -> Any:
    """Open a new change proposal (pull request) from a staging branch."""
    return kb.proposals.open(
        branch,
        title=title,
        description=description or "",
        author=author or "agent",
        reviewers=reviewers,
        labels=labels,
    )


@default_registry.tool("proposal_review", read_only=False)
def _tool_proposal_review(
    kb: Any,
    proposal_id: str,
    verdict: Optional[str] = None,
    body: Optional[str] = None,
    by: Optional[str] = None,
    actor: Optional[str] = None,
    target_id: Optional[str] = None,
    field: Optional[str] = None,
) -> Any:
    """Submit an approval, change request, or inline comment on a proposal."""
    return kb.proposals.review(
        proposal_id,
        verdict=verdict or "comment",
        body=body or "",
        by=by or actor or "reviewer",
        target_id=target_id,
        field=field,
    )


@default_registry.tool("proposal_merge", read_only=False)
def _tool_proposal_merge(
    kb: Any,
    proposal_id: str,
    on_conflict: Optional[str] = None,
    by: Optional[str] = None,
    actor: Optional[str] = None,
    require_approvals: Optional[int] = None,
    dry_run: Optional[bool] = None,
    discard_branch: Optional[bool] = None,
) -> Any:
    """Merge an open proposal atomically into `main` while honoring human pins and certifications."""
    return kb.proposals.merge(
        proposal_id,
        on_conflict=on_conflict or "respect_locks",
        by=by or actor or "maintainer",
        require_approvals=0 if require_approvals is None else require_approvals,
        dry_run=bool(dry_run),
        discard_branch=bool(discard_branch),
    )


@default_registry.tool("proposal_close", read_only=False)
def _tool_proposal_close(
    kb: Any,
    proposal_id: str,
    by: Optional[str] = None,
    actor: Optional[str] = None,
    reason: Optional[str] = None,
    discard_branch: Optional[bool] = None,
) -> Any:
    """Close an open proposal without merging."""
    return kb.proposals.close(
        proposal_id,
        by=by or actor or "maintainer",
        reason=reason or "",
        discard_branch=bool(discard_branch),
    )


# Backward-compatible tuple view of the default tool catalog.
TOOLS: list[tuple[str, str, dict[str, Any], list[str]]] = [
    (
        spec["name"],
        spec["description"],
        spec["inputSchema"]["properties"],
        list(spec["inputSchema"].get("required") or []),
    )
    for spec in default_registry.specs()
]


def tool_specs(
    *,
    read_only: bool = False,
    toolset: str = "full",
    no_certify: bool = False,
    no_delete: bool = False,
    registry: ToolRegistry | None = None,
) -> list[dict[str, Any]]:
    """Return MCP tool specifications from `registry` (or `default_registry`)."""
    active = registry or default_registry
    return active.specs(
        read_only=read_only,
        toolset=toolset,
        no_certify=no_certify,
        no_delete=no_delete,
    )


def handle(
    kb: Any,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    read_only: bool = False,
    toolset: str = "full",
    actor: str | None = None,
    no_certify: bool = False,
    no_delete: bool = False,
    registry: ToolRegistry | None = None,
) -> Any:
    """Invoke a registered tool against `kb` with optional toolset and write guardrails."""
    active = registry or default_registry
    return active.call(
        kb,
        name,
        arguments,
        read_only=read_only,
        toolset=toolset,
        actor=actor,
        no_certify=no_certify,
        no_delete=no_delete,
    )


def _read_resource(kb: Any, uri: str) -> dict[str, Any]:
    if uri == "ontolite://index":
        text = str(kb.wiki.index(format="markdown"))
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/markdown",
                    "text": text,
                }
            ]
        }
    if uri == "ontolite://schema":
        payload = _schema_summary(kb)
    elif uri == "ontolite://preferences":
        payload = plain(kb.preferences.list(limit=100))
    elif uri == "ontolite://decisions":
        payload = plain(kb.decisions.list(limit=100))
    elif uri == "ontolite://conflicts":
        payload = {
            "contradictions": plain(kb.contradictions.list()),
            "digest": plain(kb.maintenance.conflict_digest()),
        }
    else:
        raise OntoliteError(f"unknown resource {uri!r}", code="unknown_resource")
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(plain(payload)),
            }
        ]
    }


def serve(
    kb: Any,
    *,
    read_only: bool = False,
    toolset: str = "full",
    actor: str | None = None,
    no_certify: bool = False,
    no_delete: bool = False,
    registry: ToolRegistry | None = None,
) -> None:
    """Speak MCP over stdio, automatically matching NDJSON or Content-Length framing."""
    import sys

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        message, framing = _read_message_with_framing(stdin)
        if message is None:
            return
        response = _dispatch(
            kb,
            message,
            read_only=read_only,
            toolset=toolset,
            actor=actor,
            no_certify=no_certify,
            no_delete=no_delete,
            registry=registry,
        )
        if response is None:
            continue
        body = json.dumps(response).encode("utf-8")
        if framing == "ndjson":
            stdout.write(body + b"\n")
        else:
            stdout.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        stdout.flush()


def _dispatch(
    kb: Any,
    message: dict[str, Any],
    *,
    read_only: bool = False,
    toolset: str = "full",
    actor: str | None = None,
    no_certify: bool = False,
    no_delete: bool = False,
    registry: ToolRegistry | None = None,
) -> dict[str, Any] | None:
    method = message.get("method")
    msg_id = message.get("id")
    if method and method.startswith("notifications/"):
        return None
    try:
        if method == "initialize":
            result: Any = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "ontolite", "version": "0.3.0"},
                "instructions": _MCP_INSTRUCTIONS,
            }
        elif method == "tools/list":
            result = {
                "tools": tool_specs(
                    read_only=read_only,
                    toolset=toolset,
                    no_certify=no_certify,
                    no_delete=no_delete,
                    registry=registry,
                )
            }
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                value = handle(
                    kb,
                    params.get("name"),
                    params.get("arguments") or {},
                    read_only=read_only,
                    toolset=toolset,
                    actor=actor,
                    no_certify=no_certify,
                    no_delete=no_delete,
                    registry=registry,
                )
                result = {"content": [{"type": "text", "text": json.dumps(plain(value))}]}
            except OntoliteError as exc:
                result = {
                    "content": [{"type": "text", "text": json.dumps({"code": exc.code, "message": str(exc)})}],
                    "isError": True,
                }
        elif method == "resources/list":
            result = {"resources": list(_MCP_RESOURCES)}
        elif method == "resources/read":
            params = message.get("params") or {}
            result = _read_resource(kb, str(params.get("uri") or ""))
        elif method == "ping":
            result = {}
        else:
            return _rpc_error(msg_id, -32601, f"unknown method {method}")
    except OntoliteError as exc:
        return _rpc_error(msg_id, -32000, str(exc), exc.code)
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id: Any, code: int, message: str, data: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


def _read_message_with_framing(stream: Any) -> tuple[dict[str, Any] | None, str]:
    headers = b""
    while b"\r\n\r\n" not in headers:
        chunk = stream.readline()
        if not chunk:
            return None, "content-length"
        stripped = chunk.strip()
        if not headers and not stripped:
            continue
        if not headers and stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "ndjson"
        headers += chunk
        if headers.strip().startswith(b"{"):
            return json.loads(headers.decode("utf-8")), "ndjson"
    length = 0
    for line in headers.decode("utf-8").split("\r\n"):
        if line.lower().startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip())
    if length <= 0:
        return None, "content-length"
    body = stream.read(length)
    if not body:
        return None, "content-length"
    return json.loads(body.decode("utf-8")), "content-length"


def _read_message(stream: Any) -> dict[str, Any] | None:
    message, _ = _read_message_with_framing(stream)
    return message


__all__ = [
    "TOOLSETS",
    "AGENT_TOOLS",
    "EnumValues",
    "StageMode",
    "ToolRegistry",
    "default_registry",
    "TOOLS",
    "tool_specs",
    "handle",
    "serve",
    "_dispatch",
]
