import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../../shared/appearance/tokens.dart';
import '../../../../shared/appearance/type_scale.dart';
import '../../../../shared/i18n/i18n.dart';

/// Failed-turn card (web `InlineErrorCard`): message + Regenerate + Dismiss.
class InlineErrorCard extends ConsumerStatefulWidget {
  const InlineErrorCard({
    super.key,
    required this.message,
    required this.onRegenerate,
    required this.onDismiss,
  });

  final String message;

  /// Each reports its own failure; the card only waits for it to finish.
  final FutureOr<void> Function() onRegenerate;
  final FutureOr<void> Function() onDismiss;

  @override
  ConsumerState<InlineErrorCard> createState() => _InlineErrorCardState();
}

enum _Action { regenerate, dismiss }

class _InlineErrorCardState extends ConsumerState<InlineErrorCard> {
  /// One in flight disables both: the turn is being rewritten either way.
  _Action? _pending;

  Future<void> _run(_Action action, FutureOr<void> Function() call) async {
    if (_pending != null) return;
    setState(() => _pending = action);
    try {
      await call();
    } finally {
      // A refused action leaves the turn as it was, so both come back.
      if (mounted) setState(() => _pending = null);
    }
  }

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final busy = _pending != null;
    return Container(
      margin: const EdgeInsets.symmetric(vertical: 8),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: t.dangerSoft,
        borderRadius: BorderRadius.circular(Radii.xl),
        border: Border.all(color: t.danger.withValues(alpha: 0.25)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            i18n.t('chat:meta.errorTitle'),
            style: TextStyle(
              fontSize: FontSizes.sm,
              fontWeight: FontWeight.w600,
              color: t.danger,
            ),
          ),
          if (widget.message.isNotEmpty) ...[
            const SizedBox(height: 6),
            Text(
              widget.message,
              style: TextStyle(
                fontSize: FontSizes.sm,
                color: t.dangerInk,
                height: 1.5,
              ),
            ),
          ],
          const SizedBox(height: 10),
          Row(
            children: [
              OutlinedButton(
                onPressed: busy
                    ? null
                    : () => _run(_Action.regenerate, widget.onRegenerate),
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
                  i18n.t(
                    _pending == _Action.regenerate
                        ? 'chat:meta.regenerating'
                        : 'chat:meta.regenerate',
                  ),
                  style: const TextStyle(fontSize: FontSizes.sm),
                ),
              ),
              const SizedBox(width: 8),
              TextButton(
                onPressed: busy
                    ? null
                    : () => _run(_Action.dismiss, widget.onDismiss),
                child: Text(
                  i18n.t(
                    _pending == _Action.dismiss
                        ? 'chat:meta.dismissing'
                        : 'chat:meta.dismissTurn',
                  ),
                  style: TextStyle(fontSize: FontSizes.sm, color: t.n600),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }
}
