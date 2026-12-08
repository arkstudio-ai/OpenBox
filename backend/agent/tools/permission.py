"""Permission decision for one tool call: rules, guards, doom loop, approval.

Every direct and nested tool call passes ``ToolPermissionPolicy.authorize_tool``
before its body may run. The order is the security boundary and stays as it
was in ``ToolHooks``: a product admission check (``_admit_call``), the tool
packs' own checks, then each permission plane and target against the
deployment guard (never loosened), the trusted rules and the inherited
authority planes, the doom-loop block, and last the interactive approval.

Which targets a call names is declared by the called tool
(``ToolInfo.permission_subjects``, tool/framework/permission_subjects.py); how
its paths resolve is the execution space's. ``ToolHooks`` (agent/hooks.py)
supplies the product admission check, so this module imports nothing above the
kernel.
Moved out of ``agent/hooks.py`` and ``agent/loop.py`` (the default rule sets)
unchanged otherwise; see 4bb0d546:docs/kernel-refactor/core-split.md.
"""
import json

from agent.doom_loop import DOOM_LOOP_THRESHOLD, is_repeatable_poll
from core.log import create_logger
from permission import permission as perm_mod
from tool.framework.tool import ToolContext, ToolInfo, ToolResult

# The moved code keeps the logger it had in agent/hooks.py.
log = create_logger("agent.hooks")


