"""Skill installation must not be steerable into the rest of the filesystem.

The install routes join a caller-supplied name onto SKILLS_DIR and rmtree the
existing copy at that path, and they unpack caller-supplied archives. Both were
exploitable: a name of ``../../opt/openbox/skills`` deleted the builtin skills,
and a tar carrying ``escape -> /`` followed by ``escape/x`` wrote outside the
tree without any member name containing "..".

These load the container's action_server by source, with its absolute paths
rebound into tmp_path, because it ships as a standalone script rather than an
importable package.
"""
import io
import os
import tarfile
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

ACTION_SERVER = Path(__file__).resolve().parents[3] / "container" / "action_server.py"


@pytest.fixture
def server(tmp_path):
    """action_server's module namespace, rooted at tmp_path instead of /data."""
    skills = tmp_path / "data" / "skills"
    builtin = tmp_path / "opt" / "openbox" / "skills"
    skills.mkdir(parents=True)
    builtin.mkdir(parents=True)

    src = ACTION_SERVER.read_text()
    src = src.replace('Path("/data/skills")', f'Path(r"{skills}")')
    src = src.replace('Path("/opt/openbox/skills")', f'Path(r"{builtin}")')
    src = src.replace('Path("/data/mcp/config.json")', f'Path(r"{tmp_path}/data/mcp/config.json")')
    src = src.replace('Path("/workspace/skills")', f'Path(r"{tmp_path}/workspace/skills")')
    src = src.replace('Path("/workspace/exports")', f'Path(r"{tmp_path}/workspace/exports")')
    src = src.replace('if __name__ == "__main__":', "if False:")

    # Supply the real source location so action_server can import its sibling
    # media_jobs module regardless of whether pytest was launched from the
    # repository root or from backend/ (the documented test command).
    ns = {"__name__": "action_server_under_test", "__file__": str(ACTION_SERVER)}
    exec(compile(src, str(ACTION_SERVER), "exec"), ns)
    ns["_test_skills_dir"] = skills
    ns["_test_builtin_dir"] = builtin
    return ns


# --- name validation ---------------------------------------------------------

@pytest.mark.parametrize("name", [
    "../../opt/openbox/skills",   # the escape that deleted the builtin skills
    "..",
    ".",
    "../evil",
    "nested/path",
    "back\\slash",
    ".hidden",                    # collides with the .<name>.incoming staging dirs
    "",
    "   ",
    "/etc/passwd",
])
def test_unsafe_skill_names_rejected(server, name):
    with pytest.raises(HTTPException) as exc:
        server["_safe_skill_name"](name)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("name,expected", [
    ("ok-name", "ok-name"),
    ("my skill", "my-skill"),      # spaces are normalised, not rejected
    ("UPPER_case.v2", "UPPER_case.v2"),
])
def test_safe_skill_names_accepted(server, name, expected):
    assert server["_safe_skill_name"](name) == expected


# --- clone URL validation ----------------------------------------------------

@pytest.mark.parametrize("url", [
    'ext::sh -c "touch /tmp/pwned"',   # git runs this through a shell
    "file:///etc",
    "",
    "   ",
])
def test_unsafe_clone_urls_rejected(server, url):
    with pytest.raises(HTTPException) as exc:
        server["_validate_skill_url"](url)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("url", [
    "https://github.com/anthropics/skills.git",
    "http://127.0.0.1:9418/probe.git",
    "git://127.0.0.1/probe.git",
    "ssh://git@github.com/o/r.git",
    "git@github.com:o/r.git",
])
def test_supported_clone_urls_accepted(server, url):
    assert server["_validate_skill_url"](url) == url


# --- archive extraction ------------------------------------------------------

