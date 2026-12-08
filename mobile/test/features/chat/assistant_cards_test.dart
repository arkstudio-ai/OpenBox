import 'dart:async';
import 'dart:convert';

import 'package:bossip_mobile/features/chat/api/assistant_api.dart';
import 'package:bossip_mobile/features/chat/api/chat_api.dart';
import 'package:bossip_mobile/features/chat/assistant_screen.dart';
import 'package:bossip_mobile/features/chat/utils/task_receipt.dart';
import 'package:bossip_mobile/features/chat/widgets/assistant_notification_target.dart';
import 'package:bossip_mobile/features/chat/widgets/assistant_report.dart';
import 'package:bossip_mobile/features/chat/widgets/assistant_requests.dart';
import 'package:bossip_mobile/features/chat/widgets/assistant_task_receipts.dart';
import 'package:bossip_mobile/features/chat/widgets/assistant_tasks.dart';
import 'package:bossip_mobile/features/chat/widgets/cards/question_dock.dart';
import 'package:bossip_mobile/shared/appearance/tokens.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/interaction.dart';
import 'package:bossip_mobile/shared/models/message_part.dart';
import 'package:bossip_mobile/shared/widgets/toast.dart';
import 'package:bossip_mobile/shared/ws/ws_client.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'assistant_fixture.dart';

final binding = {
  'assistant_session_id': 'main',
  'workspace_id': scope.workspaceId,
  'request_revision': List.filled(64, 'a').join(),
  'options_hash': List.filled(64, 'b').join(),
};

/// What `GET /api/assistant/requests?kind=question` lists: a question and a
/// Task's approval card, which is a question too
/// (docs/plans/durable-approvals.md).
final _requests = <Map<String, dynamic>>[
  {
    'id': 'question',
    'session_id': 'execution',
    'assistant': binding,
    'task_title': 'Campaign plan',
    'project_name': 'Project Orchard',
    'questions': [
      {
        'question': 'Which audience?',
        'options': [
          {'label': 'Existing customers'},
        ],
        'custom': false,
      },
    ],
  },
  {
    'id': 'approval',
    'session_id': 'execution',
    'assistant': binding,
    'task_title': 'Release check',
    'project_name': 'Project Orchard',
    'questions': [
      {
        'question': 'Run this command?',
        'custom': false,
        'options': [
          {'label': 'Allow once'},
          {'label': 'Always allow'},
          {'label': 'Deny'},
        ],
        'detail': {
          'kind': 'approval',
          'present': 'sheet',
          'options': [
            {'id': 'once'},
            {'id': 'always'},
            {'id': 'reject', 'role': 'cancel'},
          ],
          'tool': 'shell',
          'patterns': ['test-command'],
          'always': ['test-command *'],
          'input': {'command': 'test-command'},
          'live_deadline': null,
        },
      },
    ],
  },
];

/// The submit button of the question card that offers [option].
Finder _confirmFor(String option) => find.descendant(
  of: find.ancestor(of: find.text(option), matching: find.byType(QuestionDock)),
  matching: find.widgetWithText(FilledButton, 'Confirm'),
);

class _RequestsApi extends TestApi {
  bool assetUnavailable = false;
  @override
  Future<Map<String, dynamic>> resultTarget(String id) async {
    if (revoked) throw StateError('Source permission revoked');
    final value = await task('task');
    return {
      'task': value.data,
      'result': {...value.result, 'result_id': id, 'outcome': 'aborted'},
    };
  }

  @override
  Future<AssistantSnapshot> snapshot({String? taskCursor}) async {
    final value = await super.snapshot(taskCursor: taskCursor);
    if (assetUnavailable) {
      value.tasks.first.data['latest_submission'] = {
        'state': 'canceled',
        'disposition': 'canceled',
        'delivery': 'steer',
        'error': {'code': 'ASSISTANT_ASSET_UNAVAILABLE'},
      };
    }
    return value;
  }

