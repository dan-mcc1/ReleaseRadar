"""Name accounts that have an email but no username after their email.

SSO sign-ups used to be left without a username. New ones get one from
/user/create; this does the same for the accounts already made.

Usage (from backend/):
    python -m scripts.backfill_usernames          # show what would change
    python -m scripts.backfill_usernames --apply  # save it

Uses DATABASE_URL. For production, set it for this one command; an environment
variable wins over backend/.env:
    $env:DATABASE_URL = "<prod connection string>"; python -m scripts.backfill_usernames
"""

from __future__ import annotations

import argparse
import random
import sys

from app.db.session import SessionLocal
from app.models.user import User
from app.routers.user import VALID_AVATAR_KEYS
from app.services.user_service import username_from_email


def backfill(db, apply: bool) -> list[tuple[str, str]]:
    """Name every such account; returns (user id, username). Rolled back unless apply."""
    users = (
        db.query(User)
        .filter(User.username.is_(None), User.email.isnot(None))
        .order_by(User.created_at)
        .all()
    )
    named = []
    for user in users:
        user.username = username_from_email(db, user.email)
        user.avatar_key = user.avatar_key or random.choice(VALID_AVATAR_KEYS)
        db.flush()  # so the next account sees this name as taken
        named.append((user.id, user.username))
    if apply:
        db.commit()
    else:
        db.rollback()
    return named


def main() -> int:
    parser = argparse.ArgumentParser(description="Give accounts without a username one from their email.")
    parser.add_argument("--apply", action="store_true", help="Save the changes (default: only show them).")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        named = backfill(db, apply=args.apply)
    finally:
        db.close()
    for user_id, username in named:
        print(f"{user_id}  {username}")
    print(f"{len(named)} account(s) {'named' if args.apply else 'would be named; run again with --apply to save'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
