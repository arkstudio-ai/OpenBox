"""Kernel registrations of the product tools that still live in tool/ (docs/kernel-refactor/tool-pipeline.md).

The kernel's question code used to import these modules itself; now the entry
point registers them once at startup:

- the server-driven card kinds (``question.cards``): the video model switch
  (``tool.video_model_card``) and Light's example pick (``tool.example_pick``);
- the desktop takeover card's answer interpreter (``tool.desktop_takeover``),
  tried after the assistant's interpreters as before.

When these tools move into their own packages (docs/KERNEL_DSH_COMPARISON_20261128.md
section 16), their registrations move with them.
"""
from __future__ import annotations


class ProductToolsPlugin:
    name = "tool.products"

    def register(self, registry) -> None:
        from tool import example_pick, video_model_card
        from tool.desktop_takeover import TakeoverAnswer
        registry.add_card_kind(video_model_card.CARD)
        registry.add_card_kind(example_pick.CARD)
        registry.add_answer_interpreter(TakeoverAnswer())
