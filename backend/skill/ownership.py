"""Which record owns a desktop Skill package.

One rule for the agent's personal library (``skill/providers/personal.py``)
and the Skill page (``skill/user_library.py``'s annotation, which publish,
download and uninstall also use), so the two cannot label one package
differently. Records are library rows or store installation rows, as
mappings or ORM objects with ``name`` and ``install_dir``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

Owner = Literal["personal", "store", "installed"]


def _field(record: Any, key: str) -> Any:
    return record.get(key) if isinstance(record, Mapping) else getattr(record, key, None)


def _index(records: Iterable[Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    by_dir: dict[str, Any] = {}
    by_name: dict[str, Any] = {}
    for record in records:
        install_dir, name = _field(record, "install_dir"), _field(record, "name")
        if isinstance(install_dir, str) and install_dir:
            by_dir[install_dir] = record
        if isinstance(name, str) and name:
            by_name[name] = record
    return by_dir, by_name


class PackageOwners:
    """The user's library and store installation records, by the package each claims."""

    def __init__(self, personal: Iterable[Any] = (), store: Iterable[Any] = ()) -> None:
        self._personal = _index(personal)
        self._store = _index(store)

    @staticmethod
    def _claim(index: tuple[dict[str, Any], dict[str, Any]], name: str, install_dir: str) -> Any:
        by_dir, by_name = index
        # The install directory is the package's identity. Only a row from an
        # older scanner that reports no directory is matched by its name.
        return by_dir.get(install_dir) if install_dir else by_name.get(name)

    def owner(self, *, name: str, install_dir: str, source: str = "container") -> tuple[Owner, Any]:
        """("store", record), ("personal", record) or ("installed", None).

        Only a package the user installed (desktop source "container") can be
        theirs; a filesystem copy is not proof of authorship. A recorded store
        install is the strongest evidence for its directory: an author who
        lost a personal copy and then installed a store package under the
        same slug does not own the new files.
        """
        if source != "container":
            return "installed", None
        store = self._claim(self._store, name, install_dir)
        if store is not None:
            return "store", store
        personal = self._claim(self._personal, name, install_dir)
        return ("personal", personal) if personal is not None else ("installed", None)

    def personal(self, *, name: str, install_dir: str, source: str = "container") -> Any:
        """The library record that owns this package, or None."""
        kind, record = self.owner(name=name, install_dir=install_dir, source=source)
        return record if kind == "personal" else None
