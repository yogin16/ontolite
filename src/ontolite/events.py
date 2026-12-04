"""Transaction-aware lifecycle event bus and hook contracts. Pure stdlib."""

from __future__ import annotations

import fnmatch
import inspect
from dataclasses import dataclass, field
from typing import Any, Callable

from .models import ValidationError

_ERROR_POLICIES = frozenset({"raise", "ignore", "audit"})

EVENT_NAMES: tuple[str, ...] = (
    "entity.created",
    "entity.updated",
    "entity.pinned",
    "entity.unpinned",
    "entity.merged",
    "entity.unmerged",
    "entity.duplicate_rejected",
    "relation.created",
    "relation.certified",
    "relation.uncertified",
    "relation.superseded",
    "relation.restored",
    "conflict.pin_blocked",
    "conflict.survivorship_kept",
    "conflict.certified_lock",
    "schema.patched",
    "checkpoint.created",
    "branch.created",
    "branch.deleted",
    "proposal.opened",
    "proposal.reviewed",
    "proposal.checked",
    "proposal.merged",
    "proposal.closed",
    "media.stored",
    "media.attached",
    "media.deleted",
    "action.before",
    "action.after",
    "action.error",
    "action.triggered",
    "action.enqueued",
    "action.drained",
    "maintenance.before_run",
    "maintenance.after_run",
    "maintenance.task.before",
    "maintenance.task.after",
    "maintenance.task.error",
)


@dataclass(frozen=True)
class Event:
    """Structured lifecycle event emitted by `KB`, `Actions`, or `Maintenance`."""

    name: str
    namespace: str
    occurred_at: str
    target_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Subscription:
    pattern: str
    handler: Callable[..., Any]
    on_error: str
    takes_kb: bool


def _takes_kb_and_event(fn: Callable[..., Any]) -> bool:
    """Return True if `fn` expects `(kb, event)` rather than `(event,)`."""
    try:
        params = [
            p
            for p in inspect.signature(fn).parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(params) >= 2:
            return True
        if len(params) == 0:
            has_varargs = any(
                p.kind == inspect.Parameter.VAR_POSITIONAL
                for p in inspect.signature(fn).parameters.values()
            )
            return has_varargs
        return False
    except (TypeError, ValueError):
        return False


class EventBus:
    """In-process, transaction-aware pub/sub bus with glob pattern matching (`entity.*`, `conflict.*`, `*`)."""

    def __init__(self, *, kb: Any = None) -> None:
        self._kb = kb
        self._subs: list[_Subscription] = []
        self._pending: list[Event] = []

    def on(
        self,
        pattern: str,
        fn: Callable[..., Any] | None = None,
        *,
        on_error: str = "raise",
    ) -> Any:
        """Subscribe a listener to `pattern` (`entity.*`, `conflict.pin_blocked`, `*`); works as a decorator."""
        clean = str(pattern or "").strip()
        if not clean:
            raise ValidationError("event pattern is required", code="invalid_event", field="pattern")
        if on_error not in _ERROR_POLICIES:
            raise ValidationError(
                f"unknown on_error policy {on_error!r}; expected one of {sorted(_ERROR_POLICIES)}",
                code="invalid_event",
                field="on_error",
            )

        def _register(handler: Callable[..., Any]) -> Callable[..., Any]:
            if not callable(handler):
                raise ValidationError("event listener must be callable", code="invalid_event", field="handler")
            self._subs.append(
                _Subscription(
                    pattern=clean,
                    handler=handler,
                    on_error=on_error,
                    takes_kb=_takes_kb_and_event(handler),
                )
            )
            return handler

        if fn is not None:
            _register(fn)
            return lambda: self.off(clean, fn)
        return _register

    def off(self, pattern: str, fn: Callable[..., Any]) -> bool:
        """Unsubscribe `fn` from `pattern`, returning True if a listener was removed."""
        before = len(self._subs)
        self._subs = [sub for sub in self._subs if not (sub.pattern == pattern and sub.handler is fn)]
        return len(self._subs) < before

    def listeners(self, pattern: str | None = None) -> list[tuple[str, Callable[..., Any]]]:
        """List registered `(pattern, handler)` subscriptions, optionally filtered by event name."""
        if pattern is None:
            return [(sub.pattern, sub.handler) for sub in self._subs]
        return [
            (sub.pattern, sub.handler)
            for sub in self._subs
            if fnmatch.fnmatchcase(pattern, sub.pattern)
        ]

    def has_listeners(self) -> bool:
        """Return True when at least one listener is currently subscribed."""
        return bool(self._subs)

    def clear(self) -> None:
        """Remove all registered listeners and pending buffered events."""
        self._subs.clear()
        self._pending.clear()

    def buffer(self, event: Event) -> None:
        """Queue `event` for dispatch once the surrounding SQLite transaction commits."""
        if self._subs:
            self._pending.append(event)

    def discard(self) -> None:
        """Drop buffered events after a SQLite transaction rolls back."""
        self._pending.clear()

    def flush(self) -> int:
        """Dispatch all buffered events in FIFO order after transaction commit."""
        if not self._pending:
            return 0
        queued = list(self._pending)
        self._pending.clear()
        total = 0
        for event in queued:
            total += self.emit(event)
        return total

    def emit(self, event: Event) -> int:
        """Synchronously dispatch `event` to every matching subscriber and return the count invoked."""
        if not self._subs:
            return 0
        invoked = 0
        for sub in list(self._subs):
            if not fnmatch.fnmatchcase(event.name, sub.pattern):
                continue
            invoked += 1
            try:
                if sub.takes_kb and self._kb is not None:
                    sub.handler(self._kb, event)
                else:
                    sub.handler(event)
            except Exception as exc:
                if sub.on_error == "raise":
                    raise
                if sub.on_error == "audit" and self._kb is not None:
                    self._kb._write_audit(
                        stage="event_hook",
                        target_id=event.target_id,
                        tier_used="deterministic",
                        model=None,
                        verdict="hook_error",
                        reason=f"{sub.pattern}: {exc}",
                        confidence=1.0,
                        meta={
                            "event": event.name,
                            "pattern": sub.pattern,
                            "handler": getattr(sub.handler, "__name__", repr(sub.handler)),
                            "error_type": type(exc).__name__,
                        },
                        when=event.occurred_at,
                    )
        return invoked


__all__ = ["EVENT_NAMES", "Event", "EventBus"]
