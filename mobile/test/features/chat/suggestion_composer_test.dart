import 'dart:async';

import 'package:bossip_mobile/features/chat/chat_screen.dart';
import 'package:bossip_mobile/features/chat/widgets/composer/composer.dart';
import 'package:bossip_mobile/features/chat/widgets/composer/mention_menu.dart';
import 'package:bossip_mobile/features/chat/widgets/composer/resource_slot.dart';
import 'package:bossip_mobile/features/chat/widgets/composer/suggestion_chips.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/message_part.dart';
import 'package:bossip_mobile/shared/models/resource.dart';
import 'package:bossip_mobile/shared/models/session.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter_test/flutter_test.dart';

import 'suggestion_fixtures.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late SuggestionFixture fixture;
  setUp(() async => fixture = await SuggestionFixture.create());
  tearDown(() => fixture.dispose());

  Widget composer({
    Future<void> Function(String, List<String>, List<String>)? onSend,
    String sessionKey = 's1',
    Session? session,
    bool busy = false,
    ComposerResourceSlot? resources,
    SuggestionsPart suggestions = testSuggestions,
  }) => Column(
    children: [
      const Expanded(child: SizedBox()),
      Composer(
        sessionKey: sessionKey,
        session: session,
        busy: busy,
        suggestions: suggestions,
        resources: resources,
        onSend: onSend ?? (_, _, _) async {},
      ),
    ],
  );

  testWidgets('only retained menu selections travel as structured skills', (
    tester,
  ) async {
    final sends = <List<String>>[];
    final listings = <Map<String, dynamic>>[];
    fixture.api.dio.interceptors.insert(
      0,
      InterceptorsWrapper(
        onRequest: (request, handler) {
          if (request.path != '/api/agent/skill') return handler.next(request);
          listings.add(request.queryParameters);
          handler.resolve(
            Response<List<dynamic>>(
              requestOptions: request,
              data: [
                {'name': 'poster-maker', 'model_invocable': false},
                {'name': 'poster-internal', 'user_invocable': false},
              ],
            ),
          );
        },
      ),
    );
    final session = await fixture.api.getSession('s1');
    await tester.pumpWidget(
      fixture.app(
        composer(
          session: session,
          onSend: (text, attachments, skills) async => sends.add(skills),
        ),
      ),
    );
    Future<void> pick() async {
      await tester.enterText(find.byType(TextField), '@poster');
      await tester.pumpAndSettle();
      expect(find.text('poster-internal'), findsNothing);
      await tester.tap(find.text('poster-maker'));
      await tester.pump();
    }

    await pick();
    await pick();
    expect(find.byType(InputChip), findsOneWidget);
    tester.widget<InputChip>(find.byType(InputChip)).onDeleted!();
    await tester.pump();
    await tester.enterText(
      find.byType(TextField),
      'Explain @skill:poster-maker ',
    );
    await tester.pump();
    await tester.tap(find.byIcon(Icons.arrow_upward));
    await tester.pump();
    await pick();
    await tester.tap(find.byIcon(Icons.arrow_upward));
    await tester.pump();
    expect(sends, [
      isEmpty,
      ['poster-maker'],
    ]);
    expect(listings, isNotEmpty);
    expect(listings, everyElement({'surface': 'mention', 'session_id': 's1'}));
  });

  testWidgets(
    'refuses a 33rd skill without losing the draft or earlier picks',
    (tester) async {
      final sent = <List<String>>[];
      await tester.pumpWidget(
        fixture.app(
          composer(
            onSend: (text, _, skills) async => sent.add([text, ...skills]),
          ),
        ),
      );
      final field = find.byType(TextField);
      Future<void> pick(String name) async {
        await tester.enterText(field, 'Keep this @$name');
        await tester.pump();
        tester
            .widget<MentionMenu>(find.byType(MentionMenu))
            .onSelect(MentionItem(kind: 'skill', label: name, insert: ''));
        await tester.pump();
      }

      final skills = List.generate(32, (i) => 'skill-$i');
      for (final name in [...skills, skills.first]) {
        await pick(name);
      }
      expect(find.byType(SnackBar), findsNothing);
      await pick('skill-32');
      expect(find.text('每条消息最多可选 32 个技能。请先移除一个，再选择其他技能。'), findsOneWidget);
      expect(
        tester.widget<TextField>(field).controller!.text,
        'Keep this @skill-32',
      );
      expect(find.byType(InputChip), findsNWidgets(32));
      expect(find.widgetWithText(InputChip, '@skill:skill-32'), findsNothing);

      tester
          .widget<InputChip>(find.widgetWithText(InputChip, '@skill:skill-0'))
          .onDeleted!();
      await tester.pump();
      await pick('skill-32');
      expect(tester.widget<TextField>(field).controller!.text, 'Keep this ');
      await tester.pumpAndSettle();
      await tester.pump(const Duration(seconds: 5));
      await tester.pumpAndSettle();
      await tester.tap(find.byIcon(Icons.arrow_upward));
      await tester.pump();
      final kept = [...skills.skip(1), 'skill-32'];
      expect(sent.single, [
        [...kept.map((name) => '@skill:$name'), 'Keep this'].join(' '),
        ...kept,
      ]);
    },
  );

  testWidgets(
    'send uses full prompt, prevents double taps and stays dismissed',
    (tester) async {
      final sent = <String>[];
      final gate = Completer<void>();
      await tester.pumpWidget(
        fixture.app(
          composer(
            onSend: (text, attachments, _) {
              sent.add(text);
              expect(attachments, isEmpty);
              return gate.future;
            },
          ),
        ),
      );
      await tester.pumpAndSettle();
      // Invoke twice before the next frame, as two fast touches can do.
      final onTap = tester
          .widget<SuggestionChips>(find.byType(SuggestionChips))
          .onSelect;
      onTap(sendSuggestion);
      onTap(sendSuggestion);
      await tester.pump();
      expect(sent, [sendSuggestion.prompt]);
      expect(find.byType(SuggestionChips), findsNothing);
      await tester.enterText(find.byType(TextField), 'A new draft');
      gate.complete();
      await tester.pumpAndSettle();
      expect(
        tester.widget<TextField>(find.byType(TextField)).controller!.text,
        'A new draft',
      );
      await tester.enterText(find.byType(TextField), '');
      expect(find.byType(SuggestionChips), findsNothing);
    },
  );

  testWidgets(
    'draft only fills input, focuses keyboard and places caret at end',
    (tester) async {
      var calls = 0;
      await tester.pumpWidget(
        fixture.app(
          composer(
            onSend: (_, _, _) async {
              calls++;
            },
          ),
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.text(draftSuggestion.label));
      await tester.pumpAndSettle();
      final field = tester.widget<TextField>(find.byType(TextField));
      expect(field.controller!.text, draftSuggestion.prompt);
      expect(
        field.controller!.selection.baseOffset,
        draftSuggestion.prompt.length,
      );
      expect(field.focusNode!.hasFocus, isTrue);
      expect(calls, 0);
      expect(find.byType(SuggestionChips), findsNothing);
    },
  );

  for (final newerDraft in [false, true]) {
    testWidgets(
      'failed send restores prompt without erasing newer text ($newerDraft)',
      (tester) async {
        final gate = Completer<void>();
        await tester.pumpWidget(
          fixture.app(composer(onSend: (_, _, _) => gate.future)),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.text(sendSuggestion.label));
        await tester.pump();
        if (newerDraft) {
          await tester.enterText(find.byType(TextField), 'Keep this');
        }
        gate.completeError(StateError('offline'));
        await tester.pumpAndSettle();
        final field = tester.widget<TextField>(find.byType(TextField));
        expect(
          field.controller!.text,
          newerDraft ? 'Keep this' : sendSuggestion.prompt,
        );
        expect(find.byType(SuggestionChips), findsNothing);
      },
    );
  }

  testWidgets('late failure never restores a prompt into another session', (
    tester,
  ) async {
    final gate = Completer<void>();
    await tester.pumpWidget(
      fixture.app(composer(onSend: (_, _, _) => gate.future)),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text(sendSuggestion.label));
    await tester.pump();
    await tester.pumpWidget(fixture.app(composer(sessionKey: 's2')));
    gate.completeError(StateError('offline'));
    await tester.pumpAndSettle();
    expect(
      tester.widget<TextField>(find.byType(TextField)).controller!.text,
      isEmpty,
    );
    expect(find.byType(SuggestionChips), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('late completion after unmount is harmless', (tester) async {
    final gate = Completer<void>();
    await tester.pumpWidget(
      fixture.app(composer(onSend: (_, _, _) => gate.future)),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text(sendSuggestion.label));
    await tester.pumpWidget(const SizedBox());
    gate.completeError(StateError('offline'));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
  });

  testWidgets('draft, busy, upload and attachment hide suggestions', (
    tester,
  ) async {
    final uploaded = Completer<List<Resource>>();
    final slot = ComposerResourceSlot(
      mentionSection:
          (_, {required query, required projectId, required onPick}) =>
              const SizedBox(),
      pickAndUpload: (_, {required projectId}) => uploaded.future,
    );
    await tester.pumpWidget(fixture.app(composer(resources: slot)));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField), ' ');
    await tester.pump();
    expect(find.byType(SuggestionChips), findsNothing);
    await tester.enterText(find.byType(TextField), '');
    await tester.pump();
    expect(find.byType(SuggestionChips), findsOneWidget);
    await tester.pumpWidget(fixture.app(composer(busy: true, resources: slot)));
    expect(find.byType(SuggestionChips), findsNothing);
    await tester.pumpWidget(fixture.app(composer(resources: slot)));
    await tester.tap(find.byIcon(Icons.add));
    await tester.pumpAndSettle();
    await tester.tap(find.byIcon(Icons.upload_outlined));
    await tester.pump(const Duration(milliseconds: 400));
    expect(find.byType(SuggestionChips), findsNothing);
    uploaded.complete([
      Resource.fromJson({'id': 'asset', 'name': 'notes.txt'}),
    ]);
    await tester.pumpAndSettle();
    expect(find.text('notes.txt'), findsOneWidget);
    expect(find.byType(SuggestionChips), findsNothing);
  });

  for (final width in [320.0, 390.0, 430.0]) {
    for (final brightness in Brightness.values) {
      for (final language in ['zh-CN', 'en-US']) {
        testWidgets(
          'native layout $width $brightness $language with keyboard and large text',
          (tester) async {
            tester.view.physicalSize = Size(width, 844);
            tester.view.devicePixelRatio = 1;
            addTearDown(tester.view.resetPhysicalSize);
            addTearDown(tester.view.resetDevicePixelRatio);
            addTearDown(tester.view.resetViewInsets);
            fixture.container.read(i18nProvider.notifier).setLanguage(language);
            final suggestions = language == 'zh-CN'
                ? layoutSuggestions
                : SuggestionsPart(
                    id: 'english',
                    items: [
                      NextStepSuggestion(
                        label: 'Adjust the daily briefing topics',
                        prompt: sendSuggestion.prompt,
                        mode: SuggestionMode.send,
                      ),
                      NextStepSuggestion(
                        label: 'Switch to the concise notification format',
                        prompt: draftSuggestion.prompt,
                        mode: SuggestionMode.draft,
                      ),
                      const NextStepSuggestion(
                        label: 'Change the daily delivery time',
                        prompt: 'Check the mobile layout.',
                        mode: SuggestionMode.send,
                      ),
                    ],
                  );
            fixture.api.messages = [
              answer(parts: [suggestions]),
            ];
            await tester.pumpWidget(
              fixture.app(
                const ChatScreen(sessionId: 's1'),
                brightness: brightness,
                scale: 1.5,
              ),
            );
            await tester.pumpAndSettle();
            final row = find.byType(SuggestionChips);
            final buttons = find.descendant(
              of: row,
              matching: find.byType(OutlinedButton),
            );
            expect(buttons, findsNWidgets(3));
            expect(
              tester.getSize(buttons.first).height,
              greaterThanOrEqualTo(44),
            );
            expect(
              tester.getBottomLeft(row).dy,
              lessThan(tester.getTopLeft(find.byType(TextField)).dy),
            );
            final semantics = tester.ensureSemantics();
            final label = suggestions.items.first.label;
            expect(
              find.bySemanticsLabel(
                language == 'zh-CN' ? '发送建议：$label' : 'Send suggestion: $label',
              ),
              findsOneWidget,
            );
            semantics.dispose();
            expect(
              find.descendant(of: row, matching: find.byType(Icon)),
              findsNothing,
            );
            final input = tester.getRect(
              find
                  .ancestor(
                    of: find.byType(TextField),
                    matching: find.byType(DecoratedBox),
                  )
                  .first,
            );
            expect(
              tester.getRect(buttons.first).left,
              closeTo(input.left, 0.1),
            );
            expect(
              tester.getRect(buttons.last).right,
              closeTo(input.right, 0.1),
            );
            final first = tester.getSize(buttons.first);
            for (var i = 0; i < 3; i++) {
              final button = buttons.at(i);
              expect(button.hitTestable(), findsOneWidget);
              expect(tester.getSize(button), first);
              final label = find.text(suggestions.items[i].label);
              final paragraph = tester.renderObject<RenderParagraph>(label);
              expect(paragraph.didExceedMaxLines, isFalse);
              final bounds = tester.getRect(button);
              final textBounds = tester.getRect(label);
              expect(textBounds.left, greaterThanOrEqualTo(bounds.left));
              expect(textBounds.right, lessThanOrEqualTo(bounds.right));
              expect(textBounds.bottom, lessThanOrEqualTo(bounds.bottom));
            }
            // Keyboard changes the viewport while the empty input has focus.
            await tester.showKeyboard(find.byType(TextField));
            tester.view.viewInsets = const FakeViewPadding(bottom: 300);
            await tester.pumpAndSettle();
            expect(
              tester.getBottomLeft(find.byType(Composer)).dy,
              lessThanOrEqualTo(544),
            );
            expect(find.byType(SuggestionChips), findsOneWidget);
            final field = find.byType(TextField);
            expect(field.hitTestable(), findsOneWidget);
            final dock = find
                .ancestor(of: row, matching: find.byType(SingleChildScrollView))
                .first;
            final visible = tester.getRect(dock);
            expect(
              visible.bottom,
              lessThanOrEqualTo(tester.getTopLeft(field).dy),
            );
            final position = Scrollable.of(
              tester.element(row),
              axis: Axis.vertical,
            ).position;
            if (position.maxScrollExtent > 0) {
              final inputBeforeScroll = tester.getRect(field);
              await tester.dragFrom(
                visible.center,
                Offset(0, -tester.getSize(row).height),
              );
              await tester.pumpAndSettle();
              expect(position.extentAfter, closeTo(0, 0.1));
              expect(tester.getRect(field), inputBeforeScroll);
              expect(fixture.api.sends, isEmpty);
            }
            final draftButton = tester
                .getRect(buttons.at(1))
                .intersect(visible);
            expect(draftButton.height, greaterThanOrEqualTo(44));
            await tester.tapAt(draftButton.center);
            await tester.pumpAndSettle();
            expect(
              tester.widget<TextField>(field).controller!.text,
              suggestions.items[1].prompt,
            );
            expect(fixture.api.sends, isEmpty);
            expect(tester.takeException(), isNull);
          },
        );
      }
    }
  }
}
