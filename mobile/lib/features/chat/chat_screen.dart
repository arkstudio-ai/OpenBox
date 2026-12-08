import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../shared/api/auth_store.dart';
import '../../shared/appearance/tokens.dart';
import '../../shared/appearance/type_scale.dart';
import '../../shared/i18n/i18n.dart';
import '../../shared/models/session.dart';
import '../../shared/router/paths.dart';
import '../../shared/widgets/toast.dart';
import 'api/chat_api.dart';
import 'state/chat_session_controller.dart';
import 'state/pending_store.dart';
import 'state/stream_store.dart';
import 'utils/suggestions.dart';
import 'utils/turn_view.dart';
import 'widgets/assistant_turn.dart';
import 'widgets/cards/permission_card.dart';
import 'widgets/cards/question_dock.dart';
import 'widgets/chat_flow.dart';
import 'widgets/composer/chat_composer_layout.dart';
import 'widgets/composer/composer.dart';
import 'widgets/composer/conversation_voice_input.dart';
import 'widgets/composer/resource_slot.dart';
import 'widgets/execution_effect_notice.dart';
import 'widgets/interruption_divider.dart';
import 'widgets/light_chat_scope.dart';
import 'widgets/run_error_notice.dart';
import 'widgets/task_room_banner.dart';
import 'widgets/turn_actions_sheet.dart';
import 'widgets/typing_row.dart';
import 'widgets/user_bubble.dart';

/// What a replacement input bar gets instead of the [Composer]: the run
/// state, the send and the stop, plus enough of the transcript to know
/// whether the person has spoken yet.
class ChatInputState {
  const ChatInputState({
    required this.busy,
    required this.onSend,
    required this.userTurns,
    required this.hasPendingInput,
    this.onStop,
    this.status,
    this.voiceInput,
    this.returned,
  });

  final Widget? voiceInput;

  /// Queued messages a Stop handed back (see [ComposerDraft.returned]).
  final ComposerDraft? returned;
  final bool busy;
  final Future<void> Function(String text, List<String> attachments) onSend;
  final VoidCallback? onStop;
  final SessionStatus? status;

  /// User messages in the transcript so far (the synthetic opener of a Light
  /// topic chat counts as one).
  final int userTurns;

  /// A question or permission card is waiting at the end of the transcript.
  final bool hasPendingInput;
}

typedef ChatInputBuilder =
    Widget Function(BuildContext context, ChatInputState state);

/// Live chat pane for one session (web `ChatRoute`): flow + pending prompts
/// + composer. The screen chrome (app bar/drawer) lives in the app shell.
class ChatScreen extends ConsumerStatefulWidget {
  const ChatScreen({
    super.key,
    required this.sessionId,
    this.resources,
    this.inputBuilder,
    this.draft,
    this.light = false,
    this.lightResultActions,
  });

  final String sessionId;

  /// Resource centre, handed down by the app layer (§分层: features never
  /// import each other, the composition layer wires them together).
  final ComposerResourceSlot? resources;

  /// Light 模式 (docs `4bb0d546:docs/LIGHT_MODE_PLAN.md` §4.4): a topic page supplies its
  /// own input bar in place of the composer, fed what the composer would be.
  final ChatInputBuilder? inputBuilder;
  final ComposerDraft? draft;

  /// Light skin for the transcript itself: tool traces fold to one line and
  /// tagged question cards use big chips (see [LightChatScope]).
  final bool light;

  /// Light: the actions under a finished result card (see [LightChatScope]).
  final LightResultActionsBuilder? lightResultActions;

  @override
  ConsumerState<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends ConsumerState<ChatScreen> {
  final _historyController = ScrollController();
  // In a task-linked conversation "stop" cancels the assistant's whole task
  // and may leave it waiting for the owner to confirm outcomes, so it asks
  // once, inline, before doing it.
  bool _confirmStop = false;
  // Said once per visit: "已进入「…」", so the switch from the assistant to a
  // task's room is felt, not just seen.
  bool _roomAnnounced = false;

  /// What the composer was last given from outside: the route's draft or
  /// what a Stop handed back, whichever came later.
  ComposerDraft? _draft;

  /// The latest Stop hand-back, for a replacement input bar.
  ComposerDraft? _returned;

  @override
  void initState() {
    super.initState();
    _draft = widget.draft;
    // A Stop that answered while this screen was closed.
    final held = ref.read(chatSessionProvider(sessionId));
    if (held.returned.isNotEmpty) _place(held.returned, held.returnedStops);
  }

  @override
  void didUpdateWidget(ChatScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.draft?.nonce != oldWidget.draft?.nonce) _draft = widget.draft;
  }

