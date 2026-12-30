"""Faults a spec shows by itself, found before any column is named or any SQL is written. Returned together, so one correction can fix all."""
from __future__ import annotations

from collections.abc import Collection, Iterator

from .compiler import AGGREGATES, ALLOWED, ARITHMETIC, LIKE, WINDOW_ONLY, not_allowed
from .syntax import Parser, bare, walk


def expressions(spec: dict) -> Iterator[str]:
    for inner in [spec["from"], *(j["spec"] for j in spec.get("joins", []))]:
        if isinstance(inner, dict):
            yield from expressions(inner)
    yield from (c["expr"] for c in spec["columns"])
    yield from (spec[k] for k in ("where", "having") if k in spec)
    yield from spec.get("group_by", [])
    yield from (o["expr"] for o in spec.get("order_by", []))


def columns_read(spec: dict, parser: Parser, known: Collection[str]) -> list[str]:
    """The store's columns that a normalized spec names anywhere, inner specs included."""
    names = {name.lower() for expr in expressions(spec) for n in walk(parser.tree(expr)) if (name := bare(n))}
    return [c for c in known if c in names]


def faults(spec: dict, parser: Parser) -> list[str]:
    """spec is normalized."""
    return list(dict.fromkeys(f for expr in expressions(spec) for f in functions(parser.tree(expr))))


def functions(tree: dict) -> Iterator[str]:
    for n in walk(tree):
        name = str(n.get("function_name", "")).lower()
        if n.get("class") == "WINDOW" and name not in AGGREGATES | WINDOW_ONLY:
            yield f"window function {name}() is not allowed"
        if n.get("class") == "FUNCTION" and name not in ALLOWED | AGGREGATES | LIKE.keys() and not (n["is_operator"] and name in ARITHMETIC | {"||"}):
            yield not_allowed(name)
