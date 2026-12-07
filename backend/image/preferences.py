"""The public default and the server-configured image adapters."""


KEY = "image_generation_provider"


DEFAULT_PROVIDER = "default"


def options():
    return [{"id": DEFAULT_PROVIDER, "name": "Default", "available": True}]


def available_channels(config):
    provider = config.provider.get(config.image_generation.runninghub_provider)
    from image.providers.runninghub import MODELS
    available = bool(provider and provider.api_key and provider.base_url
                     and config.image_generation.runninghub_model in MODELS)
    return [{"id": "default", "name": "Default", "available": True},
            {"id": "runninghub", "name": "RunningHub", "available": available}]
