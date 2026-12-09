import 'dart:async';

import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/auth_store.dart';
import '../../../shared/models/interaction.dart';
import '../../../shared/models/json.dart';
import '../../../shared/ws/ws_client.dart';
import '../api/chat_api.dart';
import 'question_draft.dart';

/// Pending questions grouped by session, mirroring frontend-v2
/// `features/chat/stores/pending.ts` + its WS wiring. A tool call waiting for
/// approval is one of them: a card whose `detail.kind` is `approval`
/// (docs/plans/durable-approvals.md).
class PendingState {
  const PendingState({this.questions = const {}});

  final Map<String, List<QuestionRequest>> questions;

  List<QuestionRequest> questionsOf(String sessionId) =>
      questions[sessionId] ?? const [];
}

class PendingStore extends Notifier<PendingState> {
  StreamSubscription<WsEvent>? _sub;
  final _closed = <String>{};
  int _epoch = 0;
  int _refreshSequence = 0;
  int _questionRevision = 0;
  final _questionVersions = <String, int>{};

  @override
  PendingState build() {
    ref.watch(authProvider.select((s) => s.userId));
    _closed.clear();
    _questionRevision = 0;
    _questionVersions.clear();
    _epoch++;
    _sub?.cancel();
    _sub = ref.watch(wsClientProvider).events.listen(_onWsEvent);
    ref.onDispose(() {
      _epoch++;
      _sub?.cancel();
    });
    return const PendingState();
  }

  void _onWsEvent(WsEvent event) {
    switch (event.type) {
      case 'question.asked' || 'question.updated':
        addQuestion(QuestionRequest.fromJson(event.data));
      case 'question.replied' || 'question.rejected' || 'question.cancelled':
        removeQuestion(_requestId(event.data));
    }
  }

  /// The backend's replied/rejected events carry the request under `id`
  /// (`question/question.py`); older builds read `request_id` only, so an
  /// answered card never left the screen and every further tap was answered
  /// with 404.
  static String _requestId(Map<String, dynamic> data) =>
      asString(data['request_id']) ?? asString(data['id']) ?? '';

  /// Seed from `GET /api/agent/question` on session open.
  void seed(List<QuestionRequest> questions, {int? readRevision}) {
    final questionMap = <String, List<QuestionRequest>>{};
    for (final q in questions.where(
      (q) => !_closed.contains(q.id) && q.status == 'pending',
    )) {
      final existing = state
          .questionsOf(q.sessionId)
          .where((item) => item.id == q.id)
          .firstOrNull;
      final latest =
          existing != null && existing.draftRevision > q.draftRevision
          ? existing
          : q;
      questionMap.putIfAbsent(q.sessionId, () => []).add(latest);
      ref.read(questionDraftProvider.notifier).hydrate(latest);
    }
    final receivedIds = {
      for (final list in questionMap.values)
        for (final q in list) q.id,
    };
    for (final list in state.questions.values) {
      for (final live in list) {
        if (receivedIds.contains(live.id)) continue;
        if (readRevision != null &&
            (_questionVersions[live.id] ?? 0) > readRevision &&
            !_closed.contains(live.id)) {
          questionMap.putIfAbsent(live.sessionId, () => []).add(live);
          receivedIds.add(live.id);
        } else {
          _closed.add(live.id);
        }
      }
    }
    while (_closed.length > 1000) {
      _closed.remove(_closed.first);
    }
    _questionVersions.removeWhere((id, _) => !receivedIds.contains(id));
    state = PendingState(questions: questionMap);
    ref.read(questionDraftProvider.notifier).keepOnly({
      for (final list in questionMap.values)
        for (final q in list) q.id,
    });
  }

  void addQuestion(QuestionRequest request) {
    if (request.id.isEmpty ||
        _closed.contains(request.id) ||
        request.status != 'pending') {
      return;
    }
    final list = state.questionsOf(request.sessionId);
    final existing = list.where((q) => q.id == request.id).firstOrNull;
    // Events arrive in order, so one with the same draft revision is the
    // card's newer state (an approval card whose run died loses its
    // countdown); only an older draft is stale. The draft keeps its own
    // revision check (`hydrate`).
    if (existing != null && existing.draftRevision > request.draftRevision) {
      return;
    }
    ref.read(questionDraftProvider.notifier).hydrate(request);
    _questionVersions[request.id] = ++_questionRevision;
    state = PendingState(
      questions: {
        ...state.questions,
        request.sessionId: existing == null
            ? [...list, request]
            : [for (final q in list) q.id == request.id ? request : q],
      },
    );
  }

  void removeQuestion(String requestId) {
    if (requestId.isEmpty) return;
    _closed.add(requestId);
    _questionRevision++;
    _questionVersions.remove(requestId);
    if (_closed.length > 1000) _closed.remove(_closed.first);
    ref.read(questionDraftProvider.notifier).discard(requestId);
    state = PendingState(
      questions: {
        for (final entry in state.questions.entries)
          entry.key: entry.value.where((q) => q.id != requestId).toList(),
      },
    );
  }

  Future<void> refreshQuestions() async {
    final epoch = _epoch;
    final sequence = ++_refreshSequence;
    final readRevision = _questionRevision;
    try {
      final questions = await ref.read(chatApiProvider).listQuestions();
      if (epoch != _epoch || sequence != _refreshSequence) return;
      seed(questions, readRevision: readRevision);
    } catch (_) {
      /* A failed read must not discard pending cards or drafts. */
    }
  }
}

final pendingProvider = NotifierProvider<PendingStore, PendingState>(
  PendingStore.new,
);
