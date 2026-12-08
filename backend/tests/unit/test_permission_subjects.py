"""Tools declare what their permission rules match (tool/framework/permission_subjects.py).

A tool without a declaration is matched as a whole, against the subject
``*``, which a per-path rule such as ``read **.env**`` never matches. A tool
whose parameters name a path therefore cannot be built without one.
"""
import posixpath
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from tool.framework.permission_subjects import PermissionSubjects, file_path_subjects
from tool.framework.tool import DelegatedToolArguments, ToolResult, define_tool


async def _execute(args, ctx):
    return ToolResult(title="", output="")


class FilePathArgs(BaseModel):
    file_path: str


class PathArgs(BaseModel):
    path: str = "/workspace"


class QueryArgs(BaseModel):
    query: str


@pytest.mark.parametrize("parameters", [FilePathArgs, PathArgs])
def test_a_tool_naming_a_path_without_permission_subjects_is_refused(parameters):
    with pytest.raises(ValueError, match="declares no permission_subjects"):
        define_tool("export_file", description="Export a file.", parameters=parameters, execute=_execute)


def test_a_tool_naming_a_path_registers_with_its_subjects():
    tool = define_tool("export_file", description="Export a file.", parameters=FilePathArgs, execute=_execute,
                       permission_subjects=file_path_subjects(permission="read"))
    assert tool.permission_subjects.targets({"file_path": "/workspace/.env"}, "/workspace") == ["/workspace/.env"]


def test_a_tool_without_paths_needs_no_declaration():
    tool = define_tool("lookup", description="Look something up.", parameters=QueryArgs, execute=_execute)
    assert tool.permission_subjects is None


def test_delegated_arguments_are_authorized_as_their_target_not_as_paths():
    class Delegated(DelegatedToolArguments):
        path: str

        def permission_target(self):
            return "remote_tool", {"path": self.path}

    define_tool("remote", description="Call a remote tool.", parameters=Delegated, execute=_execute)


def test_the_selector_is_checked_under_the_tool_before_its_targets():
    subjects = PermissionSubjects(targets=lambda args, workdir: ["/w/**"], permission="read", selector="pattern")
    assert subjects.checks("grep", {"pattern": "TODO"}, ["/w/**"]) == [("grep", ["TODO"]), ("read", ["/w/**"])]


class _Files:
    """An execution space where /workspace/proj/sym links to /workspace/real."""

    async def resolve_paths(self, targets):
        resolved = []
        for target in targets:
            canonical = posixpath.normpath(target.path)
            if canonical.startswith("/workspace/proj/sym"):
                canonical = "/workspace/real" + canonical[len("/workspace/proj/sym"):]
            relative = canonical[len("/workspace/"):] if canonical.startswith("/workspace/") else None
            resolved.append(SimpleNamespace(canonical_path=canonical, workspace_relative=relative))
        return resolved


_PATCH = ("*** Begin Patch\n*** Add File: new.txt\n+hello\n*** Delete File: old.txt\n"
          "*** Update File: /workspace/proj/src/m.py\n@@\n-a\n+b\n*** End Patch")

