import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../../shared/api/containers_api.dart';
import '../../../../shared/appearance/tokens.dart';
import '../../../../shared/appearance/type_scale.dart';
import '../../../../shared/i18n/i18n.dart';
import '../../../../shared/models/app_config.dart';
import '../../../../shared/models/message_part.dart';
import '../../../../shared/models/resource.dart';
import '../../../../shared/models/session.dart';
import '../../../billing/state/billing_providers.dart';
import '../../../billing/widgets/credit_status.dart';
import '../../api/chat_api.dart';
import '../../api/mention_api.dart';
import '../../state/chat_session_controller.dart';
import '../../state/config_providers.dart';
import '../../utils/mention.dart';
import '../ai_disclosure.dart';
import 'attachment_strip.dart';
import 'context_ring.dart';
import 'mention_menu.dart';
import 'picker_sheets.dart';
import 'resource_slot.dart';
import 'suggestion_chips.dart';
import 'suggestion_dock.dart';

/// Text put into the composer from outside it, such as a welcome card. A
/// new [nonce] applies the same text again.
class ComposerDraft {
  const ComposerDraft(
    this.text,
    this.nonce, {
    this.selectedSkills = const [],
    this.attachments = const [],
    this.restored = false,
  });

  /// Queued messages a Stop handed back, in the order they were sent.
  factory ComposerDraft.returned(List<ReturnedInput> inputs, int nonce) {
    final files = <String, Resource>{};
    for (final input in inputs) {
      for (final file in input.attachments) {
        files.putIfAbsent(file.id, () => file);
      }
    }
    return ComposerDraft(
      inputs
          .map((input) => input.text.trim())
          .where((text) => text.isNotEmpty)
          .join('\n'),
      nonce,
      selectedSkills: {
        for (final input in inputs) ...input.selectedSkills,
      }.toList(),
      attachments: files.values.toList(),
      restored: true,
    );
  }

  final String text;
  final int nonce;
  final List<String> selectedSkills;
  final List<Resource> attachments;

  /// Goes in front of what is being typed, keeping its selections, instead
  /// of replacing the field.
  final bool restored;
}

/// The chat input (web `Composer.tsx`), mobile-optimized: rounded-3xl card
/// shell, chromeless auto-growing field, model pickers, context ring,
/// morphing send/stop button.
class Composer extends ConsumerStatefulWidget {
  const Composer({
    super.key,
    required this.sessionKey,
    required this.busy,
    required this.onSend,
    this.onFocus,
    this.session,
    this.onStop,
    this.autofocus = false,
    this.resources,
    this.suggestions,
    this.historyController,
    this.assistant = false,
    this.draft,
    this.voiceInput,
  });

  /// Session id, or `draft` on the empty screen.
  final String sessionKey;

  final Session? session;
  final bool busy;
  final SuggestionsPart? suggestions;
  final ScrollController? historyController;

  /// The personal assistant keeps the box plain: no model, video or context
  /// controls, only attach and send (web `Composer` assistant mode).
  final bool assistant;

  /// Fills the field and focuses it each time its nonce changes.
  final ComposerDraft? draft;
  final Widget? voiceInput;

  /// [attachments] are OSS asset ids the backend pulls into the sandbox
  /// before the run starts.
  final Future<void> Function(
    String text,
    List<String> attachments,
    List<String> selectedSkills,
  )
  onSend;

  /// Fires each time the text field gains focus (onboarding composer tip).
  final VoidCallback? onFocus;
  final VoidCallback? onStop;
  final bool autofocus;

  /// Resource centre, injected by the app layer (see [ComposerResourceSlot]).
  /// Without it the "@" menu falls back to sandbox files and skills only.
  final ComposerResourceSlot? resources;

  @override
  ConsumerState<Composer> createState() => _ComposerState();
}

class _ComposerState extends ConsumerState<Composer> {
  final _controller = TextEditingController();
  final _focusNode = FocusNode();
  bool _sending = false;
  bool _voiceMode = false;
  String? _dismissedSuggestionsId;

  /// Bumped when the composer moves to another conversation, so a late
  /// failure never puts a draft back into a different one.
  int _sessionEpoch = 0;

