"""Runtime for the single-file legacy exteraGram plugin.

Each bundled source runs in its own module, with a private relative importer.
No global import hook, search-path changes, network or extracted code files.
The engine sees the original .py path for cache eviction on unload.
"""
import builtins as _bundle_builtins
import sys as _bundle_sys
import threading as _bundle_threading
import types as _bundle_types
import uuid as _bundle_uuid


class _Bundle:
    def __init__(self, sources, path, plugin_id):
        self.sources = sources
        self.path = path
        self.plugin_id = plugin_id
        self.prefix = "_rewind_bundle_" + _bundle_uuid.uuid4().hex
        self.modules = {}
        self.lock = _bundle_threading.RLock()
        self.closed = False

    def load(self, name):
        if name not in self.sources:
            raise ModuleNotFoundError("Rewind internal module: " + name)
        with self.lock:
            if name in self.modules:
                module = self.modules[name]
                return module
            if self.closed:
                raise ImportError("Rewind bundle has been unloaded")
            module = _bundle_types.ModuleType(self.prefix + "." + name)
            module.__file__ = self.path
            module.__package__ = self.prefix
            module.__dict__["__builtins__"] = dict(vars(_bundle_builtins), __import__=self.import_module)
            self.modules[name] = module
            _bundle_sys.modules[module.__name__] = module
            try:
                # The exact SDK derives legacy lifecycle ownership from the
                # filename (the host installs this file as rewind.py).
                exec(compile(self.sources[name], self.path, "exec", dont_inherit=True), module.__dict__)
                # SDK 1.4.6.5 java_subclass recognizes only a legacy root
                # module or an Elyx namespace. Our private Python modules are
                # neither. Preserve native peer cleanup ownership explicitly
                # on our own managed proxy classes, not on imported classes.
                for value in tuple(module.__dict__.values()):
                    if (isinstance(value, type) and value.__module__ == module.__name__
                            and "__jowner__" in vars(value) and value.__jowner__ is None
                            and "__jbaseclass__" in vars(value)):
                        value.__jowner__ = self.plugin_id
            except BaseException:
                self.modules.pop(name, None)
                if _bundle_sys.modules.get(module.__name__) is module:
                    _bundle_sys.modules.pop(module.__name__)
                raise
            return module

    def import_module(self, name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and globals is not None and globals.get("__package__") == self.prefix:
            return self.load(name)
        return _bundle_builtins.__import__(name, globals, locals, fromlist, level)

    def release(self):
        # A stopped instance can retain Python/Java callbacks briefly. Keep the
        # module objects in its private cache but remove only our registry entries.
        with self.lock:
            self.closed = True
            for module in self.modules.values():
                if _bundle_sys.modules.get(module.__name__) is module:
                    _bundle_sys.modules.pop(module.__name__)

