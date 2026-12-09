import 'dart:async';

import 'package:bossip_mobile/features/chat/chat_screen.dart';
import 'package:bossip_mobile/shared/models/message.dart';
import 'package:bossip_mobile/shared/widgets/toast.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'suggestion_fixtures.dart';

/// The 409 the backend answers when the transcript cannot lose the turn.
DioException transcriptConflict(RequestOptions request) => DioException(
  requestOptions: request,
  response: Response<dynamic>(
    requestOptions: request,
    statusCode: 409,
    data: <String, dynamic>{
      'detail': {
        'code': 'TRANSCRIPT_CONFLICT',
        'message': 'A compaction summary cannot be dismissed',
      },
    },
  ),
);

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late SuggestionFixture fixture;
  setUp(() async {
    fixture = await SuggestionFixture.create();
    fixture.api.messages = [
      ChatMessage.fromJson({
        'id': 'u001',
        'session_id': 's1',
        'role': 'user',
        'parts': [
          {'id': 'p0', 'type': 'text', 'text': 'Make a poster'},
        ],
      }),
      answer(parts: const [], error: {'message': 'Provider failed'}),
    ];
  });
  tearDown(() => fixture.dispose());

  List<String> toasts() =>
      fixture.container.read(toastProvider).map((toast) => toast.text).toList();

  for (final (label, pending) in [('重新生成', '生成中…'), ('删除这一轮', '删除中…')]) {
    testWidgets('a refused "$label" says why, reloads and offers it again', (
      tester,
    ) async {
      final gate = Completer<void>();
      fixture.api.rewriteRefusal = transcriptConflict;
      await tester.pumpWidget(fixture.app(const ChatScreen(sessionId: 's1')));
      await tester.pumpAndSettle();
      final reads = fixture.api.historyReads.length;

      fixture.api.onRewrite = (_) => gate.future;
      await tester.tap(find.text(label));
      await tester.pump();
      // While it is in flight the card says so and takes no second tap.
      expect(find.text(pending), findsOneWidget);
      await tester.tap(find.text(pending), warnIfMissed: false);
      await tester.pump();
      gate.complete();
      await tester.pumpAndSettle();

      expect(fixture.api.rewrites, hasLength(1));
      expect(toasts(), ['这一轮与对话的其他部分相互关联，不能单独删除或重新生成。']);
      expect(
        fixture.api.historyReads.length,
        greaterThan(reads),
        reason: 'the transcript is read again',
      );
      expect(find.text(label), findsOneWidget);
      final button = find.ancestor(
        of: find.text(label),
        matching: find.byWidgetPredicate((w) => w is ButtonStyleButton),
      );
      expect(tester.widget<ButtonStyleButton>(button).onPressed, isNotNull);
    });
  }

  testWidgets('a dropped connection on dismiss is shown, not swallowed', (
    tester,
  ) async {
    fixture.api.rewriteRefusal = (request) =>
        DioException(requestOptions: request, error: StateError('offline'));
    await tester.pumpWidget(fixture.app(const ChatScreen(sessionId: 's1')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('删除这一轮'));
    await tester.pumpAndSettle();
    expect(toasts(), ['网络连接失败，请检查网络后重试。']);
    expect(find.text('删除这一轮'), findsOneWidget);
  });
}