  bool get _showSuggestions =>
      widget.suggestions != null &&
      (widget.suggestions!.status == SuggestionStatus.pending ||
          (widget.suggestions!.status == SuggestionStatus.completed &&
              widget.suggestions!.items.isNotEmpty)) &&
      widget.suggestions!.id != _dismissedSuggestionsId &&
      !widget.busy &&
      !_sending &&
      !_voiceMode &&
      !_quotaBlocked &&
      !_uploading &&
      _controller.text.isEmpty &&
      _attachments.isEmpty &&
      _selectedSkills.isEmpty;

  // Mention menu state (web `useMentionMenu`).
  MentionTrigger? _trigger;
  String? _dismissedKey;
  Timer? _fileDebounce;
  String _fileQuery = '';
  List<String> _fileResults = const [];
  bool _fileLoading = false;

  /// Resources pinned to the next message. Already in OSS, so nothing
  /// transfers here — the message only has to name them.
  final _attachments = <Resource>[];
  final _selectedSkills = <String>{};
  static const _maxSelectedSkills = 32;
  bool _uploading = false;

  bool get _quotaBlocked {
    final balance = ref.read(billingBalanceProvider).valueOrNull;
    return balance?.gptQuota?.exhausted(balance.mode) ?? false;
  }

  bool get _canSend =>
      !_quotaBlocked &&
      (_controller.text.trim().isNotEmpty ||
          _attachments.isNotEmpty ||
          _selectedSkills.isNotEmpty) &&
      !_sending &&
      !_uploading;

  /// The [Composer.draft] nonce already put into the field.
  int? _appliedDraft;

  @override
  void initState() {
    super.initState();
    _controller.addListener(_onComposerChanged);
    _focusNode.addListener(_onFocusChanged);
    _applyDraft();
  }

  void _applyDraft() {
    final draft = widget.draft;
    if (draft == null || draft.nonce == _appliedDraft) return;
    _appliedDraft = draft.nonce;
    if (!draft.restored) _selectedSkills.clear();
    for (final name in draft.selectedSkills) {
      if (_selectedSkills.length >= _maxSelectedSkills) break;
      _selectedSkills.add(name);
    }
    for (final file in draft.attachments) {
      if (!_attachments.any((held) => held.id == file.id)) {
        _attachments.add(file);
      }
    }
    final text = draft.restored
        ? [draft.text, _controller.text].where((t) => t.isNotEmpty).join('\n')
        : draft.text;
    _controller.value = TextEditingValue(
      text: text,
      selection: TextSelection.collapsed(offset: draft.text.length),
    );
    _focusNode.requestFocus();
  }

  void _onFocusChanged() {
    setState(() {});
    if (_focusNode.hasFocus) widget.onFocus?.call();
  }

