import math
import tempfile
import unittest
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from pyrsisto import Storage, SubtreeError, LinkedObjectError, UnregisteredError


@dataclass
class Counter:
    name: str
    count: int = 0

    def increment(self, amount=1):
        self.count += amount
        return self.count


def double(value):
    return value * 2


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.db = Storage()
        self.addCleanup(self.db.close)

    def test_separate_assignments_and_links(self):
        db = self.db
        source = [1, 2, 3]
        db.a = source
        db.b = source
        db.c = db.a
        self.assertIs(db.a, db.c)
        self.assertIsNot(db.b, db.c)
        source.append(4)
        db.c.append(5)
        self.assertEqual(source, [1, 2, 3, 4])
        self.assertEqual(db.a, [1, 2, 3, 5])
        self.assertEqual(db.b, [1, 2, 3])
        with self.assertRaises(LinkedObjectError):
            del db.a

    def test_nested_graph(self):
        db = self.db
        shared = []
        source = {"a": shared, "b": shared}
        shared.append(source)
        db.graph = source
        self.assertIs(db.graph["a"], db.graph["b"])
        self.assertIs(db.graph["a"][0], db.graph)
        db.graph["a"].append(42)
        self.assertEqual(len(shared), 1)
        with self.assertRaises(SubtreeError):
            del db.graph
        db.delete("graph", recursive=True)
        self.assertEqual(db._db.execute("SELECT count(*) FROM pyrsist_nodes").fetchone()[0], 1)

    def test_list_and_dict_operations(self):
        db = self.db
        db.people = {}
        db.people["Stefan"] = {"scores": [2, 1]}
        scores = db.people["Stefan"]["scores"]
        scores.sort()
        self.assertEqual(db.people, {"Stefan": {"scores": [1, 2]}})
        db.people.setdefault("new", []).append(1)
        self.assertEqual(db.people["new"], [1])
        shared = {}
        db.people.update(a=shared, b=shared)
        self.assertIs(db.people["a"], db.people["b"])
        scores[1:] = [shared, shared]
        self.assertIs(scores[1], scores[2])
        scores.extend([shared, shared])
        self.assertIs(scores[-1], scores[-2])
        self.assertIsNot(scores[1], scores[-1])
        scores.insert(0, {"x": db.people["new"]})
        self.assertIs(scores[0]["x"], db.people["new"])

    def test_keys(self):
        db = self.db
        db.data = {42: "int", "42": "str", None: "null", (1, b"key"): [],
                   frozenset({3, 4}): 9, range(0, 3, 2): 11}
        self.assertEqual(db.data[42.0], "int")
        self.assertEqual(db.data["42"], "str")
        self.assertEqual(db.data[(True, b"key")], [])
        self.assertEqual(db.data[frozenset({4, 3})], 9)
        self.assertEqual(db.data[range(0, 4, 2)], 11)
        self.assertEqual(db.data[None], "null")
        db.data.clear()
        self.assertEqual(len(db.data), 0)

    def test_mutable_values(self):
        db = self.db
        a = {1, "two"}
        b = bytearray(b"xyz")
        db.data = [a, b, memoryview(b), object()]
        db.data[0].add((3, 4))
        db.data[1][0:1] = b"ABC"
        db.data[2][1] = 65
        self.assertEqual(a, {1, "two"})
        self.assertEqual(b, b"xyz")
        self.assertEqual(db.data[0], {1, "two", (3, 4)})
        self.assertEqual(db.data[1], b"ABCyz")
        self.assertEqual(db.data[2].tobytes(), b"xAz")
        self.assertIs(db.data[3], db.data[3])

    def test_roundtrip(self):
        original = [None, True, -2**20000, 2.5, float("inf"), 2+3j, "字", b"abc",
                    (1, 2), frozenset({"hello"}), range(5, 100, 2), slice(1, 9, 2),
                    NotImplemented, Ellipsis, memoryview(b"abc"), date.today(),
                    datetime.now(timezone.utc), time(2, 4), timedelta(2),
                    Decimal("1.250"), Fraction(1, 3), uuid4(), Path("demo")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"types.db"
            with Storage(path) as db, db.transaction():
                db.data = original
                db.missing = float("nan")
                db.mixed = ([],)
                db.mixed[0].append(5)
            with Storage(path) as db:
                self.assertEqual(db.data, original)
                self.assertEqual(list(map(type, db.data)), list(map(type, original)))
                self.assertTrue(math.isnan(db.missing))
                self.assertEqual(db.mixed, ([5],))

    def test_rollback_copy(self):
        db = self.db
        db.a = {"child": []}
        before = db._db.execute("SELECT count(*) FROM pyrsist_nodes").fetchone()
        with self.assertRaises(SubtreeError):
            db.a = [{"incomplete": [1, 2]}]
        with self.assertRaises(TypeError):
            db.a = [{"good": []}, iter([1])]
        self.assertEqual(db.a, {"child": []})
        self.assertEqual(before, db._db.execute("SELECT count(*) FROM pyrsist_nodes").fetchone())
        db.check_integrity()

    def test_registered_code_and_instance(self):
        source = Counter("hits")
        source.history = []
        source.me = source
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"instance.db"
            with Storage(path) as db, db.transaction():
                db.register("counter/v1", Counter)
                db.register("double/v1", double)
                db.counter = source
                db.cls = Counter
                db.func = double
                self.assertIsInstance(db.counter, Counter)
                db.counter.history.append(db.counter.increment(3))
                self.assertIs(db.counter.me, db.counter)
                self.assertEqual(source.count, 0)
                self.assertEqual(source.history, [])
            with Storage(path) as db:
                with self.assertRaises(UnregisteredError):
                    _ = db.counter
                with self.assertRaises(UnregisteredError):
                    _ = db.func
                db.register("counter/v1", Counter)
                db.register("double/v1", double)
                self.assertIs(db.cls, Counter)
                self.assertEqual(db.counter.history, [3])
                self.assertEqual(db.func(db.counter.increment()), 8)

    def test_no_implicit_execution(self):
        db = self.db
        with self.assertRaises(TypeError):
            db.f = double
        db.plain = {"binding": "double/v1", "ref": "root", "kind": "object"}
        self.assertEqual(db.plain["ref"], "root")

    def test_custom_snapshot(self):
        @dataclass(frozen=True, slots=True)
        class Point:
            x: int
            y: int

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"custom.db"
            with Storage(path) as db:
                db.register("point/1", Point, encode=lambda p: (p.x, p.y),
                            decode=lambda xy: Point(*xy))
                db.points = [Point(1, 2)]
            with Storage(path) as db:
                with self.assertRaises(UnregisteredError):
                    _ = db.points[0]
                db.register("point/1", Point, encode=lambda p: (p.x, p.y),
                            decode=lambda xy: Point(*xy))
                self.assertEqual(db.points[0], Point(1, 2))

    def test_builtin_class_binding(self):
        db = self.db
        db.register("int/v1", int)
        db.register("len/v1", len)
        db.number_type = int
        db.size = len
        db.numbers = [1, 2, 3]
        self.assertEqual(db.number_type("12"), 12)
        self.assertEqual(db.size(db.numbers), 3)

    def test_equal_keys_keep_first_representation(self):
        db = self.db
        db.table = {True: "one", 0.5: "half", range(3): "range"}
        db.table[1.0] = "updated"
        db.table[Fraction(1, 2)] = "fraction"
        self.assertEqual(db.table[1], "updated")
        self.assertEqual(db.table[Decimal("0.5")], "fraction")
        self.assertEqual(list(map(type, db.table)), [bool, float, range])
