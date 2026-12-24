// The interests screen's wording (app/interests.py groups, shown after sign-in and from the account menu).
import 'package:flutter_test/flutter_test.dart';
import 'package:catchna/screens/interests.dart';

void main() {
  test('the save button says how many sections are followed', () {
    expect(followLabel(0), 'احفظ');
    expect(followLabel(1), 'تابع القسم ده');
    expect(followLabel(2), 'تابع القسمين دول');
    expect(followLabel(3), 'تابع ٣ أقسام');
    expect(followLabel(12), 'تابع ١٢ قسم');
    expect(dealsToday(2), 'عرضين النهارده');
    expect(dealsToday(3), '٣ عروض النهارده');
    expect(dealsToday(12), '١٢ عرض النهارده');
  });

  test('every frequency the server knows has a name', () {
    expect(frequencyNames.keys, ['instant', 'daily', 'weekly', 'off']);
  });
}
