"""OpenBox unified configuration loading and validation."""
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from core.log import create_logger

log = create_logger("config")


class ProvisioningConfigError(Exception):
    """A desktop provisioning setting would create an invalid or unpaid order."""


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------

SubagentProviderCapability = Literal["model", "tool_filter", "reasoning", "persona", "output_schema"]


class ProviderConfig(BaseModel):
    api_key: str | None = None
    base_url: str | None = None
    options: dict[str, Any] = {}
    # Existing providers can inherit a model and a backend-filtered toolset.
    # Optional provider features still require an explicit declaration.
    subagent_capabilities: list[SubagentProviderCapability] = ["model", "tool_filter"]
    subagent_reasoning_variants: list[str] = []


class CompactionConfig(BaseModel):
    auto: bool = True
    # For priced chat routes, summarize settled work before the input surcharge.
    stage_summary: bool = True
    prune: bool = True
    threshold_ratio: float = Field(default=0.8, gt=0, lt=1)
    retain_ratio: float = Field(default=0.16, ge=0, lt=1)
    max_tokens: int = Field(default=8192, ge=256)
    # Total summary requests for one replacement, including intermediate merges and retries.
    max_requests: int = Field(default=64, ge=1, le=256)
    max_retries: int = Field(default=1, ge=0, le=4)
    reserved: int | None = Field(default=None, ge=0)
    # How much recent history survives a compaction verbatim instead of being
    # replaced by the summary. None uses retain_ratio of the model window.
    preserve_recent_tokens: int | None = None
    # Cap on how many recent turns are eligible for that tail. 0 disables the
    # tail entirely (summary-only, the pre-0.2 behaviour).
    tail_turns: int | None = None

    def input_threshold(self, context_limit: int, output_tokens: int) -> int:
        reserve = max(self.reserved or 0, output_tokens)
        return max(1, min(int(context_limit * self.threshold_ratio), context_limit - reserve))

    @model_validator(mode="after")
    def retention_fits_threshold(self):
        if self.retain_ratio >= self.threshold_ratio:
            raise ValueError("compaction.retain_ratio must be below threshold_ratio")
        return self


class AssistantTurnLimits(BaseModel):
    wall_time_seconds: float = Field(default=180, gt=0, le=900)
    model_requests: int = Field(default=12, ge=1, le=50)
    tool_calls: int = Field(default=24, ge=1, le=100)


class AssistantConfig(BaseModel):
    # Proposal comparison includes edits, preserved constraints and actual
    # image pixels. It is not the lightweight memory-intent classification.
    revision_review_model: str = ""  # Inherit the deployment's main model unless explicitly overridden.
    ordinary: AssistantTurnLimits = Field(default_factory=AssistantTurnLimits)
    report_only: AssistantTurnLimits = Field(default_factory=lambda: AssistantTurnLimits(
        wall_time_seconds=120, model_requests=8, tool_calls=16))


class McpServerConfig(BaseModel):
    type: str = "local"  # "local" or "remote"
    command: list[str] = []
    url: str | None = None
    env: dict[str, str] = {}


class ModelConfig(BaseModel):
    """One model route. A field set here is the model's profile (agent/model/profile.py);
    one left out is seeded from the id by agent/model/capabilities.py."""
    id: str
    name: str | None = None       # Display name; defaults to last segment of id
    provider: str | None = None    # Defaults to first segment of id
    # Output allowance of one response. Only a value written in the entry counts;
    # this default never reaches a request.
    max_tokens: int = 200000
    context_limit: int | None = None  # Context window size (tokens)
    # Whether the model accepts image input. None = fall back to the family
    # heuristic. Set it explicitly when a gateway exposes a text-only variant
    # of an otherwise multimodal family.
    vision: bool | None = None
    # The adapter that sends its requests: "litellm" (Chat Completions through
    # LiteLLM) or "responses" (the OpenAI Responses API, reasoning summaries and
    # native Tool Search). None = Chat Completions; the id never decides it.
    channel: str | None = None
    # None uses chat defaults (30s first progress / 60s idle / 180s total
    # provider wait); explicit reasoning and compaction get 90s / 60s / 600s.
    first_progress_timeout_seconds: float | None = Field(default=None, gt=0, le=1800)
    stream_idle_timeout_seconds: float | None = Field(default=None, gt=0, le=1800)
    response_timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    subagent_capabilities: list[SubagentProviderCapability] | None = None
    subagent_reasoning_variants: list[str] | None = None


class AgentOverride(BaseModel):
    """Per-agent config. Also defines an agent when the name is unknown.

    Mirrors opencode's `agent` config block: the same entry can retune a
    built-in or introduce one of your own, and `disable` takes one away.
    """
    model: str | None = None
    temperature: float | None = None
    prompt: str | None = None
    max_steps: int | None = None
    permission: list[dict[str, str]] | None = None
    # -- registry-level: what the agent *is*, not just how it runs --
    description: str | None = None
    #: "primary" (chat only) | "subagent" (task-spawned only) | "all" (both).
    #: A config-defined agent defaults to "all", as in opencode.
    mode: str | None = None
    #: Keep it out of the picker without deleting it.
    hidden: bool | None = None
    #: Replaces the toolset outright — an agent's tools are a whitelist, and
    #: accumulating them would quietly widen what a narrowed agent can do.
    tools: list[str] | None = None
    #: Accent colour for the UI, as in opencode.
    color: str | None = None
    subagent_capabilities: list[Literal["model", "agent_preset", "tool_filter", "reasoning", "persona", "output_schema"]] | None = None
    #: Remove a built-in agent entirely.
    disable: bool = False


class SkillsConfig(BaseModel):
    paths: list[str] = []
    urls: list[str] = []


class AgentTuningConfig(BaseModel):
    """Rollout switches for the prompt, tool-visibility and skill-loading changes.

    Each switch guards one change from docs/KERNEL_DSH_COMPARISON_20261128.md
    (section 21, table A; section 25.3). All are off by default, so behaviour
    is unchanged until a switch is turned on. ``workspaces`` narrows every
    enabled switch to the listed workspace ids (turn changes on for internal
    workspaces first); an empty list means the whole deployment. Delete a
    switch, and its old code path, once the change is on everywhere.

    ``rollout`` gives single switches their own scope, so they can be opened
    one at a time: ``{"<switch>": ["ws_a", ...]}`` applies that switch in
    those workspaces only, in place of ``workspaces``, and
    ``{"<switch>": "all"}`` applies it in the whole deployment. An entry does
    not turn its switch on; a switch without an entry follows
    ``workspaces``. An unknown switch name, or an empty list (use ``"all"``),
    fails at config load.

    Environment overrides use the ``AGENT_TUNING_`` prefix, for example
    ``AGENT_TUNING_RELAXED_PROMPT=true`` and
    ``AGENT_TUNING_WORKSPACES=ws_a,ws_b``. Leave this variable unset to
    inherit the configuration file. A present, empty variable fails at startup.
    A ``rollout`` entry has one variable per switch, ``AGENT_TUNING_ROLLOUT_<SWITCH>``, holding a
    comma-separated list or case-insensitive ``all``, for example
    ``AGENT_TUNING_ROLLOUT_BATCH_TOOL_FETCH=ws_a`` (replaces that switch's
    entry from the config files and leaves the other entries alone).
    """

    #: A1: drop the one-tool-per-message, line-count, minimise-output and
    #: ask-first rules from the QWEN and GEMINI prompt variants.
    relaxed_prompt: bool = False
    #: Project a self-contained edit of a finished Light video onto its saved composition.
    light_finecut: bool = False
    #: A2: drop prompt rules that contradict kernel behaviour (absolute paths
    #: only; instructions naming tools the model cannot see or fetch).
    consistent_prompt_rules: bool = False
    #: A3: list eligible built-in tool names (one line each) in the prompt;
    #: schemas stay deferred.
    tool_name_listing: bool = False
    #: A5: do not re-inject an unchanged Skill body that is still in context.
    skill_reload_dedupe: bool = False
    #: A6: let older copies of the same Skill body be pruned; keep the newest.
    prune_stale_skill_copies: bool = False
    #: B1: one model-agnostic base prompt for the build and plan agents
    #: instead of the six model-family variants; tool and feature text only
    #: for eligible tools; the persona comes from the product form's prompt
    #: section (light/persona.py). Subsumes relaxed_prompt and
    #: consistent_prompt_rules for those agents.
    unified_base_prompt: bool = False
    #: B2: the ~4.3K browser and captcha manual leaves the base prompt. A
    #: short browser section appears only when a browser-driving tool is
    #: eligible; the details live in the dev-browser Skill.
    browser_prompt_on_demand: bool = False
    #: B4: capability_search fetches several deferred tools by exact name in
    #: one call and answers each name in one line.
    batch_tool_fetch: bool = False
    #: B4: keep the most-used deferred built-ins resident while the resident
    #: definitions (with the A3 listing) stay within resident_hard_chars.
    resident_tool_promotion: bool = False
    #: B5: one Skill override rule for every listing: built-in names are
    #: reserved, then project > user > host-global (skill/precedence.py).
    unified_skill_registry: bool = False
    #: Section 11 defect: write the full output of a truncated tool result into
    #: the session's sandbox, where the read and grep tools can reach it, and
    #: point the model at that path (tool/truncation.py). Without a sandbox the
    #: result is truncated as before.
    tool_output_overflow_in_sandbox: bool = False
    #: The Responses channel follows the Chat Completions channel's rules
    #: (agent/model_responses.py): a reply cut at the output limit is kept
    #: and marked truncated, a request that cannot be built is an error
    #: event, an unfinished compaction reads the same, and the gateway
    #: observation (timing log, first-progress and idle deadlines) applies.
    unified_model_channel_rules: bool = False
    workspaces: list[str] = []
    #: Per-switch scope in place of ``workspaces`` (see the class docstring).
    rollout: dict[str, list[str] | Literal["all"]] = {}

    def workspace_scope(self, name: str) -> list[str] | Literal["all"]:
        return self.rollout.get(name, self.workspaces or "all")

    @field_validator("rollout", mode="before")
    @classmethod
    def _drop_retired_scopes(cls, value):
        """Ignore this retired scope when loading a pre-migration file or environment override."""
        if isinstance(value, dict):
            retired = {"domain_intent_packs", "stable_prompt_prefix", "accepted_time_outside_system_prompt",
                       "resident_skill_catalogue", "skill_mention_rule"}
            return {name: scope for name, scope in value.items() if name not in retired}
        return value

    @model_validator(mode="after")
    def _check_rollout(self) -> "AgentTuningConfig":
        switches = {name for name, field in type(self).model_fields.items() if field.annotation is bool}
        unknown = sorted(set(self.rollout) - switches)
        if unknown:
            raise ValueError(f"agent_tuning.rollout names unknown switches: {', '.join(unknown)}")
        empty = sorted(name for name, scope in self.rollout.items() if scope == [])
        if empty:
            raise ValueError(f"agent_tuning.rollout lists no workspace for {', '.join(empty)}; "
                             'list workspace ids, or "all" for the whole deployment')
        return self


