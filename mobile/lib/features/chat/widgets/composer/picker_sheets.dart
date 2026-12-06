import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../../shared/api/auth_store.dart';
import '../../../../shared/appearance/tokens.dart';
import '../../../../shared/appearance/type_scale.dart';
import '../../../../shared/i18n/i18n.dart';
import '../../../../shared/models/app_config.dart';
import '../../../../shared/widgets/app_dialog.dart';
import '../../state/chat_session_controller.dart';
import '../../state/config_providers.dart';

/// Mode/agent picker bottom sheet (web `ModePicker`): build vs plan.
Future<void> showModePicker(
  BuildContext context,
  WidgetRef ref, {
  required String sessionKey,
  required String? currentAgent,
}) {
  final t = context.tokens;
  final i18n = ref.read(i18nProvider);
  final agents =
      ref.read(chatAgentsProvider).valueOrNull ?? const <AgentInfo>[];
  final active = ref.read(pickedAgentProvider(sessionKey)) ?? currentAgent;
  return showModalBottomSheet<void>(
    context: context,
    builder: (sheetContext) => SafeArea(
      child: ListView(
        shrinkWrap: true,
        padding: const EdgeInsets.symmetric(vertical: 8),
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
            child: Text(
              i18n.t('chat:mode.label'),
              style: TextStyle(
                fontSize: FontSizes.sm,
                fontWeight: FontWeight.w600,
                color: t.n600,
              ),
            ),
          ),
          for (final agent in agents)
            ListTile(
              dense: true,
              title: Text(
                _agentLabel(i18n, agent.name),
                style: TextStyle(fontSize: FontSizes.base, color: t.ink),
              ),
              subtitle: Text(
                _agentDescription(i18n, agent),
                style: TextStyle(fontSize: FontSizes.xs, color: t.n500),
              ),
              trailing: agent.name == active
                  ? Icon(Icons.check, size: 18, color: t.a700)
                  : null,
              onTap: () {
                ref.read(pickedAgentProvider(sessionKey).notifier).state =
                    agent.name;
                Navigator.pop(sheetContext);
              },
            ),
        ],
      ),
    ),
  );
}

String _agentLabel(I18nState i18n, String name) {
  final key = 'chat:mode.$name';
  final label = i18n.t(key);
  return label == key ? name : label;
}

String _agentDescription(I18nState i18n, AgentInfo agent) {
  final key = 'chat:mode.${agent.name}Desc';
  final label = i18n.t(key);
  if (label != key) return label;
  return agent.description ?? '';
}

