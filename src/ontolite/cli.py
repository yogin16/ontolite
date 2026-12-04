"""Command line for the same calls the library exposes, plus agent init/ingest/review/MCP."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import ontolite
from ontolite.console import serve as serve_console
from ontolite.models import OntoliteError, ValidationError, plain
from ontolite.viz import export_graph_html, extract_graph, render_dot, render_mermaid
from ontolite.presets import (
    apply_preset,
    list_presets,
    load_preset,
    render_mcp_config,
    render_starter_config,
)
from ontolite.tiers import CAP_POLICIES, STAGE_MODES, TIER_ORDER, TierConfig
from ontolite.tools import TOOLSETS, handle, serve

_INGEST_EXTENSIONS = frozenset({".md", ".markdown", ".txt"})
_INGEST_SKIP_DIRS = frozenset({".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"})
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def _add_tier_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--config", default=None)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--level", choices=sorted(TIER_ORDER), default=None)
    parser.add_argument("--max-tier", dest="max_tier", choices=sorted(TIER_ORDER), default=None)
    parser.add_argument("--cap-policy", dest="cap_policy", choices=sorted(CAP_POLICIES), default=None)
    parser.add_argument("--vector-cache", dest="vector_cache", action="store_true")


def _open_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    if args.profile is not None and not args.config:
        raise ValidationError("--profile requires --config", code="invalid_config", field="profile")
    cfg = TierConfig.from_file(args.config, profile=args.profile) if args.config else None
    return {
        "namespace": args.namespace,
        "config": cfg,
        "level": args.level,
        "max_tier": args.max_tier,
        "cap_policy": args.cap_policy,
        "vector_cache": args.vector_cache,
    }


def _collect_ingest_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        target = Path(raw)
        if not target.exists():
            raise ValidationError(f"ingest path does not exist: {raw}", code="not_found", field="paths")
        if target.is_file():
            resolved = target.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(target)
        else:
            for item in sorted(target.rglob("*")):
                if any(part in _INGEST_SKIP_DIRS for part in item.parts):
                    continue
                if item.is_file() and item.suffix.lower() in _INGEST_EXTENSIONS:
                    resolved = item.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        files.append(item)
    return files


def _parse_markdown_doc(text: str) -> tuple[str | None, list[str], str]:
    title: str | None = None
    headings: list[str] = []
    summary_lines: list[str] = []
    in_code = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = _HEADING_RE.match(stripped)
        if m:
            heading_text = m.group(2).strip()
            headings.append(heading_text)
            if title is None and len(m.group(1)) == 1:
                title = heading_text
            continue
        if stripped and not summary_lines and not stripped.startswith(("|", "---", "![")):
            summary_lines.append(stripped)
    summary = " ".join(summary_lines)[:280]
    return title, headings[:20], summary


def _ingest_paths(
    kb: Any,
    paths: list[str],
    *,
    source_prefix: str = "doc",
    extraction: str | None = None,
    resolver: str | None = None,
    contradiction: str | None = None,
    max_chars: int = 8000,
) -> dict[str, Any]:
    files = _collect_ingest_files(paths)
    ingested: list[dict[str, Any]] = []
    total_entities = 0
    total_relations = 0
    for path in files:
        raw_text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw_text:
            continue
        rel_str = str(path)
        source_id = f"{source_prefix}:{rel_str}"
        title, headings, summary = _parse_markdown_doc(raw_text)
        doc_name = title or path.name
        doc_props: dict[str, Any] = {"path": rel_str, "headings": headings}
        if summary:
            doc_props["summary"] = summary
        doc_res = kb.insert.facts(
            {
                "entities": [
                    {
                        "type": "Document",
                        "name": doc_name,
                        "external_ids": {"path": rel_str},
                        "props": doc_props,
                    }
                ]
            },
            source=source_id,
        )
        text_opts: dict[str, Any] = {"source_id": source_id, "replace_source": True}
        if extraction is not None:
            text_opts["extraction"] = extraction
        if resolver is not None:
            text_opts["resolver"] = resolver
        if contradiction is not None:
            text_opts["contradiction"] = contradiction
        snippet = raw_text[:max_chars] if max_chars > 0 else raw_text
        text_res = kb.insert.text(snippet, **text_opts)
        ent_count = len(doc_res.entities) + len(text_res.entities)
        rel_count = len(text_res.relations)
        total_entities += ent_count
        total_relations += rel_count
        ingested.append(
            {
                "path": rel_str,
                "source_id": source_id,
                "document_id": doc_res.entities[0].id if doc_res.entities else None,
                "headings": len(headings),
                "entities": ent_count,
                "relations": rel_count,
            }
        )
    return {
        "files_ingested": len(ingested),
        "total_entities": total_entities,
        "total_relations": total_relations,
        "files": ingested,
    }


def _init(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite init")
    parser.add_argument("db", nargs="?", default=None)
    parser.add_argument("--preset", default=None, help="Bundled preset name or path to a preset YAML/JSON file")
    parser.add_argument("--list-presets", dest="list_presets", action="store_true")
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--write-config", dest="write_config", default=None, help="Write a starter ontolite.yaml file")
    parser.add_argument("--mcp", choices=("cursor", "claude", "codex"), default=None)
    parser.add_argument("--toolset", choices=sorted(TOOLSETS), default="agent")
    parser.add_argument("--actor", default=None)
    parser.add_argument("--read-only", dest="read_only", action="store_true")
    parser.add_argument("--allow-certify", dest="allow_certify", action="store_true")
    parser.add_argument("--allow-delete", dest="allow_delete", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    try:
        if args.list_presets:
            sys.stdout.write(json.dumps({"presets": list_presets()}, indent=2) + "\n")
            return 0
        if not args.db:
            raise ValidationError("db path is required unless --list-presets is set", code="missing_field", field="db")
        db_path = Path(args.db)
        if str(args.db) != ":memory:" and db_path.parent and not db_path.parent.exists():
            db_path.parent.mkdir(parents=True, exist_ok=True)
        preset_data = load_preset(args.preset) if args.preset else None
        preset_cfg = dict((preset_data or {}).get("config") or {})
        open_opts: dict[str, Any] = {"namespace": args.namespace}
        if preset_cfg.get("level"):
            open_opts["level"] = preset_cfg["level"]
        if preset_cfg.get("max_tier"):
            open_opts["max_tier"] = preset_cfg["max_tier"]
        if preset_cfg.get("contradiction"):
            open_opts["contradiction"] = preset_cfg["contradiction"]
        if preset_cfg.get("schema_mode"):
            open_opts["schema_mode"] = preset_cfg["schema_mode"]

        with ontolite.open(args.db, **open_opts) as kb:
            applied = apply_preset(kb, args.preset) if args.preset else None
            views = sorted(kb.db.allowed_views())
        out: dict[str, Any] = {
            "db": str(db_path),
            "namespace": args.namespace,
            "views": views,
        }
        if applied is not None:
            out["preset"] = applied
        config_written: str | None = None
        if args.write_config:
            cfg_path = Path(args.write_config)
            if cfg_path.parent and not cfg_path.parent.exists():
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(render_starter_config(args.db, preset=preset_data), encoding="utf-8")
            config_written = str(cfg_path)
            out["config_file"] = config_written
        if args.mcp:
            out["mcp"] = render_mcp_config(
                args.db,
                client=args.mcp,
                toolset=args.toolset,
                actor=args.actor,
                read_only=args.read_only,
                no_certify=not args.allow_certify,
                no_delete=not args.allow_delete,
                config_path=config_written,
                profile="agent" if config_written else None,
            )
        sys.stdout.write(json.dumps(plain(out), indent=2) + "\n")
        return 0
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1


def main(argv: list[str] | None = None) -> int:
    """Run the `ontolite` CLI and return a POSIX exit code."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "mcp":
        return _mcp(argv[1:])
    if argv and argv[0] == "init":
        return _init(argv[1:])
    if argv and argv[0] == "console":
        return _console(argv[1:])
    if argv and argv[0] == "export":
        return _export_cli(argv[1:])
    if argv and argv[0] == "branch":
        return _branch_cli(argv[1:])
    if argv and argv[0] == "pr":
        return _pr_cli(argv[1:])
    if argv and argv[0] == "wiki":
        return _wiki_cli(argv[1:])
    if argv and argv[0] == "media":
        return _media_cli(argv[1:])
    parser = argparse.ArgumentParser(prog="ontolite")
    parser.add_argument("db")
    _add_tier_args(parser)
    sub = parser.add_subparsers(dest="group", required=True)

    insert = sub.add_parser("insert")
    insert_sub = insert.add_subparsers(dest="kind", required=True)
    facts = insert_sub.add_parser("facts")
    facts.add_argument("file")
    facts.add_argument("--resolver", choices=sorted(STAGE_MODES["resolver"]), default=None)
    facts.add_argument("--contradiction", choices=sorted(STAGE_MODES["contradiction"]), default=None)
    facts.add_argument("--schema-mode", dest="schema_mode", default=None)

    text = insert_sub.add_parser("text")
    text.add_argument("text")
    text.add_argument("--source", default=None)
    text.add_argument("--extraction", choices=sorted(STAGE_MODES["extraction"]), default=None)
    text.add_argument("--resolver", choices=sorted(STAGE_MODES["resolver"]), default=None)
    text.add_argument("--contradiction", choices=sorted(STAGE_MODES["contradiction"]), default=None)
    text.add_argument("--schema-mode", dest="schema_mode", default=None)
    text.add_argument("--replace-source", dest="replace_source", action="store_true")

    ingest = sub.add_parser("ingest")
    ingest.add_argument("paths", nargs="+")
    ingest.add_argument("--source-prefix", dest="source_prefix", default="doc")
    ingest.add_argument("--extraction", choices=sorted(STAGE_MODES["extraction"]), default=None)
    ingest.add_argument("--resolver", choices=sorted(STAGE_MODES["resolver"]), default=None)
    ingest.add_argument("--contradiction", choices=sorted(STAGE_MODES["contradiction"]), default=None)
    ingest.add_argument("--max-chars", dest="max_chars", type=int, default=8000)

    retrieve = sub.add_parser("retrieve")
    retrieve.add_argument("query")
    retrieve.add_argument("--as-of", dest="as_of")
    retrieve.add_argument("--known-at", dest="known_at")
    retrieve.add_argument("--type", dest="type_name", default=None)
    retrieve.add_argument("--domain", default=None)
    retrieve.add_argument("--depth", type=int, default=None)
    retrieve.add_argument("--k", type=int, default=None)
    retrieve.add_argument("--query-planner", dest="query_planner", choices=sorted(STAGE_MODES["query_planner"]), default=None)
    retrieve.add_argument("--seeds", choices=sorted(STAGE_MODES["seeds"]), default=None)
    retrieve.add_argument("--traversal", choices=sorted(STAGE_MODES["traversal"]), default=None)
    retrieve.add_argument("--reranker", choices=sorted(STAGE_MODES["reranker"]), default=None)

    entities = sub.add_parser("entities")
    entity_sub = entities.add_subparsers(dest="kind", required=True)
    entity_list = entity_sub.add_parser("list")
    entity_list.add_argument("--type")

    entity_get = entity_sub.add_parser("get")
    entity_get.add_argument("id")
    entity_get.add_argument("--as-of", dest="as_of", default=None)
    entity_get.add_argument("--known-at", dest="known_at", default=None)

    entity_versions = entity_sub.add_parser("versions")
    entity_versions.add_argument("id")

    entity_pin = entity_sub.add_parser("pin")
    entity_pin.add_argument("id")
    entity_pin.add_argument("fields", nargs="+")
    entity_pin.add_argument("--by", required=True)

    entity_unpin = entity_sub.add_parser("unpin")
    entity_unpin.add_argument("id")
    entity_unpin.add_argument("fields", nargs="+")

    entity_candidates = entity_sub.add_parser("candidates")
    entity_candidates.add_argument("surface")
    entity_candidates.add_argument("--type", dest="type_name", default=None)
    entity_candidates.add_argument("--domain", default=None)
    entity_candidates.add_argument("--exclude-rejected-for", dest="exclude_rejected_for", default=None)
    entity_candidates.add_argument("--limit", type=int, default=10)

    entity_reject = entity_sub.add_parser("reject-duplicate")
    entity_reject.add_argument("left")
    entity_reject.add_argument("right")
    entity_reject.add_argument("--reason", default=None)

    entity_allow = entity_sub.add_parser("allow-duplicate")
    entity_allow.add_argument("left")
    entity_allow.add_argument("right")

    entity_rejected = entity_sub.add_parser("rejected-duplicates")
    entity_rejected.add_argument("--limit", type=int, default=50)

    relations = sub.add_parser("relations")
    relation_sub = relations.add_subparsers(dest="kind", required=True)
    relation_list = relation_sub.add_parser("list")
    relation_list.add_argument("--from", dest="from_entity")
    relation_list.add_argument("--type")

    prefs = sub.add_parser("preferences")
    prefs_sub = prefs.add_subparsers(dest="kind", required=True)
    prefs_list = prefs_sub.add_parser("list")
    prefs_list.add_argument("--subject", default=None)
    prefs_list.add_argument("--limit", type=int, default=50)
    prefs_create = prefs_sub.add_parser("create")
    prefs_create.add_argument("subject")
    prefs_create.add_argument("key")
    prefs_create.add_argument("value")
    prefs_create.add_argument("--stance", default="preference")

    decs = sub.add_parser("decisions")
    decs_sub = decs.add_subparsers(dest="kind", required=True)
    decs_list = decs_sub.add_parser("list")
    decs_list.add_argument("--actor", default=None)
    decs_list.add_argument("--status", default=None)
    decs_list.add_argument("--limit", type=int, default=50)
    decs_create = decs_sub.add_parser("create")
    decs_create.add_argument("title")
    decs_create.add_argument("--rationale", default=None)
    decs_create.add_argument("--actor", default=None)
    decs_create.add_argument("--status", default="accepted")

    comments = sub.add_parser("comments")
    comments_sub = comments.add_subparsers(dest="kind", required=True)
    comments_list = comments_sub.add_parser("list")
    comments_list.add_argument("--entity", dest="entity_id", default=None)
    comments_list.add_argument("--since", default=None)
    comments_list.add_argument("--limit", type=int, default=50)
    comments_add = comments_sub.add_parser("add")
    comments_add.add_argument("entity_id")
    comments_add.add_argument("body")
    comments_add.add_argument("--by", default=None)

    schema_cmd = sub.add_parser("schema")
    schema_sub = schema_cmd.add_subparsers(dest="kind", required=True)
    schema_sub.add_parser("inspect")
    schema_sub.add_parser("lint")
    schema_propose = schema_sub.add_parser("propose")
    schema_propose.add_argument("--min-nodes", dest="min_nodes", type=int, default=2)

    sql_cmd = sub.add_parser("sql")
    sql_cmd.add_argument("query")

    audit = sub.add_parser("audit")
    audit_sub = audit.add_subparsers(dest="kind", required=True)
    audit_list = audit_sub.add_parser("list")
    audit_list.add_argument("--stage", default=None)
    audit_list.add_argument("--target-id", dest="target_id", default=None)
    audit_list.add_argument("--limit", type=int, default=50)

    sub.add_parser("readiness")
    backup = sub.add_parser("backup")
    backup.add_argument("dest")
    export_html = sub.add_parser("export-html")
    export_html.add_argument("dest")
    export_html.add_argument("--center", default=None)
    export_html.add_argument("--depth", type=int, default=2)
    export_html.add_argument("--type", dest="type_name", default=None)
    export_html.add_argument("--title", default=None)
    export_html.add_argument("--limit", type=int, default=80)

    export_graph = sub.add_parser("export-graph")
    export_graph.add_argument("dest")
    export_graph.add_argument("--format", choices=["html", "mermaid", "dot"], default="html")
    export_graph.add_argument("--center", default=None)
    export_graph.add_argument("--depth", type=int, default=2)
    export_graph.add_argument("--type", dest="type_name", default=None)
    export_graph.add_argument("--title", default=None)
    export_graph.add_argument("--limit", type=int, default=80)

    export_wiki = sub.add_parser("export-wiki")
    export_wiki.add_argument("dest")
    export_wiki.add_argument("--body-prop", dest="body_prop", default=None)
    export_wiki.add_argument("--type", dest="types", action="append", default=None)
    export_wiki.add_argument("--layout", choices=["flat", "brain"], default="flat")
    export_wiki.add_argument("--no-clean", dest="no_clean", action="store_true")

    branch = sub.add_parser("branch")
    branch_sub = branch.add_subparsers(dest="kind", required=True)
    b_create = branch_sub.add_parser("create")
    b_create.add_argument("dest")
    b_create.add_argument("--name", default=None)
    b_list = branch_sub.add_parser("list")
    b_list.add_argument("--include-missing", dest="include_missing", action="store_true")
    b_del = branch_sub.add_parser("delete")
    b_del.add_argument("name")
    b_del.add_argument("--keep-file", dest="keep_file", action="store_true")
    b_diff = branch_sub.add_parser("diff")
    b_diff.add_argument("branch_db")
    b_promote = branch_sub.add_parser("promote")
    b_promote.add_argument("branch_db")
    b_promote.add_argument("--on-conflict", dest="on_conflict", choices=["raise", "respect_locks", "prefer_main"], default="raise")
    b_promote.add_argument("--dry-run", dest="dry_run", action="store_true")
    b_promote.add_argument("--by", "--actor", dest="actor", default="promote")

    exp_grp = sub.add_parser("export")
    exp_sub = exp_grp.add_subparsers(dest="kind", required=True)
    exp_g = exp_sub.add_parser("graph")
    exp_g.add_argument("dest")
    exp_g.add_argument("--format", choices=["html", "mermaid", "dot"], default="html")
    exp_g.add_argument("--title", default=None)
    exp_g.add_argument("--center", default=None)
    exp_g.add_argument("--depth", type=int, default=2)
    exp_g.add_argument("--type", dest="type_name", default=None)
    exp_g.add_argument("--limit", type=int, default=80)
    exp_w = exp_sub.add_parser("wiki")
    exp_w.add_argument("dest")
    exp_w.add_argument("--body-prop", dest="body_prop", default=None)
    exp_w.add_argument("--type", dest="types", action="append", default=None)
    exp_w.add_argument("--layout", choices=["flat", "brain"], default="flat")
    exp_w.add_argument("--no-clean", dest="no_clean", action="store_true")
    exp_s = exp_sub.add_parser("snapshot")
    exp_s.add_argument("dest")
    exp_s.add_argument("--include-audit", dest="include_audit", action="store_true")

    wiki_grp = sub.add_parser("wiki")
    wiki_sub = wiki_grp.add_subparsers(dest="kind", required=True)
    _add_wiki_subparsers(wiki_sub, include_db=False)

    diff = sub.add_parser("diff")
    diff.add_argument("--since", required=True)
    diff.add_argument("--until")

    review = sub.add_parser("review")
    review.add_argument("--since", default="1970-01-01T00:00:00Z")
    review.add_argument("--propose-schema", dest="propose_schema", action="store_true")
    review.add_argument("--limit", type=int, default=25)

    maintenance = sub.add_parser("maintenance")
    maint = maintenance.add_subparsers(dest="kind", required=True)
    decay = maint.add_parser("decay")
    decay.add_argument("--half-life-days", type=float, default=30)
    decay.add_argument("--apply", action="store_true")
    prune = maint.add_parser("prune")
    prune.add_argument("--min-relevance", type=float)
    prune.add_argument("--apply", action="store_true")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    try:
        with ontolite.open(args.db, **_open_kwargs(args)) as kb:
            payload = _run(kb, args)
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    if getattr(args, "group", None) == "retrieve":
        sys.stdout.write(payload.context + "\n")
    elif isinstance(payload, str):
        sys.stdout.write(payload if payload.endswith("\n") else payload + "\n")
    else:
        sys.stdout.write(json.dumps(plain(payload), indent=2) + "\n")
    return 0


