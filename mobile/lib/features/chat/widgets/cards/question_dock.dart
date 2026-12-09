import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../../shared/api/api_error.dart';
import '../../../../shared/api/providers.dart';
import '../../../../shared/appearance/tokens.dart';
import '../../../../shared/appearance/type_scale.dart';
import '../../../../shared/events/bus.dart';
import '../../../../shared/i18n/i18n.dart';
import '../../../../shared/models/interaction.dart';
import '../../../../shared/models/json.dart';
import '../../../../shared/widgets/toast.dart';
import '../../../onboarding/state/onboarding_store.dart';
import '../../../onboarding/widgets/first_seen_hint.dart';
import '../../api/assistant_reply.dart';
import '../../api/chat_api.dart';
import '../../cards/card_registry.dart';
import '../../cards/server_card.dart';
import '../../state/pending_store.dart';
import '../../state/question_draft.dart';
import '../../state/question_fold.dart';
import '../composer/conversation_voice_input.dart';
import 'desktop_takeover_detail.dart';
import 'folded_question_row.dart';
import 'light_example_card.dart';
import 'light_question_card.dart';
import 'question_resources.dart';
import 'video_approval_detail.dart';

/// Blocking question prompt at the end of the transcript (web `QuestionDock`):
/// answers post as one label-array per question, in order.
///
/// Everything that has to survive a rebuild lives in [questionDraftProvider],
/// not here: this card sits in a lazy list, so its element is discarded the
/// moment the rows above it change length or it scrolls out of view.
class QuestionDock extends ConsumerStatefulWidget {
  const QuestionDock({super.key, required this.request});

  final QuestionRequest request;

  @override
  ConsumerState<QuestionDock> createState() => _QuestionDockState();
}

class _QuestionDockState extends ConsumerState<QuestionDock> {
  late final List<TextEditingController> _custom;
  String? _submitError;
  bool _folding = false;

  int get _count => widget.request.questions.length;

  @override
  void initState() {
    super.initState();
    // Seeded from the draft so a card rebuilt after being scrolled away comes
    // back with what was already typed in it.
    final draft = ref
        .read(questionDraftProvider.notifier)
        .of(widget.request.id, _count);
    _custom = [
      for (final text in draft.custom)
        TextEditingController(text: text)
          ..selection = TextSelection.collapsed(offset: text.length),
    ];
  }

  @override
  void dispose() {
    for (final controller in _custom) {
      controller.dispose();
    }
    super.dispose();
  }

  Future<void> _submit(QuestionDraft draft) async {
    if (!draft.complete || draft.submitting || draft.transferring) return;
    await _resolve(draft.answers, attachments: draft.attachmentIds);
  }

  Future<void> _resolve(
    List<List<String>>? answers, {
    List<List<String>>? attachments,
  }) => _resolver()(answers, attachments: attachments);