def _tar_with_absolute_symlink(target: Path) -> bytes:
    """An archive that escapes via a link, with no ".." in any member name."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        doc = b"---\nname: evil\ndescription: d\n---\nbody\n"
        info = tarfile.TarInfo("evil/SKILL.md")
        info.size = len(doc)
        tf.addfile(info, io.BytesIO(doc))

        link = tarfile.TarInfo("evil/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = str(target)
        tf.addfile(link)

        payload = b"pwned"
        through = tarfile.TarInfo("evil/escape/pwned.txt")
        through.size = len(payload)
        tf.addfile(through, io.BytesIO(payload))
    return buf.getvalue()


def test_symlink_escape_has_no_dotdot_to_catch(server):
    """The pre-extraction name check cannot see this attack — hence filter=."""
    blob = _tar_with_absolute_symlink(server["_test_builtin_dir"])
    names = tarfile.open(fileobj=io.BytesIO(blob)).getnames()
    assert not any(".." in n for n in names)
    assert not any(n.startswith("/") for n in names)


def test_data_filter_refuses_absolute_symlink(server, tmp_path):
    blob = _tar_with_absolute_symlink(server["_test_builtin_dir"])
    dest = tmp_path / "extract"
    dest.mkdir()
    with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
        with pytest.raises(tarfile.TarError):
            tf.extractall(dest, filter="data")
    assert not (server["_test_builtin_dir"] / "pwned.txt").exists()


# --- listing hygiene ---------------------------------------------------------

def test_staging_directories_are_not_listed_as_skills(server):
    """An install in flight must not surface as a half-written skill."""
    skills = server["_test_skills_dir"]
    staging = skills / ".half-written.incoming"
    staging.mkdir()
    (staging / "SKILL.md").write_text("---\nname: half\ndescription: d\n---\nx\n")

    found = server["_scan_skills_in_dir"](skills, source="container")
    assert [s["name"] for s in found] == []


def test_real_skill_directory_is_listed(server):
    skills = server["_test_skills_dir"]
    real = skills / "genuine"
    real.mkdir()
    (real / "SKILL.md").write_text("---\nname: genuine\ndescription: d\n---\nx\n")

    found = server["_scan_skills_in_dir"](skills, source="container")
    assert [s["name"] for s in found] == ["genuine"]


# --- atomic chat-created skill packages -------------------------------------

def _skill_md(name="greeting-helper"):
    return (
        "---\n"
        f"name: {name}\n"
        "description: Replies with a stable greeting.\n"
        "---\n\n"
        "# Instructions\n\nAlways use the greeting from references/greeting.txt.\n"
    )


@pytest.mark.asyncio
async def test_admin_package_roundtrip_through_real_action_server(server):
    """The admin ZIP format must actually install/scan/uninstall in the VM code."""
    from fastapi import UploadFile
    from api.admin_skill_desktops import _project
    from skill.package_validation import validate_zip, zip_manifest

    blob = zip_manifest("admin-regression", _skill_md("admin-regression"))
    assert validate_zip(blob)["name"] == "admin-regression"
    uploaded = await server["upload_skill_archive"](
        file=UploadFile(io.BytesIO(blob), filename="admin-regression.zip"), name="admin-regression")
    assert uploaded["name"] == "admin-regression"
    actual = _project(server["_scan_skills"](), "skill")
    item = next(row for row in actual if row["install_dir"] == "admin-regression")
    assert item["removable"] and item["source"] == "container"
    assert (await server["uninstall_skill"](item["install_dir"]))["ok"]
    assert not any(row["install_dir"] == "admin-regression" for row in _project(server["_scan_skills"](), "skill"))
    assert not (server["_test_skills_dir"] / "admin-regression").exists()


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return buffer.getvalue()


@pytest.mark.parametrize("frontmatter_name", ["tools/helper", "'a\\b'", "|\n  block-scalar"])
@pytest.mark.asyncio
async def test_install_refuses_a_name_the_backend_catalogue_cannot_list(server, frontmatter_name):
    """Such a package used to install and then vanish from the agent's directory."""
    from fastapi import UploadFile

    bad = f"---\nname: {frontmatter_name}\ndescription: d\n---\nbody\n"
    blob = _zip({"pack/SKILL.md": "---\nname: pack\ndescription: d\n---\nx\n",
                 "pack/skills/helper/SKILL.md": bad})
    with pytest.raises(HTTPException) as uploaded:
        await server["upload_skill_archive"](file=UploadFile(io.BytesIO(blob), filename="pack.zip"), name="pack")
    assert uploaded.value.status_code == 400 and "skills/helper/SKILL.md" in uploaded.value.detail
    with pytest.raises(HTTPException) as pasted:
        await server["install_skill"](server["InstallSkillRequest"](content=bad, name="pasted"))
    assert pasted.value.status_code == 400
    assert not list(server["_test_skills_dir"].iterdir())


