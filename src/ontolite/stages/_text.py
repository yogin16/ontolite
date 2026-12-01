"""Shared pure-stdlib text folding, stemming, tokenization, BM25, RRF, and cosine helpers."""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict

from ..models import Entity, ValidationError

BM25_K1 = 2.0
BM25_B = 1.0
GREP_WEIGHT = 1.0
GREP_MIN_ASCII = 3
RRF_K = 60

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_STOP = {
    "a", "an", "the", "of", "and", "or", "to", "in", "on", "for", "with", "by",
    "at", "from", "as", "is", "are", "was", "were", "be", "been", "being",
    "what", "which", "who", "whom", "whose", "where", "when", "why", "how",
    "does", "do", "did", "can", "could", "should", "would", "will", "that",
    "this", "these", "those", "it", "its", "into", "about", "than", "then",
    "there", "their", "them", "they", "we", "you", "your", "not", "no", "nor",
    "but", "if", "so", "such", "via", "per", "vs", "versus",
}


def fold(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").casefold()


def stem(token: str) -> str:
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def words(text: str) -> list[str]:
    return [fold(match) for match in _WORD.findall(text or "")]


def content_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for word in words(text):
        if word in _STOP or len(word) <= 1:
            continue
        tokens.append(stem(word))
    return tokens


def document_text(entity: Entity) -> str:
    parts = [entity.name, entity.type, entity.domain or ""]
    parts.extend(entity.aliases)
    for value in entity.props.values():
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            parts.append(str(value))
    return " ".join(part for part in parts if part)


def grep_bonus(query_words: list[str], folded_doc: str) -> float:
    bonus = 0.0
    for word in query_words:
        if word in _STOP or len(word) <= 1:
            continue
        if word.isascii() and len(word) < GREP_MIN_ASCII:
            continue
        if word in folded_doc:
            bonus += GREP_WEIGHT
    return bonus


def bm25(query: list[str], docs: list[list[str]]) -> list[float]:
    if not query or not docs:
        return [0.0 for _ in docs]
    n_docs = len(docs)
    avgdl = sum(len(doc) for doc in docs) / n_docs if n_docs else 0.0
    df: dict[str, int] = defaultdict(int)
    for doc in docs:
        for token in set(doc):
            df[token] += 1
    scores: list[float] = []
    for doc in docs:
        counts: dict[str, int] = defaultdict(int)
        for token in doc:
            counts[token] += 1
        score = 0.0
        dl = len(doc)
        for token in query:
            freq = counts.get(token, 0)
            if not freq:
                continue
            doc_freq = df.get(token, 0)
            idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
            denom = freq + BM25_K1 * (1.0 - BM25_B + BM25_B * (dl / avgdl if avgdl else 0.0))
            score += idf * (freq * (BM25_K1 + 1.0)) / denom if denom else 0.0
        scores.append(score)
    return scores


def score_documents(query: str, texts: list[str], extra_tokens: set[str]) -> list[float]:
    raw_words = [word for word in words(query) if word not in _STOP]
    query_tokens = [stem(word) for word in raw_words if len(word) > 1]
    query_tokens.extend(sorted(extra_tokens))
    docs = [content_tokens(text) for text in texts]
    lexical = bm25(query_tokens, docs)
    scored: list[float] = []
    singles = [word for word in raw_words if len(word) == 1]
    for text, base in zip(texts, lexical):
        folded_doc = fold(text)
        bonus = grep_bonus(raw_words, folded_doc)
        if singles:
            name_hit = any(folded_doc.strip() == token or folded_doc.split(" ")[0] == token for token in singles)
            if name_hit and not query_tokens:
                bonus += 1.0
        scored.append(base + bonus)
    return scored


def cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise ValidationError(
            "embedder returned vectors of different lengths",
            code="embedding_dimensions",
        )
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


def rrf(rankings: list[list[str]]) -> dict[str, float]:
    scores: dict[str, float] = defaultdict(float)
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] += 1.0 / (RRF_K + rank)
    return scores


def dampen(score: float, source_count: int) -> float:
    if score <= 0:
        return 0.0
    return score / math.log(math.e + source_count)


def band(score: float) -> float:
    return round(score, 2)


def reverse_time(value: str | None) -> str:
    if not value:
        return ""
    return "".join(chr(ord("9") - (ord(ch) - ord("0"))) if ch.isdigit() else ch for ch in value)


def fts_match_expression(queries: list[str], extra_tokens: set[str]) -> tuple[str | None, bool]:
    """Build a safe FTS5 OR query string; returns (expr, has_single_char_token)."""
    terms: list[str] = []
    seen: set[str] = set()
    has_single = False
    for q in queries:
        for w in words(q):
            if w in _STOP:
                continue
            if len(w) <= 1:
                has_single = True
                continue
            clean = re.sub(r"[^A-Za-z0-9]", "", w) if w.isascii() else w.replace('"', "")
            if not clean:
                continue
            if clean not in seen:
                seen.add(clean)
                terms.append(f'"{clean}"*')
    for tok in sorted(extra_tokens):
        clean = tok.replace('"', "")
        if clean and len(clean) > 1 and clean not in seen:
            seen.add(clean)
            terms.append(f'"{clean}"*')
    if not terms:
        return None, has_single
    return " OR ".join(terms), has_single


__all__ = [
    "BM25_K1",
    "BM25_B",
    "GREP_WEIGHT",
    "GREP_MIN_ASCII",
    "RRF_K",
    "_STOP",
    "fold",
    "stem",
    "words",
    "content_tokens",
    "document_text",
    "grep_bonus",
    "bm25",
    "score_documents",
    "cosine",
    "rrf",
    "dampen",
    "band",
    "reverse_time",
    "fts_match_expression",
]
