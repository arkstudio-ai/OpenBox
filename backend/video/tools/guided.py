"""Generation arguments advertised to a guided render with a fixed cloud route."""
from dataclasses import replace
from functools import lru_cache

from video.providers import jusuanhub


@lru_cache(maxsize=1)
def _cloud_h3_schema(parameters):
    schema = parameters.model_json_schema()
    fields = schema["properties"]
    # The App chose model/resolution. This provider always supplies native
    # audio, does not watermark and has no workbench profile or seed setting.
    for name in ("model", "model_scope", "resolution", "h3_profile", "poster_motion_region",
                 "seed", "generate_audio", "watermark"):
        del fields[name]
    fields["ratio"] = {"type": "string", "enum": sorted(jusuanhub.RATIOS)}
    low, high = jusuanhub.DURATION
    fields["duration"] = {"type": "integer", "minimum": low, "maximum": high}
    fields["prompt"]["anyOf"][0]["maxLength"] = jusuanhub.MAX_PROMPT
    fields["spoken_line"]["description"] = "Approved utterances, in the same order as the native <d>[Language] words</d> blocks in prompt."
    fields["input_assets"]["description"] = "First frame with optional last frame, or visual/audio references. Audio needs a visual."
    schema["$defs"]["VideoInputRef"]["properties"]["role"]["description"] = "Frame position or reference type."
    schema["additionalProperties"] = False
    return schema


def cloud_h3_tool(tool):
    """Only the advertised schema changes; the common dispatch validators still apply."""
    return replace(tool, raw_schema=_cloud_h3_schema(tool.parameters),
                   description="models shows the selected cloud H3 route. Submit each shot once with a stable key. "
                               "Use minimax-h3 for cloud prompt syntax. Mark each utterance in prompt as <d>[Language] words</d>. The service returns native audio without a watermark. "
                               "await_ready() waits for this run's shots. prepare_template loads storyboard references; "
                               "fetch and attach reuse an existing result.")
