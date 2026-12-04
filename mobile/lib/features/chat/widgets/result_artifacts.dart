import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/models/message_part.dart';
import '../../../shared/router/paths.dart';
import '../../../shared/widgets/fold.dart';
import '../utils/content_view.dart';
import 'artifact_browser.dart';
import 'attachment_gallery.dart';
import 'audio_preview.dart';
import 'light_chat_scope.dart';
import 'traces/douyin_tool_actions.dart';

class ResultArtifacts extends ConsumerWidget {
  const ResultArtifacts({
    super.key,
    required this.groups,
    required this.verification,
  });

  final List<ArtifactGroup> groups;
  final ArtifactGroup? verification;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    if (groups.isEmpty && verification == null) return const SizedBox.shrink();
    // Publishing QR codes must remain immediately accessible in the thread.
    final collectable = groups
        .where((group) => group.artifactKind != 'qr_code')
        .toList();
    final parts = collectable.expand((group) => group.parts).toList();
    final images = parts.where(
      (part) =>
          (part.mimeType?.startsWith('image/') ?? false) &&
          isGalleryMedia(part),
    );
    final collect = images.length > 1 || parts.length > 3;
    final inline = collect
        ? groups.where((group) => group.artifactKind == 'qr_code')
        : groups;
    return Padding(
      padding: const EdgeInsets.only(top: 10),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (collect)
            _ResultCollection(groups: collectable, count: parts.length),
          for (final group in inline)
            _ArtifactCard(
              key: ValueKey(group.id),
              group: group,
              hero: group.role == 'final',
            ),
          if (verification != null) _VerificationCard(group: verification!),
        ],
      ),
    );
  }
}

class _ResultCollection extends ConsumerWidget {
  const _ResultCollection({
    required this.groups,
    required this.count,
    this.production = false,
    this.renderGroup,
  });

  final List<ArtifactGroup> groups;
  final int count;
  final bool production;
  final Widget Function(ArtifactGroup group)? renderGroup;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final title = i18n.t(
      production
          ? 'chat:artifacts.productionResults'
          : 'chat:artifacts.turnResults',
    );
    final countLabel = i18n.t(
      production
          ? 'chat:artifacts.productionCount'
          : 'chat:artifacts.materialCount',
      count: count,
    );
    final previews = groups
        .expand(
          (group) =>
              group.parts.where(isGalleryMedia).map((part) => (group, part)),
        )
        .take(5)
        .toList();
    return Container(
      margin: const EdgeInsets.only(bottom: 8),
      padding: const EdgeInsets.all(9),
      decoration: BoxDecoration(
        color: t.card.withValues(alpha: 0.45),
        border: Border.all(color: t.hair),
        borderRadius: BorderRadius.circular(Radii.lg),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              Icon(Icons.layers_outlined, size: 16, color: t.n600),
              const SizedBox(width: 6),
              Expanded(
                child: Row(
                  children: [
                    Flexible(
                      child: Text(
                        title,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontWeight: FontWeight.w600,
                          color: t.ink,
                          fontSize: FontSizes.sm,
                        ),
                      ),
                    ),
                    const SizedBox(width: 6),
                    Flexible(
                      child: Text(
                        countLabel,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(color: t.n600, fontSize: FontSizes.xs),
                      ),
                    ),
                  ],
                ),
              ),
              ArtifactBrowserTrigger(
                title: title,
                groups: groups,
                searchable: true,
                grid: !production,
                trigger: (open) => TextButton(
                  onPressed: open,
                  style: TextButton.styleFrom(
                    foregroundColor: t.n700,
                    minimumSize: const Size(0, 44),
                  ),
                  child: Text(i18n.t('chat:artifacts.viewResults')),
                ),
                renderGroup:
                    renderGroup ??
                    (group) => _ArtifactCard(group: group, tile: true),
              ),
            ],
          ),
          if (previews.isNotEmpty)
            LayoutBuilder(
              builder: (context, constraints) {
                final firstRow = switch (previews.length) {
                  5 when constraints.maxWidth < 512 => 3,
                  4 when constraints.maxWidth < 416 => 2,
                  _ => previews.length,
                };
                Widget row(int start, int end) => Row(
                  children: [
                    for (final (index, (group, part))
                        in previews.sublist(start, end).indexed) ...[
                      if (index > 0) const SizedBox(width: 7),
                      Expanded(
                        child: AttachmentGallery(
                          key: ValueKey(part.id),
                          parts: [part],
                          artifactKind: group.artifactKind,
                          compact: true,
                          coverVideo: production,
                        ),
                      ),
                    ],
                  ],
                );
                if (previews.length == 1) {
                  return Align(
                    alignment: AlignmentDirectional.centerStart,
                    child: ConstrainedBox(
                      constraints: const BoxConstraints(maxWidth: 288),
                      child: row(0, 1),
                    ),
                  );
                }
                return Column(
                  children: [
                    row(0, firstRow),
                    if (firstRow < previews.length) ...[
                      const SizedBox(height: 7),
                      row(firstRow, previews.length),
                    ],
                  ],
                );
              },
            ),
        ],
      ),
    );
  }
}