class ToolPermissionPolicy:
    """The permission state of one step and the decision for each tool call."""

    def __init__(
        self,
        session_id: str,
        user_id: str = "default",
        config_rules: list | None = None,
        agent_rules: list | None = None,
        guard_rules: list | None = None,
        authority_rule_planes: list | tuple = (),
        authority_guard_planes: list | tuple = (),
        workdir: str = "/workspace",
        inherited_tool_ids: frozenset[str] | None = None,
    ):
        self.session_id = session_id
        self.user_id = user_id
        self.permission_planes = perm_mod.PermissionPlanes(
            [*(config_rules or []), *self._parse_agent_rules(agent_rules or [])],
            guard_rules or [],
            tuple(self._parse_rule_planes(authority_rule_planes)),
            tuple(self._parse_rule_planes(authority_guard_planes)),
        )
        self.inherited_tool_ids = inherited_tool_ids
        self.workdir = workdir or "/workspace"
        self.call_history: list[tuple[str, str]] = []  # (tool_name, args_json)

    @staticmethod
    def _parse_agent_rules(raw_rules: list[dict]) -> list:
        """Convert agent permission dicts to Rule objects."""
        from permission.permission import Rule
        rules = []
        for r in raw_rules:
            if isinstance(r, dict):
                rules.append(Rule(
                    permission=r.get("permission", "*"),
                    pattern=r.get("pattern", "*"),
                    action=r.get("action", "ask"),
                ))
        return rules

    @staticmethod
    def _parse_rule_planes(raw_planes) -> list[list]:
        """Copy already-validated durable planes into call-local rulesets."""
        from permission.permission import Rule

        planes: list[list[Rule]] = []
        for raw_plane in raw_planes or ():
            plane: list[Rule] = []
            for raw in raw_plane:
                if isinstance(raw, Rule):
                    plane.append(Rule.model_validate(raw.model_dump()))
                elif isinstance(raw, dict):
                    plane.append(Rule.model_validate(raw))
                else:
                    raise ValueError("invalid inherited authority rule")
            if not plane:
                raise ValueError("inherited authority plane cannot be empty")
            planes.append(plane)
        return planes

    async def _admit_call(
        self,
        tool_id: str,
        args: dict,
        ctx: ToolContext | None,
        *, input_reference: bool = False,
    ) -> ToolResult | None:
        """A product's refusal before any permission rule; none by default."""
        return None

    async def authorize_tool(
        self,
        tool_id: str,
        args: dict,
        *,
        ctx: ToolContext | None = None,
        check_only: bool = False,
        input_reference: bool = False,
        aliases: tuple[tuple[str, bool], ...] = (),
        tool: ToolInfo | None = None,
        nested: bool = False,
    ) -> ToolResult | None:
        """Apply doom-loop and permission policy to direct and nested calls.

        ``aliases`` are other names a rule may use for ``tool_id`` (an MCP
        tool's legacy name, ``DelegatedToolArguments.permission_aliases``).
        ``tool`` is the called definition, whose declared subjects the rules
        match; without it the step's or the registered one is used
        (``declared_tool``). ``nested`` marks a call made inside a running
        call's body: its approval card binds no part and only lives with the run.
        """
        if input_reference:
            if not check_only:
                raise ValueError("Input references can only check read access")
            if self.inherited_tool_ids is not None and tool_id not in self.inherited_tool_ids:
                return ToolResult(title="Permission denied", output="Outside inherited authority.", metadata={"blocked": True})
        refusal = await self._admit_call(tool_id, args, ctx, input_reference=input_reference)
        if refusal is not None:
            return refusal
        # Registered tool packs check their own capabilities first (agent/extensions.py).
        from agent.extensions import check_before_call
        refusal = await check_before_call(tool_id, args, ctx)
        if refusal is not None:
            return refusal
        try:
            checks = await self.permission_checks(tool_id, args, ctx=ctx, tool=tool)
        except ValueError as exc:
            return ToolResult(
                title="Invalid tool input",
                output=f"The {tool_id} call was blocked because its targets could not be validated: {exc}",
                metadata={"blocked": True, "invalid_input": True},
            )
        except CanonicalResolutionError as exc:
            log.warning(
                "Canonical permission target resolution failed tool=%s error_type=%s",
                tool_id,
                type(exc.__cause__).__name__,
            )
            return ToolResult(
                title="Permission validation unavailable",
                output=(
                    f"The {tool_id} call was blocked because its canonical "
                    "filesystem targets could not be resolved safely."
                ),
                metadata={
                    "blocked": True,
                    "canonical_validation": True,
                },
            )

        planes = self.permission_planes
        if aliases:
            planes = perm_mod.PermissionPlanes(
                aliased_rules(planes.trusted, tool_id, aliases), aliased_rules(planes.guards, tool_id, aliases),
                tuple(aliased_rules(plane, tool_id, aliases) for plane in planes.inherited),
                tuple(aliased_rules(plane, tool_id, aliases) for plane in planes.inherited_guards))

        # Deployment policy is a non-bypassable guard. Agent rules and
        # persisted user approvals are deliberately evaluated later and cannot
        # loosen an effective configured deny. Preflight every permission plane
        # and every target before publishing any prompt, so a later denied file
        # cannot be hidden behind an earlier ask in a multi-file operation.
        for permission_name, patterns in checks:
            for pattern in patterns:
                decision = planes.decision(permission_name, pattern)
                if decision in {"guard_deny", "deny"}:
                    reason = "by platform policy" if decision == "guard_deny" else "in the current agent mode"
                    return ToolResult(title="Permission denied",
                        output=f"Permission denied for tool '{tool_id}'. This tool is restricted {reason}.",
                        metadata={"blocked": True})

        # Doom loop detection (check BEFORE normal permission). The repeat is
        # the model's own mistake (2026-10-31: share_file called three times
        # with a path truncated by an ellipsis), so asking the person to
        # "allow" it only shows them tool names they cannot act on, and the
        # 5-minute card then expires under them. Block it and tell the model
        # what to change instead.
        if not check_only and self._check_doom_loop(tool_id, args):
            log.warning("Doom loop blocked: %s repeated %d times with identical arguments",
                        tool_id, DOOM_LOOP_THRESHOLD)
            return ToolResult(
                title="Doom loop detected",
                output=(
                    f"The same tool call ({tool_id}) was repeated {DOOM_LOOP_THRESHOLD} times "
                    "with identical arguments and was blocked without asking the user. Do not "
                    "repeat it again. Re-read the previous error, correct the arguments (for "
                    "example a complete path instead of one shortened with '...'), or stop and "
                    "explain the problem to the user in plain words without tool names."
                ),
                metadata={"blocked": True, "doom_loop": True},
            )

        # Evaluate the ordered trusted rules (defaults/config first, then the
        # current Agent's refinements). Read-like search tools retain their own
        # policy and additionally pass the read policy; neither plane can loosen
        # the other. An "always" reply remains only a user preference for asks,
        # remembered for the session's project (``ctx.project_id``) and the
        # kind of execution space the call runs in.
        from agent.execution_space import execution_space_kind
        project_id = (ctx.project_id if ctx is not None else "") or None
        space_kind = execution_space_kind(ctx)

        try:
            # Every plane is decided before anyone is asked: a later deny is
            # never hidden behind an earlier ask, and the planes that ask share
            # one card (question.approvals).
            asks = []
            for permission_name, patterns in checks:
                try:
                    await perm_mod.ask(
                        session_id=self.session_id,
                        permission=permission_name,
                        patterns=patterns,
                        input_data=args,
                        config_rules=planes.trusted,
                        guard_rules=planes.guards,
                        authority_rulesets=planes.inherited,
                        authority_guard_rulesets=planes.inherited_guards,
                        user_id=self.user_id,
                        project_id=project_id,
                        execution_space_kind=space_kind,
                        allow_prompt=False,
                    )
                except perm_mod.PermissionApprovalRequiredError:
                    asks.append({"permission": permission_name, "patterns": list(patterns),
                                 "always": self._always_patterns(patterns)})
            if asks:
                if check_only:
                    raise perm_mod.PermissionApprovalRequiredError(tool_id)
                from question import approvals
                await approvals.authorize(ctx, session_id=self.session_id, user_id=self.user_id, tool=tool_id,
                                          args=args, checks=asks, project_id=project_id,
                                          execution_space_kind=space_kind, nested=nested)
        except perm_mod.PermissionApprovalRequiredError:
            return ToolResult(title="Permission required",
                output=f"Approval is required before running {tool_id}.",
                metadata={"blocked": True, "approval_required": True})
        except perm_mod.PermissionUnavailableError:
            return ToolResult(title="Permission unavailable",
                output="The original permission request is no longer valid. No approval was applied; request fresh confirmation.",
                metadata={"blocked": True, "permission_expired": True})
        except perm_mod.PermissionDeniedError:
            return ToolResult(
                title="Permission denied",
                output=f"Permission denied for tool '{tool_id}'. This tool is restricted in the current agent mode.",
                metadata={"blocked": True},
            )
        except perm_mod.PermissionCorrectedError as e:
            return ToolResult(
                title="Permission rejected with feedback",
                output=f"The user rejected with feedback: {e.feedback}",
                metadata={"blocked": True},
            )
        except perm_mod.PermissionRejectedError:
            return ToolResult(
                title="Permission rejected",
                output="The user rejected permission to use this tool.",
                metadata={"blocked": True},
            )

        # Record call for doom loop detection
        if not check_only:
            self.call_history.append((tool_id, json.dumps(args, sort_keys=True)))
        return None

    async def permission_checks(
        self,
        tool_id: str,
        args: dict,
        *,
        ctx: ToolContext | None = None,
        tool: ToolInfo | None = None,
    ) -> list[tuple[str, list[str]]]:
        """Every permission plane that must approve this call, with the subjects its rules match.

        A tool that declares no subjects is matched as a whole ("*"). When
        the call has an execution space, the paths the tool declares are
        resolved there and their canonical forms join the subjects. This is
        an execution-plane snapshot, not a path lock: the Action Server still
        owns confinement at execution time, while this preflight makes a
        pre-existing symlink unable to hide a target from permission rules.
        Raises ValueError for targets that cannot be named, and
        ``CanonicalResolutionError`` when the space cannot resolve them.
        """
        subjects = getattr(tool if tool is not None else declared_tool(tool_id, ctx), "permission_subjects", None)
        if subjects is None:
            return [(tool_id, ["*"])]
        targets = list(subjects.targets(args, self.workdir))
        if subjects.paths is not None and ctx is not None and (ctx.sandbox is not None or ctx.files is not None):
            from agent.execution_space import resolve_permission_paths
            try:
                resolved = await resolve_permission_paths(ctx, tool_id, args, subjects.paths(args, ctx))
            except ValueError:
                raise
            except Exception as exc:
                raise CanonicalResolutionError() from exc
            targets += subjects.resolved([self._path_forms(item) for item in resolved], args)
        return subjects.checks(tool_id, args, self._with_sensitive_casefold(targets))

    def _path_forms(self, resolved) -> list[str]:
        """A resolved path's canonical absolute, workspace-relative and workdir-relative forms."""
        canonical = str(getattr(resolved, "canonical_path", "") or "")
        workspace_relative = getattr(resolved, "workspace_relative", None)
        variants = [canonical]
        if isinstance(workspace_relative, str) and workspace_relative:
            variants.append(workspace_relative)

        workdir = str(self.workdir or "/workspace").rstrip("/") or "/"
        if canonical == workdir:
            variants.append(".")
        elif canonical.startswith(f"{workdir.rstrip('/')}/"):
            variants.append(canonical[len(workdir.rstrip("/")) + 1:])

        return list(dict.fromkeys(value for value in variants if value))

    @staticmethod
    def _always_patterns(patterns: list[str]) -> list[str]:
        """What an "always" reply remembers: the whole tool, or a secret path exactly.

        Always on one ``.env`` read must not answer a later ``.ssh`` or
        credentials ask, so a call that names a secret is remembered by its
        exact targets. A target containing ``*`` would match other targets as
        a rule pattern, so it is not remembered at all.
        """
        from tool.framework.sensitive_paths import casefold_sensitive_subject

        if not any(casefold_sensitive_subject(pattern) is not None for pattern in patterns):
            return ["*"]
        return [pattern for pattern in patterns if "*" not in pattern]

    @staticmethod
    def _with_sensitive_casefold(patterns: list[str]) -> list[str]:
        """Retain exact subjects and add a canonical secret-policy projection."""
        from tool.framework.sensitive_paths import casefold_sensitive_subject

        expanded: list[str] = []
        for raw in patterns:
            subject = str(raw or "")
            if subject not in expanded:
                expanded.append(subject)
            canonical = casefold_sensitive_subject(subject)
            if canonical is not None and canonical not in expanded:
                expanded.append(canonical)
        return expanded

    def _check_doom_loop(self, tool_id: str, args: dict) -> bool:
        """Check if we're in a doom loop (same call repeated N times)."""
        if is_repeatable_poll(tool_id, args):
            return False
        if len(self.call_history) < DOOM_LOOP_THRESHOLD:
            return False

        call_sig = json.dumps(args, sort_keys=True)
        recent = self.call_history[-DOOM_LOOP_THRESHOLD:]
        return all(
            name == tool_id and sig == call_sig
            for name, sig in recent
        )


