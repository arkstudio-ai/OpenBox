"""Compatibility for workers configured before both H3 queues were registered."""

from .h3_queue import register

__all__ = ["register"]
