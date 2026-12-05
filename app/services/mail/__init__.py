"""Mailboxes a user lets their agent read: connecting and disconnecting them.

- :mod:`.authorizer` — which providers this deployment offers, and the one
  :class:`~app.integrations.mail.protocol.MailAuthorizer` that serves them.
- :mod:`.accounts` — the rules: one mailbox per provider per user, a grant
  read back and checked before it is recorded, a replaced or disconnected
  grant revoked; none left behind that no row names.

Turning a session's mailbox switches into what a turn may read is
:mod:`app.services.session.mail_accounts` and the enqueue's; reading the
mail is the worker's.
"""
