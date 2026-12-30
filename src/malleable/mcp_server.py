"""The store as MCP tools, so that an AI agent works under the same rules as a person.

Alone, on standard input and output, the server opens the store for each call and closes it after, so the command line can be used in between.
Shared, over HTTP, it keeps the store open until it stops, and no other process can open the file. Each call runs on a thread of its own with
its own session: reads run side by side, and writes one at a time. There is no tool to answer for a person when the gate asked: that is
`malleable decide`.
"""
from __future__ import annotations

import functools
import json
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, planner
from .branches import MAIN, BranchMerge
from .errors import ConflictError, GateRefused, MalleableError, NameQuestion, SpecError
from .gate import Complete
from .naming import labelled
from .store import Effect, Proposal, Store

INSTRUCTIONS = """Saved views over versioned column meanings. A view keeps the meaning it was made with.
To change what a column means: propose_change, then follow the verdict. "merge": merge_change puts the wording in force. "new meaning": it is \
kept apart under its own pin such as price@2, and merge_change refuses. "ask": a person has to answer with `malleable decide`; tell the user \
and stop. switch_view moves one view to another pin. Do that only for the view the user named, after showing them diff_view.
Other agents may work here too. To change a view or a column's definition you give expected_version, the version you read. If a tool \
answers "Conflict", somebody changed it first: read it again, look at what changed, and only then retry.
To try things out alone, use create_branch and give its name as branch to the other tools. Then preview_branch_merge, and merge_branch.
When a tool asks what a column should be called, pass the question to the user."""
Count = Annotated[int, Field(ge=0)]
Version = Annotated[int, Field(ge=1, description="The version you read. Refused if somebody has changed it since")]
BranchName = Annotated[str, Field(description="The branch to work on")]
READS, WRITES = ToolAnnotations(read_only_hint=True), ToolAnnotations(read_only_hint=False, destructive_hint=False)
DELETES = ToolAnnotations(read_only_hint=False, destructive_hint=True)


def _proposal(p: Proposal) -> dict[str, Any]:
    return {"proposal": p.label, "column": p.pin, "verdict": p.verdict, "reason": p.reason, "status": p.status, "kept_apart_as": p.new_pin,
            "column_version": p.version}


def _effect(e: Effect, limit: int) -> dict[str, Any]:
    return {"view": e.view.name, "version": e.view.version, "reads": e.pin, "would_read": e.new_pin, "changes": e.changed,
            "cannot_switch": e.problem, "columns": e.columns,
            "rows_out": e.removed[:limit], "rows_in": e.added[:limit], "rows_out_count": len(e.removed), "rows_in_count": len(e.added)}


def _merge(m: BranchMerge) -> dict[str, Any]:
    return {"branch": m.branch, "changes": [{"name": c.name, "version_when_branched": c.base, "main_version": c.main, "branch_version": c.branch,
                                             "conflict": c.conflict, "rows_out_count": c.rows_out, "rows_in_count": c.rows_in} for c in m.changes],
            "proposals_left_open": m.left_open, "blocked_by": m.blocked}


