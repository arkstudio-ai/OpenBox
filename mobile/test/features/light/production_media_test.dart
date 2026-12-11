import 'dart:async';
import 'dart:ui' as ui;

import 'package:bossip_mobile/app/light_routes.dart';
import 'package:bossip_mobile/features/chat/api/assets_api.dart';
import 'package:bossip_mobile/features/chat/state/config_providers.dart';
import 'package:bossip_mobile/features/light/api/light_api.dart';
import 'package:bossip_mobile/features/light/media_templates_page.dart';
import 'package:bossip_mobile/features/light/production/dish_import_sheet.dart';
import 'package:bossip_mobile/features/light/production/production_api.dart';
import 'package:bossip_mobile/features/light/production/production_history.dart';
import 'package:bossip_mobile/features/light/production/production_media.dart';
import 'package:bossip_mobile/features/light/production/production_page.dart';
import 'package:bossip_mobile/features/light/production/production_shots.dart';
import 'package:bossip_mobile/features/light/production/production_stages.dart';
import 'package:bossip_mobile/features/light/production/production_widgets.dart';
import 'package:bossip_mobile/features/light/state/light_providers.dart';
import 'package:bossip_mobile/features/workspace/api/workspace_api.dart';
import 'package:bossip_mobile/shared/api/api_error.dart';
import 'package:bossip_mobile/shared/api/providers.dart';
import 'package:bossip_mobile/shared/appearance/tokens.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/app_config.dart';
import 'package:bossip_mobile/shared/router/paths.dart';
import 'package:bossip_mobile/shared/widgets/media_viewer.dart';
import 'package:dio/dio.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:shared_preferences/shared_preferences.dart';

ui.Image _frame() {
  final recorder = ui.PictureRecorder();
  Canvas(recorder).drawColor(Colors.blue, BlendMode.src);
  final picture = recorder.endRecording();
  final frame = picture.toImageSync(8, 8);
  picture.dispose();
  return frame;
}

void _cacheImage(String url) {
  final key = NetworkImage(url);
  PaintingBinding.instance.imageCache.putIfAbsent(
    key,
    () => OneFrameImageStreamCompleter(
      SynchronousFuture(ImageInfo(image: _frame())),
    ),
  );
  addTearDown(() => key.evict());
}

