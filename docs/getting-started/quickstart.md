[`Docs`](../README.md) / Getting Started / **Quickstart**

# Quickstart

Go from zero to a working bi-temporal knowledge base in under 5 minutes. Choose the track that fits your workflow — all three tracks share the **exact same single SQLite file**.

---

## Track 1 — Zero-Code AI Agent Memory & Local Console

Best for **Cursor, Claude Code, Codex**, or exploring repo documentation visually.

```bash
# 1. Initialize a memory DB, starter ontolite.yaml, and ready-to-paste MCP config
ontolite init .ontolite/memory.db \
  --preset coding-agent \
  --write-config ontolite.yaml \
  --mcp cursor \
  --actor agent:cursor

# 2. Seed initial context from your repo docs (idempotent on re-run)
ontolite .ontolite/memory.db ingest ./README.md ./docs

# 3. Explore visually in your browser (stdlib http.server, zero frontend build)
ontolite console .ontolite/memory.db --port 8765

# 4. Audit what agents recorded, inspect conflicts, and preview schema upgrades
ontolite .ontolite/memory.db review --since 2026-11-01 --propose-schema
```

> [!TIP]
> Copy [`skills/ontolite-memory/SKILL.md`](../../skills/ontolite-memory/SKILL.md) into `.cursor/skills/ontolite-memory/` or `~/.claude/skills/ontolite-memory/` so coding agents automatically call `brief` before making changes and `remember` durable decisions and root causes.

---

## Track 2 — Simple 3-Verb Python Memory

Best for **assistants, chatbots, and fast prototypes** without defining a schema up front.

```python
import ontolite

# Pass any bundled preset ("coding-agent", "agent-memory", "research", "ops-ledger")
# or omit preset= for a completely blank graph.
with ontolite.open("memory.db", preset="coding-agent") as kb:
    kb.remember("Use SQLite JSON TEXT for 3.38+ compatibility", kind="decision", title="Storage format")
    kb.remember("python3 -m unittest", kind="preference", key="test_runner")
    kb.remember(
        entity_type="Module",
        entity_name="Auth Service",
        props={"path": "src/auth.py", "role": "JWT verification", "status": "active"},
    )

    # Progressive disclosure: "compact" (L0) -> "summary" (L1 default) -> "full" (L2)
    scan = kb.brief("Auth Service", detail="compact")
    answer = kb.recall("Auth Service", detail="full")
    print(answer["answerable"], "\n", answer["context"])
```

### Wire into OpenAI / Anthropic / LiteLLM (2 lines)

```python
from ontolite.tools import default_registry, handle

tools = default_registry.to_openai_tools(toolset="agent", no_certify=True, no_delete=True)
# or: default_registry.to_anthropic_tools(toolset="agent", no_certify=True, no_delete=True)

result = handle(
    kb, tool_name, tool_args,
    toolset="agent", actor="agent:assistant", no_certify=True, no_delete=True,
)
```

---

## Track 3 — Typed Python Ontology, Time Travel & Safe Staging

Best for **operational ledgers, compliance/legal graphs, and multi-source MDM**.

```python
from typing import Annotated
import ontolite
from ontolite import Schema, entity, prop, relation

@entity
class Company:
    key: Annotated[str, prop(identity=True)]
    tier: Annotated[str, prop(enum=("free", "pro", "enterprise"), index=True)] = "free"

@entity
class Contract:
    code: Annotated[str, prop(identity=True)]
    value_cents: int

@relation(from_=Contract, to=Company, cardinality="N:1")
class FOR_COMPANY:
    pass

with ontolite.open("ledger.db", schema=Schema.from_models(Company, Contract, FOR_COMPANY)) as kb:
    # 1. Create typed records & connect via side-named relation handles
    acme = kb.entities.create(Company(name="Acme Corp", key="ACME", tier="enterprise"))
    msa = kb.entities.create(Contract(name="MSA-2026", code="MSA-2026", value_cents=250_000))
    msa.link.company.set(acme, event_time="2026-01-15")

    # 2. Protect human-verified facts with hard locks
    kb.entities.pin(acme.id, "tier", by="steward:maya")
    rel = kb.relations.list(from_entity=msa.id, type="FOR_COMPANY").items[0]
    kb.relations.certify(rel.id, by="steward:maya")

    # 3. Composable query + read-only batched link rollup
    accounts = (
        kb.entities.of(Company)
        .where(tier="enterprise")
        .with_derived("contract_count", "FOR_COMPANY", direction="in", agg="count")
        .all()
    )
    print(accounts[0].name, "contracts:", accounts[0].props["contract_count"])

    # 4. Bi-temporal retrieval with deterministic zero-LLM ontology grounding
    jan_view = kb.retrieve("Acme contract", as_of="2026-01-20", ontology_grounding=True)
    print(jan_view.context)

    # 5. Isolated what-if scenario (auto-discarded on exit)
    with kb.scenario("downgrade-sim") as sim:
        sim.entities.update(acme.id, props={"tier": "pro"}, override_pins=True)
        print("Simulated tier:", sim.entities.get(acme.id).props["tier"])
    print("Main tier untouched:", kb.entities.get(acme.id).props["tier"])

    # 6. Export one-way Obsidian Markdown wiki or offline interactive HTML graph
    kb.export_markdown("./vault")
    ontolite.export_graph_html(kb, "ledger_graph.html", depth=2)
```

---

## Try the Live Domain Showcase

Seed a realistic **Legal Fact Intelligence** ledger (Meridian v. Halcyon — Master Chronology, Bates citations, partner verification shields, inconsistencies, and sandboxed SQL) and launch the local console in one command:

```bash
python3 examples/legal_fact_intelligence.py --db meridian.db --console
```

---

[← Installation](installation.md) · [Next: Entities, Relations & IDs →](../concepts/entities-and-relations.md)
