"""Plan mode: the switch text of the plan and build agents, and the plan card.

``PlanModePlugin`` registers one context source. Every turn the plan agent
runs carries the plan-mode reminder (the plan file's path and whether it
exists), and the first build turn after plan mode carries the switch back to
build. The text rides on the turn's newest user message as a contribution: the
same for every step of the turn, never in the system prompt, never saved as
history. After each plan step the provider's run refreshes the plan card
(``tool.builtin.plan.upsert_plan_part``) and tells clients the plan changed.

Which agent a turn runs is the kernel's (``agent.turn_state.resolve_agent_name``
reads the synthetic message ``plan_enter`` and the plan acceptance write) or,
for an assistant Task's applied plan review, the assistant's turn hook (``step.pre``).
The prompts were ported from opencode's experimental plan agent.
"""
from __future__ import annotations

from agent.extensions import CONTEXT_FAILURE_RAISE, FULL_HISTORY, context_isolated

#: Where a plan is written when the session names no plan file.
DEFAULT_PLAN_PATH = "/workspace/.openbox/plans/plan.md"

PLAN_MODE_OPENING = "<system-reminder>\nPlan mode is active. "


def build_plan_reminder(plan_path: str, plan_exists: bool) -> str:
    """The full 5-phase workflow reminder of a plan turn."""
    if plan_exists:
        plan_status = (
            f"A plan file already exists at {plan_path}. "
            "You can read it and make incremental edits using the edit tool."
        )
    else:
        plan_status = (
            f"No plan file exists yet. You should create your plan at "
            f"{plan_path} using the write tool."
        )

    return (
        f"{PLAN_MODE_OPENING}The user indicated that they do not want you to "
        "execute yet -- you MUST NOT make any edits (with the exception of the "
        "plan file mentioned below), run any non-readonly tools (including "
        "changing configs or making commits), or otherwise make any changes to "
        "the system. This supersedes any other instructions you have received.\n\n"
        "## Plan File Info:\n"
        f"{plan_status}\n"
        "You should build your plan incrementally by writing to or editing this "
        "file. NOTE that this is the only file you are allowed to edit - other "
        "than this you are only allowed to take READ-ONLY actions.\n\n"
        "## Plan Workflow\n\n"
        "### Phase 1: Initial Understanding\n"
        "Goal: Gain a comprehensive understanding of the user's request by "
        "reading through code and asking them questions. Critical: In this "
        "phase you should only use the explore subagent type.\n\n"
        "1. Focus on understanding the user's request and the code associated "
        "with their request\n\n"
        "2. **Launch up to 3 explore agents IN PARALLEL** (single message, "
        "multiple tool calls) to efficiently explore the codebase.\n"
        "   - Use 1 agent when the task is isolated to known files, the user "
        "provided specific file paths, or you're making a small targeted change.\n"
        "   - Use multiple agents when: the scope is uncertain, multiple areas "
        "of the codebase are involved, or you need to understand existing "
        "patterns before planning.\n"
        "   - Quality over quantity - 3 agents maximum, but you should try to "
        "use the minimum number of agents necessary (usually just 1)\n"
        "   - If using multiple agents: Provide each agent with a specific "
        "search focus or area to explore. Example: One agent searches for "
        "existing implementations, another explores related components, a "
        "third investigates testing patterns\n\n"
        "3. After exploring the code, use the question tool to clarify "
        "ambiguities in the user request up front.\n\n"
        "### Phase 2: Design\n"
        "Goal: Design an implementation approach.\n\n"
        "Launch general agent(s) to design the implementation based on the "
        "user's intent and your exploration results from Phase 1.\n\n"
        "You can launch up to 1 agent(s) in parallel.\n\n"
        "**Guidelines:**\n"
        "- **Default**: Launch at least 1 Plan agent for most tasks - it helps "
        "validate your understanding and consider alternatives\n"
        "- **Skip agents**: Only for truly trivial tasks (typo fixes, "
        "single-line changes, simple renames)\n\n"
        "Examples of when to use multiple agents:\n"
        "- The task touches multiple parts of the codebase\n"
        "- It's a large refactor or architectural change\n"
        "- There are many edge cases to consider\n"
        "- You'd benefit from exploring different approaches\n\n"
        "Example perspectives by task type:\n"
        "- New feature: simplicity vs performance vs maintainability\n"
        "- Bug fix: root cause vs workaround vs prevention\n"
        "- Refactoring: minimal change vs clean architecture\n\n"
        "In the agent prompt:\n"
        "- Provide comprehensive background context from Phase 1 exploration "
        "including filenames and code path traces\n"
        "- Describe requirements and constraints\n"
        "- Request a detailed implementation plan\n\n"
        "### Phase 3: Review\n"
        "Goal: Review the plan(s) from Phase 2 and ensure alignment with the "
        "user's intentions.\n"
        "1. Read the critical files identified by agents to deepen your "
        "understanding\n"
        "2. Ensure that the plans align with the user's original request\n"
        "3. Use question tool to clarify any remaining questions with the "
        "user\n\n"
        "### Phase 4: Final Plan\n"
        "Goal: Write your final plan to the plan file (the only file you can "
        "edit).\n"
        "- Include only your recommended approach, not all alternatives\n"
        "- Ensure that the plan file is concise enough to scan quickly, but "
        "detailed enough to execute effectively\n"
        "- Include the paths of critical files to be modified\n"
        "- Include a verification section describing how to test the changes "
        "end-to-end (run the code, use MCP tools, run tests)\n\n"
        "### Phase 5: Call plan_exit tool\n"
        "At the very end of your turn, once you have asked the user questions "
        "and are happy with your final plan file - you should always call "
        "plan_exit to indicate to the user that you are done planning.\n"
        "This is critical - your turn should only end with either asking the "
        "user a question or calling plan_exit. Do not stop unless it's for "
        "these 2 reasons.\n\n"
        "**Important:** Use question tool to clarify requirements/approach, "
        "use plan_exit to request plan approval. Do NOT use question tool to "
        'ask "Is this plan okay?" - that\'s what plan_exit does.\n\n'
        "NOTE: At any point in time through this workflow you should feel free "
        "to ask the user questions or clarifications. Don't make large "
        "assumptions about user intent. The goal is to present a well "
        "researched plan to the user, and tie any loose ends before "
        "implementation begins.\n"
        "</system-reminder>"
    )


