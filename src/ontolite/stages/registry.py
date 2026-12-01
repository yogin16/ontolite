"""Single-source-of-truth registry and factory for all 8 pluggable pipeline stages."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from ..models import ValidationError
from ..protocols import (
    TIER_ORDER,
    AnswerabilityChecker,
    ContradictionResolver,
    Extractor,
    QueryPlanner,
    Reranker,
    Resolver,
    Seeder,
    TierLevel,
    Traverser,
)

STAGE_PROTOCOLS: dict[str, tuple[type, str]] = {
    "extraction": (Extractor, "extract"),
    "resolver": (Resolver, "resolve"),
    "contradiction": (ContradictionResolver, "evaluate"),
    "query_planner": (QueryPlanner, "plan"),
    "seeds": (Seeder, "seed"),
    "traversal": (Traverser, "walk"),
    "reranker": (Reranker, "rerank"),
    "answerability": (AnswerabilityChecker, "check"),
}


@dataclass(frozen=True)
class StageSpec:
    """Registration metadata for one stage mode."""

    stage: str
    mode: str
    tier: TierLevel
    requires: tuple[str, ...] = ()
    cls: type | None = None
    factory: Callable[..., Any] | None = None


class StageRegistry:
    """Registers and builds built-in or custom stages while keeping `STAGE_MODES` in sync."""

    def __init__(self) -> None:
        self._entries: dict[str, dict[str, StageSpec]] = {stage: {} for stage in STAGE_PROTOCOLS}
        self._stage_modes: dict[str, dict[str, int]] = {stage: {} for stage in STAGE_PROTOCOLS}
        self._custom_adapters: dict[str, Callable[[Any], Any]] = {}

    @property
    def stage_modes(self) -> dict[str, dict[str, int]]:
        """Live `stage -> {mode: tier_cost}` map shared with `ontolite.tiers.STAGE_MODES`."""
        return self._stage_modes

    def register_custom_adapter(self, stage: str, adapter: Callable[[Any], Any]) -> None:
        if stage not in STAGE_PROTOCOLS:
            raise ValidationError(f"unknown stage {stage!r}", code="invalid_tier", field="stage")
        self._custom_adapters[stage] = adapter

    def register(
        self,
        stage: str,
        mode: str,
        *,
        tier: TierLevel,
        requires: Sequence[str] = (),
        factory: Callable[..., Any] | None = None,
    ) -> Any:
        """Register a stage implementation class (as a decorator) or explicit factory callable."""
        if stage not in STAGE_PROTOCOLS:
            raise ValidationError(f"unknown stage {stage!r}", code="invalid_tier", field="stage")
        if tier not in TIER_ORDER:
            raise ValidationError(f"unknown tier {tier!r}", code="invalid_tier", field="tier")
        reqs = tuple(requires)

        def _store(target: Any, *, is_factory: bool) -> Any:
            self._entries[stage][mode] = StageSpec(
                stage=stage,
                mode=mode,
                tier=tier,
                requires=reqs,
                cls=None if is_factory else target,
                factory=target if is_factory else None,
            )
            self._stage_modes[stage][mode] = TIER_ORDER[tier]
            return target

        if factory is not None:
            return _store(factory, is_factory=True)

        def _decorator(cls_or_fn: Any) -> Any:
            return _store(cls_or_fn, is_factory=not isinstance(cls_or_fn, type))

        return _decorator

    def modes(self, stage: str) -> dict[str, TierLevel]:
        """Return `{mode: tier_level}` for all registered modes of `stage`."""
        if stage not in self._entries:
            raise ValidationError(f"unknown stage {stage!r}", code="invalid_tier", field="stage")
        return {mode: spec.tier for mode, spec in self._entries[stage].items()}

    def spec(self, stage: str, mode: str) -> StageSpec | None:
        if stage not in self._entries:
            return None
        return self._entries[stage].get(mode)

    def build(
        self,
        stage: str,
        mode_or_obj: Any,
        *,
        llm: Any = None,
        embedder: Any = None,
        **extra: Any,
    ) -> Any:
        """Build a registered stage mode or validate and pass through a custom stage object."""
        if stage not in STAGE_PROTOCOLS:
            raise ValidationError(f"unknown stage {stage!r}", code="invalid_tier", field="stage")
        proto, method_name = STAGE_PROTOCOLS[stage]
        if not isinstance(mode_or_obj, str):
            if isinstance(mode_or_obj, proto) or callable(getattr(mode_or_obj, method_name, None)):
                adapter = self._custom_adapters.get(stage)
                return adapter(mode_or_obj) if adapter is not None else mode_or_obj
            raise ValidationError(
                f"custom {stage} must implement {method_name}()",
                code="invalid_tier",
                field=stage,
            )

        mode = mode_or_obj.strip()
        if stage == "seeds" and mode == "fts":
            mode = "bm25"
        spec = self._entries[stage].get(mode)
        if spec is None:
            raise ValidationError(f"unknown {stage} tier {mode_or_obj!r}", code="invalid_tier", field=stage)

        available: dict[str, Any] = {"llm": llm, "embedder": embedder, **extra}
        for req in spec.requires:
            if available.get(req) is None:
                article = "an" if req[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
                raise ValidationError(
                    f"{stage}={mode!r} needs {article} {req}",
                    code=f"missing_{req}",
                    field=stage,
                )

        if spec.factory is not None:
            return spec.factory(**available)

        assert spec.cls is not None
        sig = inspect.signature(spec.cls)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw:
            return spec.cls(**available)
        init_kwargs = {k: v for k, v in available.items() if k in sig.parameters}
        return spec.cls(**init_kwargs)


stages = StageRegistry()

__all__ = [
    "STAGE_PROTOCOLS",
    "StageSpec",
    "StageRegistry",
    "stages",
]