void main() {
  late I18nBundle bundle;
  late SharedPreferences prefs;

  setUpAll(() async {
    TestWidgetsFlutterBinding.ensureInitialized();
    SharedPreferences.setMockInitialValues({'bossip:lang': 'zh-CN'});
    prefs = await SharedPreferences.getInstance();
    bundle = await I18nBundle.load();
  });

  Widget host(Widget body, {List<Override> overrides = const []}) =>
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
          home: Scaffold(body: body),
        ),
      );

  for (final confirmed in [false, true]) {
    testWidgets('my template submits with confirmed trial = $confirmed', (
      tester,
    ) async {
      Map<String, dynamic>? submitted;
      final dio = Dio(BaseOptions(baseUrl: 'https://test.invalid'))
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              final Object data;
              switch (request.path) {
                case '/api/media-templates/mine':
                  data = {
                    'items': [
                      {
                        'id': 'mt_poster',
                        'title': '新品海报',
                        'version': 1,
                        'source': 'creator',
                        'entry_id': 'poster',
                        'status': submitted == null ? 'draft' : 'pending',
                        'trials': [
                          if (confirmed)
                            {'session_id': 'poster-trial', 'confirmed': true},
                        ],
                      },
                    ],
                  };
                case '/api/media-templates/categories':
                  data = {
                    'entries': [
                      {
                        'id': 'poster',
                        'scenes': [
                          {'id': 'opening', 'label': '开业宣传'},
                        ],
                      },
                    ],
                    'industries': [
                      {'id': 'food', 'label': '餐饮'},
                      {'id': 'beauty', 'label': '美业'},
                    ],
                  };
                case '/api/media-templates/mt_poster/submit':
                  submitted = request.data as Map<String, dynamic>;
                  data = {'status': 'pending'};
                default:
                  fail('Unexpected request ${request.path}');
              }
              handler.resolve(Response(requestOptions: request, data: data));
            },
          ),
        );
      await tester.pumpWidget(
        host(
          const MediaTemplatesPage(),
          overrides: [lightApiProvider.overrideWithValue(LightApi(dio))],
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text(confirmed ? '查看试做' : '到精简版试做'), findsOneWidget);
      await tester.tap(find.widgetWithText(FilledButton, '提交审核'));
      await tester.pumpAndSettle();
      final submit = find.descendant(
        of: find.byType(AlertDialog),
        matching: find.widgetWithText(FilledButton, '提交审核'),
      );
      expect(tester.widget<FilledButton>(submit).onPressed, isNull);
      await tester.tap(find.byType(DropdownButtonFormField<String>));
      await tester.pumpAndSettle();
      await tester.tap(find.text('开业宣传').last);
      await tester.pumpAndSettle();
      expect(tester.widget<FilledButton>(submit).onPressed, isNull);
      // Unfiled is the universal template; choosing every industry is the same.
      expect(
        tester
            .widget<FilterChip>(find.widgetWithText(FilterChip, '通用'))
            .selected,
        isTrue,
      );
      if (confirmed) {
        await tester.tap(find.widgetWithText(FilterChip, '餐饮'));
        await tester.pumpAndSettle();
      }
      await tester.tap(find.byType(CheckboxListTile));
      await tester.pumpAndSettle();
      await tester.tap(submit);
      await tester.pumpAndSettle();
      expect(submitted, {
        if (confirmed) 'session_id': 'poster-trial',
        'scene': 'opening',
        'industries': confirmed ? ['food'] : <String>[],
        'share_finished_preview': true,
      });
      expect(find.text('待审核'), findsOneWidget);
    });
  }

  testWidgets('my rejected template reopens as a new draft', (tester) async {
    var reopened = false;
    final dio = Dio(BaseOptions(baseUrl: 'https://test.invalid'))
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            final Object data;
            switch (request.path) {
              case '/api/media-templates/mine':
                data = {
                  'items': [
                    if (reopened)
                      {
                        'id': 'mt_again',
                        'title': '新品海报',
                        'version': 2,
                        'source': 'creator',
                        'entry_id': 'poster',
                        'status': 'draft',
                        'can_trial': true,
                        'trials': <Object>[],
                      },
                    {
                      'id': 'mt_poster',
                      'title': '新品海报',
                      'version': 1,
                      'source': 'creator',
                      'entry_id': 'poster',
                      'status': 'rejected',
                      'reason': '请核对试做价格',
                      'source_session_id': 'source',
                      'can_trial': false,
                      'can_reopen': !reopened,
                      'trials': <Object>[],
                    },
                  ],
                };
              case '/api/media-templates/mt_poster/reopen':
                reopened = true;
                data = {'id': 'mt_again', 'status': 'draft'};
              default:
                fail('Unexpected request ${request.path}');
            }
            handler.resolve(Response(requestOptions: request, data: data));
          },
        ),
      );
    await tester.pumpWidget(
      host(
        const MediaTemplatesPage(),
        overrides: [lightApiProvider.overrideWithValue(LightApi(dio))],
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('请核对试做价格'), findsOneWidget);
    expect(find.text('在对话中修订'), findsOneWidget);
    expect(find.text('提交审核'), findsNothing);
    await tester.tap(find.widgetWithText(FilledButton, '重新制作'));
    await tester.pumpAndSettle();
    expect(reopened, isTrue);
    expect(find.text('重新制作'), findsNothing);
    expect(find.text('到精简版试做'), findsOneWidget);
    expect(find.widgetWithText(FilledButton, '提交审核'), findsOneWidget);
  });

  testWidgets('video has one shared catalogue and selects a pinned template', (
    tester,
  ) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(430, 900);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);
    const id = 'mtb_product_story';
    var selected = '';
    var edits = 0;
    var readCatalogue = false;
    final draft = <String, dynamic>{
      'session_id': 'draft-catalogue',
      'page': 'style',
      'entry_id': 'video',
      'revision': 1,
      'template': '',
    };
    final dio = Dio(BaseOptions(baseUrl: 'https://test.invalid'))
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            if (request.path == '/api/media-templates') {
              readCatalogue = true;
              expect(request.queryParameters['entry_id'], 'video');
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: {
                    'items': [
                      {
                        'example_id': id,
                        'title': '品牌剧情广告',
                        'scene': 'story',
                        'scene_label': '剧情广告',
                        'mime': 'video/mp4',
                      },
                    ],
                  },
                ),
              );
              return;
            }
            if (request.method == 'PATCH') {
              edits++;
              final changes = request.data as Map<String, dynamic>;
              selected = changes['reference_example_id'] as String;
              expect(changes['page'], 'review');
              draft.addAll({
                'page': 'review',
                'reference_example_id': selected,
                'reference_example_title': '品牌剧情广告',
                'template': 'product_story',
                'revision': 2,
              });
            }
            handler.resolve(Response(requestOptions: request, data: draft));
          },
        ),
      );
    await tester.pumpWidget(
      host(
        ProductionPage(
          sessionId: 'draft-catalogue',
          initial: LightProduction.fromJson(draft),
        ),
        overrides: [
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          lightApiProvider.overrideWithValue(LightApi(dio)),
        ],
      ),
    );
    await tester.pumpAndSettle();
    expect(readCatalogue, isTrue);
    expect(
      find.byKey(const Key('production-video-template-sections')),
      findsNothing,
    );
    final category = find.byKey(const Key('production-video-category-story'));
    await tester.tap(category);
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('production-example-$id')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('使用这个模板').last);
    await tester.pumpAndSettle();
    expect(selected, id);
    expect(edits, 1);
    expect(find.text('使用这个模板'), findsNothing);
  });

  test('catalog ignores motion criteria when onlyMotion is off', () async {
    final dio = Dio(BaseOptions(baseUrl: 'https://test.invalid'))
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            expect(request.uri.queryParameters, {'entry_id': 'video'});
            handler.resolve(
              Response<Map<String, dynamic>>(
                requestOptions: request,
                data: const {'items': <Map<String, dynamic>>[]},
              ),
            );
          },
        ),
      );
    expect(
      await LightApi(dio).productionExamples(
        'video',
        filters: (
          onlyMotion: false,
          aspectRatio: '9:16',
          durationSec: 15,
          hasDialogue: null,
          heroImage: null,
          productImage: null,
          handheldShape: null,
          tags: '追逐',
        ),
      ),
      isEmpty,
    );
  });

  testWidgets('video motion switch controls filters and reset', (tester) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(430, 1000);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);
    final requests = <Map<String, List<String>>>[];
    final draft = {
      'session_id': 'motion-filter-draft',
      'entry_id': 'video',
      'page': 'style',
      'revision': 1,
      'template': '',
      'template_first': true,
    };
    final dio = Dio(BaseOptions(baseUrl: 'https://test.invalid'))
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            if (request.path != '/api/media-templates') {
              handler.resolve(Response(requestOptions: request, data: draft));
              return;
            }
            final query = request.uri.queryParametersAll;
            requests.add(query);
            handler.resolve(
              Response(
                requestOptions: request,
                data: {
                  'items': [
                    if (query.keys.length == 1)
                      {
                        'example_id': 'mt_regular',
                        'title': '餐品模板',
                        'scene': 'dish',
                        'scene_label': '餐品展示',
                        'mime': 'video/mp4',
                      },
                    {
                      'example_id': 'mt_motion_chase',
                      'title': '追逐模板',
                      'mode': 'motion',
                      'scene': 'story',
                      'scene_label': '剧情广告',
                      'mime': 'video/mp4',
                    },
                  ],
                },
              ),
            );
          },
        ),
      );
    await tester.pumpWidget(
      host(
        ProductionPage(
          sessionId: 'motion-filter-draft',
          initial: LightProduction.fromJson(draft),
        ),
        overrides: [
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          lightApiProvider.overrideWithValue(LightApi(dio)),
        ],
      ),
    );
    await tester.pumpAndSettle();
    expect(requests.single, {
      'entry_id': ['video'],
    });
    const filterKey = Key('production-motion-filters');
    final filter = find.byKey(filterKey);
    final regular = find.byKey(const Key('production-video-category-dish'));
    final motion = find.byKey(const Key('production-video-category-story'));
    expect(regular, findsOneWidget);
    expect(motion, findsOneWidget);
    await tester.tap(filter);
    await tester.pumpAndSettle();
    final modeSwitch = find.byKey(const Key('motion-filter-mode'));
    final ratio = find.byKey(const Key('motion-filter-aspectRatio'));
    expect(ratio, findsNothing);
    await tester.tap(modeSwitch);
    await tester.pumpAndSettle();

    Future<void> choose(String name, String label) async {
      final field = find.byKey(Key('motion-filter-$name'));
      await tester.ensureVisible(field);
      await tester.tap(field);
      await tester.pumpAndSettle();
      await tester.tap(find.text(label).last);
      await tester.pumpAndSettle();
    }

    await choose('aspectRatio', '9:16');
    await choose('duration', '15 秒');
    await choose('dialogue', '无对白');
    await choose('heroImage', '可选');
    await choose('productImage', '必需');
    await choose('handheldShape', '长条');
    final tags = find.byKey(const Key('motion-filter-tags'));
    await tester.ensureVisible(tags);
    await tester.enterText(tags, List.filled(33, '字').join());
    final apply = find.byKey(const Key('motion-filter-apply'));
    await tester.tap(apply);
    await tester.pumpAndSettle();
    expect(find.text('最多 16 个标签，每个最多 32 字。'), findsOneWidget);
    expect(requests, hasLength(1));
    await tester.enterText(tags, '追逐，搞笑,追逐');
    await tester.tap(apply);
    await tester.pumpAndSettle();
    expect(requests.last, {
      'entry_id': ['video'],
      'mode': ['motion'],
      'aspect_ratio': ['9:16'],
      'duration_sec': ['15'],
      'has_dialogue': ['false'],
      'hero_image': ['optional'],
      'product_image': ['required'],
      'handheld_shape': ['long'],
      'tags': ['追逐', '搞笑'],
    });
    expect(regular, findsNothing);
    expect(motion, findsOneWidget);
    await tester.tap(filter);
    await tester.pumpAndSettle();
    await tester.tap(modeSwitch);
    await tester.pumpAndSettle();
    expect(ratio, findsNothing);
    await tester.tap(apply);
    await tester.pumpAndSettle();
    expect(requests.last, {
      'entry_id': ['video'],
    });
    expect(regular, findsOneWidget);
    expect(motion, findsOneWidget);

    await tester.tap(filter);
    await tester.pumpAndSettle();
    await tester.tap(modeSwitch);
    await tester.pumpAndSettle();
    await tester.tap(apply);
    await tester.pumpAndSettle();
    expect(requests.last, {
      'entry_id': ['video'],
      'mode': ['motion'],
    });
    expect(regular, findsNothing);
    await tester.tap(filter);
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('motion-filter-clear')));
    await tester.pumpAndSettle();
    expect(requests.last, {
      'entry_id': ['video'],
    });
    expect(regular, findsOneWidget);
  });

  testWidgets(
    'a private poster trial keeps its approved draft template pinned',
    (tester) async {
      final draft = <String, dynamic>{
        'session_id': 'poster-trial',
        'entry_id': 'poster',
        'page': 'review',
        'revision': 2,
        'template': '',
        'media_template_trial': true,
        'reference_example_id': 'mt_private',
        'reference_example_title': '夜色活动海报',
        'poster_subtitle': '本周五晚市',
      };
      final dio = Dio(BaseOptions(baseUrl: 'https://test.invalid'))
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              expect(request.path, isNot('/api/media-templates'));
              handler.resolve(Response(requestOptions: request, data: draft));
            },
          ),
        );
      await tester.pumpWidget(
        host(
          ProductionPage(
            sessionId: 'poster-trial',
            initial: LightProduction.fromJson(draft),
          ),
          overrides: [
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            lightApiProvider.overrideWithValue(LightApi(dio)),
            appConfigProvider.overrideWith(
              (ref) async => AppConfig.fromJson({}),
            ),
          ],
        ),
      );
      await tester.pumpAndSettle();

      expect(find.text('夜色活动海报'), findsOneWidget);
      final summary = find.byKey(const Key('production-change-example'));
      expect(tester.widget<ListTile>(summary).onTap, isNull);
      expect(find.text('本周五晚市'), findsOneWidget);
      await tester.tap(find.byKey(const Key('production-settings')));
      await tester.pumpAndSettle();
      expect(find.text('AI 文案'), findsOneWidget);
      expect(find.byKey(const Key('production-settings-done')), findsOneWidget);
    },
  );

  for (final keep in [false, true]) {
    testWidgets(
      'video opens with templates and handles a saved duration (keep=$keep)',
      (tester) async {
        tester.view.devicePixelRatio = 1;
        tester.view.physicalSize = const Size(430, 900);
        addTearDown(tester.view.resetDevicePixelRatio);
        addTearDown(tester.view.resetPhysicalSize);
        final draft = <String, dynamic>{
          'session_id': 'video-template-first',
          'entry_id': 'video',
          'revision': 1,
          'status': 'draft',
          'page': 'style',
          'template_first': true,
          'template_selected': false,
        };
        final patches = <Map<String, dynamic>>[];
        final dio = Dio(BaseOptions(baseUrl: 'https://test.invalid'))
          ..interceptors.add(
            InterceptorsWrapper(
              onRequest: (request, handler) {
                if (request.path == '/api/media-templates') {
                  handler.resolve(
                    Response(
                      requestOptions: request,
                      data: {
                        'items': [
                          for (final (id, seconds) in [
                            ('first', 30),
                            ('second', 20),
                          ])
                            {
                              'example_id': id,
                              'title': id,
                              'scene': 'story',
                              'scene_label': '剧情广告',
                              'mime': 'video/mp4',
                              'duration_sec': seconds,
                            },
                        ],
                      },
                    ),
                  );
                  return;
                }
                if (request.method == 'PATCH') {
                  final patch = request.data as Map<String, dynamic>;
                  patches.add(Map.of(patch));
                  final picking = patch['reference_example_id'];
                  final choice = patch['template_duration_choice'];
                  if (picking == 'second' && choice == null) {
                    handler.reject(
                      DioException(
                        requestOptions: request,
                        type: DioExceptionType.badResponse,
                        response: Response(
                          requestOptions: request,
                          statusCode: 409,
                          data: {
                            'detail': {
                              'code': 'LIGHT_TEMPLATE_DURATION_CONFLICT',
                              'message': 'choose',
                              'template_duration': 20,
                              'current_duration': 15,
                              'can_keep': true,
                            },
                          },
                        ),
                      ),
                    );
                    return;
                  }
                  draft.addAll(patch);
                  draft['revision'] = (patch['revision'] as int) + 1;
                  if (picking != null) {
                    draft.addAll({
                      'template_selected': true,
                      'reference_example_title': picking,
                      'template_duration': picking == 'first' ? 30 : 20,
                      'video_duration': choice == 'keep' ? 15 : 0,
                    });
                  }
                }
                handler.resolve(
                  Response(requestOptions: request, data: Map.of(draft)),
                );
              },
            ),
          );
        await tester.pumpWidget(
          host(
            ProductionPage(
              sessionId: 'video-template-first',
              initial: LightProduction.fromJson(draft),
            ),
            overrides: [
              lightProductionApiProvider.overrideWithValue(
                LightProductionApi(dio),
              ),
              lightApiProvider.overrideWithValue(LightApi(dio)),
              appConfigProvider.overrideWith(
                (ref) async => AppConfig.fromJson({}),
              ),
            ],
          ),
        );
        await tester.pumpAndSettle();
        final settings = find.byKey(const Key('production-settings'));
        final shop = find.byKey(const Key('production-shop'));
        expect(settings, findsNothing);
        expect(shop, findsNothing);
        Future<void> use(String id) async {
          await tester.tap(
            find.byKey(const Key('production-video-category-story')),
          );
          await tester.pumpAndSettle();
          await tester.tap(find.byKey(Key('production-example-$id')));
          await tester.pumpAndSettle();
          await tester.tap(find.text('使用这个模板').last);
          await tester.pumpAndSettle();
        }

        await use('first');
        expect(patches.single['page'], 'materials');
        expect(shop, findsOneWidget);
        await tester.tap(settings);
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('production-duration-15')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('继续更改'));
        await tester.pumpAndSettle(const Duration(milliseconds: 520));
        await tester.tap(find.text('完成'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('production-change-example')));
        await tester.pumpAndSettle();
        await use('second');
        expect(find.text('这套模板默认 20 秒'), findsOneWidget);
        expect(draft['reference_example_id'], 'first');
        await tester.tap(find.text(keep ? '保留 15 秒' : '使用模板 20 秒'));
        await tester.pumpAndSettle();
        expect(
          patches.last['template_duration_choice'],
          keep ? 'keep' : 'template',
        );
        expect(draft['reference_example_id'], 'second');
        expect(draft['video_duration'], keep ? 15 : 0);
        expect(shop, findsOneWidget);
      },
    );
  }

  for (final (templateFirst, hasMaterial) in [
    (false, true),
    (true, true),
    (true, false),
  ]) {
    testWidgets(
      'skipping a video template waits for user actions ($templateFirst, $hasMaterial)',
      (tester) async {
        tester.view.devicePixelRatio = 1;
        tester.view.physicalSize = const Size(430, 900);
        addTearDown(tester.view.resetDevicePixelRatio);
        addTearDown(tester.view.resetPhysicalSize);

        const photo = {
          'id': 'shop-photo',
          'name': '商品.jpg',
          'kind': 'image',
          'mime': 'image/jpeg',
          'source': 'user',
        };
        final sessionId = hasMaterial ? 'skip-template' : '';
        final saved = <String, dynamic>{
          'session_id': sessionId,
          'entry_id': 'video',
          'status': 'draft',
          'revision': 1,
          'page': templateFirst ? 'style' : 'materials',
          'template_first': templateFirst,
          if (templateFirst && hasMaterial) ...{
            'template': galleryWishes,
            'reference_example_id': 'mtb_gallery_wishes',
            'template_selected': true,
          },
          'asset_ids': [if (hasMaterial) photo['id']],
          'materials': [if (hasMaterial) photo],
        };
        final actions = <String>[];
        final dio = Dio()
          ..interceptors.add(
            InterceptorsWrapper(
              onRequest: (request, handler) {
                final data = switch (request.path) {
                  '/api/media-templates' => {'items': <Object>[]},
                  '/api/assets' => {
                    'items': [photo],
                  },
                  _ => saved,
                };
                if (request.method == 'POST' &&
                    request.path == '/api/light/productions') {
                  final body = request.data as Map<String, dynamic>;
                  expect(body['template_first'], true);
                  saved['session_id'] = 'skip-template';
                }
                if (request.method == 'PATCH') {
                  final patch = request.data as Map<String, dynamic>;
                  saved.addAll(patch);
                  saved['revision'] = (saved['revision'] as int) + 1;
                  if (patch['reference_example_id'] == '') {
                    saved['reference_example_id'] = null;
                    saved['template_selected'] = true;
                  }
                  if (patch['asset_ids'] != null) saved['materials'] = [photo];
                }
                if (request.path.endsWith('/actions')) {
                  final body = request.data as Map<String, dynamic>;
                  final action = body['action'] as String;
                  actions.add(action);
                  if (action == 'prepare') saved['script'] = '展示招牌菜。';
                }
                handler.resolve(
                  Response(requestOptions: request, data: Map.of(data)),
                );
              },
            ),
          );
        await tester.pumpWidget(
          host(
            ProductionPage(
              sessionId: sessionId,
              initial: LightProduction.fromJson(saved),
            ),
            overrides: [
              lightProductionApiProvider.overrideWithValue(
                LightProductionApi(dio),
              ),
              lightApiProvider.overrideWithValue(LightApi(dio)),
              appConfigProvider.overrideWith(
                (_) async => AppConfig.fromJson({}),
              ),
            ],
          ),
        );
        await tester.pumpAndSettle();

        Future<void> tap(Finder finder) async {
          await tester.ensureVisible(finder);
          await tester.tap(finder);
          await tester.pumpAndSettle();
        }

        if (!templateFirst) await tap(find.text('下一步'));
        await tap(find.text(templateFirst ? '不用模板' : '跳过模板'));
        expect(actions, isEmpty);
        expect(saved['template'], '');
        expect(saved['reference_example_id'], isNull);
        if (!hasMaterial) {
          expect(saved['page'], 'materials');
          await tap(find.byKey(const Key('production-source-library')));
          await tap(find.byKey(const Key('production-library-shop-photo')));
          await tap(find.text('确认 1 个素材'));
          await tap(find.text('下一步'));
        }

        expect(saved['page'], 'review');
        expect(saved['asset_ids'], [photo['id']]);
        expect(find.text('视频文案'), findsOneWidget);
        final copy = find.byKey(const Key('production-script'));
        expect(tester.widget<TextField>(copy).enabled, true);
        expect(find.byType(ProductionProgress), findsNothing);
        expect(actions, isEmpty);

        await tap(find.byKey(const Key('production-promotion')));
        await tester.enterText(
          find.byKey(const Key('production-promotion-offer')),
          '今日招牌菜',
        );
        await tap(find.byKey(const Key('production-promotion-done')));
        await tap(find.byKey(const Key('production-settings')));
        await tap(find.byKey(const Key('production-music-settings')));
        await tap(find.text('舒缓'));
        await tap(find.byKey(const Key('production-settings-done')));
        await tester.pumpAndSettle(const Duration(milliseconds: 500));
        expect(saved['promotion_brief'], containsPair('offer', '今日招牌菜'));
        expect(saved['music_style'], 'calm');
        expect(actions, isEmpty);

        if (templateFirst) {
          await tap(find.text('生成文案'));
          expect(actions, ['prepare']);
        } else {
          await tester.ensureVisible(copy);
          await tester.enterText(copy, '手写文案。');
          await tester.pump();
        }
        await tap(find.text('生成视频'));
        expect(actions, [if (templateFirst) 'prepare', 'render']);
        expect(saved['script'], templateFirst ? '展示招牌菜。' : '手写文案。');
      },
    );
  }

  for (final (kind, page) in [('video', 'review'), ('footage_edit', 'style')]) {
    testWidgets('$kind saves its promotion brief from the bottom sheet', (
      tester,
    ) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(430, 900);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      const session = 'brief-draft';
      var saved = <String, dynamic>{
        'session_id': session,
        'entry_id': kind,
        'page': page,
        'shop': '56谣',
        'template': kind == 'video' ? shortcutStory : 'documentary',
        'revision': 1,
      };
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              if (request.method == 'PATCH') {
                saved = {
                  ...saved,
                  ...request.data as Map<String, dynamic>,
                  'revision': 2,
                };
              }
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: request.path == '/api/media-templates'
                      ? {'items': <Object>[]}
                      : saved,
                ),
              );
            },
          ),
        );
      Widget draft() => host(
        ProductionPage(
          sessionId: session,
          initial: LightProduction.fromJson(saved),
        ),
        overrides: [
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          lightApiProvider.overrideWithValue(LightApi(dio)),
        ],
      );
      const audience = '下班小聚';
      const offer = '晚间驻唱和咖啡';
      const action = '私信留座';
      const details = '可以选窗边座位';
      final card = find.byKey(const Key('production-promotion'));
      final audienceField = find.byKey(
        const Key('production-promotion-audience'),
      );
      final offerField = find.byKey(const Key('production-promotion-offer'));
      final actionField = find.byKey(
        const Key('production-promotion-call_to_action'),
      );
      final detailsField = find.byKey(
        const Key('production-promotion-details'),
      );
      final close = find.byKey(const Key('production-promotion-close'));
      final done = find.byKey(const Key('production-promotion-done'));
      final sheet = find.byType(BottomSheet);

      await tester.pumpWidget(draft());
      await tester.pumpAndSettle();
      expect(sheet, findsNothing);
      expect(offerField, findsNothing);
      await tester.ensureVisible(card);
      await tester.tap(card);
      await tester.pumpAndSettle();
      expect(sheet, findsOneWidget);
      expect(find.descendant(of: sheet, matching: offerField), findsOneWidget);
      expect(tester.getSize(offerField).height, greaterThanOrEqualTo(52));
      await tester.enterText(audienceField, '这次编辑将关闭');
      await tester.tap(close);
      await tester.pumpAndSettle();
      expect(sheet, findsNothing);
      expect(saved['promotion_brief'], isNull);
      expect(find.text('选填'), findsOneWidget);

      await tester.tap(card);
      await tester.pumpAndSettle();
      await tester.enterText(audienceField, audience);
      await tester.enterText(offerField, offer);
      await tester.enterText(actionField, action);
      await tester.enterText(detailsField, details);
      await tester.pumpAndSettle(const Duration(milliseconds: 600));
      expect(saved['promotion_brief'], isNull);
      tester.view.viewInsets = const FakeViewPadding(bottom: 330);
      addTearDown(tester.view.resetViewInsets);
      await tester.pumpAndSettle();
      expect(tester.getBottomRight(done).dy, lessThanOrEqualTo(900 - 330));
      await tester.tap(done);
      tester.view.resetViewInsets();
      await tester.pumpAndSettle(const Duration(milliseconds: 600));
      expect(sheet, findsNothing);
      expect(saved['promotion_brief'], {
        'audience': audience,
        'offer': offer,
        'call_to_action': action,
        'details': details,
      });
      expect(find.text('$audience · $offer · $action'), findsOneWidget);

      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pumpWidget(draft());
      await tester.pumpAndSettle();
      expect(offerField, findsNothing);
      expect(find.text('$audience · $offer · $action'), findsOneWidget);
      await tester.ensureVisible(card);
      await tester.tap(card);
      await tester.pumpAndSettle();
      expect(tester.widget<TextField>(offerField).controller!.text, offer);
      expect(tester.widget<TextField>(detailsField).controller!.text, details);
      await tester.tap(close);
      await tester.pumpAndSettle();
      await tester.pumpWidget(const SizedBox.shrink());
    });
  }

  testWidgets('a motion template starts without uploaded media or a script', (
    tester,
  ) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(430, 900);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);
    const session = 'motion-draft';
    final saved = <String, dynamic>{
      'session_id': session,
      'entry_id': 'video',
      'page': 'materials',
      'revision': 1,
      'template_first': true,
      'template_selected': true,
      'reference_example_id': 'mt_motion_selfie-chase',
      'reference_example_title': '扛着宝贝跑',
      'template_mode': 'motion',
      'template_duration': 15,
      'template_duration_locked': true,
      'template_aspect_ratio': '16:9',
    };
    final actions = <String>[];
    final dio = Dio()
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            if (request.method == 'PATCH') {
              saved.addAll(request.data as Map<String, dynamic>);
              saved['revision'] = (saved['revision'] as int) + 1;
            } else if (request.path.endsWith('/actions')) {
              final body = request.data as Map<String, dynamic>;
              actions.add(body['action'] as String);
            }
            handler.resolve(
              Response(requestOptions: request, data: Map.of(saved)),
            );
          },
        ),
      );
    final motion = LightProduction.fromJson(saved);
    expect(motion.motionTemplate, isTrue);
    expect(motion.materials, isEmpty);
    expect(motion.script, isEmpty);
    expect(motion.supportsMusic, isFalse);
    final classic = LightProduction.fromJson(
      Map.of(saved)..remove('template_mode'),
    );
    expect(classic.motionTemplate, isFalse);
    expect(classic.supportsMusic, isTrue);
    await tester.pumpWidget(
      host(
        ProductionPage(sessionId: session, initial: motion),
        overrides: [
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          lightApiProvider.overrideWithValue(LightApi(dio)),
        ],
      ),
    );
    await tester.pumpAndSettle();
    final primary = find.byKey(const Key('production-primary'));
    expect(find.textContaining('请确认你有权使用录音中的声音。'), findsOneWidget);
    expect(
      find.descendant(of: primary, matching: find.text('下一步')),
      findsOneWidget,
    );
    await tester.tap(primary);
    await tester.pumpAndSettle();
    expect(saved['page'], 'review');
    expect(
      find.descendant(of: primary, matching: find.text('生成视频')),
      findsOneWidget,
    );
    await tester.tap(primary);
    await tester.pumpAndSettle();
    expect(actions, ['render']);
  });

  test('motion recording validation identifies the allowed duration', () {
    const expected = {
      'zh-CN': '你上传的录音必须为 2 到 15 秒。',
      'en-US': 'Your recording must be 2 to 15 seconds long.',
      'vi-VN': 'Bản ghi của bạn phải dài từ 2 đến 15 giây.',
    };
    for (final entry in expected.entries) {
      final i18n = I18nState(language: entry.key, bundle: bundle);
      expect(
        productionErrorText(
          i18n,
          ApiError(
            status: 422,
            code: 'LIGHT_PRODUCTION_VOICE_DURATION',
            message: 'Unidentified format issue',
          ),
        ),
        entry.value,
      );
    }
  });

  testWidgets(
    'the commercial saves the selected product and renders in one tap',
    (tester) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(430, 900);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      const session = 'brand-draft';
      var saved = <String, dynamic>{
        'session_id': session,
        'entry_id': 'video',
        'page': 'review',
        'template': productStory,
        'revision': 1,
        'asset_ids': ['coffee-photo'],
        'materials': [
          {'id': 'coffee-photo', 'name': '咖啡包装.jpg', 'mime': 'image/jpeg'},
        ],
      };
      final actions = <String>[];
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              if (request.method == 'PATCH') {
                saved = {
                  ...saved,
                  ...request.data as Map<String, dynamic>,
                  'revision': 2,
                };
              } else if (request.path.endsWith('/actions')) {
                final body = request.data as Map<String, dynamic>;
                actions.add(body['action'] as String);
                expect(saved['product_name'], '山野咖啡');
                expect(saved['reference_copy'], '展示手冲过程。片尾：每天一杯。');
                saved = {
                  ...saved,
                  'script': '山野咖啡 · 手冲场景',
                  'remake_prepared': true,
                };
              }
              handler.resolve(Response(requestOptions: request, data: saved));
            },
          ),
        );
      await tester.pumpWidget(
        host(
          ProductionPage(
            sessionId: session,
            initial: LightProduction.fromJson(saved),
          ),
          overrides: [
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            lightApiProvider.overrideWithValue(LightApi(dio)),
          ],
        ),
      );
      await tester.pumpAndSettle();
      final product = find.byKey(const Key('production-product-name'));
      final copy = find.byKey(const Key('production-script'));
      final primary = find.byKey(const Key('production-primary'));
      final field = tester.widget<TextField>(product);
      expect(field.decoration?.labelText, '商品名称（选填）');
      expect(find.textContaining('根据你的商品素材构思分镜'), findsOneWidget);
      expect(find.textContaining('手机型号'), findsNothing);
      expect(
        find.descendant(of: primary, matching: find.text('生成视频')),
        findsOneWidget,
      );
      await tester.ensureVisible(product);
      await tester.enterText(product, '山野咖啡');
      await tester.ensureVisible(copy);
      await tester.enterText(copy, '展示手冲过程。片尾：每天一杯。');
      await tester.tap(primary);
      await tester.pumpAndSettle();
      expect(actions, ['render']);
      expect(find.byKey(const Key('production-remake-script')), findsOneWidget);
    },
  );

  testWidgets('completed video preview uses landscape media dimensions', (
    tester,
  ) async {
    final media = {'id': 'film', 'name': 'film.mp4', 'mime': 'video/mp4'};
    final preview = find.byKey(const Key('production-result-preview'));
    for (final (dimensions, ratio) in [
      ({'width': 1280, 'height': 720}, 16 / 9),
      (<String, int>{}, 9 / 16),
    ]) {
      await tester.pumpWidget(
        host(
          ProductionResult(
            task: LightProduction.fromJson({
              'entry_id': 'video',
              'template': productStory,
              'output': {...media, ...dimensions},
            }),
          ),
          overrides: [
            videoThumbnailProvider.overrideWith((_, _) async => null),
          ],
        ),
      );
      await tester.pumpAndSettle();
      expect(tester.getSize(preview).aspectRatio, closeTo(ratio, .01));
    }
  });

  testWidgets('a stopped brand review explains the shot and correction', (
    tester,
  ) async {
    await tester.pumpWidget(
      host(
        ProductionDecision(
          task: LightProduction.fromJson({
            'entry_id': 'video',
            'status': 'failed',
            'template': productStory,
            'review_feedback': {
              'shot': 6,
              'reason': '主商品在切镜时消失。',
              'correction': '让下一镜保留桌面上的同一个商品。',
            },
          }),
        ),
      ),
    );
    expect(find.byKey(const Key('production-review-feedback')), findsOneWidget);
    expect(find.text('第 6 镜需要修正'), findsOneWidget);
    expect(find.text('主商品在切镜时消失。'), findsOneWidget);
    expect(find.text('让下一镜保留桌面上的同一个商品。'), findsOneWidget);
  });

  testWidgets(
    'opening video creation is read-only until the first edit',
    (tester) async {
      const path = '/api/light/productions';
      const start = '/light/topic/video';
      const preview = {'entry_id': 'video', 'shop': '默认门店'};
      final requests = <String>[];
      String? editToken;
      RequestOptions? decision;
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              requests.add('${request.method} ${request.path}');
              if (request.method == 'POST' && request.path == path) {
                editToken = request.headers['X-Bossip-Draft'] as String;
              }
              if (request.path.endsWith('/draft-decision')) {
                decision = request;
                handler.resolve(
                  Response<void>(requestOptions: request, statusCode: 204),
                );
                return;
              }
              final data = switch ((request.method, request.path)) {
                ('GET', '$path/preview') => preview,
                ('POST', path) => {...preview, 'session_id': 'video-draft'},
                ('PATCH', '$path/video-draft') => {
                  ...preview,
                  'session_id': 'video-draft',
                  ...request.data as Map,
                  'revision': 2,
                },
                _ => throw StateError('Unexpected request ${request.path}'),
              };
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: Map<String, dynamic>.from(data),
                ),
              );
            },
          ),
        );
      final router = GoRouter(
        initialLocation: '/',
        routes: [
          GoRoute(
            path: '/',
            builder: (context, _) => Scaffold(
              body: TextButton(
                onPressed: () => context.push(start),
                child: const Text('开始制作'),
              ),
            ),
          ),
          GoRoute(
            path: start,
            builder: (_, _) =>
                const ProductionStartPage(kind: ProductionKind.video),
          ),
        ],
      );
      addTearDown(router.dispose);
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            appConfigProvider.overrideWith(
              (ref) async => AppConfig.fromJson({}),
            ),
          ],
          child: MaterialApp.router(
            routerConfig: router,
            theme: ThemeData(
              extensions: [
                BossipTokens.resolve(
                  BossipThemeName.default_,
                  Brightness.light,
                ),
              ],
            ),
          ),
        ),
      );
      final startButton = find.text('开始制作');
      final shop = find.byKey(const Key('production-shop'));
      await tester.tap(startButton);
      await tester.pumpAndSettle();
      expect(tester.widget<TextField>(shop).controller!.text, '默认门店');
      if (defaultTargetPlatform == TargetPlatform.iOS) {
        await tester.dragFrom(const Offset(4, 155), const Offset(110, 0));
        await tester.pumpAndSettle();
        expect(find.text('保存草稿？'), findsOneWidget);
        await tester.tap(find.text('继续编辑'));
        await tester.pumpAndSettle();
      }
      await tester.tap(find.byKey(const Key('production-return-home')));
      await tester.pumpAndSettle();
      expect(find.text('保存草稿？'), findsOneWidget);
      await tester.tap(find.text('继续编辑'));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-back')));
      await tester.pumpAndSettle();
      final save = find.byKey(const Key('production-save-draft'));
      final discard = find.byKey(const Key('production-discard-draft'));
      expect(tester.widget<FilledButton>(save).onPressed, isNull);
      await tester.tap(discard);
      await tester.pumpAndSettle();
      expect(requests, ['GET $path/preview']);
      await tester.tap(startButton);
      await tester.pumpAndSettle();
      await tester.enterText(shop, '已填写的门店');
      await tester.pump(const Duration(milliseconds: 500));
      await tester.pumpAndSettle();
      expect(requests, [
        'GET $path/preview',
        'GET $path/preview',
        'POST $path',
        'PATCH $path/video-draft',
      ]);
      expect(tester.widget<TextField>(shop).controller!.text, '已填写的门店');
      await tester.binding.handlePopRoute();
      await tester.pumpAndSettle();
      expect(tester.widget<FilledButton>(save).onPressed, isNotNull);
      await tester.tap(discard);
      await tester.pumpAndSettle();
      expect(requests.last, 'POST $path/video-draft/draft-decision');
      expect(decision?.headers['X-Bossip-Draft'], editToken);
      expect(decision?.data, {'revision': 2, 'save': false});
      expect(startButton, findsOneWidget);
      await tester.pumpWidget(const SizedBox.shrink());
    },
    variant: TargetPlatformVariant.mobile(),
  );

  testWidgets('AI video has an independent music picker and saves the choice', (
    tester,
  ) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(430, 850);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);
    final saved = <String, dynamic>{
      'session_id': 'music-test',
      'entry_id': 'video',
      'revision': 1,
      'shop': '兴旺菜馆',
      'page': 'materials',
      'status': 'draft',
      'video_tier': 'fast',
      'available_video_tiers': ['fast', 'medium', 'high'],
    };
    final dio = Dio()
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            expect(request.path, '/api/light/productions/music-test');
            if (request.method == 'PATCH') {
              expect(request.data, {'revision': 1, 'music_style': 'calm'});
              saved.addAll({'music_style': 'calm', 'revision': 2});
            }
            handler.resolve(
              Response(requestOptions: request, data: Map.of(saved)),
            );
          },
        ),
      );
    await tester.pumpWidget(
      host(
        const ProductionPage(sessionId: 'music-test'),
        overrides: [
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          appConfigProvider.overrideWith((ref) async => AppConfig.fromJson({})),
        ],
      ),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('production-settings')));
    await tester.pumpAndSettle();
    final row = find.byKey(const Key('production-music-settings'));
    await tester.ensureVisible(row);
    expect(find.text('自动选曲'), findsOneWidget);
    expect(find.byKey(const Key('production-voice-settings')), findsNothing);
    await tester.tap(row);
    await tester.pumpAndSettle();
    expect(find.text('不配乐'), findsOneWidget);
    await tester.tap(find.text('舒缓'));
    await tester.pumpAndSettle(const Duration(milliseconds: 500));
    expect(saved['music_style'], 'calm');
    expect(find.descendant(of: row, matching: find.text('舒缓')), findsOneWidget);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  test('pasted menu lists omit separators and standalone prices', () {
    final dishes = parseDishList(
      '1、酸汤鱼：68\n——\n• 脆皮豆腐 22 元\n￥35\nBún bò,90000',
    );
    expect(dishes.map((dish) => dish.name), ['酸汤鱼', '脆皮豆腐', 'Bún bò']);
    expect(dishes.map((dish) => dish.price), ['68', '22 元', '90000']);
  });

  testWidgets(
    'menu import keeps edited rows while opening production settings',
    (tester) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(360, 660);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      final saved = <String, dynamic>{
        'session_id': 'menu-test',
        'entry_id': 'menu',
        'revision': 1,
        'page': 'materials',
        'status': 'draft',
        'dishes': [
          {'name': '红烧肉', 'price': '32'},
        ],
      };
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              if (request.method == 'PATCH') {
                saved.addAll(request.data as Map<String, dynamic>);
                saved['revision'] = (saved['revision'] as int) + 1;
              }
              handler.resolve(
                Response(requestOptions: request, data: Map.of(saved)),
              );
            },
          ),
        );
      await tester.pumpWidget(
        host(
          const ProductionPage(sessionId: 'menu-test'),
          overrides: [
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            appConfigProvider.overrideWith(
              (ref) async => AppConfig.fromJson({}),
            ),
          ],
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-dish-import')));
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('dish-import-text')),
        '红烧肉：38',
      );
      await tester.pump();
      await tester.tap(find.text('识别并核对'));
      await tester.pumpAndSettle();
      await tester.tap(
        find.descendant(
          of: find.byType(BottomSheet),
          matching: find.byKey(const Key('production-settings')),
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-replace-dishes')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-settings-done')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('确认导入'));
      await tester.pumpAndSettle();
      expect(saved['replace_same_dishes'], isTrue);
      expect(saved['dishes'], [
        {'name': '红烧肉', 'price': '38'},
      ]);
      await tester.pumpWidget(const SizedBox.shrink());
    },
  );

  testWidgets('a template duration override requires confirmation', (
    tester,
  ) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(360, 660);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);
    final saved = <String, dynamic>{
      'session_id': 'duration-test',
      'entry_id': 'video',
      'revision': 1,
      'page': 'materials',
      'status': 'draft',
      'template': galleryWishes,
      'template_duration': 10,
    };
    final changes = <Object?>[];
    final dio = Dio()
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            if (request.method == 'PATCH') {
              changes.add(request.data);
              saved.addAll(request.data as Map<String, dynamic>);
              saved['revision'] = 2;
            }
            handler.resolve(
              Response(requestOptions: request, data: Map.of(saved)),
            );
          },
        ),
      );
    await tester.pumpWidget(
      host(
        const ProductionPage(sessionId: 'duration-test'),
        overrides: [
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          appConfigProvider.overrideWith((ref) async => AppConfig.fromJson({})),
        ],
      ),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('production-settings')));
    await tester.pumpAndSettle();
    expect(
      tester
          .widget<ChoiceChip>(find.byKey(const Key('production-duration-0')))
          .selected,
      isTrue,
    );
    final thirty = find.byKey(const Key('production-duration-30'));
    await tester.tap(thirty);
    await tester.pumpAndSettle();
    expect(find.text('更改模板时长？'), findsOneWidget);
    await tester.tap(find.text('保留当前时长'));
    await tester.pumpAndSettle();
    expect(changes, isEmpty);
    await tester.tap(thirty);
    await tester.pumpAndSettle();
    await tester.tap(find.text('继续更改'));
    await tester.pumpAndSettle(const Duration(milliseconds: 500));
    expect(changes, [
      {'revision': 1, 'video_duration': 30},
    ]);
    expect(tester.widget<ChoiceChip>(thirty).selected, isTrue);

    final custom = find.byKey(const Key('production-duration-custom'));
    await tester.tap(custom);
    await tester.pumpAndSettle();
    final input = find.byKey(const Key('production-custom-duration-input'));
    final confirm = find.byKey(const Key('production-custom-duration-confirm'));
    await tester.enterText(input, '181');
    await tester.pump();
    expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
    await tester.enterText(input, '7');
    await tester.pump();
    await tester.tap(confirm);
    await tester.pumpAndSettle();
    expect(find.text('更改模板时长？'), findsOneWidget);
    await tester.tap(find.text('继续更改'));
    await tester.pumpAndSettle(const Duration(milliseconds: 500));
    expect(changes.last, {'revision': 2, 'video_duration': 7});
    expect(tester.widget<ChoiceChip>(custom).selected, isTrue);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets('history bulk deletion stays within the current category', (
    tester,
  ) async {
    final deleted = <String>{};
    final batches = <List<String>>[];
    final records = [
      {'session_id': 'video-1', 'entry_id': 'video', 'brief': '上新视频'},
      {'session_id': 'menu-1', 'entry_id': 'menu', 'brief': '午市菜单'},
      {'session_id': 'menu-2', 'entry_id': 'menu', 'brief': '晚市菜单'},
    ];
    final dio = Dio()
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            if (request.path == '/api/agent/session/batch-delete') {
              final body = request.data as Map<String, dynamic>;
              final ids = (body['session_ids'] as List).cast<String>();
              batches.add(List.of(ids));
              deleted.add(ids.first);
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: {
                    'deleted': [ids.first],
                    'failed': ids.skip(1).toList(),
                  },
                ),
              );
              return;
            }
            expect(request.path, '/api/light/productions');
            final entry = request.queryParameters['entry_id'];
            handler.resolve(
              Response(
                requestOptions: request,
                data: {
                  'items': [
                    for (final row in records)
                      if ((entry == null || row['entry_id'] == entry) &&
                          !deleted.contains(row['session_id']))
                        row,
                  ],
                  'has_more': false,
                },
              ),
            );
          },
        ),
      );
    await tester.pumpWidget(
      host(
        const ProductionHistoryPage(),
        overrides: [
          prefsProvider.overrideWithValue(prefs),
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          workspaceApiProvider.overrideWithValue(WorkspaceApi(dio)),
        ],
      ),
    );
    await tester.pumpAndSettle();
    Future<void> tap(String key) async {
      final finder = find.byKey(Key(key));
      await tester.ensureVisible(finder);
      await tester.tap(finder);
      await tester.pumpAndSettle();
    }

    await tap('production-history-manage');
    await tap('production-history-select-all');
    expect(find.text('已选 3 条'), findsOneWidget);
    await tap('production-filter-menu');
    expect(find.text('已选 0 条'), findsOneWidget);
    await tap('production-history-select-all');
    await tap('production-history-delete-selected');
    expect(find.text('删除 2 条制作记录？'), findsOneWidget);
    expect(batches, isEmpty);
    await tap('production-history-confirm-delete');
    expect(batches, [
      ['menu-1', 'menu-2'],
    ]);
    expect(find.text('午市菜单'), findsNothing);
    expect(find.text('晚市菜单'), findsOneWidget);
    expect(find.text('已选 1 条'), findsOneWidget);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  for (final entry in ['video', 'footage_edit', 'menu', 'poster']) {
    testWidgets('$entry saves output language in production settings', (
      tester,
    ) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(430, 900);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      final saved = <String, dynamic>{
        'session_id': 'language-test',
        'entry_id': entry,
        'revision': 1,
        'page': 'materials',
        'status': 'draft',
      };
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              if (request.method == 'PATCH') {
                expect(request.data, {'revision': 1, 'output_language': '越南语'});
                saved.addAll({'revision': 2, 'output_language': '越南语'});
              }
              handler.resolve(
                Response(requestOptions: request, data: Map.of(saved)),
              );
            },
          ),
        );
      await tester.pumpWidget(
        host(
          const ProductionPage(sessionId: 'language-test'),
          overrides: [
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            appConfigProvider.overrideWith(
              (ref) async => AppConfig.fromJson({}),
            ),
          ],
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-settings')));
      await tester.pumpAndSettle();
      final language = find.byKey(const Key('production-output-language'));
      await tester.ensureVisible(language);
      await tester.tap(language);
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-language-manual')));
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('production-language-input')),
        '越南语',
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-language-save')));
      await tester.pumpAndSettle(const Duration(milliseconds: 500));
      expect(saved['output_language'], '越南语');
      await tester.tap(find.byKey(const Key('production-settings-done')));
      await tester.pumpAndSettle();
      expect(find.textContaining('语言 越南语'), findsOneWidget);
      await tester.pumpWidget(const SizedBox.shrink());
    });
  }

  testWidgets(
    'Thai narration lists and auditions Thai voices in a Chinese UI',
    (tester) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(430, 900);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      final task = {
        'session_id': 'thai-footage',
        'entry_id': 'footage_edit',
        'revision': 1,
        'page': 'style',
        'status': 'draft',
        'redo_narration': true,
        'output_language': '泰语',
      };
      final calls = <RequestOptions>[];
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              calls.add(request);
              if (request.path.endsWith('/audition')) {
                // Exercise the request without starting a platform player.
                handler.reject(DioException(requestOptions: request));
                return;
              }
              final data = switch (request.path) {
                '/api/light/production-voices' => {
                  'system': [
                    {
                      'id': 'system:documentary',
                      'style': 'documentary',
                      'status': 'ready',
                    },
                  ],
                  'mine': <Map<String, dynamic>>[],
                },
                _ => task,
              };
              handler.resolve(Response(requestOptions: request, data: data));
            },
          ),
        );
      await tester.pumpWidget(
        host(
          const ProductionPage(sessionId: 'thai-footage'),
          overrides: [
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            appConfigProvider.overrideWith(
              (ref) async => AppConfig.fromJson({}),
            ),
          ],
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-settings')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-voice-settings')));
      await tester.pumpAndSettle();
      expect(
        calls
            .singleWhere((call) => call.path == '/api/light/production-voices')
            .queryParameters['output_language'],
        '泰语',
      );
      await tester.tap(find.byTooltip('试听'));
      await tester.pumpAndSettle();
      expect(
        calls.singleWhere((call) => call.path.endsWith('/audition')).data,
        {'voice_id': 'system:documentary', 'output_language': '泰语'},
      );
      await tester.pumpWidget(const SizedBox.shrink());
    },
  );

  for (final entry in ['video', 'footage_edit']) {
    testWidgets('$entry saves the selected tier and quality together', (
      tester,
    ) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(430, 850);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      final saved = <String, dynamic>{
        'session_id': 'tier-test',
        'entry_id': entry,
        'revision': 1,
        'page': 'materials',
        'status': 'draft',
        if (entry == 'footage_edit') 'creative_effects': true,
        'video_tier': 'fast',
        'video_resolution': '768p',
        'available_video_tiers': ['low', 'fast'],
        'video_tier_options': [
          {
            'tier': 'low',
            'model': 'ComfyUI-MiniMax-H3',
            'label': '省钱档',
            'resolution': '720p',
            'resolutions': ['720p', '1080p'],
            'qualities': {'720p': 'standard', '1080p': 'hd'},
            'models_by_resolution': {'1080p': 'JusuanHub-MiniMax-H3'},
            'prices': {'720p': '0.45', '1080p': '1.20'},
          },
          {
            'tier': 'fast',
            'model': 'JusuanHub-MiniMax-H3',
            'label': '快速档',
            'resolution': '768p',
            'resolutions': ['768p'],
            'qualities': {'768p': 'standard'},
            'prices': {'768p': '0.80'},
          },
        ],
      };
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              if (request.method == 'PATCH') {
                expect(request.data, {
                  'revision': 1,
                  'video_tier': 'low',
                  'video_resolution': '1080p',
                });
                saved.addAll({
                  'video_tier': 'low',
                  'video_resolution': '1080p',
                  'revision': 2,
                });
              }
              handler.resolve(
                Response(requestOptions: request, data: Map.of(saved)),
              );
            },
          ),
        );
      await tester.pumpWidget(
        host(
          const ProductionPage(sessionId: 'tier-test'),
          overrides: [
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            appConfigProvider.overrideWith(
              (ref) async => AppConfig.fromJson({}),
            ),
          ],
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('production-settings')));
      await tester.pumpAndSettle();
      final row = find.byKey(const Key('production-tier-picker'));
      await tester.ensureVisible(row);
      expect(find.text('快速档 · 标准'), findsOneWidget);
      await tester.tap(row);
      await tester.pumpAndSettle();
      expect(find.textContaining(RegExp(r'768p|1080p|MiniMax')), findsNothing);
      await tester.tap(find.text('高清 · 1.20 积分/秒'));
      await tester.pumpAndSettle(const Duration(milliseconds: 500));
      expect(saved['video_resolution'], '1080p');
      expect(find.text('省钱档 · 高清'), findsOneWidget);
      await tester.pumpWidget(const SizedBox.shrink());
    });
  }

  testWidgets(
    'switching video drafts reloads the selected session before retrying',
    (tester) async {
      const oldSession = 'lobster-task';
      const newSession = 'silk-road-task';
      const api = '/api/light/productions';
      final requests = <String>[];
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              requests.add('${request.method} ${request.path}');
              final silk = request.path.startsWith('$api/$newSession');
              if (request.method == 'POST') {
                expect(request.data, containsPair('revision', 24));
              }
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: {
                    'session_id': silk ? newSession : oldSession,
                    'entry_id': 'video',
                    'status': 'failed',
                    'page': 'review',
                    'revision': silk ? 24 : 27,
                    'template': silk ? 'silk_road' : galleryWishes,
                    'product_name': silk ? '丝路香囊' : '麻辣小龙虾',
                  },
                ),
              );
            },
          ),
        );
      final router = GoRouter(
        initialLocation: Paths.lightProduction(oldSession),
        routes: lightRoutes(resources: (_) => throw UnimplementedError()),
      );
      addTearDown(router.dispose);
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
          ],
          child: MaterialApp.router(
            routerConfig: router,
            theme: ThemeData(
              extensions: [
                BossipTokens.resolve(
                  BossipThemeName.default_,
                  Brightness.light,
                ),
              ],
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(requests, ['GET $api/$oldSession']);

      router.go(Paths.lightProduction(newSession));
      await tester.pumpAndSettle();
      expect(requests, ['GET $api/$oldSession', 'GET $api/$newSession']);
      expect(find.text('丝路香囊'), findsOneWidget);
      expect(find.text('麻辣小龙虾'), findsNothing);

      await tester.tap(find.text('重试制作'));
      await tester.pumpAndSettle();
      expect(requests.last, 'POST $api/$newSession/actions');
      await tester.pumpWidget(const SizedBox.shrink());
    },
  );

  testWidgets(
    'returning from advanced chat refreshes the clip and final version',
    (tester) async {
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(430, 850);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      const sessionId = 'advanced-sync';
      final requestInFlight = Completer<void>();
      Map<String, dynamic> task(int film, int clip) {
        Map<String, dynamic> video(String id) => {
          'id': id,
          'name': '$id.mp4',
          'mime': 'video/mp4',
          'width': 1280,
          'height': 720,
        };
        return {
          'session_id': sessionId,
          'entry_id': 'video',
          'status': 'completed',
          'revision': 16,
          'agent_revision': 16,
          'output': video('film-$film'),
          'shot_editor': {
            'title': '说好只吃一口',
            'films': [
              {'number': film, 'current': true, 'media': video('film-$film')},
            ],
            'shots': [
              {
                'index': 8,
                'title': '目送公交离站',
                'status': 'ready',
                'version': {'id': 'shot-$clip', 'media': video('clip-$clip')},
              },
            ],
          },
        };
      }

      var requests = 0;
      var response = task(1, 2);
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) async {
              final data = ++requests == 1 ? task(1, 1) : response;
              if (requests == 1) await requestInFlight.future;
              handler.resolve(Response(requestOptions: request, data: data));
            },
          ),
        );
      final router = GoRouter(
        initialLocation: '/',
        routes: [
          GoRoute(
            path: '/',
            builder: (_, _) => ProductionPage(
              sessionId: sessionId,
              initial: LightProduction.fromJson(task(1, 1)),
            ),
          ),
          GoRoute(
            path: Paths.chat(sessionId),
            builder: (_, _) => const Scaffold(body: Text('Agent')),
          ),
        ],
      );
      addTearDown(router.dispose);
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            videoThumbnailProvider.overrideWith((_, _) async => null),
          ],
          child: MaterialApp.router(
            routerConfig: router,
            theme: ThemeData(
              extensions: [
                BossipTokens.resolve(
                  BossipThemeName.default_,
                  Brightness.light,
                ),
              ],
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();
      final advanced = find.byKey(const Key('production-advanced'));
      await tester.tap(advanced);
      await tester.pumpAndSettle();
      expect(find.text('Agent'), findsOneWidget);
      router.pop();
      requestInFlight.complete();
      await tester.pumpAndSettle();
      expect(requests, 2);
      expect(find.text('已从对话更新'), findsOneWidget);
      final page = tester.widget<ProductionShotList>(
        find.byType(ProductionShotList),
      );
      expect(page.task.shotWorkspace!.shots.single.version!.id, 'shot-2');

      await tester.tap(advanced);
      await tester.pumpAndSettle();
      response = task(2, 2);
      router.pop();
      await tester.pumpAndSettle();
      expect(requests, 3);
      expect(find.text('当前成片 · v2'), findsOneWidget);
      expect(find.text('已从对话更新'), findsOneWidget);
      await tester.pumpWidget(const SizedBox.shrink());
    },
  );

  for (final imagesOnly in [true, false]) {
    testWidgets(
      'library filters imported assets (${imagesOnly ? 'photos' : 'mixed media'})',
      (tester) async {
        const recent = {'id': 'upload', 'kind': 'image', 'source': 'user'};
        const generated = {'id': 'output', 'kind': 'image', 'source': 'agent'};
        final older = {
          'id': 'old-upload',
          'kind': imagesOnly ? 'image' : 'video',
          'source': 'user',
          'createdAt': '2026-01-01T00:00:00Z',
        };
        final queries = <(String?, int)>[];
        final dio = Dio()
          ..interceptors.add(
            InterceptorsWrapper(
              onRequest: (request, handler) {
                expect(request.path, '/api/assets');
                final params = request.queryParameters;
                expect(params['kind'], imagesOnly ? 'image' : 'media');
                expect(params['owned_only'], true);
                final source = params['source'] as String?;
                final offset = params['offset'] as int;
                queries.add((source, offset));
                handler.resolve(
                  Response<Map<String, dynamic>>(
                    requestOptions: request,
                    data: {
                      'items': switch (source) {
                        'user' => [offset == 0 ? recent : older],
                        'agent' => [generated],
                        _ => [recent, generated],
                      },
                      'hasMore': source == 'user' && offset == 0,
                    },
                  ),
                );
              },
            ),
          );
        await tester.pumpWidget(
          host(
            ProductionLibrary(imagesOnly: imagesOnly, selected: const []),
            overrides: [
              lightProductionApiProvider.overrideWithValue(
                LightProductionApi(dio),
              ),
              videoThumbnailProvider.overrideWith((_, _) async => null),
            ],
          ),
        );
        await tester.pumpAndSettle();
        Finder tile(String id) => find.byKey(Key('production-library-$id'));
        expect(tile('output'), findsOneWidget);

        await tester.tap(find.text('导入'));
        await tester.pumpAndSettle();
        expect(tile('upload'), findsOneWidget);
        expect(tile('output'), findsNothing);
        await tester.tap(find.text('加载更多'));
        await tester.pumpAndSettle();
        expect(tile('old-upload'), findsOneWidget);
        await tester.tap(tile('old-upload'));
        await tester.pumpAndSettle();

        await tester.tap(find.text('生成'));
        await tester.pumpAndSettle();
        expect(tile('output'), findsOneWidget);
        expect(tile('old-upload'), findsNothing);
        expect(find.text('确认 1 个素材'), findsOneWidget);
        expect(queries, [(null, 0), ('user', 0), ('user', 1), ('agent', 0)]);
      },
    );
  }

  testWidgets('library paints video covers and falls back for older servers', (
    tester,
  ) async {
    const cover = 'https://assets.test/first.jpg';
    _cacheImage(cover);
    final png = await tester.runAsync(() async {
      final image = _frame();
      final data = await image.toByteData(format: ui.ImageByteFormat.png);
      image.dispose();
      return data!.buffer.asUint8List();
    });
    final dio = Dio()
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            expect(request.path, '/api/assets');
            final video = request.queryParameters['kind'] == 'video';
            expect(request.queryParameters['owned_only'], true);
            expect(request.queryParameters['video_thumbnails'], true);
            handler.resolve(
              Response<Map<String, dynamic>>(
                requestOptions: request,
                data: {
                  'items': video
                      ? [
                          {
                            'id': 'first',
                            'name': '海鲜.mp4',
                            'kind': 'video',
                            'mime': 'application/octet-stream',
                            'thumbnail': cover,
                          },
                          {
                            'id': 'legacy',
                            'name': '街景.mp4',
                            'kind': 'video',
                            'mime': 'video/mp4',
                          },
                          {
                            'id': 'unsupported',
                            'name': '原片.mov',
                            'kind': 'video',
                            'mime': 'video/quicktime',
                            'thumbnail': 'https://assets.test/no-snapshot.jpg',
                          },
                        ]
                      : <Map<String, dynamic>>[],
                },
              ),
            );
          },
        ),
      );
    final decoded = <String>[];
    await tester.pumpWidget(
      host(
        const ProductionLibrary(imagesOnly: false, selected: []),
        overrides: [
          lightProductionApiProvider.overrideWithValue(LightProductionApi(dio)),
          videoThumbnailProvider.overrideWith((ref, id) async {
            decoded.add(id);
            return png!;
          }),
        ],
      ),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('视频'));
    await tester.pumpAndSettle();

    Finder tile(String id) => find.byKey(Key('production-library-$id'));
    Image imageInside(String id) => tester.widget<Image>(
      find.descendant(of: tile(id), matching: find.byType(Image)),
    );
    expect(imageInside('first').image, const NetworkImage(cover));
    expect(imageInside('legacy').image, isA<MemoryImage>());
    final unsupported = find.descendant(
      of: tile('unsupported'),
      matching: find.byWidgetPredicate(
        (widget) => widget is Image && widget.image is MemoryImage,
      ),
    );
    expect(unsupported, findsOneWidget);
    expect(decoded, unorderedEquals(['legacy', 'unsupported']));
    await tester.tap(tile('legacy'));
    await tester.pumpAndSettle();
    expect(find.text('确认 1 个素材'), findsOneWidget);
  });

  testWidgets(
    'library opens full-size photos and video without selecting them',
    (tester) async {
      const photo = 'https://assets.test/thumbnail.jpg';
      const original = 'https://assets.test/original.jpg';
      const cover = 'https://assets.test/cover.jpg';
      const clip = 'https://assets.test/original.mp4';
      for (final url in [photo, original, cover]) {
        _cacheImage(url);
      }
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              expect(request.path, '/api/assets');
              final video = request.queryParameters['kind'] == 'video';
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: {
                    'items': [
                      if (video)
                        {
                          'id': 'video',
                          'name': '海鲜.mp4',
                          'kind': 'video',
                          'mime': 'video/mp4',
                          'thumbnail': cover,
                        }
                      else
                        {
                          'id': 'photo',
                          'name': '菜单.jpg',
                          'kind': 'image',
                          'mime': 'image/jpeg',
                          'url': photo,
                        },
                    ],
                  },
                ),
              );
            },
          ),
        );
      final loaded = <String>[];
      var videoSignatures = 0;
      List<String>? confirmed;
      await tester.pumpWidget(
        host(
          Builder(
            builder: (context) => TextButton(
              onPressed: () async {
                confirmed = await showModalBottomSheet<List<String>>(
                  context: context,
                  isScrollControlled: true,
                  builder: (_) =>
                      const ProductionLibrary(imagesOnly: false, selected: []),
                );
              },
              child: const Text('打开素材库'),
            ),
          ),
          overrides: [
            lightProductionApiProvider.overrideWithValue(
              LightProductionApi(dio),
            ),
            lightAssetUrlProvider.overrideWith((_, id) async {
              loaded.add(id);
              return original;
            }),
            assetUrlProvider.overrideWith((_, id) async {
              loaded.add(id);
              if (++videoSignatures == 1) {
                return AssetUrl(
                  url: 'https://assets.test/expired.mp4',
                  refreshAfter: DateTime.utc(2000),
                );
              }
              return AssetUrl(url: clip);
            }),
          ],
        ),
      );
      final container = ProviderScope.containerOf(
        tester.element(find.text('打开素材库')),
      );
      final old = await container.read(assetUrlProvider('video').future);
      expect(old.needsRefresh, isTrue);
      await tester.tap(find.text('打开素材库'));
      await tester.pumpAndSettle();
      await tester.tap(
        find.byKey(const Key('production-library-preview-photo')),
      );
      await tester.pumpAndSettle();
      expect(find.byType(MediaViewer), findsOneWidget);
      expect(
        tester.widget<MediaPreviewImage>(find.byType(MediaPreviewImage)).url,
        original,
      );
      expect(find.byType(InteractiveViewer), findsOneWidget);
      final close = find.byKey(const Key('media-viewer-close'));
      await tester.tap(close);
      await tester.pumpAndSettle();
      expect(find.text('确认 0 个素材'), findsOneWidget);
      await tester.tap(find.byKey(const Key('production-library-photo')));
      await tester.tap(find.text('视频'));
      await tester.pumpAndSettle();
      await tester.tap(
        find.byKey(const Key('production-library-preview-video')),
      );
      await tester.pumpAndSettle();
      expect(find.byType(MediaViewer), findsOneWidget);
      expect(
        tester.widget<MediaPreviewVideo>(find.byType(MediaPreviewVideo)).source,
        clip,
      );
      await tester.tap(close);
      await tester.pumpAndSettle();
      // Skip the preloaded expired link and refresh once more when native
      // playback fails in the widget test.
      expect(loaded, ['video', 'photo', 'video', 'video']);
      await tester.tap(find.text('确认 1 个素材'));
      await tester.pumpAndSettle();
      expect(confirmed, ['photo']);
    },
  );

  testWidgets('the same OSS preview survives polling and draft saves', (
    tester,
  ) async {
    const base = 'https://assets.test/shop.jpg?OSSAccessKeyId=key';
    const first = '$base&Expires=100&Signature=initial';
    const renewed = '$base&Expires=103&Signature=renewed';
    _cacheImage(first);
    Material mediaPage(String url, {required bool working}) {
      final task = LightProduction.fromJson({
        'entry_id': 'video',
        'status': working ? 'working' : 'draft',
        'phase': 'copy',
        'materials': [
          {
            'id': 'photo',
            'name': 'shop.jpg',
            'mime': 'image/jpeg',
            'thumbnail': url,
          },
        ],
      });
      return Material(
        child: working
            ? ProductionProgress(task: task)
            : ProductionMediaStrip(media: task.materials),
      );
    }

    for (final working in [true, false]) {
      await tester.pumpWidget(host(mediaPage(first, working: working)));
      await tester.pump();
      await tester.pumpWidget(host(mediaPage(renewed, working: working)));
      await tester.pump();
      final thumb = find.byType(ProductionThumbnail);
      expect(
        tester.getCenter(thumb).dx,
        tester.getCenter(find.byType(Scaffold)).dx,
      );
      expect(
        tester.widget<Image>(find.byType(Image)).image,
        const NetworkImage(first),
      );
      expect(tester.widget<RawImage>(find.byType(RawImage)).image, isNotNull);
    }
  });

  testWidgets('one selected material is centered with its remove action', (
    tester,
  ) async {
    const media = ProductionMedia(
      id: 'one',
      name: '照片.jpg',
      mime: 'image/jpeg',
    );
    ProductionMedia? removed;
    await tester.pumpWidget(
      host(
        ProductionSelectionGrid(
          materials: const [media],
          onRemove: (value) => removed = value,
        ),
      ),
    );
    final thumb = find.byType(ProductionThumbnail);
    expect(
      tester.getCenter(thumb).dx,
      tester.getCenter(find.byType(Scaffold)).dx,
    );
    await tester.tap(find.byIcon(Icons.close));
    expect(removed, media);
  });
}
