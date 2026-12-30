"""A request in plain English to a spec, through whatever language model you set up.

The model gets the store's column definitions, some sample values, and the request. It never gets rows, and what it writes back is only a
spec: the compiler checks it like one written by hand. A spec that fails goes back once with the reason. A question about names goes to the
user instead, at once: the model never hears of it.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .compiler import ALLOWED, WINDOW_ONLY
from .errors import ModelError, NameQuestion, SpecError
from .gate import Complete
from .naming import labelled
from .schema import DAY, HISTORY
from .store import Store, View
from .syntax import listed

GUIDE = """You write specs for saved views. A spec is one JSON object. It says which rows and columns a view shows, and a compiler turns it \
into SQL. Answer with that object and nothing around it.

What the store holds: one %KEY% is a record. A record has a snapshot for each day it was seen. Columns are measured on snapshots.

Keys of a spec. Use only the ones you need:
  "from"               "record" gives one row per %KEY%, from its newest snapshot. This is the default. "snapshot" gives one row per %KEY% and \
day, for requests about every day or every snapshot. A spec in this place gives the rows of that spec
  "as_of"              "YYYY-MM-DD": ignore later snapshots. Only when the request names one day for the whole view
  "columns"            required. A list of column names and {"expr": "..."} for calculations, in the order the request gives
  "where"              a condition on rows
  "group_by"           a list of expressions, to get one row per group. Rows with an empty group are left out unless "keep_empty_groups" is true
  "having"             a condition on groups
  "order_by"           a list such as ["price desc", "brand"]. Only when the request asks for an order
  "limit"              a number of rows. Only when the request gives or implies one
  "joins"              [{"as": "b", "spec": {...}, "on": ["brand"], "kind": "left"}]. Then b.price is a column of that spec. "inner" drops \
rows without a match

Expressions are DuckDB SQL, without subqueries. Allowed functions: %FUNCTIONS%.
Some of them exist only here:
  at(column, 'YYYY-MM-DD')     the record's value on that day
  changed(column)              whether the record's snapshots hold different values
  is_percent(c), is_dollar(c)  the unit of one value in a column of the kind "amount off"
  filled(a, b)                 how many of these columns have a value
  quote(column)                the words that support the value, if they were recorded

Columns of this store:
%COLUMNS%

