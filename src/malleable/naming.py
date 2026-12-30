"""Column names. The compiler sets every name; the model's name is only a label inside its own spec.

A stored column keeps what it is apart from what it is called:
    {"source": {"field": "price"} or {"expr": "round(avg(price), 2)"}, "canonical": "avg_price", "alias": "typical", "asked": "called typical"}
source     the store's column, or the calculation written out in full. {"field": "price", "expr": "cost"} is the column price
           read through an inner spec that labels it cost.
canonical  the default name of the source. It depends on nothing else.
alias      the name the view shows. It is the canonical name unless the user asked for another.
asked      the user's words that gave the alias. Only an asked alias has it.
labelled() turns a stored spec back into the {name, expr} form that the compiler and the model read. Inner specs always have
that form; their names are labels nobody sees.

A spec comes with the user's request, or it is written by hand (request None). With a request, the spec is a model's work: only names
the request gives count. In a spec written by hand every name is the user's own.

A column's alias is the first of these that applies:
1. Asked: the request text gives the name. wording.py reads the text. The name is kept as the user wrote it.
2. Carried: on an edit, a column whose meaning is unchanged keeps the name people have been reading. Meaning is the
   calculation, without rounding or casts. A filter on the whole table does not change it.
3. Default: the canonical name, from the pattern below. It is never cut, numbered or changed in any other way.
Clashes: when two columns would show one name, nothing is stored and the user is asked (NameQuestion). A label in the spec never
settles a clash, and the question never goes back to the model. check_names() holds every write to these rules once more.

Default patterns. <x> is the default name of the part inside.
    column, dimension or key         its own name
    round(x), cast(x)                <x>; a rounded plain field is <field>_rounded
    count(*)                         count_records, count_snapshots for snapshots, count_<group>s over a grouped spec
    count(field)                     count_<field>; the same for count(*) filter (where field is not null)
    count(distinct field)            count_distinct_<field>; count(distinct <key>) is count_records
    avg, sum, min, max, median, ...  <function>_<x>; string_agg is list_<x>
    aggregate with a filter          <aggregate>_where_<condition>. Left out of the name when it only picks the field's own
                                     usable values: field is not null, or is_percent(field)
    sum(case when c then 1 else 0)   the same as count(*) filter (where c); likewise for any aggregate of "case when c then x"
    arg_min(x, y), arg_max(x, y)     <x>_at_min_<y>, <x>_at_max_<y>
    window functions                 <function>_<x>_by_<sort>[_desc]_within_<partition>; count(*) is count_records, as above
    x = v, <>, <, <=, >, >=          <x>_is_<v>, _is_not_, _under_, _at_most_, _over_, _at_least_
    between, in, like                <x>_from_<a>_to_<b>, <x>_in_<a>_<b>, <x>_like_<v>
    x is not null, x is null         has_<x>, no_<x>; "not" swaps the two
    and, or, not                     <x>_and_<y>, <x>_or_<y>, not_<x>
    yes/no case                      the name of its condition, or not_<condition> when the answers are swapped
    any other case                   case_<fields it uses>
    + - * / // %                     <x>_plus_<y>, _minus_, _times_, _divided_by_, _whole_divided_by_, _modulo_
    coalesce(x, y)                   <x>_or_<y>
    at(field, day)                   <field>_on_<YYYY_MM_DD>
    changed, is_percent, is_dollar,  <field>_changed, _is_percent, _is_dollar, _quote
      quote
    contains, starts_with, ends_with <x>_contains_<v>, _starts_with_, _ends_with_
    any other function               <function>_<arguments>
    a column of a joined spec        its own default name, then _within_<groups> if grouped, or _on_<day> if as of a day
A number is named by its value: 100 and 100.0 are the same.
"""
from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal
from functools import partial
from typing import Any

from .compiler import AGGREGATES, LIKE, WORD, has_aggregate
from .errors import NameQuestion, SpecError
from .schema import HISTORY, Schema
from .syntax import Parser, arguments, bare, constant, ident, walk
from .wording import asked, heading, slug

