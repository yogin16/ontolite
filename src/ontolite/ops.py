"""First-class governed operations: `@ops.write`, `@ops.read`, lifecycle hooks, idempotency, and MCP registration."""

from __future__ import annotations

import fnmatch
import functools
import inspect
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from ._typing import get_hints, unwrap_hint
from .models import ValidationError, plain
from .protocols import AccessPolicy, SecurityContext
from .tools import ToolRegistry

if TYPE_CHECKING:
    from .events import Event
    from .kb import KB


class _DryRunRollback(Exception):
    """Internal control-flow signal to cleanly roll back an `ops.preview()` transaction."""


@dataclass(frozen=True)
class OpSpec:
    """Declarative metadata describing a registered domain operation."""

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
class OpPreview:
    """Dry-run result of `ops.preview(...)`: validated outcome and prospective events without DB mutation."""

    op: str
    ok: bool
    result: Any = None
    events: list[Event] = field(default_factory=list)
    error: str | None = None
    error_type: str | None = None


@dataclass
class OpContext:
    """Execution context passed to `@ops.before`, `@ops.after`, and `@ops.on_error` hooks."""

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


@dataclass
class _RegisteredOp:
    spec: OpSpec
    raw_fn: Callable[..., Any]
    wrapped_fn: Callable[..., Any]
    param_names: frozenset[str]
    accepts_var_kw: bool
    validator: Callable[..., Any] | None = None


def _invoke_hook(fn: Callable[..., Any], ctx: OpContext, payload: Any) -> Any:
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


