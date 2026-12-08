import 'package:bossip_mobile/features/chat/chat_screen.dart';
import 'package:bossip_mobile/features/chat/widgets/composer/resource_slot.dart';
import 'package:bossip_mobile/shared/models/resource.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'suggestion_fixtures.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late SuggestionFixture fixture;
  setUp(() async => fixture = await SuggestionFixture.create());
  tearDown(() => fixture.dispose());

  for (final (draft, sentText) in [
    ('', '请看一下附件（1 个）。'),
    ('  请使用这段视频。  ', '请使用这段视频。'),
  ]) {
    testWidgets('advanced chat sends the uploaded file with draft "$draft"', (
      tester,
    ) async {
      const sessionId = 'template-trial';
      const fileName = 'sample.mp4';
      final resources = ComposerResourceSlot(
        mentionSection:
            (_, {required query, required projectId, required onPick}) =>
                const SizedBox(),
        pickAndUpload: (_, {required projectId}) async => [
          Resource.fromJson({'id': 'asset-video', 'name': fileName}),
        ],
      );
      await tester.pumpWidget(
        fixture.app(ChatScreen(sessionId: sessionId, resources: resources)),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byIcon(Icons.add));
      await tester.pumpAndSettle();
      await tester.tap(find.byIcon(Icons.upload_outlined));
      await tester.pumpAndSettle();
      expect(find.text(fileName), findsOneWidget);
      if (draft.isNotEmpty) {
        await tester.enterText(find.byType(TextField), draft);
      }

      await tester.tap(find.byIcon(Icons.arrow_upward));
      await tester.pumpAndSettle();

      final request = fixture.api.sends.single;
      expect(request.path, '/api/agent/session/$sessionId/prompt_async');
      expect(request.data, containsPair('text', sentText));
      expect(request.data, containsPair('attachments', ['asset-video']));
      expect(find.text(fileName), findsNothing);
    });
  }
}
