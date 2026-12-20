"""Ownership index and deletion policy. All changes run inside the caller's write transaction."""
import json
from collections import defaultdict

from .values import unslot

CLASS_SLOT = "__pyrsisto_class__"
BASE_SLOT = "__pyrsisto_base__"


def base_slot(slot):
    # Keep the original first-base slot readable in existing images.
    return (isinstance(slot, str) and
            (slot == BASE_SLOT or (slot.startswith(BASE_SLOT) and
                                   slot[len(BASE_SLOT):].isdecimal())))


class DeletionError(Exception):
    def __init__(self, path, descendant_count, link_count):
        self.path = tuple(path)
        self.descendant_count = descendant_count
        self.link_count = link_count
        super().__init__(f"Deletion blocked at {self.path!r}: {descendant_count} owned "
                         f"descendants, {link_count} external links")


class SubtreeError(DeletionError):
    """The operation would delete owned descendants."""


class LinkedObjectError(DeletionError):
    """The operation would break references outside the deleted tree."""


class LinkedSubtreeError(SubtreeError, LinkedObjectError):
    """Both safeguards apply. Catchable as either exception."""


def _owner(db, node):
    return db.execute("SELECT parent,slot FROM refs WHERE child=? AND owning=1",
                      (node,)).fetchone()


def _path(db, parent, slot):
    parts = [slot]
    while owner := _owner(db, parent):
        parent, key = owner
        parts.append(key)
    return tuple(map(unslot, reversed(parts)))


def _attach(db, parent, slot, child, owning=None):
    if owning is None:
        owning = child != "root" and _owner(db, child) is None
        if owning:
            # A back-reference to a detached ancestor must remain a link.
            ancestor = parent
            while ancestor != child:
                owner = _owner(db, ancestor)
                if not owner:
                    break
                ancestor = owner[0]
            else:
                owning = False
    db.execute("INSERT INTO refs VALUES (?,?,?,?)", (parent, slot, child, owning))


def _external(db, nodes):
    return [(parent, slot) for child in nodes for parent, slot in
            db.execute("SELECT parent,slot FROM refs WHERE child=? AND owning=0", (child,))
            if parent not in nodes]


def _structural_link(db, source, slot):
    if slot != CLASS_SLOT and not base_slot(slot):
        return False
    row = db.execute("SELECT value FROM entries WHERE node=? AND key=?",
                     (source, slot)).fetchone()
    return json.loads(row[0]).get("kind") == "class"


def _unlink(db, links):
    # Remove list aliases from right to left, then rebuild shifted indices once.
    indices = defaultdict(list)
    for parent, slot in links:
        if type(slot) is int:
            indices[parent].append(slot)
        else:
            db.execute("DELETE FROM entries WHERE node=? AND key=?", (parent, slot))
            db.execute("DELETE FROM refs WHERE parent=? AND slot=?", (parent, slot))
    for parent, slots in indices.items():
        body = json.loads(db.execute("SELECT body FROM pyrsist_nodes WHERE id=?",
                                     (parent,)).fetchone()[0])
        before = body.copy()
        for i in sorted(slots, reverse=True):
            del body[i]
        db.execute("UPDATE pyrsist_nodes SET body=? WHERE id=?", (json.dumps(body), parent))
        sync_list(db, parent, before, body)


def _remove(db, parent, slot, child, recursive, unlink, *, previous=None, added=()):
    nodes = {row[0] for row in db.execute("""
        WITH RECURSIVE tree(id) AS (
            SELECT ? UNION ALL SELECT child FROM refs JOIN tree ON parent=tree.id
            WHERE owning=1
        ) SELECT id FROM tree""", (child,))}
    links = _external(db, nodes)
    # A slice can erase an alias in the same operation. Count the links
    # that existed when the operation began, before reindexing the list.
    link_count = len(links)
    if previous is not None:
        link_count = sum(source != parent for source, _ in links)
        link_count += sum(target in nodes and not owns for _, target, owns in previous)
    subtree = len(nodes) > 1 and not recursive
    linked = bool(link_count) and not unlink
    # Forced unlink must not strand an instance or change its inheritance.
    if unlink and any(_structural_link(db, source, k) for source, k in links):
        linked = True
    if subtree or linked:
        error = LinkedSubtreeError if subtree and linked else (
            SubtreeError if subtree else LinkedObjectError)
        raise error(_path(db, parent, slot), len(nodes) - 1, link_count)
    if any(target in nodes for _, target in added):
        raise ValueError("Replacement belongs to the deleted subtree")
    _unlink(db, links)
    for table, column in (("refs", "parent"), ("entries", "node"),
                          ("grants", "node"), ("pyrsist_nodes", "id")):
        db.executemany(f"DELETE FROM {table} WHERE {column}=?", ((n,) for n in nodes))


def sync_field(db, parent, key, value, recursive, unlink):
    old = db.execute("SELECT child,owning FROM refs WHERE parent=? AND slot=?",
                     (parent, key)).fetchone()
    child = value.get("ref") if isinstance(value, dict) else None
    if old and old[0] == child:
        return
    if old:
        db.execute("DELETE FROM refs WHERE parent=? AND slot=?", (parent, key))
        if old[1]:
            _remove(db, parent, key, old[0], recursive, unlink)
    if child:
        if old and not db.execute("SELECT 1 FROM pyrsist_nodes WHERE id=?", (child,)).fetchone():
            raise ValueError("Replacement belongs to the deleted subtree")
        structural = (key == CLASS_SLOT or base_slot(key)) and value.get("kind") == "class"
        _attach(db, parent, key, child, False if structural else None)


def sync_list(db, parent, before, after, recursive=False, unlink=False):
    # Position alone cannot distinguish an owner from an alias after a shift.
    old = {id(before[i]): (i, child, owner) for i, child, owner in db.execute(
        "SELECT slot,child,owning FROM refs WHERE parent=?", (parent,))}
    previous = tuple(old.values())
    db.execute("DELETE FROM refs WHERE parent=?", (parent,))
    added = []
    for i, item in enumerate(after):
        if not isinstance(item, dict) or "ref" not in item:
            continue
        existing = old.pop(id(item), None)
        if existing:
            _attach(db, parent, i, existing[1], existing[2])
        else:
            added.append((i, item["ref"]))
    removed = {child: slot for slot, child, owner in old.values() if owner}
    for i, child in added:
        if child in removed:
            del removed[child]
            _attach(db, parent, i, child, True)
        else:
            _attach(db, parent, i, child)
    for child, slot in removed.items():
        _remove(db, parent, slot, child, recursive, unlink, previous=previous, added=added)
