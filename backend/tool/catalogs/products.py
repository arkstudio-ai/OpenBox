"""Register the desktop takeover answer interpreter."""
from __future__ import annotations


class ProductToolsPlugin:
    name = "tool.products"

    def register(self, registry) -> None:
        from platforms.desktop.takeover_tool import TakeoverAnswer
        registry.add_answer_interpreter(TakeoverAnswer())
