"""Tools declare what their permission rules match (tool/framework/permission_subjects.py).

A tool without a declaration is matched as a whole, against the subject
``*``, which a per-path rule such as ``read **.env**`` never matches. A tool
whose parameters name a path therefore cannot be built without one.
"""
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
