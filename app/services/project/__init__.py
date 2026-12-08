"""Non-trivial project logic.

Submodule responsibilities:

- :mod:`~app.services.project.access` — which project a caller may use, and
  for what; shared by every surface that names a project.
- :mod:`~app.services.project.members` — members and invitations.
- :mod:`~app.services.project.work_items` — the project's plan (to-dos).
- :mod:`~app.services.project.activity` — the project's activity record.
- :mod:`~app.services.project.files` — a project's files: adding one from
  any source, removing one, and reading the current version of each.
- :mod:`~app.services.project.connectors` — the Connectors new sessions in
  the project start with on.

All are imported by module path (``from app.services.project import files
as project_files``), like :mod:`app.services.schedule.connectors` and
:mod:`app.services.connector.ownership`: their verbs read only beside the
module's name.
"""