class CanonicalResolutionError(Exception):
    """The execution space could not resolve a call's paths; the cause is chained."""


def declared_tool(tool_id: str, ctx: ToolContext | None) -> ToolInfo | None:
    """The definition a call of ``tool_id`` runs: the step's, else the registered or an installed catalogue's.

    A check made without the definition at hand (an instruction file's read,
    a Skill's input reference, a bare executor) still needs the tool's
    declarations: without them its rules would only ever see "*".
    """
    binding = getattr(ctx, "_step_tool_binding", None)
    lookup = getattr(binding, "execution_lookup", None) or getattr(ctx, "_tool_execution_lookup", None)
    if lookup and (tool := lookup.get(tool_id)) is not None:
        return tool
    from tool.framework.registry import get_tool
    if (tool := get_tool(tool_id)) is not None:
        return tool
    from agent.extensions import catalog_tools, extensions, pack_tools
    resource_tools = (catalog.resource_tool() for catalog in extensions().tool_catalogs
                      if hasattr(catalog, "resource_tool"))
    return next((tool for tool in (*catalog_tools(), *pack_tools(), *resource_tools) if tool.id == tool_id), None)


def aliased_rules(rules, permission: str, aliases) -> list:
    """``rules`` with each rule that names one of ``aliases`` applied to ``permission`` instead.

    ``aliases`` are ``(name, shared)`` pairs. A shared name (several tools
    have it) is matched only by deny rules and by wildcard rules: an allow or
    ask naming it exactly cannot choose one of those tools. Rule order is
    kept, so the last matching rule still wins across both names. The MCP
    catalogue filters its tools with the same function.
    """
    from core.wildcard import match as wildcard_match
    from permission.permission import Rule

    result = []
    for rule in rules:
        if not wildcard_match(permission, rule.permission) and any(
            wildcard_match(name, rule.permission)
            and (not shared or rule.action == "deny" or "*" in rule.permission)
            for name, shared in aliases
        ):
            rule = Rule(permission=permission, pattern=rule.pattern, action=rule.action)
        result.append(rule)
    return result