  /// Puts a Stop hand-back into the input once: it is taken from the session
  /// state, so reopening the conversation does not put it back again.
  void _place(List<ReturnedInput> inputs, int stops) {
    _draft = _returned = ComposerDraft.returned(
      inputs,
      Object.hash('returned', stops),
    );
    final controller = ref.read(chatSessionProvider(sessionId).notifier);
    // Not during build: the session state is the one this screen watches.
    WidgetsBinding.instance.addPostFrameCallback(
      (_) => controller.takeReturned(inputs),
    );
  }

  void _requestStop(Session? session) {
    if (session?.assistantManaged == true) {
      setState(() => _confirmStop = true);
      return;
    }
    ref.read(chatSessionProvider(sessionId).notifier).stop();
  }

  /// The user message the transcript opened on. Rows above it are history
  /// loaded by scrolling up, which [ChatFlow] lays out upwards from it so a
  /// page landing does not move the screen.
  String? _anchorId;

  String get sessionId => widget.sessionId;
  ComposerResourceSlot? get resources => widget.resources;

  @override
  void dispose() {
    _historyController.dispose();
    super.dispose();
  }

  /// How many rows sit above the opening row. The anchor is a user row
  /// because a user message always starts a row of its own, while an
  /// assistant turn at a page edge can absorb messages from the page before.
  int _olderCount(List<ChatRow> rows, {required bool canLoadOlder}) {
    final anchor = _anchorId;
    if (anchor != null) {
      final index = rows.indexWhere(
        (row) => row is UserRowData && row.message.id == anchor,
      );
      if (index >= 0) return index;
      _anchorId = null;
    }
    // Nothing older can arrive, so there is nothing to anchor against — and
    // rows above an anchor start out of view.
    if (!canLoadOlder) return 0;
    final index = rows.indexWhere((row) => row is UserRowData);
    if (index < 0) return 0;
    _anchorId = (rows[index] as UserRowData).message.id;
    return index;
  }

