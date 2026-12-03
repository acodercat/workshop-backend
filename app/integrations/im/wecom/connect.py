"""The secrets that connect a WeCom bot: its Bot ID and Secret, copied from
the bot's API-mode settings in WeCom.

They do not say who created the bot, so an account connected this way
answers nobody until its owner claims it from inside the chat.
"""

from collections.abc import Mapping

from app.integrations.im.protocol import Connected, CredentialMalformed, SecretField

BOT_ID = "bot_id"
SECRET = "secret"

# Neither is documented with a length; these only refuse what is plainly
# not a pasted identifier.
_MAX_LENGTH = 256


class WecomConnect:
    """:class:`~app.integrations.im.protocol.SecretConnect` for WeCom."""

    fields = (SecretField(BOT_ID, masked=False), SecretField(SECRET, masked=True))

    def parse(self, values: Mapping[str, str]) -> Connected:
        bot_id = _pasted(values, BOT_ID)
        secret = _pasted(values, SECRET)
        return Connected(
            credential={BOT_ID: bot_id, SECRET: secret}, account_id=bot_id, owner_id=None
        )


def _pasted(values: Mapping[str, str], field: str) -> str:
    """A value as the user pasted it, without the whitespace a copy picks
    up."""
    value = (values.get(field) or "").strip()
    if not value or len(value) > _MAX_LENGTH or any(character.isspace() for character in value):
        raise CredentialMalformed(field)
    return value
