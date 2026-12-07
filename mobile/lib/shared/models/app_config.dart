import 'json.dart';

/// Mirrors `ModelInfo` / `AppConfig` (`GET /api/agent/config`,
/// frontend-v2 `shared/types/api.ts:228-248`).
class ModelInfo {
  const ModelInfo({
    required this.id,
    required this.name,
    this.provider,
    this.maxTokens,
    this.contextLimit,
    this.vision = false,
    this.variants = const [],
    this.defaultVariant,
    this.compaction,
  });

  factory ModelInfo.fromJson(Map<String, dynamic> json) => ModelInfo(
    id: asString(json['id']) ?? '',
    name: asString(json['name']) ?? asString(json['id']) ?? '',
    provider: asString(json['provider']),
    maxTokens: asInt(json['max_tokens']),
    contextLimit: asInt(json['context_limit']),
    vision: asBool(json['vision']) ?? false,
    variants: [for (final v in asList(json['variants'])) ?asString(v)],
    defaultVariant: asString(json['default_variant']),
    compaction: json['compaction'] is Map<String, dynamic>
        ? ContextCompaction.fromJson(json['compaction'] as Map<String, dynamic>)
        : null,
  );

  final String id;
  final String name;
  final String? provider;
  final int? maxTokens;
  final int? contextLimit;
  final bool vision;

  /// Reasoning strengths this model accepts, in display order. Empty means
  /// the route owns the effort and the picker stays hidden.
  final List<String> variants;

  /// Effective strength when the conversation does not override it.
  final String? defaultVariant;
  final ContextCompaction? compaction;
}

/// Server-resolved ceilings use the same output/reasoning reserve as the loop.
class ContextCompaction {
  const ContextCompaction({
    required this.enabled,
    this.threshold,
    this.variants = const {},
  });

  factory ContextCompaction.fromJson(Map<String, dynamic> json) =>
      ContextCompaction(
        enabled: asBool(json['enabled']) ?? false,
        threshold: asInt(json['threshold']),
        variants: {
          for (final entry in asMap(json['variants']).entries)
            if (asInt(entry.value) case final int value) entry.key: value,
        },
      );

  final bool enabled;
  final int? threshold;
  final Map<String, int> variants;

  int? thresholdFor(String? variant) {
    if (!enabled) return null;
    final value = variants[variant] ?? threshold;
    return value != null && value > 0 ? value : null;
  }
}

/// A video model the composer can generate with (web `VideoModelInfo`).
///
/// The tiers are per model and not interchangeable: one renders 480p only,
/// another names its tiers 768P and 2K. The backend refuses a mismatch, so
/// the picker offers each model only what that model published.
class VideoModelInfo {
  const VideoModelInfo({
    required this.id,
    required this.name,
    this.tier,
    this.resolutions = const [],
  });

  factory VideoModelInfo.fromJson(Map<String, dynamic> json) => VideoModelInfo(
    id: asString(json['id']) ?? '',
    name: asString(json['name']) ?? asString(json['id']) ?? '',
    tier: asString(json['tier']),
    resolutions: [for (final r in asList(json['resolutions'])) ?asString(r)],
  );

  final String id;
  final String name;

  /// Free-text price tier, so an expensive switch is visible before it happens.
  final String? tier;

  /// Resolution tiers this model offers, in display order.
  final List<String> resolutions;
}

/// One chat tier (web `ChatTierRow`): the deployment resolves it to a model
/// and a reasoning strength, and the picker shows only the tier.
class ChatTierRow {
  const ChatTierRow({
    required this.tier,
    required this.model,
    this.variant,
    this.inputPrice,
    this.outputPrice,
  });

  factory ChatTierRow.fromJson(Map<String, dynamic> json) => ChatTierRow(
    tier: asString(json['tier']) ?? '',
    model: asString(json['model']) ?? '',
    variant: asString(json['variant']),
    inputPrice: asString(asMap(json['prices'])['input']),
    outputPrice: asString(asMap(json['prices'])['output']),
  );

  /// `high` | `medium` | `low`.
  final String tier;
  final String model;

  /// Strength sent with the tier; null keeps the model default.
  final String? variant;
  final String? inputPrice;
  final String? outputPrice;
}

/// One video tier (web `VideoTierRow`): a model, what to call it, and the
/// resolutions the person may pick inside it, each with its per-second price
/// when the rate table knows one.
class VideoTierRow {
  const VideoTierRow({
    required this.tier,
    required this.model,
    this.label = '',
    this.description = '',
    this.resolutions = const [],
    this.resolution = '',
    this.prices = const {},
    this.qualities = const {},
    this.modelsByResolution = const {},
    this.currency = '',
  });

  factory VideoTierRow.fromJson(Map<String, dynamic> json) => VideoTierRow(
    tier: asString(json['tier']) ?? '',
    model: asString(json['model']) ?? '',
    label: asString(json['label']) ?? '',
    description: asString(json['description']) ?? '',
    resolutions: [for (final r in asList(json['resolutions'])) ?asString(r)],
    resolution: asString(json['resolution']) ?? '',
    prices: {
      for (final entry in asMap(json['prices']).entries)
        if (asString(entry.value) case final String price) entry.key: price,
    },
    qualities: {
      for (final entry in asMap(json['qualities']).entries)
        if (asString(entry.value) case final String quality) entry.key: quality,
    },
    modelsByResolution: {
      for (final entry in asMap(json['models_by_resolution']).entries)
        if (asString(entry.value) case final String model) entry.key: model,
    },
    currency: asString(json['currency']) ?? '',
  );