def _run(kb, args):
    if args.group == "insert" and args.kind == "facts":
        with open(args.file, encoding="utf-8") as handle_file:
            opts = {}
            if args.resolver is not None:
                opts["resolver"] = args.resolver
            if args.contradiction is not None:
                opts["contradiction"] = args.contradiction
            if args.schema_mode is not None:
                opts["schema_mode"] = args.schema_mode
            return kb.insert.facts(json.load(handle_file), **opts)
    if args.group == "insert" and args.kind == "text":
        opts = {}
        if args.extraction is not None:
            opts["extraction"] = args.extraction
        if args.resolver is not None:
            opts["resolver"] = args.resolver
        if args.contradiction is not None:
            opts["contradiction"] = args.contradiction
        if args.schema_mode is not None:
            opts["schema_mode"] = args.schema_mode
        if args.replace_source:
            opts["replace_source"] = True
        return kb.insert.text(args.text, source_id=args.source, **opts)
    if args.group == "ingest":
        return _ingest_paths(
            kb,
            args.paths,
            source_prefix=args.source_prefix,
            extraction=args.extraction,
            resolver=args.resolver,
            contradiction=args.contradiction,
            max_chars=args.max_chars,
        )
    if args.group == "retrieve":
        opts = {"as_of": args.as_of, "known_at": args.known_at}
        if args.type_name is not None:
            opts["type"] = args.type_name
        if args.domain is not None:
            opts["domain"] = args.domain
        if args.depth is not None:
            opts["depth"] = args.depth
        if args.k is not None:
            opts["k"] = args.k
        if args.query_planner is not None:
            opts["query_planner"] = args.query_planner
        if args.seeds is not None:
            opts["seeds"] = args.seeds
        if args.traversal is not None:
            opts["traversal"] = args.traversal
        if args.reranker is not None:
            opts["reranker"] = args.reranker
        return kb.retrieve(args.query, **opts)
    if args.group == "entities":
        if args.kind == "list":
            return kb.entities.list(type=args.type)
        if args.kind == "get":
            return kb.entities.get(args.id, as_of=args.as_of, known_at=args.known_at)
        if args.kind == "versions":
            return kb.entities.versions(args.id)
        if args.kind == "pin":
            return kb.entities.pin(args.id, args.fields, by=args.by)
        if args.kind == "unpin":
            return kb.entities.unpin(args.id, args.fields)
        if args.kind == "candidates":
            return kb.entities.candidates(
                args.surface,
                type=args.type_name,
                domain=args.domain,
                exclude_rejected_for=args.exclude_rejected_for,
                limit=args.limit,
            )
        if args.kind == "reject-duplicate":
            return kb.entities.reject_duplicate(args.left, args.right, reason=args.reason)
        if args.kind == "allow-duplicate":
            return {"removed": kb.entities.allow_duplicate(args.left, args.right)}
        if args.kind == "rejected-duplicates":
            return kb.entities.rejected_duplicates(limit=args.limit)
    if args.group == "relations":
        return kb.relations.list(from_entity=args.from_entity, type=args.type)
    if args.group == "preferences":
        if args.kind == "list":
            return kb.preferences.list(subject=args.subject, limit=args.limit)
        if args.kind == "create":
            return kb.preferences.create(args.subject, args.key, args.value, stance=args.stance)
    if args.group == "decisions":
        if args.kind == "list":
            return kb.decisions.list(actor=args.actor, status=args.status, limit=args.limit)
        if args.kind == "create":
            return kb.decisions.create(args.title, rationale=args.rationale, actor=args.actor, status=args.status)
    if args.group == "comments":
        if args.kind == "list":
            return kb.comments.list(entity_id_=args.entity_id, since=args.since, limit=args.limit)
        if args.kind == "add":
            return kb.comments.add(args.entity_id, args.body, by=args.by)
    if args.group == "schema":
        if args.kind == "inspect":
            return handle(kb, "schema_inspect", {})
        if args.kind == "lint":
            return kb.schema.lint()
        if args.kind == "propose":
            return kb.schema.propose_patch(min_nodes=args.min_nodes)
    if args.group == "sql":
        return kb.sql(args.query)
    if args.group == "audit" and args.kind == "list":
        return kb.audit.list(stage=args.stage, target_id=args.target_id, limit=args.limit)
    if args.group == "readiness":
        return kb.readiness()
    if args.group == "backup":
        return {"backup": kb.backup(args.dest)}
    if args.group == "export-html":
        saved = export_graph_html(
            kb,
            args.dest,
            title=args.title,
            center_id=args.center,
            depth=args.depth,
            type_name=args.type_name,
            limit=args.limit,
        )
        return {"html": saved}
    if args.group == "export-graph":
        fmt = args.format
        if fmt == "html":
            saved = export_graph_html(
                kb,
                args.dest,
                title=args.title,
                center_id=args.center,
                depth=args.depth,
                type_name=args.type_name,
                limit=args.limit,
            )
            return {"format": "html", "path": saved}
        graph = extract_graph(
            kb,
            center_id=args.center,
            depth=args.depth,
            type_name=args.type_name,
            limit=args.limit,
        )
        rendered = render_mermaid(graph) if fmt == "mermaid" else render_dot(graph)
        dest_path = Path(args.dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(rendered, encoding="utf-8")
        return {"format": fmt, "path": str(dest_path)}
    if args.group == "export-wiki" or (args.group == "export" and args.kind == "wiki"):
        return kb.export.wiki(
            args.dest,
            body_prop=args.body_prop,
            types=args.types,
            clean=not args.no_clean,
            layout=getattr(args, "layout", "flat"),
        )
    if args.group == "wiki":
        return _run_wiki(kb, args)
    if args.group == "export" and args.kind == "graph":
        saved = kb.export.graph(
            args.dest,
            format=args.format,
            center_id=args.center,
            depth=args.depth,
            type_name=args.type_name,
            limit=args.limit,
            title=args.title,
        )
        return {"format": args.format, "path": saved}
    if args.group == "export" and args.kind == "snapshot":
        snap = kb.export.snapshot(include_audit=args.include_audit)
        dest_path = Path(args.dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(json.dumps(plain(snap), indent=2), encoding="utf-8")
        return {"snapshot": str(dest_path)}
    if args.group == "branch" and args.kind == "create":
        bname = args.name or Path(args.dest).stem
        bkb = kb.branch(bname, path=args.dest)
        try:
            return {"branch": bname, "path": str(args.dest)}
        finally:
            bkb.close()
    if args.group == "branch" and args.kind == "list":
        return kb.branches.list(include_missing=bool(getattr(args, "include_missing", False)))
    if args.group == "branch" and args.kind == "delete":
        return {"deleted": kb.branches.delete(args.name, delete_file=not bool(getattr(args, "keep_file", False)))}
    if args.group == "branch" and args.kind == "diff":
        return kb.diff_branch(args.branch_db)
    if args.group == "branch" and args.kind == "promote":
        return kb.promote(
            args.branch_db,
            on_conflict=args.on_conflict,
            dry_run=args.dry_run,
            actor=args.actor,
        )
    if args.group == "diff":
        return kb.diff(args.since, args.until)
    if args.group == "review":
        digest: dict[str, Any] = {
            "since": args.since,
            "preset": kb.meta.get("preset"),
            "diff": kb.diff(args.since),
            "conflicts": kb.maintenance.conflict_digest(),
            "recent_audit": kb.audit.list(limit=args.limit),
            "decisions": kb.decisions.list(limit=args.limit),
            "preferences": kb.preferences.list(limit=args.limit),
        }
        if args.propose_schema:
            digest["schema_proposal"] = kb.schema.propose_patch()
        return digest
    if args.group == "maintenance" and args.kind == "decay":
        return kb.maintenance.decay(half_life_days=args.half_life_days, dry_run=not args.apply)
    if args.group == "maintenance" and args.kind == "prune":
        return kb.maintenance.prune(min_relevance=args.min_relevance, dry_run=not args.apply)
    raise OntoliteError("unknown command", code="unknown_command")


def _export_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite export")
    sub = parser.add_subparsers(dest="kind", required=True)

    g = sub.add_parser("graph")
    g.add_argument("db")
    g.add_argument("dest")
    _add_tier_args(g)
    g.add_argument("--format", choices=["html", "mermaid", "dot"], default="html")
    g.add_argument("--title", default=None)
    g.add_argument("--center", default=None)
    g.add_argument("--depth", type=int, default=2)
    g.add_argument("--type", dest="type_name", default=None)
    g.add_argument("--limit", type=int, default=80)

    w = sub.add_parser("wiki")
    w.add_argument("db")
    w.add_argument("dest")
    _add_tier_args(w)
    w.add_argument("--body-prop", dest="body_prop", default=None)
    w.add_argument("--type", dest="types", action="append", default=None)
    w.add_argument("--layout", choices=["flat", "brain"], default="flat")
    w.add_argument("--no-clean", dest="no_clean", action="store_true")

    s = sub.add_parser("snapshot")
    s.add_argument("db")
    s.add_argument("dest")
    _add_tier_args(s)
    s.add_argument("--include-audit", dest="include_audit", action="store_true")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    args.group = "export"
    try:
        with ontolite.open(args.db, **_open_kwargs(args)) as kb:
            payload = _run(kb, args)
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    sys.stdout.write(json.dumps(plain(payload), indent=2) + "\n")
    return 0


def _branch_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite branch")
    sub = parser.add_subparsers(dest="kind", required=True)

    c = sub.add_parser("create")
    c.add_argument("db")
    c.add_argument("dest")
    _add_tier_args(c)
    c.add_argument("--name", default=None)

    bl = sub.add_parser("list")
    bl.add_argument("db")
    _add_tier_args(bl)
    bl.add_argument("--include-missing", dest="include_missing", action="store_true")

    bd = sub.add_parser("delete")
    bd.add_argument("db")
    bd.add_argument("name")
    _add_tier_args(bd)
    bd.add_argument("--keep-file", dest="keep_file", action="store_true")

    d = sub.add_parser("diff")
    d.add_argument("db")
    d.add_argument("branch_db")
    _add_tier_args(d)

    p = sub.add_parser("promote")
    p.add_argument("db")
    p.add_argument("branch_db")
    _add_tier_args(p)
    p.add_argument("--on-conflict", dest="on_conflict", choices=["raise", "respect_locks", "prefer_main"], default="raise")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--by", "--actor", dest="actor", default="promote")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    args.group = "branch"
    try:
        with ontolite.open(args.db, **_open_kwargs(args)) as kb:
            payload = _run(kb, args)
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    sys.stdout.write(json.dumps(plain(payload), indent=2) + "\n")
    return 0


def _pr_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite pr")
    sub = parser.add_subparsers(dest="kind", required=True)

    p_open = sub.add_parser("open")
    p_open.add_argument("db")
    p_open.add_argument("branch")
    _add_tier_args(p_open)
    p_open.add_argument("--title", required=True)
    p_open.add_argument("--description", default="")
    p_open.add_argument("--author", default="user")
    p_open.add_argument("--reviewer", dest="reviewers", action="append", default=None)
    p_open.add_argument("--label", dest="labels", action="append", default=None)

    p_list = sub.add_parser("list")
    p_list.add_argument("db")
    _add_tier_args(p_list)
    p_list.add_argument("--status", choices=["open", "merged", "closed"], default=None)
    p_list.add_argument("--author", default=None)
    p_list.add_argument("--label", default=None)
    p_list.add_argument("--limit", type=int, default=100)

    p_get = sub.add_parser("get")
    p_get.add_argument("db")
    p_get.add_argument("proposal_id")
    _add_tier_args(p_get)

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("db")
    p_diff.add_argument("proposal_id")
    _add_tier_args(p_diff)
    p_diff.add_argument("--detailed", action="store_true")

    p_check = sub.add_parser("check")
    p_check.add_argument("db")
    p_check.add_argument("proposal_id")
    _add_tier_args(p_check)
    p_check.add_argument("--fail-on-locks", dest="fail_on_locks", action="store_true")

    p_rev = sub.add_parser("review")
    p_rev.add_argument("db")
    p_rev.add_argument("proposal_id")
    _add_tier_args(p_rev)
    p_rev.add_argument("--verdict", choices=["approve", "request_changes", "comment"], default="comment")
    p_rev.add_argument("--body", default="")
    p_rev.add_argument("--by", "--actor", dest="by", default="reviewer")
    p_rev.add_argument("--target", dest="target_id", default=None)
    p_rev.add_argument("--field", default=None)

    p_merge = sub.add_parser("merge")
    p_merge.add_argument("db")
    p_merge.add_argument("proposal_id")
    _add_tier_args(p_merge)
    p_merge.add_argument(
        "--on-conflict",
        dest="on_conflict",
        choices=["raise", "respect_locks", "prefer_main"],
        default="respect_locks",
    )
    p_merge.add_argument("--by", "--actor", dest="by", default="maintainer")
    p_merge.add_argument("--require-approvals", dest="require_approvals", type=int, default=0)
    p_merge.add_argument("--no-checks", dest="no_checks", action="store_true")
    p_merge.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_merge.add_argument("--discard-branch", dest="discard_branch", action="store_true")

    p_close = sub.add_parser("close")
    p_close.add_argument("db")
    p_close.add_argument("proposal_id")
    _add_tier_args(p_close)
    p_close.add_argument("--by", "--actor", dest="by", default="maintainer")
    p_close.add_argument("--reason", default="")
    p_close.add_argument("--discard-branch", dest="discard_branch", action="store_true")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    try:
        with ontolite.open(args.db, **_open_kwargs(args)) as kb:
            if args.kind == "open":
                payload: Any = kb.proposals.open(
                    args.branch,
                    title=args.title,
                    description=args.description,
                    author=args.author,
                    reviewers=args.reviewers,
                    labels=args.labels,
                )
            elif args.kind == "list":
                payload = kb.proposals.list(
                    status=args.status,
                    author=args.author,
                    label=args.label,
                    limit=args.limit,
                )
            elif args.kind == "get":
                payload = kb.proposals.get(args.proposal_id)
            elif args.kind == "diff":
                payload = (
                    kb.proposals.detailed_diff(args.proposal_id)
                    if args.detailed
                    else kb.proposals.diff(args.proposal_id)
                )
            elif args.kind == "check":
                payload = kb.proposals.check(args.proposal_id, fail_on_locks=args.fail_on_locks)
            elif args.kind == "review":
                payload = kb.proposals.review(
                    args.proposal_id,
                    verdict=args.verdict,
                    body=args.body,
                    by=args.by,
                    target_id=args.target_id,
                    field=args.field,
                )
            elif args.kind == "merge":
                payload = kb.proposals.merge(
                    args.proposal_id,
                    on_conflict=args.on_conflict,
                    by=args.by,
                    require_approvals=args.require_approvals,
                    run_checks=not args.no_checks,
                    dry_run=args.dry_run,
                    discard_branch=args.discard_branch,
                )
            elif args.kind == "close":
                payload = kb.proposals.close(
                    args.proposal_id,
                    by=args.by,
                    reason=args.reason,
                    discard_branch=args.discard_branch,
                )
            else:
                raise OntoliteError(f"unknown pr subcommand {args.kind!r}", code="unknown_command")
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    sys.stdout.write(json.dumps(plain(payload), indent=2) + "\n")
    return 0


def _add_wiki_subparsers(sub: Any, *, include_db: bool) -> None:
    def _add_db_and_tiers(p: argparse.ArgumentParser) -> None:
        if include_db:
            p.add_argument("db")
            _add_tier_args(p)

    p_ls = sub.add_parser("ls")
    _add_db_and_tiers(p_ls)
    p_ls.add_argument("prefix", nargs="?", default="")
    p_ls.add_argument("-r", "--recursive", action="store_true")
    p_ls.add_argument("--as-of", dest="as_of", default=None)
    p_ls.add_argument("--known-at", dest="known_at", default=None)

    p_read = sub.add_parser("read")
    _add_db_and_tiers(p_read)
    p_read.add_argument("path")
    p_read.add_argument("--as-of", dest="as_of", default=None)
    p_read.add_argument("--known-at", dest="known_at", default=None)

    p_write = sub.add_parser("write")
    _add_db_and_tiers(p_write)
    p_write.add_argument("path")
    p_write.add_argument("--body", default=None)
    p_write.add_argument("--file", dest="body_file", default=None)
    p_write.add_argument("--title", default=None)
    p_write.add_argument("--summary", default=None)
    p_write.add_argument("--tag", dest="tags", action="append", default=None)
    p_write.add_argument("--source", default=None)
    p_write.add_argument("--override-pins", dest="override_pins", action="store_true")

    p_grep = sub.add_parser("grep")
    _add_db_and_tiers(p_grep)
    p_grep.add_argument("query")
    p_grep.add_argument("--prefix", default="")
    p_grep.add_argument("--regex", action="store_true")
    p_grep.add_argument("--include-entities", dest="include_entities", action="store_true")
    p_grep.add_argument("--include-sessions", dest="include_sessions", action="store_true")
    p_grep.add_argument("--limit", type=int, default=20)

    p_idx = sub.add_parser("index")
    _add_db_and_tiers(p_idx)
    p_idx.add_argument("--format", choices=["markdown", "dict"], default="markdown")
    p_idx.add_argument("--max-pages", dest="max_pages", type=int, default=100)

    p_hist = sub.add_parser("history")
    _add_db_and_tiers(p_hist)
    p_hist.add_argument("path")

    p_bl = sub.add_parser("backlinks")
    _add_db_and_tiers(p_bl)
    p_bl.add_argument("path")

    p_pin = sub.add_parser("pin")
    _add_db_and_tiers(p_pin)
    p_pin.add_argument("path")
    p_pin.add_argument("--by", required=True)

    p_unpin = sub.add_parser("unpin")
    _add_db_and_tiers(p_unpin)
    p_unpin.add_argument("path")

    p_mat = sub.add_parser("materialize")
    _add_db_and_tiers(p_mat)
    p_mat.add_argument("dest")
    p_mat.add_argument("--layout", choices=["brain", "flat"], default="brain")
    p_mat.add_argument("--body-prop", dest="body_prop", default=None)
    p_mat.add_argument("--type", dest="types", action="append", default=None)
    p_mat.add_argument("--no-clean", dest="no_clean", action="store_true")


def _run_wiki(kb: Any, args: argparse.Namespace) -> Any:
    if args.kind == "ls":
        return kb.wiki.ls(args.prefix, recursive=args.recursive, as_of=args.as_of, known_at=args.known_at)
    if args.kind == "read":
        return kb.wiki.read(args.path, as_of=args.as_of, known_at=args.known_at)
    if args.kind == "write":
        body = args.body
        if body is None and args.body_file:
            body = Path(args.body_file).read_text(encoding="utf-8")
        if body is None:
            raise ValidationError("wiki write requires --body or --file", code="missing_field", field="body")
        return kb.wiki.write(
            args.path,
            body,
            title=args.title,
            summary=args.summary,
            tags=args.tags,
            source=args.source,
            override_pins=args.override_pins,
        )
    if args.kind == "grep":
        return kb.wiki.grep(
            args.query,
            prefix=args.prefix,
            regex=args.regex,
            include_entities=args.include_entities,
            include_sessions=args.include_sessions,
            limit=args.limit,
        )
    if args.kind == "index":
        return kb.wiki.index(format=args.format, max_pages=args.max_pages)
    if args.kind == "history":
        return kb.wiki.history(args.path)
    if args.kind == "backlinks":
        return kb.wiki.backlinks(args.path)
    if args.kind == "pin":
        return kb.wiki.pin(args.path, by=args.by)
    if args.kind == "unpin":
        return kb.wiki.unpin(args.path)
    if args.kind == "materialize":
        return kb.wiki.materialize(
            args.dest,
            layout=args.layout,
            body_prop=args.body_prop,
            types=args.types,
            clean=not args.no_clean,
        )
    raise OntoliteError(f"unknown wiki subcommand {args.kind!r}", code="unknown_command")


def _wiki_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite wiki")
    sub = parser.add_subparsers(dest="kind", required=True)
    _add_wiki_subparsers(sub, include_db=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    args.group = "wiki"
    try:
        with ontolite.open(args.db, **_open_kwargs(args)) as kb:
            payload = _run_wiki(kb, args)
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    if isinstance(payload, str):
        sys.stdout.write(payload if payload.endswith("\n") else payload + "\n")
    else:
        sys.stdout.write(json.dumps(plain(payload), indent=2) + "\n")
    return 0


def _media_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite media")
    sub = parser.add_subparsers(dest="kind", required=True)

    def _add_db_and_tiers(p: argparse.ArgumentParser) -> None:
        p.add_argument("db")
        _add_tier_args(p)

    p_put = sub.add_parser("put")
    _add_db_and_tiers(p_put)
    p_put.add_argument("source_id")
    p_put.add_argument("--file", dest="file_path", default=None)
    p_put.add_argument("--text", default=None)
    p_put.add_argument("--uri", default=None)
    p_put.add_argument("--mime-type", dest="mime_type", default=None)
    p_put.add_argument("--title", default=None)
    p_put.add_argument("--extract", action="store_true")

    p_get = sub.add_parser("get")
    _add_db_and_tiers(p_get)
    p_get.add_argument("source_id")
    p_get.add_argument("--version-id", dest="version_id", default=None)
    p_get.add_argument("--as-of", dest="as_of", default=None)

    p_list = sub.add_parser("list")
    _add_db_and_tiers(p_list)
    p_list.add_argument("--mime-type", dest="mime_type", default=None)
    p_list.add_argument("--prefix", default=None)
    p_list.add_argument("--limit", type=int, default=50)

    p_search = sub.add_parser("search")
    _add_db_and_tiers(p_search)
    p_search.add_argument("query")
    p_search.add_argument("--mime-type", dest="mime_type", default=None)
    p_search.add_argument("--limit", type=int, default=20)

    p_cites = sub.add_parser("citations")
    _add_db_and_tiers(p_cites)
    p_cites.add_argument("source_id")

    p_stats = sub.add_parser("stats")
    _add_db_and_tiers(p_stats)

    p_gc = sub.add_parser("gc")
    _add_db_and_tiers(p_gc)
    p_gc.add_argument("--apply", action="store_true")
    p_gc.add_argument("--include-replaced", dest="include_replaced", action="store_true")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    try:
        with ontolite.open(args.db, **_open_kwargs(args)) as kb:
            if args.kind == "put":
                payload: Any = kb.media.put(
                    args.source_id,
                    path=args.file_path,
                    text=args.text,
                    uri=args.uri,
                    mime_type=args.mime_type,
                    title=args.title,
                    extract=args.extract,
                )
            elif args.kind == "get":
                payload = kb.media.get(args.source_id, version_id=args.version_id, as_of=args.as_of)
            elif args.kind == "list":
                payload = kb.media.list(mime_type=args.mime_type, prefix=args.prefix, limit=args.limit)
            elif args.kind == "search":
                payload = kb.media.search(args.query, mime_type=args.mime_type, limit=args.limit)
            elif args.kind == "citations":
                payload = kb.media.citations(args.source_id)
            elif args.kind == "stats":
                payload = kb.media.stats()
            elif args.kind == "gc":
                payload = kb.media.gc(dry_run=not args.apply, include_replaced=args.include_replaced)
            else:
                raise OntoliteError(f"unknown media subcommand {args.kind!r}", code="unknown_command")
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    sys.stdout.write(json.dumps(plain(payload), indent=2) + "\n")
    return 0


def _mcp(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite mcp")
    parser.add_argument("db_pos", nargs="?", default=None, help="Path to SQLite knowledge base file")
    parser.add_argument("--db", dest="db_opt", default=None)
    _add_tier_args(parser)
    parser.add_argument("--toolset", choices=sorted(TOOLSETS), default="full")
    parser.add_argument("--read-only", dest="read_only", action="store_true")
    parser.add_argument("--actor", default=None)
    parser.add_argument("--no-certify", dest="no_certify", action="store_true")
    parser.add_argument("--no-delete", dest="no_delete", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    db_path = args.db_opt or args.db_pos
    if not db_path:
        sys.stderr.write(json.dumps({"code": "missing_db", "message": "mcp requires <db> or --db <db>"}) + "\n")
        return 2
    try:
        with ontolite.open(db_path, **_open_kwargs(args)) as kb:
            serve(
                kb,
                read_only=args.read_only,
                toolset=args.toolset,
                actor=args.actor,
                no_certify=args.no_certify,
                no_delete=args.no_delete,
            )
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    return 0


def _console(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ontolite console")
    parser.add_argument("db", help="Path to SQLite knowledge base file")
    _add_tier_args(parser)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--read-only", dest="read_only", action="store_true")
    parser.add_argument("--actor", default="console")
    parser.add_argument("--title", default=None)
    parser.add_argument("--open", dest="open_browser", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2
    try:
        with ontolite.open(args.db, **_open_kwargs(args)) as kb:
            serve_console(
                kb,
                host=args.host,
                port=args.port,
                read_only=args.read_only,
                actor=args.actor,
                title=args.title,
                open_browser=args.open_browser,
            )
    except OntoliteError as exc:
        sys.stderr.write(json.dumps({"code": exc.code, "message": str(exc)}) + "\n")
        return 1
    return 0


__all__ = ["main", "handle"]


if __name__ == "__main__":
    raise SystemExit(main())
