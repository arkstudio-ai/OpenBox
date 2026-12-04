import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/widgets/app_dialog.dart';
import '../utils/content_view.dart';
import 'light_chat_scope.dart';

const _pageSize = 8;

enum _Filter { all, videos, images, files }

class ArtifactBrowserTrigger extends StatefulWidget {
  const ArtifactBrowserTrigger({
    super.key,
    required this.title,
    this.description,
    required this.groups,
    this.searchable = false,
    this.grid,
    required this.trigger,
    required this.renderGroup,
  });

  final String title;
  final String? description;
  final List<ArtifactGroup> groups;
  final bool searchable;
  final bool? grid;
  final Widget Function(VoidCallback open) trigger;
  final Widget Function(ArtifactGroup group) renderGroup;

  @override
  State<ArtifactBrowserTrigger> createState() => _ArtifactBrowserTriggerState();
}

class _ArtifactBrowserTriggerState extends State<ArtifactBrowserTrigger> {
  ValueNotifier<List<ArtifactGroup>>? _visibleGroups;

  @override
  void didUpdateWidget(ArtifactBrowserTrigger oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (_visibleGroups == null || identical(widget.groups, oldWidget.groups)) {
      return;
    }
    // The sheet is a separate route. Update it after the transcript rebuilds.
    final notifier = _visibleGroups;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted && identical(_visibleGroups, notifier)) {
        notifier!.value = widget.groups;
      }
    });
  }

  Future<void> _open() async {
    if (_visibleGroups != null) return;
    final groups = ValueNotifier(widget.groups);
    _visibleGroups = groups;
    final light = LightChatScope.of(context);
    final title = widget.title;
    final description = widget.description;
    final searchable = widget.searchable;
    final grid = widget.grid ?? searchable;
    final renderGroup = widget.renderGroup;
    try {
      await showAppSheet<void>(context, (_) {
        final browser = ValueListenableBuilder(
          valueListenable: groups,
          builder: (_, current, _) => _ArtifactBrowser(
            title: title,
            description: description,
            groups: current,
            searchable: searchable,
            grid: grid,
            renderGroup: mounted ? widget.renderGroup : renderGroup,
          ),
        );
        return light == null
            ? browser
            : LightChatScope(
                resultActions: light.resultActions,
                child: browser,
              );
      });
    } finally {
      _visibleGroups = null;
      // The sheet's closing animation can still be subscribed until disposal.
      WidgetsBinding.instance.addPostFrameCallback((_) => groups.dispose());
    }
  }

  @override
  Widget build(BuildContext context) => widget.trigger(_open);
}

class _ArtifactBrowser extends ConsumerStatefulWidget {
  const _ArtifactBrowser({
    required this.title,
    this.description,
    required this.groups,
    required this.searchable,
    required this.grid,
    required this.renderGroup,
  });

  final String title;
  final String? description;
  final List<ArtifactGroup> groups;
  final bool searchable;
  final bool grid;
  final Widget Function(ArtifactGroup group) renderGroup;

  @override
  ConsumerState<_ArtifactBrowser> createState() => _ArtifactBrowserState();
}

class _ArtifactBrowserState extends ConsumerState<_ArtifactBrowser> {
  final _scroll = ScrollController();
  _Filter _filter = _Filter.all;
  String _query = '';
  int _page = 0;

  void _goTo(int page) {
    setState(() => _page = page);
    if (_scroll.hasClients) _scroll.jumpTo(0);
  }

