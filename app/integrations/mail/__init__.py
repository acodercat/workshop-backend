"""Mailboxes a user can let their agent read: one contract, and one service
behind it.

- :mod:`.protocol` — the provider-neutral contract: which mailboxes exist,
  how a user grants access to theirs (:class:`~.protocol.MailAuthorizer`),
  and what a granted access looks like once read back.
- :mod:`.composio` — the contract served by Composio, which holds the
  OAuth apps and the users' tokens.

Nothing here sees a user row, a session or the database: who may connect
what, and what a connection means for a turn, is :mod:`app.services.mail`'s
business. Reading mail is the worker's; the backend only connects and
disconnects.
"""
