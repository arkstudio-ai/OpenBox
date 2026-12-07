import 'package:dio/dio.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/api_error.dart';
import '../../../shared/api/providers.dart';
import '../../../shared/models/app_config.dart';
import '../../../shared/models/interaction.dart';
import '../../../shared/models/json.dart';
import '../../../shared/models/message.dart';
import '../../../shared/models/resource.dart';
import '../../../shared/models/session.dart';
import '../utils/reasoning.dart';

/// A queued message Stop canceled before any run claimed it, handed back
/// for the composer (docs/plans/stop-returns-queued-input.md).
class ReturnedInput {
  const ReturnedInput({
    required this.id,
    required this.text,
    this.clientMessageId,
    this.selectedSkills = const [],
    this.attachments = const [],
  });

  final String id;
  final String? clientMessageId;

  /// Without the `@skill:` prefix the composer adds on send.
  final String text;
  final List<String> selectedSkills;

  /// Resource-centre entries; deleted files are already left out.
  final List<Resource> attachments;

  static ReturnedInput fromJson(Map<String, dynamic> json) => ReturnedInput(
    id: asString(json['id']) ?? '',
    clientMessageId: asString(json['clientMessageId']),
    text: asString(json['text']) ?? '',
    selectedSkills: [
      for (final name in asList(json['selectedSkills']))
        if (name is String) name,
    ],
    attachments: [
      for (final item in asList(
        json['attachments'],
      ).whereType<Map<String, dynamic>>())
        Resource.fromJson(item),
    ],
  );
}

/// One slice of a conversation from `GET …/history`, oldest message first.
class HistoryPage {
  const HistoryPage({this.messages = const [], this.hasMore = false});

  final List<ChatMessage> messages;

  /// Older messages exist before the first one here. Always false for a
  /// catch-up read (`after`), which says nothing about what precedes it.
  final bool hasMore;
}

/// The message a history read was anchored to is gone — regenerate, dismiss
/// or revert deleted it — so what the client holds for that session no
/// longer lines up with the server.
bool isHistoryCursorGone(Object error) =>
    apiErrorOf(error)?.code == 'HISTORY_CURSOR_GONE';

/// Chat REST calls (web `features/chat/api/*`). Everything the client sends
/// goes over REST; streaming arrives via WS.
class ChatApi {
  ChatApi(this._dio);

  final Dio _dio;

  /// A slice of the conversation for the chat view: with no cursor the newest
  /// [turns] turns, with [before] the [turns] turns preceding that message,
  /// with [after] that message and everything newer. A turn runs from one
  /// user message to the next and is never split across pages.
  ///
  /// This replaced walking the whole history 200 messages at a time on every
  /// refresh — about a megabyte a second during a run in a long chat.
  Future<HistoryPage> history(
    String sessionId, {
    int? turns,
    String? before,
    String? after,
  }) async {
    final resp = await _dio.get<Map<String, dynamic>>(
      '/api/agent/session/$sessionId/history',
      queryParameters: {'turns': ?turns, 'before': ?before, 'after': ?after},
    );
    final data = resp.data ?? const <String, dynamic>{};
    return HistoryPage(
      messages: asList(
        data['messages'],
      ).whereType<Map<String, dynamic>>().map(ChatMessage.fromJson).toList(),
      hasMore: asBool(data['has_more']) ?? false,
    );
  }

  Future<Session> getSession(String sessionId) async {
    final resp = await _dio.get<Map<String, dynamic>>(
      '/api/agent/session/$sessionId',
    );
    return Session.fromJson(resp.data ?? const {});
  }

  /// First-send session creation (web `useStartChat` → `useCreateSession`).
  Future<Session> createSession({
    String? projectId,
    String model = '',
    String agent = 'build',
    Variant? variant,
  }) async {
    final resp = await _dio.post<Map<String, dynamic>>(
      '/api/agent/session',
      data: {
        'project_id': ?projectId,
        'model': model,
        'agent': agent,
        if (variant != null) 'variant': variant.level,
      },
    );
    return Session.fromJson(resp.data ?? const {});
  }

  /// `POST …/prompt_async` → `{ok: true}`; output arrives over WS.
  ///
  /// [variant] is tri-state: omit it to keep the conversation's stored
  /// reasoning effort, pass one carrying null to clear the override.
  Future<void> promptAsync(
    String sessionId, {
    required String text,
    required String clientMessageId,
    String? voiceAssetId,
    String? agent,
    String? model,
    bool? modelSelected,
    Variant? variant,
    String? videoModel,
    String? videoResolution,
    List<String> attachments = const [],
    List<String> selectedSkills = const [],
  }) async {
    await _dio.post<dynamic>(
      '/api/agent/session/$sessionId/prompt_async',
      data: {
        'text': text,
        'client_message_id': clientMessageId,
        'voice_asset_id': ?voiceAssetId,
        'agent': ?agent,
        if (model != null && model.isNotEmpty) 'model': model,
        'model_selected': ?modelSelected,
        if (variant != null) 'variant': variant.level,
        // Only an actual pick travels: sending the resolved default would pin
        // every turn to a model the person never chose, and video pins cost.
        if (videoModel != null && videoModel.isNotEmpty)
          'video_model': videoModel,
        if (videoResolution != null && videoResolution.isNotEmpty)
          'video_resolution': videoResolution,
        if (attachments.isNotEmpty) 'attachments': attachments,
        if (selectedSkills.isNotEmpty) 'selected_skills': selectedSkills,
      },
    );
  }

