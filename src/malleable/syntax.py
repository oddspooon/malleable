"""Expression text to DuckDB's syntax tree, and small helpers to read one."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from datetime import date
from functools import lru_cache
from typing import Any

import duckdb

from .errors import SpecError


def first(rows: duckdb.DuckDBPyConnection) -> tuple[Any, ...]:
    """The first row of a query that always has one."""
    row = rows.fetchone()
    assert row is not None
    return row


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def listed(items: Iterable[object]) -> str:
    return ", ".join(sorted(map(str, items)))


def is_day(text: object) -> bool:
    """Whether text is a day of the calendar, written YYYY-MM-DD."""
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        return False
    try:
        return bool(date.fromisoformat(text))
    except ValueError:
        return False


def storable(text: str) -> bool:
    """Whether text can be written as UTF-8. Python keeps bytes it could not decode as characters that cannot."""
    try:
        return bool(text.encode()) or not text
    except UnicodeEncodeError:
        return False


def walk(node: Any) -> Iterator[dict]:
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def arguments(tree: dict) -> list[dict]:
    return [a["expression"] for a in tree["arguments"]]


def constant(tree: dict) -> str | None:
    return str(tree["literal"].get("text", "empty")) if tree.get("class") == "CONSTANT" else None


def bare(tree: dict) -> str | None:
    """The name a tree is, when it is nothing but a name."""
    return ".".join(tree["column_names"]) if tree.get("class") == "COLUMN_REF" else None


class Parser:
    """A tree is kept and given out again, so nothing may change one. Threads can share a parser."""

    def __init__(self) -> None:
        self.con = duckdb.connect(":memory:")
        self._read = lru_cache(maxsize=4096)(self._parse)

    def tree(self, expr: str) -> dict:
        if not isinstance(expr, str) or not expr.strip():
            raise SpecError(f"an expression must be non-empty text, got {expr!r}")
        if not storable(expr):
            raise SpecError(f"the expression {expr!r} is not valid text")
        return self._read(expr)

    def _parse(self, expr: str) -> dict:
        with self.con.cursor() as con:
            reply = json.loads(first(con.execute("select json_serialize_sql(?)", ["select " + expr]))[0])
        if reply["error"]:
            raise SpecError(f"cannot read the expression {expr!r}: {reply.get('error_message', 'syntax error')}")
        if len(reply["statements"]) != 1:
            raise SpecError(f"one expression only: {expr!r}")
        node = reply["statements"][0]["node"]
        extra = (node["type"] != "SELECT_NODE" or len(node["select_list"]) != 1 or node["from_table"]["type"] != "EMPTY"
                 or node["where_clause"] or node["group_expressions"] or node["having"] or node["qualify"]
                 or node["modifiers"] or node["cte_map"]["map"] or node["sample"])
        if extra:
            raise SpecError(f"only a single expression is allowed, not a query: {expr!r}")
        tree = node["select_list"][0]
        if tree["alias"]:
            raise SpecError(f'{expr!r} names itself {tree["alias"]!r}. Put the name in the column\'s "name" instead')
        for n in walk(tree):
            if n.get("class") == "WINDOW" and n["function_name"] == "count" and not n["arguments"]:
                n["function_name"] = "count_star"
        return tree

    def plain_word(self, name: str) -> bool:
        """Whether a name can stand in an expression without quotes. A word of SQL such as order cannot."""
        try:
            return bool(re.fullmatch(r"[a-z_][a-z0-9_]*", name)) and bare(self.tree(name)) == name
        except SpecError:
            return False
