"""Unified 4-level tier ladder, per-stage policy resolution, and explicit YAML/TOML/JSON config loading."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._config import load_config_file, resolve_kb_config
from .models import ValidationError, reject_unknown
from .protocols import TIER_ORDER
from .stages import stages

CAP_POLICIES = frozenset({"raise", "downgrade", "cap"})

# Single source of truth: live mode -> tier cost mapping synchronized with `StageRegistry`.
STAGE_MODES: dict[str, dict[str, int]] = stages.stage_modes

_CONFIG_KEYS = frozenset(
    {
        "level",
        "max_tier",
        "cap_policy",
        "extraction",
        "resolver",
        "contradiction",
        "query_planner",
        "seeds",
        "traversal",
        "reranker",
        "answerability",
    }
)

# Fallback order when capping a stage down to a lower tier ceiling.
_CAP_FALLBACKS: dict[str, list[tuple[str, int]]] = {
    "extraction": [("rules", 1), ("regex", 0)],
    "resolver": [("embedding", 2), ("fuzzy", 1), ("default", 1), ("exact", 0)],
    "contradiction": [("supersede", 1), ("warn", 0)],
    "query_planner": [("synonyms", 1), ("none", 0)],
    "seeds": [("synonyms", 1), ("bm25", 0)],
    "traversal": [("ppr", 1), ("bfs", 0)],
    "reranker": [("embedding", 2), ("lexical", 0)],
    "answerability": [("lexical", 0)],
}


def normalize_stage_mode(stage: str, value: Any) -> Any:
    """Validate a string stage mode or pass through a custom Protocol object."""
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    mode = value.strip()
    if stage == "seeds" and mode == "fts":
        mode = "bm25"
    allowed = STAGE_MODES[stage]
    if mode not in allowed:
        raise ValidationError(
            f"unknown {stage} tier {value!r}; expected one of {sorted(allowed)}",
            code="invalid_tier",
            field=stage,
        )
    return mode


def _mode_cost(stage: str, value: Any) -> int:
    if not isinstance(value, str):
        return 0
    return STAGE_MODES[stage][value]


def _cap_mode(stage: str, value: Any, ceiling: int, *, has_embedder: bool) -> Any:
    if not isinstance(value, str):
        return value
    if _mode_cost(stage, value) <= ceiling:
        return value
    for candidate, cost in _CAP_FALLBACKS[stage]:
        if cost <= ceiling:
            if candidate in {"embedding", "embeddings"} and not has_embedder:
                continue
            return candidate
    return _CAP_FALLBACKS[stage][-1][0]


@dataclass
class TierConfig:
    """Resolved tier configuration across all 8 pipeline stages."""

    level: str
    max_tier: str | None
    effective: str
    cap_policy: str
    extraction: Any
    resolver: Any
    contradiction: Any
    query_planner: Any
    seeds: Any
    traversal: Any
    reranker: Any
    answerability: Any

    @classmethod
    def resolve(
        cls,
        *,
        level: str = "balanced",
        max_tier: str | None = None,
        cap_policy: str = "raise",
        llm: Any = None,
        embedder: Any = None,
        extractor: Any = None,
        extraction: Any = None,
        resolver: Any = None,
        contradiction: Any = None,
        query_planner: Any = None,
        seeds: Any = None,
        traversal: Any = None,
        reranker: Any = None,
        answerability: Any = None,
    ) -> TierConfig:
        if level not in TIER_ORDER:
            raise ValidationError(f"unknown level {level!r}", code="invalid_tier", field="level")
        if max_tier is not None and max_tier not in TIER_ORDER:
            raise ValidationError(f"unknown max_tier {max_tier!r}", code="invalid_tier", field="max_tier")
        if cap_policy not in CAP_POLICIES:
            raise ValidationError(
                f"unknown cap_policy {cap_policy!r}; expected 'raise' or 'downgrade'",
                code="invalid_tier",
                field="cap_policy",
            )
        ceiling = TIER_ORDER[max_tier] if max_tier is not None else None
        effective = (
            max_tier
            if max_tier is not None and TIER_ORDER[max_tier] < TIER_ORDER[level]
            else level
        )
        has_llm = llm is not None
        has_embedder = embedder is not None

        # Derive defaults for the effective macro level.
        defaults = _preset_defaults(
            effective,
            level=level,
            max_tier=max_tier,
            has_llm=has_llm,
            has_embedder=has_embedder,
            has_extractor=extractor is not None,
        )

        explicit_inputs = {
            "extraction": extraction,
            "resolver": resolver,
            "contradiction": contradiction,
            "query_planner": query_planner,
            "seeds": seeds,
            "traversal": traversal,
            "reranker": reranker,
            "answerability": answerability,
        }
        resolved: dict[str, Any] = {}
        for stage, raw_value in explicit_inputs.items():
            if raw_value is None:
                chosen = defaults[stage]
                if ceiling is not None:
                    chosen = _cap_mode(stage, chosen, ceiling, has_embedder=has_embedder)
                resolved[stage] = chosen
                continue
            normalized = normalize_stage_mode(stage, raw_value)
            if ceiling is not None and _mode_cost(stage, normalized) > ceiling:
                if cap_policy == "raise":
                    raise ValidationError(
                        f"max_tier={max_tier!r} forbids {stage}={normalized!r}",
                        code="tier_capped",
                        field=stage,
                    )
                normalized = _cap_mode(stage, normalized, ceiling, has_embedder=has_embedder)
            resolved[stage] = normalized

        return cls(
            level=level,
            max_tier=max_tier,
            effective=effective,
            cap_policy=cap_policy,
            **resolved,
        )

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        profile: str | None = None,
        *,
        llm: Any = None,
        embedder: Any = None,
        extractor: Any = None,
    ) -> TierConfig:
        """Build a `TierConfig` from an explicit dict, optionally merging `profiles[profile]`."""
        if not isinstance(data, dict):
            raise ValidationError("tier config must be an object", code="invalid_config", field="config")
        profiles = data.get("profiles")
        if profiles is not None and not isinstance(profiles, dict):
            raise ValidationError("profiles must be an object", code="invalid_config", field="profiles")
        base = {k: v for k, v in data.items() if k != "profiles"}
        reject_unknown(base, set(_CONFIG_KEYS), where="tier config")
        merged = dict(base)
        if profile is not None:
            if not isinstance(profiles, dict) or profile not in profiles:
                raise ValidationError(
                    f"unknown tier config profile {profile!r}",
                    code="unknown_profile",
                    field="profile",
                )
            selected = profiles[profile]
            if not isinstance(selected, dict):
                raise ValidationError(
                    f"profile {profile!r} must be an object",
                    code="invalid_config",
                    field="profile",
                )
            reject_unknown(selected, set(_CONFIG_KEYS), where=f"profile {profile!r}")
            merged.update(selected)
        return cls.resolve(
            llm=llm,
            embedder=embedder,
            extractor=extractor,
            **merged,
        )

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        profile: str | None = None,
        *,
        llm: Any = None,
        embedder: Any = None,
        extractor: Any = None,
    ) -> TierConfig:
        """Explicitly load a YAML (`.yaml`/`.yml`), TOML (`.toml`), or JSON (`.json`) `TierConfig` file."""
        data = load_config_file(path)
        if any(k in data for k in ("tiers", "store", "path", "namespace", "schema_mode", "vector_cache", "survivorship")):
            _, tier_dict = resolve_kb_config(data, profile=profile)
            return cls.resolve(llm=llm, embedder=embedder, extractor=extractor, **tier_dict)
        return cls.from_dict(data, profile=profile, llm=llm, embedder=embedder, extractor=extractor)

    def resolve_override(
        self,
        stage: str,
        override: Any,
        *,
        has_llm: bool,
        has_embedder: bool,
    ) -> Any:
        """Resolve an optional per-call stage override against `max_tier` and `cap_policy`."""
        base = getattr(self, stage)
        if override is None:
            return base
        normalized = normalize_stage_mode(stage, override)
        if self.max_tier is not None:
            ceiling = TIER_ORDER[self.max_tier]
            if _mode_cost(stage, normalized) > ceiling:
                if self.cap_policy == "raise":
                    raise ValidationError(
                        f"max_tier={self.max_tier!r} forbids {stage}={normalized!r}",
                        code="tier_capped",
                        field=stage,
                    )
                normalized = _cap_mode(stage, normalized, ceiling, has_embedder=has_embedder)
        return normalized

    def as_dict(self) -> dict[str, str]:
        def _label(value: Any) -> str:
            return value if isinstance(value, str) else "custom"

        return {
            "level": self.level,
            "effective": self.effective,
            "extraction": _label(self.extraction),
            "resolver": _label(self.resolver),
            "contradiction": _label(self.contradiction),
            "query_planner": _label(self.query_planner),
            "seeds": _label(self.seeds),
            "traversal": _label(self.traversal),
            "reranker": _label(self.reranker),
            "answerability": _label(self.answerability),
        }


def _preset_defaults(
    effective: str,
    *,
    level: str,
    max_tier: str | None,
    has_llm: bool,
    has_embedder: bool,
    has_extractor: bool,
) -> dict[str, str]:
    if effective == "light":
        return {
            "extraction": "extractor" if has_extractor else "regex",
            "resolver": "exact",
            "contradiction": "warn",
            "query_planner": "none",
            "seeds": "bm25",
            "traversal": "bfs",
            "reranker": "lexical",
            "answerability": "lexical",
        }
    if effective == "balanced":
        # Passing llm= at default balanced (with no restricting max_tier) opts extraction into llm.
        can_llm_extract = has_llm and max_tier is None
        return {
            "extraction": "extractor" if has_extractor else ("llm" if can_llm_extract else "regex"),
            "resolver": "default",
            "contradiction": "warn",
            "query_planner": "synonyms",
            "seeds": "synonyms",
            "traversal": "bfs",
            "reranker": "lexical",
            "answerability": "lexical",
        }
    if effective == "semantic":
        return {
            "extraction": "extractor" if has_extractor else "rules",
            "resolver": "embedding" if has_embedder else "fuzzy",
            "contradiction": "supersede",
            "query_planner": "synonyms",
            "seeds": "embeddings" if has_embedder else "synonyms",
            "traversal": "ppr",
            "reranker": "embedding" if has_embedder else "lexical",
            "answerability": "lexical",
        }
    # effective == "max"
    return {
        "extraction": "extractor" if has_extractor else ("llm" if has_llm else "rules"),
        "resolver": "llm" if has_llm else ("embedding" if has_embedder else "fuzzy"),
        "contradiction": "llm" if has_llm else "supersede",
        "query_planner": "llm_plan" if has_llm else "synonyms",
        "seeds": "embeddings" if has_embedder else "synonyms",
        "traversal": "ppr",
        "reranker": "llm" if has_llm else ("embedding" if has_embedder else "lexical"),
        "answerability": "llm" if has_llm else "lexical",
    }


__all__ = [
    "TIER_ORDER",
    "CAP_POLICIES",
    "STAGE_MODES",
    "TierConfig",
    "normalize_stage_mode",
]
