"""Shared offline test helpers for OntoLite's stdlib unittest suite."""

from __future__ import annotations

import ontolite


def kb(**kwargs):
    return ontolite.open(":memory:", **kwargs)


class Clock:
    def __init__(self, value: str = "2026-11-15T00:00:00Z"):
        self.value = value

    def __call__(self) -> str:
        return self.value


def ids(page) -> list[str]:
    return [item.id for item in page.items]


class DeterministicEmbedder:
    """Offline keyword-bucket embedder that counts calls and embedded texts."""

    model = "mock-embed-v1"

    def __init__(self):
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        out: list[list[float]] = []
        for text in texts:
            low = text.lower()
            vec = [
                1.0 if any(k in low for k in ("active", "user", "mau", "28")) else 0.0,
                1.0 if any(k in low for k in ("revenue", "arr", "billing", "invoice")) else 0.0,
                1.0 if any(k in low for k in ("kubernetes", "k8s", "cluster", "pod")) else 0.0,
                1.0 if any(k in low for k in ("postgres", "database", "sql", "storage")) else 0.0,
                0.05,
            ]
            out.append(vec)
        return out
