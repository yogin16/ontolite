"""Unified domain `Service` blueprint composing Schema, Views, Events/Hooks, `Ops`, `Maintenance`, and MCP tools."""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Any, Callable

from ._config import load_config_file, resolve_kb_config
from .kb import KB, SQLiteStore
from .maintenance import Maintenance, MaintenanceReport
from .models import ValidationError
from .ops import BoundOps, OpPreview, Ops
from .protocols import AccessPolicy, Store
from .schema import Schema
from .tools import ToolRegistry, default_registry


class Service:
    """Cohesive domain ledger contract unifying schema, views, lifecycle events, `Ops`, `Maintenance`, and MCP tools."""

    def __init__(
        self,
        name: str,
        *,
        schema: Schema | dict[str, Any] | None = None,
        schema_mode: str = "strict",
        views: list[str] | tuple[str, ...] = (),
        maintenance_defaults: bool = False,
        policy: AccessPolicy | None = None,
    ) -> None:
        clean = str(name or "").strip()
        if not clean:
            raise ValidationError("service name is required", code="invalid_name", field="name")
        self.name = clean
        self.schema = schema
        self.schema_mode = schema_mode
        self.views = tuple(str(v) for v in views)
        self.ops = Ops(policy=policy)
        self.maintenance = Maintenance(defaults=maintenance_defaults)
        self._event_hooks: list[tuple[str, Callable[..., Any], str]] = []
        self._on_open_hooks: list[Callable[[KB], Any]] = []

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
        """Register a governed write operation on `self.ops`."""
        return self.ops.write(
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
        """Register a read-only domain operation on `self.ops`."""
        return self.ops.read(
            name=name,
            expose_mcp=expose_mcp,
            audit=audit,
            description=description,
            tags=tags,
            reads=reads,
            validator=validator,
        )

    def before_op(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a pre-execution operation hook on `self.ops`."""
        return self.ops.before(pattern)

    def after_op(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a post-commit operation hook on `self.ops`."""
        return self.ops.after(pattern)

    def on_op_error(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an operation error hook on `self.ops`."""
        return self.ops.on_error(pattern)

    def every(
        self,
        interval: str | timedelta,
        *,
        name: str | None = None,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        mutate: bool = True,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a passive interval-scheduled maintenance task on `self.maintenance`."""
        return self.maintenance.every(
            interval,
            name=name,
            description=description,
            tags=tags,
            mutate=mutate,
        )

    def cron(
        self,
        expr: str,
        *,
        name: str | None = None,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        mutate: bool = True,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a passive 5-field UTC cron maintenance task on `self.maintenance`."""
        return self.maintenance.cron(
            expr,
            name=name,
            description=description,
            tags=tags,
            mutate=mutate,
        )

    def task(
        self,
        *,
        name: str | None = None,
        every: str | timedelta | None = None,
        cron: str | None = None,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        mutate: bool = True,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a maintenance task on `self.maintenance`."""
        return self.maintenance.task(
            name=name,
            every=every,
            cron=cron,
            description=description,
            tags=tags,
            mutate=mutate,
        )

    def on(
        self,
        pattern: str,
        *,
        on_error: str = "raise",
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a lifecycle event hook automatically attached on `open()` / `attach()`."""
        clean = str(pattern or "").strip()
        if not clean:
            raise ValidationError("event pattern is required", code="invalid_event", field="pattern")

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._event_hooks.append((clean, fn, on_error))
            return fn

        return _dec

    def on_open(self, fn: Callable[[KB], Any]) -> Callable[[KB], Any]:
        """Register a lifecycle hook invoked right after `attach(kb)` or `open(...)` initializes the KB."""
        self._on_open_hooks.append(fn)
        return fn

    def attach(self, kb: KB, *, materialize_views: bool = True) -> KB:
        """Apply declared schema, materialize views, wire event hooks, and run `on_open` hooks on `kb`."""
        if self.schema is not None:
            kb._apply_schema(self.schema)
        if materialize_views:
            for type_name in self.views:
                kb.schema.create_view(type_name)
        for pattern, fn, on_error in self._event_hooks:
            kb.on(pattern, fn, on_error=on_error)
        self.maintenance.attach(kb)
        for hook in self._on_open_hooks:
            hook(kb)
        return kb

    def open(
        self,
        path: str | os.PathLike[str] | Store | SQLiteStore = ":memory:",
        *,
        materialize_views: bool = True,
        **open_kwargs: Any,
    ) -> KB:
        """Open a `KB` with this service's schema, views, and event hooks attached (zero background threads)."""
        kwargs = dict(open_kwargs)
        kwargs.setdefault("schema", self.schema)
        kwargs.setdefault("schema_mode", self.schema_mode)
        store = SQLiteStore(path) if isinstance(path, (str, os.PathLike)) else path
        kb = KB(store, **kwargs)
        try:
            if materialize_views:
                for type_name in self.views:
                    kb.schema.create_view(type_name)
            for pattern, fn, on_error in self._event_hooks:
                kb.on(pattern, fn, on_error=on_error)
            self.maintenance.attach(kb)
            for hook in self._on_open_hooks:
                hook(kb)
        except Exception:
            kb.close()
            raise
        return kb

    def open_from_config(
        self,
        config_path: str | os.PathLike[str],
        profile: str | None = None,
        *,
        path: str | os.PathLike[str] | Store | SQLiteStore | None = None,
        materialize_views: bool = True,
        **open_kwargs: Any,
    ) -> KB:
        """Open a `KB` from an explicit `.yaml`/`.yml`/`.toml`/`.json` config file with this service attached."""
        data = load_config_file(config_path)
        kb_opts, tier_dict = resolve_kb_config(data, profile=profile)
        kwargs = dict(open_kwargs)
        resolved_path = path if path is not None else kb_opts.pop("path", ":memory:")
        for key, val in kb_opts.items():
            kwargs.setdefault(key, val)
        if tier_dict:
            from .tiers import TierConfig

            tier_cfg = TierConfig.resolve(
                llm=kwargs.get("llm"),
                embedder=kwargs.get("embedder"),
                extractor=kwargs.get("extractor"),
                **tier_dict,
            )
            kwargs.setdefault("config", tier_cfg)
        return self.open(resolved_path, materialize_views=materialize_views, **kwargs)

    def preview(self, name: str, kb: KB, *args: Any, **kwargs: Any) -> OpPreview:
        """Validate and dry-run operation `name` against `kb` inside a rolled-back transaction."""
        return self.ops.preview(name, kb, *args, **kwargs)

    def bind(self, kb: KB) -> BoundOps:
        """Return a `BoundOps` handle bound to `kb`."""
        return self.ops.bind(kb)

    def tools(
        self,
        base: ToolRegistry | None = None,
        *,
        read_only: bool = False,
        include_unexposed: bool = False,
    ) -> ToolRegistry:
        """Return a copied `ToolRegistry` with this service's operations registered."""
        registry = (base or default_registry).copy()
        return self.ops.register_tools(registry, read_only=read_only, include_unexposed=include_unexposed)

    def due_maintenance(
        self,
        kb: KB,
        *,
        tasks: list[str] | tuple[str, ...] | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """Return maintenance task names currently due on `kb`."""
        return self.maintenance.due(kb, tasks=tasks, tags=tags)

    def run_maintenance(
        self,
        kb: KB,
        *,
        dry_run: bool = True,
        only_due: bool = False,
        tasks: list[str] | tuple[str, ...] | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        stop_on_error: bool = False,
    ) -> MaintenanceReport:
        """Run this service's passive maintenance plan against `kb`."""
        return self.maintenance.run(
            kb,
            dry_run=dry_run,
            only_due=only_due,
            tasks=tasks,
            tags=tags,
            stop_on_error=stop_on_error,
        )


__all__ = ["Service"]
