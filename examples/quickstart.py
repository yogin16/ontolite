"""Tier 0 quickstart: single-file SQLite knowledge base with bi-temporal `as_of` and `known_at`."""

from __future__ import annotations

import tempfile
from pathlib import Path

import ontolite


class _Clock:
    def __init__(self, value: str):
        self.value = value

    def __call__(self) -> str:
        return self.value


def main() -> None:
    clock = _Clock("2026-01-10T00:00:00Z")
    schema = {
        "entities": [{"name": "Person"}, {"name": "Company"}],
        "relations": [
            {"type": "WORKS_AT", "from": {"types": ["Person"], "max_count": 1}, "to": {"types": ["Company"]}}
        ],
    }
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "quickstart.db"
        with ontolite.open(db_path, schema=schema, contradiction="supersede", clock=clock) as kb:
            # 1) Fact valid in 2021, learned on 2026-01-10
            r1 = kb.relations.create(
                "Person:Ann",
                "WORKS_AT",
                "Company:Acme",
                props={"role": "Analyst"},
                event_time="2020-01-01",
            )
            # 2) Later revision learned on 2026-02-01 (valid starting 2024-01-01)
            clock.value = "2026-02-01T00:00:00Z"
            r2 = kb.relations.create(
                "Person:Ann",
                "WORKS_AT",
                "Company:Globex",
                props={"role": "Staff Engineer"},
                event_time="2024-01-01",
            )
            kb.relations.certify(r2.id, by="hr-directory")

            now_ctx = kb.retrieve("Where does Ann work?")
            as_of_ctx = kb.retrieve("Where does Ann work?", as_of="2022-06-01")
            known_ctx = kb.relations.get(r1.id, known_at="2026-01-15T00:00:00Z")

            print("DB file:", db_path.name)
            print("Current context:\n" + now_ctx.context)
            print("\nAs-of 2022-06-01 context:\n" + as_of_ctx.context)
            print("\nKnown on 2026-01-15:", known_ctx.to_entity if known_ctx else None)


if __name__ == "__main__":
    main()