({ArtifactGroup group, FilePart video})? _productionPreview(
  VideoProductionResult production,
) {
  final group = production.finals.where(isFinalVideoArtifact).lastOrNull;
  final video = group?.parts
      .where(
        (p) =>
            (p.mimeType?.startsWith('video/') ?? false) &&
            p.assetId?.isNotEmpty == true,
      )
      .firstOrNull;
  return group == null || video == null ? null : (group: group, video: video);
}

class ProductionResults extends ConsumerWidget {
  const ProductionResults({super.key, required this.productions});

  final List<VideoProductionResult> productions;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    if (productions.isEmpty) return const SizedBox.shrink();
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final titles = [
      for (final (index, production) in productions.indexed)
        production.title ??
            i18n.t(
              'chat:artifacts.productionNumber',
              vars: {'number': index + 1},
            ),
    ];
    final previews = [
      for (final production in productions)
        if (production.status == VideoProductionStatus.delivered)
          _productionPreview(production),
    ].nonNulls.toList();
    if (previews.length > 1 && previews.length == productions.length) {
      final groups = [
        for (final preview in previews)
          preview.group.withParts([preview.video]),
      ];
      final byId = {
        for (final (index, group) in groups.indexed) group.id: index,
      };
      return Padding(
        padding: const EdgeInsets.only(bottom: 2),
        child: _ResultCollection(
          groups: groups,
          count: groups.length,
          production: true,
          renderGroup: (group) {
            final index = byId[group.id];
            if (index == null) return _ArtifactCard(group: group, hero: true);
            return _ProductionCard(
              production: productions[index],
              title: titles[index],
            );
          },
        ),
      );
    }
    return Padding(
      padding: const EdgeInsets.only(bottom: 10),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: const EdgeInsets.only(bottom: 7),
            child: Row(
              children: [
                Expanded(
                  child: Text(
                    i18n.t('chat:artifacts.productionResults'),
                    style: TextStyle(
                      fontSize: FontSizes.xs,
                      fontWeight: FontWeight.w600,
                      color: t.ink,
                    ),
                  ),
                ),
                Flexible(
                  child: Text(
                    i18n.t(
                      'chat:artifacts.productionCount',
                      count: productions.length,
                    ),
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    textAlign: TextAlign.end,
                    style: TextStyle(fontSize: FontSizes.xs, color: t.n600),
                  ),
                ),
              ],
            ),
          ),
          for (final (index, production) in productions.indexed)
            Padding(
              key: ValueKey(production.id),
              padding: const EdgeInsets.only(bottom: 7),
              child: _ProductionCard(
                production: production,
                title: titles[index],
              ),
            ),
        ],
      ),
    );
  }
}

class _ProductionCard extends ConsumerWidget {
  const _ProductionCard({required this.production, required this.title});

