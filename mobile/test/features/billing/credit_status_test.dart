import 'package:bossip_mobile/features/billing/state/billing_providers.dart';
import 'package:bossip_mobile/features/billing/widgets/credit_status.dart';
import 'package:bossip_mobile/shared/api/providers.dart';
import 'package:bossip_mobile/shared/appearance/tokens.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/billing.dart';
import 'package:bossip_mobile/shared/widgets/toast.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:intl/date_symbol_data_local.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  test('a legacy balance retains the video amount without a quota', () {
    final balance = CreditBalance.fromJson({
      'workspace_id': 'fixture',
      'balance': '6600.25',
      'mode': 'enforce',
    });
    expect(balance.balance, '6600.25');
    expect(balance.gptQuota, isNull);
  });

  test('only an enforced quota still inside its term stops sending', () {
    final now = DateTime.utc(2026, 12, 6);
    final full = GptQuota(
      usedPercent: 100,
      resetAt: now.add(const Duration(hours: 8)),
    );
    expect(full.exhausted('enforce', now: now), isTrue);
    expect(full.exhausted('shadow', now: now), isFalse);
    expect(full.exhausted('enforce', now: full.resetAt), isFalse);
    expect(const GptQuota(usedPercent: 100).exhausted('enforce'), isTrue);
  });

  testWidgets('warns once per period and shows the reset time when full', (
    tester,
  ) async {
    await initializeDateFormatting();
    SharedPreferences.setMockInitialValues({});
    final prefs = await SharedPreferences.getInstance();
    final reset = DateTime.now().add(const Duration(days: 1));
    var used = 80;
    final bundle = I18nBundle({
      'en-US': {
        'billing': {
          'usage': {'videoBalanceShort': '{{value}} video credits'},
          'quota': {
            'weeklyUsed': '{{percent}}% of weekly GPT quota used',
            'reset': 'Resets {{date}} Beijing time',
            'exhausted': 'GPT quota used up. Resumes {{date}} Beijing time.',
            'warning': 'Used {{percent}}% of GPT quota',
          },
        },
      },
    });
    final scope = ProviderContainer(
      overrides: [
        prefsProvider.overrideWithValue(prefs),
        i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
        billingBalanceProvider.overrideWith(
          (ref) async => CreditBalance(
            workspaceId: 'fixture',
            balance: '6600',
            mode: 'enforce',
            gptQuota: GptQuota(usedPercent: used, resetAt: reset),
          ),
        ),
      ],
    );
    addTearDown(scope.dispose);
    await tester.pumpWidget(
      UncontrolledProviderScope(
        container: scope,
        child: MaterialApp(
          theme: ThemeData(
            extensions: [
              BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
            ],
          ),
          home: const Scaffold(body: WorkspaceCreditStatus()),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('6,600 video credits'), findsOneWidget);
    expect(find.text('80% of weekly GPT quota used'), findsOneWidget);
    expect(scope.read(toastProvider).map((item) => item.text), [
      'Used 80% of GPT quota',
    ]);
    scope.read(toastProvider.notifier).clear();

    used = 93;
    scope.invalidate(billingBalanceProvider);
    await tester.pumpAndSettle();
    expect(find.text('93% of weekly GPT quota used'), findsOneWidget);
    expect(scope.read(toastProvider), isEmpty);

    used = 100;
    scope.invalidate(billingBalanceProvider);
    await tester.pumpAndSettle();
    expect(
      find.textContaining(
        RegExp(r'GPT quota used up\. Resumes .+ Beijing time'),
      ),
      findsOneWidget,
    );
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('a creative team workspace reads as unlimited, never as zero', (
    tester,
  ) async {
    await initializeDateFormatting();
    SharedPreferences.setMockInitialValues({'bossip:lang': 'zh-CN'});
    final prefs = await SharedPreferences.getInstance();
    final bundle = await I18nBundle.load();
    // What GET /api/billing/balance returns for a creative team workspace.
    final balance = CreditBalance.fromJson({
      'workspace_id': 'team',
      'balance': '0',
      'mode': 'enforce',
      'gpt_quota': {'used_percent': 100, 'reset_at': null, 'unlimited': true},
      'unlimited': true,
    });
    expect(balance.gptQuota!.exhausted('enforce'), isFalse);
    final scope = ProviderContainer(
      overrides: [
        prefsProvider.overrideWithValue(prefs),
        i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
        billingBalanceProvider.overrideWith((ref) async => balance),
      ],
    );
    addTearDown(scope.dispose);
    await tester.pumpWidget(
      UncontrolledProviderScope(
        container: scope,
        child: MaterialApp(
          theme: ThemeData(
            extensions: [
              BossipTokens.resolve(BossipThemeName.default_, Brightness.light),
            ],
          ),
          home: const Scaffold(body: WorkspaceCreditStatus()),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('视频积分不限'), findsOneWidget);
    expect(find.text('创意团队 · 对话不限额'), findsOneWidget);
    expect(find.textContaining('%'), findsNothing);
    await tester.pumpWidget(const SizedBox());
  });
}