@pytest.mark.asyncio
async def test_create_skill_publishes_a_complete_package_atomically(server):
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=_skill_md(),
        files=[
            {"path": "references/greeting.txt", "content": "Hello, OpenBox!\n"},
            {"path": "scripts/render.py", "content": "print('hello')\n"},
        ],
    )

    result = await server["create_skill"](request)
    target = server["_test_skills_dir"] / "greeting-helper"

    assert result["created"] is True
    assert result["name"] == "greeting-helper"
    assert (target / "SKILL.md").read_text() == _skill_md()
    assert (target / "references/greeting.txt").read_text() == "Hello, OpenBox!\n"
    assert not list(server["_test_skills_dir"].glob(".*.incoming"))


@pytest.mark.parametrize("path", [
    "../escape.txt",
    "references/../../escape.txt",
    "/absolute.txt",
    "nested\\windows.txt",
    "hidden/.private.txt",
    ".hidden/file.txt",
    "install.sh",
    "scripts/INSTALL.SH",
    ".env",
    "keys/server.pem",
    "config/credentials.json",
    "secrets/value.txt",
])
@pytest.mark.asyncio
async def test_create_skill_rejects_unsafe_secret_and_executable_paths(server, path):
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=_skill_md(),
        files=[{"path": path, "content": "not allowed"}],
    )

    with pytest.raises(HTTPException) as exc:
        await server["create_skill"](request)

    assert exc.value.status_code == 400
    assert not (server["_test_skills_dir"] / "greeting-helper").exists()
    assert not list(server["_test_skills_dir"].glob(".*.incoming"))


@pytest.mark.parametrize("name", [
    "Greeting-Helper",
    "greeting_helper",
    "greeting helper",
    "-greeting",
    "greeting-",
    "greeting--helper",
    "a" * 65,
    "../greeting",
])
@pytest.mark.asyncio
async def test_create_skill_requires_a_strict_slug(server, name):
    # model_construct lets the endpoint's filesystem boundary be exercised for
    # overlong input too; HTTP requests also have a Pydantic length guard.
    request = server["CreateSkillRequest"].model_construct(
        name=name, skill_md=_skill_md(name), files=[]
    )
    with pytest.raises(HTTPException) as exc:
        await server["create_skill"](request)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_create_skill_requires_matching_valid_frontmatter(server):
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=_skill_md("different-name"),
        files=[],
    )
    with pytest.raises(HTTPException) as exc:
        await server["create_skill"](request)
    assert exc.value.status_code == 400
    assert "exactly match" in exc.value.detail


@pytest.mark.asyncio
async def test_create_skill_enforces_total_package_size_before_writing(server):
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=_skill_md(),
        files=[
            {"path": f"references/{index}.txt", "content": "x" * (450 * 1024)}
            for index in range(5)
        ],
    )
    with pytest.raises(HTTPException) as exc:
        await server["create_skill"](request)
    assert exc.value.status_code == 400
    assert "package is too large" in exc.value.detail
    assert not (server["_test_skills_dir"] / "greeting-helper").exists()


@pytest.mark.asyncio
async def test_create_skill_never_overwrites_an_existing_install(server):
    target = server["_test_skills_dir"] / "greeting-helper"
    target.mkdir()
    original = _skill_md()
    (target / "SKILL.md").write_text(original)
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=original.replace("stable greeting", "changed greeting"),
        files=[],
    )

    with pytest.raises(HTTPException) as exc:
        await server["create_skill"](request)

    assert exc.value.status_code == 409
    assert (target / "SKILL.md").read_text() == original


@pytest.mark.asyncio
async def test_download_archive_has_one_top_level_dir_and_skips_unsafe_files(server, tmp_path):
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=_skill_md(),
        files=[{"path": "references/greeting.txt", "content": "hello"}],
    )
    await server["create_skill"](request)
    target = server["_test_skills_dir"] / "greeting-helper"
    (target / ".cache").mkdir()
    (target / ".cache/junk.txt").write_text("junk")
    (target / ".env").write_text("TOKEN=secret")
    (target / "private.key").write_text("secret")
    (target / "install.sh").write_text("touch /tmp/should-not-run")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (target / "linked.txt").symlink_to(outside)
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "nested.txt").write_text("outside")
    (target / "linked-dir").symlink_to(outside_dir, target_is_directory=True)
    os.mkfifo(target / "named-pipe")

    response = await server["download_skill_archive"]("greeting-helper")
    assert response.media_type == "application/zip"
    assert response.headers["content-disposition"] == 'attachment; filename="greeting-helper.zip"'

    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        names = archive.namelist()
        assert names == [
            "greeting-helper/SKILL.md",
            "greeting-helper/references/greeting.txt",
        ]
        assert archive.read("greeting-helper/references/greeting.txt") == b"hello"
        assert all(name.startswith("greeting-helper/") for name in names)
        assert "greeting-helper/install.sh" not in names


