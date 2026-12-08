part of 'admin_api.dart';

typedef AdminMediaTemplatePage = ({List<AdminRecord> items, bool hasMore});

extension AdminMediaTemplateApi on AdminApi {
  static const _mediaTemplates = '/api/media-templates/admin';

  String _mediaTemplate(String id) => '$_mediaTemplates/${_id(id)}';

  Future<AdminMediaTemplatePage> mediaTemplates({
    required String status,
    required int offset,
    required int limit,
    required CancelToken cancel,
  }) async {
    final page = await _record(
      _mediaTemplates,
      query: {'status': status, 'offset': offset, 'limit': limit},
      cancel: cancel,
    );
    if (page.data['items'] is! List) {
      throw const FormatException('Expected a media template list');
    }
    return (items: page.records('items'), hasMore: page.flag('has_more'));
  }

  Future<AdminRecord> mediaTemplateDetail(String id, CancelToken cancel) =>
      _record(_mediaTemplate(id), cancel: cancel);

  Future<String> startMediaTemplateTrial(String id, CancelToken cancel) async {
    final trial = await _record(
      '${_mediaTemplate(id)}/trial',
      method: 'POST',
      cancel: cancel,
    );
    final sessionId = trial.string('session_id');
    if (sessionId.isEmpty) {
      throw const FormatException('Missing administrator trial session');
    }
    return sessionId;
  }

  Future<AdminRecord?> mediaTemplateTrialOutput(
    String sessionId,
    CancelToken cancel,
  ) async {
    final trial = await _record(
      '/api/light/productions/${_id(sessionId)}',
      cancel: cancel,
    );
    final output = trial.record('output');
    return trial.string('status') == 'completed' &&
            output.string('id').isNotEmpty
        ? output
        : null;
  }

  Future<void> confirmMediaTemplateTrial(
    String id,
    String sessionId,
    String outputId,
    CancelToken cancel,
  ) async {
    await _request(
      '${_mediaTemplate(id)}/confirm',
      method: 'POST',
      data: {'session_id': sessionId, 'output_asset_id': outputId},
      cancel: cancel,
    );
  }

  Future<void> listMediaTemplate(
    String id,
    String sessionId,
    CancelToken cancel,
  ) async {
    if (sessionId.isEmpty) {
      throw ArgumentError('The administrator trial session is required');
    }
    await _request(
      '${_mediaTemplate(id)}/decision',
      method: 'POST',
      data: {'decision': 'listed', 'admin_trial_session_id': sessionId},
      cancel: cancel,
    );
  }

  Future<void> rejectMediaTemplate(
    String id,
    String reason,
    CancelToken cancel,
  ) async {
    _reason(reason);
    await _request(
      '${_mediaTemplate(id)}/decision',
      method: 'POST',
      data: {'decision': 'rejected', 'reason': reason.trim()},
      cancel: cancel,
    );
  }
}
