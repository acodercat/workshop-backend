"""Non-trivial team logic.

- :mod:`~app.services.team.access` — which team a caller may use, and for
  what; every surface that names a team asks there.
- :mod:`~app.services.team.members` — who is in a team: adding by email,
  roles, removing.

Imported by module path (``from app.services.team import members as
team_members``), as the project services are.
"""
