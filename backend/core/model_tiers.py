"""Public video preset labels shared by task choices and spoken presentation."""
import re

VIDEO_LABELS = {"fast": "快速", "low": "低", "medium": "中", "high": "高", "ultra": "极致"}
PRODUCT_DEFAULT_VIDEO_TIER = "fast"
# The first usable pair in a tier is its default unless the tier names one. A
# quality can use a different provider from the other qualities in the same
# tier. A tier offers one resolution per quality: the first usable pair wins,
# so a deployment without the preferred route keeps the next one.
PRODUCT_VIDEO_PRESETS = (
    # A deployment that hides its ComfyUI pool sells 星海云 768p here instead.
    ("low", "省钱档", (("720p", "ComfyUI-MiniMax-H3"), ("768p", "JusuanHub-MiniMax-H3"),
                    ("1080p", "JusuanHub-MiniMax-H3")), "720p"),
    ("fast", "快速档", (("768p", "Metaso-MiniMax-H3"), ("1080p", "Metaso-MiniMax-H3"),
                     ("2k", "Metaso-MiniMax-H3"), ("768p", "JusuanHub-MiniMax-H3")), "1080p"),
    ("high", "质量档", (("720p", "wan3.0-video"), ("1080p", "wan3.0-video")), "1080p"),
)
VIDEO_QUALITY_LABELS = {"standard": "标准", "hd": "高清", "uhd": "2K"}


def resolve_video_model_for_quality(config, model: str | None, resolution: str | None) -> str | None:
    """Accept older pickers that send the tier's default model for every quality."""
    if not config.model_tiers.product_video or not model or not resolution:
        return model
    for row in config.model_tiers.video:
        if row.model == model.strip() and resolution.strip() in row.models_by_resolution:
            return row.model_for(resolution.strip())
    return model


def video_quality(resolution: str) -> str:
    return {"1080p": "hd", "2k": "uhd"}.get(resolution, "standard")


def video_label(tier: str, label: str = "") -> str:
    """Honor the same configured label the web and mobile pickers display."""
    value = label.strip() or VIDEO_LABELS[tier]
    return value + "档" if re.search(r"[\u4e00-\u9fff]", value) and not value.endswith("档") else value