  final String tier;
  final String model;

  /// Deployment wording; empty falls back to the UI's high/medium/low.
  final String label;
  final String description;

  /// Resolutions offered inside the tier, in display order.
  final List<String> resolutions;

  /// The tier's default resolution.
  final String resolution;

  /// Credits per second by resolution; a missing key means unpriced.
  final Map<String, String> prices;
  final Map<String, String> qualities;
  final Map<String, String> modelsByResolution;
  final String currency;

  String modelFor(String resolution) => modelsByResolution[resolution] ?? model;
}

/// Tier presets (web `ModelTiers`). Empty lists mean the deployment shows
/// the full pickers.
class ModelTiers {
  const ModelTiers({
    this.chat = const [],
    this.video = const [],
    this.productChat = false,
    this.productVideo = false,
  });

  factory ModelTiers.fromJson(Map<String, dynamic> json) => ModelTiers(
    productChat: json['product_chat'] == true,
    productVideo: json['product_video'] == true,
    chat: asList(json['chat'])
        .whereType<Map<String, dynamic>>()
        .map(ChatTierRow.fromJson)
        .where((row) => row.tier.isNotEmpty && row.model.isNotEmpty)
        .toList(),
    video: asList(json['video'])
        .whereType<Map<String, dynamic>>()
        .map(VideoTierRow.fromJson)
        .where((row) => row.tier.isNotEmpty && row.model.isNotEmpty)
        .toList(),
  );

  final List<ChatTierRow> chat;
  final List<VideoTierRow> video;
  final bool productChat;
  final bool productVideo;
}

class ImageProviderOption {
  const ImageProviderOption({
    required this.id,
    required this.name,
    required this.available,
  });
  factory ImageProviderOption.fromJson(Map<String, dynamic> json) =>
      ImageProviderOption(
        id: asString(json['id']) ?? '',
        name: asString(json['name']) ?? '',
        available: asBool(json['available']) ?? false,
      );
  final String id;
  final String name;
  final bool available;
}

class AppConfig {
  const AppConfig({
    required this.models,
    this.videoModels = const [],
    this.imageProviders = const [],
    this.defaultModel = '',
    this.defaultVideoModel = '',
    this.defaultVideoResolution = '',
    this.defaultAgent = 'build',
    this.modelTiers = const ModelTiers(),
    this.voiceEnabled = false,
    this.voiceInputEnabled = false,
  });

  factory AppConfig.fromJson(Map<String, dynamic> json) => AppConfig(
    models: asList(
      json['models'],
    ).whereType<Map<String, dynamic>>().map(ModelInfo.fromJson).toList(),
    videoModels: asList(
      json['video_models'],
    ).whereType<Map<String, dynamic>>().map(VideoModelInfo.fromJson).toList(),
    defaultModel: asString(json['default_model']) ?? '',
    imageProviders: asList(json['image_providers'])
        .whereType<Map<String, dynamic>>()
        .map(ImageProviderOption.fromJson)
        .where((option) => option.id.isNotEmpty)
        .toList(),
    defaultVideoModel: asString(json['default_video_model']) ?? '',
    defaultVideoResolution: asString(json['default_video_resolution']) ?? '',
    defaultAgent: asString(json['default_agent']) ?? 'build',
    modelTiers: json['model_tiers'] is Map<String, dynamic>
        ? ModelTiers.fromJson(json['model_tiers'] as Map<String, dynamic>)
        : const ModelTiers(),
    voiceEnabled: asBool(json['voice_enabled']) ?? false,
    voiceInputEnabled: asBool(json['voice_input_enabled']) ?? false,
  );

  final List<ModelInfo> models;
  final List<VideoModelInfo> videoModels;
  final List<ImageProviderOption> imageProviders;
  final String defaultModel;
  final String defaultVideoModel;
  final String defaultVideoResolution;
  final String defaultAgent;
  final ModelTiers modelTiers;

  /// The deployment can take voice calls with the personal assistant
  /// (`voice_enabled`). Absent means an older backend: no call entry.
  final bool voiceEnabled;
  final bool voiceInputEnabled;

  VideoModelInfo? videoById(String id) {
    for (final m in videoModels) {
      if (m.id == id) return m;
    }
    return null;
  }

  ModelInfo? byId(String id) {
    for (final m in models) {
      if (m.id == id) return m;
    }
    return null;
  }
}

/// Mirrors `AgentInfo` (`GET /api/agent/agent`).
class AgentInfo {
  const AgentInfo({
    required this.name,
    this.description,
    this.model,
    this.mode,
    this.color,
  });

  factory AgentInfo.fromJson(Map<String, dynamic> json) => AgentInfo(
    name: asString(json['name']) ?? '',
    description: asString(json['description']),
    model: asString(json['model']),
    mode: asString(json['mode']),
    color: asString(json['color']),
  );

  final String name;
  final String? description;
  final String? model;
  final String? mode;
  final String? color;
}
