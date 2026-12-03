"""What the agent is told about a turn that came from a chat app.

Such a turn reaches the worker as an ordinary one — same enqueue, same
claim — so without this the model would answer as it does on the web page:
at length, with tables and headings, and with interactive cards the chat
cannot show.

Carried on the turn as a plain ``<system-reminder>`` string
(``session_turn.reminders``), like a scheduled run's
(:mod:`app.services.schedule.briefing`); the worker forwards it verbatim and
needs no knowledge of chats. English, like the rest of the agent's
system-side text; the model answers in the user's language regardless.
"""

CHAT_REMINDER = (
    "This message was sent by the user from a chat app, and your reply is "
    "delivered there as chat messages when the turn ends — the user sees "
    "nothing while you work. Keep the reply short and conversational, and "
    "use only simple Markdown: no tables, no headings, no HTML. Anything "
    "interactive is shown as plain text, so a question you ask is answered "
    "by the user's next message. Files you deliver reach the user as "
    "download links."
)