  final VideoProductionResult production;
  final String title;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final preview = _productionPreview(production);
    final video = preview?.video;
    final count = production.materials.fold<int>(
      0,
      (total, group) => total + group.parts.length,
    );
    final statusColor = switch (production.status) {
      VideoProductionStatus.delivered => t.n700,
      VideoProductionStatus.failed => t.dangerInk,
      _ => t.n600,
    };
    return Material(
      color: t.card.withValues(alpha: 0.45),
      shape: RoundedRectangleBorder(
        side: BorderSide(color: t.hair),
        borderRadius: BorderRadius.circular(Radii.lg),
      ),
      clipBehavior: Clip.antiAlias,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: const EdgeInsets.all(9),
            child: Row(
              children: [
                SizedBox(
                  width: 104,
                  child: video == null
                      ? AspectRatio(
                          aspectRatio: 16 / 9,
                          child: DecoratedBox(
                            decoration: BoxDecoration(
                              color: t.n200.withValues(alpha: 0.5),
                              border: Border.all(color: t.hair),
                              borderRadius: BorderRadius.circular(Radii.md),
                            ),
                            child: Icon(
                              Icons.movie_outlined,
                              size: 20,
                              color: t.n600,
                            ),
                          ),
                        )
                      : AttachmentGallery(
                          key: ValueKey(video.id),
                          parts: [video],
                          compact: true,
                          artifactKind: preview?.group.artifactKind,
                        ),
                ),
                const SizedBox(width: 9),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        title,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontWeight: FontWeight.w600,
                          color: t.ink,
                          fontSize: FontSizes.sm,
                        ),
                      ),
                      Text(
                        i18n.t(
                          'chat:artifacts.productionStatus.${production.status.name}',
                        ),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: statusColor,
                          fontSize: FontSizes.xs,
                        ),
                      ),
                      ArtifactBrowserTrigger(
                        title: i18n.t('chat:artifacts.deliveryDetails'),
                        description: title,
                        groups: production.finals,
                        trigger: (open) => Visibility(
                          visible: video != null,
                          maintainSize: true,
                          maintainAnimation: true,
                          maintainState: true,
                          child: TextButton(
                            onPressed: video == null ? null : open,
                            style: TextButton.styleFrom(
                              padding: EdgeInsets.zero,
                              alignment: AlignmentDirectional.centerStart,
                              minimumSize: const Size(0, 36),
                              tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                            ),
                            child: Text(
                              i18n.t('chat:artifacts.deliveryDetails'),
                              style: const TextStyle(fontSize: FontSizes.xs),
                            ),
                          ),
                        ),
                        renderGroup: (group) =>
                            _ArtifactCard(group: group, hero: true),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
          Divider(height: 1, thickness: 1, color: t.hair),
          ArtifactBrowserTrigger(
            title: i18n.t('chat:artifacts.turnMaterials'),
            description: title,
            groups: production.materials,
            searchable: true,
            trigger: (open) => TextButton(
              onPressed: count == 0 ? null : open,
              style: TextButton.styleFrom(
                minimumSize: const Size(0, 44),
                padding: const EdgeInsets.symmetric(horizontal: 10),
                foregroundColor: t.n700,
                shape: const RoundedRectangleBorder(),
              ),
              child: Row(
                children: [
                  const Icon(Icons.layers_outlined, size: 16),
                  const SizedBox(width: 7),
                  Expanded(
                    child: Text(
                      i18n.t('chat:artifacts.turnMaterials'),
                      style: const TextStyle(fontSize: FontSizes.xs),
                    ),
                  ),
                  Flexible(
                    child: Text(
                      i18n.t('chat:artifacts.materialCount', count: count),
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      textAlign: TextAlign.end,
                      style: TextStyle(fontSize: FontSizes.xs, color: t.n600),
                    ),
                  ),
                  const SizedBox(width: 4),
                  const Icon(Icons.chevron_right, size: 17),
                ],
              ),
            ),
            renderGroup: (group) => _ArtifactCard(group: group, tile: true),
          ),
        ],
      ),
    );
  }
}

class _ArtifactCard extends ConsumerStatefulWidget {
  const _ArtifactCard({
    super.key,
    required this.group,
    this.hero = false,
    this.tile = false,
  });

  final ArtifactGroup group;
  final bool hero;
  final bool tile;

  @override
  ConsumerState<_ArtifactCard> createState() => _ArtifactCardState();
}

class _ArtifactCardState extends ConsumerState<_ArtifactCard> {
  bool _transcriptOpen = false;

  String _title(I18nState i18n) {
    final group = widget.group;
    if (LightChatScope.isLight(context)) {
      // Light pages name the deliverable, never a file.
      final video = group.parts.any(
        (p) => (p.mimeType ?? '').startsWith('video/'),
      );
      return i18n.t(
        video ? 'chat:artifacts.finalVideo' : 'chat:artifacts.result',
      );
    }
    switch (group.artifactKind) {
      case 'video_final':
        return group.label ?? i18n.t('chat:artifacts.finalVideo');
      case 'video_segment':
        final number = group.ordinal;
        return number == null
            ? i18n.t('chat:artifacts.videoSegment')
            : i18n.t('chat:artifacts.segment', vars: {'number': number});
      case 'generated_image':
        return i18n.t(
          'chat:artifacts.generatedImages',
          count: group.parts.length,
        );
      default:
        return group.label ?? i18n.t('chat:artifacts.result');
    }
  }

