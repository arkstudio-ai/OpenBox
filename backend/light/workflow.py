"""Light's tool scope, prompt and terminal receipt for one button action."""
from dataclasses import replace

from agent.extensions import set_plugin_state
from core.log import create_logger
from light import production_form
from light.fixed_template import for_form, tool_stage
from light.video_language import render_output_language
from video.providers.jusuanhub import MODELS as CLOUD_H3
from video.tools import set_guided_video_render, set_production_output_language

log = create_logger("light.workflow")


class ProductionTurn:
    def __init__(self, session, user_message, *, render_steer=False):
        self.session = session
        self.user_message = user_message
        self.render_steer = render_steer
        self.action = "render" if render_steer else production_form.turn_action(session, user_message)
        self.compact_generated = self.action == "render" and getattr(session, "light_entry", None) == "video"
        run = (session.light_production.get("run") or {}) if self.compact_generated else {}
        model = run.get("video_model")
        self.cloud_route = ((model, run.get("video_resolution") or getattr(session, "video_resolution", None))
                            if model in CLOUD_H3 else None)
        # A fixed template's render films its slots first, then composes (refresh_step).
        self.fixed_stage = None

    async def prepare_turn(self, *, run_fence=None, grouped=False):
        if self.action or not self.session or not getattr(self.session, "light_production", None):
            return None
        if run_fence and await production_form.active_render_steer(self.session, self.user_message, run_fence):
            return ProductionTurn(self.session, self.user_message, render_steer=True)
        if grouped:
            return None
        from light.finecut import FineCutTurn
        return await FineCutTurn.for_message(self.session, self.user_message)

    async def refresh_step(self):
        self.requires_tool = await production_form.refresh_copy_check(self.session, self.action)
        self.fixed_stage = None
        form = getattr(self.session, "light_production", None) or {}
        template = for_form(form) if self.compact_generated else None
        if template and (form.get("run") or {}).get("copy_fit") not in {"pending", "review"}:
            # Saved jobs decide the stage, so a new or resumed turn makes the same tool choice.
            self.fixed_stage = await tool_stage(template, user_id=self.session.user_id, session_id=self.session.id)

    @property
    def required_tool_ids(self):
        """The one tool a fixed template's current stage needs (StepWorkflow.required_tool_ids)."""
        if self.fixed_stage is None:
            return frozenset()
        return frozenset({"video_generate" if self.fixed_stage == "generate" else "video_compose"})

    @staticmethod
    def use_asset_references(session, origin_ref):
        """Guided actions reference owned OSS assets through their cloud tools."""
        origin = origin_ref or {}
        return bool(
            getattr(session, "light_production", None)
            and origin.get("entrypoint") == "light_production"
            and origin.get("action") in {"prepare", "render"}
        )

    @property
    def active(self):
        return bool(self.action)

    def tools(self, tools, *, for_prompt=False):
        action = None if for_prompt else self.action
        allowed = production_form.restrict_guided_tools(tools, self.session, action, fixed_stage=self.fixed_stage)
        if self.cloud_route:
            from video.tools.guided import cloud_h3_tool
            allowed = {name: cloud_h3_tool(tool) if tool.id == "video_generate" else tool
                       for name, tool in allowed.items()}
        if action == "render" and self.compact_generated and "video_compose" in allowed:
            prefix = ((self.session.light_production or {}).get("run") or {}).get("job_prefix")
            if prefix:
                tool = allowed["video_compose"]
                allowed = {**allowed, "video_compose": self._final_cut_tool(tool, f"{prefix}:final")}
        if len(allowed) == 1:
            name, tool = next(iter(allowed.items()))
            if tool.id in {"light_wan_story", "light_gallery", "light_production_form"}:
                allowed = {name: replace(tool, resident_when_sole=True)}
        if action not in {"prepare", "render"} or getattr(self.session, "light_entry", None) != "poster":
            return allowed
        owned = "light_production_form" if action == "prepare" else "image_gen"
        return {name: self._poster_tool(tool, action) if tool.id == owned else tool
                for name, tool in allowed.items()}

    @staticmethod
    def _final_cut_tool(tool, key):
        # One App render authorizes one final. A later owner edit receives its own turn and key.
        async def execute(args, ctx):
            if args.get("action") in {"submit", "replace_music"} and args.get("idempotency_key") != key:
                from tool.framework.tool import ToolResult
                return ToolResult(title="Guided render has a fixed final key",
                                  output=f"Use {key} for the confirmed cut. If already submitted, await its result.",
                                  metadata={"error": True, "reason": "guided_final_key"})
            return await tool.execute(args, ctx)
        return replace(tool, execute=execute)

    @staticmethod
    def _poster_tool(tool, action):
        async def execute(args, ctx):
            result = await tool.execute(args, ctx)
            metadata = result.metadata
            # Only this scoped wrapper issues receipts for the generic image and form tools.
            metadata.pop("guided_action_finished", None)
            revision = metadata.get("revision")
            if (action == "prepare" and metadata.get("action") == "update"
                    and type(revision) is int and revision > 0 and not metadata.get("blocked")
                    and not metadata.get("error") and "script" in (args.get("changes") or {})):
                metadata["guided_action_finished"] = action
            elif action == "render" and metadata.get("error") and (
                    metadata.get("do_not_retry") or metadata.get("outcome_unknown") or metadata.get("manual_review")):
                # An unresolved paid render pauses. A successful render still
                # gives the model the attached artwork to review before delivery.
                metadata["guided_action_finished"] = action
            return result
        return replace(tool, execute=execute)

    def bind_context(self, ctx):
        set_guided_video_render(ctx, self.compact_generated)
        set_production_output_language(ctx, render_output_language(self.session))
        run = (self.session.light_production or {}).get("run") if self.compact_generated else None
        set_plugin_state(ctx, "video.guided_cloud_route", self.cloud_route)
        prefix = (run or {}).get("job_prefix")
        set_plugin_state(ctx, "video.guided_final_key", f"{prefix}:final" if prefix else None)
        set_plugin_state(ctx, "video.template_spec", (run or {}).get("template_video_spec"))
        form = self.session.light_production or {}
        template = form.get("media_template") or {}
        set_plugin_state(ctx, "video.template_workflow", template.get("workflow") if self.compact_generated else None)
        set_plugin_state(ctx, "video.target_duration", (run or {}).get("target_duration"))
        set_plugin_state(ctx, "video.protect_template_dialogue", self.compact_generated and bool(
            form.get("template") or form.get("template_selected") or getattr(self.session, "light_example_id", None)))
        set_plugin_state(ctx, "video.fixed_template", for_form(form) if self.compact_generated else None)

    async def prompt(self, *, user_id, language, ctx, first_step, stable, include_language):
        from light.prompt import light_mode_fragment, output_language_line

        parts = []
        try:
            fragment = await light_mode_fragment(
                user_id, self.session, lang=language,
                look_context=ctx if first_step and self.action == "render" else None,
                step_parts=parts,
            )
        except Exception as exc:
            fragment = ""
            parts.clear()
            log.warning("Light prompt fragment skipped: %s", type(exc).__name__)
        if not fragment and language and include_language:
            fragment = output_language_line(language)
        if self.action:
            fragment += (f"\nThe app selected the {self.action} action for this step. "
                         "Use the saved form, examples and prior results as reference data.")
            parts.append(production_form.turn_instruction(self.session, self.action))
            if self.render_steer:
                parts.append("Continue the same render with the owner’s latest steering applied. Preserve already "
                             "accepted jobs. Reuse existing owned footage explicitly selected by the owner in the "
                             "timeline; do not regenerate that shot or retry its earlier job. Apply the saved "
                             "dialogue timing checks before delivery.")
        return fragment, parts

    def settlement(self, parts):
        if not self.action:
            return None
        part = production_form.finished_guided_action(self.action, parts, session=self.session)
        if part is None:
            return None
        if part.status == "error":
            return "error", {"code": "GUIDED_PRODUCTION_PAUSED", "message": part.error or part.output or "制作已暂停"}
        return "stop", None
