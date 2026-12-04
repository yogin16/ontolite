[`Docs`](../README.md) / Guides / **AI Agents & MCP Server**

# AI Agents & MCP Server

Give Claude Code, Cursor, Codex, or custom OpenAI/Anthropic agent loops persistent, bi-temporal memory backed by one local SQLite file — with zero daemon processes and built-in read/write guardrails.

---

## 1. One-Command Workspace Setup (`ontolite init`)

Scaffold a starter SQLite database, `ontolite.yaml`, and ready-to-paste MCP client configuration in seconds:

```bash
ontolite init project.db --preset coding-agent --write-config ontolite.yaml --mcp claude
# Other presets: agent-memory, research, ops-ledger (`ontolite init --list-presets`)
# MCP client targets: cursor, claude, codex
```

Every preset ships as a pure YAML file in `src/ontolite/presets/` with pre-modeled entities, relations, cardinalities, and materialized views.

> [!TIP]
> **Using OntoLite with coding agents:** Pair the MCP server with the bundled [`skills/ontolite-memory/SKILL.md`](../../skills/ontolite-memory/SKILL.md) (or copy it into `.cursor/skills/` / `.claude/skills/`) so agents follow the progressive `brief(detail="compact")` → `recall(detail="summary"|"full")` → `ingest` loop automatically.

---

## 2. Running the Stdio MCP Server

`ontolite mcp` speaks standard JSON-RPC 2.0 over stdio (auto-detecting both NDJSON and `Content-Length` framing):

```bash
# Recommended safe agent defaults (blocks certify & delete, attributes writes to actor)
ontolite mcp --db project.db --toolset agent --actor agent:cursor --no-certify --no-delete

# Strictly read-only analyst mode
ontolite mcp --db project.db --read-only

# With YAML config & profile
ontolite mcp --db project.db --config ontolite.yaml --profile semantic --toolset agent
```

### Toolsets & Guardrails

| Flag | Effect |
|---|---|
| `--toolset agent` *(default)* | Focused ~15-tool surface (`brief`, `recall`, `retrieve`, `check_answerable`, `neighborhood`, `upsert_entity`, `link`, `ingest`, `remember_preference`, `record_decision`, `add_comment`, etc.) |
| `--toolset full` | Exposes the full schema, merge, maintenance, and admin tool catalog |
| `--toolset readonly` / `--read-only` | Strips every write/mutating tool from the advertised schema and runtime dispatcher |
| `--actor <name>` | Stamps `actor` / `source` on all agent mutations for `ol_audit` traceability |
| `--no-certify` / `--no-delete` | Prevents agents from minting human `certified_by` locks or retiring records |

### Serving Custom `Service` Tools Over MCP

Always hand agents a **copied** or `Service`-scoped read-only `ToolRegistry`:

```python
from ontolite.tools import serve

registry = svc.tools(read_only=True)  # includes @svc.read ops + built-in read tools
with svc.open("compliance.db") as kb:
    serve(kb, registry=registry, read_only=True)
```

---

## 3. OpenAI & Anthropic Tool-Use Loops (No MCP Required)

Export any `ToolRegistry` directly to OpenAI function-calling or Anthropic tool schemas:

```python
from ontolite.tools import default_registry, handle

reg = default_registry.copy()
openai_tools = reg.to_openai_tools(toolset="agent", read_only=True)
anthropic_tools = reg.to_anthropic_tools(toolset="agent", read_only=True)

# Dispatch a tool call returned by the model
result = handle(
    kb,
    "recall",
    {"query": "Who owns MFA?", "detail": "summary", "ontology_grounding": True},
    registry=reg,
    read_only=True,
)
```

For full runnable offline examples, see [`examples/quickstart.py`](../../examples/quickstart.py), [`examples/compliance_ledger.py`](../../examples/compliance_ledger.py), and [`examples/tiered_ollama.py`](../../examples/tiered_ollama.py).

---

[← Building a Governed Service](governed-services.md) · [Next: Configuration & Profiles →](configuration.md)
