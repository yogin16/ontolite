"""Domain-agnostic loader for declarative YAML/JSON starter presets and MCP client configs."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from .._config import _parse_yaml_stdlib, load_config_file
from ..models import ValidationError

_PRESET_DIR = Path(__file__).resolve().parent


def _bundled_preset_paths() -> dict[str, Path]:
    paths: dict[str, Path] = {}
    if _PRESET_DIR.is_dir():
        for entry in sorted(_PRESET_DIR.iterdir()):
            if entry.is_file() and entry.suffix.lower() in {".yaml", ".yml", ".json"}:
                paths[entry.stem] = entry
    return paths


def list_presets() -> list[dict[str, str]]:
    """Return metadata (`name`, `description`, `path`) for all bundled declarative presets."""
    out: list[dict[str, str]] = []
    for name, path in _bundled_preset_paths().items():
        data = load_preset(path)
        out.append(
            {
                "name": str(data.get("name") or name),
                "description": str(data.get("description") or ""),
                "path": str(path),
            }
        )
    return out


def load_preset(name_or_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Load a bundled preset by name (e.g. `'coding-agent'`) or an explicit `.yaml`/`.yml`/`.json` file path."""
    raw = str(name_or_path).strip()
    if not raw:
        raise ValidationError("preset name or path cannot be empty", code="invalid_preset", field="preset")
    candidate = Path(raw)
    if candidate.is_file():
        data = load_config_file(candidate)
    else:
        bundled = _bundled_preset_paths()
        if raw in bundled:
            path = bundled[raw]
            text = path.read_text(encoding="utf-8")
            parsed = json.loads(text) if path.suffix.lower() == ".json" else _parse_yaml_stdlib(text)
            if not isinstance(parsed, dict):
                raise ValidationError(f"preset {raw!r} must be a mapping", code="invalid_preset", field="preset")
            data = parsed
        else:
            available = sorted(bundled)
            raise ValidationError(
                f"unknown preset {raw!r}; expected a file path or one of {available}",
                code="unknown_preset",
                field="preset",
            )
    if not isinstance(data, dict):
        raise ValidationError("preset root must be a mapping", code="invalid_preset", field="preset")
    return data


def apply_preset(kb: Any, name_or_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Apply a declarative preset's schema and typed views to `kb` idempotently."""
    preset = load_preset(name_or_path)
    preset_name = str(preset.get("name") or Path(str(name_or_path)).stem)
    schema_block = preset.get("schema") or {}
    if not isinstance(schema_block, dict):
        raise ValidationError("preset schema must be a mapping", code="invalid_preset", field="schema")
    raw_entities = list(schema_block.get("entities") or [])
    norm_entities: list[dict[str, Any]] = []
    for item in raw_entities:
        if isinstance(item, dict):
            entry = dict(item)
            if "name" not in entry and "type" in entry:
                entry["name"] = entry.pop("type")
            norm_entities.append(entry)
    patch_summary = kb.schema.patch(
        entities=norm_entities,
        relations=list(schema_block.get("relations") or []),
        interfaces=list(schema_block.get("interfaces") or []),
    )
    created_views: list[str] = []
    for type_name in preset.get("views") or []:
        created_views.append(kb.schema.create_view(str(type_name)))
    kb.meta.set("preset", preset_name)
    return {
        "preset": preset_name,
        "description": str(preset.get("description") or ""),
        "schema": patch_summary,
        "views": created_views,
        "config": dict(preset.get("config") or {}),
    }


def render_starter_config(
    db_path: str | os.PathLike[str],
    *,
    preset: dict[str, Any] | None = None,
) -> str:
    """Render a clean starter `ontolite.yaml` configuration string for `db_path`."""
    cfg = dict((preset or {}).get("config") or {})
    level = str(cfg.get("level") or "balanced")
    max_tier = str(cfg.get("max_tier") or level)
    contradiction = str(cfg.get("contradiction") or "supersede")
    schema_mode = str(cfg.get("schema_mode") or "warn")
    return (
        f"path: {str(db_path)}\n"
        f"namespace: default\n"
        f"schema_mode: {schema_mode}\n"
        f"level: {level}\n"
        f"max_tier: {max_tier}\n"
        f"contradiction: {contradiction}\n"
        f"profiles:\n"
        f"  ci:\n"
        f"    level: light\n"
        f"    max_tier: light\n"
        f"  agent:\n"
        f"    level: {level}\n"
        f"    max_tier: {max_tier}\n"
        f"    contradiction: {contradiction}\n"
        f"  semantic:\n"
        f"    level: semantic\n"
        f"    vector_cache: true\n"
    )


def render_mcp_config(
    db_path: str | os.PathLike[str],
    *,
    client: str = "cursor",
    server_name: str = "ontolite",
    toolset: str = "agent",
    actor: str | None = None,
    read_only: bool = False,
    no_certify: bool = True,
    no_delete: bool = True,
    config_path: str | os.PathLike[str] | None = None,
    profile: str | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Build a ready-to-paste MCP client configuration payload for Cursor, Claude Code, or Codex."""
    norm_client = client.strip().lower()
    if norm_client not in {"cursor", "claude", "codex"}:
        raise ValidationError(
            f"unknown MCP client {client!r}; expected one of ['claude', 'codex', 'cursor']",
            code="invalid_client",
            field="mcp",
        )
    resolved_db = str(Path(db_path).expanduser().resolve())
    args = ["-m", "ontolite", "mcp", "--db", resolved_db, "--toolset", toolset]
    if config_path:
        args.extend(["--config", str(Path(config_path).expanduser().resolve())])
        if profile:
            args.extend(["--profile", profile])
    if actor:
        args.extend(["--actor", actor])
    if read_only:
        args.append("--read-only")
    if no_certify:
        args.append("--no-certify")
    if no_delete:
        args.append("--no-delete")
    command = python_executable or sys.executable or "python3"
    if norm_client == "codex":
        quoted_args = ", ".join(json.dumps(item) for item in args)
        return {
            "client": "codex",
            "target_file": "~/.codex/config.toml",
            "toml": (
                f"[mcp_servers.{server_name}]\n"
                f"command = {json.dumps(command)}\n"
                f"args = [{quoted_args}]\n"
            ),
        }
    target = ".cursor/mcp.json" if norm_client == "cursor" else ".mcp.json"
    return {
        "client": norm_client,
        "target_file": target,
        "json": {
            "mcpServers": {
                server_name: {
                    "command": command,
                    "args": args,
                }
            }
        },
    }


__all__ = [
    "list_presets",
    "load_preset",
    "apply_preset",
    "render_starter_config",
    "render_mcp_config",
]
