"""Light persona, production cards and tool registrations."""
from light.persona import ProductPersona


class LightPromptPlugin:
    """Registers the Light persona, example picker, guided production tools and render history."""

    name = "light.prompt"

    def register(self, registry) -> None:
        from light.tool_catalog import LightToolCatalog
        from light.tools.example_pick import CARD
        from light.tools.media_template import CARD as media_template_card
        registry.add_card_kind(CARD)
        registry.add_card_kind(media_template_card)
        # The tools whose own call files a Light card: the example card and the
        # template save card, and the example card the gate files on a
        # production call instead of running it (light/example_gate.py;
        # ``question`` is the third call it stands on).
        registry.add_question_tools({"example_pick", "media_template", "image_gen", "footage_analyze"})
        registry.add_tool_catalog(LightToolCatalog())
        registry.add_prompt_section(ProductPersona())
        from light.fixed_template import SingleClipSkillProjection
        registry.add_history_projection(SingleClipSkillProjection())
