"""Presigning a skill bundle for download — one definition, two callers.

The console and the customer API both hand out a URL to the same object,
and what a downloaded bundle is *opened* under — its filename and the
storage policy it was signed against — is a contract that must not
differ by which surface answered. Written out twice it would be
byte-identical twice, until one of them stopped being.

The surfaces differ in **who may ask**, not in what is signed:

- ``api/admin/skill.py`` — platform bundles only; a ``CUSTOM`` upload is
  a user's own file and answers 403.
- ``api/public/skill.py`` — every skill the caller sees.
- ``api/public/team_skills.py`` — a submission's copy, to its reviewers
  and its author.

Its own module rather than a helper beside one of them: the console has
never imported from ``api/public`` and neither has imported from the
other, and this is not the seam to open that on.
"""

import os

from app.schemas.file import DownloadUrlResponse
from app.services import file_storage
from app.services.file_storage import SKILL_POLICY


def skill_download_url(name: str, bundle_key: str) -> DownloadUrlResponse:
    """A short-lived presigned GET for the bundle at ``bundle_key`` of the
    skill called ``name``.

    ``name`` is the skill's kebab-case identifier — file-system friendly
    and stable. The original upload's filename (and the UUID-suffixed
    storage key) are meaningless to the user; reuse only its extension, and
    fall back to ``.zip`` for a key that carries none.

    The TTL is ``file_storage``'s, not this module's: how long a signed
    URL lives is a property of the storage layer's signing, and a second
    number here would be a second thing to keep in step.
    """
    extension = os.path.splitext(bundle_key)[1] or ".zip"
    url, expires_in = file_storage.generate_download_url(
        SKILL_POLICY, bundle_key, f"{name}{extension}"
    )
    return DownloadUrlResponse(download_url=url, file_key=bundle_key, expires_in=expires_in)
