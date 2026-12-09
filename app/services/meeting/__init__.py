"""The meeting workspace.

- :mod:`.clients` — the Meeting integration, wired from settings.
- :mod:`.context` — what each request runs with; Meeting's failures as
  application errors.
- :mod:`.delegation` — acting at Meeting as the signed-in user.
- :mod:`.hosted` — meetings hosted by Meeting: list, read, flag, delete, edit.
- :mod:`.trash_favorite` — a favorite taken off while a meeting is in the bin.
- :mod:`.minutes` — minutes: read, generate, translate, draft.
- :mod:`.topics` — a meeting's topics, analysed by the model.
- :mod:`.transcript` — a transcript as the model features read it.
- :mod:`.recordings` — live and uploaded recordings, before the archiver
  hands them to Meeting.
- :mod:`.live_summary` — a live recording's running summary.
- :mod:`.templates` / :mod:`.template_import` — summary templates, and
  reading one out of an uploaded document.
- :mod:`.briefing` — what the agent is told about a referenced meeting.
- :mod:`.model` / :mod:`.settings` / :mod:`.chinese` — the system model,
  the deployment's choice of who writes minutes, and script conversion.
"""
