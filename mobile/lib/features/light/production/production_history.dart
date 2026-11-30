import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/router/paths.dart';
import '../../../shared/utils/error_text.dart';
import '../../../shared/widgets/app_dialog.dart';
import '../../../shared/widgets/toast.dart';
import '../../workspace/state/active_workspace_store.dart';
import '../../workspace/state/workspace_store.dart';
import '../utils/activity_date.dart';
import 'production_api.dart';
import 'production_media.dart';
import 'production_page.dart';
import 'production_stages.dart';
import 'production_widgets.dart';

class ProductionStartPage extends ConsumerStatefulWidget {
  const ProductionStartPage({super.key, required this.kind, this.brief});

  final ProductionKind kind;
  final String? brief;

  @override
  ConsumerState<ProductionStartPage> createState() =>
      _ProductionStartPageState();
}

class _ProductionStartPageState extends ConsumerState<ProductionStartPage> {
  Object? _error;
  LightProduction? _preview;

  @override
  void initState() {
    super.initState();
    unawaited(_start());
  }

  Future<void> _start() async {
    setState(() => _error = null);
    try {
      final api = ref.read(lightProductionApiProvider);
      final task = await api.preview(widget.kind, brief: widget.brief);
      if (mounted) setState(() => _preview = task);
    } catch (error) {
      if (mounted) setState(() => _error = error);
    }
  }

  @override
  Widget build(BuildContext context) {
    if (_preview case final task?) {
      return ProductionPage(sessionId: task.sessionId, initial: task);
    }
    final i18n = ref.watch(i18nProvider);
    return Scaffold(
      appBar: AppBar(title: Text(widget.kind.label(i18n))),
      body: ProductionLoading(error: _error, onRetry: _start),
    );
  }
}

class ProductionHistoryPage extends ConsumerStatefulWidget {
  const ProductionHistoryPage({super.key});

  @override
  ConsumerState<ProductionHistoryPage> createState() =>
      _ProductionHistoryPageState();
}

class _ProductionHistoryPageState extends ConsumerState<ProductionHistoryPage> {
  final _items = <LightProduction>[];
  ProductionKind? _filter;
  Object? _error;
  bool _loading = false;
  bool _hasMore = false;
  int _nextOffset = 0;
  int _request = 0;

  bool _selecting = false;
  bool _deleting = false;
  final _selected = <String>{};

  void _toggle(LightProduction task) {
    setState(() {
      if (!_selected.add(task.sessionId)) _selected.remove(task.sessionId);
    });
  }

  void _toggleAll() {
    setState(() {
      final all = _items.every((item) => _selected.contains(item.sessionId));
      _selected.clear();
      if (!all) _selected.addAll(_items.map((item) => item.sessionId));
    });
  }