#: The switch names: the boolean fields (``workspaces`` and ``rollout`` only scope them).
AGENT_TUNING_SWITCHES = frozenset(
    name for name, field in AgentTuningConfig.model_fields.items() if field.annotation is bool)


def agent_tuning_enabled(name: str, workspace_id: str | None = None) -> bool:
    """Whether the ``agent_tuning`` switch ``name`` is on for ``workspace_id``.

    An unknown name raises ``KeyError`` so a misspelt switch fails loudly
    instead of silently staying off.
    """
    if name not in AGENT_TUNING_SWITCHES:
        raise KeyError(f"unknown agent_tuning switch: {name}")
    tuning = get_config().agent_tuning
    if not getattr(tuning, name):
        return False
    scope = tuning.workspace_scope(name)
    return scope == "all" or (bool(workspace_id) and workspace_id in scope)


class ToolExposureConfig(BaseModel):
    """Tool schema exposure and discovery budgets.

    The build agent discovers tools on demand by default. Existing explicit
    legacy/shadow overrides remain available for rollout and rollback; other
    agents retain their separate opt-in gate in effective_exposure_mode.
    """

    mode: Literal[
        "legacy_eager",
        "shadow",
        "portable",
        "native_auto",
        "emergency_eager",
    ] = "portable"
    resident_soft_chars: int = Field(default=20_000, ge=1_000, le=128_000)
    resident_hard_chars: int = Field(default=24_000, ge=1_000, le=128_000)
    active_soft_chars: int = Field(default=28_000, ge=1_000, le=128_000)
    active_hard_chars: int = Field(default=32_000, ge=1_000, le=128_000)
    native_wire_soft_chars: int = Field(default=96_000, ge=1_000, le=128_000)
    # 128K is a platform safety ceiling, not a tuneable performance target.
    # Deployments may lower it but cannot configure their way around it.
    native_wire_hard_chars: int = Field(default=128_000, ge=1_000, le=128_000)
    single_tool_soft_chars: int = Field(default=2_500, ge=100, le=128_000)
    single_tool_hard_chars: int = Field(default=5_000, ge=100, le=128_000)
    intent_pack_soft_chars: int = Field(default=10_000, ge=500, le=128_000)
    intent_pack_hard_chars: int = Field(default=12_000, ge=500, le=128_000)
    skill_listing_hard_chars: int = Field(default=8_000, ge=500, le=128_000)
    reveal_ttl_seconds: int = Field(default=1_800, ge=60, le=86_400)
    max_persisted_reveals: int = Field(default=8, ge=1, le=64)
    max_search_calls_per_step: int = Field(default=2, ge=1, le=10)
    max_reveals_per_step: int = Field(default=5, ge=1, le=50)
    max_search_result_chars_per_step: int = Field(default=2_000, ge=100, le=32_000)
    native_endpoint_allowlist: list[str] = Field(default_factory=list)
    native_model_allowlist: list[str] = Field(default_factory=list)
    allow_emergency_eager: bool = False

    @model_validator(mode="after")
    def validate_budget_order(self) -> "ToolExposureConfig":
        for prefix in (
            "resident",
            "active",
            "native_wire",
            "single_tool",
            "intent_pack",
        ):
            if getattr(self, f"{prefix}_soft_chars") > getattr(self, f"{prefix}_hard_chars"):
                raise ValueError(f"{prefix}_soft_chars must not exceed {prefix}_hard_chars")
        if self.mode == "emergency_eager" and not self.allow_emergency_eager:
            raise ValueError(
                "tool_exposure.mode=emergency_eager requires allow_emergency_eager=true"
            )
        return self


class ImageGenerationConfig(BaseModel):
    """OpenAI-compatible Image API used by the built-in ``image_gen`` tool.

    Credentials stay in the existing provider block.  This section only
    selects which configured provider/model to use and supplies conservative
    output defaults, so chat and image traffic can share one gateway without
    duplicating secrets.  The model id picks the wire: a RunningHub id uses its
    task API, ``doubao-seedream-*`` uses Volcengine Ark's generations endpoint
    for edits too, anything else the OpenAI Images API.
    """

    provider: str = "runninghub"  # empty = provider prefix of the default chat model
    model: str = "seedream-v5-pro"
    # The user picks a channel, never a provider credential or arbitrary model.
    # Administrators choose one concrete RunningHub model for every user.
    runninghub_provider: str = "runninghub"
    runninghub_model: str = "seedream-v5-pro"
    default_size: str = "auto"
    default_quality: str = "medium"
    output_format: str = "png"
    timeout_seconds: int = Field(default=600, ge=30, le=1800)
    # Content-addressed reuse of identical completed generations (n==1 only).
    dedupe: bool = True


class VideoModelConfig(BaseModel):
    """One selectable video model, declared rather than hard-coded.

    The split is by *protocol*, not by model: this entry says which wire
    channel a model speaks and whose credential pays for it, while the
    adapters (ark/sd2/task/runninghub/dashscope) stay in ``tool/video_providers.py``. Adding a model
    that speaks an existing protocol is therefore config-only; a genuinely new
    protocol still needs code, because no config schema can express "poll
    ``metadata.url`` and unwrap a ``{code,message,data}`` envelope".

    The capability fields are not decoration, and they are the *only* record
    of what each model accepts: the relay exposes no model or pricing endpoint,
    so nothing can be discovered at runtime. Gateway-side behaviour differs per
    channel — the wan3 adapter rejects unknown switches with a 400, while the
    sd2 720p tier still discards video references silently and bills for the
    substitute. Declaring limits here lets the backend refuse before paying.
    """

    #: Wire model name sent to the provider, and the id the UI selects by.
    id: str
    #: Display name; defaults to the id.
    name: str | None = None
    channel: Literal["ark", "sd2", "task", "runninghub", "dashscope", "comfyui", "jusuanhub"] = "ark"
    #: Which ``provider`` credential entry pays for it. Empty means the
    #: channel's entry in ``channel_providers``, then ``provider`` above.
    provider: str = ""
    #: None = no declared ceiling (the provider's own limit applies).
    max_duration_seconds: int | None = Field(default=None, ge=1, le=300)
    #: Empty = accept whatever the production asks for.
    resolutions: list[str] = []
    supports_reference_image: bool = True
    supports_reference_video: bool = True
    #: Fast tiers render silent video. Declaring it lets the picker and the
    #: `models` listing say so up front, instead of the caller discovering it
    #: from a refused submit.
    supports_generated_audio: bool = True
    #: Accepted aspect ratios. Empty = whatever the channel validator allows.
    #: Declare them per model: wan3 rejects 21:9 outright rather than
    #: substituting a default, so a global list would mis-describe it.
    ratios: list[str] = []
    #: Inclusive (min, max) explicit duration in seconds. None = channel default.
    duration_range: tuple[int, int] | None = None
    #: Whether ``duration=-1`` (let the model choose) is accepted.
    supports_smart_duration: bool = True
    #: A reproducible-noise seed. Useful for holding one presenter's look
    #: across separately generated shots without re-describing them.
    supports_seed: bool = False
    #: first_frame / last_frame reference roles (continuity between shots).
    supports_first_last_frame: bool = False
    #: reference_audio role (drive the performance from an audio track).
    supports_reference_audio: bool = False
    #: Which body shape the gateway channel behind this model actually reads.
    #: Measured 2026-09-01 against the gateway source, because the three
    #: differ and a wrong one is accepted and then ignored:
    #:   "flat"     — resolution/ratio at the top level, passed through as-is
    #:                (Sora adaptor, type 55: the body is relayed verbatim)
    #:   "metadata" — resolution/ratio/seed/content[] under `metadata`; the
    #:                top-level DTO has no field for them (DoubaoVideo, 54)
    #:   "size"     — a `WxH` string at the top level, which the adaptor
    #:                parses into its own resolution tiers (MiniMax, 58)
    wire_shape: Literal["flat", "metadata", "size"] = "flat"
    #: Shown next to the name in the picker so an expensive switch is visible.
    tier: str = ""

    @model_validator(mode="before")
    @classmethod
    def _legacy_minimax_wire_shape(cls, value):
        # Older external production registries predate wire_shape. Keep an
        # explicit adapter override, but never silently send MiniMax's legacy
        # entry through the Sora DTO (which discards its aspect ratio).
        if (
            isinstance(value, dict)
            and "wire_shape" not in value
            and value.get("channel") == "sd2"
            and str(value.get("id", "")).lower() == "minimax-h3"
        ):
            return {**value, "wire_shape": "size"}
        return value

    @model_validator(mode="before")
    @classmethod
    def _seedance_frame_roles(cls, value):
        # Seedance 2.0's contents API accepts explicit first/last frames.
        # Older registries omitted the flag. Keep explicit deployment overrides.
        if isinstance(value, dict) and value.get("id") == "doubao-seedance-2-0-260128":
            channel = value.get("channel", "ark")
            if channel == "ark" or (channel == "sd2" and value.get("wire_shape") == "metadata"):
                return {"supports_first_last_frame": True, **value}
        return value

    @model_validator(mode="after")
    def _check_duration_range(self):
        if self.duration_range is not None:
            low, high = self.duration_range
            if low < 1 or high < low:
                raise ValueError("duration_range must be (min, max) with 1 <= min <= max")
        return self


