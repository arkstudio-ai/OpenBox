import '../../shared/router/paths.dart';

const checkoutScheme = 'bossip-checkout';

String? nativeCheckoutDestination(Uri uri) {
  if (uri.scheme != checkoutScheme) return null;
  if (uri.host != 'checkout' || uri.path != Paths.billing('purchase')) {
    return Paths.billing('purchase');
  }
  return Uri(path: uri.path, query: uri.hasQuery ? uri.query : null).toString();
}

typedef CheckoutPrefill = ({String coupon, bool topup, int? amountFen});

CheckoutPrefill checkoutPrefill(Uri uri) {
  final rawCoupon = uri.queryParameters['coupon'] ?? '';
  final amount = int.tryParse(uri.queryParameters['amount_fen'] ?? '');
  return (
    coupon: rawCoupon.length > 64 ? rawCoupon.substring(0, 64) : rawCoupon,
    topup: uri.queryParameters['kind'] == 'topup',
    amountFen: amount != null && amount >= 100 && amount <= 10000000
        ? amount
        : null,
  );
}