  /// Stops the session; returns the queued messages the stop canceled.
  Future<List<ReturnedInput>> abort(String sessionId) async {
    final resp = await _dio.post<dynamic>(
      '/api/agent/session/$sessionId/abort',
    );
    final data = resp.data;
    return [
      if (data is Map<String, dynamic>)
        for (final item in asList(
          data['returnedInputs'],
        ).whereType<Map<String, dynamic>>())
          ReturnedInput.fromJson(item),
    ];
  }

  Future<Map<String, dynamic>> retryVideoAnalysis(
    String sessionId,
    String partId,
  ) async {
    final result = await _dio.post<Map<String, dynamic>>(
      '/api/agent/session/$sessionId/video-analysis/$partId/retry',
      options: Options(receiveTimeout: const Duration(minutes: 4)),
    );
    return asMap(result.data?['metadata']);
  }

  Future<void> regenerate(
    String sessionId,
    String messageId, {
    String? model,
  }) async {
    await _dio.post<dynamic>(
      '/api/agent/session/$sessionId/regenerate/$messageId',
      data: {'model': ?model},
    );
  }

  Future<void> dismissMessage(String sessionId, String messageId) async {
    await _dio.delete<dynamic>(
      '/api/agent/session/$sessionId/message/$messageId',
    );
  }

  Future<void> setReaction(
    String sessionId,
    String messageId,
    String? reaction,
  ) async {
    await _dio.post<dynamic>(
      '/api/agent/session/$sessionId/message/$messageId/reaction',
      data: {'reaction': reaction},
    );
  }

  /// Fork the conversation at a message into a new session
  /// (web `chat:meta.forkMessage`).
  Future<Session> fork(String sessionId, String messageId) async {
    final resp = await _dio.post<Map<String, dynamic>>(
      '/api/agent/session/$sessionId/fork',
      data: {'message_id': messageId},
    );
    return Session.fromJson(resp.data ?? const {});
  }

  /// Insert a user task into the list (web `useAddTodoItem`).
  Future<void> addTodoItem(
    String sessionId,
    String subject, {
    String? afterId,
  }) async {
    await _dio.post<dynamic>(
      '/api/agent/session/$sessionId/todo/items',
      data: {'subject': subject, 'after_id': ?afterId},
    );
  }

  Future<void> removeTodoItem(String sessionId, String itemId) async {
    await _dio.delete<dynamic>(
      '/api/agent/session/$sessionId/todo/items/$itemId',
    );
  }

  Future<void> acceptPlan(String sessionId) async {
    await _dio.post<dynamic>('/api/agent/session/$sessionId/plan/accept');
  }

  Future<void> rejectPlan(String sessionId) async {
    await _dio.post<dynamic>('/api/agent/session/$sessionId/plan/reject');
  }

  Future<AppConfig> getConfig() async {
    final resp = await _dio.get<Map<String, dynamic>>('/api/agent/config');
    return AppConfig.fromJson(resp.data ?? const {});
  }

  Future<List<AgentInfo>> listAgents() async {
    final resp = await _dio.get<List<dynamic>>('/api/agent/agent');
    return (resp.data ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(AgentInfo.fromJson)
        .toList();
  }

  Future<List<PermissionRequest>> listPermissions() async {
    final resp = await _dio.get<List<dynamic>>('/api/agent/permission');
    return (resp.data ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(PermissionRequest.fromJson)
        .toList();
  }

  /// Backend-native actions: `once` | `always` | `reject`.
  Future<void> replyPermission(String requestId, String action) async {
    await _dio.post<dynamic>(
      '/api/agent/permission/$requestId',
      data: {'action': action},
    );
  }

  Future<List<QuestionRequest>> listQuestions() async {
    final resp = await _dio.get<List<dynamic>>('/api/agent/question');
    return (resp.data ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(QuestionRequest.fromJson)
        .toList();
  }

  /// One label-array per question, in order (nested array shape).
  Future<void> replyQuestion(
    String requestId,
    List<List<String>> answers, {
    List<List<String>>? attachments,
  }) async {
    await _dio.post<dynamic>(
      '/api/agent/question/$requestId',
      data: {'answers': answers, 'attachments': ?attachments},
    );
  }

  Future<void> rejectQuestion(String requestId) async {
    await _dio.post<dynamic>('/api/agent/question/$requestId/reject');
  }

  /// Puts the card away without answering it; the server starts its expiry.
  Future<QuestionRequest> foldQuestion(String requestId) async {
    final response = await _dio.post<Map<String, dynamic>>(
      '/api/agent/question/$requestId/fold',
    );
    return QuestionRequest.fromJson(response.data ?? const {});
  }

  Future<QuestionRequest> getQuestion(String requestId) async {
    final response = await _dio.get<Map<String, dynamic>>(
      '/api/agent/question/$requestId',
    );
    return QuestionRequest.fromJson(response.data ?? const {});
  }

  Future<QuestionRequest> saveQuestionDraft(
    String requestId,
    List<QuestionDraftAnswer> draft,
    int revision,
  ) async {
    final response = await _dio.put<Map<String, dynamic>>(
      '/api/agent/question/$requestId/draft',
      data: {
        'draft': draft.map((item) => item.toJson()).toList(),
        'revision': revision,
      },
    );
    return QuestionRequest.fromJson(response.data ?? const {});
  }
}

final chatApiProvider = Provider<ChatApi>(
  (ref) => ChatApi(ref.watch(apiDioProvider)),
);
