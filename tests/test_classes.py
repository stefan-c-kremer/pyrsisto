import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pyrsisto import LinkedObjectError, StaleMethodError, Storage, UntrustedMethodError
from pyrsisto.backup import backup_database, restore_database


class ClassTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "image.db"
        db = self.db = Storage(self.path)
        self.addCleanup(db.close)
        db.classes = db.Object()
        base = db.classes.Webject = db.Class("Webject")
        base.visible = True
        base.__init__ = db.Method("def __init__(self, text): self.text = text")
        base.render = db.Method("def render(self): return self.text")
        button = db.classes.Button = db.Class("Button", base)
        button.render = db.Method("def render(self): return '[' + super().render() + ']'")
        db.run = button("Run")
        db.save = button("Save")
        self.pins = [base.render.digest, button.render.digest]

    def test_new_process_without_registration(self):
        self.db.close()
        subprocess.run([sys.executable, "-B", "-c", """
import sys
from pyrsisto import Storage, UntrustedMethodError
with Storage(sys.argv[1], trusted_methods=sys.argv[2:]) as db:
    Button = db.classes.Button
    assert isinstance(Button, type)
    assert type(db.run) is Button
    assert issubclass(Button, db.classes.Webject)
    assert isinstance(db.run, db.classes.Webject)
    assert db.run.render() == '[Run]'
    assert Button.render(db.save) == '[Save]'
    assert db.run.render.__self__ is db.run
    assert db.run.render.digest == Button.render.digest
    assert db.run.visible is True
    try:
        Button('No approval for constructor')
    except UntrustedMethodError:
        pass
    else:
        raise AssertionError('Constructor executed')
    db.check_integrity()
""", str(self.path), *self.pins], check=True, timeout=10,
            cwd=Path(__file__).resolve().parents[1])

    def test_live_edit_override_delete_and_approval(self):
        db = self.db
        run = db.run
        old = run.render
        db.classes.Button.render = db.Method("def render(self): return self.text.upper()")
        with self.assertRaises(StaleMethodError):
            old()
        self.assertEqual(run.render(), "RUN")
        self.assertEqual(db.save.render(), "SAVE")
        with Storage(self.path, trusted_methods=self.pins) as other:
            self.assertEqual(other.run.text, "Run")
            with self.assertRaises(UntrustedMethodError):
                other.run.render()
        run.render = db.Method("def render(self): return 'local'")
        self.assertEqual(run.render(), "local")
        del run.render
        del db.classes.Button.render
        self.assertEqual(run.render(), "Run")
        run.visible = False
        self.assertTrue(db.save.visible)
        del run.visible
        self.assertTrue(run.visible)
        self.assertIn("render", dir(run))
        self.assertIn("text", dir(run))

    def test_constructor_super_and_revision_after_restart(self):
        db = self.db
        db.classes.Button.__init__ = db.Method("""
            def __init__(self, caption):
                super().__init__(caption.upper())
        """)
        db.extra = db.classes.Button("extra")
        self.assertEqual(db.extra.text, "EXTRA")
        db.classes.Webject.render = db.Method(
            'def render(self): return """first\nsecond""" + self.text')
        pins = (db.classes.Webject.render.digest, db.classes.Button.render.digest)
        db.close()
        with Storage(self.path, trusted_methods=pins) as reopened:
            self.assertEqual(reopened.run.render(), "[first\nsecondRun]")
            self.assertEqual(reopened.extra.render(), "[first\nsecondEXTRA]")

    def test_references_created_before_attachment(self):
        db = self.db
        base = db.Class("Base")
        child = db.Class("Child", base)
        db.example = child()
        db.Base = base
        db.Child = child
        old = db.example
        del db.example
        self.assertIs(db.Child.__base__, db.Base)
        db.Child.name = db.Method("def name(self): return 'child'")
        with self.assertRaises(StaleMethodError):
            old.name()
        db.check_integrity()

    def test_new_override_from_other_connection(self):
        db = self.db
        run = db.run
        with Storage(self.path) as other:
            other.classes.Button.visible = False
        self.assertFalse(run.visible)
        self.assertFalse(db.classes.Button.visible)

    def test_rollback(self):
        db = self.db
        with self.assertRaises(RuntimeError), db.transaction():
            db.classes.Button.visible = False
            db.classes.Button.extra = 3
            raise RuntimeError()
        self.assertTrue(db.run.visible)
        self.assertFalse(hasattr(db.run, "extra"))
        self.assertNotIn("extra", dir(db.run))
        db.classes.Button.__init__ = db.Method("""
            def __init__(self):
                self.text = 'broken'
                raise ValueError('stop')
        """)
        with self.assertRaisesRegex(ValueError, "stop"):
            db.classes.Button()
        self.assertEqual(db.collect_orphans(), 0)
        self.assertEqual(db.run.text, "Run")

    def test_links_and_wrong_store(self):
        db = self.db
        db.aliases = [db.run, db.classes.Button]
        self.assertIs(db.aliases[0], db.run)
        self.assertIs(db.aliases[1], db.classes.Button)
        for key in ("Webject", "Button"):
            with self.assertRaises(LinkedObjectError):
                db.classes.delete(key, unlink=True)
        with Storage() as other:
            with self.assertRaises(TypeError):
                other.Class("Bad", db.classes.Button)
            with self.assertRaises(ValueError):
                other.cls = db.classes.Button
        db.check_integrity()

    def test_backup_without_code_execution(self):
        backup = self.path.with_name("backup.db")
        restored = self.path.with_name("restored.db")
        backup_database(self.path, backup)
        restore_database(backup, restored)
        with Storage(restored) as db:
            self.assertIn("super()", db.classes.Button.render.source)
            with self.assertRaises(UntrustedMethodError):
                db.run.render()
        with Storage(restored, readonly=True, trusted_methods=self.pins) as db:
            self.assertEqual(db.save.render(), "[Save]")
            with self.assertRaises(PermissionError):
                db.classes.Button.visible = False

    def test_empty_class_and_validation(self):
        db = self.db
        db.Empty = db.Class("Empty")
        db.empty = db.Empty()
        self.assertIs(type(db.empty), db.Empty)
        with self.assertRaises(ValueError):
            db.Class("class")
        with self.assertRaises(AttributeError):
            db.Empty.__bases__ = ()
        with self.assertRaises(TypeError):
            db.Empty.__init__ = 1
        with self.assertRaises(TypeError):
            db.Empty(1)

    def test_diamond_matches_python_before_and_after_restore(self):
        class Root:
            def trace(self):
                return "root"

        class Left(Root):
            def trace(self):
                return "left " + super().trace()

        class Right(Root):
            def trace(self):
                return "right " + super().trace()

        class Both(Left, Right):
            pass

        db = self.db
        db.Root = db.Class("Root")
        db.Left = db.Class("Left", db.Root)
        db.Right = db.Class("Right", db.Root)
        db.Both = db.Class("Both", (db.Left, db.Right))
        db.Root.trace = db.Method("def trace(self): return 'root'")
        db.Left.trace = db.Method("def trace(self): return 'left ' + super().trace()")
        db.Right.trace = db.Method("def trace(self): return 'right ' + super().trace()")
        db.Root.label = "root"
        db.Right.label = "right"
        db.item = db.Both()
        pins = {cls.trace.digest for cls in (db.Left, db.Right, db.Root)}
        self.assertEqual(db.item.trace(), Both().trace())
        self.assertEqual(db.item.label, "right")
        with self.assertRaises(LinkedObjectError):
            db.delete("Right", unlink=True)
        db.close()
        with Storage(self.path, trusted_methods=pins) as restored:
            self.assertEqual(restored.Both.__bases__, (restored.Left, restored.Right))
            self.assertEqual(restored.Both.__mro__[:4], (
                restored.Both, restored.Left, restored.Right, restored.Root))
            self.assertIsInstance(restored.item, restored.Right)
            self.assertEqual(restored.item.trace(), Both().trace())
            del restored.Left.trace
            self.assertEqual(restored.item.trace(), "right root")
            self.assertNotIn("__pyrsisto_base__1", dir(restored.Both))
            restored.check_integrity()

    def test_multiple_bases_order_constructors_and_invalid_mro(self):
        db = self.db
        db.A = db.Class("A")
        db.B = db.Class("B")
        db.A.__init__ = db.Method("""
            def __init__(self, value):
                super().__init__(value)
                self.total += 1
        """)
        db.B.__init__ = db.Method("def __init__(self, value): self.total = value")
        db.A.colour = "red"
        db.B.colour = "blue"
        db.AB = db.Class("AB", db.A, db.B)
        db.BA = db.Class("BA", db.B, db.A)
        db.example = db.AB(10)
        self.assertEqual(db.example.total, 11)
        self.assertEqual(db.AB.colour, "red")
        self.assertEqual(db.BA.colour, "blue")
        for bases in ((db.A, db.A), (db.AB, db.BA), (db.A, int)):
            with self.assertRaises(TypeError):
                db.Class("Bad", bases)
        self.assertEqual(db.collect_orphans(), 0)
