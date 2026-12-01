"""Shared cursor encoding, row pagination, and page-iteration helpers for `ontolite.resources`."""

from __future__ import annotations

import base64
import json
from typing import Any, Callable, Iterator, Sequence, TypeVar

from ..models import Page, ValidationError

T = TypeVar("T")


def cursor_encode(payload: dict[str, Any]) -> str:
    """Encode a JSON cursor payload as unpadded URL-safe base64."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def cursor_decode(token: str | None) -> dict[str, Any] | None:
    """Decode a cursor token or raise `ValidationError(code='invalid_cursor')`."""
    if not token:
        return None
    pad = "=" * (-len(token) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(token + pad))
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValidationError("bad cursor", code="invalid_cursor", field="cursor") from exc


def paginate_rows(
    rows: Sequence[Any],
    limit: int,
    mapper: Callable[[Any], T],
    cursor_key: Callable[[T, Any], dict[str, Any]] | None = None,
) -> Page:
    """Slice a `limit + 1` row fetch into a `Page` with an opaque `next_cursor`."""
    items = [mapper(row) for row in rows[:limit]]
    nxt: str | None = None
    if len(rows) > limit and items:
        last_item = items[-1]
        last_row = rows[limit - 1]
        payload = cursor_key(last_item, last_row) if cursor_key is not None else {"id": last_row["id"]}
        nxt = cursor_encode(payload)
    return Page(items=items, next_cursor=nxt)


def iterate_pages(fetch_page: Callable[[str | None], Page]) -> Iterator[Any]:
    """Yield every item across cursor-paginated `Page` calls."""
    cursor: str | None = None
    while True:
        page = fetch_page(cursor)
        yield from page.items
        if not page.next_cursor:
            break
        cursor = page.next_cursor


__all__ = [
    "cursor_encode",
    "cursor_decode",
    "paginate_rows",
    "iterate_pages",
]
