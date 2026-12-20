# Persistent classes

Use `Storage.Class(name, base=None, *additional_bases)` to create a Python type whose definition lives in the database. Store it under a name so the next process can find it. Class identity follows the stored object, so two classes can share a display name. Keep the existing [registration API](TYPES.md) for code supplied by external packages.

## Create a small image

Run this once in a fresh directory. The assignments install classes and objects. Opening the image later does not repeat them.

```python
from pyrsisto import Storage

with Storage("image.db") as db, db.transaction():
    db.classes = db.Object()
    Webject = db.classes.Webject = db.Class("Webject")
    Webject.visible = True
    Webject.__init__ = db.Method("def __init__(self, text): self.text = text")
    Webject.render = db.Method("def render(self): return self.text")

    Button = db.classes.Button = db.Class("Button", Webject)
    Button.render = db.Method("def render(self): return '[' + super().render() + ']'")
    db.run = Button("Run")
    db.save = Button("Save")
    assert db.run.render() == "[Run]"
    assert isinstance(db.run, Webject)
    assert issubclass(Button, Webject)
    approvals = {Button.render.digest, Webject.render.digest}
```

## Reopen and edit

The example keeps the approved digests in memory between connections. Across processes, supply them from a separate trusted source after reviewing the definitions. Computing approvals automatically from the database on startup would trust any replacement.

```python
with Storage("image.db", trusted_methods=approvals) as db:
    Button = db.classes.Button
    assert type(db.run) is Button
    assert db.save.render() == "[Save]"
    db.run.visible = False
    assert db.save.visible
    del db.run.visible
    assert db.run.visible

    Button.render = db.Method("def render(self): return self.text.upper()")
    assert db.run.render() == "RUN"
    assert db.save.render() == "SAVE"
```

The constructor runs only on explicit creation. A failed constructor rolls back its database writes. Existing instances retain their fields when a method changes. A method assigned directly to one instance shadows the class method until deleted. Inspect available names with `dir(db.run)` and stored source with `Button.render.source`.

## Multiple inheritance

Supply persistent bases in declaration order, individually or in a tuple. Python computes the method resolution order and rejects duplicate bases and inconsistent hierarchies. Pyrsisto stores the ordered base references and restores them before constructing the Python type. A single base uses the original storage format.

```python
with Storage() as db:
    db.Widget = db.Class("Widget")
    db.Named = db.Class("Named", db.Widget)
    db.Clickable = db.Class("Clickable", db.Widget)
    db.Button = db.Class("Button", db.Named, db.Clickable)
    db.Widget.caption = "Widget"
    db.Clickable.caption = "Click"
    assert db.Button.__bases__ == (db.Named, db.Clickable)
    assert db.Button().caption == "Click"
```

Python visits Button, Named, Clickable and then Widget. This means a cooperative method on Named can use `super()` to reach Clickable when invoked on a Button. The equivalent tuple form is `db.Class("Button", (db.Named, db.Clickable))`.

## Boundaries

- This API currently uses trusted local Storage connections. Ordinary socket clients cannot load persistent classes or install code. See [stored method approvals](METHODS.md). Declaring a method approves it on that connection. On reopening, approve each required revision separately, including constructors for new instances. A class method approval covers every receiver using that definition, including derived instances. Code runs with local Python privileges.
- All bases must be persistent classes from the same connection. Members support public attributes and synchronous methods, plus `__init__`. Base selection is fixed at creation. Use source strings for methods using zero-argument `super()`. The ordinary method restrictions on captured globals and closures apply. Python properties, custom special methods and arbitrary external base classes are outside this API.
- Structural links keep classes reachable through instances and subclasses. Forced unlink cannot remove an active base or an instance's class. Deleting an instance leaves its class intact.
- Images with these new reference kinds require a class-aware Pyrsisto reader. Revision history belongs to saved images. Replacing a definition in a working database does not archive the previous source.
