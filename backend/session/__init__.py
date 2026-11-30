"""Session persistence and compatibility imports."""
from core.module_aliases import install_module_aliases

LEGACY_MODULES = {"image_pref": "image.preferences"}

install_module_aliases(__name__, LEGACY_MODULES)
