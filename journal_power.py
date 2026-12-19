"""Replay selected power-cut images from SQLite VFS events. Requires APSW."""
import tempfile
from collections import Counter
from pathlib import Path

import apsw

from pyrsisto import Storage


class Recorder(apsw.VFS):
    def __init__(self, path):
        self.path = str(path.resolve())
        self.stable = {self.path: path.read_bytes()}
        self.visible = self.stable.copy()
        self.low = self.high = 0
        self.images = []
        super().__init__("cut", "unix")

    def capture(self, event, partial=None):
        for kind, image in (("flushed", self.stable), ("visible", self.visible),
                            ("prefix", partial)):
            if image is not None:
                self.images.append((event, kind, self.low, self.high, image.copy()))

    def xOpen(self, name, flags):
        return File(self, name, flags)

    def xDelete(self, name, syncdir):
        super().xDelete(name, syncdir)
        self.visible.pop(name, None)
        if syncdir:
            self.stable.pop(name, None)
        self.capture("delete")


class File(apsw.VFSFile):
    def __init__(self, recorder, name, flags):
        self.r = recorder
        self.key = name.filename() if isinstance(name, apsw.URIFilename) else name
        if self.key not in (recorder.path, recorder.path+"-journal", recorder.path+"-wal"):
            raise RuntimeError(self.key)
        super().__init__("unix", name, flags)
        recorder.visible.setdefault(self.key, b"")

    def xSync(self, flags):
        super().xSync(flags)
        if Path(self.key).read_bytes() != self.r.visible[self.key]:
            raise AssertionError("recorded file differs at sync")
        self.r.stable[self.key] = self.r.visible[self.key]
        self.r.capture("sync")

    def xTruncate(self, size):
        super().xTruncate(size)
        self.r.visible[self.key] = self.r.visible[self.key][:size].ljust(size, b"\0")
        self.r.capture("truncate")

    def xWrite(self, data, offset):
        super().xWrite(data, offset)
        old = self.r.visible[self.key].ljust(offset, b"\0")
        partial = self.r.visible.copy()
        n = len(data)//2
        partial[self.key] = old[:offset] + bytes(data[:n]) + old[offset+n:]
        self.r.visible[self.key] = old[:offset] + bytes(data) + old[offset+len(data):]
        self.r.capture("write", partial)


def replay(recorder):
    outcomes = Counter()
    for event, kind, low, high, files in recorder.images:
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)/"db"
            for name, data in files.items():
                target = Path(str(dest)+name[len(recorder.path):])
                target.touch(mode=0o600)
                target.write_bytes(data)
            db = apsw.Connection(str(dest))
            try:
                if list(db.execute("PRAGMA integrity_check")) != [("ok",)] or list(
                        db.execute("PRAGMA foreign_key_check")):
                    raise AssertionError((event, kind, low, high))
                rows = dict(db.execute("SELECT key,value FROM entries WHERE node='root'"))
                version = int(rows["version"])
                if rows["padding"] != '"' + chr(97+version)*16384 + '"':
                    raise AssertionError("partial multi-page update")
                if (rows["left"], rows["right"]) != (str(100-version), str(version)):
                    raise AssertionError((event, kind, version, low, high))
                if version > high:
                    raise AssertionError("future version")
                outcomes["lost" if version < low else "ok"] += 1
            finally:
                db.close()
    return outcomes


def run(path, mode, sync):
    with Storage(path) as store, store.transaction():
        store.left = 100
        store.padding = "a"*16384
        store.right = 0
        store.version = 0
    # Establish the journal format before recording a clean baseline.
    db = apsw.Connection(str(path))
    if db.pragma("journal_mode", mode) != mode:
        raise RuntimeError(mode)
    db.close()
    rec = Recorder(path)
    db = apsw.Connection(str(path.resolve()), vfs="cut")
    try:
        db.pragma("synchronous", sync)
        db.pragma("fullfsync", 1)
        db.pragma("wal_autocheckpoint", 0)
        if db.pragma("journal_mode") != mode or db.pragma("synchronous") != sync:
            raise RuntimeError(mode)
        for version in range(1, 4):
            db.execute("BEGIN IMMEDIATE")
            for key, value in (("left", 100-version), ("right", version), ("version", version)):
                db.execute("UPDATE entries SET value=? WHERE node='root' AND key=?",
                           (str(value), key))
            db.execute("UPDATE entries SET value=? WHERE node='root' AND key='padding'",
                       ('"' + chr(97+version)*16384 + '"',))
            rec.high = version
            db.execute("COMMIT")
            rec.low = version
            rec.capture("ack")
            if mode == "wal" and version == 2:
                frames, copied = db.wal_checkpoint(mode=apsw.SQLITE_CHECKPOINT_RESTART)
                if frames <= 0 or frames != copied:
                    raise AssertionError((frames, copied))
                rec.capture("restart")
        images = rec.images.copy()
    finally:
        db.close()
        rec.unregister()
    rec.images = images
    result = replay(rec)
    print(mode, sync, len(images), "images", dict(result),
          dict(Counter(k for _, k, *_ in images)), flush=True)
    if (sync == 3 and result["lost"]) or (sync == 1 and not result["lost"]):
        raise AssertionError(result)


if __name__ == "__main__":
    print("APSW", apsw.apswversion(), "SQLite", apsw.sqlitelibversion())
    for mode, sync in (("delete", 3), ("wal", 3), ("wal", 1)):
        with tempfile.TemporaryDirectory() as folder:
            run(Path(folder)/"db", mode, sync)
