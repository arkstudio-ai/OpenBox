import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../shared/api/api_error.dart';
import '../../../shared/appearance/tokens.dart';
import '../../../shared/appearance/type_scale.dart';
import '../../../shared/models/billing.dart';
import '../../../shared/utils/format.dart';
import 'billing_widgets.dart';

bool validCoupon(String code) => RegExp(r'^[A-Z0-9_-]{1,64}$').hasMatch(code);

String? couponErrorKey(Object error) {
  final code = apiErrorOf(error)?.code;
  if (code == null) return null;
  if (code.startsWith('RESELLER_COUPON_') ||
      code.startsWith('UPGRADE_') ||
      code == 'RESELLER_TOPUP_DISCOUNT_TOO_SMALL' ||
      code == 'PAYMENT_PRICE_CHANGED') {
    return 'billing:coupon.errors.$code';
  }
  return null;
}

class CouponField extends StatelessWidget {
  const CouponField({
    super.key,
    required this.controller,
    required this.enabled,
    required this.onChanged,
    this.topup = false,
  });

  final TextEditingController controller;
  final bool enabled;
  final bool topup;
  final ValueChanged<String> onChanged;

  @override
  Widget build(BuildContext context) {
    final i18n = I18nScope.of(context);
    final code = controller.text.trim().toUpperCase();
    return TextField(
      controller: controller,
      enabled: enabled,
      textCapitalization: TextCapitalization.characters,
      autocorrect: false,
      maxLength: 64,
      onChanged: onChanged,
      decoration: InputDecoration(
        labelText: i18n.t(
          topup ? 'billing:coupon.topup' : 'billing:coupon.subscription',
        ),
        errorText: code.isNotEmpty && !validCoupon(code)
            ? i18n.t('billing:coupon.invalid')
            : null,
        counterText: '',
      ),
    );
  }
}

class CouponPrice extends StatelessWidget {
  const CouponPrice(this.quote, {super.key, this.upgradeOnly = false});

  final AsyncValue<PaymentQuote> quote;
  final bool upgradeOnly;

  @override
  Widget build(BuildContext context) {
    final i18n = I18nScope.of(context);
    final tokens = context.tokens;
    if (upgradeOnly &&
        quote is AsyncData<PaymentQuote> &&
        quote.valueOrNull?.upgrade != true) {
      return const SizedBox.shrink();
    }
    return Padding(
      padding: const EdgeInsets.only(top: 8),
      child: Text(
        quote.when(
          skipLoadingOnRefresh: false,
          data: (price) => i18n.t(
            upgradeOnly ? 'billing:plans.upgradeTotal' : 'billing:coupon.total',
            vars: {'amount': formatFen(price.amountFen)},
          ),
          error: (error, _) => i18n.t(
            couponErrorKey(error) ??
                (upgradeOnly
                    ? 'billing:plans.upgradeFailed'
                    : 'billing:coupon.failed'),
          ),
          loading: () => i18n.t(
            upgradeOnly
                ? 'billing:plans.upgradeChecking'
                : 'billing:coupon.checking',
          ),
        ),
        style: TextStyle(
          fontSize: FontSizes.sm,
          color: quote.hasError ? tokens.dangerInk : tokens.ink,
        ),
      ),
    );
  }
}
