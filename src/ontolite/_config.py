"""Pure-stdlib multi-format config loader (YAML, TOML, JSON) with profile merging and env interpolation."""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from .models import ValidationError, reject_unknown

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")

_KB_CONFIG_KEYS = frozenset(
    {
        "store",
        "path",
        "namespace",
        "schema_mode",
        "vector_cache",
        "survivorship",
        "tiers",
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

_TIER_KEYS = frozenset(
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


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _split_flow(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            continue
        if not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val or val in {"null", "Null", "NULL", "~"}:
        return None
    if val in {"true", "True", "TRUE"}:
        return True
    if val in {"false", "False", "FALSE"}:
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except json.JSONDecodeError:
                return val[1:-1]
        return val[1:-1].replace("''", "'")
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(item) for item in _split_flow(inner)]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for item in _split_flow(inner):
            if ":" not in item:
                raise ValidationError(f"invalid YAML inline mapping entry {item!r}", code="invalid_config", field="config")
            k, v = item.split(":", 1)
            out[str(_parse_yaml_scalar(k))] = _parse_yaml_scalar(v)
        return out
    if re.fullmatch(r"[+-]?[0-9]+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", val):
        return float(val)
    return val


def _parse_yaml_stdlib(raw: str) -> Any:
    """Pure-stdlib YAML subset parser covering mappings, sequences, flow collections, scalars, and comments."""
    lines: list[tuple[int, str]] = []
    for lineno, raw_line in enumerate(raw.splitlines(), start=1):
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        if cleaned.strip() in {"---", "..."}:
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        if "\t" in cleaned[:indent]:
            raise ValidationError(
                f"YAML indentation cannot use tabs (line {lineno})",
                code="invalid_config",
                field="config",
            )
        lines.append((indent, cleaned.lstrip(" ")))

    if not lines:
        return {}

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        indent, text = lines[idx]
        if text.startswith("- ") or text == "-":
            items: list[Any] = []
            while idx < len(lines):
                cur_indent, cur_text = lines[idx]
                if cur_indent < min_indent or cur_indent != indent:
                    break
                if not (cur_text.startswith("- ") or cur_text == "-"):
                    break
                rest = cur_text[1:].strip()
                idx += 1
                if not rest:
                    if idx < len(lines) and lines[idx][0] > cur_indent:
                        child, idx = parse_block(idx, lines[idx][0])
                        items.append(child)
                    else:
                        items.append(None)
                elif ":" in rest and not rest.startswith(("'", '"', "[", "{")):
                    # Inline mapping start inside a sequence item: `- key: val`
                    key_raw, val_raw = rest.split(":", 1)
                    entry: dict[str, Any] = {str(_parse_yaml_scalar(key_raw)): _parse_yaml_scalar(val_raw)}
                    while idx < len(lines) and lines[idx][0] > cur_indent:
                        sub_indent = lines[idx][0]
                        sub_map, idx = parse_block(idx, sub_indent)
                        if isinstance(sub_map, dict):
                            entry.update(sub_map)
                    items.append(entry)
                else:
                    items.append(_parse_yaml_scalar(rest))
            return items, idx

        mapping: dict[str, Any] = {}
        while idx < len(lines):
            cur_indent, cur_text = lines[idx]
            if cur_indent < min_indent or cur_indent != indent:
                break
            if cur_text.startswith("- "):
                break
            if ":" not in cur_text:
                raise ValidationError(
                    f"invalid YAML line {cur_text!r}: expected 'key: value'",
                    code="invalid_config",
                    field="config",
                )
            key_raw, val_raw = cur_text.split(":", 1)
            key = str(_parse_yaml_scalar(key_raw))
            val_str = val_raw.strip()
            idx += 1
            if val_str:
                mapping[key] = _parse_yaml_scalar(val_str)
            elif idx < len(lines) and lines[idx][0] > cur_indent:
                child, idx = parse_block(idx, lines[idx][0])
                mapping[key] = child
            else:
                mapping[key] = None
        return mapping, idx

    parsed, _ = parse_block(0, lines[0][0])
    return parsed


def _parse_yaml(raw: str, path: str | Path) -> dict[str, Any]:
    try:
        yaml_mod = importlib.import_module("yaml")
        loader = getattr(yaml_mod, "safe_load", None)
        if callable(loader):
            data = loader(raw)
            if data is None:
                return {}
            if not isinstance(data, dict):
                raise ValidationError(f"config {path} must be a YAML mapping", code="invalid_config", field="config")
            return data
    except ModuleNotFoundError:
        pass
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(f"invalid YAML in config {path}: {exc}", code="invalid_config", field="config") from exc

    data = _parse_yaml_stdlib(raw)
    if not isinstance(data, dict):
        raise ValidationError(f"config {path} must be a YAML mapping", code="invalid_config", field="config")
    return data


def _parse_toml(raw: str, path: str | Path) -> dict[str, Any]:
    mod = None
    if sys.version_info >= (3, 11):
        mod = importlib.import_module("tomllib")
    else:
        try:
            mod = importlib.import_module("tomli")
        except ModuleNotFoundError as exc:
            raise ValidationError(
                f"loading TOML config {path} on Python < 3.11 requires installing 'tomli' or using YAML/JSON",
                code="invalid_config",
                field="config",
            ) from exc
    try:
        data = mod.loads(raw)
    except Exception as exc:
        raise ValidationError(f"invalid TOML in config {path}: {exc}", code="invalid_config", field="config") from exc
    if not isinstance(data, dict):
        raise ValidationError(f"config {path} must be a TOML table", code="invalid_config", field="config")
    return data


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            var = match.group(1)
            default = match.group(2)
            env_val = os.environ.get(var)
            if env_val is not None:
                return env_val
            if default is not None:
                return default
            raise ValidationError(
                f"environment variable {var!r} referenced in config is not set",
                code="missing_env",
                field="config",
            )

        return _ENV_PATTERN.sub(_replace, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    return value


def load_config_file(path: str | Path, *, expand_env: bool = True) -> dict[str, Any]:
    """Load an explicit JSON, YAML (`.yaml`/`.yml`), or TOML (`.toml`) config file."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(
            f"could not read config {path}: {exc}",
            code="invalid_config",
            field="config",
        ) from exc
    suffix = target.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        data = _parse_yaml(raw, path)
    elif suffix == ".toml":
        data = _parse_toml(raw, path)
    elif suffix == ".json" or not suffix:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationError(
                f"invalid JSON in config {path}: {exc}",
                code="invalid_config",
                field="config",
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationError(f"config {path} must be a JSON object", code="invalid_config", field="config")
        data = parsed
    else:
        raise ValidationError(
            f"unsupported config extension {suffix!r}; expected .yaml, .yml, .toml, or .json",
            code="invalid_config",
            field="config",
        )
    return _expand_env(data) if expand_env else data


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def resolve_kb_config(data: dict[str, Any], profile: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split a full KB config dict (with optional `profiles`) into `(kb_options, tier_dict)`."""
    if not isinstance(data, dict):
        raise ValidationError("config must be a mapping", code="invalid_config", field="config")
    profiles = data.get("profiles")
    if profiles is not None and not isinstance(profiles, dict):
        raise ValidationError("profiles must be a mapping", code="invalid_config", field="profiles")
    base = {k: v for k, v in data.items() if k != "profiles"}
    reject_unknown(base, set(_KB_CONFIG_KEYS), where="ontolite config")
    merged = dict(base)
    if profile is not None:
        if not isinstance(profiles, dict) or profile not in profiles:
            raise ValidationError(
                f"unknown config profile {profile!r}",
                code="unknown_profile",
                field="profile",
            )
        selected = profiles[profile]
        if not isinstance(selected, dict):
            raise ValidationError(
                f"profile {profile!r} must be a mapping",
                code="invalid_config",
                field="profile",
            )
        reject_unknown(selected, set(_KB_CONFIG_KEYS), where=f"profile {profile!r}")
        merged = _deep_merge(merged, selected)

    tier_dict: dict[str, Any] = {}
    nested_tiers = merged.get("tiers")
    if nested_tiers is not None:
        if not isinstance(nested_tiers, dict):
            raise ValidationError("tiers must be a mapping", code="invalid_config", field="tiers")
        reject_unknown(nested_tiers, set(_TIER_KEYS), where="tiers")
        tier_dict.update(nested_tiers)
    for key in _TIER_KEYS:
        if key in merged:
            tier_dict[key] = merged[key]

    kb_opts: dict[str, Any] = {}
    store_cfg = merged.get("store")
    if store_cfg is not None:
        if isinstance(store_cfg, str):
            kb_opts["path"] = store_cfg
        elif isinstance(store_cfg, dict):
            backend = str(store_cfg.get("backend") or "sqlite").strip().lower()
            if backend != "sqlite":
                raise ValidationError(
                    f"unsupported built-in store backend {backend!r}; pass a custom Store instance via store=",
                    code="invalid_store",
                    field="store",
                )
            kb_opts["path"] = store_cfg.get("path", ":memory:")
        else:
            raise ValidationError("store must be a path string or mapping", code="invalid_store", field="store")
    elif "path" in merged and merged["path"] is not None:
        kb_opts["path"] = merged["path"]

    for key in ("namespace", "schema_mode", "vector_cache", "survivorship"):
        if key in merged and merged[key] is not None:
            kb_opts[key] = merged[key]

    return kb_opts, tier_dict


__all__ = ["load_config_file", "resolve_kb_config"]
