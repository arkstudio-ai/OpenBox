import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../../shared/api/api_error.dart';
import '../../../../shared/api/providers.dart';
import '../../../../shared/appearance/tokens.dart';
import '../../../../shared/appearance/type_scale.dart';
import '../../../../shared/events/bus.dart';
import '../../../../shared/i18n/i18n.dart';
import '../../../../shared/models/interaction.dart';
import '../../../../shared/utils/error_text.dart';
import '../../../../shared/widgets/toast.dart';
import '../../../onboarding/state/onboarding_store.dart';
import '../../../onboarding/widgets/first_seen_hint.dart';
import '../../api/assistant_reply.dart';
import '../../api/chat_api.dart';
import '../../state/pending_store.dart';
import '../../utils/tool_map.dart';

/// Tool-permission prompt (web `PermissionCard`). Actions use the
/// backend-native values `once` / `always` / `reject`.
class PermissionCard extends ConsumerStatefulWidget {
  const PermissionCard({super.key, required this.request});

  final PermissionRequest request;

  @override
  ConsumerState<PermissionCard> createState() => _PermissionCardState();
}

class _PermissionCardState extends ConsumerState<PermissionCard> {
  bool _submitting = false;
  bool _expired = false;
  Timer? _expiry;
  PermissionRequest get request => widget.request;

  @override
  void initState() {
    super.initState();
    _armExpiry();
  }