  @override
  void didUpdateWidget(Composer oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.sessionKey != widget.sessionKey) {
      _selectedSkills.clear();
      _sessionEpoch++;
      _dismissedSuggestionsId = null;
      _sending = false;
    }
    if (widget.draft?.nonce != oldWidget.draft?.nonce) _applyDraft();
  }

  @override
  void dispose() {
    _fileDebounce?.cancel();
    _controller.dispose();
    _focusNode.dispose();
    super.dispose();
  }

  void _onComposerChanged() {
    final caret = _controller.selection.baseOffset;
    final trigger = caret < 0 ? null : resolveTrigger(_controller.text, caret);
    if (trigger?.key != _trigger?.key) {
      setState(() => _trigger = trigger);
      _kickFileSearch(trigger);
    }
  }

  /// Debounced sandbox file search for `@` queries (web: 160ms).
  void _kickFileSearch(MentionTrigger? trigger) {
    _fileDebounce?.cancel();
    if (widget.assistant) return;
    final containerId = ref.read(runningContainerProvider).valueOrNull?.id;
    final query = trigger?.query.trim() ?? '';
    if (trigger?.kind != MentionKind.at ||
        containerId == null ||
        query.isEmpty) {
      return;
    }
    setState(() => _fileLoading = true);
    _fileDebounce = Timer(const Duration(milliseconds: 160), () async {
      try {
        final files = await ref
            .read(containersApiProvider)
            .searchFiles(containerId, query);
        if (mounted && _trigger?.query.trim() == query) {
          setState(() {
            _fileQuery = query;
            _fileResults = files;
            _fileLoading = false;
          });
        }
      } catch (_) {
        if (mounted) setState(() => _fileLoading = false);
      }
    });
  }

  bool _matches(String query, String name, String? description) {
    final q = query.trim().toLowerCase();
    if (q.isEmpty) return true;
    return '$name ${description ?? ''}'.toLowerCase().contains(q);
  }

  List<MentionSectionData> _buildMentionSections(String? containerId) {
    final trigger = _trigger;
    if (trigger == null) return const [];
    final query = trigger.query;
    final skills = widget.assistant
        ? ref.watch(assistantMentionSkillsProvider)
        : ref.watch(mentionSkillsProvider(widget.session?.id));
    final skillItems = [
      for (final s
          in (widget.assistant && skills.isLoading
              ? const <MentionEntry>[]
              : skills.valueOrNull ?? const <MentionEntry>[]))
        if (_matches(query, s.name, s.description))
          MentionItem(
            kind: 'skill',
            label: s.name,
            description: s.description,
            insert: '',
          ),
    ];
    if (trigger.kind == MentionKind.at) {
      return [
        if (!widget.assistant)
          MentionSectionData(
            kind: 'files',
            needSandbox: containerId == null,
            loading: _fileLoading,
            items: [
              if (containerId != null && _fileQuery == query.trim())
                for (final path in _fileResults)
                  MentionItem(kind: 'file', label: path, insert: '@$path'),
            ],
          ),
        MentionSectionData(
          kind: 'skills',
          loading: skills.isLoading,
          items: skillItems,
        ),
      ];
    }
    final commands = ref.watch(mentionCommandsProvider);
    return [
      MentionSectionData(
        kind: 'commands',
        loading: commands.isLoading,
        items: [
          for (final c in commands.valueOrNull ?? const <MentionEntry>[])
            if (_matches(query, c.name, c.description))
              MentionItem(
                kind: 'command',
                label: c.name,
                description: c.description,
                insert: '/${c.name} ',
              ),
        ],
      ),
      MentionSectionData(
        kind: 'skills',
        loading: skills.isLoading,
        items: skillItems,
      ),
    ];
  }

  /// Picking a resource attaches it: drop the trigger span entirely (the
  /// normal replace always leaves a trailing space, which would strand one
  /// mid-sentence) and pin the file.
  void _attachResource(Resource resource) {
    final trigger = _trigger;
    final text = _controller.text;
    if (trigger != null) {
      final next =
          text.substring(0, trigger.start) + text.substring(trigger.end);
      _controller.value = TextEditingValue(
        text: next,
        selection: TextSelection.collapsed(offset: trigger.start),
      );
    }
    setState(() {
      if (!_attachments.any((r) => r.id == resource.id)) {
        _attachments.add(resource);
      }
      _dismissedKey = null;
      _trigger = null;
    });
    _focusNode.requestFocus();
  }

  /// "+ → resource centre" types the "@" the menu keys off, so browsing and
  /// typing share one code path (web `insertMentionTrigger`).
  void _openResourceMenu() {
    final text = _controller.text;
    final caret = _controller.selection.baseOffset;
    final at = caret < 0 ? text.length : caret.clamp(0, text.length);
    final needsSpace = at > 0 && !RegExp(r'\s').hasMatch(text[at - 1]);
    final insert = needsSpace ? ' @' : '@';
    _controller.value = TextEditingValue(
      text: text.substring(0, at) + insert + text.substring(at),
      selection: TextSelection.collapsed(offset: at + insert.length),
    );
    _focusNode.requestFocus();
  }

  Future<void> _uploadAndAttach() async {
    final slot = widget.resources;
    if (slot == null) return;
    setState(() => _uploading = true);
    try {
      final landed = await slot.pickAndUpload(
        context,
        projectId: widget.session?.projectId,
      );
      if (!mounted) return;
      setState(() => _attachments.addAll(landed));
    } finally {
      if (mounted) setState(() => _uploading = false);
    }
  }

  Future<void> _showToolsMenu() async {
    final i18n = ref.read(i18nProvider);
    final t = context.tokens;
    final choice = await showModalBottomSheet<String>(
      context: context,
      builder: (sheetContext) => SafeArea(
        child: ListView(
          shrinkWrap: true,
          padding: const EdgeInsets.symmetric(vertical: 8),
          children: [
            ListTile(
              dense: true,
              leading: Icon(Icons.layers_outlined, size: 18, color: t.n600),
              title: Text(
                i18n.t('chat:composer.resourceCenter'),
                style: TextStyle(fontSize: FontSizes.base, color: t.ink),
              ),
              onTap: () => Navigator.pop(sheetContext, 'resources'),
            ),
            ListTile(
              dense: true,
              leading: Icon(Icons.upload_outlined, size: 18, color: t.n600),
              title: Text(
                i18n.t('chat:composer.uploadFile'),
                style: TextStyle(fontSize: FontSizes.base, color: t.ink),
              ),
              onTap: () => Navigator.pop(sheetContext, 'upload'),
            ),
          ],
        ),
      ),
    );
    if (!mounted) return;
    if (choice == 'resources') _openResourceMenu();
    if (choice == 'upload') await _uploadAndAttach();
  }

  void _selectMention(MentionItem item) {
    final trigger = _trigger;
    if (trigger == null) return;
    final pickedSkill = item.kind == 'skill';
    if (pickedSkill &&
        _selectedSkills.length >= _maxSelectedSkills &&
        !_selectedSkills.contains(item.label)) {
      final message = ref
          .read(i18nProvider)
          .t(
            'chat:composer.skillSelectionLimit',
            vars: {'limit': _maxSelectedSkills},
          );
      ScaffoldMessenger.of(
        context,
      ).showSnackBar(SnackBar(content: Text(message)));
      return;
    }
    final next = pickedSkill
        ? (
            text: _controller.text.replaceRange(trigger.start, trigger.end, ''),
            caret: trigger.start,
          )
        : replaceTrigger(_controller.text, trigger, item.insert);
    _controller.value = TextEditingValue(
      text: next.text,
      selection: TextSelection.collapsed(offset: next.caret),
    );
    setState(() {
      if (pickedSkill) _selectedSkills.add(item.label);
      _dismissedKey = null;
      _trigger = null;
    });
    _focusNode.requestFocus();
  }

  Future<void> _submit() async {
    if (!_canSend) return;
    final skills = _selectedSkills.toList();
    var text = [
      for (final name in skills) '@skill:$name',
      _controller.text.trim(),
    ].join(' ').trim();
    // The prompt endpoint requires text even when the user only attaches files.
    if (text.isEmpty) {
      text = ref
          .read(i18nProvider)
          .t(
            'chat:assistant.attachedRequest',
            vars: {'count': _attachments.length},
          );
    }
    // Clear at once, as web does, and put the draft back only if the send
    // fails. Clearing after the send returned wiped whatever reached the
    // field meanwhile: words typed during the send, or the ones a Stop
    // handed back while the server was still claiming this very input.
    final typed = _controller.text;
    final files = List.of(_attachments);
    final epoch = _sessionEpoch;
    _controller.clear();
    setState(() {
      _sending = true;
      _attachments.clear();
      _selectedSkills.clear();
    });
    try {
      await widget.onSend(text, [for (final r in files) r.id], skills);
    } catch (_) {
      // The send path already reported it. A rejected send — a quota, a
      // dropped connection — must not eat what the person typed, but never
      // over newer text or into another conversation.
      if (mounted && epoch == _sessionEpoch) {
        _restoreDraft(typed, files, skills);
      }
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  void _restoreDraft(String text, List<Resource> files, List<String> skills) {
    setState(() {
      if (_controller.text.isEmpty && _selectedSkills.isEmpty) {
        _controller.value = TextEditingValue(
          text: text,
          selection: TextSelection.collapsed(offset: text.length),
        );
        _selectedSkills.addAll(skills);
      }
      for (final file in files) {
        if (!_attachments.any((held) => held.id == file.id)) {
          _attachments.add(file);
        }
      }
    });
  }

  Future<void> _selectSuggestion(NextStepSuggestion item) async {
    if (!_showSuggestions ||
        widget.suggestions!.status != SuggestionStatus.completed) {
      return;
    }
    setState(() => _dismissedSuggestionsId = widget.suggestions!.id);
    void fill() {
      _controller.value = TextEditingValue(
        text: item.prompt,
        selection: TextSelection.collapsed(offset: item.prompt.length),
      );
      _focusNode.requestFocus();
    }

    if (item.mode == SuggestionMode.draft) {
      fill();
      return;
    }
    final epoch = _sessionEpoch;
    setState(() => _sending = true);
    try {
      // A suggestion sends through the same path as typed text.
      await widget.onSend(item.prompt, const [], const []);
    } catch (_) {
      // The send path reports the error. Never overwrite a new draft or
      // restore a failed request into a different conversation.
      if (mounted && epoch == _sessionEpoch && _controller.text.isEmpty) {
        fill();
      }
    } finally {
      if (mounted && epoch == _sessionEpoch) {
        setState(() => _sending = false);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final config = ref.watch(appConfigProvider).valueOrNull;
    final activeModel = config?.byId(config.defaultModel);
    final balance = ref.watch(billingBalanceProvider).valueOrNull;
    final quota = balance?.gptQuota;
    final quotaBlocked = quota?.exhausted(balance?.mode) ?? false;

    // The pill shows the pair, because the pair is what gets generated.
    final videoModels = config?.videoModels ?? const <VideoModelInfo>[];
    final videoPick = ref.watch(pickedVideoProvider(widget.sessionKey));
    final videoModelId =
        videoPick?.modelId ??
        (widget.session?.videoModel?.isNotEmpty == true
            ? widget.session!.videoModel!
            : config?.defaultVideoModel ?? '');
    final videoModel = config?.videoById(videoModelId);
    final videoResolutions = videoModel?.resolutions ?? const <String>[];
    final chosenTier =
        videoPick?.resolution ??
        (widget.session?.videoResolution?.isNotEmpty == true
            ? widget.session!.videoResolution!
            : defaultVideoResolution(config, videoModelId));
    // A tier belongs to the model it was picked with; switching model can
    // strand it, and showing one the new model does not offer would promise
    // something the backend then refuses.
    final videoResolution = videoResolutions.contains(chosenTier)
        ? chosenTier
        : (videoResolutions.isEmpty ? '' : videoResolutions.first);
    final videoLabel = [
      videoModel?.name ?? videoModelId,
      if (videoResolution.isNotEmpty) videoResolution,
    ].where((part) => part.isNotEmpty).join(' · ');
    final videoTiers = config?.modelTiers.video ?? const <VideoTierRow>[];
    final productVideo = config?.modelTiers.productVideo == true;
    final videoTier = config == null
        ? null
        : activeVideoTier(
            config,
            videoModelId,
            productVideo ? chosenTier : videoResolution,
          );
    final tierRow = videoTiers
        .where((row) => row.tier == videoTier)
        .firstOrNull;
    // The tier's wording plus the resolution on it: the pair is what gets
    // generated, and the resolution is the choice left inside the tier.
    final videoPillLabel = tierRow != null
        ? [
            videoTierLabel(i18n, tierRow),
            if (videoResolution.isNotEmpty)
              videoQualityLabel(i18n, tierRow, videoResolution),
          ].join(' · ')
        : productVideo
        ? i18n.t('chat:tier.video.pick')
        : videoLabel;

    final containerId = widget.assistant
        ? null
        : ref.watch(runningContainerProvider).valueOrNull?.id;
    final mentionOpen = _trigger != null && _trigger!.key != _dismissedKey;
    final voiceMode = !quotaBlocked && _voiceMode && widget.voiceInput != null;
    final voiceToggle = widget.voiceInput == null
        ? null
        : IconButton(
            key: const Key('voice-message-mode'),
            onPressed:
                quotaBlocked ||
                    _sending ||
                    _uploading ||
                    _attachments.isNotEmpty ||
                    _selectedSkills.isNotEmpty
                ? null
                : () {
                    _focusNode.unfocus();
                    setState(() => _voiceMode = !_voiceMode);
                  },
            constraints: const BoxConstraints.tightFor(width: 48, height: 48),
            icon: Icon(
              voiceMode ? Icons.keyboard_outlined : Icons.mic_none,
              size: 24,
              color: t.n700,
            ),
            tooltip: i18n.t(
              voiceMode
                  ? 'chat:voiceMessage.keyboard'
                  : 'chat:voiceMessage.switchVoice',
            ),
          );

    final input = Container(
      margin: const EdgeInsets.fromLTRB(12, 4, 12, 4),
      clipBehavior: Clip.antiAlias,
      decoration: BoxDecoration(
        color: t.card,
        borderRadius: BorderRadius.circular(Radii.xl3),
        border: Border.all(color: _focusNode.hasFocus ? t.n400 : t.hair),
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (quotaBlocked && quota != null)
            Padding(
              padding: const EdgeInsets.fromLTRB(16, 8, 16, 4),
              child: Align(
                alignment: AlignmentDirectional.centerStart,
                child: GptQuotaStatus(quota: quota, mode: balance?.mode),
              ),
            ),
          if (mentionOpen)
            MentionMenu(
              sections: _buildMentionSections(containerId),
              onSelect: _selectMention,
              // The resource centre leads the menu: referencing a file
              // someone already has beats searching the sandbox for one, and
              // it is the only source that survives a recycled container.
              leading: widget.resources == null
                  ? null
                  : widget.resources!.mentionSection(
                      context,
                      query: _trigger?.query ?? '',
                      projectId: widget.session?.projectId,
                      onPick: _attachResource,
                    ),
            ),
          if (_selectedSkills.isNotEmpty)
            SingleChildScrollView(
              scrollDirection: Axis.horizontal,
              child: Row(
                spacing: 4,
                children: [
                  for (final name in _selectedSkills)
                    InputChip(
                      label: Text('@skill:$name'),
                      onDeleted: _sending
                          ? null
                          : () => setState(() => _selectedSkills.remove(name)),
                    ),
                ],
              ),
            ),
          if (_attachments.isNotEmpty || _uploading)
            AttachmentStrip(
              attachments: _attachments,
              uploading: _uploading,
              onRemove: (resource) =>
                  setState(() => _attachments.remove(resource)),
            ),
          if (voiceMode)
            Padding(
              padding: const EdgeInsets.fromLTRB(8, 8, 12, 4),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  voiceToggle!,
                  const SizedBox(width: 8),
                  Expanded(child: widget.voiceInput!),
                ],
              ),
            )
          else
            Padding(
              padding: const EdgeInsets.fromLTRB(18, 8, 18, 0),
              child: TextField(
                controller: _controller,
                focusNode: _focusNode,
                autofocus: widget.autofocus,
                minLines: 1,
                maxLines: 6,
                textInputAction: TextInputAction.newline,
                onChanged: (_) => setState(() {}),
                style: TextStyle(
                  fontSize: FontSizes.lg,
                  height: 1.5,
                  color: t.ink,
                ),
                decoration: InputDecoration(
                  isDense: true,
                  contentPadding: EdgeInsets.zero,
                  border: InputBorder.none,
                  hintText: i18n.t(
                    // A task's own conversation (the work): say what typing
                    // here does (VOICE_SEAM_PLAN §12.3).
                    widget.session?.assistantManaged == true &&
                            widget.session?.kind != 'assistant' &&
                            !widget.busy
                        ? 'chat:composer.placeholderRoom'
                        : '${widget.assistant ? 'chat:assistant.composer' : 'chat:composer'}'
                              '.${widget.busy ? 'placeholderRunning' : 'placeholder'}',
                  ),
                  hintStyle: TextStyle(fontSize: FontSizes.base, color: t.n700),
                ),
              ),
            ),
          if (!voiceMode)
            Padding(
              padding: const EdgeInsets.fromLTRB(10, 2, 8, 0),
              child: Row(
                children: [
                  // The controls scroll rather than squeeze: a long model name
                  // must not shrink its neighbours to a zero-width sliver on a
                  // narrow phone.
                  Expanded(
                    child: SingleChildScrollView(
                      scrollDirection: Axis.horizontal,
                      child: Row(
                        children: [
                          ?voiceToggle,
                          if (widget.resources != null) ...[
                            IconButton(
                              onPressed: _showToolsMenu,
                              icon: Icon(Icons.add, size: 20, color: t.n700),
                              tooltip: i18n.t('chat:composer.tools'),
                              visualDensity: VisualDensity.compact,
                              constraints: const BoxConstraints.tightFor(
                                width: 32,
                                height: 32,
                              ),
                              padding: EdgeInsets.zero,
                            ),
                            const SizedBox(width: 2),
                          ],
                          if ((productVideo && videoTiers.isNotEmpty) ||
                              (!productVideo &&
                                  videoModels.isNotEmpty &&
                                  !widget.assistant)) ...[
                            const SizedBox(width: 6),
                            _pill(
                              t,
                              label: videoPillLabel,
                              icon: Icons.movie_creation_outlined,
                              onTap: () =>
                                  (videoTiers.isNotEmpty
                                  ? showVideoTierPicker
                                  : showVideoModelPicker)(
                                    context,
                                    ref,
                                    sessionKey: widget.sessionKey,
                                    currentModel: widget.session?.videoModel,
                                    currentResolution:
                                        widget.session?.videoResolution,
                                  ),
                            ),
                          ],
                          if (widget.session?.tokenUsage != null &&
                              activeModel != null &&
                              !widget.assistant) ...[
                            const SizedBox(width: 8),
                            ContextRing(
                              used: widget.session!.tokenUsage!.context,
                              limit: activeModel.contextLimit ?? 0,
                              compactionThreshold: activeModel.compaction
                                  ?.thresholdFor('medium'),
                            ),
                          ],
                        ],
                      ),
                    ),
                  ),
                  const SizedBox(width: 8),
                  _SendButton(
                    busy: widget.busy,
                    canSend: _canSend,
                    onSend: _submit,
                    onStop: widget.onStop,
                    stopTask: widget.session?.assistantManaged == true,
                  ),
                ],
              ),
            ),
          const AiDisclosure(),
        ],
      ),
    );
    return LayoutBuilder(
      builder: (context, viewport) {
        final showSuggestions = _showSuggestions;
        final suggestionSpace = showSuggestions
            ? math.min(kMinInteractiveDimension, viewport.maxHeight / 2)
            : 0.0;
        return Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            // A drag scrolls overflowing labels locally. When they fit, the
            // outer dock can forward that gesture to the transcript.
            if (showSuggestions)
              Flexible(
                child: SuggestionDock(
                  controller: widget.historyController,
                  child: SingleChildScrollView(
                    primary: false,
                    child: SuggestionChips(
                      suggestions: widget.suggestions!,
                      onSelect: _selectSuggestion,
                    ),
                  ),
                ),
              ),
            ConstrainedBox(
              constraints: BoxConstraints(
                maxHeight: viewport.maxHeight - suggestionSpace,
              ),
              child: SingleChildScrollView(primary: false, child: input),
            ),
          ],
        );
      },
    );
  }

  Widget _pill(
    BossipTokens t, {
    required String label,
    required IconData icon,
    required VoidCallback onTap,
  }) {
    return Material(
      color: Colors.transparent,
      child: InkWell(
        borderRadius: BorderRadius.circular(Radii.full),
        onTap: onTap,
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
          decoration: BoxDecoration(
            border: Border.all(color: t.hair),
            borderRadius: BorderRadius.circular(Radii.full),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(icon, size: 13, color: t.n600),
              const SizedBox(width: 5),
              ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 110),
                child: Text(
                  label,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(fontSize: FontSizes.xs, color: t.n700),
                ),
              ),
              const SizedBox(width: 2),
              Icon(Icons.expand_more, size: 13, color: t.n500),
            ],
          ),
        ),
      ),
    );
  }
}

