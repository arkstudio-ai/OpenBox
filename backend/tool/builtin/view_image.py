"""view_image: let the model actually SEE an image from the sandbox.

The model runs in the backend; a screenshot or chart produced on the cloud
desktop is just a path to it. This tool pushes the file desktop → OSS with
`obx-file put` (no tunnel bytes), records it in file_assets, pins a file part
on the assistant message (the chat renders a preview card), and marks the
tool part so the next LLM call carries the image as real multimodal content
(see loop._to_llm_messages).
"""
import shlex

from pydantic import BaseModel, Field

from agent.run_fence import LeaseLostError
from agent.extensions import stops_tool_call
from agent.run_fence import RunRevoked
from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.permission_subjects import PermissionSubjects

_MAX_BYTES = 10 * 1024 * 1024
_IMAGE_MIMES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


class ViewImageArgs(BaseModel):
    file_path: str = Field(description="Absolute path to the image file in the workspace")
    transient: bool = Field(default=False,
        description="True for an ephemeral browser/desktop checkpoint. Keep false for reference images and deliverables.")


def _failure(code: str, title: str, output: str) -> ToolResult:
    return ToolResult(title=title, output=output,
                      metadata={"error": True, "failure_code": code, "observation_complete": False})


async def execute(args: ViewImageArgs, ctx: ToolContext) -> ToolResult:
    from core.oss import OssNotConfigured, get_oss
    from sandbox.assets import attach_sandbox_image

    try:
        path = ctx.resolve_file_path(args.file_path, allow_user_scope=True)
    except ValueError as exc:
        return _failure("image_path_invalid", "Invalid image path", str(exc))

    try:
        get_oss()
    except OssNotConfigured:
        return _failure("image_storage_unavailable", "view_image unavailable", "Image storage is not configured.")

    probe = await ctx.processes.execute(
        f"stat -c %s {shlex.quote(path)} && file --brief --mime-type {shlex.quote(path)}",
        timeout=15,
        workdir=ctx.workdir,
    )
    if probe.exit_code != 0:
        return _failure("image_unreadable", f"Cannot read {args.file_path}",
                        probe.stderr.strip() or "The image file could not be read.")
    lines = probe.stdout.strip().splitlines()
    if len(lines) != 2 or not lines[0].isascii() or not lines[0].isdigit():
        return _failure("image_probe_incomplete", "Incomplete file information",
                        "The desktop did not return both the image size and its media type.")
    size = int(lines[0])
    mime = lines[1].strip()
    if mime not in _IMAGE_MIMES:
        return _failure(
            "image_format_unsupported", f"Not a viewable image: {args.file_path}",
            f"Detected type {mime or 'unknown'}; supported: {', '.join(sorted(_IMAGE_MIMES))}",
        )
    if size > _MAX_BYTES:
        return _failure(
            "image_too_large", f"Image too large: {args.file_path}",
            f"{size} bytes (max {_MAX_BYTES})",
        )

    name = path.split("/")[-1]
    try:
        asset_id, verified = await attach_sandbox_image(
            ctx,
            path,
            mime,
            size,
            name=name,
            transient=args.transient,
            relation_kind="inspection_image",
            relation_role="evidence",
            relation_label=name,
        )
    except Exception as exc:
        if isinstance(exc, (RunRevoked, LeaseLostError)) or stops_tool_call(exc):
            raise
        # Transport exceptions may contain the signed upload URL.
        return _failure("image_attachment_failed", f"Upload failed: {args.file_path}",
                        "Could not confirm the image attachment. The image is unavailable for viewing.")

    return ToolResult(
        title=name,
        output=(
            f"Image attached for viewing: {args.file_path} ({mime}, {size} bytes; asset_id={asset_id}). "
            "It will be visible in your next turn. Use this asset_id for image_gen input_images."
        ),
        metadata={"asset_id": asset_id, "mime": mime, "path": path, "size": verified,
                  "transient": args.transient},
    )


VIEW_IMAGE_DESCRIPTION = """\
Look at an image file from the workspace (screenshot, rendered chart, photo, \
downloaded picture). The image is attached to the conversation so you can \
actually see its pixels in your next turn — reading image bytes with the read \
tool does NOT work. Use after taking a screenshot or generating an image to \
verify it. Supports png/jpeg/gif/webp up to 10 MB."""

view_image_tool = define_tool(
    "view_image",
    description=VIEW_IMAGE_DESCRIPTION,
    parameters=ViewImageArgs,
    execute=execute,
    # Its own permission name: an operator rule may name image paths; the read rules do not apply.
    permission_subjects=PermissionSubjects(targets=lambda args, workdir: [str(args.get("file_path") or "*")]),
    persisted_metadata=frozenset({"observation_complete", "asset_id"}),
)