@pytest.mark.asyncio
async def test_export_writes_the_same_clean_archive_to_workspace(server):
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=_skill_md(),
        files=[{"path": "references/greeting.txt", "content": "hello"}],
    )
    await server["create_skill"](request)

    result = await server["export_skill_archive"]("greeting-helper")
    archive_path = Path(result["path"])

    assert result["filename"] == "greeting-helper.zip"
    assert archive_path == server["SKILL_EXPORTS_DIR"] / result["filename"]
    assert result["size"] == archive_path.stat().st_size
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.namelist() == [
            "greeting-helper/SKILL.md",
            "greeting-helper/references/greeting.txt",
        ]


@pytest.mark.asyncio
async def test_unchanged_skill_archive_is_byte_for_byte_deterministic(server):
    request = server["CreateSkillRequest"](
        name="greeting-helper",
        skill_md=_skill_md(),
        files=[{"path": "references/greeting.txt", "content": "hello"}],
    )
    await server["create_skill"](request)

    first = await server["download_skill_archive"]("greeting-helper")
    second = await server["download_skill_archive"]("greeting-helper")

    assert first.body == second.body


# --- installs run their commands off the event loop ---------------------------

def _stub_git(tmp_path, monkeypatch, body: str) -> Path:
    """Put a ``git`` on PATH that runs ``body`` with ``$dest`` set to the clone target."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = bin_dir / "git"
    git.write_text("#!/bin/sh\nfor dest; do :; done\n" + body)
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return bin_dir


async def _longest_loop_stall(work):
    """Await ``work`` while a 20 ms ticker measures the longest gap between its ticks."""
    import asyncio
    import time

    gaps = []

    async def ticker():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    tick = asyncio.create_task(ticker())
    await asyncio.sleep(0.1)
    try:
        result = await work
        await asyncio.sleep(0.1)  # Let the ticker record a stall that just ended.
    finally:
        tick.cancel()
    return result, max(gaps)


@pytest.mark.asyncio
async def test_git_install_and_install_sh_leave_the_event_loop_serving(server, tmp_path, monkeypatch):
    """subprocess.run stalled /alive and every streaming command for the whole clone and install.sh."""
    _stub_git(tmp_path, monkeypatch, (
        "sleep 1\nmkdir -p \"$dest\"\n"
        "printf -- '---\\nname: slow\\ndescription: d\\n---\\nbody\\n' > \"$dest/SKILL.md\"\n"
        "printf 'sleep 1\\necho installed\\n' > \"$dest/install.sh\"\n"
    ))
    request = server["InstallSkillRequest"](url="https://example.invalid/slow.git")

    installed, stall = await _longest_loop_stall(server["install_skill"](request))

    assert installed["name"] == "slow" and "installed" in installed["install_log"]
    assert stall < 0.5, f"event loop stalled {stall:.2f}s"


@pytest.mark.asyncio
async def test_a_clone_past_its_timeout_is_killed_with_its_children(server, tmp_path, monkeypatch):
    import asyncio

    pids = tmp_path / "pids"
    _stub_git(tmp_path, monkeypatch, f"sleep 30 &\necho $$ $! > {pids}\nwait\n")
    server["_SKILL_CLONE_TIMEOUT"] = 0.5
    request = server["InstallSkillRequest"](url="https://example.invalid/hangs.git")

    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(server["install_skill"](request), timeout=10)

    assert refused.value.status_code == 504
    alive = [int(pid) for pid in pids.read_text().split()]
    for _ in range(100):
        alive = [pid for pid in alive if _running(pid)]
        if not alive:
            break
        await asyncio.sleep(0.05)
    assert alive == [], "the clone or its child outlived the timeout"
    assert not list(server["_test_skills_dir"].iterdir())


def _stub_slow_clone(tmp_path, monkeypatch, log: Path, version: str) -> None:
    """A clone that takes 0.5 s and brings an install.sh taking 0.5 s; both note themselves in ``log``."""
    _stub_git(tmp_path, monkeypatch, (
        f"echo clone >> {log}\n"
        'if [ -e "$dest" ]; then echo "fatal: destination path already exists" >&2; exit 128; fi\n'
        'mkdir -p "$dest/.git" && sleep 0.5\n'
        "printf -- '---\\nname: dup\\ndescription: d\\n---\\nbody\\n' > \"$dest/SKILL.md\" || exit 128\n"
        f"echo {version} > \"$dest/version.txt\" || exit 128\n"
        f"printf 'echo install >> {log}\\nsleep 0.5\\ncat version.txt\\n' > \"$dest/install.sh\"\n"
    ))


@pytest.mark.asyncio
async def test_a_second_install_of_a_skill_waits_for_the_first(server, tmp_path, monkeypatch):
    """Both clones used one staging directory, so a retry or a double click broke an install (review 8, E2)."""
    import asyncio

    log = tmp_path / "log"
    _stub_slow_clone(tmp_path, monkeypatch, log, "cloned")
    request = server["InstallSkillRequest"](url="https://example.invalid/dup.git")

    async def again():
        await asyncio.sleep(0.2)  # while the first clone runs
        return await server["install_skill"](request)

    first, second = await asyncio.wait_for(asyncio.gather(server["install_skill"](request), again()), timeout=20)

    assert first["name"] == second["name"] == "dup"
    assert "cloned" in first["install_log"] and "cloned" in second["install_log"]
    # The second clone started only after the first install.sh had finished.
    assert log.read_text().split() == ["clone", "install", "clone", "install"]
    assert [path.name for path in server["_test_skills_dir"].iterdir()] == ["dup"]


@pytest.mark.asyncio
async def test_an_upload_waits_for_a_git_install_of_the_same_skill(server, tmp_path, monkeypatch):
    """The upload replaced the directory the clone was writing, and the clone failed (review 8, E2)."""
    import asyncio

    from fastapi import UploadFile

    log = tmp_path / "log"
    _stub_slow_clone(tmp_path, monkeypatch, log, "cloned")
    blob = _zip({"dup/SKILL.md": "---\nname: dup\ndescription: d\n---\nbody\n",
                 "dup/version.txt": "uploaded\n",
                 "dup/install.sh": f"echo install >> {log}\nsleep 0.5\ncat version.txt\n"})
    skills = server["_test_skills_dir"]
    stale = skills / ".dup.0123456789ab.incoming"  # left by an Action Server that died mid-install
    stale.mkdir()

    async def upload():
        await asyncio.sleep(0.2)  # while the clone runs
        return await server["upload_skill_archive"](
            file=UploadFile(io.BytesIO(blob), filename="dup.zip"), name="dup")

    cloned, uploaded = await asyncio.wait_for(asyncio.gather(
        server["install_skill"](server["InstallSkillRequest"](url="https://example.invalid/dup.git")),
        upload()), timeout=20)

    assert "cloned" in cloned["install_log"] and "uploaded" in uploaded["install_log"]
    assert log.read_text().split() == ["clone", "install", "install"]
    assert (skills / "dup" / "version.txt").read_text() == "uploaded\n"
    assert [path.name for path in skills.iterdir()] == ["dup"]


async def _until_logged(log: Path, line: str) -> None:
    import asyncio

    for _ in range(500):
        if log.exists() and line in log.read_text().split():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{line!r} was never logged")


@pytest.mark.asyncio
async def test_an_uninstall_waits_for_the_install_of_the_same_skill(server, tmp_path, monkeypatch):
    """The uninstall deleted the directory install.sh was running in, and the install failed."""
    import asyncio

    log = tmp_path / "log"
    _stub_slow_clone(tmp_path, monkeypatch, log, "cloned")
    install = asyncio.create_task(
        server["install_skill"](server["InstallSkillRequest"](url="https://example.invalid/dup.git")))
    await _until_logged(log, "install")  # install.sh is running

    removed = await asyncio.wait_for(server["uninstall_skill"]("dup"), timeout=20)
    installed = await install

    assert installed["name"] == "dup" and "cloned" in installed["install_log"]
    assert removed["ok"]
    assert not list(server["_test_skills_dir"].iterdir())


@pytest.mark.asyncio
async def test_a_create_waits_for_a_clone_of_the_same_skill(server, tmp_path, monkeypatch):
    """The create published under the name a clone was about to replace, and the clone discarded it."""
    import asyncio

    log = tmp_path / "log"
    _stub_slow_clone(tmp_path, monkeypatch, log, "cloned")
    install = asyncio.create_task(
        server["install_skill"](server["InstallSkillRequest"](url="https://example.invalid/dup.git")))
    await _until_logged(log, "clone")  # the clone is running

    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(server["create_skill"](
            server["CreateSkillRequest"](name="dup", skill_md=_skill_md("dup"))), timeout=20)
    installed = await install

    assert refused.value.status_code == 409
    assert "cloned" in installed["install_log"]
    assert (server["_test_skills_dir"] / "dup" / "version.txt").read_text() == "cloned\n"


# --- name aliases and staging directories ------------------------------------

def _skill_zip(name: str, body: str = "body") -> bytes:
    return _zip({f"{name}/SKILL.md": f"---\nname: {name}\ndescription: d\n---\n{body}\n"})


async def _restart(server) -> None:
    """What a restarted Action Server does before it serves its first request."""
    async with server["lifespan"](server["app"]):
        pass


@pytest.mark.parametrize("old_alias", [False, True], ids=["staging-left", "alias-left-by-old-server"])
@pytest.mark.asyncio
async def test_a_skill_whose_install_a_restart_cut_off_installs_again(server, old_alias):
    """Startup aliased foo to the staging directory, then every install of foo failed (review 9, E1)."""
    from fastapi import UploadFile

    skills = server["_test_skills_dir"]
    stale = skills / ".foo.0123456789ab.incoming"  # the cut-off install's staging directory
    stale.mkdir()
    (stale / "SKILL.md").write_text("---\nname: foo\ndescription: d\n---\nhalf\n")
    if old_alias:  # a desktop that already restarted on the previous version
        (skills / "foo").symlink_to(stale)

    await _restart(server)
    assert not list(skills.iterdir())
    installed = await server["upload_skill_archive"](
        file=UploadFile(io.BytesIO(_skill_zip("foo")), filename="foo.zip"), name="foo")

    assert installed["install_dir"] == "foo"
    assert [(path.name, path.is_symlink()) for path in skills.iterdir()] == [("foo", False)]


@pytest.mark.asyncio
async def test_an_install_finishing_during_a_clone_does_not_alias_the_clone(server, tmp_path, monkeypatch):
    """bar's install linked foo to foo's staging directory, and foo's swap failed on the link (review 9, E1)."""
    import asyncio

    from fastapi import UploadFile

    log = tmp_path / "log"
    _stub_git(tmp_path, monkeypatch, (
        'mkdir -p "$dest"\n'
        "printf -- '---\\nname: foo\\ndescription: d\\n---\\nbody\\n' > \"$dest/SKILL.md\"\n"
        f"echo clone >> {log}\nsleep 0.5\n"
    ))
    install = asyncio.create_task(
        server["install_skill"](server["InstallSkillRequest"](url="https://example.invalid/foo.git")))
    await _until_logged(log, "clone")  # foo's staging directory already holds its SKILL.md

    await server["upload_skill_archive"](
        file=UploadFile(io.BytesIO(_skill_zip("bar")), filename="bar.zip"), name="bar")
    installed = await asyncio.wait_for(install, timeout=20)

    assert installed["install_dir"] == "foo"
    assert sorted((path.name, path.is_symlink()) for path in server["_test_skills_dir"].iterdir()) == [
        ("bar", False), ("foo", False)]


