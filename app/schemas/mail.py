"""Schemas for the mailbox surfaces: the /api/mail-accounts a user lets their
agent read, the messages the mail page lists from them, and what they do
with the emails the agent drafts.

No response carries the authorizer's ids for the grant or its owner — the
page has no use for them.
"""

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.integrations.mail.protocol import MailMessage, MailProvider
from app.models.email_draft_outcome import (
    EmailDraftAction,
    EmailDraftOutcome,
    EmailDraftOutcomeStatus,
)
from app.models.mail_account import MailAccount

# A bare address — no display name, no list. The worker's ``email_draft``
# holds the agent to the same rule, so what it proposes the user can send.
MAIL_ADDRESS_PATTERN = r'^[^@\s<>,;"]+@[^@\s<>,;"]+\.[^@\s<>,;"]+$'
# Recipients of one message, To and Cc together: past this a draft is a
# mailing, not an email.
MAX_MAIL_RECIPIENTS = 20
# Files on one message: the worker's ``email_draft`` attaches no more (and
# caps their bytes together), so no draft has more to keep.
MAX_MAIL_ATTACHMENTS = 10

MailAddress = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=320, pattern=MAIL_ADDRESS_PATTERN)
]
# A provider's message id. Held to the charset the worker's mail tools take
# one in: the id is written into what the model is told, and into the path
# the page reads a message at.
MailMessageId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_=-]{1,512}$")]
# Messages on a page of a folder.
MAIL_PAGE_SIZE = 10


class MailAccountResponse(BaseModel):
    """One connected mailbox. ``address`` is what the provider reported,
    and absent when it reported nothing; ``access_lost``, that the provider
    refused its grant as gone, so it must be connected again."""

    id: int
    provider: MailProvider
    address: str | None
    access_lost: bool
    created_at: datetime

    @classmethod
    def of(cls, account: MailAccount) -> "MailAccountResponse":
        return cls(
            id=account.id,
            provider=account.provider,
            address=account.address,
            access_lost=account.access_lost,
            created_at=account.created_at,
        )


class MailProviderResponse(BaseModel):
    """One provider the user can connect a mailbox on, as ``GET
    /api/mail-accounts`` lists it, with the user's mailbox there."""

    provider: MailProvider
    account: MailAccountResponse | None

    @classmethod
    def of(cls, provider: MailProvider, account: MailAccount | None) -> "MailProviderResponse":
        return cls(provider=provider, account=MailAccountResponse.of(account) if account else None)


class MailAuthorizationCreate(BaseModel):
    """Body of ``POST /api/mail-accounts/authorizations``."""

    provider: MailProvider


class MailAuthorizationResponse(BaseModel):
    """Where to send the user to grant access."""

    authorization_url: str


class MailAccountCreate(BaseModel):
    """Body of ``POST /api/mail-accounts``: record the grant the user just
    made on ``provider``."""

    provider: MailProvider


class MailContactResponse(BaseModel):
    """A sender or recipient; either part may be empty, never both."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    address: str


class MailMessageSummary(BaseModel):
    """A message as its folder lists it. ``recipients`` are its To line —
    what the sent folder shows in the sender's place."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    sender: MailContactResponse | None
    recipients: list[MailContactResponse]
    subject: str
    snippet: str
    received_at: datetime | None
    unread: bool
    has_attachments: bool


class MailMessagePage(BaseModel):
    """A page of a folder, newest first. ``next_cursor`` is where the next
    page starts, and absent on the last."""

    model_config = ConfigDict(from_attributes=True)

    items: list[MailMessageSummary]
    next_cursor: str | None


class ReceivedAttachmentResponse(BaseModel):
    """A file attached to a message. ``id`` fetches its bytes; empty when
    this page cannot."""

    model_config = ConfigDict(from_attributes=True)

    filename: str
    mime_type: str
    size_bytes: int | None
    id: str = ""


class MailMessageResponse(MailMessageSummary):
    """A message read in full: ``body`` is plain text; ``html``, when the
    mail has an HTML body, is it made safe to show, its embedded images
    written in. A remote image in it is the page's to hold back
    (``remote_images``). ``attachments`` are its files, less the images
    ``html`` shows."""

    cc: list[MailContactResponse]
    body: str
    html: str | None
    remote_images: bool
    attachments: list[ReceivedAttachmentResponse]

    @classmethod
    def of(cls, message: MailMessage) -> "MailMessageResponse":
        summary = MailMessageSummary.model_validate(message.summary)
        return cls(
            **summary.model_dump(),
            cc=[MailContactResponse.model_validate(contact) for contact in message.cc],
            body=message.body,
            html=message.html.html if message.html else None,
            remote_images=message.html.remote_images if message.html else False,
            attachments=[
                ReceivedAttachmentResponse.model_validate(file) for file in message.attachments
            ],
        )


