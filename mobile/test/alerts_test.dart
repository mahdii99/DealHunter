// Price-drop alerts on the phone (mahdy 2026-12-22): the bell on the first screen, each alert rung once.
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:catchna/notify.dart';
import 'package:catchna/theme.dart';
import 'package:catchna/widgets/alerts_bell.dart';

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  test('the first check only remembers where the alerts are: old ones never ring all at once', () async {
    final old = [
      {'id': 7, 'title': 'السعر نزل', 'seen': false},
      {'id': 5, 'title': 'قديم', 'seen': true},
    ];
    expect(await PhoneAlerts.showNew(old), 0);
    expect((await SharedPreferences.getInstance()).getInt('alerts_shown_up_to'), 7);
  });

  test('an alert read in the app is never shown later', () async {
    await PhoneAlerts.markShown([
      {'id': 3},
      {'id': 9},
    ]);
    expect((await SharedPreferences.getInstance()).getInt('alerts_shown_up_to'), 9);
    await PhoneAlerts.markShown([
      {'id': 4},
    ]);
    expect((await SharedPreferences.getInstance()).getInt('alerts_shown_up_to'), 9);
  });

  testWidgets('the bell opens the alerts screen; signed out it asks to sign in', (tester) async {
    await tester.pumpWidget(MaterialApp(
      theme: appTheme(Brightness.light),
      home: Directionality(
          textDirection: TextDirection.rtl, child: Scaffold(appBar: AppBar(actions: const [AlertsBell()]))),
    ));
    await tester.tap(find.byType(AlertsBell));
    await tester.pumpAndSettle();
    expect(find.text('التنبيهات'), findsOneWidget);
    expect(find.text('سجّل الدخول'), findsOneWidget);
    await tester.tap(find.text('سجّل الدخول'));
    await tester.pumpAndSettle();
    expect(goToTab.value, accountTab); // main.dart switches to the account tab
  });
}
