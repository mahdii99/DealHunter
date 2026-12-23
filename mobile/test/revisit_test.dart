import 'package:catchna/revisit.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  SharedPreferences.setMockInitialValues({});

  Map<String, dynamic> answer(num price, String request) => {
        'action': 'search',
        'request': request,
        'results': [
          {'url': 'u1', 'price': price, 'checked_at': 1, 'store': 'B.TECH'},
          {'url': 'u2', 'price': 30000, 'store': 'x'},
        ],
      };

  test('only checked prices from an earlier visit are compared', () {
    const t0 = 1700000000;
    final r = Revisit.instance;
    final first = r.mark(answer(24890, 'إنفينكس نوت ٦٠ برو'), now: t0);
    expect(first['revisit'], isNull);
    final same = r.mark(answer(24500, 'انفينكس نوت 60 برو'), now: t0 + 600);
    expect(same['revisit'], isNull);
    final later = r.mark(answer(23900, 'انفينكس نوت 60 برو'), now: t0 + 48 * 3600);
    expect(later['revisit'], true);
    final p = (later['results'] as List)[0] as Map<String, dynamic>;
    expect(p['since']['price'], 24500);
    expect(((later['results'] as List)[1] as Map).containsKey('since'), isFalse);
    expect(Revisit.line(p), contains('نزل'));
    final redraw = r.mark(answer(23900, 'x'), now: t0 + 48 * 3600 + 60);
    expect(((redraw['results'] as List)[0] as Map)['since']['price'], 24500);
  });
}
