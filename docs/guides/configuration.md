[`Docs`](../README.md) / Guides / **Configuration & Profiles**

# Configuration & Profiles

OntoLite supports declarative configuration in **`.yaml`/`.yml`**, **`.toml`**, and **`.json`** with profile deep-merging and `${ENV_VAR:-default}` interpolation.

> [!NOTE]
> OntoLite **never** auto-discovers hidden dotfiles. Always pass your config path explicitly so behavior is deterministic across CI, notebooks, and production services. `.yaml`/`.yml` works with **zero third-party dependencies** (automatically upgrading to `PyYAML` if `ontolite[yaml]` is installed).

---

## 1. Example `ontolite.yaml`

```yaml
# Base settings shared across all profiles
store:
  backend: sqlite
  path: "${ONTOLITE_DB:-ledger.db}"
namespace: default
schema_mode: strict
vector_cache: false

tiers:
  level: balanced          # deterministic by default (free, offline, fast)
  cap_policy: downgrade    # "raise" (default) or "downgrade" if a stage exceeds max_tier

profiles:
  ci:
    store:
      path: ":memory:"
    tiers:
      level: light
      max_tier: light      # hard guarantee: zero embedding or LLM calls

  semantic:
    vector_cache: true
    tiers:
      level: semantic      # adds embeddings + PPR traversal + embedding rerank
      traversal: ppr
      reranker: embedding

  prod:
    vector_cache: true
    tiers:
      level: max
      contradiction: llm
      query_planner: llm_sql
```

---

## 2. Loading in Python, Services, CLI & MCP

### Direct `open_from_config()`

```python
import ontolite

with ontolite.open_from_config("ontolite.yaml", profile="ci") as kb:
    print(kb.level, kb.effective, kb.namespace)
```

### `TierConfig.from_file()`

```python
cfg = ontolite.TierConfig.from_file("ontolite.yaml", profile="semantic", embedder=my_embedder)
with ontolite.open("ledger.db", config=cfg, embedder=my_embedder) as kb:
    ...
```

### `Service.open_from_config()`

```python
with svc.open_from_config("ontolite.yaml", profile="prod", llm=my_llm, embedder=my_embedder) as kb:
    ...
```

### CLI & MCP Server

```bash
ontolite ledger.db --config ontolite.yaml --profile ci readiness
ontolite mcp --db ledger.db --config ontolite.yaml --profile semantic --read-only
```

---

## 3. Precedence Rules

Settings resolve in strict, predictable order (lowest to highest priority):

1. Built-in defaults (`level="balanced"`, `namespace="default"`, `cap_policy="raise"`)
2. Base keys in `ontolite.yaml` / `.toml` / `.json`
3. Selected `profiles.<name>` deep-merged over base keys (with `${ENV_VAR:-default}` expanded)
4. Explicit keyword arguments passed to `open_from_config(...)` or CLI flags (`--level`, `--namespace`, etc.)

---

[← AI Agents & MCP Server](agents-and-mcp.md) · [Next: Extending Stages & Storage Backends →](extending-and-backends.md)
