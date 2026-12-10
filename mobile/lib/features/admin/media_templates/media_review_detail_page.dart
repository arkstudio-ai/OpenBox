import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../../shared/config/env.dart';
import '../../../shared/router/paths.dart';
import '../../../shared/utils/error_text.dart';
import '../../../shared/widgets/media_viewer.dart';
import '../../../shared/widgets/toast.dart';
import '../api/admin_api.dart';
import '../models/admin_data.dart';
import '../state/admin_load_state.dart';
import '../widgets/admin_confirm.dart';
import '../widgets/admin_widgets.dart';

class AdminMediaReviewDetailPage extends ConsumerStatefulWidget {
  const AdminMediaReviewDetailPage({super.key, required this.id});

  final String id;

  @override
  ConsumerState<AdminMediaReviewDetailPage> createState() =>
      _ReviewDetailState();
}

typedef _ReviewDetail = ({AdminRecord edition, AdminRecord? output});

class _ReviewDetailState
    extends AdminLoadState<_ReviewDetail, AdminMediaReviewDetailPage> {
  final _actions = CancelToken();
  bool _busy = false;
  bool get _canAct => !_busy && !loading && loadError == null;

  @override
  Future<_ReviewDetail> fetch(CancelToken cancel) async {
    final edition = await api.mediaTemplateDetail(widget.id, cancel);
    final trial = edition.record('admin_trial');
    final sessionId = trial.string('session_id');
    final output =
        edition.string('status') == 'pending' &&
            trial.string('status') == 'completed' &&
            sessionId.isNotEmpty &&
            !trial.flag('confirmed')
        ? await api.mediaTemplateTrialOutput(sessionId, cancel)
        : null;
    return (edition: edition, output: output);
  }

  @override
  void dispose() {
    _actions.cancel('Media template review closed');
    super.dispose();
  }

  Future<void> _perform(Future<void> Function() action) async {
    if (!_canAct) return;
    setState(() => _busy = true);
    try {
      await action();
    } catch (error) {
      if (mounted) {
        ref.read(toastProvider.notifier).error(errorText(i18n, error));
      }
    } finally {
      if (mounted) {
        setState(() => _busy = false);
        await reload();
      }
    }
  }

  Future<void> _openTrial(String sessionId) async {
    if (!mounted) return;
    api.checkAccess();
    await context.push(Paths.lightProduction(sessionId));
  }

  Future<void> _decide(AdminRecord row, {required bool list}) async {
    final title = i18n.t(
      list ? 'admin:mediaTemplates.list' : 'admin:mediaTemplates.reject',
    );
    final sessionId = row.record('admin_trial').string('session_id');
    final client = api;
    final saved = await confirmAdminAction(
      context,
      title: title,
      body: i18n.t(
        list
            ? 'admin:mediaTemplates.listPrompt'
            : 'admin:mediaTemplates.rejectPrompt',
        vars: {'title': row.string('title')},
      ),
      confirm: title,
      requireReason: !list,
      retryOnError: false,
      run: (note, cancel) => list
          ? client.listMediaTemplate(widget.id, sessionId, cancel)
          : client.rejectMediaTemplate(widget.id, note, cancel),
    );
    if (!mounted) return;
    if (saved) {
      Navigator.of(context).pop();
    } else {
      await reload();
    }
  }

  Widget _attachment(AdminRecord media, String label) {
    final mime = media.string('mime');
    final video = mime.startsWith('video/');
    final url = media.string('media_url');
    final base = Uri.parse(Env.apiBase);
    final source = Uri.tryParse(url);
    final uri = url.isEmpty || source == null ? null : base.resolveUri(source);
    final playable =
        uri != null &&
        uri.hasAuthority &&
        (uri.scheme == 'https' ||
            (!Env.isProduction &&
                uri.scheme == base.scheme &&
                uri.authority == base.authority)) &&
        (video || mime.startsWith('image/'));
    final missing = i18n.t('admin:mediaTemplates.mediaUnavailable');
    return AdminRecordTile(
      title: label,
      subtitle: playable ? media.string('name') : missing,
      leading: Icon(video ? Icons.play_circle_outline : Icons.image_outlined),
      onTap: playable
          ? () => Navigator.of(context).push<void>(
              MaterialPageRoute(
                fullscreenDialog: true,
                builder: (_) => MediaViewer(
                  title: label,
                  child: video
                      ? MediaPreviewVideo(
                          source: uri.toString(),
                          failedText: missing,
                        )
                      : MediaPreviewImage(
                          url: uri.toString(),
                          failedText: missing,
                        ),
                ),
              ),
            )
          : null,
    );
  }

  Widget _authorTrial(AdminRecord row) {
    final input = row.record('input');
    final dishes = input.records('dishes');
    return AdminCard(
      title: i18n.t('admin:mediaTemplates.authorTrial'),
      child: row.string('trial_session_id').isEmpty
          ? Text(i18n.t('admin:mediaTemplates.directSubmission'))
          : Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                for (final field in [
                  'shop',
                  'product_name',
                  'poster_title',
                  'promotion_brief',
                  'brief',
                  'script',
                  'reference_copy',
                  'notes',
                ])
                  if (input.string(field).isNotEmpty)
                    AdminField(
                      i18n.t('admin:mediaTemplates.input.$field'),
                      input.string(field),
                    ),
                if (dishes.isNotEmpty)
                  AdminField(
                    i18n.t('admin:mediaTemplates.input.dishes'),
                    dishes
                        .map(
                          (dish) =>
                              '${dish.string('name')} ${dish.string('price')}'
                                  .trim(),
                        )
                        .join('\n'),
                  ),
                for (final media in row.records('materials'))
                  _attachment(
                    media,
                    media.string(
                      'name',
                      i18n.t('admin:mediaTemplates.material'),
                    ),
                  ),
                _attachment(
                  row.record('trial_result'),
                  i18n.t('admin:mediaTemplates.authorResult'),
                ),
              ],
            ),
    );
  }

  Widget _adminTrial(AdminRecord row, AdminRecord? output) {
    final i = i18n;
    final trial = row.record('admin_trial');
    final sessionId = trial.string('session_id');
    final status = trial.string('status', 'idle');
    final confirmed = trial.flag('confirmed');
    final outputId = output?.string('id') ?? '';
    return AdminCard(
      title: i.t('admin:mediaTemplates.adminTrial'),
      child: row.string('source') != 'creator'
          ? Text(i.t('admin:mediaTemplates.legacyTrial'))
          : Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Text(
                  adminLabel(
                    i,
                    'admin:mediaTemplates.trialStatus',
                    confirmed ? 'confirmed' : status,
                  ),
                ),
                if (!confirmed) Text(i.t('admin:mediaTemplates.trialRequired')),
                if (output != null)
                  AdminField(
                    i.t('admin:mediaTemplates.result'),
                    output.string('name', outputId),
                  ),
                if (_busy) const LinearProgressIndicator(),
                if (sessionId.isNotEmpty)
                  OutlinedButton(
                    onPressed: _canAct
                        ? () => _perform(() => _openTrial(sessionId))
                        : null,
                    child: Text(
                      i.t(
                        status == 'completed'
                            ? 'admin:mediaTemplates.viewResult'
                            : 'admin:mediaTemplates.resumeTrial',
                      ),
                    ),
                  ),
                if (sessionId.isEmpty || status == 'failed')
                  OutlinedButton(
                    onPressed: _canAct
                        ? () => _perform(() async {
                            final id = await api.startMediaTemplateTrial(
                              widget.id,
                              _actions,
                            );
                            await _openTrial(id);
                          })
                        : null,
                    child: Text(
                      i.t(
                        sessionId.isEmpty
                            ? 'admin:mediaTemplates.startTrial'
                            : 'admin:mediaTemplates.retryTrial',
                      ),
                    ),
                  ),
                if (sessionId.isNotEmpty && outputId.isNotEmpty && !confirmed)
                  OutlinedButton(
                    onPressed: _canAct
                        ? () => _perform(
                            () => api.confirmMediaTemplateTrial(
                              widget.id,
                              sessionId,
                              outputId,
                              _actions,
                            ),
                          )
                        : null,
                    child: Text(i.t('admin:mediaTemplates.confirmResult')),
                  ),
              ],
            ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final i = i18n;
    final row = data?.edition;
    final pending = row?.string('status') == 'pending';
    final trial = row?.record('admin_trial');
    final canList =
        _canAct &&
        trial?.flag('confirmed') == true &&
        trial?.string('session_id').isNotEmpty == true;
    return Scaffold(
      appBar: AppBar(
        title: Text(i.t('admin:mediaTemplates.entry')),
        actions: [
          IconButton(
            onPressed: loading || _busy ? null : reload,
            tooltip: i.t('admin:mobile.refresh'),
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: loadable((detail) {
        final edition = detail.edition;
        return AdminList(
          onRefresh: _busy ? null : reload,
          children: [
            AdminCard(
              title: edition.string('title'),
              subtitle: edition.classification(
                i.t('admin:mediaTemplates.universal'),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  AdminPill(
                    adminLabel(
                      i,
                      'admin:mediaTemplates.status',
                      edition.string('status'),
                    ),
                    status: edition.string('status'),
                  ),
                  _attachment(
                    edition.record('original'),
                    i.t('admin:mediaTemplates.original'),
                  ),
                  if (edition.string('recipe').isNotEmpty)
                    AdminField(
                      i.t('admin:mediaTemplates.recipe'),
                      edition.string('recipe'),
                    ),
                ],
              ),
            ),
            if (edition.string('source') == 'creator') _authorTrial(edition),
            if (pending) _adminTrial(edition, detail.output),
            for (final decision in edition.records('decisions'))
              if (decision.string('reason').isNotEmpty)
                AdminCard(
                  title: adminLabel(
                    i,
                    'admin:mediaTemplates.status',
                    decision.string('decision'),
                  ),
                  child: Text(decision.string('reason')),
                ),
          ],
        );
      }),
      bottomNavigationBar: row != null && pending
          ? AdminActionBar(
              primary: FilledButton(
                onPressed: canList ? () => _decide(row, list: true) : null,
                child: Text(i.t('admin:mediaTemplates.list')),
              ),
              secondary: OutlinedButton(
                onPressed: _canAct ? () => _decide(row, list: false) : null,
                child: Text(i.t('admin:mediaTemplates.reject')),
              ),
            )
          : null,
    );
  }
}
