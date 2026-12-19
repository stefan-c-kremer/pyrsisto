"""Trusted owner provisioning. Never expose these functions as service operations."""
import hashlib
import secrets

from . import _Node


def _name(value):
    if type(value) is not str or not value.strip() or len(value) > 128:
        raise ValueError("Expected a nonempty name up to 128 characters")
    return value


def issue_token(db, user):
    """Issue a random bearer credential, invalidating the user's previous one."""
    token = secrets.token_urlsafe(32)
    with db.transaction():
        db._db.execute(
            "INSERT OR REPLACE INTO credentials VALUES (?,?)",
            (_name(user), hashlib.sha256(token.encode()).digest()),
        )
    return token


def revoke_token(db, user):
    with db.transaction():
        db._db.execute("DELETE FROM credentials WHERE user=?", (_name(user),))


def set_groups(db, user, groups):
    _name(user)
    if isinstance(groups, str):
        raise TypeError("Expected a collection of group names")
    with db.transaction():
        db._db.execute("DELETE FROM members WHERE user=?", (user,))
        db._db.executemany("INSERT INTO members VALUES (?,?)",
                           [(user, _name(g)) for g in set(groups)])


def grant(db, node, permission, *, user=None, group=None):
    """Set one object's read or write grant. None removes this specific grant."""
    if not isinstance(node, _Node) or node._store is not db:
        raise ValueError("Expected a node from this database")
    if (user is None) == (group is None):
        raise ValueError("Specify one user or group")
    subject = "u:" + _name(user) if user is not None else "g:" + _name(group)
    with db.transaction():
        if permission is None:
            db._db.execute("DELETE FROM grants WHERE node=? AND subject=?", (node._id, subject))
        elif permission in ("read", "write"):
            db._db.execute("INSERT OR REPLACE INTO grants VALUES (?,?,?)",
                           (node._id, subject, permission == "write"))
        else:
            raise ValueError("Expected read, write or None")