/// Video-model picker (web `VideoModelPicker`): each model with the resolution
/// tiers it publishes.
///
/// Two sheets rather than the web's inline chips. On a phone the tiers do not
/// fit beside a model name without shrinking both past readability, and a
/// second sheet is the gesture people already know from every other picker
/// here. A model with one tier skips the second sheet — there is nothing to
/// choose — and is selected outright.
Future<void> showVideoModelPicker(
  BuildContext context,
  WidgetRef ref, {
  required String sessionKey,
  required String? currentModel,
  required String? currentResolution,
}) async {
  final t = context.tokens;
  final i18n = ref.read(i18nProvider);
  final config = ref.read(appConfigProvider).valueOrNull;
  final models = config?.videoModels ?? const <VideoModelInfo>[];
  if (models.isEmpty) return;

  final picked = ref.read(pickedVideoProvider(sessionKey));
  final activeId =
      picked?.modelId ??
      (currentModel?.isNotEmpty == true
          ? currentModel
          : config?.defaultVideoModel);
  final activeTier =
      picked?.resolution ??
      (currentResolution?.isNotEmpty == true
          ? currentResolution
          : config?.defaultVideoResolution);

  void choose(String modelId, String resolution) {
    ref.read(pickedVideoProvider(sessionKey).notifier).state = VideoPick(
      modelId,
      resolution,
    );
  }

  await showModalBottomSheet<void>(
    context: context,
    builder: (sheetContext) => SafeArea(
      child: ListView(
        shrinkWrap: true,
        padding: const EdgeInsets.symmetric(vertical: 8),
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
            child: Text(
              i18n.t('chat:videoModel.pick'),
              style: TextStyle(
                fontSize: FontSizes.sm,
                fontWeight: FontWeight.w600,
                color: t.n600,
              ),
            ),
          ),
          for (final model in models)
            ListTile(
              dense: true,
              title: Text(
                model.name,
                style: TextStyle(fontSize: FontSizes.base, color: t.ink),
              ),
              subtitle: Text(
                [?model.tier, model.resolutions.join(' / ')].join(' · '),
                style: TextStyle(fontSize: FontSizes.xs, color: t.n500),
              ),
              // The chevron says "there is a second step here", so the row
              // you are already on needs it too — its tiers are exactly the
              // ones you are most likely to want to change. Showing only the
              // check made the current model read as the one model whose
              // resolution was fixed, when tapping it opens the tiers like
              // any other.
              trailing: model.id == activeId
                  ? Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        if (activeTier != null)
                          Text(
                            activeTier,
                            style: TextStyle(
                              fontSize: FontSizes.xs,
                              color: t.n500,
                            ),
                          ),
                        const SizedBox(width: 6),
                        Icon(Icons.check, size: 18, color: t.a700),
                        if (model.resolutions.length > 1)
                          Icon(Icons.chevron_right, size: 18, color: t.n500),
                      ],
                    )
                  : (model.resolutions.length > 1
                        ? Icon(Icons.chevron_right, size: 18, color: t.n500)
                        : null),
              onTap: () async {
                Navigator.pop(sheetContext);
                final tiers = model.resolutions;
                if (tiers.length <= 1) {
                  choose(model.id, tiers.isEmpty ? '' : tiers.first);
                  return;
                }
                if (!context.mounted) return;
                await _showResolutionPicker(
                  context,
                  model: model,
                  current: model.id == activeId ? activeTier : null,
                  onPick: (tier) => choose(model.id, tier),
                );
              },
            ),
        ],
      ),
    ),
  );
}

Future<void> _showResolutionPicker(
  BuildContext context, {
  required VideoModelInfo model,
  required String? current,
  required void Function(String) onPick,
}) {
  final t = context.tokens;
  return showModalBottomSheet<void>(
    context: context,
    builder: (sheetContext) => SafeArea(
      child: ListView(
        shrinkWrap: true,
        padding: const EdgeInsets.symmetric(vertical: 8),
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
            child: Text(
              model.name,
              style: TextStyle(
                fontSize: FontSizes.sm,
                fontWeight: FontWeight.w600,
                color: t.n600,
              ),
            ),
          ),
          for (final tier in model.resolutions)
            ListTile(
              dense: true,
              title: Text(
                tier,
                style: TextStyle(fontSize: FontSizes.base, color: t.ink),
              ),
              trailing: tier == current
                  ? Icon(Icons.check, size: 18, color: t.a700)
                  : null,
              onTap: () {
                onPick(tier);
                Navigator.pop(sheetContext);
              },
            ),
        ],
      ),
    ),
  );
}

/// Which chat tier the composer is on, if any: matched on the model, so an
/// admin retuning the strength is still on that tier.
String? activeVideoTier(AppConfig config, String modelId, String resolution) {
  for (final row in config.modelTiers.video) {
    if (row.modelFor(resolution) == modelId &&
        (row.resolutions.isEmpty || row.resolutions.contains(resolution))) {
      return row.tier;
    }
  }
  return null;
}

/// The tier's own wording when the deployment gave one, else the UI's.
String tierLabel(I18nState i18n, String kind, String? tier) =>
    i18n.t('chat:tier.$kind.$tier');

String videoTierLabel(I18nState i18n, VideoTierRow row) =>
    row.qualities.isNotEmpty
    ? i18n.t('chat:tier.video.product.${row.tier}')
    : row.label.isNotEmpty
    ? row.label
    : tierLabel(i18n, 'video', row.tier);

String videoQualityLabel(I18nState i18n, VideoTierRow row, String resolution) {
  if (row.qualities.isEmpty) return resolution;
  final quality = row.qualities[resolution];
  return quality == null ? '' : i18n.t('chat:tier.video.quality.$quality');
}

