"""What a store holds: records, their snapshots, and columns whose meanings have revisions.

A record is one thing you track, such as a product, named by its key. A snapshot is that record on one day. A fact is one value of
one column on one snapshot, under one revision of the column's meaning. A pin names that revision: price@1. A view reads the pins it
was made with, so a later revision never reaches it.

wide_sql() pivots the facts of chosen pins into one row per snapshot, with these columns per column c:
    c       the value as text
    c__n    the value as a number; numeric kinds only
    c__q    the words or source that support the value, when they were given
"""
from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

from .errors import SpecError
from .syntax import Parser, ident, listed, literal, storable

UNITS = {"money": "$", "percent": "%", "amount off": None, "days": "days", "number": "number"}  # None: each value says its own
KINDS = {**dict.fromkeys(UNITS, True), "text": False, "yes/no": False}  # kind -> whether it is a number
HISTORY = {
    "snapshots": "how many snapshots the record has",
    "first_day": "day of the record's first snapshot",
    "last_day": "day of the record's newest snapshot",
}
DAY = "day"
RESERVED = {DAY, "commit_id", *HISTORY}
NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")


@dataclass(frozen=True)
class Column:
    """One revision of a column, in its newest wording."""
    name: str
    kind: str
    definition: str
    rev: int = 1
    wording: int = 1
    synonyms: tuple[str, ...] = ()

    @property
    def numeric(self) -> bool:
        return KINDS[self.kind]

    @property
    def version(self) -> int:
        """1, and one more for each wording merged since."""
        return self.wording

    @property
    def pin(self) -> str:
        return f"{self.name}@{self.rev}"


@dataclass(frozen=True)
class Schema:
    key: str
    key_definition: str
    dimensions: Mapping[str, str]  # name -> definition
    revisions: Mapping[str, Mapping[int, Column]]
    rules: tuple[str, ...] = ()
    pins: Mapping[str, int] | None = None  # for a view: the revision it reads of each column

    @property
    def columns(self) -> dict[str, Column]:
        """Each column under its pin. The default pin is the first revision."""
        return {n: revs[(self.pins or {}).get(n, 1)] for n, revs in self.revisions.items()}

    @property
    def fixed(self) -> dict[str, str]:
        """What names a snapshot rather than being measured on it: name -> definition."""
        return {self.key: self.key_definition, DAY: "day of the snapshot, text YYYY-MM-DD", **self.dimensions}

    def pinned(self, pins: Mapping[str, int]) -> Schema:
        for name, rev in pins.items():
            self.revision(name, rev)
        return replace(self, pins=pins)

    def revision(self, name: str, rev: int) -> Column:
        if name not in self.revisions:
            raise SpecError(f"no column {name!r}. Columns: {listed(self.revisions)}")
        if rev not in self.revisions[name]:
            raise SpecError(f"{name} has no revision {rev}. It has: {', '.join(c.pin for c in self.revisions[name].values())}")
        return self.revisions[name][rev]

    def find(self, pin: str) -> Column:
        """The revision a pin names. A name alone is its first revision."""
        name, at, rev = pin.partition("@")
        if at and not re.fullmatch(r"[1-9][0-9]{0,8}", rev):
            raise SpecError(f"bad pin {pin!r}: a pin is a column and a revision, such as price@2")
        return self.revision(name, int(rev or 1))


def text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{what} must be non-empty text, got {value!r}")
    if not storable(value):
        raise SpecError(f"{what} is not valid text: {value!r}")
    return value.strip()


def new_column(name: str, given: Any, parser: Parser, taken: Collection[str]) -> Column:
    if not isinstance(given, dict) or set(given) - {"kind", "definition", "synonyms"}:
        raise SpecError(f"column {name!r} needs kind and definition, and may have synonyms")
    if not isinstance(given.get("kind"), str) or given["kind"] not in KINDS:
        raise SpecError(f"column {name!r} has the kind {given.get('kind')!r}. Kinds: {listed(KINDS)}")
    synonyms = given.get("synonyms", [])
    if not isinstance(synonyms, list) or not all(isinstance(s, str) and s.strip() for s in synonyms):
        raise SpecError(f"the synonyms of {name!r} must be a list of words")
    check_free(name, parser, taken)
    return Column(name, given["kind"], text(given.get("definition"), f"the definition of {name!r}"), synonyms=tuple(synonyms))