/// Morphing round send/stop button (web `SendButton`): ArrowUp ↔ Square.
class _SendButton extends StatelessWidget {
  const _SendButton({
    required this.busy,
    required this.canSend,
    required this.onSend,
    this.onStop,
    this.stopTask = false,
  });

  final bool busy;
  final bool canSend;
  final VoidCallback onSend;
  final VoidCallback? onStop;

  /// Stopping cancels an assistant task (not just this generation): the stop
  /// state is red, not the same black square as "stop generating".
  final bool stopTask;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final showStop = busy && onStop != null;
    final enabled = showStop || canSend;
    return Material(
      color: (showStop && stopTask ? t.danger : t.ink).withValues(
        alpha: enabled ? 1 : 0.4,
      ),
      shape: const CircleBorder(),
      child: InkWell(
        customBorder: const CircleBorder(),
        onTap: enabled ? (showStop ? onStop : onSend) : null,
        child: SizedBox(
          width: 40,
          height: 40,
          child: Icon(
            showStop ? Icons.stop_rounded : Icons.arrow_upward,
            size: 19,
            color: t.bg,
          ),
        ),
      ),
    );
  }
}

/// Pinned resources above the field (web `AttachmentRow`). These are already
/// in OSS, so a chip appears the moment one is picked — nothing to transfer.
