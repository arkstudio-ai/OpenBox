"""Image generation tools and the adapter that reconciles paid image requests."""

from image.batch_policy import check_image_batch


class ImagePlugin:
    name = "image"
    insert_before = "computer"

    def register(self, registry):
        from image.recovery import ImageEffectAdapter
        registry.add_tool_catalog(self)
        registry.add_effect_adapter(ImageEffectAdapter())
        registry.add_spending_tool("image_gen", {"generate"}, default_action="generate")

    check_batch = staticmethod(check_image_batch)

    def batch_guidance(self):
        from image.batch_policy import batch_guidance
        return batch_guidance()

    def tools(self):
        from image.tools.generate import configured_image_tool, image_gen_description
        from image.tools.to_pdf import image_to_pdf_tool
        return [configured_image_tool(image_gen_description()), image_to_pdf_tool]
