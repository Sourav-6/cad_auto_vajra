"""CLI helper for managing CAD Studio admin accounts in SQLite."""

from __future__ import annotations

import argparse
import getpass
import sys

from . import auth, db


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='CAD Studio SQLite Auth CLI')
    sub = parser.add_subparsers(dest='command', required=True)

    p_create = sub.add_parser('create-admin', help='Create an admin account')
    p_create.add_argument('username')
    p_create.add_argument('--display-name', default='')
    p_create.add_argument('--email', default='')
    p_create.add_argument('--password', default='', help='Optional password (prompted if omitted)')

    args = parser.parse_args(argv)
    db.init_db()
    if args.command == 'create-admin':
        password = args.password or getpass.getpass('Admin password (min 8 chars): ')
        username = auth._validate_username(args.username)
        pw_hash = auth.hash_password(password)
        user = db.create_user(
            username=username,
            password_hash=pw_hash,
            display_name=args.display_name or username,
            email=args.email or None,
            role='admin',
        )
        db.log_audit(actor_user_id=user['id'], action='cli_admin_created', target_type='user', target_id=str(user['id']))
        print(f"Created admin '{user['username']}' (id={user['id']}) in {db.get_db_path()}")
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