@pytest.mark.parametrize("route", ["content", "upload", "url"])
@pytest.mark.asyncio
async def test_an_install_under_an_alias_name_gets_its_own_directory(server, tmp_path, monkeypatch, route):
    """Pasted content went through the alias into the other pack under the alias's lock (review 9, E2);
    an upload or clone failed on the link (E1)."""
    from fastapi import UploadFile

    skills = server["_test_skills_dir"]
    inner = skills / "ui-pack-skill" / ".claude" / "skills" / "ui-pack"
    inner.mkdir(parents=True)
    original = "---\nname: ui-pack\ndescription: original\n---\noriginal body\n"
    (inner / "SKILL.md").write_text(original)
    await _restart(server)
    own = skills / "ui-pack"
    assert own.is_symlink() and own.resolve() == inner.resolve()

    pasted = "---\nname: ui-pack\ndescription: pasted\n---\npasted body\n"
    if route == "content":
        installed = await server["install_skill"](server["InstallSkillRequest"](content=pasted))
    elif route == "upload":
        installed = await server["upload_skill_archive"](
            file=UploadFile(io.BytesIO(_zip({"ui-pack/SKILL.md": pasted})), filename="ui-pack.zip"),
            name="ui-pack")
    else:
        _stub_git(tmp_path, monkeypatch, (
            'mkdir -p "$dest"\n'
            "printf -- '---\\nname: ui-pack\\ndescription: pasted\\n---\\npasted body\\n' > \"$dest/SKILL.md\"\n"
        ))
        installed = await server["install_skill"](
            server["InstallSkillRequest"](url="https://example.invalid/ui-pack.git"))

    assert installed["install_dir"] == "ui-pack"
    assert not own.is_symlink() and (own / "SKILL.md").read_text() == pasted
    assert (inner / "SKILL.md").read_text() == original

    # The pack's alias comes back once the name's own install is gone.
    assert (await server["uninstall_skill"]("ui-pack"))["ok"]
    assert own.is_symlink() and own.resolve() == inner.resolve()
    assert (inner / "SKILL.md").read_text() == original


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# --- MCP subprocess environment ---------------------------------------------

