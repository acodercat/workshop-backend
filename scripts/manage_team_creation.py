"""Let accounts create teams, or take it back.

Creating a team is off for every account until an operator turns it on
(``user.can_create_teams``); being added to a team needs nothing. Taking it
back stops new teams only — the teams the account already started, and its
place in them, stay.

Accounts are named by email address, ignoring case. Every account with the
address is changed, and each is printed, so a second account under the same
address does not go unnoticed.

Usage:
    uv run python -m scripts.manage_team_creation allow alice@example.com bob@example.com
    uv run python -m scripts.manage_team_creation revoke alice@example.com
    uv run python -m scripts.manage_team_creation list
"""

import argparse
import asyncio
import sys

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.email import normalize_email
from app.database import AsyncSessionLocal
from app.models.user import User


async def _set(db: AsyncSession, emails: list[str], allowed: bool) -> int:
    addresses = [normalize_email(email) for email in emails]
    changed = await db.execute(
        update(User)
        .where(func.lower(User.email).in_(addresses))
        .values(can_create_teams=allowed)
        .returning(User.id, User.email, User.name)
    )
    rows = changed.all()
    await db.commit()
    verb = "allowed" if allowed else "revoked"
    for user_id, email, name in rows:
        print(f"OK  {verb}  #{user_id}  {email}  {name}")
    found = {normalize_email(email) for _, email, _ in rows}
    missing = [email for email in addresses if email not in found]
    for email in missing:
        print(f"No account with the address {email}.", file=sys.stderr)
    return 1 if missing else 0


async def _list(db: AsyncSession) -> int:
    rows = await db.execute(
        select(User.id, User.email, User.name).where(User.can_create_teams).order_by(User.id)
    )
    for user_id, email, name in rows.tuples():
        print(f"#{user_id}  {email}  {name}")
    return 0


async def main(args: argparse.Namespace) -> int:
    async with AsyncSessionLocal() as db:
        if args.command == "list":
            return await _list(db)
        return await _set(db, args.emails, allowed=args.command == "allow")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("allow", "Let these accounts create teams."),
        ("revoke", "Stop these accounts creating teams."),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("emails", nargs="+", metavar="EMAIL")
    commands.add_parser("list", help="The accounts that may create teams.")
    return parser.parse_args()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(_parse_args())))