def build(path: str, model: Complete | None = None, shared: bool = False) -> MCPServer:
    """shared: keep the store open while the server runs, for many agents at a time. Otherwise it is open only during a call."""
    Store(path).close()
    kept: Store | None = None
    writer = threading.RLock()

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        nonlocal kept
        if not shared:
            yield
            return
        kept = Store(path, model)
        try:
            yield
        finally:
            with kept.writer:  # a write that is under way ends first
                kept.close()

    server: MCPServer = MCPServer("malleable", instructions=INSTRUCTIONS, version=__version__, log_level="WARNING", lifespan=lifespan)

    def tool(annotations: ToolAnnotations) -> Callable[[Callable[..., dict[str, Any]]], None]:
        def register(run: Callable[..., dict[str, Any]]) -> None:
            @functools.wraps(run)
            def call(*args: Any, **kwargs: Any) -> dict[str, Any]:
                try:
                    return run(*args, **kwargs)
                except GateRefused as e:
                    raise ToolError(f"Refused by the gate, nothing was changed: {e}") from e
                except ConflictError as e:
                    raise ToolError(f"Conflict, your change was not made: {e}") from e
                except NameQuestion as e:
                    raise ToolError(f"Question for the user, nothing was made: {e}") from e
                except MalleableError as e:
                    raise ToolError(str(e)) from e
            server.tool(annotations=annotations)(call)
        return register

    @contextmanager
    def store(branch: str = MAIN) -> Iterator[Store]:
        with kept.session() if kept else Store(path, model) as s:
            s.writer = kept.writer if kept else writer
            yield s.on(branch)

    @tool(READS)
    def describe_store(branch: BranchName = MAIN) -> dict[str, Any]:
        """List the columns with every meaning they have, and the saved views with their specs and the meanings they read. Each has
        the version that you give as expected_version to change it."""
        with store(branch) as s, s.snapshot():
            schema = s.schema
            return {"branch": branch, "key": schema.key, "key_and_dimensions": schema.fixed, "rules": list(schema.rules),
                    "columns": [{"pin": c.pin, "kind": c.kind, "version": c.version, "definition": c.definition}
                                for revs in schema.revisions.values() for c in revs.values()],
                    "views": [{"name": v.name, "version": v.version, "pins": v.pins, "request": v.request, "spec": labelled(v.spec)}
                              for v in map(s.view, s.names())],
                    "open_proposals": [_proposal(p) for p in s.proposals() if p.status in ("ready", "waiting")]}

    @tool(READS)
    def read_view(view: str, limit: Count = 100, branch: BranchName = MAIN) -> dict[str, Any]:
        """Read the rows of a view: "deals" for its newest version, "deals@v1" for an older one."""
        with store(branch) as s:
            columns, rows = s.rows(view)
            return {"columns": columns, "rows": rows[:limit], "row_count": len(rows)}

    @tool(READS)
    def spec_guide(branch: BranchName = MAIN) -> dict[str, Any]:
        """Read how to write a spec for create_view, with this store's columns and values."""
        with store(branch) as s:
            return {"guide": planner.system_prompt(s)}

    @tool(WRITES)
    def create_view(name: str, request: str, spec: dict[str, Any], edit: bool = False, expected_version: Version | None = None,
                    branch: BranchName = MAIN) -> dict[str, Any]:
        """Make a view from a spec, or with edit a new version of one. request is the user's own words, copied exactly: a column gets a
        special name only if these words give it. Read spec_guide first. edit needs expected_version, the version of the view you read."""
        if edit and expected_version is None:
            raise SpecError(f"edit needs expected_version: the version of {name} that you read. describe_store shows it")
        if not edit and expected_version is not None:
            raise SpecError("expected_version is for a view that exists. To change one, set edit to true")
        with store(branch) as s:
            made = s.edit_view(name, spec, request, expected_version) if edit else s.create_view(name, spec, request)
            columns, rows = s.rows(made.label)
            return {"view": made.label, "version": made.version, "pins": made.pins, "columns": columns, "first_rows": rows[:10], "row_count": len(rows)}

    @tool(WRITES)
    def propose_change(column: str, definition: str, kind: str | None = None, note: str = "", branch: BranchName = MAIN) -> dict[str, Any]:
        """Propose another definition for a column, such as price or price@2, and get the gate's verdict. No view changes. merge_change takes the
        column_version you get back as expected_version."""
        with store(branch) as s:
            return _proposal(s.propose(column, definition, kind, note))

    @tool(WRITES)
    def merge_change(proposal: str, expected_version: Version, branch: BranchName = MAIN) -> dict[str, Any]:
        """Put a proposed wording in force. Refused unless the gate cleared it. expected_version is the version of the column's definition."""
        with store(branch) as s:
            return _proposal(s.merge(proposal, expected_version))

    @tool(READS)
    def affected_views(target: str, limit: Count = 5, branch: BranchName = MAIN) -> dict[str, Any]:
        """Show what every view that reads a column would do under another pin (price@2) or a proposal kept apart (P1). Changes nothing."""
        with store(branch) as s:
            return {"views": [_effect(e, limit) for e in s.affected(target)]}

    @tool(READS)
    def diff_view(view: str, pin: str, limit: Count = 50, branch: BranchName = MAIN) -> dict[str, Any]:
        """Show the rows one view would lose and gain under another pin. Changes nothing."""
        with store(branch) as s:
            return _effect(s.diff(view, pin), limit)

    @tool(WRITES)
    def switch_view(view: str, pin: str, expected_version: Version, branch: BranchName = MAIN) -> dict[str, Any]:
        """Move one view to another pin. Every other view stays as it is, and the old version stays readable. Only when the user asked for it.
        expected_version is the version of the view."""
        with store(branch) as s:
            effect = s.switch(view, pin, expected_version)
            return {"view": effect.view.label, "version": effect.view.version, "pins": effect.view.pins, "was": effect.pin, "changed": effect.changed}

    @tool(READS)
    def read_log(last: Count = 50) -> dict[str, Any]:
        """Read the newest entries of the log: loads, proposals, verdicts, refusals, merges and switches."""
        with store() as s:
            return {"entries": [{"id": e.id, "at": e.at, "author": e.author, "action": e.action, "about": e.subject, "detail": json.dumps(e.detail)}
                                for e in s.log()[-last or len(s.log()):]]}

    @tool(READS)
    def list_branches() -> dict[str, Any]:
        """List the branches besides main, with who made each and the versions main had then."""
        with store() as s, s.snapshot():
            return {"branches": [{"name": b.name, "from_branch": b.from_branch, "author": b.author, "at": b.at, "versions_when_branched": b.base}
                                 for b in s.list_branches()]}

    @tool(WRITES)
    def create_branch(name: str, from_branch: str = MAIN) -> dict[str, Any]:
        """Make a branch: a separate copy of the views and definitions. Give its name as branch to the other tools. Nothing on it shows on main
        or on another branch until merge_branch."""
        with store() as s:
            made = s.create_branch(name, from_branch)
            return {"branch": made.name, "from_branch": made.from_branch, "versions_when_branched": made.base}

    @tool(DELETES)
    def delete_branch(name: str, discard_unmerged: bool = False) -> dict[str, Any]:
        """Delete a branch. Refused while it has changes or open proposals that are not merged, unless discard_unmerged is true: they are lost."""
        with store() as s:
            s.delete_branch(name, discard_unmerged)
            return {"deleted": name}

    @tool(READS)
    def preview_branch_merge(branch: str) -> dict[str, Any]:
        """Show what merge_branch would change on main, and what stops it: conflicts, and in blocked_by the questions that wait for a person on
        main. merge_branch takes both maps of expected versions, whole and as they are."""
        with store() as s:
            plan = s.preview_branch_merge(branch)
            return {**_merge(plan), "can_merge": plan.can_merge, "expected_main_versions": plan.expected_main_versions,
                    "expected_branch_versions": plan.expected_branch_versions}

    @tool(WRITES)
    def merge_branch(branch: str, expected_main_versions: Mapping[str, int], expected_branch_versions: Mapping[str, int]) -> dict[str, Any]:
        """Put everything a branch changed in force on main, or nothing. Refused when main changed the same view or definition since the branch
        began, when main's gate waits for a person, or when somebody changed main or the branch after your preview. Take both expected
        versions from preview_branch_merge."""
        with store() as s:
            return _merge(s.merge_branch(branch, expected_main_versions, expected_branch_versions))

    return server
