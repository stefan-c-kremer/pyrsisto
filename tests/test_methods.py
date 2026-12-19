import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pyrsisto import Storage, StaleMethodError, UntrustedMethodError


def advance(self, step=1):
    self.count += step
    return self.count


class Account:
    pass


class MethodTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "methods.sqlite3"
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        with self.db.transaction():
            self.db.counter = self.db.Object()
            self.db.counter.count = 1
            self.db.counter.advance = self.db.Method(advance)

    def test_function_source_and_alias(self):
        db = self.db
        db.link = db.counter
        self.assertIs(db.link.advance.__self__, db.counter)
        self.assertEqual(db.link.advance.__name__, "advance")
        self.assertIn("self.count += step", db.counter.advance.source)
        self.assertEqual(db.link.advance(step=4), 5)
        self.assertEqual(db.counter.count, 5)

    def test_new_interpreter(self):
        pin = self.db.counter.advance.digest
        self.db.close()
        script = """
import sys
from pyrsisto import Storage, UntrustedMethodError
with Storage(sys.argv[1]) as db:
    assert db.counter.count == 1
    try:
        db.counter.advance()
    except UntrustedMethodError:
        pass
    else:
        raise AssertionError('unexpected execution')
with Storage(sys.argv[1], trusted_methods={sys.argv[2]}) as db:
    assert db.counter.advance(6) == 7
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(self.path), pin],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)
        with Storage(self.path, readonly=True) as db:
            self.assertEqual(db.counter.count, 7)

    def test_change_and_delete(self):
        db = self.db
        old = db.counter.advance
        db.counter.advance = db.Method("def advance(self): return 42")
        with self.assertRaises(StaleMethodError):
            old()
        with Storage(self.path, trusted_methods=[old.digest]) as reopened:
            with self.assertRaises(UntrustedMethodError):
                reopened.counter.advance()
        current = db.counter.advance
        self.assertEqual(current(), 42)
        del db.counter.advance
        with self.assertRaises(StaleMethodError):
            current()

    def test_digest_is_bound_to_field_and_receiver(self):
        db = self.db
        db.counter.second = db.Method(advance)
        db.other = db.Object()
        db.other.advance = db.Method(advance)
        with Storage(self.path, trusted_methods={db.counter.advance.digest}) as reopened:
            for method in [reopened.counter.second, reopened.other.advance]:
                with self.assertRaises(UntrustedMethodError):
                    method()

    def test_nested_call_rolls_back(self):
        db = self.db
        db.counter.fail = db.Method("""
            def fail(self):
                self.advance(4)
                self.log = ["partial"]
                raise RuntimeError("failed")
        """)
        with db.transaction():
            with self.assertRaisesRegex(RuntimeError, "failed"):
                db.counter.fail()
            self.assertEqual(db.counter.count, 1)
            self.assertNotIn("log", db.counter)
            db.counter.advance()
        self.assertEqual(db.counter.count, 2)

    def test_dict_instance_root(self):
        db = self.db
        db.data = {"n": 7}
        db.data["read"] = db.Method("def read(self): return self['n']")
        self.assertEqual(db.data["read"](), 7)
        db.register("account/v1", Account)
        db.account = Account()
        db.account.count = 3
        db.account.advance = db.Method(advance)
        self.assertEqual(db.account.advance(), 4)
        self.assertIs(db.account.advance.__self__, db.account)
        db.total = db.Method("def total(self): return self.counter.count + self.account.count")
        self.assertEqual(db.total(), 5)

    def test_readonly(self):
        db = self.db
        db.counter.read = db.Method("def read(self): return self.count")
        pins = [db.counter.read.digest, db.counter.advance.digest]
        with Storage(self.path, trusted_methods=pins, readonly=True) as reader:
            self.assertEqual(reader.counter.read(), 1)
            with self.assertRaises(PermissionError):
                reader.counter.advance()

    def test_invalid_source_and_untrusted_data(self):
        db = self.db
        for source in ["x = 2", "def bad(): pass", "@decorator\ndef bad(self): pass",
                       "def bad(self, arg=call()): pass", "def bad(self): yield 1",
                       "async def bad(self): pass", "def ok(self): pass\nx = 2"]:
            with self.subTest(source=source), self.assertRaises(ValueError):
                db.Method(source)
        amount = 1
        def closure(self):
            return amount
        with self.assertRaises(ValueError):
            db.Method(closure)
        db.plain = {"method": "def f(self): return 42"}
        self.assertFalse(callable(db.plain))
        self.assertIsInstance(db.plain["method"], str)