COMPARE = {"COMPARE_EQUAL": "is", "COMPARE_NOTEQUAL": "is_not", "COMPARE_LESSTHAN": "under", "COMPARE_GREATERTHAN": "over",
           "COMPARE_LESSTHANOREQUALTO": "at_most", "COMPARE_GREATERTHANOREQUALTO": "at_least",
           "COMPARE_DISTINCT_FROM": "is_not", "COMPARE_NOT_DISTINCT_FROM": "is"}
FLIPPED = {"COMPARE_LESSTHAN": "COMPARE_GREATERTHAN", "COMPARE_GREATERTHAN": "COMPARE_LESSTHAN",
           "COMPARE_LESSTHANOREQUALTO": "COMPARE_GREATERTHANOREQUALTO", "COMPARE_GREATERTHANOREQUALTO": "COMPARE_LESSTHANOREQUALTO"}
ARITHMETIC = {"+": "plus", "-": "minus", "*": "times", "/": "divided_by", "//": "whole_divided_by", "%": "modulo"}
SUFFIX = {"changed", "is_percent", "is_dollar", "quote"}
INFIX = {"contains", "starts_with", "ends_with"}
FUNCTION_WORDS = {"string_agg": "list", "count_star": "count"}
PICK = {"arg_min": "min", "min_by": "min", "arg_max": "max", "max_by": "max"}
TRUE, FALSE = {"yes", "true", "1", "t"}, {"no", "false", "0", "f"}
BY_HAND = "named in a spec written by hand"


def plural(noun: str) -> str:
    if re.search(r"[^aeiou]y$", noun):
        return noun[:-1] + "ies"
    return noun + ("es" if noun.endswith("s") else "s")


# ---- what a column means

def number(tree: dict) -> str | None:
    """A number constant in its shortest spelling."""
    if tree.get("class") != "CONSTANT" or tree["literal"]["kind"] not in ("INTEGER", "NUMERIC"):
        return None
    value = Decimal(tree["literal"]["text"])
    return format(value.to_integral_value() if value == value.to_integral_value() else value.normalize(), "f")


def is_null(tree: dict | None) -> bool:
    return tree is None or (tree.get("class") == "CONSTANT" and tree["literal"]["kind"] == "NULL_LITERAL")


def conjuncts(tree: dict | None) -> list[dict]:
    if tree is None:
        return []
    return [p for c in tree["children"] for p in conjuncts(c)] if tree["type"] == "CONJUNCTION_AND" else [tree]


Sub = Callable[[Any], str]


