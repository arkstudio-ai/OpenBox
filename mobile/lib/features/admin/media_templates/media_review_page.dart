import 'dart:async';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/admin_api.dart';
import '../models/admin_data.dart';
import '../state/admin_load_state.dart';
import '../widgets/admin_widgets.dart';
import 'media_review_detail_page.dart';

class AdminMediaReviewPage extends ConsumerStatefulWidget {
  const AdminMediaReviewPage({super.key, required this.onExit});

  final VoidCallback onExit;

  @override
  ConsumerState<AdminMediaReviewPage> createState() => _ReviewQueueState();
}

class _ReviewQueueState
    extends AdminLoadState<AdminMediaTemplatePage, AdminMediaReviewPage> {
  static const _limit = 30;
  String _status = 'pending';
  int _offset = 0;

  @override
  Future<AdminMediaTemplatePage> fetch(CancelToken cancel) =>
      api.mediaTemplates(
        status: _status,
        offset: _offset,
        limit: _limit,
        cancel: cancel,
      );

  Future<void> _open(String id) async {
    await Navigator.of(context).push<void>(
      MaterialPageRoute(builder: (_) => AdminMediaReviewDetailPage(id: id)),
    );
    if (!mounted) return;
    await reload();
    if (mounted && _offset > 0 && data?.items.isEmpty == true) {
      _showPage(_offset - _limit);
    }
  }

  static bool _builtin(AdminRecord row) => row.string('source') == 'builtin';

  void _showPage(int offset) {
    setState(() => _offset = offset);
    unawaited(reload(clear: true));
  }

  @override
  Widget build(BuildContext context) {
    final i = i18n;
    return Scaffold(
      appBar: AppBar(
        leading: BackButton(onPressed: widget.onExit),
        title: Text(i.t('admin:mediaTemplates.title')),
      ),
      body: Column(
        children: [
          AdminScopePicker(
            label: i.t('admin:mobile.reviewQueue'),
            options: {
              for (final status in ['pending', 'listed', 'rejected'])
                status: i.t('admin:mediaTemplates.status.$status'),
            },
            value: _status,
            onChanged: loading
                ? null
                : (status) {
                    _status = status;
                    _showPage(0);
                  },
            trailing: IconButton(
              onPressed: loading ? null : reload,
              tooltip: i.t('admin:mobile.refresh'),
              icon: const Icon(Icons.refresh),
            ),
          ),
          Expanded(
            child: loadable(
              (page) => AdminList(
                onRefresh: reload,
                children: [
                  if (page.items.isEmpty)
                    AdminCard(child: Text(i.t('admin:mediaTemplates.empty'))),
                  for (final row in page.items)
                    AdminRecordTile(
                      title: row.string('title'),
                      subtitle: [
                        row.string('scene_label'),
                        if (row.integer('version') > 0)
                          'v${row.integer('version')}',
                        if (_builtin(row)) i.t('admin:mediaTemplates.builtin'),
                      ].where((part) => part.isNotEmpty).join(' · '),
                      // Built-in templates ship with the server and have no
                      // review record to open, as on the Web.
                      onTap: _builtin(row)
                          ? null
                          : () => _open(row.string('id')),
                    ),
                  if (_offset > 0 || page.hasMore)
                    Row(
                      mainAxisAlignment: MainAxisAlignment.spaceBetween,
                      children: [
                        TextButton.icon(
                          onPressed: loading || _offset == 0
                              ? null
                              : () => _showPage(_offset - _limit),
                          icon: const Icon(Icons.chevron_left),
                          label: Text(i.t('admin-skills:list.previous')),
                        ),
                        TextButton.icon(
                          onPressed: loading || !page.hasMore
                              ? null
                              : () => _showPage(_offset + _limit),
                          icon: const Icon(Icons.chevron_right),
                          label: Text(i.t('admin-skills:list.next')),
                        ),
                      ],
                    ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}
