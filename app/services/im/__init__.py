"""Reaching the agent from a chat app.

A user connects a chat account; a message sent to it starts a turn in a
session of theirs, and the turn's answer is sent back to the chat. Nothing
here names a platform: what a platform does differently arrives through
:mod:`app.integrations.im.protocol`, and :mod:`.platforms` is the one place
an adapter is plugged in.

- :mod:`.platforms` — the adapters this deployment offers.
- :mod:`.credentials` — an account's credential, sealed for its row.
- :mod:`.accounts` — connecting, claiming and disconnecting accounts.
- :mod:`.qr_logins` — connecting an account by QR code, while the user
  scans.
- :mod:`.inbox` — what an arriving message does.
- :mod:`.briefing` — what the agent is told about a turn that came from a
  chat.
- :mod:`.rendering` — a finished turn as the message sent back.
- :mod:`.notices` — the short lines the service itself says in a chat.
- :mod:`.outbox` — sending finished turns back, in order, once.

The channels themselves are held open by :mod:`app.workers.im_gateway`.
"""