class Meaning:
    """Default names for one spec's expressions. exact=True gives the full meaning instead, used to compare two columns."""

    def __init__(self, spec: dict, schema: Schema, parser: Parser) -> None:
        self.parser = parser
        self.refs: dict[str, tuple[str, str]]
        self.columns: dict[str, tuple[str, str]] = {}
        self.group: str
        self.row: str
        self.key = schema.key
        source, known = spec["from"], (*schema.fixed, *HISTORY, *schema.columns)
        self.keys = [parser.tree(g) for g in spec.get("group_by", [])]
        if isinstance(source, dict):
            inner = Meaning(source, schema, parser)
            self.refs = inner.columns
            self.origin = {n: f for n, t in inner.trees if n and (f := inner.field(t))}
            self.row = inner.group
        else:
            self.refs = {n: (n, n) for n in known}
            self.origin = {label: name for label, (name, _) in self.refs.items()}
            self.row = "records" if source == "record" else "snapshots"
        self.fields = {label for label, (name, _) in self.refs.items() if name in known}
        for j in spec.get("joins", []):
            inner = Meaning(j["spec"], schema, parser)
            for label, (name, exact) in inner.columns.items():
                where = f" [{j['spec'].get('where', '')}]"
                if inner.keys and label not in inner.key_labels:
                    end = "_within_" + "_".join(inner.say(k) for k in inner.keys)
                    name, exact = name + end, exact + end + where
                elif j["spec"].get("as_of") and label != schema.key:
                    end = "_on_" + slug(j["spec"]["as_of"])
                    name, exact = name + end, exact + end + where
                self.refs[f"{j['as']}.{label}"] = (name, exact)
        self.trees: list[tuple[str | None, dict]]
        self.trees = trees = [(c.get("name"), parser.tree(c["expr"])) for c in spec["columns"]]
        self.outputs = {n: t for n, t in trees if n and bare(t) != n}
        self.columns = {n: (self.say(t, busy=(n,)), self.say(t, True, (n,))) for n, t in trees if n}
        said = {self.say(k) for k in self.keys}
        self.key_labels: set[str] = {n for n, (name, _) in self.columns.items() if name in said}
        grouped = bool(self.keys) or any(has_aggregate(t) for _, t in trees)
        self.group = "_".join(plural(self.say(k)) for k in self.keys) if self.keys else "rows" if grouped else self.row

    def field(self, tree: dict) -> str | None:
        """The store's column an expression is, or None when it is a calculation or comes from a join."""
        name = bare(tree)
        return (self.origin.get(name) or self.origin.get(name.lower())) if name else None

    def default(self, tree: dict, label: str | None) -> str:
        busy = (label,) if label else ()
        name = re.sub(r"_+", "_", self.say(tree, busy=busy)).strip("_")
        return name if name[0].isalpha() else "value_" + name

    def say(self, t: dict, exact: bool = False, busy: tuple = ()) -> str:
        def sub(x: Any) -> str:
            return self.say(x, exact, busy)

        kind = t["class"]
        if kind == "COLUMN_REF":
            name = str(bare(t))
            if name in self.outputs and name not in self.refs and name not in busy:
                return self.say(self.outputs[name], exact, (*busy, name))
            known = self.refs.get(name) or self.refs.get(name.lower())
            return known[exact] if known else slug(name)
        if kind == "CONSTANT":
            text = number(t) or str(constant(t))
            return repr(text) if exact else slug(text)
        if kind == "CAST":
            return sub(t["child"])
        if kind == "COMPARISON":
            left, right, op = t["left"], t["right"], t["type"]
            if constant(left) is not None and constant(right) is None:
                left, right, op = right, left, FLIPPED.get(op, op)
            return f"{sub(left)}_{COMPARE[op]}_{sub(right)}"
        if kind == "CONJUNCTION":
            return self._group(("_and_" if t["type"] == "CONJUNCTION_AND" else "_or_").join(sub(c) for c in t["children"]), exact)
        if kind == "BETWEEN":
            return f"{sub(t['input'])}_from_{sub(t['lower'])}_to_{sub(t['upper'])}"
        if kind == "CASE":
            return self._case(t, exact, sub)
        if kind == "OPERATOR":
            kids = [sub(k) for k in t["children"]]
            if t["type"] == "OPERATOR_IS_NOT_NULL":
                return "has_" + kids[0]
            if t["type"] == "OPERATOR_IS_NULL":
                return "no_" + kids[0]
            if t["type"] == "OPERATOR_NOT":
                return self._not(t["children"][0], sub)
            if t["type"] == "OPERATOR_COALESCE":
                return self._group("_or_".join(kids), exact)
            return f"{kids[0]}_{'not_in' if 'NOT' in t['type'] else 'in'}_{'_'.join(kids[1:])}"
        if kind == "WINDOW":
            return self._window(t, sub)
        if kind == "FUNCTION":
            return self._function(t, exact, sub)
        return slug(str(t.get("type", kind)))

    @staticmethod
    def _not(t: dict, sub: Sub) -> str:
        opposite = {"OPERATOR_IS_NULL": "has_", "OPERATOR_IS_NOT_NULL": "no_"}.get(t["type"])
        return f"{opposite}{sub(t['children'][0])}" if opposite else "not_" + sub(t)

    @staticmethod
    def _group(text: str, exact: bool) -> str:
        return f"({text})" if exact else text

    def _case(self, t: dict, exact: bool, sub: Sub) -> str:
        checks, other = t["case_checks"], t["else_expr"]
        if len(checks) == 1:
            then = (constant(checks[0]["then_expr"]) or "").lower()
            otherwise = "" if is_null(other) else (constant(other) or "?").lower()
            if then in TRUE and otherwise in FALSE | {""}:
                return sub(checks[0]["when_expr"])
            if then in FALSE and otherwise in TRUE | {""}:
                return self._not(checks[0]["when_expr"], sub)
        if exact:
            whens = "; ".join(f"{sub(c['when_expr'])}: {sub(c['then_expr'])}" for c in checks)
            return f"case({whens}; {'null' if is_null(other) else sub(other)})"
        used = dict.fromkeys(self._used([[c["when_expr"], c["then_expr"]] for c in checks] + [other]))
        return "_".join(["case", *used])

    def _used(self, node: Any) -> list[str]:
        if isinstance(node, list):
            return [n for x in node for n in self._used(x)]
        if not isinstance(node, dict):
            return []
        if node.get("class") == "COLUMN_REF":
            return [self.say(node)]
        return [n for v in node.values() for n in self._used(v)]

    def _window(self, t: dict, sub: Sub) -> str:
        name = t["function_name"].lower()
        parts = [FUNCTION_WORDS.get(name, name), *(["distinct"] if t["distinct"] else []), *map(sub, arguments(t))]
        if name == "count_star":
            parts.append(self.row)
        if t["filter_expr"]:
            parts += ["where", sub(t["filter_expr"])]
        if t["orders"]:
            parts.append("by")
            parts += [sub(o["expression"]) + "_desc" * (o["type"] == "DESCENDING") for o in t["orders"]]
        if t["partitions"]:
            parts += ["within", *map(sub, t["partitions"])]
        return "_".join(parts)

    def _function(self, t: dict, exact: bool, sub: Sub) -> str:
        name, args = t["function_name"].lower(), arguments(t)
        if name in AGGREGATES:
            return self._aggregate(name, args, t, exact, sub)
        if name == "round" and args:
            return sub(args[0]) + ("_rounded" if bare(args[0]) in self.fields else "")
        if name in ARITHMETIC and t["is_operator"]:
            if len(args) == 1:
                return "minus_" + sub(args[0])
            return self._group(f"{sub(args[0])}_{ARITHMETIC[name]}_{sub(args[1])}", exact)
        if name in LIKE and len(args) == 2:
            return f"{sub(args[0])}_{'not_' * name.startswith('!')}like_{sub(args[1])}"
        if name == "at" and len(args) == 2:
            return f"{sub(args[0])}_on_{slug(constant(args[1]) or '')}"
        if name in SUFFIX and len(args) == 1:
            return f"{sub(args[0])}_{name}"
        if name in INFIX and len(args) == 2:
            return f"{sub(args[0])}_{name}_{sub(args[1])}"
        return "_".join([slug(name) if name != "||" else "concat", *map(sub, args)])

    def _aggregate(self, name: str, args: list[dict], t: dict, exact: bool, sub: Sub) -> str:
        conditions = conjuncts(t["filter"])
        distinct = t["distinct"]
        if len(args) == 1 and args[0]["class"] == "CASE" and len(args[0]["case_checks"]) == 1:
            check, other = args[0]["case_checks"][0], args[0]["else_expr"]
            if is_null(other) or (name == "sum" and constant(other) == "0"):
                conditions += conjuncts(check["when_expr"])
                args = [check["then_expr"]]
        first = sub(args[0]) if args else ""
        rows = None
        if name == "count_star" or (args and constant(args[0]) is not None and (name == "count" or (constant(args[0]) == "1" and name == "sum"))):
            rows = self.row
        elif name == "count" and first == self.key and (distinct or self.row in ("records", "snapshots")):
            rows = "records" if distinct else self.row
        if rows:
            present = conditions[0]["children"][0] if len(conditions) == 1 and conditions[0]["type"] == "OPERATOR_IS_NOT_NULL" else None
            if present and rows == self.row and bare(present):
                return "count_" + sub(present)
            said = "count_" + rows
        elif name in PICK and len(args) == 2:
            said = f"{first}_at_{PICK[name]}_{sub(args[1])}"
        else:
            shown = args[:1] if name == "string_agg" and not exact else args
            said = "_".join([FUNCTION_WORDS.get(name, name), *(["distinct"] if distinct else []), *map(sub, shown)])
            conditions = [c for c in conditions if not self._own_values(c, first, exact, sub)]
        if conditions:
            said += "_where_" + "_and_".join(sorted(map(sub, conditions)) if exact else map(sub, conditions))
        return said

    @staticmethod
    def _own_values(condition: dict, field: str, exact: bool, sub: Sub) -> bool:
        if condition["type"] == "OPERATOR_IS_NOT_NULL":
            return sub(condition["children"][0]) == field
        return (not exact and condition["class"] == "FUNCTION" and condition["function_name"].lower() == "is_percent"
                and [sub(a) for a in arguments(condition)] == [field])


