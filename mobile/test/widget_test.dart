import 'package:flutter_test/flutter_test.dart';
import 'package:scoutmm/api.dart';
import 'package:scoutmm/format.dart';
import 'package:scoutmm/screens/search.dart';
import 'package:scoutmm/widgets/offer_card.dart';

void main() {
  test('prices are written in Arabic digits with the currency', () {
    expect(money(12500), '١٢٬٥٠٠ ج.م');
    expect(money(999), '٩٩٩ ج.م');
    expect(pct(15), '١٥٪');
  });

  test('stream lines are read one event each, bad lines skipped', () {
    final e = StreamEvent.parse('{"type": "done", "data": {"results": []}}');
    expect(e!.type, 'done');
    expect(e.data, {'results': []});
    expect(StreamEvent.parse('not json'), isNull);
    expect(StreamEvent.parse('   '), isNull);
  });

  test('store links go through the site, which counts them and adds the affiliate code', () {
    final u = Uri.parse(goUrl('https://www.amazon.eg/dp/X1?a=1&b=2', rank: 0, q: 'ايفون'));
    expect(u.path, '/go');
    expect(u.queryParameters['u'], 'https://www.amazon.eg/dp/X1?a=1&b=2');
    expect(u.queryParameters['src'], 'app');
    expect(u.queryParameters['rank'], '0');
  });

  test('the conversation sent back says what was shown, like the site', () {
    final s = ChatController.said({
      'action': 'search',
      'understood': 'بدور على ايفون',
      'results': [
        {'title': 'iPhone 15', 'price': 40000, 'store': 'Amazon'}
      ],
    });
    expect(s, contains('1) iPhone 15 - 40000 EGP (Amazon)'));
    expect(ChatController.said({'action': 'ask', 'question': 'مقاس كام؟'}), 'مقاس كام؟');
  });

  test('price history line: a real discount first, then a drop since last time', () {
    expect(historyLine({'price': 100, 'price_verdict': {'kind': 'real', 'days': 30}}), contains('خصم حقيقي'));
    expect(historyLine({'price': 100, 'previous_price': 120}), contains('نزل من'));
    expect(historyLine({'price': 100}), isNull);
  });
}
