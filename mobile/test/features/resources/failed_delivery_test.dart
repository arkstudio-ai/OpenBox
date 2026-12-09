import 'package:bossip_mobile/features/resources/api/resources_api.dart';
import 'package:bossip_mobile/features/resources/resource_detail_page.dart';
import 'package:bossip_mobile/features/resources/widgets/resource_mention_section.dart';
import 'package:bossip_mobile/features/resources/widgets/resource_row.dart';
import 'package:bossip_mobile/shared/appearance/tokens.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/resource.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:intl/date_symbol_data_local.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:video_player/video_player.dart';

/// What the resource centre lists for a video whose delivery failed: kept so
/// payment can recover the original, with no file to sign meanwhile.
final failed = Resource.fromJson(const {
  'id': 'video',
  'name': 'final.mp4',
  'mime': 'video/mp4',
  'size': 1024,
  'kind': 'video',
  'source': 'agent',
  'sessionId': 'session',
  'status': 'failed',
  'createdAt': '2026-12-01T00:00:00Z',
  'sandboxPath': '/workspace/uploads/final.mp4',
  'url': '',
});

final ready = Resource.fromJson(const {
  'id': 'ready',
  'name': 'ready.mp4',
  'mime': 'video/mp4',
  'size': 1024,
  'kind': 'video',
  'source': 'agent',
  'status': 'ready',
  'sandboxPath': '/workspace/uploads/ready.mp4',
  'url': '',
});

Future<void> _pump(
  WidgetTester tester,
  Widget child, {
  List<Override> overrides = const [],
}) async {
  SharedPreferences.setMockInitialValues({'bossip:lang': 'zh-CN'});
  final prefs = await SharedPreferences.getInstance();
  final bundle = await I18nBundle.load();
  await tester.pumpWidget(
    ProviderScope(
      overrides: [
        i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
        ...overrides,
      ],
      child: MaterialApp(
        theme: ThemeData(
          extensions: [
            BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
          ],
        ),
        home: child,
      ),
    ),
  );
  await tester.pump();
  await tester.pump();
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUpAll(() => initializeDateFormatting('zh_CN'));

  testWidgets('a failed delivery reads as failed in the list', (tester) async {
    await _pump(
      tester,
      Scaffold(
        body: ResourceRow(
          resource: failed,
          selecting: false,
          checked: false,
          onTap: () {},
          onLongPress: () {},
          onToggle: (_) {},
        ),
      ),
    );
    expect(find.text('交付失败'), findsOneWidget);
  });

  testWidgets('a failed delivery offers nothing to play or download', (
    tester,
  ) async {
    await _pump(tester, ResourceDetailPage(resource: failed));
    expect(find.text('视频交付失败，暂时不能预览或下载。'), findsOneWidget);
    expect(find.byType(VideoPlayer), findsNothing);
    final download = find.widgetWithIcon(
      IconButton,
      Icons.file_download_outlined,
    );
    expect(tester.widget<IconButton>(download).onPressed, isNull);
    expect(find.byIcon(Icons.video_library_outlined), findsNothing);
  });

  testWidgets('a failed delivery cannot be picked into a message', (
    tester,
  ) async {
    await _pump(
      tester,
      Scaffold(
        body: SingleChildScrollView(
          child: ResourceMentionSection(
            query: 'mp4',
            projectId: null,
            onPick: (_) {},
          ),
        ),
      ),
      overrides: [
        resourceListProvider.overrideWith(
          (ref, query) async =>
              ResourcePage(items: [ready, failed], total: 2, hasMore: false),
        ),
        resourceProjectsProvider.overrideWith((ref) async => const []),
      ],
    );
    await tester.pump();
    expect(find.text('ready.mp4'), findsOneWidget);
    expect(find.text('final.mp4'), findsNothing);
  });
}
