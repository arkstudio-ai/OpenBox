"""Compatibility fields used by the existing image provider settings."""

KEY = "image_generation_provider"
DEFAULT_PROVIDER = "default"


def options():
    return [{"id": DEFAULT_PROVIDER, "name": "Default", "available": True}]