# Captured from the id-branching code (agent/hooks.py _extract_patterns and
# _canonical_permission_patterns) before it was deleted: each call's checks,
# then the checks once its paths are resolved (None: the same). Only
# view_image and share_file changed on purpose: their rules used to see "*".
GOLDEN = [
    ("bash", {"command": "cat .env"}, [("bash", ["cat .env"])], None),
    ("bash", {}, [("bash", [""])], None),
    ("read", {"file_path": "src/a.py"}, [("read", ["src/a.py"])],
     [("read", ["src/a.py", "/workspace/proj/src/a.py", "proj/src/a.py"])]),
    ("read", {"file_path": "/workspace/proj/.env"}, [("read", ["/workspace/proj/.env"])],
     [("read", ["/workspace/proj/.env", "proj/.env", ".env"])]),
    ("read", {"file_path": "../.ssh/id_rsa"}, [("read", ["../.ssh/id_rsa"])],
     [("read", ["../.ssh/id_rsa", "/workspace/.ssh/id_rsa", ".ssh/id_rsa"])]),
    ("read", {"file_path": "/tmp/x.txt"}, [("read", ["/tmp/x.txt"])], None),
    ("read", {"file_path": "SECRET/Credentials.TXT"}, [("read", ["SECRET/Credentials.TXT", "secret/credentials.txt"])],
     [("read", ["SECRET/Credentials.TXT", "secret/credentials.txt", "/workspace/proj/SECRET/Credentials.TXT",
                "/workspace/proj/secret/credentials.txt", "proj/SECRET/Credentials.TXT",
                "proj/secret/credentials.txt"])]),
    ("read", {"file_path": "/workspace/proj"}, [("read", ["/workspace/proj"])],
     [("read", ["/workspace/proj", "proj", "."])]),
    ("read", {"file_path": "sym/key.pem"}, [("read", ["sym/key.pem"])],
     [("read", ["sym/key.pem", "/workspace/real/key.pem", "real/key.pem"])]),
    ("write", {"file_path": "out/new.txt"}, [("edit", ["out/new.txt"])],
     [("edit", ["out/new.txt", "/workspace/proj/out/new.txt", "proj/out/new.txt"])]),
    ("write", {"file_path": "/workspace/proj/.Env.local"},
     [("edit", ["/workspace/proj/.Env.local", "/workspace/proj/.env.local"])],
     [("edit", ["/workspace/proj/.Env.local", "/workspace/proj/.env.local", "proj/.Env.local", "proj/.env.local",
                ".Env.local", ".env.local"])]),
    ("edit", {"file_path": "a.py"}, [("edit", ["a.py"])], [("edit", ["a.py", "/workspace/proj/a.py", "proj/a.py"])]),
    ("multiedit", {"file_path": "/workspace/proj/b.py"}, [("edit", ["/workspace/proj/b.py"])],
     [("edit", ["/workspace/proj/b.py", "proj/b.py", "b.py"])]),
    ("apply_patch", {"patch": _PATCH}, [("edit", ["new.txt", "old.txt", "/workspace/proj/src/m.py"])],
     [("edit", ["new.txt", "old.txt", "/workspace/proj/src/m.py", "/workspace/proj/new.txt", "proj/new.txt",
                "/workspace/proj/old.txt", "proj/old.txt", "proj/src/m.py", "src/m.py"])]),
    ("glob", {"pattern": "**/*.py"}, [("glob", ["**/*.py"]), ("read", ["/workspace/proj/**/*.py"])],
     [("glob", ["**/*.py"]), ("read", ["/workspace/proj/**/*.py", "/workspace/**/*.py"])]),
    ("glob", {"pattern": "/abs/*.md", "path": "/workspace/other"},
     [("glob", ["/abs/*.md"]), ("read", ["/workspace/other/abs/*.md"])],
     [("glob", ["/abs/*.md"]), ("read", ["/workspace/other/abs/*.md", "other/abs/*.md"])]),
    ("glob", {"pattern": "*.env", "path": "/"}, [("glob", ["*.env"]), ("read", ["//*.env"])],
     [("glob", ["*.env"]), ("read", ["//*.env", "/*.env"])]),
    ("glob", {"pattern": "x", "path": "/workspace"}, [("glob", ["x"]), ("read", ["/workspace/proj/x"])],
     [("glob", ["x"]), ("read", ["/workspace/proj/x", "/workspace/x"])]),
    ("glob", {"pattern": "y", "path": "sub/dir/"}, [("glob", ["y"]), ("read", ["sub/dir/y"])],
     [("glob", ["y"]), ("read", ["sub/dir/y", "/workspace/proj/sub/dir/y", "proj/sub/dir/y"])]),
    ("glob", {"pattern": "*", "path": "sym"}, [("glob", ["*"]), ("read", ["sym/*"])],
     [("glob", ["*"]), ("read", ["sym/*", "/workspace/real/*", "real/*"])]),
    ("grep", {"pattern": "TODO", "path": "src", "type": ".py"},
     [("grep", ["TODO"]), ("read", ["src", "src/**", "src/**/*.py"])],
     [("grep", ["TODO"]), ("read", ["src", "src/**", "src/**/*.py", "/workspace/proj/src", "/workspace/proj/src/**",
                                    "/workspace/proj/src/**/*.py", "proj/src", "proj/src/**", "proj/src/**/*.py"])]),
    ("grep", {"pattern": "key"}, [("grep", ["key"]), ("read", ["/workspace/proj", "/workspace/proj/**"])],
     [("grep", ["key"]), ("read", ["/workspace/proj", "/workspace/proj/**", "/workspace", "/workspace/**"])]),
    ("grep", {"pattern": "a", "path": "/"}, [("grep", ["a"]), ("read", ["/", "/**"])], None),
    ("grep", {"pattern": "b", "path": "/workspace/proj/.ssh"},
     [("grep", ["b"]), ("read", ["/workspace/proj/.ssh", "/workspace/proj/.ssh/**"])],
     [("grep", ["b"]), ("read", ["/workspace/proj/.ssh", "/workspace/proj/.ssh/**", "proj/.ssh", "proj/.ssh/**",
                                 ".ssh", ".ssh/**"])]),
    ("skill", {"name": "Dev-Browser"}, [("skill", ["Dev-Browser"])], None),
    ("skill", {"skill": "pdf"}, [("skill", ["pdf"])], None),
    ("skill", {"name": "a", "skill": "b"}, [("skill", [""])], None),
    ("mcp_read_resource", {"server": "github", "uri": "repo://x/y"},
     [("mcp_read_resource", ["mcp-resource:v1:pm5wqhkk3ie3blcymbdnzswz57tan4s3yhqimmoh4uncnnfee4ba"])], None),
    ("web_fetch", {"url": "https://example.com/a"}, [("web_fetch", ["https://example.com/a"])], None),
    ("web_fetch", {}, [("web_fetch", [""])], None),
    ("view_image", {"file_path": "/workspace/proj/a.png"}, [("view_image", ["/workspace/proj/a.png"])], None),
    ("share_file", {"file_path": "report.pdf"}, [("share_file", ["report.pdf"])], None),
    ("share_file", {"asset_id": "asset_1"}, [("share_file", ["*"])], None),
    ("todo_write", {"todos": []}, [("todo_write", ["*"])], None),
]


