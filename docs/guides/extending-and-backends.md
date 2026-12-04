[`Docs`](../README.md) / Guides / **Extending Stages & Storage Backends**

# Extending Stages & Storage Backends

Every AI pipeline stage and storage layer in OntoLite is defined as a `@runtime_checkable` Python `Protocol` in `src/ontolite/protocols.py` — no inheritance lock-in, no mandatory third-party SDKs.

---

## 1. Plugging In an `LLMClient` or `Embedder`

Implement a tiny 1-method duck-typed class (or use OntoLite's zero-dependency `urllib` OpenAI-compatible adapter for Ollama, vLLM, LM Studio, or OpenAI):

```python
class MyLLM:
    model = "my-org-llm-v1"
    def generate(self, *, system: str, user: str, output: dict) -> dict:
        ...

class MyEmbedder:
    name = "my-embed-v1"
    def embed(self, texts: list[str]) -> list[list[float]]:
        ...

# Built-in pure-stdlib adapter (no `openai` package required):
from ontolite.adapters.local_llm import OpenAICompatibleEmbedder, OpenAICompatibleModel

llm = OpenAICompatibleModel(base_url="http://localhost:11434/v1", model="qwen2.5:7b")
embedder = OpenAICompatibleEmbedder(base_url="http://localhost:11434/v1", model="nomic-embed-text")

with ontolite.open("ledger.db", level="semantic", llm=llm, embedder=embedder) as kb:
    ...
```

---

## 2. Custom Pipeline Stages & `StageRegistry`

All 8 pipeline stages — `Extractor`, `Resolver`, `ContradictionResolver`, `QueryPlanner`, `Seeder`, `Traverser`, `Reranker`, and `AnswerabilityChecker` (plus `SurvivorshipPolicy`) — can be replaced individually:

- **Inline instance:** Pass your object directly to `ontolite.open(..., extractor=my_extractor, traverser=my_traverser)`.
- **Named reusable mode:** Register once on `ontolite.stages` so it can be referenced by string name in `ontolite.yaml` or per-call overrides:

```python
import ontolite

class MyReranker:
    name = "domain_boost"
    tier = "balanced"
    def rerank(self, query, candidates, *, kb):
        ...

ontolite.stages.register("reranker", "domain_boost", MyReranker())
```

---

## 3. Swapping Storage Backends (`Store` & `StoreOps`)

Your `@entity`/`@interface` schemas, `ObjectSet` queries, `Service` actions, and MCP tools are isolated from SQLite dialect specifics through `Store`, `StoreCapabilities`, and the 5-domain `StoreOps` repository facade (`entities`, `relations`, `schema`, `records`, `search`):

```python
from ontolite import StoreCapabilities

class PostgresStore:
    backend = "postgres"
    capabilities = StoreCapabilities(
        backend="postgres",
        transactions=True,
        bitemporal=True,
        fts=True,
        sql_views=True,
        multi_writer=True,
        optimistic_concurrency=True,
        single_file=False,
    )
    def connect(self, namespace: str):
        ...  # returns a StoreConnection

    def ops(self, db, namespace: str):
        ...  # optional: returns a 5-domain StoreOps repository facade
```

### Portable Caller Checklist
- Inspect `kb.capabilities` rather than assuming SQLite internals.
- Prefer `ObjectSet` (`.where()`, `.pivot()`, `.with_derived()`, `.implementing()`) over raw SQLite dialect queries.
- Use `expected_revision` optimistic concurrency on updates so multi-writer backends enforce the exact same conflict semantics.

---

## 4. Pluggable Blob Storage (`BlobStore` for `kb.media`)

By default, `kb.media` stores binary/text payloads inside the same SQLite file (`ol_media_blob` via `SQLiteBlobStore`, SHA-256 content-addressed with `zlib` compression). For large corpora or object-store deployments, swap in the built-in sharded `LocalBlobStore` sidecar or implement the 4-method `BlobStore` `Protocol` (`put`, `get`, `delete`, `exists`):

```python
import ontolite
from ontolite import LocalBlobStore

# Built-in sharded sidecar directory next to your .db file
with ontolite.open("ledger.db", blob_store=LocalBlobStore("./media_blobs")) as kb:
    kb.media.put("pdf:scan-01", path="scan.pdf", mime_type="application/pdf")

# Or plug in S3 / GCS / MinIO without changing any kb.media caller code
class S3BlobStore:
    name = "s3"
    def put(self, sha256: str, data: bytes, *, mime_type: str = "application/octet-stream") -> str: ...
    def get(self, uri: str) -> bytes: ...
    def delete(self, uri: str) -> bool: ...
    def exists(self, uri: str) -> bool: ...
```

---

## 5. Lossless Backend Migration (`export_snapshot` / `import_snapshot`)

Migrate complete logical history — schemas, interfaces, entities, full revision histories, bi-temporal relations, preferences, decisions, comments, `pinned_by`/`certified_by` locks, and optional audit logs — across stores via format-versioned JSON snapshots:

```python
with ontolite.open("legacy.db") as old_kb:
    snapshot = old_kb.export_snapshot(include_audit=True)  # format_version: 1

with ontolite.open(new_store) as new_kb:
    new_kb.import_snapshot(snapshot)
```

---

[← Configuration & Profiles](configuration.md) · [Next: Python SDK Reference →](../reference/python-sdk.md)
