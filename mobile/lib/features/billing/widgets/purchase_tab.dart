import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/api_error.dart';
import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/i18n/i18n.dart';
import '../../../shared/models/billing.dart';
import '../../../shared/utils/format.dart';
import '../../../shared/widgets/toast.dart';
import '../api/billing_api.dart';
import '../checkout_link.dart';
import '../payment/payment_launcher.dart';
import '../state/billing_providers.dart';
import 'billing_widgets.dart';
import 'checkout_coupon.dart';
import 'purchase_controls.dart';

class BillingPurchaseTab extends ConsumerStatefulWidget {
  const BillingPurchaseTab({
    super.key,
    required this.onOpenOrders,
    this.checkout,
  });

  final VoidCallback onOpenOrders;
  final CheckoutPrefill? checkout;

  @override
  ConsumerState<BillingPurchaseTab> createState() => _BillingPurchaseTabState();
}

class _BillingPurchaseTabState extends ConsumerState<BillingPurchaseTab> {
  late final _topup = TextEditingController(
    text: _editableFen(
      widget.checkout?.topup == true
          ? widget.checkout?.amountFen ?? 1000
          : 1000,
    ),
  );
  late final _subscriptionCoupon = TextEditingController(
    text: widget.checkout?.topup == false ? widget.checkout?.coupon : null,
  );
  late final _topupCoupon = TextEditingController(
    text: widget.checkout?.topup == true ? widget.checkout?.coupon : null,
  );

  String get _subscriptionCode => _subscriptionCoupon.text.trim().toUpperCase();
  String get _topupCode => _topupCoupon.text.trim().toUpperCase();
  String? _selectedProvider;
  bool _busy = false;
  String? _attemptSignature;
  String? _attemptKey;
  String? _operationError;

  @override
  void dispose() {
    _topup.dispose();
    _subscriptionCoupon.dispose();
    _topupCoupon.dispose();
    super.dispose();
  }

  String? _provider(List<PaymentProviderInfo> providers) {
    if (providers.any((item) => item.id == _selectedProvider)) {
      return _selectedProvider;
    }
    for (final item in providers) {
      if (item.id == 'alipay') return item.id;
    }
    return providers.isEmpty ? null : providers.first.id;
  }

  PaymentProviderInfo? _providerInfo(
    List<PaymentProviderInfo> providers,
    String? id,
  ) {
    for (final provider in providers) {
      if (provider.id == id) return provider;
    }
    return null;
  }

  String _requestKey(String signature) {
    if (_attemptSignature != signature || _attemptKey == null) {
      _attemptSignature = signature;
      _attemptKey = newPaymentRequestKey();
    }
    return _attemptKey!;
  }