class BoundOps:
    """Lightweight handle binding an `Ops` registry to a specific `KB` instance."""

    def __init__(self, ops: Ops, kb: KB) -> None:
        self._ops = ops
        self._kb = kb

    def call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Invoke a registered operation by `name` against the bound `KB`."""
        return self._ops.call(name, self._kb, *args, **kwargs)

    def preview(self, name: str, *args: Any, **kwargs: Any) -> OpPreview:
        """Dry-run operation `name` inside a rolled-back transaction and return an `OpPreview`."""
        return self._ops.preview(name, self._kb, *args, **kwargs)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        entry = self._ops._ops.get(name)
        if entry is None:
            raise AttributeError(f"unknown operation {name!r}")

        def _bound(*args: Any, **kwargs: Any) -> Any:
            return entry.wrapped_fn(self._kb, *args, **kwargs)

        _bound.__name__ = name
        _bound.__doc__ = entry.spec.description
        return _bound


class Ops:
    """Decorator-first registry of governed read/write operations with hooks, idempotency, audit, and MCP export."""

    def __init__(self, *, policy: AccessPolicy | None = None) -> None:
        self._policy = policy
        self._ops: dict[str, _RegisteredOp] = {}
        self._before: list[tuple[str, Callable[..., Any]]] = []
        self._after: list[tuple[str, Callable[..., Any]]] = []
        self._on_error: list[tuple[str, Callable[..., Any]]] = []

    def before(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a pre-execution guard/hook for operations matching `pattern`."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._before.append((pattern, fn))
            return fn

        return _dec

    def after(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a post-commit hook for operations matching `pattern`."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._after.append((pattern, fn))
            return fn

        return _dec

    def on_error(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an error hook invoked when an operation matching `pattern` raises."""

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
        """Register a governed write operation (atomic `kb.batch()`, audit, hooks, optional idempotency & preview)."""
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
        """Register a read-only domain query/brief operation (MCP-exposed by default)."""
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
            op_name = name or fn.__name__
            if not isinstance(op_name, str) or not op_name.strip():
                raise ValidationError("operation name is required", code="invalid_operation", field="name")
            sig = inspect.signature(fn)
            params = list(sig.parameters.values())[1:]
            param_names = frozenset(p.name for p in params)
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            doc = description if description is not None else (inspect.getdoc(fn) or "")
            spec = OpSpec(
                name=op_name,
                mode=mode,
                description=doc,
                source=source,
                atomic=bool(atomic and mode == "write"),
                audit=bool(audit),
                idempotent=bool(idempotent and mode == "write"),
                require_actor=bool(require_actor),
                expose_mcp=bool(expose_mcp),
                tags=tuple(str(t) for t in tags),
                reads=tuple(str(r) for r in reads),
                writes=tuple(str(w) for w in writes),
            )

            @functools.wraps(fn)
            def _wrapped(kb: Any, *args: Any, **kwargs: Any) -> Any:
                return self._execute(op_name, kb, args, kwargs)

            self._ops[op_name] = _RegisteredOp(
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
        entry: _RegisteredOp,
        kb: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> tuple[OpContext, dict[str, Any]]:
        spec = entry.spec
        call_kwargs = dict(kwargs)
        actor = call_kwargs.get("actor")
        idem_key = call_kwargs.get("idempotency_key")
        security = call_kwargs.get("security")

        if spec.require_actor and not (isinstance(actor, str) and actor.strip()):
            raise ValidationError(
                f"operation {spec.name!r} requires a non-empty actor",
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
                    f"operation {spec.name!r} denied by access policy",
                    code="forbidden",
                    field="security",
                )

        if entry.validator is not None:
            entry.validator(kb, *args, **call_kwargs)

        ctx = OpContext(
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

    def _execute(self, op_name: str, kb: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        entry = self._ops.get(op_name)
        if entry is None:
            raise ValidationError(f"unknown operation {op_name!r}", code="unknown_operation", field="name")
        spec = entry.spec
        ctx, call_kwargs = self._prepare_call(entry, kb, args, kwargs, dry_run=False)
        started_at = ctx.started_at

        # Pre-execution hooks & immediate `op.before` event (guards can raise to abort before write).
        for pattern, hook in list(self._before):
            if fnmatch.fnmatchcase(spec.name, pattern):
                _invoke_hook(hook, ctx, call_kwargs)
        kb._emit(
            "op.before",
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
            f"op:idempotency:{spec.name}:{ctx.idempotency_key}"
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
                    "op.after",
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
                            stage="operation",
                            target_id=spec.name,
                            tier_used="deterministic",
                            model=None,
                            verdict="ok",
                            reason=spec.description or spec.name,
                            confidence=1.0,
                            meta={
                                "op": spec.name,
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
                        stage="operation",
                        target_id=spec.name,
                        tier_used="deterministic",
                        model=None,
                        verdict="ok",
                        reason=spec.description or spec.name,
                        confidence=1.0,
                        meta={
                            "op": spec.name,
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
                    stage="operation",
                    target_id=spec.name,
                    tier_used="deterministic",
                    model=None,
                    verdict="error",
                    reason=str(exc),
                    confidence=1.0,
                    meta={
                        "op": spec.name,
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
                "op.error",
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
            "op.after",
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
        """Invoke a registered operation by `name` on `kb`."""
        return self._execute(name, kb, args, kwargs)

    def preview(self, name: str, kb: KB, *args: Any, **kwargs: Any) -> OpPreview:
        """Validate and dry-run operation `name` inside a rolled-back transaction (zero committed writes)."""
        entry = self._ops.get(name)
        if entry is None:
            raise ValidationError(f"unknown operation {name!r}", code="unknown_operation", field="name")
        if kb.db._depth > 0:
            raise ValidationError(
                "ops.preview() cannot run inside an already-open transaction",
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
                return OpPreview(op=spec.name, ok=True, result=result, events=[])
            captured_result: Any = None
            captured_events: list[Any] = []
            try:
                with kb.db.transaction():
                    captured_result = entry.raw_fn(kb, *args, **call_kwargs)
                    captured_events = list(kb.events._pending)
                    raise _DryRunRollback()
            except _DryRunRollback:
                pass
            return OpPreview(op=spec.name, ok=True, result=captured_result, events=captured_events)
        except Exception as exc:
            return OpPreview(
                op=spec.name,
                ok=False,
                result=None,
                events=[],
                error=str(exc),
                error_type=type(exc).__name__,
            )

    def bind(self, kb: KB) -> BoundOps:
        """Return a `BoundOps` proxy whose attributes call operations against `kb`."""
        return BoundOps(self, kb)

    def get(self, name: str) -> OpSpec | None:
        """Return the `OpSpec` for `name`, or `None` if unregistered."""
        entry = self._ops.get(name)
        return entry.spec if entry else None

    def catalog(self, *, mode: str | None = None, tag: str | None = None) -> list[OpSpec]:
        """List registered operation specs, optionally filtered by `mode` or `tag`."""
        out: list[OpSpec] = []
        for entry in self._ops.values():
            if mode is not None and entry.spec.mode != mode:
                continue
            if tag is not None and tag not in entry.spec.tags:
                continue
            out.append(entry.spec)
        return out

    def register_tools(
        self,
        registry: ToolRegistry,
        *,
        read_only: bool = False,
        include_unexposed: bool = False,
    ) -> ToolRegistry:
        """Register operations onto an MCP `ToolRegistry` (skips writes when `read_only=True`)."""
        for entry in self._ops.values():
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


__all__ = ["BoundOps", "OpContext", "OpPreview", "OpSpec", "Ops"]