class VideoGenerationConfig(BaseModel):
    """Async video generation plus sandbox-render orchestration.

    Provider credentials are selected from the existing provider map.  The
    renderer itself never receives them; it only sees object-scoped OSS URLs.
    """

    provider: str = "bossip"
    # Keep Wan 3.0 as the fallback. Deployments declare whether it uses native
    # DashScope or a gateway protocol such as the BossIP relay's ``/v1/videos``.
    model: str = "wan3.0-video"
    # 720p, not 1080p: it is the tier every model offers, and it is what a
    # vertical short actually needs. Defaulting to the top tier quietly made
    # every generation the most expensive one available.
    default_resolution: str = "720p"
    default_ratio: str = "9:16"
    default_duration: int = Field(default=-1, ge=-1, le=30)
    default_generate_audio: bool = True
    default_watermark: bool = False
    submit_timeout_seconds: int = Field(default=180, ge=30, le=600)
    status_timeout_seconds: int = Field(default=60, ge=10, le=180)
    poll_interval_seconds: float = Field(default=5.0, ge=1.0, le=30.0)
    wait_timeout_seconds: float = Field(default=25.0, ge=0.0, le=25.0)
    provider_input_url_ttl_seconds: int = Field(default=3600, ge=600, le=86400)
    render_url_ttl_seconds: int = Field(default=86400, ge=3600, le=604800)
    max_provider_output_bytes: int = Field(
        default=1024 * 1024 * 1024, ge=1024 * 1024, le=4 * 1024 * 1024 * 1024
    )
    # Model → channel routing lives in code (tool/video_providers.py); this map
    # only says which provider-credential entry serves each gateway channel,
    # e.g. {"sd2": "newapi", "task": "newapi"}. A missing key disables the
    # channel. The default "provider" above stays the ark-channel fallback.
    channel_providers: dict[str, str] = {}
    runninghub_enabled: bool = True
    #: Declared, selectable video models. Empty keeps the historical behaviour
    #: where routing is inferred from the model name alone; any entry here wins
    #: over that inference, so a deployment can add a model without a release.
    models: list[VideoModelConfig] = []
    # Optional whitelist for per-segment model overrides; empty = any model the
    # routing predicates accept.
    allowed_models: list[str] = []
    #: Omit these models from new selections while preserving their provider routes.
    hidden_models: list[str] = []
    # Content fingerprinting for in-flight duplicate protection. Completed
    # outputs are never substituted for a new take; same-key retries remain idempotent.
    dedupe: bool = True
    #: Per-user daily ceiling on paid generation submits. 0 disables the check.
    #: A stand-in for the shared credits ledger: it is back-pressure, not an
    #: approval gate — the tool refuses and tells the agent to relay that to
    #: the user, rather than asking anyone to confirm a charge.
    daily_job_limit: int = Field(default=50, ge=0, le=10_000)
    #: Refuse a paid submit when an identical request (same prompt_hash) is
    #: still in flight for this user. Callers that genuinely want a second take
    #: pass allow_duplicate=true.
    refuse_duplicate_in_flight: bool = True


class VideoTranscriptionConfig(BaseModel):
    """Segment-level speech QA through a backend-owned provider.

    WUYING extracts a stable audio object first.  The backend then gives its
    short-lived URL to DashScope (default) or an explicitly configured
    OpenAI-compatible gateway.  Credentials never enter the sandbox or prompt.
    """

    engine: str = "dashscope"
    base_url: str = "https://dashscope.aliyuncs.com"
    api_key: str = ""
    model: str = "fun-asr"
    timeout_seconds: int = Field(default=180, ge=30, le=600)
    poll_interval_seconds: float = Field(default=1.0, ge=0.25, le=10.0)
    similarity_threshold: float = Field(default=0.90, ge=0.5, le=1.0)


class VoiceInputConfig(BaseModel):
    """Short recorded messages; independent of realtime calls and chat models."""

    enabled: bool = True
    model: str = "qwen-audio-3.1-asr-flash"
    base_url: str = "https://dashscope.aliyuncs.com"
    api_key: str = ""
    timeout_seconds: int = Field(default=45, ge=5, le=120)


class VoiceConfig(BaseModel):
    """Realtime voice calls through a Bailian Omni or Audio model.

    The key never leaves the backend; an empty ``api_key`` falls back to
    DASHSCOPE_API_KEY (4bb0d546:docs/VOICE_CALL_BACKEND.md §3).
    """

    enabled: bool = False
    # Provider/session default; user calls use voice.voices.selection's product
    # default or an explicit per-user model choice made after its rollout.
    model: str = "qwen-audio-3.1-realtime-plus"
    # Alibaba's default for Audio 3.1; Omni resolves to its own default, Tina.
    voice: str = Field(default="longanqian_v3.1", max_length=255)
    endpoint: str = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
    # A business-space ID switches the endpoint to that space's own domain.
    workspace_id: str = ""
    api_key: str = ""
    # env: HTTPS_PROXY and friends, alternating with a direct attempt.
    proxy: Literal["env", "none"] = "env"
    vad_threshold: float = Field(default=0.5, ge=-1, le=1)
    silence_ms: int = Field(default=700, ge=200, le=6000)
    # Qwen-Audio calls use cloud server_vad for prompt interruption; the knobs above apply.
    max_history_turns: int = Field(default=20, ge=1, le=50)
    enable_speech_emotion: bool = True
    # Quiet this long with a request still being done: the front desk says what is going on, once per request
    # (voice/bridge.py). 12 s made three lines per request, 53 "稍等…" in 50 calls (2026-10-09).
    late_after_seconds: int = Field(default=20, ge=5)
    turn_timeout_seconds: int = Field(default=120, ge=30)
    # Seconds without a model response before a silent text-only one keeps the provider session open. The
    # provider closes a session after 180 s (Audio 3.1) or 300 s (Omni) without one; None: 120 s for Audio,
    # 240 s for Omni (voice/upkeep.py). An override stays at least 30 s below the shorter limit.
    keepalive_seconds: int | None = Field(default=None, ge=30, le=150)
    connect_timeout_seconds: int = Field(default=5, ge=2, le=30)
    connect_attempts: int = Field(default=3, ge=1, le=5)
    # A voice turn's model and reasoning variant; None (or "", the default) keeps the main session's, so a call
    # follows the model the user picked for the personal assistant.
    turn_model: str | None = None
    turn_variant: str | None = None
    # Summarizes long calls and the finished call (the next greeting reads it).
    summary_model: str = "openai/qwen3.8-flash"
    # QA only: log each turn's transcript to check the front desk invents nothing.
    debug_transcripts: bool = False
    # Who decides that the user's words are work to hand over (docs/plans/VOICE_DISPATCH_PLAN_20261112.md §4.1).
    # model: the realtime model calls assistant_ask, checked only after a reply that did not. server: every
    # utterance is routed by route_model as it is heard and work is handed over by the server itself.
    # dispatch_server_users puts single users on "server" while the mode stays "model".
    dispatch_mode: Literal["model", "server"] = "model"
    dispatch_server_users: list[str] = Field(default_factory=list)
    route_model: str = "openai/qwen3.8-flash"
    # Keep each call's lines (user, assistant, notes, interruptions) in voice_lines for the dispatch metrics
    # (voice/metrics.py). Off: nothing is written and those metrics report "not measured".
    line_log: bool = False


class DesktopPublishConfig(BaseModel):
    """`desktop_publish`: post to 抖音创作者中心 through the workspace's cloud desktop.

    A known transitional route (plan §1.5): the person's own login state, in
    the person's own desktop, with human-paced limits. Every limit here is a
    deployment default; a marketing template may tighten (never loosen) it.
    `default_mode` is the one switch that flips the deployment between the
    desktop route and the QR package route (plan §7 C4).
    """

    #: auto = desktop route by default; package = QR package by default.
    default_mode: Literal["auto", "package"] = "auto"
    #: Posts per account per Asia/Shanghai day through the desktop route.
    daily_limit: int = Field(default=3, ge=1, le=20)
    #: Minimum minutes between two desktop posts of one account.
    min_interval_minutes: int = Field(default=90, ge=1, le=1440)
    #: Posting hours (Asia/Shanghai), inclusive start, exclusive end.
    window_start_hour: int = Field(default=8, ge=0, le=23)
    window_end_hour: int = Field(default=23, ge=1, le=24)
    #: Seconds to wait for the creator-center upload to finish.
    upload_timeout_seconds: int = Field(default=420, ge=60, le=1800)
    #: Title cap enforced by the creator-center form.
    max_title_chars: int = Field(default=30, ge=10, le=55)
    #: Page text that means "stop automating this account now".
    risk_patterns: list[str] = Field(default_factory=lambda: [
        "验证码", "滑动验证", "安全验证", "操作频繁", "操作过于频繁", "账号异常", "账号存在风险",
        "风险提示", "违规", "封禁", "限制发布", "请稍后再试", "captcha", "verify",
    ])


class HotTrendsConfig(BaseModel):
    """`hot_trends`: hot-list collection through the workspace's cloud desktop.

    One live collection per (source, board, window, category) per day is
    shared by every customer; `min_interval_seconds` and `max_fetches_per_day`
    bound how often any desktop browser is driven for the whole deployment.
    """

    #: A snapshot younger than this is served from the shared cache.
    cache_hours: int = Field(default=24, ge=1, le=168)
    #: Never collect the same key twice within this many seconds, even on refresh.
    min_interval_seconds: int = Field(default=300, ge=10, le=86400)
    #: Live collections per source per day across all customers.
    max_fetches_per_day: int = Field(default=48, ge=1, le=1000)
    #: Items requested from the source per collection (callers slice `limit`).
    fetch_size: int = Field(default=50, ge=10, le=100)
    #: Seconds to wait for the board page and its own API calls.
    page_timeout_seconds: int = Field(default=40, ge=10, le=120)
    #: How long a resolved direct media link is trusted before re-resolving.
    media_link_ttl_hours: int = Field(default=6, ge=1, le=72)


class VideoAnalysisConfig(BaseModel):
    """`video_analyze`: sampled frames + transcript → structured analysis.

    Frames are extracted with ffmpeg in the person's sandbox, staged in the
    OSS asset bucket, and shown to a vision-capable chat model. Without frames
    the model confidently invents the picture (measured 2026-09-09), so
    `min_frames` is a hard floor, not a preference.
    """

    frames: int = Field(default=8, ge=4, le=16)
    min_frames: int = Field(default=4, ge=1, le=16)
    frame_width: int = Field(default=720, ge=240, le=1920)
    max_video_seconds: int = Field(default=600, ge=10, le=3600)
    timeout_seconds: int = Field(default=180, ge=30, le=600)
    transcribe: bool = True