  Future<void> _more(LightProduction task) async {
    final i18n = ref.read(i18nProvider);
    final remove = await showAppSheet<bool>(
      context,
      (sheet) => AppDialogFrame(
        sheet: true,
        title: _historyTitle(i18n, task),
        body: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            ListTile(
              leading: const Icon(Icons.open_in_new_rounded),
              title: Text(i18n.t('light:production.historyControls.resume')),
              onTap: () => Navigator.pop(sheet, false),
            ),
            ListTile(
              key: const Key('production-history-delete-one'),
              textColor: sheet.tokens.dangerInk,
              iconColor: sheet.tokens.dangerInk,
              leading: const Icon(Icons.delete_outline),
              title: Text(i18n.t('light:production.historyControls.delete')),
              onTap: () => Navigator.pop(sheet, true),
            ),
          ],
        ),
      ),
    );
    if (!mounted || remove == null) return;
    if (remove) {
      await _delete([task]);
    } else {
      await _open(task);
    }
  }

  Future<void> _delete(List<LightProduction> items) async {
    if (items.isEmpty || _deleting) return;
    final i18n = ref.read(i18nProvider);
    final ids = items.map((item) => item.sessionId).toList(growable: false);
    final workspace = ref.read(activeWorkspaceProvider).valueOrNull?.currentId;
    final filter = _filter;
    final accepted = await confirmAppAction(
      context,
      title: i18n.t(
        'light:production.historyControls.deleteTitle',
        vars: {'count': ids.length},
      ),
      body: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(i18n.t('light:production.historyControls.deleteBody')),
          const SizedBox(height: 8),
          for (final item in items)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 3),
              child: Text('• ${_historyTitle(i18n, item)}'),
            ),
        ],
      ),
      cancel: i18n.t('common:action.cancel'),
      confirm: i18n.t('light:production.historyControls.confirmDelete'),
      confirmKey: const Key('production-history-confirm-delete'),
      destructive: true,
    );
    if (!accepted ||
        !mounted ||
        filter != _filter ||
        workspace != ref.read(activeWorkspaceProvider).valueOrNull?.currentId) {
      return;
    }
    setState(() => _deleting = true);
    final deleted = <String>{};
    final failed = <String>{...ids};
    Object? error;
    try {
      final api = ref.read(workspaceProvider.notifier);
      for (var offset = 0; offset < ids.length; offset += 100) {
        if (!mounted ||
            workspace !=
                ref.read(activeWorkspaceProvider).valueOrNull?.currentId) {
          break;
        }
        final result = await api.deleteSessions(
          ids.skip(offset).take(100).toList(),
        );
        deleted.addAll(result.deleted);
        failed.removeAll(result.deleted);
      }
    } catch (failure) {
      error = failure;
    } finally {
      if (mounted) {
        if (workspace ==
            ref.read(activeWorkspaceProvider).valueOrNull?.currentId) {
          setState(() {
            _items.removeWhere((item) => deleted.contains(item.sessionId));
            _selected.removeAll(deleted);
            if (_selected.isEmpty && error == null) _selecting = false;
          });
          // Reload the history before a retry, including after an ambiguous response.
          await _load();
          if (mounted) {
            final toast = ref.read(toastProvider.notifier);
            if (error != null) {
              toast.error(errorText(i18n, error));
            } else {
              toast.info(
                i18n.t(
                  'light:production.historyControls.deleteResult',
                  vars: {'deleted': deleted.length, 'failed': failed.length},
                ),
              );
            }
          }
        }
        if (mounted) setState(() => _deleting = false);
      }
    }
  }

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  Future<void> _load({bool append = false}) async {
    if (append && (_loading || !_hasMore)) return;
    final request = ++_request;
    final targetCount = !append && _selecting ? _items.length : 0;
    var offset = append ? _nextOffset : 0;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final api = ref.read(lightProductionApiProvider);
      final incoming = <LightProduction>[];
      var hasMore = false;
      do {
        final page = await api.history(offset: offset, kind: _filter);
        if (!mounted || request != _request) return;
        incoming.addAll(page.items);
        offset += page.items.length;
        hasMore = page.hasMore && page.items.isNotEmpty;
      } while (hasMore && incoming.length < targetCount);
      setState(() {
        if (!append) _items.clear();
        final known = _items.map((item) => item.sessionId).toSet();
        _items.addAll(incoming.where((item) => known.add(item.sessionId)));
        _nextOffset = offset;
        _hasMore = hasMore;
        if (!append) _selected.retainAll(_items.map((item) => item.sessionId));
      });
    } catch (error) {
      if (mounted && request == _request) setState(() => _error = error);
    } finally {
      if (mounted && request == _request) setState(() => _loading = false);
    }
  }

  void _select(int index) {
    if (_deleting) return;
    final kind = index == 0 ? null : ProductionKind.values[index - 1];
    if (kind == _filter) return;
    _filter = kind;
    _selected.clear();
    _items.clear();
    _hasMore = false;
    unawaited(_load());
  }

  Future<void> _open(LightProduction task) async {
    if (task.legacy) {
      await context.push(Paths.lightChat(task.sessionId));
    } else {
      await context.push(Paths.lightProduction(task.sessionId), extra: task);
    }
    if (mounted) await _load();
  }

  @override
  Widget build(BuildContext context) {
    ref.listen(
      activeWorkspaceProvider.select((value) => value.valueOrNull?.currentId),
      (_, _) {
        _items.clear();
        _selected.clear();
        _selecting = false;
        _hasMore = false;
        unawaited(_load());
      },
    );
    final i18n = ref.watch(i18nProvider);
    final t = context.tokens;
    String text(String key, {Map<String, Object?>? vars}) =>
        i18n.t('light:production.historyControls.$key', vars: vars);
    return Scaffold(
      backgroundColor: t.bg,
      appBar: AppBar(
        titleSpacing: 0,
        title: Text(
          i18n.t('light:production.history'),
          style: TextStyle(
            color: t.ink,
            fontSize: FontSizes.xl2,
            fontWeight: FontWeight.w800,
          ),
        ),
        centerTitle: false,
        actions: [
          TextButton(
            key: const Key('production-history-manage'),
            onPressed: _deleting || (!_selecting && _items.isEmpty)
                ? null
                : () => setState(() {
                    _selecting = !_selecting;
                    _selected.clear();
                  }),
            child: Text(text(_selecting ? 'done' : 'manage')),
          ),
        ],
      ),
      body: SafeArea(
        top: false,
        child: Column(
          children: [
            DefaultTabController(
              length: ProductionKind.values.length + 1,
              child: IgnorePointer(
                ignoring: _deleting,
                child: TabBar(
                  isScrollable: true,
                  tabAlignment: TabAlignment.start,
                  padding: const EdgeInsets.symmetric(horizontal: 8),
                  labelColor: t.ink,
                  unselectedLabelColor: t.n700,
                  labelStyle: const TextStyle(
                    fontSize: FontSizes.base,
                    fontWeight: FontWeight.w700,
                  ),
                  unselectedLabelStyle: const TextStyle(
                    fontSize: FontSizes.base,
                  ),
                  indicatorColor: t.a700,
                  dividerColor: t.hair,
                  onTap: _select,
                  tabs: [
                    Tab(
                      key: const Key('production-filter-all'),
                      text: i18n.t('light:production.all'),
                    ),
                    for (final kind in ProductionKind.values)
                      Tab(
                        key: Key('production-filter-${kind.id}'),
                        text: kind.label(i18n),
                      ),
                  ],
                ),
              ),
            ),
            if (_selecting)
              Padding(
                padding: const EdgeInsets.symmetric(horizontal: 16),
                child: Row(
                  children: [
                    Expanded(
                      child: Text(
                        text('selected', vars: {'count': _selected.length}),
                      ),
                    ),
                    TextButton(
                      key: const Key('production-history-select-all'),
                      onPressed: _deleting || _items.isEmpty
                          ? null
                          : _toggleAll,
                      child: Text(
                        text(
                          _items.isNotEmpty && _selected.length == _items.length
                              ? 'clearAll'
                              : 'selectAll',
                        ),
                      ),
                    ),
                  ],
                ),
              ),
            Expanded(
              child: RefreshIndicator(
                onRefresh: () => _deleting ? Future<void>.value() : _load(),
                child: ListView(
                  key: ValueKey(_filter),
                  padding: const EdgeInsets.all(16),
                  physics: const AlwaysScrollableScrollPhysics(),
                  children: [
                    for (final task in _items) ...[
                      _HistoryTile(
                        task: task,
                        selecting: _selecting,
                        selected: _selected.contains(task.sessionId),
                        onTap: _deleting
                            ? null
                            : () => _selecting ? _toggle(task) : _open(task),
                        onMore: _deleting ? null : () => _more(task),
                      ),
                      const SizedBox(height: 10),
                    ],
                    if (_loading)
                      const Padding(
                        padding: EdgeInsets.all(16),
                        child: LinearProgressIndicator(),
                      )
                    else if (_error != null)
                      Column(
                        children: [
                          Text(errorText(i18n, _error!)),
                          TextButton(
                            onPressed: _load,
                            child: Text(i18n.t('common:action.retry')),
                          ),
                        ],
                      )
                    else if (_items.isEmpty)
                      Padding(
                        padding: const EdgeInsets.symmetric(vertical: 30),
                        child: Text(
                          i18n.t('light:production.emptyHistory'),
                          textAlign: TextAlign.center,
                          style: TextStyle(color: t.n800),
                        ),
                      ),
                    if (_hasMore && !_loading)
                      TextButton(
                        onPressed: _deleting ? null : () => _load(append: true),
                        child: Text(i18n.t('light:production.more')),
                      ),
                  ],
                ),
              ),
            ),
            if (_selecting)
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 8, 16, 8),
                child: SizedBox(
                  width: double.infinity,
                  child: FilledButton(
                    key: const Key('production-history-delete-selected'),
                    style: FilledButton.styleFrom(
                      backgroundColor: t.dangerInk,
                      foregroundColor: t.card,
                    ),
                    onPressed: _deleting || _selected.isEmpty
                        ? null
                        : () => _delete([
                            for (final task in _items)
                              if (_selected.contains(task.sessionId)) task,
                          ]),
                    child: Text(
                      text('deleteSelected', vars: {'count': _selected.length}),
                    ),
                  ),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

String _historyTitle(I18nState i18n, LightProduction task) => [
  if (task.legacy) task.title,
  task.posterTitle,
  task.productName,
  task.brief,
  if (task.kind == ProductionKind.video &&
      task.shop.trim().isEmpty &&
      (task.referenceExampleId != null ||
          task.kind.templates.contains(task.template)))
    productionStyleLabel(i18n, task),
  [task.shop, task.kind.label(i18n)].where((s) => s.isNotEmpty).join(' · '),
].firstWhere((value) => value.trim().isNotEmpty);

class _HistoryTile extends ConsumerWidget {
  const _HistoryTile({
    required this.task,
    required this.onTap,
    required this.onMore,
    required this.selecting,
    required this.selected,
  });

  final LightProduction task;
  final VoidCallback? onTap, onMore;
  final bool selecting, selected;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final media = task.output ?? task.materials.firstOrNull;
    final title = _historyTitle(i18n, task);
    final statusColor = switch (task.status) {
      'failed' || 'blocked' => t.dangerInk,
      'completed' || 'working' => t.s800,
      _ => t.a700,
    };
    return Material(
      color: selected ? t.hairSoft : t.bg,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(16),
        side: BorderSide(color: t.hair),
      ),
      child: InkWell(
        key: Key('production-history-${task.sessionId}'),
        borderRadius: BorderRadius.circular(16),
        onTap: onTap,
        child: Padding(
          padding: const EdgeInsets.all(10),
          child: Row(
            children: [
              if (selecting)
                Checkbox(
                  key: Key('production-history-check-${task.sessionId}'),
                  value: selected,
                  semanticLabel: title,
                  onChanged: onTap == null ? null : (_) => onTap!(),
                ),
              SizedBox(
                width: 74,
                height: 60,
                child: media != null
                    ? ProductionThumbnail(media: media)
                    : DecoratedBox(
                        decoration: BoxDecoration(
                          color: t.surface,
                          borderRadius: BorderRadius.circular(12),
                        ),
                        child: Icon(switch (task.kind) {
                          ProductionKind.menu => Icons.restaurant_menu,
                          ProductionKind.poster => Icons.image_outlined,
                          _ => Icons.movie_outlined,
                        }, color: t.n800),
                      ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      title,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        fontSize: FontSizes.lg,
                        color: t.ink,
                        fontWeight: FontWeight.w800,
                      ),
                    ),
                    const SizedBox(height: 4),
                    Text(
                      [
                        task.kind.label(i18n),
                        if (task.updatedAt case final date?)
                          lightActivityDate(date, i18n),
                      ].join(' · '),
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(fontSize: FontSizes.sm, color: t.n700),
                    ),
                    if (task.status != 'completed' && !task.legacy)
                      Text(
                        i18n.t('light:production.status.${task.status}'),
                        style: TextStyle(
                          color: statusColor,
                          fontSize: FontSizes.xs,
                        ),
                      ),
                  ],
                ),
              ),
              const SizedBox(width: 6),
              if (!selecting)
                IconButton(
                  key: Key('production-history-more-${task.sessionId}'),
                  tooltip: i18n.t('light:production.more'),
                  onPressed: onMore,
                  icon: const Icon(Icons.more_horiz),
                ),
            ],
          ),
        ),
      ),
    );
  }
}