  @override
  Widget build(BuildContext context) {
    final sessionState = ref.watch(chatSessionProvider(sessionId));
    if (sessionState.session?.kind == 'assistant') {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) context.go(Paths.assistant);
      });
      return const Center(child: CircularProgressIndicator());
    }
    // Only this conversation's slice: watching the whole store rebuilt the
    // screen, and re-assembled every row, on a delta in any session.
    final messages = ref.watch(
      chatStreamProvider.select((s) => s.messagesOf(sessionId)),
    );
    // A conversation the personal assistant runs reads like any other chat
    // (V2); it only keeps its history as evidence: no regenerating, forking
    // or deleting turns.
    final protected = sessionState.session?.assistantManaged == true;
    final liveStatus = ref.watch(
      chatStreamProvider.select((s) => s.statusOf(sessionId)),
    );
    final retry = ref.watch(
      chatStreamProvider.select((s) => s.retryOf(sessionId)),
    );
    final runError = ref.watch(
      chatStreamProvider.select((s) => s.runErrorOf(sessionId)),
    );
    final pending = ref.watch(pendingProvider);
    final status = liveStatus ?? sessionState.session?.status;
    final busy = isBusyStatus(status);
    final currentUserId = ref.watch(authProvider).user?.id;
    final ownerId = sessionState.session?.userId;
    final readOnly =
        ownerId != null && currentUserId != null && ownerId != currentUserId;

    ref.listen(chatSessionProvider(sessionId), (previous, next) {
      if (next.returned.isEmpty ||
          identical(previous?.returned, next.returned)) {
        return;
      }
      setState(() => _place(next.returned, next.returnedStops));
    });
    final rows = buildChatRows(messages);
    final olderCount = _olderCount(rows, canLoadOlder: sessionState.hasMore);
    final permissions = pending.permissionsOf(sessionId);
    final questions = pending.questionsOf(sessionId);

    // Internal compaction requests must not force a reader back to the bottom.
    final lastUserId =
        rows.whereType<UserRowData>().lastOrNull?.message.id ?? '';

    // Only the conversation's newest task card takes edits (web parity).
    final lastTodoIndex = rows.lastIndexWhere(
      (r) => r is AssistantTurnData && r.todo != null,
    );

    VoidCallback? turnActions(AssistantTurnData row) =>
        busy || readOnly || row.lastReply == null
        ? null
        : () => showTurnActions(
            context,
            ref,
            sessionId: sessionId,
            turn: row,
            immutableHistory: protected,
            onRegenerate: (id) => ref
                .read(chatSessionProvider(sessionId).notifier)
                .regenerate(id),
          );

    final widgets = <Widget>[
      for (final (index, row) in rows.indexed)
        switch (row) {
          UserRowData(:final message) =>
            isInterruptionMarker(message.clientMessageId)
                ? InterruptionDivider(message: message)
                : UserBubble(message: message),
          AssistantTurnData() => GestureDetector(
            onLongPress: turnActions(row),
            child: AssistantTurn(
              turn: row,
              sessionId: sessionId,
              immutableHistory: protected,
              onActions: turnActions(row),
              canRetryAnalysis: !busy && !readOnly,
              streaming: busy && index == rows.length - 1,
              awaitingInput:
                  index == rows.length - 1 &&
                  (status == SessionStatus.waitingInput ||
                      status == SessionStatus.queued),
              retry: busy && index == rows.length - 1 ? retry : null,
              todoEditable:
                  index == lastTodoIndex &&
                  !readOnly &&
                  sessionState.session?.assistantManaged != true,
              onStop: busy && index == rows.length - 1
                  ? () => _requestStop(sessionState.session)
                  : null,
              onReview: () =>
                  context.push(Paths.workbench(sessionId, tab: 'review')),
              onRegenerate: (id) => ref
                  .read(chatSessionProvider(sessionId).notifier)
                  .regenerate(id),
              onDismiss: (id) =>
                  ref.read(chatSessionProvider(sessionId).notifier).dismiss(id),
            ),
          ),
        },
      if (busy && (rows.isEmpty || rows.last is UserRowData))
        TypingRow(retry: retry),
      // Keyed by request id (web `key={p.id}` / `key={q.id}`): without it a
      // card sliding into the slot a just-answered one left behind is updated
      // in place and inherits its state.
      for (final permission in permissions)
        PermissionCard(key: ValueKey(permission.id), request: permission),
      // At the end of the transcript, inside the scroller, because it reads as
      // the next turn in the conversation. It used to sit below the list as a
      // sibling of it, and a tall one — a segment approval carries three
      // scripts and their prompts — took the whole column: the list is an
      // Expanded, so it was free to shrink to nothing and the conversation
      // could not be scrolled at all while the run waited.
      for (final question in questions)
        QuestionDock(key: ValueKey(question.id), request: question),
      // A Light page's card is the whole prompt; the "agent is waiting"
      // line (and its cancel) is pro-chat furniture there.
      if (!readOnly &&
          ((status == SessionStatus.waitingInput && !widget.light) ||
              status == SessionStatus.queued))
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
          child: Wrap(
            spacing: 8,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [
              Text(
                ref
                    .watch(i18nProvider)
                    .t(
                      status == SessionStatus.waitingInput
                          ? 'chat:question.agentWaiting'
                          : 'chat:question.queued',
                    ),
              ),
              TextButton(
                onPressed: () => _requestStop(sessionState.session),
                child: Text(
                  ref.watch(i18nProvider).t('chat:question.cancelWaiting'),
                ),
              ),
            ],
          ),
        ),
    ];

    if (!_roomAnnounced && TaskRoomBanner.visible(sessionState.session)) {
      _roomAnnounced = true;
      final title = TaskRoomBanner.titleOf(sessionState.session!);
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted) return;
        ref
            .read(toastProvider.notifier)
            .info(
              ref
                  .read(i18nProvider)
                  .t('chat:room.entered', vars: {'title': title}),
            );
      });
    }
    final body = ChatComposerLayout(
      header: TaskRoomBanner(
        session: sessionState.session,
        onBack: () => context.go(Paths.assistant),
      ),
      history: sessionState.loading && messages.isEmpty
          ? const Center(child: CircularProgressIndicator(strokeWidth: 2))
          : sessionState.failed && messages.isEmpty
          ? _ErrorState(sessionId: sessionId)
          : ChatFlow(
              key: ValueKey(sessionId),
              rows: widgets,
              olderCount: olderCount,
              forceScrollToken: lastUserId,
              controller: _historyController,
              onNearTop: sessionState.hasMore
                  ? () => ref
                        .read(chatSessionProvider(sessionId).notifier)
                        .loadOlder()
                  : null,
              // The first row's first message: the row widgets are new
              // on every delta, the message they start with is not.
              topKey: switch (rows.firstOrNull) {
                UserRowData(:final message) => message.id,
                AssistantTurnData(:final messages) => messages.firstOrNull?.id,
                null => null,
              },
              loadingOlder: sessionState.hasMore && sessionState.loadingOlder,
            ),
      notices: [
        // One line, and it must survive until the next send, so it stays
        // above the composer rather than scrolling away with the transcript.
        if (runError != null)
          RunErrorNotice(
            message: runError,
            onDismiss: () =>
                ref.read(chatStreamProvider.notifier).clearRunError(sessionId),
          ),
        if (_confirmStop && busy)
          StopTaskNotice(
            onConfirm: () {
              setState(() => _confirmStop = false);
              ref.read(chatSessionProvider(sessionId).notifier).stop();
            },
            onKeep: () => setState(() => _confirmStop = false),
          ),
        ExecutionEffectNotice(
          sessionId: sessionId,
          session: sessionState.session,
          onAcknowledged: () => ref
              .read(chatSessionProvider(sessionId).notifier)
              .refreshSession(),
        ),
      ],
      composer: SafeArea(
        top: false,
        child: readOnly
            ? Container(
                width: double.infinity,
                padding: const EdgeInsets.fromLTRB(20, 12, 20, 14),
                decoration: BoxDecoration(
                  border: Border(top: BorderSide(color: context.tokens.hair)),
                ),
                child: Text(
                  ref.watch(i18nProvider).t('workspace:readOnlySession'),
                  textAlign: TextAlign.center,
                  style: TextStyle(
                    fontSize: FontSizes.sm,
                    color: context.tokens.n600,
                  ),
                ),
              )
            : widget.inputBuilder != null
            ? widget.inputBuilder!(
                context,
                ChatInputState(
                  busy: busy,
                  status: status,
                  returned: _returned,
                  userTurns: rows.whereType<UserRowData>().length,
                  hasPendingInput:
                      permissions.isNotEmpty || questions.isNotEmpty,
                  voiceInput: conversationVoiceInput(
                    ref,
                    sessionKey: sessionId,
                    disabled: busy,
                  ),
                  onSend: (text, attachments) => ref
                      .read(chatSessionProvider(sessionId).notifier)
                      .send(text, attachments: attachments),
                  onStop: busy
                      ? () => ref
                            .read(chatSessionProvider(sessionId).notifier)
                            .stop()
                      : null,
                ),
              )
            : Composer(
                key: ValueKey(sessionId),
                sessionKey: sessionId,
                voiceInput: conversationVoiceInput(
                  ref,
                  sessionKey: sessionId,
                  disabled: busy,
                ),
                session: sessionState.session,
                busy: busy,
                resources: resources,
                historyController: _historyController,
                draft: _draft,
                suggestions: latestSuggestions(
                  rows,
                  status,
                  readOnly: readOnly,
                  hasRunError: runError != null,
                  hasPendingInput:
                      permissions.isNotEmpty || questions.isNotEmpty,
                ),
                onSend: (text, attachments, selectedSkills) => ref
                    .read(chatSessionProvider(sessionId).notifier)
                    .send(
                      text,
                      attachments: attachments,
                      selectedSkills: selectedSkills,
                    ),
                onStop: busy ? () => _requestStop(sessionState.session) : null,
              ),
      ),
    );
    return widget.light
        ? LightChatScope(resultActions: widget.lightResultActions, child: body)
        : body;
  }
}

/// Snapshot fetch failed with nothing cached — error text + retry
/// (was a silent blank screen when the backend was unreachable).
class _ErrorState extends ConsumerWidget {
  const _ErrorState({required this.sessionId});

  final String sessionId;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    return Center(
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Text(
            i18n.t('common:state.error'),
            style: TextStyle(fontSize: FontSizes.base, color: t.n700),
          ),
          const SizedBox(height: 4),
          Text(
            i18n.t('errors:network'),
            style: TextStyle(fontSize: FontSizes.sm, color: t.n500),
          ),
          const SizedBox(height: 14),
          OutlinedButton(
            onPressed: () =>
                ref.read(chatSessionProvider(sessionId).notifier).reload(),
            style: OutlinedButton.styleFrom(
              side: BorderSide(color: t.hair),
              foregroundColor: t.ink,
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(Radii.full),
              ),
            ),
            child: Text(
              i18n.t('common:action.retry'),
              style: const TextStyle(fontSize: FontSizes.sm),
            ),
          ),
        ],
      ),
    );
  }
}
