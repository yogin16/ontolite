"""Decorator-first passive maintenance schedules, cron/interval watermarks, and event-driven hooks. Pure stdlib."""

from __future__ import annotations

import fnmatch
import inspect
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable

from .models import ValidationError, normalize_time

if TYPE_CHECKING:
    from .kb import KB

_INTERVAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|m|h|d|w)\s*$", re.IGNORECASE)
_UNIT_SECONDS = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
}


def parse_interval(value: str | timedelta | None) -> float | None:
    """Parse a cadence string (`30s`, `15m`, `6h`, `1d`, `7d`, `2w`) or `timedelta` into seconds."""
    if value is None:
        return None
    if isinstance(value, timedelta):
        secs = value.total_seconds()
        if secs <= 0:
            raise ValidationError("interval must be positive", code="invalid_schedule", field="every")
        return secs
    if not isinstance(value, str):
        raise ValidationError("interval must be a string or timedelta", code="invalid_schedule", field="every")
    match = _INTERVAL_RE.match(value)
    if not match:
        raise ValidationError(
            f"invalid interval {value!r}; expected e.g. '30m', '6h', '1d', '7d'",
            code="invalid_schedule",
            field="every",
        )
    amount = float(match.group(1))
    unit = match.group(2).lower()
    if amount <= 0:
        raise ValidationError("interval must be positive", code="invalid_schedule", field="every")
    return amount * _UNIT_SECONDS[unit]


def _parse_cron_field(token: str, lo: int, hi: int, *, allow_seven_as_zero: bool = False) -> frozenset[int]:
    out: set[int] = set()
    for part in token.split(","):
        part = part.strip()
        if not part:
            raise ValidationError(f"empty cron segment in {token!r}", code="invalid_schedule", field="cron")
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) <= 0:
                raise ValidationError(f"invalid cron step {part!r}", code="invalid_schedule", field="cron")
            step = int(step_s)
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a_s, b_s = base.split("-", 1)
            if not (a_s.isdigit() and b_s.isdigit()):
                raise ValidationError(f"invalid cron range {part!r}", code="invalid_schedule", field="cron")
            start, end = int(a_s), int(b_s)
        else:
            if not base.isdigit():
                raise ValidationError(f"invalid cron value {part!r}", code="invalid_schedule", field="cron")
            start = end = int(base)
        max_allowed = 7 if allow_seven_as_zero else hi
        if start < lo or end > max_allowed or start > end:
            raise ValidationError(f"cron value {part!r} out of bounds [{lo}, {hi}]", code="invalid_schedule", field="cron")
        for val in range(start, end + 1, step):
            out.add(0 if (allow_seven_as_zero and val == 7) else val)
    return frozenset(out)


@dataclass(frozen=True)
class _CronSpec:
    expr: str
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]
    dom_wild: bool
    dow_wild: bool


def parse_cron(expr: str) -> _CronSpec:
    """Validate and compile a 5-field UTC cron expression (`min hour dom mon dow`)."""
    if not isinstance(expr, str) or not expr.strip():
        raise ValidationError("cron expression is required", code="invalid_schedule", field="cron")
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValidationError(
            f"cron expression {expr!r} must have 5 fields (min hour dom mon dow)",
            code="invalid_schedule",
            field="cron",
        )
    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    dows = _parse_cron_field(parts[4], 0, 6, allow_seven_as_zero=True)
    return _CronSpec(
        expr=expr.strip(),
        minutes=minutes,
        hours=hours,
        doms=doms,
        months=months,
        dows=dows,
        dom_wild=(parts[2].strip() == "*"),
        dow_wild=(parts[4].strip() == "*"),
    )


def _to_dt(iso: str) -> datetime:
    normalized = normalize_time(iso, field_name="time")
    return datetime.fromisoformat(normalized.replace("Z", "+00:00")).astimezone(timezone.utc)


def _cron_day_matches(spec: _CronSpec, dt: datetime) -> bool:
    cron_dow = (dt.weekday() + 1) % 7  # Python Mon=0..Sun=6 -> cron Sun=0..Sat=6
    dom_ok = dt.day in spec.doms
    dow_ok = cron_dow in spec.dows
    if spec.dom_wild and spec.dow_wild:
        return True
    if spec.dom_wild:
        return dow_ok
    if spec.dow_wild:
        return dom_ok
    return dom_ok or dow_ok