  IconData get _icon => switch (widget.group.artifactKind) {
    'generated_image' => Icons.image_outlined,
    'shared_file' => Icons.folder_zip_outlined,
    _ => Icons.movie_outlined,
  };

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final group = widget.group;
    final media = group.parts.where(isGalleryMedia).toList();
    final audio = group.parts
        .where((p) => isAudioPart(p) && p.assetId != null)
        .toList();
    final files = group.parts
        .where(
          (p) => !isGalleryMedia(p) && !(isAudioPart(p) && p.assetId != null),
        )
        .toList();
    final transcript = group.metadataString('transcript');
    final revision = group.revision;

    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: EdgeInsets.all(
        widget.hero
            ? 14
            : widget.tile
            ? 7
            : 11,
      ),
      decoration: BoxDecoration(
        border: Border.all(color: t.hair),
        borderRadius: BorderRadius.circular(Radii.lg),
        color: t.card.withValues(alpha: 0.45),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Container(
                width: 26,
                height: 26,
                decoration: BoxDecoration(
                  color: t.n200,
                  shape: BoxShape.circle,
                ),
                child: Icon(_icon, size: 14, color: t.n700),
              ),
              const SizedBox(width: 8),
              Expanded(
                child: Text(
                  _title(i18n),
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontSize: FontSizes.sm,
                    fontWeight: FontWeight.w500,
                    color: t.ink,
                  ),
                ),
              ),
              if (!widget.tile && revision != null && revision > 1)
                _Pill(
                  text: i18n.t(
                    'chat:artifacts.revision',
                    vars: {'number': revision},
                  ),
                  background: t.n200,
                  foreground: t.n600,
                ),
              if (!widget.tile) _QaBadge(group: group),
            ],
          ),
          _ProjectSource(group: group),
          if (widget.tile &&
              (group.caption != null ||
                  transcript != null ||
                  group.metadataString('stt_verdict') != null))
            TextButton(
              style: TextButton.styleFrom(
                padding: EdgeInsets.zero,
                minimumSize: const Size(0, 36),
              ),
              onPressed: () =>
                  setState(() => _transcriptOpen = !_transcriptOpen),
              child: Text(
                i18n.t('chat:artifacts.materialDetails'),
                style: const TextStyle(fontSize: FontSizes.xs),
              ),
            ),
          if (widget.tile && _transcriptOpen) _QaBadge(group: group),
          if (group.caption != null && (!widget.tile || _transcriptOpen)) ...[
            const SizedBox(height: 8),
            RichText(
              text: TextSpan(
                children: [
                  if (group.artifactKind == 'generated_image')
                    TextSpan(
                      text: '${i18n.t('chat:artifacts.prompt')} ',
                      style: TextStyle(fontSize: FontSizes.xs, color: t.n600),
                    ),
                  TextSpan(
                    text: group.caption,
                    style: TextStyle(
                      fontSize: FontSizes.sm,
                      height: 1.55,
                      color: t.n700,
                    ),
                  ),
                ],
              ),
            ),
          ],
          if (widget.tile &&
              _transcriptOpen &&
              transcript != null &&
              transcript != group.caption)
            Text(
              transcript,
              style: TextStyle(fontSize: FontSizes.xs, color: t.n700),
            ),
          if (!widget.tile &&
              transcript != null &&
              transcript != group.caption) ...[
            const SizedBox(height: 6),
            GestureDetector(
              onTap: () => setState(() => _transcriptOpen = !_transcriptOpen),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  AnimatedRotation(
                    turns: _transcriptOpen ? 0.5 : 0,
                    duration: const Duration(milliseconds: 150),
                    child: Icon(Icons.expand_more, size: 14, color: t.n600),
                  ),
                  const SizedBox(width: 3),
                  Text(
                    i18n.t('chat:artifacts.transcript'),
                    style: TextStyle(fontSize: FontSizes.xs, color: t.n600),
                  ),
                ],
              ),
            ),
            Fold(
              open: _transcriptOpen,
              child: Padding(
                padding: const EdgeInsets.only(top: 4),
                child: Text(
                  transcript,
                  style: TextStyle(
                    fontSize: FontSizes.xs,
                    height: 1.6,
                    color: t.n700,
                  ),
                ),
              ),
            ),
          ],
          if (media.isNotEmpty) ...[
            const SizedBox(height: 8),
            AttachmentGallery(
              parts: media,
              artifactKind: group.artifactKind,
              hero: widget.hero || group.artifactKind == 'video_final',
              compact: !widget.hero,
            ),
          ],
          if (media.isNotEmpty &&
              (group.role == 'final' || group.role == 'result') &&
              group.artifactKind != 'video_segment')
            ?LightChatScope.of(context)?.resultActions?.call(context, group),
          if (group.artifactKind == 'qr_code' &&
              group.sourceTool?.tool == 'douyin_publish') ...[
            const SizedBox(height: 8),
            DouyinToolActions(part: group.sourceTool!),
          ],
          for (final part in audio) AudioPreview(part: part),
          if (files.isNotEmpty) ...[
            const SizedBox(height: 8),
            Wrap(
              spacing: 6,
              runSpacing: 6,
              children: [
                for (final part in files)
                  FileChipRow(
                    name: part.path.split('/').last,
                    assetId: part.assetId,
                  ),
              ],
            ),
          ],
        ],
      ),
    );
  }
}

