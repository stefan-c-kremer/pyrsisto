"""Source-backed methods. Only explicitly trusted local calls execute Python."""
import ast
import dis
import hashlib
import inspect
import json
import textwrap
from contextlib import nullcontext
from dataclasses import dataclass


class UntrustedMethodError(PermissionError):
    """The application has not approved this method revision and location."""


class StaleMethodError(RuntimeError):
    """The bound method has been replaced or deleted."""


def _definition(source):
    tree = ast.parse(source)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("Expected one synchronous Python function")
    fn = tree.body[0]
    args = fn.args.posonlyargs + fn.args.args
    if not args or args[0].arg != "self" or fn.decorator_list:
        raise ValueError("Use an undecorated function with self as the first parameter")
    for expr in fn.args.defaults + fn.args.kw_defaults:
        if expr is not None:
            try:
                ast.literal_eval(expr)
            except (TypeError, ValueError) as error:
                raise ValueError("Method defaults must be literals") from error
    # Compiling does not run the function or its definition. Detect generator
    # functions before they can return a suspended call outside a transaction.
    code = compile(tree, "<Pyrsisto method>", "exec", dont_inherit=True)
    if any(inspect.iscode(c) and c.co_name == fn.name and c.co_flags & inspect.CO_GENERATOR
           for c in code.co_consts):
        raise ValueError("Generator methods cannot run inside a single transaction")
    return fn.name


@dataclass(frozen=True)
class Declaration:
    store: object
    source: str


def _uses_globals(code, namespace):
    for instruction in dis.get_instructions(code):
        if instruction.opname == "LOAD_GLOBAL" and instruction.argval in namespace:
            return True
    return any(inspect.iscode(c) and _uses_globals(c, namespace) for c in code.co_consts)


def declare(store, function):
    if inspect.isfunction(function):
        if function.__closure__ or _uses_globals(function.__code__, function.__globals__):
            raise ValueError("Declare dependencies inside the method instead of capturing globals")
        function = inspect.getsource(function)
    if type(function) is not str:
        raise TypeError("Expected Python source or a function with available source")
    source = textwrap.dedent(function).strip() + "\n"
    _definition(source)
    return Declaration(store, source)


@dataclass(frozen=True, eq=False)
class BoundMethod:
    _store: object
    __self__: object
    key: str
    source: str
    _defined_on: type | None = None

    def for_class(self, cls, instance):
        return BoundMethod(self._store, instance, self.key, self.source, cls)

    @property
    def _owner_id(self):
        if self._defined_on is not None:
            return self._defined_on._record._id
        return self.__self__._id

    @property
    def digest(self):
        # Pin code to its persistent receiver and field. A copied source string
        # in a different location does not inherit permission to run.
        data = json.dumps(["pyrsist.method.v1", self._owner_id, self.key, self.source],
                          ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(data.encode("ascii")).hexdigest()

    @property
    def __name__(self):
        return _definition(self.source)

    def __call__(self, *args, **kwargs):
        if self._defined_on is not None and self.__self__ is None:
            if not args or not isinstance(args[0], self._defined_on):
                raise TypeError("Expected an instance of the defining class")
            return self.for_class(self._defined_on, args[0])(*args[1:], **kwargs)
        store = self._store
        revision = self.digest
        if revision not in store._trusted_methods:
            raise UntrustedMethodError("Method revision is not approved on this connection")
        context = (nullcontext() if store._db.in_transaction else
                   store._readonly_transaction()) if store._readonly else store.transaction()
        with context:
            row = store._db.execute(
                "SELECT value FROM entries WHERE node=? AND key=?",
                (self._owner_id, self.key),
            ).fetchone()
            if row is None or json.loads(row[0]) != {"method": self.source}:
                raise StaleMethodError("Stored method has been replaced or deleted")
            if self._defined_on is not None and not store._db.execute(
                    "SELECT 1 FROM pyrsist_nodes WHERE id=?", (self.__self__._id,)
            ).fetchone():
                raise StaleMethodError("Stored instance has been deleted")
            return self._invoke(*args, **kwargs)

    def _invoke(self, *args, **kwargs):
        """Internal call after the method or hook approval check."""
        store = self._store
        revision = self.digest
        if revision not in store._trusted_methods and revision not in store._trusted_hooks:
            raise UntrustedMethodError("Unapproved stored code")
        cache_key = (revision, self._defined_on is not None)
        code = store._method_code.get(cache_key)
        if code is None:
            name = _definition(self.source)
            filename = f"<Pyrsisto {name} {revision[:12]}>"
            source = self.source
            if self._defined_on is not None:
                # Give zero-argument super() the same closure cell as a method
                # defined in a class body, without running a class constructor.
                # Insert the function as an AST node to preserve multiline
                # string literals and the stored source's line numbers.
                wrapper = ast.parse(f"def _make_method(__class__): return {name}")
                wrapper.body[0].body.insert(0, ast.parse(source).body[0])
                source = wrapper
                name = "_make_method"
            code = (name, compile(source, filename, "exec", dont_inherit=True))
            store._method_code[cache_key] = code
        name, compiled = code
        # This is trusted application code with full process privileges.
        # Use a fresh module scope and fresh defaults on every call.
        namespace = {"__name__": "pyrsist_stored_method"}
        exec(compiled, namespace)
        function = namespace[name]
        if self._defined_on is not None:
            function = function(self._defined_on)
        return function(self.__self__, *args, **kwargs)
