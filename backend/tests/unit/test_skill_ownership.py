"""One ownership rule for the personal provider and the Skill page (skill/ownership.py).

They used to disagree: the provider matched a library row by name first, the
page by directory first, and only the page knew about store installs, so one
package could be the user's for the agent and a store install on the page.
"""
from types import SimpleNamespace

from skill.ownership import PackageOwners


def test_the_install_directory_is_the_identity():
    owners = PackageOwners(personal=[{"name": "greeting", "install_dir": "greeting-v2"}])
    assert owners.owner(name="greeting", install_dir="greeting-v2")[0] == "personal"
    # Same name in another directory is somebody else's package.
    assert owners.owner(name="greeting", install_dir="greeting")[0] == "installed"
    # An older scanner that reports no directory is matched by name.
    assert owners.owner(name="greeting", install_dir="")[0] == "personal"


def test_a_store_install_beats_a_library_row_for_its_directory():
    library = SimpleNamespace(name="slug", install_dir="slug")
    store = SimpleNamespace(name="slug", install_dir="slug")
    owners = PackageOwners(personal=[library], store=[store])
    assert owners.owner(name="slug", install_dir="slug") == ("store", store)
    assert owners.personal(name="slug", install_dir="slug") is None


def test_only_a_user_install_can_be_owned():
    owners = PackageOwners(personal=[{"name": "dev-browser", "install_dir": "dev-browser"}])
    assert owners.owner(name="dev-browser", install_dir="dev-browser", source="builtin") == ("installed", None)
    assert owners.personal(name="dev-browser", install_dir="dev-browser", source="container") is not None