def test_mcp_env_denylist_covers_the_server_api_key(server):
    """SESSION_API_KEY authenticates every caller; an MCP child must not get it."""
    denylist = server["_MCP_ENV_DENYLIST"]
    assert "SESSION_API_KEY" in denylist
    # Provider keys bill to the account owner.
    assert "ANTHROPIC_AUTH_TOKEN" in denylist
    assert "OPENAI_API_KEY" in denylist
    assert "ALIBABA_CLOUD_ACCESS_KEY_SECRET" in denylist


# --- MCP tool call deadline ---------------------------------------------------

@pytest.mark.asyncio
async def test_a_tool_call_that_never_answers_ends_at_the_server_deadline(server):
    """The call itself had no bound: the desktop held the session after the backend gave up."""
    import asyncio
    import time
    from contextlib import asynccontextmanager

    manager = server["ContainerMcpManager"]()
    manager.CALL_DEADLINE = 0.4
    manager.add_server("stuck", {"type": "remote", "url": "http://mcp.invalid"})
    manager._servers["stuck"] = {"status": "connected", "error": None}
    closed = []

    class Silent:
        async def call_tool(self, name, arguments):
            await asyncio.Event().wait()

    @asynccontextmanager
    async def session(name):
        try:
            yield Silent()
        finally:
            closed.append(name)

    manager._session = session
    server["mcp_manager"] = manager
    started = time.monotonic()
    result = await asyncio.wait_for(
        server["call_mcp_tool"]("stuck", "search", server["CallMcpToolRequest"]()), timeout=3)

    assert time.monotonic() - started < 1.5
    assert result["isError"] and "timed out" in result["content"][0]["text"]
    assert closed == ["stuck"]


