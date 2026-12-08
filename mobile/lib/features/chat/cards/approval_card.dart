import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/models/json.dart';
import 'server_card.dart';

/// What "Always allow" remembers, for a session and an assistant Task
/// alike. The grant holds only in the call's project and kind of execution
/// environment: the whole tool (`*`), the exact secret paths asked, or
/// nothing when a target is a wildcard.
String alwaysScopeText(I18nState i18n, String tool, List<String> always) {
  if (always.isEmpty) return i18n.t('chat:permission.alwaysNotRemembered');
  if (always.length == 1 && always.first == '*') {
    return i18n.t(
      'chat:permission.alwaysScopeProjectAll',
      vars: {'tool': tool},
    );
  }
  return i18n.t(
    'chat:permission.alwaysScopeProject',
    vars: {'patterns': always.join(', ')},
  );
}

/// The `approval` entry of [cardRenderers]: what the card's question is about.
Widget? approvalCardDetail(BuildContext context, ServerCard card) =>
    ApprovalCardDetail(detail: card.detail);

/// An approval card (docs/plans/durable-approvals.md「卡片」): a tool call
/// waiting for the user's go-ahead. Shows the tool, its input and targets,
/// what "Always allow" would remember, and how long the live run still
/// waits. The options and the answer belong to the popup sheet or question
/// card that shows it. The server clears
/// `live_deadline` once that run has died; the card then waits like any
/// question, without a countdown.
class ApprovalCardDetail extends ConsumerWidget {
  const ApprovalCardDetail({super.key, required this.detail});

  final Map<String, dynamic> detail;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final tool = asString(detail['tool']) ?? '';
    final patterns = asList(detail['patterns']).whereType<String>().toList();
    final always = detail['always'] is List
        ? asList(detail['always']).whereType<String>().toList()
        : null;
    final input = asMap(detail['input']);
    final deadline = asDate(detail['live_deadline']);
    final small = TextStyle(fontSize: FontSizes.xs, color: t.n600);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Container(
          key: const Key('approval-card-detail'),
          padding: const EdgeInsets.all(12),
          decoration: BoxDecoration(
            color: t.surface,
            borderRadius: BorderRadius.circular(Radii.lg),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(i18n.t('chat:permission.body'), style: small),
              if (tool.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 4),
                  child: Text(
                    tool,
                    style: TextStyle(
                      fontSize: FontSizes.sm,
                      color: t.ink,
                      fontFamily: 'Menlo',
                      fontFamilyFallback: const ['monospace'],
                    ),
                  ),
                ),
              if (input.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 2),
                  child: Text(
                    jsonEncode(input),
                    maxLines: 3,
                    overflow: TextOverflow.ellipsis,
                    style: small.copyWith(
                      fontFamily: 'Menlo',
                      fontFamilyFallback: const ['monospace'],
                    ),
                  ),
                ),
              if (patterns.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 6),
                  child: Text(
                    i18n.t(
                      'chat:permission.targets',
                      vars: {'targets': patterns.join(', ')},
                    ),
                    style: small,
                  ),
                ),
              if (always != null)
                Padding(
                  padding: const EdgeInsets.only(top: 4),
                  child: Text(
                    alwaysScopeText(i18n, tool, always),
                    style: small,
                  ),
                ),
            ],
          ),
        ),
        if (deadline != null)
          _Countdown(key: ValueKey(deadline), deadline: deadline),
      ],
    );
  }
}

class _Countdown extends ConsumerStatefulWidget {
  const _Countdown({super.key, required this.deadline});

  final DateTime deadline;

  @override
  ConsumerState<_Countdown> createState() => _CountdownState();
}

class _CountdownState extends ConsumerState<_Countdown> {
  Timer? _tick;
  late int _shown = _left;

  int get _left =>
      (widget.deadline.difference(DateTime.now()).inMilliseconds / 1000).ceil();

  @override
  void initState() {
    super.initState();
    if (_shown <= 0) return;
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      final left = _left;
      // Rebuild only when the shown second changes.
      if (!mounted || left == _shown) return;
      setState(() => _shown = left);
      // At zero the waiting run gives up and the card leaves with
      // question.cancelled.
      if (left <= 0) _tick?.cancel();
    });
  }

  @override
  void dispose() {
    _tick?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    if (_shown <= 0) return const SizedBox.shrink();
    final t = context.tokens;
    final i18n = ref.watch(i18nProvider);
    final time =
        '${(_shown ~/ 60).toString().padLeft(2, '0')}:'
        '${(_shown % 60).toString().padLeft(2, '0')}';
    return Padding(
      padding: const EdgeInsets.only(top: 8),
      child: Text(
        i18n.t('chat:permission.countdown', vars: {'time': time}),
        key: const Key('approval-card-countdown'),
        style: TextStyle(
          fontSize: FontSizes.xs,
          color: t.n600,
          fontFeatures: const [FontFeature.tabularFigures()],
        ),
      ),
    );
  }
}
