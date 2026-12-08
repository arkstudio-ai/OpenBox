import 'package:bossip_mobile/features/admin/admin_console.dart';
import 'package:bossip_mobile/features/admin/media_templates/media_review_page.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/router/paths.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';

import 'admin_test_support.dart';

void main() {
  setUpAll(() async => adminBundle = await I18nBundle.load());

  testWidgets('administrator confirms their own production before listing', (
    tester,
  ) async {
    const queue = '/api/media-templates/admin';
    const draft = <String, dynamic>{
      'id': 'edition-1',
      'source': 'creator',
      'version': 1,
      'status': 'pending',
      'title': '剧情广告草稿',
      'scene_label': '剧情广告',
      'recipe': '保留当前试做的镜头顺序。',
    };
    var started = false;
    var completed = false;
    var confirmed = false;
    var listed = false;
    final h = AdminHarness()
      ..responder = (request) {
        if (request.path == queue) {
          expect(request.queryParameters['status'], 'pending');
          return {
            'items': <Map<String, dynamic>>[if (!listed) draft],
            'has_more': false,
          };
        }
        if (request.path == '$queue/edition-1') {
          return {
            ...draft,
            if (started)
              'admin_trial': {
                'session_id': 'admin-session',
                'status': completed ? 'completed' : 'draft',
                'confirmed': confirmed,
              },
          };
        }
        if (request.path == '$queue/edition-1/trial') {
          expect(request.method, 'POST');
          started = true;
          return {'session_id': 'admin-session'};
        }
        if (request.path == '/api/light/productions/admin-session') {
          return {
            'status': 'completed',
            'output': {'id': 'admin-output', 'name': '管理员试做视频'},
          };
        }
        if (request.path == '$queue/edition-1/confirm') {
          expect(request.data, {
            'session_id': 'admin-session',
            'output_asset_id': 'admin-output',
          });
          confirmed = true;
          return {'confirmed': true};
        }
        if (request.path == '$queue/edition-1/decision') {
          expect(confirmed, isTrue);
          expect(request.data, {
            'decision': 'listed',
            'admin_trial_session_id': 'admin-session',
          });
          listed = true;
          return {'status': 'listed'};
        }
        return testPage([]);
      };
    final router = GoRouter(
      initialLocation: Paths.admin,
      routes: [
        GoRoute(
          path: Paths.admin,
          builder: (context, _) => AdminConsole(onExit: context.pop),
        ),
        GoRoute(
          path: Paths.adminMediaTemplates,
          builder: (context, _) => AdminMediaReviewPage(onExit: context.pop),
        ),
        GoRoute(
          path: Paths.lightProduction('admin-session'),
          builder: (context, _) => Scaffold(
            body: TextButton(
              onPressed: () {
                completed = true;
                context.pop();
              },
              child: const Text('生成试做成品'),
            ),
          ),
        ),
      ],
    );
    addTearDown(router.dispose);
    await mountAdmin(
      tester,
      h,
      Builder(
        builder: (context) =>
            MaterialApp.router(theme: Theme.of(context), routerConfig: router),
      ),
      wrapInScaffold: false,
    );
    await tester.tap(find.byKey(const ValueKey('admin-media-template-review')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('剧情广告草稿'));
    await tester.pumpAndSettle();

    expect(find.text('作者直接送审'), findsOneWidget);
    final publish = find.widgetWithText(FilledButton, '上架');
    expect(tester.widget<FilledButton>(publish).onPressed, isNull);

    final start = find.text('开始试做');
    await tester.ensureVisible(start);
    await tester.tap(start);
    await tester.pumpAndSettle();
    expect(started, isTrue);
    expect(find.text('生成试做成品'), findsOneWidget);
    await tester.tap(find.text('生成试做成品'));
    await tester.pumpAndSettle();
    expect(tester.widget<FilledButton>(publish).onPressed, isNull);

    final confirm = find.text('确认试做成品');
    await tester.ensureVisible(confirm);
    await tester.tap(confirm);
    await tester.pumpAndSettle();
    expect(tester.widget<FilledButton>(publish).onPressed, isNotNull);

    await tester.tap(publish);
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('confirm-admin-action')));
    await tester.pumpAndSettle();
    expect(listed, isTrue);
    expect(find.text('当前没有符合状态的模板。'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });
}