class VideoComposeConfig(BaseModel):
    """Cloud composition of an OpenBox timeline (4bb0d546:docs/VIDEO_RENDER_ENGINE_SELECTION.md).

    The renderer is Aliyun IMS; assets are read from and the MP4 is written to
    the configured OSS asset bucket, so nothing leaves the account. IMS must be
    activated and authorised for OSS in the console once per account.
    """

    provider: str = "ims"
    #: IMS region. Empty = the OSS bucket's region, which is the only choice
    #: that keeps reads and writes inside one region.
    region: str = ""
    #: Override the API endpoint; default ``ice.{region}.aliyuncs.com``.
    endpoint: str = ""
    bitrate_kbps: int = Field(default=2500, ge=500, le=20_000)
    poll_interval_seconds: float = Field(default=5.0, ge=1.0, le=30.0)
    #: Per-user daily ceiling on composition submits. Back-pressure, not an
    #: approval: composition is billed per output minute, cheaply, but a loop
    #: that resubmits forever still needs a stop.
    daily_job_limit: int = Field(default=100, ge=0, le=10_000)


# ---------------------------------------------------------------------------
# Unified root config
# ---------------------------------------------------------------------------


ChatTier = Literal["high", "medium", "low", "standard", "creative", "deep", "fast"]

DEFAULT_AGENT_MODEL = "anthropic/claude-sonnet-4-20250514"
# These routes use the deployment's OpenAI-compatible gateway. Gemini's
# effort-suffixed routes carry their thinking level in the model ID.
PRODUCT_CHAT_MODEL = "openai/gpt-6.2-sol"
PRODUCT_CHAT_VARIANT = "medium"
PRODUCT_CHAT_TIER = "standard"
#: Every effort the product chat model honours. The product route pins
#: PRODUCT_CHAT_VARIANT among them; a chat route may offer them all
#: (``agent.extensions.ReasoningProfile.unpinned``).
PRODUCT_CHAT_EFFORTS = ("low", "medium", "high", "xhigh")
PRODUCT_CHAT_CONTEXT_LIMIT = 1_050_000
PRODUCT_CHAT_OUTPUT_LIMIT = 128_000
#: (tier, model, reasoning variant, output allowance, context window, channel): what
#: a product tier declares for its model, read by ``agent.model.profile``.
#: The pinned route stays on Chat Completions by decision (plan 重构 19, 待拍板 6).
PRODUCT_CHAT_TIERS = (
    (PRODUCT_CHAT_TIER, PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT, PRODUCT_CHAT_OUTPUT_LIMIT,
     PRODUCT_CHAT_CONTEXT_LIMIT, "litellm"),
)
PARTNER_LEGACY_CHAT_MODELS = (
    PRODUCT_CHAT_MODEL,
    "openai/gemini-4-neon-xhigh",
    "openai/gemini-4-carbon-high",
    "openai/gemini-3.8-flash-tiered",
)


class PartnerChatConfig(BaseModel):
    """Deployment chat settings before the product's fixed route is applied."""

    model: str
    models: list[ModelConfig]
    product_chat: bool


class ChatTierConfig(BaseModel):
    """One composer tier for the chat model: a preset, not a routing id.

    The picker shows tiers instead of the model catalogue because a
    catalogue asks the person to know what each model is; a tier asks only
    how much they want to spend on this conversation. What a tier resolves to
    is deployment policy, kept here so swapping the model behind "deep" is a
    config edit rather than a release. The UI still sends the resolved model
    id, so sessions, billing and the meta badges keep naming the real model.
    """

    tier: ChatTier
    #: Must be one of the declared ``models`` (or the default ``model``).
    model: str
    #: Reasoning strength sent with the tier. None keeps the model's own
    #: default. Checked against the model's profile when served, not here,
    #: because the profile lives with the LLM adapter.
    variant: str | None = None


class VideoTierConfig(BaseModel):
    """One composer tier for video: a model, what to call it, and which of
    its resolutions the person may pick inside the tier.

    Resolution stays a choice rather than being baked into the tier, because
    the same model at 480p and 1080p is a real price decision the person
    should see — the picker shows the per-second price beside each one,
    read from the same rate table the estimate uses.
    """

    tier: Literal["ultra", "high", "medium", "low", "fast"]
    #: Must be one of the declared ``video_generation.models``.
    model: str
    #: What the picker calls this tier. Empty falls back to the UI's own
    #: high/medium/low wording.
    label: str = ""
    #: One line under the label: what this tier is for.
    description: str = ""
    #: Resolutions offered inside the tier. Empty = every one the model
    #: declares. Each must be one the model declares.
    resolutions: list[str] = []
    #: The tier's default resolution. Empty = the deployment default when the
    #: tier offers it, else the first offered.
    resolution: str = ""
    #: Overrides for qualities that use a different provider from the default.
    models_by_resolution: dict[str, str] = {}

    def model_for(self, resolution: str) -> str:
        return self.models_by_resolution.get(resolution, self.model)

    def offers(self, model: str, resolution: str) -> bool:
        return (not self.resolutions or resolution in self.resolutions) and self.model_for(resolution) == model


class ModelTiersConfig(BaseModel):
    """Composer tier presets. Empty lists leave the full pickers in place."""

    chat: list[ChatTierConfig] = []
    video: list[VideoTierConfig] = []
    product_chat: bool = False
    product_video: bool = False

    @model_validator(mode="after")
    def _unique_tiers(self):
        for name, rows in (("chat", self.chat), ("video", self.video)):
            seen = [r.tier for r in rows]
            if len(seen) != len(set(seen)):
                raise ValueError(f"model_tiers.{name} declares a tier twice: {seen}")
        return self

class MemoryConfig(BaseModel):
    """Independent rollout flags and bounded long-term memory provider budgets.

    Credentials remain in environment variables, never in a serialized trace.
    The owner/ACL, candidate and tombstone checks apply even with flags off.
    """

    v2_write: bool = False
    auto_extract: bool = False
    index_sync: bool = False
    retrieval_v2: bool = False
    # Historical flag name: gates semantic read planning for BOTH the native
    # JEV adapter and configured_read (including Qwen). It does not choose JEV;
    # read_router_model below selects the actual provider/model.
    route_jev: bool = False
    semantic_recall: bool = False
    # Text consumers can request the same bounded packet as a tool, only when
    # their current task needs persistent evidence. Their typed proposal uses
    # the same grounded read-scope validator without another model call. SQL
    # authority remains independent. Voice keeps its ASR/ACK
    # preparation protocol until the equivalent live-call path is verified.
    lazy_read_planning: bool = False
    # Resolve the model's explicit provider binding (Qwen: official Bailian;
    # JEV uses its native typed protocol). Empty explicitly opts into
    # the native JEV adapter, with one bounded independent fallback below.
    read_router_model: str = "openai/qwen3.8-flash"
    read_router_url: str = ""  # Optional explicit endpoint; requires MEMORY_READ_ROUTER_API_KEY.
    read_router_timeout_seconds: float = Field(default=6.0, gt=0, le=10)
    experience_learning: bool = False
    # Retrieval deadline AFTER the read policy is resolved, including retrieval
    # provider IO. The packet reports both stages and total wall-clock time.
    recall_deadline_seconds: float = Field(default=1.0, gt=0, le=10)
    read_more_deadline_seconds: float = Field(default=5.0, gt=0, le=20)
    core_token_budget: int = Field(default=512, ge=128, le=1024)
    recall_token_budget: int = Field(default=2048, ge=512, le=4096)
    read_more_token_budget: int = Field(default=4096, ge=1024, le=8192)
    merged_candidate_limit: int = Field(default=36, ge=8, le=80)
    recall_item_limit: int = Field(default=8, ge=1, le=16)
    debug_view: bool = False
    debug_replay: bool = False
    rerank: bool = False
    wiki: bool = False
    # Consumer experience: organize and verify in the background. Rollout/ACL
    # flags still gate each worker; this never enables Wiki for another user.
    automatic_knowledge: bool = True
    wiki_auto_daily_calls: int = Field(default=60, ge=1, le=400)
    wiki_auto_scan_seconds: int = Field(default=30, ge=5, le=3600)
    # An automatic topic page needs at least this many supporting memories.
    # A one-fact "topic" only repeats that fact, which the memory list already shows.
    wiki_min_topic_memories: int = Field(default=2, ge=1, le=12)
    backfill: bool = False
    allowed_user_ids: list[str] = Field(default_factory=list)
    policy_version: str = "personal-confirmed-v1"
    default_timezone: str = "Asia/Shanghai"
    extract_model: str = ""
    # Durable account changes need independent subject/scope verification;
    # keep this off the latency-sensitive read/voice routing path.
    setting_verify_model: str = "openai/qwen3.8-max"
    qdrant_url: str = "http://127.0.0.1:6333"
    index_generation: str = "memory-v1"
    # Explicit credential for embedding/rerank gateways. Official credentials
    # remain a fallback only for Alibaba endpoints (never for a custom host).
    api_key: str = ""
    embedding_model: str = "qwen3.7-text-embedding"
    embedding_dimensions: int = Field(default=1024, ge=64, le=4096)
    embedding_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
    embedding_batch_size: int = Field(default=10, ge=1, le=20)
    rerank_model: str = "qwen3.7-text-rerank"
    rerank_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    rerank_protocol: Literal["dashscope", "standard"] = "dashscope"
    # Explicit, verified gateway base URLs supporting strict JSON Schema.
    # Preserve unknown providers' JSON-object contract.
    json_schema_base_urls: list[str] = Field(default_factory=list)
    jev_model: str = "jev-1.13.0"
    jev_url: str = "https://api.typesafe.ai/v1/systemone"
    jev_timeout_seconds: float = Field(default=3.0, gt=0, le=15)
    # Empty disables fallback. This resolves its own model/provider binding;
    # it never reuses JEV/UEE credentials or the main conversation model.
    jev_fallback_model: str = "openai/qwen3.8-flash"
    jev_fallback_timeout_seconds: float = Field(default=4.0, gt=0, le=6)
    jev_memory_confidence: float = Field(default=0.65, ge=0, le=1)
    jev_task_confidence: float = Field(default=0.65, ge=0, le=1)
    provider_timeout_seconds: float = Field(default=20, gt=0, le=120)
    provider_trust_env: bool = False
    extraction_timeout_seconds: float = Field(default=90, gt=0, le=300)
    write_verify_timeout_seconds: float = Field(default=15, gt=0, le=60)
    compilation_timeout_seconds: float = Field(default=120, gt=0, le=600)
    wiki_organization_max_memories: int = Field(default=200, ge=1, le=2000)
    wiki_organization_max_concepts: int = Field(default=500, ge=1, le=5000)
    wiki_organization_max_calls: int = Field(default=400, ge=1, le=4000)
    worker_interval_seconds: float = Field(default=2, ge=0.1, le=300)
    worker_lease_seconds: int = Field(default=90, ge=10, le=600)
    max_attempts: int = Field(default=5, ge=1, le=10)
    source_chunk_chars: int = Field(default=1800, ge=200, le=8000)
    retrieval_limit: int = Field(default=12, ge=1, le=50)
    candidate_limit_per_kind: int = Field(default=40, ge=1, le=100)
    lexical_scan_limit: int = Field(default=1000, ge=50, le=5000)
    context_max_chars: int = Field(default=10000, ge=1000, le=40000)
    stable_context_max_chars: int = Field(default=3000, ge=0, le=10000)
    route_input_max_chars: int = Field(default=3000, ge=100, le=8000)
    rerank_max_documents: int = Field(default=24, ge=2, le=100)
    # A relevance score is model-specific, not an accuracy probability. Zero
    # disables filtering and retains the previous on-demand ranking policy.
    rerank_min_score: float = Field(default=0.5, ge=0, le=1)
    debug_retention_days: int = Field(default=14, ge=1, le=90)
    debug_snapshot_max_chars: int = Field(default=1200, ge=100, le=4000)
    embedding_price_per_million: float | None = None
    rerank_price_per_million: float | None = None
    jev_price_per_million: float | None = 0.042
    price_version: str = "2026-10-01"
    embedding_currency: str = "CNY"
    jev_currency: str = "USD"

    def enabled(self, feature: str, user_id: str | None = None) -> bool:
        if not bool(getattr(self, feature, False)):
            return False
        return not self.allowed_user_ids or bool(user_id and user_id in self.allowed_user_ids)