# ---- setting the names

def written_out(spec: dict, schema: Schema, parser: Parser, say_tables: bool = True) -> list[str]:
    """Each column's source as a person can check it: private labels replaced by what they stand for, joined tables named."""
    refs: dict[str, str] = {}
    if isinstance(spec["from"], dict):
        refs = {str(c.get("name")): text for c, text in zip(spec["from"]["columns"], written_out(spec["from"], schema, parser, False), strict=True)}
    tables: dict[str, str] = {}
    for j in spec.get("joins", []):
        tables[j["as"]] = f" where {j['spec']['where']}" if j["spec"].get("where") else ""
        for c, text in zip(j["spec"]["columns"], written_out(j["spec"], schema, parser, False), strict=True):
            refs[f"{j['as']}.{c.get('name')}"] = f"{j['as']}.{text}" if WORD.fullmatch(text) else text
    outputs = {c["name"]: c["expr"] for c in spec["columns"] if "name" in c}
    own = {*schema.fixed, *HISTORY, *schema.columns}

    def write(expr: str, busy: tuple[str, ...], used: set[str]) -> str:
        tree, text = parser.tree(expr), ("select " + expr).encode()
        for n in sorted((n for n in walk(tree) if n.get("class") == "COLUMN_REF"), key=lambda n: -n["query_location"]):
            label = str(bare(n))
            used |= {label.split(".", 1)[0]} & tables.keys()
            known = label in refs or label in own or label in busy
            new = refs.get(label, label) if known or label not in outputs else write(outputs[label], (*busy, label), used)
            if n is not tree and not re.fullmatch(r"[\w.]+|\w+\([^()]*\)", new):
                new = f"({new})"
            text = text[:n["query_location"]] + new.encode() + text[n["query_location"] + n["query_location_length"]:]
        return text.decode()[len("select "):]

    found = []
    for c in spec["columns"]:
        used: set[str] = set()
        text = write(c["expr"], (c["name"],) if "name" in c else (), used)
        found.append(text + "".join(f", from the joined table{tables[t]}" for t in sorted(used) if say_tables))
    return found


