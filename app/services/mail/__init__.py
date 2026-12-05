"""Mailboxes a user lets their agent read: connecting and disconnecting them,
and sending what the agent drafts once the user approves it.

- :mod:`.deployment` — which providers this deployment offers, and the one
  :class:`~app.integrations.mail.protocol.MailAuthorizer` and
  :class:`~app.integrations.mail.protocol.MailOutbox` that serve them.
- :mod:`.accounts` — the rules: one mailbox per provider per user, a grant
  read back and checked before it is recorded, a replaced or disconnected
  grant revoked; none left behind that no row names.
- :mod:`.email_drafts` — the user's click on a draft the agent wrote: sent
  or saved once, and the agent told what became of it.

Turning a session's mailbox switches into what a turn may read is
:mod:`app.services.session.mail_accounts` and the enqueue's; reading the
mail is the worker's.
"""
