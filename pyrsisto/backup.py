"""Online SQLite snapshots and restore to a new private database path."""
import os
import sqlite3
import stat
import tempfile
from pathlib import Path

from . import Storage


def _destination(path):
    path = Path(path).absolute()
    parent = path.parent
    info = parent.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Use an owner-only destination directory")
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    return path


def backup_database(source, destination):
    """Copy one committed snapshot to a new path, including service metadata."""
    source = Path(source).absolute()
    destination = _destination(destination)
    if source == destination:
        raise ValueError("Source and destination must differ")
    temporary = None
    try:
        with Storage(source, readonly=True) as reader:
            descriptor, temporary = tempfile.mkstemp(prefix=".pyrsisto-copy-", dir=destination.parent)
            os.close(descriptor)
            target = sqlite3.connect(temporary)
            try:
                reader._db.backup(target)
            finally:
                target.close()
        with Storage(temporary, readonly=True) as copy:
            copy.check_integrity()
        with open(temporary, "rb") as stream:
            os.fsync(stream.fileno())
        os.link(temporary, destination)
        os.unlink(temporary)
        temporary = None
        directory = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return destination
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def restore_database(backup, destination):
    """Restore a validated snapshot to a new database path."""
    return backup_database(backup, destination)