  @override
  void dispose() {
    _scroll.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final term = _query.trim().toLowerCase();
    final match = RegExp(r'^(?:第\s*)?(\d+)\s*(?:段)?$').firstMatch(term);
    final ordinal = int.tryParse(match?.group(1) ?? '');
    final items = <ArtifactGroup>[];
    var segmentNumber = 0;
    for (final group in widget.groups) {
      if (group.artifactKind == 'video_segment') segmentNumber++;
      final number =
          group.ordinal ??
          (group.artifactKind == 'video_segment' ? segmentNumber : null);
      for (final part in group.parts) {
        final mime = part.mimeType ?? '';
        final type = mime.startsWith('video/')
            ? _Filter.videos
            : mime.startsWith('image/')
            ? _Filter.images
            : _Filter.files;
        if (_filter != _Filter.all && type != _filter) continue;
        final name = part.path.split('/').last.toLowerCase();
        if (term.isNotEmpty &&
            (ordinal == null || number != ordinal) &&
            !name.contains(term) &&
            !(group.label?.toLowerCase().contains(term) ?? false)) {
          continue;
        }
        items.add(group.withParts([part], ordinal: number));
      }
    }
    final lastPage = items.isEmpty ? 0 : (items.length - 1) ~/ _pageSize;
    final page = _page.clamp(0, lastPage);
    final start = page * _pageSize;
    final end = (start + _pageSize).clamp(0, items.length);
    final visible = items.sublist(start, end);

    return SafeArea(
      top: false,
      child: Padding(
        padding: EdgeInsets.only(
          bottom: MediaQuery.viewInsetsOf(context).bottom,
        ),
        child: Column(
          children: [
            Padding(
              padding: const EdgeInsets.fromLTRB(16, 0, 8, 8),
              child: Row(
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          widget.title,
                          style: TextStyle(
                            fontWeight: FontWeight.w600,
                            fontSize: FontSizes.lg,
                            color: t.ink,
                          ),
                        ),
                        if (widget.description != null)
                          Text(
                            widget.description!,
                            style: TextStyle(
                              fontSize: FontSizes.xs,
                              color: t.n600,
                            ),
                          ),
                      ],
                    ),
                  ),
                  IconButton(
                    tooltip: i18n.t('chat:gallery.close'),
                    onPressed: () => Navigator.pop(context),
                    icon: const Icon(Icons.close),
                  ),
                ],
              ),
            ),
            if (widget.searchable)
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 0, 16, 9),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Wrap(
                      spacing: 5,
                      children: [
                        for (final filter in _Filter.values)
                          ChoiceChip(
                            label: Text(
                              i18n.t('chat:artifacts.filters.${filter.name}'),
                            ),
                            selected: _filter == filter,
                            onSelected: (_) {
                              _filter = filter;
                              _goTo(0);
                            },
                          ),
                      ],
                    ),
                    TextField(
                      decoration: InputDecoration(
                        isDense: true,
                        prefixIcon: const Icon(Icons.search, size: 18),
                        border: const OutlineInputBorder(),
                        hintText: i18n.t('chat:artifacts.searchMaterials'),
                      ),
                      onChanged: (value) {
                        _query = value;
                        _goTo(0);
                      },
                    ),
                  ],
                ),
              ),
            Expanded(
              child: visible.isEmpty
                  ? Center(child: Text(i18n.t('chat:artifacts.noMatches')))
                  : ListView.separated(
                      controller: _scroll,
                      padding: const EdgeInsets.fromLTRB(16, 0, 16, 12),
                      itemCount: widget.grid
                          ? (visible.length + 1) ~/ 2
                          : visible.length,
                      separatorBuilder: (_, _) => const SizedBox(height: 6),
                      itemBuilder: (_, index) {
                        Widget tile(int i) => KeyedSubtree(
                          key: ValueKey(visible[i].parts.single.id),
                          child: widget.renderGroup(visible[i]),
                        );
                        if (!widget.grid) return tile(index);
                        final first = index * 2;
                        return Row(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Expanded(child: tile(first)),
                            const SizedBox(width: 7),
                            Expanded(
                              child: first + 1 < visible.length
                                  ? tile(first + 1)
                                  : const SizedBox.shrink(),
                            ),
                          ],
                        );
                      },
                    ),
            ),
            if (lastPage > 0)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 12),
                child: Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    Expanded(
                      child: TextButton(
                        style: TextButton.styleFrom(
                          padding: const EdgeInsets.symmetric(horizontal: 4),
                        ),
                        onPressed: page == 0 ? null : () => _goTo(page - 1),
                        child: Text(
                          i18n.t('chat:artifacts.previousPage'),
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                    ),
                    Expanded(
                      child: Text(
                        '${start + 1}–$end / ${items.length}',
                        textAlign: TextAlign.center,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(fontSize: FontSizes.xs, color: t.n600),
                      ),
                    ),
                    Expanded(
                      child: TextButton(
                        style: TextButton.styleFrom(
                          padding: const EdgeInsets.symmetric(horizontal: 4),
                        ),
                        onPressed: page == lastPage
                            ? null
                            : () => _goTo(page + 1),
                        child: Text(
                          i18n.t('chat:artifacts.nextPage'),
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                    ),
                  ],
                ),
              ),
          ],
        ),
      ),
    );
  }
}
