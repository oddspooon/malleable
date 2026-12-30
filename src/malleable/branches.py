"""Branches of definitions, and what stands in the way of joining one to main.

The history of a definition is the commits that wrote its versions, the first one first, and the number of the newest version. A commit writes
a definition once, so two histories are equal only when the same writes made them: the same edit made twice counts as two. A version number is
used once, so the versions of a view that was dropped and made again do not start at 1. One write can have another number on a branch than on
main, so numbers do not count when histories are compared.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

MAIN = "main"
BRANCH_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")


@dataclass(frozen=True)
class History:
    version: int = field(default=0, compare=False)  # 0: the definition is not there
    commits: tuple[int, ...] = ()


Histories = Mapping[str, History]  # the name of a view, or the pin of a column -> its history


@dataclass(frozen=True)
class Branch:
    name: str
    from_branch: str
    author: str
    at: str
    base: dict[str, int]  # the version of each view and column on main when the branch began, or was last merged


@dataclass(frozen=True)
class BranchChange:
    """A definition that a branch changed. Version 0 means that it is not there."""
    name: str
    base: int
    main: int
    branch: int
    conflict: str | None = None
    rows_out: int | None = None  # for a view that both sides have and can read: how many rows it would lose and gain on main
    rows_in: int | None = None


@dataclass(frozen=True)
class BranchMerge:
    branch: str
    changes: list[BranchChange]
    began: int  # the commit that made the branch: another one means that it was deleted and made again
    left_open: list[str] = field(default_factory=list)  # proposals that stay on the branch, because nobody merged or answered them
    blocked: list[str] = field(default_factory=list)  # why main's gate would refuse the merge

    @property
    def conflicts(self) -> list[BranchChange]:
        return [c for c in self.changes if c.conflict]

    @property
    def can_merge(self) -> bool:
        return not self.conflicts and not self.blocked

    @property
    def began_key(self) -> str:
        """The key of began among the versions of the branch. No view or column can have this name."""
        return f"branch:{self.branch}"

    @property
    def expected_main_versions(self) -> dict[str, int]:
        return {c.name: c.main for c in self.changes}

    @property
    def expected_branch_versions(self) -> dict[str, int]:
        return {self.began_key: self.began, **{c.name: c.branch for c in self.changes}}


def is_continued(main: History, branch: History) -> bool:
    """Whether the branch only added versions to what main has."""
    return branch.commits[:len(main.commits)] == main.commits


def kept(main: History, branch: History) -> int:
    """How many versions main keeps when the branch joins it. The branch's versions after those are new to main."""
    return len(main.commits) if is_continued(main, branch) else 0


def _state(history: History) -> str:
    return f"at version {history.version}" if history.version else "not there"


def changes(base: Histories, main: Histories, branch: Histories) -> list[BranchChange]:
    """What the branch changed and main does not have yet. It is a conflict when main changed the same definition in another way."""
    found = []
    for name in sorted({*base, *branch}):
        was, now, ours = (h.get(name, History()) for h in (base, main, branch))
        if ours in (was, now):
            continue
        conflict = None
        if now != was and not (now.version and is_continued(now, ours)):
            conflict = (f"{name} was {_state(was)} when the branch began. On main it was changed since and is {_state(now)}. "
                        f"The branch changed it too: there it is {_state(ours)}")
        found.append(BranchChange(name, was.version, now.version, ours.version, conflict))
    return found
