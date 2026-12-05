"""Create the Composio auth configs users connect their mailboxes through.

Once per Composio project: each config names the Composio-managed OAuth app
a user consents to for one provider. The lines it prints go into ``.env``
as they are (``composio_gmail_auth_config_id`` / ``composio_outlook_auth_config_id``),
which is what makes a provider appear on the connectors page.

Reads the project key from ``composio_api_key`` (``.env`` or the
environment, via ``config.settings``), never from argv, which lands in
shell history.

Usage::

    uv run python -m scripts.create_mail_auth_configs            # both
    uv run python -m scripts.create_mail_auth_configs --provider GMAIL
"""

import argparse

from composio import Composio

from app.integrations.mail.protocol import MailProvider
from config import settings

# Composio's name for each provider's toolkit.
_TOOLKITS = {MailProvider.GMAIL: "gmail", MailProvider.OUTLOOK: "outlook"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--provider",
        type=MailProvider,
        choices=list(MailProvider),
        action="append",
        help="only this provider (repeatable); default: all",
    )
    args = parser.parse_args()
    if not settings.composio_api_key:
        raise SystemExit("composio_api_key is not set")

    client = Composio(api_key=settings.composio_api_key)
    for provider in args.provider or list(MailProvider):
        config = client.auth_configs.create(
            toolkit=_TOOLKITS[provider],
            options={
                "type": "use_composio_managed_auth",
                "name": f"HKGAI Office {provider.value.title()}",
            },
        )
        print(f"composio_{provider.value.lower()}_auth_config_id={config.id}")


if __name__ == "__main__":
    main()