  Future<void> _subscribe(
    BillingPlan plan,
    PaymentProviderInfo provider,
    PaymentQuote? quote,
  ) async {
    final quoted = quote?.amountFen;
    final upgrade = quote?.upgrade ?? false;
    final code = _subscriptionCode;
    if (_busy || plan.id == 'free' || (code.isNotEmpty && quoted == null)) {
      return;
    }
    setState(() {
      _busy = true;
      _operationError = null;
    });
    final i18n = ref.read(i18nProvider);
    try {
      final signature =
          '${provider.id}:${plan.id}:monthly:$code:${quoted ?? ''}';
      final order = await ref
          .read(billingApiProvider)
          .createSubscriptionOrder(
            provider: provider.id,
            planId: plan.id,
            cycle: 'monthly',
            requestKey: _requestKey(signature),
            couponCode: code.isEmpty ? null : code,
            expectedAmountFen: quoted,
            upgrade: upgrade,
          );
      final result = await ref
          .read(paymentLauncherProvider)
          .launch(order, provider);
      if (result.order.status == 'paid') {
        _attemptKey = null;
        ref
            .read(toastProvider.notifier)
            .success(i18n.t('billing:plans.paymentConfirmed'));
      }
      if (mounted) {
        invalidateBilling(ref);
        widget.onOpenOrders();
      }
    } catch (error) {
      _reportOrderError(error);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _topUp(
    int amountFen,
    PaymentProviderInfo provider,
    int? quoted,
  ) async {
    final code = _topupCode;
    if (_busy || (code.isNotEmpty && quoted == null)) return;
    setState(() {
      _busy = true;
      _operationError = null;
    });
    final i18n = ref.read(i18nProvider);
    try {
      final signature = '${provider.id}:$amountFen:$code:${quoted ?? ''}';
      final order = await ref
          .read(billingApiProvider)
          .createTopupOrder(
            provider: provider.id,
            amountFen: amountFen,
            requestKey: _requestKey(signature),
            couponCode: code.isEmpty ? null : code,
            expectedAmountFen: quoted,
          );
      final result = await ref
          .read(paymentLauncherProvider)
          .launch(order, provider);
      if (result.order.status == 'paid') {
        _attemptKey = null;
        ref
            .read(toastProvider.notifier)
            .success(
              i18n.t(
                'billing:usage.paid',
                vars: {'value': formatCredits(result.order.credits)},
              ),
            );
      }
      if (mounted) {
        invalidateBilling(ref);
        widget.onOpenOrders();
      }
    } catch (error) {
      _reportOrderError(error);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  void _reportOrderError(Object error) {
    if (!mounted) return;
    final key = couponErrorKey(error);
    if (key == 'billing:coupon.errors.PAYMENT_PRICE_CHANGED') {
      ref.invalidate(couponQuoteProvider);
    }
    setState(() => _operationError = key ?? 'billing:usage.paymentError');
  }

  AsyncValue<PaymentQuote>? _quote(
    String code,
    String? provider, {
    String? planId,
    int? amountFen,
    bool quoteUpgrade = false,
  }) {
    if (provider == null ||
        (code.isEmpty ? !quoteUpgrade : !validCoupon(code))) {
      return null;
    }
    return ref.watch(
      couponQuoteProvider((
        provider: provider,
        code: code.isEmpty ? null : code,
        planId: planId,
        amountFen: amountFen,
      )),
    );
  }

  PaymentQuote? _usableQuote(AsyncValue<PaymentQuote>? quote) =>
      quote == null || quote.isLoading || quote.hasError
      ? null
      : quote.valueOrNull;

  @override
  Widget build(BuildContext context) {
    final i18n = ref.watch(i18nProvider);
    final tokens = context.tokens;
    final balance = ref.watch(billingBalanceProvider);
    final plans = ref.watch(billingPlansProvider);
    final subscription = ref.watch(billingSubscriptionProvider);
    final providers = ref.watch(billingProvidersProvider);
    final providerItems =
        providers.valueOrNull ?? const <PaymentProviderInfo>[];
    final providerId = _provider(providerItems);
    final selectedProvider = _providerInfo(providerItems, providerId);
    final rules = plans.valueOrNull?.topup;
    final current = subscription.valueOrNull;
    final permittedProvider = current?.canManage == true ? providerId : null;
    final selectedAmount = _parseFen(_topup.text);
    final validAmount =
        rules != null &&
            selectedAmount != null &&
            selectedAmount >= rules.minAmountFen &&
            selectedAmount <= rules.maxAmountFen
        ? selectedAmount
        : null;
    final topupQuote = current?.topupAllowed == true && validAmount != null
        ? _quote(_topupCode, permittedProvider, amountFen: validAmount)
        : null;
    final topupPrice = _usableQuote(topupQuote)?.amountFen;
    final paidPlans =
        plans.valueOrNull?.plans.where(
          (plan) => plan.id != 'free' && plan.yearlyPriceFen == 0,
        ) ??
        const <BillingPlan>[];
    final subscriptionQuotes = {
      for (final plan in paidPlans)
        plan.id: _quote(
          _subscriptionCode,
          permittedProvider,
          planId: plan.id,
          quoteUpgrade: plan.id == 'max' && current?.upgradeToMax == true,
        ),
    };
    final confirmedQuotes = subscriptionQuotes.map(
      (plan, quote) => MapEntry(plan, _usableQuote(quote)),
    );
    final planError = plans.error;
    final planFailure = planError == null ? null : apiErrorOf(planError);
    final updateRequired =
        planFailure?.status == 426 &&
        planFailure?.code == 'BILLING_CLIENT_UPGRADE_REQUIRED';
    final hasError =
        balance.hasError ||
        plans.hasError ||
        subscription.hasError ||
        providers.hasError;

    return I18nScope(
      state: i18n,
      child: RefreshIndicator(
        onRefresh: () async => invalidateBilling(ref),
        child: ListView(
          padding: const EdgeInsets.fromLTRB(16, 12, 16, 32),
          children: [
            CreditBalanceCard(
              balance: balance.valueOrNull?.balance,
              unlimited: balance.valueOrNull?.unlimited ?? false,
              quota: balance.valueOrNull?.gptQuota,
              mode: balance.valueOrNull?.mode,
              footer: subscription.valueOrNull == null
                  ? null
                  : _SubscriptionLine(subscription.valueOrNull!),
            ),
            if (hasError) ...[
              const SizedBox(height: 12),
              BillingErrorBar(
                label: i18n.t(
                  updateRequired
                      ? 'app_update:purchaseRequired'
                      : 'billing:usage.loadError',
                ),
                onRetry: updateRequired ? null : () => invalidateBilling(ref),
              ),
            ],
            if ((plans.isLoading || subscription.isLoading) &&
                plans.valueOrNull == null) ...[
              const SizedBox(height: 28),
              Center(
                child: CircularProgressIndicator(
                  strokeWidth: 2,
                  color: tokens.a700,
                ),
              ),
            ],
            if (plans.valueOrNull case final catalog?) ...[
              if (subscription.valueOrNull case final current?) ...[
                const SizedBox(height: 22),
                _SectionHeader(
                  title: i18n.t('billing:plans.title'),
                  trailing: Wrap(
                    spacing: 8,
                    runSpacing: 8,
                    crossAxisAlignment: WrapCrossAlignment.center,
                    children: [
                      if (providerItems.isNotEmpty)
                        BillingProviderPicker(
                          providers: providerItems,
                          value: providerId,
                          onChanged: _busy
                              ? null
                              : (value) =>
                                    setState(() => _selectedProvider = value),
                        ),
                    ],
                  ),
                ),
                const SizedBox(height: 12),
                if (catalog.plans.any((plan) => plan.yearlyPriceFen > 0))
                  Text(i18n.t('billing:usage.paymentUnavailable'))
                else ...[
                  if (permittedProvider != null) ...[
                    CouponField(
                      controller: _subscriptionCoupon,
                      enabled: !_busy,
                      onChanged: (_) => setState(() => _operationError = null),
                    ),
                    const SizedBox(height: 12),
                  ],
                  for (final plan in catalog.plans) ...[
                    _PlanCard(
                      plan: plan,
                      quote: subscriptionQuotes[plan.id],
                      upgradeOnly: _subscriptionCode.isEmpty,
                      subscription: current,
                      enabled:
                          !_busy &&
                          selectedProvider != null &&
                          current.canManage &&
                          plan.id != 'free' &&
                          ((_subscriptionCode.isEmpty &&
                                  (plan.id != 'max' ||
                                      !current.upgradeToMax)) ||
                              confirmedQuotes[plan.id] != null),
                      busy: _busy,
                      onPressed: selectedProvider == null
                          ? null
                          : () => _subscribe(
                              plan,
                              selectedProvider,
                              confirmedQuotes[plan.id],
                            ),
                    ),
                    const SizedBox(height: 12),
                  ],
                ],
                if (current.queued.isNotEmpty) ...[
                  const SizedBox(height: 4),
                  BillingCard(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          i18n.t('billing:plans.queued'),
                          style: TextStyle(
                            fontSize: FontSizes.sm,
                            fontWeight: FontWeight.w500,
                            color: tokens.ink,
                          ),
                        ),
                        const SizedBox(height: 7),
                        for (final term in current.queued)
                          Padding(
                            padding: const EdgeInsets.only(top: 5),
                            child: Text(
                              i18n.t(
                                'billing:plans.scheduled',
                                vars: {
                                  'name': i18n.t(
                                    'billing:plans.names.${term.planId}',
                                  ),
                                  'date': term.startsAt == null
                                      ? '—'
                                      : formatDateTime(
                                          term.startsAt!,
                                          i18n.language,
                                        ),
                                },
                              ),
                              style: TextStyle(
                                fontSize: FontSizes.xs,
                                color: tokens.n600,
                              ),
                            ),
                          ),
                      ],
                    ),
                  ),
                ],
                const SizedBox(height: 18),
                BillingTopupCard(
                  controller: _topup,
                  rules: catalog.topup,
                  allowed: current.topupAllowed,
                  canManage: current.canManage,
                  providers: providerItems,
                  providerId: providerId,
                  busy: _busy,
                  onProviderChanged: (value) =>
                      setState(() => _selectedProvider = value),
                  onPreset: (amountFen) =>
                      setState(() => _topup.text = _editableFen(amountFen)),
                  onAmountChanged: (_) =>
                      setState(() => _operationError = null),
                  coupon: permittedProvider == null
                      ? null
                      : Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            CouponField(
                              controller: _topupCoupon,
                              enabled: !_busy,
                              topup: true,
                              onChanged: (_) =>
                                  setState(() => _operationError = null),
                            ),
                            if (topupQuote != null) CouponPrice(topupQuote),
                          ],
                        ),
                  onSubmit:
                      selectedProvider == null ||
                          validAmount == null ||
                          (_topupCode.isNotEmpty && topupPrice == null)
                      ? null
                      : () => _topUp(validAmount, selectedProvider, topupPrice),
                ),
                const SizedBox(height: 12),
                BillingCard(
                  padding: EdgeInsets.zero,
                  child: Material(
                    type: MaterialType.transparency,
                    child: Theme(
                      data: Theme.of(
                        context,
                      ).copyWith(dividerColor: Colors.transparent),
                      child: ExpansionTile(
                        title: Text(
                          i18n.t('billing:plans.rulesTitle'),
                          style: TextStyle(
                            fontSize: FontSizes.sm,
                            fontWeight: FontWeight.w500,
                            color: tokens.ink,
                          ),
                        ),
                        childrenPadding: const EdgeInsets.fromLTRB(
                          18,
                          0,
                          18,
                          18,
                        ),
                        children: [
                          for (final key in [
                            'periods',
                            'balance',
                            'renewal',
                            'topup',
                          ])
                            Padding(
                              padding: const EdgeInsets.only(top: 8),
                              child: Row(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    '• ',
                                    style: TextStyle(color: tokens.n600),
                                  ),
                                  Expanded(
                                    child: Text(
                                      i18n.t(
                                        'billing:plans.rules.$key',
                                        vars: {
                                          'min': formatFen(
                                            catalog.topup.minAmountFen,
                                          ),
                                          'max': formatFen(
                                            catalog.topup.maxAmountFen,
                                          ),
                                          'rate': catalog.topup.creditsPerYuan,
                                        },
                                      ),
                                      style: TextStyle(
                                        fontSize: FontSizes.xs,
                                        height: 1.55,
                                        color: tokens.n600,
                                      ),
                                    ),
                                  ),
                                ],
                              ),
                            ),
                        ],
                      ),
                    ),
                  ),
                ),
              ],
            ],
            if (_operationError case final error?) ...[
              const SizedBox(height: 12),
              Text(
                i18n.t(error),
                style: TextStyle(fontSize: FontSizes.xs, color: tokens.danger),
              ),
            ],
          ],
        ),
      ),
    );
  }
}