String defaultVideoResolution(AppConfig? config, String model) {
  final tiers = config?.modelTiers;
  if (tiers?.productVideo == true) {
    final row = tiers!.video.where((item) => item.model == model).firstOrNull;
    if (row != null) return row.resolution;
  }
  return config?.defaultVideoResolution ?? '';
}

/// "720p · 0.60 积分/秒", or just the resolution when it is unpriced.
String resolutionWithPrice(
  I18nState i18n,
  VideoTierRow row,
  String resolution,
) {
  final price = row.prices[resolution];
  final quality = videoQualityLabel(i18n, row, resolution);
  if (price == null) return quality;
  return '$quality · ${i18n.t('chat:tier.video.perSecond', vars: {'price': price})}';
}

Future<void> showProductVideoTierPicker(
  BuildContext context,
  I18nState i18n,
  List<VideoTierRow> rows, {
  required String? selectedTier,
  required String? selectedResolution,
  required void Function(VideoTierRow, String) onPick,
}) async {
  final choice = await showAppSheet<(VideoTierRow, String)>(
    context,
    (sheet) => AppDialogFrame(
      sheet: true,
      title: i18n.t('chat:tier.video.pick'),
      body: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        mainAxisSize: MainAxisSize.min,
        children: [
          for (final row in rows) ...[
            const Divider(height: 1),
            Padding(
              padding: const EdgeInsets.only(top: 12, bottom: 5),
              child: Text(videoTierLabel(i18n, row)),
            ),
            Wrap(
              spacing: 8,
              children: [
                for (final resolution in row.resolutions)
                  ChoiceChip(
                    label: Text(resolutionWithPrice(i18n, row, resolution)),
                    selected:
                        selectedTier == row.tier &&
                        selectedResolution == resolution,
                    onSelected: (_) => Navigator.pop(sheet, (row, resolution)),
                  ),
              ],
            ),
          ],
        ],
      ),
    ),
  );
  if (context.mounted && choice != null) onPick(choice.$1, choice.$2);
}

Widget _tierHeading(BossipTokens t, String text) => Padding(
  padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
  child: Text(
    text,
    style: TextStyle(
      fontSize: FontSizes.sm,
      fontWeight: FontWeight.w600,
      color: t.n600,
    ),
  ),
);

/// The catalogue behind the tiers is an admin's view. Everyone else reads
/// the three tiers and nothing about routing.
Widget? _catalogueRow(
  BossipTokens t,
  I18nState i18n,
  WidgetRef ref, {
  required VoidCallback onTap,
}) {
  if (ref.read(authProvider).user?.role != 'admin') return null;
  return ListTile(
    dense: true,
    leading: Icon(Icons.tune, size: 18, color: t.n600),
    title: Text(
      i18n.t('chat:tier.more'),
      style: TextStyle(fontSize: FontSizes.sm, color: t.n600),
    ),
    onTap: onTap,
  );
}

