"""One DuckDB file: facts, column meanings, saved views, proposals, and a log of everything that happened.

The tables are in the schema _malleable. Views are in main, so any DuckDB client can read them: "name" is the newest version of a view and
"name@v1" keeps reading the first. Facts, meanings and log entries are only ever added. A commit is the number of a log entry.

A stored spec says which facts its view reads: "pins" gives the revision of each column it names, and "held_at", if set, the last commit it
sees. A view changes its pins in one way only: switch().

A proposal is in one of four states, and merge() acts on "ready" alone:
    ready        the gate said merge, or it asked and a person answered that the meaning is the same
    waiting      the gate asked. decide() makes it ready or kept apart
    kept apart   a new meaning: it has a revision of its own, which no view reads until someone switches one
    merged       its wording is now the column's wording

A branch has its own copy of the definitions: meanings, proposals and saved views. It has no facts and no log of its own, and its views are not
in the file's schema main: read them with rows(). on() gives the store as one branch sees it.

A number is given out once: a proposal's and a column revision's in the whole store, and a view's version on its branch. The table highest
remembers the highest ones, so dropping a view or deleting a branch gives none back. The table past_version remembers which commit each version
of a view was on each branch. A branch that gets a view from elsewhere, with a version whose number was another commit there, gives new numbers
to that version and to all after it.

Threads can share a store. Each one takes a session(). A method that changes something runs whole, from its first look to its last write, in
one transaction, and one at a time, so what it checked still holds when it writes.
"""
from __future__ import annotations

import copy
import csv
import functools
import getpass
import json
import os
import re
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Concatenate, Literal

import duckdb

from .branches import BRANCH_NAME, MAIN, Branch, BranchChange, BranchMerge, Histories, History, changes, kept
from .checks import columns_read, faults
from .compiler import Compiler, view_sql
from .errors import ConflictError, GateRefused, MalleableError, NameQuestion, SpecError
from .gate import Change, Complete, Judgment, Side, Verdict, judge
from .naming import check_names, labelled, set_names
from .schema import DAY, Column, Schema, new_column, pin_list, read_schema, text, wide_sql
from .syntax import Parser, first, ident, literal, storable
from .wording import dropped_names, spoken, unmet

FORMAT = 1
VIEW_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
NUMBER = r"(\d{1,3}(,\d{3})+|\d+)(\.\d+)?"
WRITTEN = {  # kind -> what a cell may hold
    "money": rf"-?\$?{NUMBER}", "percent": rf"-?{NUMBER}%?", "amount off": rf"\${NUMBER}|{NUMBER}%", "days": rf"-?{NUMBER}", "number": rf"-?{NUMBER}",
    "yes/no": "yes|no", "text": r"(?s).*"}
Status = Literal["ready", "waiting", "kept apart", "merged"]
STATUS: dict[Verdict, Status] = {"merge": "ready", "ask": "waiting", "new meaning": "kept apart"}
Row = tuple[Any, ...]
CLOSED = "status in ('merged', 'kept apart')"
DEFINITIONS = {  # the tables that each branch has its own copy of
    "meaning": """column_name varchar, rev integer, wording integer, kind varchar not null, definition varchar not null,
        synonyms varchar[] not null, commit_id integer not null, primary key (column_name, rev, wording)""",
    "proposal": """id integer primary key, column_name varchar not null, rev integer not null, wording integer not null,
        kind varchar not null, definition varchar not null, note varchar not null, verdict varchar not null, reason varchar not null,
        judged_by varchar not null, status varchar not null, new_rev integer""",
    "saved_view": """name varchar, version integer, request varchar, spec varchar not null, commit_id integer not null,
        primary key (name, version)"""}


@dataclass(frozen=True)
class View:
    name: str
    version: int
    request: str | None
    spec: dict  # as stored: see naming.py for what a column holds

    @property
    def label(self) -> str:
        return f"{self.name}@v{self.version}"

    @property
    def pins(self) -> dict[str, int]:
        pins: dict[str, int] = self.spec["pins"]
        return pins


@dataclass(frozen=True)
class Proposal:
    id: int
    column: str
    rev: int  # the revision it wants to reword
    wording: int  # the wording it was judged against
    kind: str
    definition: str
    note: str
    verdict: Verdict
    reason: str
    judged_by: str
    status: Status
    new_rev: int | None = None  # its own revision, once it is kept apart

    @property
    def label(self) -> str:
        return f"P{self.id}"

    @property
    def pin(self) -> str:
        return f"{self.column}@{self.rev}"

    @property
    def version(self) -> int:
        """The version of the column that this proposal was judged against or, once it is merged, the one it made."""
        return self.wording + (self.status == "merged")

    @property
    def new_pin(self) -> str | None:
        return f"{self.column}@{self.new_rev}" if self.new_rev else None


@dataclass(frozen=True)
class Loaded:
    commit: int | None  # None when everything in the file was already there
    snapshots: int
    facts: int


@dataclass(frozen=True)
class Effect:
    """What one view would show on another pin. Nothing is changed to find out."""
    view: View
    pin: str
    new_pin: str
    columns: list[str]
    before: list[Row]
    after: list[Row]
    problem: str | None = None  # why the view cannot take the new pin

    @property
    def changed(self) -> bool:
        return self.before != self.after

    @property
    def removed(self) -> list[Row]:
        return _without(self.before, self.after)

    @property
    def added(self) -> list[Row]:
        return _without(self.after, self.before)


@dataclass(frozen=True)
class Event:
    id: int
    at: str
    author: str
    action: str
    subject: str
    detail: dict


def _bare_number(cell: str) -> str:
    return f"replace(replace(replace({cell}, ',', ''), '$', ''), '%', '')"


def _without(rows: list[Row], other: list[Row]) -> list[Row]:
    left, out = Counter(other), []
    for row in rows:
        if left[row]:
            left[row] -= 1
        else:
            out.append(row)
    return out


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _said(error: duckdb.Error) -> str:
    return str(error).splitlines()[0]


@contextmanager
def _not_too_deep() -> Iterator[None]:
    try:
        yield
    except RecursionError:
        raise SpecError("the spec is nested too deeply") from None


def _connect(path: str | Path) -> duckdb.DuckDBPyConnection:
    if Path(path).stem.lower() == "_malleable":
        raise MalleableError("a store's file cannot be named _malleable: DuckDB would take the file's name for the schema inside it")
    try:
        return duckdb.connect(str(path))
    except duckdb.Error as e:
        raise MalleableError(f"cannot open {path}: {_said(e)}") from e


def _numbered(spec: dict) -> dict:
    """A normalized spec whose unnamed columns have a stand-in name, so that it compiles before it is named."""
    out = {**spec, "columns": [{"name": f"column {n}", **c} for n, c in enumerate(spec["columns"], 1)]}
    if isinstance(spec["from"], dict):
        out["from"] = _numbered(spec["from"])
    if "joins" in spec:
        out["joins"] = [{**j, "spec": _numbered(j["spec"])} for j in spec["joins"]]
    return out


def _table(name: str, branch: str) -> str:
    return f"_malleable.{name if branch == MAIN else ident(f'{name}:{branch}')}"


