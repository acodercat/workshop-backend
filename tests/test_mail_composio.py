"""What a Composio grant read back means for mail
(``app.integrations.mail.composio``) — above all that a grant the user
finished with the mail permission unticked is not taken for one that can
read mail."""

from app.integrations.composio.accounts import ConnectedAccount
from app.integrations.mail.composio import can_read_mail, mailbox_address
from app.integrations.mail.protocol import MailProvider

# The scope string a real Gmail grant made through Composio's managed app
# reports: the mail scope among a dozen profile and contacts ones.
REAL_GMAIL_SCOPE = (
    "https://www.googleapis.com/auth/user.addresses.read "
    "https://www.googleapis.com/auth/userinfo.email https://mail.google.com/ "
    "https://www.googleapis.com/auth/userinfo.profile "
    "https://www.googleapis.com/auth/profile.emails.read "
    "https://www.googleapis.com/auth/contacts.other.readonly "
    "https://www.googleapis.com/auth/profile.language.read "
    "https://www.googleapis.com/auth/user.birthday.read "
    "https://www.googleapis.com/auth/user.emails.read "
    "https://www.googleapis.com/auth/contacts.readonly "
    "https://www.googleapis.com/auth/user.phonenumbers.read openid"
)


def _account(**data: object) -> ConnectedAccount:
    return ConnectedAccount(owner_id="hkgai-office:7", auth_config_id="ac", active=True, data=data)


class TestWhetherAGrantReadsMail:
    def test_a_real_gmail_grant_does(self):
        assert can_read_mail(MailProvider.GMAIL, _account(scope=REAL_GMAIL_SCOPE))

    def test_a_gmail_grant_with_only_profile_scopes_does_not(self):
        # What a user who left the Gmail box unticked comes back with.
        scope = (
            "https://www.googleapis.com/auth/userinfo.email "
            "https://www.googleapis.com/auth/userinfo.profile openid"
        )

        assert not can_read_mail(MailProvider.GMAIL, _account(scope=scope))

    def test_scopes_reported_as_a_list_are_read_too(self):
        assert can_read_mail(MailProvider.OUTLOOK, _account(scope=["User.Read", "Mail.Read"]))

    def test_outlook_scopes_are_matched_without_regard_to_case(self):
        scope = "User.Read Mail.Read offline_access"

        assert can_read_mail(MailProvider.OUTLOOK, _account(scope=scope))

    def test_another_providers_mail_scope_does_not_count(self):
        assert not can_read_mail(MailProvider.OUTLOOK, _account(scope="https://mail.google.com/"))

    def test_no_scope_reported_reads_nothing(self):
        assert not can_read_mail(MailProvider.GMAIL, _account())


class TestTheAddress:
    def test_is_the_name_the_provider_reported(self):
        assert mailbox_address(_account(displayName="me@example.com")) == "me@example.com"

    def test_a_missing_one_is_none(self):
        assert mailbox_address(_account(displayName="")) is None
        assert mailbox_address(_account()) is None