COUNTS = {2: "Two", 3: "Three", 4: "Four"}


def same_names(names: Sequence[str]) -> list[list[int]]:
    """The groups of columns that would show one name. A database does not tell capitals apart."""
    groups: dict[str, list[int]] = {}
    for i, name in enumerate(names):
        groups.setdefault(name.lower(), []).append(i)
    return [g for g in groups.values() if len(g) > 1]


def refuse_clashes(names: Sequence[str], sources: Callable[[], list[str]], where: str = "") -> None:
    if not (groups := same_names(names)):
        return
    written, said = sources(), []
    for g in groups:
        *most, last = [f"column {i + 1} ({written[i]})" for i in g]
        every = "both" if len(g) == 2 else "all"
        said.append(f"{COUNTS.get(len(g), len(g))} columns{where} would {every} be named {names[g[0]]!r}: {', '.join(most)} and {last}.")
    raise NameQuestion(" ".join(said) + " Which alias do you want for each? Rename one of them in your request, or remove one.")


def refuse_shared_labels(labels: Sequence[str | None]) -> None:
    """Run after refuse_clashes: these columns have different names of their own, and only the spec's labels are equal."""
    given = [label for label in labels if label]
    if groups := same_names(given):
        raise SpecError(f'the spec uses the label {given[groups[0][0]]!r} for two different columns. Leave out every "name" that the request does not give')


def fill_inner(spec: dict, schema: Schema, parser: Parser) -> None:
    """Inner specs keep the labels the model gave. Unnamed columns get their default so the outer spec can use them."""
    inner = [j["spec"] for j in spec.get("joins", [])] + ([spec["from"]] if isinstance(spec["from"], dict) else [])
    for s in inner:
        fill_inner(s, schema, parser)
        meaning = Meaning(s, schema, parser)
        default = [meaning.default(parser.tree(c["expr"]), c.get("name")) for c in s["columns"]]
        names = [c.get("name", d) for c, d in zip(s["columns"], default, strict=True)]
        for group in same_names(names):
            if len({default[i].lower() for i in group}) == 1:
                refuse_clashes(names, partial(written_out, s, schema, parser), " in an inner step")
        refuse_shared_labels(names)
        for c, name in zip(s["columns"], names, strict=True):
            c.pop("asked", None)
            c["name"] = name


