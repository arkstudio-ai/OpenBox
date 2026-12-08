"""Assets' lifecycle in the entry point's lifespan (docs/kernel-refactor/plugin-interfaces.md).

It registers nothing with the kernel: its part is the delivery watermark's
startup check and the worker that describes uploaded files. Required in
backend/kernel_plugins.py, so a hosted deployment without the watermark font
does not start.

Everything is resolved when called, so a test that patches the check or the
worker reaches it.
"""
from __future__ import annotations

from core.log import create_logger

log = create_logger("assets.plugin")


class AssetsPlugin:
    name = "assets"
    background_services = frozenset({"asset_descriptions"})

    def __init__(self) -> None:
        self._descriptions = None

    def register(self, registry) -> None:
        return None

    async def startup(self, app) -> None:
        from core.config import get_config
        from assets.watermark import WatermarkFontUnavailable, check_watermark_font
        try:
            check_watermark_font()
        except WatermarkFontUnavailable as error:
            # Unpaid deliveries cannot be published without it.
            if get_config().jwt_secret:
                raise RuntimeError(f"{error}. Rebuild the backend image with backend/assets/fonts.") from error
            log.error(str(error))

    async def start_background(self, app) -> None:
        from assets.descriptions import DescriptionWorker
        self._descriptions = DescriptionWorker()
        self._descriptions.start()

    def stop_background(self, app) -> dict:
        return {"asset_descriptions": self._descriptions.stop()} if self._descriptions is not None else {}
