[`Docs`](../README.md) / Getting Started / **Installation**

# Installation

OntoLite runs on **Python 3.9 through 3.14** and requires **zero third-party packages** for its core engine, CLI, MCP server, local web console, graph exporters, and Markdown wiki exporter.

---

## Install from PyPI

```bash
pip install ontolite
```

### Optional Extras

Install extras only if your project uses them — the core never requires them:

```bash
pip install "ontolite[pydantic]"   # Optional: Pydantic v2 BaseModel integration (core duck-types without importing)
pip install "ontolite[yaml]"       # Optional: PyYAML (pure-stdlib YAML parser works out of the box without it)
```

> [!NOTE]
> **SQLite Version Requirement:** OntoLite requires **SQLite 3.38+** (bundled with all modern Python 3.9–3.14 builds) for `json_valid()` and expression indexes. It stores JSON as validated `TEXT` rather than requiring SQLite 3.45+ `jsonb()`.

---

## Verify Your Installation

```bash
python3 -c "import ontolite, sqlite3; print('ontolite:', ontolite.__version__, 'sqlite:', sqlite3.sqlite_version)"
ontolite --help
```

---

## Install from Source (Contributors)

```bash
git clone <repo-url>
cd ontolite
pip install -e .

# Run the entire offline test suite (zero dependencies, zero API keys, ~3 seconds)
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Run the offline 4-tier evaluation suite
PYTHONPATH=src python3 evals/runner.py
```

---

[← Introduction](introduction.md) · [Next: Quickstart →](quickstart.md)