def labelled(spec: dict) -> dict:
    """A stored spec in the form the compiler and the model read: each column as {name, expr}, the alias as its name, and no pins."""
    return {**{k: v for k, v in spec.items() if k not in ("pins", "held_at")},
            "columns": [{"name": c["alias"], "expr": c["source"].get("expr") or c["source"]["field"],
                         **({"asked": c["asked"]} if "asked" in c else {})} for c in spec["columns"]]}


def inner_label(tree: dict, meaning: Meaning) -> str | None:
    """The label an inner spec gave to the column that tree reads, also when rounded or filled in. None for a default name."""
    while tree["class"] != "COLUMN_REF":
        if tree["class"] == "CAST":
            tree = tree["child"]
        elif tree["type"] == "OPERATOR_COALESCE":
            tree = tree["children"][0]
        elif tree["class"] == "FUNCTION" and tree["function_name"].lower() == "round" and tree["arguments"]:
            tree = arguments(tree)[0]
        else:
            return None
    name = bare(tree)
    if name is None or name not in meaning.refs:
        return None
    label = name.split(".", 1)[-1]
    return None if label == meaning.refs[name][0] else label


def name_columns(columns: list[dict], names: list[str | None], labels: list[str | None], canonical: list[str], trees: list[dict],
                 meaning: Meaning, request: str) -> None:
    """Fill in the names the request gives, with the words that gave them."""
    for i, c in enumerate(columns):
        c.pop("asked", None)
        found = asked(str(labels[i]), request) if labels[i] else None
        if found:
            names[i], c["asked"] = found
    taken = {n.lower() for n in names if n}
    for i, c in enumerate(columns):
        if names[i] is None:
            label = inner_label(trees[i], meaning)
            found = (asked(label, request) if label else None) or heading(canonical[i], request, named_only=True)
            if found and found[0].lower() not in taken:
                names[i], c["asked"] = found
                taken.add(found[0].lower())


def carry_names(parent: dict, columns: list[dict], names: list[str | None], labels: list[str | None], canonical: list[str], exact: list[str],
                schema: Schema, parser: Parser) -> None:
    """Keep the parent's name for each column that still means the same. parent is a stored spec."""
    left = [i for i, name in enumerate(names) if name is None]
    old = list(zip(parent["columns"], meanings(parent, schema, parser), strict=True))
    taken = {n.lower() for n in names if n}
    for same_label in (True, False):
        for i in list(left):
            match = next((o for o in old if o[1] == exact[i] and (not same_label or o[0]["alias"] == labels[i])), None)
            if match is None:
                continue
            old.remove(match)
            left.remove(i)
            column, alias = match[0], match[0]["alias"]
            if alias.lower() in taken:
                continue
            names[i] = alias
            taken.add(alias.lower())
            if "asked" in column:
                columns[i]["asked"] = column["asked"]
            else:
                canonical[i] = alias


def meanings(stored: dict, schema: Schema, parser: Parser) -> list[str]:
    spec = labelled(stored)
    meaning = Meaning(spec, schema, parser)
    return [meaning.say(parser.tree(c["expr"]), True, (c["name"],)) for c in spec["columns"]]


def check_names(stored: dict, request: str | None, parent: dict | None, schema: Schema, parser: Parser) -> None:
    """The last check before a view is written. Every name is the default of its source, worked out again here, or a name the user gave:
    in the request, in a spec written by hand, or on a parent column that still means the same."""
    spec = labelled(stored)
    meaning, now = Meaning(spec, schema, parser), meanings(stored, schema, parser)
    kept = {(c["alias"], m) for c, m in zip(parent["columns"], meanings(parent, schema, parser), strict=True)
            if "asked" in c or c["alias"] == c["canonical"]} if parent else set()
    said = []
    for i, c in enumerate(spec["columns"]):
        name, default = c["name"], meaning.default(parser.tree(c["expr"]), c["name"])
        given = c.get("asked") == BY_HAND if request is None else asked(name, request)
        if name == default or (name, now[i]) in kept or given:
            continue
        said.append(f"Column {i + 1} ({written_out(spec, schema, parser)[i]}) is shown as {name!r}, a name you did not give. "
                    f'What should it be called? To keep the name, say: call column {i + 1} "{name}".')
    if said:
        raise NameQuestion(" ".join(said))
    refuse_clashes([c["name"] for c in spec["columns"]], partial(written_out, spec, schema, parser))


