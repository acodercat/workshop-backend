"""Which skills a user may see and pick, and which wins a shared name.

A user sees the ``OFFICIAL`` catalogue, their own ``CUSTOM`` skills and the
``TEAM`` skills of the live teams they are in; ``SYSTEM`` skills are the
agent's alone. The worker's ``skill_repository`` states the same rule in its
own SQL — change both together.
"""

from sqlalchemy import ColumnElement, case, or_

from app.models.skill import Skill, SkillOrigin
from app.services.team.access import team_ids_of


def visible_to(user_id: int) -> ColumnElement[bool]:
    """The ``skill`` rows ``user_id`` may see, whatever their status."""
    return or_(
        Skill.user_id == user_id,
        Skill.origin == SkillOrigin.OFFICIAL,
        Skill.team_id.in_(team_ids_of(user_id)),
    )


#: Of the visible skills sharing a name, the one a pick resolves to sorts
#: first: the user's own, then a team's, then the platform's. Ties between
#: two teams go to the older skill (``Skill.id``).
PRECEDENCE = (
    case(
        (Skill.origin == SkillOrigin.CUSTOM, 0),
        (Skill.origin == SkillOrigin.TEAM, 1),
        else_=2,
    ),
    Skill.id,
)
