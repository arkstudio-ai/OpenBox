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
        registry.add_tool_catalog(LightToolCatalog())
        registry.add_prompt_section(ProductPersona())
        from light.fixed_template import SingleClipSkillProjection
        registry.add_history_projection(SingleClipSkillProjection())
