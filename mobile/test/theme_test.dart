import 'dart:math';

import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:catchna/theme.dart';
import 'package:catchna/widgets/offer_card.dart';

double _lum(Color c) {
  double ch(double v) => v <= 0.03928 ? v / 12.92 : pow((v + 0.055) / 1.055, 2.4).toDouble();
  return 0.2126 * ch(c.r) + 0.7152 * ch(c.g) + 0.0722 * ch(c.b);
}

double contrast(Color a, Color b) {
  final x = _lum(a), y = _lum(b);
  return (max(x, y) + 0.05) / (min(x, y) + 0.05);
}

void main() {
  for (final b in Brightness.values) {
    test('${b.name} mode: text and buttons readable (4.5:1 or better)', () {
      final t = appTheme(b), cs = t.colorScheme, brand = t.extension<Brand>()!;
      expect(contrast(cs.onSurface, cs.surface), greaterThanOrEqualTo(4.5));
      expect(contrast(cs.onSurfaceVariant, cs.surface), greaterThanOrEqualTo(4.5));
      expect(contrast(cs.onSurfaceVariant, cs.surfaceContainer), greaterThanOrEqualTo(4.5));
      expect(contrast(cs.onPrimary, cs.primary), greaterThanOrEqualTo(4.5));
      expect(contrast(brand.ink, brand.soft), greaterThanOrEqualTo(4.5));
      expect(contrast(brand.deal, brand.dealSoft), greaterThanOrEqualTo(4.5));
      expect(contrast(brand.deal, cs.surfaceContainer), greaterThanOrEqualTo(4.5));
      expect(contrast(brand.ok, cs.surfaceContainer), greaterThanOrEqualTo(4.5));
    });

    testWidgets('${b.name} mode: an offer card draws', (tester) async {
      await tester.pumpWidget(MaterialApp(
        theme: appTheme(b),
        home: Directionality(
          textDirection: TextDirection.rtl,
          child: Scaffold(
            body: ListView(children: const [
              OfferCard(index: 0, rank: 0, offer: {
                'title': 'Samsung Galaxy A56 5G 256GB',
                'price': 21999,
                'old_price': 24999,
                'discount_pct': 12,
                'store': 'Amazon',
                'verified': true,
                'best_deal': true,
                'url': 'https://www.amazon.eg/dp/X',
              }),
            ]),
          ),
        ),
      ));
      expect(find.text('Samsung Galaxy A56 5G 256GB'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });
  }

  test('the app opens light unless the shopper chose otherwise', () {
    expect(ThemeChoice.instance.value, ThemeMode.light);
  });
}
