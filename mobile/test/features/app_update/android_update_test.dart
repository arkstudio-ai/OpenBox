import 'dart:async';

import 'package:bossip_mobile/features/app_update/android_update.dart';
import 'package:bossip_mobile/features/app_update/android_update_widgets.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late SharedPreferences prefs;
  final release = (version: '1.2.18', build: 145);
  late DateTime now;

  setUp(() async {
    SharedPreferences.setMockInitialValues({'bossip:lang': 'zh-CN'});
    prefs = await SharedPreferences.getInstance();
    now = DateTime.utc(2026, 12, 7);
  });

  AndroidUpdateController controller(Future<Object?> Function() fetch) =>
      AndroidUpdateController(
        prefs: prefs,
        now: () => now,
        installedVersion: () async => '1.2.17+144',
        fetchManifest: fetch,
      );

  test(
    'coalesces lifecycle checks and keeps the result for six hours',
    () async {
      var requests = 0;
      final first = Completer<Object?>();
      final updates = controller(() {
        requests++;
        return first.future;
      });
      addTearDown(updates.dispose);

      final cold = updates.check();
      final resumed = updates.check();
      first.complete({'version': release.version, 'build': release.build});
      expect(await cold, release);
      expect(await resumed, release);
      expect(requests, 1);

      now = now.add(const Duration(hours: 5, minutes: 59));
      final restarted = controller(() async {
        requests++;
        return {'version': release.version, 'build': release.build};
      });
      addTearDown(restarted.dispose);
      expect(await restarted.check(), release);
      expect(requests, 1);

      now = now.add(const Duration(minutes: 1));
      expect(await restarted.check(), release);
      expect(requests, 2);
      expect(await restarted.check(manual: true), release);
      expect(requests, 3);
    },
  );

  test('defers only that build for 24 hours across launches', () async {
    var latest = release;
    Object manifest() => {'version': latest.version, 'build': latest.build};
    final updates = controller(() async => manifest());
    addTearDown(updates.dispose);
    await updates.check();
    expect(updates.takePrompt(release), isTrue);
    await updates.defer(release);

    final restarted = controller(() async => manifest());
    addTearDown(restarted.dispose);
    now = now.add(const Duration(hours: 6));
    await restarted.check();
    expect(restarted.takePrompt(release), isFalse);
    expect(await restarted.check(manual: true), release);

    latest = (version: '1.2.19', build: 146);
    now = now.add(const Duration(hours: 6));
    await restarted.check();
    expect(restarted.takePrompt(latest), isTrue);

    latest = release;
    now = now.add(const Duration(hours: 12));
    await restarted.check();
    expect(restarted.takePrompt(release), isTrue);
  });

  test(
    'ignores unavailable manifests and compares the installed build',
    () async {
      Object? manifest;
      final updates = controller(() async => manifest);
      addTearDown(updates.dispose);
      expect(await updates.check(), isNull);
      expect(updates.takePrompt(release), isFalse);
      await expectLater(
        updates.check(manual: true),
        throwsA(isA<FormatException>()),
      );
      now = now.add(const Duration(minutes: 2));
      manifest = {'version': '9.0.0', 'build': 144};
      expect(await updates.check(), isNull);
      expect(updates.takePrompt((version: '9.0.0', build: 144)), isFalse);
    },
  );

  testWidgets(
    'waits for the home route and opens the official download page',
    (tester) async {
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      const launchChannel = MethodChannel('plugins.flutter.io/url_launcher');
      final messenger = tester.binding.defaultBinaryMessenger;
      Map<Object?, Object?>? opened;
      messenger.setMockMethodCallHandler(launchChannel, (call) async {
        expect(call.method, 'launch');
        opened = call.arguments as Map<Object?, Object?>;
        return true;
      });
      addTearDown(
        () => messenger.setMockMethodCallHandler(launchChannel, null),
      );

      final bundle = (await tester.runAsync(I18nBundle.load))!;
      final updates = controller(
        () async => {'version': release.version, 'build': release.build},
      );
      final router = GoRouter(
        initialLocation: '/',
        routes: [
          GoRoute(
            path: '/',
            builder: (_, _) =>
                const AndroidUpdatePrompt(child: Scaffold(body: Text('Home'))),
          ),
          GoRoute(
            path: '/trial',
            builder: (_, _) => const Scaffold(body: Text('Working on a video')),
          ),
        ],
      );
      addTearDown(router.dispose);
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            androidUpdateProvider.overrideWith((_) => updates),
            i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
          ],
          child: MaterialApp.router(routerConfig: router),
        ),
      );
      await tester.pumpAndSettle();
      unawaited(router.push<void>('/trial'));
      await tester.pumpAndSettle();
      await updates.check();
      await tester.pumpAndSettle();
      expect(find.text('Working on a video'), findsOneWidget);
      expect(find.text('发现新版本'), findsNothing);

      router.pop();
      await tester.pumpAndSettle();
      expect(find.text('发现新版本'), findsOneWidget);
      await tester.tap(find.text('去下载'));
      await tester.pumpAndSettle();
      expect(opened?['url'], 'https://ai.bossipai.com.cn/#download');
      expect(opened?['useWebView'], isFalse);
      expect(find.text('发现新版本'), findsNothing);
    },
    variant: const TargetPlatformVariant({TargetPlatform.android}),
  );
}
