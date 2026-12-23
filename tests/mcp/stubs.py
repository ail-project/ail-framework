import importlib.abc
import importlib.machinery
import types
from unittest import mock

REAL = ('lib.mcp', 'lib.ConfigLoader', 'lib.outbound_http')
STUB_PREFIX = ('lib', 'core', 'importer', 'exporter', 'packages', 'PIL')


class Stub(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        value = mock.MagicMock(name=f'{self.__name__}.{name}')
        setattr(self, name, value)
        return value


class Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split('.')[0]
        if top in STUB_PREFIX and not fullname.startswith(REAL) and fullname not in ('lib', 'lib.mcp'):
            return importlib.machinery.ModuleSpec(fullname, self)
        return None

    def create_module(self, spec):
        mod = Stub(spec.name)
        mod.__path__ = []
        return mod

    def exec_module(self, module):
        pass


def install():
    import sys
    sys.meta_path.insert(0, Finder())
