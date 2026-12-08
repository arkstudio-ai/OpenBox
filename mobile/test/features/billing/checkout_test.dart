import 'package:bossip_mobile/features/billing/api/billing_api.dart';
import 'package:bossip_mobile/features/billing/checkout_link.dart';
import 'package:bossip_mobile/features/billing/state/billing_providers.dart';
import 'package:bossip_mobile/features/billing/widgets/purchase_tab.dart';
import 'package:bossip_mobile/features/workspace/state/active_workspace_store.dart';
import 'package:bossip_mobile/shared/appearance/theme_builder.dart';
import 'package:bossip_mobile/shared/appearance/tokens.dart';
import 'package:bossip_mobile/shared/i18n/i18n.dart';
import 'package:bossip_mobile/shared/models/billing.dart';
import 'package:bossip_mobile/shared/router/paths.dart';
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _Workspace extends ActiveWorkspaceController {
  @override
  Future<ActiveWorkspaceState> build() async =>
      const ActiveWorkspaceState(currentId: 'checkout-fixture');
}

void main() {
  test(
    'requests monthly-only plans and parses both configured gifts',
    () async {
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              expect(request.path, '/api/billing/plans');
              expect(request.headers['X-Billing-Plans'], 'monthly-only');
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: {
                    'plans': [
                      {
                        'id': 'free',
                        'prices_fen': {'monthly': 0},
                        'signup_gift_credits': '6675',
                        'completion_video_credits': '4725',
                      },
                    ],
                  },
                ),
              );
            },
          ),
        );
      final plan = (await BillingApi(dio).getPlans()).plans.single;
      expect(plan.signupGiftCredits, '6675');
      expect(plan.completionVideoCredits, '4725');
    },
  );

  testWidgets('shows an update message for the billing catalogue 426', (
    tester,
  ) async {
    SharedPreferences.setMockInitialValues({'bossip:lang': 'zh-CN'});
    final (prefs, bundle) = (await tester.runAsync(
      () async =>
          (await SharedPreferences.getInstance(), await I18nBundle.load()),
    ))!;
    final dio = Dio()
      ..interceptors.add(
        InterceptorsWrapper(
          onRequest: (request, handler) {
            expect(request.path, '/api/billing/plans');
            handler.reject(
              DioException.badResponse(
                statusCode: 426,
                requestOptions: request,
                response: Response(
                  requestOptions: request,
                  statusCode: 426,
                  data: {
                    'detail': {'code': 'BILLING_CLIENT_UPGRADE_REQUIRED'},
                  },
                ),
              ),
            );
          },
        ),
      );
    await tester.pumpWidget(
      ProviderScope(
        overrides: [
          activeWorkspaceProvider.overrideWith(_Workspace.new),
          billingApiProvider.overrideWithValue(BillingApi(dio)),
          billingBalanceProvider.overrideWith(
            (_) async => const CreditBalance(
              workspaceId: 'checkout-fixture',
              balance: '41600',
              mode: 'enforce',
            ),
          ),
          billingSubscriptionProvider.overrideWith(
            (_) async => BillingSubscription.fromJson({}),
          ),
          billingProvidersProvider.overrideWith((_) async => []),
          i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
        ],
        child: MaterialApp(
          theme: buildBossipTheme(BossipThemeName.default_, Brightness.light),
          home: Scaffold(body: BillingPurchaseTab(onOpenOrders: () {})),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('请更新应用后再购买。'), findsOneWidget);
    expect(find.text('重试'), findsNothing);
  });

  for (final (topup, upgrade) in [
    (false, false),
    (true, false),
    (false, true),
  ]) {
    testWidgets('confirms the quoted purchase (topup=$topup, upgrade=$upgrade)', (
      tester,
    ) async {
      final uri = Uri.parse(
        upgrade
            ? 'bossip-checkout://checkout/app/billing/purchase'
            : 'bossip-checkout://checkout/app/billing/purchase?coupon=save&kind=${topup ? 'topup&amount_fen=100000' : 'subscription'}',
      );
      final path = nativeCheckoutDestination(uri)!;
      expect(Uri.parse(path).path, Paths.billing('purchase'));
      SharedPreferences.setMockInitialValues({'bossip:lang': 'zh-CN'});
      final (prefs, bundle) = (await tester.runAsync(
        () async =>
            (await SharedPreferences.getInstance(), await I18nBundle.load()),
      ))!;
      final posts = <RequestOptions>[];
      final total = upgrade
          ? 66633
          : topup
          ? 80000
          : 47405;
      final dio = Dio()
        ..interceptors.add(
          InterceptorsWrapper(
            onRequest: (request, handler) {
              posts.add(request);
              final body = request.data as Map<String, dynamic>;
              final used = body['coupon_code'] == 'USED';
              handler.resolve(
                Response(
                  requestOptions: request,
                  data: used
                      ? {
                          'detail': {'code': 'RESELLER_COUPON_USED'},
                        }
                      : {
                          'id': 'fixture',
                          'status': 'paid',
                          'amount_fen': total,
                          'list_price_fen': upgrade
                              ? total
                              : topup
                              ? 100000
                              : 49900,
                          if (upgrade) 'upgrade': true,
                        },
                  statusCode: used ? 409 : 200,
                ),
                used,
              );
            },
          ),
        );
      // The substitute uses the same normalized HTTP error as the real API.
      dio.interceptors.add(
        InterceptorsWrapper(
          onResponse: (response, handler) {
            if (response.statusCode == 409) {
              handler.reject(
                DioException.badResponse(
                  statusCode: 409,
                  requestOptions: response.requestOptions,
                  response: response,
                ),
              );
            } else {
              handler.next(response);
            }
          },
        ),
      );
      var opened = false;
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            activeWorkspaceProvider.overrideWith(_Workspace.new),
            billingApiProvider.overrideWithValue(BillingApi(dio)),
            billingBalanceProvider.overrideWith(
              (_) async => const CreditBalance(
                workspaceId: 'checkout-fixture',
                balance: '41600',
                mode: 'enforce',
              ),
            ),
            billingPlansProvider.overrideWith(
              (_) async => BillingPlans.fromJson({
                'plans': [
                  {
                    'id': upgrade ? 'max' : 'pro',
                    'prices_fen': {'monthly': upgrade ? 99900 : 49900},
                    'credits': '52500',
                  },
                ],
                'topup': {'credits_per_yuan': '300'},
              }),
            ),
            billingSubscriptionProvider.overrideWith(
              (_) async => BillingSubscription.fromJson({
                'can_manage': true,
                if (upgrade) 'plan_id': 'pro',
                'upgrade_to_max': upgrade,
                'topup_allowed': topup,
              }),
            ),
            billingProvidersProvider.overrideWith(
              (_) async => [
                PaymentProviderInfo.fromJson({
                  'id': 'alipay',
                  'name': 'Alipay',
                }),
              ],
            ),
            i18nProvider.overrideWith(() => I18nController(bundle, prefs)),
          ],
          child: MaterialApp(
            theme: buildBossipTheme(BossipThemeName.default_, Brightness.light),
            home: Scaffold(
              body: BillingPurchaseTab(
                checkout: checkoutPrefill(Uri.parse(path)),
                onOpenOrders: () => opened = true,
              ),
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();
      if (!upgrade) {
        final field = find.widgetWithText(TextField, topup ? '充值券码' : '套餐券码');
        await tester.scrollUntilVisible(
          field,
          300,
          scrollable: find.byType(Scrollable).first,
        );
        expect(tester.widget<TextField>(field).controller?.text, 'save');

        await tester.enterText(field, 'USED');
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 500));
        await tester.pumpAndSettle();
        await tester.scrollUntilVisible(
          find.text('此券已使用。'),
          200,
          scrollable: find.byType(Scrollable).first,
        );
        expect(find.text('此券已使用。'), findsOneWidget);

        await tester.ensureVisible(field);
        await tester.enterText(field, 'save');
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 500));
        await tester.pumpAndSettle();
      } else {
        await tester.pump(const Duration(milliseconds: 500));
        await tester.pumpAndSettle();
      }
      final price = find.text(
        upgrade
            ? '立即升级实付 ¥666.33'
            : topup
            ? '券后实付 ¥800'
            : '券后实付 ¥474.05',
      );
      await tester.scrollUntilVisible(
        price,
        150,
        scrollable: find.byType(Scrollable).first,
      );
      final button = find.widgetWithText(
        FilledButton,
        upgrade
            ? '立即升级'
            : topup
            ? '充值'
            : '订购套餐',
      );
      await tester.scrollUntilVisible(
        button,
        100,
        scrollable: find.byType(Scrollable).first,
      );
      await tester.tap(button);
      await tester.pumpAndSettle();
      final order = posts.singleWhere(
        (request) => request.path == '/api/billing/orders',
      );
      if (upgrade) {
        expect(order.data, containsPair('upgrade', true));
        expect(order.data, isNot(contains('coupon_code')));
      } else {
        expect(order.data, containsPair('coupon_code', 'SAVE'));
      }
      expect(order.data, containsPair('expected_amount_fen', total));
      expect(
        order.data,
        topup
            ? containsPair('amount_fen', 100000)
            : containsPair('plan_id', upgrade ? 'max' : 'pro'),
      );
      expect(opened, isTrue);
      await tester.pumpWidget(const SizedBox());
      await tester.pumpAndSettle();
    });
  }
}
