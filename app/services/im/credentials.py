"""Sealing a chat account's credential for its ``im_account`` row.

A credential lets its holder read and answer the account's chats, so it is
encrypted before it touches the database, under
``settings.im_credential_encryption_key`` — its own key, as the identity
credential has its own. Only this process opens it: the worker never talks
to a chat platform.

Fernet, as in :mod:`app.services.crypto`: authenticated, so a tampered or
truncated value fails to open instead of opening as garbage. The plaintext
is the adapter's credential as JSON; its fields are the adapter's business.
"""

import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.integrations.im.protocol import Credential
from config import settings


class CredentialUnreadable(Exception):
    """A stored credential would not open — the key changed, or the value
    is damaged. Permanent for that row: the user connecting the account
    again is the only fix."""


@lru_cache(maxsize=1)
def _cipher() -> Fernet:
    key = settings.im_credential_encryption_key
    if not key:
        raise RuntimeError(
            "im_credential_encryption_key is not set; cannot store or open IM account "
            "credentials. Generate one with Fernet.generate_key()."
        )
    return Fernet(key.encode())


def seal(credential: Credential) -> str:
    """Encrypt a credential for storage."""
    return _cipher().encrypt(json.dumps(dict(credential)).encode()).decode()


def unseal(sealed: str) -> Credential:
    """Decrypt a value produced by :func:`seal`."""
    try:
        value = json.loads(_cipher().decrypt(sealed.encode()))
    except (InvalidToken, ValueError) as exc:
        raise CredentialUnreadable from exc
    if not isinstance(value, dict) or not all(isinstance(field, str) for field in value.values()):
        raise CredentialUnreadable
    return value