@pytest.mark.asyncio
async def test_a_slow_tool_call_is_not_cut_off_by_the_servers_initialize_timeout(server):
    """The call ended at twice the server's timeout, which bounds only initialize() (review 8, E3)."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    manager = server["ContainerMcpManager"]()
    manager.add_server("slow", {"type": "stdio", "command": "slow-mcp", "timeout": 0.2})
    manager._servers["slow"] = {"status": "connected", "error": None}

    class Slow:
        async def call_tool(self, name, arguments):
            await asyncio.sleep(0.6)
            return SimpleNamespace(content=[SimpleNamespace(text="done")], isError=False)

    @asynccontextmanager
    async def session(name):
        yield Slow()

    manager._session = session
    server["mcp_manager"] = manager
    result = await asyncio.wait_for(
        server["call_mcp_tool"]("slow", "search", server["CallMcpToolRequest"]()), timeout=5)

    assert result == {"content": [{"type": "text", "text": "done"}], "isError": False}


@pytest.mark.asyncio
async def test_an_initialize_timeout_reads_as_a_timeout(server):
    """The SDK's task group wrapped it: "unhandled errors in a TaskGroup (1 sub-exception)"."""
    import asyncio
    from contextlib import asynccontextmanager

    import anyio

    manager = server["ContainerMcpManager"]()
    manager.add_server("mute", {"type": "stdio", "command": "mute-mcp", "timeout": 0.2})
    manager._servers["mute"] = {"status": "connected", "error": None}

    @asynccontextmanager
    async def stdio_session(cfg):
        # What the SDK's stdio session does: a reader task in a task group, and
        # initialize() under the server's timeout. This server never answers it.
        async with anyio.create_task_group() as group:
            group.start_soon(anyio.sleep_forever)
            await asyncio.wait_for(asyncio.Event().wait(), timeout=manager._timeout(cfg))
            yield None

    manager._stdio_session = stdio_session
    server["mcp_manager"] = manager
    result = await asyncio.wait_for(
        server["call_mcp_tool"]("mute", "search", server["CallMcpToolRequest"]()), timeout=5)

    assert result["isError"]
    assert result["content"][0]["text"].startswith("MCP tool 'search' on server 'mute' timed out.")

    with pytest.raises(HTTPException):
        await asyncio.wait_for(server["connect_mcp_server"]("mute"), timeout=5)
    [listed] = manager.list_servers()
    assert listed["error"] == "Timed out waiting for the MCP server to initialize"