class _SubscriptionLine extends StatelessWidget {
  const _SubscriptionLine(this.subscription);

  final BillingSubscription subscription;

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    final i18n = I18nScope.of(context);
    return Wrap(
      spacing: 12,
      runSpacing: 5,
      alignment: WrapAlignment.spaceBetween,
      children: [
        Text(
          i18n.t(
            'billing:plans.activePlan',
            vars: {
              'name': i18n.t('billing:plans.names.${subscription.planId}'),
            },
          ),
          style: TextStyle(fontSize: FontSizes.xs, color: tokens.n600),
        ),
        if (subscription.endsAt != null)
          Text(
            i18n.t(
              'billing:plans.expires',
              vars: {
                'date': formatDateTime(subscription.endsAt!, i18n.language),
              },
            ),
            style: TextStyle(fontSize: FontSizes.xs, color: tokens.n600),
          ),
      ],
    );
  }
}

class _SectionHeader extends StatelessWidget {
  const _SectionHeader({required this.title, required this.trailing});

  final String title;
  final Widget trailing;

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text(
          title,
          style: TextStyle(
            fontSize: FontSizes.lg,
            fontWeight: FontWeight.w500,
            color: tokens.ink,
          ),
        ),
        const SizedBox(height: 10),
        trailing,
      ],
    );
  }
}

