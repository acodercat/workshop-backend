"""Mailboxes a user can let their agent read: the outbox contract, and
Composio behind it.

- :mod:`.protocol` — which mailboxes exist, and the
  :class:`~.protocol.MailOutbox` that sends what the user approved.
- :mod:`.composio` — what is mail's about a Composio grant: the toolkit
  versions, and whether a grant can read the mailbox.
- :mod:`.composio_outbox` — the outbox, on Composio's mail tools.

Nothing here sees a user row, a session or the database: who may connect
what, and what a connection means for a turn, is :mod:`app.services.mail`'s
business. Reading mail is the worker's; the backend only connects and
disconnects.
"""
