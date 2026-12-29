"""`make admin email=<email>`: create the first admin, from the host or the api container.

Everything after this one goes through the UI (POST /users needs `users:manage`, which only
an admin has, so the first admin cannot be created through the API).

The password is read from a prompt, or from stdin when piped. Never from an argument: it
would stay in the shell history and show in `ps` for as long as the command runs.
"""

import argparse
import asyncio
import getpass
import sys

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden.config import get_settings
from warden.db import make_engine, make_session_factory
from warden.identity import accounts


async def create(
    session_factory: async_sessionmaker[AsyncSession], email: str, password: str
) -> None:
    async with session_factory() as session:
        await accounts.create_user(
            session, email=email, password=password, role="admin", actor="cli"
        )
        await session.commit()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    args = parser.parse_args()

    if sys.stdin.isatty():
        password = getpass.getpass("Password: ")
        if getpass.getpass("Again: ") != password:
            print("create-admin: the two passwords differ", file=sys.stderr)
            return 1
    else:
        password = sys.stdin.readline().rstrip("\n")

    session_factory = make_session_factory(make_engine(get_settings().database_url))
    try:
        asyncio.run(create(session_factory, args.email, password))
    except accounts.EmailTaken:
        # Never promoted in place: same rule as user_token.py and ADR-030.
        print(f"create-admin: {args.email} already exists; nothing changed", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"create-admin: {exc}", file=sys.stderr)
        return 1
    print(f"admin {args.email} created")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
