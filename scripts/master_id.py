"""
Master ID — the special login that can open every user's account.

It can only be made or changed here, on the server; no screen in the ERP can do it.
The password is typed when asked (it is not shown, and not kept in any file or history).

    python scripts/master_id.py create          # make a master ID
    python scripts/master_id.py password        # set a new password
    python scripts/master_id.py off             # switch it off (also closes any open visit at once)
    python scripts/master_id.py on              # switch it on again
    python scripts/master_id.py list            # show all master IDs

Run `flask db upgrade` first.
"""
import argparse
import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# a one-off script must not start the app's background job scheduler
os.environ["SCHEDULER_MODE"] = "off"

MIN_PASSWORD = 12


def ask_password():
    while True:
        first = getpass.getpass(f"New password (at least {MIN_PASSWORD} characters): ")
        if len(first) < MIN_PASSWORD:
            print(f"Too short: use at least {MIN_PASSWORD} characters.")
        elif first != getpass.getpass("Type it again: "):
            print("The two do not match, try again.")
        else:
            return first


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["create", "password", "off", "on", "list"])
    action = ap.parse_args().action

    from app import create_app
    from app.extensions import db
    from app.models.masterAccess import MASTER_ROLE
    from app.models.role import Role
    from app.models.user import User, master_changes_allowed

    with create_app().app_context(), master_changes_allowed():
        url = db.engine.url
        print(f"\nDatabase: {url.database} on {url.host}:{url.port}")
        role = Role.query.filter_by(name=MASTER_ROLE).first()
        if not role:
            sys.exit("The master role is missing: run `flask db upgrade` first.")
        masters = User.query.filter_by(global_role_id=role.id).order_by(User.id).all()

        if action == "list":
            for u in masters:
                print(f"  {u.login_username}   {u.username}   {'on' if u.is_active else 'OFF'}")
            if not masters:
                print("  No master ID yet.")
            return

        if action == "create":
            name = input("Name of the person who will use it: ").strip()
            code = input("Short code for the login (e.g. MASTER1): ").strip()
            email = input("E-mail: ").strip()
            if not (name and code and email):
                sys.exit("Name, code and e-mail are all needed. Nothing was made.")
            if User.query.filter((User.email == email) | (User.emp_code == code)).first():
                sys.exit("That e-mail or code already belongs to another login. Nothing was made.")
            user = User(username=name, email=email, emp_code=code, mobile="", wp_mobile="",
                        global_role_id=role.id, is_active=True, employee_opt_out=True)
            user.set_password(ask_password())
            db.session.add(user)
            db.session.commit()
            print(f"\nDone. Log in with:  {user.login_username}")
            return

        login = input("Login ID of the master: ").strip()
        user = next((u for u in masters if u.login_username == login), None)
        if not user:
            sys.exit("No master ID with that login. Nothing was changed.")
        if action == "password":
            user.set_password(ask_password())
        else:
            user.is_active = action == "on"
        db.session.commit()
        print("Done.")


if __name__ == "__main__":
    main()
