// Prices with piasters (mahdy 2026-12-24): "٤٤٫٩٥" / "89,7" read as 4495 / 897, so the card draws the pounds large
// and the fraction small and raised (Amazon's way), and plain text says the piasters in words.
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:catchna/format.dart';
import 'package:catchna/widgets/price.dart';

void main() {
  test('plain text: whole price as before, piasters in words, never rounded', () {
    expect(money(1299), '١٬٢٩٩ ج.م');
    expect(money(44.95), '٤٤ جنيه و٩٥ قرش');
    expect(money(89.7), '٨٩ جنيه و٧٠ قرش');
    expect(money(59 - 52.51), '٦ جنيه و٤٩ قرش');
    expect(money(null), '');
  });

  testWidgets('a card price: pounds and a separate small fraction', (tester) async {
    await tester.pumpWidget(const MaterialApp(
        home: Directionality(
            textDirection: TextDirection.rtl,
            child: Scaffold(body: Center(child: PriceText(44.95, style: TextStyle(fontSize: 20)))))));
    expect(find.text('٤٤'), findsOneWidget);
    final frac = tester.widget<Text>(find.text('٩٥'));
    expect(frac.style!.fontSize, closeTo(12, .01));
    // the fraction sits right after the pounds (left to right) and higher than them
    expect(tester.getTopLeft(find.text('٩٥')).dx, greaterThan(tester.getTopLeft(find.text('٤٤')).dx));
    expect(tester.takeException(), isNull);
  });

  testWidgets('a whole price stays one line of text', (tester) async {
    await tester.pumpWidget(const MaterialApp(
        home: Scaffold(body: PriceText(1299, style: TextStyle(fontSize: 20)))));
    expect(find.text('١٬٢٩٩ ج.م'), findsOneWidget);
  });
}
