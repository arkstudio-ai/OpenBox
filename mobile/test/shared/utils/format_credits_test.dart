import 'package:bossip_mobile/shared/utils/format.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('credits show two decimals at most, rounded half up', () {
    expect(formatCredits('10.157126000000'), '10.16');
    expect(formatCredits('14.000000000000'), '14');
    expect(formatCredits('3.75'), '3.75');
    expect(formatCredits('3.7'), '3.7');
    expect(formatCredits('0.045'), '0.05');
    expect(formatCredits('0.004'), '0');
    expect(formatCredits('1234567.891'), '1,234,567.89');
  });

  test('rounding carries into the whole part and across groups', () {
    expect(formatCredits('0.995'), '1');
    expect(formatCredits('999.999'), '1,000');
    expect(formatCredits('1.5E-7'), '0');
    expect(formatCredits('1.23456E+3'), '1,234.56');
  });

  test('a negative that rounds to nothing loses its sign', () {
    expect(formatCredits('-254.126'), '-254.13');
    expect(formatCredits('-0.004'), '0');
  });

  test('anything that is not a number is a dash', () {
    expect(formatCredits(null), '—');
    expect(formatCredits('abc'), '—');
    expect(formatCredits(''), '—');
  });
}