  /// The reply, with everything it needs read now. A transcript row arriving
  /// destroys this element, and `ref` is unusable afterwards: that is what
  /// left an answered card on screen — the reply landed, the agent moved on,
  /// and the card that could no longer be dismissed took every further tap.
  /// So nothing is read after an await, including the one a confirmation
  /// dialog is ([_reject]).
  Future<void> Function(
    List<List<String>>? answers, {
    List<List<String>>? attachments,
  })
  _resolver() {
    final request = widget.request;
    final count = _count;
    final auth = ref.read(authSessionProvider);
    final workspace = ref.read(workspaceScopeProvider);
    final userId = auth.userId;
    final workspaceId = workspace.currentId;
    bool current() =>
        auth.userId == userId && workspace.currentId == workspaceId;
    final drafts = ref.read(questionDraftProvider.notifier);
    final folds = ref.read(questionFoldProvider.notifier);
    final api = ref.read(chatApiProvider);
    final pending = ref.read(pendingProvider.notifier);
    final toast = ref.read(toastProvider.notifier);
    final i18n = ref.read(i18nProvider);
    final events = ref.read(appEventBusProvider);
    final service = request.assistant == null
        ? null
        : ref.read(assistantReplyProvider);
    return (answers, {attachments}) async {
      if (drafts.of(request.id, count).submitting ||
          drafts.of(request.id, count).transferring) {
        return;
      }
      drafts.setSubmitting(request.id, true);
      if (mounted) setState(() => _submitError = null);
      try {
        if (service != null) {
          final receipt = await service.reply(
            id: request.id,
            binding: request.assistant!,
            answer: {
              'answers': ?answers,
              if (attachments?.any((row) => row.isNotEmpty) ?? false)
                'attachments': attachments,
            },
            reject: answers == null,
          );
          if (!current()) return;
          toast.info(i18n.t(replyStateKey(receipt['state'])));
        } else if (answers == null) {
          await api.rejectQuestion(request.id);
        } else {
          await api.replyQuestion(
            request.id,
            answers,
            attachments: attachments,
          );
        }
        if (!current()) return;
        // Do not wait for the WS `question.replied` event to take the card
        // away: the socket may be down while the app is backgrounded.
        pending.removeQuestion(request.id);
        folds.discard(request.id);
        events.emit('question.resolved', {'sessionId': request.sessionId});
      } catch (error) {
        if (!current()) return;
        final code = apiErrorOf(error)?.status;
        if (code == 404 || code == 410) {
          pending.removeQuestion(request.id);
          toast.error(i18n.t('chat:question.gone'));
          await pending.refreshQuestions();
        } else {
          final message = i18n.t(
            apiErrorOf(error)?.code == 'VIDEO_REVIEW_PRICE_CHANGED'
                ? 'chat:question.videoPriceChanged'
                : apiErrorOf(error)?.code == 'ASSISTANT_SEND_UNCERTAIN'
                ? 'chat:assistant.requests.replyUncertain'
                : code == 409
                ? 'chat:question.conflict'
                : 'chat:question.submitFailed',
          );
          if (mounted) setState(() => _submitError = message);
          toast.error(message);
          if (code == 409) await pending.refreshQuestions();
        }
      } finally {
        if (current()) drafts.setSubmitting(request.id, false);
      }
    };
  }

  /// 「跳过」 closes the question for good, and people tapped it only to get
  /// the card out of the way — so it says what it does first.
  Future<void> _reject() async {
    final resolve = _resolver();
    final i18n = ref.read(i18nProvider);
    final t = context.tokens;
    FocusScope.of(context).unfocus();
    final skip = await showDialog<bool>(
      context: context,
      builder: (dialog) => AlertDialog(
        backgroundColor: t.card,
        title: Text(
          i18n.t('light:card.skipConfirm.title'),
          style: TextStyle(fontSize: FontSizes.xl, color: t.ink),
        ),
        content: Text(
          i18n.t('light:card.skipConfirm.body'),
          style: TextStyle(fontSize: FontSizes.base, color: t.n700),
        ),
        actions: [
          TextButton(
            key: const Key('question-skip-cancel'),
            onPressed: () => Navigator.of(dialog).pop(false),
            child: Text(i18n.t('light:card.skipConfirm.cancel')),
          ),
          TextButton(
            key: const Key('question-skip-confirm'),
            onPressed: () => Navigator.of(dialog).pop(true),
            child: Text(i18n.t('light:card.skipConfirm.confirm')),
          ),
        ],
      ),
    );
    if (skip == true) await resolve(null);
  }

