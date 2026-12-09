import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:intl/intl.dart';

import '../../../shared/api/providers.dart';
import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/models/billing.dart';
import '../../../shared/router/paths.dart';
import '../../../shared/utils/format.dart';
import '../../../shared/widgets/toast.dart';
import '../state/billing_providers.dart';

class GptQuotaStatus extends ConsumerWidget {
  const GptQuotaStatus({super.key, required this.quota, this.mode});

  final GptQuota quota;
  final String? mode;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final tokens = context.tokens;
    final i18n = ref.watch(i18nProvider);
    if (quota.unlimited) {
      return Text(
        i18n.t('billing:quota.unlimited'),
        style: TextStyle(fontSize: FontSizes.xs, color: tokens.n700),
      );
    }
    final reset = quota.resetAt;
    final date = reset == null
        ? null
        : DateFormat.MMMd(
            i18n.language,
          ).add_Hm().format(reset.toUtc().add(const Duration(hours: 8)));
    final exhausted = quota.exhausted(mode);
    final used = i18n.t(
      date == null ? 'billing:quota.trialUsed' : 'billing:quota.weeklyUsed',
      vars: {'percent': quota.usedPercent},
    );
    final message = switch ((exhausted, date)) {
      (true, final date?) => i18n.t(
        'billing:quota.exhausted',
        vars: {'date': date},
      ),
      (true, null) => i18n.t('billing:quota.trialExhausted'),
      (false, final date?) => i18n.t(
        'billing:quota.reset',
        vars: {'date': date},
      ),
      _ => null,
    };
    return Semantics(
      liveRegion: exhausted,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            used,
            style: TextStyle(
              fontSize: FontSizes.xs,
              color: exhausted ? tokens.dangerInk : tokens.n700,
            ),
          ),
          if (message != null)
            Text(
              message,
              style: TextStyle(
                fontSize: FontSizes.xs,
                color: exhausted ? tokens.dangerInk : tokens.n600,
              ),
            ),
        ],
      ),
    );
  }
}

class WorkspaceCreditStatus extends ConsumerWidget {
  const WorkspaceCreditStatus({super.key, this.compact = false});

  final bool compact;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final balance = ref.watch(billingBalanceProvider).valueOrNull;
    final tokens = context.tokens;
    final i18n = ref.watch(i18nProvider);
    ref.listen(billingBalanceProvider, (_, next) {
      final credit = next.valueOrNull;
      final quota = credit?.gptQuota;
      if (credit == null ||
          credit.workspaceId.isEmpty ||
          quota == null ||
          quota.unlimited ||
          quota.usedPercent < 80 ||
          quota.usedPercent >= 100) {
        return;
      }
      final resets = quota.resetAt;
      if (resets != null && !resets.isAfter(DateTime.now())) return;
      final scope = resets == null ? 'trial' : 'weekly';
      final key = 'billing.gptWarning.${credit.workspaceId}.$scope';
      final period = resets?.toUtc().toIso8601String() ?? 'trial';
      final prefs = ref.read(prefsProvider);
      if (prefs.getString(key) == period) return;
      unawaited(prefs.setString(key, period));
      ref
          .read(toastProvider.notifier)
          .warning(
            i18n.t(
              'billing:quota.warning',
              vars: {'percent': quota.usedPercent},
            ),
          );
    });
    if (balance == null) return const SizedBox.shrink();
    final amount = Text(
      balance.unlimited
          ? i18n.t('billing:usage.videoUnlimited')
          : i18n.t(
              'billing:usage.videoBalanceShort',
              vars: {'value': formatCredits(balance.balance)},
            ),
      style: TextStyle(fontSize: FontSizes.sm, color: tokens.ink),
    );
    final quota = balance.gptQuota;
    final quotaStatus = quota == null
        ? null
        : GptQuotaStatus(quota: quota, mode: balance.mode);
    return Material(
      color: tokens.hairSoft,
      borderRadius: compact ? BorderRadius.circular(Radii.md) : null,
      child: InkWell(
        onTap: () => context.push(Paths.billing('usage')),
        child: Padding(
          padding: EdgeInsets.symmetric(
            horizontal: compact ? 10 : 16,
            vertical: 8,
          ),
          child: compact
              ? Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [amount, ?quotaStatus],
                )
              : Row(
                  children: [
                    Expanded(child: amount),
                    if (quotaStatus != null) Expanded(child: quotaStatus),
                  ],
                ),
        ),
      ),
    );
  }
}
