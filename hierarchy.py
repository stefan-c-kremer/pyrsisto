"""Compare direct Python path traversal with a candidate indexed edge schema.

Owner-only reads, no socket or authorization. The SQL path shape is prepared
once per depth. The database and all data are disposable.
"""
import json
import tempfile
from pathlib import Path

from compare import time_calls
from pyrsisto import Storage


def lookup_sql(depth):
    joins = " ".join(
        f"JOIN edges e{i} ON e{i}.parent=e{i-1}.child AND e{i}.name=?"
        for i in range(1, depth + 1)
    )
    return (f"SELECT e{depth}.scalar FROM edges e0 {joins} "
            "WHERE e0.parent='root' AND e0.name=?")


def main():
    with tempfile.TemporaryDirectory() as tmp, Storage(Path(tmp) / "bench.db") as db:
        con = db._db
        with db.transaction():
            con.execute("""CREATE TABLE edges (
                parent TEXT REFERENCES pyrsist_nodes(id), name TEXT,
                child TEXT REFERENCES pyrsist_nodes(id), scalar TEXT,
                PRIMARY KEY(parent,name), CHECK ((child IS NULL) != (scalar IS NULL))
            ) WITHOUT ROWID""")
            node = db
            for level in range(9):
                for i in range(100):
                    node[str(i)] = i
                    con.execute("INSERT INTO edges VALUES (?,?,NULL,?)",
                                (node._id, str(i), json.dumps(i)))
                if level < 8:
                    child = db.Object()
                    node["next"] = child
                    con.execute("INSERT INTO edges VALUES (?,?,?,NULL)",
                                (node._id, "next", child._id))
                    node = child
            # A second parent references the same object without duplicating data.
            con.execute("INSERT INTO edges VALUES ('root','alias',?,NULL)", (node._id,))
        assert con.execute(lookup_sql(1), ("32", "alias")).fetchone() == ("32",)
        print("operation                            n median µs    p95 µs    ops/s")
        for depth in (0, 1, 3, 8):
            sql = lookup_sql(depth)
            names = ("next",) * depth

            def joined(i):
                key = str(i % 100)
                params = names[1:] + (key, "next") if names else (key,)
                result = json.loads(con.execute(sql, params).fetchone()[0])
                assert result == i % 100

            def traverse(i):
                target = db
                for key in names:
                    target = target[key]
                result = target[str(i % 100)]
                assert result == i % 100

            time_calls(f"current depth {depth}", traverse, 2000)
            time_calls(f"indexed join depth {depth}", joined, 2000)


if __name__ == "__main__":
    main()