def cron_due(expr: str | _CronSpec, *, last_run: str | None, now: str) -> bool:
    """Return True if at least one UTC cron tick occurred in `(last_run, now]`."""
    spec = expr if isinstance(expr, _CronSpec) else parse_cron(expr)
    if not last_run:
        return True
    start = _to_dt(last_run).replace(second=0, microsecond=0) + timedelta(minutes=1)
    end = _to_dt(now).replace(second=0, microsecond=0)
    if start > end:
        return False
    cur = start
    guard = 0
    while cur <= end and guard < 40000:
        guard += 1
        if cur.month not in spec.months:
            year = cur.year + (1 if cur.month == 12 else 0)
            month = 1 if cur.month == 12 else cur.month + 1
            cur = datetime(year, month, 1, 0, 0, tzinfo=timezone.utc)
            continue
        if not _cron_day_matches(spec, cur):
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in spec.hours:
            cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute not in spec.minutes:
            next_mins = [m for m in spec.minutes if m > cur.minute]
            if next_mins:
                cur = cur.replace(minute=min(next_mins))
            else:
                cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue
        return True
    return False


@dataclass(frozen=True)
class TaskSpec:
    """Declarative metadata for a registered passive maintenance task."""

    name: str
    every: str | None = None
    cron: str | None = None
    description: str = ""
    tags: tuple[str, ...] = ()
    mutate: bool = True


@dataclass
class TaskOutcome:
    """Outcome record for a single task inside a `MaintenanceReport`."""

    name: str
    status: str  # "ok" | "skipped" | "error"
    result: Any = None
    error: str | None = None
    duration_ms: float = 0.0
    ran_at: str = ""
    since: str | None = None


@dataclass
class MaintenanceReport:
    """Structured summary returned by `Maintenance.run(kb, ...)`."""

    dry_run: bool
    only_due: bool
    ran_at: str
    ran: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    outcomes: dict[str, TaskOutcome] = field(default_factory=dict)
    drain_report: Any = None

    @property
    def ok(self) -> bool:
        """Return True when every executed task succeeded without errors."""
        return not self.errors

    @property
    def results(self) -> dict[str, Any]:
        """Map executed task names to their return values."""
        return {name: outcome.result for name, outcome in self.outcomes.items() if outcome.status == "ok"}


@dataclass
class _RegisteredTask:
    spec: TaskSpec
    fn: Callable[..., Any]
    interval_secs: float | None
    cron_spec: _CronSpec | None
    accepts_dry_run: bool
    accepts_since: bool
    accepts_var_kw: bool


@dataclass
class _ReactiveHook:
    pattern: str
    fn: Callable[..., Any]
    on_error: str


def _watermark_key(task_name: str) -> str:
    return f"maintenance:last_run:{task_name}"


