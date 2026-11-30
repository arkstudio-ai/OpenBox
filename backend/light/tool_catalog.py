"""Tool definitions owned by light."""


class LightToolCatalog:
    name = "light"
    insert_before = "hot_trends"

    def tools(self):
        from tool.example_pick import example_pick_tool
        from tool.light_production_form import light_production_form_tool
        from tool.media_template import media_template_tool
        from tool.light_remake import light_remake_tool, light_wan_story_tool
        from tool.light_gallery import gallery_tool

        return [example_pick_tool, light_production_form_tool, media_template_tool,
                light_remake_tool, light_wan_story_tool, gallery_tool]

    def turn_workflow(self, session, user_message):
        if getattr(session, "light_entry", None) or getattr(session, "light_production", None):
            return self.fallback_workflow(session, user_message)
        return None

    def fallback_workflow(self, session, user_message):
        # Ordinary conversations keep their language prompt and hide button-only tools.
        from light.workflow import ProductionTurn
        return ProductionTurn(session, user_message)

    def session_title(self, session):
        from light.production_title import ENTRIES, production_title
        if getattr(session, "light_entry", None) in ENTRIES:
            return production_title(session)
        return None
