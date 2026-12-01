import 'package:dio/dio.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/providers.dart';
import '../../../shared/models/json.dart';
import 'assistant_api.dart';

/// Mention-menu data (web `features/chat/api/mention.ts`): skills and
/// commands. File search lives on the shared ContainersApi.
class MentionEntry {
  const MentionEntry({required this.name, this.description});

  final String name;
  final String? description;
}

/// The rows of a skill or command listing a mention can name. A row with
/// `shadowed_by` is an installed package a built-in of the same name replaces
/// (backend switch `unified_skill_registry`): the agent does not load it, and
/// listing it would show the same name twice.
List<MentionEntry> parseMentionEntries(List<dynamic>? data) =>
    (data ?? const [])
        .whereType<Map<String, dynamic>>()
        .where(
          (json) =>
              (asString(json['shadowed_by']) ?? '').isEmpty &&
              json['user_invocable'] != false,
        )
        .map(
          (json) => MentionEntry(
            name: asString(json['name']) ?? '',
            description: asString(json['description']),
          ),
        )
        .where((e) => e.name.isNotEmpty)
        .toList();

final mentionSkillsProvider = FutureProvider.autoDispose
    .family<List<MentionEntry>, String?>((ref, sessionId) async {
      final resp = await ref
          .watch(apiDioProvider)
          .get<List<dynamic>>(
            '/api/agent/skill',
            queryParameters: {
              'surface': 'mention',
              if (sessionId != null) 'session_id': sessionId,
            },
          );
      return parseMentionEntries(resp.data);
    });

final assistantMentionSkillsProvider =
    FutureProvider.autoDispose<List<MentionEntry>>((ref) async {
      final scope = ref.watch(assistantScopeProvider);
      if (scope == null) return [];
      final api = ref.read(assistantApiProvider(scope));
      final resp = await ref
          .watch(apiDioProvider)
          .get<List<dynamic>>(
            '/api/agent/skill',
            queryParameters: {'surface': 'assistant'},
            options: api.options,
          );
      return parseMentionEntries(resp.data);
    });

/// Backend currently returns [] — the menu handles that gracefully.
final mentionCommandsProvider = FutureProvider<List<MentionEntry>>((ref) async {
  try {
    final resp = await ref
        .watch(apiDioProvider)
        .get<List<dynamic>>('/api/agent/command');
    return parseMentionEntries(resp.data);
  } on DioException {
    return const [];
  }
});