class OpenBoxConfig(BaseModel):
    """Unified configuration merging server settings and agent config."""

    assistant: AssistantConfig = Field(default_factory=AssistantConfig)

    # -- Server --
    host: str = "0.0.0.0"
    port: int = 8080
    debug: bool = False
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://localhost:3000"]
    )

    # -- Sandbox --
    sandbox_provider: Literal["docker", "wuying"] = "docker"
    sandbox_image: str = "openbox-sandbox:latest"
    container_name_prefix: str = "openbox-sandbox-"
    container_port_range: tuple[int, int] = (10000, 19999)
    action_server_port: int = 8000
    container_ready_timeout: int = 30
    container_ready_interval: float = 0.5

    @field_validator("sandbox_provider", mode="before")
    @classmethod
    def _normalize_sandbox_provider(cls, value):
        return value.strip().casefold() if isinstance(value, str) else value

    # -- WUYING cloud desktop (sandbox_provider="wuying") --
    # A long-lived Alibaba Cloud desktop running the action server, reached over
    # a tunnel. OpenBox never creates or destroys it.
    wuying_endpoint: str = "http://127.0.0.1:18000"
    wuying_api_key: str = ""                        # must match SESSION_API_KEY on the desktop
    wuying_desktop_id: str = ""                     # ecd-... , used by the desktop-view ticket API
    wuying_region_id: str = "cn-hangzhou"           # region the desktop lives in
    wuying_end_user_id: str = ""                    # Wuying end user the web view logs in as

    # -- WUYING per-user desktop provisioning (wuying_mode="per_user") --
    # "shared" keeps the single pre-provisioned desktop above; "per_user" makes
    # OpenBox create one ECD desktop + one convenience EndUser per user via the
    # ECD OpenAPI (ported from the bossip wuying-bridge integration).
    wuying_mode: Literal["shared", "per_user"] = "shared"
    # Routing is deliberately independent from provisioning mode so a release
    # can retain the proven shared execution path while per-desktop routing is
    # rolled out (or rolled back) without changing the desktop-view contract.
    wuying_routing: Literal["shared", "per_desktop"] = "shared"
    wuying_channel: Literal["direct", "ssh"] = "ssh"
    wuying_relay_host: str = ""
    wuying_relay_port: int = Field(default=2222, ge=1, le=65535)
    wuying_relay_user: str = "obxtunnel"
    wuying_relay_hostkey: str = ""                 # complete known_hosts line
    wuying_tunnel_bind: str = "172.17.0.1"
    wuying_tunnel_port_range: str = "18100-18999"
    wuying_channel_key: str = ""                   # 32-byte base64/hex encryption key
    internal_api_token: str = ""
    wuying_health_interval_sec: int = Field(default=30, ge=5, le=3600)
    wuying_image_id: str = ""                       # golden image; required in per_user mode —
                                                    # never fall back to a community image silently
    wuying_office_site_id: str = ""                 # ECD office site (workspace directory) id
    wuying_desktop_type: str = "eds.enterprise_office.6c12g"
    wuying_system_disk_size: int = 50               # GiB; v2 golden image target
    # No default on purpose: the policy group pins the session resolution (the
    # deployment standard is "OpenBox Personal 1080p"), and Alibaba's default
    # policy is resolution-adaptive — a desktop created with it drifts away
    # from what the agent screenshots. per_user provisioning refuses to create
    # desktops until this is set explicitly, like wuying_image_id.
    wuying_policy_group_id: str = ""
    wuying_charge_type: Literal["PostPaid", "PrePaid"] = "PostPaid"
    wuying_period: int = 1
    wuying_period_unit: Literal["Month", "Year"] = "Month"
    wuying_auto_pay: bool = True
    wuying_auto_renew: bool = False
    pool_max_unit_price_cny: float = Field(default=300.0, gt=0)
    pool_enabled: bool = False
    pool_auto_purchase: bool = False
    # Churn brake: once the ECD prewarm count exceeds this, automatic
    # purchasing latches off until an admin resumes it (0 disables the brake).
    pool_auto_purchase_pause_above: int = Field(default=10, ge=0, le=500)
    pool_target_prewarm: int = Field(default=5, ge=0, le=100)
    pool_max_purchases_per_tick: int = Field(default=1, ge=1, le=10)
    pool_max_purchases_per_day: int = Field(default=2, ge=1, le=100)
    pool_min_account_balance_multiple: float = Field(default=2.0, ge=1, le=100)
    pool_renew_before_days: int = Field(default=3, ge=1, le=30)
    pool_auto_renew: bool = False
    pool_assign_on_provision: bool = True
    pool_adopt_allowlist: str = ""
    fleet_snapshot_interval_sec: int = Field(default=600, ge=60, le=86400)
    fleet_channel_down_alert_sec: int = Field(default=600, ge=60, le=86400)
    wuying_password_salt: str = ""                  # per-deployment secret for derived EndUser passwords
    wuying_env_tag: str = "default"                 # openbox-env tag; isolates prod/dev sharing one account

    # -- Browser automation on the cloud desktop --
    # local=drive a headed Chrome on the cloud desktop over CDP; extension=drive
    # the user's own browser through the dev-browser relay; auto=prefer the
    # user's browser but fall back to the cloud one when it disconnects.
    browser_mode: str = "auto"
    browser_chrome_port: int = 9333                 # remote-debugging port of the desktop-local Chrome

    @model_validator(mode="after")
    def validate_wuying_billing(self) -> "OpenBoxConfig":
        if self.wuying_charge_type == "PrePaid" and not self.wuying_auto_pay:
            raise ProvisioningConfigError(
                "WUYING_AUTO_PAY must be true when WUYING_CHARGE_TYPE=PrePaid; "
                "otherwise Alibaba Cloud creates an unpaid order instead of a desktop"
            )
        allowed = {"Month": {1, 2, 3, 6}, "Year": {1, 2, 3, 4, 5}}
        if self.wuying_period not in allowed[self.wuying_period_unit]:
            values = ", ".join(str(v) for v in sorted(allowed[self.wuying_period_unit]))
            raise ProvisioningConfigError(
                f"WUYING_PERIOD must be one of {values} for {self.wuying_period_unit}"
            )
        return self

    # -- OSS asset transfer (browser -> OSS -> cloud desktop) --
    oss_bucket: str = ""                            # empty = OSS transfer disabled
    oss_region: str = "cn-hangzhou"
    oss_endpoint: str = ""                          # default oss-{region}.aliyuncs.com
    #: Per-user ceiling the resource centre reports; 0 = unlimited.
    oss_user_quota_bytes: int = 5 * 1024 * 1024 * 1024

    # -- Multi-user infrastructure --
    database_url: str = "postgresql+asyncpg://openbox:openbox@localhost:5432/openbox"
    db_pool_size: int = 10
    db_pool_overflow: int = 20
    redis_url: str = "redis://localhost:6379/0"
    blob_provider: str = "azure"
    blob_azure_connection_string: str = ""
    blob_azure_container: str = "ads-staging"
    blob_local_path: str = "/opt/openbox/blobs"
    gcs_bucket: str = ""

    # -- Deployment environment label (shown as a badge in the UI) --
    # "" / "prod" show nothing; "dev" and "staging" render a badge so testers
    # never mistake a test stack for the real product.
    app_env: Literal["", "dev", "staging", "prod"] = ""

    # -- Authentication / quotas --
    jwt_secret: str = ""
    jwt_access_expire_minutes: int = 15
    jwt_refresh_expire_days: int = 7
    max_containers_per_user: int = 5
    max_sessions_per_user: int = 200
    # Concurrent agent runs per user. One meant a second conversation could not
    # start while the first was still thinking — the common case of parking a
    # long task and working on something else was simply blocked.
    max_concurrent_agents: int = 5
    # Subagents at work at once in one Task tree (a root session and every
    # child below it). The depth cap alone let one step's parallel ``task``
    # calls grow to N³ paid children three levels down.
    max_active_subagents_per_tree: int = 10
    monthly_cost_limit: float = 50.0
    rate_limit_login: str = "5/minute"
    #: Self-service sign-up with a username and password. A single-tenant
    #: deployment (a partner's dedicated host) turns it off: its accounts are
    #: created by ops, and ``POST /api/auth/register`` answers 403.
    registration_enabled: bool = True
    rate_limit_api: str = "60/minute"

    # -- Logto OIDC (optional; local username/password still works when unset) --
    # The browser is a public PKCE client, so no client secret is stored here.
    logto_endpoint: str = ""                 # e.g. https://account.example.com
    logto_app_id: str = ""
    #: The Logto "Native" application the mobile app signs in with. A native
    #: client is public — it holds no secret — so it must be its own
    #: application, and its id is a second valid ID-token audience.
    logto_native_app_id: str = ""
    # Required only for a confidential app (Logto "Traditional Web"); a SPA /
    # Native app is a public client and leaves this empty.
    logto_app_secret: str = ""
    logto_issuer: str = ""                   # defaults to {endpoint}/oidc
    logto_jwks_uri: str = ""                 # defaults to {endpoint}/oidc/jwks
    logto_redirect_uri: str = "http://localhost:3000/callback"
    logto_post_logout_redirect_uri: str = "http://localhost:3000"

    # -- Public origin of this deployment (frontend + API on one host) --
    # Used to build OAuth redirect URIs and to send the browser back after a
    # third-party authorization round trip, e.g. https://ai.bossipai.com.cn
    public_base_url: str = ""
    # Optional dedicated master key for platform tokens; falls back to
    # WUYING_CHANNEL_KEY so existing deployments need no new secret.
    secrets_master_key: str = ""

    # -- Douyin open platform (授权中心 first provider; empty = hidden) --
    douyin_client_key: str = ""
    douyin_client_secret: str = ""
    # Must match the console's 授权回调地址 byte for byte; defaults to
    # {public_base_url}/api/platform-accounts/douyin/callback
    douyin_redirect_uri: str = ""

    # -- Cron (scheduled tasks) --
    # The Wuying deployment shares one cloud desktop across users, so the
    # global concurrency stays small; raise it per-deployment when the sandbox
    # provider can absorb more parallel agent loops.
    cron_max_concurrent_jobs: int = 2
    cron_max_concurrent_per_user: int = 2
    cron_max_jobs_per_user: int = 20
    cron_max_jobs_per_project: int = 10
    cron_min_interval_seconds: int = 300           # recurring jobs may not fire more often
    cron_max_task_prompt_length: int = 5000
    cron_timeout_seconds_min: int = 60
    cron_timeout_seconds_max: int = 7200
    cron_auto_disable_after: int = 10              # consecutive failures before auto-disable
    cron_missed_run_max_age_seconds: int = 6 * 3600  # older missed runs reschedule instead of replay
    cron_transcript_keep_per_job: int = 20         # newest run transcripts kept per job (30d cap on top)

    cron_default_locale: str = "zh-CN"             # injected-text language when the user never chose one

    # -- Skill store --
    # true: a published skill waits in the admin console's review queue before
    # the store shows it. false: publishing goes live immediately (the pre-
    # moderation behaviour) — delisting still applies, and a delisted skill
    # stays delisted when its author pushes a new version.
    skill_store_review: bool = True

    # -- Agent --
    model: str = DEFAULT_AGENT_MODEL
    partner_chat: PartnerChatConfig | None = Field(default=None, exclude=True)
    mcp_filter_model: str = ""
    # Next-step chips run on the model of the chat turn they follow.
    suggestion_variant: str = ""  # Empty selects the lowest supported effort for auxiliary calls.
    models: list[ModelConfig] = []
    provider: dict[str, ProviderConfig] = {}
    agent: dict[str, AgentOverride] = {}
    #: Which agent a new conversation starts in. Must be one a person can
    #: pick — see agent.default_agent_name, which falls back rather than
    #: stranding every new chat in an agent that cannot hold a conversation.
    default_agent: str | None = None
    permission: dict[str, Any] = {}
    mcp: dict[str, McpServerConfig] = {}
    skills: SkillsConfig = SkillsConfig()
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    tool_exposure: ToolExposureConfig = ToolExposureConfig()
    agent_tuning: AgentTuningConfig = Field(default_factory=AgentTuningConfig)
    image_generation: ImageGenerationConfig = ImageGenerationConfig()
    video_generation: VideoGenerationConfig = VideoGenerationConfig()
    video_transcription: VideoTranscriptionConfig = VideoTranscriptionConfig()
    voice_input: VoiceInputConfig = VoiceInputConfig()
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    video_compose: VideoComposeConfig = VideoComposeConfig()
    video_analysis: VideoAnalysisConfig = VideoAnalysisConfig()
    hot_trends: HotTrendsConfig = HotTrendsConfig()
    desktop_publish: DesktopPublishConfig = DesktopPublishConfig()
    compaction: CompactionConfig = CompactionConfig()
    instructions: list[str] = []
    #: Composer tier presets (deep/pro/fast, high/medium/low). See
    #: ChatTierConfig; validated below against the catalogues they point at
    #: so a typo fails at startup instead of as a refused submit.
    model_tiers: ModelTiersConfig = ModelTiersConfig()

    @model_validator(mode="after")
    def _check_model_tiers(self):
        if self.model_tiers.product_chat:
            tiers = []
            models = list(self.models)
            known = {model.id for model in models}
            for tier, model, variant, output_limit, context_limit, channel in PRODUCT_CHAT_TIERS:
                tiers.append(ChatTierConfig(tier=tier, model=model, variant=variant))
                if model not in known:
                    models.append(ModelConfig(id=model, vision=True, max_tokens=output_limit,
                                              context_limit=context_limit, channel=channel))
            self.models = models
            self.model_tiers.chat = tiers
            self.model = tiers[0].model
        chat_ids = {m.id for m in self.models} or {self.model}
        for row in self.model_tiers.chat:
            if not self.model_tiers.product_chat and row.tier not in {"high", "medium", "low"}:
                raise ValueError(f"model_tiers.chat[{row.tier}] requires the product chat presets")
            if row.model not in chat_ids:
                raise ValueError(
                    f"model_tiers.chat[{row.tier}] names {row.model!r}, "
                    f"which is not a declared model: {sorted(chat_ids)}"
                )
        video = self.video_generation
        declared = {m.id: m for m in video.models}
        allowed = set(video.allowed_models or [])
        if self.model_tiers.product_video:
            from core.model_tiers import PRODUCT_DEFAULT_VIDEO_TIER, PRODUCT_VIDEO_PRESETS

            presets = []
            for tier, label, pairs, default in PRODUCT_VIDEO_PRESETS:
                offered = {
                    res: model for res, model in pairs
                    if model in declared and model not in video.hidden_models
                    and (not allowed or model in allowed)
                    and (not declared[model].resolutions or res in declared[model].resolutions)
                }
                if offered:
                    resolution = default if default in offered else next(iter(offered))
                    model = offered[resolution]
                    presets.append(VideoTierConfig(
                        tier=tier, model=model, label=label, resolutions=list(offered), resolution=resolution,
                        models_by_resolution={res: target for res, target in offered.items() if target != model},
                    ))
            self.model_tiers.video = presets
            public_models = {row.model_for(res) for row in presets for res in row.resolutions}
            video.hidden_models = list(dict.fromkeys([*video.hidden_models, *(model for model in declared
                                                                              if model not in public_models)]))
            if presets:
                default = (next((row for row in presets if row.tier == PRODUCT_DEFAULT_VIDEO_TIER), None)
                           or next((row for row in presets if row.model == video.model), presets[0]))
                video.model, video.default_resolution = default.model, default.resolution
        for row in self.model_tiers.video:
            if row.models_by_resolution.keys() - set(row.resolutions):
                raise ValueError(f"model_tiers.video[{row.tier}] overrides a resolution it does not offer")
            if declared:
                entry = declared.get(row.model)
                if entry is None:
                    raise ValueError(
                        f"model_tiers.video[{row.tier}] names {row.model!r}, "
                        f"which is not a declared video model: {sorted(declared)}"
                    )
                for res in row.resolutions:
                    target = row.model_for(res)
                    model_entry = declared.get(target)
                    if model_entry is None or (allowed and target not in allowed):
                        raise ValueError(f"model_tiers.video[{row.tier}] uses unavailable model {target!r} at {res!r}")
                    if model_entry.resolutions and res not in model_entry.resolutions:
                        raise ValueError(
                            f"model_tiers.video[{row.tier}] offers {res!r} on "
                            f"{target!r}, which declares {model_entry.resolutions}"
                        )
                offered = row.resolutions or entry.resolutions
                if row.resolution and offered and row.resolution not in offered:
                    raise ValueError(
                        f"model_tiers.video[{row.tier}] defaults to {row.resolution!r}; "
                        f"the tier offers {offered}"
                    )
            elif row.model != video.model:
                raise ValueError(
                    f"model_tiers.video[{row.tier}] names {row.model!r}, "
                    f"but only {video.model!r} is configured"
                )
            if allowed and row.model not in allowed:
                raise ValueError(
                    f"model_tiers.video[{row.tier}] names {row.model!r}, "
                    f"which allowed_models excludes"
                )
        return self


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_config: OpenBoxConfig | None = None