class MailReplyCreate(BaseModel):
    """A reply the user wrote themselves. It goes to the message's sender,
    in its conversation and under its subject, as the provider decides
    (see :class:`~app.integrations.mail.protocol.OutgoingMail`)."""

    model_config = ConfigDict(extra="forbid")

    body: str = Field(max_length=50_000)

    @model_validator(mode="after")
    def _a_message(self) -> "MailReplyCreate":
        if not self.body.strip():
            raise ValueError("the reply has no text")
        return self


class EmailDraftDecision(BaseModel):
    """The user's click on a drafted email: what to do with it, and the
    message as they approved it — edited or not. A reply leaves out what its
    provider decides (see :class:`~app.integrations.mail.protocol.OutgoingMail`);
    that is checked against the draft, which alone knows it is a reply."""

    model_config = ConfigDict(extra="forbid")

    action: EmailDraftAction
    to: list[MailAddress] = Field(default_factory=list, max_length=MAX_MAIL_RECIPIENTS)
    cc: list[MailAddress] = Field(default_factory=list, max_length=MAX_MAIL_RECIPIENTS)
    # One header line: a line break would start another header (a ``Bcc:``
    # an injected message asked for) that the card's one-line field hides.
    subject: str = Field(default="", max_length=300, pattern=r"^[^\x00-\x1f\x7f]*$")
    body: str = Field(max_length=50_000)
    # The draft's attachments the user kept, by file key; [] for none. Only
    # the draft's own can be named here — the user can drop one, not add one.
    attachments: list[Annotated[str, StringConstraints(min_length=1, max_length=512)]] = Field(
        max_length=MAX_MAIL_ATTACHMENTS
    )

    @model_validator(mode="after")
    def _a_message(self) -> "EmailDraftDecision":
        if len(self.to) + len(self.cc) > MAX_MAIL_RECIPIENTS:
            raise ValueError(f"at most {MAX_MAIL_RECIPIENTS} recipients in all")
        if not self.body.strip():
            raise ValueError("the message has no text")
        return self


class EmailDraftOutcomeResponse(BaseModel):
    """What became of a drafted email, keyed by the call that drafted it.
    ``PENDING`` until the provider answers — for good, if no answer came
    back: the email may have gone out, and is not sent again."""

    tool_use_id: str
    action: EmailDraftAction
    status: EmailDraftOutcomeStatus
    to: list[str]
    cc: list[str]
    subject: str
    body: str
    # The draft's attachments that went with it, by file key.
    attachments: list[str]
    completed_at: datetime | None

    @classmethod
    def of(cls, outcome: EmailDraftOutcome) -> "EmailDraftOutcomeResponse":
        return cls(
            tool_use_id=outcome.tool_use_id,
            action=outcome.action,
            status=outcome.status,
            to=list(outcome.to),
            cc=list(outcome.cc),
            subject=outcome.subject,
            body=outcome.body,
            attachments=list(outcome.attachments),
            completed_at=outcome.completed_at,
        )


class EmailDraftOutcomeSummary(BaseModel):
    """A drafted email the user acted on — sent, saved, or clicked without
    hearing back — as the mail page lists it across sessions: enough to recognize it and go back to its session.
    Without the body — the list shows none, and a page of them would be
    long."""

    session_id: uuid.UUID
    session_title: str | None
    tool_use_id: str
    provider: MailProvider
    action: EmailDraftAction
    status: EmailDraftOutcomeStatus
    to: list[str]
    subject: str
    attachment_count: int
    created_at: datetime
    completed_at: datetime | None

    @classmethod
    def of(
        cls, outcome: EmailDraftOutcome, session_title: str | None
    ) -> "EmailDraftOutcomeSummary":
        return cls(
            session_id=outcome.session_id,
            session_title=session_title,
            tool_use_id=outcome.tool_use_id,
            provider=outcome.provider,
            action=outcome.action,
            status=outcome.status,
            to=list(outcome.to),
            subject=outcome.subject,
            attachment_count=len(outcome.attachments),
            created_at=outcome.created_at,
            completed_at=outcome.completed_at,
        )
