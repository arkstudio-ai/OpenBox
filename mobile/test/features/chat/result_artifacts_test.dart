import 'dart:convert';

import 'package:bossip_mobile/features/chat/api/assets_api.dart';
import 'package:bossip_mobile/features/chat/api/chat_api.dart';
import 'package:bossip_mobile/features/chat/utils/content_view.dart';
import 'package:bossip_mobile/features/chat/utils/turn_view.dart';
import 'package:bossip_mobile/features/chat/widgets/assistant_turn.dart';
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
          'segmentCollection': 'Segments · {{count}}',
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
      },
    },
  });
  final segments = [group('one', ordinal: 1), group('two', ordinal: 2)];
  final finalVideo = group('final', kind: 'video_final');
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
  }) async {
    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
          assetUrlProvider.overrideWith(
            (ref, id) async =>
                AssetUrl(url: 'https://assets.test/$id', mime: 'video/mp4'),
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
              child: ResultArtifacts(groups: groups, verification: null),
            ),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
  }

  testWidgets(
    'a proven final share_file copy retains its AI watermark without rewriting the original',
    (tester) async {
      final groups = buildAssistantContentView(
        directVideoMessages(),
        false,
      ).resultGroups;
      expect(groups.last.parts.single.relation?.kind, 'shared_file');
      await render(tester, groups, thumbnails: true);
      expect(
        find.descendant(
          of: find.byKey(const ValueKey('tool:share-tool')),
          matching: find.text('AI-generated'),
        ),
        findsOneWidget,
      );
      expect(groups.last.parts.single.relation?.kind, 'shared_file');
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

  testWidgets(
    'segments stay expanded and cannot collapse without a final video',
    (tester) async {
      await render(tester, segments);
      expect(find.text('one.mp4'), findsOneWidget);
      expect(find.text('two.mp4'), findsOneWidget);
      expect(find.byType(TextButton), findsNothing);
    },
  );

  for (final width in [320.0, 390.0, 768.0]) {
    testWidgets(
      'direct share_file delivery folds at $width pixels and supports manual expansion',
      (tester) async {
        tester.view.physicalSize = Size(width, 900);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);
        final messages = directVideoMessages();
        await render(
          tester,
          buildAssistantContentView(messages, true).resultGroups,
        );
        expect(find.text('Segment 1'), findsOneWidget);
        expect(find.byType(TextButton), findsNothing);
        await render(
          tester,
          buildAssistantContentView(messages, false).resultGroups,
        );
        expect(find.text('Segment 1'), findsNothing);
        expect(find.byKey(const ValueKey('tool:share-tool')), findsOneWidget);
        final toggle = find.byType(TextButton);
        expect(tester.getSize(toggle).height, greaterThanOrEqualTo(44));
        await tester.tap(toggle);
        await tester.pumpAndSettle();
        await render(
          tester,
          buildAssistantContentView(messages, false).resultGroups,
        );
        expect(find.text('Segment 1'), findsOneWidget);
        await tester.tap(toggle);
        await tester.pumpAndSettle();
        expect(find.text('Segment 1'), findsNothing);
        expect(tester.takeException(), isNull);
      },
    );

    testWidgets(
      'folded materials precede the final and toggle at $width pixels',
      (tester) async {
        tester.view.physicalSize = Size(width, 900);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);
        await render(tester, [finalVideo, ...segments]);
        expect(find.text('one.mp4'), findsNothing);
        expect(find.text('final.mp4'), findsOneWidget);
        final toggle = find.byType(TextButton);
        expect(
          tester.getTopLeft(toggle).dy,
          lessThan(tester.getTopLeft(find.text('Final video')).dy),
        );
        expect(tester.getSize(toggle).height, greaterThanOrEqualTo(44));
        await tester.tap(toggle);
        await tester.pumpAndSettle();
        expect(find.text('one.mp4'), findsOneWidget);
        expect(
          tester.getTopLeft(find.text('Segment 1')).dy,
          lessThan(tester.getTopLeft(find.text('Segment 2')).dy),
        );
        expect(
          tester.getTopLeft(find.text('Segment 2')).dy,
          lessThan(tester.getTopLeft(find.text('Final video')).dy),
        );
        expect(tester.takeException(), isNull);
        await tester.tap(toggle);
        await tester.pumpAndSettle();
        expect(find.text('one.mp4'), findsNothing);
      },
    );
  }

  testWidgets(
    'live completion folds once, rerenders preserve the user choice, removal expands',
    (tester) async {
      await render(tester, segments);
      await render(tester, [...segments, finalVideo]);
      expect(find.text('one.mp4'), findsNothing);
      await tester.tap(find.byType(TextButton));
      await tester.pumpAndSettle();
      await render(tester, [finalVideo, ...segments]);
      expect(find.text('one.mp4'), findsOneWidget);
      await render(tester, [
        ...segments,
        group('revision-2', kind: 'video_final'),
      ]);
      expect(find.text('one.mp4'), findsNothing);
      await render(tester, segments);
      expect(find.text('one.mp4'), findsOneWidget);
      expect(find.byType(TextButton), findsNothing);
    },
  );

  for (final other in [
    group('pending', kind: 'video_final', parts: []),
    group(
      'missing',
      kind: 'video_final',
      parts: [
        const FilePart(
          id: 'missing',
          path: 'missing.mp4',
          mimeType: 'video/mp4',
        ),
      ],
    ),
    group(
      'image',
      kind: 'video_final',
      parts: [
        const FilePart(
          id: 'image',
          path: 'image.png',
          assetId: 'image',
          mimeType: 'image/png',
        ),
      ],
    ),
    group('document', kind: 'file', role: 'final', parts: []),
  ]) {
    testWidgets('${other.id} does not count as a displayed final video', (
      tester,
    ) async {
      await render(tester, [...segments, other]);
      expect(find.text('one.mp4'), findsOneWidget);
      expect(find.byType(TextButton), findsNothing);
    });
  }

  testWidgets('legacy final segment metadata does not duplicate the card', (
    tester,
  ) async {
    await render(tester, [group('one', role: 'final')]);
    expect(find.text('one.mp4'), findsOneWidget);
    expect(find.byType(TextButton), findsNothing);
  });

  testWidgets(
    'legacy final video role result still folds, final-only has no collection',
    (tester) async {
      await render(tester, [
        ...segments,
        group('final', kind: 'video_final', role: 'result'),
      ]);
      expect(find.text('one.mp4'), findsNothing);
      expect(find.byType(TextButton), findsOneWidget);
      await render(tester, [finalVideo]);
      expect(find.byType(TextButton), findsNothing);
      expect(find.text('final.mp4'), findsOneWidget);
    },
  );
}
