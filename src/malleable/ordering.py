"""Give every calculation that depends on the order of its rows one fixed order, written into the SQL.

Adding the same decimal prices in another order can change the last digit of the sum, and any_value() or mode() can pick another row.
Rows have no order of their own: it moves with the plan, the threads and the way the facts are stored. So in_row_order() writes
"order by" into each such call, over a key that tells the rows apart: the key and day of a snapshot, or every column of an inner table.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import duckdb

BY_ROW = {"sum", "avg", "stddev", "mode", "any_value", "string_agg", "arg_min", "arg_max", "min_by", "max_by"}
BY_POSITION = {"row_number", "ntile", "lag", "lead", "first_value"}


def in_row_order(con: duckdb.DuckDBPyConnection, query: str, snapshot: Sequence[str]) -> str:
    """The same query, whose values no longer depend on the order in which rows arrive. snapshot: the columns that tell the rows of the pivot apart."""
    reply = json.loads(_one(con, "select json_serialize_sql(?)", query))
    if reply["error"]:
        raise ValueError(f"cannot read the query: {reply.get('error_message')}")
    _fix(reply["statements"], [], [], snapshot)
    return _one(con, "select json_deserialize_sql(?::json)", json.dumps(reply))


def _one(con: duckdb.DuckDBPyConnection, sql: str, argument: str) -> str:
    row = con.execute(sql, [argument]).fetchone()
    assert row is not None
    return str(row[0])


def _fix(tree: Any, rows: Sequence[dict], results: Sequence[dict], snapshot: Sequence[str]) -> None:
    """rows: the key of the rows that an aggregate reads. results: that of the rows a window reads, which are the groups if there are any."""
    if isinstance(tree, list):
        for item in tree:
            _fix(item, rows, results, snapshot)
    if not isinstance(tree, dict):
        return
    if tree.get("type") == "SELECT_NODE":
        rows = _key(tree["from_table"], snapshot)
        results = tree["group_expressions"] or rows
    name = str(tree.get("function_name", "")).lower()
    if tree.get("class") == "FUNCTION" and name in BY_ROW:
        _sort(tree["order_bys"]["orders"], tree, rows)
    elif tree.get("class") == "WINDOW" and name in BY_ROW:
        _sort(tree["arg_orders"], tree, results)
    elif tree.get("class") == "WINDOW" and name in BY_POSITION:
        _sort(tree["orders"], tree, results)
    elif tree.get("class") == "WINDOW" and name == "last_value":
        tree["arg_orders"] = [*tree["orders"]]
        _sort(tree["arg_orders"], tree, results)
    for value in tree.values():
        _fix(value, rows, results, snapshot)


def _sort(orders: list[dict], call: dict, key: Sequence[dict]) -> None:
    """Add the key after the order the call has. A distinct call can be sorted only by what it reads, and that is enough."""
    if call["distinct"]:
        key = [] if orders else [a["expression"] for a in call["arguments"]]
    orders += [{"type": "ASCENDING", "null_order": "NULLS_LAST", "expression": k} for k in key]


def _key(source: dict, snapshot: Sequence[str]) -> list[dict]:
    if source["type"] == "JOIN":
        return _key(source["left"], snapshot) + _key(source["right"], snapshot)
    if source["type"] != "SUBQUERY":
        return []
    shown = source["subquery"]["node"]["select_list"]
    names = snapshot if any(c["class"] == "STAR" for c in shown) else [c["alias"] or c["column_names"][-1] for c in shown]
    return [{"class": "COLUMN_REF", "type": "COLUMN_REF", "alias": "", "column_names": [source["alias"], n]} for n in names]