/// Speech-to-text verdict for a video segment, when the pipeline recorded one.
class _ProjectSource extends ConsumerWidget {
  const _ProjectSource({required this.group});

  final ArtifactGroup group;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final source = group.metadata['assistant_source'];
    if (source is! Map) return const SizedBox.shrink();
    final sessionId = source['session_id'];
    final title = source['title'];
    if (sessionId is! String || sessionId.isEmpty || title is! String) {
      return const SizedBox.shrink();
    }
    final project = source['project_name'];
    final label = project is String && project.isNotEmpty
        ? '$project · $title'
        : title;
    return Align(
      alignment: Alignment.centerLeft,
      child: TextButton(
        onPressed: () =>
            context.push(Paths.chat(Uri.encodeComponent(sessionId))),
        style: TextButton.styleFrom(
          foregroundColor: context.tokens.n600,
          minimumSize: const Size(0, 44),
          padding: const EdgeInsets.symmetric(horizontal: 4),
          textStyle: const TextStyle(fontSize: FontSizes.xs),
        ),
        child: Text(
          '${ref.watch(i18nProvider).t('chat:artifacts.source')} $label',
        ),
      ),
    );
  }
}

class _QaBadge extends ConsumerWidget {
  const _QaBadge({required this.group});

  final ArtifactGroup group;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final verdict = group.metadataString('stt_verdict');
    if (verdict == null) return const SizedBox.shrink();
    final ok = verdict == 'ok';
    final similarity = group.metadataNumber('stt_similarity');
    final suffix = similarity == null
        ? ''
        : ' · ${(similarity * 100).round()}%';
    return Padding(
      padding: const EdgeInsets.only(left: 6),
      child: _Pill(
        text:
            (ok
                ? i18n.t('chat:artifacts.sttOk')
                : i18n.t('chat:artifacts.sttReview')) +
            suffix,
        background: ok ? t.s100 : t.dangerSoft,
        foreground: ok ? t.s700 : t.dangerInk,
        icon: ok ? Icons.check_circle_outline : Icons.error_outline,
      ),
    );
  }
}

class _Pill extends StatelessWidget {
  const _Pill({
    required this.text,
    required this.background,
    required this.foreground,
    this.icon,
  });

  final String text;
  final Color background;
  final Color foreground;
  final IconData? icon;

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 2),
      decoration: BoxDecoration(
        color: background,
        borderRadius: BorderRadius.circular(Radii.full),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (icon != null) ...[
            Icon(icon, size: 11, color: foreground),
            const SizedBox(width: 3),
          ],
          Text(
            text,
            style: TextStyle(
              fontSize: FontSizes.xs2,
              fontWeight: FontWeight.w500,
              color: foreground,
            ),
          ),
        ],
      ),
    );
  }
}

class _VerificationCard extends ConsumerWidget {
  const _VerificationCard({required this.group});

  final ArtifactGroup group;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    return Container(
      margin: const EdgeInsets.only(top: 2),
      padding: const EdgeInsets.all(11),
      decoration: BoxDecoration(
        border: Border.all(color: t.hair),
        borderRadius: BorderRadius.circular(Radii.lg),
        color: t.card.withValues(alpha: 0.35),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Icon(Icons.desktop_windows_outlined, size: 15, color: t.n700),
              const SizedBox(width: 6),
              Text(
                i18n.t('chat:artifacts.verification'),
                style: TextStyle(
                  fontSize: FontSizes.xs,
                  fontWeight: FontWeight.w500,
                  color: t.n700,
                ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          AttachmentGallery(
            parts: group.parts.where(isGalleryMedia).toList(),
            hero: true,
          ),
        ],
      ),
    );
  }
}
