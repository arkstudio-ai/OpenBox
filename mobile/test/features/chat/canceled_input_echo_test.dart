import 'package:bossip_mobile/features/chat/chat_screen.dart';
import 'package:bossip_mobile/features/chat/state/stream_store.dart';
import 'package:bossip_mobile/shared/ws/ws_client.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'assistant_fixture.dart' as assistant;
import 'suggestion_fixtures.dart';

/// What the backend publishes once queued input is canceled, by whoever
/// canceled it: a Stop on another device, a product surface, claim checks.
WsEvent canceled(String sessionId, String clientMessageId) =>
    WsEvent('agent.inbox.updated', {
      'userId': 'owner',
      'sessionId': sessionId,
      'canceled': [
        {'id': 'input-1', 'clientMessageId': clientMessageId},
      ],
    });

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  testWidgets('a queued message canceled elsewhere leaves the chat', (
    tester,
  ) async {
    final fixture = await SuggestionFixture.create();
    addTearDown(fixture.dispose);
    await tester.pumpWidget(fixture.app(const ChatScreen(sessionId: 's1')));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField).last, 'Use red');
    await tester.pump();
    await tester.tap(find.byIcon(Icons.arrow_upward));
    for (var i = 0; i < 5; i++) {
      await tester.pump(const Duration(milliseconds: 10));
    }
    expect(find.text('Use red'), findsOneWidget);
    final body = fixture.api.sends.single.data as Map<String, dynamic>;
    final cmid = body['client_message_id'] as String;

    fixture.ws.frames.add(canceled('other', cmid));
    await tester.pump();
    expect(find.text('Use red'), findsOneWidget, reason: 'another chat');

    fixture.ws.frames.add(canceled('s1', cmid));
    await tester.pump();
    expect(find.text('Use red'), findsNothing);
    expect(
      fixture.container
          .read(chatStreamProvider)
          .messagesOf('s1')
          .where(isOptimisticMessage),
      isEmpty,
    );
  });

  test('a queued assistant input canceled elsewhere drops its echo', () async {
    SharedPreferences.setMockInitialValues({});
    final f = assistant.Fixture(await SharedPreferences.getInstance());
    addTearDown(f.close);
    await f.ready();
    await f.controller.send('Use red', []);
    final id = f.api.sends.single['client_id'] as String;
    expect(f.state.messages.where((m) => m.id == 'tmp-$id'), hasLength(1));

    f.ws.frames.add(canceled('main', id));
    expect(f.state.messages.where((m) => m.id.startsWith('tmp-')), isEmpty);
    await f.controller.refresh();
    expect(f.state.messages.where((m) => m.id.startsWith('tmp-')), isEmpty);
  });
}