  /// 「稍后再说」: the card becomes one row and the server starts its expiry.
  /// Nothing is answered. Closing a card that is already put away is local.
  Future<void> _fold() async {
    final request = widget.request;
    final folds = ref.read(questionFoldProvider.notifier);
    FocusScope.of(context).unfocus();
    if (request.folded || ref.read(questionFoldProvider)[request.id] != null) {
      folds.setCollapsed(request.id, true);
      return;
    }
    if (_folding) return;
    final auth = ref.read(authSessionProvider);
    final workspace = ref.read(workspaceScopeProvider);
    final userId = auth.userId;
    final workspaceId = workspace.currentId;
    bool current() =>
        auth.userId == userId && workspace.currentId == workspaceId;
    final api = ref.read(chatApiProvider);
    final pending = ref.read(pendingProvider.notifier);
    final toast = ref.read(toastProvider.notifier);
    final i18n = ref.read(i18nProvider);
    setState(() => _folding = true);
    try {
      final folded = await api.foldQuestion(request.id);
      if (!current()) return;
      folds.fold(request.id, expiresAt: folded.expiresAt);
    } catch (error) {
      if (!current()) return;
      final code = apiErrorOf(error)?.status;
      if (code == 404 || code == 410) {
        pending.removeQuestion(request.id);
        toast.error(i18n.t('chat:question.gone'));
        await pending.refreshQuestions();
      } else {
        toast.error(i18n.t('light:card.foldFailed'));
      }
    } finally {
      if (mounted) setState(() => _folding = false);
    }
  }

  void _goTo(int page) {
    if (page < 0 || page >= _count) return;
    final drafts = ref.read(questionDraftProvider.notifier);
    if (drafts.of(widget.request.id, _count).submitting) return;
    FocusScope.of(context).unfocus();
    drafts.setPage(widget.request.id, _count, page);
  }

  void _completePage(int page) {
    final draft = ref
        .read(questionDraftProvider.notifier)
        .of(widget.request.id, _count);
    if (draft.answered(page) && page < _count - 1) _goTo(page + 1);
  }

