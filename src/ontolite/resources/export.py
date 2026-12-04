"""Unified `kb.export` resource for Wiki/Markdown, Visual Graphs, Snapshots, and Backups."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..export_md import export_markdown as _export_markdown
from ..models import ValidationError
from ..viz import export_graph_html, render_dot, render_graph_html, render_mermaid


class _ExportResource:
    """Unified read-only projection and backup surface attached at `kb.export`."""

    def __init__(self, kb: Any) -> None:
        self._kb = kb

    def wiki(
        self,
        dest_dir: str | os.PathLike[str],
        *,
        body_prop: str | None = None,
        types: list[str] | None = None,
        clean: bool = True,
        layout: str = "flat",
    ) -> dict[str, Any]:
        """Export a strictly one-way Obsidian-compatible Markdown wiki or 3-layer Brain workspace into `dest_dir`."""
        return _export_markdown(
            self._kb,
            dest_dir,
            body_prop=body_prop,
            types=types,
            clean=clean,
            layout=layout,
        )

    markdown = wiki

    def html(
        self,
        dest: str | os.PathLike[str] | None = None,
        *,
        center_id: str | None = None,
        depth: int = 2,
        type_name: str | None = None,
        limit: int = 80,
        title: str | None = None,
    ) -> str:
        """Render or write a standalone offline interactive HTML graph viewer."""
        if dest is not None:
            return export_graph_html(
                self._kb,
                dest,
                center_id=center_id,
                depth=depth,
                type_name=type_name,
                limit=limit,
                title=title,
            )
        return render_graph_html(
            self._kb,
            center_id=center_id,
            depth=depth,
            type_name=type_name,
            limit=limit,
            title=title,
        )

    def mermaid(
        self,
        *,
        center_id: str | None = None,
        depth: int = 2,
        type_name: str | None = None,
        limit: int = 80,
        direction: str = "LR",
    ) -> str:
        """Render the graph or a centered subgraph as a Mermaid flowchart string."""
        return render_mermaid(
            self._kb,
            center_id=center_id,
            depth=depth,
            type_name=type_name,
            limit=limit,
            direction=direction,
        )

    def dot(
        self,
        *,
        center_id: str | None = None,
        depth: int = 2,
        type_name: str | None = None,
        limit: int = 80,
    ) -> str:
        """Render the graph or a centered subgraph as a Graphviz DOT digraph string."""
        return render_dot(
            self._kb,
            center_id=center_id,
            depth=depth,
            type_name=type_name,
            limit=limit,
        )

    def graph(
        self,
        dest: str | os.PathLike[str],
        *,
        format: str = "html",
        center_id: str | None = None,
        depth: int = 2,
        type_name: str | None = None,
        limit: int = 80,
        title: str | None = None,
        direction: str = "LR",
    ) -> str:
        """Export the graph to `dest` in `'html'`, `'mermaid'`, or `'dot'` format."""
        fmt = str(format or "html").strip().lower()
        if fmt == "html":
            return self.html(
                dest,
                center_id=center_id,
                depth=depth,
                type_name=type_name,
                limit=limit,
                title=title,
            )
        if fmt == "mermaid":
            text = self.mermaid(
                center_id=center_id,
                depth=depth,
                type_name=type_name,
                limit=limit,
                direction=direction,
            )
        elif fmt == "dot":
            text = self.dot(
                center_id=center_id,
                depth=depth,
                type_name=type_name,
                limit=limit,
            )
        else:
            raise ValidationError(
                f"unsupported graph export format {format!r}; expected 'html', 'mermaid', or 'dot'",
                code="invalid_format",
                field="format",
            )
        out_path = Path(dest)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        return str(out_path)

    def snapshot(self, *, include_audit: bool = False) -> dict[str, Any]:
        """Export a canonical backend-independent logical snapshot (`format_version: 1`)."""
        return self._kb.export_snapshot(include_audit=include_audit)

    def backup(self, path: str | os.PathLike[str]) -> str:
        """Write a consistent SQLite backup file at `path`."""
        return self._kb.backup(path)


__all__ = ["_ExportResource"]
