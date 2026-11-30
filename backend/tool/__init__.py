"""Tool framework, general implementations and compatibility names for moved modules."""
from core.module_aliases import install_module_aliases
from .legacy_modules import LEGACY_MODULES

install_module_aliases(__name__, LEGACY_MODULES)