def set_names(spec: dict, request: str | None, parent: dict | None, schema: Schema, parser: Parser) -> dict:
    """The stored form of a normalized spec. Sorts and filters that used a label now use the alias. parent is a stored spec.
    With no request, the spec was written by hand: its names are the user's, and nothing is carried over."""
    spec = copy.deepcopy(spec)
    fill_inner(spec, schema, parser)
    meaning = Meaning(spec, schema, parser)
    columns = spec["columns"]
    labels: list[str | None] = [c.pop("name", None) for c in columns]
    trees = [parser.tree(c["expr"]) for c in columns]
    exact = [meaning.say(t, True, (n,) if n else ()) for t, n in zip(trees, labels, strict=True)]
    canonical = [meaning.default(t, n) for t, n in zip(trees, labels, strict=True)]
    names: list[str | None] = [None] * len(columns)
    if request is None:
        for i, (label, default) in enumerate(zip(labels, canonical, strict=True)):
            if label and label != default:
                names[i], columns[i]["asked"] = label, BY_HAND
    else:
        name_columns(columns, names, labels, canonical, trees, meaning, request)
        if parent:
            carry_names(parent, columns, names, labels, canonical, exact, schema, parser)
    shown = [n or d for n, d in zip(names, canonical, strict=True)]
    labelled_columns = [{**c, **({"name": n} if n else {})} for c, n in zip(columns, labels, strict=True)]
    refuse_clashes(shown, partial(written_out, {**spec, "columns": labelled_columns}, schema, parser))
    refuse_shared_labels(labels)

    renamed = {a: b for a, b in zip(labels, shown, strict=True) if a in meaning.outputs and a != b}

    def rewrite(expr: str, swap: Callable[[str], str | None], prefer_outputs: bool = False) -> str:
        text = ("select " + expr).encode()
        for start, length, label in sorted(uses(parser.tree(expr), prefer_outputs), reverse=True):
            new = swap(label)
            if new is not None:
                text = text[:start] + new.encode() + text[start + length:]
        return text.decode()[len("select "):]

    def alias_of(label: str) -> str | None:
        new = renamed.get(label)
        return new if new is None or parser.plain_word(new) else ident(new)

    written = {n: c["expr"] for n, c in zip(labels, columns, strict=True)}

    def in_full(*busy: str | None) -> Callable[[str], str | None]:
        return lambda label: None if label in busy or label not in meaning.outputs else \
            f"({rewrite(written[label], in_full(*busy, label))})"

    def uses(node: Any, prefer: bool) -> Iterator[tuple[int, int, str]]:
        """Where an expression names an output column, by the same reading the compiler uses."""
        if isinstance(node, list):
            for x in node:
                yield from uses(x, prefer)
        elif isinstance(node, dict):
            if node.get("class") == "COLUMN_REF":
                if prefer or bare(node) not in meaning.refs:
                    yield node["query_location"], node["query_location_length"], str(bare(node))
                return
            inside = prefer and not (node.get("class") == "FUNCTION" and node["function_name"].lower() in AGGREGATES)
            for v in node.values():
                yield from uses(v, inside)

    for i, c in enumerate(columns):
        expr = rewrite(c["expr"], in_full(labels[i]))
        field = meaning.field(parser.tree(expr))
        if field is None:
            source = {"expr": expr}
        elif isinstance(spec["from"], dict) and expr != field:
            source = {"field": field, "expr": expr}
        else:
            source = {"field": field}
        columns[i] = {"source": source, "canonical": canonical[i], "alias": shown[i],
                      **({"asked": c["asked"]} if "asked" in c else {})}
    if spec.get("where"):
        spec["where"] = rewrite(spec["where"], alias_of)
    if spec.get("group_by"):
        spec["group_by"] = [rewrite(g, alias_of) for g in spec["group_by"]]
    if spec.get("having"):
        spec["having"] = rewrite(spec["having"], alias_of, True)
    for o in spec.get("order_by", []):
        o["expr"] = rewrite(o["expr"], alias_of, True)
    return spec