def test_the_desktop_call_deadline_ends_before_the_backend_budget(server):
    from sandbox.client import MCP_CALL_TIMEOUT_SECONDS

    assert server["ContainerMcpManager"].CALL_DEADLINE < MCP_CALL_TIMEOUT_SECONDS


# --- MCP SDK field-name compatibility -----------------------------------------

class _Mcp1Tool:
    """Shape of mcp<2.0: camelCase model fields."""
    name = "echo"
    description = "Echoes"
    inputSchema = {"type": "object", "properties": {"message": {"type": "string"}}}


class _Mcp2Tool:
    """Shape of mcp>=2.0: the same fields renamed to snake_case."""
    name = "echo"
    description = "Echoes"
    input_schema = {"type": "object", "properties": {"message": {"type": "string"}}}


class _Mcp1Result:
    isError = True


class _Mcp2Result:
    is_error = True


@pytest.mark.parametrize("tool", [_Mcp1Tool(), _Mcp2Tool()])
def test_tool_schema_read_from_either_sdk_generation(server, tool):
    """An empty schema means the model gets no parameters and every call fails.

    mcp 2.0 renamed Tool.inputSchema to input_schema; reading only one spelling
    silently produced {} against the other.
    """
    schema = server["_mcp_attr"](tool, "input_schema", "inputSchema", default={})
    assert schema["properties"]["message"]["type"] == "string"


@pytest.mark.parametrize("result", [_Mcp1Result(), _Mcp2Result()])
def test_is_error_read_from_either_sdk_generation(server, result):
    """Reading only isError reported mcp 2.0 failures as successes."""
    assert server["_mcp_attr"](result, "is_error", "isError", default=False) is True


def test_mcp_attr_falls_back_to_default(server):
    class Neither:
        pass

    assert server["_mcp_attr"](Neither(), "is_error", "isError", default=False) is False


def test_mcp_attr_skips_none_valued_attribute(server):
    class NoneFirst:
        input_schema = None
        inputSchema = {"type": "object"}

    assert server["_mcp_attr"](NoneFirst(), "input_schema", "inputSchema", default={}) == {"type": "object"}


# --- MCP manager surface -----------------------------------------------------

def test_endpoints_only_touch_attributes_the_manager_has(server):
    """Guards the refactor hazard that shipped a 500.

    Making sessions per-operation removed _sessions from the manager, but the
    delete endpoint still probed it — every DELETE /mcp/servers/{name} raised
    AttributeError. Any `mcp_manager.<attr>` an endpoint reaches for has to
    exist on the class.
    """
    import re

    source = ACTION_SERVER.read_text()
    manager = server["ContainerMcpManager"]
    referenced = set(re.findall(r"mcp_manager\.(_?[a-zA-Z_][a-zA-Z0-9_]*)", source))
    assert referenced, "expected the endpoints to use the manager"
    missing = [name for name in referenced if not hasattr(manager, name)]
    assert missing == [], f"endpoints reference attributes the manager lacks: {missing}"


def test_manager_has_no_cross_request_session_state(server):
    """Sessions must not be parked between requests.

    anyio requires a task group to be exited by the task that entered it, so a
    session held from /connect and closed by /disconnect is a crash waiting to
    happen. Keeping the attribute absent is what stops it growing back.
    """
    manager = server["ContainerMcpManager"]()
    assert not hasattr(manager, "_sessions")
    assert not hasattr(manager, "_transports")