# ---------------------------------------------------------------------------
# Config file discovery
# ---------------------------------------------------------------------------

def _discovery_enabled() -> bool:
    """``OPENBOX_CONFIG_DISCOVERY=off`` skips the global and project files.

    The test session sets it (tests/conftest.py) so that a developer's private
    ``backend/openbox.json`` or ``~/.config/openbox/openbox.json`` never decides a
    test; an explicit ``OPENBOX_CONFIG`` path is still read."""
    return os.environ.get("OPENBOX_CONFIG_DISCOVERY", "").strip().lower() not in {"off", "0", "false", "no"}


def _find_config_files() -> list[Path]:
    """Find config files in priority order (later overrides earlier)."""
    candidates: list[Path] = []

    if _discovery_enabled():
        # 1. Global config
        config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))

        # Prefer openbox, fall back to openagent
        global_path_new = Path(config_home) / "openbox" / "openbox.json"
        global_path_old = Path(config_home) / "openagent" / "openagent.json"
        if global_path_new.exists():
            candidates.append(global_path_new)
        elif global_path_old.exists():
            candidates.append(global_path_old)

        # 2. Project-level config (current directory)
        cwd = Path.cwd()
        for name in ["openbox.json", "openbox.jsonc", "openagent.json", "openagent.jsonc"]:
            project_path = cwd / name
            if project_path.exists():
                candidates.append(project_path)
                break

    # 3. Custom via environment variable (prefer OPENBOX_CONFIG, fall back to OPENAGENT_CONFIG)
    custom = os.environ.get("OPENBOX_CONFIG") or os.environ.get("OPENAGENT_CONFIG")
    if custom and Path(custom).exists():
        candidates.append(Path(custom))

    return candidates


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def _strip_json_comments(text: str) -> str:
    """Strip // and /* */ comments from JSON, respecting quoted strings."""
    result = []
    i = 0
    n = len(text)
    while i < n:
        # String literal: copy verbatim
        if text[i] == '"':
            result.append('"')
            i += 1
            while i < n:
                ch = text[i]
                result.append(ch)
                i += 1
                if ch == '\\' and i < n:
                    result.append(text[i])
                    i += 1
                elif ch == '"':
                    break
        # Line comment
        elif text[i:i+2] == '//':
            while i < n and text[i] != '\n':
                i += 1
        # Block comment
        elif text[i:i+2] == '/*':
            i += 2
            while i < n and text[i-1:i+1] != '*/':
                i += 1
            i += 1
        else:
            result.append(text[i])
            i += 1
    return ''.join(result)


