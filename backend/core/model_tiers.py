"""Public video preset labels shared by task choices and spoken presentation."""
import re

VIDEO_LABELS = {"fast": "快速", "low": "低", "medium": "中", "high": "高", "ultra": "极致"}
PRODUCT_VIDEO_PRESETS = (
    ("low", "ComfyUI-MiniMax-H3", "省钱档", ("720p",), "720p"),
    ("fast", "JusuanHub-MiniMax-H3", "快速档", ("768p", "1080p"), "768p"),
    ("high", "wan3.0-video", "质量档", ("720p", "1080p"), "1080p"),
)
VIDEO_QUALITY_LABELS = {"standard": "标准", "hd": "高清"}


def video_quality(resolution: str) -> str:
    return "hd" if resolution == "1080p" else "standard"


def video_label(tier: str, label: str = "") -> str:
    """Honor the same configured label the web and mobile pickers display."""
    value = label.strip() or VIDEO_LABELS[tier]
    return value + "档" if re.search(r"[\u4e00-\u9fff]", value) and not value.endswith("档") else value