  bool revoked = false;
  Completer<void>? holdNextResult;
  final resultReads = <({int offset, String? version})>[];
  Completer<void>? holdNextRequests;
  int questionReads = 0;
  @override
  Future<Map<String, dynamic>> requests({String? cursor}) async {
    final hold = holdNextRequests;
    questionReads++;
    holdNextRequests = null;
    final value = <String, dynamic>{
      'items': [
        for (final item in _requests)
          if (!replies.any((r) => r['id'] == item['id'])) item,
      ],
      'receipts': [
        for (final r in replies)
          {
            'command_id': 'reply-${r['id']}',
            'state': 'accepted',
            'session_id': 'execution',
          },
      ],
    };
    await hold?.future;
    return value;
  }

  @override
  Future<Map<String, dynamic>> result(
    String id, {
    int offset = 0,
    String? version,
  }) async {
    resultReads.add((offset: offset, version: version));
    final denied = revoked;
    final hold = holdNextResult;
    holdNextResult = null;
    await hold?.future;
    if (denied) throw StateError('Source permission revoked');
    return {
      'offset': offset,
      'next_offset': offset == 0 ? 8000 : null,
      'source_version': 'version-one',
      'sources': [
        {
          'text': offset == 0
              ? '```text\nsource body\n```'
              : 'Second verified page',
        },
      ],
    };
  }
}

class _LegacyApi extends ChatApi {
  _LegacyApi() : super(Dio());
  @override
  Future<List<QuestionRequest>> listQuestions() async => [];
  @override
  Future<void> replyQuestion(
    String id,
    List<List<String>> answers, {
    List<List<String>>? attachments,
  }) async => throw StateError('Assistant question used unversioned reply');
  @override
  Future<QuestionRequest> saveQuestionDraft(
    String id,
    List<QuestionDraftAnswer> draft,
    int revision,
  ) async => QuestionRequest(
    id: id,
    sessionId: 'execution',
    questions: const [QuestionItem(question: 'Which audience?')],
    draft: draft,
    draftRevision: revision + 1,
  );
}

ToolPart receiptPart({
  String tool = 'tasks.submit',
  String status = 'completed',
  String? output,
}) =>
    MessagePart.fromJson({
          'type': 'tool',
          'id': 'receipt-part',
          'tool': tool,
          'status': status,
          'output':
              output ??
              jsonEncode({
                'task_id': 'task',
                'command_id': 'original-command',
                'state': 'accepted',
              }),
        })
        as ToolPart;

Future<Fixture> _mount(
  WidgetTester tester,
  Widget child, {
  _RequestsApi? server,
}) async {
  final f = (await tester.runAsync(() async {
    SharedPreferences.setMockInitialValues({});
    final prefs = await SharedPreferences.getInstance();
    final bundle = await I18nBundle.load();
    final fixture = Fixture(
      prefs,
      server: server,
      legacy: _LegacyApi(),
      i18n: I18nState(language: 'en-US', bundle: bundle),
    );
    await fixture.ready();
    return fixture;
  }))!;
  addTearDown(f.close);
  await tester.pumpWidget(
    UncontrolledProviderScope(
      container: f.container,
      child: MaterialApp(
        theme: ThemeData(
          extensions: [
            BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
          ],
        ),
        home: Scaffold(body: child),
      ),
    ),
  );
  await tester.pumpAndSettle();
  return f;
}

Future<void> _unmount(WidgetTester tester, Fixture f) async {
  await tester.pumpWidget(const SizedBox.shrink());
  f.close();
  await tester.pump(const Duration(milliseconds: 1));
}

