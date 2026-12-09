import 'dart:async';

import 'package:bossip_mobile/features/chat/chat_screen.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'suggestion_fixtures.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late SuggestionFixture fixture;
  setUp(() async => fixture = await SuggestionFixture.create());
  tearDown(() => fixture.dispose());

  // Short pumps only while the send is held: settling runs the clock past
  // the one-second poll, which reads the fixture's idle record and ends the
  // busy state the Stop button needs.
  Future<void> pumps(WidgetTester tester) async {
    for (var i = 0; i < 10; i++) {
      await tester.pump(const Duration(milliseconds: 10));
    }
    await tester.pump();
  }

  Future<void> settle(WidgetTester tester) async {
    await pumps(tester);
    await tester.pumpAndSettle();
  }

  String typed(WidgetTester tester) =>
      tester.widget<TextField>(find.byType(TextField).last).controller!.text;

  Future<Completer<void>> sendHeld(WidgetTester tester, String text) async {
    await tester.pumpWidget(fixture.app(const ChatScreen(sessionId: 's1')));
    await tester.pumpAndSettle();
    final gate = Completer<void>();
    fixture.api.onPrompt = (_) => gate.future;
    await tester.enterText(find.byType(TextField).last, text);
    await tester.pump();
    await tester.tap(find.byIcon(Icons.arrow_upward));
    await pumps(tester);
    return gate;
  }

  testWidgets('a Stop answered during the send keeps the words it returned', (
    tester,
  ) async {
    final gate = await sendHeld(tester, 'Use red');
    // The send is in flight: the button is Stop and the field is already
    // clear, as on web.
    expect(find.byIcon(Icons.stop_rounded), findsOneWidget);
    expect(typed(tester), isEmpty);

    // The Stop cancels the input before it was claimed and hands it back.
    final body = fixture.api.sends.single.data as Map<String, dynamic>;
    final cmid = body['client_message_id'] as String;
    fixture.api.returned = [
      {
        'id': 'input-1',
        'clientMessageId': cmid,
        'text': 'Use red',
        'selectedSkills': <String>[],
        'attachments': <Map<String, Object?>>[],
      },
    ];
    await tester.tap(find.byIcon(Icons.stop_rounded));
    await settle(tester);
    expect(typed(tester), 'Use red', reason: 'once, not doubled');

    // Then the send's HTTP 200 arrives (the server reports it canceled).
    gate.complete();
    await settle(tester);
    expect(typed(tester), 'Use red', reason: 'the words Stop handed back');
  });

  testWidgets('text typed while the send is in flight survives its success', (
    tester,
  ) async {
    final gate = await sendHeld(tester, 'First');
    await tester.enterText(find.byType(TextField).last, 'Second thought');
    gate.complete();
    await settle(tester);
    expect(typed(tester), 'Second thought');
  });

  for (final newer in [false, true]) {
    testWidgets('a failed send puts the draft back unless newer ($newer)', (
      tester,
    ) async {
      final gate = await sendHeld(tester, 'Keep my words');
      if (newer) await tester.enterText(find.byType(TextField).last, 'Newer');
      gate.completeError(StateError('offline'));
      await settle(tester);
      expect(typed(tester), newer ? 'Newer' : 'Keep my words');
    });
  }
}