  @override
  void didUpdateWidget(covariant PermissionCard oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.request.expiresAt != widget.request.expiresAt) _armExpiry();
  }

  @override
  void dispose() {
    _expiry?.cancel();
    super.dispose();
  }

  /// A card left on screen stops offering buttons the moment the server would
  /// answer them with 410, instead of surfacing a raw English error.
  void _armExpiry() {
    _expiry?.cancel();
    final at = widget.request.expiresAt;
    _expired = widget.request.isExpired;
    if (at == null || _expired) return;
    _expiry = Timer(at.difference(DateTime.now()), () {
      if (mounted) setState(() => _expired = true);
    });
  }

  Future<void> _reply(String action) async {
    if (_submitting) return;
    setState(() => _submitting = true);
    final request = widget.request;
    final auth = ref.read(authSessionProvider);
    final workspace = ref.read(workspaceScopeProvider);
    final userId = auth.userId;
    final workspaceId = workspace.currentId;
    bool current() =>
        auth.userId == userId && workspace.currentId == workspaceId;
    final api = ref.read(chatApiProvider);
    final service = request.assistant == null
        ? null
        : ref.read(assistantReplyProvider);
    final pending = ref.read(pendingProvider.notifier);
    final toast = ref.read(toastProvider.notifier);
    final i18n = ref.read(i18nProvider);
    final events = ref.read(appEventBusProvider);
    try {
      if (service == null) {
        await api.replyPermission(request.id, action);
      } else {
        final receipt = await service.reply(
          kind: 'permission',
          id: request.id,
          binding: request.assistant!,
          answer: {'action': action},
        );
        if (!current()) return;
        toast.info(i18n.t(replyStateKey(receipt['state'])));
      }
      if (!current()) return;
      pending.removePermission(request.id);
      events.emit('assistant.request.changed', {'requestId': request.id});
      await pending.refreshAll();
    } catch (error) {
      if (!current()) return;
      final apiError = apiErrorOf(error);
      if (apiError != null &&
          (apiError.status == 404 || apiError.status == 410)) {
        // The request is gone (expired, closed or superseded): retire the card
        // like web `useReplyPermission` does and say so in plain words.
        pending.removePermission(request.id);
        if (mounted) setState(() => _expired = true);
        toast.info(errorText(i18n, error));
        await pending.refreshAll();
        return;
      }
      toast.error(
        apiError?.code == 'ASSISTANT_SEND_UNCERTAIN'
            ? i18n.t('chat:assistant.requests.replyUncertain')
            : errorText(i18n, error),
      );
    } finally {
      if (mounted) setState(() => _submitting = false);
    }
  }

  /// What "Always allow" remembers. An assistant Task's grant is account-wide;
  /// a session's grant holds in its project only: the whole tool (`*`), the
  /// exact secret paths asked, or nothing when a target is a wildcard.
  String _alwaysScope(I18nState i18n) {
    final always = request.always;
    if (request.assistant != null) {
      return i18n.t(
        'chat:permission.alwaysScope',
        vars: {
          'tool': request.tool,
          'patterns': (always.isNotEmpty ? always : request.patterns).join(
            ', ',
          ),
        },
      );
    }
    if (always.isEmpty) return i18n.t('chat:permission.alwaysNotRemembered');
    if (always.length == 1 && always.first == '*') {
      return i18n.t(
        'chat:permission.alwaysScopeProjectAll',
        vars: {'tool': request.tool},
      );
    }
    return i18n.t(
      'chat:permission.alwaysScopeProject',
      vars: {'patterns': always.join(', ')},
    );
  }

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final subject =
        request.title ??
        '${i18n.t('chat:kind.${toolKindKey(request.tool)}')} · ${request.tool}';
    return Container(
      margin: const EdgeInsets.symmetric(vertical: 8),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: t.card,
        borderRadius: BorderRadius.circular(Radii.xl),
        border: Border.all(color: t.hair),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          FirstSeenHint(
            guide: Guides.cardPermission,
            title: i18n.t('onboarding:m2.cards.permission.title'),
            body: i18n.t('onboarding:m2.cards.permission.body'),
            compact: true,
          ),
          Text(
            i18n.t('chat:permission.title'),
            style: TextStyle(
              fontSize: FontSizes.sm,
              fontWeight: FontWeight.w600,
              color: t.n800,
            ),
          ),
          const SizedBox(height: 6),
          Text(
            i18n.t('chat:permission.body'),
            style: TextStyle(fontSize: FontSizes.sm, color: t.n600),
          ),
          const SizedBox(height: 6),
          Text(
            subject,
            style: TextStyle(
              fontSize: FontSizes.sm,
              color: t.ink,
              fontFamily: 'Menlo',
              fontFamilyFallback: const ['monospace'],
            ),
          ),
          const SizedBox(height: 12),
          Text(_alwaysScope(i18n)),
          if (request.assistant != null) ...[
            Material(
              color: Colors.transparent,
              child: ExpansionTile(
                title: Text(i18n.t('chat:permission.details')),
                children: [
                  Text(
                    const JsonEncoder.withIndent('  ').convert(request.input),
                  ),
                ],
              ),
            ),
          ],
          if (_expired) ...[
            Text(
              i18n.t('chat:permission.expired'),
              style: TextStyle(fontSize: FontSizes.sm, color: t.n600),
            ),
            const SizedBox(height: 8),
          ],
          Wrap(
            spacing: 8,
            children: [
              FilledButton(
                onPressed: _submitting || _expired
                    ? null
                    : () => _reply('once'),
                style: FilledButton.styleFrom(
                  backgroundColor: t.ink,
                  foregroundColor: t.bg,
                  padding: const EdgeInsets.symmetric(
                    horizontal: 14,
                    vertical: 6,
                  ),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(Radii.full),
                  ),
                ),
                child: Text(
                  i18n.t('chat:permission.allow'),
                  style: const TextStyle(fontSize: FontSizes.sm),
                ),
              ),
              const SizedBox(width: 8),
              OutlinedButton(
                onPressed: _submitting || _expired
                    ? null
                    : () => _reply('always'),
                style: OutlinedButton.styleFrom(
                  side: BorderSide(color: t.hair),
                  foregroundColor: t.ink,
                  padding: const EdgeInsets.symmetric(
                    horizontal: 14,
                    vertical: 6,
                  ),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(Radii.full),
                  ),
                ),
                child: Text(
                  i18n.t('chat:permission.allowAlways'),
                  style: const TextStyle(fontSize: FontSizes.sm),
                ),
              ),
              const SizedBox(width: 8),
              TextButton(
                onPressed: _submitting || _expired
                    ? null
                    : () => _reply('reject'),
                child: Text(
                  i18n.t('chat:permission.deny'),
                  style: TextStyle(fontSize: FontSizes.sm, color: t.danger),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }
}
