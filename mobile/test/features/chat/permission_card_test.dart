import 'package:bossip_mobile/features/chat/widgets/cards/permission_card.dart';
import 'package:bossip_mobile/shared/api/providers.dart';
import 'package:bossip_mobile/shared/appearance/tokens.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/interaction.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// The card's scope line, keyed as backend `PermissionRequest.always` sends it.
Future<void> _mount(WidgetTester tester, PermissionRequest request) async {
  SharedPreferences.setMockInitialValues({});
  final prefs = await SharedPreferences.getInstance();
  final container = ProviderContainer(
    overrides: [
      i18nProvider.overrideWith(
        () => I18nController(
          I18nBundle({
            'en-US': {
              'chat': {
                'permission': {
                  'alwaysScope': 'account-wide {{tool}}: {{patterns}}',
                  'alwaysScopeProjectAll': 'project-wide {{tool}}',
                  'alwaysScopeProject': 'project targets: {{patterns}}',
                  'alwaysNotRemembered': 'this call only',
                },
              },
            },
          }),
          prefs,
        ),
      ),
      apiDioProvider.overrideWithValue(Dio()),
      prefsProvider.overrideWithValue(prefs),
    ],
  );
  addTearDown(container.dispose);
  await tester.pumpWidget(
    UncontrolledProviderScope(
      container: container,
      child: MaterialApp(
        theme: ThemeData(
          extensions: [
            BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
          ],
        ),
        home: Scaffold(
          body: SingleChildScrollView(child: PermissionCard(request: request)),
        ),
      ),
    ),
  );
  await tester.pump();
}

PermissionRequest _request(
  List<String> always, {
  Map<String, dynamic>? assistant,
}) => PermissionRequest(
  id: 'permission-1',
  sessionId: 'session-1',
  tool: 'read',
  patterns: const ['/workspace/.env'],
  always: always,
  assistant: assistant,
);

void main() {
  for (final (always, scope) in [
    (['*'], 'project-wide read'),
    (['/workspace/.env'], 'project targets: /workspace/.env'),
    (<String>[], 'this call only'),
  ]) {
    testWidgets(
      'a session card says Always allow remembers $always in its project',
      (tester) async {
        await _mount(tester, _request(always));
        expect(find.text(scope), findsOneWidget);
      },
    );
  }

  testWidgets('an assistant Task card still says its grant is account-wide', (
    tester,
  ) async {
    await _mount(tester, _request(const ['*'], assistant: {'task_id': 't'}));
    expect(find.text('account-wide read: *'), findsOneWidget);
  });
}
