"""Issue a ``SYSTEM`` invite code — the console's ``POST /invite-codes``.

The way in for a deployment with no console, or no users yet: registering
takes an invite code, so the first accounts need one an operator issued.
Drives the same service as the console; the code itself is generated.

Usage:
    uv run python -m scripts.create_invite_code --max-uses=50 --note="pilot group"
    uv run python -m scripts.create_invite_code --unlimited --note="initial registrations"
"""

import argparse
import asyncio
import sys

from pydantic import ValidationError

from app.database import AsyncSessionLocal
from app.models.invite_code import InviteCodeOrigin
from app.schemas.admin.invite import InviteCodeCreate
from app.services import invite


async def main(body: InviteCodeCreate) -> int:
    async with AsyncSessionLocal() as db:
        code = await invite.create_invite_code(
            db, origin=InviteCodeOrigin.SYSTEM, max_uses=body.max_uses, note=body.note
        )
        await db.commit()
    uses = "unlimited" if code.max_uses is None else code.max_uses
    print(f"OK  code={code.code}  max_uses={uses}")
    return 0


def _parse_args() -> InviteCodeCreate:
    """The command line, held to the console's rules for a new code."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    uses = parser.add_mutually_exclusive_group(required=True)
    uses.add_argument("--max-uses", type=int, metavar="N", help="Registrations it admits")
    uses.add_argument(
        "--unlimited",
        dest="max_uses",
        action="store_const",
        const=None,
        help="No limit on registrations",
    )
    parser.add_argument("--note", help="What the code is for, shown in the console")
    args = parser.parse_args()
    try:
        return InviteCodeCreate(max_uses=args.max_uses, note=args.note)
    except ValidationError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(asyncio.run(main(_parse_args())))