def _load_json(path: Path) -> dict:
    """Load JSON with comment stripping (supports // and /* */ in any .json/.jsonc)."""
    content = path.read_text(encoding="utf-8")
    content = _strip_json_comments(content)
    return json.loads(content)


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep merge two dicts, override wins for conflicts."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _resolve_env_vars(data: Any) -> Any:
    """Resolve {env:VAR_NAME} placeholders in config values."""
    if isinstance(data, str):
        import re

        def replacer(m):
            var_name = m.group(1)
            return os.environ.get(var_name, "")

        return re.sub(r"\{env:(\w+)\}", replacer, data)
    elif isinstance(data, dict):
        return {k: _resolve_env_vars(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [_resolve_env_vars(v) for v in data]
    return data


# ---------------------------------------------------------------------------
# Environment variable overrides for server fields
# ---------------------------------------------------------------------------

def _apply_env_overrides(data: dict) -> dict:
    """Apply environment variable overrides for server/sandbox/agent fields."""
    # Server & sandbox
    env_map = {
        "host": "HOST",
        "port": "PORT",
        "debug": "DEBUG",
        "sandbox_provider": "SANDBOX_PROVIDER",
        "sandbox_image": "SANDBOX_IMAGE",
        "container_name_prefix": "CONTAINER_NAME_PREFIX",
        "wuying_endpoint": "WUYING_ENDPOINT",
        "wuying_api_key": "WUYING_API_KEY",
        "wuying_desktop_id": "WUYING_DESKTOP_ID",
        "wuying_region_id": "WUYING_REGION_ID",
        "wuying_end_user_id": "WUYING_END_USER_ID",
        "wuying_mode": "WUYING_MODE",
        "wuying_routing": "WUYING_ROUTING",
        "wuying_channel": "WUYING_CHANNEL",
        "wuying_relay_host": "WUYING_RELAY_HOST",
        "wuying_relay_port": "WUYING_RELAY_PORT",
        "wuying_relay_user": "WUYING_RELAY_USER",
        "wuying_relay_hostkey": "WUYING_RELAY_HOSTKEY",
        "wuying_tunnel_bind": "WUYING_TUNNEL_BIND",
        "wuying_tunnel_port_range": "WUYING_TUNNEL_PORT_RANGE",
        "wuying_channel_key": "WUYING_CHANNEL_KEY",
        "internal_api_token": "INTERNAL_API_TOKEN",
        "wuying_health_interval_sec": "WUYING_HEALTH_INTERVAL_SEC",
        "wuying_image_id": "WUYING_IMAGE_ID",
        "wuying_office_site_id": "WUYING_OFFICE_SITE_ID",
        "wuying_desktop_type": "WUYING_DESKTOP_TYPE",
        "wuying_system_disk_size": "WUYING_SYSTEM_DISK_SIZE",
        "wuying_policy_group_id": "WUYING_POLICY_GROUP_ID",
        "wuying_charge_type": "WUYING_CHARGE_TYPE",
        "wuying_period": "WUYING_PERIOD",
        "wuying_period_unit": "WUYING_PERIOD_UNIT",
        "wuying_auto_pay": "WUYING_AUTO_PAY",
        "wuying_auto_renew": "WUYING_AUTO_RENEW",
        "pool_max_unit_price_cny": "POOL_MAX_UNIT_PRICE_CNY",
        "pool_enabled": "POOL_ENABLED",
        "pool_auto_purchase": "POOL_AUTO_PURCHASE",
        "pool_auto_purchase_pause_above": "POOL_AUTO_PURCHASE_PAUSE_ABOVE",
        "pool_target_prewarm": "POOL_TARGET_PREWARM",
        "pool_max_purchases_per_tick": "POOL_MAX_PURCHASES_PER_TICK",
        "pool_max_purchases_per_day": "POOL_MAX_PURCHASES_PER_DAY",
        "pool_min_account_balance_multiple": "POOL_MIN_ACCOUNT_BALANCE_MULTIPLE",
        "pool_renew_before_days": "POOL_RENEW_BEFORE_DAYS",
        "pool_auto_renew": "POOL_AUTO_RENEW",
        "pool_assign_on_provision": "POOL_ASSIGN_ON_PROVISION",
        "pool_adopt_allowlist": "POOL_ADOPT_ALLOWLIST",
        "fleet_snapshot_interval_sec": "FLEET_SNAPSHOT_INTERVAL_SEC",
        "fleet_channel_down_alert_sec": "FLEET_CHANNEL_DOWN_ALERT_SEC",
        "wuying_password_salt": "WUYING_PASSWORD_SALT",
        "wuying_env_tag": "WUYING_ENV_TAG",
        "browser_mode": "BROWSER_MODE",
        "browser_chrome_port": "BROWSER_CHROME_PORT",
        "oss_bucket": "OSS_BUCKET",
        "oss_region": "OSS_REGION",
        "oss_endpoint": "OSS_ENDPOINT",
        "oss_user_quota_bytes": "OSS_USER_QUOTA_BYTES",
        "database_url": "DATABASE_URL",
        "db_pool_size": "DB_POOL_SIZE",
        "db_pool_overflow": "DB_POOL_OVERFLOW",
        "redis_url": "REDIS_URL",
        "blob_provider": "BLOB_PROVIDER",
        "blob_azure_connection_string": "BLOB_AZURE_CONNECTION_STRING",
        "blob_azure_container": "BLOB_AZURE_CONTAINER",
        "blob_local_path": "BLOB_LOCAL_PATH",
        "gcs_bucket": "GCS_BUCKET",
        "app_env": "APP_ENV",
        "jwt_secret": "JWT_SECRET",
        "jwt_access_expire_minutes": "JWT_ACCESS_EXPIRE_MINUTES",
        "jwt_refresh_expire_days": "JWT_REFRESH_EXPIRE_DAYS",
        "max_containers_per_user": "MAX_CONTAINERS_PER_USER",
        "max_sessions_per_user": "MAX_SESSIONS_PER_USER",
        "max_concurrent_agents": "MAX_CONCURRENT_AGENTS",
        "max_active_subagents_per_tree": "MAX_ACTIVE_SUBAGENTS_PER_TREE",
        "monthly_cost_limit": "MONTHLY_COST_LIMIT",
        "rate_limit_login": "RATE_LIMIT_LOGIN",
        "registration_enabled": "REGISTRATION_ENABLED",
        "rate_limit_api": "RATE_LIMIT_API",
        "logto_endpoint": "LOGTO_ENDPOINT",
        "logto_app_id": "LOGTO_APP_ID",
        "logto_native_app_id": "LOGTO_NATIVE_APP_ID",
        "logto_app_secret": "LOGTO_APP_SECRET",
        "logto_issuer": "LOGTO_ISSUER",
        "logto_jwks_uri": "LOGTO_JWKS_URI",
        "logto_redirect_uri": "LOGTO_REDIRECT_URI",
        "logto_post_logout_redirect_uri": "LOGTO_POST_LOGOUT_REDIRECT_URI",
        "public_base_url": "PUBLIC_BASE_URL",
        "secrets_master_key": "SECRETS_MASTER_KEY",
        "douyin_client_key": "DOUYIN_CLIENT_KEY",
        "douyin_client_secret": "DOUYIN_CLIENT_SECRET",
        "douyin_redirect_uri": "DOUYIN_REDIRECT_URI",
        "skill_store_review": "SKILL_STORE_REVIEW",
    }
    for field_name, env_var in env_map.items():
        value = os.environ.get(env_var)
        if value is not None:
            if field_name == "sandbox_provider" and not value.strip():
                continue
            if field_name == "port":
                data[field_name] = int(value)
            elif field_name in {"db_pool_size", "db_pool_overflow", "jwt_access_expire_minutes",
                                "jwt_refresh_expire_days", "max_containers_per_user", "max_sessions_per_user",
                                "max_concurrent_agents", "max_active_subagents_per_tree",
                                "browser_chrome_port",
                                "oss_user_quota_bytes", "wuying_system_disk_size",
                                "wuying_period", "pool_target_prewarm",
                                "pool_auto_purchase_pause_above",
                                "pool_max_purchases_per_tick", "pool_max_purchases_per_day",
                                "pool_renew_before_days", "fleet_snapshot_interval_sec",
                                "fleet_channel_down_alert_sec"}:
                data[field_name] = int(value)
            elif field_name in {"monthly_cost_limit", "pool_max_unit_price_cny",
                                "pool_min_account_balance_multiple"}:
                data[field_name] = float(value)
            elif field_name in {"debug", "wuying_auto_pay", "wuying_auto_renew",
                                "pool_enabled", "pool_auto_purchase",
                                "pool_auto_renew", "pool_assign_on_provision",
                                "skill_store_review"}:
                data[field_name] = value.lower() == "true"
            else:
                data[field_name] = value

    tiers = data.setdefault("model_tiers", {})
    partner_product_chat = os.environ.get("OPENBOX_PRODUCT_CHAT_TIERS")
    partner_product_chat = (tiers.get("product_chat", False) if partner_product_chat is None
                            else partner_product_chat.lower() == "true")
    partner_model = os.environ.get("OPENBOX_MODEL") or data.get("model", DEFAULT_AGENT_MODEL)
    partner_models = list(data.get("models") or [])
    if partner_product_chat:
        partner_model = PRODUCT_CHAT_MODEL
        declared = {model.get("id") for model in partner_models}
        partner_models.extend({"id": model} for model in PARTNER_LEGACY_CHAT_MODELS if model not in declared)
    data["partner_chat"] = {"model": partner_model, "models": partner_models, "product_chat": partner_product_chat}

    # Product chat has one server-owned route. The API-key contract resolves
    # against the deployment settings captured above.
    data["model"] = PRODUCT_CHAT_MODEL
    tiers["product_chat"] = True
    tiers.pop("chat", None)

    # Provider: OPENBOX_API_KEY / OPENBOX_BASE_URL apply to the active model's provider
    api_key = os.environ.get("OPENBOX_API_KEY")
    base_url = os.environ.get("OPENBOX_BASE_URL")
    if api_key or base_url:
        model = next((row for row in data.get("models", []) if row.get("id") == PRODUCT_CHAT_MODEL), {})
        provider_name = model.get("provider") or PRODUCT_CHAT_MODEL.split("/", 1)[0]
        providers = data.setdefault("provider", {})
        provider_cfg = providers.setdefault(provider_name, {})
        if api_key:
            provider_cfg["api_key"] = api_key
        if base_url:
            provider_cfg["base_url"] = base_url

    # Tool exposure has its own nested config. Keep environment overrides
    # explicit rather than inventing a generic nested-key parser that could
    # accidentally accept misspelled security settings.
    exposure_mode = os.environ.get("OPENBOX_TOOL_EXPOSURE_MODE")
    allow_emergency = os.environ.get("OPENBOX_ALLOW_EMERGENCY_EAGER")
    if exposure_mode or allow_emergency is not None:
        exposure = data.setdefault("tool_exposure", {})
        if exposure_mode:
            exposure["mode"] = exposure_mode
        if allow_emergency is not None:
            exposure["allow_emergency_eager"] = allow_emergency.lower() == "true"

    for section, model, prefix in (
        ("memory", MemoryConfig, "MEMORY_"),
        ("voice", VoiceConfig, "VOICE_"),
        ("agent_tuning", AgentTuningConfig, "AGENT_TUNING_"),
    ):
        overrides = _prefixed_overrides(model, prefix)
        if overrides:
            data[section] = _deep_merge(data.get(section, {}), overrides)
    rollout = _agent_tuning_rollout_overrides()
    if rollout:
        data["agent_tuning"] = _deep_merge(data.get("agent_tuning", {}), {"rollout": rollout})

    runninghub_enabled = os.getenv("RUNNINGHUB_VIDEO_ENABLED")
    if runninghub_enabled is not None:
        if runninghub_enabled.lower() not in {"true", "false", "1", "0"}:
            raise ValueError("RUNNINGHUB_VIDEO_ENABLED must be a boolean")
        data.setdefault("video_generation", {})["runninghub_enabled"] = runninghub_enabled.lower() in {"true", "1"}

    comfy_url, comfy_token = os.getenv("COMFYUI_API_URL"), os.getenv("COMFYUI_API_TOKEN")
    token_file = os.getenv("COMFYUI_API_TOKEN_FILE")
    if comfy_url and token_file and not comfy_token:
        comfy_token = Path(token_file).expanduser().read_text().strip()
        if not comfy_token:
            raise ValueError("COMFYUI_API_TOKEN_FILE is empty")
    pool = {}
    pool_file = os.getenv("COMFYUI_WORKERS_FILE")
    if pool_file:
        workers = json.loads(Path(pool_file).expanduser().read_text())
        if not isinstance(workers, list) or not workers:
            raise ValueError("COMFYUI_WORKERS_FILE must contain a nonempty worker list")
        endpoints = set()
        for worker in workers:
            name = "comfyui-worker-" + worker["id"]
            endpoint = worker["url"].rstrip("/")
            token = Path(worker["token_file"]).expanduser().read_text().strip()
            if not token or not worker["id"] or name in pool or endpoint in endpoints:
                raise ValueError("Each ComfyUI worker requires a token and a unique ID and endpoint")
            endpoints.add(endpoint)
            pool[name] = {"base_url": endpoint, "api_key": token,
                          "options": {"h3_workbench_worker": True, "tls_ca_file": worker.get("ca_file")}}
    if (comfy_url and comfy_token) or pool:
        comfy_model = "ComfyUI-MiniMax-H3"
        video = data.setdefault("video_generation", {})
        providers = data.setdefault("provider", {})
        if comfy_url and comfy_token:
            ca_file = os.getenv("COMFYUI_CA_FILE")
            providers["comfyui-local"] = {"base_url": comfy_url, "api_key": comfy_token,
                "options": {"tls_ca_file": str(Path(ca_file).expanduser())} if ca_file else {}}
        else:
            first = next(iter(pool.values()))
            providers["comfyui-local"] = {**first, "options": {"tls_ca_file": first["options"]["tls_ca_file"]}}
        if pool:
            providers.update(pool)
            providers["comfyui-local"]["options"]["workers"] = list(pool)
        supported = ["480p", "720p", "768p"]
        resolutions = os.getenv("COMFYUI_VIDEO_RESOLUTIONS", ",".join(supported)).split(",")
        resolutions = [r.strip() for r in resolutions]
        default_resolution = os.getenv("COMFYUI_VIDEO_DEFAULT_RESOLUTION", "720p")
        if not set(resolutions).issubset(supported) or default_resolution not in resolutions:
            raise ValueError("Invalid ComfyUI video resolutions or default")
        models = video.setdefault("models", [])
        if not any(model.get("id") == comfy_model for model in models):
            models.append({
                "id": comfy_model, "name": "ComfyUI MiniMax H3", "channel": "comfyui",
                "provider": "comfyui-local", "resolutions": resolutions,
                "ratios": ["9:16", "16:9"], "duration_range": [2, 15], "max_duration_seconds": 15,
                "supports_smart_duration": False, "supports_reference_video": True, "supports_reference_audio": True,
                "supports_first_last_frame": True, "supports_seed": True,
            })
        if (os.getenv("COMFYUI_VIDEO_FAST_TIER") or "").lower() in {"true", "1"}:
            fast_tier = {"tier": "fast", "model": comfy_model, "label": "",
                         "description": "", "resolution": default_resolution, "resolutions": resolutions}
            model_tiers = data.setdefault("model_tiers", {})
            tiers = model_tiers.get("video", [])
            model_tiers["video"] = [
                fast_tier if row.get("tier") == "fast" else row for row in tiers
            ]
            if not any(row.get("tier") == "fast" for row in tiers):
                model_tiers["video"].append(fast_tier)
            allowed_models = video.get("allowed_models")
            if allowed_models and comfy_model not in allowed_models:
                video["allowed_models"] = [*allowed_models, comfy_model]
            if not video.get("runninghub_enabled", True) and any(
                row.get("id") == video.get("model") and row.get("channel") == "runninghub"
                for row in models
            ):
                video["model"] = comfy_model
                video["default_resolution"] = default_resolution

    return data


def _prefixed_overrides(model: type[BaseModel], prefix: str) -> dict:
    """``<PREFIX><FIELD>`` environment values for one flat config section."""
    overrides = {}
    for name, definition in model.model_fields.items():
        raw = os.environ.get(prefix + name.upper())
        if raw is None:
            continue
        if definition.annotation is bool:
            if raw.lower() not in {"true", "false", "1", "0"}:
                raise ValueError(f"{prefix}{name.upper()} must be a boolean")
            overrides[name] = raw.lower() in {"true", "1"}
        elif definition.annotation == list[str]:
            overrides[name] = [item.strip() for item in raw.split(",") if item.strip()]
            if model is AgentTuningConfig and name == "workspaces" and not overrides[name]:
                raise ValueError("AGENT_TUNING_WORKSPACES must list at least one workspace when set")
        else:
            overrides[name] = raw
    return overrides


def _agent_tuning_rollout_overrides() -> dict:
    """``agent_tuning.rollout`` entries from ``AGENT_TUNING_ROLLOUT_<SWITCH>`` variables.

    The value is ``all`` or a comma-separated list, as for
    ``AGENT_TUNING_WORKSPACES``. Unknown switches and empty lists are rejected
    by AgentTuningConfig, as they are in a config file.
    """
    prefix = "AGENT_TUNING_ROLLOUT"
    if prefix in os.environ:
        raise ValueError(f"{prefix} is not read; set {prefix}_<SWITCH> for each switch")
    entries = {}
    for key, raw in os.environ.items():
        if key.startswith(prefix + "_"):
            value = raw.strip()
            entries[key[len(prefix) + 1:].lower()] = (
                "all" if value.casefold() == "all" else [item.strip() for item in value.split(",") if item.strip()])
    return entries


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def load_config() -> OpenBoxConfig:
    """Load and merge all config files."""
    merged: dict = {}

    for path in _find_config_files():
        try:
            data = _load_json(path)
            merged = _deep_merge(merged, data)
            log.info(f"Loaded config from {path}")
        except Exception as e:
            log.warning(f"Failed to load config {path}: {e}")

    # Apply inline config from environment (prefer OPENBOX_, fall back to OPENAGENT_)
    inline = os.environ.get("OPENBOX_CONFIG_CONTENT") or os.environ.get("OPENAGENT_CONFIG_CONTENT")
    if inline:
        try:
            data = json.loads(inline)
            merged = _deep_merge(merged, data)
        except Exception as e:
            log.warning(f"Failed to parse inline config content: {e}")

    # Resolve environment variables
    merged = _resolve_env_vars(merged)

    # Apply env var overrides for server fields
    merged = _apply_env_overrides(merged)

    return OpenBoxConfig(**merged)


def get_config() -> OpenBoxConfig:
    """Get the current config (loads on first access). Works both sync and async."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def reload_config() -> OpenBoxConfig:
    """Force reload config."""
    global _config
    _config = None
    _config = load_config()
    return _config
