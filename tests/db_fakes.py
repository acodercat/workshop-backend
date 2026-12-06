"""What the database driver raises, for the tests of services that tell one
refusal from another by the constraint it names (``violated_constraint``)."""

from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError


def refusal(constraint: str) -> IntegrityError:
    """What the driver raises when ``constraint`` refuses a write."""
    orig = Exception("constraint violated")
    orig.diag = SimpleNamespace(constraint_name=constraint)  # type: ignore[attr-defined]
    return IntegrityError("INSERT", {}, orig)
