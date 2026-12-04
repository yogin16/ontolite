"""First-class governed actions: programmatic `register`, `@write`/`@read`, event triggers, passive durable outbox, preview, and MCP export."""

from __future__ import annotations

import fnmatch
import functools
import inspect
import time
import uuid
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from ._typing import get_hints, unwrap_hint
from .events import Event
from .models import NotFoundError, ValidationError, plain
from .protocols import AccessPolicy, SecurityContext

if TYPE_CHECKING:
    from .kb import KB
    from .tools import ToolRegistry

_TRIGGER_MODES = frozenset({"inline", "deferred"})
_TRIGGER_ERROR_POLICIES = frozenset({"raise", "ignore", "audit"})
_META_ACTION_EVENTS = frozenset({"action.triggered", "action.enqueued", "action.drained"})
_QUEUE_PREFIX = "action:queue:"
_MAX_TRIGGER_DEPTH = 4
_UNSET = object()


def _type_label(item: Any) -> str:
    """Resolve an `@entity`/`@interface`/dataclass/Pydantic class or string into an OntoLite type name."""
    if isinstance(item, type):
        for attr in ("__ontolite_entity__", "__ontolite_interface__"):
            meta = item.__dict__.get(attr)
            if isinstance(meta, dict) and meta.get("name"):
                return str(meta["name"])
        return item.__name__
    return str(item)


def action(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    mode: str = "write",
    source: str | None = None,
    atomic: bool = True,
    audit: bool | None = None,
    idempotent: bool = False,
    require_actor: bool = False,
    expose_mcp: bool | None = None,
    description: str | None = None,
    tags: list[str] | tuple[str, ...] = (),
    reads: list[Any] | tuple[Any, ...] = (),
    writes: list[Any] | tuple[Any, ...] = (),
    validator: Callable[..., Any] | None = None,
    on: str | list[str] | tuple[str, ...] | None = None,
    when: Callable[[Event], bool] | None = None,
    map_args: Callable[[Event], dict[str, Any]] | None = None,
    trigger_mode: str = "inline",
    on_error: str = "raise",
    max_retries: int = 3,
    actor: str | None = None,
    idempotency_key: Callable[[Event], str | None] | None = None,
) -> Any:
    """Standalone decorator marking a plain Python `def` function as an OntoLite action (like `@entity`/`@relation`).

    Supports both bare `@action` and `@action(...)`. Preserves the original callable unchanged so it can be
    tested directly as a normal Python function, and passed into `Actions.from_functions([...])`,
    `ontolite.open(..., actions=[...])`, `Service(..., actions=[...])`, or `kb.actions.register(fn)`.
    """
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in {"read", "write"}:
        raise ValidationError(
            f"unknown action mode {mode!r}; expected 'read' or 'write'",
            code="invalid_action",
            field="mode",
        )
    if on is not None:
        patterns = (on,) if isinstance(on, str) else tuple(on)
        if not patterns or any(not isinstance(p, str) or not p.strip() for p in patterns):
            raise ValidationError("action `on` trigger pattern(s) must be non-empty strings", code="invalid_trigger", field="on")
    else:
        patterns = ()
    clean_tmode = str(trigger_mode or "").strip().lower()
    if clean_tmode not in _TRIGGER_MODES:
        raise ValidationError(
            f"unknown trigger_mode {trigger_mode!r}; expected one of {sorted(_TRIGGER_MODES)}",
            code="invalid_trigger",
            field="trigger_mode",
        )
    clean_on_error = str(on_error or "").strip().lower()
    if clean_on_error not in _TRIGGER_ERROR_POLICIES:
        raise ValidationError(
            f"unknown on_error {on_error!r}; expected one of {sorted(_TRIGGER_ERROR_POLICIES)}",
            code="invalid_trigger",
            field="on_error",
        )

    def _mark(target: Callable[..., Any]) -> Callable[..., Any]:
        if not callable(target):
            raise ValidationError("@action must decorate a callable function", code="invalid_action", field="fn")
        setattr(
            target,
            "__ontolite_action__",
            {
                "name": name,
                "mode": clean_mode,
                "source": source,
                "atomic": atomic,
                "audit": audit,
                "idempotent": idempotent,
                "require_actor": require_actor,
                "expose_mcp": expose_mcp,
                "description": description,
                "tags": tuple(str(t) for t in tags),
                "reads": tuple(_type_label(r) for r in reads),
                "writes": tuple(_type_label(w) for w in writes),
                "validator": validator,
                "on": patterns,
                "when": when,
                "map_args": map_args,
                "trigger_mode": clean_tmode,
                "on_error": clean_on_error,
                "max_retries": int(max_retries),
                "actor": actor,
                "idempotency_key": idempotency_key,
            },
        )
        return target

    if fn is not None:
        return _mark(fn)
    return _mark