def check_free(name: str, parser: Parser, taken: Collection[str]) -> None:
    if not isinstance(name, str) or not NAME.fullmatch(name) or not parser.plain_word(name) or "__" in name:
        raise SpecError(f"bad name {name!r}: use lower-case letters, digits and single underscores, and no word of SQL")
    if name in RESERVED or name in taken:
        raise SpecError(f"the name {name!r} is taken")


def read_schema(given: Any, parser: Parser) -> Schema:
    """A schema from plain JSON:
    {"key": {"name": "sku", "definition": ...}, "dimensions": {"brand": "..."},
     "columns": {"price": {"kind": "money", "definition": "...", "synonyms": ["cost"]}}, "rules": ["coupon-case", "any sentence"]}"""
    if not isinstance(given, dict) or set(given) - {"key", "dimensions", "columns", "rules"}:
        raise SpecError("a schema is a JSON object with key, dimensions, columns and rules")
    key = given.get("key")
    if not isinstance(key, dict) or set(key) != {"name", "definition"}:
        raise SpecError('key must be {"name": ..., "definition": ...}')
    dimensions, columns, rules = given.get("dimensions", {}), given.get("columns"), given.get("rules", [])
    if not isinstance(dimensions, dict) or not isinstance(columns, dict) or not columns:
        raise SpecError("dimensions and columns must be JSON objects, and there must be at least one column")
    if not isinstance(rules, list) or not all(isinstance(r, str) and r.strip() for r in rules):
        raise SpecError("rules must be a list of sentences or names of built-in rules")
    taken: set[str] = set()
    for name in (key["name"], *dimensions):
        check_free(name, parser, taken)
        taken.add(name)
    found = {}
    for name, column in columns.items():
        found[name] = {1: new_column(name, column, parser, taken)}
        taken.add(name)
    return Schema(key["name"], text(key["definition"], "the definition of the key"),
                  {n: text(d, f"the definition of {n!r}") for n, d in dimensions.items()}, found, tuple(rules))


def pin_list(pins: Collection[str]) -> str:
    return f"[{', '.join(map(literal, sorted(pins)))}]::varchar[]"


def wide_sql(schema: Schema, pins: Mapping[str, int], held_at: int | None = None) -> str:
    """Facts are never changed. A later commit can add another value for the same snapshot and pin, and then the newest one counts.
    A snapshot from a file that recorded only other meanings of a column is hidden from these pins: see Store.load()."""
    until = f"commit_id <= {int(held_at)}" if held_at is not None else "true"
    key, fixed = ident(schema.key), ", ".join(map(ident, schema.fixed))
    snapshots = (f"select {fixed} from _malleable.snapshot "
                 f"where {until} and not list_has_any(hidden__from, {pin_list([f'{n}@{int(r)}' for n, r in pins.items()])}) "
                 f"qualify row_number() over (partition by {key}, day order by commit_id desc) = 1")
    if not pins:
        return snapshots
    inner, outer = [], []
    for name, rev in pins.items():
        c = ident(name)
        inner.append("arg_max({'v': value, 'n': value_num, 'q': quote}, commit_id) "
                     f"filter (column_name = '{name}' and rev = {int(rev)}) as {c}")
        outer.append(f"struct_extract(f.{c}, 'v') as {c}, struct_extract(f.{c}, 'n') as {ident(name + '__n')}, "
                     f"struct_extract(f.{c}, 'q') as {ident(name + '__q')}")
    wanted = " or ".join(f"(column_name = '{n}' and rev = {int(r)})" for n, r in pins.items())
    return (f"select s.*, {', '.join(outer)} from ({snapshots}) s left join (select key as f__key, day as f__day, {', '.join(inner)} "
            f"from _malleable.fact where {until} and ({wanted}) group by 1, 2) f on f.f__key = s.{key} and f.f__day = s.day")
