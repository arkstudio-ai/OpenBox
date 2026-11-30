"""Keep renamed Python modules importable without loading them at package startup."""
import sys
from importlib import import_module
from importlib.abc import Loader, MetaPathFinder
from importlib.util import spec_from_loader


class _ModuleAliases(MetaPathFinder, Loader):
    def __init__(self):
        self.targets: dict[str, str] = {}

    def find_spec(self, fullname, path, target=None):
        if fullname in self.targets:
            return spec_from_loader(fullname, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        # Replace the temporary alias entry with the canonical module. Its
        # loader and spec remain canonical, including for importlib.reload.
        name = module.__spec__.name
        sys.modules[name] = import_module(self.targets[name])


_aliases = _ModuleAliases()


def install_module_aliases(package: str, targets: dict[str, str]) -> None:
    """Register this package's former direct children as lazy import aliases."""
    for child, target in targets.items():
        alias = f"{package}.{child}"
        existing = _aliases.targets.setdefault(alias, target)
        if existing != target:
            raise ValueError(f"Conflicting module alias {alias}: {existing} and {target}")
    if _aliases not in sys.meta_path:
        sys.meta_path.append(_aliases)
