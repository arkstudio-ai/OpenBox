import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../../shared/appearance/tokens.dart';
import '../../../../shared/appearance/type_scale.dart';
import '../../../../shared/i18n/i18n.dart';
import '../../../../shared/widgets/shimmer_text.dart';
import '../../utils/content_view.dart';
import '../artifact_browser.dart';
import '../attachment_gallery.dart';
import '../markdown_view.dart';

class WorkLogTrace extends ConsumerStatefulWidget {
  const WorkLogTrace({
    super.key,
    required this.events,
    required this.active,
    this.compact = false,
  });

  final List<WorkEvent> events;
  final bool active;
  final bool compact;

  @override
  ConsumerState<WorkLogTrace> createState() => _WorkLogTraceState();
}

class _WorkLogTraceState extends ConsumerState<WorkLogTrace> {
  bool _expanded = false;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final narration = widget.events.whereType<WorkNarration>().toList();
    final captures = <ArtifactGroup>[];
    var count = 0;
    for (final group in widget.events.whereType<ArtifactGroup>()) {
      final parts = group.parts.where(isGalleryMedia).toList();
      if (parts.isEmpty) continue;
      captures.add(group.withParts(parts));
      count += parts.length;
    }
    final visible =
        narration.isNotEmpty || captures.isNotEmpty || widget.compact;

    final title = i18n.t(
      widget.active
          ? 'chat:trace.work.titleActive'
          : 'chat:trace.work.titleDone',
    );
    final captureTitle = i18n.t('chat:trace.work.captures');
    final heading = ShimmerText(
      title,
      enabled: widget.active,
      style: TextStyle(
        fontSize: FontSizes.xs,
        fontWeight: FontWeight.w500,
        color: t.n600,
      ),
    );
    return Padding(
      padding: EdgeInsets.only(bottom: visible ? 7 : 0),
      child: Semantics(
        label: visible ? title : null,
        container: visible,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            ConstrainedBox(
              constraints: BoxConstraints(minHeight: widget.compact ? 44 : 0),
              child: Wrap(
                alignment: WrapAlignment.spaceBetween,
                crossAxisAlignment: WrapCrossAlignment.center,
                spacing: 6,
                children: [
                  if (widget.compact && narration.isNotEmpty)
                    Semantics(
                      expanded: _expanded,
                      child: TextButton(
                        onPressed: () => setState(() => _expanded = !_expanded),
                        style: TextButton.styleFrom(
                          padding: const EdgeInsetsDirectional.only(end: 6),
                          minimumSize: const Size(0, 44),
                        ),
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            heading,
                            Icon(
                              _expanded ? Icons.expand_less : Icons.expand_more,
                              size: 16,
                              color: t.n600,
                            ),
                          ],
                        ),
                      ),
                    )
                  else if (visible)
                    heading,
                  ArtifactBrowserTrigger(
                    key: const ValueKey('process-captures'),
                    title: captureTitle,
                    groups: captures,
                    grid: true,
                    trigger: (open) => count == 0
                        ? const SizedBox.shrink()
                        : TextButton.icon(
                            onPressed: open,
                            style: TextButton.styleFrom(
                              foregroundColor: t.n600,
                              padding: const EdgeInsets.symmetric(
                                horizontal: 6,
                              ),
                              minimumSize: const Size(0, 44),
                            ),
                            icon: const Icon(
                              Icons.desktop_windows_outlined,
                              size: 15,
                            ),
                            label: Text(
                              '$captureTitle · ${i18n.t('chat:trace.work.captureCount', count: count)}',
                              style: const TextStyle(fontSize: FontSizes.xs),
                            ),
                          ),
                    renderGroup: (group) => Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          group.label ??
                              group.sourceTool?.title ??
                              i18n.t('chat:trace.work.checkpoint'),
                          style: TextStyle(
                            fontSize: FontSizes.xs,
                            color: t.n700,
                          ),
                        ),
                        const SizedBox(height: 4),
                        AttachmentGallery(parts: group.parts, compact: true),
                      ],
                    ),
                  ),
                ],
              ),
            ),
            if (!widget.compact || _expanded)
              for (final (index, event) in narration.indexed)
                _NarrationRow(
                  key: ValueKey(event.id),
                  event: event,
                  first: index == 0,
                  last: index == narration.length - 1,
                  streaming: widget.active,
                ),
          ],
        ),
      ),
    );
  }
}

class _NarrationRow extends StatelessWidget {
  const _NarrationRow({
    super.key,
    required this.event,
    required this.first,
    required this.last,
    required this.streaming,
  });

  final WorkNarration event;
  final bool first;
  final bool last;
  final bool streaming;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return Stack(
      children: [
        Padding(
          padding: const EdgeInsetsDirectional.only(start: 20, bottom: 7),
          child: ConstrainedBox(
            constraints: const BoxConstraints(minHeight: 13),
            child: MarkdownView(
              event.text,
              variant: MarkdownVariant.thinking,
              streaming: streaming,
            ),
          ),
        ),
        PositionedDirectional(
          start: 0,
          top: 0,
          bottom: 0,
          width: 14,
          child: Column(
            children: [
              SizedBox(
                height: 7,
                child: first
                    ? null
                    : Center(child: Container(width: 1, color: t.hair)),
              ),
              Container(
                width: 6,
                height: 6,
                decoration: BoxDecoration(
                  color: t.n500,
                  shape: BoxShape.circle,
                ),
              ),
              if (!last)
                Expanded(
                  child: Center(child: Container(width: 1, color: t.hair)),
                ),
            ],
          ),
        ),
      ],
    );
  }
}
