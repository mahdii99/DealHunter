// The site's services the app gained (mahdy 2026-12-21): price history, saving results, price pages.
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:catchna/saved.dart';
import 'package:catchna/screens/prices.dart';
import 'package:catchna/theme.dart';
import 'package:catchna/widgets/offer_card.dart';
import 'package:catchna/widgets/price_chart.dart';

Widget _app(Widget child, [Brightness b = Brightness.light]) => MaterialApp(
      theme: appTheme(b),
      home: Directionality(textDirection: TextDirection.rtl, child: Scaffold(body: child)),
    );

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets('the price chart shows the lowest and highest price it read', (tester) async {
    final now = DateTime.now().millisecondsSinceEpoch / 1000;
    await tester.pumpWidget(_app(PriceChart(points: [
      {'price': 20000, 'seen_at': now - 40 * 86400},
      {'price': 18500, 'seen_at': now - 10 * 86400},
    ], now: 19000)));
    expect(find.text('أقل سعر: ١٨٬٥٠٠ ج.م'), findsOneWidget);
    expect(find.text('أعلى سعر: ٢٠٬٠٠٠ ج.م'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('no history yet: says so instead of an empty chart', (tester) async {
    await tester.pumpWidget(_app(const PriceChart(points: [], now: 19000)));
    expect(find.textContaining('لسه بنجمع تاريخ سعره'), findsOneWidget);
  });

  testWidgets('a seller\'s ad says so, never "in stock, checked"', (tester) async {
    const offer = {'title': 'iPhone XS Max', 'price': 12150, 'store': 'ads.example', 'url': 'https://ads.example/1',
      'verified': true, 'seller_ad': true, 'condition': 'used'};
    await tester.pumpWidget(_app(ListView(children: const [OfferCard(offer: offer, index: 0, rank: 0)])));
    expect(find.text('إعلان من بائع'), findsOneWidget);
    expect(find.text('متوفر، اتأكدنا'), findsNothing);
  });

  testWidgets('a result can be saved and taken out again', (tester) async {
    await Saved.instance.load();
    const offer = {'title': 'Redmi 15C', 'price': 6999, 'store': 'Jumia', 'url': 'https://www.jumia.com.eg/x'};
    await tester.pumpWidget(_app(ListView(children: const [OfferCard(offer: offer, index: 0, rank: 0)])));
    await tester.tap(find.text('احفظ'));
    await tester.pumpAndSettle();
    expect(Saved.instance.has(offer['url'] as String), isTrue);
    expect(find.text('محفوظ'), findsOneWidget);
    await tester.tap(find.text('محفوظ'));
    await tester.pumpAndSettle();
    expect(Saved.instance.value, isEmpty);
  });

  for (final b in Brightness.values) {
    testWidgets('${b.name} mode: a product of the price index draws with its trend', (tester) async {
      await tester.pumpWidget(_app(
          ListView(children: const [
            ProductRow({
              'slug': 'lg-55',
              'name': 'LG UHD 55 Inch',
              'price': 17000,
              'store_name': 'جوميا',
              'stores': 3,
              'change': -0.1,
            }),
          ]),
          b));
      expect(find.text('LG UHD 55 Inch'), findsOneWidget);
      expect(find.text('أرخص سعر في جوميا، من ٣ متاجر'), findsOneWidget);
      expect(find.byIcon(Icons.arrow_downward_rounded), findsOneWidget);
      expect(tester.takeException(), isNull);
    });
  }
}