def trigger(
    on: str | list[str] | tuple[str, ...],
    *,
    name: str | None = None,
    when: Callable[[Event], bool] | None = None,
    map_args: Callable[[Event], dict[str, Any]] | None = None,
    mode: str = "inline",
    on_error: str = "raise",
    max_retries: int = 3,
    actor: str | None = None,
    idempotency_key: Callable[[Event], str | None] | None = None,
    description: str = "",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Standalone stackable decorator binding one or more OntoLite event patterns to a Python `def` action.

    Stack freely above or below `@action(...)`, or directly on a plain undecorated `def`:

        @trigger("media.stored", mode="deferred", map_args=lambda ev: {"source_id": ev.target_id})
        @trigger("entity.created", when=lambda ev: ev.data.get("type") == "Contract")
        @action(writes=[Contract])
        def process_contract(kb, ...): ...

    Preserves the original callable unchanged and wires triggers automatically when passed into
    `ontolite.open(..., actions=[...])`, `Actions.from_functions([...])`, `Service(..., actions=[...])`,
    or `kb.actions.register(fn)`.
    """
    patterns = (on,) if isinstance(on, str) else tuple(on)
    if not patterns or any(not isinstance(p, str) or not p.strip() for p in patterns):
        raise ValidationError("trigger `on` pattern(s) must be non-empty strings", code="invalid_trigger", field="on")
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in _TRIGGER_MODES:
        raise ValidationError(
            f"unknown trigger mode {mode!r}; expected one of {sorted(_TRIGGER_MODES)}",
            code="invalid_trigger",
            field="mode",
        )
    clean_on_error = str(on_error or "").strip().lower()
    if clean_on_error not in _TRIGGER_ERROR_POLICIES:
        raise ValidationError(
            f"unknown trigger on_error {on_error!r}; expected one of {sorted(_TRIGGER_ERROR_POLICIES)}",
            code="invalid_trigger",
            field="on_error",
        )
    if max_retries < 1:
        raise ValidationError("max_retries must be >= 1", code="invalid_trigger", field="max_retries")
    if when is not None and not callable(when):
        raise ValidationError("trigger `when` predicate must be callable", code="invalid_trigger", field="when")
    if map_args is not None and not callable(map_args):
        raise ValidationError("trigger `map_args` must be callable", code="invalid_trigger", field="map_args")
    if idempotency_key is not None and not callable(idempotency_key):
        raise ValidationError(
            "trigger `idempotency_key` must be callable",
            code="invalid_trigger",
            field="idempotency_key",
        )

    spec_entry = {
        "patterns": tuple(p.strip() for p in patterns),
        "name": name,
        "when": when,
        "map_args": map_args,
        "mode": clean_mode,
        "on_error": clean_on_error,
        "max_retries": int(max_retries),
        "actor": actor,
        "idempotency_key": idempotency_key,
        "description": str(description or ""),
    }

    def _mark(target: Callable[..., Any]) -> Callable[..., Any]:
        if not callable(target):
            raise ValidationError("@trigger must decorate a callable function", code="invalid_trigger", field="fn")
        existing = list(getattr(target, "__ontolite_triggers__", ()))
        # Insert at index 0 so stacked decorators execute in natural top-to-bottom source order.
        existing.insert(0, spec_entry)
        setattr(target, "__ontolite_triggers__", tuple(existing))
        return target

    return _mark


class _DryRunRollback(Exception):
    """Internal control-flow signal to cleanly roll back an `actions.preview()` transaction."""


@dataclass(frozen=True)
class ActionSpec:
    """Declarative metadata describing a registered domain action."""

    name: str
    mode: str  # "read" | "write"
    description: str = ""
    source: str | None = None
    atomic: bool = True
    audit: bool = True
    idempotent: bool = False
    require_actor: bool = False
    expose_mcp: bool = False
    tags: tuple[str, ...] = ()
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()


@dataclass
class ActionPreview:
    """Dry-run result of `actions.preview(...)`: validated outcome and prospective events without DB mutation."""

    action: str
    ok: bool
    result: Any = None
    events: list[Event] = field(default_factory=list)
    error: str | None = None
    error_type: str | None = None


@dataclass
class ActionContext:
    """Execution context passed to `@actions.before`, `@actions.after`, and `@actions.on_error` hooks."""

    kb: Any
    name: str
    mode: str
    source: str | None = None
    actor: str | None = None
    idempotency_key: str | None = None
    started_at: str = ""
    duration_ms: float = 0.0
    replayed: bool = False
    security: SecurityContext | None = None
    dry_run: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActionTrigger:
    """Declarative rule binding an OntoLite lifecycle event pattern to a registered action."""

    name: str
    event_pattern: str
    action: str
    mode: str = "inline"  # "inline" | "deferred"
    on_error: str = "raise"  # "raise" | "ignore" | "audit"
    max_retries: int = 3
    actor: str | None = None
    description: str = ""


@dataclass
class ActionJob:
    """Durably queued deferred action job stored in SQLite (`ol_meta`) for caller-driven `drain()`."""

    id: str
    action: str
    kwargs: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"  # "pending" | "dead_letter"
    trigger: str | None = None
    event_name: str | None = None
    target_id: str | None = None
    actor: str | None = None
    idempotency_key: str | None = None
    attempts: int = 0
    max_retries: int = 3
    enqueued_at: str = ""
    updated_at: str = ""
    last_error: str | None = None
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this queued action job into a JSON-compatible dict."""
        return {
            "id": self.id,
            "action": self.action,
            "kwargs": self.kwargs,
            "status": self.status,
            "trigger": self.trigger,
            "event_name": self.event_name,
            "target_id": self.target_id,
            "actor": self.actor,
            "idempotency_key": self.idempotency_key,
            "attempts": self.attempts,
            "max_retries": self.max_retries,
            "enqueued_at": self.enqueued_at,
            "updated_at": self.updated_at,
            "last_error": self.last_error,
            "seq": self.seq,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ActionJob:
        """Reconstruct an `ActionJob` from a JSON dict stored in `ol_meta`."""
        return cls(
            id=str(raw.get("id") or ""),
            action=str(raw.get("action") or ""),
            kwargs=dict(raw.get("kwargs") or {}),
            status=str(raw.get("status") or "pending"),
            trigger=raw.get("trigger"),
            event_name=raw.get("event_name"),
            target_id=raw.get("target_id"),
            actor=raw.get("actor"),
            idempotency_key=raw.get("idempotency_key"),
            attempts=int(raw.get("attempts") or 0),
            max_retries=int(raw.get("max_retries") or 3),
            enqueued_at=str(raw.get("enqueued_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            last_error=raw.get("last_error"),
            seq=int(raw.get("seq") or 0),
        )


@dataclass
class ActionJobResult:
    """Execution outcome for one queued `ActionJob` processed by `actions.drain()`."""

    job_id: str
    action: str
    status: str  # "ok" | "error" | "dead_letter" | "dry_run"
    result: Any = None
    error: str | None = None
    error_type: str | None = None
    attempts: int = 0
    duration_ms: float = 0.0


@dataclass
class DrainReport:
    """Summary returned by caller-driven `actions.drain(...)` over deferred SQLite action jobs."""

    dry_run: bool
    started_at: str
    finished_at: str
    processed: int = 0
    succeeded: int = 0
    failed: int = 0
    dead_lettered: int = 0
    pending_remaining: int = 0
    results: list[ActionJobResult] = field(default_factory=list)


@dataclass
class _RegisteredTrigger:
    spec: ActionTrigger
    when: Callable[[Event], bool] | None = None
    map_args: Callable[[Event], dict[str, Any]] | None = None
    idempotency_key: Callable[[Event], str | None] | None = None


@dataclass
class _RegisteredAction:
    spec: ActionSpec
    raw_fn: Callable[..., Any]
    wrapped_fn: Callable[..., Any]
    param_names: frozenset[str]
    accepts_var_kw: bool
    validator: Callable[..., Any] | None = None


def _serialize_job_value(value: Any) -> Any:
    if isinstance(value, Event):
        return {
            "__ontolite_event__": True,
            "name": value.name,
            "namespace": value.namespace,
            "occurred_at": value.occurred_at,
            "target_id": value.target_id,
            "data": plain(value.data),
        }
    if isinstance(value, dict):
        return {str(k): _serialize_job_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_job_value(v) for v in value]
    return plain(value)


def _deserialize_job_value(value: Any) -> Any:
    if isinstance(value, dict):
        if value.get("__ontolite_event__") is True:
            return Event(
                name=str(value.get("name") or ""),
                namespace=str(value.get("namespace") or ""),
                occurred_at=str(value.get("occurred_at") or ""),
                target_id=value.get("target_id"),
                data=dict(value.get("data") or {}),
            )
        return {k: _deserialize_job_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deserialize_job_value(v) for v in value]
    return value


def _infer_event_kwargs(entry: _RegisteredAction | None, event: Event) -> dict[str, Any]:
    """Infer action keyword arguments from an `Event` when `map_args` is omitted."""
    if entry is None:
        return {"event": event}
    if "event" in entry.param_names:
        return {"event": event}
    if entry.accepts_var_kw and "target_id" not in entry.param_names and not entry.param_names:
        return {"event": event}
    out: dict[str, Any] = {}
    if "target_id" in entry.param_names and event.target_id is not None:
        out["target_id"] = event.target_id
    for key, val in event.data.items():
        if (key in entry.param_names or entry.accepts_var_kw) and key not in out:
            out[key] = val
    return out


def _invoke_hook(fn: Callable[..., Any], ctx: ActionContext, payload: Any) -> Any:
    try:
        pos = [
            p
            for p in inspect.signature(fn).parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_var = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return fn(ctx, payload)
    if len(pos) <= 1 and not has_var:
        return fn(ctx)
    return fn(ctx, payload)


def _validate_pydantic_args(fn: Callable[..., Any], kwargs: dict[str, Any]) -> None:
    """Duck-type Pydantic v2 `BaseModel` inputs (`model_validate`) when dicts are passed."""
    try:
        hints = get_hints(fn, include_extras=True)
    except Exception:
        return
    for key, value in list(kwargs.items()):
        if not isinstance(value, dict) or key not in hints:
            continue
        inner, _ = unwrap_hint(hints[key])
        validator = getattr(inner, "model_validate", None) if isinstance(inner, type) else None
        if callable(validator):
            try:
                kwargs[key] = validator(value)
            except Exception as exc:
                raise ValidationError(f"invalid {key}: {exc}", code="invalid_argument", field=key) from exc


class BoundActions:
    """Lightweight handle binding an `Actions` registry (actions, triggers, and passive outbox) to a specific `KB`."""

    def __init__(self, actions: Actions, kb: KB) -> None:
        self._actions = actions
        self._kb = kb

    def register(
        self,
        fn: Callable[..., Any],
        *,
        name: Any = _UNSET,
        mode: Any = _UNSET,
        source: Any = _UNSET,
        atomic: Any = _UNSET,
        audit: Any = _UNSET,
        idempotent: Any = _UNSET,
        require_actor: Any = _UNSET,
        expose_mcp: Any = _UNSET,
        description: Any = _UNSET,
        tags: Any = _UNSET,
        reads: Any = _UNSET,
        writes: Any = _UNSET,
        validator: Any = _UNSET,
    ) -> ActionSpec:
        """Programmatically register a plain Python `def` (or `@action`-decorated) function on this KB."""
        return self._actions.register(
            fn,
            name=name,
            mode=mode,
            source=source,
            atomic=atomic,
            audit=audit,
            idempotent=idempotent,
            require_actor=require_actor,
            expose_mcp=expose_mcp,
            description=description,
            tags=tags,
            reads=reads,
            writes=writes,
            validator=validator,
        )

    def register_many(self, functions: Any) -> list[ActionSpec]:
        """Register an iterable of plain Python `def` (or `@action`-decorated) functions on this KB."""
        return self._actions.register_many(functions)

    def unregister(self, name: str) -> bool:
        """Remove a registered action by `name`; returns True if it existed."""
        return self._actions.unregister(name)

    def write(
        self,
        name: str | None = None,
        *,
        source: str | None = None,
        atomic: bool = True,
        audit: bool = True,
        idempotent: bool = False,
        require_actor: bool = False,
        expose_mcp: bool = False,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        reads: list[str] | tuple[str, ...] = (),
        writes: list[str] | tuple[str, ...] = (),
        validator: Callable[..., Any] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator registering a governed write action on this KB."""
        return self._actions.write(
            name=name,
            source=source,
            atomic=atomic,
            audit=audit,
            idempotent=idempotent,
            require_actor=require_actor,
            expose_mcp=expose_mcp,
            description=description,
            tags=tags,
            reads=reads,
            writes=writes,
            validator=validator,
        )

    def read(
        self,
        name: str | None = None,
        *,
        expose_mcp: bool = True,
        audit: bool = False,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        reads: list[str] | tuple[str, ...] = (),
        validator: Callable[..., Any] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator registering a read-only domain action on this KB."""
        return self._actions.read(
            name=name,
            expose_mcp=expose_mcp,
            audit=audit,
            description=description,
            tags=tags,
            reads=reads,
            validator=validator,
        )

    def before(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a pre-execution guard/hook for actions matching `pattern`."""
        return self._actions.before(pattern)

    def after(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a post-commit hook for actions matching `pattern`."""
        return self._actions.after(pattern)

    def on_error(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an error hook for actions matching `pattern`."""
        return self._actions.on_error(pattern)

    def trigger(
        self,
        on: str,
        action: str | Callable[..., Any],
        *,
        name: str | None = None,
        when: Callable[[Event], bool] | None = None,
        map_args: Callable[[Event], dict[str, Any]] | None = None,
        mode: str = "inline",
        on_error: str = "raise",
        max_retries: int = 3,
        actor: str | None = None,
        idempotency_key: Callable[[Event], str | None] | None = None,
        description: str = "",
    ) -> ActionTrigger:
        """Bind an OntoLite event pattern `on` to invoke or enqueue `action` (`mode='inline'|'deferred'`)."""
        return self._actions.trigger(
            on,
            action,
            name=name,
            when=when,
            map_args=map_args,
            mode=mode,
            on_error=on_error,
            max_retries=max_retries,
            actor=actor,
            idempotency_key=idempotency_key,
            description=description,
        )

    def untrigger(self, name: str) -> bool:
        """Remove a registered event-to-action trigger by `name`."""
        return self._actions.untrigger(name)

    def triggers(self) -> list[ActionTrigger]:
        """List all event-to-action triggers registered on this KB."""
        return self._actions.triggers()

    def call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Invoke a registered action by `name` against the bound `KB`."""
        return self._actions.call(name, self._kb, *args, **kwargs)

    def preview(self, name: str, *args: Any, **kwargs: Any) -> ActionPreview:
        """Dry-run action `name` inside a rolled-back transaction and return an `ActionPreview`."""
        return self._actions.preview(name, self._kb, *args, **kwargs)

    def get(self, name: str) -> ActionSpec | None:
        """Return the `ActionSpec` for `name`, or `None` if unregistered."""
        return self._actions.get(name)

    def list(self, *, mode: str | None = None, tag: str | None = None) -> list[ActionSpec]:
        """List registered action specs, optionally filtered by `mode` or `tag`."""
        return self._actions.list(mode=mode, tag=tag)

    def catalog(self, *, mode: str | None = None, tag: str | None = None) -> list[ActionSpec]:
        """Alias for `list(mode=..., tag=...)` returning registered action specs."""
        return self.list(mode=mode, tag=tag)

    def enqueue(
        self,
        action: str,
        kwargs: dict[str, Any] | None = None,
        *,
        trigger: str | None = None,
        event: Event | None = None,
        actor: str | None = None,
        idempotency_key: str | None = None,
        max_retries: int = 3,
    ) -> ActionJob:
        """Durably enqueue a deferred action job in SQLite for caller-driven `drain()` (zero background threads)."""
        return self._actions.enqueue(
            self._kb,
            action,
            kwargs,
            trigger=trigger,
            event=event,
            actor=actor,
            idempotency_key=idempotency_key,
            max_retries=max_retries,
        )

    def pending(
        self,
        *,
        status: str | None = "pending",
        action: str | None = None,
        trigger: str | None = None,
        limit: int = 100,
    ) -> list[ActionJob]:
        """List queued deferred action jobs (`status='pending'`, `'dead_letter'`, or `None` for all)."""
        return self._actions.pending(self._kb, status=status, action=action, trigger=trigger, limit=limit)

    def drain(
        self,
        *,
        limit: int = 50,
        action: str | None = None,
        trigger: str | None = None,
        dry_run: bool = False,
        stop_on_error: bool = False,
        actor: str | None = None,
        security: SecurityContext | None = None,
    ) -> DrainReport:
        """Explicitly process up to `limit` queued deferred action jobs (caller-owned worker loop)."""
        return self._actions.drain(
            self._kb,
            limit=limit,
            action=action,
            trigger=trigger,
            dry_run=dry_run,
            stop_on_error=stop_on_error,
            actor=actor,
            security=security,
        )

    def retry(self, job_id: str) -> ActionJob:
        """Reset a `dead_letter` (or failed) queued job back to `pending` with `attempts=0`."""
        return self._actions.retry(self._kb, job_id)

    def ack(self, job_id: str) -> bool:
        """Remove a queued job from the durable outbox by `job_id`."""
        return self._actions.ack(self._kb, job_id)

    def purge_queue(self, *, status: str | None = None, dry_run: bool = True) -> dict[str, Any]:
        """Purge queued jobs matching `status` (`None` = all); defaults to `dry_run=True`."""
        return self._actions.purge_queue(self._kb, status=status, dry_run=dry_run)

    def register_tools(
        self,
        registry: ToolRegistry,
        *,
        read_only: bool = False,
        include_unexposed: bool = False,
    ) -> ToolRegistry:
        """Register this KB's exposed actions onto an MCP `ToolRegistry`."""
        return self._actions.register_tools(registry, read_only=read_only, include_unexposed=include_unexposed)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        entry = self._actions._actions.get(name)
        if entry is None:
            raise AttributeError(f"unknown action {name!r}")

        def _bound(*args: Any, **kwargs: Any) -> Any:
            return entry.wrapped_fn(self._kb, *args, **kwargs)

        _bound.__name__ = name
        _bound.__doc__ = entry.spec.description
        return _bound


class Actions:
    """Registry of governed actions with programmatic registration, event triggers, passive durable outbox, preview, and MCP export."""

    def __init__(self, *, policy: AccessPolicy | None = None) -> None:
        self._policy = policy
        self._actions: dict[str, _RegisteredAction] = {}
        self._triggers: dict[str, _RegisteredTrigger] = {}
        self._attached_kbs: weakref.WeakSet[Any] = weakref.WeakSet()
        self._before: list[tuple[str, Callable[..., Any]]] = []
        self._after: list[tuple[str, Callable[..., Any]]] = []
        self._on_error: list[tuple[str, Callable[..., Any]]] = []
        self._queue_seq: int = 0

    @classmethod
    def from_functions(
        cls,
        functions: Any,
        *,
        policy: AccessPolicy | None = None,
    ) -> Actions:
        """Build an `Actions` registry directly from plain Python `def` or `@action`-decorated functions."""
        reg = cls(policy=policy)
        reg.register_many(functions)
        return reg

    def register_many(self, functions: Any) -> list[ActionSpec]:
        """Register an iterable of plain Python `def` or `@action`-decorated functions and return their specs."""
        if callable(functions):
            return [self.register(functions)]
        try:
            items = list(functions)
        except TypeError as exc:
            raise ValidationError(
                "functions must be an iterable of callables",
                code="invalid_action",
                field="functions",
            ) from exc
        return [self.register(fn) for fn in items]

    def register(
        self,
        fn: Callable[..., Any],
        *,
        name: Any = _UNSET,
        mode: Any = _UNSET,
        source: Any = _UNSET,
        atomic: Any = _UNSET,
        audit: Any = _UNSET,
        idempotent: Any = _UNSET,
        require_actor: Any = _UNSET,
        expose_mcp: Any = _UNSET,
        description: Any = _UNSET,
        tags: Any = _UNSET,
        reads: Any = _UNSET,
        writes: Any = _UNSET,
        validator: Any = _UNSET,
    ) -> ActionSpec:
        """Register a plain Python `def` (or `@action`-decorated) function as a governed action.

        When `fn` carries `@action(...)` metadata, its options and declarative `on=...` event triggers are
        applied automatically; any explicit keyword arguments passed here override them.
        """
        if not callable(fn):
            raise ValidationError("action handler must be callable", code="invalid_action", field="fn")
        meta = getattr(fn, "__ontolite_action__", None)
        meta = meta if isinstance(meta, dict) else {}

        eff_name = meta.get("name") if name is _UNSET else name
        eff_mode = meta.get("mode", "write") if mode is _UNSET else mode
        eff_source = meta.get("source") if source is _UNSET else source
        eff_atomic = meta.get("atomic", True) if atomic is _UNSET else atomic
        eff_audit_raw = meta.get("audit") if audit is _UNSET else audit
        eff_idempotent = meta.get("idempotent", False) if idempotent is _UNSET else idempotent
        eff_require_actor = meta.get("require_actor", False) if require_actor is _UNSET else require_actor
        eff_expose_raw = meta.get("expose_mcp") if expose_mcp is _UNSET else expose_mcp
        eff_desc = meta.get("description") if description is _UNSET else description
        eff_tags = meta.get("tags", ()) if tags is _UNSET else tags
        eff_reads = meta.get("reads", ()) if reads is _UNSET else reads
        eff_writes = meta.get("writes", ()) if writes is _UNSET else writes
        eff_validator = meta.get("validator") if validator is _UNSET else validator

        clean_mode = str(eff_mode or "").strip().lower()
        if clean_mode not in {"read", "write"}:
            raise ValidationError(
                f"unknown action mode {eff_mode!r}; expected 'read' or 'write'",
                code="invalid_action",
                field="mode",
            )
        eff_audit = (clean_mode == "write") if eff_audit_raw is None else bool(eff_audit_raw)
        eff_expose = (clean_mode == "read") if eff_expose_raw is None else bool(eff_expose_raw)
        self._register(
            mode=clean_mode,
            name=eff_name,
            source=eff_source if clean_mode == "write" else None,
            atomic=bool(eff_atomic and clean_mode == "write"),
            audit=eff_audit,
            idempotent=bool(eff_idempotent and clean_mode == "write"),
            require_actor=bool(eff_require_actor and clean_mode == "write"),
            expose_mcp=eff_expose,
            description=eff_desc,
            tags=eff_tags,
            reads=eff_reads,
            writes=eff_writes if clean_mode == "write" else (),
            validator=eff_validator,
        )(fn)
        action_name = eff_name or fn.__name__
        for pattern in meta.get("on") or ():
            self.trigger(
                pattern,
                action_name,
                when=meta.get("when"),
                map_args=meta.get("map_args"),
                mode=meta.get("trigger_mode", "inline"),
                on_error=meta.get("on_error", "raise"),
                max_retries=meta.get("max_retries", 3),
                actor=meta.get("actor"),
                idempotency_key=meta.get("idempotency_key"),
                description=eff_desc or "",
            )
        for tmeta in getattr(fn, "__ontolite_triggers__", ()) or ():
            patterns = tmeta.get("patterns") or ()
            tname = tmeta.get("name")
            for idx, pattern in enumerate(patterns):
                eff_tname = tname if (tname and len(patterns) == 1) else (f"{tname}#{idx + 1}" if tname else None)
                self.trigger(
                    pattern,
                    action_name,
                    name=eff_tname,
                    when=tmeta.get("when"),
                    map_args=tmeta.get("map_args"),
                    mode=tmeta.get("mode", "inline"),
                    on_error=tmeta.get("on_error", "raise"),
                    max_retries=tmeta.get("max_retries", 3),
                    actor=tmeta.get("actor"),
                    idempotency_key=tmeta.get("idempotency_key"),
                    description=tmeta.get("description") or eff_desc or "",
                )
        return self._actions[action_name].spec

    def unregister(self, name: str) -> bool:
        """Remove a registered action by `name`; returns True if it existed."""
        return self._actions.pop(str(name), None) is not None

    def trigger(
        self,
        on: str,
        action: str | Callable[..., Any],
        *,
        name: str | None = None,
        when: Callable[[Event], bool] | None = None,
        map_args: Callable[[Event], dict[str, Any]] | None = None,
        mode: str = "inline",
        on_error: str = "raise",
        max_retries: int = 3,
        actor: str | None = None,
        idempotency_key: Callable[[Event], str | None] | None = None,
        description: str = "",
    ) -> ActionTrigger:
        """Bind an OntoLite event pattern `on` to execute or durably enqueue `action`.

        - `mode="inline"`: runs synchronously right after the triggering transaction commits.
        - `mode="deferred"`: durably enqueues an `ActionJob` in SQLite (`ol_meta`) for caller-driven `drain()`.
        """
        pattern = str(on or "").strip()
        if not pattern:
            raise ValidationError("event pattern `on` is required", code="invalid_trigger", field="on")
        clean_mode = str(mode or "").strip().lower()
        if clean_mode not in _TRIGGER_MODES:
            raise ValidationError(
                f"unknown trigger mode {mode!r}; expected one of {sorted(_TRIGGER_MODES)}",
                code="invalid_trigger",
                field="mode",
            )
        clean_on_error = str(on_error or "").strip().lower()
        if clean_on_error not in _TRIGGER_ERROR_POLICIES:
            raise ValidationError(
                f"unknown trigger on_error {on_error!r}; expected one of {sorted(_TRIGGER_ERROR_POLICIES)}",
                code="invalid_trigger",
                field="on_error",
            )
        if max_retries < 1:
            raise ValidationError("max_retries must be >= 1", code="invalid_trigger", field="max_retries")
        if when is not None and not callable(when):
            raise ValidationError("trigger `when` predicate must be callable", code="invalid_trigger", field="when")
        if map_args is not None and not callable(map_args):
            raise ValidationError("trigger `map_args` must be callable", code="invalid_trigger", field="map_args")
        if idempotency_key is not None and not callable(idempotency_key):
            raise ValidationError(
                "trigger `idempotency_key` must be callable",
                code="invalid_trigger",
                field="idempotency_key",
            )

        if callable(action):
            action_name = getattr(action, "__name__", None) or ""
            if not action_name or action_name == "<lambda>":
                raise ValidationError(
                    "callable trigger action must be a named function or registered action name",
                    code="invalid_trigger",
                    field="action",
                )
            if action_name not in self._actions:
                self.register(action, name=action_name, mode="write")
        else:
            action_name = str(action or "").strip()
            if not action_name:
                raise ValidationError("trigger `action` name is required", code="invalid_trigger", field="action")

        trigger_name = str(name).strip() if name else f"{pattern}->{action_name}"
        if trigger_name in self._triggers and not name:
            idx = 2
            while f"{trigger_name}#{idx}" in self._triggers:
                idx += 1
            trigger_name = f"{trigger_name}#{idx}"

        spec = ActionTrigger(
            name=trigger_name,
            event_pattern=pattern,
            action=action_name,
            mode=clean_mode,
            on_error=clean_on_error,
            max_retries=int(max_retries),
            actor=str(actor).strip() if isinstance(actor, str) and actor.strip() else None,
            description=str(description or ""),
        )
        self._triggers[trigger_name] = _RegisteredTrigger(
            spec=spec,
            when=when,
            map_args=map_args,
            idempotency_key=idempotency_key,
        )
        return spec

    def untrigger(self, name: str) -> bool:
        """Remove a registered event-to-action trigger by `name`; returns True if it existed."""
        return self._triggers.pop(str(name), None) is not None

    def triggers(self) -> list[ActionTrigger]:
        """List all registered event-to-action triggers."""
        return [item.spec for item in self._triggers.values()]

    def attach(self, kb: KB) -> BoundActions:
        """Bind this `Actions` registry to `kb` and idempotently wire its event trigger dispatcher."""
        if kb not in self._attached_kbs:
            self._attached_kbs.add(kb)
            kb.events.on("*", self._dispatch_event, on_error="raise")
        return self.bind(kb)

    def _dispatch_event(self, kb: Any, event: Event) -> None:
        if not self._triggers:
            return
        depth = int(getattr(kb, "_action_trigger_depth", 0))
        if depth >= _MAX_TRIGGER_DEPTH:
            return
        for item in list(self._triggers.values()):
            spec = item.spec
            if event.name in _META_ACTION_EVENTS and not spec.event_pattern.startswith("action."):
                continue
            if not fnmatch.fnmatchcase(event.name, spec.event_pattern):
                continue
            if event.name.startswith("action.") and event.target_id == spec.action:
                continue
            if item.when is not None:
                try:
                    if not bool(item.when(event)):
                        continue
                except Exception as exc:
                    self._handle_trigger_error(kb, spec, event, exc)
                    continue

            entry = self._actions.get(spec.action)
            try:
                raw_kwargs = item.map_args(event) if item.map_args is not None else _infer_event_kwargs(entry, event)
                if not isinstance(raw_kwargs, dict):
                    raise ValidationError(
                        f"trigger {spec.name!r} map_args must return a dict",
                        code="invalid_trigger",
                        field="map_args",
                    )
                call_kwargs = dict(raw_kwargs)
                idem = item.idempotency_key(event) if item.idempotency_key is not None else None
                if spec.actor and "actor" not in call_kwargs:
                    call_kwargs["actor"] = spec.actor
                if idem and "idempotency_key" not in call_kwargs and spec.mode == "inline":
                    call_kwargs["idempotency_key"] = idem
            except Exception as exc:
                self._handle_trigger_error(kb, spec, event, exc)
                continue

            if spec.mode == "deferred":
                try:
                    job = self.enqueue(
                        kb,
                        spec.action,
                        call_kwargs,
                        trigger=spec.name,
                        event=event,
                        actor=spec.actor,
                        idempotency_key=idem,
                        max_retries=spec.max_retries,
                    )
                    kb._emit(
                        "action.triggered",
                        spec.action,
                        when=kb.now(),
                        trigger=spec.name,
                        event=event.name,
                        event_target_id=event.target_id,
                        mode="deferred",
                        job_id=job.id,
                    )
                except Exception as exc:
                    self._handle_trigger_error(kb, spec, event, exc)
                continue

            # Inline post-commit execution with bounded recursion depth.
            setattr(kb, "_action_trigger_depth", depth + 1)
            try:
                self._execute(spec.action, kb, (), call_kwargs)
                kb._emit(
                    "action.triggered",
                    spec.action,
                    when=kb.now(),
                    trigger=spec.name,
                    event=event.name,
                    event_target_id=event.target_id,
                    mode="inline",
                )
            except Exception as exc:
                self._handle_trigger_error(kb, spec, event, exc)
            finally:
                setattr(kb, "_action_trigger_depth", depth)

    def _handle_trigger_error(self, kb: Any, spec: ActionTrigger, event: Event, exc: Exception) -> None:
        if spec.on_error == "raise":
            raise exc
        if spec.on_error == "audit":
            kb._write_audit(
                stage="action_trigger",
                target_id=spec.action,
                tier_used="deterministic",
                model=None,
                verdict="error",
                reason=str(exc),
                confidence=1.0,
                meta={
                    "trigger": spec.name,
                    "event": event.name,
                    "event_target_id": event.target_id,
                    "error_type": type(exc).__name__,
                },
                when=kb.now(),
            )

    def enqueue(
        self,
        kb: KB,
        action: str,
        kwargs: dict[str, Any] | None = None,
        *,
        trigger: str | None = None,
        event: Event | None = None,
        actor: str | None = None,
        idempotency_key: str | None = None,
        max_retries: int = 3,
    ) -> ActionJob:
        """Durably enqueue a deferred action job in SQLite (`ol_meta`) for caller-driven `drain()`."""
        clean_action = str(action or "").strip()
        if not clean_action:
            raise ValidationError("action name is required", code="invalid_action", field="action")
        if max_retries < 1:
            raise ValidationError("max_retries must be >= 1", code="invalid_argument", field="max_retries")
        clean_idem = str(idempotency_key).strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None

        if clean_idem is not None:
            for existing in self.pending(kb, status=None, action=clean_action, limit=10000):
                if existing.idempotency_key == clean_idem and existing.status == "pending":
                    return existing

        now = kb.now()
        self._queue_seq += 1
        job_id = f"job:{uuid.uuid4().hex[:16]}"
        serialized_kwargs = _serialize_job_value(dict(kwargs or {}))
        job = ActionJob(
            id=job_id,
            action=clean_action,
            kwargs=serialized_kwargs,
            status="pending",
            trigger=trigger,
            event_name=event.name if event is not None else None,
            target_id=event.target_id if event is not None else None,
            actor=str(actor).strip() if isinstance(actor, str) and actor.strip() else None,
            idempotency_key=clean_idem,
            attempts=0,
            max_retries=int(max_retries),
            enqueued_at=now,
            updated_at=now,
            last_error=None,
            seq=self._queue_seq,
        )
        kb.meta.set(f"{_QUEUE_PREFIX}{job.id}", job.to_dict())
        kb._emit(
            "action.enqueued",
            job.id,
            when=now,
            action=job.action,
            trigger=job.trigger,
            event=job.event_name,
            event_target_id=job.target_id,
            idempotency_key=job.idempotency_key,
        )
        return job

    def pending(
        self,
        kb: KB,
        *,
        status: str | None = "pending",
        action: str | None = None,
        trigger: str | None = None,
        limit: int = 100,
    ) -> list[ActionJob]:
        """List queued deferred action jobs in FIFO order (`status='pending'`, `'dead_letter'`, or `None`)."""
        raw_map = kb.meta.list(prefix=_QUEUE_PREFIX)
        jobs: list[ActionJob] = []
        for val in raw_map.values():
            if not isinstance(val, dict):
                continue
            job = ActionJob.from_dict(val)
            if status is not None and job.status != status:
                continue
            if action is not None and job.action != action:
                continue
            if trigger is not None and job.trigger != trigger:
                continue
            jobs.append(job)
        jobs.sort(key=lambda j: (j.enqueued_at, j.seq, j.id))
        if limit is not None and limit >= 0:
            return jobs[:limit]
        return jobs

    def drain(
        self,
        kb: KB,
        *,
        limit: int = 50,
        action: str | None = None,
        trigger: str | None = None,
        dry_run: bool = False,
        stop_on_error: bool = False,
        actor: str | None = None,
        security: SecurityContext | None = None,
    ) -> DrainReport:
        """Process up to `limit` queued pending action jobs synchronously (caller-owned worker loop)."""
        started_at = kb.now()
        due = self.pending(kb, status="pending", action=action, trigger=trigger, limit=limit)
        report = DrainReport(dry_run=bool(dry_run), started_at=started_at, finished_at=started_at)

        for job in due:
            t0 = time.perf_counter()
            call_kwargs = _deserialize_job_value(dict(job.kwargs))
            eff_actor = call_kwargs.get("actor") or job.actor or actor
            if eff_actor and "actor" not in call_kwargs:
                call_kwargs["actor"] = eff_actor
            if job.idempotency_key and "idempotency_key" not in call_kwargs:
                call_kwargs["idempotency_key"] = job.idempotency_key
            if security is not None and "security" not in call_kwargs:
                call_kwargs["security"] = security

            report.processed += 1
            if dry_run:
                if job.action not in self._actions:
                    report.failed += 1
                    report.results.append(
                        ActionJobResult(
                            job_id=job.id,
                            action=job.action,
                            status="error",
                            error=f"unknown action {job.action!r}",
                            error_type="ValidationError",
                            attempts=job.attempts,
                            duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                        )
                    )
                    if stop_on_error:
                        break
                    continue
                prev = self.preview(job.action, kb, **call_kwargs)
                dur = round((time.perf_counter() - t0) * 1000.0, 3)
                if prev.ok:
                    report.succeeded += 1
                    report.results.append(
                        ActionJobResult(
                            job_id=job.id,
                            action=job.action,
                            status="dry_run",
                            result=prev.result,
                            attempts=job.attempts,
                            duration_ms=dur,
                        )
                    )
                else:
                    report.failed += 1
                    report.results.append(
                        ActionJobResult(
                            job_id=job.id,
                            action=job.action,
                            status="error",
                            error=prev.error,
                            error_type=prev.error_type,
                            attempts=job.attempts,
                            duration_ms=dur,
                        )
                    )
                    if stop_on_error:
                        break
                continue

            try:
                res = self._execute(job.action, kb, (), call_kwargs)
                dur = round((time.perf_counter() - t0) * 1000.0, 3)
                kb.meta.delete(f"{_QUEUE_PREFIX}{job.id}")
                report.succeeded += 1
                report.results.append(
                    ActionJobResult(
                        job_id=job.id,
                        action=job.action,
                        status="ok",
                        result=res,
                        attempts=job.attempts + 1,
                        duration_ms=dur,
                    )
                )
            except Exception as exc:
                dur = round((time.perf_counter() - t0) * 1000.0, 3)
                job.attempts += 1
                job.last_error = str(exc)
                job.updated_at = kb.now()
                if job.attempts >= job.max_retries:
                    job.status = "dead_letter"
                    report.dead_lettered += 1
                    res_status = "dead_letter"
                else:
                    res_status = "error"
                report.failed += 1
                kb.meta.set(f"{_QUEUE_PREFIX}{job.id}", job.to_dict())
                kb._write_audit(
                    stage="action_queue",
                    target_id=job.action,
                    tier_used="deterministic",
                    model=None,
                    verdict=res_status,
                    reason=str(exc),
                    confidence=1.0,
                    meta={
                        "job_id": job.id,
                        "trigger": job.trigger,
                        "attempts": job.attempts,
                        "max_retries": job.max_retries,
                        "error_type": type(exc).__name__,
                    },
                    when=job.updated_at,
                )
                report.results.append(
                    ActionJobResult(
                        job_id=job.id,
                        action=job.action,
                        status=res_status,
                        error=str(exc),
                        error_type=type(exc).__name__,
                        attempts=job.attempts,
                        duration_ms=dur,
                    )
                )
                if stop_on_error:
                    break

        report.finished_at = kb.now()
        report.pending_remaining = len(self.pending(kb, status="pending", action=action, trigger=trigger, limit=10000))
        if not dry_run:
            kb._emit(
                "action.drained",
                action or "*",
                when=report.finished_at,
                processed=report.processed,
                succeeded=report.succeeded,
                failed=report.failed,
                dead_lettered=report.dead_lettered,
                pending_remaining=report.pending_remaining,
            )
        return report

    def retry(self, kb: KB, job_id: str) -> ActionJob:
        """Reset a `dead_letter` (or failed) queued job back to `pending` with `attempts=0`."""
        key = f"{_QUEUE_PREFIX}{job_id}"
        raw = kb.meta.get(key)
        if not isinstance(raw, dict):
            raise NotFoundError(f"action job {job_id!r} not found", code="not_found", field="job_id")
        job = ActionJob.from_dict(raw)
        job.status = "pending"
        job.attempts = 0
        job.last_error = None
        job.updated_at = kb.now()
        kb.meta.set(key, job.to_dict())
        return job

    def ack(self, kb: KB, job_id: str) -> bool:
        """Remove a queued job from SQLite (`ol_meta`) by `job_id`."""
        return kb.meta.delete(f"{_QUEUE_PREFIX}{job_id}")

    def purge_queue(self, kb: KB, *, status: str | None = None, dry_run: bool = True) -> dict[str, Any]:
        """Remove queued jobs matching `status` (`None` = all); defaults to `dry_run=True`."""
        jobs = self.pending(kb, status=status, limit=10000)
        removed: list[str] = []
        if not dry_run:
            for job in jobs:
                if kb.meta.delete(f"{_QUEUE_PREFIX}{job.id}"):
                    removed.append(job.id)
        return {
            "dry_run": bool(dry_run),
            "status": status,
            "matched": len(jobs),
            "removed": len(removed),
            "job_ids": [j.id for j in jobs],
        }

    def before(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a pre-execution guard/hook for actions matching `pattern`."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._before.append((pattern, fn))
            return fn

        return _dec

    def after(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a post-commit hook for actions matching `pattern`."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._after.append((pattern, fn))
            return fn

        return _dec

    def on_error(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an error hook invoked when an action matching `pattern` raises."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._on_error.append((pattern, fn))
            return fn

        return _dec

    def write(
        self,
        name: str | None = None,
        *,
        source: str | None = None,
        atomic: bool = True,
        audit: bool = True,
        idempotent: bool = False,
        require_actor: bool = False,
        expose_mcp: bool = False,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        reads: list[str] | tuple[str, ...] = (),
        writes: list[str] | tuple[str, ...] = (),
        validator: Callable[..., Any] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a governed write action (atomic `kb.batch()`, audit, hooks, optional idempotency & preview)."""
        return self._register(
            mode="write",
            name=name,
            source=source,
            atomic=atomic,
            audit=audit,
            idempotent=idempotent,
            require_actor=require_actor,
            expose_mcp=expose_mcp,
            description=description,
            tags=tags,
            reads=reads,
            writes=writes,
            validator=validator,
        )

    def read(
        self,
        name: str | None = None,
        *,
        expose_mcp: bool = True,
        audit: bool = False,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        reads: list[str] | tuple[str, ...] = (),
        validator: Callable[..., Any] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a read-only domain query/brief action (MCP-exposed by default)."""
        return self._register(
            mode="read",
            name=name,
            source=None,
            atomic=False,
            audit=audit,
            idempotent=False,
            require_actor=False,
            expose_mcp=expose_mcp,
            description=description,
            tags=tags,
            reads=reads,
            writes=(),
            validator=validator,
        )

    def _register(
        self,
        *,
        mode: str,
        name: str | None,
        source: str | None,
        atomic: bool,
        audit: bool,
        idempotent: bool,
        require_actor: bool,
        expose_mcp: bool,
        description: str | None,
        tags: list[str] | tuple[str, ...],
        reads: list[str] | tuple[str, ...] = (),
        writes: list[str] | tuple[str, ...] = (),
        validator: Callable[..., Any] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            action_name = name or fn.__name__
            if not isinstance(action_name, str) or not action_name.strip():
                raise ValidationError("action name is required", code="invalid_action", field="name")
            sig = inspect.signature(fn)
            params = list(sig.parameters.values())[1:]
            param_names = frozenset(p.name for p in params)
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            doc = description if description is not None else (inspect.getdoc(fn) or "")
            spec = ActionSpec(
                name=action_name,
                mode=mode,
                description=doc,
                source=source,
                atomic=bool(atomic and mode == "write"),
                audit=bool(audit),
                idempotent=bool(idempotent and mode == "write"),
                require_actor=bool(require_actor),
                expose_mcp=bool(expose_mcp),
                tags=tuple(str(t) for t in tags),
                reads=tuple(_type_label(r) for r in reads),
                writes=tuple(_type_label(w) for w in writes),
            )

            @functools.wraps(fn)
            def _wrapped(kb: Any, *args: Any, **kwargs: Any) -> Any:
                return self._execute(action_name, kb, args, kwargs)

            self._actions[action_name] = _RegisteredAction(
                spec=spec,
                raw_fn=fn,
                wrapped_fn=_wrapped,
                param_names=param_names,
                accepts_var_kw=accepts_var_kw,
                validator=validator,
            )
            return _wrapped

        return _dec

    def _prepare_call(
        self,
        entry: _RegisteredAction,
        kb: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> tuple[ActionContext, dict[str, Any]]:
        spec = entry.spec
        call_kwargs = dict(kwargs)
        actor = call_kwargs.get("actor")
        idem_key = call_kwargs.get("idempotency_key")
        security = call_kwargs.get("security")

        if spec.require_actor and not (isinstance(actor, str) and actor.strip()):
            raise ValidationError(
                f"action {spec.name!r} requires a non-empty actor",
                code="missing_field",
                field="actor",
            )

        if not entry.accepts_var_kw:
            if "idempotency_key" in call_kwargs and "idempotency_key" not in entry.param_names:
                call_kwargs.pop("idempotency_key")
            if "actor" in call_kwargs and "actor" not in entry.param_names:
                call_kwargs.pop("actor")
            if "security" in call_kwargs and "security" not in entry.param_names:
                call_kwargs.pop("security")

        _validate_pydantic_args(entry.raw_fn, call_kwargs)

        clean_actor = str(actor).strip() if isinstance(actor, str) and actor.strip() else None
        sec_ctx: SecurityContext | None = None
        if isinstance(security, SecurityContext):
            sec_ctx = security
        elif self._policy is not None:
            sec_ctx = SecurityContext(principal=clean_actor, tenant=getattr(kb, "namespace", None))

        if self._policy is not None:
            assert sec_ctx is not None
            allowed = self._policy.authorize(action=spec.name, context=sec_ctx, resource=spec)
            if not allowed:
                raise ValidationError(
                    f"action {spec.name!r} denied by access policy",
                    code="forbidden",
                    field="security",
                )

        if entry.validator is not None:
            entry.validator(kb, *args, **call_kwargs)

        ctx = ActionContext(
            kb=kb,
            name=spec.name,
            mode=spec.mode,
            source=spec.source,
            actor=clean_actor,
            idempotency_key=str(idem_key).strip() if isinstance(idem_key, str) and idem_key.strip() else None,
            started_at=kb.now(),
            security=sec_ctx,
            dry_run=dry_run,
        )
        return ctx, call_kwargs

    def _execute(self, action_name: str, kb: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        entry = self._actions.get(action_name)
        if entry is None:
            raise ValidationError(f"unknown action {action_name!r}", code="unknown_action", field="name")
        spec = entry.spec
        ctx, call_kwargs = self._prepare_call(entry, kb, args, kwargs, dry_run=False)
        started_at = ctx.started_at

        # Pre-execution hooks & immediate `action.before` event (guards can raise to abort before write).
        for pattern, hook in list(self._before):
            if fnmatch.fnmatchcase(spec.name, pattern):
                _invoke_hook(hook, ctx, call_kwargs)
        kb._emit(
            "action.before",
            spec.name,
            when=started_at,
            immediate=True,
            name=spec.name,
            mode=spec.mode,
            actor=ctx.actor,
            source=spec.source,
            idempotency_key=ctx.idempotency_key,
        )

        t0 = time.perf_counter()
        idem_meta_key = (
            f"action:idempotency:{spec.name}:{ctx.idempotency_key}"
            if (spec.idempotent and ctx.idempotency_key)
            else None
        )
        if idem_meta_key is not None:
            cached = kb.meta.get(idem_meta_key)
            if isinstance(cached, dict) and "result" in cached:
                ctx.replayed = True
                ctx.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                result = cached["result"]
                for pattern, hook in list(self._after):
                    if fnmatch.fnmatchcase(spec.name, pattern):
                        _invoke_hook(hook, ctx, result)
                kb._emit(
                    "action.after",
                    spec.name,
                    when=kb.now(),
                    name=spec.name,
                    mode=spec.mode,
                    actor=ctx.actor,
                    source=spec.source,
                    idempotency_key=ctx.idempotency_key,
                    replayed=True,
                    duration_ms=ctx.duration_ms,
                )
                return result

        try:
            if spec.atomic:
                with kb.batch():
                    result = entry.raw_fn(kb, *args, **call_kwargs)
                    ctx.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    if idem_meta_key is not None:
                        kb.meta.set(idem_meta_key, {"at": kb.now(), "result": plain(result)})
                    if spec.audit:
                        kb._write_audit(
                            stage="action",
                            target_id=spec.name,
                            tier_used="deterministic",
                            model=None,
                            verdict="ok",
                            reason=spec.description or spec.name,
                            confidence=1.0,
                            meta={
                                "action": spec.name,
                                "mode": spec.mode,
                                "actor": ctx.actor,
                                "source": spec.source,
                                "idempotency_key": ctx.idempotency_key,
                                "duration_ms": ctx.duration_ms,
                            },
                            when=kb.now(),
                        )
            else:
                result = entry.raw_fn(kb, *args, **call_kwargs)
                ctx.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                if idem_meta_key is not None:
                    kb.meta.set(idem_meta_key, {"at": kb.now(), "result": plain(result)})
                if spec.audit:
                    kb._write_audit(
                        stage="action",
                        target_id=spec.name,
                        tier_used="deterministic",
                        model=None,
                        verdict="ok",
                        reason=spec.description or spec.name,
                        confidence=1.0,
                        meta={
                            "action": spec.name,
                            "mode": spec.mode,
                            "actor": ctx.actor,
                            "source": spec.source,
                            "idempotency_key": ctx.idempotency_key,
                            "duration_ms": ctx.duration_ms,
                        },
                        when=kb.now(),
                    )
        except Exception as exc:
            ctx.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            if spec.audit and kb.db._depth == 0:
                kb._write_audit(
                    stage="action",
                    target_id=spec.name,
                    tier_used="deterministic",
                    model=None,
                    verdict="error",
                    reason=str(exc),
                    confidence=1.0,
                    meta={
                        "action": spec.name,
                        "mode": spec.mode,
                        "actor": ctx.actor,
                        "source": spec.source,
                        "idempotency_key": ctx.idempotency_key,
                        "error_type": type(exc).__name__,
                        "duration_ms": ctx.duration_ms,
                    },
                    when=kb.now(),
                )
            for pattern, hook in list(self._on_error):
                if fnmatch.fnmatchcase(spec.name, pattern):
                    _invoke_hook(hook, ctx, exc)
            kb._emit(
                "action.error",
                spec.name,
                when=kb.now(),
                immediate=True,
                name=spec.name,
                mode=spec.mode,
                actor=ctx.actor,
                source=spec.source,
                error_type=type(exc).__name__,
                error=str(exc),
                duration_ms=ctx.duration_ms,
            )
            raise

        for pattern, hook in list(self._after):
            if fnmatch.fnmatchcase(spec.name, pattern):
                _invoke_hook(hook, ctx, result)
        kb._emit(
            "action.after",
            spec.name,
            when=kb.now(),
            name=spec.name,
            mode=spec.mode,
            actor=ctx.actor,
            source=spec.source,
            idempotency_key=ctx.idempotency_key,
            replayed=False,
            duration_ms=ctx.duration_ms,
        )
        return result

    def call(self, name: str, kb: KB, *args: Any, **kwargs: Any) -> Any:
        """Invoke a registered action by `name` on `kb`."""
        return self._execute(name, kb, args, kwargs)

    def preview(self, name: str, kb: KB, *args: Any, **kwargs: Any) -> ActionPreview:
        """Validate and dry-run action `name` inside a rolled-back transaction (zero committed writes)."""
        entry = self._actions.get(name)
        if entry is None:
            raise ValidationError(f"unknown action {name!r}", code="unknown_action", field="name")
        if kb.db._depth > 0:
            raise ValidationError(
                "actions.preview() cannot run inside an already-open transaction",
                code="nested_preview",
                field="name",
            )
        spec = entry.spec
        try:
            ctx, call_kwargs = self._prepare_call(entry, kb, args, kwargs, dry_run=True)
            for pattern, hook in list(self._before):
                if fnmatch.fnmatchcase(spec.name, pattern):
                    _invoke_hook(hook, ctx, call_kwargs)
            if spec.mode == "read":
                result = entry.raw_fn(kb, *args, **call_kwargs)
                return ActionPreview(action=spec.name, ok=True, result=result, events=[])
            captured_result: Any = None
            captured_events: list[Any] = []
            try:
                with kb.db.transaction():
                    captured_result = entry.raw_fn(kb, *args, **call_kwargs)
                    captured_events = list(kb.events._pending)
                    raise _DryRunRollback()
            except _DryRunRollback:
                pass
            return ActionPreview(action=spec.name, ok=True, result=captured_result, events=captured_events)
        except Exception as exc:
            return ActionPreview(
                action=spec.name,
                ok=False,
                result=None,
                events=[],
                error=str(exc),
                error_type=type(exc).__name__,
            )

    def bind(self, kb: KB) -> BoundActions:
        """Return a `BoundActions` proxy whose attributes call actions against `kb`."""
        return BoundActions(self, kb)

    def get(self, name: str) -> ActionSpec | None:
        """Return the `ActionSpec` for `name`, or `None` if unregistered."""
        entry = self._actions.get(name)
        return entry.spec if entry else None

    def list(self, *, mode: str | None = None, tag: str | None = None) -> list[ActionSpec]:
        """List registered action specs, optionally filtered by `mode` or `tag`."""
        out: list[ActionSpec] = []
        for entry in self._actions.values():
            if mode is not None and entry.spec.mode != mode:
                continue
            if tag is not None and tag not in entry.spec.tags:
                continue
            out.append(entry.spec)
        return out

    def catalog(self, *, mode: str | None = None, tag: str | None = None) -> list[ActionSpec]:
        """Alias for `list(mode=..., tag=...)` returning registered action specs."""
        return self.list(mode=mode, tag=tag)

    def register_tools(
        self,
        registry: ToolRegistry,
        *,
        read_only: bool = False,
        include_unexposed: bool = False,
    ) -> ToolRegistry:
        """Register actions onto an MCP `ToolRegistry` (skips writes when `read_only=True`)."""
        for entry in self._actions.values():
            spec = entry.spec
            if not include_unexposed and not spec.expose_mcp:
                continue
            if read_only and spec.mode != "read":
                continue
            registry.tool(
                spec.name,
                read_only=(spec.mode == "read"),
                description=spec.description,
            )(entry.wrapped_fn)
        return registry


__all__ = [
    "ActionContext",
    "ActionJob",
    "ActionJobResult",
    "ActionPreview",
    "ActionSpec",
    "ActionTrigger",
    "Actions",
    "BoundActions",
    "DrainReport",
    "action",
    "trigger",
]
