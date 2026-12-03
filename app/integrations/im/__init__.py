"""Chat platforms a user can reach their agent from: one protocol, and one
adapter per platform.

- :mod:`.protocol` — the platform-neutral contract: the messages that cross
  it, what a connected account must do (:class:`~.protocol.ChatChannel`),
  how an account is connected, and the three ways a platform can fail.
- :mod:`.text` — turning Markdown into what a platform can show, and
  cutting a long answer to a platform's size limit. Shared by the adapters.

An adapter is a sub-package that implements the protocol for one platform
and nothing more: it connects, authenticates, translates the platform's
frames to and from the protocol's messages, and sorts the platform's errors
into the protocol's. It never sees a user, a session or the database — what
a message *means* is :mod:`app.services.im`'s business, which in turn never
names a platform.
"""
