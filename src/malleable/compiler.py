"""Turn a view's spec into SQL.

The structure of a spec is JSON. The expressions inside it are short SQL fragments. DuckDB's own parser turns each
fragment into a tree, and this module writes new SQL from that tree, so text from a model or a user never reaches the
database as SQL. Anything not listed here (subqueries, other tables, other functions, stars) is refused.

    {"from": "record" | "snapshot" | <spec>, "as_of": "YYYY-MM-DD",
     "joins": [{"as": name, "spec": <spec>, "on": [column, ...], "kind": "left" | "inner"}],
     "columns": ["column" | {"expr": ..., "name": label}], "where": expr,
     "group_by": [expr, ...], "keep_empty_groups": bool, "having": expr,
     "order_by": ["expr desc" | {"expr": ..., "dir": "asc" | "desc"}], "limit": n}

"record" is one row per record, from its newest snapshot. "snapshot" is one row per record and day.
naming.py sets the final names and the form in which columns are stored.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from dataclasses import field as dc_field
from itertools import pairwise
from typing import Any

import duckdb

from .errors import SpecError
from .ordering import in_row_order
from .schema import DAY, HISTORY, UNITS, Schema, wide_sql
from .syntax import Parser, arguments, bare, constant, ident, is_day, listed, literal, storable, walk

KEYS = {"from", "as_of", "joins", "columns", "where", "group_by", "keep_empty_groups", "having", "order_by", "limit"}
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_DEPTH = 4
WIDE = "_wide"  # the pivot a view defines for itself. No view can have this name

COMPARE = {"COMPARE_EQUAL": "=", "COMPARE_NOTEQUAL": "<>", "COMPARE_LESSTHAN": "<", "COMPARE_GREATERTHAN": ">",
           "COMPARE_LESSTHANOREQUALTO": "<=", "COMPARE_GREATERTHANOREQUALTO": ">=",
           "COMPARE_DISTINCT_FROM": "is distinct from", "COMPARE_NOT_DISTINCT_FROM": "is not distinct from"}
LIKE = {"~~": "like", "!~~": "not like", "~~*": "ilike", "!~~*": "not ilike"}
ARITHMETIC = {"+", "-", "*", "/", "//", "%"}
AGGREGATES = {"count", "count_star", "sum", "avg", "min", "max", "median", "mode", "stddev", "string_agg", "any_value",
              "arg_min", "arg_max", "min_by", "max_by", "bool_or", "bool_and"}
WINDOW_ONLY = {"row_number", "rank", "dense_rank", "percent_rank", "ntile", "lag", "lead", "first_value", "last_value"}
TEXT_FUNCTIONS = {"lower", "upper", "trim", "length", "replace", "contains", "starts_with", "ends_with", "concat",
                  "regexp_matches", "regexp_extract", "regexp_replace", "split_part", "substring", "substr", "left", "right"}
OTHER_FUNCTIONS = {"round", "floor", "ceil", "abs", "greatest", "least", "nullif", "if", "date_diff"}
FACT_FUNCTIONS = {"is_percent", "is_dollar", "quote", "filled"}
DAY_FUNCTIONS = {"at", "changed"}
ALLOWED = AGGREGATES - {"count_star"} | WINDOW_ONLY | TEXT_FUNCTIONS | OTHER_FUNCTIONS | FACT_FUNCTIONS | DAY_FUNCTIONS | {"coalesce"}
CASTS = {"DATE", "INTEGER", "INT", "BIGINT", "DOUBLE", "VARCHAR", "TEXT", "BOOLEAN", "FLOAT", "NUMERIC", "DECIMAL"}
SIGNED = {"percent", "amount off"}  # the text of these kinds already shows its % or $
PASSES_ON = {"round", "floor", "ceil", "abs", "trim", "lower", "upper", "replace", "regexp_replace", "regexp_extract", "split_part", "substring",
             "substr", "left", "right", "nullif", "string_agg", "mode", "any_value"}


def not_allowed(function: str) -> str:
    return f"function {function}() is not allowed. Allowed: {listed(ALLOWED)}"


def check_name(name: object) -> str:
    """A column name may be anything a person can read, of any length. DuckDB sets no limit."""
    if not isinstance(name, str) or not name.strip() or re.search(r'["\x00-\x1f\x7f]', name) or not storable(name):
        raise SpecError(f"bad column name {name!r}: a name has at least one character, and no double quotes or line breaks")
    return name.strip()


@dataclass(frozen=True)
class Ref:
    """A name an expression may use. number is set for numeric fields; mixed means the text says more than the number."""
    text: str
    number: str | None = None
    mixed: bool = False
    fact: str | None = None  # the name in the pivot, when the value comes straight from a snapshot
    kind: str | None = None  # as in schema.KINDS; None when it is not known

    @property
    def value(self) -> str:
        return self.number or self.text

    @property
    def shown(self) -> str:
        return self.text if self.mixed or not self.number else self.number


Busy = Set[str]
Sub = Callable[..., str]


@dataclass
class Scope:
    refs: dict[str, Ref]
    as_of: str | None = None
    base: str | None = None  # alias of the pivot row; None when the rows come from another spec
    extra_joins: dict[str, str] = dc_field(default_factory=dict)
    outputs: dict[str, dict] = dc_field(default_factory=dict)  # output column name -> its expression tree
    history: bool = False


def has_window(tree: dict) -> bool:
    return any(n.get("class") == "WINDOW" for n in walk(tree))


def has_aggregate(tree: Any) -> bool:
    if isinstance(tree, list):
        return any(has_aggregate(t) for t in tree)
    if not isinstance(tree, dict) or tree.get("class") == "WINDOW":
        return False
    if tree.get("class") == "FUNCTION" and tree.get("function_name") in AGGREGATES:
        return True
    return any(has_aggregate(v) for v in tree.values())


def split_direction(item: str | dict) -> tuple[str, str]:
    if isinstance(item, dict):
        expr, direction = str(item.get("expr") or ""), str(item.get("dir", "asc")).lower()
        if set(item) - {"expr", "dir"}:
            raise SpecError("an order_by item has only expr and dir")
    else:
        m = re.fullmatch(r"(?is)(.*?)(?:\s+(asc|desc))?(?:\s+nulls\s+last)?", str(item).strip())
        assert m
        expr, direction = m.group(1), (m.group(2) or "asc").lower()
    if direction not in ("asc", "desc"):
        raise SpecError(f"sort direction must be asc or desc, not {direction!r}")
    return expr, direction


def view_sql(con: duckdb.DuckDBPyConnection, schema: Schema, spec: dict, pins: Mapping[str, int], held_at: int | None = None,
             parser: Parser | None = None) -> str:
    """The whole query of a view: the pivot of its pins, then the spec over that pivot, with every sum added up in one order."""
    schema = schema.pinned(pins)
    query = Compiler(schema, parser).compile(spec)
    return f"with {WIDE} as ({wide_sql(schema, pins, held_at)}) {in_row_order(con, query, (schema.key, DAY))}"


class Compiler:
    def __init__(self, schema: Schema, parser: Parser | None = None) -> None:
        self.schema = schema
        self.key = ident(schema.key)
        self.columns = schema.columns
        self.parser = parser or Parser()

    def normalize(self, spec: dict, depth: int = 0) -> dict:
        """One written form per meaning, with empty keys dropped. This is what gets stored."""
        if not isinstance(spec, dict):
            raise SpecError("a spec must be a JSON object")
        if depth > MAX_DEPTH:
            raise SpecError("specs are nested too deeply")
        unknown = set(spec) - KEYS
        if unknown:
            raise SpecError(f"unknown spec keys: {listed(unknown)}. Allowed: {listed(KEYS)}")
        out: dict = {"from": spec.get("from", "record")}
        if isinstance(out["from"], dict):
            out["from"] = self.normalize(out["from"], depth + 1)
        elif out["from"] not in ("record", "snapshot"):
            raise SpecError(f"from must be record, snapshot or a spec, not {out['from']!r}")
        if spec.get("as_of"):
            if not is_day(spec["as_of"]):
                raise SpecError(f"as_of must be a day such as 2026-01-31, not {spec['as_of']!r}")
            if isinstance(out["from"], dict):
                raise SpecError("put as_of inside the inner spec")
            out["as_of"] = spec["as_of"]
        if spec.get("joins"):
            out["joins"] = []
            for j in spec["joins"] if isinstance(spec["joins"], list) else [None]:
                if not isinstance(j, dict) or set(j) - {"as", "spec", "on", "kind"} or not {"as", "spec", "on"} <= set(j):
                    raise SpecError("a join needs as, spec and on, and may have kind")
                on = j["on"] if isinstance(j["on"], list) else []
                if not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", str(j["as"])) or not on or not all(isinstance(c, str) for c in on):
                    raise SpecError("a join's as must be a short lower-case name and on a list of columns")
                if j.get("kind", "left") not in ("left", "inner"):
                    raise SpecError("a join's kind must be left or inner")
                out["joins"].append({"as": j["as"], "spec": self.normalize(j["spec"], depth + 1), "on": j["on"],
                                     "kind": j.get("kind", "left")})
        cols = spec.get("columns")
        if not isinstance(cols, list) or not cols:
            raise SpecError("columns must be a non-empty list")
        out["columns"] = []
        for c in cols:
            c = {"expr": c} if isinstance(c, str) else c
            if not isinstance(c, dict) or not (c.get("name") or c.get("expr")) or set(c) - {"name", "expr", "asked"}:
                raise SpecError(f"a column is a name, {{expr}} or {{name, expr}}, got {c!r}")
            column = {"expr": str(c.get("expr") or c["name"])}
            if c.get("name") or WORD.fullmatch(column["expr"]):
                column = {"name": check_name(c.get("name") or column["expr"]), **column}
            if c.get("asked"):
                column["asked"] = str(c["asked"])
            out["columns"].append(column)
        names = [c["name"].lower() for c in out["columns"] if "name" in c]
        for key in ("where", "having"):
            if spec.get(key):
                out[key] = spec[key]
        if spec.get("group_by"):
            if not isinstance(spec["group_by"], str | list):
                raise SpecError("group_by must be a list of expressions")
            out["group_by"] = [spec["group_by"]] if isinstance(spec["group_by"], str) else list(spec["group_by"])
            if spec.get("keep_empty_groups"):
                out["keep_empty_groups"] = True
        if spec.get("order_by"):
            items = spec["order_by"] if isinstance(spec["order_by"], list) else [spec["order_by"]]
            out["order_by"] = [{"expr": ident(e) if e.lower() in names and not WORD.fullmatch(e) else e, "dir": d}
                               for e, d in map(split_direction, items)]
        if spec.get("limit") is not None:
            if type(spec["limit"]) is not int or not 0 < spec["limit"] <= 1_000_000:
                raise SpecError("limit must be a whole number above 0")
            out["limit"] = spec["limit"]
        return out

    def compile(self, spec: dict) -> str:
        return self._query(self.normalize(spec), top=True)[0]

    # ---- rows

    def _latest(self, as_of: str | None) -> str:
        upto = f" where day <= {literal(as_of)}" if as_of else ""
        return f"(select * from {WIDE} where ({self.key}, day) in (select ({self.key}, max(day)) from {WIDE}{upto} group by {self.key}))"

    def _snapshot_refs(self, alias: str) -> dict[str, Ref]:
        refs = {d: Ref(f"{alias}.{ident(d)}", kind="text") for d in self.schema.fixed}
        for c in self.columns.values():
            number = f"{alias}.{ident(c.name + '__n')}" if c.numeric else None
            refs[c.name] = Ref(f"{alias}.{ident(c.name)}", number, UNITS.get(c.kind, "") is None, c.name, c.kind)
        return refs

    def _query(self, spec: dict, top: bool) -> tuple[str, dict[str, Ref]]:
        source = spec["from"]
        if isinstance(source, dict):
            inner, refs = self._query(source, top=False)
            scope = Scope({n: self._at(r, "p") for n, r in refs.items()})
            from_sql = f"({inner}) p"
        else:
            as_of = spec.get("as_of")
            scope = Scope(self._snapshot_refs("p"), as_of, "p")
            for h in HISTORY:
                scope.refs[h] = Ref(f"h.{h}")
            if source == "record":
                from_sql = self._latest(as_of) + " p"
            else:
                upto = f" where day <= {literal(as_of)}" if as_of else ""
                from_sql = f"(select * from {WIDE}{upto}) p"

        joins = []
        for j in spec.get("joins", []):
            alias = ident("j_" + j["as"])
            inner, refs = self._query(j["spec"], top=False)
            on = []
            for col in j["on"]:
                if col not in refs or col not in scope.refs:
                    raise SpecError(f"join {j['as']}: {col!r} must be a column on both sides")
                on.append(f"{scope.refs[col].value} = {self._at(refs[col], alias).value}")
            for n, r in refs.items():
                scope.refs[f"{j['as']}.{n}"] = self._at(r, alias)
            joins.append(f"{j['kind']} join ({inner}) {alias} on {' and '.join(on)}")

        columns = []
        for c in spec["columns"]:
            tree = self.parser.tree(c["expr"])
            columns.append((c["name"], tree))
        for name, tree in columns:
            if bare(tree) != name:
                scope.outputs[name] = tree

        names = {c["name"].lower() for c in spec["columns"]}
        groups = [self.parser.tree(g) for g in spec.get("group_by", [])]
        grouped = bool(groups) or any(has_aggregate(t) for _, t in columns)
        where: list[str] = []
        qualify: list[str] = []
        if spec.get("where"):
            for part in self._conjuncts(self.parser.tree(spec["where"])):
                if has_aggregate(part):
                    raise SpecError("where cannot use aggregates over groups; use having")
                (qualify if has_window(part) else where).append(self._sql(part, scope))
        if qualify and grouped:
            raise SpecError("window functions in where do not work with group_by; put them in an inner spec")

        group_sql: list[str] = []
        keys: list[str] = []
        for g in groups:
            g = self._resolve_output(g, scope)
            ref = self._ref(g, scope) if bare(g) else None
            shown = ref.shown if ref else self._sql(g, scope)
            keys.append(shown)
            group_sql.append(shown)
            if ref and ref.value != shown:
                group_sql.append(ref.value)
            if not spec.get("keep_empty_groups"):
                where.append(f"{shown} is not null")

        select: list[str] = []
        out_refs: dict[str, Ref] = {}
        for name, tree in columns:
            ref = self._ref(tree, scope) if bare(tree) in scope.refs else self._on_day(tree, scope)
            shown = ref.shown if ref else self._sql(tree, scope, {name})
            select.append(f"{shown} as {ident(name)}")
            numeric = ident(name) if ref and ref.number else None
            hidden = ref is not None and ref.value != shown and not top
            if ref and hidden:
                twin = name + "__n"
                while twin.lower() in names:
                    twin += "_"
                names.add(twin.lower())
                numeric = ident(twin)
                select.append(f"{ref.value} as {numeric}")
            out_refs[name] = Ref(ident(name), numeric, hidden, kind=ref.kind if ref else self._kind(tree, scope, {name}))

        having = []
        if spec.get("having"):
            if not grouped:
                raise SpecError("having needs group_by; use where")
            having.append(self._sql(self.parser.tree(spec["having"]), scope, prefer_outputs=True))

        order = []
        for o in spec.get("order_by", []):
            tree = self.parser.tree(o["expr"])
            order.append(f"{self._sql(tree, scope, prefer_outputs=True)} {o['dir']} nulls last")
        if grouped:
            order += [f"{k} asc nulls last" for k in keys]
        elif scope.base:
            order += [f"p.{self.key} asc", "p.day asc"]
        else:
            order += [f"{i} asc nulls last" for i in range(1, len(select) + 1)]

        joins = list(scope.extra_joins.values()) + joins
        sql = f"select {', '.join(select)} from {' '.join([from_sql, *joins])}"
        if where:
            sql += " where " + " and ".join(where)
        if group_sql:
            sql += " group by " + ", ".join(dict.fromkeys(group_sql))
        if having:
            sql += " having " + having[0]
        if qualify:
            sql += " qualify " + " and ".join(qualify)
        if (top or spec.get("limit")) and order:
            sql += " order by " + ", ".join(dict.fromkeys(order))
        if spec.get("limit"):
            sql += f" limit {spec['limit']}"
        return sql, out_refs

    @staticmethod
    def _at(ref: Ref, alias: str) -> Ref:
        return Ref(f"{alias}.{ref.text}", f"{alias}.{ref.number}" if ref.number else None, ref.mixed, kind=ref.kind)

    @staticmethod
    def _conjuncts(tree: dict) -> list[dict]:
        if tree.get("type") == "CONJUNCTION_AND":
            return [p for c in tree["children"] for p in Compiler._conjuncts(c)]
        return [tree]

    # ---- names

    def _resolve_output(self, tree: dict, scope: Scope) -> dict:
        name = bare(tree)
        return scope.outputs[name] if name and name not in scope.refs and name in scope.outputs else tree

    def _ref(self, tree: dict, scope: Scope) -> Ref:
        name = bare(tree) or ""
        ref = scope.refs.get(name) or scope.refs.get(name.lower())
        if ref is None:
            raise SpecError(f"unknown column {name!r}. Known: {listed(scope.refs)}")
        if ref.text.startswith("h."):
            upto = f" where day <= {literal(scope.as_of)}" if scope.as_of else ""
            scope.extra_joins["h"] = (f"left join (select {self.key}, count(*) as snapshots, min(day) as first_day, max(day) as last_day "
                                      f"from {WIDE}{upto} group by {self.key}) h on h.{self.key} = p.{self.key}")
        return ref

    def _fact(self, tree: dict, scope: Scope, function: str) -> Ref:
        ref = self._ref(tree, scope) if bare(tree) else None
        if ref is None or ref.fact is None:
            raise SpecError(f"{function}() takes one of the store's columns: {listed(self.columns)}")
        return ref

    # ---- expressions

    def _sql(self, t: dict, scope: Scope, busy: Busy = frozenset(), prefer_outputs: bool = False, text: bool = False) -> str:
        """SQL for one tree. busy guards an output name that uses itself; text asks for a field's text, not its number."""
        def sub(x: dict, text: bool = False) -> str:
            return self._sql(x, scope, busy, prefer_outputs, text)

        kind = t["class"]
        if kind == "COLUMN_REF":
            name = bare(t) or ""
            is_output = name in scope.outputs and name not in busy
            if is_output and (prefer_outputs or name not in scope.refs):
                return "(" + self._sql(scope.outputs[name], scope, set(busy) | {name}, False, text) + ")"
            ref = self._ref(t, scope)
            return ref.text if text else ref.value
        if kind == "CONSTANT":
            lit = t["literal"]
            if lit["kind"] == "STRING":
                return literal(lit["text"])
            if lit["kind"] == "NULL_LITERAL":
                return "null"
            if lit["kind"] in ("INTEGER", "NUMERIC", "BOOLEAN") and re.fullmatch(r"-?[0-9.eE+-]+|true|false", lit["text"]):
                return lit["text"]
            raise SpecError(f"constant not allowed: {lit}")
        if kind == "COMPARISON":
            return self._compare(t, scope, busy, sub)
        if kind == "CONJUNCTION":
            word = " and " if t["type"] == "CONJUNCTION_AND" else " or "
            return "(" + word.join(sub(c) for c in t["children"]) + ")"
        if kind == "BETWEEN":
            for end in (t["lower"], t["upper"]):
                self._comparable(t["input"], end, "BETWEEN", scope, busy)
            as_text = self._is_string(t["lower"])
            sql = f"({sub(t['input'], as_text)} between {sub(t['lower'])} and {sub(t['upper'])})"
            return self._same_unit([t["input"], t["lower"], t["upper"]], sql, scope, busy)
        if kind == "CASE":
            whens = "".join(f" when {sub(c['when_expr'])} then {sub(c['then_expr'], text)}" for c in t["case_checks"])
            return f"(case{whens} else {sub(t['else_expr'], text)} end)"
        if kind == "CAST":
            target = t["type_expr"]["type_name"].upper()
            if target not in CASTS or t["type_expr"].get("children"):
                raise SpecError(f"cast to {target} is not allowed. Allowed: {listed(CASTS)}")
            return f"cast({sub(t['child'], target in ('VARCHAR', 'TEXT'))} as {target})"
        if kind == "OPERATOR":
            kids = t["children"]
            if t["type"] in ("OPERATOR_IS_NULL", "OPERATOR_IS_NOT_NULL"):
                return f"({sub(kids[0], True)} is {'not ' if 'NOT' in t['type'] else ''}null)"
            if t["type"] == "OPERATOR_NOT":
                return f"(not {sub(kids[0])})"
            if t["type"] == "OPERATOR_COALESCE":
                as_text = text or any(self._is_string(k) for k in kids)
                return "coalesce(" + ", ".join(sub(k, as_text) for k in kids) + ")"
            if t["type"] in ("COMPARE_IN", "COMPARE_NOT_IN"):
                for k in kids[1:]:
                    self._comparable(kids[0], k, "COMPARE_EQUAL", scope, busy)
                as_text = any(self._is_string(k) for k in kids[1:])
                word = "in" if t["type"] == "COMPARE_IN" else "not in"
                return f"({sub(kids[0], as_text)} {word} ({', '.join(sub(k) for k in kids[1:])}))"
            raise SpecError(f"operator not allowed: {t['type']}")
        if kind == "FUNCTION":
            return self._function(t, scope, sub, busy, text)
        if kind == "WINDOW":
            return self._window(t, scope, sub)
        raise SpecError(f"not allowed in an expression: {t.get('type', kind).lower()}")

    @staticmethod
    def _is_string(t: dict) -> bool:
        return bool(t["class"] == "CONSTANT" and t["literal"]["kind"] == "STRING")

    def _function(self, t: dict, scope: Scope, sub: Sub, busy: Busy, text: bool) -> str:
        name, args = t["function_name"].lower(), arguments(t)
        if name in LIKE and len(args) == 2:
            return f"({sub(args[0], True)} {LIKE[name]} {sub(args[1], True)})"
        if name in ARITHMETIC and t["is_operator"]:
            if len(args) == 1:
                return f"({name}{sub(args[0])})"
            divisor = f"nullif({sub(args[1])}, 0)" if name in ("/", "//", "%") else sub(args[1])
            sql = f"({sub(args[0])} {name} {divisor})"
            return self._same_unit(args, sql, scope, busy) if name == "-" and self._amounts_off(args, scope, busy) else sql
        if name in ("||", "concat"):
            self._refuse_second_sign(t, scope, busy)
        if name == "||":
            return "(" + " || ".join(sub(a, True) for a in args) + ")"
        if name in FACT_FUNCTIONS:
            if name == "filled":
                if not args:
                    raise SpecError("filled() takes one or more columns")
                return "(" + " + ".join(f"({self._fact(a, scope, name).text} is not null)::int" for a in args) + ")"
            if len(args) != 1:
                raise SpecError(f"{name}() takes one column")
            ref = self._fact(args[0], scope, name)
            if name == "quote":
                return f"p.{ident(str(ref.fact) + '__q')}"
            return f"({ref.text} is not null and {'' if name == 'is_percent' else 'not '}contains({ref.text}, '%'))"
        if name in DAY_FUNCTIONS:
            return self._day_function(name, t, scope, text)
        if name in AGGREGATES:
            def inside(x: dict, text: bool = False) -> str:  # inside an aggregate a name is the field, never the output column
                return self._sql(x, scope, busy, False, text)
            as_text = name in ("string_agg", "mode", "any_value") or (name == "count" and not t["distinct"])
            inner = [inside(a, as_text) for a in args]
            orders = t["order_bys"]["orders"]
            if name == "string_agg" and len(inner) == 1:
                inner.append("', '")
            body = "*" if name == "count_star" else ("distinct " if t["distinct"] else "") + ", ".join(inner)
            if orders:
                body += " order by " + ", ".join(self._order(o, lambda x: inside(x, as_text)) for o in orders)
            elif name == "string_agg":
                body += " order by " + inner[0]
            out = f"{'count' if name == 'count_star' else name}({body})"
            return out + (f" filter (where {inside(t['filter'])})" if t["filter"] else "")
        if name in TEXT_FUNCTIONS or name in OTHER_FUNCTIONS:
            if t["filter"] or t["distinct"] or t["order_bys"]["orders"]:
                raise SpecError(f"{name}() cannot use distinct, filter or order by")
            sql = f"{ident(name) if name in ('left', 'right') else name}({', '.join(sub(a, name in TEXT_FUNCTIONS) for a in args)})"
            return self._same_unit(args, sql, scope, busy) if name in ("greatest", "least") else sql
        raise SpecError(not_allowed(name))

    def _day_function(self, name: str, t: dict, scope: Scope, text: bool) -> str:
        """at(column, day): the record's value on that day. changed(column): its snapshots hold two or more different values."""
        args = arguments(t)
        if not args or not scope.base:
            raise SpecError(f"{name}() works only on record or snapshot rows")
        if on_day := self._on_day(t, scope):
            return on_day.text if text else on_day.value
        ref = self._fact(args[0], scope, name)
        if len(args) != 1:
            raise SpecError("changed() takes one column")
        alias = "c_" + str(ref.fact)
        upto = f" where day <= {literal(scope.as_of)}" if scope.as_of else ""
        scope.extra_joins[alias] = (f"left join (select {self.key}, count(distinct {ident(str(ref.fact))}) as n__values from {WIDE}{upto} "
                                    f"group by {self.key}) {alias} on {alias}.{self.key} = p.{self.key}")
        return f"({alias}.n__values > 1)"

    def _on_day(self, t: dict, scope: Scope) -> Ref | None:
        """The value at(field, day) reads, or None when t is anything else."""
        if t["class"] != "FUNCTION" or t["function_name"].lower() != "at" or not scope.base:
            return None
        args = arguments(t)
        if len(args) != 2 or not self._is_string(args[1]) or not is_day(args[1]["literal"]["text"]):
            raise SpecError("at() takes a column and a day in quotes, such as at(price, '2026-12-25')")
        ref, day = self._fact(args[0], scope, "at"), args[1]["literal"]["text"]
        alias = "at_" + day.replace("-", "")
        scope.extra_joins[alias] = f"left join {self._latest(day)} {alias} on {alias}.{self.key} = p.{self.key}"
        stem = str(ref.fact)
        return Ref(f"{alias}.{ident(stem)}", f"{alias}.{ident(stem + '__n')}" if ref.number else None, ref.mixed, kind=ref.kind)

    # ---- kinds and units

    def _inside(self, t: dict, scope: Scope, busy: Busy) -> tuple[dict, Busy]:
        """What a name of an output column stands for."""
        name = bare(t)
        while name and name not in scope.refs and name in scope.outputs and name not in busy:
            t, busy = scope.outputs[name], {*busy, name}
            name = bare(t)
        return t, busy

    def _value(self, t: dict, scope: Scope) -> Ref | None:
        """The field a tree reads as it is, now or on a day."""
        return self._ref(t, scope) if bare(t) else self._on_day(t, scope)

    def _kind(self, t: dict, scope: Scope, busy: Busy = frozenset()) -> str | None:
        """The kind of value, as in schema.KINDS. None when it is not known, or when an amount off has lost its unit."""
        t, busy = self._inside(t, scope, busy)
        if bare(t) and bare(t) in busy and bare(t) not in scope.refs:
            return None
        if ref := self._value(t, scope):
            return ref.kind
        if t["class"] == "CAST":
            kind = self._kind(t["child"], scope, busy)
            return "text" if t["type_expr"]["type_name"].upper() in ("VARCHAR", "TEXT") else kind if kind in UNITS else None
        if t["type"] == "OPERATOR_COALESCE":
            return "text" if any(self._is_string(k) for k in t["children"]) else self._kind(t["children"][0], scope, busy)
        if t["class"] == "FUNCTION" and t["arguments"]:
            name = t["function_name"].lower()
            kind = self._kind(arguments(t)[0], scope, busy) if name in ("round", "floor", "ceil", "abs", "min", "max", "avg", "median") else None
            return None if kind == "amount off" and name in AGGREGATES else kind
        return None

    def _comparable(self, a: dict, b: dict, how: str, scope: Scope, busy: Busy) -> None:
        """Refuse a comparison that can only be wrong: a number with words, or two different units."""
        equal = how in ("COMPARE_EQUAL", "COMPARE_NOTEQUAL", "COMPARE_DISTINCT_FROM", "COMPARE_NOT_DISTINCT_FROM")
        for field, value in ((a, b), (b, a)):
            kind, given = self._kind(field, scope, busy), constant(value)
            if kind is None or given is None or value["literal"]["kind"] == "NULL_LITERAL":
                continue
            what = self._say(field)
            if kind in UNITS and self._is_string(value):
                if equal and kind in SIGNED and re.search(r"[%$]", given):
                    continue
                raise SpecError(f"{what} is a number: compare it with a number and no quotes, such as 25, not {given!r}. For an empty value use is null")
            if kind == "yes/no" and (not self._is_string(value) or given not in ("yes", "no")):
                raise SpecError(f"{what} holds 'yes', 'no' or nothing: compare it with 'yes' or 'no', not {given!r}. For an empty value use is null")
            if kind == "text" and not self._is_string(value):
                raise SpecError(f"{what} holds text: put the value in quotes, '{given}'")
        left, right = self._kind(a, scope, busy), self._kind(b, scope, busy)
        if left is None or right is None or constant(a) is not None or constant(b) is not None:
            return
        units = {UNITS.get(left, "text"), UNITS.get(right, "text")}
        if len(units) > 1 and (None not in units or units & {"text", "days", "number"}):
            raise SpecError(f"{self._say(a)} ({left}) and {self._say(b)} ({right}) cannot be compared: they hold different things")

    @staticmethod
    def _say(t: dict) -> str:
        return next((name for n in walk(t) if (name := bare(n))), "this")

    def _compare(self, t: dict, scope: Scope, busy: Busy, sub: Sub) -> str:
        left, right, how = t["left"], t["right"], t["type"]
        self._comparable(left, right, how, scope, busy)
        as_text = self._is_string(left) or self._is_string(right)
        kinds = [self._kind(x, scope, busy) for x in (left, right)]
        equal = COMPARE[how] in ("=", "<>") or "distinct" in COMPARE[how]
        if equal and "amount off" in kinds and set(kinds) <= SIGNED:
            as_text = as_text or all(self._value(self._inside(x, scope, busy)[0], scope) for x in (left, right))
        sql = f"({sub(left, as_text)} {COMPARE[how]} {sub(right, as_text)})"
        return sql if as_text else self._same_unit([left, right], sql, scope, busy, how)

    def _amounts_off(self, trees: list[dict], scope: Scope, busy: Busy) -> bool:
        return all(self._kind(x, scope, busy) == "amount off" for x in trees)

    def _unit(self, t: dict, scope: Scope, busy: Busy) -> str | None:
        """SQL for the unit of a value: % or $, or empty when the value is. None when it has no unit."""
        kind = self._kind(t, scope, busy)
        if kind not in UNITS:
            return None
        if kind != "amount off":
            return literal(str(UNITS[kind]))
        t, busy = self._inside(t, scope, busy)
        if ref := self._value(t, scope):
            has = [f"contains({ref.text}, {literal(sign)})" for sign in "%$"]
            return f"(case when {has[0]} and {has[1]} then '?' when {has[0]} then '%' when {has[1]} then '$' end)"
        return self._unit(t["child"] if t["class"] == "CAST" else t["children"][0] if t["class"] == "OPERATOR" else arguments(t)[0], scope, busy)

    def _same_unit(self, trees: list[dict], sql: str, scope: Scope, busy: Busy, how: str = "") -> str:
        """sql, but only between amounts off in one unit: 10% is neither more nor less than $10."""
        if not any(self._kind(x, scope, busy) == "amount off" for x in trees):
            return sql
        units = [u for x in trees if (u := self._unit(x, scope, busy))]
        if len(units) < 2:
            return sql
        differ = "(" + " or ".join(f"coalesce({units[0]} <> {u}, false)" for u in units[1:]) + ")"
        other = {"COMPARE_EQUAL": "false", "COMPARE_NOT_DISTINCT_FROM": "false", "COMPARE_NOTEQUAL": "true", "COMPARE_DISTINCT_FROM": "true"}
        return f"(case when {differ} then {other.get(how, 'null')} else {sql} end)"

    def _refuse_second_sign(self, t: dict, scope: Scope, busy: Busy) -> None:
        arms = self._arms(t)
        for a, b in pairwise(arms):
            for value, sign, edge in ((a, b, r"^\s*[%$]"), (b, a, r"[%$]\s*$")):
                if (field := self._signed(value, scope, busy)) and self._ends_in_sign(sign, edge):
                    raise SpecError(f"{field} already shows its own % or $, such as 30% or $41: use {field} as it is and add no sign")

    @staticmethod
    def _arms(t: dict) -> list[dict]:
        joins = t["class"] == "FUNCTION" and t["function_name"].lower() in ("||", "concat")
        return [arm for a in arguments(t) for arm in Compiler._arms(a)] if joins else [t]

    @staticmethod
    def _results(t: dict) -> list[dict]:
        """The trees one of which is the value of t."""
        if t["class"] == "CASE":
            return [r for x in (*(c["then_expr"] for c in t["case_checks"]), t["else_expr"]) if x for r in Compiler._results(x)]
        return [r for x in t["children"] for r in Compiler._results(x)] if t["type"] == "OPERATOR_COALESCE" else [t]

    def _ends_in_sign(self, t: dict, edge: str) -> bool:
        found = []
        for r in self._results(t):
            arms = self._arms(r)
            found.append(arms[0] if edge.startswith("^") else arms[-1])
        return any(self._is_string(x) and re.search(edge, x["literal"]["text"]) for x in found)

    def _signed(self, t: dict, scope: Scope, busy: Busy) -> str | None:
        """The field whose written value, sign and all, reaches the text of t."""
        t, busy = self._inside(t, scope, busy)
        if bare(t) and bare(t) in busy and bare(t) not in scope.refs:
            return None
        if ref := self._value(t, scope):
            return self._say(t) if ref.kind in SIGNED else None
        inner = [r for r in self._results(t) if r is not t]
        if t["class"] == "CAST":
            inner = [t["child"]]
        elif t["class"] == "FUNCTION" and t["function_name"].lower() in PASSES_ON:
            inner = arguments(t)[:1]
        elif len(arms := self._arms(t)) > 1 or arms[0] is not t:
            inner = arms
        return next((f for x in inner if (f := self._signed(x, scope, busy))), None)

    def _window(self, t: dict, scope: Scope, sub: Sub) -> str:
        name = t["function_name"].lower()
        if name not in AGGREGATES | WINDOW_ONLY:
            raise SpecError(f"window function {name}() is not allowed")
        if (t["start"], t["end"]) != ("UNBOUNDED_PRECEDING", "CURRENT_ROW_RANGE") or t["exclude_clause"] != "NO_OTHER":
            raise SpecError("window frames (rows between ...) are not allowed")
        args = [sub(a["expression"]) for a in t["arguments"]]
        body = "*" if name == "count_star" else ("distinct " if t["distinct"] else "") + ", ".join(args)
        call = f"{'count' if name == 'count_star' else name}({'' if name in WINDOW_ONLY and not args else body})"
        if t["filter_expr"]:
            call += f" filter (where {sub(t['filter_expr'])})"
        over = []
        if t["partitions"]:
            over.append("partition by " + ", ".join(sub(p) for p in t["partitions"]))
        orders = [self._order(o, sub) for o in t["orders"]]
        if name in ("row_number", "lag", "lead", "first_value", "ntile") and scope.base:
            orders += [o for o in (f"p.{self.key}", "p.day") if o not in orders]
        if orders:
            over.append("order by " + ", ".join(orders))
        return f"{call} over ({' '.join(over)})"

    @staticmethod
    def _order(o: dict, sub: Callable[[dict], str]) -> str:
        return sub(o["expression"]) + (" desc" if o["type"] == "DESCENDING" else "") + " nulls last"
