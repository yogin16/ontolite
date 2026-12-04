[`Docs`](../README.md) / Reference / **MCP Server & Agent Tools**

# MCP Server & Agent Tools Reference

OntoLite includes a zero-dependency stdio JSON-RPC 2.0 MCP server and reflection-backed `ToolRegistry` that also exports directly to OpenAI and Anthropic tool schemas.

---

## Running `ontolite mcp`

```bash
ontolite mcp --db ledger.db \
  [--config ontolite.yaml --profile semantic] \
  [--toolset agent|full|readonly] \
  [--read-only] \
  [--actor agent:cursor] \
  [--no-certify] \
  [--no-delete]
```

- **Auto-framing stdio transport:** Automatically detects and mirrors either NDJSON (one JSON object per line) or `Content-Length` framing.
- **Reflection-derived schemas:** Tool `inputSchema` definitions and valid `STAGE_MODES` enums are derived automatically from Python signatures — never hand-maintained duplicates.

---

## Curated Toolsets & Guardrails

| Toolset | Included Surface | Best For |
|---|---|---|
| `agent` *(default)* | `brief` (`detail`), `recall` (`detail`, `ontology_grounding`), `remember`, `schema_inspect`, `sql_query`, `neighborhood`, `entity_get`, `entity_list`, `diff`, `contradictions_list`, `wiki_index`, `wiki_ls`, `wiki_read`, `wiki_grep`, `wiki_write`, `media_list`, `media_get`, `media_search`, `media_citations`, `branch_list`, `proposal_list`, `proposal_get`, `proposal_diff`, `proposal_check`, `proposal_open` | Coding assistants & autonomous agents |
| `readonly` | All read-only query, virtual wiki, MediaSet, branch/proposal inspection, and audit tools (zero writes) | Analysts, copilot UIs, untrusted read sessions |
| `full` | Complete entity, relation, branch/proposal (`proposal_*`), MediaSet (`media_*`), virtual wiki (`wiki_*`), preference, decision, comment, schema, maintenance, and audit tools | Admin automation & operator workflows |

### Safety Guardrails

| Flag / Option | Protection |
|---|---|
| `--read-only` | Strips every mutating tool from `tools/list` and rejects write calls at dispatch time |
| `--actor <id>` | Stamps actor attribution on all writes and `ol_audit` entries |
| `--no-certify` | Prevents agents from minting human `certified_by` or `pin` locks (`certify`, `entity_pin`/`unpin`, `wiki_pin`/`unpin`) |
| `--no-delete` | Blocks entity, relation, wiki page deletion, and destructive retirement calls |

---

## Live MCP Resources

The MCP server exposes five read-only URI resources alongside tools:

| Resource URI | Contents |
|---|---|
| `ontolite://index` | Compact L0 Markdown Knowledge Map (wiki pages, entity types, notes, and raw sessions) for prompt prefill |
| `ontolite://schema` | Entity types, interfaces, fields, constraints, relation types & cardinalities |
| `ontolite://preferences` | Active user/team preferences and constraints |
| `ontolite://decisions` | Recorded architectural & operational decisions |
| `ontolite://conflicts` | Active contradiction and pin-conflict digest |

---

## Direct OpenAI & Anthropic Exporters

Use the exact same `ToolRegistry` and guardrails directly inside Python agent loops without running a separate MCP subprocess:

```python
from ontolite.tools import default_registry, handle

reg = default_registry.copy()

# Export schemas for OpenAI or Anthropic SDKs
openai_tools = reg.to_openai_tools(toolset="agent", read_only=False, no_certify=True, no_delete=True)
anthropic_tools = reg.to_anthropic_tools(toolset="agent", read_only=True)

# Dispatch a tool call safely with identical guardrails
out = handle(
    kb,
    "brief",
    {"topic": "Auth Service", "detail": "compact"},
    registry=reg,
    read_only=True,
    actor="agent:planner",
)
```

---

[← CLI Reference](cli.md) · [Next: Architecture →](../internals/architecture.md)
