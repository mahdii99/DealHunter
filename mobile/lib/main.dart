// Catchna phone app (Android + iPhone): the same search, deals and account as the site, on the same server.
import 'package:material_ui/material_ui.dart';

import 'screens/account.dart';
import 'screens/brands.dart';
import 'screens/coupons.dart';
import 'screens/deals.dart';
import 'screens/search.dart';
import 'session.dart';
import 'updates.dart';
import 'widgets/common.dart';

const appName = 'Catchna';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  Session.instance.start();
  runApp(const ScoutApp());
}

ThemeData _theme(Brightness b) {
  final dark = b == Brightness.dark;
  final scheme = ColorScheme.fromSeed(
    seedColor: const Color(0xFF0F766E),
    brightness: b,
    primary: dark ? const Color(0xFF2DD4BF) : const Color(0xFF0F766E),
    onPrimary: dark ? const Color(0xFF04221F) : Colors.white,
    surface: dark ? const Color(0xFF0C1312) : const Color(0xFFF4F7F6),
  );
  return ThemeData(
    colorScheme: scheme,
    scaffoldBackgroundColor: scheme.surface,
    cardColor: dark ? const Color(0xFF141F1D) : Colors.white,
    cardTheme: CardThemeData(color: dark ? const Color(0xFF141F1D) : Colors.white),
    appBarTheme: AppBarTheme(backgroundColor: scheme.surface, centerTitle: false, scrolledUnderElevation: 0),
  );
}

class ScoutApp extends StatelessWidget {
  const ScoutApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: appName,
      debugShowCheckedModeBanner: false,
      theme: _theme(Brightness.light),
      darkTheme: _theme(Brightness.dark),
      locale: const Locale('ar', 'EG'),
      supportedLocales: const [Locale('ar', 'EG')],
      localizationsDelegates: GlobalMaterialLocalizations.delegates,
      home: const Home(),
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
    newerBuild().then((yes) {
      if (yes && mounted) setState(() => _update = true);
    });
  }

  void _toBrands() {
    if (openBrandsLook.value != null && mounted) setState(() => _tab = 2);
  }

  @override
  void dispose() {
    openBrandsLook.removeListener(_toBrands);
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
                  const BrandsScreen(),
                  const CouponsScreen(),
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
            const NavigationDestination(icon: Icon(Icons.search_rounded), label: 'دوّر'),
            const NavigationDestination(
              icon: Icon(Icons.local_offer_outlined),
              selectedIcon: Icon(Icons.local_offer),
              label: 'العروض',
            ),
            const NavigationDestination(
              icon: Icon(Icons.checkroom_outlined),
              selectedIcon: Icon(Icons.checkroom),
              label: 'براندات',
            ),
            const NavigationDestination(
              icon: Icon(Icons.confirmation_number_outlined),
              selectedIcon: Icon(Icons.confirmation_number),
              label: 'كوبونات',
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
