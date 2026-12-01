"""Light's tool scope, prompt and terminal receipt for one button action."""
from dataclasses import replace

from agent.extensions import set_plugin_state
from core.log import create_logger
from light import production_form
from light.video_language import render_output_language

log = create_logger("light.workflow")


class ProductionTurn:
    def __init__(self, session, user_message):
        self.session = session
        self.action = production_form.turn_action(session, user_message)
        self.compact_generated = self.action == "render" and getattr(session, "light_entry", None) == "video"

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
        allowed = production_form.restrict_guided_tools(tools, self.session, action)
        if len(allowed) == 1:
            name, tool = next(iter(allowed.items()))
            if tool.id in {"light_wan_story", "light_gallery"}:
                allowed = {name: replace(tool, resident_when_sole=True)}
        if action not in {"prepare", "render"} or getattr(self.session, "light_entry", None) != "poster":
            return allowed
        owned = "light_production_form" if action == "prepare" else "image_gen"
        return {name: self._poster_tool(tool, action) if tool.id == owned else tool
                for name, tool in allowed.items()}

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
        ctx.guided_video_render = self.compact_generated
        ctx.production_output_language = render_output_language(self.session)
        run = (self.session.light_production or {}).get("run") if self.compact_generated else None
        set_plugin_state(ctx, "video.target_duration", (run or {}).get("target_duration"))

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
