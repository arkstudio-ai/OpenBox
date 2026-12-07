import 'dart:convert';

import 'package:bossip_mobile/features/chat/api/assets_api.dart';
import 'package:bossip_mobile/features/chat/api/chat_api.dart';
import 'package:bossip_mobile/features/chat/utils/content_view.dart';
import 'package:bossip_mobile/features/chat/utils/turn_view.dart';
import 'package:bossip_mobile/features/chat/widgets/assistant_turn.dart';
import 'package:bossip_mobile/features/chat/widgets/attachment_gallery.dart';
import 'package:bossip_mobile/features/chat/widgets/result_artifacts.dart';
import 'package:bossip_mobile/shared/appearance/tokens.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/message.dart';
import 'package:bossip_mobile/shared/models/message_part.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import '../../fixtures/direct_video_transcript.dart';

ArtifactGroup group(
  String id, {
  String kind = 'video_segment',
  String? role,
  int? ordinal,
  List<FilePart>? parts,
}) => ArtifactGroup(
  id: id,
  order: 0,
  artifactKind: kind,
  role: role ?? (kind == 'video_final' ? 'final' : 'intermediate'),
  label: kind == 'video_final' ? 'Final video' : null,
  caption: null,
  ordinal: ordinal,
  revision: null,
  metadata: {},
  sourceTool: null,
  parts:
      parts ??
      [FilePart(id: id, path: '$id.mp4', assetId: id, mimeType: 'video/mp4')],
);

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late SharedPreferences prefs;
  final bundle = I18nBundle({
    'en-US': {
      'chat': {
        'aigc': {'label': 'AI-generated'},
        'artifacts': {
          'productionResults': 'Video productions',
          'productionNumber': 'Video {{number}}',
          'turnMaterials': 'Production materials',
          'turnResults': 'Turn outputs',
          'viewResults': 'View all',
          'materialDetails': 'Material details',
          'productionCount': '{{count}} videos',
          'materialCount': '{{count}} items',
          'deliveryDetails': 'Delivery details',
          'previousPage': 'Previous',
          'nextPage': 'Next',
          'searchMaterials': 'Search materials',
          'filters': {
            'all': 'All',
            'videos': 'Videos',
            'images': 'Images',
            'files': 'Files',
          },
          'productionStatus': {
            'working': 'In production',
            'delivered': 'Delivered',
            'materials': 'Materials ready',
            'failed': 'Failed',
          },
          'segment': 'Segment {{number}}',
        },
        'toolDetail': {'expand': 'Expand', 'collapse': 'Collapse'},
        'videoAnalysis': {
          'failed': 'Failed analysis',
          'completed': 'Analysis complete',
          'retry': 'Retry analysis',
          'running': 'Analysis running',
          'kept': 'Existing clips kept',
        },
        'gallery': {'close': 'Close'},
      },
    },
  });
  setUp(() async {
    SharedPreferences.setMockInitialValues({'bossip.language': 'en-US'});
    prefs = await SharedPreferences.getInstance();
  });

  for (final status in ['completed', 'in_progress']) {
    testWidgets('chat shows the original analysis retry receipt ($status)', (
      tester,
    ) async {
      final calls = <String>[];
      final dio = Dio(BaseOptions(baseUrl: 'http://localhost'));
      dio.interceptors.add(
        InterceptorsWrapper(
          onRequest: (options, handler) {
            calls.add('${options.method} ${options.path}');
            handler.resolve(
              Response(
                requestOptions: options,
                data: {
                  'metadata': {
                    'status': status,
                    'analysis': {'topic': 'Menu'},
                  },
                },
              ),
            );
          },
        ),
      );
      final turn = buildChatRows([
        ChatMessage.fromJson({
          'id': 'reply',
          'session_id': 'task',
          'role': 'assistant',
          'finish': 'stop',
          'parts': [
            {
              'type': 'tool',
              'id': 'failed-analysis',
              'tool': 'video_analyze',
              'status': 'completed',
              'metadata': {
                'job_id': 'original',
                'retryable': true,
                'status': 'failed',
              },
            },
          ],
        }),
      ]).whereType<AssistantTurnData>().single;
      Widget chat({required bool editable}) => ProviderScope(
        overrides: [
          chatApiProvider.overrideWithValue(ChatApi(dio)),
          i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
        ],
        child: MaterialApp(
          theme: ThemeData(
            extensions: [
              BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
            ],
          ),
          home: Scaffold(
            body: AssistantTurn(
              turn: turn,
              sessionId: 'task',
              streaming: false,
              canRetryAnalysis: editable,
              onActions: () {},
              onReview: () {},
              onRegenerate: (_) {},
              onDismiss: (_) {},
            ),
          ),
        ),
      );
      await tester.pumpWidget(chat(editable: false));
      expect(find.text('Retry analysis'), findsNothing);
      await tester.pumpWidget(chat(editable: true));
      await tester.tap(find.text('Retry analysis'));
      await tester.pumpAndSettle();
      expect(calls, [
        'POST /api/agent/session/task/video-analysis/failed-analysis/retry',
      ]);
      expect(
        find.text(
          status == 'completed' ? 'Analysis complete' : 'Analysis running',
        ),
        findsOneWidget,
      );
      expect(
        find.text('Menu'),
        status == 'completed' ? findsOneWidget : findsNothing,
      );
      expect(find.text('Retry analysis'), findsNothing);
    });
  }

  testWidgets('a completed reply can copy a selected word', (tester) async {
    String? copied;
    final messenger = tester.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
      if (call.method == 'Clipboard.setData') {
        copied = (call.arguments as Map<Object?, Object?>)['text'] as String?;
      }
      return null;
    });
    addTearDown(
      () => messenger.setMockMethodCallHandler(SystemChannels.platform, null),
    );
    const answer = 'menu poster video';
    final turn = buildChatRows([
      ChatMessage.fromJson({
        'id': 'reply',
        'session_id': 'task',
        'role': 'assistant',
        'finish': 'stop',
        'parts': [
          {'type': 'text', 'id': 'answer', 'text': answer, 'channel': 'final'},
        ],
      }),
    ]).whereType<AssistantTurnData>().single;
    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
        ],
        child: MaterialApp(
          theme: ThemeData(
            extensions: [
              BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
            ],
          ),
          home: Scaffold(
            body: AssistantTurn(
              turn: turn,
              sessionId: 'task',
              streaming: false,
              onActions: () {},
              onReview: () {},
              onRegenerate: (_) {},
              onDismiss: (_) {},
            ),
          ),
        ),
      ),
    );
    final paragraph = tester.renderObject<RenderParagraph>(
      find.text(answer, findRichText: true),
    );
    final word = paragraph
        .getBoxesForSelection(
          const TextSelection(baseOffset: 5, extentOffset: 11),
        )
        .single;
    await tester.longPressAt(paragraph.localToGlobal(word.toRect().center));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Copy'));
    expect(copied, 'poster');
    expect(find.byKey(const Key('chat-reply-actions')), findsOneWidget);
  });

  test(
    'persisted materials sort by ordinal before final, with stable ties',
    () {
      final message = ChatMessage.fromJson({
        'id': 'm',
        'session_id': 's',
        'role': 'assistant',
        'finish': 'stop',
        'parts': [
          {
            'type': 'file',
            'id': 'final',
            'path': 'final.mp4',
            'relation': {'kind': 'video_final', 'role': 'final'},
          },
          {
            'type': 'file',
            'id': 'second',
            'path': 'second.mp4',
            'relation': {'kind': 'video_segment', 'ordinal': 2},
          },
          {
            'type': 'file',
            'id': 'first',
            'path': 'first.mp4',
            'relation': {'kind': 'video_segment', 'ordinal': 1},
          },
          {
            'type': 'file',
            'id': 'revision',
            'path': 'revision.mp4',
            'relation': {'kind': 'video_segment', 'ordinal': 1},
          },
          {
            'type': 'file',
            'id': 'unknown',
            'path': 'unknown.mp4',
            'relation': {'kind': 'video_segment'},
          },
        ],
      });
      expect(
        buildAssistantContentView([
          message,
        ], false).resultGroups.map((g) => g.parts.first.id),
        ['first', 'revision', 'second', 'unknown', 'final'],
      );
    },
  );

  Future<void> render(
    WidgetTester tester,
    List<ArtifactGroup> groups, {
    bool thumbnails = false,
    ValueNotifier<ProductionResultsView>? results,
  }) async {
    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
          assetUrlProvider.overrideWith(
            (ref, id) async => AssetUrl(
              url: 'https://assets.test/$id',
              mime: id.startsWith('dog-') ? 'image/png' : 'video/mp4',
            ),
          ),
          videoThumbnailProvider.overrideWith(
            (ref, id) async => thumbnails
                ? base64Decode(
                    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
                  )
                : null,
          ),
        ],
        child: MaterialApp(
          theme: ThemeData(
            extensions: [
              BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
            ],
          ),
          home: Scaffold(
            body: SingleChildScrollView(
              child: results == null
                  ? ResultArtifacts(groups: groups, verification: null)
                  : ValueListenableBuilder(
                      valueListenable: results,
                      builder: (_, view, _) => Column(
                        children: [
                          ProductionResults(productions: view.productions),
                          ResultArtifacts(
                            groups: view.other,
                            verification: null,
                          ),
                        ],
                      ),
                    ),
            ),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
  }

  testWidgets(
    'fills each preview row for two and five images at narrow and wide widths',
    (tester) async {
      tester.view.physicalSize = const Size(320, 820);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      final message = ChatMessage.fromJson({
        'id': 'image-reply',
        'session_id': 's',
        'role': 'assistant',
        'parts': [
          for (int index = 1; index <= 5; index++)
            {
              'type': 'file',
              'id': 'dog-$index',
              'asset_id': 'dog-$index',
              'path': 'dog-$index.png',
              'mime_type': 'image/png',
              'relation': {
                'kind': 'generated_image',
                'role': 'result',
                'group_id': 'dog-$index',
                'caption': 'Image prompt $index',
              },
            },
        ],
      });
      final images = buildAssistantContentView([
        message,
      ], false).productionResults.other;
      await render(tester, images);
      expect(find.text('Turn outputs'), findsOneWidget);
      final initial = tester.widgetList<AttachmentGallery>(
        find.byType(AttachmentGallery),
      );
      expect(
        initial.expand((gallery) => gallery.parts).map((part) => part.id),
        ['dog-1', 'dog-2', 'dog-3', 'dog-4', 'dog-5'],
      );
      Rect preview(int index) =>
          tester.getRect(find.byKey(ValueKey('dog-$index')));
      expect(preview(1).top, preview(3).top);
      expect(preview(4).top, greaterThan(preview(3).top));
      expect(preview(4).top, preview(5).top);
      expect(preview(4).left, closeTo(preview(1).left, 0.01));
      expect(preview(5).right, closeTo(preview(3).right, 0.01));
      expect(find.text('Image prompt 1', findRichText: true), findsNothing);

      await tester.tap(find.text('View all'));
      await tester.pumpAndSettle();
      expect(find.text('Search materials'), findsOneWidget);
      final opened = tester.widgetList<AttachmentGallery>(
        find.byType(AttachmentGallery),
      );
      expect(
        opened.any(
          (gallery) => gallery.parts.any((part) => part.id == 'dog-5'),
        ),
        isTrue,
      );
      await tester.enterText(find.byType(TextField), 'dog-5');
      await tester.pumpAndSettle();
      await tester.tap(find.text('Material details'));
      await tester.pumpAndSettle();
      expect(
        find.textContaining('Image prompt 5', findRichText: true),
        findsOneWidget,
      );
      await tester.tap(find.byTooltip('Close'));
      await tester.pumpAndSettle();

      tester.view.physicalSize = const Size(768, 820);
      await tester.pumpAndSettle();
      expect(preview(1).top, preview(5).top);
      expect(preview(5).right - preview(1).left, greaterThan(735));

      tester.view.physicalSize = const Size(320, 820);
      await render(tester, images.take(2).toList());
      expect(preview(1).top, preview(2).top);
      expect(preview(1).width, closeTo(preview(2).width, 0.01));
      expect(preview(2).right - preview(1).left, greaterThan(290));
      expect(find.byKey(const ValueKey('dog-3')), findsNothing);
      expect(tester.takeException(), isNull);
    },
  );

  testWidgets(
    'a proven final share_file copy retains its AI watermark without rewriting the original',
    (tester) async {
      final groups = buildAssistantContentView(
        directVideoMessages(),
        false,
      ).resultGroups;
      expect(groups.last.parts.single.relation?.kind, 'shared_file');
      final results = ValueNotifier(
        buildAssistantContentView(
          directVideoMessages(),
          false,
        ).productionResults,
      );
      addTearDown(results.dispose);
      await render(tester, [], thumbnails: true, results: results);
      expect(find.text('AI-generated'), findsOneWidget);
      expect(groups.last.parts.single.relation?.kind, 'shared_file');
    },
  );

  testWidgets(
    'delivered videos fill one row and retain separate delivery details',
    (tester) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(320, 820);
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);
      final messages = standaloneVideoMessages();
      final results = ValueNotifier(
        buildAssistantContentView(
          messages.take(2).toList(),
          true,
        ).productionResults,
      );
      addTearDown(results.dispose);
      await render(tester, [], thumbnails: true, results: results);
      expect(find.text('1 videos'), findsOneWidget);
      expect(find.text('Beach dog'), findsOneWidget);

      results.value = buildAssistantContentView(
        messages,
        false,
      ).productionResults;
      await tester.pumpAndSettle();
      expect(find.text('2 videos'), findsOneWidget);
      final beach = find.byKey(const ValueKey('beach-delivery'));
      final park = find.byKey(const ValueKey('park-delivery'));
      final first = tester.getRect(beach);
      final second = tester.getRect(park);
      expect(first.top, second.top);
      expect(first.width, closeTo(second.width, 0.01));
      expect(second.right - first.left, greaterThan(290));
      final galleries = tester.widgetList<AttachmentGallery>(
        find.byType(AttachmentGallery),
      );
      expect(
        galleries.expand((gallery) => gallery.parts).map((part) => part.id),
        ['beach-delivery', 'park-delivery'],
      );
      expect(galleries.every((gallery) => gallery.coverVideo), isTrue);
      expect(
        results.value.productions.every((result) => result.materials.isEmpty),
        isTrue,
      );
      await tester.tap(find.text('View all'));
      await tester.pumpAndSettle();
      expect(find.text('Beach dog'), findsOneWidget);
      expect(find.text('Park dog'), findsOneWidget);
      expect(find.text('Delivered'), findsNWidgets(2));
      await tester.tap(find.text('Delivery details').first);
      await tester.pumpAndSettle();
      final activeGalleries = tester.widgetList<AttachmentGallery>(
        find.byElementPredicate(
          (element) =>
              element.widget is AttachmentGallery &&
              ModalRoute.of(element)?.isCurrent == true,
        ),
      );
      expect(
        activeGalleries
            .expand((gallery) => gallery.parts)
            .map((part) => part.id),
        ['beach-delivery'],
      );
      expect(tester.takeException(), isNull);
    },
  );

  testWidgets(
    'an ordinary final video remains unmarked without verified generation provenance',
    (tester) async {
      await render(tester, [
        group('upload', kind: 'shared_file', role: 'final'),
      ], thumbnails: true);
      expect(find.text('AI-generated'), findsNothing);
    },
  );

  ProductionResultsView twoProductions(String phase) {
    Map<String, dynamic> tool(String id, String title, String status) => {
      'type': 'tool',
      'id': 'render-$id',
      'tool': 'video_render',
      'status': status,
      'input': {'production_id': id, 'title': title},
    };
    Map<String, dynamic> file(String id, String production, [int? ordinal]) => {
      'type': 'file',
      'id': id,
      'path': '$id.mp4',
      'asset_id': id,
      'mime_type': 'video/mp4',
      'relation': {
        'kind': ordinal == null ? 'video_final' : 'video_segment',
        'role': ordinal == null ? 'final' : 'intermediate',
        'ordinal': ordinal,
        'metadata': {'production_id': production},
      },
    };
    return buildAssistantContentView([
      ChatMessage.fromJson({
        'id': 'm',
        'session_id': 's',
        'role': 'assistant',
        'parts': [
          tool('wide', 'Landscape', 'running'),
          tool('tall', 'Portrait', phase == 'failed' ? 'error' : 'running'),
          file('landscape-cut', 'wide', 1),
          for (int index = 1; index <= 60; index++)
            file('portrait-$index', 'tall', index),
          if (phase != 'working') file('landscape-final', 'wide'),
        ],
      }),
    ], true).productionResults;
  }

  for (final width in [320.0, 390.0, 768.0]) {
    testWidgets(
      'keeps production cards and the portrait sheet stable at $width px',
      (tester) async {
        tester.view.physicalSize = Size(width, 860);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);
        final results = ValueNotifier(twoProductions('working'));
        addTearDown(results.dispose);
        await render(tester, [], results: results);
        final portrait = find.text('Portrait');
        final position = tester.getTopLeft(portrait);
        expect(find.text('Segment 1'), findsNothing);
        final card = find.byKey(const ValueKey('production:tall'));
        await tester.tap(
          find.descendant(
            of: card,
            matching: find.text('Production materials'),
          ),
        );
        await tester.pumpAndSettle();
        expect(find.text('Segment 1'), findsOneWidget);
        expect(find.text('1–8 / 60'), findsOneWidget);
        await tester.tap(find.text('Next'));
        await tester.pumpAndSettle();
        expect(find.text('9–16 / 60'), findsOneWidget);

        results.value = twoProductions('partial');
        await tester.pumpAndSettle();
        expect(find.text('9–16 / 60'), findsOneWidget);
        await tester.enterText(find.byType(TextField), '第 27 段');
        await tester.pumpAndSettle();
        expect(find.text('Segment 27'), findsOneWidget);
        expect(find.text('Segment 28'), findsNothing);

        results.value = twoProductions('failed');
        await tester.pumpAndSettle();
        expect(find.text('Segment 27'), findsOneWidget);
        await tester.tap(find.byTooltip('Close'));
        await tester.pumpAndSettle();
        expect(tester.getTopLeft(portrait), position);
        expect(find.text('Delivered'), findsOneWidget);
        expect(find.text('Failed'), findsOneWidget);
        expect(tester.takeException(), isNull);
      },
    );
  }

  test(
    'prefers published files and deduplicates process captures by identity',
    () {
      Map<String, dynamic> file(
        String id,
        String asset,
        String fingerprint, {
        bool published = false,
      }) => {
        'type': 'file',
        'id': id,
        'path': '$id.png',
        'asset_id': asset,
        'mime_type': 'image/png',
        'relation': {
          'kind': published ? 'shared_file' : 'computer_screenshot',
          'role': published ? 'result' : 'evidence',
          'metadata': {'content_fingerprint': fingerprint},
        },
      };
      final view = buildAssistantContentView([
        ChatMessage.fromJson({
          'id': 'm',
          'session_id': 's',
          'role': 'assistant',
          'finish': 'stop',
          'parts': [
            file('first', 'a', 'image-a'),
            file('repeat', 'a', 'image-a'),
            file('copy', 'copy-a', 'image-a'),
            file('second', 'b', 'image-b'),
            file('cover-check', 'cover-preview', 'image-c'),
            file('cover', 'c', 'image-c', published: true),
          ],
        }),
      ], false);
      expect(
        view.workEvents
            .whereType<ArtifactGroup>()
            .expand((g) => g.parts)
            .map((p) => p.id),
        ['first', 'second'],
      );
      expect(view.resultGroups.single.parts.single.id, 'cover');
    },
  );
}