def _get_permission_rules(config) -> list:
    """Build permission rules from config.

    Defaults preserve main's sandbox automation:
    - Allow ordinary sandbox tools, including Bash, by default
    - Ask before reading .env files (secrets shouldn't leak casually)
    """
    from permission.permission import Rule

    # Start with sandbox defaults (matching opencode's agent defaults).
    rules = [
        Rule(permission="*", pattern="*", action="allow"),
        # Deny question/plan tools by default (agents override via their own rules)
        Rule(permission="question", pattern="*", action="deny"),
        Rule(permission="plan_enter", pattern="*", action="deny"),
        Rule(permission="plan_exit", pattern="*", action="deny"),
        # ``read`` receives an absolute or project-relative path, so use ** to
        # keep the guard effective below nested directories as well as at root.
        Rule(permission="read", pattern="**.env**", action="ask"),
        Rule(permission="read", pattern="**.env.example", action="allow"),
        Rule(permission="read", pattern=".ssh", action="ask"),
        Rule(permission="read", pattern=".ssh/**", action="ask"),
        Rule(permission="read", pattern="**/.ssh", action="ask"),
        Rule(permission="read", pattern="**/.ssh/**", action="ask"),
        Rule(permission="read", pattern="**credentials**", action="ask"),
        # Keep explicit sensitive-path checks without making every ordinary
        # command interactive (which would stall existing automatic tasks).
        Rule(permission="bash", pattern="**.env**", action="ask"),
        Rule(permission="bash", pattern="**.ssh", action="ask"),
        Rule(permission="bash", pattern="**.ssh/**", action="ask"),
        Rule(permission="bash", pattern="**/.ssh/**", action="ask"),
        Rule(permission="bash", pattern="**credentials**", action="ask"),
    ]

    rules.extend(_get_platform_guard_rules(config))
    return rules


def _get_platform_guard_rules(config) -> list:
    """Build platform policy separately from user approvals.

    The complete ordered list still supports a broad deny followed by a
    narrow platform exception. Its final effective deny is checked before
    Agent policy, and its effective ask is a minimum confirmation floor. Thus
    Agent overrides cannot widen the deployment boundary; an authenticated
    user once/always reply may still resolve an ask.
    """
    from permission.permission import Rule

    # Only explicit deployment policy sets a guard floor. Default shell
    # automation remains compatible with main on all sandbox providers.
    rules = []
    perm_config = config.permission or {}
    for perm_name, rule_data in perm_config.items():
        if isinstance(rule_data, str):
            rules.append(Rule(permission=perm_name, pattern="*", action=rule_data))
        elif isinstance(rule_data, dict):
            # Support nested permission config: {"read": {"*.env": "allow", "*": "allow"}}
            for pattern, action in rule_data.items():
                if isinstance(action, str):
                    rules.append(Rule(permission=perm_name, pattern=pattern, action=action))

    return rules