How to choose:
- Show what the request asks to see and nothing more. A column used only to filter or sort is not shown.
- Rows that are not groups are records, so show %KEY% first, unless the request puts it elsewhere or leaves it out. A view of groups starts with the group.
- Never invent a name for a column. The store names them. Add "name" to a column only if the request itself gives that name ("called X", "rename \
Y to X", "the headers should be X and Y"), and then copy it letter by letter. "The average price" describes a column and does not name it.
- If two columns would be the same column of the store, write both and name neither. The store asks the user.
- Numbers are plain: 20 for 20%, 9.5 for $9.50. Values of kind yes/no are 'yes' and 'no'. Text is compared exactly, so use the values listed \
above, or ilike '%word%' for words inside a text.
- An empty value means nobody recorded one. "Has a code" is code is not null. "Without a code" is code is null.
- A percent-off question about a column of the kind "amount off" needs is_percent(column) as well.
- For the best row in each group, put row_number() over (partition by g order by c) = 1 in "where", with c is not null.
- Round only if asked.
"""

EXAMPLES = [
    ("Names of all the records, with their newest day.", {"columns": ["%KEY%", "last_day"]}),
    ("How many records were seen on each day? Latest day first.",
     {"from": "snapshot", "columns": ["day", {"expr": "count(*)"}], "group_by": ["day"], "order_by": ["day desc"]}),
    ("The first ten records seen more than once, with the number of snapshots in a column called times_seen.",
     {"columns": ["%KEY%", {"name": "times_seen", "expr": "snapshots"}], "where": "snapshots > 1", "limit": 10}),
]

EDIT = """Change an existing view.
It was made for this request: %REQUEST%
Its spec: %SPEC%
The change: %CHANGE%
Answer with the whole new spec. Leave everything the change does not mention as it is, names included ("asked" shows the words that gave a name). \
Put an added column last unless the change says where."""


@dataclass(frozen=True)
class Plan:
    view: View
    calls: int


def column_lines(store: Store, pins: Mapping[str, int] | None = None, held_at: int | None = None) -> str:
    base, lines = store.schema, []
    schema = base if pins is None else base.pinned(pins)
    for name, definition in {**schema.fixed, **HISTORY}.items():
        values = store.values(name, 25, pins, held_at) if name in schema.dimensions else []
        lines.append(f"- {name}: {definition}." + (f" Values: {json.dumps(values, ensure_ascii=False)}" if values else ""))
    for c in schema.columns.values():
        values = store.values(c.name, 8, pins, held_at) if c.kind == "text" else []
        lines.append(f"- {c.name} ({c.kind}): {c.definition}." + (f" Revision: {c.pin}." if pins is not None else "")
                     + (f" Also called: {', '.join(c.synonyms)}." if c.synonyms else "")
                     + (f" For example: {json.dumps([v[:60] for v in values], ensure_ascii=False)}" if values else ""))
    days = store.values(DAY, 400, pins, held_at)
    return "\n".join([*lines, f"Snapshots run from {min(days)} to {max(days)}." if days else "There are no snapshots yet."])


def system_prompt(store: Store, pins: Mapping[str, int] | None = None, held_at: int | None = None) -> str:
    functions = f"{listed(ALLOWED - WINDOW_ONLY)}; and with over (...): {listed(WINDOW_ONLY)}"
    examples = "\n".join(f"Request: {request}\n{json.dumps(spec)}" for request, spec in EXAMPLES)
    guide = GUIDE.replace("%FUNCTIONS%", functions) + "\nExamples:\n" + examples
    return guide.replace("%KEY%", store.schema.key).replace("%COLUMNS%", column_lines(store, pins, held_at))


def parse(reply: str) -> dict:
    try:
        spec: dict = json.loads(reply[reply.find("{"):reply.rfind("}") + 1])
        return spec
    except ValueError as e:
        raise SpecError(f"the reply is not one JSON object: {e}") from e


def ask(store: Store, name: str, request: str) -> Plan:
    """Make a view from the user's words. NameQuestion is for the user, and nothing was made then."""
    return _run(store, f"Request: {request}", lambda spec: store.create_view(name, spec, request))


def ask_edit(store: Store, name: str, request: str) -> Plan:
    parent = store.view(name)
    message = (EDIT.replace("%REQUEST%", parent.request or "(its spec was written by hand)")
               .replace("%SPEC%", json.dumps(labelled(parent.spec), ensure_ascii=False)).replace("%CHANGE%", request))
    # The same pins and held time that Store.edit_view will use.
    return _run(store, message, lambda spec: store.edit_view(name, spec, request, parent.version),
                store.edit_pins(name), parent.spec.get("held_at"))


def _run(store: Store, message: str, write: Callable[[dict], View], pins: Mapping[str, int] | None = None, held_at: int | None = None) -> Plan:
    if store.model is None:
        raise ModelError("no language model is set up. Set MALLEABLE_LLM, or write the spec by hand: malleable create NAME SPEC.json")
    model: Complete = store.model
    system = system_prompt(store, pins, held_at)
    reply = model(system, message)
    try:
        return Plan(write(parse(reply)), 1)
    except NameQuestion:
        raise
    except SpecError as e:
        again = f"{message}\n\nYou answered:\n{reply}\nThat spec cannot be used: {e}\nAnswer with a corrected spec."
    try:
        return Plan(write(parse(model(system, again))), 2)
    except SpecError as e:
        if isinstance(e.__cause__, NameQuestion):
            raise e.__cause__ from None
        raise
