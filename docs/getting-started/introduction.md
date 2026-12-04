[`Docs`](../README.md) / Getting Started / **Introduction**

# Introduction

OntoLite is an embedded, versioned, bi-temporal knowledge base and ontology ledger stored in a **single SQLite file** — built with 100% pure Python stdlib (`dependencies = []`) and zero background threads.

---

## Why OntoLite Exists

Most AI agent memory systems, operational ledgers, and domain knowledge applications are **not** 10-hop global graph-analytics problems. They are:

- **Typed entities and relations** with explicit cardinalities and constraints
- **Hybrid 1–3 hop retrieval** (FTS5 BM25 + optional embeddings + bounded graph traversal)
- **Bi-temporal truth** (*what was true when* vs. *what the database knew when*)
- **Master-data survivorship & human verification locks** (`pin` and `certify`)
- **Explicit, caller-triggered hygiene** (decay, prune, expiry, duplicate detection, conflict digests)

Running separate relational, graph, and vector databases introduces operational overhead and distributed sync bugs every time a fact is superseded, merged, pinned, or archived. OntoLite collapses them into one ACID SQLite file (`WAL` mode) while keeping its public contracts (`Store` + `StoreOps`, `BlobStore`, `@interface`, `ObjectSet`, `Service`/`Actions`, Draft 2020-12 JSON Schema, logical snapshots) portable enough to swap backends later without rewriting domain code.

---

## Four Progressive Layers — Use Only What You Need

Every layer reads and writes the exact same SQLite `.db` file, so you can start simple and adopt stricter governance only when your project needs it:

| Layer | Surface | Best For |
|---|---|---|
| **0. Zero-code CLI, MCP & Console** | `ontolite init`, `ingest`, `review`, `console`, `export-graph`, `export-wiki`, `branch`, `mcp` | Cursor, Claude Code, Codex, visual exploration & demos |
| **1. Simple Memory API** | `ontolite.open(..., preset=...)`, `kb.remember()`, `kb.recall(detail=...)`, `kb.brief(detail=...)` | Fast prototypes, assistants, personal/team memory |
| **2. Typed Ontology & Staging** | `@entity`, `@relation`, `@interface`, `.link.<side>`, `ObjectSet`, `.with_derived()`, `as_of`/`known_at`, `pin`/`certify`, `scenario()`/`branch()` | Structured graphs, deterministic resolution, time travel |
| **3. Governed Ledger App** | `Service`, `@svc.write`, `actions.preview()`, `AccessPolicy`, `EventBus`, passive `Maintenance` | Multi-source operational ledgers with audit trails |

> [!NOTE]
> `ontolite.open()` never starts background threads, never loads a model, and never makes a network call unless you explicitly pass an `embedder=` or `llm=`.

---

## When OntoLite Is *Not* the Right Tool

- **10-hop global graph analytics** (community detection over 100M+ nodes): use a dedicated distributed graph engine.
- **High-concurrency multi-region OLTP writes** (thousands of simultaneous writers to one tenant): SQLite supports many concurrent WAL readers and one writer per file; use file-per-tenant isolation or wait for the optional `v0.4` Postgres adapter.
- **Enterprise BI semantic glossaries** (warehouse column lineage / LookML): OntoLite models operational entity truth, not warehouse BI catalogs.

---

[← Docs Home](../README.md) · [Next: Installation →](installation.md)
