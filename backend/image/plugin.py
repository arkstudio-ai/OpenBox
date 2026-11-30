"""Image generation tools and the adapter that reconciles paid image requests."""


class ImagePlugin:
    name = "image"
    insert_before = "computer"

    def register(self, registry):
        from image.recovery import ImageEffectReconciler
        registry.add_tool_catalog(self)
        registry.add_effect_reconciler("image_gen", ImageEffectReconciler())

    def tools(self):
        from image.tools.generate import image_gen_tool
        from image.tools.to_pdf import image_to_pdf_tool
        return [image_gen_tool, image_to_pdf_tool]
