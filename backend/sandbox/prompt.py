"""What the system prompt says about the workspace (``agent.extensions.PromptSection``).

The sandbox owns these facts: the provider the deployment runs on, the managed
cache's paths and the way a working agent treats the workspace. They render
first among the sections, right after the agent's prompt and the instruction
files, before the account identity (order 0), in this order. Each depends on
the deployment, the model and the agent only, so the system prompt stays
byte-identical across the steps and turns of a session.
"""
from __future__ import annotations

#: Before every other section; the account identity is 0.
ENVIRONMENT_ORDER = -300
LOCAL_FILES_ORDER = -200
WORKSPACE_ORDER = -100


def _platform() -> tuple[str, str, str]:
    """``(platform, access, package managers)`` of the configured sandbox provider."""
    from core.config import get_config
    try:
        provider = str(getattr(get_config(), "sandbox_provider", "docker") or "docker").lower()
    except Exception:
        provider = "docker"
    if provider == "wuying":
        return ("linux (Alibaba Cloud Wuying workstation)", "action-server managed workspace access",
                "pip and npm/npx; system packages depend on workspace policy")
    return ("linux (Docker sandbox)", "sandbox-scoped user access",
            "apt-get, pip, npm/npx (subject to sandbox policy)")


class SandboxEnvironment:
    """The model, the sandbox's platform and the working directory, with the kernel's calendar line."""

    name = "sandbox.environment"
    order = ENVIRONMENT_ORDER
    required = True

    async def render(self, request) -> str:
        platform, access, package_managers = _platform()
        return (
            f"You are powered by the model {request.model_id}.\n"
            f"<env>\n"
            f"  Platform: {platform}\n"
            f"  Shell: bash\n"
            f"  Access: {access}\n"
            f"  Package managers: {package_managers}\n"
            f"  Pre-installed: python3, pip, git, curl, wget, jq, build-essential\n"
            f"  Network: internet access available\n"
            f"  Working directory: {request.workdir}\n"
            f"  {request.calendar}\n"
            f"</env>"
        )


class ManagedCacheFiles:
    """Where attachments, temporary files and deliverables go when the managed cache is on."""

    name = "sandbox.local_files"
    order = LOCAL_FILES_ORDER
    required = True

    async def render(self, request) -> str | None:
        from sandbox.managed_cache import enabled
        if not enabled():
            return None
        return (
            "<local_files>\n"
            "OSS is the durable source for attachments and completed media. Download an asset only when needed; "
            "its stable path includes asset_id under /workspace/.openbox/cache/assets/. "
            "Use $TMPDIR for processing inputs, extracted frames and temporary downloads. "
            "Write final renders/deliverables into $OPENBOX_PENDING_ROOT, so a crash before share_file can recover them. "
            "Keep source code and configuration in the project. Upload completed deliverables with share_file "
            "before finishing the task; the platform protects uploads in /workspace/.openbox/pending/. "
            "Do not manually clear pending. Completed task cache may be reclaimed; rematerialize an asset by "
            "asset_id if its cached path is gone. A low-space refusal means defer large jobs until reclamation succeeds.\n"
            "</local_files>"
        )


class WorkspaceTasks:
    """How an agent working from the base prompt treats the workspace (not a Task preset's own prompt)."""

    name = "sandbox.workspace"
    order = WORKSPACE_ORDER
    required = True

    async def render(self, request) -> str | None:
        if not request.base_prompt:
            return None
        return (
            "<task_execution>\n"
            "Match the workflow to the user's deliverable. A workspace may contain ordinary documents, "
            "tables or media and is not necessarily a code repository. Repository exploration, git status/log, "
            "builds and code tests apply only when relevant to the requested software or version-control work. "
            "Do not add them to ordinary file creation. Automatic change snapshots are managed by the platform. "
            "Use known paths and prior tool receipts; search only for information actually missing. "
            "After writing an artifact, verify its required content or behavior once with the appropriate tool. "
            "When the result is verified, deliver it; repeat checks only after a change, failure or new uncertainty.\n"
            "</task_execution>"
        )


SECTIONS = (SandboxEnvironment(), ManagedCacheFiles(), WorkspaceTasks())
