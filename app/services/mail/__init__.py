"""Mailboxes a user lets their agent read: connecting and disconnecting them,
and sending what the agent drafts once the user approves it.

- :mod:`.deployment` — which providers this deployment offers, the auth
  config each is granted through, and the
  :class:`~app.integrations.mail.protocol.MailOutbox` that sends.
- :mod:`.accounts` — the rules on top of the shared Composio flow
  (:mod:`app.services.composio_grants`): one mailbox per provider per user,
  a grant that must cover the mailbox, a replaced or disconnected grant
  revoked.
- :mod:`.email_drafts` — the user's click on a draft the agent wrote: sent
  or saved once, and the agent told what became of it.

Turning a session's mailbox switches into what a turn may read is
:mod:`app.services.session.mail_accounts` and the enqueue's; reading the
mail is the worker's.
"""
