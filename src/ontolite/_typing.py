"""Python 3.9–3.14-safe typing and annotation reflection helpers. Pure stdlib."""

from __future__ import annotations

import importlib
import inspect
import sys
import types
from typing import Annotated, Any, Optional, Union, get_args, get_origin, get_type_hints

_annotationlib: Any = None
if sys.version_info >= (3, 14):  # pragma: no cover - Python 3.14+ (PEP 649 / PEP 749)
    try:
        _annotationlib = importlib.import_module("annotationlib")
    except ImportError:
        _annotationlib = None

UNION_ORIGINS: tuple[Any, ...] = tuple(
    item for item in (Union, getattr(types, "UnionType", None)) if item is not None
)


def own_annotations(obj: Any) -> dict[str, Any]:
    """Return annotations declared directly on `obj`, safely supporting Python 3.9 through 3.14 (PEP 649)."""
    if isinstance(obj, type):
        cls_dict = obj.__dict__
        if "__annotations__" not in cls_dict and "__annotate__" not in cls_dict and "__annotate_func__" not in cls_dict:
            return {}
    if _annotationlib is not None:
        try:
            return dict(_annotationlib.get_annotations(obj, format=_annotationlib.Format.FORWARDREF))
        except Exception:
            try:
                return dict(_annotationlib.get_annotations(obj, format=_annotationlib.Format.STRING))
            except Exception:
                pass
    if hasattr(inspect, "get_annotations"):
        try:
            return dict(inspect.get_annotations(obj))
        except Exception:
            pass
    if isinstance(obj, type):
        raw = obj.__dict__.get("__annotations__")
        return dict(raw) if isinstance(raw, dict) else {}
    raw = obj.__dict__.get("__annotations__") if hasattr(obj, "__dict__") else None
    if isinstance(raw, dict):
        return dict(raw)
    fallback = getattr(obj, "__annotations__", None)
    return dict(fallback) if isinstance(fallback, dict) else {}


get_own_annotations = own_annotations


def split_top(expr: str, sep: str) -> list[str]:
    """Split `expr` on top-level occurrences of `sep` (outside brackets and quotes)."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote = ""
    for char in expr:
        if quote:
            buf.append(char)
            if char == quote:
                quote = ""
            continue
        if char in {"'", '"'}:
            quote = char
            buf.append(char)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        if char == sep and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(char)
    parts.append("".join(buf))
    return parts


def _rewrite_brackets(expr: str) -> str:
    """Recursively rewrite PEP 604 `|` unions inside generic `[...]` arguments."""
    out: list[str] = []
    i = 0
    n = len(expr)
    quote = ""
    while i < n:
        ch = expr[i]
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "[":
            depth = 1
            j = i + 1
            inner_quote = ""
            while j < n and depth > 0:
                c = expr[j]
                if inner_quote:
                    if c == inner_quote:
                        inner_quote = ""
                elif c in {"'", '"'}:
                    inner_quote = c
                elif c in "([{":
                    depth += 1
                elif c in ")]}":
                    depth -= 1
                j += 1
            if depth == 0:
                inside = expr[i + 1 : j - 1]
                args = [pipes_to_union(arg.strip()) for arg in split_top(inside, ",")]
                out.append("[" + ", ".join(args) + "]")
                i = j
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def pipes_to_union(expr: str) -> str:
    """Rewrite PEP 604 `A | B | None` annotations into Python 3.9 `Union`/`Optional` syntax."""
    text = expr.strip()
    parts = [part.strip() for part in split_top(text, "|")]
    if len(parts) == 1:
        return _rewrite_brackets(text)
    none_tokens = {"None", "type(None)"}
    values = [pipes_to_union(part) for part in parts if part not in none_tokens]
    has_none = len(values) != len(parts)
    if not values:
        return "None"
    if len(values) == 1 and has_none:
        return f"Optional[{values[0]}]"
    joined = ", ".join(values)
    if has_none:
        return f"Optional[Union[{joined}]]"
    return f"Union[{joined}]"


def _resolve_globalns(obj: Any, globalns: dict[str, Any] | None) -> dict[str, Any]:
    ns: dict[str, Any] = {}
    unwrapped = inspect.unwrap(obj) if callable(obj) else obj
    for target in (obj, unwrapped):
        if hasattr(target, "__globals__") and isinstance(target.__globals__, dict):
            ns.update(target.__globals__)
        else:
            mod_name = getattr(target, "__module__", None)
            if mod_name and mod_name in sys.modules:
                ns.update(sys.modules[mod_name].__dict__)
    if globalns:
        ns.update(globalns)
    ns.setdefault("Optional", Optional)
    ns.setdefault("Union", Union)
    ns.setdefault("Annotated", Annotated)
    ns.setdefault("Any", Any)
    return ns


def get_hints(
    obj: Any,
    *,
    globalns: dict[str, Any] | None = None,
    localns: dict[str, Any] | None = None,
    include_extras: bool = True,
) -> dict[str, Any]:
    """Python 3.9-safe `get_type_hints` handling stringified `X | None` annotations."""
    try:
        return get_type_hints(obj, globalns=globalns, localns=localns, include_extras=include_extras)
    except TypeError as exc:
        if "operand" not in str(exc) and "|" not in str(exc):
            raise
        ns = _resolve_globalns(obj, globalns)
        hints: dict[str, Any] = {}
        for name, raw in own_annotations(obj).items():
            if not isinstance(raw, str):
                hints[name] = raw
                continue
            try:
                hints[name] = eval(raw, ns, localns)
            except TypeError:
                hints[name] = eval(pipes_to_union(raw), ns, localns)
        return hints


def unwrap_hint(hint: Any) -> tuple[Any, list[Any]]:
    """Unwrap `Annotated[...]` and `Optional[T]`/`T | None`, returning `(inner_type, metadata)`."""
    marks: list[Any] = []
    while get_origin(hint) is Annotated:
        args = get_args(hint)
        hint = args[0]
        marks.extend(args[1:])
    origin = get_origin(hint)
    if origin in UNION_ORIGINS:
        args = list(get_args(hint))
        if type(None) in args:
            kept = [item for item in args if item is not type(None)]
            if len(kept) == 1:
                inner, nested = unwrap_hint(kept[0])
                return inner, marks + nested
    return hint, marks


def is_optional(hint: Any) -> bool:
    """Return True if `hint` (possibly wrapped in `Annotated`) allows `None`."""
    origin = get_origin(hint)
    if origin is Annotated:
        args = get_args(hint)
        return is_optional(args[0]) if args else False
    if origin in UNION_ORIGINS:
        return type(None) in get_args(hint)
    return False


__all__ = [
    "UNION_ORIGINS",
    "own_annotations",
    "split_top",
    "pipes_to_union",
    "get_hints",
    "unwrap_hint",
    "is_optional",
]