# From opencode's build-switch.txt.
BUILD_SWITCH_PROMPT = (
    "<system-reminder>\n"
    "Your operational mode has changed from plan to build.\n"
    "You are no longer in read-only mode.\n"
    "You are permitted to make file changes, run shell commands, "
    "and utilize your arsenal of tools as needed.\n"
    "</system-reminder>"
)


def build_switch_reminder(plan_path: str) -> str:
    """The switch back to build, with the plan file to execute."""
    return (
        BUILD_SWITCH_PROMPT + "\n\n"
        f"A plan file exists at {plan_path}. "
        "You should execute on the plan defined within it"
    )


async def switch_text(agent_name, previous_agent, *, session, sandbox, user_id="default",
                      run_fence=None, step=0) -> str | None:
    """A plan turn's reminder, or the first build turn's switch back; None for any other turn.

    Prepares the plan file on the way (sandbox.plan_preparation): a plan turn
    makes the plan directory, the switch back only probes the file. A session
    cut off from the person's context (an assistant Task's execution) leaves
    plan mode through its parent's review, so it gets no switch text.
    """
    entering = agent_name == "plan"
    leaving = agent_name == "build" and previous_agent == "plan" and not context_isolated(session)
    if not (entering or leaving):
        return None
    from sandbox.plan_preparation import prepare_plan_file
    from session.session import plan_path_for

    path = await plan_path_for(session)
    if entering and not path:
        path = DEFAULT_PLAN_PATH
    exists = False
    if path and sandbox:
        exists = await prepare_plan_file(sandbox, path=path, session_id=session.id,
            user_id=user_id, create_directory=entering, step=step, run_fence=run_fence)
    if entering:
        return build_plan_reminder(path, plan_exists=exists)
    return build_switch_reminder(path) if exists else None


def _role(message) -> str:
    return message.role if isinstance(message.role, str) else message.role.value


def _agent_before(history, message_id: str) -> str | None:
    """The agent of the newest assistant message before ``message_id``; None when it is not in ``history``."""
    reached = False
    for message in reversed(history):
        if message.id == message_id:
            reached = True
        elif reached and _role(message) == "assistant":
            return getattr(message, "agent", None) or None
    return None


class SwitchText:
    """A turn's switch text as a step's contribution: fixed for the turn, nothing to re-authorize."""

    source = "plan_mode"
    replaces_user_context = False

    def __init__(self, fragment: str) -> None:
        self.fragment = fragment

    def carries_settings(self) -> bool:
        return False

    def read_scope(self):
        return FULL_HISTORY

    def render(self) -> None:
        pass

    def system(self, parts: list[str]) -> list[str]:
        return parts

    async def refresh(self) -> None:
        pass

    async def verify(self, *, model_id: str, step: int, rebuild) -> None:
        pass


class PlanModeRun:
    """One run's switch texts, by turn input and agent, and its plan card after each plan step."""

    def __init__(self) -> None:
        self._texts: dict[tuple[str, str], str | None] = {}

    def prefetch(self, turn) -> None:
        pass

    async def contribute(self, step) -> SwitchText | None:
        # Once per turn input and agent: every step of the turn sends the same
        # text, and an assistant Task's applied review may switch the agent
        # within one input.
        turn, ctx = step.turn, step.ctx
        key = (turn.user_message.id, ctx.agent_id)
        if key not in self._texts:
            self._texts[key] = await switch_text(
                ctx.agent_id, _agent_before(turn.history, turn.user_message.id), session=turn.session,
                sandbox=ctx.sandbox, user_id=turn.user_id, run_fence=ctx.run_fence, step=step.step)
        text = self._texts[key]
        return SwitchText(text) if text else None

    async def unavailable(self, step, error):
        return None

    async def step_finished(self, step, message_id: str) -> None:
        """After each plan step: tell clients the plan may have changed, then refresh its card."""
        ctx, turn = step.ctx, step.turn
        if ctx.agent_id != "plan":
            return
        from bus import bus
        from bus.events import SESSION_UPDATED
        from tool.builtin.plan import upsert_plan_part
        bus.publish(SESSION_UPDATED, {
            "userId": turn.user_id,
            "sessionId": turn.session_id,
            "generation": ctx.run_generation,
            "planUpdated": True,
        })
        await upsert_plan_part(turn.session_id, message_id, turn.session, user_id=turn.user_id,
                               run_fence=ctx.run_fence)

    def close(self) -> None:
        pass


class PlanModeContext:
    """The plan mode's context source. A plan file that cannot be prepared ends the turn."""

    name = "plan_mode"
    failure = CONTEXT_FAILURE_RAISE
    time_limit = None

    def open_run(self, session_id: str) -> PlanModeRun:
        return PlanModeRun()


class PlanModePlugin:
    name = "plan_mode"

    def register(self, registry) -> None:
        registry.add_context_source(PlanModeContext())
