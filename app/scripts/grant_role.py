"""Grant or take back a role of an account in the account database (NEURALMESH_DATABASE_PATH, app/.neuralmesh/accounts.db).

    python -m scripts.grant_role someone@example.com mesh_admin            # grant
    python -m scripts.grant_role someone@example.com mesh_admin --revoke   # take back
    python -m scripts.grant_role --list                                    # the accounts that hold a role

A sign-up never gives a role, and no address does. An operator with access to the server runs this script, in any
environment. The person signs in again to receive a granted role. A role taken back still sits in the tokens already
issued until they end (12 hours). Outside development the upgrade to the role table carries no admin over, because an
account at a listed address may have been made by anyone through the earlier sign-up: check whose account it is, then
grant the role here.
"""
from __future__ import annotations

import argparse
import sys

from api.account_store import GRANTED_ROLES, AccountStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grant or take back a role of an account.")
    parser.add_argument("email", nargs="?", help="the address of the account")
    parser.add_argument("role", nargs="?", choices=sorted(GRANTED_ROLES), help="the role")
    parser.add_argument("--revoke", action="store_true", help="take the role back")
    parser.add_argument("--list", action="store_true", help="list the accounts that hold a role")
    args = parser.parse_args(argv)
    store = AccountStore()
    if args.list:
        with store._connect() as connection:
            rows = connection.execute(
                "SELECT u.email, r.role, r.granted_at FROM account_roles r JOIN users u ON u.user_id=r.user_id ORDER BY u.email"
            ).fetchall()
        for row in rows:
            print(f"{row['email']}  {row['role']}  since {row['granted_at']}")
        print(f"{len(rows)} {'grant' if len(rows) == 1 else 'grants'}")
        return 0
    if not args.email or not args.role:
        parser.error("name the email and the role, or use --list")
    try:
        user = store.revoke_role(args.email, args.role) if args.revoke else store.grant_role(args.email, args.role)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{user['email']}: roles {', '.join(user['roles'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
