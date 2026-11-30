"""Every interactive model receives the shipped shared deletion boundary."""
from pathlib import Path

import pytest

from agent.agent import AgentDef
from agent.loop import _build_system_prompt
from core.config import get_config

BACKEND = Path(__file__).resolve().parents[2]
#: Shipped in the image as /app/policies/deletion-boundary.md; a deployment lists it in ``instructions``.
POLICY = BACKEND / "policies" / "deletion-boundary.md"


def agents_md_section(heading: str) -> str:
    """The top-level section of backend/AGENTS.md that starts with ``# <heading>``, up to the next one."""
    lines = (BACKEND / "AGENTS.md").read_text().splitlines(keepends=True)
    start = next(index for index, line in enumerate(lines) if line.startswith(f"# {heading}"))
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith("# ")), len(lines))
    return "".join(lines[start:end]).rstrip("\n") + "\n"


def test_the_policy_file_is_the_agents_md_section():
    # Developers' coding agents read backend/AGENTS.md; the product's models read the policy file.
    assert POLICY.read_text() == agents_md_section("Deletion boundary")


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [
    "openai/gemini-3.8-flash", "openai/gpt-5.6-luna", "anthropic/claude",
    "openai/qwen3.8-max", "openai/trinity", "openai/gpt-4",
])
async def test_deletion_boundary_is_loaded_for_each_model(monkeypatch, model):
    monkeypatch.chdir(BACKEND)
    # Since ebe2278c the server checkout's own AGENTS.md is not discovered
    # implicitly; the deployment lists the policy file in ``instructions``.
    # Supply that here instead of depending on a private openbox.json.
    monkeypatch.setattr(get_config(), "instructions", [str(POLICY)])
    parts = await _build_system_prompt(AgentDef(name="build", description=""), model)
    assert any(POLICY.read_text() in part for part in parts)
    # Only the policy: AGENTS.md's developer rules stay out of the product's prompts.
    assert not any(agents_md_section("Kernel boundary") in part for part in parts)


@pytest.mark.asyncio
async def test_the_server_checkout_instructions_are_not_discovered_implicitly(monkeypatch):
    monkeypatch.chdir(BACKEND)
    monkeypatch.setattr(get_config(), "instructions", [])
    parts = await _build_system_prompt(AgentDef(name="build", description=""), "openai/gpt-5.6-luna")
    assert not any(POLICY.read_text() in part for part in parts)
