"""CLI helper for managing Appwrite-backed CAD Studio admin accounts."""

from __future__ import annotations

import argparse
import getpass
import sys

from . import appwrite, auth, db


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='CAD Studio Appwrite Auth CLI')
    sub = parser.add_subparsers(dest='command', required=True)

    p_create = sub.add_parser('create-admin', help='Create or promote an admin in Appwrite')
    p_create.add_argument('email')
    p_create.add_argument('--display-name', default='')
    p_create.add_argument('--password', default='', help='Required for new accounts; prompted if omitted')

    sub.add_parser('bootstrap', help='Run env-var admin bootstrap (CAD_STUDIO_ADMIN_EMAIL/PASSWORD)')
    sub.add_parser('sync-users', help='Refresh local user mirrors from Appwrite')

    args = parser.parse_args(argv)
    if not appwrite.admin_api_configured():
        print('Appwrite is not configured. Set APPWRITE_PROJECT_ID and APPWRITE_API_KEY.', file=sys.stderr)
        return 1
    db.init_db()

    if args.command == 'bootstrap':
        try:
            ok = auth.bootstrap_env_admin()
        except (auth.AuthError, appwrite.AppwriteError) as exc:
            print(f'Bootstrap failed: {exc}', file=sys.stderr)
            return 1
        print('Admin bootstrapped from environment.' if ok else 'No bootstrap performed (check env vars / existing admin).')
        return 0

    if args.command == 'sync-users':
        count = 0
        cursor = ''
        while True:
            try:
                items = appwrite.list_users(limit=100, cursor=cursor)
            except appwrite.AppwriteError as exc:
                print(f'Sync failed: {exc}', file=sys.stderr)
                return 1
            for item in items:
                auth.sync_appwrite_user(item)
                count += 1
            if len(items) < 100:
                break
            cursor = str(items[-1].get('$id') or '')
            if not cursor:
                break
        print(f'Synced {count} Appwrite users into {db.get_db_path()}.')
        return 0

    if args.command == 'create-admin':
        email = auth._validate_email(args.email)
        try:
            matches = [u for u in appwrite.list_users(search=email) if str(u.get('email') or '').lower() == email]
            if matches:
                uid = appwrite.user_id_of(matches[0])
                labels = auth._labels_with_admin(matches[0].get('labels') or [], True)
                appwrite.update_labels(uid, labels)
                aw_user = appwrite.get_user(uid)
            else:
                password = args.password or getpass.getpass('Admin password (min 8 chars): ')
                password = auth._validate_password(password)
                name = args.display_name or email.split('@', 1)[0]
                created = appwrite.create_user(email=email, password=password, name=name)
                uid = appwrite.user_id_of(created)
                appwrite.update_labels(uid, auth._labels_with_admin(created.get('labels') or [], True))
                aw_user = appwrite.get_user(uid)
            user = auth.sync_appwrite_user(aw_user)
        except (auth.AuthError, appwrite.AppwriteError) as exc:
            print(f'Could not create/promote admin: {exc}', file=sys.stderr)
            return 1
        db.log_audit(actor_user_id=user['id'], action='cli_admin_created', target_type='user', target_id=user['id'])
        print(f"Configured admin '{user['username']}' (appwrite_id={user['id']}).")
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