  /// Light 模式 (docs `4bb0d546:docs/LIGHT_MODE_PLAN.md` §4.4): a single choice on a
  /// one-question card is the whole answer, so the tap sends it; on a longer
  /// card it turns the page as the pro chips do.
  Future<void> _pickLight(
    int index,
    QuestionItem question,
    String label,
    bool on,
  ) async {
    final drafts = ref.read(questionDraftProvider.notifier);
    drafts.toggle(
      widget.request.id,
      _count,
      index,
      label,
      multiple: question.multiple,
      on: on,
    );
    if (!on || question.multiple || question.allowAttachments) return;
    if (_count == 1) {
      await _submit(drafts.of(widget.request.id, _count));
    } else {
      _completePage(index);
    }
  }

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final draft =
        ref.watch(questionDraftProvider)[widget.request.id] ??
        QuestionDraft.empty(_count);
    final complete = draft.complete;
    if (_count == 0) return const SizedBox.shrink();
    final foldable = questionFoldable(widget.request);
    final fold = ref.watch(questionFoldProvider)[widget.request.id];
    if (foldable && (fold?.collapsed ?? widget.request.folded)) {
      return FoldedQuestionRow(
        key: ValueKey('${widget.request.id}:folded'),
        request: widget.request,
        expiresAt:
            fold?.expiresAt ??
            (widget.request.folded ? widget.request.expiresAt : null),
        onExpand: () => ref
            .read(questionFoldProvider.notifier)
            .setCollapsed(widget.request.id, false),
      );
    }
    final page = draft.page.clamp(0, _count - 1);
    final isLastPage = page == _count - 1;
    final canContinue = isLastPage ? complete : draft.answered(page);
    ref.listen(
      questionDraftProvider.select((drafts) => drafts[widget.request.id]),
      (_, next) {
        if (next == null) return;
        for (var i = 0; i < _custom.length; i++) {
          if (_custom[i].text != next.custom[i]) {
            _custom[i].value = TextEditingValue(
              text: next.custom[i],
              selection: TextSelection.collapsed(offset: next.custom[i].length),
            );
          }
        }
      },
    );
    // 挑样例 shows its pieces side by side; a tap on one is the whole answer.
    if (LightExampleCard.of(widget.request) case final card?) {
      final busy = draft.submitting || draft.transferring || _folding;
      return LightExampleCard(
        key: ValueKey('${widget.request.id}:example'),
        card: card,
        submitError: _submitError,
        onAnswer: busy
            ? null
            : (label) => _resolve([
                [label],
              ]),
      );
    }
    // A card the agent tagged for Light 模式 wears the big-chip skin.
    final question = widget.request.questions[page];
    if (question.detail?['light'] is Map<String, dynamic>) {
      final busy = draft.submitting || draft.transferring || _folding;
      return LightQuestionCard(
        key: ValueKey('${widget.request.id}:$page:light'),
        request: widget.request,
        page: page,
        draft: draft,
        custom: _custom[page],
        submitError: _submitError,
        onPick: busy
            ? null
            : (label, on) => _pickLight(page, question, label, on),
        onCustom: (text) => ref
            .read(questionDraftProvider.notifier)
            .write(widget.request.id, _count, page, text),
        onSubmit: canContinue && !busy
            ? () => isLastPage ? _submit(draft) : _completePage(page)
            : null,
        onReject: busy ? null : _reject,
        onLater: !foldable || busy ? null : _fold,
        showLater: foldable,
        onPage: _goTo,
      );
    }
    return Container(
      margin: const EdgeInsets.fromLTRB(12, 0, 12, 6),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: t.card,
        borderRadius: BorderRadius.circular(Radii.xl),
        border: Border.all(color: t.hair),
        boxShadow: const [
          BoxShadow(
            color: Color(0x14000000),
            blurRadius: 8,
            offset: Offset(0, 2),
          ),
        ],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          FirstSeenHint(
            guide: Guides.cardQuestion,
            title: i18n.t('onboarding:m2.cards.question.title'),
            body: i18n.t('onboarding:m2.cards.question.body'),
            compact: true,
          ),
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              if (_count > 1)
                Expanded(
                  child: TextButton.icon(
                    onPressed: draft.submitting || page == 0
                        ? null
                        : () => _goTo(page - 1),
                    style: TextButton.styleFrom(
                      minimumSize: const Size(0, 44),
                      padding: const EdgeInsets.symmetric(horizontal: 4),
                    ),
                    icon: const Icon(Icons.chevron_left, size: 18),
                    label: Text(
                      i18n.t('chat:question.previous'),
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                    ),
                  ),
                ),
              Semantics(
                liveRegion: true,
                label: i18n.t(
                  'chat:question.page',
                  vars: {'current': page + 1, 'count': _count},
                ),
                child: ExcludeSemantics(
                  child: Text(
                    '${page + 1}/$_count',
                    style: TextStyle(fontSize: FontSizes.sm, color: t.n600),
                  ),
                ),
              ),
              if (_count > 1)
                Expanded(
                  child: TextButton(
                    onPressed: draft.submitting || page == _count - 1
                        ? null
                        : () => _goTo(page + 1),
                    style: TextButton.styleFrom(
                      minimumSize: const Size(0, 44),
                      padding: const EdgeInsets.symmetric(horizontal: 4),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Flexible(
                          child: Text(
                            i18n.t('chat:question.next'),
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                          ),
                        ),
                        const Icon(Icons.chevron_right, size: 18),
                      ],
                    ),
                  ),
                ),
              // Up here rather than beside 「跳过」: a third button wraps the
              // action row on a narrow screen, and that row has to stay
              // reachable under the keyboard.
              if (foldable)
                Flexible(
                  child: TextButton(
                    key: const Key('question-later'),
                    onPressed:
                        (draft.submitting || draft.transferring || _folding)
                        ? null
                        : _fold,
                    style: TextButton.styleFrom(
                      foregroundColor: t.n600,
                      minimumSize: const Size(0, 28),
                      padding: const EdgeInsets.symmetric(horizontal: 6),
                      tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Flexible(
                          child: Text(
                            i18n.t('chat:card.later'),
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(fontSize: FontSizes.sm),
                          ),
                        ),
                        const Icon(Icons.expand_less, size: 16),
                      ],
                    ),
                  ),
                ),
            ],
          ),
          const SizedBox(height: 8),
          // This card is already in ChatFlow. A nested vertical scroller
          // captures drags on the question, even at its edge, leaving the
          // conversation stuck (or only bouncing on iOS).
          KeyedSubtree(
            key: ValueKey('${widget.request.id}:$page'),
            child: _question(
              t,
              i18n,
              page,
              widget.request.questions[page],
              draft,
            ),
          ),
          const SizedBox(height: 10),
          Wrap(
            spacing: 8,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [
              FilledButton(
                onPressed:
                    canContinue && !(draft.submitting || draft.transferring)
                    ? () async {
                        if (isLastPage) {
                          await _submit(draft);
                        } else {
                          _completePage(page);
                        }
                      }
                    : null,
                style: FilledButton.styleFrom(
                  backgroundColor: t.ink,
                  foregroundColor: t.bg,
                  disabledBackgroundColor: t.ink.withValues(alpha: 0.4),
                  disabledForegroundColor: t.bg,
                  padding: const EdgeInsets.symmetric(
                    horizontal: 16,
                    vertical: 6,
                  ),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(Radii.full),
                  ),
                ),
                child: Text(
                  i18n.t(
                    (draft.submitting || draft.transferring)
                        ? 'chat:question.submitting'
                        : isLastPage
                        ? 'chat:question.submit'
                        : 'chat:question.next',
                  ),
                  style: const TextStyle(fontSize: FontSizes.sm),
                ),
              ),
              TextButton(
                onPressed: (draft.submitting || draft.transferring || _folding)
                    ? null
                    : _reject,
                child: Text(
                  i18n.t(
                    _count > 1 ? 'chat:question.skipAll' : 'chat:question.skip',
                  ),
                  style: TextStyle(fontSize: FontSizes.sm, color: t.n600),
                ),
              ),
              if (_count > 1)
                Text(
                  i18n.t(
                    'chat:question.progress',
                    vars: {
                      'count': _count,
                      'answered': List.generate(
                        _count,
                        draft.answered,
                      ).where((answered) => answered).length,
                    },
                  ),
                  style: TextStyle(fontSize: FontSizes.xs, color: t.n500),
                ),
            ],
          ),
          if (_submitError != null)
            Text(
              _submitError!,
              style: TextStyle(color: t.n700, fontSize: FontSizes.xs),
            ),
          if (draft.saving)
            Text(
              i18n.t('chat:question.saving'),
              style: TextStyle(color: t.n500, fontSize: FontSizes.xs),
            ),
          if (draft.saveError != null) ...[
            Text(
              i18n.t(
                draft.saveError == 'conflict'
                    ? 'chat:question.draftConflict'
                    : 'chat:question.draftFailed',
              ),
              style: TextStyle(color: t.n700, fontSize: FontSizes.xs),
            ),
            TextButton(
              onPressed: (draft.submitting || draft.transferring)
                  ? null
                  : () => ref
                        .read(questionDraftProvider.notifier)
                        .retry(widget.request.id),
              child: Text(i18n.t('chat:question.retrySave')),
            ),
          ],
        ],
      ),
    );
  }

  Widget _question(
    BossipTokens t,
    I18nState i18n,
    int index,
    QuestionItem question,
    QuestionDraft draft,
  ) {
    final selected = draft.useCustom[index] ? <String>{} : draft.picked[index];
    return Padding(
      padding: const EdgeInsets.only(bottom: 10),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (question.header != null && question.header!.isNotEmpty)
            Text(
              question.header!,
              style: TextStyle(
                fontSize: FontSizes.xs2,
                fontWeight: FontWeight.w600,
                letterSpacing: 0.4,
                color: t.n500,
              ),
            ),
          CardQuestion(
            question.question,
            kind: asString(question.detail?['kind']),
          ),
          // A server card's registered detail, as its popup sheet shows it:
          // an approval card's tool, targets and scope.
          if (ServerCard.of(widget.request) case final card?)
            if (cardRenderers[card.kind]?.cardDetail?.call(context, card)
                case final detail?)
              Padding(padding: const EdgeInsets.only(top: 6), child: detail),
          VideoApprovalDetail(item: question),
          DesktopTakeoverDetail(
            item: question,
            sessionId: widget.request.sessionId,
          ),
          const SizedBox(height: 6),
          Wrap(
            spacing: 6,
            runSpacing: 6,
            children: [
              for (final option in question.options)
                ChoiceChip(
                  label: ConstrainedBox(
                    constraints: BoxConstraints(
                      maxWidth: MediaQuery.sizeOf(context).width - 100,
                    ),
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          option.label,
                          style: const TextStyle(fontSize: FontSizes.sm),
                        ),
                        if (option.description?.trim().isNotEmpty ?? false)
                          Text(
                            option.description!,
                            style: TextStyle(
                              fontSize: FontSizes.xs,
                              color: t.n600,
                            ),
                          ),
                      ],
                    ),
                  ),
                  selected: selected.contains(option.label),
                  showCheckmark: false,
                  selectedColor: t.a200,
                  backgroundColor: t.bg,
                  side: BorderSide(
                    color: selected.contains(option.label) ? t.a700 : t.hair,
                  ),
                  labelStyle: TextStyle(color: t.ink),
                  onSelected: (draft.submitting || draft.transferring)
                      ? null
                      : (on) {
                          ref
                              .read(questionDraftProvider.notifier)
                              .toggle(
                                widget.request.id,
                                _count,
                                index,
                                option.label,
                                multiple: question.multiple,
                                on: on,
                              );
                          if (on &&
                              !question.multiple &&
                              !question.allowAttachments) {
                            _completePage(index);
                          }
                        },
                ),
            ],
          ),
          if (question.custom) ...[
            const SizedBox(height: 6),
            TextField(
              controller: _custom[index],
              enabled: !(draft.submitting || draft.transferring),
              maxLength: 5000,
              textInputAction: index < _count - 1
                  ? TextInputAction.next
                  : TextInputAction.done,
              onSubmitted: (_) => _completePage(index),
              onTap: () => ref
                  .read(questionDraftProvider.notifier)
                  .write(widget.request.id, _count, index, _custom[index].text),
              onChanged: (text) => ref
                  .read(questionDraftProvider.notifier)
                  .write(widget.request.id, _count, index, text),
              style: TextStyle(fontSize: FontSizes.sm, color: t.ink),
              decoration: InputDecoration(
                counterText: '',
                hintText: i18n.t('chat:question.answer'),
                hintStyle: TextStyle(fontSize: FontSizes.sm, color: t.n500),
                isDense: true,
                contentPadding: const EdgeInsets.symmetric(
                  horizontal: 10,
                  vertical: 8,
                ),
                enabledBorder: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(Radii.md),
                  borderSide: BorderSide(color: t.hair),
                ),
                focusedBorder: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(Radii.md),
                  borderSide: BorderSide(color: t.accent),
                ),
              ),
            ),
          ],
          if (question.custom)
            VoiceAnswerInput(
              key: ValueKey('voice-answer-${widget.request.id}:$index'),
              draftKey: 'answer:${widget.request.id}:$index',
              disabled: draft.submitting || draft.transferring,
              onText: (text) {
                final next = [
                  _custom[index].text.trim(),
                  text,
                ].where((s) => s.isNotEmpty).join(' ');
                if (next.length > 5000) {
                  throw StateError(i18n.t('chat:voiceMessage.answerTooLong'));
                }
                _custom[index].text = next;
                ref
                    .read(questionDraftProvider.notifier)
                    .write(widget.request.id, _count, index, next);
              },
            ),
          if (question.allowAttachments)
            QuestionResources(request: widget.request, index: index),
          if (index < _count - 1 &&
              (question.multiple || draft.useCustom[index]))
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text(
                i18n.t(
                  question.multiple
                      ? 'chat:question.multipleNextHint'
                      : 'chat:question.customNextHint',
                ),
                style: TextStyle(fontSize: FontSizes.xs, color: t.n600),
              ),
            ),
        ],
      ),
    );
  }
}