/// Video tier picker (web `TierPicker` for video): each tier is a
/// (model, resolution) pair, picked in one tap.
Future<void> showVideoTierPicker(
  BuildContext context,
  WidgetRef ref, {
  required String sessionKey,
  required String? currentModel,
  required String? currentResolution,
}) async {
  final t = context.tokens;
  final i18n = ref.read(i18nProvider);
  final config = ref.read(appConfigProvider).valueOrNull;
  if (config == null || config.modelTiers.video.isEmpty) return;
  final picked = ref.read(pickedVideoProvider(sessionKey));
  final activeId =
      picked?.modelId ??
      (currentModel?.isNotEmpty == true
          ? currentModel!
          : config.defaultVideoModel);
  final activeResolution =
      picked?.resolution ??
      (currentResolution?.isNotEmpty == true
          ? currentResolution!
          : defaultVideoResolution(config, activeId));
  final active = activeVideoTier(config, activeId, activeResolution);

  void choose(String modelId, String resolution) {
    ref.read(pickedVideoProvider(sessionKey).notifier).state = VideoPick(
      modelId,
      resolution,
    );
  }

  if (config.modelTiers.productVideo) {
    return showProductVideoTierPicker(
      context,
      i18n,
      config.modelTiers.video,
      selectedTier: active,
      selectedResolution: activeResolution,
      onPick: (row, resolution) => choose(row.modelFor(resolution), resolution),
    );
  }

  await showModalBottomSheet<void>(
    context: context,
    builder: (sheetContext) => SafeArea(
      child: ListView(
        shrinkWrap: true,
        padding: const EdgeInsets.symmetric(vertical: 8),
        children: [
          _tierHeading(t, i18n.t('chat:tier.video.pick')),
          for (final row in config.modelTiers.video)
            _videoTierRow(
              t,
              i18n,
              row,
              modelName: config.videoById(row.model)?.name ?? row.model,
              selected: row.tier == active,
              current: row.tier == active ? activeResolution : null,
              onTap: () async {
                Navigator.pop(sheetContext);
                // One resolution: nothing to choose, the tier is the pair.
                // Several: a second sheet with the price beside each, the
                // gesture people already know from the other pickers here.
                if (row.resolutions.length <= 1) {
                  choose(row.modelFor(row.resolution), row.resolution);
                  return;
                }
                if (!context.mounted) return;
                await _showTierResolutionPicker(
                  context,
                  i18n: i18n,
                  row: row,
                  current: row.tier == active ? activeResolution : null,
                  onPick: (resolution) =>
                      choose(row.modelFor(resolution), resolution),
                );
              },
            ),
          ?_catalogueRow(
            t,
            i18n,
            ref,
            onTap: () {
              Navigator.pop(sheetContext);
              if (!context.mounted) return;
              showVideoModelPicker(
                context,
                ref,
                sessionKey: sessionKey,
                currentModel: currentModel,
                currentResolution: currentResolution,
              );
            },
          ),
        ],
      ),
    ),
  );
}

Widget _videoTierRow(
  BossipTokens t,
  I18nState i18n,
  VideoTierRow row, {
  required String modelName,
  required bool selected,
  required String? current,
  required VoidCallback onTap,
}) {
  // Label, then what it is for, then what it resolves to — the reader
  // decides on the first two and can check the third.
  final detail = [
    if (row.description.isNotEmpty) row.description,
    modelName,
  ].join(' · ');
  return ListTile(
    dense: true,
    title: Text(
      videoTierLabel(i18n, row),
      style: TextStyle(
        fontSize: FontSizes.base,
        fontWeight: FontWeight.w500,
        color: t.ink,
      ),
    ),
    subtitle: Text(
      detail,
      style: TextStyle(fontSize: FontSizes.xs, color: t.n500),
    ),
    trailing: Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        if (selected && current != null)
          Text(
            current,
            style: TextStyle(fontSize: FontSizes.xs, color: t.n500),
          ),
        if (selected) ...[
          const SizedBox(width: 6),
          Icon(Icons.check, size: 18, color: t.a700),
        ],
        if (row.resolutions.length > 1)
          Icon(Icons.chevron_right, size: 18, color: t.n500),
      ],
    ),
    onTap: onTap,
  );
}

/// Second step of the video tier picker: the tier's resolutions, each with
/// its per-second price from the same table the estimate bills against.
Future<void> _showTierResolutionPicker(
  BuildContext context, {
  required I18nState i18n,
  required VideoTierRow row,
  required String? current,
  required void Function(String) onPick,
}) {
  final t = context.tokens;
  return showModalBottomSheet<void>(
    context: context,
    builder: (sheetContext) => SafeArea(
      child: ListView(
        shrinkWrap: true,
        padding: const EdgeInsets.symmetric(vertical: 8),
        children: [
          _tierHeading(t, videoTierLabel(i18n, row)),
          for (final resolution in row.resolutions)
            ListTile(
              dense: true,
              title: Text(
                resolutionWithPrice(i18n, row, resolution),
                style: TextStyle(fontSize: FontSizes.base, color: t.ink),
              ),
              trailing: resolution == current
                  ? Icon(Icons.check, size: 18, color: t.a700)
                  : null,
              onTap: () {
                onPick(resolution);
                Navigator.pop(sheetContext);
              },
            ),
        ],
      ),
    ),
  );
}
