"""Light persona, production cards and tool registrations."""
from light.persona import ProductPersona


class LightPromptPlugin:
    """Registers the Light persona, example picker and guided production tools."""

    name = "light.prompt"

    def register(self, registry) -> None:
        from light.tool_catalog import LightToolCatalog
        from light.tools.example_pick import CARD
        registry.add_card_kind(CARD)
        registry.add_tool_catalog(LightToolCatalog())
        registry.add_prompt_section(ProductPersona())
