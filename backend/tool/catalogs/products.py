"""Register the desktop takeover question and its answer interpreter."""
from __future__ import annotations


class ProductToolsPlugin:
    name = "tool.products"

    def register(self, registry) -> None:
        from platforms.desktop.takeover_tool import TakeoverAnswer
        # The takeover asks an ordinary question, so it resumes as ``question``.
        registry.add_question_tools({"desktop_takeover"})
        registry.add_answer_interpreter(TakeoverAnswer())
