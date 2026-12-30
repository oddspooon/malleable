"""The malleable command. Exit codes: 0 done, 1 error, 2 wrong usage, 3 the gate refused, 4 a question only the user can answer."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from . import __version__, demo, llm, planner
from .branches import MAIN, BranchChange
from .errors import GateRefused, MalleableError, NameQuestion, SpecError
from .schema import KINDS
from .store import Effect, Proposal, Store, View

SHOWN_CHANGES = 20


def table(columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    cells = [list(columns), *(["" if v is None else " ".join(str(v).split()) for v in row] for row in rows)]
    widths = [max(len(r[i]) for r in cells) for i in range(len(columns))]
    lines = ["  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)).rstrip() for r in cells]
    return "\n".join([lines[0], "  ".join("-" * w for w in widths), *lines[1:]])


def count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def read_json(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise SpecError(f"cannot read {path}: {e.strerror}") from e
    except (ValueError, RecursionError) as e:
        raise SpecError(f"{path} is not JSON: {e}") from e


def how_many(given: str) -> int:
    if not given.isdecimal():
        raise argparse.ArgumentTypeError(f"{given!r} is not a whole number")
    return int(given)


def pinned(view: View) -> str:
    return ", ".join(f"{c}@{rev}" for c, rev in view.pins.items()) or "no column"


def say_proposal(p: Proposal) -> str:
    said = [f"{p.label} for {p.pin}: {p.verdict}", f"  Why: {p.reason}"]
    if p.status == "ready":
        said.append(f"  No view changes. To put the wording in force: malleable merge {p.label}")
    elif p.status == "waiting":
        said.append(f"  It stays out until a person answers: malleable decide {p.label} same|new --why REASON")
    elif p.status == "kept apart":
        said.append(f"  It is kept apart as {p.new_pin}. {p.pin} and every view that reads it stay as they are.\n"
                    f"  To use it, load values in a {p.new_pin} column, look at: malleable affected {p.new_pin}")
    return "\n".join(said)


def say_effect(e: Effect) -> str:
    if e.problem:
        return f"cannot switch: {e.problem}"
    if not e.changed:
        return "no change"
    if not e.removed and not e.added:
        return "same rows, another order"
    return f"{count(len(e.removed), 'row')} out, {count(len(e.added), 'row')} in, of {len(e.before)}"


def init(a: argparse.Namespace) -> None:
    if not a.demo:
        with Store.init(a.store, read_json(a.schema)) as store:
            print(f"Made {a.store} with {count(len(store.schema.columns), 'column')}: {', '.join(store.schema.columns)}")
        return
    folder = Path("demo")
    if folder.exists():
        raise MalleableError("there is a folder named demo here already")
    with Store.init(a.store, demo.SCHEMA) as store:
        demo.write(folder)
        loaded = store.load(folder / "items.csv")
    print(f"Made {a.store} and the folder demo. Loaded {count(loaded.snapshots, 'snapshot')} and {count(loaded.facts, 'fact')} about a made-up shop.")


def columns(store: Store, a: argparse.Namespace) -> None:
    schema = store.schema
    print(table(["column", "version", "kind", "read by", "definition"], [
        *([n, "", "key" if n == schema.key else "", "", d] for n, d in schema.fixed.items()),
        *([c.pin, c.version, c.kind, sum(v.pins[c.name] == c.rev for v in store.readers(c.name)), c.definition]
          for revs in schema.revisions.values() for c in revs.values())]))


def add_column(store: Store, a: argparse.Namespace) -> None:
    print(f"Added {store.add_column(a.name, a.kind, a.definition, a.synonym).pin}")


def load(store: Store, a: argparse.Namespace) -> None:
    done = store.load(a.file)
    print(f"Loaded {count(done.snapshots, 'snapshot')} and {count(done.facts, 'fact')}" if done.commit else "Nothing new in this file")


def create(store: Store, a: argparse.Namespace) -> None:
    spec, pins = read_json(a.spec), {c.name: c.rev for c in map(store.schema.find, a.pin)}
    view = store.edit_view(a.name, spec, a.request) if a.edit else store.create_view(a.name, spec, a.request, pins, a.held_at)
    print(f"Made {view.label}, which reads {pinned(view)}")


def ask(store: Store, a: argparse.Namespace) -> None:
    plan = (planner.ask_edit if a.edit else planner.ask)(store, a.name, a.request)
    print(f"Made {plan.view.label}, which reads {pinned(plan.view)}\n")
    print(table(*store.rows(plan.view.label)))


def show(store: Store, a: argparse.Namespace) -> None:
    if a.sql:
        print(store.sql(a.view))
    elif a.spec:
        print(json.dumps(store.view(a.view).spec, indent=2, ensure_ascii=False))
    else:
        names, rows = store.rows(a.view)
        print(table(names, rows[:a.limit]))
        if a.limit is not None and len(rows) > a.limit:
            print(f"... {count(len(rows) - a.limit, 'more row')}")


def list_views(store: Store, a: argparse.Namespace) -> None:
    print(table(["view", "version", "reads"], [[v.name, v.version, pinned(v)] for v in map(store.view, store.names())]))


def propose(store: Store, a: argparse.Namespace) -> None:
    print(say_proposal(store.propose(a.column, a.definition, a.kind, a.note)))


def decide(store: Store, a: argparse.Namespace) -> None:
    done = store.decide(a.proposal, a.answer == "same", a.why)
    if done.status == "ready":
        print(f"{done.label}: the meaning is the same. To put the wording in force: malleable merge {done.label}")
    else:
        print(f"{done.label}: kept apart as {done.new_pin}")


def affected(store: Store, a: argparse.Namespace) -> None:
    effects = store.affected(a.target)
    if not effects:
        print("No view would change")
        return
    print(table(["view", "reads", f"on {effects[0].new_pin}"], [[e.view.name, e.pin, say_effect(e)] for e in effects]))
    print("\nNothing was changed. To move one view: malleable switch VIEW " + effects[0].new_pin)


def diff(store: Store, a: argparse.Namespace) -> None:
    e = store.diff(a.view, a.pin)
    print(f"{e.view.name}: {e.pin} -> {e.new_pin}: {say_effect(e)}")
    changes = [["-", *r] for r in e.removed] + [["+", *r] for r in e.added]
    if changes:
        print(table(["", *e.columns], changes[:a.limit]))
        if len(changes) > a.limit:
            print(f"... {count(len(changes) - a.limit, 'more row')}")


def merge(store: Store, a: argparse.Namespace) -> None:
    done = store.merge(a.proposal)
    print(f"Merged {done.label}. {done.pin} now reads: {done.definition}\nNo view changed.")


def switch(store: Store, a: argparse.Namespace) -> None:
    e = store.switch(a.view, a.pin)
    if e.pin == e.new_pin:
        print(f"{e.view.name} reads {e.new_pin} already")
        return
    print(f"Switched {e.view.name} from {e.pin} to {e.new_pin}: {say_effect(e)}\nNo other view changed. The old one is {store.history(e.view.name)[-2].label}. "
          f"To go back: malleable switch {e.view.name} {e.pin}")


def drop(store: Store, a: argparse.Namespace) -> None:
    store.drop_view(a.view)
    print(f"Dropped {a.view} and its older versions")


def log(store: Store, a: argparse.Namespace) -> None:
    def brief(e: dict) -> str:
        for key in ("verdict", "to", "after", "reason", "definition"):
            if key in e:
                return str(e[key])
        return ", ".join(f"{k} {v}" for k, v in e.items() if isinstance(v, int)) or (str(e.get("request") or ""))
    print(table(["#", "when", "who", "what", "about", "detail"], [[e.id, e.at, e.author, e.action, e.subject, brief(e.detail)] for e in store.log()]))


def branches(store: Store, a: argparse.Namespace) -> None:
    print(table(["branch", "from", "who", "when"], [[b.name, b.from_branch, b.author, b.at] for b in store.list_branches()]))


def branch(store: Store, a: argparse.Namespace) -> None:
    made = store.create_branch(a.name, a.source)
    print(f"Made the branch {made.name} from {made.from_branch}. To work on it: malleable --branch {made.name} COMMAND")


def delete_branch(store: Store, a: argparse.Namespace) -> None:
    store.delete_branch(a.name)
    print(f"Deleted the branch {a.name}")


def merge_branch(store: Store, a: argparse.Namespace) -> None:
    def said(c: BranchChange) -> str:
        if c.conflict:
            return "CONFLICT"
        return "" if c.rows_out is None else f"{count(c.rows_out, 'row')} out, {count(c.rows_in or 0, 'row')} in"
    plan = store.preview_branch_merge(a.name) if a.preview else store.merge_branch(a.name)
    if not plan.changes:
        print(f"{a.name} has nothing that main does not have")
        return
    print(table(["changed", "main", "branch", ""], [[c.name, c.main or "none", c.branch or "none", said(c)] for c in plan.changes]))
    for c in plan.conflicts:
        print(f"\n{c.conflict}")
    for why in plan.blocked:
        print(f"\n{why}")
    if not plan.can_merge:
        print("\nNothing was changed. This stops the merge.")
        return
    print(f"\nNothing was changed. To merge: malleable merge-branch {a.name}" if a.preview else f"\nMerged {a.name} into main.")


def mcp(a: argparse.Namespace) -> None:
    from .mcp_server import build
    if a.transport == "stdio":
        build(a.store, llm.from_env()).run("stdio")
        return
    server = build(a.store, llm.from_env(), shared=True)
    print(f"Serving {a.store} at http://{a.host}:{a.port}/mcp. Anyone who can reach this address can use the store: it asks for no password.",
          file=sys.stderr, flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        server.run("streamable-http", host=a.host, port=a.port)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="malleable", description="Saved views that keep meaning what they meant.",
                                epilog="Exit codes: 0 done, 1 error, 2 wrong usage, 3 the gate refused, 4 a question only you can answer. "
                                       "MALLEABLE_LLM names a language model; see the README. Everything but ask works without one.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--store", default=os.environ.get("MALLEABLE_STORE", "malleable.duckdb"), help="the store's file (default: %(default)s)")
    p.add_argument("--branch", default=MAIN, help="the branch to work on (default: %(default)s)")
    subs = p.add_subparsers(required=True, metavar="COMMAND")

    def command(name: str, run: Callable[..., None], text: str) -> argparse.ArgumentParser:
        sub = subs.add_parser(name, help=text, description=text)
        sub.set_defaults(run=run)
        return sub

    s = command("init", init, "make a store")
    how = s.add_mutually_exclusive_group(required=True)
    how.add_argument("--schema", help="a JSON file with the key, dimensions and columns")
    how.add_argument("--demo", action="store_true", help="a made-up shop, with its files in the folder demo")
    command("columns", columns, "list columns, their meanings and how many views read each")
    s = command("add-column", add_column, "add a column")
    s.add_argument("name")
    s.add_argument("--kind", required=True, choices=KINDS)
    s.add_argument("--definition", required=True)
    s.add_argument("--synonym", action="append", default=[], help="another word people use for it")
    s = command("load", load, "add snapshots and facts from a CSV file")
    s.add_argument("file")
    s = command("create", create, "make a view from a spec written by hand")
    s.add_argument("name")
    s.add_argument("spec", help="a JSON file")
    s.add_argument("--request", help="the words the spec was made for. Then only names given in these words count")
    s.add_argument("--edit", action="store_true", help="make a new version of an existing view")
    s.add_argument("--pin", action="append", default=[], help="read another meaning from the start, such as price@2")
    s.add_argument("--held-at", type=int, metavar="N", help="see nothing after log entry N")
    s = command("ask", ask, "make a view from plain English, with a language model")
    s.add_argument("name")
    s.add_argument("request")
    s.add_argument("--edit", action="store_true", help="change an existing view")
    command("list", list_views, "list views and the meanings they read")
    s = command("show", show, "print a view, such as deals or deals@v1")
    s.add_argument("view")
    s.add_argument("--limit", type=how_many)
    s.add_argument("--sql", action="store_true", help="print its SQL instead")
    s.add_argument("--spec", action="store_true", help="print its stored spec instead")
    s = command("propose", propose, "propose another definition for a column and hear the gate's verdict")
    s.add_argument("column", help="price, or price@2")
    s.add_argument("definition")
    s.add_argument("--kind", choices=KINDS)
    s.add_argument("--note", default="")
    s = command("decide", decide, "answer the gate when it asked")
    s.add_argument("proposal")
    s.add_argument("answer", choices=["same", "new"])
    s.add_argument("--why", required=True)
    s = command("affected", affected, "show what each view would do under another meaning")
    s.add_argument("target", help="price@2, or a proposal such as P1")
    s = command("diff", diff, "show the rows one view would lose and gain under another meaning")
    s.add_argument("view")
    s.add_argument("pin")
    s.add_argument("--limit", type=how_many, default=SHOWN_CHANGES)
    s = command("merge", merge, "put a proposed wording in force, if the gate cleared it")
    s.add_argument("proposal")
    s = command("switch", switch, "move one view to another meaning")
    s.add_argument("view")
    s.add_argument("pin")
    s = command("drop", drop, "delete a view and its versions")
    s.add_argument("view")
    command("log", log, "print everything that happened")
    command("branches", branches, "list the branches")
    s = command("branch", branch, "make a branch: a copy of the views and definitions to work on")
    s.add_argument("name")
    s.add_argument("--from", dest="source", default=MAIN, metavar="BRANCH", help="the branch to copy (default: %(default)s)")
    s = command("merge-branch", merge_branch, "put what a branch changed in force on main, unless main changed the same things")
    s.add_argument("name")
    s.add_argument("--preview", action="store_true", help="show the changes and conflicts, and change nothing")
    s = command("delete-branch", delete_branch, "delete a branch and everything on it that was not merged")
    s.add_argument("name")
    s = command("mcp", mcp, "serve the store to AI agents over MCP: to one on standard input and output, or to many over HTTP")
    s.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio", help="(default: %(default)s)")
    s.add_argument("--host", default="127.0.0.1", help="for streamable-http (default: %(default)s). There is no password: keep it on this machine")
    s.add_argument("--port", type=int, default=8000, help="for streamable-http (default: %(default)s)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    p = parser()
    a = p.parse_args(argv)
    if a.run is create and a.edit and (a.pin or a.held_at is not None):
        p.error("--edit keeps what the view reads, so it takes no --pin and no --held-at. To move the view: malleable switch VIEW PIN")
    if a.run in (init, mcp) and a.branch != MAIN:
        p.error("--branch does not go with init or mcp. An agent names a branch in each call")
    try:
        if a.run in (init, mcp):
            a.run(a)
        else:
            with Store(a.store, llm.from_env()) as store:
                a.run(store.on(a.branch), a)
    except GateRefused as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 3
    except NameQuestion as e:
        print(f"Question: {e}", file=sys.stderr)
        return 4
    except MalleableError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0
