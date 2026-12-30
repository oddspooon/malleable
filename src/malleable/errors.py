"""What can go wrong, by who has to act on it."""
from __future__ import annotations


class MalleableError(Exception):
    """Every error this package raises on purpose."""


class SpecError(MalleableError, ValueError):
    """The input cannot be used as it is. The message says what to change."""


class NameQuestion(SpecError):
    """Only the user can settle this: which name a column gets. The message is for the user and never goes to a model."""


class GateRefused(MalleableError):
    """The gate did not clear this change, so it was not applied."""


class ConflictError(MalleableError):
    """Somebody else changed the definition first, so nothing was written. Read it again, then retry."""


class ModelError(MalleableError):
    """The language model could not be reached, or gave no usable reply."""
