"""Grant or revoke public library management for one workspace account.

uv run python -m scripts.manage_public_library --email alice@example.com --grant
uv run python -m scripts.manage_public_library --user-id 42 --revoke
uv run python -m scripts.manage_public_library --list
"""

import argparse
import asyncio
import sys

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.email import normalize_email
from app.database import AsyncSessionLocal
from app.models.user import User


async def manage(db: AsyncSession, args: argparse.Namespace) -> int:
    if args.list:
        users = await db.scalars(
            select(User).where(User.can_manage_public_library).order_by(User.id)
        )
        for user in users:
            print(f"#{user.id}  {user.email}  {user.name}")
        return 0

    # Email is a non-unique copy from the identity provider. Never grant
    # every account with a matching address, or pick one arbitrarily.
    match = (
        User.id == args.user_id
        if args.user_id is not None
        else func.lower(User.email) == normalize_email(args.email)
    )
    matches = (await db.scalars(select(User).where(match).with_for_update())).all()
    if not matches:
        print("No matching workspace account.", file=sys.stderr)
        return 1
    if len(matches) != 1:
        print("Multiple accounts match. Verify the account and use --user-id.", file=sys.stderr)
        return 1
    (user,) = matches
    user.can_manage_public_library = args.grant
    account = f"#{user.id}  {user.email}  {user.name}"
    await db.commit()
    print(f"OK  {'granted' if args.grant else 'revoked'}  {account}")
    return 0


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--grant", action="store_true")
    action.add_argument("--revoke", action="store_true")
    action.add_argument("--list", action="store_true")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--email", type=normalize_email)
    target.add_argument("--user-id", type=int)
    args = parser.parse_args()
    if args.list and (args.email is not None or args.user_id is not None):
        parser.error("--list does not take an account")
    if not args.list and not args.email and args.user_id is None:
        parser.error("specify --email or --user-id")
    async with AsyncSessionLocal() as db:
        return await manage(db, args)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