class Maintenance:
    """Decorator-first passive maintenance runner with interval/cron watermarks, hooks, and event handlers."""

    def __init__(self, *, defaults: bool = False) -> None:
        self._tasks: dict[str, _RegisteredTask] = {}
        self._event_hooks: list[_ReactiveHook] = []
        self._before_run: list[Callable[..., Any]] = []
        self._after_run: list[Callable[..., Any]] = []
        self._before_task: list[tuple[str, Callable[..., Any]]] = []
        self._after_task: list[tuple[str, Callable[..., Any]]] = []
        self._on_error: list[tuple[str, Callable[..., Any]]] = []
        if defaults:
            self.add_defaults()

    def add_defaults(self) -> Maintenance:
        """Register baseline hygiene tasks (`schema_lint`, `conflict_digest`, `duplicates`, `dedupe_relations`)."""

        @self.every("1d", name="schema_lint", mutate=False, tags=("baseline",))
        def _schema_lint(kb: Any) -> Any:
            """Audit schema catalog for modeling smells."""
            return kb.schema.lint()

        @self.every("1d", name="conflict_digest", mutate=False, tags=("baseline",))
        def _conflict_digest(kb: Any, *, since: str | None = None) -> Any:
            """Summarize recent pin, survivorship, and certification lock collisions."""
            return kb.maintenance.conflict_digest(since=since)

        @self.every("7d", name="duplicates", mutate=False, tags=("baseline",))
        def _duplicates(kb: Any) -> Any:
            """Scan for candidate duplicate entities respecting do-not-merge locks."""
            return kb.maintenance.duplicates()

        @self.every("7d", name="dedupe_relations", mutate=True, tags=("baseline",))
        def _dedupe_relations(kb: Any, *, dry_run: bool = True) -> Any:
            """Detect or retire duplicate active relations."""
            return kb.maintenance.dedupe_relations(dry_run=dry_run)

        return self

    def every(
        self,
        interval: str | timedelta,
        *,
        name: str | None = None,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        mutate: bool = True,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a passive interval-scheduled maintenance task (`30m`, `6h`, `1d`, `7d`)."""
        return self.task(name=name, every=interval, description=description, tags=tags, mutate=mutate)

    def cron(
        self,
        expr: str,
        *,
        name: str | None = None,
        description: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        mutate: bool = True,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a passive 5-field UTC cron maintenance task (`min hour dom mon dow`)."""
        return self.task(name=name, cron=expr, description=description, tags=tags, mutate=mutate)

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
        """Register a maintenance task (always due when both `every` and `cron` are omitted)."""
        if every is not None and cron is not None:
            raise ValidationError(
                "specify either every or cron, not both",
                code="invalid_schedule",
                field="every",
            )
        interval_secs = parse_interval(every)
        cron_spec = parse_cron(cron) if cron is not None else None
        every_label = str(every) if isinstance(every, str) else (f"{int(interval_secs)}s" if interval_secs else None)

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            task_name = name or fn.__name__
            if not isinstance(task_name, str) or not task_name.strip():
                raise ValidationError("task name is required", code="invalid_schedule", field="name")
            sig = inspect.signature(fn)
            params = list(sig.parameters.values())[1:]
            param_names = {p.name for p in params}
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            doc = description if description is not None else (inspect.getdoc(fn) or "")
            spec = TaskSpec(
                name=task_name,
                every=every_label,
                cron=cron_spec.expr if cron_spec else None,
                description=doc,
                tags=tuple(str(t) for t in tags),
                mutate=bool(mutate),
            )
            self._tasks[task_name] = _RegisteredTask(
                spec=spec,
                fn=fn,
                interval_secs=interval_secs,
                cron_spec=cron_spec,
                accepts_dry_run=("dry_run" in param_names),
                accepts_since=("since" in param_names),
                accepts_var_kw=accepts_var_kw,
            )
            return fn

        return _dec

    def on(
        self,
        pattern: str,
        *,
        on_error: str = "raise",
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register an event-driven reactive maintenance handler (bound via `attach(kb)`)."""
        clean = str(pattern or "").strip()
        if not clean:
            raise ValidationError("event pattern is required", code="invalid_event", field="pattern")

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._event_hooks.append(_ReactiveHook(pattern=clean, fn=fn, on_error=on_error))
            return fn

        return _dec

    def attach(self, kb: KB) -> Callable[[], None]:
        """Bind all `@maint.on(...)` reactive handlers to `kb.events` and return a `detach()` callback."""
        unsubs = [kb.on(hook.pattern, hook.fn, on_error=hook.on_error) for hook in self._event_hooks]

        def _detach() -> None:
            for unsub in unsubs:
                unsub()

        return _detach

    def before_run(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """Register a hook called before `run(kb, ...)` starts: `fn(kb, dry_run)`."""
        self._before_run.append(fn)
        return fn

    def after_run(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """Register a hook called after `run(kb, ...)` finishes: `fn(kb, report)`."""
        self._after_run.append(fn)
        return fn

    def before_task(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a hook called before each matching task: `fn(kb, spec, dry_run)`."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._before_task.append((pattern, fn))
            return fn

        return _dec

    def after_task(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a hook called after each matching task completes: `fn(kb, outcome)`."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._after_task.append((pattern, fn))
            return fn

        return _dec

    def on_error(self, pattern: str = "*") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a hook called when a matching task raises: `fn(kb, spec, exc)`."""

        def _dec(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._on_error.append((pattern, fn))
            return fn

        return _dec

    def tasks(self, *, tag: str | None = None) -> list[TaskSpec]:
        """List registered maintenance task specs, optionally filtered by `tag`."""
        return [
            entry.spec
            for entry in self._tasks.values()
            if tag is None or tag in entry.spec.tags
        ]

    def _is_due(self, kb: KB, entry: _RegisteredTask, now_ts: str) -> bool:
        last_run = kb.meta.get(_watermark_key(entry.spec.name))
        if entry.cron_spec is not None:
            return cron_due(entry.cron_spec, last_run=str(last_run) if last_run else None, now=now_ts)
        if entry.interval_secs is None:
            return True
        if not last_run:
            return True
        elapsed = (_to_dt(now_ts) - _to_dt(str(last_run))).total_seconds()
        return elapsed >= entry.interval_secs

    def _select(self, tasks: list[str] | tuple[str, ...] | None, tags: list[str] | tuple[str, ...] | None) -> list[_RegisteredTask]:
        selected: list[_RegisteredTask] = []
        if tasks is not None:
            for name in tasks:
                if name not in self._tasks:
                    raise ValidationError(f"unknown maintenance task {name!r}", code="unknown_task", field="tasks")
                selected.append(self._tasks[name])
        else:
            selected = list(self._tasks.values())
        if tags is not None:
            tag_set = set(tags)
            selected = [entry for entry in selected if tag_set.intersection(entry.spec.tags)]
        return selected

    def due(
        self,
        kb: KB,
        *,
        tasks: list[str] | tuple[str, ...] | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """Return names of tasks currently due according to `kb.meta` watermarks and `kb.now()`."""
        now_ts = kb.now()
        return [entry.spec.name for entry in self._select(tasks, tags) if self._is_due(kb, entry, now_ts)]

    def run(
        self,
        kb: KB,
        *,
        dry_run: bool = True,
        only_due: bool = False,
        tasks: list[str] | tuple[str, ...] | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        stop_on_error: bool = False,
    ) -> MaintenanceReport:
        """Execute selected (or due) maintenance tasks, track watermarks, emit events, and return a report."""
        now_ts = kb.now()
        report = MaintenanceReport(dry_run=bool(dry_run), only_due=bool(only_due), ran_at=now_ts)
        selected = self._select(tasks, tags)

        for hook in list(self._before_run):
            hook(kb, dry_run)
        kb._emit(
            "maintenance.before_run",
            None,
            when=now_ts,
            immediate=True,
            dry_run=dry_run,
            only_due=only_due,
            tasks=[entry.spec.name for entry in selected],
        )

        for entry in selected:
            name = entry.spec.name
            since = kb.meta.get(_watermark_key(name))
            since_str = str(since) if since else None
            if only_due and not self._is_due(kb, entry, now_ts):
                report.skipped.append(name)
                report.outcomes[name] = TaskOutcome(
                    name=name,
                    status="skipped",
                    ran_at=now_ts,
                    since=since_str,
                )
                continue

            for pattern, hook in list(self._before_task):
                if fnmatch.fnmatchcase(name, pattern):
                    hook(kb, entry.spec, dry_run)
            kb._emit(
                "maintenance.task.before",
                name,
                when=kb.now(),
                immediate=True,
                task=name,
                every=entry.spec.every,
                cron=entry.spec.cron,
                dry_run=dry_run,
                since=since_str,
            )

            t0 = time.perf_counter()
            call_kwargs: dict[str, Any] = {}
            if entry.accepts_dry_run or entry.accepts_var_kw:
                call_kwargs["dry_run"] = dry_run
            if entry.accepts_since or entry.accepts_var_kw:
                call_kwargs["since"] = since_str
            try:
                result = entry.fn(kb, **call_kwargs)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                done_at = kb.now()
                if not dry_run:
                    kb.meta.set(_watermark_key(name), done_at)
                outcome = TaskOutcome(
                    name=name,
                    status="ok",
                    result=result,
                    duration_ms=elapsed_ms,
                    ran_at=done_at,
                    since=since_str,
                )
                report.ran.append(name)
                report.outcomes[name] = outcome
                for pattern, hook in list(self._after_task):
                    if fnmatch.fnmatchcase(name, pattern):
                        hook(kb, outcome)
                kb._emit(
                    "maintenance.task.after",
                    name,
                    when=done_at,
                    task=name,
                    dry_run=dry_run,
                    duration_ms=elapsed_ms,
                    since=since_str,
                )
            except Exception as exc:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                err_at = kb.now()
                outcome = TaskOutcome(
                    name=name,
                    status="error",
                    error=f"{type(exc).__name__}: {exc}",
                    duration_ms=elapsed_ms,
                    ran_at=err_at,
                    since=since_str,
                )
                report.errors[name] = outcome.error or str(exc)
                report.outcomes[name] = outcome
                for pattern, hook in list(self._on_error):
                    if fnmatch.fnmatchcase(name, pattern):
                        hook(kb, entry.spec, exc)
                kb._emit(
                    "maintenance.task.error",
                    name,
                    when=err_at,
                    immediate=True,
                    task=name,
                    dry_run=dry_run,
                    error_type=type(exc).__name__,
                    error=str(exc),
                    duration_ms=elapsed_ms,
                )
                if stop_on_error:
                    raise

        if not dry_run:
            kb._write_audit(
                stage="maintenance",
                target_id=None,
                tier_used="deterministic",
                model=None,
                verdict="ok" if report.ok else "partial_error",
                reason=f"ran={len(report.ran)} skipped={len(report.skipped)} errors={len(report.errors)}",
                confidence=1.0,
                meta={
                    "only_due": only_due,
                    "ran": report.ran,
                    "skipped": report.skipped,
                    "errors": report.errors,
                },
                when=kb.now(),
            )
        for hook in list(self._after_run):
            hook(kb, report)
        kb._emit(
            "maintenance.after_run",
            None,
            when=kb.now(),
            dry_run=dry_run,
            only_due=only_due,
            ran=list(report.ran),
            skipped=list(report.skipped),
            errors=dict(report.errors),
        )
        return report


__all__ = [
    "Maintenance",
    "MaintenanceReport",
    "TaskOutcome",
    "TaskSpec",
    "cron_due",
    "parse_cron",
    "parse_interval",
]