def _expect(name: str, expected: int | None, current: int) -> None:
    if expected is not None and expected != current:
        raise ConflictError(f"{name} is at version {current}, and you expected version {expected}, so somebody changed it after you read it. "
                            f"Nothing was written. Read {name} again, and if your change still makes sense, retry with expected_version={current}")


def _writes[**P, T](method: Callable[Concatenate[Store, P], T]) -> Callable[Concatenate[Store, P], T]:
    @functools.wraps(method)
    def whole(self: Store, /, *args: P.args, **kwargs: P.kwargs) -> T:
        with self._transaction():
            return method(self, *args, **kwargs)
    return whole


class Store:
    """model is asked about a proposal that the fixed rules cannot settle, and by planner.py. None works without one."""

    def __init__(self, path: str | Path, model: Complete | None = None, author: str | None = None) -> None:
        if not Path(path).is_file():
            raise MalleableError(f"no store at {path}. Make one with: malleable init")
        self.model, self.parser = model, Parser()
        self.author = author or os.environ.get("MALLEABLE_AUTHOR") or getpass.getuser()
        self.con = _connect(path)
        try:
            config = json.loads(first(self.con.execute("select value from _malleable.config"))[0])
        except duckdb.Error as e:
            self.con.close()
            raise MalleableError(f"{path} is a DuckDB file, but not a malleable store") from e
        if config["format"] != FORMAT:
            self.con.close()
            raise MalleableError(f"{path} has store format {config['format']}, and this version reads format {FORMAT}")
        self._config = config
        self.branch, self.writer, self._writing = MAIN, threading.RLock(), False
        self.con.execute("create table if not exists _malleable.branch(name varchar primary key, from_branch varchar not null, commit_id integer not null)")
        for made in self._branch_names():  # a branch from before views kept their numbers has no version here: it was the count of commits
            self.con.execute(f"alter table {_table('base', made)} add column if not exists version integer")
        self._start_remembering()

    @classmethod
    def init(cls, path: str | Path, schema: Any, model: Complete | None = None, author: str | None = None) -> Store:
        """Make a new store. schema is plain JSON: see read_schema()."""
        found = read_schema(schema, Parser())
        if Path(path).exists():
            raise MalleableError(f"{path} already exists")
        dimensions = "".join(f", {ident(d)} varchar" for d in found.dimensions)
        config = {"format": FORMAT, "key": found.key, "key_definition": found.key_definition, "dimensions": dict(found.dimensions), "rules": list(found.rules)}
        con = _connect(path)
        try:
            con.execute(f"""begin; create schema _malleable;
                create table _malleable.config(value varchar not null);
                create table _malleable.event(id integer primary key, happened varchar not null, author varchar not null, action varchar not null,
                    subject varchar not null, detail varchar not null);
                create table _malleable.snapshot({ident(found.key)} varchar not null, day varchar not null{dimensions}, hidden__from varchar[] not null,
                    commit_id integer not null);
                create table _malleable.fact(key varchar not null, day varchar not null, column_name varchar not null, rev integer not null,
                    value varchar not null, value_num double, quote varchar, commit_id integer not null)""")
            for table, fields in DEFINITIONS.items():
                con.execute(f"create table {_table(table, MAIN)}({fields})")
            con.execute("insert into _malleable.config values (?)", [json.dumps(config)])
            con.execute("commit")
        finally:
            con.close()
        store = cls(path, model, author)
        with store._change("init", found.key, {"columns": list(found.columns)}) as commit:
            for column in found.columns.values():
                store._write_meaning(column, commit)
        return store

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def session(self) -> Store:
        """The same store for another thread. Close it when the thread is done: the store stays open."""
        other = copy.copy(self)
        other.con, other._writing = self.con.cursor(), False
        return other

    def on(self, branch: str) -> Store:
        """The store as a branch sees it: the facts of main under the branch's own definitions. It shares this store's connection."""
        if branch != MAIN and branch not in self._branch_names():
            raise SpecError(f"no branch {branch!r}. Branches: {', '.join([MAIN, *self._branch_names()])}")
        other = copy.copy(self)
        other.branch = branch
        return other

    # ---- columns and facts

    @property
    def schema(self) -> Schema:
        revisions: dict[str, dict[int, Column]] = {}
        for name, rev, wording, kind, definition, synonyms in self.con.execute(
                f"select column_name, rev, wording, kind, definition, synonyms from {self._table('meaning')} order by rowid").fetchall():
            revisions.setdefault(name, {})[rev] = Column(name, kind, definition, rev, wording, tuple(synonyms))
        c = self._config
        return Schema(c["key"], c["key_definition"], c["dimensions"], revisions, tuple(c["rules"]))

    @_writes
    def add_column(self, name: str, kind: str, definition: str, synonyms: Sequence[str] = ()) -> Column:
        self._only_on_main("add the column")
        schema = self.schema
        if name in schema.revisions:
            raise SpecError(f"there is a column {name!r} already. To change what it means, propose it")
        column = new_column(name, {"kind": kind, "definition": definition, "synonyms": list(synonyms)}, self.parser, set(schema.fixed))
        with self._change("add column", name, {"kind": kind, "definition": column.definition}) as commit:
            self._write_meaning(column, commit)
        return column

    def load(self, source: str | Path | Iterable[Mapping[str, object]]) -> Loaded:
        """Add snapshots and facts from a CSV file, or from dicts with the same keys. The header names the key, day, any dimensions, and
        columns: price, or price@2 for its second revision, or quote:price for the words that support the value. An empty cell records
        nothing. Loading a file twice in a row adds nothing the second time. Loading an older file after a correction puts its values back.

        A file that records price@2 and not price@1 never moves a view that reads price@1. The snapshots it adds are hidden from every other
        meaning that price has at that time, so such a view stays on the newest snapshot recorded for its own meaning."""
        if isinstance(source, str | Path):
            if not Path(source).is_file():
                raise SpecError(f"no file {source}")
            return self._load_csv(Path(source), Path(source).name)
        rows = list(source)
        names = list(dict.fromkeys(n for row in rows for n in row))
        with tempfile.TemporaryDirectory(prefix="malleable-") as folder:
            path = Path(folder, "rows.csv")
            with path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, names)
                writer.writeheader()
                try:
                    writer.writerows(rows)
                except UnicodeEncodeError as e:
                    raise SpecError(f"the rows hold text that is not valid: {e.object!r}") from e
            return self._load_csv(path, "rows")

    def _only_on_main(self, action: str) -> None:
        if self.branch != MAIN:
            raise SpecError(f"{action} on main: the branch {self.branch} has its own definitions, and all branches share the columns and facts of main")

    @_writes
    def _load_csv(self, path: Path, subject: str) -> Loaded:
        self._only_on_main("load the file")
        schema = self.schema
        try:
            with path.open(newline="", encoding="utf-8-sig") as f:
                header = [h.strip() for h in next(csv.reader(f), [])]
        except (OSError, UnicodeError, csv.Error) as e:
            raise SpecError(f"cannot read the file as CSV: {e}") from e
        if twice := [h for h, n in Counter(header).items() if n > 1]:
            raise SpecError(f"the file has the column {twice[0]!r} more than once")
        if schema.key not in header or DAY not in header:
            raise SpecError(f"the file needs the columns {schema.key} and {DAY}. It has: {', '.join(header)}")
        values = {h: schema.find(h) for h in header if h not in schema.fixed and not h.startswith("quote:")}
        quotes = {schema.find(h.removeprefix("quote:")).pin: h for h in header if h.startswith("quote:")}
        pins = [c.pin for c in values.values()]
        if len(set(pins)) < len(pins) or set(quotes) - set(pins):
            raise SpecError("each column can be in the file once, and a quote: column needs the column it is about")
        exactly = re.sub(r"([*?\[])", r"[\1]", str(path.resolve()))  # DuckDB would read these characters in a path as a pattern
        try:
            self.con.execute(f"create or replace temp table _staged as select * from read_csv({literal(exactly)}, auto_detect = false, header = true, "
                             f"columns = {{{', '.join(f'{literal(h)}: {literal("varchar")}' for h in header)}}}, "
                             "delim = ',', quote = '\"', escape = '\"', strict_mode = true, hive_partitioning = false)")
        except duckdb.Error as e:
            raise SpecError(f"cannot read the file as CSV: {_said(e)}") from e
        key = f"trim({ident(schema.key)})"
        is_day = "regexp_full_match(trim(day), '\\d{4}-\\d{2}-\\d{2}') and try_strptime(trim(day), '%Y-%m-%d') is not null"
        self._refuse_rows(f"select {key}, day from _staged where coalesce({key}, '') = '' or not coalesce({is_day}, false)",
                          f"every row needs a {schema.key} and a day such as 2026-01-31")
        self._refuse_rows(f"select {key}, trim(day) from _staged group by all having count(*) > 1", f"one {schema.key} and day can be in the file once")
        for h, c in values.items():
            cell = f"trim({ident(h)})"
            row = f"select {key}, day, {ident(h)} from _staged where {cell} <> ''"
            self._refuse_rows(f"{row} and not regexp_full_match({cell}, {literal(WRITTEN[c.kind])})", f"{c.pin} holds {c.kind}, and this is not")
            if c.numeric:
                self._refuse_rows(f"{row} and not coalesce(isfinite(try_cast({_bare_number(cell)} as double)), false)",
                                  f"{c.pin} cannot hold a number this large")
        with self._maybe_change("load", subject) as (commit, detail):
            snapshots = self._add_snapshots(schema, [d for d in schema.dimensions if d in header], pins, commit)
            facts = sum(self._add_facts(schema, h, c, quotes.get(c.pin), commit) for h, c in values.items())
            if snapshots or facts:
                detail.update(snapshots=snapshots, facts=facts, columns=pins)
        return Loaded(commit if detail else None, snapshots, facts)

    def _refuse_rows(self, bad: str, message: str) -> None:
        rows = self.con.execute(f"{bad} limit 1").fetchall()
        if rows:
            raise SpecError(f"{message}: {', '.join(str(v) for v in rows[0])}. Nothing was loaded")

    def _add_snapshots(self, schema: Schema, given: list[str], pins: list[str], commit: int) -> int:
        """A dimension the file leaves out keeps the value it had on that day. On a new day it gets the one from the record's newest day."""
        key, table = ident(schema.key), "_malleable.snapshot"
        parts = []
        for d in map(ident, schema.dimensions):
            cell = f"nullif(trim(s.{d}), '')" if d in map(ident, given) else "null"
            parts.append(f"coalesce({cell}, case when same.day is not null then same.{d} else newest.{d} end) as {d}")
        columns = {pin.partition("@")[0] for pin in pins}
        hidden = pin_list([c.pin for name in columns for c in schema.revisions[name].values() if c.pin not in pins])
        current = (f"(select * from {table} where not list_has_any(hidden__from, {pin_list(pins)}) "
                   f"qualify row_number() over (partition by {key}, day order by commit_id desc) = 1)")
        fields = [ident(n) for n in (schema.key, DAY, *schema.dimensions)]
        names, equal = ", ".join(fields), " and ".join(f"same.{f} is not distinct from w.{f}" for f in fields)
        before = first(self.con.execute(f"select count(*) from {table}"))[0]
        self.con.execute(f"""insert into {table}({names}, hidden__from, commit_id)
            with same as {current}, newest as (select * from same qualify row_number() over (partition by {key} order by day desc) = 1),
            wanted as (select {', '.join([f'trim(s.{key}) as {key}', 'trim(s.day) as day', *parts])} from _staged s
                left join same on same.{key} = trim(s.{key}) and same.day = trim(s.day) left join newest on newest.{key} = trim(s.{key}))
            select *, {hidden}, {commit} from wanted w
            where not exists (from same where {equal} and list_has_all({hidden}, same.hidden__from)) order by all""")
        return int(first(self.con.execute(f"select count(*) from {table}"))[0] - before)

    def _add_facts(self, schema: Schema, header: str, column: Column, quote: str | None, commit: int) -> int:
        cell, key = f"trim({ident(header)})", f"trim({ident(schema.key)})"
        plain = f"replace({cell}, ',', '')"
        value = {"money": f"replace({plain}, '$', '')", "percent": f"replace({plain}, '%', '') || '%'", "text": cell, "yes/no": cell}.get(column.kind, plain)
        number = f"cast({_bare_number(cell)} as double)" if column.numeric else "cast(null as double)"
        words = f"nullif(trim({ident(quote)}), '')" if quote else "null"
        here = f"column_name = {literal(column.name)} and rev = {column.rev}"
        before = first(self.con.execute("select count(*) from _malleable.fact"))[0]
        self.con.execute(f"""insert into _malleable.fact
            with now as (select key, day, arg_max({{'v': value, 'q': quote}}, commit_id) as f from _malleable.fact where {here} group by all),
            wanted as (select {key} as key, trim(day) as day, {value} as value, {number} as num, {words} as quote
                from _staged where {cell} <> '')
            select w.key, w.day, {literal(column.name)}, {column.rev}, w.value, w.num, w.quote, {commit} from wanted w
            left join now on now.key = w.key and now.day = w.day
            where now.f is null or now.f.v <> w.value or (w.quote is not null and now.f.q is distinct from w.quote) order by w.key, w.day""")
        return int(first(self.con.execute("select count(*) from _malleable.fact"))[0] - before)

    def values(self, name: str, limit: int = 40, pins: Mapping[str, int] | None = None, held_at: int | None = None) -> list[str]:
        """Values a column or dimension holds, the most common first, under the given pins. A name such as price@2 reads that revision.
        Without a pin, a column reads its first revision."""
        schema = self.schema
        chosen = dict(pins or {})
        for column, rev in chosen.items():
            schema.revision(column, rev)
        if "@" in name:
            found = schema.find(name)
            name = found.name
            chosen[name] = found.rev
        if name in schema.columns and name not in chosen:
            chosen[name] = 1
        return [r[0] for r in self.con.execute(f"select {ident(name)} from ({wide_sql(schema, chosen, held_at)}) where {ident(name)} is not null "
                                               f"group by 1 order by count(*) desc, 1 limit {int(limit)}").fetchall()]

    # ---- views

    def names(self) -> list[str]:
        return [r[0] for r in self.con.execute(f"select distinct name from {self._table('saved_view')} order by 1").fetchall()]

    def view(self, label: str) -> View:
        """The newest version of a view, or the one that "name@v1" names."""
        name, at, version = label.partition("@v")
        known = not at or re.fullmatch(r"[1-9][0-9]{0,8}", version)
        row = self.con.execute(f"select name, version, request, spec from {self._table('saved_view')} where name = ? and (version = ? or ? is null) "
                               "order by version desc limit 1", [name, *[int(version) if at else None] * 2]).fetchone() if known else None
        if not row:
            raise SpecError(f"no view {label!r}. Views: {', '.join(self.names()) or 'none yet'}")
        return View(row[0], row[1], row[2], json.loads(row[3]))

    def history(self, name: str) -> list[View]:
        found = self.con.execute(f"select version from {self._table('saved_view')} where name = ? order by 1", [self.view(name).name]).fetchall()
        return [self.view(f"{name}@v{version}") for version, in found]

    def rows(self, label: str) -> tuple[list[str], list[Row]]:
        view = self.view(label)
        try:
            cur = self.con.execute(f"select * from {ident(view.label)}" if self.branch == MAIN else self._sql(view.spec, view.pins))
            return [d[0] for d in cur.description], cur.fetchall()
        except duckdb.Error as e:
            raise SpecError(f"{view.label} cannot be read. A value does not fit its spec: {_said(e)}") from e

    def sql(self, label: str) -> str:
        """The SQL that a view's spec compiles to now."""
        view = self.view(label)
        return self._sql(view.spec, view.pins)

    @_writes
    def create_view(self, name: str, spec: dict, request: str | None = None, pins: Mapping[str, int] | None = None, held_at: int | None = None) -> View:
        """request None: the spec was written by hand, and its names are the user's. Otherwise request is the user's own words, only names it
        gives count, and a spec that leaves out a name or changes a column order it gives is refused. NameQuestion is for the user.
        pins: a revision other than the first, for columns the spec reads. held_at: see no commit after this one."""
        if not isinstance(name, str) or not VIEW_NAME.fullmatch(name):
            raise SpecError(f"bad view name {name!r}: use lower-case letters, digits and underscores")
        if name in self.names():
            raise SpecError(f"there is a view {name!r} already")
        with _not_too_deep():
            stored, sql = self._define(request, spec, None, pins or {}, held_at)
        return self._write_view(View(name, self._used(name) + 1, request, stored), sql, None, "create")

    def edit_pins(self, name: str) -> dict[str, int]:
        """Each column's last pin in this view, also for a column the newest version does not read."""
        pins: dict[str, int] = {}
        for version in self.history(self.view(name).name):
            pins.update(version.pins)
        return pins

    @_writes
    def edit_view(self, name: str, spec: dict, request: str | None = None, expected_version: int | None = None) -> View:
        """A new version. Each column keeps the pin it had last in this view, also when the last version did not read it.
        expected_version: the version you read. ConflictError if the view has another one by now."""
        parent, pins = self.view(name), self.edit_pins(name)
        if name != parent.name:
            raise SpecError(f"edit the view itself, not a version of it: {parent.name}")
        _expect(name, expected_version, parent.version)
        with _not_too_deep():
            stored, sql = self._define(request, spec, parent.spec, pins, parent.spec.get("held_at"))
        return self._write_view(View(name, self._used(name) + 1, request, stored), sql, parent.spec, "edit")

    @_writes
    def drop_view(self, name: str, expected_version: int | None = None) -> None:
        view = self.view(name)
        if name != view.name:
            raise SpecError(f"drop the view itself, not a version of it: {view.name}")
        _expect(name, expected_version, view.version)
        with self._change("drop", name, {"versions": view.version, "spec": view.spec}):
            self._remove_view(name)

    def _remove_view(self, name: str) -> None:
        self._remember_versions()
        if self.branch == MAIN:
            for label in [name, *(v.label for v in self.history(name))]:
                self.con.execute(f"drop view {ident(label)}")
        self.con.execute(f"delete from {self._table('saved_view')} where name = ?", [name])

    def _sql(self, spec: dict, pins: Mapping[str, int], schema: Schema | None = None) -> str:
        return view_sql(self.con, schema or self.schema, labelled(spec), pins, spec.get("held_at"), self.parser)

    def _define(self, request: str | None, given: dict, parent: dict | None, wanted: Mapping[str, int], held_at: int | None) -> tuple[dict, str]:
        """The stored form of a spec and its SQL, or a SpecError that lists every fault found. Nothing is written.
        A NameQuestion comes alone, unless the spec left out names the request gives: with those in place there may be no question."""
        schema, parser = self.schema, self.parser
        if request is not None:
            request = text(request, "the request")
        spec = Compiler(schema, parser).normalize(given)
        if held_at is not None and (type(held_at) is not int or not 0 < held_at <= self._head()):
            raise SpecError(f"there is no commit {held_at!r}. The newest is {self._head()}")
        problems = faults(spec, parser)
        pins = {n: wanted.get(n, 1) for n in columns_read(spec, parser, schema.columns)}
        schema.pinned(pins)
        if unread := wanted.keys() - pins.keys() if parent is None else ():
            raise SpecError(f"the spec does not read {', '.join(sorted(unread))}, so it cannot be pinned")
        stored, sql = None, ""
        try:
            stored = set_names(spec, request, parent, schema, parser)
        except NameQuestion as question:
            dropped = dropped_names(request, [c.get("name", "") for c in spec["columns"]]) if request else []
            if dropped:
                raise SpecError(". Also: ".join(dropped)) from question
            raise
        except SpecError as e:
            problems.append(str(e))
        held = {"held_at": held_at} if held_at is not None else {}
        if not problems or not stored:
            try:
                sql = view_sql(self.con, schema, labelled(stored) if stored else _numbered(spec), pins, held_at, parser)
            except SpecError as e:
                problems.append(str(e))
        if stored and request:
            problems += unmet(request, [c["alias"] for c in stored["columns"]],
                              [None if "expr" in c["source"] else c["source"]["field"] for c in stored["columns"]], spoken(schema))
        if problems or not stored:
            raise SpecError(". Also: ".join(dict.fromkeys(problems)))
        try:
            self.con.execute(sql).fetchall()
        except duckdb.Error as e:
            raise SpecError(f"the database refused this spec: {_said(e)}") from e
        return {**stored, "pins": pins, **held}, sql

    def _write_view(self, view: View, sql: str, parent: dict | None, action: str, detail: Mapping[str, object] | None = None) -> View:
        check_names(view.spec, view.request, parent, self.schema, self.parser)
        with self._change(action, view.label, {"pins": view.pins, "request": view.request, **(detail or {})}) as commit:
            self._add_view(view, sql, commit)
        return view

    def _add_view(self, view: View, sql: str, commit: int) -> None:
        named = [c["alias"] for c in view.spec["columns"]]
        try:
            self.con.execute(f"insert into {self._table('saved_view')} values (?, ?, ?, ?, ?)",
                             [view.name, view.version, view.request, _json(view.spec), commit])
            if self.branch != MAIN:
                return
            self.con.execute(f"create view {ident(view.label)} as {sql}")
            self.con.execute(f"create or replace view {ident(view.name)} as select * from {ident(view.label)}")
            for label in (view.label, view.name):
                shown = [r[0] for r in self.con.execute(f"describe select * from {ident(label)}").fetchall()]
                if shown != named:
                    raise RuntimeError(f"{label} shows the columns {shown} instead of {named}")
        except duckdb.Error as e:
            raise SpecError(f"the database refused this spec: {_said(e)}") from e

    # ---- meanings

    def propose(self, pin: str, definition: str, kind: str | None = None, note: str = "") -> Proposal:
        """Ask the gate about a new definition for a column. No view and no existing definition changes here. A new meaning gets a revision of
        its own at once, because that touches nothing that anyone reads. The gate is not asked twice about a proposal that waits for a person."""
        schema = self.schema
        today, definition = schema.find(pin), text(definition, "the definition")
        if not isinstance(note, str) or not storable(note):
            raise SpecError(f"the note must be text, got {note!r}")
        proposed = Side(new_column(today.name, {"kind": kind or today.kind, "definition": definition}, self.parser, ()).kind, definition)
        if open_one := self._asked_already(today, proposed):
            return open_one
        found = judge(Change(today.name, Side(today.kind, today.definition), proposed, note), schema.rules, self.model)
        return self._record(today, proposed, note, found)

    def _asked_already(self, today: Column, proposed: Side) -> Proposal | None:
        schema, wanted = self.schema, (proposed.kind, proposed.definition.split())
        now = schema.revision(today.name, today.rev)
        if now != today:
            raise ConflictError(f"{today.pin} went from version {today.version} to {now.version} while the gate judged your proposal against the old "
                                f"definition. Nothing was written. Read {today.pin} again, and propose it again if it still makes sense")
        for known in schema.revisions[today.name].values():
            if (known.kind, known.definition.split()) == wanted:
                hint = "" if known == today else f". To use it in a view: malleable switch VIEW {known.pin}"
                raise SpecError(f"that is what {known.pin} means already{hint}")
        return next((p for p in self._waiting(today) if (p.kind, p.definition.split()) == wanted), None)

    @_writes
    def _record(self, today: Column, proposed: Side, note: str, found: Judgment) -> Proposal:
        """The gate can take long to judge, and holds up no writer meanwhile. So look again before writing."""
        if open_one := self._asked_already(today, proposed):
            return open_one
        definition = proposed.definition
        number = self._give_out("proposal", "", self._newest("id", "proposal"))
        proposal = Proposal(number, today.name, today.rev, today.wording, proposed.kind, definition, note, found.verdict, found.reason, found.judged_by,
                            STATUS[found.verdict])
        detail = {"definition": definition, "kind": proposed.kind, "note": note, "verdict": found.verdict, "reason": found.reason, "judged_by": found.judged_by}
        with self._change("propose", f"{proposal.label} {proposal.pin}", detail) as commit:
            if proposal.status == "kept apart":
                proposal = self._keep_apart(proposal, commit)
            self._write_proposal(proposal)
        return proposal

    def _write_proposal(self, p: Proposal) -> None:
        self.con.execute(f"insert into {self._table('proposal')} values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            p.id, p.column, p.rev, p.wording, p.kind, p.definition, p.note, p.verdict, p.reason, p.judged_by, p.status, p.new_rev])

    def proposal(self, label: str | int) -> Proposal:
        number = re.fullmatch(r"[Pp]?([1-9][0-9]{0,8})", str(label))
        row = self.con.execute(f"select * from {self._table('proposal')} where id = ?", [int(number[1])]).fetchone() if number else None
        if not row:
            raise SpecError(f"no proposal {label}{self._here()}")
        return Proposal(*row)

    def proposals(self) -> list[Proposal]:
        return [Proposal(*r) for r in self.con.execute(f"select * from {self._table('proposal')} order by id").fetchall()]

    def _waiting(self, today: Column) -> list[Proposal]:
        return [p for p in self.proposals() if p.status == "waiting" and (p.column, p.rev, p.wording) == (today.name, today.rev, today.wording)]

    @_writes
    def decide(self, label: str | int, same_meaning: bool, reason: str) -> Proposal:
        """A person's answer when the gate asked. It is logged under their name. A "new meaning" verdict cannot be overruled."""
        if not isinstance(same_meaning, bool):
            raise SpecError(f"same_meaning must be True or False, not {same_meaning!r}")
        proposal = self.proposal(label)
        if proposal.status != "waiting":
            raise GateRefused(f"{proposal.label} is not waiting for an answer: the gate said {proposal.verdict!r}, and it is {proposal.status}")
        answer = replace(proposal, status="ready" if same_meaning else "kept apart")
        with self._change("decide", f"{proposal.label} {proposal.pin}", {"same_meaning": same_meaning, "reason": text(reason, "the reason")}) as commit:
            if not same_meaning:
                answer = self._keep_apart(answer, commit)
            self.con.execute(f"update {self._table('proposal')} set status = ?, new_rev = ? where id = ?", [answer.status, answer.new_rev, answer.id])
        return answer

    def merge(self, label: str | int, expected_version: int | None = None) -> Proposal:
        """Put a cleared wording in force. Raises GateRefused, and changes nothing, for anything the gate did not clear.
        expected_version: the version of the column's definition that you read. ConflictError if it has another one by now."""
        with self._transaction():
            proposal = self.proposal(label)
            if proposal.status == "merged":
                return proposal
            today = self.schema.revision(proposal.column, proposal.rev)
            _expect(today.pin, expected_version, today.version)
            refusal = self._refusal(proposal, today)
            if not refusal:
                with self._change("merge", f"{proposal.label} {proposal.pin}", {"before": today.definition, "after": proposal.definition}) as commit:
                    self._write_meaning(replace(today, definition=proposal.definition, wording=today.wording + 1), commit)
                    self.con.execute(f"update {self._table('proposal')} set status = 'merged' where id = ?", [proposal.id])
                return replace(proposal, status="merged")
            with self._change("merge refused", f"{proposal.label} {proposal.pin}", {"verdict": proposal.verdict, "why": refusal}):
                pass
        raise GateRefused(refusal)

    def _refusal(self, p: Proposal, today: Column) -> str | None:
        waiting = [other.label for other in self._waiting(today) if other.id != p.id]
        if p.status == "kept apart":
            return (f"{p.label} is a new meaning, so it cannot replace {p.pin}. It is kept apart as {p.new_pin}. "
                    f"To use it in one view: malleable switch VIEW {p.new_pin}")
        if p.status == "waiting":
            return f"the gate asked about {p.label}, and nobody has answered. To answer: malleable decide {p.label} same|new --why REASON"
        if p.wording != today.wording:
            return f"{p.label} was judged against an older wording of {p.pin}. Propose it again"
        if waiting:
            return (f"the gate asked about {', '.join(waiting)} for {p.pin}, and nobody has answered. Rewording a proposal does not get around "
                    f"that. To answer: malleable decide {waiting[0]} same|new --why REASON")
        return None

    def _keep_apart(self, proposal: Proposal, commit: int) -> Proposal:
        rev = proposal.new_rev or self._give_out("revision", proposal.column, self._newest("rev", "meaning", f"column_name = {literal(proposal.column)}"))
        today = self.schema.revision(proposal.column, proposal.rev)
        self._write_meaning(replace(today, kind=proposal.kind, definition=proposal.definition, rev=rev, wording=1), commit)
        return replace(proposal, new_rev=rev)

    def readers(self, column: str) -> list[View]:
        """The newest version of every view that reads a column, under any pin."""
        self.schema.find(column)
        return [v for v in map(self.view, self.names()) if column in v.pins]

    def affected(self, target: str) -> list[Effect]:
        """What each view that reads a column would show under another pin. target is a pin, or a proposal that was kept apart."""
        if re.fullmatch(r"[Pp]?\d+", target):
            proposal = self.proposal(target)
            if not proposal.new_pin:
                raise SpecError(f"{proposal.label} has no revision of its own, so there is nothing to compare. "
                                f"Views that read {proposal.column}: {', '.join(v.name for v in self.readers(proposal.column)) or 'none'}")
            target = proposal.new_pin
        new = self.schema.find(target)
        return [self.diff(v.name, target) for v in self.readers(new.name) if v.pins[new.name] != new.rev]

    def diff(self, label: str, pin: str) -> Effect:
        """What one view would show under another pin."""
        view, schema = self.view(label), self.schema
        new = schema.find(pin)
        if new.name not in view.pins:
            raise SpecError(f"{view.name} does not read {new.name}. It reads: {', '.join(view.pins) or 'no column'}")
        try:
            columns, before = self.rows(view.label)
        except SpecError as e:
            return Effect(view, f"{new.name}@{view.pins[new.name]}", new.pin, [], [], [], str(e))
        effect = Effect(view, f"{new.name}@{view.pins[new.name]}", new.pin, columns, before, before)
        try:
            return replace(effect, after=self.con.execute(self._sql(view.spec, {**view.pins, new.name: new.rev}, schema)).fetchall())
        except (SpecError, duckdb.Error) as e:
            return replace(effect, problem=str(e).splitlines()[0])

    @_writes
    def switch(self, name: str, pin: str, expected_version: int | None = None) -> Effect:
        """Opt one view in to another meaning. It gets a new version, the old one stays readable, and no other view is touched.
        expected_version: the version you read. ConflictError if the view has another one by now."""
        _expect(name, expected_version, self.view(name).version)
        effect = self.diff(name, pin)
        view, new = effect.view, self.schema.find(pin)
        if name != view.name:
            raise SpecError(f"switch the view itself, not a version of it: {view.name}")
        if view.pins[new.name] == new.rev:
            return effect
        if effect.problem:
            raise SpecError(f"{view.name} cannot take {new.pin}: {effect.problem}")
        if not first(self.con.execute("select exists(from _malleable.fact where column_name = ? and rev = ?)", [new.name, new.rev]))[0]:
            where = f". Files are loaded on main, so if {new.pin} is new{self._here()}, merge the branch before that" if self.branch != MAIN else ""
            raise SpecError(f"{new.pin} has no values yet, so {view.name} would lose its {new.name}. Load a file with a {new.pin} column first{where}")
        spec = {**view.spec, "pins": {**view.pins, new.name: new.rev}}
        switched = self._write_view(View(name, self._used(name) + 1, view.request, spec), self._sql(spec, spec["pins"]), view.spec, "switch",
                                    {"from": effect.pin, "to": effect.new_pin})
        return replace(effect, view=switched)

    def log(self) -> list[Event]:
        rows = self.con.execute("select * from _malleable.event order by id").fetchall()
        return [Event(i, at, author, action, subject, json.loads(detail)) for i, at, author, action, subject, detail in rows]

    # ---- branches

    def _table(self, name: str) -> str:
        return _table(name, self.branch)

    def _here(self) -> str:
        return "" if self.branch == MAIN else f" on the branch {self.branch}"

    def _branch_names(self) -> list[str]:
        return [r[0] for r in self.con.execute("select name from _malleable.branch order by 1").fetchall()]

    def _newest(self, number: str, table: str, where: str = "true") -> int:
        """The highest number that is on any branch now."""
        every = " union all ".join(f"select {number} as n from {_table(table, b)} where {where}" for b in (MAIN, *self._branch_names()))
        return int(first(self.con.execute(f"select coalesce(max(n), 0) from ({every})"))[0])

    def _remember(self, scope: str, query: str) -> None:
        """query gives names and numbers. A number that is lower than the one remembered changes nothing."""
        self.con.execute(f"insert into _malleable.highest select {literal(scope)}, name, number from ({query}) as given(name, number) "
                         "on conflict do update set number = greatest(number, excluded.number)")

    def _remembered(self, scope: str, name: str) -> int:
        row = self.con.execute("select number from _malleable.highest where scope = ? and name = ?", [scope, name]).fetchone()
        return row[0] if row else 0

    def _give_out(self, scope: str, name: str, newest: int) -> int:
        """The next number, for the whole store. A number means one thing on every branch, so a merge never has to change one."""
        number = max(newest, self._remembered(scope, name)) + 1
        self._remember(scope, f"select {literal(name)}, {number}")
        return number

    def _start_remembering(self) -> None:
        """A store from before numbers were remembered has numbers in use on main and on its branches."""
        tables = "select count(*) from duckdb_tables() where schema_name = '_malleable' and table_name in ('highest', 'past_version')"
        if first(self.con.execute(tables))[0] == 2:
            return
        with self._transaction():
            self.con.execute("create table if not exists _malleable.highest(scope varchar, name varchar, number integer not null, primary key (scope, name))")
            self.con.execute("create table if not exists _malleable.past_version(branch varchar, name varchar, version integer, commit_id integer not null, "
                             "primary key (branch, name, version))")
            for name in (MAIN, *self._branch_names()):
                self.on(name)._remember_numbers()

    def _view_scope(self) -> str:
        return f"view on {self.branch}"

    def _remember_numbers(self) -> None:
        """Every number in use on this branch, before the branch goes away."""
        self._remember("proposal", f"select '', max(id) from {self._table('proposal')} having count(*) > 0")
        self._remember("revision", f"select column_name, max(rev) from {self._table('meaning')} group by 1")
        self._remember_versions()

    def _remember_versions(self) -> None:
        """Before versions of views go away."""
        self._remember(self._view_scope(), f"select name, max(version) from {self._table('saved_view')} group by 1")
        self.con.execute(f"insert into _malleable.past_version select {literal(self.branch)}, name, version, commit_id from {self._table('saved_view')} "
                         "on conflict do nothing")

    def _used(self, name: str) -> int:
        """The highest version that a view of this name ever had on this branch."""
        now = first(self.con.execute(f"select coalesce(max(version), 0) from {self._table('saved_view')} where name = ?", [name]))[0]
        return max(int(now), self._remembered(self._view_scope(), name))

    def _histories(self) -> Histories:
        return self._read_histories(f"""select name, max(version), list(commit_id order by version) from {self._table('saved_view')} group by 1 union all
            select column_name || '@' || rev, max(wording), list(commit_id order by wording) from {self._table('meaning')} group by 1""")

    def _base(self) -> Histories:
        return self._read_histories(f"select name, coalesce(version, len(commits)), commits from {self._table('base')}")

    def _read_histories(self, query: str) -> Histories:
        return {name: History(version, tuple(commits)) for name, version, commits in self.con.execute(query).fetchall()}

    def list_branches(self) -> list[Branch]:
        rows = self.con.execute("select b.name, b.from_branch, e.author, e.happened from _malleable.branch b join _malleable.event e on e.id = b.commit_id "
                                "order by 1").fetchall()
        return [Branch(name, parent, author, at, {n: h.version for n, h in self.on(name)._base().items()}) for name, parent, author, at in rows]

    @_writes
    def create_branch(self, name: str, from_branch: str = MAIN) -> Branch:
        """A copy of the definitions to work on. Nothing done on it shows on main or on another branch before merge_branch()."""
        if not isinstance(name, str) or not BRANCH_NAME.fullmatch(name):
            raise SpecError(f"bad branch name {name!r}: use lower-case letters, digits, hyphens and underscores")
        if name in (MAIN, *self._branch_names()):
            raise SpecError(f"there is a branch {name!r} already")
        main, parent = self.on(MAIN), self.on(from_branch)
        with main._change("create branch", name, {"from": from_branch}) as commit:
            self.con.execute("insert into _malleable.branch values (?, ?, ?)", [name, from_branch, commit])
            branch = self.on(name)
            self.con.execute(f"create table {branch._table('proposal')}({DEFINITIONS['proposal']})")
            for table in ("meaning", "saved_view"):
                self.con.execute(f"create table {branch._table(table)}({DEFINITIONS[table]})")
            branch._copy(parent, main._histories() if from_branch == MAIN else parent._base())
            if from_branch != MAIN:
                self.con.execute(f"insert into {branch._table('proposal')} from {parent._table('proposal')} where {CLOSED}")
        return next(b for b in self.list_branches() if b.name == name)

    def _numbers(self, source: Store) -> list[tuple[str, int, int]]:
        """Each version of a view of source, and the number that it gets on this branch. A commit keeps the number that it has here now, or else
        the one on source. If this branch gave that number to another commit, or may have, the version and all after it get new numbers: the
        order of the versions stays."""
        every = f"select name, version, commit_id from {self._table('saved_view')}"
        shown = {(name, commit): number for name, number, commit in self.con.execute(every).fetchall()}
        past = {(name, number): commit for name, number, commit in self.con.execute(
            "select name, version, commit_id from _malleable.past_version where branch = ?", [self.branch]).fetchall()}
        used, theirs = (dict(self.con.execute("select name, number from _malleable.highest where scope = ?", [s._view_scope()]).fetchall())
                        for s in (self, source))
        given: list[tuple[str, int, int]] = []
        last: dict[str, int] = {}
        for name, version, commit, newest in self.con.execute(f"""select name, version, commit_id, max(version) over (partition by name)
                from {source._table('saved_view')} order by name, version""").fetchall():
            number, before, highest = shown.get((name, commit), version), last.get(name, 0), used.get(name, 0)
            if number <= before or (number <= highest and past.get((name, number)) != commit):
                number = max(before, highest, newest, theirs.get(name, 0)) + 1
            last[name] = number
            given.append((name, version, number))
        return given

    def _copy(self, source: Store, base: Histories) -> None:
        self._remember_versions()
        numbers = self._numbers(source)  # before the next line, which adds numbers that this branch never showed
        self._remember(self._view_scope(), f"select name, number from _malleable.highest where scope = {literal(source._view_scope())}")
        self.con.execute(f"create or replace table {self._table('base')}(name varchar primary key, version integer not null, commits integer[] not null)")
        self.con.executemany(f"insert into {self._table('base')} values (?, ?, ?)", [[name, h.version, list(h.commits)] for name, h in base.items()])
        for table in ("meaning", "saved_view"):
            self.con.execute(f"create or replace table {self._table(table)}({DEFINITIONS[table]})")
        self.con.execute(f"insert into {self._table('meaning')} select * from {source._table('meaning')} order by rowid")
        self.con.execute(f"""insert into {self._table('saved_view')} select v.* replace (n.number as version) from {source._table('saved_view')} v
            join (select unnest(?::varchar[]) as name, unnest(?::integer[]) as version, unnest(?::integer[]) as number) n
            on n.name = v.name and n.version = v.version order by v.rowid""", [[n[i] for n in numbers] for i in range(3)])

    @_writes
    def delete_branch(self, name: str, discard: bool = True) -> None:
        """Whatever was not merged is gone. The log names it. discard False: refuse instead if there is any."""
        self._not_main(name)
        branch, main = self.on(name), self.on(MAIN)
        lost = {c.name: c.branch for c in changes(branch._base(), main._histories(), branch._histories())}
        if (unmerged := [*lost, *branch._open_proposals()]) and not discard:
            raise ConflictError(f"{name} has changes that are not merged: {', '.join(unmerged)}. Nothing was deleted")
        with main._change("delete branch", name, {"not merged": lost}):
            branch._remember_numbers()
            for table in (*DEFINITIONS, "base"):
                self.con.execute(f"drop table {branch._table(table)}")
            self.con.execute("delete from _malleable.branch where name = ?", [name])

    def _open_proposals(self) -> list[str]:
        return [p.label for p in self.proposals() if p.status in ("ready", "waiting")]

    @staticmethod
    def _not_main(name: str) -> None:
        if name == MAIN:
            raise SpecError("main is what branches are made from and merged into. Name another branch")

    def preview_branch_merge(self, name: str) -> BranchMerge:
        """What merge_branch() would do, and every conflict that stops it. Nothing is changed to find out."""
        with self.snapshot():
            plan = self._plan(name)
        main, branch = self.on(MAIN), self.on(name)
        return replace(plan, changes=[self._with_rows(c, main, branch) for c in plan.changes])

    @staticmethod
    def _with_rows(change: BranchChange, main: Store, branch: Store) -> BranchChange:
        if "@" in change.name or not change.main or not change.branch:
            return change
        try:
            (_, before), (_, after) = main.rows(f"{change.name}@v{change.main}"), branch.rows(f"{change.name}@v{change.branch}")
        except SpecError:
            return change
        return replace(change, rows_out=len(_without(before, after)), rows_in=len(_without(after, before)))

    def _plan(self, name: str) -> BranchMerge:
        self._not_main(name)
        main, branch = self.on(MAIN), self.on(name)
        theirs, ours = main.schema, branch.schema
        found, on_main, on_branch = [], main._histories(), branch._histories()
        for change in changes(branch._base(), on_main, on_branch):
            column, _, rev = change.name.partition("@")
            if rev:
                mine = ours.revision(column, int(rev))
                same = [c for c in theirs.revisions[column].values() if (c.kind, c.definition.split()) == (mine.kind, mine.definition.split())]
                if change.conflict:
                    change = replace(change, conflict=f"{change.conflict}. Main says {theirs.revision(column, int(rev)).definition!r}, "
                                                      f"and the branch says {mine.definition!r}")
                elif same and not change.main:
                    change = replace(change, conflict=f"{change.name} is a new meaning on the branch, and main has the same one as {same[0].pin}")
            elif change.branch and not change.conflict:
                lowest = branch.history(change.name)[kept(on_main.get(change.name, History()), on_branch[change.name])]
                if lowest.version <= (used := main._used(change.name)):
                    change = replace(change, conflict=f"{change.name} is at version {change.branch} on the branch, and main has used the versions of "
                                                      f"{change.name} up to {used} since the branch began, so {lowest.label} would mean two things")
            found.append(change)
        began = first(self.con.execute("select commit_id from _malleable.branch where name = ?", [name]))[0]
        return BranchMerge(name, found, began, branch._open_proposals(), main._blocked(branch))

    def _to_land(self, branch: Store) -> list[Proposal]:
        known = {p.id for p in self.proposals()}
        return [p for p in branch.proposals() if p.id not in known and p.status in ("merged", "kept apart")]

    def _blocked(self, branch: Store) -> list[str]:
        """Why main's gate would refuse the wordings of a branch. Only the first new wording of a pin can meet a question that waits on main."""
        found, revisions = [], self.schema.revisions
        for p in self._to_land(branch):
            today = revisions[p.column].get(p.rev)
            if p.status == "merged" and today and p.wording == today.wording and (why := self._refusal(replace(p, status="ready"), today)):
                found.append(why)
        return found

    def merge_branch(self, name: str, expected_main_versions: Mapping[str, int] | None = None,
                     expected_branch_versions: Mapping[str, int] | None = None) -> BranchMerge:
        """Put everything a branch changed in force on main, or nothing. The branch stays, and starts again from what main is then.

        A new wording lands only with the proposal that the gate cleared for it, and main's own gate looks at that proposal once more: a question
        that waits for a person on main stops it. ConflictError names each definition that main changed too since the branch began.
        expected_main_versions, expected_branch_versions: what preview_branch_merge() gave. ConflictError if main or the branch has changed since."""
        try:
            with self._transaction():
                plan = self._plan(name)
                if plan.conflicts:
                    raise ConflictError(f"{name} cannot be merged, and nothing was changed. {'. '.join(c.conflict for c in plan.conflicts if c.conflict)}. "
                                        "Neither side was picked for you. Read both, make a new branch from main, and make the change again there")
                self.on(MAIN)._expect_all(plan, expected_main_versions)
                self.on(name)._expect_all(plan, expected_branch_versions)
                if plan.changes:
                    self.on(MAIN)._land(plan, self.on(name))
                return plan
        except (ConflictError, GateRefused) as e:
            with self.on(MAIN)._change("merge refused", name, {"why": str(e)}):
                pass
            raise

    def _expect_all(self, plan: BranchMerge, expected: Mapping[str, int] | None) -> None:
        if expected is None:
            return
        now = {n: h.version for n, h in self._histories().items()}
        wanted = plan.expected_main_versions
        if self.branch != MAIN:
            key, wanted, expected = plan.began_key, plan.expected_branch_versions, dict(expected)
            if key not in expected:
                raise ConflictError(f"you gave no {key}, which tells this branch from an older one of the same name. Nothing was changed. "
                                    "Give all the versions that the preview of the merge gives")
            if expected.pop(key) != wanted.pop(key):
                raise ConflictError(f"{plan.branch} was deleted and made again after you looked at it. Nothing was changed. "
                                    "Look at the preview of the merge again, then retry with the versions it gives")
        wrong = [f"{n} is at version {now.get(n, 0)} on {self.branch}, and you expected version {v}" for n, v in expected.items() if v != now.get(n, 0)]
        wrong += [f"{plan.branch} changes {n} too, and you gave no version for it" for n in wanted if n not in expected]
        if wrong:
            raise ConflictError(f"{'. '.join(wrong)}. Nothing was changed. Look at the preview of the merge again, then retry with the versions it gives")

    def _land(self, plan: BranchMerge, branch: Store) -> None:
        """self is main. A version keeps the commit that wrote it on the branch, so a branch made from that branch still knows it."""
        ours, theirs = branch._histories(), self._histories()
        landed = []
        for p in self._to_land(branch):
            if p.new_pin:
                self._keep_apart(p, ours[p.new_pin].commits[0])
            else:
                today = self.schema.revision(p.column, p.rev)
                if refusal := self._refusal(replace(p, status="ready"), today):
                    raise GateRefused(f"{plan.branch} cannot be merged, and nothing was changed: {refusal}")
                self._write_meaning(replace(today, definition=p.definition, wording=today.wording + 1), ours[p.pin].commits[today.wording])
            self._write_proposal(p)
            landed.append(p.label)
        for name in (c.name for c in plan.changes if "@" not in c.name):
            main, mine = theirs.get(name, History()), ours.get(name, History())
            stays = kept(main, mine)
            if main.version and not stays:
                self._remove_view(name)
            for view, commit in zip(branch.history(name)[stays:] if mine.version else [], mine.commits[stays:], strict=True):
                self._add_view(view, self._sql(view.spec, view.pins), commit)
        with self._change("merge branch", plan.branch, {"versions": {c.name: c.branch for c in plan.changes}, "proposals": landed}):
            branch._copy(self, self._histories())
            self.con.execute(f"delete from {branch._table('proposal')} where {CLOSED}")

    # ---- writing

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Reads in the block all see the store at one moment. Only for reads that cannot fail: DuckDB ends a transaction at its first error."""
        self.con.execute("begin transaction read only")
        try:
            yield
        finally:
            self.con.execute("rollback")

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """One transaction, and no other writer until it ends. Inside another one, it is a part of that. A store that on() makes inside a
        transaction is inside it too."""
        if self._writing:
            yield
            return
        with self.writer:
            self.con.execute("begin")
            self._writing = True
            try:
                self.on(self.branch)
                yield
                self.con.execute("commit")
            except BaseException:
                self.con.execute("rollback")
                raise
            finally:
                self._writing = False

    def _head(self) -> int:
        return int(first(self.con.execute("select coalesce(max(id), 0) from _malleable.event"))[0])

    @contextmanager
    def _maybe_change(self, action: str, subject: str) -> Iterator[tuple[int, dict]]:
        """One transaction and its log entry. Nothing is logged when the block leaves detail empty."""
        with self._transaction():
            commit, detail = self._head() + 1, dict[str, Any]()
            yield commit, detail
            if detail:
                now = datetime.now(UTC).isoformat(timespec="seconds")
                self.con.execute("insert into _malleable.event values (?, ?, ?, ?, ?, ?)",
                                 [commit, now, self.author, action, subject + self._here(), _json(detail)])

    @contextmanager
    def _change(self, action: str, subject: str, detail: Mapping[str, object]) -> Iterator[int]:
        with self._maybe_change(action, subject) as (commit, written):
            written.update(detail)
            yield commit

    def _write_meaning(self, c: Column, commit: int) -> None:
        self.con.execute(f"insert into {self._table('meaning')} values (?, ?, ?, ?, ?, ?, ?)",
                         [c.name, c.rev, c.wording, c.kind, c.definition, list(c.synonyms), commit])
