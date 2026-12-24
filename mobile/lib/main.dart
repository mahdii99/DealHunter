// Catchna phone app (Android + iPhone): the same search, deals and account as the site, on the same server.
import 'dart:async';

import 'package:material_ui/material_ui.dart';

import 'screens/account.dart';
import 'screens/brands.dart';
import 'screens/deals.dart';
import 'screens/interests.dart';
import 'screens/prices.dart';
import 'screens/search.dart';
import 'notify.dart';
import 'revisit.dart';
import 'saved.dart';
import 'shoplist.dart';
import 'compare.dart';
import 'session.dart';
import 'theme.dart';
import 'updates.dart';
import 'widgets/alerts_bell.dart';
import 'widgets/common.dart';

const appName = 'Catchna';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await ThemeChoice.instance.load(); // light/dark as the shopper left it, before the first frame
  Saved.instance.load();
  Revisit.instance.load();
  ShopList.instance.load();
  CompareList.instance.load();
  PhoneAlerts.init().catchError((_) {});
  Session.instance.start();
  runApp(const ScoutApp());
}

class ScoutApp extends StatelessWidget {
  const ScoutApp({super.key});

  @override
  Widget build(BuildContext context) {
    return ValueListenableBuilder<ThemeMode>(
      valueListenable: ThemeChoice.instance,
      builder: (context, mode, _) => MaterialApp(
        title: appName,
        debugShowCheckedModeBanner: false,
        theme: appTheme(Brightness.light),
        darkTheme: appTheme(Brightness.dark),
        themeMode: mode,
        locale: const Locale('ar', 'EG'),
        supportedLocales: const [Locale('ar', 'EG')],
        localizationsDelegates: GlobalMaterialLocalizations.delegates,
        home: const Home(),
      ),
    );
  }
}

class Home extends StatefulWidget {
  const Home({super.key});

  @override
  State<Home> createState() => _HomeState();
}

class _HomeState extends State<Home> {
  int _tab = 0;
  bool _update = false;

  @override
  void initState() {
    super.initState();
    // the chat's "شوف حاجات شبهها من البراندات المصرية" opens the brands tab on that photo's look-alikes
    openBrandsLook.addListener(_toBrands);
    openSearchWith.addListener(_toSearch); // a product's "دوّر عليه في كل المتاجر"
    goToTab.addListener(_toTab);
    PhoneAlerts.openAlerts.addListener(_toAlerts); // a tapped notification opens the alerts list
    PhoneAlerts.checkLaunch().catchError((_) {});
    Session.instance.addListener(_askInterests); // signed in for the first time: which sections they like
    _askInterests();
    // while the app is open: the bell's count and a notification for a new alert, every 2 minutes
    _alerts = Timer.periodic(const Duration(minutes: 2), (_) => Session.instance.checkAlerts());
    newerBuild().then((yes) {
      if (yes && mounted) setState(() => _update = true);
    });
  }

  void _toBrands() {
    if (openBrandsLook.value != null && mounted) setState(() => _tab = 3);
  }

  Timer? _alerts;

  void _toTab() {
    final t = goToTab.value;
    if (t != null && mounted) setState(() => _tab = t);
    goToTab.value = null;
  }

  void _toAlerts() {
    if (!PhoneAlerts.openAlerts.value || !mounted) return;
    PhoneAlerts.openAlerts.value = false;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) openAlerts(context);
    });
  }

  bool _askedInterests = false;

  void _askInterests() {
    if (_askedInterests || !Session.instance.needsInterests || !mounted) return;
    _askedInterests = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) {
        Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => const InterestsScreen(first: true)));
      }
    });
  }

  void _toSearch() {
    if (openSearchWith.value != null && mounted) setState(() => _tab = 0);
  }

  @override
  void dispose() {
    openBrandsLook.removeListener(_toBrands);
    openSearchWith.removeListener(_toSearch);
    goToTab.removeListener(_toTab);
    PhoneAlerts.openAlerts.removeListener(_toAlerts);
    Session.instance.removeListener(_askInterests);
    _alerts?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final s = Session.instance;
    return Scaffold(
      body: Column(
        children: [
          if (_update)
            SafeArea(
              bottom: false,
              child: MaterialBanner(
                content: const Text('فيه نسخة أحدث من الأبلكيشن.'),
                leading: const Icon(Icons.system_update_rounded),
                actions: [
                  TextButton(onPressed: () => setState(() => _update = false), child: const Text('بعدين')),
                  FilledButton(onPressed: () => openLink(context, apkUrl), child: const Text('نزّلها')),
                ],
              ),
            ),
          Expanded(
            // under the banner the screens don't need the status bar's space again
            child: MediaQuery.removePadding(
              context: context,
              removeTop: _update,
              child: IndexedStack(
                index: _tab,
                children: [
                  const SearchScreen(),
                  const DealsScreen(),
                  const PricesScreen(),
                  const BrandsScreen(),
                  AccountScreen(openSearch: () => setState(() => _tab = 0)),
                ],
              ),
            ),
          ),
        ],
      ),
      bottomNavigationBar: ListenableBuilder(
        listenable: s,
        builder: (context, _) => NavigationBar(
          selectedIndex: _tab,
          onDestinationSelected: (i) => setState(() => _tab = i),
          destinations: [
            const NavigationDestination(icon: Icon(Icons.search_rounded), selectedIcon: Icon(Icons.manage_search_rounded), label: 'دوّر'),
            const NavigationDestination(
              icon: Icon(Icons.local_offer_outlined),
              selectedIcon: Icon(Icons.local_offer),
              label: 'العروض',
            ),
            const NavigationDestination(
              icon: Icon(Icons.insights_outlined),
              selectedIcon: Icon(Icons.insights_rounded),
              label: 'الأسعار',
            ),
            const NavigationDestination(
              icon: Icon(Icons.checkroom_outlined),
              selectedIcon: Icon(Icons.checkroom),
              label: 'براندات',
            ),
            NavigationDestination(
              icon: Badge(
                isLabelVisible: s.unseen > 0,
                label: Text('${s.unseen}'),
                child: const Icon(Icons.person_outline),
              ),
              selectedIcon: const Icon(Icons.person),
              label: 'حسابي',
            ),
          ],
        ),
      ),
    );
  }
}
