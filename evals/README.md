# OntoLite Evals

Isolated evaluation harness comparing OntoLite's 4 macro tiers (`light`, `balanced`, `semantic`, `max`) across curated scenarios without polluting the core `tests/` suite.

## Scenarios in `datasets/golden.jsonl`

- **Temporal facts (`temporal`)**: Bi-temporal superseding and historical point-in-time lookup (`as_of`).
- **Certified contradiction lock (`contradiction_lock`)**: Verifies that `certified_by` human locks are never overridden by automatic superseding or an LLM contradiction resolver.
- **Schema synonym expansion (`synonym`)**: Tests `balanced`+ synonym expansion over schema-defined business terms.
- **Semantic paraphrase retrieval (`semantic`)**: Tests `semantic`+ embedding seeding when lexical terms do not overlap.
- **Hub-dampened traversal (`hub_graph`)**: Compares BFS vs PPR ranking on a graph with a certified leaf and a high-degree noisy hub.
- **Gray-zone answerability (`gray_zone_qa`)**: Checks lexical answerability vs `max`-tier LLM escalation strictly on gray-zone (`partial` / `uncertain`) queries.

## Running Offline (Default)

Zero network calls, zero API keys, pure Python stdlib:

```bash
PYTHONPATH=src python3 evals/runner.py
```

## Optional Live Endpoint Run

Point `runner.py` at a local Ollama or OpenAI-compatible server to evaluate real models on the same golden dataset:

```bash
PYTHONPATH=src python3 evals/runner.py \
  --base-url http://localhost:11434/v1 \
  --model llama3.2 \
  --embed-model nomic-embed-text
```
