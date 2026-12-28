"""Accounts, for the server's owner.   python -m codebridge.server.admin users | password NAME | disable NAME |
enable NAME | delete NAME      (on the server: docker compose exec web python -m codebridge.server.admin ...)"""
from __future__ import annotations

import argparse
import secrets
import time

from .config import data_dir
from .space import UserSpace
from .store import Refused, Store


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="admin", description=__doc__)
    ap.add_argument("action", choices=["users", "password", "disable", "enable", "delete"])
    ap.add_argument("name", nargs="?")
    a = ap.parse_args(argv)
    st = Store(data_dir() / "server.sqlite")
    if a.action == "users":
        for u in st.users():
            print(f"{u['name']:32s} {'disabled' if u['disabled'] else 'active':8s} {u['jobs']:4d} job(s)  "
                  f"{UserSpace(u['id']).size() / 2 ** 20:7.1f} MB  since {time.strftime('%Y-%m-%d', time.localtime(u['created']))}")
        return
    if not a.name:
        ap.error("give a user name")
    try:
        user = st.find_user(a.name)
        if a.action == "password":
            new = secrets.token_urlsafe(12)
            st.set_password(user, new)
            print(f"New password for {user.name}: {new}\nThe user is signed out everywhere.")
        elif a.action == "delete":
            if input(f"Delete {user.name}, all projects and all jobs? This cannot be undone. Type the name: ") != user.name:
                raise SystemExit("Nothing deleted.")
            st.delete_user(user)
            UserSpace(user.id).clear()
            print("Deleted.")
        else:
            st.set_disabled(user, a.action == "disable")
            print(f"{user.name}: {a.action}d")
    except Refused as ex:
        raise SystemExit(str(ex))


if __name__ == "__main__":
    main()