void main() {
  for (final empty in [false, true]) {
    testWidgets(
      'delegated cards are answered in My tasks, never inside the assistant conversation (empty=$empty)',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);
        final api = _RequestsApi();
        if (empty) {
          api.newest.clear();
          api.stored.clear();
        }
        final f = await _mount(
          tester,
          const Column(
            children: [
              AssistantTasksButton(scope: scope),
              Expanded(child: AssistantScreen(scope: scope)),
            ],
          ),
          server: api,
        );
        // Waiting cards no longer sit at the foot of the conversation
        // (BIP-03, 2026-11-25); My tasks is where they are answered.
        expect(find.byType(AssistantRequests), findsNothing);
        expect(find.text('Which audience?'), findsNothing);
        await tester.tap(find.byKey(const ValueKey('assistant-tasks-button')));
        await tester.pumpAndSettle();
        expect(find.byType(AssistantRequests), findsOneWidget);
        expect(find.text('Which audience?'), findsOneWidget);
        await tester.ensureVisible(find.text('Existing customers'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Existing customers'));
        await tester.pumpAndSettle();
        final confirm = _confirmFor('Existing customers');
        await tester.ensureVisible(confirm);
        await tester.pumpAndSettle();
        await tester.tap(confirm);
        await tester.pumpAndSettle();
        expect(
          api.replies.single['expected_request_revision'],
          binding['request_revision'],
        );
        expect(api.replies.single['answers'], [
          ['Existing customers'],
        ]);
        expect(find.text('Which audience?'), findsNothing);
        await tester.tap(find.byTooltip('Close'));
        await tester.pumpAndSettle();
        expect(find.byType(AssistantRequests), findsNothing);
        expect(tester.takeException(), isNull);
        await _unmount(tester, f);
      },
    );
  }

  testWidgets(
    'a card change during an in-flight read is refreshed immediately',
    (tester) async {
      final api = _RequestsApi();
      final f = await _mount(
        tester,
        const SingleChildScrollView(child: AssistantRequests(scope: scope)),
        server: api,
      );
      expect(find.text('Which audience?'), findsOneWidget);
      final hold = Completer<void>();
      api.holdNextRequests = hold;
      f.ws.frames.add(const WsEvent('question.asked', {}));
      await tester.pump();
      final reads = api.questionReads;
      api.replies.add({'id': 'question'});
      f.ws.frames.add(const WsEvent('question.replied', {}));
      await tester.pump();
      hold.complete();
      await tester.pumpAndSettle();
      expect(api.questionReads, greaterThan(reads));
      expect(find.text('Which audience?'), findsNothing);
      expect(find.text('1 things need you'), findsOneWidget);
      expect(tester.takeException(), isNull);
      await _unmount(tester, f);
    },
  );

  testWidgets(
    'notification selects the original result and hides it after revocation',
    (tester) async {
      final api = _RequestsApi();
      final f = await _mount(
        tester,
        const AssistantNotificationTarget(
          scope: scope,
          taskId: 'task',
          resultId: 'old-result',
        ),
        server: api,
      );
      expect(find.text('You opened this from a notification'), findsOneWidget);
      expect(find.text('Original task'), findsOneWidget);
      // The selected result is an older run: say so, never by its id.
      expect(
        find.text(
          'This is the result from the notification; there has been newer progress since.',
        ),
        findsOneWidget,
      );
      expect(find.textContaining('old-result'), findsNothing);
      api.revoked = true;
      await f.controller.refresh();
      await tester.pumpAndSettle();
      expect(find.text('Original task'), findsNothing);
      expect(find.text("That didn't work — please try again."), findsOneWidget);
      expect(tester.takeException(), isNull);
      await _unmount(tester, f);
    },
  );
  testWidgets('unavailable attachment is not displayed as accepted steering', (
    tester,
  ) async {
    final f = await _mount(
      tester,
      SingleChildScrollView(
        child: AssistantTaskReceipts(
          scope: scope,
          parts: [receiptPart(tool: 'assets.attach')],
        ),
      ),
      server: _RequestsApi()..assetUnavailable = true,
    );
    expect(
      find.text(
        "The attachment is no longer available, so that update didn't run. Please pick the file again.",
      ),
      findsOneWidget,
    );
    expect(find.textContaining('accepted'), findsNothing);
    await _unmount(tester, f);
  });
  test('only a completed canonical write receipt can expose task actions', () {
    for (final entry in const {
      'continue': 'accepted',
      'complete': 'completed',
      'needs_decision': 'needs_decision',
    }.entries) {
      expect(
        taskReceipt(
          receiptPart(
            tool: 'tasks.next_step',
            output: jsonEncode({
              'task_id': 'task',
              'command_id': 'original-command',
              'decision': entry.key,
              'state': entry.value,
            }),
          ),
        ),
        (taskId: 'task', commandId: 'original-command'),
      );
    }
    expect(taskReceipt(receiptPart(tool: 'tasks.next_step')), isNull);
    expect(taskReceipt(receiptPart(tool: 'schedules.run')), (
      taskId: 'task',
      commandId: 'original-command',
    ));
    expect(taskReceipt(receiptPart(tool: 'assets.attach')), (
      taskId: 'task',
      commandId: 'original-command',
    ));
    expect(taskReceipt(receiptPart()), (
      taskId: 'task',
      commandId: 'original-command',
    ));
    for (final part in [
      receiptPart(tool: 'mcp.tasks.submit'),
      receiptPart(tool: 'assets.list'),
      receiptPart(tool: 'schedules.create'),
      receiptPart(status: 'running'),
      receiptPart(status: 'error'),
      receiptPart(output: 'prose task_id=task'),
      receiptPart(
        output: '{"task_id":"task","command_id":"cmd","state":"failed"}',
      ),
      const TextPart(
        id: 'text',
        text: '{"task_id":"task","command_id":"cmd","state":"accepted"}',
      ),
    ]) {
      expect(taskReceipt(part), isNull);
    }
  });

  testWidgets(
    'task receipt retains its identity while the live task advances; resume waits for pause',
    (tester) async {
      final f = await _mount(
        tester,
        SingleChildScrollView(
          child: AssistantTaskReceipts(
            scope: scope,
            // The same task changed twice in one turn: still one card.
            parts: [
              receiptPart(),
              receiptPart(
                tool: 'tasks.followup',
                output: jsonEncode({
                  'task_id': 'task',
                  'command_id': 'second-command',
                  'state': 'accepted',
                }),
              ),
            ],
          ),
        ),
      );
      expect(find.text('Original task'), findsOneWidget);
      for (final id in ['original-command', 'second-command', 'run-1']) {
        expect(find.textContaining(id), findsNothing);
      }
      f.api.taskDesired = 'paused';
      f.api.taskObserved = 'pausing';
      f.api.revision = 3;
      await tester.runAsync(f.controller.refresh);
      await tester.pumpAndSettle();
      expect(find.text('Stopped'), findsOneWidget);
      await tester.tap(find.byTooltip('More'));
      await tester.pumpAndSettle();
      // Resume waits until the task has actually paused.
      expect(find.text('Resume'), findsNothing);
      expect(find.text('Cancel task'), findsOneWidget);
      await tester.tapAt(const Offset(5, 5));
      await tester.pumpAndSettle();
      f.api.taskObserved = 'paused';
      await tester.runAsync(f.controller.refresh);
      await tester.pumpAndSettle();
      await tester.tap(find.byTooltip('More'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Resume').last);
      await tester.pumpAndSettle();
      expect(f.api.controls.single['expected_revision'], 3);
      expect(f.api.controls.single['action'], 'resume');
      expect(
        f.container.read(toastProvider).map((toast) => toast.text),
        contains('OK, carrying on.'),
      );
      expect(tester.takeException(), isNull);
      await _unmount(tester, f);
    },
  );

  for (final approval in [false, true]) {
    testWidgets(
      '${approval ? 'approval' : 'question'} card shows its target and submits the versioned reply from the main entry',
      (tester) async {
        final api = _RequestsApi();
        final f = await _mount(
          tester,
          const SingleChildScrollView(child: AssistantRequests(scope: scope)),
          server: api,
        );
        final source = approval
            ? '"Release check" needs your approval · Project Orchard'
            : '"Campaign plan" is asking you · Project Orchard';
        final option = approval ? 'Allow once' : 'Existing customers';
        // One attention card for both.
        expect(find.text('2 things need you'), findsOneWidget);
        expect(find.text(source), findsOneWidget);
        // The approval card says what would run and what Always allow keeps.
        expect(find.byKey(const Key('approval-card-detail')), findsOneWidget);
        expect(find.text('shell'), findsOneWidget);
        expect(find.textContaining('test-command *'), findsOneWidget);
        await tester.ensureVisible(find.text(option));
        await tester.pumpAndSettle();
        await tester.tap(find.text(option));
        await tester.pumpAndSettle();
        await tester.ensureVisible(_confirmFor(option));
        await tester.pumpAndSettle();
        await tester.tap(_confirmFor(option));
        await tester.pumpAndSettle();
        expect(
          api.replies.single['expected_request_revision'],
          binding['request_revision'],
        );
        expect(api.replies.single['source_ref'], {'kind': 'card'});
        expect(api.replies.single['id'], approval ? 'approval' : 'question');
        // Answered by option text, like any question.
        expect(api.replies.single['answers'], [
          [option],
        ]);
        // An accepted reply needs no line of its own, and receipts never
        // show their command ids.
        expect(find.text(source), findsNothing);
        expect(find.text('1 things need you'), findsOneWidget);
        expect(find.textContaining('Recent'), findsNothing);
        expect(find.textContaining('reply-'), findsNothing);
        expect(tester.takeException(), isNull);
        await _unmount(tester, f);
      },
    );
  }

  testWidgets('a delayed copy proof cannot override a newer source denial', (
    tester,
  ) async {
    final api = _RequestsApi();
    final writes = <Object?>[];
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      (call) async {
        if (call.method == 'Clipboard.setData') writes.add(call.arguments);
        return null;
      },
    );
    addTearDown(
      () => tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform,
        null,
      ),
    );
    final f = await _mount(
      tester,
      const SingleChildScrollView(
        child: AssistantFullResult(scope: scope, resultId: 'result'),
      ),
      server: api,
    );
    final hold = Completer<void>();
    api.holdNextResult = hold;
    await tester.tap(find.byIcon(Icons.copy_outlined));
    await tester.pump();
    api.revoked = true;
    await tester.tap(find.text('Keep reading'));
    await tester.pumpAndSettle();
    expect(find.byIcon(Icons.copy_outlined), findsNothing);
    hold.complete();
    await tester.pumpAndSettle();
    expect(writes, isEmpty);
    expect(api.resultReads, hasLength(3));
    expect(tester.takeException(), isNull);
    await _unmount(tester, f);
  });

  testWidgets(
    'report pagination rechecks loaded source pages and revoked content cannot be copied',
    (tester) async {
      final api = _RequestsApi();
      final writes = <Object?>[];
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform,
        (call) async {
          if (call.method == 'Clipboard.setData') writes.add(call.arguments);
          return null;
        },
      );
      addTearDown(
        () => tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
          SystemChannels.platform,
          null,
        ),
      );
      final f = await _mount(
        tester,
        const SingleChildScrollView(
          child: AssistantFullResult(scope: scope, resultId: 'result'),
        ),
        server: api,
      );
      await tester.tap(find.text('Keep reading'));
      await tester.pumpAndSettle();
      expect(api.resultReads, [
        (offset: 0, version: null),
        (offset: 0, version: 'version-one'),
        (offset: 8000, version: 'version-one'),
      ]);
      expect(find.text('Second verified page'), findsOneWidget);
      api.revoked = true;
      await tester.tap(find.byIcon(Icons.copy_outlined));
      await tester.pumpAndSettle();
      expect(writes, isEmpty);
      expect(find.text('Second verified page'), findsNothing);
      expect(tester.takeException(), isNull);
      await _unmount(tester, f);
    },
  );
}
