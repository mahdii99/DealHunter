// Price-drop alerts on the phone (mahdy 2026-12-22): the bell on the first screen, each alert rung once.
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:catchna/format.dart';
import 'package:catchna/notify.dart';
import 'package:catchna/screens/account.dart';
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

  testWidgets('a deals alert is a card per product with its own price, not one block of text', (tester) async {
    await tester.pumpWidget(MaterialApp(
      theme: appTheme(Brightness.light),
      home: Directionality(
        textDirection: TextDirection.rtl,
        child: Scaffold(
          body: SingleChildScrollView(
            child: AlertCards(const {
              'kind': 'deal',
              'title': 'عرضين في موبايلات',
              'url': '/deals',
              'seen': false,
              'created_at': 1,
              'deals': [
                {'title': 'Apple iPhone 15 128GB', 'price': 55000, 'was': 57999, 'pct': 5, 'store': 'Raya Shop', 'url': 'https://s/1'},
                {'title': 'Kettle', 'price': 300, 'store': 'B.TECH'},
              ],
            }),
          ),
        ),
      ),
    ));
    expect(find.text('Apple iPhone 15 128GB'), findsOneWidget);
    expect(find.text(money(55000)), findsOneWidget);
    expect(find.text(money(57999)), findsOneWidget);
    expect(find.byType(Card), findsNWidgets(2));
    await tester.tap(find.text('Kettle')); // no address saved: the deals tab
    expect(goToTab.value, 1);
  });
}