@pytest.mark.parametrize("tool_id, args, checks, resolved", GOLDEN,
                         ids=[f"{tool_id}-{index}" for index, (tool_id, *_rest) in enumerate(GOLDEN)])
async def test_each_tool_family_keeps_the_permission_subjects_it_had(tool_id, args, checks, resolved):
    from agent.hooks import ToolHooks
    from tool.framework.tool import ToolContext

    policy = ToolHooks(session_id="s", user_id="u", workdir="/workspace/proj")
    space = ToolContext(session_id="s", user_id="u", workdir="/workspace/proj", sandbox=_Files())
    assert await policy.permission_checks(tool_id, args) == checks
    assert await policy.permission_checks(tool_id, args, ctx=space) == (resolved or checks)


def test_a_whole_tool_rule_names_the_permission_its_calls_are_checked_under():
    from agent.tools.resolution import strip_denied
    from permission.permission import Rule
    from tool.builtin.edit import edit_tool
    from tool.builtin.grep import grep_tool
    from tool.builtin.read import read_tool

    tools = {tool.id: tool for tool in (edit_tool, grep_tool, read_tool)}
    agent = SimpleNamespace(permission=[{"permission": "edit", "pattern": "*", "action": "deny"},
                                        {"permission": "grep", "pattern": "*", "action": "deny"}])
    assert set(strip_denied(tools, [], agent)) == {"read"}