class _PlanCard extends StatelessWidget {
  const _PlanCard({
    required this.plan,
    required this.subscription,
    required this.enabled,
    required this.busy,
    required this.onPressed,
    this.quote,
    this.upgradeOnly = false,
  });

  final bool upgradeOnly;
  final AsyncValue<PaymentQuote>? quote;
  final BillingPlan plan;
  final BillingSubscription subscription;
  final bool enabled;
  final bool busy;
  final VoidCallback? onPressed;

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    final i18n = I18nScope.of(context);
    final current = plan.id == subscription.planId;
    final scheduledStart = subscription.queued.isNotEmpty
        ? subscription.queued.last.endsAt
        : subscription.endsAt;
    String action;
    if (plan.id == 'free') {
      action = i18n.t(
        current ? 'billing:plans.current' : 'billing:plans.freeFallback',
      );
    } else if (!subscription.canManage) {
      action = i18n.t('billing:plans.managerOnly');
    } else if (quote?.valueOrNull?.upgrade == true) {
      action = i18n.t('billing:plans.upgradeAction');
    } else {
      action = i18n.t(
        scheduledStart == null
            ? 'billing:plans.subscribe'
            : 'billing:plans.renew',
      );
    }
    return BillingCard(
      highlighted: plan.recommended,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              Expanded(
                child: Text(
                  i18n.t('billing:plans.names.${plan.id}'),
                  style: TextStyle(
                    fontSize: FontSizes.base,
                    fontWeight: FontWeight.w500,
                    color: tokens.ink,
                  ),
                ),
              ),
              if (current || plan.recommended)
                Container(
                  padding: const EdgeInsets.symmetric(
                    horizontal: 9,
                    vertical: 4,
                  ),
                  decoration: BoxDecoration(
                    color: plan.recommended ? tokens.ink : tokens.n200,
                    borderRadius: BorderRadius.circular(Radii.full),
                  ),
                  child: Text(
                    i18n.t(
                      current
                          ? 'billing:plans.current'
                          : 'billing:plans.recommended',
                    ),
                    style: TextStyle(
                      fontSize: FontSizes.xs,
                      color: plan.recommended ? tokens.bg : tokens.ink,
                    ),
                  ),
                ),
            ],
          ),
          const SizedBox(height: 15),
          Wrap(
            crossAxisAlignment: WrapCrossAlignment.end,
            spacing: 5,
            children: [
              Text(
                '¥${formatFen(plan.monthlyPriceFen)}',
                style: TextStyle(
                  fontSize: FontSizes.xl2,
                  fontWeight: FontWeight.w500,
                  color: tokens.ink,
                ),
              ),
              if (plan.id != 'free')
                Padding(
                  padding: const EdgeInsets.only(bottom: 3),
                  child: Text(
                    i18n.t('billing:plans.per.monthly'),
                    style: TextStyle(
                      fontSize: FontSizes.xs,
                      color: tokens.n600,
                    ),
                  ),
                ),
            ],
          ),
          const SizedBox(height: 10),
          Text(
            i18n.t(
              plan.id == 'free'
                  ? 'billing:plans.signup'
                  : 'billing:plans.allowance.monthly',
              vars: {
                'credits': formatCredits(
                  plan.id == 'free'
                      ? plan.signupGiftCredits ?? '0'
                      : plan.credits,
                ),
              },
            ),
            style: TextStyle(
              fontSize: FontSizes.sm,
              fontWeight: FontWeight.w500,
              color: tokens.ink,
            ),
          ),
          const SizedBox(height: 12),
          for (final label in [
            i18n.t(
              plan.id == 'free'
                  ? 'billing:plans.trialGpt'
                  : 'billing:plans.weeklyGpt',
            ),
            if (plan.id == 'free')
              i18n.t(
                'billing:plans.completion',
                vars: {
                  'credits': formatCredits(plan.completionVideoCredits ?? '0'),
                },
              )
            else
              i18n.t('billing:plans.cloudDesktop'),
            if (plan.id != 'free') i18n.t('billing:plans.topupAvailable'),
          ])
            Padding(
              padding: const EdgeInsets.only(bottom: 7),
              child: Row(
                children: [
                  Icon(Icons.check, size: 15, color: tokens.n700),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      label,
                      style: TextStyle(
                        fontSize: FontSizes.xs,
                        color: tokens.n700,
                      ),
                    ),
                  ),
                ],
              ),
            ),
          if (quote case final price?)
            CouponPrice(price, upgradeOnly: upgradeOnly),
          const SizedBox(height: 7),
          FilledButton(
            onPressed: enabled ? onPressed : null,
            style: billingPrimaryButton(tokens).copyWith(
              backgroundColor: WidgetStatePropertyAll(
                plan.recommended ? tokens.ink : tokens.n200,
              ),
              foregroundColor: WidgetStatePropertyAll(
                plan.recommended ? tokens.bg : tokens.ink,
              ),
            ),
            child: Text(
              busy && enabled ? i18n.t('billing:usage.creatingOrder') : action,
            ),
          ),
        ],
      ),
    );
  }
}

String _editableFen(int fen) => formatFen(fen).replaceAll(',', '');

int? _parseFen(String raw) {
  final match = RegExp(r'^(\d+)(?:\.(\d{1,2}))?$').firstMatch(raw.trim());
  if (match == null) return null;
  final yuan = int.tryParse(match.group(1)!);
  if (yuan == null) return null;
  final fraction = match.group(2) ?? '';
  final fen = fraction.isEmpty ? 0 : int.parse(fraction.padRight(2, '0'));
  return yuan * 100 + fen;
}
